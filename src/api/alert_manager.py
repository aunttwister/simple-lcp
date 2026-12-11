"""Alert manager — webhook notifications and alert history.

Handles configurable alert rules, webhook dispatch, and alert lifecycle
(firing, resolving, acknowledging).
"""

import json
import threading
import time
import urllib.request
import urllib.error
import ssl
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from .logging_config import get_logger
from .models import Alert, get_session

if TYPE_CHECKING:  # pragma: no cover — runtime import only for type hints
    from .component import Component
    from .runtime import Runtime
else:
    from .component import Component
    from .runtime import Runtime

logger = get_logger("lcp.alerts")


class AlertManager:
    """Manages alert rules and webhook dispatch."""

    def __init__(self, engine=None):
        self._engine = engine
        self._config: dict = {
            "webhook_url": "",
            "webhook_secret": "",
            "enabled": False,
            "rules": {
                "budget_breach": {"enabled": True, "min_severity": "warning"},
                "provider_dead": {"enabled": True, "min_severity": "critical"},
                "provider_degraded": {"enabled": True, "min_severity": "warning"},
                "error_spike": {"enabled": False, "min_severity": "warning", "threshold": 10, "window_minutes": 5},
                "circuit_breaker_trip": {"enabled": True, "min_severity": "warning"},
                "circuit_breaker_recovery": {"enabled": True, "min_severity": "info"},
                # Dependency-level rules: a profile left with no route after a
                # provider removal, and a logical model left with no provider.
                "profile_invalid": {"enabled": True, "min_severity": "critical"},
                "registry_orphan": {"enabled": True, "min_severity": "warning"},
            },
        }
        self._alert_history: list[dict] = []  # in-memory cache (bounded)
        self._active_alerts: dict[str, dict] = {}  # dedup_key -> alert
        self._last_fire: dict[str, float] = {}  # dedup_key -> timestamp for cooldown
        self._cooldown_seconds = 300  # 5 minutes
        # Error spike tracking
        self._error_counts: list[tuple[float, int]] = []  # (timestamp, count)

    @property
    def config(self) -> dict:
        return self._config

    def update_config(self, updates: dict) -> dict:
        """Update alert configuration. Returns new config."""
        if "webhook_url" in updates:
            self._config["webhook_url"] = updates["webhook_url"]
        if "webhook_secret" in updates:
            self._config["webhook_secret"] = updates["webhook_secret"]
        if "enabled" in updates:
            self._config["enabled"] = updates["enabled"]
        if "rules" in updates:
            for rule_name, rule_updates in updates["rules"].items():
                if rule_name in self._config["rules"]:
                    self._config["rules"][rule_name].update(rule_updates)
        if "cooldown_seconds" in updates:
            self._cooldown_seconds = int(updates["cooldown_seconds"])
        logger.info("alert_config_updated")
        return self._config

    def list_alerts(self, limit: int = 50, status: str | None = None) -> list[dict]:
        """List alert history, newest first.

        Reads from DB when an engine is bound; falls back to the in-memory
        cache otherwise (backward compatible with engine-less usage).
        """
        if self._engine is None:
            alerts = self._alert_history
            if status:
                alerts = [a for a in alerts if a.get("status") == status]
            return sorted(alerts, key=lambda a: a.get("timestamp", ""), reverse=True)[:limit]
        try:
            with get_session(self._engine) as session:
                query = session.query(Alert).order_by(Alert.timestamp.desc())
                if status:
                    query = query.filter(Alert.status == status)
                rows = query.limit(limit).all()
                return [_alert_to_dict(r) for r in rows]
        except Exception as e:
            logger.error("alert_list_failed", error=str(e))
            return []

    def acknowledge(self, alert_id: str) -> bool:
        """Acknowledge an alert by its dedup key."""
        now = datetime.now(timezone.utc).isoformat()
        if alert_id in self._active_alerts:
            self._active_alerts[alert_id]["acknowledged"] = True
            self._active_alerts[alert_id]["acknowledged_at"] = now
        if self._engine is not None:
            try:
                with get_session(self._engine) as session:
                    alert = session.query(Alert).filter(Alert.dedup_key == alert_id).first()
                    if alert:
                        alert.acknowledged = 1
                        alert.acknowledged_at = now
                        session.commit()
                        return True
            except Exception as e:
                logger.error("alert_acknowledge_failed", error=str(e))
                return False
        return alert_id in self._active_alerts

    # ── Alert Firing ──────────────────────────────────────────────────────

    def fire(
        self,
        rule: str,
        severity: str,
        title: str,
        message: str,
        dedup_key: str = "",
        metadata: dict | None = None,
        min_severity: str | None = None,
    ) -> dict | None:
        """Fire an alert if the rule is enabled and severity meets threshold.
        Returns the alert dict if fired, None if suppressed.

        ``min_severity`` replaces the rule config's floor for THIS fire only —
        the subject-scoped budget path raises the floor per profile (R10)
        without touching the estate-wide rule. ``None`` (the default) keeps the
        rule config's floor, exactly as before.
        """
        rule_cfg = self._config["rules"].get(rule, {})
        if not rule_cfg.get("enabled", True):
            return None

        # Check severity threshold
        severities = {"info": 0, "warning": 1, "critical": 2}
        floor = min_severity if min_severity is not None \
            else rule_cfg.get("min_severity", "info")
        min_sev = severities.get(floor, 0)
        current_sev = severities.get(severity, 0)
        if current_sev < min_sev:
            return None

        # Breach state, not a timer (CUR-412).
        #
        # This used to be a blind `now - last < 300` check, which conflated two
        # different events: (a) the SAME breach being reported again, which must
        # be suppressed or folded into the live row, and (b) a NEW breach after
        # the alert was resolved, which must fire at once. Under the timer a
        # provider that drained, was topped up, and drained again inside five
        # minutes produced exactly one alert — the second, real transition was
        # swallowed because 300 seconds had not elapsed. The state is what
        # decides, so the timer is only kept as a diagnostic timestamp.
        if dedup_key:
            now = time.time()
            if self._is_firing(dedup_key):
                # Still breaching. For a provider key this is not a duplicate to
                # drop — it is another route tripping on an outage that is
                # already open, so fold its profile into the live row.
                refreshed = self._refresh_existing(dedup_key, message, metadata)
                if refreshed is not None:
                    return refreshed
                # In-memory-only manager (no engine): the row is already live
                # under this key, so this re-raise is a duplicate, not a
                # transition.
                logger.debug("alert_suppressed", rule=rule, dedup_key=dedup_key)
                return None
            # Not firing (never fired, or resolved): a genuine transition. Fire
            # immediately — no cooldown gate, because no alert is open.
            self._last_fire[dedup_key] = now
        else:
            refreshed = self._refresh_existing(
                f"{rule}:{title}", message, metadata)
            if refreshed is not None:
                return refreshed

        timestamp = datetime.now(timezone.utc).isoformat()
        alert = {
            "dedup_key": dedup_key or f"{rule}:{title}:{int(time.time())}",
            "rule": rule,
            "severity": severity,
            "title": title,
            "message": message,
            "metadata": metadata or {},
            "status": "firing",
            "acknowledged": False,
            "timestamp": timestamp,
        }

        self._alert_history.append(alert)
        self._active_alerts[alert["dedup_key"]] = alert

        # Persist to DB
        self._persist_alert(alert)

        # Keep history bounded (in-memory cap only — DB handles its own)
        if len(self._alert_history) > 500:
            self._alert_history = self._alert_history[-500:]

        logger.info("alert_fired", rule=rule, severity=severity, title=title)
        self._dispatch_webhook(alert)
        return alert

    def resolve(self, dedup_key: str) -> bool:
        """Resolve an active alert.

        Updates EVERY still-firing row sharing ``dedup_key``, not just the first.
        Provider alerts are deliberately deduped down to one row per
        ``(provider, base_url, status)``, so without this a historical row that
        predates the deduping (or a duplicate written before the cooldown
        applied) would stay ``status='firing'`` forever and keep the alert list
        lying about the current state.
        """
        now = datetime.now(timezone.utc).isoformat()
        found = dedup_key in self._active_alerts
        if found:
            alert = self._active_alerts.pop(dedup_key)
            alert["status"] = "resolved"
            alert["resolved_at"] = now
        # Update in DB
        if self._engine is not None:
            try:
                with get_session(self._engine) as session:
                    db_alerts = (
                        session.query(Alert)
                        .filter(Alert.dedup_key == dedup_key)
                        .filter(Alert.status == "firing")
                        .all()
                    )
                    if db_alerts:
                        for db_alert in db_alerts:
                            db_alert.status = "resolved"
                            db_alert.resolved_at = now
                        session.commit()
                        logger.info("alert_resolved", dedup_key=dedup_key,
                                    rows=len(db_alerts))
                        self._dispatch_webhook(
                            {k: v for k, v in db_alerts[0].__dict__.items()
                             if not k.startswith("_")}
                        )
                        return True
                    # Nothing firing under this key — fall back to in-memory result
                    return found
            except Exception as e:
                logger.error("alert_resolve_failed", error=str(e))
                return False
        return found

    def _is_firing(self, dedup_key: str) -> bool:
        """Is an alert currently OPEN under ``dedup_key``?

        This is the state the cooldown was standing in for. It reads the same
        store `resolve()` writes, so a resolve is immediately observable and the
        next breach fires without waiting out a timer (CUR-412).

        Without an engine the in-memory `_active_alerts` map is authoritative;
        with one, the DB is, because a restart repopulates the map lazily.
        """
        if dedup_key in self._active_alerts:
            return True
        if self._engine is None:
            return False
        try:
            with get_session(self._engine) as session:
                return (
                    session.query(Alert)
                    .filter(Alert.dedup_key == dedup_key)
                    .filter(Alert.status == "firing")
                    .first()
                    is not None
                )
        except Exception as e:  # noqa: BLE001 — never break alerting on a read
            logger.error("alert_state_read_failed", error=str(e), dedup_key=dedup_key)
            # Fail closed: assume something IS open, so a broken read cannot
            # spam a duplicate row on every pass.
            return True

    def _refresh_existing(self, dedup_key: str, message: str,
                          metadata: dict | None) -> dict | None:
        """Merge a re-raise into the already-firing row for ``dedup_key``.

        Returns the refreshed dict, or None when nothing is currently firing
        under that key (in which case the caller should insert normally).

        The ``profiles`` list in metadata is UNIONED rather than replaced: the
        row is per-provider, and each route that trips later must be added to
        it, not overwrite the routes that tripped first.
        """
        if self._engine is None:
            return None
        try:
            with get_session(self._engine) as session:
                db_alert = (
                    session.query(Alert)
                    .filter(Alert.dedup_key == dedup_key)
                    .filter(Alert.status == "firing")
                    .first()
                )
                if db_alert is None:
                    return None
                merged = json.loads(db_alert.metadata_json or "{}")
                incoming = metadata or {}
                union = sorted(set(merged.get("profiles") or [])
                               | set(incoming.get("profiles") or []))
                merged.update({k: v for k, v in incoming.items() if k != "profiles"})
                if union:
                    merged["profiles"] = union
                db_alert.metadata_json = json.dumps(merged)
                db_alert.message = message
                session.commit()
                refreshed = _alert_to_dict(db_alert)
                refreshed["metadata"] = merged
                self._active_alerts[dedup_key] = refreshed
                logger.info("alert_refreshed", dedup_key=dedup_key,
                            profiles=len(union))
                return refreshed
        except Exception as e:
            logger.error("alert_refresh_failed", error=str(e), dedup_key=dedup_key)
            return None

    def _persist_alert(self, alert: dict) -> None:
        """Write alert to SQLite. Non-blocking — failures are logged not raised."""
        if self._engine is None:
            return
        try:
            with get_session(self._engine) as session:
                db_alert = Alert(
                    timestamp=alert["timestamp"],
                    dedup_key=alert["dedup_key"],
                    rule=alert["rule"],
                    severity=alert["severity"],
                    title=alert["title"],
                    message=alert["message"],
                    metadata_json=json.dumps(alert.get("metadata", {})),
                    status=alert["status"],
                    acknowledged=1 if alert.get("acknowledged") else 0,
                )
                session.add(db_alert)
                session.commit()
        except Exception as e:
            logger.error("alert_persist_failed", error=str(e), dedup_key=alert.get("dedup_key"))

    def get_active_alerts(self) -> list[dict]:
        """Currently firing alerts, newest first.

        Read from the DB when an engine is bound. The in-memory map alone is not
        the truth: it is empty after a restart until the next `fire()`, so a
        consumer polling this (the L2 provider watch, the Alerts page) would read
        "nothing firing" and call a live breach recovered. Where a store exists,
        the store decides (CUR-412).
        """
        if self._engine is None:
            return list(self._active_alerts.values())
        try:
            with get_session(self._engine) as session:
                rows = (
                    session.query(Alert)
                    .filter(Alert.status == "firing")
                    .order_by(Alert.timestamp.desc())
                    .all()
                )
            out = [_alert_to_dict(row) for row in rows]
            return out
        except Exception as e:  # noqa: BLE001 — never fail a read for a caller
            logger.error("active_alerts_read_failed", error=str(e))
            return list(self._active_alerts.values())

    # ── Webhook Dispatch ──────────────────────────────────────────────────

    def _dispatch_webhook(self, alert: dict) -> None:
        """Send alert as webhook POST in a background thread."""
        if not self._config.get("enabled"):
            return
        url = self._config.get("webhook_url", "").strip()
        if not url:
            return

        secret = self._config.get("webhook_secret", "")
        payload = json.dumps({
            "event": "alert",
            "alert": alert,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

        def _send():
            try:
                req = urllib.request.Request(
                    url,
                    data=payload.encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-LCP-Webhook-Secret": secret,
                        "User-Agent": "LCP-AlertManager/1.0",
                    },
                )
                ctx = ssl.create_default_context()
                with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
                    logger.info("webhook_sent", status=resp.status, dedup_key=alert.get("dedup_key"))
            except Exception as e:
                logger.error("webhook_failed", error=str(e), dedup_key=alert.get("dedup_key"))

        t = threading.Thread(target=_send, daemon=True)
        t.start()

    def test_webhook(self) -> dict:
        """Send a test webhook to verify configuration."""
        test_alert = {
            "dedup_key": "test",
            "rule": "test",
            "severity": "info",
            "title": "Test Alert",
            "message": "This is a test alert from LCP webhook.",
            "status": "firing",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._dispatch_webhook(test_alert)
        return {"ok": True, "webhook_url": self._config.get("webhook_url", "")}


# ── Helpers ─────────────────────────────────────────────────────────────────

def _alert_to_dict(alert: "Alert") -> dict:
    """Convert an Alert ORM object to a dict matching the legacy in-memory format."""
    return {
        "id": alert.id,
        "dedup_key": alert.dedup_key,
        "rule": alert.rule,
        "severity": alert.severity,
        "title": alert.title,
        "message": alert.message,
        "metadata": json.loads(alert.metadata_json) if alert.metadata_json else {},
        "status": alert.status,
        "acknowledged": bool(alert.acknowledged),
        "acknowledged_at": alert.acknowledged_at,
        "resolved_at": alert.resolved_at,
        "timestamp": alert.timestamp,
    }


# ── Module-level singleton ────────────────────────────────────────────────
_alert_manager: AlertManager | None = None


def get_alert_manager(engine=None) -> AlertManager:
    """Get the active alert manager.

    Delegates to the runtime's AlertManagerComponent when bound (engine
    injected at construction — no silent _engine mutation). Otherwise the
    legacy singleton.
    """
    from .runtime import get_runtime
    rt = get_runtime()
    if rt is not None:
        try:
            comp = rt.resolve("alert_manager")
        except Exception:  # noqa: BLE001 — inactive/unbound → legacy
            comp = None
        if comp is not None and getattr(comp, "manager", None) is not None:
            return comp.manager
    global _alert_manager
    if _alert_manager is None:
        _alert_manager = AlertManager(engine)
    elif engine is not None and _alert_manager._engine is None:
        _alert_manager._engine = engine
    return _alert_manager


# ── Component-runtime adapter (Phase C) ────────────────────────────────────


def bind_runtime(rt: "Runtime") -> None:
    """Bind an active Runtime so ``get_alert_manager()`` delegates to it."""
    from .runtime import bind_active_runtime
    bind_active_runtime(rt)


class AlertManagerComponent(Component):
    """The alert manager as a runtime component.

    ``requires=["engine"]`` — engine injected at construction (no getter-side
    mutation of a live instance).
    """

    name = "alert_manager"
    requires = ["engine"]
    provides = ["alert_manager"]

    def __init__(self) -> None:
        super().__init__()
        self.manager: Optional[AlertManager] = None

    @property
    def service(self) -> Optional[AlertManager]:
        return self.manager

    def setup(self, rt: "Runtime") -> Optional[Any]:
        self.manager = AlertManager(rt.resolve("engine"))
        return None

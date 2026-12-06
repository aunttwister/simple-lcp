"""Endpoint mixin facade for LCPHandler.

Entity-owned handlers live in ``src/server/api/``:

    src/server/api/common.py     shared SSRF, provider-type, and engine helpers
    src/server/api/health.py     HealthEndpoints (/health, /api/status/bar, /metrics, /v1/models)
    src/server/api/providers.py  ProviderEndpoints (CRUD, test, discover, engine stats)
    src/server/api/profiles.py   ProfileEndpoints, KeyEndpoints
    src/server/api/spend.py      AlertEndpoints, BudgetEndpoints, PluginEndpoints, UsageEndpoints
    src/server/api/settings.py   SettingsEndpoints (runtime settings, titling, Smart Routing)
    src/server/api/pages.py      DashboardEndpoints, MemoryEndpoints, WorkEndpoints, EvidenceEndpoints

This module re-exports every mixin class and shared dependency so callers and
tests patching ``src.server.endpoints.<dep>`` work transparently across all
submodules.
"""

from __future__ import annotations

import socket  # noqa: F401 — patch surface for SSRF tests
from datetime import datetime, timedelta, timezone  # noqa: F401

from ..api.logging_config import get_logger
from ..api.circuit_breaker import get_circuit_breaker  # noqa: F401
from ..api.key_manager import get_key_manager  # noqa: F401
from ..api.credential_store import get_credential_store  # noqa: F401
from ..api.alert_manager import get_alert_manager  # noqa: F401
from ..api.cost_plugins import get_registry  # noqa: F401
from ..api.models import get_session, Request as RequestModel, Budget, ApiKey, FailoverEvent  # noqa: F401
from ..api.prompt_cache import get_prompt_cache  # noqa: F401
from ..api.token_verifier import get_token_verifier  # noqa: F401
from ..api.runtime import resolve_service  # noqa: F401
from ..ui.dashboard import render_dashboard  # noqa: F401

logger = get_logger("lcp.server")

from .api.common import (  # noqa: E402, F401
    _credential_store_for,
    _provider_type_store_for,
    _PRIVATE_NETWORKS,
    _ssrf_allowlist,
    _validate_api_base_destination,
    _provider_types,
    _resolved_provider_type,
    _normalise_provider_type,
    _engine_get_json,
    _engine_get_counters,
    _pct,
    _rate,
    _ENGINE_METRIC_FALLBACKS,
    _ENGINE_COUNTER_NAMES,
    _derive_engine_metrics,
    _engine_db_path,
    _fmt_params,
    _auto_learn_model_contexts,
    _sync_dynamic_routing_enabled,
    _savings_for_model,
    _browser_headers,
    _friendly_provider_error,
    _parse_multipart_upload,
    _health_entry,
    _fire_alert,
    _strip_provider_from_registry,
    _rekey_provider_in_registry,
    _cost_plugins_component,
    _wire_provider_plugin,
    _unwire_provider_plugin,
    _provision_identity_for,
    validate_routing_rules,
)
from .api import (  # noqa: E402, F401
    HealthEndpoints,
    ProviderEndpoints,
    ProfileEndpoints,
    KeyEndpoints,
    AlertEndpoints,
    BudgetEndpoints,
    PluginEndpoints,
    UsageEndpoints,
    SettingsEndpoints,
    DashboardEndpoints,
    MemoryEndpoints,
    WorkEndpoints,
    EvidenceEndpoints,
)

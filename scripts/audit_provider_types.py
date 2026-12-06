"""Audit the provider-type → wire → execution-hop chain for every configured type.

Run against a RUNNING container's config, or against the repo's own presets.
Each check answers one question the operator cannot see from the UI:

  1. Is every type the DB/config claims actually SERVABLE (a plugin factory
     exists)?  A type with no factory resolves fine and then does nothing.
  2. Does every preset carry the type it needs?  A preset without one saves an
     untyped row, and untruths follow.
  3. Does every type route to exactly ONE wire, and is that wire defined?
  4. Is every type distinguishable from every other by its credential mode
     (stdio sign-in vs HTTP key) — the confusion the operator reported?
  5. Are there types that exist in the enum but not in the UI, or vice versa?

Printed as a table so a hole is visible rather than inferred.
"""

from __future__ import annotations

import json
import sys

sys.path.insert(0, ".")


def main() -> int:
    from src.api.cost_plugins.base import CostPluginsComponent
    from src.api.plugin_toggles import DEFAULT_ENABLED, OPTIONAL_PLUGINS
    from src.api.provider_type import provider_type
    from src.api.request_pipeline import _select_wire_format

    holes: list[str] = []
    warn: list[str] = []

    comp = CostPluginsComponent.__new__(CostPluginsComponent)
    factories = comp._build_factories(engine=None, enabled=None)
    print(f"servable vendor types : {sorted(factories)}")

    # 1 + 2: every factory's preset, and whether it declares a type.
    print("\npreset -> type -> wire -> credential mode")
    for key in sorted(factories):
        plugin = factories[key]()
        preset = plugin.preset
        if preset is None:
            print(f"  {key:14} (no preset)")
            continue
        ptype = preset.get("type")
        # Pass the PRESET's own wire: in production the row carries it (the
        # pipeline reads the provider row), so omitting it here would measure a
        # config LCP never writes and report the subscription as an HTTP vendor.
        model = (preset.get("models") or ["m"])[0]
        step = {"provider": key, "model": model}
        if preset.get("wire"):
            step["wire"] = preset["wire"]
        wire = _select_wire_format(step, {"model": model})
        mode = "stdio sign-in" if wire == "agy_acp" else "HTTP + key"
        print(f"  {key:14} type={str(ptype):12} wire={wire:9} {mode:14} base={str(preset.get('api_base'))[:38]!r}")
        # `local` is the hard self-hosted TYPE; `llamacpp` is the legacy plugin
        # name that serves it. The two are deliberately aliased (see
        # _wire_typed_providers), so this pair is not a mismatch.
        aliased = {("llamacpp", "local"), ("local", "llamacpp")}
        if ptype is None:
            holes.append(f"preset {key!r} declares no type — it saves an UNTYPED row")
        elif ptype != plugin.provider_name and (plugin.provider_name, ptype) not in aliased:
            holes.append(f"preset {key!r} declares type {ptype!r} but the plugin's provider_name is {plugin.provider_name!r}")

    # 3: the wire selector must never raise, for every alias anyone might use.
    print("\nwire selection must never raise:")
    for alias in ("openai", "chat", "anthropic", "messages", "agy", "agy_acp", "acp",
                  "codeassist", "code_assist", "code-assist", "gemini", "gemini_sub",
                  "gemini_api", "", None, "nonsense"):
        try:
            out = _select_wire_format({"provider": "x", "wire": alias or ""}, {"model": "m"})
        except Exception as exc:  # noqa: BLE001
            holes.append(f"wire alias {alias!r} raises {type(exc).__name__}: {exc}")
            print(f"  {str(alias):14} RAISES {type(exc).__name__}")
            continue
        print(f"  {str(alias):14} -> {out}")

    # 4: two types must not resolve to the same credential mode AND same base.
    print("\ncredential-mode collisions (same wire + same base = confusing):")
    seen: dict[tuple, str] = {}
    for key in sorted(factories):
        p = factories[key]().preset or {}
        if not p:
            continue
        model = (p.get("models") or ["m"])[0]
        step = {"provider": key, "model": model}
        if p.get("wire"):
            step["wire"] = p["wire"]
        wire = _select_wire_format(step, {"model": model})
        sig = (wire, p.get("api_base") or "")
        if sig in seen and seen[sig] != key:
            warn.append(f"{key!r} and {seen[sig]!r} share wire={wire} base={p.get('api_base')!r}")
        seen[sig] = key
    print("  " + ("none" if not warn else "\n  ".join(warn)))

    # 5: toggles vs factories — a type that can be enabled but not built, or vice versa.
    print("\nplugin toggles:")
    print(f"  OPTIONAL_PLUGINS : {sorted(OPTIONAL_PLUGINS)}")
    print(f"  DEFAULT_ENABLED  : {sorted(DEFAULT_ENABLED)}")
    for name in OPTIONAL_PLUGINS:
        if name not in factories:
            holes.append(f"toggle {name!r} is optional but has NO factory — enabling it does nothing")
    for name in factories:
        if name not in OPTIONAL_PLUGINS:
            warn.append(f"factory {name!r} is not toggleable (always built)")

    # 6: the Type select must offer EVERY type a preset can produce, and only
    #    types that are servable. This is the hole that reached production: the
    #    gemini option was added to the template but the running image predated
    #    the commit, so the select offered 4 types while presets required 6 — and
    #    the operator could pick a preset whose type the form could not hold.
    print("\nUI type options vs servable types:")
    import re as _re
    tpl = open("src/ui/templates/jinja/sections/sec_providers.html").read()
    ui_types = _re.findall(r'<option value="([a-z_]+)">', tpl.split('id="provType"')[1].split("</select>")[0])
    # the option with value="" is the "infer from the name" placeholder
    ui_types = [t for t in ui_types if t]
    preset_types = set()
    for key in factories:
        pr = factories[key]().preset or {}
        if pr.get("type"):
            preset_types.add(pr["type"])
    print(f"  Type select offers : {sorted(ui_types)}")
    print(f"  presets require    : {sorted(preset_types)}")
    for t in sorted(preset_types - set(ui_types)):
        holes.append(f"preset type {t!r} is NOT selectable in the form — picking that preset "
                     f"leaves the Type select unable to show it")
    for t in sorted(set(ui_types) - preset_types):
        warn.append(f"Type select offers {t!r} but no preset uses it")
    for t in ui_types:
        key = "llamacpp" if t == "local" else t
        if key not in factories:
            holes.append(f"UI offers type {t!r} but no factory serves it")

    print("\n" + "=" * 60)
    print(f"HOLES ({len(holes)}):")
    for h in holes:
        print("  ✗", h)
    print(f"WARNINGS ({len(warn)}):")
    for w in warn:
        print("  !", w)
    return 1 if holes else 0


if __name__ == "__main__":
    raise SystemExit(main())

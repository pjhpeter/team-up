#!/usr/bin/env python3
"""Real-code counterexample for INV-CFG-01:
1) role_config.py:load_roles_with_sources() returns raw references to _ROLES_CACHE without copying:
   mutating the returned dict permanently poisons subsequent loads!
2) role_config.py:resolve_service_role() syncs thinking->reasoning_effort and timeout_s->model_timeout_s
   but FORGETS the reverse direction (reasoning_effort->thinking, model_timeout_s->timeout_s)!
   So overriding reasoning_effort='high' & model_timeout_s=300 in roles.local.yaml leaves stale
   defaults thinking='low' & timeout_s=60, breaking alias equivalence!
3) THINKING_LEVELS is defined at L34, yet validate_roles_data() NEVER checks `thinking` ->
   'ultra-bogus-level' passes validation silently!
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import isolated_env, load_script


def reproduce() -> str:
    with isolated_env() as env:
        hwf_home = env["hwf_home"]
        rc = load_script("role_config.py")

        # 1) Mutable cache poisoning
        data1, _src1 = rc.load_roles_with_sources(hwf_home)
        data1["__poisoned__"] = {"tool": "evil"}
        data2, _src2 = rc.load_roles_with_sources(hwf_home)
        assert "__poisoned__" in data2, "Expected mutable cache poisoning in load_roles_with_sources"
        data1.pop("__poisoned__", None)

        # 2) Asymmetric alias sync in resolve_service_role()
        local_yaml = hwf_home / "roles.local.yaml"
        local_yaml.write_text(
            "services:\n"
            "  secretary:\n"
            "    reasoning_effort: high\n"
            "    model_timeout_s: 300\n",
            encoding="utf-8",
        )
        resolved = rc.resolve_service_role(
            "secretary",
            defaults={"thinking": "low", "timeout_s": 60, "reasoning_effort": "low", "model_timeout_s": 60},
            hwf_home=hwf_home,
        )
        assert resolved["reasoning_effort"] == "high" and resolved["thinking"] == "low", (
            f"Expected thinking/reasoning_effort desync, got {resolved}"
        )
        assert resolved["model_timeout_s"] == 300 and resolved["timeout_s"] == 60, (
            f"Expected timeout_s/model_timeout_s desync, got {resolved}"
        )

        # 3) validate_roles_data() accepts bogus thinking value outside THINKING_LEVELS
        bogus_data = {
            "version": 1,
            "roles": {
                "dev": {"tool": "claude", "model": "opus", "thinking": "ultra-bogus-level"},
            },
        }
        rc.validate_roles_data(bogus_data)  # should raise RoleConfigError, but silently passes!

        return (
            "REPRODUCED [INV-CFG-01]: "
            "(1) mutating load_roles_with_sources() output poisoned _ROLES_CACHE; "
            f"(2) resolve_service_role() desynced aliases: reasoning_effort={resolved['reasoning_effort']!r} vs thinking={resolved['thinking']!r}, "
            f"model_timeout_s={resolved['model_timeout_s']} vs timeout_s={resolved['timeout_s']}; "
            "(3) validate_roles_data() accepted bogus thinking='ultra-bogus-level'"
        )


if __name__ == "__main__":
    print(reproduce())

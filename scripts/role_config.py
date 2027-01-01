#!/usr/bin/env python3
"""统一角色配置加载、参数翻译、无头调用适配与 herdr 配置同步工具。"""

from __future__ import annotations

import argparse, json, os
from pathlib import Path
import subprocess, sys, yaml
from typing import Any, Callable, Mapping, Sequence

if (p := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, p)

from hwf_core.io import (
    atomic_write_text, clear_all_caches, clone_plain, file_cache_key, register_cache_clearer,
)
from hwf_core.proc import find_executable as _find_exec

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
ROLES_FILENAME, LOCAL_ROLES_FILENAME = "roles.yaml", "roles.local.yaml"
_TOP_KEYS = frozenset({"default_profile", "team", "services", "direct_agents"})
TEAM_TOOLS = frozenset({"codex", "agy", "omp", "claude", "droid", "pi"})
HEADLESS_TOOLS = frozenset({"omp", "droid", "codex", "agy", "claude", "pi"})
SERVICE_TOOLS = HEADLESS_TOOLS | frozenset({"typesafe"})
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max", "auto")
DROID_FALLBACK_PATHS = (Path.home() / ".local/bin/droid",)
HEADLESS_QUIET_ENV: Mapping[str, str] = {"AGENTS_MEMORY_QUIET": "1"}
DEFAULT_DISCUSS_MAX_ROUNDS = 5
_ALIAS_PAIRS = (("thinking", "reasoning_effort"), ("timeout_s", "model_timeout_s"))
_ROLES_CACHE: dict[Any, Any] = {}
_DEFAULT_HDR = (
    "# 本文件由 ~/.hwf/roles.yaml 自动生成，请勿直接手工修改。",
    "# 调整任何角色的工具、模型或思考强度，请编辑 ~/.hwf/roles.yaml 后运行：",
    "#   python3 ~/.hwf/scripts/role_config.py sync",
)
_LOCAL_HDR = ("# 本文件由 roles.yaml 与 roles.local.yaml 合并自动生成（不入库）。", "# 运行 role_config.py sync")
_TEAM_FLAGS = {
    "codex": ("-m", "-c:model_reasoning_effort={}", ("-c", "model_auto_compact_token_limit={}"),
              ("--dangerously-bypass-approvals-and-sandbox",)),
    "agy": ("--model", "--effort", None, ("--dangerously-skip-permissions",)),
    "omp": ("--model", "--thinking", None, ("--approval-mode", "yolo")),
    "claude": ("--model", "--effort", ("--autocompact", "{}"), ("--dangerously-skip-permissions",)),
    "droid": (None, None, None, ("--auto", "high")),
    "pi": ("--model", "--thinking", None, ("--approve",)),
}
_MODES = ("no_tools", "readonly", "retrospect", "secretary_native")
_OMP_ISO = ("--no-context-files", "--no-skills", "--no-rules", "--no-extensions", "--no-lsp")
_PI_ISO = ("--no-extensions", "--no-skills", "--no-context-files", "--no-mcp")
_CL_RO = ("--tools", "Read,Grep,Glob,LS", "--permission-mode", "plan")
_H_SPECS = {
    "omp": (("omp", "-p", "--model"), "--thinking", "{}", ("--no-session", "--mode", "json"), (
        ("--tools", "read", *_OMP_ISO), ("--tools", "read,grep,glob", *_OMP_ISO), ("--tools", "read,grep,glob"),
        ("--tools", "read", *_OMP_ISO),
    ), None, "--system-prompt", (), False),
    "pi": (("pi", "-p", "--model"), "--thinking", "{}", ("--no-session", "--mode", "json"), (
        ("--no-tools", *_PI_ISO),
        ("--tools", "read,grep,find,ls", *_PI_ISO),
        ("--tools", "read,grep,find,ls", "--no-extensions", "--no-skills", "--no-mcp"),
        ("--no-builtin-tools", *_PI_ISO),
    ), None, "--system-prompt", (), False),
    "droid": (("droid", "exec", "-m"), "-r", "{}", (), (
        ("-o", "stream-json", "--only-tools", "Read", "--disable-builtin-skills"),
        ("--only-tools", "Read,Grep,Glob,LS"), (),
        ("-o", "stream-json", "--only-tools", "Read", "--disable-builtin-skills"),
    ), "--cwd", "--append-system-prompt", (), False),
    "claude": (("claude", "-p", "--model"), "--effort", "{}", ("--no-session-persistence", "--output-format", "json"), (
        ("--tools", "", "--disable-slash-commands"), _CL_RO, _CL_RO,
        ("--tools", "", "--disable-slash-commands"),
    ), None, "--system-prompt", (), False),
    "codex": (("codex", "exec", "-m"), "-c", "model_reasoning_effort={}", (
        "-s", "read-only", "--ephemeral", "--skip-git-repo-check",
    ), ((), (), (), ()), "-C", None, ("--json",), True),
    # agy 的 -p/--print 接受紧跟其后的 prompt 作为参数值，必须放在所有选项末尾
    "agy": (("agy", "--model"), "--effort", "{}", (), (
        ("--disable-slash-commands", "--output-format", "stream-json"),
        ("--mode", "plan", "--output-format", "text"),
        ("--mode", "plan", "--output-format", "text"),
        ("--disable-slash-commands", "--output-format", "stream-json"),
    ), None, None, (), True),
}


class RoleConfigError(RuntimeError):
    """角色配置文件结构错误、工具不支持或同步校验失败。"""


register_cache_clearer(_ROLES_CACHE.clear)


def clear_cache() -> None:
    _ROLES_CACHE.clear()
    clear_all_caches()


def _s(v: Any) -> str:
    return "" if v is None else str(v).strip()


def _req(cond: bool, msg: str) -> None:
    if not cond:
        raise RoleConfigError(msg)


def _parse_positive_int(val: Any, label: str) -> int:
    _req(not isinstance(val, bool) and isinstance(val, int) and val >= 1, f"{label} 必须是 >= 1 的整数")
    return int(val)


def _fmt_path(raw: str, home: Path, *, portable: bool) -> str:
    t = raw.strip()
    if not portable:
        return str(home) if t == "~/.hwf" else (str(home / t[7:]) if t.startswith("~/.hwf/") else os.path.expanduser(t))
    if t == "~/.hwf" or t.startswith("~/.hwf/"):
        return t
    try:
        rel = Path(t).resolve().relative_to(home.resolve()).as_posix()
        return "~/.hwf" if rel == "." else f"~/.hwf/{rel}"
    except ValueError:
        return t


def roles_path(hwf_home: Any = None, *, path: Any = None) -> Path:
    if path is not None or hwf_home is not None:
        return Path(path) if path is not None else Path(hwf_home) / ROLES_FILENAME
    env = os.environ.get("HWF_ROLES_CONFIG", "").strip()
    return Path(env).expanduser() if env else HWF_HOME / ROLES_FILENAME


def local_roles_path(hwf_home: Any = None, *, path: Any = None, local_path: Any = None) -> Path | None:
    if local_path is not None:
        return Path(local_path)
    if path is not None or (hwf_home is None and os.environ.get("HWF_ROLES_CONFIG", "").strip()):
        return None
    return (Path(hwf_home) if hwf_home is not None else HWF_HOME) / LOCAL_ROLES_FILENAME


def find_executable(name: str, fallbacks: Sequence[Path] = ()) -> str:
    return _find_exec(name, extra_paths=tuple(str(p) for p in fallbacks)) or name


def normalize_aliases(target: dict[str, Any], source: Any = None) -> dict[str, Any]:
    for a, b in _ALIAS_PAIRS:
        if source is not None and (source.get(a) is not None or source.get(b) is not None):
            va, vb = source.get(a), source.get(b)
            target[a], target[b] = (va if va is not None else vb), (vb if vb is not None else va)
        elif bool(target.get(a)) != bool(target.get(b)):
            target[a] = target[b] = target.get(a) or target.get(b)
    return target


def _check_top(raw: Any, label: str) -> None:
    _req(isinstance(raw, Mapping), f"{label} 顶层必须是 YAML 映射对象")
    bad = sorted(str(k) for k in raw if str(k) not in _TOP_KEYS)
    _req(not bad, f"{label} 包含未知顶层字段：{', '.join(bad)}")


def _sec_map(raw: Mapping[str, Any], sec: str, label: str) -> Mapping[str, Any]:
    _req((val := raw.get(sec)) is None or isinstance(val, Mapping), f"{label} 的 {sec} 必须是对象")
    return val or {}


def validate_roles_data(data: Any) -> dict[str, Any]:
    _check_top(data, "roles.yaml")
    out: dict[str, Any] = {}
    for sec, allowed in (("team", TEAM_TOOLS), ("services", SERVICE_TOOLS), ("direct_agents", TEAM_TOOLS)):
        clean = {}
        for name, spec in _sec_map(data, sec, "roles.yaml").items():
            _req(isinstance(spec, Mapping), f"{sec}.{name} 必须是对象")
            _req((tool := _s(spec.get("tool")).lower()) in allowed, f"{sec}.{name} 的 tool={tool!r} 不支持")
            skip_m = (sec == "team" and str(name) == "scheduler") or (
                sec in ("team", "direct_agents") and bool(_s(spec.get("settings_file")))
            )
            _req(bool(_s(spec.get("model"))) or skip_m, f"{sec}.{name} 缺少必填字段 model")
            bad_th = any(
                (tv := _s(spec.get(tk))) and tv not in THINKING_LEVELS for tk in ("thinking", "reasoning_effort")
            )
            _req(not bad_th, f"{sec}.{name} thinking 非法")
            if sec in ("team", "direct_agents") and spec.get("max_rounds") is not None:
                _parse_positive_int(spec.get("max_rounds"), f"{sec}.{name}.max_rounds")
            entry = {**spec, "tool": tool}
            if sec == "services" and spec.get("fallbacks") is not None:
                fbs = spec.get("fallbacks")
                _req(isinstance(fbs, list), f"services.{name}.fallbacks 必须是列表")
                clean_fbs = []
                for idx, fb in enumerate(fbs):
                    _req(isinstance(fb, Mapping), f"services.{name}.fallbacks[{idx}] 必须是对象")
                    _req((ft := _s(fb.get("tool")).lower()) in HEADLESS_TOOLS,
                         f"services.{name}.fallbacks[{idx}] 的 tool={ft!r} 不支持")
                    _req(bool(_s(fb.get("model"))), f"services.{name}.fallbacks[{idx}] 缺少必填字段 model")
                    bad_fb_th = any(
                        (tv := _s(fb.get(tk))) and tv not in THINKING_LEVELS
                        for tk in ("thinking", "reasoning_effort")
                    )
                    _req(not bad_fb_th, f"services.{name}.fallbacks[{idx}] thinking 非法")
                    clean_fbs.append({**fb, "tool": ft})
                entry["fallbacks"] = clean_fbs
            clean[str(name)] = entry
        out[sec] = clean
    dp = _s(data.get("default_profile")) or "scheduler"
    _req(not out["team"] or dp in out["team"], f"default_profile={dp!r} 不在 team 角色列表中")
    return {"default_profile": dp, **out}


def merge_roles_data(base_raw: Any, local_raw: Any) -> tuple[dict[str, Any], dict[str, set[str]]]:
    _check_top(base_raw, "roles.yaml")
    sources: dict[str, set[str]] = {"team": set(), "services": set(), "direct_agents": set()}
    if local_raw is None:
        return validate_roles_data(base_raw), sources
    _check_top(local_raw, "roles.local.yaml")
    secs: dict[str, Any] = {}
    for sec in ("team", "services", "direct_agents"):
        comb = {str(k): v for k, v in _sec_map(base_raw, sec, "roles.yaml").items()}
        for name, lspec in _sec_map(local_raw, sec, "roles.local.yaml").items():
            _req(isinstance(lspec, Mapping), f"roles.local.yaml 的 {sec}.{name} 必须是对象")
            key, prev = str(name), comb.get(str(name))
            bt = _s(prev.get("tool")).lower() if isinstance(prev, Mapping) else ""
            lt = _s(lspec.get("tool")).lower()
            drop = {y for a, b in _ALIAS_PAIRS for x, y in ((a, b), (b, a)) if x in lspec and y not in lspec}
            comb[key] = (
                dict(lspec) if (not isinstance(prev, Mapping) or (lt and lt != bt))
                else {**{k: v for k, v in prev.items() if k not in drop}, **lspec}
            )
            sources[sec].add(key)
        secs[sec] = comb
    dp = _s(local_raw.get("default_profile")) or base_raw.get("default_profile")
    return validate_roles_data({"default_profile": dp, **secs}), sources


def load_roles_with_sources(
    hwf_home: Any = None, *, path: Any = None, include_local: bool = True, local_path: Any = None,
) -> tuple[dict[str, Any], dict[str, set[str]]] | None:
    if (bsig := file_cache_key(cfg_path := roles_path(hwf_home, path=path))) is None:
        return None
    eff_local = local_roles_path(hwf_home, path=path, local_path=local_path) if include_local else None
    lsig, key = (file_cache_key(eff_local) if eff_local is not None else None), (cfg_path, eff_local)
    if (hit := _ROLES_CACHE.get(key)) is not None and hit[0] == bsig and hit[1] == lsig:
        return clone_plain(hit[2]), {k: set(v) for k, v in hit[3].items()}
    try:
        rd = lambda fp: yaml.load(fp.read_text(encoding="utf-8"), Loader=_YAML_LOADER)
        parsed, sources = merge_roles_data(rd(cfg_path), rd(eff_local) if (eff_local and lsig is not None) else None)
    except (OSError, yaml.YAMLError) as exc:
        raise RoleConfigError(f"读取角色配置失败：{exc}") from exc
    _ROLES_CACHE[key] = (bsig, lsig, parsed, sources)
    return clone_plain(parsed), {k: set(v) for k, v in sources.items()}


def load_roles_optional(hwf_home: Any = None, **kw: Any) -> dict[str, Any] | None:
    loaded = load_roles_with_sources(hwf_home, **kw)
    return loaded[0] if loaded is not None else None

def load_roles(hwf_home: Any = None, **kw: Any) -> dict[str, Any]:
    parsed = load_roles_optional(hwf_home, **kw)
    _req(parsed is not None, f"找不到角色配置文件：{roles_path(hwf_home, path=kw.get('path'))}")
    return parsed  # type: ignore[return-value]


def _droid_target(home: Path, subdir: str, name: str, spec: Mapping[str, Any]) -> tuple[Path, str] | None:
    m, th = _s(spec.get("model")), _s(spec.get("thinking")) or _s(spec.get("reasoning_effort"))
    if spec.get("tool") != "droid" or _s(spec.get("settings_file")) or not (m or th):
        return None
    cfg = {k: v for k, v in (("model", m), ("reasoningEffort", th)) if v}
    body = json.dumps({"sessionDefaultSettings": cfg}, ensure_ascii=False, indent=2) + "\n"
    return home / subdir / f"droid-{name}.json", body


def compile_team_profile(
    name: str, spec: Mapping[str, Any], *, hwf_home: Any = None,
    write_settings: bool = False, portable: bool = False, settings_subdir: str = "herdr",
) -> dict[str, Any]:
    home, tool = (Path(hwf_home) if hwf_home is not None else HWF_HOME), _s(spec.get("tool")).lower()
    _req(tool in TEAM_TOOLS, f"角色 {name} 的工具 {tool!r} 不支持")
    model, th = _s(spec.get("model")), _s(spec.get("thinking")) or _s(spec.get("reasoning_effort"))
    extra = [str(a) for a in (spec.get("extra_args") or [])]
    mf, tf, cspec, yargs = _TEAM_FLAGS[tool]
    args: list[str] = []
    if tool == "droid":
        if sf := _s(spec.get("settings_file")):
            args = ["--settings", _fmt_path(sf, home, portable=portable)]
        elif dt := _droid_target(home, settings_subdir, name, {**spec, "tool": tool}):
            sp, payload = dt
            if write_settings and (not sp.is_file() or sp.read_text(encoding="utf-8") != payload):
                atomic_write_text(sp, payload)
            args = ["--settings", f"~/.hwf/{settings_subdir}/{sp.name}" if portable else str(sp)]
    else:
        fl, tmpl = tf.split(":", 1) if (tf and ":" in tf) else (tf, "{}")
        ac, oc = spec.get("auto_compact_tokens"), _s(spec.get("omp_config"))
        args = [
            *(["--no-daemon"] if tool == "codex" and "--no-daemon" not in extra else []),
            *(["--config", _fmt_path(oc, home, portable=portable)] if tool == "omp" and oc else []),
            *([mf, model] if model and mf else []), *([fl, tmpl.format(th)] if th and fl else []),
            *([cspec[0], cspec[1].format(int(ac))] if cspec and ac not in (None, "") else []),
        ]
    return {"kind": tool, "args": [*args, *(yargs if bool(spec.get("yolo", True)) else ()), *extra]}


def prepare_agy_trusted_args(kind: str, args: Sequence[str], cwd: str, repo: Any = None) -> list[str]:
    out = list(args)
    if kind != "agy" or any(a == "--settings" or a.startswith("--settings=") for a in out):
        return out
    raws = (cwd, os.path.realpath(cwd) if cwd else "", str(repo or ""), os.path.realpath(str(repo)) if repo else "")
    cands = list(dict.fromkeys(r for r in raws if r))
    cfg = {"queuedMessages": "send-immediately", **({"trustedWorkspaces": cands} if cands else {})}
    return [*out, "--settings", json.dumps(cfg, ensure_ascii=False, separators=(",", ":"))]


def compile_herdr_config(roles_data: Mapping[str, Any], **kw: Any) -> dict[str, Any]:
    val = validate_roles_data(roles_data)
    return {
        "profiles": {n: compile_team_profile(n, s, **kw) for n, s in val["team"].items()},
        "default_profile": val["default_profile"],
    }


def render_herdr_config_yaml(
    roles_data: Mapping[str, Any], *, portable: bool = True,
    header_lines: Sequence[str] | None = None, compiled: Any = None, **kw: Any,
) -> str:
    comp = compiled if compiled is not None else compile_herdr_config(roles_data, portable=portable, **kw)
    body = [
        ln for name, e in comp["profiles"].items()
        for ln in (f"  {name}:", f"    kind: {e['kind']}", f"    args: {json.dumps(e['args'], ensure_ascii=False)}")
    ]
    lines = [*(header_lines or _DEFAULT_HDR), "profiles:", *body, f"default_profile: {comp['default_profile']}"]
    return "\n".join(lines) + "\n"


def _sync_herdr(hwf_home: Any, *, local: bool, check_only: bool) -> tuple[bool, Path]:
    home = Path(hwf_home) if hwf_home is not None else HWF_HOME
    target = home / ("herdr/config.local.yaml" if local else "herdr/config.yaml")
    subdir, roles = ("state" if local else "herdr"), load_roles(home, include_local=local)
    expected = render_herdr_config_yaml(
        roles, hwf_home=home, write_settings=not check_only, portable=not local,
        settings_subdir=subdir, header_lines=_LOCAL_HDR if local else None,
    )
    same = target.is_file() and target.read_text(encoding="utf-8") == expected
    if not check_only or not same:
        if not check_only and not same:
            atomic_write_text(target, expected)
        return (not same if not check_only else False), target
    for name, spec in roles["team"].items():
        if dt := _droid_target(home, subdir, name, spec):
            sp, payload = dt
            if not sp.is_file() or sp.read_text(encoding="utf-8") != payload:
                return False, sp
    return True, target


def sync_herdr_config(hwf_home: Any = None, *, check_only: bool = False) -> tuple[bool, Path]:
    return _sync_herdr(hwf_home, local=False, check_only=check_only)

def sync_local_herdr_config(hwf_home: Any = None, *, check_only: bool = False) -> tuple[bool, Path]:
    return _sync_herdr(hwf_home, local=True, check_only=check_only)

def resolve_team_role(role_name: str, **kw: Any) -> dict[str, Any] | None:
    spec = (load_roles_optional(**kw) or {}).get("team", {}).get(role_name)
    return dict(spec) if isinstance(spec, Mapping) else None


def resolve_discuss_max_rounds(
    role: str = "discuss",
    *,
    direct_preset: str = "discuss",
    override: int | None = None,
    hwf_home: Any = None,
    **kw: Any,
) -> int:
    """解析建议讨论阶段汇报轮次上限（默认 5），热读 roles.yaml 与 roles.local.yaml。

    优先级：显式 override > roles.local.yaml（direct_agents.<preset> > team.<role>）
    > roles.yaml（direct_agents.<preset> > team.<role>）> DEFAULT_DISCUSS_MAX_ROUNDS。
    """
    if override is not None:
        return _parse_positive_int(override, "max_rounds")
    loaded = load_roles_with_sources(hwf_home, **kw)
    if loaded is None:
        return DEFAULT_DISCUSS_MAX_ROUNDS
    data, src = loaded
    if kw.get("include_local", True) and (
        direct_preset in (src.get("direct_agents") or ()) or role in (src.get("team") or ())
    ):
        eff_local = local_roles_path(hwf_home, path=kw.get("path"), local_path=kw.get("local_path"))
        if eff_local is not None and eff_local.is_file():
            try:
                local_raw = yaml.load(eff_local.read_text(encoding="utf-8"), Loader=_YAML_LOADER)
            except (OSError, yaml.YAMLError):
                local_raw = None
            if isinstance(local_raw, Mapping):
                for sec, key in (("direct_agents", direct_preset), ("team", role)):
                    sec_map = local_raw.get(sec)
                    spec = sec_map.get(key) if isinstance(sec_map, Mapping) else None
                    if isinstance(spec, Mapping) and spec.get("max_rounds") is not None:
                        return _parse_positive_int(spec.get("max_rounds"), f"{sec}.{key}.max_rounds")
    for sec, key in (("direct_agents", direct_preset), ("team", role)):
        spec = (data.get(sec) or {}).get(key)
        if isinstance(spec, Mapping) and spec.get("max_rounds") is not None:
            return _parse_positive_int(spec.get("max_rounds"), f"{sec}.{key}.max_rounds")
    return DEFAULT_DISCUSS_MAX_ROUNDS


_DEFAULT_DIRECT_AGENT: dict[str, Any] = {
    "tool": "agy",
    "model": "gemini-4-neon-xhigh",
    "thinking": "xhigh",
    "yolo": True,
    "description": "默认直连 Agent",
}


def resolve_direct_agents(**kw: Any) -> dict[str, dict[str, Any]]:
    """返回 roles.yaml 与 roles.local.yaml 合并后的全部直连 Agent 预设（未配置时提供内置 direct 默认）。"""
    data = load_roles_optional(**kw) or {}
    raw = data.get("direct_agents")
    out = {str(k): dict(v) for k, v in raw.items() if isinstance(v, Mapping)} if isinstance(raw, Mapping) else {}
    if not out:
        sched = data.get("team", {}).get("scheduler") if isinstance(data.get("team"), Mapping) else None
        fb = dict(_DEFAULT_DIRECT_AGENT)
        if isinstance(sched, Mapping) and _s(sched.get("tool")) and _s(sched.get("model")):
            fb.update({k: v for k, v in sched.items() if k in ("tool", "model", "thinking", "reasoning_effort", "yolo", "extra_args")})
        out["direct"] = fb
    return out


def resolve_direct_agent(agent_name: str = "", **kw: Any) -> tuple[str, dict[str, Any]] | None:
    """按名称解析直连 Agent 预设；agent_name 留空时优先取 direct，否则取首个已定义预设。"""
    agents = resolve_direct_agents(**kw)
    want = _s(agent_name)
    if not want:
        key = "direct" if "direct" in agents else next(iter(agents), "")
        return (key, dict(agents[key])) if key else None
    if want in agents:
        return want, dict(agents[want])
    lo = want.lower()
    for k, v in agents.items():
        if k.lower() == lo:
            return k, dict(v)
    return None


def compile_direct_agent(
    name: str, spec: Mapping[str, Any], *, cwd: str = "", repo: Any = None, hwf_home: Any = None,
) -> dict[str, Any]:
    """将直连 Agent 预设编译为 Herdr 交互终端启动参数（自动注入 agy trustedWorkspaces 与 queuedMessages）。"""
    comp = compile_team_profile(
        f"direct-{name}", spec, hwf_home=hwf_home, write_settings=True, settings_subdir="state",
    )
    args = prepare_agy_trusted_args(
        str(comp["kind"]), list(comp["args"]), cwd, Path(repo) if repo else (Path(cwd) if cwd else None),
    )
    return {"kind": str(comp["kind"]), "args": args}


def resolve_service_role(
    service_name: str, *, overrides: Any = None, defaults: Any = None, **kw: Any,
) -> dict[str, Any]:
    merged, data = dict(defaults or {}), load_roles_optional(**kw)
    for layer in ((data or {}).get("services", {}).get(service_name), overrides):
        if isinstance(layer, Mapping):
            merged.update({k: v for k, v in layer.items() if v is not None})
            normalize_aliases(merged, layer)
    if merged.get("tool"):
        merged["tool"] = _s(merged["tool"]).lower()
    return normalize_aliases(merged)


def headless_env(base_env: Any = None) -> dict[str, str]:
    return {**(os.environ if base_env is None else base_env), **HEADLESS_QUIET_ENV}


def build_headless_command(
    tool: str, *, model: str, thinking: str = "", prompt: str = "", prompt_file: Any = None,
    system_prompt: str = "", mode: str = "no_tools", cwd: Any = None,
    extra_args: Sequence[str] = (), bin_resolver: Callable[..., str] = find_executable,
) -> list[str]:
    _req((t := _s(tool).lower()) in HEADLESS_TOOLS and mode in _MODES, f"无头参数不支持：{t!r}/{mode!r}")
    base, t_fl, t_fmt, fixed, modes, cwd_fl, sys_fl, post, merge_sys = _H_SPECS[t]
    if prompt_file is not None and not prompt and not (t == "droid" and mode == "retrospect"):
        prompt = Path(prompt_file).read_text(encoding="utf-8")
    exe = bin_resolver("droid", DROID_FALLBACK_PATHS) if t == "droid" else base[0]
    cmd = [
        exe, *base[1:], _s(model), *([t_fl, t_fmt.format(th)] if (th := _s(thinking)) else []),
        *fixed, *modes[_MODES.index(mode)], *([cwd_fl, str(cwd)] if cwd is not None and cwd_fl else []),
        *([sys_fl, system_prompt] if system_prompt and sys_fl else []), *post, *(str(a) for a in extra_args),
    ]
    if t == "droid" and mode == "retrospect" and prompt_file is not None:
        return [*cmd, "-f", str(prompt_file)]
    final_prompt = f"{system_prompt}\n\n{prompt}" if (system_prompt and merge_sys) else prompt
    if t == "agy":
        return [*cmd, "-p", final_prompt]
    return [*cmd, final_prompt]


def _usage_tokens(u: Any) -> int:
    if not isinstance(u, dict):
        return 0
    if (tot := u.get("totalTokens") if u.get("totalTokens") is not None else u.get("total_tokens")) is not None:
        return int(tot or 0)
    return int(u.get("input_tokens") or u.get("inputTokens") or 0) + int(
        u.get("output_tokens") or u.get("outputTokens") or 0
    )


def _iter_jsonl(stdout: str, *, strict: bool, allow_blank: bool = True) -> list[Any]:
    out = []
    for line in (stdout or "").splitlines():
        if allow_blank and not line.strip():
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            ev = None
        if isinstance(ev, dict):
            out.append(ev)
        elif strict:
            return [*out, None]
    return out


def _blocks_text(c: Any) -> str:
    if not isinstance(c, list):
        return ""
    return "".join(i.get("text", "") for i in c if isinstance(i, dict) and i.get("type") == "text")


def _parse_omp_output(stdout: str, *, forbid_tools: bool) -> tuple[str | None, int, str | None]:
    reply, usage, last_stop = "", 0, None
    ok_stops = (None, "stop") if forbid_tools else (None, "stop", "toolUse", "tool_use")
    for ev in _iter_jsonl(stdout, strict=forbid_tools, allow_blank=not forbid_tools):
        et, msg = (ev.get("type"), ev.get("message")) if ev is not None else (None, None)
        if not isinstance(et, str) or (et == "turn_end" and not isinstance(msg, dict)):
            if forbid_tools:
                return None, 0, "invalid_event"
            continue
        if forbid_tools and et in ("tool_execution_start", "tool_execution_end"):
            return None, 0, "tool_used"
        if et == "turn_end":
            if (stop := msg.get("stopReason")) not in ok_stops:
                return None, 0, "interrupted_turn"
            last_stop, c = (stop if isinstance(stop, str) else None), msg.get("content")
            if forbid_tools:
                bad = not isinstance(c, list) or any(
                    not isinstance(i, dict) or not isinstance(i.get("type"), str)
                    or (i.get("type") == "text" and not isinstance(i.get("text"), str)) for i in c
                )
                if bad or any(i.get("type") in ("toolCall", "tool_use", "tool_call") for i in c):
                    return None, 0, ("invalid_event" if bad else "tool_used")
                reply = _blocks_text(c)
            elif stop in (None, "stop"):
                reply = _blocks_text(c) or reply
            usage = _usage_tokens(msg.get("usage")) or usage
        elif (not forbid_tools and et == "message_end" and isinstance(msg, dict)
              and msg.get("role") == "assistant" and msg.get("stopReason") in (None, "stop")):
            reply = _blocks_text(msg.get("content")) or reply
            usage = _usage_tokens(msg.get("usage")) or usage
    if not forbid_tools and last_stop in ("toolUse", "tool_use"):
        return None, usage, "interrupted_turn"
    return (reply.strip(), usage, None) if reply.strip() else (None, usage, "empty_response")


def _extract_used_tools(stdout: str) -> list[str]:
    names: list[str] = []
    for ev in _iter_jsonl(stdout, strict=False):
        et = _s(ev.get("type"))
        if et in ("tool_execution_start", "tool_execution_end", "tool_call", "tool_use"):
            if (nm := _s(ev.get("toolName") or ev.get("name"))) and nm not in names:
                names.append(nm)
        if et in ("item.started", "item.completed") and isinstance(it := ev.get("item"), dict):
            if it.get("type") in ("command_execution", "mcp_tool_call", "file_change", "web_search"):
                if (nm := _s(it.get("tool") or it.get("name") or it.get("type"))) and nm not in names:
                    names.append(nm)
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        content = ev.get("content") if isinstance(ev.get("content"), list) else msg.get("content")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") in ("toolCall", "tool_use", "tool_call"):
                    if (nm := _s(blk.get("name") or blk.get("toolName"))) and nm not in names:
                        names.append(nm)
    return names


def describe_headless_failure(
    tool: str, stdout: str, stderr: str = "", returncode: int = 0, parse_error: Any = None,
) -> str:
    stop = err = ev_t = ""
    for ev in _iter_jsonl(stdout, strict=False):
        ev_t = ev["type"] if isinstance(ev.get("type"), str) else ev_t
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        if isinstance(sr := (msg.get("stopReason") or ev.get("stopReason")), str) and sr:
            stop = sr
        em = msg.get("errorMessage") or ev.get("errorMessage") or ev.get("error")
        em = (em.get("message") or em.get("error")) if isinstance(em, dict) else em
        err = em.strip() if isinstance(em, str) and em.strip() else err
    used_tools = _extract_used_tools(stdout) if parse_error == "tool_used" else []
    tail = " ".join((stderr or "").strip().splitlines()[-3:]).strip()
    parts = [
        f"rc={returncode}", *([f"err={parse_error}"] if parse_error else []),
        *([f"tool={','.join(used_tools[:3])}"] if used_tools else []),
        *([f"stopReason={stop}" if stop else f"lastEvent={ev_t}"] if (stop or ev_t) else []),
        *([f"detail={err[:120]}"] if err else []), *([f"stderr={tail[:140]}"] if tail else []),
    ]
    return ", ".join(parts)[:280]


def parse_headless_output(
    tool: str, stdout: str, *, mode: str = "no_tools", forbid_tools: bool = False,
) -> tuple[str | None, int, str | None]:
    t, raw = _s(tool).lower(), (stdout or "").strip()
    if t in ("omp", "pi"):
        return _parse_omp_output(stdout, forbid_tools=forbid_tools)
    if t == "claude":
        if not raw:
            return None, 0, "empty_response"
        try:
            p = json.loads(raw)
        except ValueError:
            p = evs[-1] if (evs := _iter_jsonl(raw, strict=False)) else None
        if err := (
            "invalid_event" if not isinstance(p, dict) else "interrupted_turn" if p.get("is_error")
            else "tool_used" if (forbid_tools and int(p.get("num_turns") or 0) > 1) else None
        ):
            return None, 0, err
        u, txt = _usage_tokens(p.get("usage")), p.get("result")
        return (txt.strip(), u, None) if (isinstance(txt, str) and txt.strip()) else (None, u, "empty_response")
    _req(t in ("codex", "droid", "agy"), f"无头服务不支持解析工具 {t!r} 的输出")
    if t in ("droid", "agy") and (not raw or mode in ("readonly", "retrospect")):
        return (raw, 0, None) if raw else (None, 0, "empty_response")
    reply, usage = "", 0
    evs = _iter_jsonl(stdout if t == "codex" else raw, strict=forbid_tools)
    ctools = ("command_execution", "mcp_tool_call", "file_change", "web_search")
    agy_safe_steps = frozenset({"", "user_input", "system_message", "agent_response", "thinking", "thought"})
    for ev in evs:
        if ev is None:
            return None, 0, "invalid_event"
        et = str(ev.get("type") or "")
        ev_name = str(ev.get("event") or "")
        if ev.get("is_error") or et in ("error", "turn.failed") or ev_name == "error":
            return None, 0, "interrupted_turn"
        if t == "codex":
            if et in ("item.started", "item.completed") and isinstance(it := ev.get("item"), dict):
                if forbid_tools and it.get("type") in ctools:
                    return None, 0, "tool_used"
                if it.get("type") == "agent_message" and isinstance(it.get("text"), str):
                    reply = it["text"]
            elif et == "turn.completed":
                usage = _usage_tokens(ev.get("usage")) or usage
            continue
        # agy 新版 stream-json 事件格式：event=init / step_update / result
        if t == "agy" and ev_name:
            if ev_name == "step_update" and isinstance(su := ev.get("step_update"), dict):
                st_type = str(su.get("step_type") or "")
                if forbid_tools and st_type not in agy_safe_steps:
                    return None, 0, "tool_used"
                usage = _usage_tokens(su.get("usage")) or usage
            elif ev_name == "result" and isinstance(res := ev.get("result"), dict):
                status = str(res.get("status") or "").upper()
                if status and status != "SUCCESS":
                    return None, 0, "interrupted_turn"
                if forbid_tools and int(res.get("num_turns") or 1) > 1:
                    return None, 0, "tool_used"
                if isinstance(resp := res.get("response"), str):
                    reply = resp
                usage = _usage_tokens(res.get("usage")) or usage
            continue
        if forbid_tools and et in ("tool_call", "tool_use", "tool_result"):
            return None, 0, "tool_used"
        asst = et == "message" and ev.get("role") == "assistant"
        msg = ev.get("message") if et == "assistant" and isinstance(ev.get("message"), dict) else {}
        val = ev.get("finalText") or ev.get("result") or (ev.get("text") if asst else None)
        c = ev.get("content") if asst else msg.get("content")
        if isinstance(val, str):
            reply = val
        elif isinstance(c, list):
            if forbid_tools and any(isinstance(x, dict) and x.get("type") not in ("text", "thinking") for x in c):
                return None, 0, "tool_used"
            reply = _blocks_text(c) or reply
        usage = _usage_tokens(ev.get("usage")) or usage
    if not evs:
        fb = (raw, 0, None) if t != "codex" else (None, 0, "empty_response")
        return (None, 0, "invalid_event") if forbid_tools else fb
    return (reply.strip(), usage, None) if reply.strip() else (None, usage, "empty_response")


def _run_headless_single(
    cfg: Mapping[str, Any], *, prompt: str = "", prompt_file: Any = None, system_prompt: str = "",
    mode: str = "no_tools", forbid_tools: bool | None = None, cwd: Any = None,
    timeout_s: float | None = None, run: Any = None,
    extra_args: Sequence[str] = (), extra_env: Mapping[str, str] | None = None,
) -> tuple[str | None, int, str | None, str]:
    tool = _s(cfg.get("tool")) or "omp"
    eff_to = float(cfg.get("timeout_s") or 120 if timeout_s is None else timeout_s)
    merged_extra = [*(cfg.get("extra_args") or ()), *(str(a) for a in extra_args)]
    cmd = build_headless_command(
        tool, model=_s(cfg.get("model")), thinking=_s(cfg.get("thinking") or cfg.get("reasoning_effort")),
        prompt=prompt, prompt_file=prompt_file, system_prompt=system_prompt, mode=mode, cwd=cwd,
        extra_args=merged_extra,
    )
    eff_env = headless_env()
    if extra_env:
        eff_env.update({str(k): str(v) for k, v in extra_env.items()})
    try:
        proc = (subprocess.run if run is None else run)(
            cmd, capture_output=True, text=True, timeout=eff_to,
            cwd=str(cwd) if cwd is not None else None, env=eff_env, check=False,
        )
    except subprocess.TimeoutExpired:
        return None, 0, "timeout", f"timeout>{eff_to:g}s"
    except OSError as exc:
        return None, 0, "exec_error", str(exc)
    if proc.returncode != 0:
        return None, 0, "process_exit", describe_headless_failure(tool, proc.stdout, proc.stderr, proc.returncode)
    fb = (mode == "no_tools") if forbid_tools is None else forbid_tools
    text, usage, err = parse_headless_output(tool, proc.stdout, mode=mode, forbid_tools=fb)
    diag = describe_headless_failure(tool, proc.stdout, proc.stderr, proc.returncode, err) if err else ""
    return text, usage, err, diag


def service_fallback_chain(
    service_name: str, *, overrides: Any = None, defaults: Any = None, hwf_home: Any = None,
) -> list[dict[str, Any]]:
    """返回外围服务的主配置及可选 fallbacks 降级链（去重、规范化字段）。"""
    primary = resolve_service_role(service_name, overrides=overrides, defaults=defaults, hwf_home=hwf_home)
    chain: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(item: Mapping[str, Any]) -> None:
        t = _s(item.get("tool")).lower()
        m = _s(item.get("model"))
        th = _s(item.get("thinking") or item.get("reasoning_effort"))
        if not t or (t, m, th) in seen:
            return
        seen.add((t, m, th))
        entry = {k: v for k, v in item.items() if k != "fallbacks"}
        entry["tool"] = t
        normalize_aliases(entry)
        chain.append(entry)

    _add(primary)
    raw_fbs = primary.get("fallbacks")
    if isinstance(raw_fbs, list):
        for fb in raw_fbs:
            if isinstance(fb, Mapping):
                fb_item = {
                    **({"timeout_s": primary["timeout_s"]} if primary.get("timeout_s") is not None else {}),
                    **fb,
                }
                _add(fb_item)
    return chain


def run_headless_with_fallback(
    service_name: str, *, prompt: str = "", prompt_file: Any = None, system_prompt: str = "",
    mode: str = "no_tools", forbid_tools: bool | None = None, cwd: Any = None, overrides: Any = None,
    defaults: Any = None, hwf_home: Any = None, timeout_s: float | None = None, run: Any = None,
) -> tuple[str | None, int, str | None, str, dict[str, Any], list[dict[str, Any]]]:
    """按主配置与 fallbacks 顺序尝试无头推理，遇到认证/超时/退出失败自动降级下一项。"""
    chain = service_fallback_chain(service_name, overrides=overrides, defaults=defaults, hwf_home=hwf_home)
    if not chain:
        return None, 0, "exec_error", "empty service config", {}, []
    attempts: list[dict[str, Any]] = []
    last_err: str | None = None
    last_diag = ""
    last_cfg = chain[0]
    for idx, cand in enumerate(chain):
        eff_to = float(cand.get("timeout_s") or timeout_s or 120) if timeout_s is None else timeout_s
        text, usage, err, diag = _run_headless_single(
            cand, prompt=prompt, prompt_file=prompt_file, system_prompt=system_prompt,
            mode=mode, forbid_tools=forbid_tools, cwd=cwd, timeout_s=eff_to, run=run,
        )
        attempts.append({
            "index": idx,
            "tool": cand.get("tool", ""),
            "model": cand.get("model", ""),
            "thinking": cand.get("thinking", ""),
            "ok": not err and bool(text),
            "error": err or ("" if text else "empty_response"),
            "diag": diag[:180],
        })
        last_cfg, last_err, last_diag = cand, err, diag
        if not err and text:
            return text, usage, None, "", cand, attempts
    summary_diag = " | ".join(
        f"{a['tool']}/{a['model']}:{a['error']}({a['diag']})" for a in attempts
    )[:400]
    return None, 0, last_err or "empty_response", summary_diag or last_diag, last_cfg, attempts


def run_headless(
    service_name: str, *, prompt: str = "", prompt_file: Any = None, system_prompt: str = "",
    mode: str = "no_tools", forbid_tools: bool | None = None, cwd: Any = None, overrides: Any = None,
    defaults: Any = None, hwf_home: Any = None, timeout_s: float | None = None, run: Any = None,
    extra_args: Sequence[str] = (), extra_env: Mapping[str, str] | None = None,
) -> tuple[str | None, int, str | None, str]:
    cfg = resolve_service_role(service_name, overrides=overrides, defaults=defaults, hwf_home=hwf_home)
    return _run_headless_single(
        cfg, prompt=prompt, prompt_file=prompt_file, system_prompt=system_prompt,
        mode=mode, forbid_tools=forbid_tools, cwd=cwd, timeout_s=timeout_s, run=run,
        extra_args=extra_args, extra_env=extra_env,
    )


def format_roles_table(hwf_home: Any = None) -> str:
    loaded = load_roles_with_sources(hwf_home, include_local=True)
    _req(loaded is not None, f"找不到角色配置文件：{roles_path(hwf_home)}")
    data, src = loaded  # type: ignore[misc]
    home, hdr = (Path(hwf_home) if hwf_home is not None else HWF_HOME), [f"默认配置文件：{roles_path(hwf_home)}"]
    if (lcfg := local_roles_path(hwf_home)) is not None:
        cnt = len(src["team"]) + len(src["services"]) + len(src.get("direct_agents") or ())
        st = "未创建" if not lcfg.is_file() else (f"已生效，覆盖 {cnt} 个角色" if cnt else "已创建")
        hdr.append(f"本机覆盖文件：{lcfg}（{st}）")
    t_rows = [
        f"  {n:<12} [{'local  ' if n in src['team'] else 'default'}] tool={c['kind']:<6} "
        f"model={(_s(s.get('model')) or '(跟随)'):<22} args={' '.join(c['args'])}"
        for n, s in data["team"].items()
        for c in (compile_team_profile(n, s, hwf_home=home, write_settings=False, settings_subdir="state"),)
    ]
    s_rows = [
        f"  {n:<12} [{'local  ' if n in src['services'] else 'default'}] "
        f"tool={s['tool']:<8} model={_s(s.get('model')):<22}"
        for n, s in data["services"].items()
    ]
    d_rows = [
        f"  {n:<12} [{'local  ' if n in (src.get('direct_agents') or ()) else 'default'}] tool={c['kind']:<6} "
        f"model={(_s(s.get('model')) or '(默认)'):<22} args={' '.join(c['args'])}"
        + (f" max_rounds={s['max_rounds']}" if s.get("max_rounds") is not None else "")
        for n, s in (data.get("direct_agents") or {}).items()
        for c in (compile_team_profile(f"direct-{n}", s, hwf_home=home, write_settings=False, settings_subdir="state"),)
    ]
    return "\n".join([
        *hdr, "", "[交付团队 team]", *t_rows, "", "[外围服务 services]", *s_rows,
        *(["", "[直连代理 direct_agents]", *d_rows] if d_rows else []),
    ])


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--home", type=Path, default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    [sub.add_parser(n) for n in ("show", "sync", "check")]
    args = ap.parse_args(argv)
    home = args.home or HWF_HOME
    try:
        if args.cmd == "show":
            print(format_roles_table(args.home))
        elif args.cmd == "sync":
            for lbl, fn in (("团队默认", sync_herdr_config), ("本机生效", sync_local_herdr_config)):
                chg, tgt = fn(home, check_only=False)
                print(f"[{'已更新' if chg else '已是最新'}] {tgt}（{lbl}）")
        else:
            ok, tgt = sync_herdr_config(home, check_only=True)
            _req(ok, f"[未同步] {tgt} != {roles_path(home)}")
            print(f"[已同步] {roles_path(home)} -> {tgt}")
            if (lcfg := local_roles_path(home)) is not None and lcfg.is_file():
                load_roles(home, include_local=True)
                lok, ltgt = sync_local_herdr_config(home, check_only=True)
                print(f"[{'已同步' if lok else '提示'}] {lcfg} -> {ltgt}")
        return 0
    except (RoleConfigError, OSError, ValueError) as exc:
        print(f"role_config failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

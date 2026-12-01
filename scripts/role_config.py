#!/usr/bin/env python3
"""统一角色配置加载、参数翻译、无头调用适配与 herdr 配置同步工具。

配置层级：
    - 团队默认（入库）：~/.hwf/roles.yaml（支持环境变量 HWF_ROLES_CONFIG 整文件替换）
    - 本机个人覆盖（不入库）：~/.hwf/roles.local.yaml（只需写要改的角色；换 tool 整条替换，同 tool 逐字段覆盖）

用法：
    python3 ~/.hwf/scripts/role_config.py show    # 展示全部角色最终生效配置与来源（default / local）
    python3 ~/.hwf/scripts/role_config.py sync    # 同步入库 herdr/config.yaml 与本机不入库 herdr/config.local.yaml
    python3 ~/.hwf/scripts/role_config.py check   # 校验 roles.yaml / roles.local.yaml 合法性与入库同步状态
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Callable, Mapping, Optional, Sequence

import yaml

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
ROLES_FILENAME = "roles.yaml"
LOCAL_ROLES_FILENAME = "roles.local.yaml"
_LOCAL_TOP_KEYS = frozenset({"default_profile", "team", "services"})
TEAM_TOOLS = frozenset({"codex", "agy", "omp", "claude", "droid", "pi"})
HEADLESS_TOOLS = frozenset({"omp", "droid", "codex", "agy", "claude"})
SERVICE_TOOLS = HEADLESS_TOOLS | frozenset({"typesafe"})
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max", "auto")
DROID_FALLBACK_PATHS = (Path.home() / ".local" / "bin" / "droid",)

# 按 (base_path, local_path) -> (base_sig, local_sig, parsed_data, local_sources) 做进程内缓存，
# 修改 roles.yaml 或增删改 roles.local.yaml 后均免重启自动刷新。
_ROLES_CACHE: dict[
    tuple[Path, Optional[Path]],
    tuple[tuple[int, int], Optional[tuple[int, int]], dict[str, Any], dict[str, set[str]]],
] = {}


class RoleConfigError(RuntimeError):
    """角色配置文件结构错误、工具不支持或同步校验失败。"""


def clear_cache() -> None:
    """清空进程内缓存（供单测在极短时间改写同一文件时使用）。"""
    _ROLES_CACHE.clear()


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _expand_hwf_path(raw: str, hwf_home: Path) -> str:
    """展开路径；以 ~/.hwf/ 开头时绑定到传入的 hwf_home，保证跨机器与临时目录单测一致。"""
    text = raw.strip()
    if text == "~/.hwf":
        return str(hwf_home)
    if text.startswith("~/.hwf/"):
        return str(hwf_home / text[len("~/.hwf/") :])
    return os.path.expanduser(text)


def _format_hwf_path(raw: str, hwf_home: Path, *, portable: bool) -> str:
    """格式化写入配置的路径。

    portable=True 时保留 ~/.hwf/... 形式（不写入当前用户的绝对 HOME 路径），
    确保入库的 herdr/config.yaml 在不同电脑与 GitLab CI 容器路径下完全一致；
    portable=False 时展开为当前 hwf_home 下的绝对路径供运行时直接传给子进程。
    """
    text = raw.strip()
    if not portable:
        return _expand_hwf_path(text, hwf_home)
    if text == "~/.hwf" or text.startswith("~/.hwf/"):
        return text
    try:
        rel = Path(text).resolve().relative_to(hwf_home.resolve())
        return f"~/.hwf/{rel.as_posix()}" if rel.as_posix() != "." else "~/.hwf"
    except ValueError:
        return text


def roles_path(hwf_home: Optional[Path] = None, *, path: Optional[Path] = None) -> Path:
    if path is not None:
        return Path(path)
    if hwf_home is not None:
        return Path(hwf_home) / ROLES_FILENAME
    env_override = os.environ.get("HWF_ROLES_CONFIG", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    return HWF_HOME / ROLES_FILENAME


def local_roles_path(
    hwf_home: Optional[Path] = None,
    *,
    path: Optional[Path] = None,
    local_path: Optional[Path] = None,
) -> Optional[Path]:
    """返回本机个人覆盖文件路径（~/.hwf/roles.local.yaml）；显式指定单文件路径或环境变量整文件替换时返回 None。"""
    if local_path is not None:
        return Path(local_path)
    if path is not None:
        return None
    if hwf_home is not None:
        return Path(hwf_home) / LOCAL_ROLES_FILENAME
    if os.environ.get("HWF_ROLES_CONFIG", "").strip():
        return None
    return HWF_HOME / LOCAL_ROLES_FILENAME


def find_executable(name: str, fallbacks: Sequence[Path] = ()) -> str:
    found = shutil.which(name)
    if found:
        return found
    for candidate in fallbacks:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return name


def validate_roles_data(data: Any) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        raise RoleConfigError("roles.yaml 顶层必须是 YAML 映射对象")
    team = data.get("team")
    services = data.get("services")
    if team is not None and not isinstance(team, Mapping):
        raise RoleConfigError("roles.yaml 的 team 必须是对象")
    if services is not None and not isinstance(services, Mapping):
        raise RoleConfigError("roles.yaml 的 services 必须是对象")

    clean_team: dict[str, dict[str, Any]] = {}
    for role_name, raw_spec in (team or {}).items():
        if not isinstance(raw_spec, Mapping):
            raise RoleConfigError(f"team.{role_name} 必须是对象")
        tool = _clean_str(raw_spec.get("tool")).lower()
        if tool not in TEAM_TOOLS:
            raise RoleConfigError(f"team.{role_name} 的 tool={tool!r} 不支持，可选：{', '.join(sorted(TEAM_TOOLS))}")
        model = _clean_str(raw_spec.get("model"))
        settings_file = _clean_str(raw_spec.get("settings_file"))
        if str(role_name) != "scheduler" and not model and not settings_file:
            raise RoleConfigError(f"team.{role_name} 缺少必填字段 model")
        clean_team[str(role_name)] = dict(raw_spec)
        clean_team[str(role_name)]["tool"] = tool

    clean_services: dict[str, dict[str, Any]] = {}
    for svc_name, raw_spec in (services or {}).items():
        if not isinstance(raw_spec, Mapping):
            raise RoleConfigError(f"services.{svc_name} 必须是对象")
        tool = _clean_str(raw_spec.get("tool")).lower()
        if tool not in SERVICE_TOOLS:
            raise RoleConfigError(
                f"services.{svc_name} 的 tool={tool!r} 不支持，可选：{', '.join(sorted(SERVICE_TOOLS))}"
            )
        if not _clean_str(raw_spec.get("model")):
            raise RoleConfigError(f"services.{svc_name} 缺少必填字段 model")
        clean_services[str(svc_name)] = dict(raw_spec)
        clean_services[str(svc_name)]["tool"] = tool

    default_profile = _clean_str(data.get("default_profile")) or "scheduler"
    if clean_team and default_profile not in clean_team:
        raise RoleConfigError(f"default_profile={default_profile!r} 不在 team 角色列表中")

    return {
        "default_profile": default_profile,
        "team": clean_team,
        "services": clean_services,
    }


def _merge_role_entry(base_spec: Optional[Mapping[str, Any]], local_spec: Mapping[str, Any]) -> dict[str, Any]:
    """合并单条角色配置：换了 tool（或新增角色）整条替换，防止旧工具专属参数串入；同 tool 或省略 tool 时逐字段覆盖。"""
    base_tool = _clean_str(base_spec.get("tool")).lower() if isinstance(base_spec, Mapping) else ""
    local_tool = _clean_str(local_spec.get("tool")).lower()
    if not isinstance(base_spec, Mapping) or (local_tool and local_tool != base_tool):
        return dict(local_spec)

    merged = dict(base_spec)
    # 清理成对别名字段，防止本地只改 thinking/timeout_s 时被默认里的旧别名盖回。
    if "thinking" in local_spec and "reasoning_effort" not in local_spec:
        merged.pop("reasoning_effort", None)
    elif "reasoning_effort" in local_spec and "thinking" not in local_spec:
        merged.pop("thinking", None)
    if "timeout_s" in local_spec and "model_timeout_s" not in local_spec:
        merged.pop("model_timeout_s", None)
    elif "model_timeout_s" in local_spec and "timeout_s" not in local_spec:
        merged.pop("timeout_s", None)
    merged.update(local_spec)
    return merged


def merge_roles_data(base_raw: Any, local_raw: Any) -> tuple[dict[str, Any], dict[str, set[str]]]:
    """将 roles.local.yaml 合并到 roles.yaml 上并做完整校验，同时返回被本地覆盖的角色集合。"""
    if not isinstance(base_raw, Mapping):
        validate_roles_data(base_raw)
        raise RoleConfigError("roles.yaml 顶层必须是 YAML 映射对象")
    if local_raw is None:
        return validate_roles_data(base_raw), {"team": set(), "services": set()}
    if not isinstance(local_raw, Mapping):
        raise RoleConfigError("roles.local.yaml 顶层必须是 YAML 映射对象")

    unknown = sorted(str(k) for k in local_raw.keys() if str(k) not in _LOCAL_TOP_KEYS)
    if unknown:
        raise RoleConfigError(
            f"roles.local.yaml 包含未知顶层字段：{', '.join(unknown)}（仅支持 default_profile / team / services）"
        )

    base_team = base_raw.get("team")
    base_services = base_raw.get("services")
    if base_team is not None and not isinstance(base_team, Mapping):
        raise RoleConfigError("roles.yaml 的 team 必须是对象")
    if base_services is not None and not isinstance(base_services, Mapping):
        raise RoleConfigError("roles.yaml 的 services 必须是对象")

    local_team = local_raw.get("team")
    local_services = local_raw.get("services")
    if local_team is not None and not isinstance(local_team, Mapping):
        raise RoleConfigError("roles.local.yaml 的 team 必须是对象")
    if local_services is not None and not isinstance(local_services, Mapping):
        raise RoleConfigError("roles.local.yaml 的 services 必须是对象")

    merged_team: dict[str, Any] = {str(k): v for k, v in (base_team or {}).items()}
    merged_services: dict[str, Any] = {str(k): v for k, v in (base_services or {}).items()}
    local_sources: dict[str, set[str]] = {"team": set(), "services": set()}

    for role_name, raw_spec in (local_team or {}).items():
        if not isinstance(raw_spec, Mapping):
            raise RoleConfigError(f"roles.local.yaml 的 team.{role_name} 必须是对象")
        key = str(role_name)
        merged_team[key] = _merge_role_entry(
            merged_team.get(key) if isinstance(merged_team.get(key), Mapping) else None,
            raw_spec,
        )
        local_sources["team"].add(key)

    for svc_name, raw_spec in (local_services or {}).items():
        if not isinstance(raw_spec, Mapping):
            raise RoleConfigError(f"roles.local.yaml 的 services.{svc_name} 必须是对象")
        key = str(svc_name)
        merged_services[key] = _merge_role_entry(
            merged_services.get(key) if isinstance(merged_services.get(key), Mapping) else None,
            raw_spec,
        )
        local_sources["services"].add(key)

    default_profile = _clean_str(local_raw.get("default_profile")) or base_raw.get("default_profile")
    validated = validate_roles_data(
        {
            "default_profile": default_profile,
            "team": merged_team,
            "services": merged_services,
        }
    )
    return validated, local_sources


def _file_sig(file_path: Optional[Path]) -> Optional[tuple[int, int]]:
    if file_path is None:
        return None
    try:
        st = file_path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def load_roles_with_sources(
    hwf_home: Optional[Path] = None,
    *,
    path: Optional[Path] = None,
    include_local: bool = True,
    local_path: Optional[Path] = None,
) -> Optional[tuple[dict[str, Any], dict[str, set[str]]]]:
    """按文件 mtime 热读 roles.yaml（及可选本机 roles.local.yaml），同时返回本地覆盖来源集合。"""
    cfg_path = roles_path(hwf_home, path=path)
    base_sig = _file_sig(cfg_path)
    if base_sig is None:
        return None

    eff_local_path = local_roles_path(hwf_home, path=path, local_path=local_path) if include_local else None
    local_sig = _file_sig(eff_local_path)
    cache_key = (cfg_path, eff_local_path)
    cached = _ROLES_CACHE.get(cache_key)
    if cached is not None and cached[0] == base_sig and cached[1] == local_sig:
        return cached[2], cached[3]

    try:
        base_raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise RoleConfigError(f"读取 {cfg_path} 失败：{exc}") from exc

    local_raw: Any = None
    if eff_local_path is not None and local_sig is not None:
        try:
            local_raw = yaml.safe_load(eff_local_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise RoleConfigError(f"读取 {eff_local_path} 失败：{exc}") from exc

    parsed, sources = merge_roles_data(base_raw, local_raw)
    _ROLES_CACHE[cache_key] = (base_sig, local_sig, parsed, sources)
    return parsed, sources


def load_roles_optional(
    hwf_home: Optional[Path] = None,
    *,
    path: Optional[Path] = None,
    include_local: bool = True,
) -> Optional[dict[str, Any]]:
    """按文件 mtime 热读 roles.yaml（默认合并本机 roles.local.yaml）；主文件不存在时返回 None。"""
    loaded = load_roles_with_sources(hwf_home, path=path, include_local=include_local)
    return loaded[0] if loaded is not None else None


def load_roles(
    hwf_home: Optional[Path] = None,
    *,
    path: Optional[Path] = None,
    include_local: bool = True,
) -> dict[str, Any]:
    cfg_path = roles_path(hwf_home, path=path)
    parsed = load_roles_optional(hwf_home, path=path, include_local=include_local)
    if parsed is None:
        raise RoleConfigError(f"找不到角色配置文件：{cfg_path}")
    return parsed


# ---------- 交付团队角色编译（roles.yaml -> herdr profile） ----------


def _droid_settings_payload(model: str, thinking: str) -> str:
    session_cfg: dict[str, str] = {}
    if model:
        session_cfg["model"] = model
    if thinking:
        session_cfg["reasoningEffort"] = thinking
    return json.dumps({"sessionDefaultSettings": session_cfg}, ensure_ascii=False, indent=2) + "\n"


def _managed_droid_settings_path(role_name: str, hwf_home: Path, *, settings_subdir: str = "herdr") -> Path:
    return hwf_home / settings_subdir / f"droid-{role_name}.json"


def compile_team_profile(
    name: str,
    spec: Mapping[str, Any],
    *,
    hwf_home: Optional[Path] = None,
    write_settings: bool = False,
    portable: bool = False,
    settings_subdir: str = "herdr",
) -> dict[str, Any]:
    """把单条 team 角色定义翻译成 Herdr 可直接启动的 {kind, args}。"""
    home = Path(hwf_home) if hwf_home is not None else HWF_HOME
    tool = _clean_str(spec.get("tool")).lower()
    if tool not in TEAM_TOOLS:
        raise RoleConfigError(f"角色 {name} 的工具 {tool!r} 不支持")

    model = _clean_str(spec.get("model"))
    thinking = _clean_str(spec.get("thinking")) or _clean_str(spec.get("reasoning_effort"))
    yolo = bool(spec.get("yolo", True))
    compact_raw = spec.get("auto_compact_tokens")
    compact = int(compact_raw) if compact_raw not in (None, "") else None
    omp_config = _clean_str(spec.get("omp_config"))
    settings_file = _clean_str(spec.get("settings_file"))
    extra_args = [str(a) for a in (spec.get("extra_args") or [])]

    args: list[str] = []
    if tool == "codex":
        if model:
            args.extend(["-m", model])
        if thinking:
            args.extend(["-c", f"model_reasoning_effort={thinking}"])
        if compact is not None:
            args.extend(["-c", f"model_auto_compact_token_limit={compact}"])
        if yolo:
            args.append("--dangerously-bypass-approvals-and-sandbox")
    elif tool == "agy":
        if model:
            args.extend(["--model", model])
        if thinking:
            args.extend(["--effort", thinking])
        if yolo:
            args.append("--dangerously-skip-permissions")
    elif tool == "omp":
        if omp_config:
            args.extend(["--config", _format_hwf_path(omp_config, home, portable=portable)])
        if model:
            args.extend(["--model", model])
        if thinking:
            args.extend(["--thinking", thinking])
        if yolo:
            args.extend(["--approval-mode", "yolo"])
    elif tool == "claude":
        if model:
            args.extend(["--model", model])
        if thinking:
            args.extend(["--effort", thinking])
        if compact is not None:
            args.extend(["--autocompact", str(compact)])
        if yolo:
            args.append("--dangerously-skip-permissions")
    elif tool == "droid":
        # 交互式 droid 没有 --model 参数，统一落到 --settings JSON 的 sessionDefaultSettings。
        settings_arg: Optional[str] = None
        if settings_file:
            settings_arg = _format_hwf_path(settings_file, home, portable=portable)
        elif model or thinking:
            resolved_settings = _managed_droid_settings_path(name, home, settings_subdir=settings_subdir)
            if write_settings:
                payload = _droid_settings_payload(model, thinking)
                resolved_settings.parent.mkdir(parents=True, exist_ok=True)
                if not resolved_settings.is_file() or resolved_settings.read_text(encoding="utf-8") != payload:
                    resolved_settings.write_text(payload, encoding="utf-8")
            settings_arg = f"~/.hwf/{settings_subdir}/droid-{name}.json" if portable else str(resolved_settings)
        if settings_arg is not None:
            args.extend(["--settings", settings_arg])
        if yolo:
            args.extend(["--auto", "high"])
    elif tool == "pi":
        if model:
            args.extend(["--model", model])
        if thinking:
            args.extend(["--thinking", thinking])

    args.extend(extra_args)
    return {"kind": tool, "args": args}


def prepare_agy_trusted_args(
    kind: str,
    args: Sequence[str],
    cwd: str,
    repo: Optional[Path] = None,
) -> list[str]:
    """为 agy 注入会话级 trustedWorkspaces，避免新仓库或 worktree 卡在启动信任弹窗。"""
    out = list(args)
    if kind != "agy":
        return out
    if any(a == "--settings" or a.startswith("--settings=") for a in out):
        return out
    candidates: list[str] = []
    for raw in (
        cwd,
        os.path.realpath(cwd) if cwd else "",
        str(repo) if repo else "",
        os.path.realpath(str(repo)) if repo else "",
    ):
        if raw and raw not in candidates:
            candidates.append(raw)
    if candidates:
        out.extend(
            [
                "--settings",
                json.dumps({"trustedWorkspaces": candidates}, ensure_ascii=False, separators=(",", ":")),
            ]
        )
    return out


def compile_herdr_config(
    roles_data: Mapping[str, Any],
    *,
    hwf_home: Optional[Path] = None,
    write_settings: bool = False,
    portable: bool = False,
    settings_subdir: str = "herdr",
) -> dict[str, Any]:
    validated = validate_roles_data(roles_data)
    profiles: dict[str, dict[str, Any]] = {}
    for role_name, spec in validated["team"].items():
        profiles[role_name] = compile_team_profile(
            role_name,
            spec,
            hwf_home=hwf_home,
            write_settings=write_settings,
            portable=portable,
            settings_subdir=settings_subdir,
        )
    return {
        "profiles": profiles,
        "default_profile": validated["default_profile"],
    }


def render_herdr_config_yaml(
    roles_data: Mapping[str, Any],
    *,
    hwf_home: Optional[Path] = None,
    write_settings: bool = False,
    portable: bool = True,
    settings_subdir: str = "herdr",
    header_lines: Optional[Sequence[str]] = None,
) -> str:
    compiled = compile_herdr_config(
        roles_data,
        hwf_home=hwf_home,
        write_settings=write_settings,
        portable=portable,
        settings_subdir=settings_subdir,
    )
    lines = list(
        header_lines
        or (
            "# 本文件由 ~/.hwf/roles.yaml 自动生成，请勿直接手工修改。",
            "# 调整任何角色的工具、模型或思考强度，请编辑 ~/.hwf/roles.yaml 后运行：",
            "#   python3 ~/.hwf/scripts/role_config.py sync",
        )
    )
    lines.append("profiles:")
    for name, entry in compiled["profiles"].items():
        args_literal = json.dumps(entry["args"], ensure_ascii=False)
        lines.append(f"  {name}:")
        lines.append(f"    kind: {entry['kind']}")
        lines.append(f"    args: {args_literal}")
    lines.append(f"default_profile: {compiled['default_profile']}")
    return "\n".join(lines) + "\n"


def _sync_herdr_target(
    home: Path,
    *,
    include_local: bool,
    target: Path,
    portable: bool,
    settings_subdir: str,
    header_lines: Optional[Sequence[str]] = None,
    check_only: bool = False,
) -> tuple[bool, Path]:
    roles_data = load_roles(home, include_local=include_local)
    expected = render_herdr_config_yaml(
        roles_data,
        hwf_home=home,
        write_settings=not check_only,
        portable=portable,
        settings_subdir=settings_subdir,
        header_lines=header_lines,
    )

    if check_only:
        if not target.is_file() or target.read_text(encoding="utf-8") != expected:
            return False, target
        # 同时核对托管 droid-<role>.json 是否同步
        for role_name, spec in roles_data["team"].items():
            if spec.get("tool") == "droid" and not _clean_str(spec.get("settings_file")):
                model = _clean_str(spec.get("model"))
                thinking = _clean_str(spec.get("thinking")) or _clean_str(spec.get("reasoning_effort"))
                if model or thinking:
                    settings_path = _managed_droid_settings_path(
                        role_name, home, settings_subdir=settings_subdir
                    )
                    expected_json = _droid_settings_payload(model, thinking)
                    if not settings_path.is_file() or settings_path.read_text(encoding="utf-8") != expected_json:
                        return False, settings_path
        return True, target

    target.parent.mkdir(parents=True, exist_ok=True)
    current = target.read_text(encoding="utf-8") if target.is_file() else None
    if current == expected:
        return False, target
    tmp = target.with_suffix(".yaml.tmp")
    tmp.write_text(expected, encoding="utf-8")
    tmp.replace(target)
    return True, target


def sync_herdr_config(hwf_home: Optional[Path] = None, *, check_only: bool = False) -> tuple[bool, Path]:
    """同步入库默认配置 roles.yaml 到入库 herdr/config.yaml（不混入本机 roles.local.yaml）。

    check_only=True 时返回 (是否完全同步, target_path)，不写文件；
    check_only=False 时返回 (文件是否发生改动, target_path)。
    """
    home = Path(hwf_home) if hwf_home is not None else HWF_HOME
    return _sync_herdr_target(
        home,
        include_local=False,
        target=home / "herdr" / "config.yaml",
        portable=True,
        settings_subdir="herdr",
        check_only=check_only,
    )


def sync_local_herdr_config(hwf_home: Optional[Path] = None, *, check_only: bool = False) -> tuple[bool, Path]:
    """同步合并配置（roles.yaml + 本机 roles.local.yaml）到不入库的 herdr/config.local.yaml。

    本机托管 droid-<role>.json 落到不入库的 state/ 目录，避免污染仓库中的 herdr/ 目录。
    """
    home = Path(hwf_home) if hwf_home is not None else HWF_HOME
    return _sync_herdr_target(
        home,
        include_local=True,
        target=home / "herdr" / "config.local.yaml",
        portable=False,
        settings_subdir="state",
        header_lines=(
            "# 本文件由 ~/.hwf/roles.yaml 与本机 ~/.hwf/roles.local.yaml 合并自动生成（不入库）。",
            "# 调整个人模型或工具请编辑 ~/.hwf/roles.local.yaml；改动 scheduler 后运行：",
            "#   python3 ~/.hwf/scripts/role_config.py sync",
        ),
        check_only=check_only,
    )


# ---------- 运行时角色查询（热读 roles.yaml + 覆盖优先级） ----------


def resolve_team_role(
    role_name: str,
    *,
    hwf_home: Optional[Path] = None,
    path: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    data = load_roles_optional(hwf_home, path=path)
    if not data:
        return None
    spec = data.get("team", {}).get(role_name)
    return dict(spec) if isinstance(spec, Mapping) else None


def resolve_service_role(
    service_name: str,
    *,
    overrides: Optional[Mapping[str, Any]] = None,
    defaults: Optional[Mapping[str, Any]] = None,
    hwf_home: Optional[Path] = None,
    path: Optional[Path] = None,
) -> dict[str, Any]:
    """合并外围服务配置：代码默认值 < roles.yaml（热读） < 显式本地/单测覆盖。"""
    merged: dict[str, Any] = dict(defaults or {})

    data = load_roles_optional(hwf_home, path=path)
    role_entry = (data or {}).get("services", {}).get(service_name)
    if isinstance(role_entry, Mapping):
        for key, value in role_entry.items():
            if value is not None:
                merged[key] = value
        # 同步别名字段，避免调用方读到旧默认值
        if "thinking" in role_entry and role_entry["thinking"] is not None:
            merged["reasoning_effort"] = role_entry["thinking"]
        if "timeout_s" in role_entry and role_entry["timeout_s"] is not None:
            merged["model_timeout_s"] = role_entry["timeout_s"]

    if overrides:
        for key, value in overrides.items():
            if value is not None:
                merged[key] = value
        if overrides.get("reasoning_effort") is not None and overrides.get("thinking") is None:
            merged["thinking"] = overrides["reasoning_effort"]
        elif overrides.get("thinking") is not None and overrides.get("reasoning_effort") is None:
            merged["reasoning_effort"] = overrides["thinking"]
        if overrides.get("model_timeout_s") is not None and overrides.get("timeout_s") is None:
            merged["timeout_s"] = overrides["model_timeout_s"]
        elif overrides.get("timeout_s") is not None and overrides.get("model_timeout_s") is None:
            merged["model_timeout_s"] = overrides["timeout_s"]

    if merged.get("tool"):
        merged["tool"] = _clean_str(merged["tool"]).lower()
    if merged.get("thinking") and not merged.get("reasoning_effort"):
        merged["reasoning_effort"] = merged["thinking"]
    elif merged.get("reasoning_effort") and not merged.get("thinking"):
        merged["thinking"] = merged["reasoning_effort"]
    if merged.get("timeout_s") and not merged.get("model_timeout_s"):
        merged["model_timeout_s"] = merged["timeout_s"]
    elif merged.get("model_timeout_s") and not merged.get("timeout_s"):
        merged["timeout_s"] = merged["model_timeout_s"]
    return merged


# ---------- 无头后台推理统一适配器（secretary / proactive / retrospect） ----------


def _merge_system_and_user_prompt(system_prompt: str, prompt: str) -> str:
    if not system_prompt:
        return prompt
    return f"{system_prompt}\n\n{prompt}"


def build_headless_command(
    tool: str,
    *,
    model: str,
    thinking: str = "",
    prompt: str = "",
    prompt_file: Optional[Path] = None,
    system_prompt: str = "",
    mode: str = "no_tools",
    cwd: Optional[Path] = None,
    extra_args: Sequence[str] = (),
    bin_resolver: Callable[[str, Sequence[Path]], str] = find_executable,
) -> list[str]:
    """按 tool 与运行模式构建无头命令行参数。

    mode:
      - "no_tools"：纯文本推理（秘书意图分类、主动接活规则分诊），严禁调用任何工具。
      - "readonly"：只读代码检索分析（主动接活 auto 档），绝不允许改文件。
      - "retrospect"：周期复盘深度只读分析（支持 prompt_file，默认沿用 droid exec 只读模式）。
    """
    norm_tool = _clean_str(tool).lower()
    if norm_tool not in HEADLESS_TOOLS:
        raise RoleConfigError(f"无头服务不支持工具 {norm_tool!r}，可选：{', '.join(sorted(HEADLESS_TOOLS))}")
    if mode not in ("no_tools", "readonly", "retrospect"):
        raise RoleConfigError(f"不支持的无头调用模式：{mode!r}")

    norm_model = _clean_str(model)
    norm_thinking = _clean_str(thinking)
    extra = [str(a) for a in extra_args]

    if prompt_file is not None and not prompt and not (norm_tool == "droid" and mode == "retrospect"):
        prompt = Path(prompt_file).read_text(encoding="utf-8")

    if norm_tool == "omp":
        cmd = ["omp", "-p", "--model", norm_model]
        if norm_thinking:
            cmd.extend(["--thinking", norm_thinking])
        cmd.extend(["--no-session", "--mode", "json"])
        if mode == "no_tools":
            # omp 在 --no-tools 下会返回空响应，沿用 --tools read 并由解析器拦截任何实际工具调用。
            cmd.extend(["--tools", "read"])
        else:
            # omp headless 会话可用的只读内置工具为 read/grep/glob（ls 未知、find 不可用，传错会直接退出码 2）。
            cmd.extend(["--tools", "read,grep,glob"])
        if mode in ("no_tools", "readonly"):
            cmd.extend(["--no-context-files", "--no-skills", "--no-rules", "--no-extensions", "--no-lsp"])
        if system_prompt:
            cmd.extend(["--system-prompt", system_prompt])
        cmd.extend(extra)
        cmd.append(prompt)
        return cmd

    if norm_tool == "droid":
        droid_bin = bin_resolver("droid", DROID_FALLBACK_PATHS)
        cmd = [droid_bin, "exec", "-m", norm_model]
        if norm_thinking:
            cmd.extend(["-r", norm_thinking])
        if mode == "retrospect":
            if cwd is not None:
                cmd.extend(["--cwd", str(cwd)])
            if system_prompt:
                cmd.extend(["--append-system-prompt", system_prompt])
            cmd.extend(extra)
            if prompt_file is not None:
                cmd.extend(["-f", str(prompt_file)])
            else:
                cmd.append(prompt)
            return cmd
        if mode == "no_tools":
            # droid exec 不允许空 --only-tools，限定最小只读工具并用 stream-json 拒绝任何实际工具调用。
            cmd.extend(["-o", "stream-json", "--only-tools", "Read", "--disable-builtin-skills"])
        else:
            cmd.extend(["--only-tools", "Read,Grep,Glob,LS"])
        if cwd is not None:
            cmd.extend(["--cwd", str(cwd)])
        if system_prompt:
            cmd.extend(["--append-system-prompt", system_prompt])
        cmd.extend(extra)
        cmd.append(prompt)
        return cmd

    if norm_tool == "claude":
        cmd = ["claude", "-p", "--model", norm_model]
        if norm_thinking:
            cmd.extend(["--effort", norm_thinking])
        cmd.extend(["--no-session-persistence", "--output-format", "json"])
        if mode == "no_tools":
            cmd.extend(["--tools", "", "--disable-slash-commands"])
        else:
            cmd.extend(["--tools", "Read,Grep,Glob,LS", "--permission-mode", "plan"])
        if system_prompt:
            cmd.extend(["--system-prompt", system_prompt])
        cmd.extend(extra)
        cmd.append(prompt)
        return cmd

    if norm_tool == "codex":
        cmd = ["codex", "exec", "-m", norm_model]
        if norm_thinking:
            cmd.extend(["-c", f"model_reasoning_effort={norm_thinking}"])
        cmd.extend(["-s", "read-only", "--ephemeral", "--skip-git-repo-check"])
        if cwd is not None:
            cmd.extend(["-C", str(cwd)])
        cmd.append("--json")
        cmd.extend(extra)
        cmd.append(_merge_system_and_user_prompt(system_prompt, prompt))
        return cmd

    # agy
    cmd = ["agy", "-p", "--model", norm_model]
    if norm_thinking:
        cmd.extend(["--effort", norm_thinking])
    cmd.extend(["--mode", "plan"])
    if mode == "no_tools":
        cmd.extend(["--disable-slash-commands", "--output-format", "stream-json"])
    else:
        cmd.extend(["--output-format", "text"])
    cmd.extend(extra)
    cmd.append(_merge_system_and_user_prompt(system_prompt, prompt))
    return cmd


def _extract_usage_tokens(usage: Any) -> int:
    if not isinstance(usage, Mapping):
        return 0
    if usage.get("totalTokens") is not None:
        return int(usage["totalTokens"] or 0)
    if usage.get("total_tokens") is not None:
        return int(usage["total_tokens"] or 0)
    inp = int(usage.get("input_tokens") or usage.get("inputTokens") or 0)
    out = int(usage.get("output_tokens") or usage.get("outputTokens") or 0)
    return inp + out


def _parse_omp_output(stdout: str, *, forbid_tools: bool) -> tuple[Optional[str], int, Optional[str]]:
    reply = ""
    usage = 0
    last_turn_stop: Optional[str] = None
    for line in (stdout or "").splitlines():
        if not forbid_tools and not line.strip():
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            if forbid_tools:
                return None, 0, "invalid_event"
            continue
        if not isinstance(ev, dict) or not isinstance(ev.get("type"), str):
            if forbid_tools:
                return None, 0, "invalid_event"
            continue
        etype = ev["type"]
        if forbid_tools and etype in ("tool_execution_start", "tool_execution_end"):
            return None, 0, "tool_used"
        if etype == "turn_end":
            message = ev.get("message")
            if not isinstance(message, dict):
                if forbid_tools:
                    return None, 0, "invalid_event"
                continue
            stop_reason = message.get("stopReason")
            if forbid_tools:
                if stop_reason not in (None, "stop"):
                    return None, 0, "interrupted_turn"
            else:
                # 只读多轮分析时，中间调工具回合的 stopReason 为 toolUse，需放行直到最终 stop 回合
                if stop_reason not in (None, "stop", "toolUse", "tool_use"):
                    return None, 0, "interrupted_turn"
            last_turn_stop = stop_reason if isinstance(stop_reason, str) else None
            content = message.get("content")
            if forbid_tools:
                if not isinstance(content, list) or any(
                    not isinstance(item, dict) or not isinstance(item.get("type"), str) for item in content
                ):
                    return None, 0, "invalid_event"
                if any(item.get("type") in {"toolCall", "tool_use", "tool_call"} for item in content):
                    return None, 0, "tool_used"
                texts = [item.get("text") for item in content if item.get("type") == "text"]
                if any(not isinstance(t, str) for t in texts):
                    return None, 0, "invalid_event"
                reply = "".join(texts)
            elif stop_reason in (None, "stop"):
                parts = [
                    item.get("text", "")
                    for item in (content or [])
                    if isinstance(item, dict) and item.get("type") == "text"
                ]
                if parts:
                    reply = "".join(parts)
            usage = _extract_usage_tokens(message.get("usage")) or usage
        elif not forbid_tools and etype == "message_end":
            message = ev.get("message")
            if (
                isinstance(message, dict)
                and message.get("role") == "assistant"
                and message.get("stopReason") in (None, "stop")
            ):
                parts = [
                    item.get("text", "")
                    for item in (message.get("content") or [])
                    if isinstance(item, dict) and item.get("type") == "text"
                ]
                if parts:
                    reply = "".join(parts)
                usage = _extract_usage_tokens(message.get("usage")) or usage
    # 最后一个回合仍停在工具调用且未收敛到 stop，说明会话在工具执行中途中断
    if not forbid_tools and last_turn_stop in ("toolUse", "tool_use"):
        return None, usage, "interrupted_turn"
    cleaned = reply.strip()
    if not cleaned:
        return None, usage, "empty_response"
    return cleaned, usage, None


def describe_headless_failure(
    tool: str,
    stdout: str,
    stderr: str = "",
    returncode: int = 0,
    parse_error: Optional[str] = None,
) -> str:
    """提取无头子进程失败诊断摘要（退出码、最后 stopReason/报错、stderr 尾部），便于定位故障。"""
    parts: list[str] = [f"rc={returncode}"]
    if parse_error:
        parts.append(f"err={parse_error}")
    last_stop = ""
    last_err = ""
    last_event = ""
    for line in (stdout or "").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if isinstance(ev.get("type"), str):
            last_event = ev["type"]
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        sr = msg.get("stopReason") or ev.get("stopReason")
        if isinstance(sr, str) and sr:
            last_stop = sr
        em = msg.get("errorMessage") or ev.get("errorMessage") or ev.get("error")
        if isinstance(em, str) and em.strip():
            last_err = em.strip()
        elif isinstance(em, dict):
            em_msg = em.get("message") or em.get("error")
            if isinstance(em_msg, str) and em_msg.strip():
                last_err = em_msg.strip()
    if last_stop:
        parts.append(f"stopReason={last_stop}")
    elif last_event:
        parts.append(f"lastEvent={last_event}")
    if last_err:
        parts.append(f"detail={last_err[:120]}")
    stderr_tail = " ".join((stderr or "").strip().splitlines()[-3:]).strip()
    if stderr_tail:
        parts.append(f"stderr={stderr_tail[:140]}")
    return ", ".join(parts)[:280]


def _parse_claude_output(stdout: str, *, forbid_tools: bool) -> tuple[Optional[str], int, Optional[str]]:
    raw = (stdout or "").strip()
    if not raw:
        return None, 0, "empty_response"
    parsed: Any = None
    try:
        parsed = json.loads(raw)
    except ValueError:
        for line in reversed(raw.splitlines()):
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
                break
            except ValueError:
                continue
    if not isinstance(parsed, dict):
        return None, 0, "invalid_event"
    if parsed.get("is_error"):
        return None, 0, "interrupted_turn"
    if forbid_tools and parsed.get("num_turns") and int(parsed["num_turns"]) > 1:
        return None, 0, "tool_used"
    text = parsed.get("result")
    if not isinstance(text, str) or not text.strip():
        return None, _extract_usage_tokens(parsed.get("usage")), "empty_response"
    return text.strip(), _extract_usage_tokens(parsed.get("usage")), None


def _parse_codex_output(stdout: str, *, forbid_tools: bool) -> tuple[Optional[str], int, Optional[str]]:
    reply = ""
    usage = 0
    saw_json = False
    for line in (stdout or "").splitlines():
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            if forbid_tools:
                return None, 0, "invalid_event"
            continue
        if not isinstance(ev, dict):
            if forbid_tools:
                return None, 0, "invalid_event"
            continue
        saw_json = True
        etype = str(ev.get("type") or "")
        if etype in ("turn.failed", "error"):
            return None, 0, "interrupted_turn"
        if etype in ("item.started", "item.completed"):
            item = ev.get("item")
            if isinstance(item, dict):
                itype = str(item.get("type") or "")
                if forbid_tools and itype in ("command_execution", "mcp_tool_call", "file_change", "web_search"):
                    return None, 0, "tool_used"
                if itype == "agent_message" and isinstance(item.get("text"), str):
                    reply = item["text"]
        elif etype == "turn.completed":
            usage = _extract_usage_tokens(ev.get("usage")) or usage
    if not saw_json and forbid_tools:
        return None, 0, "invalid_event"
    cleaned = reply.strip()
    if not cleaned:
        return None, usage, "empty_response"
    return cleaned, usage, None


def _parse_stream_or_text_output(
    stdout: str,
    *,
    mode: str,
    forbid_tools: bool,
) -> tuple[Optional[str], int, Optional[str]]:
    """解析 droid / agy 的 text 或 stream-json/json 输出。"""
    raw = (stdout or "").strip()
    if not raw:
        return None, 0, "empty_response"
    if mode in ("readonly", "retrospect"):
        return raw, 0, None

    reply = ""
    usage = 0
    saw_json = False
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            if forbid_tools:
                return None, 0, "invalid_event"
            continue
        if not isinstance(ev, dict):
            if forbid_tools:
                return None, 0, "invalid_event"
            continue
        saw_json = True
        etype = str(ev.get("type") or "")
        if forbid_tools and etype in ("tool_call", "tool_use", "tool_result"):
            return None, 0, "tool_used"
        if ev.get("is_error") or etype == "error":
            return None, 0, "interrupted_turn"
        if isinstance(ev.get("finalText"), str):
            reply = ev["finalText"]
        elif isinstance(ev.get("result"), str):
            reply = ev["result"]
        elif etype == "message" and ev.get("role") == "assistant":
            if isinstance(ev.get("text"), str):
                reply = ev["text"]
            elif isinstance(ev.get("content"), list):
                if forbid_tools and any(
                    isinstance(c, dict) and c.get("type") not in ("text", "thinking") for c in ev["content"]
                ):
                    return None, 0, "tool_used"
                parts = [c.get("text", "") for c in ev["content"] if isinstance(c, dict) and c.get("type") == "text"]
                if parts:
                    reply = "".join(parts)
        elif etype == "assistant":
            msg = ev.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                if forbid_tools and any(
                    isinstance(c, dict) and c.get("type") not in ("text", "thinking") for c in msg["content"]
                ):
                    return None, 0, "tool_used"
                parts = [c.get("text", "") for c in msg["content"] if isinstance(c, dict) and c.get("type") == "text"]
                if parts:
                    reply = "".join(parts)
        usage = _extract_usage_tokens(ev.get("usage")) or usage

    if not saw_json:
        if forbid_tools:
            return None, 0, "invalid_event"
        return raw, 0, None
    cleaned = reply.strip()
    if not cleaned:
        return None, usage, "empty_response"
    return cleaned, usage, None


def parse_headless_output(
    tool: str,
    stdout: str,
    *,
    mode: str = "no_tools",
    forbid_tools: bool = False,
) -> tuple[Optional[str], int, Optional[str]]:
    """统一提取不同 CLI 工具的无头输出，返回 (文本, token用量, 错误码)。"""
    norm_tool = _clean_str(tool).lower()
    if norm_tool == "omp":
        return _parse_omp_output(stdout, forbid_tools=forbid_tools)
    if norm_tool == "claude":
        return _parse_claude_output(stdout, forbid_tools=forbid_tools)
    if norm_tool == "codex":
        return _parse_codex_output(stdout, forbid_tools=forbid_tools)
    if norm_tool in ("droid", "agy"):
        return _parse_stream_or_text_output(stdout, mode=mode, forbid_tools=forbid_tools)
    raise RoleConfigError(f"无头服务不支持解析工具 {norm_tool!r} 的输出")


# ---------- CLI ----------


def _ensure_herdr_plugin_local_symlink(home: Path) -> Optional[Path]:
    """若本机 Herdr 插件配置软链仍指向入库的 herdr/config.yaml，则原子迁到不入库的 herdr/config.local.yaml。"""
    local_cfg = home / "herdr" / "config.local.yaml"
    default_cfg = home / "herdr" / "config.yaml"
    if not local_cfg.is_file() or not default_cfg.is_file():
        return None
    plugin_dir = Path.home() / ".config" / "herdr" / "plugins" / "config" / "herdr-workflows"
    try:
        res = subprocess.run(
            [os.environ.get("HERDR_BIN_PATH") or "herdr", "plugin", "config-dir", "herdr-workflows"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            plugin_dir = Path(res.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    link = plugin_dir / "config.yaml"
    if not link.is_symlink():
        return None
    try:
        if link.resolve() != default_cfg.resolve():
            return None
        tmp = link.with_name(f".config.yaml.tmp-{os.getpid()}")
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()
        tmp.symlink_to(local_cfg)
        tmp.replace(link)
        return link
    except OSError:
        return None


def format_roles_table(hwf_home: Optional[Path] = None) -> str:
    loaded = load_roles_with_sources(hwf_home, include_local=True)
    if loaded is None:
        raise RoleConfigError(f"找不到角色配置文件：{roles_path(hwf_home)}")
    data, local_sources = loaded
    home = Path(hwf_home) if hwf_home is not None else HWF_HOME
    base_cfg = roles_path(hwf_home)
    local_cfg = local_roles_path(hwf_home)
    lines = [f"默认配置文件：{base_cfg}"]
    if local_cfg is not None:
        overridden_count = len(local_sources["team"]) + len(local_sources["services"])
        if not local_cfg.is_file():
            status = "未创建，全部使用默认"
        elif overridden_count:
            status = f"已生效，覆盖 {overridden_count} 个角色"
        else:
            status = "已创建，当前未覆盖任何角色"
        lines.append(f"本机覆盖文件：{local_cfg}（{status}）")
    lines.extend(["", "[交付团队 team]"])
    for name, spec in data["team"].items():
        compiled = compile_team_profile(name, spec, hwf_home=home, write_settings=False, settings_subdir="state")
        model = _clean_str(spec.get("model")) or "(跟随当前会话)"
        thinking = _clean_str(spec.get("thinking")) or "(默认)"
        src_tag = "local  " if name in local_sources["team"] else "default"
        args_str = " ".join(compiled["args"])
        lines.append(
            f"  {name:<12} [{src_tag}] tool={compiled['kind']:<6} model={model:<22} thinking={thinking:<8} args={args_str}"
        )
    lines.append("")
    lines.append("[外围服务 services]")
    for name, spec in data["services"].items():
        model = _clean_str(spec.get("model"))
        thinking = _clean_str(spec.get("thinking")) or "-"
        src_tag = "local  " if name in local_sources["services"] else "default"
        timeout = spec.get("timeout_s")
        extra = f" timeout={timeout}s" if timeout else ""
        lines.append(f"  {name:<12} [{src_tag}] tool={spec['tool']:<8} model={model:<22} thinking={thinking:<8}{extra}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--home", type=Path, default=None, help="覆盖 ~/.hwf 根目录路径")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show", help="打印全部角色最终生效的工具、模型、思考强度与来源（default / local）")
    sub.add_parser("sync", help="同步入库 herdr/config.yaml 与本机不入库 herdr/config.local.yaml")
    sub.add_parser("check", help="校验 roles.yaml / roles.local.yaml 合法性以及与 herdr/config.yaml 是否同步")
    args = parser.parse_args(argv)
    home = args.home or HWF_HOME
    try:
        if args.cmd == "show":
            print(format_roles_table(args.home))
            return 0
        if args.cmd == "sync":
            changed, target = sync_herdr_config(home, check_only=False)
            state = "已更新" if changed else "已是最新"
            print(f"[{state}] {target}（团队默认）")

            local_changed, local_target = sync_local_herdr_config(home, check_only=False)
            local_state = "已更新" if local_changed else "已是最新"
            print(f"[{local_state}] {local_target}（本机生效，不入库）")

            if args.home is None:
                migrated = _ensure_herdr_plugin_local_symlink(home)
                if migrated is not None:
                    print(f"[已迁链接] {migrated} -> {local_target}")
            return 0
        if args.cmd == "check":
            in_sync, target = sync_herdr_config(home, check_only=True)
            if not in_sync:
                print(
                    f"[未同步] {target} 与 {roles_path(home)} 不一致，请运行：python3 ~/.hwf/scripts/role_config.py sync",
                    file=sys.stderr,
                )
                return 1
            print(f"[已同步] {roles_path(home)} -> {target}")

            local_cfg = local_roles_path(home)
            if local_cfg is not None and local_cfg.is_file():
                # 校验本机覆盖文件的语法与合并后 schema 合法性
                load_roles(home, include_local=True)
                local_in_sync, local_target = sync_local_herdr_config(home, check_only=True)
                if local_in_sync:
                    print(f"[已同步] {local_cfg} -> {local_target}")
                else:
                    print(
                        f"[提示] 本机覆盖 {local_cfg} 合法，但 {local_target} 尚未同步"
                        "（成员与后台服务已热生效；如改动了 scheduler 请运行：python3 ~/.hwf/scripts/role_config.py sync）"
                    )
            return 0
    except (RoleConfigError, OSError, ValueError) as exc:
        print(f"role_config failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

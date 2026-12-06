#!/usr/bin/env python3
"""阶段中释放已交接成员，不执行整项收尾（不改 INDEX、不删 worktree、不发收尾回执）。

支持三种用法：
1. 精确释放单个成员（按终端 + 会话）：
   python3 ~/.hwf/scripts/member-release.py --issue <编号> --pane <终端> --session <会话标识>
2. 按成员登记名释放（可重复传入多个 --name，自动核对归属与空闲就绪）：
   python3 ~/.hwf/scripts/member-release.py --issue <编号> --name <成员名> [--name <成员名> ...] [--session <会话标识>]
3. 进入「状态:待上线」或长时外部阻塞前，批量释放本单名下全部空闲就绪成员：
   python3 ~/.hwf/scripts/member-release.py --issue <编号> --all-idle [--dry-run] [--scheduler <登记名>]
"""

from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import re
import sys
from typing import Any, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import herdr_runtime as HR

_SPEC = importlib.util.spec_from_file_location("hwf_wrapup_for_release", _SCRIPTS_DIR / "wrapup.py")
assert _SPEC is not None and _SPEC.loader is not None
_WR = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _WR
_SPEC.loader.exec_module(_WR)


def _verified_member_for_issue(
    owner: str,
    iid: int,
    pane: str,
    registry: dict[str, Any],
    expected_session: Optional[str] = None,
) -> dict[str, Any]:
    info = _WR.get_terminal(pane)
    entry = registry.get(pane, {})
    labels = info.get("labels") if isinstance(info.get("labels"), dict) else {}
    profile = str(entry.get("profile") or labels.get("hwf.role") or "")
    entry_owner = entry.get("scheduler") or labels.get("hwf.scheduler")
    if not (
        profile
        and entry_owner == owner
        and info.get("pane_id") == pane
        and re.fullmatch(rf"i{iid}-{re.escape(profile)}(?:-\d+)?", str(info.get("name") or ""))
    ):
        raise ValueError("当前终端与本任务的成员登记不一致，保留")
    if expected_session is not None:
        actual_session = (info.get("agent_session") or {}).get("value")
        if not actual_session:
            found = HR.discover_session(info)
            actual_session = found[0] if found else None
        if not expected_session or actual_session != expected_session:
            if not actual_session and str(info.get("agent") or "").lower() == "agy":
                raise ValueError("该成员（agy）无会话标识，请改用 --name 释放（不带 --session）")
            raise ValueError("成员会话已变化或无法确认，保留")
    if info.get("state") != "finished" and (
        info.get("agent_status") not in ("idle", "done") or not info.get("interactive_ready")
    ):
        raise ValueError("成员未空闲或尚未就绪，保留")
    return info


def release(iid: int, pane: str, session: str, scheduler: Optional[str] = None, dry_run: bool = False) -> int:
    owner = _WR.current_scheduler(scheduler)
    registry = _WR._MS.read_registry()
    info = _verified_member_for_issue(owner, iid, pane, registry, expected_session=session)
    result = _WR.close_members([info], dry_run)
    print("\n".join(result.closed + result.kept + result.problems))
    return 0 if result.closed and not result.problems else 1


def release_by_names(
    iid: int,
    names: Sequence[str],
    session: Optional[str] = None,
    scheduler: Optional[str] = None,
    dry_run: bool = False,
) -> int:
    """按成员登记名核对归属本调度者与本 issue 且空闲就绪后安全释放（支持多个 --name）。"""
    owner = _WR.current_scheduler(scheduler)
    registry = _WR._MS.read_registry()
    self_pane = HR.current_terminal_id()
    all_agents = _WR.list_agents()
    unique_names = list(dict.fromkeys(item.strip() for item in names if item and item.strip()))
    targets: list[dict[str, Any]] = []
    problems: list[str] = []
    for name in unique_names:
        matched = [a for a in all_agents if str(a.get("name") or "") == name]
        if not matched:
            problems.append(f"未找到成员：{name}")
            continue
        if len(matched) > 1:
            problems.append(f"成员名不唯一：{name}，请改用 --pane 指定")
            continue
        pane = str(matched[0].get("pane_id") or "")
        if not pane or pane == self_pane or name == owner:
            problems.append(f"{name} 是当前调度者自身，保留")
            continue
        try:
            verified = _verified_member_for_issue(owner, iid, pane, registry, expected_session=session)
        except (RuntimeError, KeyError, ValueError) as exc:
            problems.append(f"{name} / {pane}（{exc}）")
            continue
        targets.append(verified)

    if not targets:
        print("\n".join(problems or ["未指定可释放的成员"]))
        return 1

    result = _WR.close_members(targets, dry_run)
    all_problems = problems + list(result.problems)
    lines = list(result.closed) + list(result.kept) + all_problems
    print("\n".join(lines))
    return 0 if result.closed and not all_problems else 1


def release_all_idle(iid: int, scheduler: Optional[str] = None, dry_run: bool = False) -> int:
    """核对当前调度者名下归属本单且空闲就绪的成员（含已退出的本单子终端）并安全释放。"""
    owner = _WR.current_scheduler(scheduler)
    registry = _WR._MS.read_registry()
    self_pane = HR.current_terminal_id()
    all_agents = _WR.list_agents()
    all_panes = _WR.list_terminals(all_states=True)
    live_panes = {str(p.get("pane_id") or "") for p in all_panes}
    live_agents = {str(a.get("pane_id") or "") for a in all_agents}
    dead_registered = sorted(
        pane for pane, entry in registry.items()
        if isinstance(entry, dict)
        and entry.get("scheduler") == owner
        and pane not in (live_panes | live_agents)
    )
    if dead_registered and not dry_run:
        _WR.forget(dead_registered)

    targets: list[dict[str, Any]] = []
    skipped: list[str] = []
    for item in all_agents:
        pane = str(item.get("pane_id") or "")
        name = str(item.get("name") or "")
        if not pane or pane == self_pane or name == owner:
            continue
        entry = registry.get(pane) or {}
        labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
        profile = str(entry.get("profile") or labels.get("hwf.role") or "")
        item_owner = entry.get("scheduler") or labels.get("hwf.scheduler")
        if item_owner != owner or not profile:
            continue
        if not re.fullmatch(rf"i{iid}-{re.escape(profile)}(?:-\d+)?", name):
            continue
        if item.get("agent_status") not in ("idle", "done"):
            skipped.append(f"{name} / {pane}（状态 {item.get('agent_status')}，保留）")
            continue
        try:
            verified = _verified_member_for_issue(owner, iid, pane, registry, expected_session=None)
        except (RuntimeError, KeyError, ValueError) as exc:
            skipped.append(f"{name} / {pane}（{exc}）")
            continue
        targets.append(verified)

    shell_panes = [p for p in all_panes if str(p.get("pane_id") or "") not in live_agents]
    if shell_panes:
        sched_agents = [a for a in all_agents if a.get("name") == owner]
        skip_panes = {p for p in (self_pane,) if p} | {
            str(a.get("pane_id") or "")
            for a in all_agents
            if str(a.get("name") or "").startswith(_WR._FS.NAME_PREFIX)
        }
        shell_problems: list[str] = []
        targets.extend(
            _WR.pick_members(owner, str(iid), True, sched_agents, registry, skip_panes, shell_panes, shell_problems)
        )
        skipped.extend(shell_problems)

    if not targets:
        lines = ["没有空闲可释放的成员"] + skipped
        print("\n".join(lines))
        return 0

    result = _WR.close_members(targets, dry_run)
    lines = list(result.closed) + list(result.kept) + skipped + list(result.problems)
    print("\n".join(lines))
    return 0 if not result.problems else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--issue", type=int, required=True, help="本任务 issue 数字编号")
    parser.add_argument("--pane", help="单成员释放时的终端 ID")
    parser.add_argument("--name", action="append", default=[], help="按成员登记名释放（如 i519-arch，可重复传入）")
    parser.add_argument("--session", help="单成员释放时已交接的会话标识")
    parser.add_argument("--all-idle", action="store_true", help="批量释放本调度者名下属于该 issue 的全部空闲就绪成员")
    parser.add_argument("--scheduler", help="调度者登记名；默认取当前终端上的调度者")
    parser.add_argument("--dry-run", action="store_true", help="只打印将关闭/保留哪些终端，不实际关闭")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.all_idle:
        if args.pane or args.session or args.name:
            parser.error("--all-idle 不能与 --pane / --name / --session 同时使用")
        return release_all_idle(args.issue, scheduler=args.scheduler, dry_run=args.dry_run)
    if args.name:
        if args.pane:
            parser.error("--name 不能与 --pane 同时使用")
        if args.session and len(args.name) > 1:
            parser.error("传入多个 --name 时不能同时指定单个 --session")
        return release_by_names(
            args.issue, args.name, session=args.session, scheduler=args.scheduler, dry_run=args.dry_run
        )
    if not args.pane or not args.session:
        parser.error("单成员释放必须同时提供 --pane 与 --session（或改用 --name / --all-idle）")
    return release(args.issue, args.pane, args.session, scheduler=args.scheduler, dry_run=args.dry_run)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, KeyError, ValueError, OSError) as error:
        sys.exit(str(error))

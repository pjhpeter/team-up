#!/usr/bin/env python3
"""按 roles.yaml（叠加可选的 issue 指定模型/思考强度）启动或复用 Herdr Desktop 调度者。

两种调用方式：
1. 仅新建调度者（由外部提供 PROMPT）：
   PROMPT=<需求文本> python3 ~/.hwf/scripts/start-scheduler.py <repo> [model] [thinking]
2. 完整 team-up 入口（优先复用本仓空闲调度者并 reset-session，无空闲或指定 model/thinking 时新建）：
   python3 ~/.hwf/scripts/start-scheduler.py --launch --repo <repo> --task <需求文本> [--model M] [--thinking T]

调度者在 Herdr Desktop 中作为顶级保留标签页运行（经 hc 的 terminal.run 接口，等价于 hc run --bg --keep --no-parent + herdr.space / herdr.tab 标签），
无桌面窗口时在 herdr-core 后台同样稳定运行。任一步失败就销毁刚创建的终端并释放占座。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Optional, Sequence
import uuid

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import herdr_runtime as HR

_RC_SPEC = importlib.util.spec_from_file_location("hwf_role_config", _SCRIPTS_DIR / "role_config.py")
assert _RC_SPEC is not None and _RC_SPEC.loader is not None
_RC = importlib.util.module_from_spec(_RC_SPEC)
sys.modules.setdefault("hwf_role_config", _RC)
_RC_SPEC.loader.exec_module(_RC)

_FS_SPEC = importlib.util.spec_from_file_location("hwf_find_scheduler", _SCRIPTS_DIR / "find-scheduler.py")
assert _FS_SPEC is not None and _FS_SPEC.loader is not None
_FS = importlib.util.module_from_spec(_FS_SPEC)
sys.modules.setdefault("hwf_find_scheduler", _FS)
_FS_SPEC.loader.exec_module(_FS)

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
START_TIMEOUT_S = 90.0

SCHEDULER_PROMPT_TEMPLATE = """\
你是这项需求的 Herdr 调度者（技术负责人）。
需求：{task}
仓库：{repo}

先读 ~/.hwf/PROTOCOL.md（这是唯一核心交付协议：红线、四道交卷硬门槛、角色资源菜单与运行底座脚本）。
1. 身份与环境：确认自己已登记为 delivery-scheduler-*（用 `hc get "$HC_TERMINAL_ID"` 回读核对，不重复改名），明确 issue 编号后运行 `python3 ~/.hwf/scripts/name-tab.py <编号|-> <短标题>`，用 `task-record.py index-add / state-set` 维护 `.hwf/tmp/INDEX.md` 与 `STATE.md`（若仍有未收尾在途交付，先 `--queued` 登记不打断现有任务）。
2. 入口模式与分流：严格按 `~/.hwf/PROTOCOL.md` 第 0 节与门槛 1 执行（未开工严格只读、先轻量只读摸底再按需升级 `arch`；收到 `/go` 或明确开工指令才进入交付）。
3. 自由编排 + 硬门槛：常规/复杂需求开工前须由用户本人确认验收清单，进入极简模式/极简短路径或显式 debug 后免等用户确认验收条件、将验收清单与路径口径记入 `STATE.md` 直接自动推进；交卷必过四道硬门槛（独立性门禁、semantic-lint、develop 真机录屏逐条对账表、release-check 同源校验），最终合并 `main` 与关单归用户。
4. 运行纪律：所有评论走 `task-record.py note`（默认免打扰，细则见 `~/.hwf/protocol/communication.md`）；禁止弹终端提问框或用内置子代理代干活；开发+评审可自由选用 `dev-review-loop.py` 后台闭环（连续打回 2 轮熔断）或单步独立评审；单步派活经 `member-start.py`，同轮用 `run_command`（`WaitMsBeforeAsync: 500, IsDaemon: false`；omp 用 `bash async: true`）后台挂 `member-wait.py`，收取走 `member-settle.py`，收尾走 `wrapup.py`。
5. 记忆沉淀：收到用户明确纠正、偏好、关键拍板，或在排查/收尾中发现跨会话仍有价值的避坑根因时，按 `~/.agents/rules/topics/11-memory.md` 当场写入 `~/.agents/memory/<项目>/`（守卫已放行该目录）并用 `python3 ~/.agents/memory/memory-sync.py -m "<提交说明>"` 体检推送（团队会话已静默关闭回合末拦截，须自觉落盘）。
"""


def hc_binary() -> str:
    return os.environ.get("HERDR_DISCOVERY_BIN") or os.environ.get("HC_BIN") or "hc"


def handle(pane: str) -> str:
    """PROTOCOL 登记名规则：终端 id 转小写，非 [a-z0-9] 连续段换成单个 -，去掉首尾 -。"""
    return re.sub(r"[^a-z0-9]+", "-", pane.lower()).strip("-")


def new_scheduler_name(existing: Sequence[str] = ()) -> str:
    taken = set(existing)
    for _ in range(32):
        candidate = f"delivery-scheduler-{uuid.uuid4().hex[:6]}"
        if candidate not in taken:
            return candidate
    raise RuntimeError("unable to allocate unique scheduler registration name")


def build_scheduler_prompt(repo: str, task: str) -> str:
    return SCHEDULER_PROMPT_TEMPLATE.format(task=task, repo=repo)


def resolve_scheduler_launch(
    model: str,
    thinking: str,
    *,
    repo: Optional[str] = None,
    hwf_home: Path = HWF_HOME,
) -> tuple[str, list[str]]:
    """按 roles.yaml 的 team.scheduler 配置解析调度者工具与参数，并叠加 issue 指定的 model/thinking。"""
    spec = _RC.resolve_team_role("scheduler", hwf_home=hwf_home) or {
        "tool": "agy",
        "model": "gemini-4-neon-medium",
        "thinking": "medium",
        "yolo": True,
    }
    merged = dict(spec)
    if model:
        merged["model"] = model
    if thinking:
        merged["thinking"] = thinking
    compiled = _RC.compile_team_profile(
        "scheduler", merged, hwf_home=hwf_home, write_settings=True, settings_subdir="state"
    )
    kind = str(compiled["kind"])
    launch_args = list(compiled["args"])
    launch_args = _RC.prepare_agy_trusted_args(kind, launch_args, repo or "", Path(repo) if repo else None)
    return kind, launch_args


def _effective_label_parts(model: str, thinking: str, launch_args: Sequence[str]) -> tuple[str, str]:
    eff_model = model
    eff_thinking = thinking
    for i, arg in enumerate(launch_args):
        if not eff_model and arg in ("--model", "-m") and i + 1 < len(launch_args):
            eff_model = str(launch_args[i + 1]).rsplit("/", 1)[-1]
        elif not eff_thinking and arg in ("--effort", "--thinking") and i + 1 < len(launch_args):
            eff_thinking = str(launch_args[i + 1])
    return eff_model or "default", eff_thinking


def start(repo: str, model: str, thinking: str, prompt: str) -> str:
    binary = hc_binary()
    kind, launch_args = resolve_scheduler_launch(model, thinking, repo=repo)
    label_model, label_thinking = _effective_label_parts(model, thinking, launch_args)
    tab_label = f"scheduler {label_model} {label_thinking}".strip()
    try:
        existing = [str(a.get("name") or "") for a in HR.list_agents(binary=binary, detailed=False)]
    except HR.HerdrRuntimeError:
        existing = []
    name = new_scheduler_name(existing)
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
        raise RuntimeError(f"registration name too long or invalid: {name}")

    space_id = HR.find_space_for_scheduler(repo, binary=binary)
    tab_id = HR.new_tab_id()
    labels = {
        "herdr.space": space_id,
        "herdr.tab": tab_id,
        "hwf.role": "scheduler",
        "hwf.kind": kind,
        "hwf.repo": os.path.realpath(repo) if repo else "",
        "hwf.tab_label": tab_label,
    }
    created = HR.start_terminal(
        argv=[kind, *launch_args],
        cwd=repo,
        name=name,
        no_parent=True,
        keep=True,
        no_notify=True,
        outlive_parent=True,
        labels=labels,
        terminal_env=HR.TEAM_TERMINAL_ENV,
        binary=binary,
    )
    tid = str(created.get("address") or "")
    if not tid:
        raise RuntimeError("hc run returned no terminal address")
    try:
        # 新建调度者尚未写入 INDEX 前先写占座，避免收件箱回收机制误关刚起的调度者标签页。
        _FS.claim_pane(tid)
        HR.rename_tab(tab_id, tab_label, binary=binary)
        HR.wait_until_ready(tid, timeout_s=START_TIMEOUT_S, kind=kind, binary=binary)
        note = (
            f"（入口已用登记名 {name} 启动你，工具 {kind}、模型 {label_model}、思考强度 {label_thinking or '默认'}；"
            '你已登记，用 hc get "$HC_TERMINAL_ID" 回读核对即可，不要改名。）\n'
        )
        HR.send_text(tid, note + prompt, binary=binary)
        return name
    except (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError):
        try:
            HR.close_terminal(tid, binary=binary)
        except HR.HerdrRuntimeError:
            pass
        try:
            _FS.release_claim(tid)
        except OSError:
            pass
        raise


def launch_team_up(repo: str, task: str, model: str = "", thinking: str = "") -> dict[str, Any]:
    """team-up 完整启动入口：未指定 model/thinking 时优先复用空闲调度者并清脑，否则新开调度者。"""
    binary = hc_binary()
    prompt = build_scheduler_prompt(repo, task)
    if not model and not thinking:
        found = subprocess.run(
            [sys.executable, str(_SCRIPTS_DIR / "find-scheduler.py"), repo],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if found.returncode != 0:
            raise RuntimeError(f"find-scheduler failed: {found.stderr.strip() or found.stdout.strip()}")
        reused_tid = found.stdout.strip()
        if reused_tid:
            reset_res = subprocess.run(
                [sys.executable, str(_SCRIPTS_DIR / "reset-session.py"), reused_tid],
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
            if reset_res.returncode == 0:
                HR.send_text(reused_tid, prompt, binary=binary)
                return {"action": "reused", "target": reused_tid, "session": reset_res.stdout.strip()}
            try:
                _FS.release_claim(reused_tid)
            except OSError:
                pass
    name = start(repo, model, thinking, prompt)
    return {"action": "created", "target": name}


def main(argv: Sequence[str]) -> int:
    if argv and argv[0] == "--launch":
        parser = argparse.ArgumentParser(description="启动或复用 Herdr Desktop 调度者执行 team-up 任务")
        parser.add_argument("--repo", required=True, help="目标仓库路径")
        parser.add_argument("--task", required=True, help="需求文本或 issue 链接")
        parser.add_argument("--model", default="", help="覆盖调度者模型")
        parser.add_argument("--thinking", default="", help="覆盖调度者思考强度")
        opts = parser.parse_args(list(argv[1:]))
        try:
            result = launch_team_up(opts.repo, opts.task, opts.model, opts.thinking)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        except (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
            print(f"team-up launch failed: {error}", file=sys.stderr)
            return 1

    if len(argv) not in (1, 2, 3) or not argv[0] or not os.environ.get("PROMPT"):
        print(
            "usage: PROMPT=... start-scheduler.py <repo> [model] [thinking]\n"
            "   or: start-scheduler.py --launch --repo <repo> --task <task> [--model M] [--thinking T]",
            file=sys.stderr,
        )
        return 1
    model = argv[1] if len(argv) > 1 else ""
    thinking = argv[2] if len(argv) > 2 else ""
    try:
        print(start(argv[0], model, thinking, os.environ["PROMPT"]))
        return 0
    except (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        print(f"start scheduler failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

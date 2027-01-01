#!/usr/bin/env python3
"""按 roles.yaml 启动或复用 Herdr Desktop 调度者（支持直接 PROMPT 启动与 --launch）。"""

import argparse, json, os, re, subprocess, sys, time, uuid
from contextlib import suppress
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPTS_DIR))
import herdr_runtime as HR, role_config as _RC
from hwf_core.io import hwf_home, load_script
from hwf_core import memory as _MEM

HWF_HOME, START_TIMEOUT_S, SEND_RETRY_DELAY_S = hwf_home(), 90.0, 1.5
SCHEDULER_PROMPT_TEMPLATE = """\
你是这项需求的 Herdr 调度者（技术负责人）。
需求：{task}
仓库：{repo}

先读 ~/.hwf/PROTOCOL.md（这是唯一核心交付协议：红线、四道交卷硬门槛、角色资源菜单与运行底座脚本）。
1. 身份与环境：确认自己已登记为 delivery-scheduler-*（用 `hc get "$HC_TERMINAL_ID"` 回读核对，不重复改名），明确 issue 编号后运行 `python3 ~/.hwf/scripts/name-tab.py <编号|-> <短标题>`，用 `task-record.py index-add / state-set` 维护 `.hwf/tmp/INDEX.md` 与 `STATE.md`（若仍有未收尾在途交付，先 `--queued` 登记不打断现有任务）。
2. 入口模式与分流：严格按 `~/.hwf/PROTOCOL.md` 第 0 节与门槛 1 执行（未开工严格只读、先轻量只读摸底再按需升级 `arch`；收到 `/go` 或明确开工指令才进入交付）。
3. 自由编排 + 硬门槛：常规/复杂需求开工前须由用户本人确认验收清单，进入极简模式/极简短路径或显式 debug 后免等用户确认验收条件、将验收清单与路径口径记入 `STATE.md` 直接自动推进；交卷必过四道硬门槛（独立性门禁、通用确定性验证基座 `repo-gate.py`（缺基座自动创建、含极简/debug 全路径必过）、`semantic-lint`、develop 真机录屏逐条对账表、`release-check` 同源与凭证校验），最终合并 `main` 与关单归用户。
4. 运行纪律：所有评论走 `task-record.py note`（默认免打扰，细则见 `~/.hwf/protocol/communication.md`）；禁止弹终端提问框或用内置子代理代干活；开发+评审可自由选用 `dev-review-loop.py` 后台闭环（按收敛进展判断，预算与升级口径见 `PROTOCOL.md`）或单步独立评审；单步派活经 `member-start.py`，同轮用 `run_command`（`WaitMsBeforeAsync: 500, IsDaemon: false`；omp 用 `bash async: true`）后台挂 `member-wait.py`，收取走 `member-settle.py`，收尾走 `wrapup.py`。
5. 记忆沉淀：收到项目级纠正、关键拍板或在排查/收尾中发现跨会话仍有价值的避坑根因时，当场写入团队项目记忆 `~/.agents/team-memory/<项目>/`（未接入团队仓时写 `~/.agents/memory/<项目>/`；两处目录守卫均已放行）并用 `python3 ~/.hwf/scripts/team_memory_sync.py push -m "<提交说明>"`（或 `memory-sync.py`）校验推送；个人偏好仍留本机 `~/.agents/memory/_global/`（团队会话已静默关闭回合末拦截，须自觉落盘）。
"""


def __getattr__(name):
    if name == "_FS":
        globals()["_FS"] = mod = load_script("find-scheduler.py", module_name="hwf_find_scheduler")
        return mod
    raise AttributeError(name)


_fs = lambda: globals().get("_FS") or __getattr__("_FS")
_LAST_PANE_BY_NAME: dict[str, str] = {}
handle = lambda pane: re.sub(r"[^a-z0-9]+", "-", pane.lower()).strip("-")


def _pull_team_memory_fast() -> None:
    """启动调度者前按 60 秒冷却快速拉取团队项目记忆（超时/断网静默放行，不阻断启动）。"""
    team_root = _MEM.resolve_team_memory_root()
    if not team_root or not (team_root / ".git").exists():
        return
    with suppress(Exception):
        tms = load_script("team_memory_sync.py", module_name="hwf_team_memory_sync")
        tms.pull_team_memory(team_root=team_root, min_interval_s=60.0, timeout_s=5)


def _inline_team_memory_hint(repo: str) -> str:
    """对未安装个人记忆 Hook（~/.agents/memory/memory-context.py）的机器，启动时直接附带团队项目记忆索引。"""
    personal_root = _MEM.resolve_memory_root()
    if personal_root and (personal_root / "memory-context.py").is_file():
        return ""
    team_root = _MEM.resolve_team_memory_root()
    if not team_root or not _MEM.is_team_available(team_root):
        return ""
    proj = _MEM.infer_repo_project_name(repo)
    if not proj:
        return ""
    idx = team_root / proj / "MEMORY.md"
    if not idx.is_file():
        return ""
    with suppress(OSError):
        lines = [ln for ln in idx.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()][:60]
        if not lines:
            return ""
        shown_dir = str(team_root / proj).replace(str(Path.home()), "~", 1)
        return (
            f"\n本项目团队共享记忆索引（目录：{shown_dir}/，动手前先按需查阅相关条目）：\n"
            + "\n".join(lines)
            + "\n"
        )
    return ""


def build_scheduler_prompt(repo, task):
    base = SCHEDULER_PROMPT_TEMPLATE.format(task=task, repo=repo)
    return base + _inline_team_memory_hint(repo)


def new_scheduler_name(existing=()):
    taken = set(existing)
    if cand := next((c for _ in range(32) if (c := f"delivery-scheduler-{uuid.uuid4().hex[:6]}") not in taken), ""):
        return cand
    raise RuntimeError("unable to allocate unique scheduler name")


def resolve_scheduler_launch(model, thinking, *, repo=None, hwf_home=HWF_HOME):
    spec = _RC.resolve_team_role("scheduler", hwf_home=hwf_home) or {
        "tool": "agy", "model": "gemini-4-neon-medium", "thinking": "medium", "yolo": True,
    }
    merged = {**spec, **({"model": model} if model else {}), **({"thinking": thinking} if thinking else {})}
    comp = _RC.compile_team_profile(
        "scheduler", merged, hwf_home=hwf_home, write_settings=True, settings_subdir="state",
    )
    args = _RC.prepare_agy_trusted_args(
        str(comp["kind"]), list(comp["args"]), repo or "", Path(repo) if repo else None,
    )
    return str(comp["kind"]), args


def _send_initial_prompt(tid, text, *, sleep_fn=None):
    """新建调度窗格首条发送：若遇冷启动 not_started，确认旧会话确实未启动后在同窗格重试 1 次，避免重复开窗或误杀已启动会话。"""
    sleeper = time.sleep if sleep_fn is None else sleep_fn
    try:
        HR.send_text(tid, text)
        return
    except HR.HerdrRuntimeError as exc:
        if exc.kind != "not_started":
            raise
        try:
            info = HR.get_terminal(tid)
        except HR.HerdrRuntimeError:
            raise exc
        st = str(info.get("agent_status") or "").strip().lower()
        turn = info.get("turn")
        if info.get("state") == "live" and (st == "working" or (isinstance(turn, int) and turn > 0)):
            return
        if info.get("state") == "live" and st in ("idle", "done") and (not isinstance(turn, int) or turn == 0):
            sleeper(SEND_RETRY_DELAY_S)
            HR.send_text(tid, text)
            return
        raise


def start(repo, model, thinking, prompt):
    fs, (kind, args) = _fs(), resolve_scheduler_launch(model, thinking, repo=repo)
    lm = model or next((str(args[i + 1]).rsplit("/", 1)[-1] for i, a in enumerate(args[:-1]) if a in ("--model", "-m")), "default")
    lt = thinking or next((str(args[i + 1]) for i, a in enumerate(args[:-1]) if a in ("--effort", "--thinking")), "")
    tab_label, existing = f"scheduler {lm} {lt}".strip(), []
    with suppress(HR.HerdrRuntimeError):
        existing = [str(a.get("name") or "") for a in HR.list_agents(detailed=False)]
    name, tab_id = new_scheduler_name(existing), HR.new_tab_id()
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
        raise RuntimeError(f"invalid scheduler name: {name}")
    space_id = HR.find_space_for_scheduler(repo)
    labels = {
        "herdr.space": space_id, "herdr.tab": tab_id, "hwf.role": "scheduler",
        "hwf.kind": kind, "hwf.repo": os.path.realpath(repo) if repo else "", "hwf.tab_label": tab_label,
    }
    created = HR.start_terminal(
        argv=[kind, *args], cwd=repo, name=name, no_parent=True, keep=True,
        no_notify=True, outlive_parent=True, labels=labels, terminal_env=HR.team_terminal_env(),
    )
    if not (tid := str(created.get("address") or "")):
        raise RuntimeError("hc run returned no terminal address")
    try:
        fs.claim_pane(tid)
        HR.rename_tab(tab_id, tab_label, space_id=space_id, layout_terminal_id=tid)
        HR.wait_until_ready(tid, timeout_s=START_TIMEOUT_S, kind=kind, ready_settle_s=6.0)
        _send_initial_prompt(tid, f"（入口已用 {name} 启动你，工具 {kind}、模型 {lm}、思考 {lt or '默认'}；已登记不要改名。）\n" + prompt)
        _LAST_PANE_BY_NAME[name] = tid
        return name
    except (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError):
        for fn in (lambda: HR.close_terminal(tid), lambda: fs.release_claim(tid)):
            with suppress(HR.HerdrRuntimeError, OSError):
                fn()
        raise


def launch_team_up(repo, task, model="", thinking=""):
    _pull_team_memory_fast()
    prompt = build_scheduler_prompt(repo, task)
    if not model and not thinking:
        found = subprocess.run([sys.executable, str(_SCRIPTS_DIR / "find-scheduler.py"), repo],
                               capture_output=True, text=True, timeout=30)
        if found.returncode != 0:
            raise RuntimeError(f"find-scheduler failed: {(found.stderr or found.stdout).strip()}")
        if reused := found.stdout.strip():
            res = subprocess.run([sys.executable, str(_SCRIPTS_DIR / "reset-session.py"), reused],
                                 capture_output=True, text=True, timeout=45)
            if res.returncode == 0:
                HR.send_text(reused, prompt)
                return {"action": "reused", "target": reused, "pane_id": reused, "session": res.stdout.strip()}
            with suppress(OSError):
                _fs().release_claim(reused)
    name = start(repo, model, thinking, prompt)
    pane_id = _LAST_PANE_BY_NAME.pop(name, "")
    return {"action": "created", "target": name, **({"pane_id": pane_id} if pane_id else {})}


def main(argv):
    try:
        if argv and argv[0] == "--launch":
            p = argparse.ArgumentParser(description="启动或复用 Herdr Desktop 调度者")
            for fl, kw in (("--repo", {"required": True}), ("--task", {"required": True}),
                           ("--model", {"default": ""}), ("--thinking", {"default": ""})):
                p.add_argument(fl, **kw)
            o = p.parse_args(list(argv[1:]))
            print(json.dumps(launch_team_up(o.repo, o.task, o.model, o.thinking), ensure_ascii=False))
            return 0
        if len(argv) not in (1, 2, 3) or not argv[0] or not os.environ.get("PROMPT"):
            print("usage: PROMPT=... start-scheduler.py <repo> [model] [thinking]", file=sys.stderr)
            return 1
        print(start(argv[0], argv[1] if len(argv) > 1 else "", argv[2] if len(argv) > 2 else "", os.environ["PROMPT"]))
        return 0
    except (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError) as err:
        tag = "team-up launch" if argv and argv[0] == "--launch" else "start scheduler"
        print(f"{tag} failed: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

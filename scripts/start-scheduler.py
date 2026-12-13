#!/usr/bin/env python3
"""按 roles.yaml 启动或复用 Herdr Desktop 调度者（支持直接 PROMPT 启动与 --launch）。"""

import argparse, json, os, re, subprocess, sys, uuid
from contextlib import suppress
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPTS_DIR))
import herdr_runtime as HR, role_config as _RC
from hwf_core.io import hwf_home, load_script

HWF_HOME, START_TIMEOUT_S = hwf_home(), 90.0
SCHEDULER_PROMPT_TEMPLATE = (
    "你是这项需求的 Herdr 调度者（技术负责人）。\n需求：{task}\n仓库：{repo}\n\n先读 ~/.hwf/PROTOCOL.md：\n"
    "1. 确认 delivery-scheduler-* 登记，明确 issue 后运行 name-tab.py，用 task-record.py 维护 INDEX/STATE。\n"
    "2. 未开工严格只读、按门槛 1 摸底；收到 /go 或明确开工才进入交付，交卷必过四道硬门槛，合 main/关单归用户。\n"
    "3. 评论走 task-record.py note；派活经 member-start.py / dev-review-loop.py，后台挂 member-wait.py，收尾走 wrapup.py。\n"
    "4. 关键纠正/避坑当场写入 ~/.agents/memory/<项目>/ 并运行 memory-sync.py。\n"
)


def __getattr__(name):
    if name == "_FS":
        globals()["_FS"] = mod = load_script("find-scheduler.py", module_name="hwf_find_scheduler")
        return mod
    raise AttributeError(name)


_fs = lambda: globals().get("_FS") or __getattr__("_FS")
handle = lambda pane: re.sub(r"[^a-z0-9]+", "-", pane.lower()).strip("-")
build_scheduler_prompt = lambda repo, task: SCHEDULER_PROMPT_TEMPLATE.format(task=task, repo=repo)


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
    labels = {
        "herdr.space": HR.find_space_for_scheduler(repo), "herdr.tab": tab_id, "hwf.role": "scheduler",
        "hwf.kind": kind, "hwf.repo": os.path.realpath(repo) if repo else "", "hwf.tab_label": tab_label,
    }
    created = HR.start_terminal(
        argv=[kind, *args], cwd=repo, name=name, no_parent=True, keep=True,
        no_notify=True, outlive_parent=True, labels=labels, terminal_env=HR.TEAM_TERMINAL_ENV,
    )
    if not (tid := str(created.get("address") or "")):
        raise RuntimeError("hc run returned no terminal address")
    try:
        fs.claim_pane(tid)
        HR.rename_tab(tab_id, tab_label)
        HR.wait_until_ready(tid, timeout_s=START_TIMEOUT_S, kind=kind)
        HR.send_text(tid, f"（入口已用 {name} 启动你，工具 {kind}、模型 {lm}、思考 {lt or '默认'}；已登记不要改名。）\n" + prompt)
        return name
    except (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError):
        for fn in (lambda: HR.close_terminal(tid), lambda: fs.release_claim(tid)):
            with suppress(HR.HerdrRuntimeError, OSError):
                fn()
        raise


def launch_team_up(repo, task, model="", thinking=""):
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
                return {"action": "reused", "target": reused, "session": res.stdout.strip()}
            with suppress(OSError):
                _fs().release_claim(reused)
    return {"action": "created", "target": start(repo, model, thinking, prompt)}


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

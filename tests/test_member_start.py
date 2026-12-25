"""聚焦验证按角色领取成员：参数只取配置、侧边栏子代理挂载、只认归属与 issue 复用、多余副本自动回收。"""

from __future__ import annotations

from contextlib import ExitStack
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "member_start", Path(__file__).resolve().parents[1] / "scripts/member-start.py"
)
assert SPEC is not None and SPEC.loader is not None
MS = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MS
SPEC.loader.exec_module(MS)

GLOBAL = """
profiles:
  scheduler: {kind: omp, args: ["--approval-mode", "yolo"]}
  arch: {kind: claude, args: ["--model", "claude-opus-5-5", "--effort", "medium"]}
  dev: {kind: omp, args: ["--model", "jc-gpt/gpt-6.1-sol", "--thinking", "low"]}
  test: {kind: omp, args: ["--model", "jc-gpt/gpt-6.1-sol", "--thinking", "low"]}
  nomodel: {kind: omp, args: ["--thinking", "medium"]}
"""


def agent(
    name: str,
    pane: str,
    tab: str = "w1:t1",
    status: str = "idle",
    kind: str = "claude",
    *,
    parent: str | None = None,
    cwd: str = "",
    argv: list[str] | None = None,
    labels: dict[str, str] | None = None,
    tab_label: str = "",
) -> dict:
    return {
        "name": name,
        "pane_id": pane,
        "address": pane,
        "tab_id": tab,
        "tab_label": tab_label,
        "workspace_id": "w1",
        "parent": parent,
        "agent_status": status,
        "agent": kind,
        "cwd": cwd,
        "foreground_cwd": cwd,
        "argv": list(argv) if argv is not None else [],
        "labels": dict(labels or {}),
        "agent_session": {"value": f"session-{pane}"},
    }


class FakeHerdr:
    """模拟 herdr_runtime 的 hc + herdr-app 接口；记录侧边栏子代理启动、标签和关闭。"""

    def __init__(self, team: list[dict], tab: str = "#453 调度 水印") -> None:
        self.agents = [dict(a) for a in team]
        self.tab_label = tab
        self.started: list[dict] = []
        self.closed: list[str] = []
        self.label_updates: list[tuple[str, dict[str, str]]] = []
        self.layout_titles: list[dict[str, str]] = []
        self.argv: dict[str, list[str]] = {}
        self.cwd: dict[str, str] = {}
        self.default_cwd = ""
        self._seq = 0

    def _hydrated(self, a: dict) -> dict:
        item = dict(a)
        pid = item["pane_id"]
        cwd = self.cwd.get(pid) or item.get("cwd") or self.default_cwd
        item["cwd"] = cwd
        item["foreground_cwd"] = cwd
        if pid in self.argv:
            item["argv"] = list(self.argv[pid])
        elif not item.get("argv"):
            item["argv"] = [item.get("agent") or "claude", "--model", "jc-gpt/gpt-6.1-sol"]
        if item.get("name", "").startswith("delivery-scheduler-") and not item.get("tab_label"):
            item["tab_label"] = self.tab_label
        return item

    def list_agents(self, **_kw: object) -> list[dict]:
        return [self._hydrated(a) for a in self.agents]

    def list_terminals(self, **_kw: object) -> list[dict]:
        return [self._hydrated(a) for a in self.agents]

    def get_terminal(self, target: str, **_kw: object) -> dict:
        found = next(a for a in self.agents if a["pane_id"] == target or a["name"] == target)
        return self._hydrated(found)

    def app_tab_labels(self, **_kw: object) -> dict[str, str]:
        return {"w1:t1": self.tab_label}

    def start_terminal(self, **kw: object) -> dict:
        self._seq += 1
        tid = f"t_mem{self._seq}"
        argv = list(kw["argv"])
        kind = argv[0]
        rec = dict(kw, address=tid)
        self.started.append(rec)
        self.argv[tid] = argv
        self.cwd[tid] = str(kw.get("cwd") or "")
        created = agent(
            str(kw["name"]),
            tid,
            tab="",
            status="idle",
            kind=kind,
            parent=str(kw.get("parent") or "") or None,
            cwd=str(kw.get("cwd") or ""),
            argv=argv,
            labels=dict(kw.get("labels") or {}),
        )
        created["agent_session"] = {"value": f"new-{tid}"}
        self.agents.append(created)
        return dict(created)

    def wait_until_ready(self, target: str, **_kw: object) -> dict:
        return self.get_terminal(target)

    def close_terminal(self, target: str, **_kw: object) -> None:
        self.closed.append(target)
        self.agents = [a for a in self.agents if a["pane_id"] != target]

    def set_labels(self, target: str, labels: dict[str, str], **_kw: object) -> None:
        self.label_updates.append((target, dict(labels)))
        for a in self.agents:
            if a["pane_id"] == target:
                a["labels"] = dict(a.get("labels") or {}) | dict(labels)

    def sync_pane_title(self, terminal_id: str, title: str, **kw: object) -> bool:
        self.layout_titles.append({
            "terminal_id": str(terminal_id),
            "title": str(title),
            "parent_terminal_id": str(kw.get("parent_terminal_id") or ""),
            "tab_id": str(kw.get("tab_id") or ""),
        })
        return True

    def patch_ms(self) -> ExitStack:
        stack = ExitStack()
        stack.enter_context(patch.object(MS.HR, "list_agents", self.list_agents))
        stack.enter_context(patch.object(MS.HR, "list_terminals", self.list_terminals))
        stack.enter_context(patch.object(MS.HR, "get_terminal", self.get_terminal))
        stack.enter_context(patch.object(MS.HR, "app_tab_labels", self.app_tab_labels))
        stack.enter_context(patch.object(MS.HR, "start_terminal", self.start_terminal))
        stack.enter_context(patch.object(MS.HR, "wait_until_ready", self.wait_until_ready))
        stack.enter_context(patch.object(MS.HR, "close_terminal", self.close_terminal))
        stack.enter_context(patch.object(MS.HR, "set_labels", self.set_labels))
        stack.enter_context(patch.object(MS.HR, "sync_pane_title", self.sync_pane_title))
        return stack


class Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "global.yaml").write_text(GLOBAL, encoding="utf-8")
        env = {
            "HWF_GLOBAL_CONFIG": str(self.dir / "global.yaml"),
            "HWF_STATE_DIR": str(self.dir / "state"),
            "HC_TERMINAL_ID": "w1:pS",
        }
        for key, value in env.items():
            patcher = patch.dict(os.environ, {key: value})
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(MS, "main_repo", lambda cwd: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_claim(self, fake: FakeHerdr, profile: str = "arch", **kw: object) -> dict:
        fake.default_cwd = str(self.dir)
        with fake.patch_ms():
            return MS.claim(
                profile,
                kw.get("task", "#453核查"),
                str(self.dir),
                kw.get("exclude", []),
                kw.get("keep_session", False),
                kw.get("model_override"),
                kw.get("authorized_by"),
            )


SCHED = agent("delivery-scheduler-w1-ps", "w1:pS", kind="omp", status="working")


class ProfileTest(Case):
    def test_whole_entry_override_and_model_required(self) -> None:
        local = self.dir / "local.yaml"
        local.write_text("profiles:\n  arch: {kind: codex, args: ['-m', 'gpt-x']}\n", encoding="utf-8")
        self.assertEqual(
            MS.load_profile("arch", [self.dir / "global.yaml", local]),
            {"kind": "codex", "args": ["-m", "gpt-x"]},
        )
        with self.assertRaisesRegex(MS.ClaimError, "没写模型"):
            MS.load_profile("nomodel", [self.dir / "global.yaml"])
        with self.assertRaisesRegex(MS.ClaimError, "没有角色"):
            MS.load_profile("ghost", [self.dir / "global.yaml"])
        with self.assertRaisesRegex(MS.ClaimError, "入口启动"):
            MS.load_profile("scheduler", [self.dir / "global.yaml"])

    def test_droid_model_comes_from_settings_file(self) -> None:
        settings = self.dir / "droid.json"
        settings.write_text(
            '{"sessionDefaultSettings": {"model": "claude-opus-5-5", "reasoningEffort": "low"}}',
            encoding="utf-8",
        )
        cfg = self.dir / "droid.yaml"
        cfg.write_text(
            f"profiles:\n  dev-mini: {{kind: droid, args: ['--settings', '{settings}', '--auto', 'high']}}\n"
            "  bad: {kind: droid, args: ['--settings', '/nope.json']}\n",
            encoding="utf-8",
        )
        profile = MS.load_profile("dev-mini", [cfg])
        self.assertEqual(MS.model_of(profile["args"]), "claude-opus-5-5")
        self.assertEqual(MS.pane_label("dev-mini", profile["args"], "#453"), "dev-mini-claude-opus-5-5-#453")
        with self.assertRaisesRegex(MS.ClaimError, "没写模型"):
            MS.load_profile("bad", [cfg])
        with self.assertRaisesRegex(MS.ClaimError, "--settings"):
            MS.override_model(profile["args"], "x/y")

    def test_label(self) -> None:
        self.assertEqual(MS.pane_label("dev", ["--model", "jc-gpt/gpt-6.1-sol"], "#453"), "dev-gpt-6.1-sol-#453")
        self.assertEqual(
            MS.pane_label("dev", ["--model", "jc-gpt/gpt-6.1-sol"], "核查最小范围", "#453"),
            "dev-gpt-6.1-sol-#453 核查最小范围",
        )


class ClaimTest(Case):
    def test_reuses_idle_arch_by_name_even_if_title_changed(self) -> None:
        """#453 事故：架构师标题被改动时仍按登记名识别并干净重启（先关旧子代理再同名称新建）。"""
        arch = agent("i453-arch", "w1:pT", parent="w1:pS") | {"terminal_title": "Issue 453 AI生成水印"}
        fake = FakeHerdr([SCHED, agent("delivery-dev-w1-pd", "w1:pD", kind="omp", parent="w1:pS"), arch])
        out = self.run_claim(fake)
        self.assertEqual((out["action"], out["name"]), ("restarted", "i453-arch"))
        self.assertEqual(fake.closed, ["w1:pT"])
        (start,) = fake.started
        self.assertEqual(start["name"], "i453-arch")
        self.assertEqual(start["parent"], "w1:pS")
        self.assertEqual(start["keep"], False)
        self.assertEqual(start["no_notify"], True)
        self.assertEqual(start["outlive_parent"], True)
        self.assertEqual(start["terminal_env"]["AGENTS_MEMORY_QUIET"], "1")
        self.assertIn("PATH", start["terminal_env"])
        self.assertEqual(start["argv"], ["claude", "--model", "claude-opus-5-5", "--effort", "medium"])

    def test_creates_sidebar_subagent_with_profile_args_and_labels(self) -> None:
        fake = FakeHerdr([SCHED, agent("delivery-arch-w1-pt", "w1:pT", status="working", parent="w1:pS")])
        out = self.run_claim(fake, "dev")
        self.assertEqual((out["action"], out["name"]), ("created", "i453-dev"))
        (start,) = fake.started
        self.assertEqual(start["argv"], ["omp", "--model", "jc-gpt/gpt-6.1-sol", "--thinking", "low"])
        self.assertEqual(start["parent"], "w1:pS")
        self.assertEqual(start["labels"]["hwf.role"], "dev")
        self.assertEqual(start["labels"]["hwf.issue"], "453")
        self.assertEqual(start["labels"]["hwf.scheduler"], SCHED["name"])
        self.assertEqual(start["labels"]["hwf.title"], "dev-gpt-6.1-sol-#453核查")
        self.assertEqual(
            fake.layout_titles,
            [{"terminal_id": out["pane_id"], "title": "i453-dev", "parent_terminal_id": "w1:pS", "tab_id": "w1:t1"}],
        )

    def test_excluded_member_counts_as_busy(self) -> None:
        fake = FakeHerdr([SCHED, agent("i453-arch", "w1:pT", parent="w1:pS")])
        out = self.run_claim(fake, exclude=["i453-arch"])
        self.assertEqual(out["action"], "created")
        self.assertEqual(out["name"], "i453-arch-2")
        self.assertEqual(out["other_same_role"], ["i453-arch"])

    def test_other_schedulers_members_are_not_reused(self) -> None:
        other = agent("delivery-arch-w1-px", "w1:pX", tab="w1:t5", parent="w1:pOTHER")
        fake = FakeHerdr([SCHED, other])
        self.assertEqual(self.run_claim(fake)["action"], "created")
        MS.record({"pane_id": "w1:pX", "tab_id": "w1:t5"}, "delivery-scheduler-other", "arch")
        fake = FakeHerdr([SCHED, agent("delivery-arch-w1-px", "w1:pX")])  # 同 tab 但登记簿归别人
        self.assertEqual(self.run_claim(fake)["action"], "created")

    def test_registry_extends_team_to_other_tabs(self) -> None:
        MS.record({"pane_id": "w1:pD", "tab_id": "w1:t2"}, SCHED["name"], "dev")
        fake = FakeHerdr([SCHED, agent("i453-arch", "w1:pA", tab="w1:t2")])
        self.assertEqual(self.run_claim(fake)["action"], "restarted")

    def test_keep_session_only_when_running_args_match(self) -> None:
        arch = agent("i453-arch", "w1:pT", parent="w1:pS")
        fake = FakeHerdr([SCHED, arch])
        fake.argv["w1:pT"] = ["claude", "--model", "claude-opus-5-5", "--effort", "medium", "--x"]
        self.assertEqual(self.run_claim(fake, keep_session=True)["action"], "kept")
        self.assertFalse(fake.started)
        self.assertTrue(fake.label_updates)
        self.assertEqual(
            fake.layout_titles,
            [{"terminal_id": "w1:pT", "title": "i453-arch", "parent_terminal_id": "w1:pS", "tab_id": "w1:t1"}],
        )

        fake = FakeHerdr([SCHED, agent("i453-arch", "w1:pT", parent="w1:pS")])  # 跑的是 sol：必须重启
        self.assertEqual(self.run_claim(fake, keep_session=True)["action"], "restarted")

        wrong_kind = FakeHerdr([SCHED, agent("i453-arch", "w1:pT", kind="codex", parent="w1:pS")])
        wrong_kind.argv["w1:pT"] = ["codex", "--model", "claude-opus-5-5", "--effort", "medium"]
        self.assertEqual(self.run_claim(wrong_kind, keep_session=True)["action"], "restarted")

    def test_model_override_needs_authorization(self) -> None:
        with self.assertRaisesRegex(MS.ClaimError, "authorized-by"):
            self.run_claim(FakeHerdr([SCHED]), "dev", model_override="x/y")
        fake = FakeHerdr([SCHED])
        out = self.run_claim(fake, "dev", model_override="jc-gpt/gpt-6-astra", authorized_by="note_1")
        (start,) = fake.started
        self.assertEqual(start["argv"], ["omp", "--model", "jc-gpt/gpt-6-astra", "--thinking", "low"])
        self.assertEqual(out["label"], "dev-gpt-6-astra-#453核查")

    def test_tab_must_carry_issue_number(self) -> None:
        with self.assertRaisesRegex(MS.ClaimError, "name-tab.py"):
            self.run_claim(FakeHerdr([SCHED], tab="hwf-agent"))
        self.assertEqual(self.run_claim(FakeHerdr([SCHED], tab="待建issue 调度 新需求"))["name"], "new-arch")

    def test_name_taken_gets_suffix(self) -> None:
        busy = agent("i453-arch", "w1:pT", status="working", parent="w1:pS")
        fake = FakeHerdr([SCHED, busy])
        out = self.run_claim(fake)
        self.assertEqual(out["name"], "i453-arch-2")
        self.assertEqual(fake.started[0]["parent"], "w1:pS")

    def test_dev_does_not_claim_dev_fe(self) -> None:
        fake = FakeHerdr([
            SCHED,
            agent("delivery-dev-fe-w1-pv", "w1:pV", kind="omp", parent="w1:pS"),
            agent("i453-dev-fe", "w1:pW", kind="omp", parent="w1:pS"),
        ])
        self.assertEqual(self.run_claim(fake, "dev")["action"], "created")

    def test_dev_does_not_claim_dev_mini(self) -> None:
        fake = FakeHerdr([SCHED, agent("i453-dev-mini", "w1:pM", kind="droid", parent="w1:pS")])
        self.assertEqual(self.run_claim(fake, "dev")["action"], "created")

    def test_pre_issue_member_upgraded_to_issue_name_via_clean_restart(self) -> None:
        fake = FakeHerdr([SCHED, agent("new-arch", "w1:pT", parent="w1:pS")])
        fake.argv["w1:pT"] = ["claude", "--model", "claude-opus-5-5", "--effort", "medium"]
        out = self.run_claim(fake, keep_session=True)
        self.assertEqual((out["action"], out["name"]), ("restarted", "i453-arch"))
        self.assertEqual(fake.closed, ["w1:pT"])
        self.assertEqual(fake.started[0]["name"], "i453-arch")

    def test_other_issue_member_is_not_reused(self) -> None:
        """2026-11-09 #453：#464 还没收尾的开发绝不被拉来复用。"""
        fake = FakeHerdr([SCHED, agent("i464-dev", "w1:pD", kind="omp", status="done", parent="w1:pS")])
        out = self.run_claim(fake, "dev")
        self.assertEqual((out["action"], out["name"]), ("created", "i453-dev"))
        self.assertEqual(out["other_same_role"], ["i464-dev"])
        self.assertEqual(fake.closed, [])

    def test_legacy_name_is_not_reused(self) -> None:
        fake = FakeHerdr([SCHED, agent("delivery-arch-w1-pt", "w1:pT", parent="w1:pS")])
        self.assertEqual(self.run_claim(fake)["action"], "created")

    def test_member_in_other_worktree_restarts_in_target_cwd(self) -> None:
        fake = FakeHerdr([SCHED, agent("i453-dev", "w1:pD", kind="omp", parent="w1:pS")])
        fake.cwd["w1:pD"] = str(self.dir / "old-worktree")
        fake.argv["w1:pD"] = ["omp", "--model", "jc-gpt/gpt-6.1-sol", "--thinking", "low"]
        # 跨目录时即使传 keep_session=True 也必须关闭旧子代理并在目标目录以同名称重启
        out = self.run_claim(fake, "dev", keep_session=True)
        self.assertEqual((out["action"], out["name"]), ("restarted", "i453-dev"))
        self.assertEqual(fake.closed, ["w1:pD"])
        self.assertEqual(os.path.realpath(fake.started[0]["cwd"]), os.path.realpath(self.dir))

    def test_prefers_same_cwd_idle_and_prunes_cross_cwd_duplicates(self) -> None:
        fake = FakeHerdr([
            SCHED,
            agent("i453-dev", "w1:pOLD", kind="omp", status="done", parent="w1:pS"),
            agent("i453-dev-2", "w1:pCUR", kind="omp", status="idle", parent="w1:pS"),
        ])
        fake.cwd["w1:pOLD"] = str(self.dir / "old-worktree")
        fake.cwd["w1:pCUR"] = str(self.dir)
        fake.argv["w1:pCUR"] = ["omp", "--model", "jc-gpt/gpt-6.1-sol", "--thinking", "low"]
        out = self.run_claim(fake, "dev", keep_session=True)
        self.assertEqual((out["action"], out["name"], out["pane_id"]), ("kept", "i453-dev-2", "w1:pCUR"))
        self.assertEqual(out["pruned_idle"], ["i453-dev"])

    def test_caller_must_be_registered_scheduler(self) -> None:
        fake = FakeHerdr([agent("delivery-dev-w1-ps", "w1:pS", kind="omp")])
        with self.assertRaisesRegex(MS.ClaimError, "调度者"):
            self.run_claim(fake)

    def test_prunes_extra_unexcluded_idle_duplicates_and_dead_registry_panes(self) -> None:
        MS.record({"pane_id": "w1:pDEAD", "tab_id": "w1:t1"}, SCHED["name"], "dev")
        MS.record({"pane_id": "w1:pD2", "tab_id": "w1:t1"}, SCHED["name"], "dev")
        MS.record({"pane_id": "w1:pD3", "tab_id": "w1:t1"}, SCHED["name"], "dev")
        fake = FakeHerdr([
            SCHED,
            agent("i453-dev-3", "w1:pD3", kind="omp", status="done", parent="w1:pS"),
            agent("i453-dev", "w1:pD1", kind="omp", status="idle", parent="w1:pS"),
            agent("i453-dev-2", "w1:pD2", kind="omp", status="done", parent="w1:pS"),
            agent("i453-dev-4", "w1:pD4", kind="omp", status="idle", parent="w1:pS"),
        ])
        out = self.run_claim(fake, "dev", exclude=["i453-dev-4"])
        self.assertEqual((out["action"], out["name"]), ("restarted", "i453-dev"))
        self.assertEqual(out["pruned_idle"], ["i453-dev-2", "i453-dev-3"])
        self.assertEqual(out["other_same_role"], ["i453-dev-4"])
        reg = MS.read_registry()
        self.assertEqual(set(reg.keys()), {out["pane_id"]})
        self.assertEqual(reg[out["pane_id"]].get("issue"), "#453")

    def test_claim_also_prunes_duplicate_idle_panes_of_sibling_roles(self) -> None:
        fake = FakeHerdr([
            SCHED,
            agent("i453-arch", "w1:pA1", status="idle", parent="w1:pS"),
            agent("i453-arch-2", "w1:pA2", status="done", parent="w1:pS"),
            agent("i453-test", "w1:pT1", kind="omp", status="idle", parent="w1:pS"),
            agent("i453-test-2", "w1:pT2", kind="omp", status="done", parent="w1:pS"),
            agent("i453-test-3", "w1:pT3", kind="omp", status="working", parent="w1:pS"),
        ])
        out = self.run_claim(fake, "dev")
        self.assertEqual((out["action"], out["name"]), ("created", "i453-dev"))
        self.assertEqual(sorted(out["pruned_idle"]), ["i453-arch-2", "i453-test-2"])
        remaining_names = {a["name"] for a in fake.agents}
        self.assertEqual(remaining_names, {"delivery-scheduler-w1-ps", "i453-arch", "i453-test", "i453-test-3", "i453-dev"})

    def test_agy_adds_session_trusted_workspace_and_supports_keep_session_and_override(self) -> None:
        cfg = self.dir / "agy.yaml"
        cfg.write_text(
            "profiles:\n"
            "  arch: {kind: agy, args: ['--model', 'gemini-4-neon-xhigh', '--effort', 'xhigh', '--dangerously-skip-permissions']}\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"HWF_GLOBAL_CONFIG": str(cfg)}):
            fake = FakeHerdr([SCHED])
            out = self.run_claim(fake, "arch")
            self.assertEqual((out["action"], out["kind"]), ("created", "agy"))
            self.assertEqual(out["label"], "arch-gemini-4-neon-xhigh-#453核查")
            (start,) = fake.started
            started_args = start["argv"][1:]
            self.assertIn("--settings", started_args)
            settings_val = json.loads(started_args[started_args.index("--settings") + 1])
            self.assertIn(os.path.realpath(self.dir), settings_val["trustedWorkspaces"])
            self.assertEqual(settings_val["queuedMessages"], "send-immediately")

            # 同目录 --keep-session 时 running_args_match 命中已拼好 --settings 的命令行，直接复用
            out2 = self.run_claim(fake, "arch", keep_session=True)
            self.assertEqual(out2["action"], "kept")

            # --model-override 只替换 --model，保留 --effort 与 --settings，旧子代理关闭后干净重启
            old_pid = out["pane_id"]
            out3 = self.run_claim(
                fake, "arch", model_override="gemini-4-neon-high",
                authorized_by="https://git.bootingai.net/x/-/issues/453#note_1",
            )
            self.assertEqual(out3["action"], "restarted")
            self.assertIn(old_pid, fake.closed)
            self.assertIn("gemini-4-neon-high", out3["args"])
            self.assertEqual(out3["args"].count("--settings"), 1)

        explicit = ["--model", "gemini-4-neon-xhigh", "--settings", '{"trustedWorkspaces":["/x"]}']
        self.assertEqual(MS.prepare_launch_args("agy", explicit, str(self.dir)), explicit)

    def test_codex_always_injects_no_daemon(self) -> None:
        self.assertEqual(
            MS.prepare_launch_args("codex", ["-m", "gpt-6.2-sol"], str(self.dir)),
            ["--no-daemon", "-m", "gpt-6.2-sol"],
        )
        self.assertEqual(
            MS.prepare_launch_args("codex", ["--no-daemon", "-m", "gpt-6.2-sol"], str(self.dir)),
            ["--no-daemon", "-m", "gpt-6.2-sol"],
        )


if __name__ == "__main__":
    unittest.main()

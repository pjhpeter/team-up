#!/usr/bin/env python3
"""临时只读讨论对手 scripts/discuss-peer.py 单元测试。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HWF_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = HWF_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import herdr_runtime as HR
import role_config as RC


def _load_discuss_peer():
    spec = importlib.util.spec_from_file_location("hwf_discuss_peer_test", SCRIPTS_DIR / "discuss-peer.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DP = _load_discuss_peer()


class FakeHR:
    HerdrRuntimeError = HR.HerdrRuntimeError
    is_not_found_error = staticmethod(HR.is_not_found_error)

    def __init__(self, *, parent_tid: str = "t-parent") -> None:
        self.parent_tid = parent_tid
        self.terminals: dict[str, dict] = {}
        if parent_tid:
            self.terminals[parent_tid] = {
                "pane_id": parent_tid,
                "address": parent_tid,
                "name": "direct-team-up-d1",
                "tab_id": "tb-1",
                "space_id": "sp-1",
                "labels": {"herdr.tab": "tb-1", "herdr.space": "sp-1", "hwf.tab_label": "direct team-up d1"},
                "agent_status": "idle",
                "state": "live",
            }
        self.sent: list[tuple[str, str]] = []
        self.closed: list[str] = []
        self.synced_titles: list[tuple[str, str]] = []
        self.ready_error: Exception | None = None
        self.seq = 0

    def current_terminal_id(self) -> str:
        return self.parent_tid

    def team_terminal_env(self) -> dict[str, str]:
        return {"AGENTS_MEMORY_QUIET": "1"}

    def start_terminal(self, *, argv, cwd, name=None, labels=None, parent=None, **kw):
        self.seq += 1
        tid = f"t-peer-{self.seq}"
        rec = {
            "pane_id": tid,
            "address": tid,
            "name": name or tid,
            "argv": list(argv),
            "cwd": cwd,
            "parent": parent or "",
            "labels": dict(labels or {}),
            "agent": argv[0] if argv else "",
            "agent_status": "idle",
            "state": "live",
        }
        self.terminals[tid] = rec
        return dict(rec)

    def sync_pane_title(self, pane_id: str, name: str, **kw) -> None:
        self.synced_titles.append((pane_id, name))

    def wait_until_ready(self, target: str, **kw):
        if self.ready_error is not None:
            raise self.ready_error
        return self.get_terminal(target)

    def _find(self, target: str) -> dict:
        if target in self.terminals:
            return self.terminals[target]
        for rec in self.terminals.values():
            if rec.get("name") == target:
                return rec
        raise HR.HerdrRuntimeError(f"terminal not found: {target}", returncode=1, kind="not_found")

    def get_terminal(self, target: str, **kw):
        return dict(self._find(target))

    def list_terminals(self, **kw):
        return [dict(v) for v in self.terminals.values()]

    def send_text(self, target: str, text: str, **kw):
        rec = self._find(target)
        self.sent.append((rec["pane_id"], text))
        return {"ok": True}

    def read_screen(self, target: str, **kw) -> str:
        self._find(target)
        return "screen fallback content"

    def close_terminal(self, target: str, **kw) -> None:
        rec = self._find(target)
        self.closed.append(rec["pane_id"])
        self.terminals.pop(rec["pane_id"], None)


class FakeWait:
    def __init__(self, code: int = 0, msg: str = "done") -> None:
        self.code = code
        self.msg = msg
        self.calls: list[tuple] = []

    def wait(self, target, until, repo, task):
        self.calls.append((target, set(until), repo, task))
        return self.code, self.msg


class FakeSettle:
    def __init__(self, reply: str | None = "对手完整研判正文", source: str = "session") -> None:
        self.reply = reply
        self.source = source
        self.calls: list[dict] = []

    def read_reply(self, info, screen, *, min_reply_ts: float = 0.0):
        self.calls.append({"pane": info.get("pane_id"), "min_reply_ts": min_reply_ts})
        return self.reply, self.source


class DiscussPeerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "hwf"
        self.home.mkdir()
        self.repo = self.root / "demo-repo"
        self.repo.mkdir()
        (self.home / "roles.yaml").write_text(
            """
default_profile: scheduler
team:
  scheduler:
    tool: agy
    model: gemini-4-neon-medium
  discuss:
    tool: codex
    model: gpt-6.2-astra
    thinking: high
    auto_compact_tokens: 200000
""",
            encoding="utf-8",
        )
        RC.clear_cache()

    def tearDown(self) -> None:
        RC.clear_cache()
        self.tmp.cleanup()

    def test_resolve_peer_profile_reads_local_override_and_clean_tool_switch(self) -> None:
        (self.home / "roles.local.yaml").write_text(
            """
team:
  discuss:
    tool: pi
    model: jc-gpt/gpt-6.3-astra
    thinking: xhigh
""",
            encoding="utf-8",
        )
        RC.clear_cache()

        prof = DP.resolve_peer_profile("discuss", cwd=str(self.repo), hwf_home=self.home)
        self.assertEqual(prof["kind"], "pi")
        self.assertEqual(prof["model"], "jc-gpt/gpt-6.3-astra")
        self.assertIn("--approve", prof["args"])
        self.assertNotIn("model_auto_compact_token_limit", " ".join(prof["args"]))

        # 命令行切换 tool 时丢弃旧工具专属参数
        sw = DP.resolve_peer_profile(
            "discuss",
            cwd=str(self.repo),
            hwf_home=self.home,
            tool_override="agy",
            model_override="gemini-4-neon-xhigh",
            thinking_override="xhigh",
        )
        self.assertEqual(sw["kind"], "agy")
        self.assertIn("--effort", sw["args"])
        self.assertIn("--settings", sw["args"])
        self.assertNotIn("--approve", sw["args"])

    def test_start_with_long_brief_auto_dumps_waits_and_collects_reply(self) -> None:
        hr = FakeHR(parent_tid="t-parent")
        wait_mod = FakeWait(0, "ok")
        settle_mod = FakeSettle("第一轮挑刺结果：发现 2 处盲区。", "session")
        long_brief = "核心事实：" + ("A" * (DP.INLINE_PROMPT_LIMIT + 100))

        res = DP.start_peer(
            cwd=str(self.repo),
            topic="OpenUI",
            name="peer-openui-test",
            brief=long_brief,
            wait=True,
            hwf_home=self.home,
            hr_mod=hr,
            wait_mod=wait_mod,
            settle_mod=settle_mod,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["name"], "peer-openui-test")
        self.assertEqual(res["tool"], "codex")
        self.assertTrue(res["sent"])
        # 超长 brief 自动落盘并只发短路径
        self.assertTrue(Path(res["brief_file"]).is_file())
        self.assertIn(res["brief_file"], hr.sent[0][1])
        self.assertIn("严禁修改任何本地代码", hr.sent[0][1])
        # 回复落盘可读，且 member-wait 不带 repo/task（不写交付 STATE.md）
        self.assertEqual(wait_mod.calls[0][2:], (None, None))
        reply_path = Path(res["reply_path"])
        self.assertTrue(reply_path.is_file())
        self.assertIn("发现 2 处盲区", reply_path.read_text(encoding="utf-8"))
        # 临时窗格带 hwf.ephemeral=1 且挂在父终端下方
        peer_term = hr.terminals[res["pane_id"]]
        self.assertEqual(peer_term["labels"]["hwf.ephemeral"], "1")
        self.assertEqual(peer_term["labels"]["hwf.parent"], "t-parent")
        self.assertEqual(peer_term["parent"], "t-parent")
        self.assertEqual(hr.synced_titles, [(res["pane_id"], "peer-openui-test")])

    def test_start_cleans_up_terminal_when_ready_fails(self) -> None:
        hr = FakeHR(parent_tid="t-parent")
        hr.ready_error = HR.HerdrRuntimeError("startup timeout")
        with self.assertRaises(HR.HerdrRuntimeError):
            DP.start_peer(cwd=str(self.repo), name="peer-fail-1", hwf_home=self.home, hr_mod=hr)
        self.assertEqual(hr.closed, ["t-peer-1"])
        self.assertNotIn("t-peer-1", hr.terminals)

    def test_ask_multi_round_and_refuses_non_ephemeral_terminal(self) -> None:
        hr = FakeHR(parent_tid="t-parent")
        wait_mod = FakeWait(0, "ok")
        settle_mod = FakeSettle("第2轮收敛意见", "session")

        started = DP.start_peer(cwd=str(self.repo), name="peer-r2", hwf_home=self.home, hr_mod=hr)
        ask_res = DP.ask_peer(
            started["name"],
            prompt="请复核第 2 点假设。",
            hwf_home=self.home,
            hr_mod=hr,
            wait_mod=wait_mod,
            settle_mod=settle_mod,
        )
        self.assertTrue(ask_res["ok"])
        self.assertEqual(ask_res["round"], 1)
        self.assertEqual(Path(ask_res["reply_path"]).read_text(encoding="utf-8").strip(), "第2轮收敛意见")

        # 拒绝向非 hwf.ephemeral=1 的普通终端发 ask
        with self.assertRaises(DP.DiscussPeerError):
            DP.ask_peer("t-parent", prompt="误操作主终端", hwf_home=self.home, hr_mod=hr)

    def test_list_and_close_only_touch_ephemeral_peers(self) -> None:
        hr = FakeHR(parent_tid="t-parent")
        # 另一个父终端的临时对手
        hr.terminals["t-other-peer"] = {
            "pane_id": "t-other-peer",
            "address": "t-other-peer",
            "name": "peer-other",
            "parent": "t-other-parent",
            "labels": {"hwf.ephemeral": "1", "hwf.parent": "t-other-parent", "hwf.role": "discuss"},
            "agent_status": "idle",
            "state": "live",
        }
        # 普通非临时子终端（例如交付成员），严禁被 close 误关
        hr.terminals["t-normal-child"] = {
            "pane_id": "t-normal-child",
            "address": "t-normal-child",
            "name": "i100-dev",
            "parent": "t-parent",
            "labels": {"hwf.role": "dev"},
            "agent_status": "idle",
            "state": "live",
        }

        s1 = DP.start_peer(cwd=str(self.repo), name="peer-mine-1", hwf_home=self.home, hr_mod=hr)
        wait_state = self.home / "state" / "member-wait" / f"{s1['pane_id']}.json"
        wait_state.parent.mkdir(parents=True, exist_ok=True)
        wait_state.write_text("{}", encoding="utf-8")

        mine = DP.list_peers(include_all=False, hr_mod=hr)
        self.assertEqual([m["name"] for m in mine], ["peer-mine-1"])
        all_items = DP.list_peers(include_all=True, hr_mod=hr)
        self.assertEqual(sorted(m["name"] for m in all_items), ["peer-mine-1", "peer-other"])

        # 指定关闭普通终端会被安全拦截
        bad = DP.close_peers(["i100-dev"], hwf_home=self.home, hr_mod=hr)
        self.assertFalse(bad["ok"])
        self.assertIn("t-normal-child", hr.terminals)

        # --all-mine 仅关自己名下的 hwf.ephemeral=1，保留他人的与普通子终端
        res = DP.close_peers(all_mine=True, hwf_home=self.home, hr_mod=hr)
        self.assertTrue(res["ok"])
        self.assertEqual(res["closed"], ["peer-mine-1"])
        self.assertNotIn(s1["pane_id"], hr.terminals)
        self.assertIn("t-other-peer", hr.terminals)
        self.assertIn("t-normal-child", hr.terminals)
        self.assertFalse(wait_state.exists())

    def test_multi_peer_parallel_start_ask_and_collect_all_mine(self) -> None:
        hr = FakeHR(parent_tid="t-parent")
        wait_mod = FakeWait(0, "ok")

        class PerPeerSettle:
            def read_reply(self, info, screen, *, min_reply_ts: float = 0.0):
                nm = info.get("name")
                return f"来自 {nm} 的独立观点（ts>={min_reply_ts > 0}）", "session"

        settle_mod = PerPeerSettle()

        p1 = DP.start_peer(
            cwd=str(self.repo),
            topic="方案讨论",
            perspective="架构与工程落地",
            name="peer-arch-1",
            brief="请评估架构方案。",
            wait=False,
            hwf_home=self.home,
            hr_mod=hr,
        )
        p2 = DP.start_peer(
            cwd=str(self.repo),
            topic="方案讨论",
            perspective="产品体验与安全边界",
            name="peer-sec-2",
            brief="请评估安全与体验。",
            wait=False,
            hwf_home=self.home,
            hr_mod=hr,
        )
        self.assertTrue(p1["ok"] and p2["ok"])
        self.assertEqual(p1["perspective"], "架构与工程落地")
        self.assertIn("本次专属视角：架构与工程落地", hr.sent[0][1])
        self.assertIn("本次专属视角：产品体验与安全边界", hr.sent[1][1])

        # 并发收稿第 1 轮（触发 ThreadPoolExecutor，验证子线程不触发 signal 异常）
        r1 = DP.collect_peers(
            all_mine=True,
            hwf_home=self.home,
            hr_mod=hr,
            wait_mod=wait_mod,
            settle_mod=settle_mod,
        )
        self.assertTrue(r1["ok"])
        self.assertEqual(len(r1["results"]), 2)
        by_name = {it["name"]: it for it in r1["results"]}
        self.assertEqual(by_name["peer-arch-1"]["round"], 1)
        self.assertEqual(by_name["peer-arch-1"]["perspective"], "架构与工程落地")
        self.assertIn("来自 peer-arch-1 的独立观点", Path(by_name["peer-arch-1"]["reply_path"]).read_text(encoding="utf-8"))
        self.assertIn("来自 peer-sec-2 的独立观点", Path(by_name["peer-sec-2"]["reply_path"]).read_text(encoding="utf-8"))

        # 第 2 轮并行 --no-wait 追问 + collect 指定目标收稿
        a1 = DP.ask_peer("peer-arch-1", prompt="第2轮聚焦一致性", wait=False, hwf_home=self.home, hr_mod=hr)
        a2 = DP.ask_peer("peer-sec-2", prompt="第2轮聚焦权限边界", wait=False, hwf_home=self.home, hr_mod=hr)
        self.assertEqual(a1["round"], 2)
        self.assertEqual(a2["round"], 2)

        out_dir = self.root / "collected-r2"
        r2 = DP.collect_peers(
            ["peer-arch-1", "peer-sec-2"],
            out_dir=str(out_dir),
            hwf_home=self.home,
            hr_mod=hr,
            wait_mod=wait_mod,
            settle_mod=settle_mod,
        )
        self.assertTrue(r2["ok"])
        self.assertTrue((out_dir / "peer-arch-1-r2-reply.md").is_file())
        self.assertTrue((out_dir / "peer-sec-2-r2-reply.md").is_file())

    def test_max_rounds_default_local_override_cli_override_and_checkpoint(self) -> None:
        hr = FakeHR(parent_tid="t-parent")
        wait_mod = FakeWait(0, "ok")
        settle_mod = FakeSettle("本轮讨论回应", "session")

        # 1. 未配置 max_rounds 时默认 5
        p_def = DP.start_peer(
            cwd=str(self.repo),
            name="peer-default-r",
            brief="首轮盲审",
            wait=False,
            hwf_home=self.home,
            hr_mod=hr,
        )
        self.assertEqual(p_def["max_rounds"], 5)
        self.assertEqual(p_def["round"], 1)
        self.assertFalse(p_def["checkpoint_reached"])
        listed = DP.list_peers(include_all=False, hwf_home=self.home, hr_mod=hr)
        self.assertEqual(listed[0]["round"], 1)
        self.assertEqual(listed[0]["max_rounds"], 5)

        # 2. roles.local.yaml 热配置 max_rounds=3 -> 达到第 3 轮触发 checkpoint_reached，且不锁死后续深挖
        (self.home / "roles.local.yaml").write_text(
            """
direct_agents:
  discuss:
    tool: agy
    model: gemini-4-neon-xhigh
    max_rounds: 3
""",
            encoding="utf-8",
        )
        RC.clear_cache()

        p_cfg = DP.start_peer(
            cwd=str(self.repo),
            name="peer-cfg-r",
            brief="第1轮盲审",
            wait=False,
            hwf_home=self.home,
            hr_mod=hr,
        )
        self.assertEqual(p_cfg["max_rounds"], 3)
        self.assertFalse(p_cfg["checkpoint_reached"])

        c1 = DP.collect_peers(["peer-cfg-r"], hwf_home=self.home, hr_mod=hr, wait_mod=wait_mod, settle_mod=settle_mod)
        self.assertFalse(c1["checkpoint_reached"])
        self.assertEqual(c1["results"][0]["max_rounds"], 3)

        a2 = DP.ask_peer("peer-cfg-r", prompt="第2轮聚焦分歧", hwf_home=self.home, hr_mod=hr, wait_mod=wait_mod, settle_mod=settle_mod)
        self.assertEqual(a2["round"], 2)
        self.assertEqual(a2["max_rounds"], 3)
        self.assertFalse(a2["checkpoint_reached"])

        a3 = DP.ask_peer("peer-cfg-r", prompt="第3轮继续收敛", hwf_home=self.home, hr_mod=hr, wait_mod=wait_mod, settle_mod=settle_mod)
        self.assertEqual(a3["round"], 3)
        self.assertEqual(a3["max_rounds"], 3)
        self.assertTrue(a3["checkpoint_reached"])

        c3 = DP.collect_peers(["peer-cfg-r"], hwf_home=self.home, hr_mod=hr, wait_mod=wait_mod, settle_mod=settle_mod)
        self.assertTrue(c3["checkpoint_reached"])

        # 用户拍板继续深挖：允许发第 4 轮，并可动态调高 max_rounds=6
        a4 = DP.ask_peer(
            "peer-cfg-r",
            prompt="用户拍板继续深挖第 2 方向",
            max_rounds=6,
            hwf_home=self.home,
            hr_mod=hr,
            wait_mod=wait_mod,
            settle_mod=settle_mod,
        )
        self.assertTrue(a4["ok"])
        self.assertEqual(a4["round"], 4)
        self.assertEqual(a4["max_rounds"], 6)
        self.assertFalse(a4["checkpoint_reached"])

        # 3. 非法 max_rounds 被拦截
        with self.assertRaises(DP.DiscussPeerError):
            DP.start_peer(cwd=str(self.repo), name="peer-bad-r", max_rounds=0, hwf_home=self.home, hr_mod=hr)

    def test_cli_start_validation_and_json_output(self) -> None:
        with patch.object(DP, "list_peers", return_value=[]):
            rc = DP.main(["list", "--json"])
            self.assertEqual(rc, 0)
        rc_bad = DP.main(["start", "--wait", "--cwd", str(self.repo)])
        self.assertEqual(rc_bad, 1)
        rc_bad_rounds = DP.main(["start", "--max-rounds", "0", "--cwd", str(self.repo)])
        self.assertEqual(rc_bad_rounds, 1)


if __name__ == "__main__":
    unittest.main()

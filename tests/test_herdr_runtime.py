#!/usr/bin/env python3
"""herdr_runtime.py 单元测试（含归一化、错误处理、会话定位与真实隔离 hc 集成冒烟）。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import herdr_runtime as HR


class NormalizationTests(unittest.TestCase):
    def test_normalize_get_payload_with_status_object_and_labels(self) -> None:
        raw = {
            "address": "t7",
            "name": "i589-dev",
            "state": "live",
            "status": {"state": "idle", "app": "codex"},
            "cwd": "/repo/wt",
            "foreground": {"cwd": "/repo/wt/sub", "name": "codex", "pid": 42},
            "argv": ["codex", "--no-daemon", "-m", "gpt-6.2-sol"],
            "pid": 42,
            "created_ms": 1700000000000,
            "parent": "t3",
            "reported": True,
            "labels": {
                "herdr.space": "sp1",
                "herdr.tab": "tb1",
                "hwf.role": "dev",
                "hwf.issue": "589",
                "hwf.title": "dev-gpt-6.2-sol-#589",
                "hwf.session": "sess-xyz",
            },
        }
        norm = HR.normalize_terminal(raw)
        self.assertEqual(norm["pane_id"], "t7")
        self.assertEqual(norm["address"], "t7")
        self.assertEqual(norm["agent"], "codex")
        self.assertEqual(norm["agent_status"], "idle")
        self.assertTrue(norm["interactive_ready"])
        self.assertEqual(norm["space_id"], "sp1")
        self.assertEqual(norm["workspace_id"], "sp1")
        self.assertEqual(norm["tab_id"], "tb1")
        self.assertEqual(norm["cwd"], "/repo/wt")
        self.assertEqual(norm["foreground_cwd"], "/repo/wt/sub")
        self.assertEqual(norm["label"], "dev-gpt-6.2-sol-#589")
        self.assertEqual(norm["agent_session"], {"agent": "codex", "kind": "id", "value": "sess-xyz"})
        self.assertTrue(HR.is_agent_terminal(norm))

    def test_normalize_ls_payload_string_status_and_plain_shell(self) -> None:
        payload = json.dumps({
            "hidden_finished": 0,
            "terminals": [
                {"address": "t1", "agent": "zsh", "cwd": "/tmp", "state": "live", "turn": 0},
                {"address": "t2", "agent": "antigravity-cli", "name": "delivery-scheduler-a1", "cwd": "/repo", "state": "live", "status": "working"},
            ],
        })
        terms = HR.parse_hc_list_payload(payload)
        self.assertEqual(len(terms), 2)
        self.assertFalse(HR.is_agent_terminal(terms[0]))
        self.assertEqual(terms[0]["agent_status"], "unknown")
        self.assertTrue(HR.is_agent_terminal(terms[1]))
        self.assertEqual(terms[1]["agent"], "agy")
        self.assertEqual(terms[1]["agent_status"], "working")

    def test_extract_read_text_formats(self) -> None:
        self.assertEqual(HR.extract_read_text('{"complete":true,"text":"hello\\nworld"}'), "hello\nworld")
        self.assertEqual(HR.extract_read_text('{"result":{"text":"legacy"}}'), "legacy")
        self.assertEqual(HR.extract_read_text("plain screen"), "plain screen")

    def test_parse_hc_error_and_not_found(self) -> None:
        kind, msg = HR.parse_hc_error('{"error":{"kind":"not_found","message":"no terminal \\"t9\\"","hint":"see hc ls"}}', "")
        self.assertEqual(kind, "not_found")
        self.assertIn("no terminal", msg)
        err = HR.HerdrRuntimeError(msg, returncode=3, kind=kind)
        self.assertTrue(HR.is_not_found_error(err))


class SessionDiscoveryTests(unittest.TestCase):
    def test_discover_codex_session_by_cwd_and_created_ms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "wt-589"
            repo.mkdir()
            now_dt = datetime.now(timezone.utc)
            iso_ts = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            fname_ts = now_dt.strftime("%Y-%m-%dT%H-%M-%S")
            sdir = root / "codex" / "sessions" / now_dt.strftime("%Y") / now_dt.strftime("%m") / now_dt.strftime("%d")
            sdir.mkdir(parents=True)
            sid = "01a24b6c-e343-7f60-b6d2-2f716d1f3d50"
            fpath = sdir / f"rollout-{fname_ts}-{sid}.jsonl"
            fpath.write_text(
                json.dumps({
                    "type": "session_meta",
                    "timestamp": iso_ts,
                    "payload": {"id": sid, "cwd": str(repo), "timestamp": iso_ts},
                }) + "\n",
                encoding="utf-8",
            )
            now_ms = int((time.time() - 5) * 1000)
            info = {"agent": "codex", "cwd": str(repo), "created_ms": now_ms, "labels": {}}
            found = HR.discover_session(info, codex_dir=str(root / "codex"), use_lsof=False)
            self.assertEqual(found, (sid, str(fpath)))

    def test_discover_droid_session_by_encoded_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo-a"
            repo.mkdir()
            enc = HR.encode_project_dir(str(repo))
            sdir = root / "factory" / "sessions" / enc
            sdir.mkdir(parents=True)
            sid = "50a112b9-135b-45b9-9daa-44170c0af1e1"
            fpath = sdir / f"{sid}.jsonl"
            fpath.write_text(json.dumps({"type": "session_start", "id": sid, "cwd": str(repo)}) + "\n", encoding="utf-8")
            info = {"agent": "droid", "cwd": str(repo), "created_ms": int((time.time() - 5) * 1000), "labels": {}}
            found = HR.discover_session(info, factory_dir=str(root / "factory"), use_lsof=False)
            self.assertEqual(found, (sid, str(fpath)))

    def test_discover_pi_session_by_encoded_dir_and_custom_session_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 路径含点号（如 .herdr worktree），Pi 编码保留点号不替换为横杠
            repo = root / ".herdr" / "worktrees" / "repo.v1"
            repo.mkdir(parents=True)
            real_repo = os.path.realpath(repo)
            self.assertEqual(
                HR.encode_pi_project_dir("/Users/demo/.herdr/worktrees/web-v1/feat.1"),
                "--Users-demo-.herdr-worktrees-web-v1-feat.1--",
            )
            pi_root = root / "pi-agent"
            sdir = pi_root / "sessions" / HR.encode_pi_project_dir(real_repo)
            sdir.mkdir(parents=True)
            sid1 = "01a2a703-4d41-72a1-a796-000000000001"
            sid2 = "01a2a703-4d41-72a1-a796-000000000002"
            f1 = sdir / f"2026-12-24T07-00-01-000Z_{sid1}.jsonl"
            f2 = sdir / f"2026-12-24T07-00-02-000Z_{sid2}.jsonl"
            touches = sdir / f"2026-12-24T07-00-02-000Z_{sid2}.jsonl.touches.json"
            f1.write_text(json.dumps({"type": "session", "version": 3, "id": sid1, "cwd": real_repo}) + "\n", encoding="utf-8")
            f2.write_text(json.dumps({"type": "session", "version": 3, "id": sid2, "cwd": real_repo}) + "\n", encoding="utf-8")
            touches.write_text("{}", encoding="utf-8")
            now = time.time()
            os.utime(f1, (now - 10, now - 10))
            os.utime(f2, (now, now))

            info = {
                "agent": "pi",
                "cwd": str(repo),
                "created_ms": int((now - 20) * 1000),
                "labels": {"hwf.session": str(f1)},
            }
            self.assertEqual(HR.discover_session(info, pi_dir=str(pi_root), use_lsof=False), (str(f1), str(f1)))
            self.assertEqual(
                HR.discover_session(info, pi_dir=str(pi_root), use_lsof=False, ignore_label=True),
                (str(f2), str(f2)),
            )

            # 通过 argv --session-dir 平铺目录存放多仓会话时，应按首行 cwd 精准隔离
            flat = root / "flat-sess"
            flat.mkdir()
            other_repo = root / "other-repo"
            other_repo.mkdir()
            f_mine = flat / f"2026-12-24T08-00-01-000Z_{sid1}.jsonl"
            f_other = flat / f"2026-12-24T08-00-02-000Z_{sid2}.jsonl"
            f_mine.write_text(json.dumps({"type": "session", "version": 3, "id": sid1, "cwd": real_repo}) + "\n", encoding="utf-8")
            f_other.write_text(json.dumps({"type": "session", "version": 3, "id": sid2, "cwd": os.path.realpath(other_repo)}) + "\n", encoding="utf-8")
            os.utime(f_mine, (now - 2, now - 2))
            os.utime(f_other, (now, now))
            info_argv = {
                "agent": "pi",
                "cwd": str(repo),
                "argv": ["pi", "--model", "jc-gpt/gpt-6.3-astra", "--session-dir", str(flat)],
                "created_ms": int((now - 20) * 1000),
                "labels": {},
            }
            self.assertEqual(HR.discover_session(info_argv, use_lsof=False), (str(f_mine), str(f_mine)))

            # 环境变量 PI_CODING_AGENT_SESSION_DIR 同样支持平铺目录按 cwd 过滤
            info_env = {"agent": "pi", "cwd": str(repo), "created_ms": int((now - 20) * 1000), "labels": {}}
            with mock.patch.dict(os.environ, {"PI_CODING_AGENT_SESSION_DIR": str(flat)}):
                self.assertEqual(HR.discover_session(info_env, use_lsof=False), (str(f_mine), str(f_mine)))


    def test_discover_session_ignore_label_finds_rotated_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "wt-rot"
            repo.mkdir()
            sdir = root / "codex" / "sessions" / "2026" / "12" / "06"
            sdir.mkdir(parents=True)
            sid1 = "01a24b6c-e343-7f60-b6d2-000000000001"
            sid2 = "01a24b6c-e343-7f60-b6d2-000000000002"
            f1 = sdir / f"rollout-2026-12-06T20-00-01-{sid1}.jsonl"
            f2 = sdir / f"rollout-2026-12-06T20-00-02-{sid2}.jsonl"
            f1.write_text(json.dumps({"type": "session_meta", "payload": {"id": sid1, "cwd": str(repo)}}) + "\n", encoding="utf-8")
            f2.write_text(json.dumps({"type": "session_meta", "payload": {"id": sid2, "cwd": str(repo)}}) + "\n", encoding="utf-8")
            now = time.time()
            os.utime(f1, (now - 10, now - 10))
            os.utime(f2, (now, now))
            info = {
                "agent": "codex",
                "cwd": str(repo),
                "created_ms": int((now - 20) * 1000),
                "labels": {"hwf.session": sid1},
            }
            # 默认优先读 hwf.session；reset-session 传入 ignore_label=True 时应发现新会话 sid2
            self.assertEqual(HR.discover_session(info, codex_dir=str(root / "codex"), use_lsof=False), (sid1, str(f1)))
            self.assertEqual(
                HR.discover_session(info, codex_dir=str(root / "codex"), use_lsof=False, ignore_label=True),
                (sid2, str(f2)),
            )

    def test_app_ipc_disabled_for_isolated_session_and_resolve_executable(self) -> None:
        self.assertIsNone(HR.app_ls(env={"HC_SESSION": "hwf-verify"}))
        ok, reason = HR.app_do("tab.rename", {"id": "t1", "name": "x"}, env={"HC_SESSION": "hwf-verify"})
        self.assertFalse(ok)
        self.assertIn("isolated", reason)
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "fake-agent-bin"
            exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            exe.chmod(0o755)
            self.assertEqual(HR.resolve_executable("fake-agent-bin", env={"PATH": tmp}), str(exe))
            self.assertEqual(HR.resolve_executable("nonexistent-xyz-bin", env={"PATH": tmp}), "nonexistent-xyz-bin")


class WaitUntilReadyTests(unittest.TestCase):
    def test_transient_blocked_recovers_to_idle_within_grace(self) -> None:
        """agy 启动期 OAuth 自动续期会短暂上报 blocked，宽限内转 idle 应放行。"""
        polls = iter([
            {"address": "t4", "state": "live", "agent_status": "blocked", "reported": True},
            {"address": "t4", "state": "live", "agent_status": "blocked", "reported": True},
            {"address": "t4", "state": "live", "agent_status": "idle", "reported": True},
        ])
        clock = iter([0.0, 0.0, 0.5])
        with (
            mock.patch.object(HR, "get_terminal", side_effect=lambda *a, **kw: next(polls)) as mock_get,
            mock.patch.object(HR, "read_screen", return_value="Signing in...") as mock_read,
            mock.patch.object(HR.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(HR.time, "sleep", return_value=None),
        ):
            info = HR.wait_until_ready("t4", timeout_s=90.0, kind="agy", poll_s=0.5)
        self.assertEqual(info["agent_status"], "idle")
        self.assertEqual(mock_get.call_count, 3)
        mock_read.assert_not_called()

    def test_persistent_blocked_beyond_grace_raises_with_screen(self) -> None:
        """连续卡在 blocked 超过宽限窗口时应等满宽限后再报错并附屏幕内容。"""
        clock = iter([0.0, 0.0, 5.0, 15.1])
        with (
            mock.patch.object(
                HR,
                "get_terminal",
                return_value={"address": "t5", "state": "live", "agent_status": "blocked", "reported": True},
            ) as mock_get,
            mock.patch.object(HR, "read_screen", return_value="Please sign in via browser"),
            mock.patch.object(HR.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(HR.time, "sleep", return_value=None),
        ):
            with self.assertRaises(HR.HerdrRuntimeError) as ctx:
                HR.wait_until_ready("t5", timeout_s=90.0, kind="agy", poll_s=0.5)
        self.assertEqual(mock_get.call_count, 3)
        self.assertIn("blocked during startup", str(ctx.exception))
        self.assertIn("Please sign in via browser", str(ctx.exception))

    def test_blocked_grace_resets_after_leaving_blocked(self) -> None:
        """离开 blocked 态后宽限计时重置，再次短暂 blocked 仍可恢复。"""
        polls = iter([
            {"address": "t6", "state": "live", "agent_status": "blocked", "reported": True},
            {"address": "t6", "state": "live", "agent_status": "working", "reported": True},
            {"address": "t6", "state": "live", "agent_status": "blocked", "reported": True},
            {"address": "t6", "state": "live", "agent_status": "blocked", "reported": True},
            {"address": "t6", "state": "live", "agent_status": "idle", "reported": True},
        ])
        # started=0.0；第 1 次 blocked 在 t=0.0，t=10.0 切 working 重置，t=12.0 再次 blocked，t=22.0 仅持续 10s (<15s)
        clock = iter([0.0, 0.0, 10.0, 12.0, 22.0])
        with (
            mock.patch.object(HR, "get_terminal", side_effect=lambda *a, **kw: next(polls)) as mock_get,
            mock.patch.object(HR, "read_screen", return_value="Signing in...") as mock_read,
            mock.patch.object(HR.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(HR.time, "sleep", return_value=None),
        ):
            info = HR.wait_until_ready("t6", timeout_s=90.0, kind="agy", poll_s=0.5)
        self.assertEqual(info["agent_status"], "idle")
        self.assertEqual(mock_get.call_count, 5)
        mock_read.assert_not_called()

    def test_blocked_when_overall_deadline_reached_raises_blocked(self) -> None:
        """总超时小于宽限窗口且全程 blocked 时，到期应按 blocked 报错而非泛化超时。"""
        clock = iter([0.0, 0.0, 1.0, 2.5])
        with (
            mock.patch.object(
                HR,
                "get_terminal",
                return_value={"address": "t7", "state": "live", "agent_status": "blocked", "reported": True},
            ) as mock_get,
            mock.patch.object(HR, "read_screen", return_value="Trust workspace?"),
            mock.patch.object(HR.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(HR.time, "sleep", return_value=None),
        ):
            with self.assertRaises(HR.HerdrRuntimeError) as ctx:
                HR.wait_until_ready("t7", timeout_s=2.0, kind="agy", poll_s=0.5)
        self.assertEqual(mock_get.call_count, 3)
        self.assertIn("blocked during startup", str(ctx.exception))
        self.assertIn("Trust workspace?", str(ctx.exception))


class StartTerminalTests(unittest.TestCase):
    def _start(self, reply: dict, **kw: object) -> tuple[dict, mock.MagicMock]:
        done = subprocess.CompletedProcess(["hc", "connect"], 0, json.dumps(reply) + "\n", "")
        with mock.patch.object(HR.subprocess, "run", return_value=done) as run:
            return HR.start_terminal(**kw), run

    def test_terminal_env_is_declared_through_terminal_run(self) -> None:
        """hc run 命令行不把调用方环境变量带进终端，团队终端的环境声明只能走 terminal.run 的 env 参数。"""
        reply = {"jsonrpc": "2.0", "id": 1, "result": {"address": "t7", "name": "i1-dev", "state": "live"}}
        out, run = self._start(
            reply,
            argv=["/bin/echo", "hi"],
            cwd="/repo",
            name="i1-dev",
            parent="t3",
            labels={"hwf.kind": "codex", "hwf.repo": ""},
            terminal_env=HR.TEAM_TERMINAL_ENV,
            env={"HC_TERMINAL_ID": "t3", "PATH": "/bin"},
        )
        self.assertEqual(run.call_args.args[0], ["hc", "connect"])
        request = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(request["method"], "terminal.run")
        self.assertEqual(
            request["params"],
            {
                "argv": ["/bin/echo", "hi"],
                "cwd": "/repo",
                "name": "i1-dev",
                "parent": "t3",
                "caller": "t3",
                "keep": False,
                "no_notify": True,
                "outlive_parent": True,
                "labels": {"hwf.kind": "codex"},
                "env": {"AGENTS_MEMORY_QUIET": "1"},
            },
        )
        self.assertEqual(out["address"], "t7")

    def test_no_parent_wins_and_env_is_omitted_when_not_declared(self) -> None:
        reply = {"jsonrpc": "2.0", "id": 1, "result": {"address": "t8", "state": "live"}}
        _out, run = self._start(
            reply, argv=["/bin/echo"], cwd="/repo", no_parent=True, parent="t3", keep=True, env={"PATH": "/bin"}
        )
        params = json.loads(run.call_args.kwargs["input"])["params"]
        self.assertEqual(params["no_parent"], True)
        self.assertEqual(params["keep"], True)
        for absent in ("parent", "caller", "env", "labels", "name"):
            self.assertNotIn(absent, params)

    def test_rpc_error_keeps_kind_and_not_found_exit(self) -> None:
        reply = {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32000, "data": {"kind": "not_found"}, "message": 'no terminal "t999"'},
        }
        with self.assertRaises(HR.HerdrRuntimeError) as caught:
            self._start(reply, argv=["/bin/echo"], cwd="/repo", parent="t999", env={"PATH": "/bin"})
        self.assertEqual(caught.exception.kind, "not_found")
        self.assertEqual(caught.exception.returncode, HR.HC_NOT_FOUND_EXIT)
        self.assertIn("t999", str(caught.exception))

    def test_team_terminal_env_appends_nvm_node_bin_when_missing_from_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            nvm_bin = fake_home / ".nvm/versions/node/v24.14.1/bin"
            nvm_bin.mkdir(parents=True)
            node_exe = nvm_bin / "node"
            node_exe.write_text("#!/bin/sh\n", encoding="utf-8")
            node_exe.chmod(0o755)
            local_bin = fake_home / ".local/bin"
            local_bin.mkdir(parents=True)
            # 使用不含 node 的隔离目录作为初始 PATH，避免 Linux CI 的 /usr/bin/node 干扰判定
            empty_bin = fake_home / "empty-bin"
            empty_bin.mkdir(parents=True)
            out = HR.team_terminal_env(env={"PATH": str(empty_bin)}, home=fake_home)
            self.assertEqual(out["AGENTS_MEMORY_QUIET"], "1")
            parts = out["PATH"].split(os.pathsep)
            self.assertIn(str(nvm_bin), parts)
            self.assertIn(str(local_bin), parts)


class LayoutDocFallbackTests(unittest.TestCase):
    def test_app_ls_and_find_space_fallback_to_herdr_core_layout_doc(self) -> None:
        doc = {
            "spaces": [
                {
                    "id": "sp-team",
                    "name": "Team Up 调度",
                    "folder": "/repo/app-a",
                    "tabs": [{"id": "tb-hwf-1", "name": "#80 调度 首页优化"}],
                },
                {
                    "id": "sp-mono",
                    "name": "",
                    "folder": "/repo/demo-app",
                    "tabs": [{"id": "tb-manual", "name": ""}],
                },
            ]
        }
        with (
            mock.patch.object(HR, "_app_run", return_value=(None, "No such file or directory")),
            mock.patch.object(HR, "hc_rpc", return_value={"value": doc, "version": 12}) as mock_rpc,
        ):
            labels = HR.app_tab_labels(env={"PATH": "/bin"})
            self.assertEqual(labels, {"tb-hwf-1": "#80 调度 首页优化"})
            space_id = HR.find_space_for_scheduler(
                "/repo/demo-app", caller_term={}, binary="/custom/hc", app_binary="/missing/herdr-app", env={"PATH": "/bin"},
            )
            self.assertEqual(space_id, "sp-mono")
            self.assertEqual(mock_rpc.call_args.kwargs["binary"], "/custom/hc")

    def test_rename_tab_fallback_inserts_and_updates_layout_doc_and_where(self) -> None:
        state = {
            "version": 10,
            "value": {
                "spaces": [
                    {
                        "id": "sp-team",
                        "name": "Team Up 调度",
                        "folder": "/repo/app-a",
                        "tabs": [
                            {
                                "id": "tb-manual",
                                "name": "gitlab 监听",
                                "root": {"id": "tb-manual", "type": "row", "children": [{"id": "p1", "type": "block", "content": {"terminal": "t3"}}]},
                            }
                        ],
                    }
                ]
            },
        }
        set_label_calls: list[tuple[str, dict[str, str]]] = []

        def fake_rpc(method: str, params: dict, **_kw: object) -> dict:
            if method == "doc.get":
                self.assertEqual(params["name"], "herdr-app")
                return {"value": json.loads(json.dumps(state["value"])), "version": state["version"]}
            if method == "doc.set":
                self.assertEqual(params["version"], state["version"])
                state["value"] = json.loads(json.dumps(params["value"]))
                state["version"] += 1
                return {"version": state["version"]}
            raise AssertionError(f"unexpected rpc: {method}")

        with (
            mock.patch.object(HR, "app_do", return_value=(False, "herdr-app not found")),
            mock.patch.object(HR, "hc_rpc", side_effect=fake_rpc),
            mock.patch.object(HR, "set_labels", side_effect=lambda t, lbls, **_kw: set_label_calls.append((t, dict(lbls)))),
        ):
            # 1) 首次创建调度者标签页：自动收编写入 doc "herdr-app"，并同步 where
            HR.rename_tab(
                "tb-hwf-80", "#80 调度 首页性能优化",
                terminal_id="t2qk", issue_tag="#80", space_id="sp-team", env={"PATH": "/bin"},
            )
            tabs = state["value"]["spaces"][0]["tabs"]
            self.assertEqual(len(tabs), 2)
            self.assertEqual(tabs[1]["id"], "tb-hwf-80")
            self.assertEqual(tabs[1]["name"], "#80 调度 首页性能优化")
            self.assertEqual(tabs[1]["root"]["children"][0]["content"]["terminal"], "t2qk")
            self.assertEqual(
                set_label_calls,
                [
                    ("t2qk", {"hwf.tab_label": "#80 调度 首页性能优化", "hwf.issue": "80"}),
                    ("t2qk", {"where": "Team Up 调度 / #80 调度 首页性能优化"}),
                ],
            )

            # 2) 二次改名：原地更新，不重复插入 tab
            set_label_calls.clear()
            HR.rename_tab(
                "tb-hwf-80", "#80 调度 首页优化v2",
                terminal_id="t2qk", issue_tag="#80", space_id="sp-team", env={"PATH": "/bin"},
            )
            tabs = state["value"]["spaces"][0]["tabs"]
            self.assertEqual(len(tabs), 2)
            self.assertEqual(tabs[1]["name"], "#80 调度 首页优化v2")
            self.assertEqual(set_label_calls[-1], ("t2qk", {"where": "Team Up 调度 / #80 调度 首页优化v2"}))

    def test_upsert_layout_tab_retries_version_conflict_and_prunes_dead_hwf_tabs(self) -> None:
        state = {
            "version": 3,
            "value": {
                "spaces": [
                    {
                        "id": "sp-mono",
                        "name": "",
                        "folder": "/repo/demo-app",
                        "tabs": [
                            {
                                "id": "tb-manual-1",
                                "name": "常驻监听",
                                "root": {"id": "tb-manual-1", "type": "row", "children": [{"id": "p0", "type": "block", "content": {"terminal": "t_gone_manual"}}]},
                            },
                            {
                                "id": "tb-hwf-dead",
                                "name": "#70 调度 已收尾",
                                "root": {"id": "tb-hwf-dead", "type": "row", "children": [{"id": "adopt:p:t_dead", "type": "block", "content": {"terminal": "t_dead"}}]},
                            },
                            {
                                "id": "tb-hwf-live",
                                "name": "#75 调度 进行中",
                                "root": {"id": "tb-hwf-live", "type": "row", "children": [{"id": "adopt:p:t_live", "type": "block", "content": {"terminal": "t_live"}}]},
                            },
                        ],
                    }
                ]
            },
        }
        set_attempts = 0

        def fake_rpc(method: str, params: dict, **_kw: object) -> dict:
            nonlocal set_attempts
            if method == "doc.get":
                return {"value": json.loads(json.dumps(state["value"])), "version": state["version"]}
            if method == "doc.set":
                set_attempts += 1
                if set_attempts == 1:
                    state["version"] += 1
                    raise HR.HerdrRuntimeError("version conflict", returncode=1, kind="conflict")
                self.assertEqual(params["version"], state["version"])
                state["value"] = json.loads(json.dumps(params["value"]))
                state["version"] += 1
                return {"version": state["version"]}
            raise AssertionError(f"unexpected rpc: {method}")

        with (
            mock.patch.object(HR, "hc_rpc", side_effect=fake_rpc),
            mock.patch.object(HR, "list_terminals", return_value=[{"address": "t_live"}, {"address": "t_new"}]),
        ):
            sp_name = HR.upsert_layout_tab("tb-hwf-81", "#81 调度 登录失败分析", terminal_id="t_new", space_id="sp-mono")
        self.assertEqual(sp_name, "demo-app")
        self.assertEqual(set_attempts, 2)
        tab_ids = [t["id"] for t in state["value"]["spaces"][0]["tabs"]]
        self.assertEqual(tab_ids, ["tb-manual-1", "tb-hwf-live", "tb-hwf-81"])

    def test_rename_tab_skips_layout_doc_when_app_do_succeeds_or_isolated(self) -> None:
        with (
            mock.patch.object(HR, "app_do", return_value=(True, "ok")),
            mock.patch.object(HR, "upsert_layout_tab") as mock_upsert,
        ):
            HR.rename_tab("tb-hwf-1", "#1 调度 测试", env={"PATH": "/bin"})
            mock_upsert.assert_not_called()

        with (
            mock.patch.object(HR, "upsert_layout_tab") as mock_upsert,
        ):
            HR.rename_tab("tb-hwf-1", "#1 调度 测试", env={"HC_SESSION": "hwf-verify"})
            mock_upsert.assert_not_called()

    def test_upsert_layout_pane_inserts_updates_prunes_and_preserves_parent_first(self) -> None:
        state = {
            "version": 5,
            "value": {
                "spaces": [
                    {
                        "id": "sp-team",
                        "name": "Team Up 调度",
                        "folder": "/repo/app-a",
                        "tabs": [
                            {
                                "id": "tb-hwf-74",
                                "name": "#74 调度 示例任务",
                                "root": {
                                    "id": "tb-hwf-74",
                                    "type": "row",
                                    "children": [
                                        {"id": "adopt:p:t_sched", "type": "block", "content": {"terminal": "t_sched"}},
                                        {"id": "adopt:p:t_dead", "type": "block", "title": "i74-old", "content": {"terminal": "t_dead"}},
                                    ],
                                },
                            }
                        ],
                    }
                ]
            },
        }
        set_calls = 0

        def fake_rpc(method: str, params: dict, **_kw: object) -> dict:
            nonlocal set_calls
            if method == "doc.get":
                return {"value": json.loads(json.dumps(state["value"])), "version": state["version"]}
            if method == "doc.set":
                set_calls += 1
                self.assertEqual(params["version"], state["version"])
                state["value"] = json.loads(json.dumps(params["value"]))
                state["version"] += 1
                return {"version": state["version"]}
            raise AssertionError(f"unexpected rpc: {method}")

        with (
            mock.patch.object(HR, "hc_rpc", side_effect=fake_rpc),
            mock.patch.object(HR, "list_terminals", return_value=[{"address": "t_sched"}, {"address": "t_dev"}]),
        ):
            # 1) 新增子成员节点，保持调度者在 index 0，并顺手清理已退出子成员 t_dead
            self.assertTrue(HR.upsert_layout_pane("t_dev", "i74-dev", parent_terminal_id="t_sched", tab_id="tb-hwf-74"))
            children = state["value"]["spaces"][0]["tabs"][0]["root"]["children"]
            self.assertEqual([c["content"]["terminal"] for c in children], ["t_sched", "t_dev"])
            self.assertNotIn("title", children[0])
            self.assertEqual(children[1]["title"], "i74-dev")
            self.assertEqual(set_calls, 1)

            # 2) 同名幂等更新不再触发 doc.set
            self.assertTrue(HR.upsert_layout_pane("t_dev", "i74-dev", parent_terminal_id="t_sched", tab_id="tb-hwf-74"))
            self.assertEqual(set_calls, 1)

            # 3) 改名原地更新，不重复追加节点
            self.assertTrue(HR.upsert_layout_pane("t_dev", "i74-dev-2", parent_terminal_id="t_sched", tab_id="tb-hwf-74"))
            children = state["value"]["spaces"][0]["tabs"][0]["root"]["children"]
            self.assertEqual(len(children), 2)
            self.assertEqual(children[1]["title"], "i74-dev-2")
            self.assertEqual(set_calls, 2)

            # 4) 重命名调度者标签页时保留在途子成员节点
            HR.upsert_layout_tab("tb-hwf-74", "#74 调度 新标题", terminal_id="t_sched", space_id="sp-team")
            tab = state["value"]["spaces"][0]["tabs"][0]
            self.assertEqual(tab["name"], "#74 调度 新标题")
            self.assertEqual([c["content"]["terminal"] for c in tab["root"]["children"]], ["t_sched", "t_dev"])

    def test_upsert_layout_pane_creates_missing_parent_tab_and_remove_cleans_up(self) -> None:
        state = {"version": 1, "value": {"spaces": [{"id": "sp-team", "name": "Team", "folder": "/repo", "tabs": []}]}}

        def fake_rpc(method: str, params: dict, **_kw: object) -> dict:
            if method == "doc.get":
                return {"value": json.loads(json.dumps(state["value"])), "version": state["version"]}
            if method == "doc.set":
                state["value"] = json.loads(json.dumps(params["value"]))
                state["version"] += 1
                return {"version": state["version"]}
            raise AssertionError(f"unexpected rpc: {method}")

        with (
            mock.patch.object(HR, "hc_rpc", side_effect=fake_rpc),
            mock.patch.object(HR, "list_terminals", return_value=[{"address": "t_sched"}, {"address": "t_mem"}]),
        ):
            self.assertTrue(
                HR.upsert_layout_pane(
                    "t_mem", "i88-arch", parent_terminal_id="t_sched",
                    tab_id="tb-hwf-88", space_id="sp-team", tab_label="#88 调度 补建",
                )
            )
            tabs = state["value"]["spaces"][0]["tabs"]
            self.assertEqual(len(tabs), 1)
            self.assertEqual(tabs[0]["name"], "#88 调度 补建")
            self.assertEqual([c["content"]["terminal"] for c in tabs[0]["root"]["children"]], ["t_sched", "t_mem"])
            self.assertEqual(tabs[0]["root"]["children"][1]["title"], "i88-arch")

            # 移除子成员后，调度者 tab 保留
            self.assertTrue(HR.remove_layout_terminal("t_mem"))
            self.assertEqual([c["content"]["terminal"] for c in state["value"]["spaces"][0]["tabs"][0]["root"]["children"]], ["t_sched"])

            # 移除最后一个终端后，空的 tb-hwf-* tab 一并清理
            self.assertTrue(HR.remove_layout_terminal("t_sched"))
            self.assertEqual(state["value"]["spaces"][0]["tabs"], [])

    def test_sync_pane_title_and_close_terminal_respect_herdr_app_and_isolated_session(self) -> None:
        # 1) Herdr Desktop 在线或隔离会话时，不写 doc "herdr-app"
        with (
            mock.patch.object(HR, "_app_ipc_available", return_value=True),
            mock.patch.object(HR, "upsert_layout_pane") as mock_upsert,
        ):
            self.assertFalse(HR.sync_pane_title("t_mem", "i74-dev", parent_terminal_id="t_sched", env={"PATH": "/bin"}))
            mock_upsert.assert_not_called()

        with mock.patch.object(HR, "upsert_layout_pane") as mock_upsert:
            self.assertFalse(
                HR.sync_pane_title("t_mem", "i74-dev", parent_terminal_id="t_sched", env={"HC_SESSION": "hwf-verify"})
            )
            mock_upsert.assert_not_called()

        # 2) 无 Herdr Desktop（Alma / 纯 CLI）时写入子成员名称，且 close_terminal 联动清理
        with (
            mock.patch.object(HR, "_app_ipc_available", return_value=False),
            mock.patch.object(HR, "upsert_layout_pane", return_value=True) as mock_upsert,
        ):
            self.assertTrue(HR.sync_pane_title("t_mem", "i74-dev", parent_terminal_id="t_sched", env={"PATH": "/bin"}))
            mock_upsert.assert_called_once()

        with (
            mock.patch.object(HR, "hc_json", side_effect=[{"address": "t_mem"}, {}]),
            mock.patch.object(HR, "_app_ipc_available", return_value=False),
            mock.patch.object(HR, "remove_layout_terminal") as mock_rm,
        ):
            HR.close_terminal("i74-dev", env={"PATH": "/bin"})
            mock_rm.assert_called_once_with("t_mem", binary=None, env={"PATH": "/bin"})

        with (
            mock.patch.object(HR, "hc_json", side_effect=[{"address": "t_mem"}, {}]),
            mock.patch.object(HR, "_app_ipc_available", return_value=True),
            mock.patch.object(HR, "remove_layout_terminal") as mock_rm,
        ):
            HR.close_terminal("t_mem", env={"PATH": "/bin"})
            mock_rm.assert_not_called()


class SendTextOverlayAndVerifyTests(unittest.TestCase):
    OVERLAY_SCREEN = (
        "────────────────────────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────────────────────────\n"
        "└ Models & Quota\n"
        "  Weekly Limit Remaining 92%\n"
        "  ↑/↓ Scroll · pgup/pgdown Page · ctrl+end Bottom · ctrl+home Top · esc Close\n"
        "                                         accept-edits · Gemini Neon · medium\n"
    )
    NORMAL_SCREEN = (
        "刚才提到 esc Close 弹层的问题。\n"
        "────────────────────────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────────────────────────\n"
        "? for shortcuts                          accept-edits · Gemini Neon · medium\n"
    )

    def test_has_dismissible_agy_overlay_distinguishes_modals_from_normal_prompt(self) -> None:
        self.assertTrue(HR.has_dismissible_agy_overlay(self.OVERLAY_SCREEN))
        self.assertTrue(HR.has_dismissible_agy_overlay("Select model\n↑/↓ Move · enter Confirm · esc Cancel\n"))
        self.assertTrue(HR.has_dismissible_agy_overlay("Notice\nPress Enter/Esc to dismiss\n"))
        self.assertTrue(HR.has_dismissible_agy_overlay("Error\nPress Enter to retry or Esc to close.\n"))
        # 正常主输入态带 ? for shortcuts，即使聊天正文里提到 esc Close 也绝不误判
        self.assertFalse(HR.has_dismissible_agy_overlay(self.NORMAL_SCREEN))
        # 运行中 Thinking 取消提示不得误判为可关弹层
        self.assertFalse(HR.has_dismissible_agy_overlay("Thinking... (Enter/Esc to cancel)\n"))
        self.assertFalse(HR.has_dismissible_agy_overlay(""))

    def test_send_text_dismisses_agy_overlay_before_sending_and_verifies_started(self) -> None:
        calls: list[list[str]] = []
        screens = [self.OVERLAY_SCREEN, self.NORMAL_SCREEN]

        def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if cmd[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    json.dumps({"address": "t2px", "state": "live", "status": {"app": "antigravity", "state": "idle"}, "turn": 9}),
                    "",
                )
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": screens.pop(0)}), "")
            if cmd[:2] == ["hc", "keys"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
            if cmd[:2] == ["hc", "send"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"started": True, "status": "idle", "turn": 9}), "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        res = HR.send_text("t2px", "已合并，关闭", runner=fake_run, sleep_fn=lambda _s: None)
        self.assertEqual(res["started"], True)
        self.assertEqual([c[:2] for c in calls], [["hc", "get"], ["hc", "read"], ["hc", "keys"], ["hc", "read"], ["hc", "send"]])
        self.assertEqual(calls[2][-2:], ["t2px", "esc"])

    def test_send_text_aborts_without_sending_when_overlay_cannot_be_cleared(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if cmd[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    json.dumps({"address": "t2px", "state": "live", "status": {"app": "antigravity", "state": "idle"}}),
                    "",
                )
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": self.OVERLAY_SCREEN}), "")
            if cmd[:2] == ["hc", "keys"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
            raise AssertionError(f"must not call hc send when overlay stuck: {cmd}")

        with self.assertRaises(HR.HerdrRuntimeError) as ctx:
            HR.send_text("t2px", "已合并，关闭", runner=fake_run, sleep_fn=lambda _s: None)
        self.assertEqual(ctx.exception.kind, "overlay_blocked")
        self.assertEqual(sum(1 for c in calls if c[:2] == ["hc", "keys"]), 2)
        self.assertFalse(any(c[:2] == ["hc", "send"] for c in calls))

    def test_dismiss_overlay_never_presses_esc_on_working_blocked_or_non_agy_panes(self) -> None:
        for case in (
            {"address": "t1", "state": "live", "status": {"app": "antigravity", "state": "working"}},
            {"address": "t2", "state": "live", "status": {"app": "antigravity", "state": "blocked"}},
            {"address": "t3", "state": "live", "status": {"app": "codex", "state": "idle"}},
        ):
            calls: list[list[str]] = []

            def fake_run(cmd: list[str], _c=case, **_kw: object) -> subprocess.CompletedProcess[str]:
                calls.append(list(cmd))
                if cmd[:2] == ["hc", "get"]:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(_c), "")
                if cmd[:2] == ["hc", "send"]:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"started": True, "status": _c["status"]["state"], "turn": 1}), "")
                raise AssertionError(f"unexpected cmd for {_c['address']}: {cmd}")

            HR.send_text(case["address"], "hello", runner=fake_run, sleep_fn=lambda _s: None)
            self.assertEqual([c[:2] for c in calls], [["hc", "get"], ["hc", "send"]])

    def test_send_text_raises_not_started_and_recovers_on_race_overlay_or_late_turn(self) -> None:
        # 1) 发后 started=false 且回读仍 idle、无弹层 -> 抛 not_started，绝不静默放行
        def swallowed_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"address": "t2px", "state": "live", "status": {"app": "antigravity", "state": "idle"}, "turn": 9}), ""
                )
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": self.NORMAL_SCREEN}), "")
            if cmd[:2] == ["hc", "send"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"started": False, "status": "idle", "turn": 9}), "")
            raise AssertionError(cmd)

        with self.assertRaises(HR.HerdrRuntimeError) as ctx:
            HR.send_text("t2px", "hello", runner=swallowed_run, sleep_fn=lambda _s: None)
        self.assertEqual(ctx.exception.kind, "not_started")

        # 2) 发后 started=false 但回读已切 working 或 turn 推进 -> 判定慢启动成功并放行
        get_seq = iter([
            {"address": "t2px", "state": "live", "status": {"app": "antigravity", "state": "idle"}, "turn": 9},
            {"address": "t2px", "state": "live", "status": {"app": "antigravity", "state": "done"}, "turn": 10},
        ])

        def late_turn_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(next(get_seq)), "")
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": self.NORMAL_SCREEN}), "")
            if cmd[:2] == ["hc", "send"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"started": False, "status": "idle", "turn": 9}), "")
            raise AssertionError(cmd)

        res_late = HR.send_text("t2px", "hello", runner=late_turn_run, sleep_fn=lambda _s: None)
        self.assertEqual(res_late["turn"], 9)

        # 3) 竞态窗口：预检读屏时正常，发送瞬间弹层出现导致 started=false -> 兜底清弹层后补发一次成功
        race_screens = iter([self.NORMAL_SCREEN, self.OVERLAY_SCREEN, self.NORMAL_SCREEN])
        race_sends = iter([
            {"started": False, "status": "idle", "turn": 9},
            {"started": True, "status": "idle", "turn": 9},
        ])
        race_keys: list[list[str]] = []

        def race_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"address": "t2px", "state": "live", "status": {"app": "antigravity", "state": "idle"}, "turn": 9}), ""
                )
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": next(race_screens)}), "")
            if cmd[:2] == ["hc", "keys"]:
                race_keys.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
            if cmd[:2] == ["hc", "send"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(next(race_sends)), "")
            raise AssertionError(cmd)

        res_race = HR.send_text("t2px", "已合并，关闭", runner=race_run, sleep_fn=lambda _s: None)
        self.assertEqual(res_race["started"], True)
        self.assertEqual(len(race_keys), 1)

        # 4) 斜杠命令（如 /clear）与未上报状态（started=null）不被误拦，且仍享清弹层保护
        slash_screens = iter([self.OVERLAY_SCREEN, self.NORMAL_SCREEN])
        slash_keys: list[list[str]] = []

        def slash_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"address": "t2px", "state": "live", "status": {"app": "antigravity", "state": "idle"}, "turn": 9}), ""
                )
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": next(slash_screens)}), "")
            if cmd[:2] == ["hc", "keys"]:
                slash_keys.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
            if cmd[:2] == ["hc", "send"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"started": False, "status": "idle", "turn": 9}), "")
            raise AssertionError(cmd)

        res_slash = HR.send_text("t2px", "/clear", runner=slash_run, sleep_fn=lambda _s: None)
        self.assertEqual(res_slash["started"], False)
        self.assertEqual(len(slash_keys), 1)

    def test_wait_until_ready_agy_settles_model_footer_and_caps_wait(self) -> None:
        """agy 初绘空壳先报 idle 时等待模型段就绪；超时则兜底放行不卡死。"""
        boot_shell = (
            "Antigravity CLI 1.6.5\n"
            "> Accept-edits mode: file edits auto-approved\n"
            "? for shortcuts                                         accept-edits\n"
        )
        settled_screen = (
            "Antigravity CLI 1.6.5\n"
            "> Accept-edits mode: file edits auto-approved\n"
            "? for shortcuts                  accept-edits · Gemini Neon · medium\n"
        )
        screens = iter([boot_shell, boot_shell, settled_screen])
        clock = iter([0.0, 1.0, 1.5])
        with (
            mock.patch.object(
                HR, "get_terminal",
                return_value={"address": "t2s7", "state": "live", "agent_status": "idle", "reported": True},
            ) as mock_get,
            mock.patch.object(HR, "read_screen", side_effect=lambda *a, **kw: next(screens)),
            mock.patch.object(HR.time, "monotonic", side_effect=lambda: next(clock)),
        ):
            info = HR.wait_until_ready("t2s7", timeout_s=90.0, kind="agy", ready_settle_s=6.0, sleep_fn=lambda _s: None)
        self.assertEqual(info["agent_status"], "idle")
        self.assertEqual(mock_get.call_count, 3)

        # 未来 agy 底栏文案变化时，满 ready_settle_s 必须兜底放行
        clock_cap = iter([0.0, 1.0, 7.5])
        with (
            mock.patch.object(
                HR, "get_terminal",
                return_value={"address": "t2s8", "state": "live", "agent_status": "idle", "reported": True},
            ) as mock_get2,
            mock.patch.object(HR, "read_screen", return_value=boot_shell),
            mock.patch.object(HR.time, "monotonic", side_effect=lambda: next(clock_cap)),
        ):
            info2 = HR.wait_until_ready("t2s8", timeout_s=90.0, kind="agy", ready_settle_s=6.0, sleep_fn=lambda _s: None)
        self.assertEqual(info2["agent_status"], "idle")
        self.assertEqual(mock_get2.call_count, 2)

    def test_send_text_grace_polls_late_start_recovers_unsubmitted_draft_and_includes_screen_diag(self) -> None:
        """started=false 时支持短轮询慢启动、草稿残留补 Enter（不重复粘贴）以及失败附屏底摘要。"""
        # 1) 慢启动：第 1 次回读仍 idle，第 2 次短轮询已切 working -> 放行
        get_seq = iter([
            {"address": "t2s7", "state": "live", "status": {"app": "antigravity", "state": "idle"}, "turn": 0},
            {"address": "t2s7", "state": "live", "status": {"app": "antigravity", "state": "idle"}, "turn": 0},
            {"address": "t2s7", "state": "live", "status": {"app": "antigravity", "state": "working"}, "turn": 0},
        ])

        def slow_start_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(next(get_seq)), "")
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": self.NORMAL_SCREEN}), "")
            if cmd[:2] == ["hc", "send"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"started": False, "status": "idle", "turn": 0}), "")
            raise AssertionError(cmd)

        res_slow = HR.send_text("t2s7", "启动调度任务", runner=slow_start_run, sleep_fn=lambda _s: None)
        self.assertEqual(res_slow["started"], False)

        # 2) 输入已粘贴到框内但 Enter 被吞 -> 只补发 enter，不重复调用 hc send
        draft_screen = (
            "────────────────────────────────────────────────────────\n"
            "> [Pasted text #1 +28 lines]\n"
            "────────────────────────────────────────────────────────\n"
            "? for shortcuts                          accept-edits · Gemini Neon · medium\n"
        )
        draft_screens = iter([self.NORMAL_SCREEN, draft_screen])
        enter_pressed = False
        send_count = 0
        keys_cmds: list[list[str]] = []

        def draft_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            nonlocal enter_pressed, send_count
            if cmd[:2] == ["hc", "get"]:
                st = "working" if enter_pressed else "idle"
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"address": "t2s9", "state": "live", "status": {"app": "antigravity", "state": st}, "turn": 0}), ""
                )
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": next(draft_screens)}), "")
            if cmd[:2] == ["hc", "send"]:
                send_count += 1
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"started": False, "status": "idle", "turn": 0}), "")
            if cmd[:2] == ["hc", "keys"]:
                keys_cmds.append(list(cmd))
                enter_pressed = True
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
            raise AssertionError(cmd)

        HR.send_text("t2s9", "超长调度任务", runner=draft_run, sleep_fn=lambda _s: None)
        self.assertEqual(send_count, 1)
        self.assertEqual(len(keys_cmds), 1)
        self.assertEqual(keys_cmds[0][-2:], ["t2s9", "enter"])

        # 3) 确实未启动时，错误消息带精简屏底摘要，杜绝黑盒销毁现场
        def diag_fail_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"address": "t2sb", "state": "live", "status": {"app": "antigravity", "state": "idle"}, "turn": 0}), ""
                )
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": self.NORMAL_SCREEN}), "")
            if cmd[:2] == ["hc", "send"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"started": False, "status": "idle", "turn": 0}), "")
            raise AssertionError(cmd)

        with self.assertRaises(HR.HerdrRuntimeError) as ctx:
            HR.send_text("t2sb", "hello", runner=diag_fail_run, sleep_fn=lambda _s: None)
        self.assertEqual(ctx.exception.kind, "not_started")
        self.assertIn("screen=", str(ctx.exception))
        self.assertIn("? for shortcuts", str(ctx.exception))

    ARTIFACT_IDLE_SCREEN = (
        "  已生成单文件浅色交互式方案与拍板页并上传校验通过。\n"
        "                                              1 artifact · /artifact to review\n"
        "────────────────────────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────────────────────────\n"
        "? for shortcuts                          accept-edits · Gemini Neon · xhigh\n"
    )
    REAL_PERMISSION_SCREEN = (
        "  Allow tool run_command (rm -rf /tmp/x)?\n"
        "  1. Allow once\n"
        "  2. Deny\n"
        "  ↑/↓ Select · enter Confirm · esc Cancel\n"
    )

    def test_agy_artifact_review_false_blocked_detection_and_real_blocked_safety(self) -> None:
        approve_info = HR.normalize_terminal({
            "address": "t36w",
            "state": "live",
            "status": {
                "app": "antigravity",
                "kind": "permission",
                "msg": "Approve plan",
                "state": "blocked",
                "title": "Design plugin architecture",
            },
            "turn": 4,
        })
        self.assertTrue(HR.is_agy_approve_plan_status(approve_info))
        self.assertTrue(HR.is_agy_artifact_review_idle(approve_info, self.ARTIFACT_IDLE_SCREEN))
        self.assertEqual(HR.resolve_effective_status(approve_info, screen_text=self.ARTIFACT_IDLE_SCREEN), "idle")

        # 复数 artifacts 同样识别
        plural_screen = self.ARTIFACT_IDLE_SCREEN.replace("1 artifact", "2 artifacts")
        self.assertTrue(HR.is_agy_artifact_review_idle(approve_info, plural_screen))

        # 真实确认弹窗（无 ? for shortcuts / 无独立 /artifact 提示行）绝不误判
        self.assertFalse(HR.is_agy_artifact_review_idle(approve_info, self.REAL_PERMISSION_SCREEN))
        self.assertEqual(HR.resolve_effective_status(approve_info, screen_text=self.REAL_PERMISSION_SCREEN), "blocked")

        # 聊天正文里顺口提到 /artifact to review 不应命中独立状态栏正则
        prose_screen = (
            "  文档说明：出现 1 artifact · /artifact to review 提示时不用管。\n"
            "────────────────────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────────────────────\n"
            "? for shortcuts                          accept-edits · Gemini Neon · xhigh\n"
        )
        self.assertFalse(HR.is_agy_artifact_review_idle(approve_info, prose_screen))

        # 其他 blocked msg、question 类型或非 agy 代理绝不误判
        other_msg = HR.normalize_terminal({
            "address": "t36x",
            "state": "live",
            "status": {"app": "antigravity", "kind": "permission", "msg": "Run command", "state": "blocked"},
        })
        self.assertFalse(HR.is_agy_approve_plan_status(other_msg))
        self.assertFalse(HR.is_agy_artifact_review_idle(other_msg, self.ARTIFACT_IDLE_SCREEN))

        codex_info = HR.normalize_terminal({
            "address": "t36y",
            "state": "live",
            "status": {"app": "codex", "kind": "permission", "msg": "Approve plan", "state": "blocked"},
        })
        self.assertFalse(HR.is_agy_approve_plan_status(codex_info))

    def test_send_text_auto_forces_agy_artifact_review_idle_and_protects_real_blocked(self) -> None:
        approve_payload = {
            "address": "t36w",
            "state": "live",
            "status": {"app": "antigravity", "kind": "permission", "msg": "Approve plan", "state": "blocked"},
            "turn": 4,
        }

        # 1) 预检识别 agy 假 Approve plan 空闲态：自动带 --force 发送，不按 Esc，且正常通过启动核验
        calls: list[list[str]] = []

        def fake_artifact_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if cmd[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(approve_payload), "")
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": self.ARTIFACT_IDLE_SCREEN}), "")
            if cmd[:2] == ["hc", "send"]:
                self.assertIn("--force", cmd)
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"started": True, "status": "blocked", "turn": 4}), "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        res = HR.send_text("t36w", "继续", runner=fake_artifact_run, sleep_fn=lambda _s: None)
        self.assertEqual(res["started"], True)
        self.assertEqual([c[:2] for c in calls], [["hc", "get"], ["hc", "read"], ["hc", "send"]])

        # 2) clear_overlay=False 时首次 hc send 遇 exit 9 -> 复核确为假 Approve plan 空闲态后补 --force 重试成功
        race_calls: list[list[str]] = []

        def race_blocked_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            race_calls.append(list(cmd))
            if cmd[:2] == ["hc", "send"] and "--force" not in cmd:
                err = json.dumps({"error": {"kind": "blocked", "message": "t36w is blocked (permission)"}})
                return subprocess.CompletedProcess(cmd, HR.HC_BLOCKED_EXIT, "", err)
            if cmd[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(approve_payload), "")
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": self.ARTIFACT_IDLE_SCREEN}), "")
            if cmd[:2] == ["hc", "send"] and "--force" in cmd:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"started": True, "status": "blocked", "turn": 4}), "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        res2 = HR.send_text("t36w", "继续", clear_overlay=False, runner=race_blocked_run, sleep_fn=lambda _s: None)
        self.assertEqual(res2["started"], True)
        self.assertEqual([c[:2] for c in race_calls], [["hc", "send"], ["hc", "get"], ["hc", "read"], ["hc", "send"]])

        # 3) 真实确认弹窗（无 ? for shortcuts）：绝不绕过 --force，原样抛出 exit 9
        def real_blocked_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(approve_payload), "")
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": self.REAL_PERMISSION_SCREEN}), "")
            if cmd[:2] == ["hc", "send"]:
                self.assertNotIn("--force", cmd)
                err = json.dumps({"error": {"kind": "blocked", "message": "t36w is blocked (permission)"}})
                return subprocess.CompletedProcess(cmd, HR.HC_BLOCKED_EXIT, "", err)
            raise AssertionError(f"unexpected cmd: {cmd}")

        with self.assertRaises(HR.HerdrRuntimeError) as ctx:
            HR.send_text("t36w", "继续", runner=real_blocked_run, sleep_fn=lambda _s: None)
        self.assertEqual(ctx.exception.returncode, HR.HC_BLOCKED_EXIT)


if __name__ == "__main__":
    unittest.main()

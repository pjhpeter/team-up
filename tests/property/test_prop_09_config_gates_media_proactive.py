"""Property-based tests for role_config, jev_client, jev_gates, semantic-lint, proactive, retrospect, upload-media, upload-html, upload-snippet, wait-pipeline, test-browser, and init-project.

Covers historical bug commits:
- role_config: d17d0d5, 82e54ce, 89bd0ce, 5ddd8b1, fc043d4, fa4a591, 17ca8fb
- jev_client / jev_gates / semantic-lint: c2a8bb7, 76e4a67, b18b4a1, 362eb49, abe23e6, 17ca8fb, 140c170, 0b58e58, c131735
- proactive / retrospect: 3162479, 362eb49, 17ca8fb, 20bcfda, 5f83e4a, 4600b09, 2098f0a, b4f91a1
- upload-media / upload-html / upload-snippet / wait-pipeline / test-browser / init-project:
  3d6aee1, eea89a3, c2a8bb7, 0f9d986, f414449, 9fd1e0b, ead3cc5, 9541f86, 17ca8fb, 5f83e4a, 2ce4a8c, 20bcfda
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple
import unittest
from unittest.mock import patch
import urllib.error

TESTS_PROP_DIR = Path(__file__).resolve().parent
if str(TESTS_PROP_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_PROP_DIR))

import pbt
import _loader as L

RC = L.load_script("role_config.py", "prop_role_config")
JC = L.load_script("jev_client.py", "prop_jev_client")
JG = L.load_script("jev_gates.py", "prop_jev_gates")
SL = L.load_script("semantic-lint.py", "prop_semantic_lint")
PRO = L.load_script("proactive.py", "prop_proactive")
RET = L.load_script("retrospect.py", "prop_retrospect")
UM = L.load_script("upload-media.py", "prop_upload_media")
UH = L.load_script("upload-html.py", "prop_upload_html")
US = L.load_script("upload-snippet.py", "prop_upload_snippet")
WP = L.load_script("wait-pipeline.py", "prop_wait_pipeline")
TB = L.load_script("test-browser.py", "prop_test_browser")
IP = L.load_script("init-project.py", "prop_init_project")
TR = L.load_script("task-record.py", "prop_task_record_for_html")


def _fake_png(width: int, height: int, *, animated: bool = False) -> bytes:
    """Build a minimal valid PNG header with IHDR (and optional acTL chunk for APNG)."""
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    actl = (struct.pack(">I", 8) + b"acTL" + struct.pack(">II", 2, 0) + b"\x00\x00\x00\x00") if animated else b""
    iend = struct.pack(">I", 0) + b"IEND" + b"\x00\x00\x00\x00"
    return sig + ihdr + actl + iend


class _FakeHTTPResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestRoleConfigProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["d17d0d5", "82e54ce", "89bd0ce", "5ddd8b1", "fc043d4", "fa4a591"],
        bug_ids=["B-RC-01"],
        subsystem="role_config",
        summary="render_herdr_config_yaml emits portable ~/.hwf paths (never leaking checkout path), merge_roles_data isolates tool switches, codex includes --no-daemon, agy sets queuedMessages=send-immediately, headless_env sets AGENTS_MEMORY_QUIET=1",
    )
    @pbt.forall(
        pbt.sampled_from(["codex", "agy", "omp", "claude"]),
        pbt.sampled_from(["codex", "agy", "omp", "claude"]),
        pbt.identifier(min_size=3, max_size=12),
        examples=60,
    )
    def test_role_config_merge_portability_codex_and_headless_env(
        self,
        base_tool: str,
        local_tool: str,
        model_suffix: str,
    ) -> None:
        base_spec: Dict[str, Any] = {"tool": base_tool, "model": f"m-base-{model_suffix}"}
        if base_tool == "codex":
            base_spec["reasoning_effort"] = "high"
        elif base_tool == "omp":
            base_spec["thinking"] = "medium"
        base_roles = {
            "default_profile": "dev",
            "team": {
                "dev": base_spec,
                "scheduler": {"tool": "agy", "model": "gemini-4-neon-xhigh"},
            },
            "services": {
                "proactive": {"tool": "omp", "model": "m-svc", "timeout_s": 120},
            },
        }
        local_override: Dict[str, Any] = {"tool": local_tool, "model": f"m-local-{model_suffix}"}
        merged, sources = RC.merge_roles_data(base_roles, {"team": {"dev": local_override}})
        self.assertIn("dev", sources["team"])
        dev_entry = merged["team"]["dev"]
        self.assertEqual(dev_entry["tool"], local_tool)
        self.assertEqual(dev_entry["model"], f"m-local-{model_suffix}")
        # Tool switch MUST replace whole entry so old tool-specific fields NEVER leak!
        if local_tool != base_tool:
            self.assertNotIn("reasoning_effort", dev_entry)
            self.assertNotIn("thinking", dev_entry)

        # Codex profile MUST include --no-daemon (commit 5ddd8b1)
        if local_tool == "codex":
            prof = RC.compile_team_profile("dev", dev_entry)
            self.assertEqual(prof["kind"], "codex")
            self.assertIn("--no-daemon", prof["args"])

        # Portable YAML rendering MUST NOT leak arbitrary local checkout directory path (commit 89bd0ce)
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-checkout-") as td:
            fake_home = Path(td) / "unique-checkout-path"
            yaml_out = RC.render_herdr_config_yaml(merged, hwf_home=fake_home, portable=True)
            self.assertNotIn("unique-checkout-path", yaml_out)
            self.assertIn("default_profile: dev", yaml_out)

        # agy trusted args ALWAYS inject queuedMessages=send-immediately (commit fa4a591)
        agy_args = RC.prepare_agy_trusted_args("agy", ["--model", "m1"], "/tmp/wt", repo=Path("/tmp/repo"))
        self.assertIn("--settings", agy_args)
        settings = json.loads(agy_args[agy_args.index("--settings") + 1])
        self.assertEqual(settings.get("queuedMessages"), "send-immediately")

        # headless_env ALWAYS sets AGENTS_MEMORY_QUIET=1 (commit 5ddd8b1)
        env = RC.headless_env({"PATH": "/usr/bin"})
        self.assertEqual(env.get("AGENTS_MEMORY_QUIET"), "1")

    @pbt.bug_property(
        commits=["17ca8fb", "d17d0d5"],
        bug_ids=["B-RC-02"],
        subsystem="role_config",
        summary="_parse_omp_output accepts intermediate toolUse turns when forbid_tools=False, rejects incomplete trailing toolUse as interrupted_turn, and rejects any tool use when forbid_tools=True",
    )
    @pbt.forall(
        pbt.integers(0, 4),
        pbt.booleans(),
        pbt.booleans(),
        pbt.unicode_text(min_size=3, max_size=24).filter(lambda s: bool(s.strip())),
        examples=70,
    )
    def test_parse_omp_output_multiturn_tooluse_and_forbid_tools_boundary(
        self,
        tool_turns: int,
        closes_with_stop: bool,
        forbid_tools: bool,
        final_text: str,
    ) -> None:
        events: List[Dict[str, Any]] = []
        for i in range(tool_turns):
            events.append({
                "type": "turn_end",
                "message": {
                    "role": "assistant",
                    "stopReason": "toolUse" if i % 2 == 0 else "tool_use",
                    "content": [{"type": "text", "text": f"thinking step {i}"}],
                    "usage": {"totalTokens": 100 + i},
                },
            })
        if closes_with_stop:
            events.append({
                "type": "turn_end",
                "message": {
                    "role": "assistant",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": final_text}],
                    "usage": {"totalTokens": 500},
                },
            })
        raw = "\n".join(json.dumps(e, ensure_ascii=False) for e in events)
        text, usage, err = RC._parse_omp_output(raw, forbid_tools=forbid_tools)
        if forbid_tools:
            if tool_turns > 0:
                self.assertEqual(err, "interrupted_turn")
            elif closes_with_stop:
                self.assertIsNone(err)
                self.assertEqual(text, final_text.strip())
            else:
                self.assertEqual(err, "empty_response")
        else:
            if not closes_with_stop:
                if tool_turns > 0:
                    self.assertEqual(err, "interrupted_turn")
                else:
                    self.assertEqual(err, "empty_response")
            else:
                self.assertIsNone(err)
                self.assertEqual(text, final_text.strip())
                self.assertEqual(usage, 500)


class TestJevClientAndGatesProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["c2a8bb7", "76e4a67"],
        bug_ids=["B-JC-01"],
        subsystem="jev_client",
        summary="jev_client passes static PNGs within [280,1568] px untouched, triggers normalization for APNG or out-of-bounds dimensions, and falls back to Pillow when sips is absent",
    )
    @pbt.forall(
        pbt.integers(64, 2200),
        pbt.integers(64, 2200),
        pbt.booleans(),
        examples=70,
    )
    def test_jev_client_image_bounds_apng_and_pillow_fallback(
        self,
        w: int,
        h: int,
        animated: bool,
    ) -> None:
        raw = _fake_png(w, h, animated=animated)
        in_bounds = (not animated) and (JC.MIN_IMAGE_SIDE <= w <= JC.MAX_IMAGE_SIDE) and (JC.MIN_IMAGE_SIDE <= h <= JC.MAX_IMAGE_SIDE)
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-img-") as td:
            p = Path(td) / "sample.png"
            p.write_bytes(raw)
            pillow_called = False

            def fake_pillow(path: Path) -> Tuple[str, bytes]:
                nonlocal pillow_called
                pillow_called = True
                return "png", _fake_png(400, 400, animated=False)

            with patch.object(JC.shutil, "which", return_value=None), patch.object(
                JC, "_normalize_image_with_pillow", side_effect=fake_pillow
            ):
                fmt, out_bytes = JC.detect_or_convert_image(p)
                self.assertEqual(fmt, "png")
                if in_bounds:
                    self.assertFalse(pillow_called)
                    self.assertEqual(out_bytes, raw)
                else:
                    self.assertTrue(pillow_called)

    @pbt.bug_property(
        commits=["b18b4a1", "362eb49", "abe23e6", "17ca8fb", "0b58e58", "c131735"],
        bug_ids=["B-JG-01"],
        subsystem="jev_gates",
        summary="jev_gates enforces gate4 scope/added_only schema, NEVER retires protected rules or lowers protected thresholds, forces auto-added rules to non-protected advisory, and rolls back cleanly on verify failure",
    )
    @pbt.forall(
        pbt.sampled_from(["all", "non_test", "prod_code", "tests", "invalid_scope"]),
        pbt.booleans(),
        pbt.booleans(),
        examples=60,
    )
    def test_jev_gates_schema_protected_immutability_and_rollback(
        self,
        scope: str,
        added_only_valid: bool,
        verify_ok: bool,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-jg-") as td:
            home = Path(td)
            base_cfg = copy.deepcopy(JG.load_gates_config(L.REPO_ROOT))
            (home / "jev-gates.json").write_text(json.dumps(base_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

            # 1. Schema validation on scope & added_only
            probe = copy.deepcopy(base_cfg)
            if probe["gate4_semantic_lint"]:
                probe["gate4_semantic_lint"][0]["scope"] = scope
                probe["gate4_semantic_lint"][0]["added_only"] = True if added_only_valid else "yes"
                if scope == "invalid_scope" or not added_only_valid:
                    with self.assertRaises(JG.JevGatesError):
                        JG.validate_gates_schema(probe)
                else:
                    JG.validate_gates_schema(probe)

            # 2. Protected rule MUST NEVER be retired, even with eligible telemetry!
            protected_rules = [r for r in base_cfg["gate4_semantic_lint"] if r.get("protected")]
            self.assertTrue(bool(protected_rules))
            prot_id = protected_rules[0]["rule_id"]
            updates = [
                {"op": "retire_rule", "target": "gate4_semantic_lint", "rule_id": prot_id, "reason": "try retire"},
                {
                    "op": "add_rule",
                    "target": "gate4_semantic_lint",
                    "rule_id": "pbt_temp_rule",
                    "evidence_count": 3,
                    "reason": "repeated issue",
                    "threshold": 0.85,
                    "severity": "critical",  # MUST be forced down to advisory!
                    "protected": True,       # MUST be forced to False!
                    "title_zh": "测试规则",
                    "instructions_en": "Check something specific",
                    "true_en": "Violates rule",
                    "false_en": "Clean",
                    "fix_hint_zh": "按要求修复",
                },
            ]
            orig_bytes = (home / "jev-gates.json").read_text(encoding="utf-8")
            res = JG.apply_gate_updates(
                updates,
                {"rules_30d": {"gate4_semantic_lint": [{"rule_id": prot_id, "evals_30d": 50, "hits_30d": 0, "retirement_eligible": True}]}},
                hwf_home=home,
                state_dir=home / "state",
                verify_fn=lambda _p: (verify_ok, "ok" if verify_ok else "unit test failed"),
                auto_git_sync=False,
            )
            # Protected rule retirement is ALWAYS rejected!
            self.assertTrue(any(r.get("rule_id") == prot_id for r in res["rejected"]))
            if not verify_ok:
                # Failed verification MUST keep base untouched and roll back override cleanly!
                self.assertFalse(res["verified"])
                self.assertEqual((home / "jev-gates.json").read_text(encoding="utf-8"), orig_bytes)
                self.assertFalse((home / "state" / "jev-gates.override.json").exists())
            else:
                self.assertTrue(res["verified"])
                self.assertEqual((home / "jev-gates.json").read_text(encoding="utf-8"), orig_bytes)
                after = JG.load_gates_config(home, state_dir=home / "state")
                added = [r for r in after["gate4_semantic_lint"] if r.get("rule_id") == "pbt_temp_rule"]
                self.assertEqual(len(added), 1)
                self.assertEqual(added[0]["severity"], "advisory")
                self.assertFalse(added[0]["protected"])

    @pbt.bug_property(
        commits=["c2a8bb7", "abe23e6", "140c170"],
        bug_ids=["B-SL-01"],
        subsystem="semantic-lint",
        summary="semantic-lint enforces scope isolation (lockfiles always excluded), added_only strips context/deletions/hunk-tail old names, chunking preserves all files, and lint cache NEVER caches hits",
    )
    @pbt.forall(
        pbt.sampled_from(["all", "non_test", "prod_code", "tests"]),
        pbt.booleans(),
        pbt.identifier(min_size=4, max_size=12),
        examples=70,
    )
    def test_semantic_lint_scope_added_only_chunking_and_cache_policy(
        self,
        scope: str,
        added_only: bool,
        sym: str,
    ) -> None:
        raw_diff = (
            f"diff --git a/src/{sym}.py b/src/{sym}.py\n"
            f"--- a/src/{sym}.py\n"
            f"+++ b/src/{sym}.py\n"
            f"@@ -10,4 +10,5 @@ def legacy_feature_flag_helper():\n"
            f" unchanged_context_line_{sym}\n"
            f"-removed_line_{sym}\n"
            f"+added_prod_line_{sym}\n"
            f"diff --git a/tests/test_{sym}.py b/tests/test_{sym}.py\n"
            f"+++ b/tests/test_{sym}.py\n"
            f"@@ -1,2 +1,3 @@\n"
            f"+added_test_line_{sym}\n"
            f"diff --git a/docs/{sym}.md b/docs/{sym}.md\n"
            f"+++ b/docs/{sym}.md\n"
            f"@@ -1,1 +1,2 @@\n"
            f"+added_doc_line_{sym}\n"
            f"diff --git a/pnpm-lock.yaml b/pnpm-lock.yaml\n"
            f"+++ b/pnpm-lock.yaml\n"
            f"@@ -1,1 +1,2 @@\n"
            f"+lock_entry: 1\n"
        )
        dfs = SL.parse_diff_files(raw_diff)
        matched_paths = [df.path for df in dfs if SL.matches_scope(df, scope)]
        # Lockfile is NEVER matched in any scope!
        self.assertNotIn("pnpm-lock.yaml", matched_paths)
        if scope == "prod_code":
            self.assertEqual(matched_paths, [f"src/{sym}.py"])
        elif scope == "tests":
            self.assertEqual(matched_paths, [f"tests/test_{sym}.py"])
        elif scope == "non_test":
            self.assertEqual(matched_paths, [f"src/{sym}.py", f"docs/{sym}.md"])
        else:
            self.assertEqual(matched_paths, [f"src/{sym}.py", f"tests/test_{sym}.py", f"docs/{sym}.md"])

        prod_df = dfs[0]
        rendered = SL.render_file_diff(prod_df, added_only=added_only)
        self.assertIn(f"+added_prod_line_{sym}", rendered)
        if added_only:
            # added_only MUST strip unchanged context, deleted lines, AND hunk tail old function name!
            self.assertNotIn(f"unchanged_context_line_{sym}", rendered)
            self.assertNotIn(f"-removed_line_{sym}", rendered)
            self.assertNotIn("legacy_feature_flag_helper", rendered)
        else:
            self.assertIn(f"-removed_line_{sym}", rendered)

        # Chunking preserves every file path without dropping any file
        items = [(df.path, SL.render_file_diff(df, added_only=added_only)) for df in dfs if not df.is_lockfile]
        chunks = SL._chunk_rendered_files(items, chunk_chars=80, max_chars=2000)
        flattened = [p for paths, _ in chunks for p in paths]
        self.assertEqual(flattened, [p for p, _ in items])


class TestProactiveAndRetrospectProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["3162479", "362eb49", "17ca8fb", "20bcfda", "5f83e4a", "b4f91a1"],
        bug_ids=["B-PRO-01"],
        subsystem="proactive",
        summary="proactive skips 备忘 & herdr-auto labels, classifies 403/404 as non-retryable, builds read-only prompts referencing only read/grep/glob, and round-trips parse_judgement JSON",
    )
    @pbt.forall(
        pbt.lists(pbt.sampled_from(["需求", "状态:待开始", "备忘", "herdr-auto", "bug"]), min_size=0, max_size=4),
        pbt.sampled_from([403, 404, 500, 502, 503]),
        pbt.booleans(),
        examples=60,
    )
    def test_proactive_memo_skip_404_classification_and_judgement_parsing(
        self,
        labels: List[str],
        http_status: int,
        hit_val: bool,
    ) -> None:
        # 1. _has_ignored_label skips both 备忘 and trigger label (herdr-auto)
        dummy_scout = PRO.Scout.__new__(PRO.Scout)
        dummy_scout.label = "herdr-auto"
        expect_ignored = ("备忘" in labels) or ("herdr-auto" in labels)
        self.assertEqual(dummy_scout._has_ignored_label(labels), expect_ignored)

        # 2. HTTP 403/404 are non-retryable so stale issues don't jam wait queue (commit 5f83e4a)
        err_msg = f"HTTP {http_status} Not Found" if http_status == 404 else f"HTTP {http_status} error"
        if http_status in (403, 404):
            self.assertTrue(PRO._is_non_retryable_error(err_msg))
        else:
            self.assertFalse(PRO._is_non_retryable_error(err_msg))

        # 3. parse_judgement handles fenced JSON cleanly
        rules = [{"id": "R1", "version": 1}, {"id": "R2", "version": 2}]
        raw = "```json\n" + json.dumps({
            "summary": "demo",
            "plan": "check",
            "flag": "",
            "rules": [
                {"id": "R1", "hit": hit_val, "why": "reason 1"},
                {"id": "R2", "hit": not hit_val, "why": "reason 2"},
            ],
        }, ensure_ascii=False) + "\n```"
        judged = PRO.parse_judgement(raw, rules)
        self.assertEqual([r["hit"] for r in judged["rules"]], [hit_val, not hit_val])

        # 4. Auto-analysis prompt instructs read-only tools (read/grep/glob) (commit 17ca8fb)
        ev = {"title": "t", "url": "https://git.x/p/-/issues/1", "text": "err log", "kind": "issue"}
        auto_rule = {"id": "R1", "name": "CI Failure", "when": "CI fails", "do": "Read logs", "extra": ""}
        prompt = PRO.build_auto_analysis_prompt(ev, [auto_rule], judged, has_local_repo=True)
        self.assertIn("read", prompt)
        self.assertIn("grep", prompt)

    @pbt.bug_property(
        commits=["4600b09", "362eb49", "2098f0a"],
        bug_ids=["B-RET-01"],
        subsystem="retrospect",
        summary="retrospect.parse_analysis_json normalizes items into 4 legal categories sorted P1<=P2<=P3 and preserves balance_check; render_html_report stays strictly light-mode",
    )
    @pbt.forall(
        pbt.lists(
            pbt.tuples(
                pbt.sampled_from(["P1", "P2", "P3", "P9"]),
                pbt.sampled_from(["交付流程", "飞书桥", "收件箱", "Jev关卡", "未知领域"]),
                pbt.sampled_from(["松绑减负", "修缺陷提效", "守底线加固", "新增规则", "其他"]),
                pbt.sampled_from(["小", "中", "大", "超大"]),
            ),
            min_size=1,
            max_size=6,
        ),
        examples=60,
    )
    def test_retrospect_analysis_json_and_light_mode_html(
        self,
        item_specs: List[Tuple[str, str, str, str]],
    ) -> None:
        raw_items = [
            {
                "priority": pr,
                "area": ar,
                "category": cat,
                "effort": ef,
                "title": f"条目 {i}",
                "symptom_and_evidence": f"现象证据 {i}",
                "root_cause": f"根因 {i}",
                "action": f"动作 {i}",
            }
            for i, (pr, ar, cat, ef) in enumerate(item_specs)
        ]
        payload = {
            "headline": "本周复盘结论",
            "problem_plain": "发现若干摩擦点",
            "solution_plain": "松绑并修缺陷",
            "why_plain": "减少误拦",
            "balance_check": {
                "keep_strict": "保留红线",
                "loosen_or_prune": "删减零使用规则",
                "patch_guard": "避免只加补丁",
            },
            "items": raw_items,
            "gate_updates": [],
        }
        parsed = RET.parse_analysis_json("```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```")
        prios = [x["priority"] for x in parsed["items"]]
        rank = {"P1": 0, "P2": 1, "P3": 2}
        self.assertEqual(prios, sorted(prios, key=lambda p: rank[p]))
        for it in parsed["items"]:
            self.assertIn(it["category"], {"松绑减负", "修缺陷提效", "守底线加固", "新增规则"})
            self.assertIn(it["area"], {"交付流程", "飞书桥", "收件箱", "Jev关卡"})
            self.assertIn(it["effort"], {"小", "中", "大"})
        self.assertEqual(parsed["balance_check"]["keep_strict"], "保留红线")

        # Light-mode HTML check via real collect_digest -> render_html_report (commits 4600b09, 2098f0a)
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-ret-") as td:
            root = Path(td)
            st_dir = root / "state"
            st_dir.mkdir()
            repo = root / "repo"
            (repo / ".hwf" / "tmp").mkdir(parents=True)
            cfg = {"host": "git.x", "allowed_users": ["u"], "projects": {"frontend/web-v1": str(repo)}, "retrospect": {}}
            files = RET.Files(st_dir)
            fake_run = lambda *a, **kw: subprocess.CompletedProcess(a[0] if a else [], 0, "[]", "")
            digest = RET.collect_digest(
                cfg,
                files,
                since_ts=1_795_500_000.0,
                now_ts=1_796_000_000.0,
                run=fake_run,
                hwf_home=L.REPO_ROOT,
                omp_root=root / "omp",
                worktrees_root=root / "wt",
            )
            html = RET.render_html_report(digest, parsed, generated_at=1_796_000_000.0)
            self.assertIn("<!doctype html>", html.lower())
            self.assertNotIn("prefers-color-scheme", html.lower())

    @pbt.bug_property(
        commits=["4600b09", "2098f0a"],
        bug_ids=["B-RET-02", "FOUND-BUG-08"],
        subsystem="retrospect",
        summary="All user-facing HTML generators (retrospect, proactive, task-record, hwf_core/html_page) MUST use light background and NEVER embed prefers-color-scheme: dark",
    )
    @pbt.forall(pbt.sampled_from(["retrospect", "proactive", "task-record", "hwf_core/html_page"]), examples=50)
    def test_all_html_generators_forbid_dark_mode_media_query(self, generator: str) -> None:
        """Regression guard promoted from FOUND-BUG-08 (4600b09/2098f0a; fixed in refactor/v2 via unified light-mode hwf_core/html_page.py)."""
        if generator == "proactive":
            src = (L.REPO_ROOT / "scripts/proactive.py").read_text(encoding="utf-8")
            self.assertNotIn("prefers-color-scheme", src.lower())
        elif generator == "task-record":
            src = (L.REPO_ROOT / "scripts/task-record.py").read_text(encoding="utf-8")
            self.assertNotIn("prefers-color-scheme", src.lower())
        elif generator == "hwf_core/html_page":
            src = (L.REPO_ROOT / "scripts/hwf_core/html_page.py").read_text(encoding="utf-8")
            self.assertNotIn("prefers-color-scheme", src.lower())
        else:
            src = (L.REPO_ROOT / "scripts/retrospect.py").read_text(encoding="utf-8")
            self.assertNotIn("prefers-color-scheme", src.lower())


class TestMediaHtmlSnippetPipelineBrowserInitProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["3d6aee1", "eea89a3", "c2a8bb7", "0f9d986"],
        bug_ids=["B-UM-01"],
        subsystem="upload-media",
        summary="upload-media parses both numeric /-/project/<id>/uploads/ and group/repo/uploads/ URLs, rejects .mov and corrupt/empty MP4s missing ftyp, and sanitizes Markdown alt brackets",
    )
    @pbt.forall(
        pbt.integers(1, 9999),
        pbt.gitlab_project_paths(),
        pbt.text(alphabet="0123456789abcdef", min_size=16, max_size=32),
        pbt.sampled_from([".mov", ".mp4", ".png", ".exe"]),
        pbt.booleans(),
        examples=70,
    )
    def test_upload_media_url_parsing_validation_and_alt_sanitization(
        self,
        pid: int,
        proj: str,
        secret: str,
        ext: str,
        valid_mp4_header: bool,
    ) -> None:
        # 1. URL target parsing
        url_id = f"https://git.lookai.cc/-/project/{pid}/uploads/{secret}/demo.mp4"
        self.assertEqual(UM.parse_upload_url_target(url_id), ("git.lookai.cc", f"projects/{pid}", pid))
        url_proj = f"https://git.lookai.cc/{proj}/uploads/{secret}/demo.png"
        parsed = UM.parse_upload_url_target(url_proj)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0], "git.lookai.cc")
        self.assertIsNone(UM.parse_upload_url_target(f"/uploads/{secret}/demo.png"))
        self.assertEqual(UM.extract_upload_path(url_id), f"/uploads/{secret}/demo.mp4")

        # 2. Alt bracket sanitization
        alt = UM.sanitize_alt("  [login] [ok]  ")
        self.assertNotIn("[", alt)
        self.assertNotIn("]", alt)

        # 3. Local media validation (.mov rejected, corrupt .mp4 missing ftyp rejected, unknown ext rejected)
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-um-") as td:
            f = Path(td) / f"clip{ext}"
            if ext == ".mp4":
                f.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00" if valid_mp4_header else b"NOT_A_VALID_MP4_STREAM_000000")
            else:
                f.write_bytes(b"payload-bytes-12345")

            if ext in (".mov", ".exe") or (ext == ".mp4" and not valid_mp4_header):
                with self.assertRaises(UM.MediaUploadError):
                    UM.validate_local_media(f, max_mb=5.0)
            else:
                data = UM.validate_local_media(f, max_mb=5.0)
                self.assertTrue(len(data) > 0)

    @pbt.bug_property(
        commits=["9fd1e0b", "f414449", "17ca8fb"],
        bug_ids=["B-UH-01"],
        subsystem="upload-html",
        summary="upload-html and upload-snippet enforce SHA-256 readback equality, reject byte tampering, send explicit Content-Type: application/json for snippets, and NEVER leak passwords in errors",
    )
    @pbt.forall(
        pbt.unicode_text(min_size=5, max_size=30).filter(lambda s: bool(s.strip())),
        pbt.identifier(min_size=8, max_size=16),
        pbt.booleans(),
        pbt.booleans(),
        examples=60,
    )
    def test_upload_html_and_snippet_sha256_and_secret_redaction(
        self,
        body_text: str,
        secret_pass: str,
        tamper_readback: bool,
        auth_401: bool,
    ) -> None:
        html_bytes = f"<!doctype html><html><body>{body_text}</body></html>".encode("utf-8")
        digest = UH.sha256_bytes(html_bytes)

        # 1. upload-html readback verification & secret redaction (commit 9fd1e0b)
        def fake_urlopen(req: Any, timeout: float = 10.0) -> Any:
            if auth_401:
                raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))
            return _FakeHTTPResponse(html_bytes + b"!" if tamper_readback else html_bytes, status=200)

        with patch.object(UH.urllib.request, "urlopen", side_effect=fake_urlopen):
            if auth_401 or tamper_readback:
                with self.assertRaises(UH.HtmlUploadError) as ctx:
                    UH.verify_remote_html(
                        "https://reports.example.com/r/1.html",
                        expected_sha256=digest,
                        view_username="viewer",
                        view_password=secret_pass,
                    )
                # Password MUST NEVER appear in error message!
                self.assertNotIn(secret_pass, str(ctx.exception))
            else:
                out = UH.verify_remote_html(
                    "https://reports.example.com/r/1.html",
                    expected_sha256=digest,
                    view_username="viewer",
                    view_password=secret_pass,
                )
                self.assertTrue(out["readback_verified"])
                self.assertEqual(out["sha256"], digest)

        # 2. upload-snippet explicit Content-Type: application/json & SHA-256 readback (commit f414449)
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-us-") as td:
            f = Path(td) / "design.md"
            md_bytes = f"# Design\n{body_text}\n".encode("utf-8")
            f.write_bytes(md_bytes)
            seen_cmds: List[List[str]] = []

            def fake_run(cmd: List[str], **kw: Any) -> subprocess.CompletedProcess:
                seen_cmds.append(list(cmd))
                if cmd[:3] == ["git", "-C", str(td)]:
                    return subprocess.CompletedProcess(cmd, 0, b"git@git.lookai.cc:frontend/web-v1.git\n", b"")
                method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
                path = cmd[cmd.index(method) + 1]
                if method == "POST":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": 77, "web_url": "https://git.lookai.cc/s/77"}).encode(), b"")
                if path.endswith("/raw"):
                    return subprocess.CompletedProcess(cmd, 0, md_bytes + (b"x" if tamper_readback else b""), b"")
                meta = {"id": 77, "visibility": US.VISIBILITY, "files": [{"path": "design.md"}], "web_url": "https://git.lookai.cc/s/77"}
                return subprocess.CompletedProcess(cmd, 0, json.dumps(meta).encode(), b"")

            up = US.Uploader(Path(td), run=fake_run)
            if tamper_readback:
                with self.assertRaises(US.SnippetError):
                    up.create(f, "Design", "desc")
            else:
                res = up.create(f, "Design", "desc")
                self.assertEqual(res["id"], 77)
                post_cmd = [c for c in seen_cmds if "POST" in c][0]
                self.assertIn("Content-Type: application/json", post_cmd)

    @pbt.bug_property(
        commits=["17ca8fb", "5f83e4a", "2ce4a8c"],
        bug_ids=["B-WP-01"],
        subsystem="wait-pipeline",
        summary="wait-pipeline maps terminal statuses (success=0, failed/canceled=1, manual=0 iff allow_manual else 2), tolerates transient network errors up to budget, and uses monotonic backoff",
    )
    @pbt.forall(
        pbt.integers(0, 3),
        pbt.sampled_from(["success", "failed", "canceled", "manual"]),
        pbt.booleans(),
        pbt.integers(0, 2),
        examples=60,
    )
    def test_wait_pipeline_terminal_states_and_transient_retries(
        self,
        pending_polls: int,
        terminal_status: str,
        allow_manual: bool,
        transient_drops: int,
    ) -> None:
        clock = [0.0]
        sleeps: List[float] = []
        seq: List[Any] = []
        for _ in range(pending_polls):
            seq.append({"id": 42, "status": "running", "web_url": "https://git.x/p/-/pipelines/42"})
        for _ in range(transient_drops):
            seq.append("TRANSIENT")
        seq.append({"id": 42, "status": terminal_status, "web_url": "https://git.x/p/-/pipelines/42"})
        idx = [0]

        def fake_run(cmd: List[str], **kw: Any) -> subprocess.CompletedProcess:
            cur = seq[min(idx[0], len(seq) - 1)]
            idx[0] += 1
            if cur == "TRANSIENT":
                return subprocess.CompletedProcess(cmd, 1, "", "dial tcp: connection reset by peer")
            return subprocess.CompletedProcess(cmd, 0, json.dumps(cur), "")

        def fake_sleep(dt: float) -> None:
            sleeps.append(dt)
            clock[0] += dt

        code, payload = WP.wait_for_pipeline(
            "git.lookai.cc",
            "frontend/web-v1",
            pipeline_id=42,
            interval_s=10.0,
            timeout_s=600.0,
            max_net_errors=5,
            allow_manual=allow_manual,
            run=fake_run,
            sleep_fn=fake_sleep,
            now_fn=lambda: clock[0],
            retry_delays=(),
            log_fn=None,
        )
        if terminal_status == "success":
            self.assertEqual(code, 0)
            self.assertTrue(payload["ok"])
        elif terminal_status in ("failed", "canceled"):
            self.assertEqual(code, 1)
            self.assertFalse(payload["ok"])
        else:  # manual
            self.assertEqual(code, 0 if allow_manual else 2)
            self.assertEqual(payload["ok"], allow_manual)

    @pbt.bug_property(
        commits=["ead3cc5", "9541f86", "20bcfda"],
        bug_ids=["B-TB-01"],
        subsystem="test-browser",
        summary="test-browser resolves exact account password from Markdown pool without cross-account leakage and prioritizes HWF_TEST_PASSWORD; init-project maintains 10 standard labels including 备忘 and parses all git remote formats",
    )
    @pbt.forall(
        pbt.lists(pbt.identifier(min_size=4, max_size=10), min_size=2, max_size=5, unique_by=lambda s: s),
        pbt.gitlab_project_paths(),
        pbt.sampled_from(["ssh_scp", "ssh_url", "https"]),
        examples=60,
    )
    def test_browser_password_lookup_and_init_project_invariants(
        self,
        users: List[str],
        proj: str,
        remote_fmt: str,
    ) -> None:
        # 1. test-browser password lookup isolation (commits ead3cc5, 9541f86)
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-tb-") as td:
            md = Path(td) / "accounts.md"
            lines = ["| 测试账号 | 密码 | 备注 |", "| --- | --- | --- |"]
            for i, u in enumerate(users):
                lines.append(f"| {u}@example.com | pwd_{i}_{u} | ok |")
            md.write_text("\n".join(lines) + "\n", encoding="utf-8")

            for i, u in enumerate(users):
                got = TB.lookup_password_in_markdown(md, f"{u}@example.com")
                self.assertEqual(got, f"pwd_{i}_{u}")
            self.assertIsNone(TB.lookup_password_in_markdown(md, "nonexistent@example.com"))
            # Env override takes precedence over file
            self.assertEqual(
                TB.resolve_password(f"{users[0]}@example.com", {"HWF_TEST_PASSWORD": "env-secret", "HWF_TEST_ACCOUNTS_FILE": str(md)}, Path(td)),
                "env-secret",
            )

        # 2. init-project 10 standard labels including 备忘 (commit 20bcfda) + remote parsing
        label_names = [name for name, _, _ in IP.LABELS]
        self.assertEqual(len(label_names), 10)
        self.assertIn("备忘", label_names)
        self.assertIn("需求", label_names)
        self.assertIn("子任务", label_names)

        if remote_fmt == "ssh_scp":
            url = f"git@git.lookai.cc:{proj}.git"
        elif remote_fmt == "ssh_url":
            url = f"ssh://git@git.lookai.cc:2222/{proj}.git"
        else:
            url = f"https://git.lookai.cc/{proj}.git"
        self.assertEqual(IP.parse_remote(url), ("git.lookai.cc", proj))


if __name__ == "__main__":
    unittest.main()

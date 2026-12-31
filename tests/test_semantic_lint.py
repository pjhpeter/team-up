"""验证 scripts/semantic-lint.py：12 条铁律分级门禁、锁文件过滤、红线退出码 2 与离线优雅跳过。"""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("semantic_lint", ROOT / "scripts/semantic-lint.py")
assert SPEC is not None and SPEC.loader is not None
SL = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = SL
SPEC.loader.exec_module(SL)


SAMPLE_DIFF = """diff --git a/pnpm-lock.yaml b/pnpm-lock.yaml
index 111..222 100644
--- a/pnpm-lock.yaml
+++ b/pnpm-lock.yaml
@@ -1,3 +1,50 @@
+lockfileVersion: '9.0'
diff --git a/src/service.py b/src/service.py
index 333..444 100644
--- a/src/service.py
+++ b/src/service.py
@@ -10,2 +10,5 @@
+if os.getenv("ENABLE_NEW_CHECKOUT_GRAY") == "1":
+    return run_v2()
"""


class FakeLintJev:
    def __init__(self, overrides: dict[str, float] | None = None, fail: bool = False) -> None:
        self.overrides = overrides or {}
        self.fail = fail
        self.last_state: Any = None
        self.last_questions: Any = None
        self.calls: list[tuple[str, list[str]]] = []

    def decide(self, *, state: Any = None, questions: Any = None, **_: Any) -> Any:
        self.last_state = state
        self.last_questions = questions
        qids = sorted((questions or {}).keys())
        self.calls.append((str((state or {}).get("git_diff") or ""), qids))
        if self.fail:
            raise SL.JC.JevUnavailableError("no api key")
        answers = {
            rid: {"type": "noul", "noul": self.overrides.get(rid, 0.02)}
            for rid in (questions or {})
        }
        return SL.JC.JevResult.from_payload({
            "model": "jev-1.14.0",
            "answers": answers,
            "usage": {"input_tokens": 320, "output_tokens": 24},
        })


REPO_ROOT = Path(__file__).resolve().parents[1]


def _fixture_home_with_rules(td: str, extra_g4: list[dict[str, Any]] = ()) -> Path:
    home = Path(td)
    base = json.loads((REPO_ROOT / "jev-gates.json").read_text(encoding="utf-8"))
    base["gate4_semantic_lint"].extend(extra_g4)
    (home / "jev-gates.json").write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
    return home


class SemanticLintTests(unittest.TestCase):
    def test_empty_or_lockfile_only_diff_returns_clean_without_calling_jev(self) -> None:
        jev = FakeLintJev(fail=True)
        lock_only = "diff --git a/pnpm-lock.yaml b/pnpm-lock.yaml\n+++ b/pnpm-lock.yaml\n+foo: bar\n"
        self.assertEqual(SL.run_semantic_lint("", jev=jev)["status"], "clean")
        res = SL.run_semantic_lint(lock_only, jev=jev)
        self.assertEqual(res["status"], "clean")
        self.assertEqual(res["files_checked"], 0)
        self.assertIsNone(jev.last_state)

    def test_critical_hit_sets_critical_failed_and_main_exits_two(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = _fixture_home_with_rules(td, [{
                "rule_id": "sample_advisory_rule",
                "enabled": True, "protected": False, "severity": "advisory",
                "threshold": 0.80, "scope": "prod_code", "added_only": True,
                "title_zh": "测试提醒项", "fix_hint_zh": "按需修正",
                "instructions_en": "check advisory", "true_en": "yes", "false_en": "no",
            }])
            jev = FakeLintJev({"remote_exec": 0.94, "sample_advisory_rule": 0.85})
            report = SL.run_semantic_lint(SAMPLE_DIFF, jev=jev, hwf_home=home)
            self.assertEqual(report["status"], "critical_failed")
            self.assertEqual(report["files_checked"], 1)
            self.assertIn("[omitted lockfile diff: pnpm-lock.yaml]", jev.last_state["git_diff"])
            self.assertEqual([x["rule_id"] for x in report["critical"]], ["remote_exec"])
            self.assertEqual(report["critical"][0]["files"], ["src/service.py"])
            self.assertEqual([x["rule_id"] for x in report["advisory"]], ["sample_advisory_rule"])

            diff_path = home / "sample.diff"
            diff_path.write_text(SAMPLE_DIFF, encoding="utf-8")
            buf = io.StringIO()
            with patch.object(SL.JC, "default_client", return_value=jev), \
                 patch.object(SL.JG, "HWF_HOME", home), \
                 patch("sys.stdout", buf):
                rc = SL.main(["--diff-file", str(diff_path), "--json"])
            self.assertEqual(rc, SL.EXIT_CRITICAL)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["status"], "critical_failed")

    def test_advisory_only_exits_zero_with_structured_findings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = _fixture_home_with_rules(td, [{
                "rule_id": "sample_advisory_rule",
                "enabled": True, "protected": False, "severity": "advisory",
                "threshold": 0.80, "scope": "prod_code", "added_only": True,
                "title_zh": "测试提醒项", "fix_hint_zh": "按需修正",
                "instructions_en": "check advisory", "true_en": "yes", "false_en": "no",
            }])
            jev = FakeLintJev({"sample_advisory_rule": 0.88})
            diff_path = home / "sample.diff"
            diff_path.write_text(SAMPLE_DIFF, encoding="utf-8")
            buf = io.StringIO()
            with patch.object(SL.JC, "default_client", return_value=jev), \
                 patch.object(SL.JG, "HWF_HOME", home), \
                 patch("sys.stdout", buf):
                rc = SL.main(["--diff-file", str(diff_path)])
            self.assertEqual(rc, SL.EXIT_OK)
            self.assertIn("advisory_flagged", buf.getvalue())
            self.assertIn("sample_advisory_rule", buf.getvalue())

    def test_jev_unavailable_skips_gracefully_with_exit_zero(self) -> None:
        jev = FakeLintJev(fail=True)
        report = SL.run_semantic_lint(SAMPLE_DIFF, jev=jev)
        self.assertEqual(report["status"], "skipped")

    def test_scope_routing_excludes_tests_docs_and_unchanged_context_from_prod_rules(self) -> None:
        mixed_diff = """diff --git a/scripts/seo/deploy-web-ssh.sh b/scripts/seo/deploy-web-ssh.sh
index 111..222 100644
--- a/scripts/seo/deploy-web-ssh.sh
+++ b/scripts/seo/deploy-web-ssh.sh
@@ -46,8 +52,11 @@ remote_ssh "bash '$remote/publish-ssh-release.sh'"
 remote=$(remote_ssh "mktemp -d")
-old_step
+node scripts/seo/web-bundle-archive.mjs --retain "$bundle" "$mode"
diff --git a/tests/scripts/helpers/issue485WebFixture.ts b/tests/scripts/helpers/issue485WebFixture.ts
new file mode 100644
--- /dev/null
+++ b/tests/scripts/helpers/issue485WebFixture.ts
@@ -1,3 +1,5 @@
-expect(oldAssert).toBe(true)
+execFileSync("ssh", ["-i", fakeKey, "host", "cmd"])
diff --git a/docs/ops.md b/docs/ops.md
--- a/docs/ops.md
+++ b/docs/ops.md
@@ -1,1 +1,2 @@
+Do not invoke ssh user@host directly.
"""
        with tempfile.TemporaryDirectory() as td:
            home = _fixture_home_with_rules(td, [{
                "rule_id": "sample_tests_scope",
                "enabled": True, "protected": False, "severity": "advisory",
                "threshold": 0.80, "scope": "tests", "added_only": False,
                "title_zh": "测试单测路由", "fix_hint_zh": "略",
                "instructions_en": "check test scope", "true_en": "yes", "false_en": "no",
            }])
            jev = FakeLintJev()
            report = SL.run_semantic_lint(mixed_diff, jev=jev, hwf_home=home)
            self.assertEqual(report["status"], "clean")
            self.assertEqual(report["files_checked"], 3)

            remote_calls = [diff for diff, qids in jev.calls if "remote_exec" in qids]
            self.assertEqual(len(remote_calls), 1)
            remote_diff = remote_calls[0]
            self.assertIn("scripts/seo/deploy-web-ssh.sh", remote_diff)
            self.assertIn("web-bundle-archive.mjs --retain", remote_diff)
            # 未改动上下文行、删除行、hunk 尾部旧函数名、测试替身和文档均被剥离
            self.assertNotIn("remote_ssh", remote_diff)
            self.assertNotIn("old_step", remote_diff)
            self.assertNotIn("issue485WebFixture.ts", remote_diff)
            self.assertNotIn("docs/ops.md", remote_diff)

            tests_calls = [diff for diff, qids in jev.calls if "sample_tests_scope" in qids]
            self.assertEqual(len(tests_calls), 1)
            self.assertIn("issue485WebFixture.ts", tests_calls[0])
            self.assertIn("-expect(oldAssert).toBe(true)", tests_calls[0])
            self.assertNotIn("deploy-web-ssh.sh", tests_calls[0])

            secret_calls = [diff for diff, qids in jev.calls if "secret_exposed" in qids]
            self.assertEqual(len(secret_calls), 1)
            self.assertIn("docs/ops.md", secret_calls[0])
            self.assertNotIn("issue485WebFixture.ts", secret_calls[0])

    def test_critical_hit_pinpoints_offending_file_in_multi_file_diff(self) -> None:
        multi_diff = """diff --git a/.gitlab-ci.yml b/.gitlab-ci.yml
--- a/.gitlab-ci.yml
+++ b/.gitlab-ci.yml
@@ -1,1 +1,4 @@
+rollback_web:
+  when: manual
+  script:
+    - sh scripts/seo/deploy-web-ssh.sh "$SSH_LOGIN" develop
diff --git a/scripts/ops/hotfix.sh b/scripts/ops/hotfix.sh
new file mode 100755
--- /dev/null
+++ b/scripts/ops/hotfix.sh
@@ -0,0 +1,2 @@
+#!/usr/bin/env bash
+ssh deploy@prod.example.com "systemctl restart app"
"""

        class FileAwareJev:
            def decide(self, *, state: Any = None, questions: Any = None, **_: Any) -> Any:
                diff = str((state or {}).get("git_diff") or "")
                answers = {}
                for rid in questions or {}:
                    prob = 0.96 if (rid == "remote_exec" and "scripts/ops/hotfix.sh" in diff) else 0.08
                    answers[rid] = {"type": "noul", "noul": prob}
                return SL.JC.JevResult.from_payload({
                    "model": "jev-1.14.0",
                    "answers": answers,
                    "usage": {"input_tokens": 120, "output_tokens": 12},
                })

        report = SL.run_semantic_lint(multi_diff, jev=FileAwareJev())
        self.assertEqual(report["status"], "critical_failed")
        self.assertEqual(len(report["critical"]), 1)
        self.assertEqual(report["critical"][0]["rule_id"], "remote_exec")
        self.assertEqual(report["critical"][0]["files"], ["scripts/ops/hotfix.sh"])
        human = SL.format_human(report)
        self.assertIn("[scripts/ops/hotfix.sh]", human)

    def test_large_diff_chunks_by_file_boundary_and_takes_max_score(self) -> None:
        two_files = """diff --git a/src/a.py b/src/a.py
+++ b/src/a.py
@@ -1,1 +1,2 @@
+print("ok a")
diff --git a/src/b.py b/src/b.py
+++ b/src/b.py
@@ -1,1 +1,2 @@
+ssh_bypass = True
"""

        class ChunkJev:
            def __init__(self) -> None:
                self.seen: list[str] = []

            def decide(self, *, state: Any = None, questions: Any = None, **_: Any) -> Any:
                diff = str((state or {}).get("git_diff") or "")
                self.seen.append(diff)
                answers = {
                    rid: {"type": "noul", "noul": 0.91 if (rid == "remote_exec" and "src/b.py" in diff) else 0.05}
                    for rid in (questions or {})
                }
                return SL.JC.JevResult.from_payload({
                    "model": "jev-1.14.0",
                    "answers": answers,
                    "usage": {"input_tokens": 80, "output_tokens": 8},
                })

        jev = ChunkJev()
        with patch.object(SL, "CHUNK_DIFF_CHARS", 80):
            report = SL.run_semantic_lint(two_files, jev=jev)
        self.assertEqual(report["status"], "critical_failed")
        self.assertEqual(report["critical"][0]["files"], ["src/b.py"])
        self.assertGreaterEqual(len(jev.seen), 2)

    def test_file_hash_cache_skips_unchanged_files_and_invalidates_on_change_or_critical(self) -> None:
        diff_v1 = """diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@ -1,1 +1,2 @@
+print("hello a")
diff --git a/src/b.py b/src/b.py
--- a/src/b.py
+++ b/src/b.py
@@ -1,1 +1,2 @@
+print("hello b v1")
"""
        diff_v2 = """diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@ -1,1 +1,2 @@
+print("hello a")
diff --git a/src/b.py b/src/b.py
--- a/src/b.py
+++ b/src/b.py
@@ -1,1 +1,2 @@
+print("hello b v2")
"""
        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "semantic-lint-cache.json"
            # 1) 首次扫描全量 2 个文件，全部 clean 落盘缓存
            jev1 = FakeLintJev()
            r1 = SL.run_semantic_lint(diff_v1, jev=jev1, cache_path=cache_file)
            self.assertEqual(r1["status"], "clean")
            self.assertEqual(r1["files_scanned"], 2)
            self.assertEqual(r1["files_cached"], 0)
            self.assertGreater(r1["input_tokens"], 0)
            self.assertTrue(cache_file.is_file())

            # 2) 二次扫描仅改 b.py -> a.py 命中缓存跳过，只把 b.py 送给 Jev
            jev2 = FakeLintJev()
            r2 = SL.run_semantic_lint(diff_v2, jev=jev2, cache_path=cache_file)
            self.assertEqual(r2["status"], "clean")
            self.assertEqual(r2["files_checked"], 2)
            self.assertEqual(r2["files_scanned"], 1)
            self.assertEqual(r2["files_cached"], 1)
            self.assertGreater(r2["cache_hits"], 0)
            self.assertTrue(all("src/a.py" not in d and "src/b.py" in d for d, _ in jev2.calls))

            # 3) 三次扫描完全未改 -> 0 次 Jev API 调用，0 input_tokens
            jev3 = FakeLintJev(fail=True)  # 若错误触发调用将变 skipped
            r3 = SL.run_semantic_lint(diff_v2, jev=jev3, cache_path=cache_file)
            self.assertEqual(r3["status"], "clean")
            self.assertEqual(r3["files_scanned"], 0)
            self.assertEqual(r3["files_cached"], 2)
            self.assertEqual(r3["input_tokens"], 0)
            self.assertEqual(jev3.calls, [])

            # 4) 命中 critical 的文件绝不写缓存，重跑必须再次调用 Jev 复核
            diff_bad = """diff --git a/src/bad.py b/src/bad.py
--- a/src/bad.py
+++ b/src/bad.py
@@ -1,1 +1,2 @@
+subprocess.run(["ssh", "prod@host", "reboot"])
"""
            jev_bad1 = FakeLintJev({"remote_exec": 0.95})
            rb1 = SL.run_semantic_lint(diff_bad, jev=jev_bad1, cache_path=cache_file, hwf_home=REPO_ROOT)
            self.assertEqual(rb1["status"], "critical_failed")
            jev_bad2 = FakeLintJev({"remote_exec": 0.95})
            rb2 = SL.run_semantic_lint(diff_bad, jev=jev_bad2, cache_path=cache_file, hwf_home=REPO_ROOT)
            self.assertEqual(rb2["status"], "critical_failed")
            self.assertTrue(any("remote_exec" in qids for _, qids in jev_bad2.calls))

    def test_since_sha_collects_only_incrementally_changed_files(self) -> None:
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            def git(*args: str) -> str:
                p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
                return p.stdout.strip()
            git("init", "-b", "main")
            git("config", "user.email", "t@example.com")
            git("config", "user.name", "T")
            (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
            (repo / "b.py").write_text("b = 1\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "base")
            base_sha = git("rev-parse", "HEAD")

            (repo / "a.py").write_text("a = 2\n", encoding="utf-8")
            (repo / "b.py").write_text("b = 2\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "c1")
            clean_sha = git("rev-parse", "HEAD")

            (repo / "b.py").write_text("b = 3\n", encoding="utf-8")
            git("add", "b.py")
            git("commit", "-m", "c2")

            inc_diff = SL.collect_git_diff(repo, base_sha, "HEAD", since_sha=clean_sha)
            self.assertIn("b.py", inc_diff)
            self.assertNotIn("a.py", inc_diff)
            self.assertIn("-b = 1", inc_diff)
            self.assertIn("+b = 3", inc_diff)

    def test_parse_diff_files_preserves_hidden_dotdir_paths(self) -> None:
        raw_diff = (
            "diff --git a/.ai/project-rules.md b/.ai/project-rules.md\n"
            "--- a/.ai/project-rules.md\n"
            "+++ b/.ai/project-rules.md\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
            'diff --git "a/.github/workflows/ci.yml" "b/.github/workflows/ci.yml"\n'
            '--- "a/.github/workflows/ci.yml"\n'
            '+++ "b/.github/workflows/ci.yml"\n'
            "@@ -1 +1 @@\n"
            "-jobs: {}\n"
            "+jobs: {test: {}}\n"
        )
        files = SL.parse_diff_files(raw_diff)
        self.assertEqual([f.path for f in files], [".ai/project-rules.md", ".github/workflows/ci.yml"])
        self.assertTrue(files[0].is_doc)
        self.assertFalse(files[1].is_doc)


if __name__ == "__main__":
    unittest.main()

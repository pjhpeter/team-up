#!/usr/bin/env python3
"""业务仓规则文档只读自动体检（repo_rule_audit.py）与 retrospect 集成单测。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import repo_rule_audit as RRA


def _load_retrospect():
    spec = importlib.util.spec_from_file_location("retrospect_rra_test", SCRIPTS_DIR / "retrospect.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_repo_with_origin_main(
    root: Path,
    files: dict[str, str],
    *,
    commit_date: str = "2026-10-01T10:00:00+08:00",
    remote_url: str = "git@git.bootingai.net:backend/demo-svc.git",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        "GIT_AUTHOR_DATE": commit_date,
        "GIT_COMMITTER_DATE": commit_date,
    }
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(root), "remote", "add", "origin", remote_url], check=True, capture_output=True, env=env)
    for rel, content in files.items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(root), "commit", "-m", "init"], check=True, capture_output=True, env=env)
    sha = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "-C", str(root), "update-ref", "refs/remotes/origin/main", sha], check=True, capture_output=True)
    return root


class RepoRuleAuditTests(unittest.TestCase):
    def test_unconfigured_or_empty_repos_silently_skip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-rra-empty-") as tmp:
            home = Path(tmp)
            rep_none = RRA.audit_configured_repos({}, hwf_home=home)
            self.assertFalse(rep_none["enabled"])
            self.assertEqual(rep_none["findings_total"], 0)

            (home / "gitlab-inbox.local.json").write_text(
                json.dumps({"repo_rule_audit": {"repos": []}}), encoding="utf-8"
            )
            rep_empty = RRA.audit_configured_repos({}, hwf_home=home)
            self.assertFalse(rep_empty["enabled"])
            self.assertEqual(rep_empty["repos_scanned"], 0)

    def test_resolves_gitlab_path_bare_name_and_local_path_without_ensure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-rra-res-") as tmp:
            base = Path(tmp)
            code_root = base / "code"
            home = base / "hwf"
            home.mkdir()
            repo = _init_repo_with_origin_main(
                code_root / "demo-svc",
                {"AGENTS.md": "# Demo\n", "src/ok.go": "package main\n"},
                remote_url="git@git.bootingai.net:backend/demo-svc.git",
            )
            cfg = {"host": "git.bootingai.net", "code_root": str(code_root)}
            with patch.object(RRA.GP.RepoResolver, "ensure", side_effect=AssertionError("ensure must never be called")):
                # 1) GitLab 项目路径
                r1 = RRA.audit_configured_repos(cfg, hwf_home=home, repos_override=["backend/demo-svc"], code_root=code_root)
                self.assertEqual(r1["repos_scanned"], 1)
                # 2) 裸仓库名
                r2 = RRA.audit_configured_repos(cfg, hwf_home=home, repos_override=["demo-svc"], code_root=code_root)
                self.assertEqual(r2["repos_scanned"], 1)
                # 3) 本地路径
                r3 = RRA.audit_configured_repos(cfg, hwf_home=home, repos_override=[str(repo)], code_root=code_root)
                self.assertEqual(r3["repos_scanned"], 1)
                # 未克隆项目必须跳过而非 clone
                r4 = RRA.audit_configured_repos(cfg, hwf_home=home, repos_override=["backend/missing-repo"], code_root=code_root)
                self.assertEqual(r4["repos_scanned"], 0)
                self.assertEqual(r4["repos_skipped"], 1)
                self.assertEqual(r4["repos"][0]["reason"], "local_clone_not_found")

    def test_detects_all_three_categories_and_keeps_worktree_clean(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-rra-checks-") as tmp:
            repo = _init_repo_with_origin_main(
                Path(tmp) / "svc",
                {
                    "AGENTS.md": (
                        "# Rules\n"
                        "- 详见 [缺失锚点](docs/guide.md#nope-anchor)\n"
                        "- 初始化入口位于 `internal/missing/file.go`\n"
                        "- 旧路径 `internal/legacy/ignored.go` 已废弃\n"
                        "- 某条核心约束状态：inferred\n"
                        "- 某条核心约束状态：confirmed\n"
                        "- 待实现：限流开关逻辑尚未迁移完成\n"
                        "- 队列最多 10 个任务\n"
                        "- 队列最多 50 个任务\n"
                        "- 通过 `./styles/theme.css` 导出 `./dist/theme.css`\n"
                        "- 单画布最多 50 个协作者\n"
                        "- 单画布最多 20 个分享链接\n"
                        + ("填充内容说明文字用于测试体积阈值。\n" * 620)
                    ),
                    "CLAUDE.md": "# Independent Claude Rules\n- 未声明优先级。\n",
                    "docs/guide.md": "# 真实标题\n正文。\n",
                },
                commit_date="2026-10-01T10:00:00+08:00",
            )
            # 在工作树里制造一个未提交修改，确认扫描读 origin/main 且绝不覆盖/改动工作树
            (repo / "AGENTS.md").write_text("# dirty worktree should be untouched\n", encoding="utf-8")
            before_status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, check=True).stdout

            now_ts = 1798690000.0  # 2026-12-31
            rep = RRA.audit_single_repo("backend/svc", repo, now_ts=now_ts)
            kinds = {f["kind"] for f in rep["findings"]}
            self.assertIn("broken_path_ref", kinds)
            self.assertIn("stale_temp_status", kinds)
            self.assertIn("rule_size_warn", kinds)
            self.assertIn("parallel_rules_no_priority", kinds)
            self.assertIn("rule_status_conflict", kinds)
            self.assertIn("rule_numeric_conflict", kinds)

            # 验证两类低误报过滤生效：exports 子路径 & 不同对象的数量限制
            summaries = " | ".join(f["summary"] for f in rep["findings"])
            self.assertNotIn("./styles/theme.css", summaries)
            self.assertNotIn("协作者", summaries)
            self.assertIn("internal/missing/file.go", summaries)
            self.assertNotIn("internal/legacy/ignored.go", summaries)
            self.assertIn("#nope-anchor", summaries)

            # 验证工作树零变更
            after_status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, check=True).stdout
            self.assertEqual(before_status, after_status)
            self.assertEqual((repo / "AGENTS.md").read_text(encoding="utf-8"), "# dirty worktree should be untouched\n")

    def test_retrospect_renders_rule_audit_in_html_and_feishu(self) -> None:
        RET = _load_retrospect()
        digest = {
            "window": {"since_label": "2026-12-25 12:00", "until_label": "2026-12-29 12:00", "hours": 96.0},
            "feishu_bridge": {"log_summary": {"created_issues": 0, "bound_issues": 0, "api_or_catchup_errors": 0}},
            "gitlab_inbox": {"log_summary": {"launched_team_up": 0, "poll_failed": 0}, "open_origins_count": 0},
            "delivery": {"active_tasks_count": 0, "hygiene": {"live_member_panes": 0, "worktree_count": 0}},
            "workflow_health": {"protocol": {"kb": 18.0}, "review_budget": {}, "soft_rules": {}, "warnings": []},
            "repo_rule_audit": {
                "enabled": True,
                "repos_configured": 1,
                "repos_scanned": 1,
                "repos_skipped": 0,
                "findings_total": 1,
                "by_kind": {"broken_path_ref": 1},
                "repos": [],
                "findings": [
                    {
                        "repo": "backend/drawing-board",
                        "ref": "origin/main",
                        "path": "AGENTS.md",
                        "line": 83,
                        "kind": "broken_path_ref",
                        "severity": "warn",
                        "summary": "引用路径在 origin/main 不存在：internal/pkg/init.go",
                        "hint": "核查该文件是否已改名/删除并更新规则引用",
                    }
                ],
            },
        }
        analysis = {
            "headline": "平稳",
            "problem_plain": "无",
            "solution_plain": "无",
            "why_plain": "无",
            "items": [],
        }
        html_doc = RET.render_html_report(digest, analysis, 1798690000.0)
        self.assertIn("业务仓规则文档只读体检", html_doc)
        self.assertIn("backend/drawing-board", html_doc)
        self.assertIn("AGENTS.md:83", html_doc)
        self.assertIn("internal/pkg/init.go", html_doc)

        feishu_md = RET.format_feishu_markdown(digest, analysis, "/tmp/retro.html")
        self.assertIn("业务仓规则体检", feishu_md)
        self.assertIn("AGENTS.md:83", feishu_md)

    def test_chinese_filename_not_false_positive_and_scanned_internally(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-rra-cjk-") as tmp:
            repo = _init_repo_with_origin_main(
                Path(tmp) / "cjk-svc",
                {
                    "AGENTS.md": "# 规则\n- 详见 [中文规范](docs/规范.md)\n",
                    "docs/规范.md": "# 中文规范\n- 入口文件位于 `src/缺失入口.ts`\n",
                },
            )
            rep = RRA.audit_single_repo("backend/cjk-svc", repo)
            self.assertEqual(rep["status"], "ok")
            self.assertIn("docs/规范.md", rep["scanned_files"])
            # docs/规范.md 本身不得被误报为断链，但其内部断链 src/缺失入口.ts 必须检出
            broken = [f for f in rep["findings"] if f["kind"] == "broken_path_ref"]
            self.assertEqual(len(broken), 1)
            self.assertEqual(broken[0]["path"], "docs/规范.md")
            self.assertIn("src/缺失入口.ts", broken[0]["summary"])

    def test_single_repo_failure_isolated_and_retrospect_distinguishes_states(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-rra-iso-") as tmp:
            base = Path(tmp)
            code_root = base / "code"
            home = base / "hwf"
            home.mkdir()
            r1 = _init_repo_with_origin_main(
                code_root / "good-svc",
                {"AGENTS.md": "# Good\n- 入口 `internal/nope.go`\n"},
                remote_url="git@git.bootingai.net:backend/good-svc.git",
            )
            r2 = _init_repo_with_origin_main(
                code_root / "bad-svc",
                {"AGENTS.md": "# Bad\n"},
                remote_url="git@git.bootingai.net:backend/bad-svc.git",
            )
            real_run = subprocess.run

            def flaky_runner(cmd, *args, **kwargs):
                if "bad-svc" in " ".join(str(x) for x in cmd) and "ls-tree" in cmd:
                    raise subprocess.TimeoutExpired(cmd, timeout=30)
                return real_run(cmd, *args, **kwargs)

            cfg = {"host": "git.bootingai.net", "code_root": str(code_root)}
            rep = RRA.audit_configured_repos(
                cfg, hwf_home=home, repos_override=[str(r1), str(r2)], code_root=code_root, runner=flaky_runner,
            )
            self.assertTrue(rep["enabled"])
            self.assertEqual(rep["repos_configured"], 2)
            self.assertEqual(rep["repos_scanned"], 1)
            self.assertEqual(rep["repos_failed"], 1)
            self.assertEqual(rep["findings_total"], 1)
            self.assertIn("internal/nope.go", rep["findings"][0]["summary"])
            err_repo = next(r for r in rep["repos"] if "bad-svc" in r["repo"])
            self.assertEqual(err_repo["status"], "error")
            self.assertIn("TimeoutExpired", err_repo["reason"])

            # retrospect HTML 不得把全跳过或含失败仓显示为「健康」
            RET = _load_retrospect()
            base_digest = {
                "window": {"since_label": "2026-12-25 12:00", "until_label": "2026-12-29 12:00", "hours": 96.0},
                "feishu_bridge": {"log_summary": {"created_issues": 0, "bound_issues": 0, "api_or_catchup_errors": 0}},
                "gitlab_inbox": {"log_summary": {"launched_team_up": 0, "poll_failed": 0}, "open_origins_count": 0},
                "delivery": {"active_tasks_count": 0, "hygiene": {"live_member_panes": 0, "worktree_count": 0}},
                "workflow_health": {"protocol": {"kb": 18.0}, "review_budget": {}, "soft_rules": {}, "warnings": []},
            }
            analysis = {"headline": "平稳", "problem_plain": "无", "solution_plain": "无", "why_plain": "无", "items": []}

            all_skipped_digest = {
                **base_digest,
                "repo_rule_audit": {
                    "enabled": True, "repos_configured": 1, "repos_scanned": 0, "repos_skipped": 1, "repos_failed": 0,
                    "findings_total": 0, "by_kind": {},
                    "repos": [{"repo": "backend/missing", "status": "skipped", "reason": "local_clone_not_found"}],
                    "findings": [],
                },
            }
            html_skipped = RET.render_html_report(all_skipped_digest, analysis, 1798690000.0)
            self.assertIn("已跳过", html_skipped)
            self.assertIn("local_clone_not_found", html_skipped)
            self.assertNotIn("未见断链、滞后临时态或冲突线索", html_skipped)

            partial_fail_digest = {**base_digest, "repo_rule_audit": rep}
            html_fail = RET.render_html_report(partial_fail_digest, analysis, 1798690000.0)
            self.assertIn("扫描失败", html_fail)
            self.assertIn("TimeoutExpired", html_fail)
            self.assertIn("internal/nope.go", html_fail)

    def test_git_show_failure_isolated_as_error_and_empty_file_remains_ok(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-rra-showfail-") as tmp:
            base = Path(tmp)
            code_root = base / "code"
            home = base / "hwf"
            home.mkdir()
            r_good = _init_repo_with_origin_main(
                code_root / "good-svc",
                {"AGENTS.md": "# Good\n- 入口 `internal/missing.go`\n"},
                remote_url="git@git.bootingai.net:backend/good-svc.git",
            )
            r_bad = _init_repo_with_origin_main(
                code_root / "read-fail-svc",
                {"AGENTS.md": "# Bad\n- 入口 `internal/should_not_hide.go`\n"},
                remote_url="git@git.bootingai.net:backend/read-fail-svc.git",
            )
            r_empty = _init_repo_with_origin_main(
                code_root / "empty-svc",
                {"AGENTS.md": ""},
                remote_url="git@git.bootingai.net:backend/empty-svc.git",
            )
            real_run = subprocess.run

            def show_fail_runner(cmd, *args, **kwargs):
                if "read-fail-svc" in " ".join(str(x) for x in cmd) and "show" in cmd:
                    return subprocess.CompletedProcess(cmd, 128, "", "fatal: object corrupted")
                return real_run(cmd, *args, **kwargs)

            cfg = {"host": "git.bootingai.net", "code_root": str(code_root)}
            rep = RRA.audit_configured_repos(
                cfg,
                hwf_home=home,
                repos_override=[str(r_good), str(r_bad), str(r_empty)],
                code_root=code_root,
                runner=show_fail_runner,
            )
            self.assertEqual(rep["repos_configured"], 3)
            self.assertEqual(rep["repos_scanned"], 2)
            self.assertEqual(rep["repos_failed"], 1)
            self.assertEqual(rep["findings_total"], 1)
            self.assertIn("internal/missing.go", rep["findings"][0]["summary"])

            by_repo = {r["repo"]: r for r in rep["repos"]}
            self.assertEqual(by_repo[str(r_bad)]["status"], "error")
            self.assertIn("git show", by_repo[str(r_bad)]["reason"])
            self.assertIn("object corrupted", by_repo[str(r_bad)]["reason"])
            self.assertEqual(by_repo[str(r_empty)]["status"], "ok")

    def test_ambiguous_bare_repo_name_is_skipped_and_prompts_full_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-rra-ambig-") as tmp:
            base = Path(tmp)
            code_root = base / "code"
            home = base / "hwf"
            home.mkdir()
            _init_repo_with_origin_main(
                code_root / "backend-demo",
                {"AGENTS.md": "# Backend Demo\n- 入口 `internal/backend_missing.go`\n"},
                remote_url="git@git.bootingai.net:backend/demo.git",
            )
            _init_repo_with_origin_main(
                code_root / "frontend-demo",
                {"AGENTS.md": "# Frontend Demo\n- 入口 `src/frontend_missing.ts`\n"},
                remote_url="git@git.bootingai.net:frontend/demo.git",
            )
            cfg = {"host": "git.bootingai.net", "code_root": str(code_root)}
            rep = RRA.audit_configured_repos(
                cfg, hwf_home=home, repos_override=["demo"], code_root=code_root,
            )
            self.assertEqual(rep["repos_scanned"], 0)
            self.assertEqual(rep["repos_skipped"], 1)
            self.assertEqual(rep["findings_total"], 0)
            reason = rep["repos"][0]["reason"]
            self.assertIn("ambiguous_repo_name", reason)
            self.assertIn("backend/demo", reason)
            self.assertIn("frontend/demo", reason)
            self.assertIn("完整项目路径", reason)

            # 指定完整项目路径必须命中目标仓库
            rep_exact = RRA.audit_configured_repos(
                cfg, hwf_home=home, repos_override=["frontend/demo"], code_root=code_root,
            )
            self.assertEqual(rep_exact["repos_scanned"], 1)
            self.assertEqual(rep_exact["repos_skipped"], 0)
            self.assertIn("src/frontend_missing.ts", rep_exact["findings"][0]["summary"])

            # 同一物理路径同时被配置映射与 code_root/<name> 命中时不应误报歧义
            single_root = base / "single"
            solo = _init_repo_with_origin_main(
                single_root / "solo",
                {"AGENTS.md": "# Solo\n"},
                remote_url="git@git.bootingai.net:backend/solo.git",
            )
            cfg_solo = {
                "host": "git.bootingai.net",
                "code_root": str(single_root),
                "local_projects": {"backend/solo": str(solo)},
            }
            rep_solo = RRA.audit_configured_repos(
                cfg_solo, hwf_home=home, repos_override=["solo"], code_root=single_root,
            )
            self.assertEqual(rep_solo["repos_scanned"], 1)
            self.assertEqual(rep_solo["repos_skipped"], 0)
            self.assertEqual(rep_solo["repos"][0]["repo"], "backend/solo")

    def test_ambiguous_bare_name_unaffected_by_cwd_while_dot_slash_works(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-rra-cwd-") as tmp:
            base = Path(tmp)
            code_root = base / "code"
            home = base / "hwf"
            home.mkdir()
            other_dir = base / "other"
            other_dir.mkdir()
            _init_repo_with_origin_main(
                code_root / "demo",
                {"AGENTS.md": "# Backend Demo\n- 入口 `internal/backend_cwd_missing.go`\n"},
                remote_url="git@git.bootingai.net:backend/demo.git",
            )
            _init_repo_with_origin_main(
                code_root / "frontend-demo",
                {"AGENTS.md": "# Frontend Demo\n- 入口 `src/frontend_cwd_missing.ts`\n"},
                remote_url="git@git.bootingai.net:frontend/demo.git",
            )
            cfg = {"host": "git.bootingai.net", "code_root": str(code_root)}
            orig_cwd = Path.cwd()
            try:
                # 1) 在其他目录运行裸仓名 demo：跳过并提示歧义
                os.chdir(other_dir)
                rep_other = RRA.audit_configured_repos(
                    cfg, hwf_home=home, repos_override=["demo"], code_root=code_root,
                )
                self.assertEqual(rep_other["repos_scanned"], 0)
                self.assertEqual(rep_other["repos_skipped"], 1)
                self.assertIn("ambiguous_repo_name", rep_other["repos"][0]["reason"])

                # 2) 在仓库父目录 code_root 下运行裸仓名 demo：同样跳过，不得被 cwd 劫持
                os.chdir(code_root)
                rep_parent = RRA.audit_configured_repos(
                    cfg, hwf_home=home, repos_override=["demo"], code_root=code_root,
                )
                self.assertEqual(rep_parent["repos_scanned"], 0)
                self.assertEqual(rep_parent["repos_skipped"], 1)
                self.assertIn("ambiguous_repo_name", rep_parent["repos"][0]["reason"])
                self.assertIn("backend/demo", rep_parent["repos"][0]["reason"])
                self.assertIn("frontend/demo", rep_parent["repos"][0]["reason"])

                # 3) 显式指定 ./demo：必须保留直接扫描本地仓库的能力
                rep_explicit = RRA.audit_configured_repos(
                    cfg, hwf_home=home, repos_override=["./demo"], code_root=code_root,
                )
                self.assertEqual(rep_explicit["repos_scanned"], 1)
                self.assertEqual(rep_explicit["repos_skipped"], 0)
                self.assertIn("internal/backend_cwd_missing.go", rep_explicit["findings"][0]["summary"])
            finally:
                os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main()

"""验证跨项目 GitLab 工具模块：链接解析、活跃项目缓存、本机仓库扫描与按需自动 clone。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location(
    "gitlab_projects", Path(__file__).resolve().parents[1] / "scripts/gitlab_projects.py"
)
assert SPEC is not None and SPEC.loader is not None
GP = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = GP
SPEC.loader.exec_module(GP)


class GitLabProjectsTest(unittest.TestCase):
    def test_parse_remote_supports_ssh_and_https(self) -> None:
        self.assertEqual(GP.parse_remote("git@git.example.com:frontend/web-v1.git"), ("git.example.com", "frontend/web-v1"))
        self.assertEqual(
            GP.parse_remote("ssh://git@git.example.com:2222/a/b/c.git"),
            ("git.example.com", "a/b/c"),
        )
        self.assertEqual(
            GP.parse_remote("https://oauth2:tok@git.example.com/backend/api-server/"),
            ("git.example.com", "backend/api-server"),
        )

    def test_canon_and_parse_issue_url_across_subgroups(self) -> None:
        self.assertEqual(
            GP.canon_issue_url("https://git.example.com/team/sub/repo/-/work_items/42/#note_9"),
            "https://git.example.com/team/sub/repo/-/issues/42",
        )
        self.assertEqual(
            GP.parse_issue_url("git.example.com", "https://git.example.com/team/sub/repo/-/work_items/42"),
            ("team/sub/repo", 42),
        )
        with self.assertRaises(ValueError):
            GP.parse_issue_url("git.example.com", "https://other.example.com/team/repo/-/issues/42")
        with self.assertRaises(ValueError):
            GP.parse_issue_url("git.example.com", "https://git.example.com/team/repo/-/issues/42#note_1")

    def test_find_issue_urls_drops_anchor_query_markdown_and_punctuation(self) -> None:
        base = "https://git.example.com/frontend/web-v1/-/issues"
        text = (
            f"确认，按这个做 {base}/485#note_29827\n"
            f"停止巡查 [494]({base}/494)、[538]({base}/538?foo=1)，"
            f"还有 https://git.example.com/a/b/-/work_items/255/。以及重复的 {base}/485"
        )
        self.assertEqual(
            GP.find_issue_urls(text),
            [f"{base}/485", f"{base}/494", f"{base}/538", "https://git.example.com/a/b/-/issues/255"],
        )
        for url in GP.find_issue_urls(text):
            GP.parse_issue_url("git.example.com", url)
        self.assertEqual(GP.find_issue_urls("看 https://git.example.com/a/b/-/merge_requests/3 和普通话"), [])
    def test_format_issue_ref_shortens_default_project_only(self) -> None:
        self.assertEqual(GP.format_issue_ref("frontend/web-v1", 7, "frontend/web-v1"), "#7")
        self.assertEqual(GP.format_issue_ref("backend/api-server", 7, "frontend/web-v1"), "backend/api-server#7")

    def test_project_activity_cache_excludes_archived_and_caches_result(self) -> None:
        calls: list[str] = []
        now = [100.0]

        def fetch(path: str) -> dict:
            calls.append(path)
            if "archived" in path:
                return {"archived": True}
            if "missing" in path:
                raise RuntimeError("404")
            return {"archived": False}

        cache = GP.ProjectActivityCache(ttl_s=60.0, now=lambda: now[0])
        self.assertTrue(cache.is_active("backend/api", fetch))
        self.assertTrue(cache.is_active("backend/api", fetch))
        self.assertEqual(len(calls), 1)
        self.assertFalse(cache.is_active("legacy/archived", fetch))
        self.assertFalse(cache.is_active("secret/missing", fetch))

    def test_repo_resolver_scans_existing_clones_and_auto_clones_with_collision_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-gp-") as tmp:
            root = Path(tmp)
            code_root = root / "code"
            code_root.mkdir()
            local_cfg = root / "gitlab-inbox.local.json"

            existing = code_root / "web-v1"
            (existing / ".git").mkdir(parents=True)
            other_same_slug = code_root / "service"
            (other_same_slug / ".git").mkdir(parents=True)

            remotes = {
                str(existing): "git@git.example.com:frontend/web-v1.git",
                str(other_same_slug): "git@git.example.com:team-a/service.git",
            }
            clones: list[tuple[str, str]] = []

            def fake_run(argv: list[str], **kw):
                if argv[:2] == ["git", "-C"] and argv[3:] == ["remote", "get-url", "origin"]:
                    url = remotes.get(argv[2], "")
                    return subprocess.CompletedProcess(argv, 0 if url else 1, url + "\n" if url else "", "")
                if argv[:2] == ["git", "clone"]:
                    self.assertEqual(kw.get("env", {}).get("GIT_TERMINAL_PROMPT"), "0")
                    clones.append((argv[2], argv[3]))
                    dest = Path(argv[3])
                    (dest / ".git").mkdir(parents=True, exist_ok=True)
                    remotes[str(dest)] = argv[2]
                    return subprocess.CompletedProcess(argv, 0, "", "")
                raise AssertionError(f"unexpected {argv}")

            resolver = GP.RepoResolver(
                "git.example.com",
                code_root=code_root,
                local_config_path=local_cfg,
                run=fake_run,
            )
            # 已有本地克隆直接命中，不跑 git clone
            self.assertEqual(resolver.find_existing("frontend/web-v1"), str(existing))
            self.assertEqual(clones, [])

            # 未克隆仓库：find_existing 返回空，ensure 自动 clone 到 ~/code/<仓库名> 并写入 local.json
            self.assertEqual(resolver.find_existing("backend/api-server"), "")
            cloned = resolver.ensure("backend/api-server")
            self.assertEqual(cloned, str(code_root / "api-server"))
            self.assertEqual(clones[-1], ("git@git.example.com:backend/api-server.git", str(code_root / "api-server")))

            # 同名目录已被 team-a/service 占用时，team-b/service 自动退避到 team-b-service
            collided = resolver.ensure("team-b/service")
            self.assertEqual(collided, str(code_root / "team-b-service"))
            persisted = json.loads(local_cfg.read_text(encoding="utf-8"))["projects"]
            self.assertEqual(persisted["backend/api-server"], str(code_root / "api-server"))
            self.assertEqual(persisted["team-b/service"], str(code_root / "team-b-service"))

    def test_polling_calls_glab_once_and_leaves_500_429_502_to_outer_backoff(self) -> None:
        for failure in ("HTTP 500", "HTTP 429", "Too Many Requests", "HTTP 502", "HTTP 503", "HTTP 504"):
            with self.subTest(failure=failure):
                calls, delays = [], []

                def run(cmd, **kwargs):
                    calls.append(cmd)
                    return subprocess.CompletedProcess(cmd, 1, "", failure)

                result = GP.run_glab_api(["glab", "api", "todos"], run=run,
                                         sleep_fn=delays.append, polling=True)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(len(calls), 1)
                self.assertEqual(delays, [])
                self.assertTrue(GP.PB.is_transient_network_error(result.stderr))
                self.assertTrue(GP.PB.is_server_overload_error(result.stderr))
                tracker = GP.PB.PollFailureTracker()
                waits = []
                for _ in range(3):
                    tracker.record_failure(RuntimeError(result.stderr))
                    waits.append(GP.PB.compute_step_backoff(30, tracker.consecutive_failures))
                self.assertEqual(waits, [30, 60, 180])
                self.assertIsNotNone(tracker.record_success())

        # 进程超时已耗满单次窗口，轮询读取不再叠加重试，直接交给外层退避
        timeout_calls, timeout_delays = [], []

        def run_timeout(cmd, **kwargs):
            timeout_calls.append(cmd)
            raise subprocess.TimeoutExpired(cmd, 30)

        with self.assertRaises(subprocess.TimeoutExpired):
            GP.run_glab_api(["glab", "api", "todos"], run=run_timeout,
                            sleep_fn=timeout_delays.append, polling=True)
        self.assertEqual(len(timeout_calls), 1)
        self.assertEqual(timeout_delays, [])

    def test_polling_retries_once_on_connection_jitter_and_recovers(self) -> None:
        jitter_errors = (
            "net/http: TLS handshake timeout",
            "dial tcp: lookup git.example.com: i/o timeout",
            "unexpected EOF",
            "read tcp: connection reset by peer",
        )
        for failure in jitter_errors:
            with self.subTest(mode="recover", failure=failure):
                calls, delays, logs = [], [], []

                def run_recover(cmd, **kwargs):
                    calls.append(cmd)
                    if len(calls) == 1:
                        return subprocess.CompletedProcess(cmd, 1, "", failure)
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")

                result = GP.run_glab_api(
                    ["glab", "api", "todos"],
                    run=run_recover,
                    sleep_fn=delays.append,
                    log_fn=logs.append,
                    polling=True,
                )
                self.assertEqual(result.returncode, 0)
                self.assertEqual(len(calls), 2)
                self.assertEqual(delays, [2.0])
                self.assertEqual(len(logs), 1)

            with self.subTest(mode="persist", failure=failure):
                calls, delays = [], []

                def run_persist(cmd, **kwargs):
                    calls.append(cmd)
                    return subprocess.CompletedProcess(cmd, 1, "", failure)

                result = GP.run_glab_api(
                    ["glab", "api", "todos"],
                    run=run_persist,
                    sleep_fn=delays.append,
                    polling=True,
                )
                self.assertEqual(result.returncode, 1)
                self.assertEqual(len(calls), 2)
                self.assertEqual(delays, [2.0])
                self.assertFalse(GP.PB.is_server_overload_error(result.stderr))

    def test_run_glab_api_retries_transient_errors_and_guards_post_idempotency(self) -> None:
        sleeps: list[float] = []
        logs: list[str] = []
        calls = 0

        def fake_get_dns(cmd, **kw):
            nonlocal calls
            calls += 1
            if calls < 3:
                return subprocess.CompletedProcess(
                    cmd, 1, "", "Get https://git.example.com/api/v4/todos: dial tcp: lookup git.example.com: i/o timeout"
                )
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        res = GP.run_glab_api(
            ["glab", "api", "todos"],
            method="GET",
            run=fake_get_dns,
            sleep_fn=sleeps.append,
            log_fn=logs.append,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [3.0, 8.0])
        self.assertEqual(len(logs), 2)

        # 非瞬断 404 不重试
        sleeps.clear()
        calls = 0

        def fake_404(cmd, **kw):
            nonlocal calls
            calls += 1
            return subprocess.CompletedProcess(cmd, 1, "", "glab: 404 Not Found")

        res_404 = GP.run_glab_api(
            ["glab", "api", "projects/1/issues/999"],
            method="GET",
            run=fake_404,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(res_404.returncode, 1)
        self.assertEqual(calls, 1)
        self.assertEqual(sleeps, [])

        # POST：建连前 DNS 超时可以重试；已发出后的 502 或进程超时绝不重试，避免重复评论/重复建单
        sleeps.clear()
        calls = 0

        def fake_post_dns(cmd, **kw):
            nonlocal calls
            calls += 1
            if calls == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "dial tcp: lookup git.example.com: i/o timeout")
            return subprocess.CompletedProcess(cmd, 0, '{"id": 1}', "")

        res_post = GP.run_glab_api(
            ["glab", "api", "-X", "POST", "projects/1/issues/1/notes"],
            method="POST",
            run=fake_post_dns,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(res_post.returncode, 0)
        self.assertEqual(calls, 2)
        self.assertEqual(sleeps, [3.0])

        sleeps.clear()
        calls = 0

        def fake_post_502(cmd, **kw):
            nonlocal calls
            calls += 1
            return subprocess.CompletedProcess(cmd, 1, "", "glab: 502 Bad Gateway")

        res_post_502 = GP.run_glab_api(
            ["glab", "api", "-X", "POST", "projects/1/issues/1/notes"],
            method="POST",
            run=fake_post_502,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(res_post_502.returncode, 1)
        self.assertEqual(calls, 1)
        self.assertEqual(sleeps, [])

        sleeps.clear()
        calls = 0

        def fake_post_timeout(cmd, **kw):
            nonlocal calls
            calls += 1
            raise subprocess.TimeoutExpired(cmd, 60)

        with self.assertRaises(subprocess.TimeoutExpired):
            GP.run_glab_api(
                ["glab", "api", "-X", "POST", "projects/1/issues/1/notes"],
                method="POST",
                run=fake_post_timeout,
                sleep_fn=sleeps.append,
            )
        self.assertEqual(calls, 1)
        self.assertEqual(sleeps, [])

    def test_is_gitlab_not_found_error(self) -> None:
        self.assertTrue(GP.is_gitlab_not_found_error("glab api --hostname git.bootingai.net 失败：glab: 404 Not found (HTTP 404)"))
        self.assertTrue(GP.is_gitlab_not_found_error(RuntimeError("404 Not Found")))
        self.assertTrue(GP.is_gitlab_not_found_error('{"message":"404 Issue Not Found"}'))
        self.assertTrue(GP.is_gitlab_not_found_error('{"message":"404 Project Not Found"}'))
        self.assertFalse(GP.is_gitlab_not_found_error("glab: 502 Bad Gateway (HTTP 502)"))
        self.assertFalse(GP.is_gitlab_not_found_error("glab: 403 Forbidden (HTTP 403)"))
        self.assertFalse(GP.is_gitlab_not_found_error("TLS handshake timeout"))
        self.assertFalse(GP.is_gitlab_not_found_error("issue #404 failed to parse"))


if __name__ == "__main__":
    unittest.main()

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
    def test_format_issue_ref_always_includes_project(self) -> None:
        self.assertEqual(GP.format_issue_ref("frontend/web-v1", 7, "frontend/web-v1"), "frontend/web-v1#7")
        self.assertEqual(GP.format_issue_ref("backend/api-server", 7, "frontend/web-v1"), "backend/api-server#7")
        self.assertEqual(GP.format_issue_ref("/frontend/look-monorepo/", 30), "frontend/look-monorepo#30")
        self.assertEqual(GP.format_issue_ref("", 7, "frontend/web-v1"), "#7")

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

        # 进程超时允许只读幂等轮询 GET 按 (2.0, 6.0) 短重试
        timeout_calls, timeout_delays = [], []

        def run_timeout(cmd, **kwargs):
            timeout_calls.append(cmd)
            raise subprocess.TimeoutExpired(cmd, 30)

        with self.assertRaises(subprocess.TimeoutExpired):
            GP.run_glab_api(["glab", "api", "todos"], run=run_timeout,
                            sleep_fn=timeout_delays.append, polling=True)
        self.assertEqual(len(timeout_calls), 3)
        self.assertEqual(timeout_delays, [2.0, 6.0])

        # 轮询 GET 遇到超时后第二轮恢复
        rec_calls, rec_delays = [], []

        def run_timeout_recover(cmd, **kwargs):
            rec_calls.append(cmd)
            if len(rec_calls) == 1:
                raise subprocess.TimeoutExpired(cmd, 30)
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        rec_res = GP.run_glab_api(["glab", "api", "todos"], run=run_timeout_recover,
                                  sleep_fn=rec_delays.append, polling=True)
        self.assertEqual(rec_res.returncode, 0)
        self.assertEqual(len(rec_calls), 2)
        self.assertEqual(rec_delays, [2.0])

        # 非 GET 写操作即使在 polling=True 下遇超时或 DNS 抖动也绝不重试
        for write_method in ("POST", "PATCH"):
            w_calls, w_delays = [], []

            def run_write_timeout(cmd, **kwargs):
                w_calls.append(cmd)
                raise subprocess.TimeoutExpired(cmd, 30)

            with self.assertRaises(subprocess.TimeoutExpired):
                GP.run_glab_api(["glab", "api", "notes"], method=write_method,
                                run=run_write_timeout, sleep_fn=w_delays.append, polling=True)
            self.assertEqual(len(w_calls), 1)
            self.assertEqual(w_delays, [])

            dns_calls, dns_delays = [], []

            def run_write_dns(cmd, **kwargs):
                dns_calls.append(cmd)
                return subprocess.CompletedProcess(
                    cmd, 1, "", "Post https://git.example.com/api/v4/notes: dial tcp: lookup git.example.com: i/o timeout"
                )

            dns_res = GP.run_glab_api(["glab", "api", "notes"], method=write_method,
                                      run=run_write_dns, sleep_fn=dns_delays.append, polling=True)
            self.assertEqual(dns_res.returncode, 1)
            self.assertEqual(len(dns_calls), 1)
            self.assertEqual(dns_delays, [])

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
                self.assertEqual(len(calls), 3)
                self.assertEqual(delays, [2.0, 6.0])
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

    def test_plan_stage_label_update_standard_and_cleanup(self) -> None:
        # 普通无标签单进入交付：补「需求」+「状态:待开始」
        self.assertEqual(
            GP.plan_stage_label_update([], GP.TODO_STAGE_LABEL, ensure_type=True, remove_memo=True, keep_existing_stage=True),
            (["需求", "状态:待开始"], [], ["需求", "状态:待开始"]),
        )
        # 备忘轻单转正：删「备忘」，补「需求」+「状态:待开始」
        self.assertEqual(
            GP.plan_stage_label_update(["备忘"], GP.TODO_STAGE_LABEL, ensure_type=True, remove_memo=True, keep_existing_stage=True),
            (["需求", "状态:待开始"], ["备忘"], ["需求", "状态:待开始"]),
        )
        # 子任务错打非标「状态:进行中」：清掉非标标签并切到标准阶段，不重复补「需求」
        self.assertEqual(
            GP.plan_stage_label_update(
                ["子任务", "状态:进行中"], GP.DEV_STAGE_LABEL, ensure_type=True, keep_existing_stage=True
            ),
            (["状态:开发中"], ["状态:进行中"], ["子任务", "状态:开发中"]),
        )
        # 开工时已有标准推进阶段保留不倒退；若仍停在「状态:等你处理」且 keep_waiting_stage=False 则切「状态:待开始」
        self.assertEqual(
            GP.plan_stage_label_update(
                ["需求", "状态:开发中"], GP.TODO_STAGE_LABEL, ensure_type=True, keep_existing_stage=True, keep_waiting_stage=False
            ),
            ([], [], ["需求", "状态:开发中"]),
        )
        self.assertEqual(
            GP.plan_stage_label_update(
                ["状态:等你处理"], GP.TODO_STAGE_LABEL, ensure_type=True, keep_existing_stage=True, keep_waiting_stage=False
            ),
            (["需求", "状态:待开始"], ["状态:等你处理"], ["需求", "状态:待开始"]),
        )
        # 对话模式发 todo：只贴「状态:等你处理」，不提前加「需求」
        self.assertEqual(
            GP.plan_stage_label_update([], GP.WAITING_LABEL, ensure_type=False, remove_memo=False),
            (["状态:等你处理"], [], ["状态:等你处理"]),
        )
        # 禁止脚本写入非标进度标签
        with self.assertRaises(ValueError):
            GP.plan_stage_label_update([], "状态:进行中")

    def test_infer_delivery_stage_from_text_real_cases(self) -> None:
        # 未来计划尾巴（准备部署 develop 冒烟）不抢占当前解冲突阶段
        self.assertEqual(
            GP.infer_delivery_stage_from_text(
                "第 2 轮独立代码评审已通过（908f9946），正在 integrate/640-develop 解 2 处 cherry-pick 冲突准备部署 develop 冒烟"
            ),
            GP.DEV_STAGE_LABEL,
        )
        self.assertEqual(
            GP.infer_delivery_stage_from_text("交付模式-集成分支解冲突（integrate/643-develop，成员 i643-dev / t15d）"),
            GP.DEV_STAGE_LABEL,
        )
        self.assertEqual(
            GP.infer_delivery_stage_from_text("dev-review 闭环：开发中（i644-dev）"),
            GP.DEV_STAGE_LABEL,
        )
        self.assertEqual(
            GP.infer_delivery_stage_from_text("dev-review 闭环：代码评审中（第 1/2 轮，i640-code-review）"),
            GP.DEV_STAGE_LABEL,
        )
        self.assertEqual(
            GP.infer_delivery_stage_from_text("已合入 develop，正在等待部署流水线，随后派独立 test 真机验收"),
            GP.TEST_STAGE_LABEL,
        )
        self.assertEqual(
            GP.infer_delivery_stage_from_text("develop 已部署，独立 test 真机录屏验收中"),
            GP.TEST_STAGE_LABEL,
        )
        self.assertEqual(
            GP.infer_delivery_stage_from_text("已交卷，等待用户验收并合入 main（状态:待上线）"),
            GP.READY_TO_SHIP_LABEL,
        )
        self.assertEqual(
            GP.infer_delivery_stage_from_text("arch 起草验收卡与技术方案"),
            GP.PLANNING_STAGE_LABEL,
        )
        self.assertEqual(
            GP.infer_delivery_stage_from_text("验收卡已发出，等待用户确认开工"),
            GP.WAITING_LABEL,
        )
        # 父单拆单编排 / 第 N 批进行中 / 等待子单应识别为「状态:开发中」，避免清完待用户事项后标签滞留「状态:等你处理」
        for split_dev in (
            "交付模式-第2批进行中（#732）",
            "交付模式-第 3 批推进中",
            "拆单编排中（等待子单 #732）",
            "等待子单（1/3 已完成，进行中：#732）",
            "等待子单（0/4 已完成，待上线：backend/media#3；等你处理：#38）",
            "交付中：等待子单（1/4 已完成，待上线：#38；进行中：backend/board#3）",
            "子单 #732 执行中",
            "交付中：已创建 release-15 并登记 shared 拆单（#19→#20→#21），等待子1 #19 推进",
            "交付中：@pengjh 已拍板放宽 node 版本至 >=24.14.0 <25 并完成 Runner 绑定，正派 dev-fe 修改并准备重跑 stage",
            "交付中：推进阶段 2 联调",
        ):
            self.assertEqual(GP.infer_delivery_stage_from_text(split_dev), GP.DEV_STAGE_LABEL, split_dev)
        self.assertEqual(GP.infer_delivery_stage_from_text("交付中：起草验收卡"), GP.PLANNING_STAGE_LABEL)
        self.assertEqual(GP.infer_delivery_stage_from_text("第 2 批待上线"), GP.READY_TO_SHIP_LABEL)
        self.assertEqual(GP.infer_delivery_stage_from_text("第 2 批测试中"), GP.TEST_STAGE_LABEL)
        self.assertEqual(GP.infer_delivery_stage_from_text("子单阻塞，等待用户确认"), GP.WAITING_LABEL)
        self.assertEqual(GP.infer_delivery_stage_from_text("起草拆单方案"), GP.PLANNING_STAGE_LABEL)
        self.assertTrue(GP.is_delivery_state_text("<!-- hwf:top -->\n- 当前阶段：拆单编排中\n<!-- /hwf:top -->\n"))
        # 对话态与终态绝不推断为交付进度标签
        for skip in (
            "对话模式-arch 只读分析中",
            "对话模式-第2批只读分析进行中",
            "只读分析已完成，等决定是否开工",
            "已收尾：closed（用户已合并 main MR）",
            "cancelled（对话模式未开工）",
        ):
            self.assertIsNone(GP.infer_delivery_stage_from_text(skip), skip)

    def test_extract_note_mentions_and_addressed_to_others(self) -> None:
        # 明确 @他人（且未 @Agent）的各类写法
        for body, expected_mentions in (
            ("@alice 复现不了", ["alice"]),
            ("@alice @bob 你们确认下", ["alice", "bob"]),
            ("请@alice看下上面的 3 个细节", ["alice"]),
            ("复现不了 @alice", ["alice"]),
            ("cc @san.zhang.", ["san.zhang"]),
            ("@all 大家同步下排期", ["all"]),
            ("> @pjhagent 建议向提出人核实\n\n@alice 复现不了", ["alice"]),
            ("@alice 检查下 @click 事件", ["alice"]),
        ):
            self.assertEqual(GP.extract_note_mentions(body), expected_mentions, body)
            self.assertTrue(GP.is_addressed_to_others(body, "pjhagent"), body)

        # 未 @任何人、同时 @Agent、或仅含引用/代码/URL/路径/邮箱/技术词时均不得误判
        for body in (
            "复现不了",
            "/go",
            "@pjhagent 看下",
            "@PJHAGENT 看看",
            "@alice @pjhagent 你们一起看下",
            "@pjhagent 刚才问了 @alice，按方案 A 做\n\n_（来自飞书秘书）_",
            "> @pengjh 请确认下面 3 点\n\n同意",
            "代码里的 `@click` 和 `@alice` 要保留",
            "```ts\n@Injectable()\n// @alice\nclass A {}\n```\n按这个改吧",
            "把 @vue/core 和 @types/node 升一下，路径是 @/components/Canvas.vue",
            "邮箱 test@example.com，仓库 git@git.example.com:frontend/web-v1.git",
            "参考 https://medium.com/@someone/post 和 [文档](https://example.com/@foo)",
            "排查下 @click、@media 和 @ts-ignore，还有 icon@2x.png 与 vue@3.4.0",
            r"字面量 \@alice 不是提及",
            "<!-- @alice -->\n继续按原方案做",
        ):
            self.assertFalse(GP.is_addressed_to_others(body, "pjhagent"), body)

        # 未知 Agent 用户名时保守放行
        self.assertFalse(GP.is_addressed_to_others("@alice 复现不了", ""))


if __name__ == "__main__":
    unittest.main()

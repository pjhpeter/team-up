# team-up v2 重大重构 — 暂停断点档案

> **暂停时间**：2026-12-12 21:14 (+08:00)  
> **暂停原因**：按用户指令立即暂停，保留 Gemini 4 Neon (XHigh)（剩余 ~12%）与 Claude Opus 5.5（剩余 100%）额度，不影响其他任务。  
> **工作目录**：`/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2`（分支 `refactor/v2`）  
> **线上隔离确认**：`/Users/pengjiahui/.hwf`（`main` 分支，基线 `a7d354b`）全程未触碰。

---

## 1. 当前总体进展与硬成果快照

### 1.1 Git 检查点
- **基线 commit**：`a7d354bdda7ab0f8c18e5d4cf1145dc999d289a1`（`main`）
- **Phase 1 检查点 commit**：`a686f93c363e164dfa5684843bafe731c148434a`（基线文档 + 16 项基准套件 + 93 条属性测试安全网 + 36 条不变量形式化验证套件，全部由 `verifier` 独立验收通过）
- **Phase 2 暂停断点 commit**：见本文件提交后的最新 `HEAD`（`wip(refactor-v2): ...`）

### 1.2 四大目标达成实测快照

| 目标 | 现状快照 | 达成度 |
| --- | --- | --- |
| **1. 快 100 倍** | **4 项核心引擎已实测突破 100x**：`B08` 秘书路由 **494.88x**（3008→6.08ms）、`B05` 会话尾提取 **361.55x**（265.7→0.73ms）、`B02` 归属路由 **193.12x**（837.8→4.34ms）、`B16` 守护进程增量稳态 **105.06x**（1134.3→10.80ms）；15/16 项 SHA-256 `Digest OK`（仅 `B03` 1 项待核） | **核心达标，差 B03 1 处收口** |
| **2. 删掉一半代码库，不弄坏** | `scripts/*.py + hwf_core/`（43 文件）：**16,619 物理行（-51.20%）**、**14,570 去doc SLOC（-50.15%）**、11,669 AST（-46.42%），均行长 57.1、>120 字符 1.08%、43/43 `py_compile` 全过；`scripts/` 全目录（含 `.swift` 287L）**16,906 行（-51.23%）** | **双 50% 硬红线已达标；余 9 个测试方法待收尾** |
| **3. 修过的每个 Bug 变属性测试** | 审计全部 339 次提交（144 个 Bug 提交 100% 追溯），落地 93 条随机+shrinking 属性测试（97 用例）；基线抓出的 8 个残余 `FOUND-BUG` 已有 **7/8 转绿（XPASS）**，仅剩 `FOUND-BUG-07`（`agy-scheduler-guard`）待修尾 | **安全网已验收，7/8 残余 Bug 已修，待 Wave 3 摘 XFAIL 转正** |
| **4. 隐式不变量形式化证明或反例** | 完成 36 条机器检验（**11 条 PROVED** + **25 条实码 REPRODUCED 反例**）；当前 **23/25 条实码反例已清零**（`rc=1` 不再复现），仅剩 `ce_inv_bridge_02.py`（仍复现）与 `ce_inv_lock_02.py`（>6s 超时待核） | **23/25 清零，待收尾后重跑复证并更新报告** |

---

## 2. 分组施工完成状态

| 波次 / 组 | 文件范围 | 状态 | 备注 |
| --- | --- | --- | --- |
| **Phase 1** | `docs/refactor-v2/`、`benchmarks/`、`tests/property/`、`verification/` | **已完成并验收通过** | 已提交 `a686f93c` |
| **Wave 1 `G1-Core`** | `scripts/hwf_core/`（6 文件）+ 7 个共享库（`active_locks`, `poll_backoff`, `role_config`, `herdr_runtime`, `gitlab_projects`, `jev_gates`, `jev_client`） | **已完成并收紧达标** | 合计 **3,850 物理行**（0% 超长行，0 分号拼行）；`_PID_START_CACHE` 隐患已根治 |
| **Wave 2 `G4-DevTest`** | 20 文件（`dev-review-loop`, `member-*`, `test-*`, `upload-*`, `semantic-lint`, `wait-pipeline`, `stop-test-services`, `reset-session`, `start-scheduler`, `name-tab`, `init-project`, `hwf_record_helper.swift`） | **已完成并自验交卷** | 压至 **4,500 物理行（-54.2%）**、`B05` 368x、`B07` 16.9x、183/183 单测全绿、7 项反例全清 |
| **Wave 2 `G2-InboxTask`** | 6 `.py`（`gitlab-inbox`, `task-record`, `wrapup`, `clean-tmp`, `find-scheduler`, `agy-scheduler-guard`）+ `omp-extensions/hwf-scheduler-record-guard.ts` | **主重构落盘，暂停前未交卷** | 已砍至 **4,164 物理行（-59.9%）**；剩余 6 处测试失败 + `B03` digest 差异 + `FOUND-BUG-07` + `ce_inv_lock_02` 超时核查 |
| **Wave 2 `G3-FeishuAI`** | 5 `.py`（`feishu-bridge`, `secretary`, `task_intent`, `proactive`, `retrospect`）+ 2 处测试夹具同步 | **主重构落盘，暂停前未交卷** | 已砍至 **4,392 物理行（-52.6%）**、`B08` 495x；剩余 2 处测试失败（`retrospect` 1 error、`secretary` 1 fail）+ `ce_inv_bridge_02` |
| **Wave 3（未启动）** | `tests/property/` 摘除 8 个 `@pbt.found_bug` 转正；`verification/` 复证更新报告；可选 `tests/_fixtures.py` 瘦身；核对同步 `README.md` 与 `docs/` | **未开始（已按要求暂停）** | 留待额度恢复后执行 |

---

## 3. 精确基准测试实测表（暂停时刻，`--mode quick --compare benchmarks/baseline.json`）

| Benchmark | 基线中位数 | 当前中位数 | 加速比 | Digest |
| --- | ---: | ---: | ---: | --- |
| `B01_index_batch_rw` | 285.32ms | 219.44ms | 1.30x | OK |
| `B02_owner_of_routing` | 837.76ms | **4.34ms** | **193.12x** | OK |
| `B03_state_compact_growth` | 39.67ms | 36.37ms | 1.09x | **MISMATCH!** |
| `B04_role_ledger_multi_query` | 1399.73ms | 112.75ms | **12.41x** | OK |
| `B05_session_tail_extract` | 265.74ms | **0.73ms** | **361.55x** | OK |
| `B06_jev_telemetry_and_config` | 251.56ms | 40.47ms | **6.22x** | OK |
| `B07_semantic_lint_diff_prep` | 48.94ms | **3.02ms** | **16.22x** | OK |
| `B08_secretary_intent_routing` | 3008.37ms | **6.08ms** | **494.88x** | OK |
| `B09_feishu_proactive_dedup` | 169.66ms | 41.56ms | 4.08x | OK |
| `B10_retrospect_log_and_omp` | 52.52ms | 34.15ms | 1.54x | OK |
| `B11_locks_and_inbox_housekeeping` | 52.52ms | 29.47ms | 1.78x | OK |
| `B12_role_config_compile` | 165.60ms | 24.72ms | **6.70x** | OK |
| `B13_markdown_review_parsers` | 32.76ms | 20.25ms | 1.62x | OK |
| `B14_herdr_and_git_n_plus_1` | 1423.87ms | 745.06ms | 1.91x | OK |
| `B15_cli_cold_start` | 1254.58ms | 921.22ms | 1.36x | OK |
| `B16_daemon_steady_state_incremental` | 1134.26ms | **10.80ms** | **105.06x** | OK |
| **16 项中位数总和** | **10,422.87ms** | **2,250.43ms** | **4.63x** | **15/16 OK** |

---

## 4. 暂停时刻剩余精确问题清单（续跑直接按此逐项消灭）

全量隔离测试实测：`RUN=967, FAIL=91(含subTest展开，实为8个测试方法), ERR=1, XFAIL=1, XPASS=7, SKIP=0`。

### A. `G2-InboxTask` 待收尾（6 个测试方法 + 1 个 XFAIL + 1 个 benchmark digest + 1 个反例超时）
1. `scripts/gitlab-inbox.py` — debug 路由回归（同一根因导致 3 个测试共 86 个 subTest 失败）：
   - `test_gitlab_inbox.InboxTests.test_debug_bridge_footer_routes_standalone_mode` (4)
   - `test_gitlab_inbox.InboxTests.test_debug_commands_route_existing_and_new_issues_to_delivery` (78)
   - `test_gitlab_inbox.InboxTests.test_go_debug_keeps_extra_instructions` (4)
2. `scripts/gitlab-inbox.py` — 拆单与自激防护（3 个测试）：
   - `test_gitlab_inbox.SplitOrchestrationAndAutoClearTests.test_split_plan_registry_progress_file_string_acceptance_and_prompt_contract`
   - `property.test_prop_04_gitlab_inbox.TestInboxLifecycleAndClosedGuardsProperties.test_auto_clear_no_self_excitation_and_reap_guards`
   - `property.test_prop_04_gitlab_inbox.TestInboxLifecycleAndClosedGuardsProperties.test_split_plan_child_creation_dedup_json_body_and_failure_escalation`
3. `scripts/task-record.py`（2 项）：
   - `property.test_prop_02_task_record.TestDeliveryGatesAndChecksProperties.test_release_check_parallel_develop_patch_verification`
   - `B03_state_compact_growth` 输出 `digest` 差异（`eea8a9e6813184c2` vs 基线）
4. `scripts/agy-scheduler-guard.py`（1 项）：
   - `FOUND-BUG-07` 仍为 `XFAIL`：`property.test_prop_08_locks_review_guards.TestSchedulerGuardsProperties.test_agy_silent_stall_parses_real_task_record_index_and_state`
5. `verification/counterexamples/ce_inv_lock_02.py`：
   - 运行超过 6s 超时（排查新 `INDEX.lock` 是否在反例脚本锁竞争场景下死等/缺超时，确认修复正确）。

### B. `G3-FeishuAI` 待收尾（2 个测试方法 + 1 个反例）
1. `scripts/retrospect.py`：
   - `ERR: test_role_config.HotReloadAndIntegrationTests.test_retrospect_hot_reloads_tool_and_updates_html_label`
2. `scripts/secretary.py`：
   - `FAIL: test_secretary.SecretaryTest.test_no_nudge_overnight_or_when_only_answering_a_question`
3. `scripts/task_intent.py`：
   - `verification/counterexamples/ce_inv_bridge_02.py` 仍返回 `rc=0`（批量去重 `(project, iid)` 未完全生效）。

### C. 已转绿（XPASS）的 7 个历史残余 Bug（待 Wave 3 摘掉 `@pbt.found_bug` 变为正式硬 PASS）
1. `FOUND-BUG-01`：`test_corrupt_claims_file_never_crashes_discovery` (`find-scheduler.py`)
2. `FOUND-BUG-02`：`test_split_plan_recovers_from_corrupted_progress_json` (`task-record.py`)
3. `FOUND-BUG-03`：`test_corrupt_test_accounts_file_fails_closed_cleanly` (`test-account.py`)
4. `FOUND-BUG-04`：`test_step_merged_in_gitlab_rejects_prefix_colliding_branch_numbers` (`gitlab-inbox.py`)
5. `FOUND-BUG-05`：`test_member_wait_corrupt_state_file_recovers_cleanly` (`member-wait.py`)
6. `FOUND-BUG-06`：`test_corrupt_active_lock_json_never_crashes` (`active_locks.py`)
7. `FOUND-BUG-08`：`test_all_html_generators_forbid_dark_mode_media_query` (`proactive.py` & `task-record.py`)

---

## 5. 下次续跑一键指南

在工作目录 `/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2`（分支 `refactor/v2`）按顺序收尾即可：

1. **收口 G2（6 项）与 G3（3 项）剩余问题**（见第 4 节 A/B 清单；两者文件完全互斥，可双人并行，预计 10–15 分钟全部翻绿）。
2. **Wave 2 全量验收**：
   - 空白 `HOME` 跑 `python3 -m unittest discover -s tests -p 'test_*.py'` → 967/967 零失败零错误（8/8 `FOUND-BUG` 全部 XPASS）
   - 空白 `HOME` 跑 `python3 benchmarks/bench_suite.py --mode full --compare benchmarks/baseline.json` → 16/16 `Digest OK`
   - 确认 25/25 `verification/counterexamples/ce_inv_*.py` 全部清零、物理行与去doc SLOC 双双稳守 `-50%+`、无压行作弊。
3. **Wave 3 收官**：
   - 摘除 `tests/property/` 中全部 8 个 `@pbt.found_bug` 装饰器转正为硬 PASS，并更新 `docs/refactor-v2/bug-property-matrix.md`；
   - 更新 `verification/` 与 `docs/refactor-v2/invariants-report.md`（将已修反例升格/补充回归守卫并重跑 `verification/run_all.py`）；
   - 按需精简既有测试夹具（可选）并同步核对 `README.md` 与 `docs/`（按仓内 `AGENTS.md` 要求说明更新情况）；
   - 整理提交记录并向用户交付完整终态报告。

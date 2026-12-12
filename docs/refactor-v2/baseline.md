# `refactor/v2` 不可篡改质量与规模基线快照

> 本文件由独立验收官（`verifier`）直接基于 Git 基线提交与独立执行全量测试套件采得，作为 `refactor/v2` 全程验收、防作弊核查与前后对比的唯一基准，后续阶段不得事后篡改本快照数值。

## 1. 基线元数据与采集环境

| 项目 | 值 |
| --- | --- |
| 工作树路径 | `/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2` |
| 分支名 | `refactor/v2` |
| 基线 Commit SHA | `a7d354bdda7ab0f8c18e5d4cf1145dc999d289a1` |
| 基线 Commit 时间与说明 | `2026-12-12 14:22:10 +0800` — `fix(workflow): 封堵分批拆单静默重置、同标题重复建单与关单复活` |
| 历史提交总数 | `339`（`git rev-list --count HEAD`） |
| 运行环境 | macOS（Darwin）、`/usr/bin/python3`（Python `3.9.6`）、`pyyaml` + `Pillow`（用户 site-packages）、Node `v24.14.1` |
| 官方 CI 测试命令 | `python3 -m unittest discover -s tests -p 'test_*.py'`（见 `.gitlab-ci.yml`） |

### 统计口径说明（后续 Phase 2 复用同一口径防作弊）

- **样本范围**：严格以 `git ls-tree -r --name-only a7d354bdda7ab0f8c18e5d4cf1145dc999d289a1` 列出的 **108 个受控文件**为准（经 `wc -l` 交叉核对，全部文件均以 `\n` 结尾，`splitlines()` 与 `wc -l` 逐行完全一致）。
- **物理行数（Physical）**：文件总行数（等同 `wc -l`）。
- **SLOC（去空行与注释）**：
  - `.py`：使用 Python 标准库 `tokenize` 解析，剔除纯空行与纯 `#` 注释行（保留 docstring，记为 `SLOC(含doc)`）。
  - `.py` 严口径（去独立 docstring）：在 `SLOC(含doc)` 基础上，再用 `ast.parse` 剔除独立字符串字面量表达式行（模块/类/函数 docstring），记为 `SLOC(去doc)`，防止通过删注释/删 docstring 虚报瘦身比例。
  - `.swift` / `.ts`：剔除纯空行与 `//`、`/* ... */` 纯注释行。
  - `.sh` / `.yml` / `.yaml` / `.gitignore`：剔除纯空行与 `#` 开头纯注释行。
  - `.json` / `.md`：剔除纯空行。

---

## 2. 全仓与分目录代码规模基线

### 2.1 全仓汇总与按目录分布

| 目录 | 文件数 | 字节数 | 物理总行数 | 空行 | 纯注释行 | SLOC（去空行与注释） | SLOC（再去除 Python 独立 docstring） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `scripts/`（全目录，含 1 个 Swift） | 38 | 1,648,325 | 34,663 | 3,298 | 484 | 30,881 | 29,777 |
| └ 其中 `scripts/*.py` | 37 | 1,622,879 | 34,054 | 3,248 | 476 | 30,330 | 29,226 |
| └ 其中 `scripts/hwf_record_helper.swift` | 1 | 25,446 | 609 | 50 | 8 | 551 | 551 |
| `tests/`（全部为 `test_*.py`） | 39 | 1,246,796 | 23,206 | 2,418 | 672 | 20,116 | 20,021 |
| `(root)`（根目录配置/协议/安装脚本等） | 13 | 73,632 | 897 | 95 | 90 | 712 | 712 |
| `docs/` | 4 | 61,075 | 664 | 166 | 0 | 498 | 498 |
| `omp-extensions/`（`.ts`） | 2 | 22,507 | 521 | 45 | 29 | 447 | 447 |
| `skills/` | 4 | 21,984 | 288 | 84 | 0 | 204 | 204 |
| `protocol/` | 2 | 12,188 | 149 | 40 | 0 | 109 | 109 |
| `templates/` | 4 | 6,790 | 117 | 29 | 3 | 85 | 85 |
| `herdr/` | 2 | 1,262 | 44 | 0 | 3 | 41 | 41 |
| **全仓合计** | **108** | **3,064,559** | **60,549** | **6,175** | **1,281** | **53,093** | **51,894** |

> 注：经实测核正，`scripts/` 下共 **38** 个文件，包含 **37 个 `.py` 文件（34,054 物理行）** 与 **1 个 macOS 录屏辅助文件 `scripts/hwf_record_helper.swift`（609 物理行）**，合计 **34,663 物理行**。后续讨论「scripts 规模」须明确区分 `scripts/*.py` 与 `scripts/` 全目录。

### 2.2 按文件扩展名分布

| 扩展名 | 文件数 | 物理总行数 | SLOC（去空行与注释） | SLOC（去独立 docstring） |
| --- | ---: | ---: | ---: | ---: |
| `.py` | 76 | 57,260 | 50,446 | 49,247 |
| `.md` | 18 | 1,490 | 1,102 | 1,102 |
| `.swift` | 1 | 609 | 551 | 551 |
| `.ts` | 2 | 521 | 447 | 447 |
| `.json` | 3 | 340 | 340 | 340 |
| `.yaml` | 3 | 182 | 116 | 116 |
| `.sh` | 1 | 100 | 63 | 63 |
| `.yml` | 3 | 35 | 20 | 20 |
| `.gitignore` | 1 | 12 | 8 | 8 |
| **合计** | **108** | **60,549** | **53,093** | **51,894** |

### 2.3 防压缩作弊结构基线（`scripts/*.py` 37 个文件）

用于 Phase 2 核查瘦身是否为真实架构精简，而非「单行压缩/拼分号/删换行」式作弊：

| 结构指标 | 基线值 |
| --- | ---: |
| Python 文件数 | `37` |
| AST 语句总数（`ast.stmt`） | `21,778` |
| 函数定义数（`def` / `async def`） | `1,203` |
| 类定义数（`class`） | `57` |
| 非空行平均长度 | `45.7` 字符 |
| 超过 120 字符行数（占比） | `288`（`0.93%`） |

### 2.4 Phase 2 瘦身 ≥50% 硬验收红线（按本基线折算）

| 目标口径 | 基线 | ≥50% 削减红线（上限） |
| --- | ---: | ---: |
| `scripts/*.py` 物理行数 | `34,054` | `≤ 17,027` |
| `scripts/*.py` SLOC（去空行与注释） | `30,330` | `≤ 15,165` |
| `scripts/*.py` SLOC（去独立 docstring） | `29,226` | `≤ 14,613` |
| `scripts/` 全目录物理行数（含 `.swift`） | `34,663` | `≤ 17,331` |
| `scripts/` 全目录 SLOC（去空行与注释） | `30,881` | `≤ 15,440` |
| `scripts/` 全目录 SLOC（去独立 docstring） | `29,777` | `≤ 14,888` |

---

## 3. `scripts/` 全量 38 个脚本行数分布（按物理行数降序）

| 排名 | 脚本路径 | 物理行数 | 空行 | 纯注释 | SLOC（含doc） | SLOC（去doc） | 占 `scripts/` 物理行 |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | `scripts/gitlab-inbox.py` | 4,288 | 253 | 73 | 3,962 | 3,812 | 12.37% |
| 2 | `scripts/task-record.py` | 3,320 | 344 | 46 | 2,930 | 2,835 | 9.58% |
| 3 | `scripts/feishu-bridge.py` | 2,553 | 142 | 72 | 2,339 | 2,266 | 7.37% |
| 4 | `scripts/retrospect.py` | 2,314 | 203 | 15 | 2,096 | 2,079 | 6.68% |
| 5 | `scripts/secretary.py` | 2,304 | 132 | 34 | 2,138 | 2,054 | 6.65% |
| 6 | `scripts/dev-review-loop.py` | 2,043 | 185 | 24 | 1,834 | 1,768 | 5.89% |
| 7 | `scripts/proactive.py` | 1,811 | 149 | 20 | 1,642 | 1,607 | 5.22% |
| 8 | `scripts/role_config.py` | 1,229 | 136 | 22 | 1,071 | 1,029 | 3.55% |
| 9 | `scripts/herdr_runtime.py` | 1,177 | 122 | 16 | 1,039 | 1,016 | 3.40% |
| 10 | `scripts/wrapup.py` | 1,164 | 148 | 20 | 996 | 951 | 3.36% |
| 11 | `scripts/member-settle.py` | 804 | 100 | 7 | 697 | 658 | 2.32% |
| 12 | `scripts/member-start.py` | 762 | 103 | 4 | 655 | 627 | 2.20% |
| 13 | `scripts/jev_gates.py` | 746 | 80 | 10 | 656 | 646 | 2.15% |
| 14 | `scripts/gitlab_projects.py` | 695 | 83 | 9 | 603 | 576 | 2.00% |
| 15 | `scripts/semantic-lint.py` | 695 | 77 | 5 | 613 | 605 | 2.00% |
| 16 | `scripts/jev_client.py` | 665 | 88 | 8 | 569 | 560 | 1.92% |
| 17 | `scripts/agy-scheduler-guard.py` | 624 | 89 | 8 | 527 | 513 | 1.80% |
| 18 | `scripts/test-record.py` | 611 | 70 | 4 | 537 | 522 | 1.76% |
| 19 | `scripts/hwf_record_helper.swift` | 609 | 50 | 8 | 551 | 551 | 1.76% |
| 20 | `scripts/clean-tmp.py` | 582 | 62 | 11 | 509 | 486 | 1.68% |
| 21 | `scripts/active_locks.py` | 560 | 52 | 6 | 502 | 475 | 1.62% |
| 22 | `scripts/test-account.py` | 538 | 56 | 3 | 479 | 454 | 1.55% |
| 23 | `scripts/test-browser.py` | 526 | 61 | 1 | 464 | 453 | 1.52% |
| 24 | `scripts/upload-media.py` | 419 | 49 | 5 | 365 | 349 | 1.21% |
| 25 | `scripts/find-scheduler.py` | 408 | 70 | 13 | 325 | 263 | 1.18% |
| 26 | `scripts/wait-pipeline.py` | 399 | 30 | 3 | 366 | 355 | 1.15% |
| 27 | `scripts/member-wait.py` | 338 | 45 | 5 | 288 | 265 | 0.98% |
| 28 | `scripts/init-project.py` | 327 | 40 | 6 | 281 | 267 | 0.94% |
| 29 | `scripts/upload-html.py` | 327 | 40 | 1 | 286 | 271 | 0.94% |
| 30 | `scripts/stop-test-services.py` | 291 | 39 | 3 | 249 | 229 | 0.84% |
| 31 | `scripts/task_intent.py` | 282 | 17 | 9 | 256 | 253 | 0.81% |
| 32 | `scripts/start-scheduler.py` | 251 | 32 | 2 | 217 | 205 | 0.72% |
| 33 | `scripts/test-evidence.py` | 238 | 34 | 5 | 199 | 191 | 0.69% |
| 34 | `scripts/member-release.py` | 227 | 25 | 1 | 201 | 190 | 0.65% |
| 35 | `scripts/upload-snippet.py` | 180 | 25 | 2 | 153 | 140 | 0.52% |
| 36 | `scripts/reset-session.py` | 151 | 25 | 1 | 125 | 116 | 0.44% |
| 37 | `scripts/poll_backoff.py` | 123 | 24 | 1 | 98 | 85 | 0.35% |
| 38 | `scripts/name-tab.py` | 82 | 18 | 1 | 63 | 55 | 0.24% |
| **合计** | **38 个文件（37 `.py` + 1 `.swift`）** | **34,663** | **3,298** | **484** | **30,881** | **29,777** | **100.00%** |

> 集中度特征：前 **10** 个超大脚本合计 **22,203** 物理行，占 `scripts/` 总物理行的 **64.05%**；前 **7** 个脚本合计 **18,633** 物理行，占 **53.75%**。

---

## 4. 全量测试套件基线（39 个 `tests/test_*.py`）

### 4.1 总体运行结果

| 维度 | 指标 |
| --- | --- |
| 基线测试文件数 | `39`（全部 `tests/test_*.py`） |
| 总测试数（`testsRun`） | **`868`** |
| 通过（Passed） | **`868`** |
| 失败（Failed） | **`0`** |
| 错误（Errors） | **`0`** |
| 跳过（Skipped） | **`0`** |
| XFail / XPass | **`0` / `0`** |
| 单进程全量执行耗时（温缓存，含模块加载） | **`25.179s`**（加载 `0.167s` + 运行 `25.012s`；子进程墙钟 `25.237s`） |
| 隔离临时 `HOME` 全量执行耗时（温缓存） | **`24.015s`**（`unittest` 内计，子进程墙钟 `25.427s`，868/868 全过） |
| 官方 CI 命令（`unittest discover -s tests -p 'test_*.py'`） | **`34.445s`**（墙钟 `34.712s`，868/868 OK；采样期间存在同机并发负载波动） |
| 首次冷启动估算（含首次 `swiftc` 编译 `hwf_record_helper.swift`） | 约 `29s`（额外含约 `4s` 一次性 Swift 辅助工具编译） |

### 4.2 测试文件耗时 Top 15（按单进程内实测运行耗时降序）

同时给出每个测试文件「单进程内耗时（排除重复 Python 冷启动）」与「独立子进程执行墙钟耗时（含 Python/模块冷启动）」，便于性能对比：

| 排名 | 测试文件 | 用例数 | 进程内运行耗时 | 模块加载耗时 | 独立子进程墙钟 | 占全量运行耗时 |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | `tests/test_task_record.py` | 54 | 7.286s | 0.010s | 8.507s | 29.14% |
| 2 | `tests/test_retrospect.py` | 9 | 4.343s | 0.005s | 5.045s | 17.37% |
| 3 | `tests/test_dev_review_loop.py` | 23 | 4.242s | 0.004s | 4.940s | 16.97% |
| 4 | `tests/test_secretary.py` | 90 | 2.168s | 0.005s | 2.309s | 8.67% |
| 5 | `tests/test_test_evidence.py` | 7 | 1.658s | 0.001s | 1.836s | 6.63% |
| 6 | `tests/test_upload_html.py` | 3 | 1.520s | 0.002s | 1.591s | 6.08% |
| 7 | `tests/test_gitlab_inbox.py` | 152 | 1.223s | 0.003s | 1.399s | 4.89% |
| 8 | `tests/test_test_record.py` | 5 | 0.423s | 0.002s | 0.478s | 1.69% |
| 9 | `tests/test_role_config.py` | 20 | 0.414s | 0.007s | 0.624s | 1.66% |
| 10 | `tests/test_jev_client.py` | 7 | 0.319s | 0.002s | 0.419s | 1.28% |
| 11 | `tests/test_watch_guard.py` | 5 | 0.196s | 0.000s | 0.240s | 0.78% |
| 12 | `tests/test_semantic_lint.py` | 9 | 0.184s | 0.002s | 0.297s | 0.74% |
| 13 | `tests/test_feishu_recovery.py` | 9 | 0.155s | 0.000s | 0.264s\* | 0.62% |
| 14 | `tests/test_wrapup.py` | 35 | 0.131s | 0.004s | 0.222s | 0.52% |
| 15 | `tests/test_member_wait.py` | 14 | 0.077s | 0.001s | 0.210s | 0.31% |

> \* `tests/test_feishu_recovery.py` 与 `tests/test_batch_intent.py` 直接 `from test_feishu_bridge import ...` / `from test_task_intent import ...`，未将 `tests/` 写入 `sys.path`。通过 `unittest discover -s tests` 或设置 `PYTHONPATH=tests` 运行均通过（独立墙钟分别为 `0.264s` 与 `0.094s`）；不带 `PYTHONPATH=tests` 直接运行 `python3 -m unittest tests/test_feishu_recovery.py` 会触发 `ModuleNotFoundError`（此为基线既有现象，已记录备查）。

> 耗时集中度：前 **7** 个测试文件合计耗时 **`22.440s`**，占全量 39 个文件总运行耗时（`25.002s`）的 **`89.75%`**。

### 4.3 最慢单个测试用例 Top 10（供性能剖析参考）

| 排名 | 耗时 | 用例全名 |
| ---: | ---: | --- |
| 1 | 2.007s | `test_secretary.SecretaryTest.test_batch_project_transient_error_reaches_outer_backoff` |
| 2 | 1.557s | `test_retrospect.RetrospectTests.test_feishu_failure_retries_notify_without_rerunning_droid` |
| 3 | 1.442s | `test_retrospect.RetrospectTests.test_execute_review_auto_evolves_jev_gates_locks_redlines_and_renders_report` |
| 4 | 1.332s | `test_retrospect.RetrospectTests.test_first_boot_sets_watermark_then_runs_on_tuesday_and_catches_up_after_sleep` |
| 5 | 1.264s | `test_task_record.ReleaseCheckTests.test_parallel_develop_cherry_pick_passes_via_patch_verification` |
| 6 | 1.035s | `test_task_record.ReleaseCheckTests.test_unmerged_or_altered_cherry_pick_on_develop_remains_held` |
| 7 | 1.005s | `test_upload_html.UploadHtmlTest.test_readback_detects_missing_basic_auth_and_tampering` |
| 8 | 0.981s | `test_task_record.ContentGuardTests.test_release_check_and_delivery_done_enforce_approved_head_and_dedup` |
| 9 | 0.851s | `test_task_record.ReleaseCheckTests.test_clean_single_branch_matches_release_tree_and_develop` |
| 10 | 0.756s | `test_task_record.ReleaseCheckTests.test_shared_file_diff_with_develop_returns_held_for_review` |

### 4.4 其余 24 个测试文件明细（补充归档，确保 39 文件 / 868 用例 100% 闭环）

| 测试文件 | 用例数 | 进程内运行耗时 | 独立子进程墙钟 |
| --- | ---: | ---: | ---: |
| `tests/test_proactive.py` | 30 | 0.074s | 0.198s |
| `tests/test_member_start.py` | 24 | 0.071s | 0.172s |
| `tests/test_scheduler_discovery.py` | 48 | 0.059s | 0.148s |
| `tests/test_feishu_bridge.py` | 66 | 0.055s | 0.170s |
| `tests/test_natural_task_entry.py` | 50 | 0.055s | 0.164s |
| `tests/test_member_settle.py` | 27 | 0.054s | 0.135s |
| `tests/test_clean_tmp.py` | 12 | 0.050s | 0.165s |
| `tests/test_test_account.py` | 12 | 0.040s | 0.119s |
| `tests/test_task_intent.py` | 31 | 0.032s | 0.158s |
| `tests/test_agy_scheduler_guard.py` | 12 | 0.024s | 0.120s |
| `tests/test_test_browser.py` | 7 | 0.023s | 0.107s |
| `tests/test_batch_relay.py` | 14 | 0.022s | 0.125s |
| `tests/test_jev_gates.py` | 10 | 0.020s | 0.133s |
| `tests/test_upload_media.py` | 7 | 0.013s | 0.092s |
| `tests/test_init_project.py` | 7 | 0.013s | 0.069s |
| `tests/test_upload_snippet.py` | 6 | 0.011s | 0.060s |
| `tests/test_member_release.py` | 7 | 0.010s | 0.111s |
| `tests/test_herdr_runtime.py` | 15 | 0.009s | 0.071s |
| `tests/test_batch_intent.py` | 11 | 0.009s | 0.094s\* |
| `tests/test_active_locks.py` | 5 | 0.007s | 0.113s |
| `tests/test_wait_pipeline.py` | 6 | 0.004s | 0.076s |
| `tests/test_stop_test_services.py` | 5 | 0.003s | 0.072s |
| `tests/test_gitlab_projects.py` | 12 | 0.003s | 0.050s |
| `tests/test_name_tab.py` | 2 | 0.000s | 0.049s |

---

## 5. 工作树与 `~/.hwf/state` 污染核查结果

| 核查项 | 运行前 | 运行后 | 结论 |
| --- | --- | --- | --- |
| `git diff --stat`（受控文件改动） | 空 | 空 | **干净**：测试未修改任何受控文件 |
| `git status --porcelain`（未忽略文件） | 空（`[]`） | 仅出现并发成员 `bugprop` 创建的 `?? tests/property/` | **干净**：基线测试自身未产生任何未忽略文件 |
| `git status --ignored`（被 `.gitignore` 忽略目录） | 无 `state/`（初始干净 worktree） | 产生 `!! state/bin/hwf-record-helper-4871afb3ab3c` 与 `compile.lock` | **已知本地缓存副作用**：由 `tests/test_test_record.py::test_encode_frames_and_verify_real_mp4` 调用 `scripts/test-record.py` 的 `ensure_helper_binary()` 编译写入 `<worktree>/state/bin/`（位于 `.gitignore` 的 `state/` 内，不污染 `git status`，也不碰 `~/.hwf/state`） |
| 真实 `~/.hwf/state` 隔离验证 | 宿主机在线守护进程持续写入 `feishu-bridge.json` / `gitlab-inbox.json` / `proactive.json` | 改用完全空白临时 `HOME` + `PYTHONDONTWRITEBYTECODE=1` 重跑全部 868 用例：**868/868 全过**，临时 `$HOME` 下新增文件数为 **`0`**（`[]`） | **已严格证伪污染风险**：基线测试套件 100% 不读写 `~/.hwf/state` |

---

## 6. 关键基线发现（供后续评审与 Phase 2 对照）

1. **脚本统计精确口径**：`scripts/` 下是 **37 个 `.py`（34,054 物理行 / 30,330 SLOC含doc / 29,226 SLOC去doc） + 1 个 `.swift`（609 物理行 / 551 SLOC） = 38 个文件（34,663 物理行）**。
2. **测试套件全绿且完全隔离 `~/.hwf/state`**：868/868 全部通过、0 失败 0 跳过，在空白临时 `HOME` 下依然 868/868 通过且零写入。
3. **测试耗时高度集中**：仅 7 个测试文件就占了 89.75% 的总运行耗时，前 10 个单测即占 12.23s（近半壁江山），集中在真实 `git` 临时仓库子进程（`test_task_record`、`test_test_evidence`）、真实 `sleep`/退避等待（`test_secretary`、`test_upload_html`）与循环/复盘子进程调度（`test_retrospect`、`test_dev_review_loop`）。
4. **两处基线测试小瑕疵已备案**：`test_feishu_recovery.py` 与 `test_batch_intent.py` 依赖 `PYTHONPATH=tests` 才可单独执行；`test_test_record.py` 会在当前工作树的 `state/bin/` 留下 Swift 编译产物缓存（虽已 `.gitignore`，但 Phase 2 如有条件可改为支持环境变量重定向临时缓存）。

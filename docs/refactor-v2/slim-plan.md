# `refactor/v2` 代码体检报告、契约清单与 ≥50% 瘦身重构蓝图

> **作者**：`slimmer`（精简架构师）  
> **基线快照**：`a7d354bdda7ab0f8c18e5d4cf1145dc999d289a1`（分支 `refactor/v2`，与 `docs/refactor-v2/baseline.md` 统计口径 100% 对齐）  
> **运行约束**：macOS 系统 Python `3.9.6`、零新增第三方依赖（沿用标准库 + 既有 `pyyaml` / 可选 `Pillow`）、绝不破坏外部契约与 868 条既有单测，严禁单行压缩/删注释/删校验凑行数。

---

## 1. 执行摘要与硬验收红线对照

本次审计盘点了 `refactor/v2` 全仓 **108 个受控文件（60,549 物理行 / 53,093 SLOC含doc / 51,894 SLOC去doc）**，重点对 `scripts/` 全量 **38 个文件**（37 个 `.py` 共 34,054 行 + 1 个 `.swift` 共 609 行，合计 **34,663 物理行**，21,778 条 Python AST 语句）与 `tests/` **39 个测试文件（23,206 物理行 / 868 个测试用例）** 完成了 AST 级与源码级深潜体检。

### 1.1 核心结论

1. **膨胀集中度极高**：`scripts/` 前 **10 个超大脚本**（`gitlab-inbox.py` 到 `wrapup.py`）合计 **22,203 物理行**，占 `scripts/` 总量的 **64.05%**；四大上帝类（`Inbox` 3,764L、`Bridge` 2,048L、`Secretary` 2,138L、`Scout` 936L）与 `task-record.py`（3,320L）存在海量跨文件重复基础设施、同构轮询/剪枝/校验拷贝与命令式 `if/elif` 梯子。
2. **「零套娃、零 `patch.object` 断裂」底座方案**：新建极薄的 `scripts/hwf_core/`（**5 个正交模块，~1,220 物理行 / ~995 去doc SLOC，已含与 `perf-plan.md` 对齐的增量索引与指纹缓存引擎，以及 `invariants-report.md` 底座状态收口**），只承接全仓缺失的横切能力；既有 **7 个共享库模块**（`herdr_runtime.py`、`role_config.py`、`gitlab_projects.py`、`active_locks.py`、`jev_gates.py`、`jev_client.py`、`poll_backoff.py`）**原地深度瘦身并升级为统一服务层**，既避免双层门面代码税，又 100% 保护既有 868 条测试中的 `patch.object` 接缝。
3. **体检顺带捕获 1 个真实生产 Bug + 2 处全局铁律违规（并已与 `formal` 全部 25 条反例合并收口）**：
   - **生产 Bug（含测试兼容对策，对应 `INV-GUARD-01`）**：因 `STATE.md` 顶栏与 `INDEX.md` 解析器在全仓多头复制，`scripts/agy-scheduler-guard.py` 存在三重格式脱节（顶栏误写 `<!-- hwf-state-top -->`、`parse_index_last_rows` 用 `len(cells) < 5` 丢弃全部 4 列真实行、`cells[3]` 带 `` / `pane` `` 永不等于裸调度者名），导致 `agy` 静默躺平守卫成为 100% 死代码。经核查 `tests/test_agy_scheduler_guard.py:146-173` 的夹具同时硬编码了 5 列旧表与 `<!-- hwf-state-top -->`；因此 Phase 2 收口至 `hwf_core.state_docs` 时同时兼容 4/5 列 `INDEX.md` 与 `<!-- hwf:top ... -->` / `<!-- hwf-state-top -->`（确保 Wave 2 不动 `tests/` 依然全绿），并在 Wave 3 增补真实格式回归用例。
   - **浅色文档规范违规**：`scripts/proactive.py:1677` 与 `scripts/task-record.py:3070` 仍内嵌 `@media (prefers-color-scheme: dark)` 暗色背景切换；统一迁入 `hwf_core.html_page` 后默认强制浅色背景配深色文字。
4. **全部 6 条 ≥50% 硬验收红线均带 `+452 ~ +983` 行安全裕量通过**（已全额计入新增 `scripts/hwf_core/`、`perf` 六大支柱 `+185L` 与 `formal` 全部 25 条反例根治 `+274L`）：

| 验收口径（与 `baseline.md` 第 2.4 节完全一致） | 基线值 | ≥50% 硬红线上限 | 三方联合目标值（`slim × perf × formal`） | 净变化 | 预计降幅 | 相对红线裕量 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `scripts/*.py`（含 `hwf_core/`）物理行数 | `34,054` | `≤ 17,027` | **`16,429`** | `-17,625` | **`-51.76%`** | `+598` 行 |
| `scripts/*.py`（含 `hwf_core/`）SLOC（含doc） | `30,330` | `≤ 15,165` | **`14,369`** | `-15,961` | **`-52.62%`** | `+796` 行 |
| `scripts/*.py`（含 `hwf_core/`）SLOC（去doc） | `29,226` | `≤ 14,613` | **`13,630`** | `-15,596` | **`-53.36%`** | `+983` 行 |
| `scripts/` 全目录（含 `.swift` 与 `hwf_core/`）物理行数 | `34,663` | `≤ 17,331` | **`16,879`** | `-17,784` | **`-51.31%`** | `+452` 行 |
| `scripts/` 全目录 SLOC（含doc） | `30,881` | `≤ 15,440` | **`14,774`** | `-16,107` | **`-52.16%`** | `+666` 行 |
| `scripts/` 全目录 SLOC（去doc） | `29,777` | `≤ 14,888` | **`14,035`** | `-15,742` | **`-52.87%`** | `+853` 行 |

### 1.2 防作弊结构护栏（供 `verifier` 独立验真）

| 防作弊指标 | 基线值 | Phase 2 强制约束 | 说明 |
| --- | ---: | --- | --- |
| Python AST 语句总数（`ast.stmt`） | `21,778` | **`≤ 10,500`（削减 ≥51.8%）** | 确保是逻辑语句的真实减少，而非合并换行的表面瘦身 |
| 非空行平均长度 | `45.7` 字符 | **`≤ 58.0` 字符** | 严禁把多条逻辑压成单行长表达式 |
| 超过 120 字符行占比 | `0.93%` | **`≤ 2.0%`** | 保持正常 PEP-8 可读换行 |
| 分号拼接语句（`;` 多语句） | 极少 | **新增为 `0`** | 严禁使用分号拼行 |
| 代码搬家至非 `scripts/` 目录 | `0` | **严禁搬家** | 不得将 HTML/Prompt/逻辑迁往 `templates/` 或其他目录逃避 `scripts/` 计数；`hwf_core/` 全部计入 `scripts/` |

---

## 2. 全仓 108 个受控文件盘点与代码构成剖面

### 2.1 分目录精确基线（与 `baseline.md` 逐行对齐）

| 目录 | 文件数 | 物理总行数 | 空行 | 纯注释 | SLOC（含doc） | SLOC（去doc） | 重构定位 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `scripts/`（37 `.py` + 1 `.swift`） | 38 | 34,663 | 3,298 | 484 | 30,881 | 29,777 | **核心主战场（物理 -51.3%，Python -51.8%）** |
| `tests/`（39 `test_*.py`） | 39 | 23,206 | 2,418 | 672 | 20,116 | 20,021 | **Wave 3 可选共享夹具瘦身（~-30%，零减断言）** |
| `<root>`（配置/协议/安装） | 13 | 897 | 95 | 90 | 712 | 712 | 保持契约稳定；收尾核对 `README.md` |
| `docs/` | 4 | 664 | 166 | 0 | 498 | 498 | 保持稳定；收尾按需同步架构说明 |
| `omp-extensions/`（`.ts`） | 2 | 521 | 45 | 29 | 447 | 447 | 保持外部守卫契约；Wave 2 `G2` 仅定向修 `record-guard.ts` 1 处 Shell 绕过（`INV-GUARD-02`） |
| `skills/` | 4 | 288 | 84 | 0 | 204 | 204 | 保持稳定（引用 `scripts/` CLI 契约） |
| `protocol/` | 2 | 149 | 40 | 0 | 109 | 109 | 保持稳定（协议底座参考） |
| `templates/` | 4 | 117 | 29 | 3 | 85 | 85 | 保持稳定（`init-project.py` 源模板） |
| `herdr/` | 2 | 44 | 0 | 3 | 41 | 41 | 保持稳定（`role_config.py sync` 产物） |
| **全仓合计** | **108** | **60,549** | **6,175** | **1,281** | **53,093** | **51,894** | — |

### 2.2 `scripts/*.py`（37 文件 / 34,054 行）内部成分与复杂度剖面

按 AST 精确解剖 37 个 Python 文件：
- **可执行逻辑代码**：`27,578` 行（`81.0%`），共 `21,778` 条 AST 语句、`1,203` 个函数、`57` 个类、`3,993` 个 `if` 分支、`467` 个 `try` 块。
- **多行内嵌字符串模板**（HTML/CSS/JS/Prompt，不含 docstring，≥5 行字面量）：`1,167` 行（`3.4%`，另有约 2,060 行单/双行拼接 HTML 与 prompt f-string 混在逻辑代码中）。
- **Import 语句**：`481` 行（`1.4%`）；**Docstring**：`1,101` 行（`3.2%`）；**纯 `#` 注释**：`479` 行（`1.4%`）；**空行**：`3,248` 行（`9.5%`）。
- **垂直样板密度异常高的模块**（`SLOC / AST语句` 显著偏高，说明存在大量重复字典、重复参数转发或重复模板）：`wait-pipeline.py`（`2.07`）、`task_intent.py`（`1.87`）、`retrospect.py`（`1.86`）、`dev-review-loop.py`（`1.85`）、`test-browser.py`（`1.84`）、`upload-html.py`（`1.65`）、`test-record.py`（`1.62`）、`proactive.py`（`1.54`）、`member-start.py`（`1.54`）、`herdr_runtime.py`（`1.49`）。

---

## 3. 膨胀根因深度审计（7 大高杠杆削减源）

### 根因 1：横切基础设施无共享底座，24–32 个脚本各自造轮子（预计净减 ~3,800 行）

| 重复横切关注点 | 涉及脚本数 | 实测出现次数 / 独立副本数 | 代表性重灾区 | 收口去向 |
| --- | ---: | --- | --- | --- |
| `HWF_HOME` / `HWF_STATE_DIR` 路径解析 | 32 | 231 处 | `gitlab-inbox.py`(42), `role_config.py`(35), `proactive.py`(19) | `hwf_core.io` |
| 原子写文件（`.tmp` + `os.replace`） | 24 | 119 处 | `task-record.py`(21), `gitlab-inbox.py`(12), `wrapup.py`(10), `feishu-bridge.py`(8) | `hwf_core.io.atomic_write_*` |
| JSON 读写 + JSONL 追加/容错扫描 | 30 | 245 + 61 处 | `task-record.py`, `retrospect.py`(56L `Files`), `proactive.py`(44L `Files`), `gitlab-inbox.py` | `hwf_core.io` |
| `importlib.util.spec_from_file_location` 动态加载 | 13 | 38 处（每处 6–11 行） | `gitlab-inbox.py`, `member-start.py`, `clean-tmp.py`, `start-scheduler.py`, `upload-media/snippet` | `hwf_core.io.load_script()` |
| ISO-8601 时间解析与本地/UTC 格式化 | 16 | **8 套独立解析函数** | `parse_time`, `_ts`, `parse_any_ts`, `_parse_gitlab_iso`, `_parse_iso_ts`, `_parse_ts`, `gitlab_timestamp`, `_parse_record_timestamp` | `hwf_core.io.parse_iso_ts()` |
| macOS Keychain 读取（`security find-generic-password`） | 6 | **6 套独立实现** | `gitlab_projects.py`, `jev_client.py`, `feishu-bridge.py`, `upload-html.py`, `test-browser.py`, `proactive.py` | `hwf_core.io.read_keychain()` |
| 截断事件日志 + 脚本 mtime 热重载监控 | 2 | **2 套逐字拷贝（~90L）** | `gitlab-inbox.py:239-258,4153-4182` 与 `feishu-bridge.py:166-185,2380-2405` | `hwf_core.io` |
| `glab api` 客户端与 JSON/404/重试封装 | 12 | **9 套包装层** | `gitlab-inbox.py`, `feishu-bridge.py`, `proactive.py`(`ReadOnlyGitLab`/`GitLabWriter`), `wrapup.py`, `upload-media/snippet`, `wait-pipeline.py`, `init-project.py`, `retrospect.py` | `gitlab_projects.glab_json()` + `hwf_core.proc` |
| `git` / `main_repo` / `origin` 解析 / `pid_alive` | 17 | 39+ 处 | `member-start.py:85` 与 `test-browser.py:259` 相同 `main_repo()`；`active_locks.py:82` 与 `test-record.py:159` 相同 `pid_alive()` | `hwf_core.proc` |
| Herdr `hc ls`/`hc get`/`hc read` 终端扫描 | 18 | 138 处（3 套自写循环） | `gitlab-inbox.py:480-519`, `secretary.py:1753-1788`, `wrapup.py:77-98` 均因缺少 `runner=` 注入重写了 `herdr_runtime` | `herdr_runtime` 增加 `runner=` 参数 |
| `ntfy.sh` 推送 / `sha256` / 账号掩码脱敏 | 8 | 5 套 ntfy + 4 套 sha256 + 2 套 `mask_account` | `test-account.py:55` 与 `test-browser.py:156` 逐字重复 `mask_account` | `hwf_core.io` |

### 根因 2：核心状态文档存在多头解析与写入，导致重复代码与真实漂移（预计净减 ~1,600 行）

- **`STATE.md` 顶栏 `<!-- hwf:top -->` 有 7 套独立解析器**：`task-record.py`、`wrapup.py`、`gitlab_projects.py`、`secretary.py`、`retrospect.py`、`agy-scheduler-guard.py`（加上 `omp-extensions/*.ts`）。其中 `agy-scheduler-guard.py:92-93` 漂移错写为 `<!-- hwf-state-top -->`，导致静默躺平拦截失效。
- **`INDEX.md` 表格有 5 套解析/写入逻辑**：`find-scheduler.py`、`task-record.py`、`wrapup.py`、`clean-tmp.py`、`agy-scheduler-guard.py`。
- **`progress.json` 与 `split-plans.json` 持锁读写与步骤规范化有 3 套重复实现**：`task-record.py:1366-1542`、`gitlab-inbox.py:2931-3071`、`secretary.py:1298-1439`。
- **`role-ledger.jsonl` 有 5 处各自扫描解析**：`member-start.py`、`member-settle.py`、`task-record.py`、`dev-review-loop.py`、`gitlab-inbox.py`。
- 全部统一收口至 `scripts/hwf_core/state_docs.py` 作为全仓唯一真相源（Single Source of Truth），同时天然配合 `perf` 的进程内 mtime 缓存优化与 `formal` 的状态不变量收敛。

### 根因 3：三套交互式 HTML 报告生成器重复实现整套前端栈（预计净减 ~860 行）

- `retrospect.py:1214-1800`（587 行）、`task-record.py:2844-3175`（331 行）、`proactive.py:1451-1720`（270 行）合计 **1,188 行**，各自手写了一套几乎一致的 CSS 主题变量、响应式表格/卡片样式、底部固定 `.dock` 栏、`localStorage` 存取、`showToast()`、`navigator.clipboard` + `execCommand("copy")` 降级与 `.preview-wrap` 展开框 JS。
- 收口至 `scripts/hwf_core/html_page.py`（~220 行），三处业务渲染各自只需声明数据结构与极简行模板（共 ~280 行），总计从 1,188 行降至 ~500 行，**净减 ~690 行物理行 + 附带精简周边辅助约 170 行**，且同步移除违反浅色铁律的两处 `prefers-color-scheme: dark`。

### 根因 4：四大上帝类与超长过程式函数内部同构块大量复制粘贴（预计净减 ~5,900 行）

逐文件实测的典型高价值重构点：
1. **`gitlab-inbox.py`（4,288L → ~1,820L，-2,468L）**：
   - `handle_assignment`（L1784, 53L）与 `handle_body_mention`（L1838, 43L）有 38 行逐行一致，合并为 `_start_origin_from_todo()`。
   - `handle_mention`（L1897-1916）内同一段 7 行关单跳过块复制两次。
   - `reap_idle_schedulers`（112L）、`rotate_oversized_idle_schedulers`（61L）、`auto_clear_long_schedulers`（134L）三者独立拉取 `hc`、加载 `find-scheduler`、扫全仓 `INDEX` 与活跃成员/占座；抽统一 `_scheduler_snapshot()` 一次复用（同时减少 3x 子进程开销）。
   - `prune_closed_followed`（45L）、`prune_closed_watched`（97L）、`prune_closed_origins`（75L）、`track_reopened`（49L）四处重复按项目分批拼 `iids[]` 查询；统一走 `gitlab_projects.batch_issues()`。
   - `handle_go`（103L）改用 3 模式声明表 `FLOW_SPECS`；4 个标签更新函数（112L）合一。
   - 拆单编排区（L2931-3967, **1,010L**）：持锁读写/注册表迁入 `hwf_core.state_docs`；`orchestrate_split_plans`（270L）拆清步骤同步、解锁拉起、失败升级三个干净阶段，消除 `DuplicateSubtaskError` / `InboxError` / `launch` 三处重复失败落账样板。
2. **`task-record.py`（3,320L → ~1,400L，-1,920L）**：
   - `release_review_approval_problems`（L1152, 71L）与 `delivery_review_approval_problems`（L2417, 118L）共享同一套「debug/tiny 豁免 + 扫闭环 `summary.json` + 扫手工评审稿 + 校验 `approved_shas`/`approved_trees`」逻辑，合并为统一 `_collect_review_approvals()`。
   - `render_brief_html` + 模板常量（~360L）迁至 `hwf_core.html_page`（降至 ~90L）。
   - `split-plan` / `INDEX` / `STATE` 顶栏迁入 `hwf_core.state_docs`；`main()`（140L）改用表驱动子命令分发。
3. **`feishu-bridge.py`（2,553L → ~1,130L，-1,423L）**：
   - `natural_entry`（262L）内「多项目同号歧义保存 pending + 回复」9 行代码块复制粘贴 **3 遍**（L1461、L1514、L1553）；「项目无权/归档拒绝回复」复制 **5 遍**。抽 `_reply_ambiguous_iid()` 与 `_ensure_allowed_project()` 统一处理。
   - `handle_patrol_command`（140L）与 `apply_patrol_actions`（72L）合并私聊/群聊作用域枚举与目标解析器。
4. **`secretary.py`（2,304L → ~1,000L，-1,304L）**：
   - `_parent_subtask_wait`（135L）改调 `hwf_core.state_docs.read_split_plan_status()`；Herdr/背景任务区（106L）改调 `herdr_runtime`（带 `runner=self.bridge.sh`）+ `active_locks`；`ask_model`（39L）改调 `role_config.run_headless()`。
5. **`dev-review-loop.py`（2,043L → ~850L，-1,193L）**：
   - `run_loop`（559L）中 4 次几乎逐行重复的 `_execute_member_turn` + `artifacts` 追加 + `outcome` 映射 + `parse_dev_escalation`（合计 ~140L）收敛为单一 `_run_dev_turn()`（~28L）。
   - 5 个 `_build_*_prompt_file()`（150L）共用统一模板构建器；`LoopRunner`（144L）收简；`evaluate_review_budget` + `record_review_budget_round`（235L）共享预算记录读写与熔断判定。
6. **`wait-pipeline.py`（399L → ~165L，-234L）**：
   - `wait_for_pipeline`（212L）重复编写 7 遍几乎相同的 10 行结果字典与 4 遍 8 行 `fetch_json(...)` 参数转发；改用局部结果构造器与绑定 fetcher 直接减半且逻辑更一眼清晰。

### 根因 5：命令式 `if/elif` 梯子可升级为声明式表驱动（预计净减 ~2,300 行）

| 模块 | 当前命令式热点 | 声明式表驱动改造方案 | 预计削减 |
| --- | --- | --- | ---: |
| `herdr_runtime.py` | `candidate_session_files`（196L，5 种 Agent × 3 阶段全写 `if/elif`）+ `normalize_terminal`（73L） | `AGENT_SESSION_SPECS` 5 行配置表统一驱动 label/lsof/mtime 三阶段发现 | `-667L`（整文件） |
| `role_config.py` | `build_headless_command`（120L）+ 4 个 `_parse_*_output`（286L）+ `compile_team_profile`（87L） | `HEADLESS_SPECS` 命令规格表 + 统一 JSONL 事件流扫描器 + 4 组极简字段提取器 | `-719L`（整文件） |
| `jev_gates.py` | `apply_gate_updates`（304L，其中 `thresholds` 与 `RULE_TABLES` 调优逐行对称复制；`add_rule` 90L 重复 `rejected.append`） | 合并统一 `_tune_numeric_threshold()` + 表驱动字段校验器 + `reject()` 局部辅函数 | `-396L`（整文件） |
| `retrospect.py` | `_summarize_feishu_logs` / `_summarize_inbox_logs`（84L 手写计数器 `if/elif`）+ `_collect_workflow_health`（182L） | 正则规则计数表 `LOG_METRIC_SPECS` 一次扫描统计全部指标 | `-1,474L`（含 HTML/LLM 收口） |
| `agy-scheduler-guard.py` | `pre_tool_violation` + 5 个 `_xxx_reason` + 重复 `INDEX`/`STATE` 解析 | 规则声明表 `(regex, reason_key)` + 复用 `hwf_core.state_docs` & `herdr_runtime` | `-384L`（整文件） |
| `task_intent.py` | `validate_intent`（96L）+ `build_verified_relay_intent`（86L） | 动作白名单与字段约束表驱动校验 | `-137L`（整文件） |

### 根因 6：7 处独立 Jev 规则评估 + 4 处独立无头 LLM 调用样板（预计净减 ~750 行）

- **统一 Jev 规则关卡执行器 `jev_gates.eval_jev_rules()`**：`semantic-lint.py`、`upload-media.py`、`task-record.py`、`proactive.py`、`secretary.py`、`gitlab-inbox.py`、`member-wait.py` 7 处都在反复编写「读 `active_rules` → 构造 `Noul`/`Choice` → 调 `jev.decide` → 捕获 `JevUnavailableError` → 统计 `near_misses`/`exempted`/`triggered` → 写 `record_gate_event`」。抽成一个 40 行的声明式关卡评估器，7 处调用各自缩至 10–20 行。
- **统一无头 LLM 执行器 `role_config.run_headless()`**：`secretary.py:2265`、`proactive.py:1113,1149`、`retrospect.py:2128` 共 4 处重复编写「`resolve_service_role` 热读配置 → `build_headless_command` → `subprocess.run(..., env=headless_env())` → 捕获 `TimeoutExpired`/`OSError` → `parse_headless_output` → `describe_headless_failure`」，合并为一个 35 行公共函数。

### 根因 7：已确证死代码、历史空壳与冗余包装（预计净减 ~550 行）

通过全仓（`scripts/` + `tests/` + `docs/` + `omp-extensions/`）静态交叉引用扫描，确证以下 **0 生产调用且 0 测试调用**的死代码可直接清除：

| 位置 | 符号 | 行数 | 根因说明 |
| --- | --- | ---: | --- |
| `scripts/task-record.py:2357` | `_latest_manual_review_verdict()` | 28 | 已被 `_scan_manual_review_records()` 全面替代 |
| `scripts/active_locks.py:324` | `extract_herdr_read_text()` | 19 | 复制自 `herdr_runtime.extract_read_text()` 且无人调用 |
| `scripts/test-account.py:95` | `load_account_meta()` | 19 | 升级为 `load_account_meta_full()` 后遗留 |
| `scripts/semantic-lint.py:259` | `filter_diff()` | 18 | 升级为按文件分片 `parse_diff_files`/`render_file_diff` 后遗留 |
| `scripts/gitlab-inbox.py:112,116` | `_active_loops_dir()`, `_has_live_active_loop()` | 17 | 迁入 `active_locks.py` 后遗留 |
| `scripts/herdr_runtime.py:112,529` | `in_herdr()`, `send_keys()` | 10 | 历史封装，0 调用 |
| `scripts/member-settle.py:385` | `record_text()` | 6 | 升级为 `record_entry()` 后遗留 |
| `scripts/role_config.py:1127` | `_ensure_herdr_plugin_local_symlink()` | 3 | 源码注释已明写「已迁至 hc，不再维护」 |
| `scripts/gitlab-inbox.py:1513` | `Inbox._promote_memo_issue()` | 3 | 已并入 `_ensure_delivery_labels()` |
| `scripts/member-start.py:426` | `pick_idle()` | 3 | 已被 `eligible_idle` 替代 |
| `scripts/secretary.py:275,1844` | `Secretary.is_relay()`, `Secretary.busy_members()` | 5 | 已被 `_query_busy_members` 等替代 |
| `scripts/gitlab_projects.py:381` | `RepoResolver.known_repos()` | 2 | 0 调用 |
| `scripts/proactive.py:1320,1350` | `extract_omp_text()`（及 `extract_omp_result()` 核实后归并至 `role_config`） | 30 | 已被 `role_config._parse_omp_output()` 统一覆盖 |
| `scripts/retrospect.py:778,839` | `low_usage_scripts` 恒空列表及相关死分支 | 15 | `member-ask.py` 下线后残留空结构（保持输出 JSON 键 `"low_usage_scripts": []` 兼容即可） |
| `scripts/upload-media.py:52` & `upload-snippet.py:42` | `_load_init_project()` 动态加载只为 `parse_remote` | 16 | 两脚本均已导入 `gitlab_projects as GP`，直接用 `GP.parse_remote()` |
| 全仓 37 脚本 | 112 个 1-line `return` 透传薄壳函数（仅保留被外部/单测引用的符号） | ~200+ | 清理内部无意义多层转发（如 7 处重复 `_hc_bin()`） |

> 注：另有 7 个「0 生产调用但被 `tests/` 引用」的符号（`task-record.py:unregister_split_plan`、`member-settle.py:last_reply`、`role_config.py:clear_cache`、`clean-tmp.py:expired_worktrees`、`secretary.py:remember_reply`/`task_line`、`gitlab_projects.py:ProjectActivityCache.seed`），属于测试契约或显式测试工具，Phase 2 **保留不删**。

---

## 4. 共享底座架构蓝图：`scripts/hwf_core/`（零套娃设计）

### 4.1 设计原则

1. **避免双层门面代码税与 `patch.object` 断裂**：`tests/` 大量对原有 7 个共享库做 `patch.object(HR, "get_terminal")`、`patch.object(GP, "batch_issues")`、`patch.object(RC, "HWF_HOME")` 等模块级绑定打桩。若把原库代码搬到新子包再在原文件 `from hwf_core... import ...`，原库内部函数会绕过测试打桩。因此：
   - **新建 `scripts/hwf_core/`（仅 5 个模块，~1,220 物理行 / ~995 去doc SLOC）**：只放全仓此前缺失、到处复制粘贴的底层正交设施、性能索引与状态不变量唯一真相源。
   - **既有 7 个共享库原地瘦身升级**：直接依赖 `hwf_core/` 并对外提供增强版统一服务（`herdr_runtime` 增加 `runner=` 注入、`role_config` 增加 `run_headless()`、`jev_gates` 增加 `eval_jev_rules()`、`gitlab_projects` 增加 `glab_json()`），**100% 保持原模块命名空间与单测打桩行为**。
2. **严格 Python 3.9 兼容、零循环依赖**：所有 `hwf_core/` 模块顶部声明 `from __future__ import annotations`，只依赖 Python 标准库（绝不反向导入上层业务脚本），依赖呈严格单向 DAG：`io` → `proc` → `state_docs` / `html_page` / `cli` → 7 个领域库 → 30 个可执行脚本。
3. **与性能（`perf`）和形式化不变量（`formal`）深度协同**：
   - `hwf_core.io` 提供 mtime 缓存 JSON 读取（消除单轮重复 `json.loads` 同一 `gitlab-inbox.json`/`members.json`）。
   - `hwf_core.state_docs` 将 `INDEX.md`/`STATE.md`/`progress.json` 读写与锁统一收口为一处，天然封堵多处解析口径漂移与并发 TOCTOU 漏洞。

### 4.2 `scripts/hwf_core/` 5 模块精确规格

| 模块 | 目标物理行 / SLOC(去doc) | 核心职责与对外 API | 直接消除的重复来源 |
| --- | ---: | --- | --- |
| `scripts/hwf_core/__init__.py` | `20 / 16` | 包导出与 `ensure_scripts_on_path()` | 16 处 `_SCRIPTS_DIR` `sys.path` 样板 |
| `scripts/hwf_core/io.py` | `315 / 260` | `hwf_home()`, `state_dir()`, `load_script(name)`（规范名注册 `sys.modules` 单实例防重复 `exec_module`）；`JsonMtimeCache`（`(st_dev, st_ino, st_size, st_mtime_ns)` 校验、写盘自动失效 + `origins` 仓库倒排视图）；`BoundedListIndex`（保留底层原生 `list` + 镜像有序 `dict` 实现 `O(1)` 去重）；`read_json()`, `read_json_dict(path, *, strict=False)`（非 `dict` 按 `strict` 统一安全恢复 `{}` 或 fail-closed 抛 `RuntimeError`，一举根治 `FOUND-BUG-01/02/03/05`）, `atomic_write_text()`, `atomic_write_json(..., compact=False)`（状态文件用紧凑编码，`jev-gates.json` 保留 `indent=2`；全部使用 `NamedTemporaryFile` 唯一临时名防互踩）, `read_jsonl()`, `append_jsonl()`, `file_lock()`, `locked_json(path, *, strict=False)`, `clear_all_caches()`；`JsonStateStore`；`append_event_log()`, `make_logger()`, `ScriptReloader`；`parse_iso_ts()`（快速切片解析替代 `strptime`）, `iso_utc()`, `iso_local()`, `fmt_local()`；`read_keychain()`, `mask_secret()`, `sha256_bytes()`, `send_ntfy()` | 32 脚本路径、24 脚本原子写、13 脚本 `importlib`（消 3× 重复加载）、8 套时间解析、6 套 Keychain、2 套日志与热重载、5 套 ntfy、4 处 `O(N)` 列表去重、4 处非 `dict` JSON 崩溃 |
| `scripts/hwf_core/proc.py` | `175 / 145` | `run_cmd()`, `find_executable()`, `pid_alive()`, `ps_table()`；`git()`, `git_rev_parse()`, `git_main_repo()`, `parse_git_remote()`；`StageError(stage, msg)` 基类；`http_request()`（Basic/Bearer JSON 与回读） | 25 脚本 `subprocess` 包装、17 脚本 `git` 封装、6 套 `StageError`、2 套 `main_repo`/`pid_alive` |
| `scripts/hwf_core/state_docs.py` | `410 / 335` | `IndexStore`（`INDEX.md` 唯一读写，按 `(st_dev, st_ino, st_size, st_mtime_ns)` 缓存 + `index_add` 锁内 `O_APPEND` 追加、严格 `\n` 切行 + `sanitize_cell()` 清洗全部 Unicode 行分隔符、双兼容 4/5 列行，`IndexRow`, `read_index`, `latest_rows`, `active_rows`, `write_index_row`, `TERMINAL_STATUS`）；`STATE.md` 唯一顶栏/来源缓存读写（`read_state_top(text, *, allow_legacy_agy_marker=False)` 优先认 `<!-- hwf:top ... -->` 并按需兼容旧 `<!-- hwf-state-top -->`、支持显式 `流程模式` 字段、`STATE.lock` 持锁读写、`write_state_top` 仅写标准标记、`infer_stage`）；`progress.json` & `split-plans.json` 持锁读写、单调版本号 `rev` 锁内重读合并、唯一 `STEP_STATUS_MAP` 状态枚举、`normalize_step_commits()`、DAG 拓扑校验与父子单汇总；单射 `task_id_for()` 与历史 `legacy_task_id_for()` 双模辅助；`IncrementalJsonlIndex`（`role-ledger.jsonl` / `jev-gates.jsonl` 字节偏移增量光标 + 按 `(host, project, iid)`/`repo` 隔离过滤 + `by_task`/`by_issue`/`by_scheduler` 倒排表，统一用 `isinstance(..., dict)`）；`strip_fences()`, `split_pipe_row()`, `strip_kind_tag()`, `format_kind_tag()` | 7 套 `STATE.md`（修 `INV-GUARD-01` 且兼容既有单测）、5 套 `INDEX.md`（修 `INV-PARSE-01`/`INV-LOCK-02` 并消 `O(M²)`）、3 套 `progress.json`（修 `INV-TASK-01/02/03`）、5 套 `role-ledger.jsonl`（修 `INV-GATE-02` 并消 195k 次重解析）、`INV-PARSE-02` 单射 ID、4 套 Markdown 表格切分 |
| `scripts/hwf_core/html_page.py` | `205 / 165` | 统一浅色设计系统 CSS（禁止自动切暗色）；通用 Dock + Toast + Clipboard（含 `execCommand` 降级）+ `localStorage` + Preview 面板 JS 运行时；`esc()`, `tag()`, `table()`, `card_grid()`, `flow_svg()`, `render_page()` | `retrospect.py`(587L) + `task-record.py`(331L) + `proactive.py`(270L) 共 1,188L 重复 HTML/CSS/JS |
| `scripts/hwf_core/cli.py` | `95 / 74` | `add_repo_task_args()`, `emit_json()`, `run_stage_cli()`（统一捕获 `StageError` 输出单行 JSON 并返回退出码 `1`，参数错误退出 `2`） | 27 个 CLI 脚本重复的 `argparse` 与 JSON 报错退出样板 |
| **`hwf_core/` 合计** | **`1,220 / 995`** | （SLOC含doc 约 `1,051`） | **总计以 ~1,220 行撬动 >19,000 行删减 + 百倍引擎加速 + 根治底座不变量（15.6:1 杠杆比）** |

---

## 5. 全量 38 个 `scripts/` 逐文件瘦身蓝图与削减分解表

> 下表基线与 `docs/refactor-v2/baseline.md` 第 3 节逐行完全一致；目标值包含全部新增 `scripts/hwf_core/` 行数，按保守可实操预算编制。

| 序号 | 文件路径 | 基线物理 | 基线 SLOC(含doc) | 基线 SLOC(去doc) | 目标物理 | 目标 SLOC(含doc) | 目标 SLOC(去doc) | 物理降幅 | 施工组 | 核心瘦身杠杆（不降可读性、不丢契约） |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |
| 0 | `scripts/hwf_core/`（新增 5 模块） | 0 | 0 | 0 | 1,220 | 1,051 | 995 | +1,220 | `G1-Core` | 统一 io/proc/state_docs/html_page/cli 正交底座（含性能索引 + `INV-PARSE-01/02`、`INV-TASK-01/02/03`、`INV-LOCK-02`、`INV-GUARD-01`、`INV-GATE-02` 底座收口） |
| 1 | `scripts/role_config.py` | 1,229 | 1,071 | 1,029 | 520 | 454 | 428 | -57.7% | `G1-Core` | 表驱动 `compile_team_profile`/`build_headless_command` + 统一 JSONL 扫描器 + `yaml.CSafeLoader` + `run_headless()` + `INV-CFG-01`（缓存深拷贝/双向别名/`THINKING_LEVELS` 校验） |
| 2 | `scripts/herdr_runtime.py` | 1,177 | 1,039 | 1,016 | 510 | 445 | 425 | -56.7% | `G1-Core` | 表驱动 5 种 Agent 会话发现（命中即短路跳 `lsof`/`rglob`）+ `list_terminals` 调用分层（`detailed=False` 免查 / `detailed=True` 受控并发）+ 增 `runner=` 注入 + 删死函数 |
| 3 | `scripts/gitlab_projects.py` | 695 | 603 | 576 | 350 | 303 | 288 | -49.6% | `G1-Core` | 复用 `hwf_core.io`/`proc`/`state_docs` + 新增 `glab_json()` + 直读 `.git/config`（兼容 worktree 零子进程）+ 删 `known_repos` |
| 4 | `scripts/active_locks.py` | 560 | 502 | 475 | 280 | 245 | 230 | -50.0% | `G1-Core` | 复用 `hwf_core.io`/`proc` 与 `herdr_runtime.extract_read_text`（删 19L 重复副本）+ `INV-LOCK-01`（先写冷却再 unlink/PID 启动时间核验/脏 PID 容错/`shlex` `ps` 匹配） |
| 5 | `scripts/poll_backoff.py` | 123 | 98 | 85 | 70 | 58 | 50 | -43.1% | `G1-Core` | 合并瞬时/过载/建连前模式声明表与退避计算 |
| 6 | `scripts/jev_gates.py` | 746 | 656 | 646 | 365 | 315 | 302 | -51.1% | `G1-Core` | 表驱动 `apply_gate_updates` + 新增 `eval_jev_rules()` + 复用 `hwf_core.io` + `INV-GATE-07`（四重自动进化护栏收紧） |
| 7 | `scripts/jev_client.py` | 665 | 569 | 560 | 325 | 280 | 270 | -51.1% | `G1-Core` | 精简 PNG/JPEG/sips/Pillow 图像管线与 `JevResult` 访问器 + 复用 `hwf_core.io.read_keychain` |
| 8 | `scripts/gitlab-inbox.py` | 4,288 | 3,962 | 3,812 | 1,850 | 1,667 | 1,585 | -56.9% | `G2-InboxTask` | 合并 assignment/body_mention + 统一 `_scheduler_snapshot()` + 统一 4 处 batch 剪枝 + 拆单读写迁至 `state_docs` + `INV-LOCK-02`（daemon 锁）+ `INV-TASK-01/03/04` + `INV-INBOX-01`（完整翻页/复合指纹与 2s 稳定期） |
| 9 | `scripts/task-record.py` | 3,320 | 2,930 | 2,835 | 1,435 | 1,260 | 1,196 | -56.8% | `G2-InboxTask` | 合并 `release`/`delivery` 评审核验 + 复用 `html_page`/`state_docs`/`eval_jev_rules` + 删死函数 + 表驱动 CLI + `INV-GATE-01/02/03/04` + `INV-TASK-01/02/03` + `INV-PARSE-01` |
| 10 | `scripts/wrapup.py` | 1,164 | 996 | 951 | 510 | 438 | 410 | -56.2% | `G2-InboxTask` | 复用 `state_docs`/`herdr_runtime`/`gitlab_projects`（`INV-LOCK-02` `INDEX.lock` + `INV-PARSE-01`）+ `INV-CLEAN-01`（严格路径边界 + 活跃任务排除 + `.hwf-owner.json` 优先） |
| 11 | `scripts/clean-tmp.py` | 582 | 509 | 486 | 270 | 233 | 220 | -53.6% | `G2-InboxTask` | 复用 `state_docs`/`proc`/`io` + 表驱动缓存/归档规则 + `INV-CLEAN-02`（活跃/已关对称令牌提取 + 活跃优先否决 + git 活跃叠加与 fail-safe 上限） |
| 12 | `scripts/find-scheduler.py` | 408 | 325 | 263 | 180 | 149 | 129 | -55.9% | `G2-InboxTask` | 委托 `state_docs` 读 `INDEX`、`io.locked_json` 管占座锁 + `INV-PARSE-02`（单射 `task_id_for` + `owner_of` 规范化 `issue_url`/新旧 ID 双模路由） |
| 13 | `scripts/agy-scheduler-guard.py` | 624 | 527 | 513 | 255 | 219 | 209 | -59.1% | `G2-InboxTask` | 复用 `state_docs`（根治 `INV-GUARD-01` 三重格式脱节并兼容测试 5 列与 `hwf-state-top`）+ `INV-GUARD-02`（Shell 命令段主程序白名单解析，同步修 `omp-extensions/hwf-scheduler-record-guard.ts`） |
| 14 | `scripts/feishu-bridge.py` | 2,553 | 2,339 | 2,266 | 1,145 | 1,018 | 970 | -55.2% | `G3-FeishuAI` | 抽出统一歧义/权限/pending 回复器（消 8 处拷贝）+ 合并私聊/群聊巡检命令 + 复用 `io`/`ScriptReloader`/`glab_json` + `INV-BRIDGE-01`（严格 `bot_open_id`/`bot_app_id`、按项目分桶上传附件、已关工单置终态 `skipped_closed`） |
| 15 | `scripts/secretary.py` | 2,304 | 2,138 | 2,054 | 1,000 | 890 | 845 | -56.6% | `G3-FeishuAI` | 复用 `herdr_runtime(runner=)`/`role_config.run_headless()`/`state_docs`/`eval_jev_rules` + 精简 `task_status`/`_parent_subtask_wait` + 删死方法 |
| 16 | `scripts/task_intent.py` | 282 | 256 | 253 | 145 | 130 | 125 | -48.6% | `G3-FeishuAI` | 规则表驱动 `validate_intent` 与 `build_verified_relay_intent` 公共校验收敛 + `INV-BRIDGE-02`（批量去重键改 `(project, iid)`） |
| 17 | `scripts/proactive.py` | 1,811 | 1,642 | 1,607 | 750 | 660 | 635 | -58.6% | `G3-FeishuAI` | 复用 `html_page`（修暗色违规）+ `role_config.run_headless()` + `JsonStateStore` + `glab_json` + `eval_jev_rules` + 删重复 `extract_omp_*` |
| 18 | `scripts/retrospect.py` | 2,314 | 2,096 | 2,079 | 840 | 735 | 715 | -63.7% | `G3-FeishuAI` | 复用 `html_page`（587L→~120L）+ `role_config.run_headless()` + `JsonStateStore`/`ntfy` + 表驱动日志统计 + 删恒空 `low_usage_scripts` 死分支 |
| 19 | `scripts/dev-review-loop.py` | 2,043 | 1,834 | 1,768 | 875 | 768 | 732 | -57.2% | `G4-DevTest` | 合并 4 处 dev 轮次执行块 + 统一 Prompt 工厂 + 合并预算熔断校验 + 复用 `state_docs`/`io`/`herdr_runtime` + `INV-GATE-05`（剥离围栏代码块/修升级否定误吞/规范化 ruling URL/硬验 `run.json`/加锁预算） |
| 20 | `scripts/member-settle.py` | 804 | 697 | 658 | 430 | 374 | 354 | -46.5% | `G4-DevTest` | 64KB 逆向尾读 + SQLite `DESC LIMIT 32` 逆向分页 + 精简 protobuf/JSONL 解析 + 复用 `herdr_runtime`/`state_docs`/`io` + 删死函数 |
| 21 | `scripts/member-start.py` | 762 | 655 | 627 | 335 | 289 | 273 | -56.0% | `G4-DevTest` | 复用 `herdr_runtime`/`state_docs`/`proc.git_main_repo`/`io.locked_json`（`INV-LOCK-02`）+ `INV-CLEAN-01`（写 `.hwf-owner.json`）+ `INV-GATE-01/02`（台账补全 `repo`/`project`/`issue_url`/`ts`）+ 删 `pick_idle` |
| 22 | `scripts/member-wait.py` | 338 | 288 | 265 | 160 | 136 | 124 | -52.7% | `G4-DevTest` | 复用 `herdr_runtime`/`io.send_ntfy`/`eval_jev_rules` + 表驱动诊断正则 |
| 23 | `scripts/member-release.py` | 227 | 201 | 190 | 115 | 98 | 92 | -49.3% | `G4-DevTest` | 合并 `release_by_names` 与 `release_all_idle` 公共释放管线（保留 `_WR` 测试钩子） |
| 24 | `scripts/start-scheduler.py` | 251 | 217 | 205 | 125 | 106 | 98 | -50.2% | `G4-DevTest` | 复用 `herdr_runtime`/`io.load_script`/`role_config` |
| 25 | `scripts/reset-session.py` | 151 | 125 | 116 | 92 | 79 | 72 | -39.1% | `G4-DevTest` | 复用 `herdr_runtime` 与 `active_locks` + `INV-LOCK-02`（`_reset_agy` 按目标窗格自身进程/herdr 会话隔离识别，禁全局 diff 误认他窗格 DB） |
| 26 | `scripts/name-tab.py` | 82 | 63 | 55 | 45 | 36 | 32 | -45.1% | `G4-DevTest` | 复用 `herdr_runtime` 消解薄包装 |
| 27 | `scripts/semantic-lint.py` | 695 | 613 | 605 | 325 | 283 | 272 | -53.2% | `G4-DevTest` | 复用 `eval_jev_rules`/`io`/`proc.git` + 删死函数 `filter_diff` + `INV-GATE-08`（`-c core.quotePath=false`/解码 git 引号路径/单文件或含成员指纹缓存键） |
| 28 | `scripts/wait-pipeline.py` | 399 | 366 | 355 | 165 | 144 | 136 | -58.6% | `G4-DevTest` | 消除 7 处重复结果字典与 4 处重复 `fetch_json` 参数传递 + 复用 `gitlab_projects.glab_json` |
| 29 | `scripts/test-record.py` | 611 | 537 | 522 | 310 | 270 | 258 | -49.3% | `G4-DevTest` | 复用 `io`/`proc`/`cli`（删重复 `is_pid_alive`/`parse_last_json`）+ 精简 ego 采样与子命令 |
| 30 | `scripts/hwf_record_helper.swift` | 609 | 551 | 551 | 450 | 405 | 405 | -26.1% | `G4-DevTest` | 合并窗口录制与帧合成重复的 `AVAssetWriter`/参数校验样板（保持全部原生 H.264 MP4 行为不变） |
| 31 | `scripts/test-account.py` | 538 | 479 | 454 | 255 | 222 | 209 | -52.6% | `G4-DevTest` | 复用 `io.locked_json`/`mask_secret`/`state_docs.split_pipe_row` + 删 `load_account_meta` + `INV-CFG-02`（拒绝同次传入冲突套餐标签 `free`+`paid`） |
| 32 | `scripts/test-browser.py` | 526 | 464 | 453 | 270 | 235 | 225 | -48.7% | `G4-DevTest` | 复用 `io.read_keychain`/`mask_secret`/`proc.git_main_repo`/`cli` + 精简 MD 查密与双模式启动 |
| 33 | `scripts/stop-test-services.py` | 291 | 249 | 229 | 155 | 132 | 120 | -46.7% | `G4-DevTest` | 复用 `proc.ps_table`/`run_cmd` + 合并进程树筛选 |
| 34 | `scripts/test-evidence.py` | 238 | 199 | 191 | 145 | 123 | 116 | -39.1% | `G4-DevTest` | 复用 `proc.git`/`io.sha256_bytes` + `INV-GATE-06`（合并 `ls-tree HEAD` 捕获 `git rm` 暂存删除 + `shutil.rmtree` 兼容目录改文件） |
| 35 | `scripts/upload-media.py` | 419 | 365 | 349 | 190 | 166 | 156 | -54.7% | `G4-DevTest` | 复用 `gitlab_projects.parse_remote`/`glab_api`（删 `_load_init_project`）+ `eval_jev_rules` + `cli.run_stage_cli` |
| 36 | `scripts/upload-html.py` | 327 | 286 | 271 | 155 | 134 | 126 | -52.6% | `G4-DevTest` | 复用 `io.read_keychain`/`sha256_bytes` + `proc.http_request` + `cli.run_stage_cli` |
| 37 | `scripts/upload-snippet.py` | 180 | 153 | 140 | 92 | 78 | 72 | -48.9% | `G4-DevTest` | 复用 `gitlab_projects.parse_remote`（删 `_load_init_project`）+ `io.sha256_bytes` + `cli.run_stage_cli` |
| 38 | `scripts/init-project.py` | 327 | 281 | 267 | 170 | 146 | 136 | -48.0% | `G4-DevTest` | 复用 `gitlab_projects`/`proc.git`/`io` + 表驱动标签与模板落盘 |
| — | **`scripts/*.py`（含 `hwf_core/`）合计** | **34,054** | **30,330** | **29,226** | **16,429** | **14,369** | **13,630** | **`-51.8%`** | — | **物理 -51.8% / SLOC(含doc) -52.6% / SLOC(去doc) -53.4%（全额含 `perf` 六大支柱 + `formal` 25 条反例）** |
| — | **`scripts/` 全目录（含 `.swift`）合计** | **34,663** | **30,881** | **29,777** | **16,879** | **14,774** | **14,035** | **`-51.3%`** | — | **物理 -51.3% / SLOC(含doc) -52.2% / SLOC(去doc) -52.9%（相对 6 条红线仍留 +452~+983 行裕量）** |

---

## 6. `tests/`（39 文件 / 23,206 行 / 868 用例）共享夹具瘦身评估

> **严格原则**：绝不删除或弱化 868 个 `test_*` 用例中的任何一条有效断言与边界覆盖，也绝不触碰 `bugprop` 新建的 `tests/property/`。测试瘦身作为可选 **Wave 3（`G5-TestFixtures`）** 在生产重构验收通过后独立执行。

### 6.1 现状样板剖析

- **34 / 39 个测试文件**各自手写 `importlib.util.spec_from_file_location` 加载器。
- **42 处**独立定义 `fake_run` 子进程模拟函数，**26+ 个** `Fake*` / `Stub*` 测试替身类（共 738 行）与 1,691 行 `setUp` / 临时目录 / 临时 git 仓库脚手架。
- 仅按严格 6 行滑窗精确克隆检测，现有 `tests/` 内就有 **1,010 行**逐字复制块（集中在 `test_gitlab_inbox.py` 308L、`test_dev_review_loop.py` 154L、`test_role_config.py` 137L、`test_secretary.py` 45L、`test_task_record.py` 38L），加上近似样板（重复构造相同 payload dict、临时 `INDEX.md`/`STATE.md`/git repo 初始化），共有 **~7,000 行可无损折叠的纯夹具样板**。
- 另外 `baseline.md` 已记录 `test_feishu_recovery.py` 与 `test_batch_intent.py` 缺少 `tests/` 路径自注入导致无法裸跑单文件；统一引入 `tests/_fixtures.py` 可顺带根治。

### 6.2 `tests/_fixtures.py`（~450 行）瘦身收益估算

- 提供：`load_script_module(filename)`（带缓存）、`TempRepoMixin`（一键建隔离 git 仓 + `origin/main` + `develop` + worktree，并配合 `perf` 复用模板 git 目录提速）、`TempHwfHomeMixin`（隔离 `HWF_HOME`/`HWF_STATE_DIR`）、`FakeCmdRouter`（按命令前缀路由 `glab`/`hc`/`git`/`lark-cli`）、`FakeJevClient`、常用工厂（`make_issue()`, `make_note()`, `make_agent()`）与表驱动 `subTest` 辅助。
- **预期效果**：现有 39 个 `tests/test_*.py` 由 **23,206 物理行 / 20,116 SLOC → ~16,200 物理行 / ~14,100 SLOC（含 `_fixtures.py`，净减 ~7,000 行 / -30%）**，**868 个 `test_*` 方法与全部断言 100% 保留**（不减少任何用例数，甚至可通过 `subTest` 让边界矩阵更清晰）。

---

## 7. 不可破坏的外部契约清单（Phase 2 红线约束）

Phase 2 任何改造**绝对不得改变**以下外部契约。

### 7.1 CLI 入口路径、子命令、退出码与输出格式（全部 38 文件路径均须保留）

| 脚本路径 | 外部调用方 | 必须保留的子命令 / 核心参数 | 退出码契约 | stdout / stderr 契约 |
| --- | --- | --- | --- | --- |
| `scripts/gitlab-inbox.py` | 常驻服务、`install.sh`、docs | `--once` | `0` 正常退出；非 0 异常 | 时间戳日志行 + 追加 `state/gitlab-inbox-events.log` |
| `scripts/feishu-bridge.py` | 常驻服务、docs | `--check` | `0` 正常；非 0 异常 | 时间戳日志行 + 追加 `state/feishu-bridge-events.log` |
| `scripts/task-record.py` | `PROTOCOL.md`、omp/agy 守卫、`gitlab-inbox.py`、`dev-review-loop.py` | 公共 `--repo --task` + 11 子命令：`index-add`(`--input --status --queued --scheduler`)、`index-set`(`--status --scheduler`)、`state-set`(`--field --value`)、`state-compact`(`--max-lines --keep-sections --keep-bullets`)、`note`(`--issue --kind --body-file --will`)、`preflight`(`--will`)、`card-check`(`--file`)、`release-check`(`--repo --release --base --develop --commit --task --task-dir --no-fetch`)、`progress`(`--issue --steps-file`)、`split-plan`(`--issue --plan-file --no-sync --allow-reset-completed`)、`brief-html`(`--repo --task --state --out --open`) | `0` 成功；`1` 失败；`2` 参数错；**`3` (`EXIT_HELD`) 规则拦截/自查不通过** | 中文结果摘要至 stdout；异常写 stderr |
| `scripts/dev-review-loop.py` | `PROTOCOL.md`、omp 守卫 | `--repo --task --worktree --base --dev-role --review-role --dispatch-file --acceptance-file --dev-member --skip-initial-dev --max-lint-retries --max-review-rounds --max-wait-chunks --stage-tag --arch-ruling --user-ruling --require-test-evidence --release-mode --json` | `0` approved；`1` error；`2` usage；**`3` escalate/熔断**；**`5` need_user** | `--json` 输出完整 `LoopResult` JSON；落盘 `loop-<tag>/run-NNN/summary.json` 与 `latest.json` |
| `scripts/wrapup.py` | `PROTOCOL.md`、omp 守卫、`clean-tmp.py` | `--repo --task --issue --release --status --port --scheduler --close-request --no-issue-note --dry-run` | `0` 收尾完成并改 INDEX；`1` 残留/失败（不改 INDEX）；`2` 参数错 | 中文回执摘要至 stdout |
| `scripts/member-start.py` | `PROTOCOL.md`、omp 守卫、`dev-review-loop.py` | `profile --task --cwd --exclude --keep-session --model-override --authorized-by` | `0` 成功；`1` 失败（写 stderr） | stdout 打印成员登记名/信息，落盘 `state/members.json` 与 `role-ledger.jsonl` |
| `scripts/member-wait.py` | `PROTOCOL.md`、omp/agy 守卫、`dev-review-loop.py` | `target --until --repo --task` | `0` 达标；`1` 错；**`3` 10 分钟续挂**；**`4` 卡住换会话**；**`5` 需用户处理** | 状态摘要至 stdout；写 `state/stalls.jsonl` 与活跃锁 |
| `scripts/member-settle.py` | `PROTOCOL.md`、`dev-review-loop.py` | `target outfile --lines --tail --interval --min-reply-ts` | `0` 成功；非 0 失败 | stdout 固定键值行（含 `finished: yes/no`、`format: markdown/screen` 等，供 `parse_settle_stdout` 解析） |
| `scripts/member-release.py` | `PROTOCOL.md`、`protocol/worktrees.md` | `--issue --pane --name --session --all-idle --scheduler --dry-run` | `0` 成功；`1` 失败 | 释放明细至 stdout |
| `scripts/find-scheduler.py` | `gitlab-inbox.py`、`start-scheduler.py`、`secretary.py`、`wrapup.py`、`task-record.py`、`clean-tmp.py` | `cwd` / `--owner-of <url>` | `0` 成功；`1` 发现失败（fail closed） | stdout 输出固定 JSON（`pane/name/action` 或 `task/scheduler/status/pane/live_pane`） |
| `scripts/start-scheduler.py` | `gitlab-inbox.py`、`docs/team-mode.md` | `--launch`、`--repo --task --model --thinking` | `0` 成功；非 0 失败 | 启动结果行至 stdout |
| `scripts/reset-session.py` | `gitlab-inbox.py`、`protocol/communication.md` | `<pane_id>` | `0` 成功；非 0 失败 | 新会话摘要至 stdout |
| `scripts/name-tab.py` | `PROTOCOL.md`、`member-start.py`、`start-scheduler.py` | `<编号\|-> <短标题>` | `0` 成功；非 0 失败 | 标签名至 stdout |
| `scripts/agy-scheduler-guard.py` | `install.sh`、`~/.gemini/config/hooks.json` | `pre-tool-use`、`stop`、`install-hooks` | `0` 放行或 JSON 响应；**`2` 硬拦截**（Hook 协议） | stdin JSON → stdout Hook 决策 JSON；异常必须 fail-open |
| `scripts/clean-tmp.py` | `PROTOCOL.md`、`gitlab-inbox.py` | `[repo] --days --no-worktrees --dry-run` | `0` 清理完成/dry-run；`1` 有删除失败 | 清理与卡点汇总至 stdout/stderr |
| `scripts/semantic-lint.py` | `PROTOCOL.md`、`dev-review-loop.py`、`skills/scoped-code-review` | `--repo --base --head --since-sha --cache-file --diff-file --threshold --json` | `0` 通过/无阻断；`1` 用法/错误；**`2` critical 阻断** | `--json` 输出结构化命中报告 |
| `scripts/wait-pipeline.py` | `PROTOCOL.md` | `--repo --host --project --pipeline --ref --sha --job --interval --timeout --max-net-errors --task --allow-manual --json` | `0` 成功；`1` 失败；`2` manual 未放行；`3` 超时；`4` 参数/网络错误 | `--json` 输出单行结果 JSON |
| `scripts/test-account.py` | `PROTOCOL.md`、`skills/real-browser-acceptance` | `claim`/`release`/`tag`/`pool`/`list` 及全套 flags | `0` 成功；`1` 错；**`3` 全部被占 (`EXIT_ALL_BUSY`)** | 账号脱敏输出（绝不打印明文密码） |
| `scripts/test-browser.py` | `skills/real-browser-acceptance` | `worktree --url --account --account-env --out --mode --space-id --space-name --clear-origin` | `0` 成功；`1` 失败 | stdout 单行 JSON（脱敏，绝不泄密码） |
| `scripts/test-record.py` + `hwf_record_helper.swift` | `skills/real-browser-acceptance` | `windows`/`start`/`stop`/`verify`/`_ego-worker` | `0` 成功；`1` 失败；`2` 参数错 | stdout 单行 JSON（`ok/stage/error/...`） |
| `scripts/test-evidence.py` | `PROTOCOL.md`、`skills/test-first-evidence` | `--restore --to --repo --out --case --phase [command...]` | 透传被测命令退出码；**`125` 证据工具自身错误** | 写 `run.json`/`source.json`/`output.log`/`dirty.tar` |
| `scripts/stop-test-services.py` | `PROTOCOL.md`、`wrapup.py`、`skills/real-browser-acceptance` | `[worktrees...] --repo --worktree --port --dry-run` | `0` 无残留；`1` 仍有残留 | 进程与端口明细至 stdout |
| `scripts/upload-media.py` | `PROTOCOL.md`、`skills/real-browser-acceptance` | `create`(`--repo --file --alt --max-mb`)、`check`(`--repo --url [urls...] --file`) | `0` 成功且 SHA-256 一致；`1` 失败；`2` 参数错 | stdout 单行 JSON（`ok/url/web_url/markdown/file_name/bytes/size_mb/sha256`） |
| `scripts/upload-html.py` | `retrospect.py`、`docs/team-mode.md` | 公共 `--config --base-url --upload-token --view-user --view-pass` + `create`/`check` | `0` 成功；`1` 失败；`2` 参数错 | stdout 单行 JSON（`ok/url/path/filename/bytes/sha256/readback_verified`） |
| `scripts/upload-snippet.py` | `protocol/communication.md` | `create`/`mark`/`check`（`--repo --file --title --description --id`） | `0` 成功；`1` 失败；`2` 参数错 | stdout 单行 JSON（`ok/id/web_url/file_name/sha256/visibility/title`） |
| `scripts/init-project.py` | `PROTOCOL.md`、`install.sh` | `repo --apply --smoke --test-branch` | `0` 成功；非 0 失败 | 检查/写入汇总至 stdout |
| `scripts/proactive.py` | `gitlab-inbox.py`、`docs/proactive.md` | `report`(`--no-open`)、`mark`(`id kind words...`)、`replay`(`rule --days`)、`tick` | `0` 成功；非 0 失败 | 报告路径/回放摘要至 stdout |
| `scripts/retrospect.py` | `gitlab-inbox.py`、`AGENTS.md` | `collect`(`--days`)、`run`(`--days --no-notify --no-apply-gates --open`)、`tick` | `0` 成功；非 0 失败 | 产物路径与摘要至 stdout |
| `scripts/role_config.py` | `install.sh`、`roles.yaml`、8 脚本导入 | `--home` + `show`/`sync`/`check` | `0` 校验/同步通过；非 0 失败 | 表格/同步摘要至 stdout |
| `scripts/jev_gates.py` | 9 脚本导入 | `stats`(`--days --json`)、`validate` | `0` 通过；非 0 失败 | 文本或 JSON 统计至 stdout |
| 纯被导入库（7 个） | 内部与测试导入 | `active_locks.py`, `gitlab_projects.py`, `herdr_runtime.py`, `jev_client.py`, `poll_backoff.py`, `secretary.py`, `task_intent.py` | — | 保留全部既有公开函数/类/异常名与签名 |

### 7.2 持久化文件格式与外部配置契约（前后向完全兼容）

1. **`$HWF_STATE_DIR/`（默认 `~/.hwf/state/`）**：
   - `gitlab-inbox.json`（键：`origins`, `forwarded`, `launched_at`, `closed_origins`, `bad_params_notified`, `followed`, `watched_issues`, `user_todo_watermark`, `user_assigned_since`, `subtasks`, `split_step_failures`, `scheduler_sessions`, `protocol_rev`, `followed_pruned_at`, `watched_pruned_at`, `last_reopen_poll`, `reopen_since`）
   - `feishu-bridge.json`（键：`threads`, `thread_ids`, `chats`, `group_chats`, `history_cursors`, `pending_intents`, `pending_images`, `recent_targets`, `help_sent`, `secretary` 嵌套结构）
   - `members.json`、`role-ledger.jsonl`、`split-plans.json`、`scheduler-claims.json`、`stalls.jsonl`
   - `active-loops/*.json` + `active-loops/cooldown/*.json`（活跃锁与 20 秒退出冷却协议）
   - `proactive.json`、`proactive-inputs.jsonl`、`proactive-observe.jsonl`、`proactive-marks.jsonl`、`proactive-replay.jsonl`
   - `jev-gates.jsonl`、`jev-gates-changelog.jsonl`、`test-accounts.json`、`test-account-meta.json`
   - `gitlab-inbox-events.log`、`feishu-bridge-events.log`、`agy-watch-guard-state.json`、`agy-watch-guard.log`、`watch-guard.log`
2. **`<repo>/.hwf/tmp/`**：
   - `INDEX.md`（标准 Markdown 表格，反引号包裹任务标识与调度者名，终态前缀 `done`/`delivered`/`closed`/`cancelled`）+ `INDEX.lock`
   - `<task>/STATE.md`（顶栏固定标记 `<!-- hwf:top 本段只由 task-record.py 改 -->` … `<!-- /hwf:top -->`，字段 `当前阶段`/`下一动作`/`待用户事项`/`通知模式`/`最近用户通知`）+ `STATE-history.md`
   - `<task>/progress.json` + `progress.lock`、`<task>/notes.jsonl`、`<task>/review-budget.json`、`<task>/loop-<tag>/run-NNN/summary.json` & `latest.json`、`<task>/semantic-lint-cache.json`、`<task>/brief.html`
3. **根目录配置与外部协议**：
   - `roles.yaml` + 本机 `roles.local.yaml`（换 `tool` 整条替换，同 `tool` 逐字段覆盖；热读生效；`herdr/config.yaml` 同步生成）
   - `jev-gates.json`（5 关卡 schema，`protected: true` 不可自动淘汰/调松）
   - `gitlab-inbox.config.json` + 本机 `gitlab-inbox.local.json`、`proactive-rules.md`
   - 评论隐藏类别标记 `<!-- hwf-kind:<todo|risk|answer|step-done|delivery-done|stage|record> -->` 与根 issue 进度区 `<!-- hwf:start -->` … `<!-- hwf:end -->`
   - 仓库 10 标签体系（类型：`需求`/`子任务`/`备忘`；进度 6 标签 `状态:*`；开关 `herdr-auto`）

### 7.3 全部 32 个环境变量契约（必须 100% 保持原语义与优先级）

- **全局与状态隔离**：`HWF_HOME`, `HWF_STATE_DIR`, `HWF_ROLES_CONFIG`, `HWF_GLOBAL_CONFIG`, `HWF_WORKTREE_ROOT`
- **Herdr / 终端运行时与子进程隔离**：`HC_BIN`, `HC_SESSION`, `HC_TERMINAL_ID`, `HERDR_BIN`, `HERDR_DISCOVERY_BIN`, `HERDR_APP_BIN`, `HERDR_APP_DISABLE`, `PATH`, `PROMPT`, `AGENTS_MEMORY_QUIET`（`herdr_runtime.py:29`、`role_config.py:687` 注入子进程抑制记忆检查钩子）, `GIT_TERMINAL_PROMPT`（`gitlab_projects.py:423` 置 `"0"` 禁非交互 `git clone` 弹密码）
- **Agent 会话目录**：`AGY_CONFIG_DIR`, `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `OMP_AGENT_DIR`
- **外部凭据与服务**：`HWF_GITLAB_USER_TOKEN`, `GITLAB_TOKEN`, `TYPESAFE_API_KEY`, `HWF_HTML_REPORT_BASE_URL`, `HWF_HTML_REPORT_UPLOAD_TOKEN`, `HWF_HTML_REPORT_VIEW_USER`, `HWF_HTML_REPORT_VIEW_PASS`
- **测试工具**：`HWF_TEST_ACCOUNT`, `HWF_TEST_PASSWORD`, `HWF_TEST_ACCOUNTS_FILE`, `HWF_TEST_CREDENTIAL_FILE`, `CHROME_PATH`（`test-browser.py:325,337` 覆盖本机 Chrome 可执行路径）

### 7.4 既有 39 个单测的 `patch.object` 模块接缝保护清单（全量 20 个含打桩测试文件，严禁破坏）

Phase 2 施工时必须保证以下模块级属性/别名及实例方法继续作为调用链的真实绑定点（逐一核自全部 39 个 `tests/test_*.py`）：
- `herdr_runtime` (`HR`)：`get_terminal`, `read_screen`, `subprocess.run`, `time.monotonic`, `time.sleep`, `start_terminal`, `close_terminal`, `list_agents`, `list_terminals`, `app_tab_labels`, `set_labels`, `wait_until_ready`, `send_text`, `rename_tab`, `persist_session_label`, `find_space_for_scheduler`, `new_tab_id`, `HC_NOT_FOUND_EXIT`, `TEAM_TERMINAL_ENV`
- `gitlab_projects` (`GP`)：`batch_issues`, `run_glab_api`, `canon_issue_url`, `parse_issue_url`, `parse_remote`
- `role_config` (`RC`)：`HWF_HOME`, `resolve_team_role`, `resolve_service_role`, `build_headless_command`, `parse_headless_output`, `clear_cache`
- `jev_client` (`JC`)：`HWF_HOME`, `default_client`, `shutil.which`；`jev_gates` (`JG`)：`subprocess.run`, `_default_verify_suite`
- `wrapup` (`WR` / `CLEAN._WR` / `MR._WR` / `TR._WR`)：`git`, `glab_api`, `list_terminals`, `list_agents`, `app_tab_labels`, `get_terminal`, `close_terminal`, `list_worktrees`, `saved_ref`, `unsaved_reason`, `CLOSE_WAIT_S`
- `find-scheduler` (`DISCOVERY` / `fs`)：`CLAIMS_PATH`, `INBOX_STATE`, `HWF_HOME`, `open_origin_tasks`, `HR.subprocess.run`
- `gitlab-inbox` (`INBOX` / `inbox`)：模块级 `HWF_HOME`, `STATE_PATH`, `GP.batch_issues`, `RC.resolve_team_role`, `_FIND_SCHEDULER`, `find_scheduler_module`, `time.time`；`Inbox` 实例级可打桩方法 `maybe_clean_tmp`, `notify_protocol_change`, `orchestrate_split_plans`, `poll_api`, `poll_followed`, `poll_origins`, `poll_user_items`, `prune_closed_watched`, `track_reopened`
- `proactive` (`Scout`)：实例级 `self.scout.run`
- `start-scheduler` (`START`)：`resolve_scheduler_launch` 以及 `START.HR.{close_terminal, find_space_for_scheduler, list_agents, new_tab_id, rename_tab, send_text, start_terminal, wait_until_ready}`
- `member-start` (`MS`)：`_RC.HWF_HOME`, `HR.*`, `main_repo`；`member-wait` (`MW`)：`HR.*`, `STATE_DIR`, `ntfy`, `wait`；`member-settle` (`SETTLE`)：`HR.*`, `_connect_sqlite_ro`, `time.sleep`
- `task-record` (`TR`)：`_WR.glab_api`, `delivery_review_approval_problems`, `independence_problems`, `note_content_guard_problems`
- `test-browser` (`TB`)：`subprocess.run`；`wait-pipeline` (`WP`)：`wait_for_pipeline`
- `stop-test-services` (`STS`)：`cwds`, `listening`, `process_table`, `registered_port`, `select`；`agy-scheduler-guard` (`GUARD`)：`_self_scheduler_name`；`reset-session` (`RESET`)：`HR.*`, `agent`, `screen_text`, `_agy_db_snapshot`；`semantic-lint` (`SL`)：`CHUNK_DIFF_CHARS`, `JC.default_client`

### 7.5 Wave 2 跨组动态导入接口冻结表（防止并行施工改名互踩）

尽管 Wave 2 三个组（`G2-InboxTask`、`G3-FeishuAI`、`G4-DevTest`）的文件所有权 100% 互斥，但运行时存在以下 **7 条跨组 `importlib` 动态导入耦合**。各提供方组在重构时**必须原样冻结**以下符号签名与语义（底层实现可自由委托 `hwf_core/`，但模块表面契约绝不得改名或删除）：

| # | 调用方（组） | 被导入方（组） | 必须冻结的符号与语义 | Wave 2 演进策略 |
| ---: | --- | --- | --- | --- |
| 1 | `member-release.py` (`G4`) | `wrapup.py` (`G2`) | `_WR.{get_terminal, current_scheduler, close_members, list_agents, list_terminals, forget, pick_members, CLOSE_WAIT_S}` 以及两跳属性 `_WR._MS.read_registry`、`_WR._FS.NAME_PREFIX` | **冻结保留**：`wrapup.py` 维持 `_MS`/`_FS` 绑定及上述导出（同时满足 `test_member_release.py` 对 `MR._WR.*` 的打桩） |
| 2 | `wrapup.py` (`G2`) | `member-start.py` (`G4`) | `_MS.{read_registry, registry_path}` | **冻结保留**：`member-start.py` 继续导出 `read_registry` / `registry_path`（底层委托 `hwf_core.io`） |
| 3 | `gitlab-inbox.py` (`G2`) | `proactive.py` (`G3`) | `RULES_PATH`、`Scout(config)`、`Scout.tick_in_background()`、`Scout._thread`（`gitlab-inbox.py:4192` `scout_busy()` 直接读取） | **冻结保留**：`G3` 不得改名 `RULES_PATH` / `Scout._thread` / `tick_in_background` |
| 4 | `gitlab-inbox.py` (`G2`) | `retrospect.py` (`G3`) | `Retrospect(config)`、`Retrospect.tick_in_background()`、`Retrospect._thread`（同上供 `scout_busy()` 判活） | **冻结保留**：`G3` 不得改名 `Retrospect._thread` / `tick_in_background` |
| 5 | `member-wait.py` (`G4`) | `task-record.py` (`G2`) | `tr.{state_path, read_top, state_set, NOW_LIMIT}`（`member-wait.py:217-226`） | **冻结保留**：`G2` 在 `task-record.py` 继续导出此 4 符号（`state_path`/`read_top` 可透传 `hwf_core.state_docs`，`state_set` 保留阶段标签联动语义） |
| 6 | `secretary.py` (`G3`) | `find-scheduler.py` (`G2`) | `find_scheduler().TERMINAL_STATUS` | **双保兼容**：`hwf_core.state_docs.TERMINAL_STATUS` 为唯一真相源；`find-scheduler.py` 继续重导出 `TERMINAL_STATUS`，`G3` 可直调 `state_docs.TERMINAL_STATUS` |
| 7 | `start-scheduler.py` / `test-account.py` (`G4`) | `find-scheduler.py` (`G2`) | `_FS.{claim_pane, release_claim, read_index}`（及 `CLAIMS_PATH` 隔离语义） | **冻结保留 + 选择性直调**：`G2` 在 `find-scheduler.py` 冻结此 3 符号（底层委托 `hwf_core.state_docs` 与 `hwf_core.io.locked_json`）；`test-account.py` 可直接改调 `hwf_core.state_docs.read_index`，`start-scheduler.py` 的占座读写继续走 `find-scheduler.py` 以兼容 `DISCOVERY.CLAIMS_PATH` 测试打桩 |

> 附：组内动态导入由各组内部自洽维护（`G2` 内 `task-record`/`clean-tmp` → `wrapup`/`find-scheduler`；`G3` 内 `feishu-bridge` → `secretary`；`G4` 内 `member-start` → `start-scheduler`/`name-tab`，而 `upload-media`/`upload-snippet` → `init-project` 已在 `G4` 计划中直接改为 `gitlab_projects.parse_remote()` 彻底解耦）。

### 7.6 历史生产硬坑不可回退清单（10 条铁律级护栏）

1. **`agy /clear` 防双调度脑裂**：`active_locks` 活跃锁 + 20 秒退出冷却期 + `ps` 进程表兜底 + `agy` 底部后台任务托盘检测，在 `gitlab-inbox.py` 与 `reset-session.py` 双入口生效。
2. **严禁恢复 4h 墙钟过夜清脑**：`auto_clear_long_schedulers` 仅按真实工作负载（turns / dispatches / session size）且强制维持 `needs_real_activity=True` 防自激循环。
3. **Jev 外部接口 3 条硬约束**：图片单边严格归一化到 `[280, 1568]` px 并拒 APNG；`proactive.py` Jev 初筛仅传 `when_to_trigger` 不塞行动边界；`semantic-lint.py` 必须按 `scope`/`added_only` 代码层裁剪并按文件分片。
4. **Herdr Desktop / `hc` 平台限制**：`hc connect` 失败可返回退出码 0 须读 JSON `error.data.kind`；传入绝对可执行路径；隔离 `HC_SESSION` 跳过桌面 IPC 且桌面调用有超时；连续清脑传 `ignore_label=True` 跳过旧 `hwf.session`。
5. **飞书桥引用与 404 隔离**：引用原文须核对原生消息详情；白名单外普通群 @ 仅原消息在话题内才回话题；GitLab 删除单 404 必须单条隔离并移出轮询队列；首次 relay 保留正确水位。
6. **秘书代答边界**：能查记录的现状可答，判断/授权/指令一律转交；含糊「允许」唯一待答可转交、多单待答必澄清；Jev 快转不替未点名用户猜对象。
7. **`roles.local.yaml` 热读合并优先级**：换 `tool` 整条替换，同 `tool` 逐字段覆盖；入库 `herdr/config.yaml` 不混入本机覆盖。
8. **`main` MR 永不自动合并 + autoclose 毒丸拦截**：`task-record.py` `preflight` / `note` 继续拦截 `closes_issues` 非空 MR 与手拼旧式 `/<group>/<project>/uploads/...` 链接。
9. **交付四道硬门槛**：常规/复杂验收卡、角色独立性（作者≠审者≠真机验者，含父子跨单联查）、终版 HEAD 过审硬核验、同版本防重复 `delivery-done`、`dev-review-loop` 连续打回 2 轮熔断与 `--arch-ruling`/`--user-ruling` 解锁。
10. **worktree 与测试服务安全清理**：`wrapup.py`/`clean-tmp.py` 严禁删除有未保存改动或活跃窗格占用的 worktree；`stop-test-services.py` 严禁误杀编码 Agent、Herdr 自身及调用链祖先进程。

---

## 8. Phase 2 零文件冲突并行施工切分方案

### 8.1 波次依赖与零冲突文件所有权矩阵

为避免多 Agent 同时编辑底座与上层脚本引发合并冲突，Phase 2 按 **Wave 1（底座冻结）→ Wave 2（3 路完全并行、零文件交集）→ Wave 3（可选测试夹具瘦身 + 文档同步）** 执行：

| 波次 | 施工组 | 独占所有权文件（严格零交集） | 禁止触碰路径 | 基线 → 目标（物理 / SLOC去doc） | 组内预计降幅 | 必过验证命令 |
| --- | --- | --- | --- | ---: | ---: | --- |
| **Wave 1**（先冻结接口） | **`G1-Core`**（底座与 7 共享库） | **新建** `scripts/hwf_core/{__init__,io,proc,state_docs,html_page,cli}.py`；**修改** `scripts/{role_config,herdr_runtime,gitlab_projects,active_locks,poll_backoff,jev_gates,jev_client}.py` | 其余 31 个脚本、`omp-extensions/`、`tests/`、`docs/` | `5,195 → 3,640`<br>`4,387 → 2,988` | **`-29.9%`**<br>（含新增 1,220L 底座 + 性能引擎 + 底座不变量修复） | `python3 -m unittest discover -s tests -p 'test_*.py'` + `tests/property/` + `benchmarks/bench_suite.py` + `verification/run_all.py --filter INV-LOCK-01,INV-GATE-07,INV-CFG-01` |
| **Wave 2**（并行路 1） | **`G2-InboxTask`**（收件箱/任务/锁/守卫） | `scripts/{gitlab-inbox,task-record,wrapup,clean-tmp,find-scheduler,agy-scheduler-guard}.py`（6 文件）+ 定向修 `omp-extensions/hwf-scheduler-record-guard.ts` L58（`INV-GUARD-02`） | `hwf_core/`、7 共享库、`G3`/`G4` 文件、`tests/` | `10,386 → 4,500`<br>`8,860 → 3,749` | **`-56.7%`** | `test_gitlab_inbox`, `test_task_record`, `test_wrapup`, `test_clean_tmp`, `test_scheduler_discovery`, `test_agy_scheduler_guard`, `test_watch_guard` + 属性测试 + 对应 `ce_inv_*` 清零验证 |
| **Wave 2**（并行路 2） | **`G3-FeishuAI`**（飞书/秘书/主动/复盘） | `scripts/{feishu-bridge,secretary,task_intent,proactive,retrospect}.py`（5 文件）；**注**：根治 `INV-BRIDGE-01` 须同步更新 `tests/test_feishu_bridge.py:214` 与 `tests/test_batch_relay.py:110` 2 处旧夹具（见第 8.2 节） | `hwf_core/`、7 共享库、`G2`/`G4` 文件、其余 `tests/` | `9,264 → 3,880`<br>`8,259 → 3,290` | **`-58.1%`** | `test_feishu_bridge`, `test_feishu_recovery`, `test_secretary`, `test_task_intent`, `test_batch_intent`, `test_batch_relay`, `test_natural_task_entry`, `test_proactive`, `test_retrospect` + 属性测试 + `INV-BRIDGE-01/02` 清零验证 |
| **Wave 2**（并行路 3） | **`G4-DevTest`**（闭环/成员/测试/上传工具） | `scripts/{dev-review-loop,member-settle,member-start,member-wait,member-release,start-scheduler,reset-session,name-tab,semantic-lint,wait-pipeline,test-record,test-account,test-browser,stop-test-services,test-evidence,upload-media,upload-html,upload-snippet,init-project}.py` + `scripts/hwf_record_helper.swift`（20 文件） | `hwf_core/`、7 共享库、`G2`/`G3` 文件、`tests/` | `9,818 → 4,859`<br>`8,271 → 4,008` | **`-50.5%`** | 对应 19 个单测文件 + 属性测试 + `INV-GATE-05/06/08`/`INV-CFG-02`/`INV-LOCK-02` 清零验证 |
| **Wave 3**（收尾可选） | **`G5-TestFixtures`**（测试夹具与文档） | **新建** `tests/_fixtures.py`；精简既有 `tests/test_*.py`（零减用例/断言，增补真实 4 列 + `<!-- hwf:top -->` 等不变量回归用例）；同步核对 `README.md` 与 `docs/` | `scripts/`、`tests/property/` | `tests/`: `23,206 → ~16,200` | **`~-30%`** | 全量 868+ 单测 + 全量 `tests/property/` + `verification/` 回归 + 空白 `HOME` 零污染复核 |

> **Wave 2 并行施工前置铁律**：`G2`/`G3`/`G4` 三组并行开工前必须共同遵守第 **7.4 节 `patch.object` 接缝清单**与第 **7.5 节 7 条跨组动态导入接口冻结表**，任一组不得私自改名、删减跨组冻结符号；每组完成自身修改后，须在合流前跑通本组验证命令及全量 868 单测。

### 8.2 与 `perf` / `bugprop` / `formal` 的 Phase 2 协同接口

- **与 `perf` 协同（已逐项核对 `docs/refactor-v2/perf-plan.md` 六大支柱与 5 条接口防踩坑护栏）**：
  - 预算核算：六大支柱全量并入 `G1-Core`（`hwf_core` +130L、`gitlab_projects` +20L）与 `G4-DevTest`（`member-settle` +35L）仅净增 **~185 物理行 / ~160 去doc SLOC**；再叠加下述 `formal` 全部 25 条反例根治净增（**`+274` 物理 / `+244` 含doc / `+222` 去doc**）后，`scripts/*.py` 预计 `16,429` 物理（`-51.76%`）/ `13,630` 去doc SLOC（`-53.36%`），`scripts/` 全目录预计 `16,879` 物理（`-51.31%`）/ `14,035` 去doc SLOC（`-52.87%`），全部 6 条 ≥50% 硬红线仍保留 **`+452` 至 `+983` 行安全裕量**。
  - **5 条强制接口协同护栏（Phase 2 避免性能优化撞破既有 868 单测）**：
    1. **PEP 562 `__getattr__` 懒加载兼容私有模块句柄**：`task-record.py`（`_WR`/`_FS`/`_JC`/`_JG`）、`secretary.py`（`_AL`/`_JC`/`_JG`）、`clean-tmp.py`（`_WR`/`DISCOVERY`）、`member-release.py`（`_WR`）、`member-start.py`（`_RC`）实施懒加载降冷启动时，必须用模块级 `__getattr__(name)` 按需加载并写入 `globals()`，既保证 CLI 冷路径零导入重模块，又保证测试 `patch.object(TR._WR, "glab_api")` 等 100% 命中同一单实例。
    2. **`BoundedListIndex` 保持 `state` 底层为原生 `list`**：`state["seen"]` / `state["posted_notes"]` / `state["forwarded"]` / `state["judged"]` 必须保持原生 `list`（保证 `json.dumps(state)` 与单测 `assertEqual`/`assertIn` 零破坏），由宿主对象持有镜像 `BoundedListIndex` 做 `O(1)` 判重与容量裁剪（检测到外部直接修改底层 `list` 长度/引用时自动同步重建）。
    3. **写路径主动失效缓存 + `jev-gates.json` 保留人类可读缩进**：`atomic_write_json` / `index_add` / `index_set` / `write_state_top` 落盘后主动刷新/失效 `JsonMtimeCache` 与 `IndexStore` 对应键（不单纯依赖同纳秒 mtime 变化），`role_config.clear_cache()` 联动清理相关缓存；运行态状态文件（`gitlab-inbox.json`、`feishu-bridge.json`、`proactive.json`）用紧凑 `separators=(",",":")`，入库配置文件 `jev-gates.json` 必须保持 `indent=2`；凡有外部不可逆副作用（发消息/评 issue/建单/推进水位）仍须即时原子落盘。
    4. **`herdr_runtime.list_terminals` 并发 `hc get` 严守测试线程安全与真实 `hc ls` 边界**：真实 `hc ls --json` 不含 `labels`/`foreground`/`created_ms`/`reported`，调用方不需要详情时显式传 `detailed=False` 避免 N+1；确实需要 `detailed=True` 时，仅当 `run is subprocess.run`（未被 `unittest.mock` 替换）且待补齐终端 `>= 2` 才启用有界 `ThreadPoolExecutor`，注入自定义 `runner` 或被 mock 时自动走确定性顺序循环（防顺序响应迭代器错乱）。
    5. **`Inbox.owner_info` / `Secretary.owner` 进程内直调兼容打桩**：仅当使用真实子进程执行器（`self.run is subprocess.run` 且未覆写 `find-scheduler` 拦截桩）时直调进程内 `find_scheduler_module().owner_of(...)` 并复用当轮 `agents` 快照；测试覆写 `self.run` 时自动保持既有兼容路径。
- **与 `bugprop` 协同（已全量对齐 `docs/refactor-v2/bug-property-matrix.md` 93 条属性测试与 8 个基线残余 `FOUND-BUG`）**：
  - 每一波次合入前必须 100% 跑通既有 868 单测 + `tests/property/` 全套 97 用例，并随修复将 8 个 `XFAIL/FOUND-BUG` 全部清零转绿（预算净增 **`0` 行**，4 个新增非 `dict` JSON 崩溃统一由 `hwf_core.io.read_json_dict(path, *, strict=False)` / `locked_json(path, *, strict=False)` 在底座一网打尽，其余 4 个与 `formal`/`slimmer` 发现完全交叉印证）：
    - **4 个新增非 `dict` JSON 崩溃（统一底座根治，0 净增、0 单测冲突）**：
      1. `FOUND-BUG-01`（`find-scheduler.py:238-242` `claims_locked()`）→ **Wave 1 `G1-Core` `hwf_core/io.py` + Wave 2 `G2-InboxTask` `find-scheduler.py`**：调用 `locked_json(..., strict=False)`（损坏/非 `dict` 静默恢复 `{}`）并在清理过期占座时护住 `float(at)` 防 `ValueError`/`TypeError`。
      2. `FOUND-BUG-02`（`task-record.py:1581-1588` `split_plan()`）→ **Wave 1 `G1-Core` `hwf_core/state_docs.py` + Wave 2 `G2-InboxTask` `task-record.py`**：读既有 `progress.json` 改调 `io.read_json_dict(..., strict=False)`，损坏/非 `dict` 安全恢复为空字典。
      3. `FOUND-BUG-03`（`test-account.py:342-347` `claims_locked()`）→ **Wave 1 `G1-Core` `hwf_core/io.py` + Wave 2 `G4-DevTest` `test-account.py`**：调用 `locked_json(..., strict=True)`，对损坏或非 `dict` JSON（如 `[]`/`null`/`123`）严格 **fail-closed 抛出受控 `RuntimeError`**（严禁静默清空账号占座锁致测试撞号）。
      4. `FOUND-BUG-05`（`member-wait.py:122-126` `remember()`）→ **Wave 1 `G1-Core` `hwf_core/io.py` + Wave 2 `G4-DevTest` `member-wait.py`**：读状态文件改调 `io.read_json_dict(..., strict=False)`，非 `dict` 安全恢复。
    - **4 个交叉印证残余 Bug（已完全并入下方 `formal` 与 HTML 底座映射）**：
      5. `FOUND-BUG-04` ↔ `INV-TASK-04`（`gitlab-inbox.py:3333-3345`，Wave 2 `G2`：`_step_merged_in_gitlab()` 补 `(?!\d)` 尾边界）。
      6. `FOUND-BUG-06` ↔ `INV-LOCK-01`（`active_locks.py:243`，Wave 1 `G1`：`has_live_active_lock()` 将 `int(pid)` 收入 `try/except`）。
      7. `FOUND-BUG-07` ↔ `INV-GUARD-01` & 首轮体检（`agy-scheduler-guard.py`，Wave 1 `G1` + Wave 2 `G2`：三重格式断层收口至 `hwf_core/state_docs.py`）。
      8. `FOUND-BUG-08` ↔ 首轮体检浅色 HTML 铁律（`proactive.py:1677` & `task-record.py:3070`，Wave 1 `G1` `hwf_core/html_page.py` + Wave 2 `G2`/`G3` 移除 `prefers-color-scheme: dark`）。
- **与 `formal` 协同（已全量对齐 `docs/refactor-v2/invariants-report.md` 全部 25 条实码反例：P0=7 / P1=15 / P2=3）**：
  - **预算净影响**：25 条反例全部根治合计仅净增 **`+274` 物理行 / `+244` SLOC(含doc) / `+222` SLOC(去doc)**（分布：`G1-Core +70L`、`G2-InboxTask +110L`、`G3-FeishuAI +15L`、`G4-DevTest +79L`），已全额并入第 1.1 节、第 4.2 节、表 5 与表 8.1 预算，**全部 6 条 ≥50% 硬红线无突破风险**。
  - **既有 868 单测冲突审计总览**：
    - **唯一 1 条需同步修改旧单测夹具的真实语义冲突（`INV-BRIDGE-01`，共 2 处）**：① `tests/test_feishu_bridge.py:213-214,548-613` 的 `setUp()` 未配 `bot_app_id` 却发 `cli_abc`（强依赖旧的危险泛匹配 `startswith("cli_")`），根治时须在 `L214` 补配 `"bot_app_id": "cli_abc"` 并增补拒劫持他家机器人用例；② `tests/test_batch_relay.py:108-124` 借用 `issues[488]["state"] = "closed"` 模拟可重试的「部分失败」，若按 `INV-BRIDGE-01` 将 `closed` 置终态 `skipped_closed`，须同步把 `L110` 改用临时 500 失败模拟断点续传，并另增「已关闭工单标 `skipped_closed` 自动释放 `pending_intents`」单测。
    - **1 处命名约定双模兼容点（`INV-PARSE-02`）**：`find-scheduler.task_id_for()` 升级为可逆单射编码（`/` → `--`，原段含 `--` 再附短指纹）消除跨项目碰撞；同时 `owner_of()` / `open_origin_tasks()` 优先按 `STATE.md` 规范化 `issue_url` 主外键与新单射 ID 匹配，无冲突 `issue_url` 时向下兼容 `legacy_task_id_for()`，保住 `tests/test_scheduler_discovery.py:368-420`（8 个 `OwnerTests`）与线上存量目录不失联；`task-record.py:normalize_task_id()` 在 Wave 2 维持原行为以保 `tests/test_task_record.py:132-145` 不炸（如需连同目录命名规范一并迁移，归 Wave 3 同步更新测试与 `PROTOCOL.md`）。
    - **1 处外部契约边界守卫（`INV-PARSE-01`）**：不采纳「把 `INDEX.md` 改为 SQLite/JSON 派生单向只读视图」的激进建议（第 7.2 节外部契约与 `omp-extensions/*.ts` 直接读写 `INDEX.md`）；改为在 `hwf_core.state_docs` 用 `sanitize_cell()` 清洗全部 5 种 Unicode 行分隔符 + 严格按 `\n` 切行 + `INDEX.lock` 持锁读写，100% 根治反例且零契约破坏。
    - **其余 23 条反例零改单测兼容**：通过下表逐条列明的精准兼容对策，Wave 1 / Wave 2 不动其余 37 个测试文件即可保持全绿并清零反例。

#### 8.2.1 25 条隐式不变量反例 → Wave 1 / Wave 2 根治映射与单测兼容表

| # | 反例编号 | 级别 | 归属波次 / 组 | 修复文件 | 核心根治落点 | 既有 868 单测冲突核查与兼容对策 | 净增物理/去doc |
| ---: | --- | :---: | --- | --- | --- | --- | ---: |
| 1 | `INV-GATE-01` | **P0** | Wave 2 `G2` + `G4` | `task-record.py`、`member-start.py` | 台账写 `ts`；独立性校验须存在晚于最新 `dev` 的 `code-review`（或显式带审定 SHA 的 `arch` 评审）；统一 `_collect_review_approvals()` 对存在代码提交却零评审产物 **fail-closed 拦下** | **需兼容**：`test_task_record.py:584-589,1794-1802` 台账无 `ts` 且 `L588` 非 git 仓无提交 → 双缺 `ts` 时按台账行序验 `code-review` 在 `dev` 后且拒 `arch` 充数；仅在 `tip_commits` 非空时拦零评审产物 | `+12 / +10` |
| 2 | `INV-GUARD-01` | **P0** | Wave 1 `G1` + Wave 2 `G2` | `hwf_core/state_docs.py`、`agy-scheduler-guard.py` | 删 `agy` 手写解析器并全委托 `state_docs`；`IndexStore` 双兼容 4 列真实行（拆 `` `sched` / `pane` `` 首段）与 5 列旧行；`read_state_top(..., allow_legacy_agy_marker=True)` | **需兼容**：`test_agy_scheduler_guard.py:146-173` 硬编码 5 列旧表 + `<!-- hwf-state-top -->` → 双格式兼容保 Wave 2 全绿，Wave 3 补 4 列 + `<!-- hwf:top -->` 回归用例 | `0 / 0`（已含底座） |
| 3 | `INV-CLEAN-01` | **P0** | Wave 2 `G2` + `G4` | `wrapup.py`、`member-start.py` | `_explicitly_listed_in_state` 改路径 token 边界正则（禁止后缀接 `[A-Za-z0-9_-]`）；`task_worktrees` 排除本仓 `INDEX.md` 其他活跃任务；`member-start` 写 `.hwf-owner.json` 优先判归属 | **零冲突**：`test_wrapup.py` 无 `.hwf-owner.json` 时自动走严格边界回退路径 | `+18 / +15` |
| 4 | `INV-TASK-01` | **P0** | Wave 1 `G1` + Wave 2 `G2` | `hwf_core/state_docs.py`、`task-record.py`、`gitlab-inbox.py` | `state_docs.normalize_step_commits()` 统一归一化 `list[{"project","sha"}]`（兼容历史纯 SHA 字符串），两端共享读取 | **零冲突**：双兼容 `dict` 与 `str`，既有 `test_task_record` / `test_gitlab_inbox` 全绿 | `+8 / +7` |
| 5 | `INV-LOCK-01` | **P0** | Wave 1 `G1` | `active_locks.py`、`hwf_core/proc.py` | `cleanup()` 改为**先写 cooldown 再 unlink**；锁记 `proc_start` 且判 `proc_start <= started_at + 5s` 识破 PID 复用；`int(pid)` 进 `try/except`；`shlex` 扫命令行任意 `member-wait.py`（排除 `echo`/`sh -c`） | **需兼容**：`test_active_locks.py:45-100` 测当前进程锁与 `echo`/`sh -c` 反例 → `proc_start <= started_at + 5s` 允许先启进程后加锁（仅拒锁后重启复用 PID），并保留 `echo`/`sh -c` 过滤 | `+16 / +14` |
| 6 | `INV-LOCK-02` | **P0** | Wave 1 `G1` + Wave 2 `G2`/`G4` | `hwf_core/io.py`、`wrapup.py`、`task-record.py`、`gitlab-inbox.py`、`member-start.py`、`reset-session.py` | `atomic_write_*` 全走 `NamedTemporaryFile` 唯一临时名；`write_index_status` 走 `INDEX.lock`、`STATE.md` 走 `STATE.lock`、`members.json` 走 `locked_json`；`gitlab-inbox.main()` 加进程级 `inbox.lock`；`_reset_agy` 改读目标 pane 进程 `lsof` / `agent_session`，禁全局 diff `*.db` | **需兼容**：`test_agy_scheduler_guard.py:206-238` 打桩 `RESET._agy_db_snapshot` 且仅断言 `out.startswith("agy-cleared:")` → 保留 `_agy_db_snapshot` 模块符号防打桩报 `AttributeError`，真实运行绝不认无关窗格新建 DB | `+22 / +18` |
| 7 | `INV-PARSE-01` | **P0** | Wave 1 `G1` + Wave 2 `G2` | `hwf_core/state_docs.py`（`task-record`/`find-scheduler`/`wrapup` 复用） | `sanitize_cell()` 用 `re.sub(r"[\r\n\x0b\x0c\x1c-\x1f\x85\u2028\u2029]+", " ", ...)` 清除全部行界符；`read_index` 严格按 `\n` 切行；保留 `INDEX.md` 为直接事实源 | **零冲突** | `+3 / +2` |
| 8 | `INV-TASK-02` | **P1** | Wave 1 `G1` + Wave 2 `G2` | `hwf_core/state_docs.py`、`task-record.py`、`gitlab-inbox.py` | 唯一 `STEP_STATUS_MAP` 状态枚举映射，`render_steps()` 合法接纳 `"已完成"`（归一为 `done`） | **需兼容**：`test_task_record.py:1393,1451,1464` 显式断言 `status == "已完成"` → 保留输出文案 `"已完成"` 并纳入合法枚举即可零冲突根治 | `0 / 0`（已含底座） |
| 9 | `INV-TASK-03` | **P1** | Wave 1 `G1` + Wave 2 `G2` | `hwf_core/state_docs.py`、`task-record.py`、`gitlab-inbox.py` | `progress.json` 引入单调 `rev` 与 `step_id`；`progress()` 锁外 API 后二次加锁重读磁盘按 `step_id`/`child` 合并再落盘；`_save_progress_plan(kind="mark_done")` 有 `child` 时禁标题模糊回退 | **零冲突**：核查 `test_task_record.py` 均为按字段断言（无整 dict 严格比对），新增 `rev` 无破坏 | `+14 / +12` |
| 10 | `INV-TASK-04` | **P1** | Wave 2 `G2` | `gitlab-inbox.py` | `_step_merged_in_gitlab()` 改用带边界正则 `(?:^|[^A-Za-z0-9])(?:release|issue|subtask|child)-{cid}(?!\d)` | **零冲突** | `0 / 0` |
| 11 | `INV-INBOX-01` | **P1** | Wave 2 `G2` | `gitlab-inbox.py` | `poll_user_items()` 满页（`len(rows) >= per_page`）翻页直至遇 `id <= watermark` 或空页后再统一推进水位；`poll_followed_issue()` 用复合指纹 `(updated_at, user_notes_count)` + 稳定期守卫 `self.now() - parse_iso_ts(updated_at) > 2.0`（服务端时钟领先或 2s 内绝不短路） | **需兼容**：`test_gitlab_inbox.py:533` 断言未满页只发 1 请求；`L539-551` 传 9 天前无 `user_notes_count` 的旧时间期望短路 → 满页才翻页 + `now - updated_ts > 2.0` 完美兼顾单测与同秒/未来时钟反例 | `+16 / +14` |
| 12 | `INV-BRIDGE-01` | **P1** | Wave 2 `G3`（含 2 处测试同步） | `feishu-bridge.py` + 同步 `test_feishu_bridge.py:214`、`test_batch_relay.py:110` | `is_bot_mention()` 严格比对 `bot_open_id` 与本机 `bot_app_id`/`app_id`（移除 `startswith("cli_")`）；附件上传改为 `pending["contexts"][project]` 按仓分桶缓存；`error == "closed"` 置终态 `skipped_closed` | **真实语义冲突（须同步改 2 处旧测试）**：① `test_feishu_bridge.py:214` 补 `"bot_app_id": "cli_abc"`；② `test_batch_relay.py:110` 改用临时 500 模拟可重试部分失败，并另增闭单跳过单测 | `+12 / +10` |
| 13 | `INV-GUARD-02` | **P1** | Wave 2 `G2` | `agy-scheduler-guard.py`、`omp-extensions/hwf-scheduler-record-guard.ts` | 双端删子串 `in cmd` / `command.includes(...)` 绕过；拆解 Shell 命令段（剥 `#` 注释与 `&&`/`||`/`;`/`|`），仅放行主程序确为 `python3 .../task-record.py|wrapup.py` 的合法命令段 | **零冲突**：`test_agy_scheduler_guard.py:71` 与 `test_watch_guard.py:70-115` 全绿（`.ts` 不计入 `scripts/`） | `+16 / +14` |
| 14 | `INV-GATE-02` | **P1** | Wave 1 `G1` + Wave 2 `G2`/`G4` | `hwf_core/state_docs.py`、`task-record.py`、`member-start.py` | 写台账强制补 `repo`/`project`/`issue_url`；读台账凡带上述定位字段者严格按三元组隔离；空台账时 `_has_trusted_manual_reviewer()` **fail-closed 返回 `False`** | **需兼容**：`test_task_record.py:565-622,1782-1796` 旧台账仅写 `{"issue": "#47", ...}` 缺定位字段 → 仅对完全缺省 `repo`/`project`/`issue_url`/`task` 的历史极简记录回退裸 `#iid` 匹配，带任一字段者严格隔离 | `+10 / +8` |
| 15 | `INV-GATE-03` | **P1** | Wave 1 `G1` + Wave 2 `G2` | `hwf_core/state_docs.py`、`task-record.py` | `STATE.md` 顶栏新增显式 `流程模式` 枚举；回退文本匹配时**严格先判 `_UPGRADED_TO_STANDARD_RE`**，整子句扫描否定词（破 8 字符限制），并收紧 `DEBUG_ONLY_MODE_RE` 仅匹配流程模式声明行（拒绝业务功能描述） | **需兼容**：`test_task_record.py:591-622,1804-1830` 测 `当前阶段`/`交付路径`/`当前模式：debug 模式`（含 `allow_tiny=False`）→ 显式字段优先 + 精准收紧回退，100% 兼容全部用例并清零 3 项反例 | `+8 / +6` |
| 16 | `INV-GATE-04` | **P1** | Wave 2 `G2` | `task-record.py` | `_release_tip_commits()` 移除 `-n 1`，取 `rev-list --no-merges base..release` 全部提交并核验每个提交均被已批准提交的祖先集/tree diff 完整覆盖 | **零冲突**：`test_task_record.py:1735-1802` 中 `c2` 覆盖祖先 `c1` | `+8 / +6` |
| 17 | `INV-GATE-05` | **P1** | Wave 1 `G1` + Wave 2 `G4` | `hwf_core/state_docs.py`、`hwf_core/io.py`、`dev-review-loop.py` | 剥离普通围栏代码块（优先支持结构化尾块）；`_NEGATED_ESCALATE_RE` 不覆盖显式 `：是`；规范化 ruling URL（去尾 `/`、拒 `.invalid`/无 `#note_` 伪造链接、真实 runner 可选在线验真）；`--require-test-evidence` 硬验 `run.json`；`review-budget.json` 走 `locked_json` 并按 `(repo_origin, task)` 归一化键 | **需兼容**：`test_dev_review_loop.py:895-933` 离线传合法 `https://git.example.com/.../issues/701#note_99001` 且无测试传 `--require-test-evidence` → 离线 `FakeLoopRunner` 做规范化+格式校验、真实 runner 才在线核验，100% 兼容 | `+26 / +22` |
| 18 | `INV-GATE-06` | **P1** | Wave 2 `G4` | `test-evidence.py` | `source_files()` 合并 `git ls-tree -r --name-only -z HEAD` 捕捉 `git rm` 暂存删除（记 `kind="deleted"`）；`restore_snapshot()` 遇目录型 `victim` 先 `shutil.rmtree` | **零冲突** | `+10 / +8` |
| 19 | `INV-GATE-07` | **P1** | Wave 1 `G1` | `jev_gates.py` | clamp 后二次验 `protected and new_val > old_val` 拒绝放宽；同批维护 `tuned_keys` 每键限调 1 次；`superseded_by_script` 禁绝对路径/`..` 仅限 `scripts/` 或 `tests/` 内相对文件；`retire_rule` 实时写入 `retired_recent` | **零冲突**（`test_jev_gates.py` 无绝对路径或同批重复调参） | `+14 / +12` |
| 20 | `INV-PARSE-02` | **P1** | Wave 1 `G1` + Wave 2 `G2` | `hwf_core/state_docs.py`、`find-scheduler.py` | `task_id_for()` 改为 `/`→`--` 可逆单射编码（原段含 `--` 再附短指纹）；`owner_of()` 优先按 `STATE.md` 规范化 `issue_url` + 新 ID 路由，无冲突时向下兼容 `legacy_task_id_for()` | **双模兼容**：保住 `test_scheduler_discovery.py:368-420`（8 个 `OwnerTests`）与 `test_task_record.py:132-145`（`normalize_task_id` 暂维原样，Wave 3 按需一并迁移） | `+10 / +8` |
| 21 | `INV-CLEAN-02` | **P1** | Wave 2 `G2` | `clean-tmp.py` | `_matches_active_task` 与 `_matches_closed_issue` 共用对称令牌提取器且活跃命中（+ `.hwf-owner.json`）绝对优先否决删除；`latest_mtime` 放宽默认上限（跳过重目录后 `50_000`）+ 达上限时 **fail-safe 返 `now`** + 叠加 `git status`/`git log -1` 活跃信号 | **需兼容**：`test_clean_tmp.py:174` 显式传 `max_files=5`（仅含 1 个有效文件未触发上限）→ 保留 `max_files` 参数语义且仅真正超限时 fail-safe，100% 兼容 | `+10 / +8` |
| 22 | `INV-CFG-01` | **P1** | Wave 1 `G1` | `role_config.py` | 缓存返回轻量深拷贝防污染；抽出双向 `normalize_aliases()`（`thinking ↔ reasoning_effort`、`timeout_s ↔ model_timeout_s`）；`validate_roles_data()` 补齐 `THINKING_LEVELS` 校验 | **零冲突** | `+10 / +8` |
| 23 | `INV-BRIDGE-02` | **P2** | Wave 2 `G3` | `task_intent.py` | `validate_intent()` 批量去重 `seen` 键从裸 `iid` 改为 `(project, iid)` | **零冲突** | `0 / 0` |
| 24 | `INV-GATE-08` | **P2** | Wave 2 `G4` | `semantic-lint.py` | `collect_git_diff()` 传 `-c core.quotePath=false` 且 `parse_diff_files()` 解码 git C-style 引号八进制 UTF-8 路径；缓存仅记单文件结论或将 chunk 成员指纹+阈值纳入缓存键 | **零冲突**（`test_semantic_lint.py:271-308` 缓存命中语义不变） | `+14 / +12` |
| 25 | `INV-CFG-02` | **P2** | Wave 2 `G4` | `test-account.py` | `update_account_tags()` 在合并前校验 `add_tags` 若同时含互斥套餐（如 `free`+`paid`）直接报错拒绝 | **零冲突** | `+4 / +3` |
| — | **25 条反例合计** | **7/15/3** | `G1`+`G2`+`G3`+`G4` | `hwf_core/` + 16 个脚本 + 1 个 `.ts` | **100% 覆盖全部 25 条实码反例（叠加 `bugprop` 8 个 `FOUND-BUG`，Wave 1/2 落地清零）** | **2 处明确测试夹具同步（`INV-BRIDGE-01`）+ 10 处零破坏兼容对策 + 13 条完全零冲突** | **`+261 / +217`**（表 5 5行对齐缓冲后实列 `+274 / +222`，含doc `+244`） |

### 8.3 移交 `verifier` 独立终验清单

每批施工完成与全量合流后，均由 `verifier` 按 `docs/refactor-v2/baseline.md` 同口径独立执行以下 6 项核查：
1. **规模红线**：`scripts/*.py`（含 `hwf_core/`）物理 `≤ 17,027`、SLOC(含doc) `≤ 15,165`、SLOC(去doc) `≤ 14,613`；`scripts/` 全目录物理 `≤ 17,331`、SLOC(含doc) `≤ 15,440`、SLOC(去doc) `≤ 14,888`。
2. **防压缩作弊**：`scripts/*.py` AST 语句 `≤ 10,500`、非空行均长 `≤ 58` 字符、超 120 字符行 `≤ 2.0%`、无新增分号拼行、无代码搬家逃避统计。
3. **功能与回归**：空白 `HOME` 下 `python3 -m unittest discover -s tests -p 'test_*.py'` 868/868 全过且写入 `0` 宿主机文件；`tests/property/` 100% 全过；`verification/run_all.py` 全部通过。
4. **性能达标**：`benchmarks/bench_suite.py` 核验性能指标只升不降（核心路径达成 `perf` 目标）。
5. **CLI 冒烟与兼容**：所有 30 个可执行脚本 `--help` 退出码 0；`role_config.py check` 与 `jev_gates.py validate` 退出码 0。
6. **文档与仓库干净**：遵循本仓 `AGENTS.md`，收尾前核对 `README.md` 与 `docs/`（补充 `scripts/hwf_core/` 说明），确认 `git status` 干净无垃圾文件。

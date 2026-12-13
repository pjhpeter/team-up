# team-up refactor/v2 隐式不变量清单与形式化验证报告

> 本报告基于分支 `refactor/v2`（工作目录 `/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2`）全仓脚本、协议与扩展的深度审计，构建纯 Python 3.9 零第三方依赖的形式化验证套件（`verification/`），对 **36 条隐式不变量** 逐一完成机器可复验的证明或证伪，并为每一条被证伪的不变量编写了**直接运行当前 `scripts/` 真实代码**的隔离复现脚本。

## 一、核心结论

本次审计共提取并形式化检验 **36 条隐式不变量**，覆盖任务生命周期、并发与锁机制、收件箱与飞书桥、评审门禁与测试闭环、标识解析与清理安全、配置热加载六大子系统：

| 指标 | Phase 1 基线审计 | Phase 2 重构后复验（当前 `refactor/v2`） | 说明 |
| --- | ---: | ---: | --- |
| 隐式不变量总数 | **36** | **36** | 全部由机器脚本验证，无纸上谈兵 |
| **PROVED（形式化证明成立）** | **11** | **11 / 11 持续成立** | 其中 3 条通过强归纳不变式证明，其余通过全可达状态空间 BFS 或完整有限域穷举证明，累计检验 **155,000+** 状态/用例 |
| **COUNTEREXAMPLE → REMEDIATED** | **25**（P0=7 / P1=15 / P2=3） | **25 / 25 全部修复清零** | 全部 25 个真实代码反例脚本在当前 `refactor/v2` 上不再复现（严格触发 `AssertionError`/`ValueError` 退出码 `1`，无超时、无导入崩溃） |

### 一键全量防回归验证命令

```bash
cd /Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2
python3 verification/run_all.py                  # 默认 remediated 模式：验收 11 PROVED + 25/25 REMEDIATED
python3 verification/run_all.py --mode baseline  # 历史基线审计模式：验收 25/25 REPRODUCED
```

- 纯系统自带 `/usr/bin/python3`（3.9.6）+ 用户 site-packages（`pyyaml`）可一键运行，总耗时约 **9.7 秒**，退出码 `0` 表示全部 11 条形式化证明通过且全部 25 条基线反例均已清零；若有任意反例复发（`rc=0` / `REPRODUCED`）、超时或发生导入/属性异常，立即退出码 `1` 拦截回归。
- 支持 `--json` 输出结构化验证报告，支持 `--filter INV-GATE` 按前缀筛选单组验证。
- 所有脚本均在 `tempfile.TemporaryDirectory()` 隔离运行（配合空白 `HOME` 实测零泄漏），**绝不读写线上 `/Users/pengjiahui/.hwf` 或真实 `~/.hwf/state`**。

---

## 二、全量 36 条隐式不变量总览

| 编号 | 领域 | 结论 | 严重度 | 验证方法 | 探索状态/用例数 | 核心涉及文件 | 实码复现脚本 |
| --- | --- | --- | :---: | --- | ---: | --- | --- |
| `INV-GATE-01` | 评审门禁 | **COUNTEREXAMPLE** | **P0** | BFS 状态机 + 实码 | 7 | `scripts/task-record.py` | `verification/counterexamples/ce_inv_gate_01.py` |
| `INV-GUARD-01` | 评审门禁 | **COUNTEREXAMPLE** | **P0** | DPLL SAT (UNSAT) + 实码 | 5 | `scripts/agy-scheduler-guard.py`, `scripts/task-record.py` | `verification/counterexamples/ce_inv_guard_01.py` |
| `INV-CLEAN-01` | 解析与清理 | **COUNTEREXAMPLE** | **P0** | 互斥证伪 + 真 git worktree | 1 | `scripts/wrapup.py` | `verification/counterexamples/ce_inv_clean_01.py` |
| `INV-TASK-01` | 任务生命周期 | **COUNTEREXAMPLE** | **P0** | DPLL SAT (UNSAT) + 实码 | 6 | `scripts/task-record.py`, `scripts/gitlab-inbox.py` | `verification/counterexamples/ce_inv_task_01.py` |
| `INV-LOCK-01` | 并发与锁 | **COUNTEREXAMPLE** | **P0** | 并发 BFS + 4 项实码 | 4 | `scripts/active_locks.py` | `verification/counterexamples/ce_inv_lock_01.py` |
| `INV-LOCK-02` | 并发与锁 | **COUNTEREXAMPLE** | **P0** | 并发 BFS + 多点实码 | 8 | `scripts/wrapup.py`, `scripts/task-record.py`, `scripts/reset-session.py` | `verification/counterexamples/ce_inv_lock_02.py` |
| `INV-PARSE-01` | 解析与清理 | **COUNTEREXAMPLE** | **P0** | 往返双射证伪 + 实码 | 1 | `scripts/task-record.py`, `scripts/find-scheduler.py`, `scripts/wrapup.py` | `verification/counterexamples/ce_inv_parse_01.py` |
| `INV-TASK-02` | 任务生命周期 | **COUNTEREXAMPLE** | **P1** | BFS 状态机 + 实码 | 4 | `scripts/task-record.py` | `verification/counterexamples/ce_inv_task_02.py` |
| `INV-TASK-03` | 任务生命周期 | **COUNTEREXAMPLE** | **P1** | 并发 BFS + 实码 | 8 | `scripts/task-record.py`, `scripts/gitlab-inbox.py` | `verification/counterexamples/ce_inv_task_03.py` |
| `INV-TASK-04` | 任务生命周期 | **COUNTEREXAMPLE** | **P1** | 有限域穷举 + 实码 | 1 | `scripts/gitlab-inbox.py` | `verification/counterexamples/ce_inv_task_04.py` |
| `INV-INBOX-01` | 收件箱与桥 | **COUNTEREXAMPLE** | **P1** | BFS 状态机 + 实码 | 8 | `scripts/gitlab-inbox.py` | `verification/counterexamples/ce_inv_inbox_01.py` |
| `INV-BRIDGE-01` | 收件箱与桥 | **COUNTEREXAMPLE** | **P1** | 有限域证伪 + 3 项实码 | 2 | `scripts/feishu-bridge.py` | `verification/counterexamples/ce_inv_bridge_01.py` |
| `INV-GUARD-02` | 评审门禁 | **COUNTEREXAMPLE** | **P1** | 有限域证伪 + 双端实码 | 1 | `scripts/agy-scheduler-guard.py`, `omp-extensions/hwf-scheduler-record-guard.ts` | `verification/counterexamples/ce_inv_guard_02.py` |
| `INV-GATE-02` | 评审门禁 | **COUNTEREXAMPLE** | **P1** | BFS 隔离模型 + 实码 | 3 | `scripts/task-record.py` | `verification/counterexamples/ce_inv_gate_02.py` |
| `INV-GATE-03` | 评审门禁 | **COUNTEREXAMPLE** | **P1** | 有限域证伪 + 实码 | 1 | `scripts/task-record.py` | `verification/counterexamples/ce_inv_gate_03.py` |
| `INV-GATE-04` | 评审门禁 | **COUNTEREXAMPLE** | **P1** | Git DAG BFS + 真仓库实码 | 7 | `scripts/task-record.py` | `verification/counterexamples/ce_inv_gate_04.py` |
| `INV-GATE-05` | 评审门禁 | **COUNTEREXAMPLE** | **P1** | 解析规范证伪 + 多点实码 | 4 | `scripts/dev-review-loop.py` | `verification/counterexamples/ce_inv_gate_05.py` |
| `INV-GATE-06` | 评审门禁 | **COUNTEREXAMPLE** | **P1** | 双射证伪 + 端到端实码 | 2 | `scripts/test-evidence.py` | `verification/counterexamples/ce_inv_gate_06.py` |
| `INV-GATE-07` | 评审门禁 | **COUNTEREXAMPLE** | **P1** | 算术/批处理模型 + 4 项实码 | 4 | `scripts/jev_gates.py` | `verification/counterexamples/ce_inv_gate_07.py` |
| `INV-PARSE-02` | 解析与清理 | **COUNTEREXAMPLE** | **P1** | 单射性证伪 + 实码 | 3 | `scripts/find-scheduler.py` | `verification/counterexamples/ce_inv_parse_02.py` |
| `INV-CLEAN-02` | 解析与清理 | **COUNTEREXAMPLE** | **P1** | 谓词一致性证伪 + 实码 | 1 | `scripts/clean-tmp.py` | `verification/counterexamples/ce_inv_clean_02.py` |
| `INV-CFG-01` | 配置与工具 | **COUNTEREXAMPLE** | **P1** | 代数等价证伪 + 3 项实码 | 3 | `scripts/role_config.py` | `verification/counterexamples/ce_inv_cfg_01.py` |
| `INV-BRIDGE-02` | 收件箱与桥 | **COUNTEREXAMPLE** | **P2** | 有限域证伪 + 实码 | 2 | `scripts/task_intent.py` | `verification/counterexamples/ce_inv_bridge_02.py` |
| `INV-GATE-08` | 评审门禁 | **COUNTEREXAMPLE** | **P2** | 解析规范证伪 + 真仓库实码 | 2 | `scripts/semantic-lint.py` | `verification/counterexamples/ce_inv_gate_08.py` |
| `INV-CFG-02` | 配置与工具 | **COUNTEREXAMPLE** | **P2** | 集合互斥证伪 + 实码 | 1 | `scripts/test-account.py` | `verification/counterexamples/ce_inv_cfg_02.py` |
| `INV-TASK-P1` | 任务生命周期 | **PROVED** | — | 完整幂集穷举 | 49,152 | `scripts/gitlab_projects.py` | — |
| `INV-TASK-P2` | 任务生命周期 | **PROVED** | — | 全部 N≤4 有向图穷举 | 66,072 | `scripts/task-record.py` | — |
| `INV-TASK-P3` | 任务生命周期 | **PROVED** | — | BFS + **完整全域强归纳不变式** | 36,288 | `scripts/task-record.py` | — |
| `INV-LOCK-P1` | 并发与锁 | **PROVED** | — | BFS + **强归纳不变式** | 62 | `scripts/find-scheduler.py`, `scripts/test-account.py` | — |
| `INV-INBOX-P1` | 收件箱与桥 | **PROVED** | — | BFS + **强归纳不变式** | 38 | `scripts/gitlab-inbox.py` | — |
| `INV-BRIDGE-P1` | 收件箱与桥 | **PROVED** | — | BFS 全可达状态探索 | 287 | `scripts/secretary.py` | — |
| `INV-INTENT-P1` | 收件箱与桥 | **PROVED** | — | 有限域穷举 | 784 | `scripts/task_intent.py` | — |
| `INV-GATE-P1` | 评审门禁 | **PROVED** | — | 有限域穷举 | 1,736 | `scripts/jev_gates.py` | — |
| `INV-GATE-P2` | 评审门禁 | **PROVED** | — | BFS 全可达状态探索 | 21 | `scripts/test-evidence.py` | — |
| `INV-CFG-P1` | 配置与工具 | **PROVED** | — | 有限域穷举 | 240 | `scripts/role_config.py` | — |
| `INV-POLL-P1` | 配置与工具 | **PROVED** | — | 参数网格与状态机穷举 | 384 | `scripts/poll_backoff.py` | — |

---

## 三、被证伪的不变量（COUNTEREXAMPLE，按严重度排序）

### A. P0 致命级（7 条 — 安全防线穿透、数据误删、跨模块死契约、脑裂）

#### 1. `INV-GATE-01` — 阶段 1 架构师台账 + 零评审产物可同时穿透三重独立评审硬门禁
- **代码位置**：`scripts/task-record.py` L2111（`REVIEW_ROLES = {"code-review", "arch"}`）、L2304–L2340（`independence_problems`）、L2441–L2452（`delivery_review_approval_problems`）、L1161–L1174（`release_review_approval_problems`）。
- **隐式不变量**：任意常规任务只要 `dev` 写了代码，必须存在**晚于 `dev` 产出**的有效 `code-review` 通过结论，才能同时通过独立性校验、交卷评审校验与合并发布评审校验。
- **形式化最短反例轨迹**（BFS，7 状态）：
  1. `INIT` → `stage1_arch_drafts_card`（阶段 1 `arch` 起草验收卡，在 `role-ledger.jsonl` 写下 `role="arch"` 记录）
  2. → `stage2_dev_implements_code`（`dev` 写完代码，**完全跳过 `code-review`**，不跑 `dev-review-loop`，也不写任何手工评审文件）
  3. → `submit_delivery_and_release`：
     - `independence_problems()` 看到阶段 1 `arch` 记录（不核对时间先后 `review.ts > dev.ts`）→ 返回 `[]`（**放行**）；
     - `delivery_review_approval_problems()` 看到 `not summaries` 且 `not manual_records` → 返回 `[]`（**放行**）；
     - `release_review_approval_problems()` 看到 `not summaries and not manual_records` → 返回 `[]`（**放行**）。
- **真实代码复现命令与结果**：
  - 命令：`python3 verification/counterexamples/ce_inv_gate_01.py`
  - 实测：`REPRODUCED [INV-GATE-01]: with 0 code-reviews and unreviewed commit ..., Stage-1 arch ledger bypassed ALL 3 gates: independence=[], delivery_review=[], release_review=[]`
- **Phase 2 根治建议**：(1) 仅当存在晚于最新 `dev` 写入时间的 `code-review` 记录或显式针对当前 commit SHA 的 `arch` 评审记录时才视为已评审；(2) 对有代码改动的常规交付，`summaries == []` 且 `manual_records == []` 必须 **fail-closed（直接拦住）** 而非空列表放行。

#### 2. `INV-GUARD-01` — `agy-scheduler-guard.py` 静默停滞守卫与 `task-record.py` 格式三重脱节（100% 死代码）
- **代码位置**：`scripts/agy-scheduler-guard.py` L92–L93、L231–L262、L314–L360 vs `scripts/task-record.py` L104–L106、L169。
- **隐式不变量**：当 agy 调度者在真实 `INDEX.md` 中存在 `active` 任务、当前无活成员且 `STATE.md` 非「等待用户」时，`find_silent_stall()` 必须拦截调度者停转。
- **DPLL SAT 契约证明（UNSAT）**：
  - 脱节 1：`task-record.py:169` 写 4 列行 `| \`task\` | text | \`sched\` / \`pane\` | active |`，而 `parse_index_last_rows()` 先 `.strip("|")` 再 `.split("|")` 得 4 个元素，随即 `if len(cells) < 5: continue` **丢弃全部真实行**；
  - 脱节 2：即便凑足 5 列，`cells[3].strip("`").strip()` 得到 ``delivery-scheduler-a` / `pane-sched``，永不等于裸调度者名 `delivery-scheduler-a`；
  - 脱节 3：`TOP_OPEN = "<!-- hwf-state-top -->"` 与 `task-record.py:104` 真实写入的 `<!-- hwf:top 本段只由 task-record.py 改 -->` 完全不匹配，`parse_state_top()` 恒返 `{}`。
- **真实代码复现命令与结果**：
  - 命令：`python3 verification/counterexamples/ce_inv_guard_01.py`
  - 实测：`REPRODUCED [INV-GUARD-01]: on real task-record.py INDEX.md + STATE.md, parse_index_last_rows()=[], parse_state_top()={}, find_silent_stall()=None`
- **Phase 2 根治建议**：抽取唯一的 `INDEX.md` / `STATE.md` 解析共享模块（供 `find-scheduler.py`、`task-record.py`、`wrapup.py`、`agy-scheduler-guard.py`、`omp-extensions` 共用），彻底消灭多份手写解析器的契约漂移。

#### 3. `INV-CLEAN-01` — `wrapup.py` 工作树前缀子串匹配与 `iid_token_re` 误删其他活跃任务的工作树
- **代码位置**：`scripts/wrapup.py` L663–L668（`_explicitly_listed_in_state`）、L680–L702（`task_worktrees`）。
- **隐式不变量**：关单任务 $T_1$ 的 `wrapup.task_worktrees()` 绝不能命中属于其他活跃任务 $T_2$（$T_2 \neq T_1$）的工作树。
- **真实反例**：
  1. 任务 99 关单时，其 `STATE.md` 记有自身工作树 `/tmp/wt/myrepo/proj-99-dev`；此时任务 9 仍在活跃开发中，工作树为 `/tmp/wt/myrepo/proj-9`。`_explicitly_listed_in_state` 计算 `tail = "myrepo/proj-9"` 并做裸子串判断 `tail in state_text`——`"myrepo/proj-9" in ".../myrepo/proj-99-dev"` 为 **`True`**！任务 99 直接认领并清理任务 9 的活跃工作树。
  2. 任务 42 关单时，`iid_token_re`（`(?:^|[-_])(?:issue-|i)?42(?:$|[-_])`）命中同仓下活跃任务 100 的工作树 `myrepo/proj-100-fix-42-compat`。
- **真实代码复现命令与结果**：
  - 命令：`python3 verification/counterexamples/ce_inv_clean_01.py`
  - 实测：`REPRODUCED [INV-CLEAN-01]: (1) wrapup.task_worktrees('proj-99') falsely claimed ACTIVE Task 9's real worktree myrepo/proj-9; (2) wrapup.task_worktrees('proj-42', iid='42') falsely claimed ACTIVE Task 100's real worktree myrepo/proj-100-fix-42-compat`
- **Phase 2 根治建议**：(1) `_explicitly_listed_in_state` 必须按路径 token 边界（后接空白/换行/反引号/标点/行尾，不得接字母数字或 `-`/`_`）精确匹配；(2) 工作树归属改由创建时写入 `.hwf-owner.json`（含 `task_id`、`issue_url`）显式声明，关单前再交叉排除 `INDEX.md` 中全部未收尾任务。

#### 4. `INV-TASK-01` — `progress.json` `step["commits"]` 跨模块类型契约不可满足（UNSAT）
- **代码位置**：`scripts/task-record.py` L49、L1722–L1726 vs `scripts/gitlab-inbox.py` L3315–L3318。
- **隐式不变量**：存在某种非空 `step["commits"]` 结构，可同时被 `task-record.py:render_steps()` 和 `gitlab-inbox.py:_step_merged_in_gitlab()` 正确消费。
- **DPLL SAT 证伪（UNSAT）**：
  - `task-record.py:1722` 直接按字典访问 `c["project"]`、`c["sha"]`（传入 `str` 立刻抛 `TypeError: string indices must be integers`）⇒ 元素必为 `dict`；
  - `gitlab-inbox.py:3315` 把每个元素做 `str(c).strip()` 直接当 Git SHA 传给 GitLab `merge_base` 接口（传入 `dict` 时传出去的是字面量 `"{'project': ..., 'sha': ...}"`，永远查不到）⇒ 元素必为 `str`；
  - 两者互斥 ⇒ **UNSAT**（不存在任何合法非空值）。
- **真实代码复现命令与结果**：
  - 命令：`python3 verification/counterexamples/ce_inv_task_01.py`
  - 实测：`REPRODUCED [INV-TASK-01]: dict commits passed verbatim as git ref "{'project': 'group/proj', 'sha': 'aaaa...'}" to merge_base; str commits crashed task-record.render_steps with TypeError('string indices must be integers')`
- **Phase 2 根治建议**：定义统一的 `ProgressPlan` 强类型数据模型（如 `dataclass` + 版本化 JSON schema），两端共用同一读写库；`commits` 统一规范为 `list[CommitRef(project, sha)]` 并兼容历史纯 SHA 字符串。

#### 5. `INV-LOCK-01` — `active_locks.py` 锁交接空窗、PID 复用死锁、脏 PID 崩溃与 `ps` 参数漏检
- **代码位置**：`scripts/active_locks.py` L188–L194（`cleanup`）、L243（`has_live_active_lock`）、L82–L91（`_pid_alive`）、L482–L491（`find_live_waiter_process`）。
- **隐式不变量**：(1) 锁退出切入冷却期应无缝衔接（不存在无锁且无冷却的空窗）；(2) 单个损坏的锁文件不得阻断所有调度者的存活检查；(3) OS 复用旧 PID 不得永久锁死自动清理；(4) `find_live_waiter_process` 不得漏检合法 `python3 <flags> member-wait.py` 进程。
- **形式化最短反例轨迹**（并发 BFS）：`INIT(lock=True, cd=False)` → `guard_unlink_lock_file(L189)` → `inbox_has_live_active_lock_False -> send_/clear`（在 `L190 unlink` 与 `L194 _record_cooldown` 之间插入 `/clear`，造成活任务被清空脑裂）。
- **真实代码复现命令与结果**：
  - 命令：`python3 verification/counterexamples/ce_inv_lock_01.py`
  - 实测 4 项全复现：(1) `cleanup()` unlink 与写 cooldown 之间 `has_live_active_lock()` 返回 `None`；(2) `started_at=1.0` 的古代复用 PID 锁永久阻断；(3) `{"pid": "not-an-int"}` 直接在 L243 抛未捕获 `ValueError`；(4) `python3 -W ignore scripts/member-wait.py` 因把 `-W` 的参数 `ignore` 当脚本路径提前 `break` 而完全漏检。
- **Phase 2 根治建议**：(1) 严格**先写 cooldown 再 unlink 锁文件**；(2) 锁文件记录 `(pid, start_time_ticks)` 并在 `_pid_alive` 校验进程启动时间与 cmdline，同时把 `int(meta.get("pid"))` 放进 `try/except`；(3) 用 `shlex` + 匹配参数列表中任意 `Path(arg).name == "member-wait.py"` 替代手写 `-` 跳过循环。

#### 6. `INV-LOCK-02` — 共享状态文件无锁覆盖竞态与 `_reset_agy` 跨窗格 DB 误认
- **代码位置**：`scripts/wrapup.py` L962–L983（`write_index_status` 无 `INDEX.lock`）、`scripts/task-record.py` L434–L436 / L634–L636（`STATE.tmp` 无锁）、`scripts/member-start.py` L262–L294 & `scripts/wrapup.py` L572–L583（`members.tmp` 无锁）、`scripts/gitlab-inbox.py`（无进程级 daemon `flock`）、`scripts/reset-session.py` L88–L97（`_reset_agy`）。
- **隐式不变量**：并发操作共享状态文件不得丢行/互踩 `.tmp`；`_reset_agy(paneA)` 绝不能把同时段另一窗格 `paneB` 新建的 agy 会话 DB 误认为自己的新会话 ID。
- **形式化最短反例轨迹**（并发 BFS）：`INIT` → `wrapup_read_INDEX_no_lock` → `task_record_index_add_taskB` → `wrapup_write_INDEX_no_lock`（`taskB` 从 `INDEX.md` 永久蒸发）。
- **真实代码复现命令与结果**：
  - 命令：`python3 verification/counterexamples/ce_inv_lock_02.py`
  - 实测：`REPRODUCED [INV-LOCK-02]: (1) unlocked wrapup.write_index_status wiped concurrent task-record.index_add('task-b') from INDEX.md; (2) _reset_agy('paneA') misattributed unrelated pane B's DB as 'unrelated-paneB-sess'`
- **Phase 2 根治建议**：所有共享状态读写统一走带 `fcntl.flock` + `tempfile.NamedTemporaryFile(dir=..., delete=False)` + `os.replace` 的统一原子存储原语；`gitlab-inbox.py` 增加进程级 `inbox.lock`；`_reset_agy` 应从目标 pane 的真实进程/herdr 元数据读取会话 ID，禁止全局 diff `*.db`。

#### 7. `INV-PARSE-01` — `INDEX.md` `cell()` 未转义 Unicode 行分隔符导致在途任务静默消失与无法收尾
- **代码位置**：`scripts/task-record.py` L150–L151（`cell()`）、`scripts/find-scheduler.py` L98（`read_index()`）、`scripts/wrapup.py` L964–L965。
- **隐式不变量**：任意 Unicode 标题经 `index_add()` 写入 `INDEX.md` 后，必占且仅占 1 行，且可被 `read_index()` 与 `wrapup.write_index_status()` 准确回读。
- **真实反例**：`cell()` 仅过滤 `\r`/`\n`/`|`，但 Python `str.splitlines()` 会把 `\u2028`（Line Separator，飞书/macOS 富文本极常见）、`\u2029`、`\x0b`、`\x0c`、`\x85` 全部拆行。一条标题含 `\u2028` 的任务写入 `INDEX.md` 后被拆成 `<5` 列，从 `read_index()` **静默消失**——忙调度者立刻被 `find-scheduler.py` 误判空闲并重复派单，且 `wrapup.py` 报 `WrapupError("INDEX 里找不到 ...")` 无法收尾。
- **真实代码复现命令与结果**：
  - 命令：`python3 verification/counterexamples/ce_inv_parse_01.py`
  - 实测：`REPRODUCED [INV-PARSE-01]: all 5 Unicode line separators survived task-record.cell(); active task vanish-20 SILENTLY VANISHED from find-scheduler.read_index() (rows=[]), duplicate index_add bypassed dedup, and wrapup failed with WrapupError('INDEX 里找不到 vanish-20 的行')`
- **Phase 2 根治建议**：(1) `cell()` 用 `re.sub(r"[\r\n\x0b\x0c\x1c-\x1f\x85\u2028\u2029]+", " ", text)` 清除全部行界符；(2) 更彻底地，将 `INDEX.md` 改为 JSON/SQLite 作为事实源，Markdown 仅作为单向只读视图导出。

---

### B. P1 高危级（15 条）

#### 8. `INV-TASK-02` — `split_plan()` 写入的 `"已完成"` 状态被同文件 `render_steps()` 拒绝致崩溃
- **代码位置**：`scripts/task-record.py` L1666 vs L1733（另见 `scripts/gitlab-inbox.py` L3010 同样写 `"已完成"`）。
- **反例与实测**：当步骤 1 已标 `state="done"`（但尚无 `merged_to_release`/`commits`）后，再次调用 `split_plan(..., sync_issue=True)` 调整后续批次，L1666 写入 `status="已完成"`，随即 L1733 校验白名单报错：`RecordError('第 1 步的状态不支持：已完成')`。
- **复现命令**：`python3 verification/counterexamples/ce_inv_task_02.py`
- **根治建议**：统一 `step["state"]` 与显示文案映射表，从单一枚举派生，禁止分散硬编码中文状态字面量。

#### 9. `INV-TASK-03` — `progress()` 释放锁后回写旧快照丢更新（TOCTOU）+ `_save_progress_plan()` 标题回退误标新步骤
- **代码位置**：`scripts/task-record.py` L1754–L1816；`scripts/gitlab-inbox.py` L2991–L3013。
- **反例与实测**：(1) `progress(..., steps=...)` 在锁外调用 `glab_api` 期间，`gitlab-inbox` 写入了 `child=101, state="done"`；随后 `progress()` 仅在 `steps is None` 时才重读磁盘，直接拿陈旧 `record` 覆盖磁盘抹掉 `child=101`；(2) `_save_progress_plan(kind="mark_done", child=101)` 在步骤已被新批次替换（同标题、`child=None`）时，`upd_child` 查找落空后跌落到 `upd_title` 匹配，把全新未开工步骤直接标为 `done`。
- **复现命令**：`python3 verification/counterexamples/ce_inv_task_03.py`
- **根治建议**：给 `progress.json` 引入单调版本号 `rev`（乐观锁 CAS）与每步唯一 `step_id`（UUID/单调 ID）；`mark_done` 仅允许精确匹配 `(step_id, child_iid)`，禁止按标题模糊回退。

#### 10. `INV-TASK-04` — `_step_merged_in_gitlab()` 子单分支无末尾非数字边界致提前解锁
- **代码位置**：`scripts/gitlab-inbox.py` L3334–L3344。
- **反例与实测**：`any(tok in src for tok in ("release-12", "issue-12", ...))` 无末尾 `(?!\d)` 边界；合并无关分支 `issue-123-unrelated-fix` 命中 `child=12`，直接判子任务 `#12` 已合入并解锁下游依赖步骤。
- **复现命令**：`python3 verification/counterexamples/ce_inv_task_04.py`
- **根治建议**：统一改用带前后非数字边界的正则 `re.compile(rf"(?:^|[^A-Za-z0-9])(?:release|issue|subtask|child)-{cid}(?!\d)")`。

#### 11. `INV-INBOX-01` — `poll_user_items()` 单页游标跳跃永久漏单 + `poll_followed_issue()` 同秒 `updated_at` 跳过新评论
- **代码位置**：`scripts/gitlab-inbox.py` L2760–L2817（`poll_user_items`）、L2292–L2294 & L2336–L2338（`poll_followed_issue`）。
- **反例与实测**：(1) 离线期间收到 120 条 todo（ID 1..120），GitLab 倒序返回第 1 页（120..21），脚本不翻页直接把 `user_todo_watermark` 跳到 `120`，导致 todo `1..20` 永久丢失；(2) 同一秒（GitLab `updated_at` 1 秒粒度）连发两条评论 `#501`、`#502`，首轮拉完 `#501` 记录 `follow_processed[url] = "2026-12-12T10:00:00Z"`，次轮直接短路跳过 `#502`。
- **复现命令**：`python3 verification/counterexamples/ce_inv_inbox_01.py`
- **根治建议**：(1) `poll_user_items` 必须翻页直至遇到 `id <= watermark` 或空页后再推进水位；(2) `follow_processed` 改用复合指纹 `(updated_at, user_notes_count)` 或在 `updated_at == now` 附近宽限 2 秒不短路。

#### 12. `INV-BRIDGE-01` — `feishu-bridge.py` 误劫持其他 `cli_*` 机器人、跨项目批量附件错传、已关工单批量卡死
- **代码位置**：`scripts/feishu-bridge.py` L1729–L1731（`is_bot_mention`）、L1635–L1639（批量附件单次上传）、L1666–L1703（已关闭工单停留在 `pending`）。
- **反例与实测**：(1) `is_bot_mention({"id": "cli_unrelated_other_bot"})` 返回 `True`，群聊里同事 @ 别的机器人会被本桥劫持甚至回怼拒答；(2) 跨项目批量转发 `[proj-a#1, proj-b#2]` 只把附件传到 `proj-a`，往 `proj-b#2` 粘贴 `proj-a` 的相对链接 `/uploads/...`（404 断图）；(3) 批量里若某工单已关闭，状态留在 `pending` 导致 `pending_intents` 永不清空且反复提示用户「重试未完成项」。
- **复现命令**：`python3 verification/counterexamples/ce_inv_bridge_01.py`
- **根治建议**：(1) `is_bot_mention` 严格比对本机配置 `bot_open_id` / `app_id`，移除泛匹配 `startswith("cli_")`；(2) `context` 按目标 `project` 分桶缓存上传；(3) `error == "closed"` 置为终态 `status = "skipped_closed"` 避免队列永久卡死。

#### 13. `INV-GUARD-02` — `agy` / `omp` Shell PreToolUse 守卫存在子串白名单绕过漏洞
- **代码位置**：`scripts/agy-scheduler-guard.py` L207–L208；`omp-extensions/hwf-scheduler-record-guard.ts` L58。
- **反例与实测**：`if "task-record.py" in cmd or "wrapup.py" in cmd: return None`——给任意禁止命令（`glab issue note ...`、`sed -i ... INDEX.md`、`hc wait ...`）末尾加 `# task-record.py` 即可 100% 穿透两套守卫。
- **复现命令**：`python3 verification/counterexamples/ce_inv_guard_02.py`
- **根治建议**：用 Shell 词法/命令段拆分器（剥离注释与 `&&`/`;`/`|` 管道后的每个独立子命令），仅放行**主执行程序**确为 `python3 .../task-record.py` 或 `wrapup.py` 的单一命令段。

#### 14. `INV-GATE-02` — `role-ledger.jsonl` 跨仓库裸 `#iid` 污染 + 空台账手工评审恒放行
- **代码位置**：`scripts/task-record.py` L1055–L1056（`_has_trusted_manual_reviewer`）、L2125–L2157（`_load_task_role_ledger`）。
- **反例与实测**：(1) 仓库 A `#10` 的 `code-review`/`test` 台账被直接加载进仓库 B `#10`，让零评审零测试的仓库 B `#10` 通过 `independence_problems()`；(2) 台账为空时 `_has_trusted_manual_reviewer()` 恒返回 `True`。
- **复现命令**：`python3 verification/counterexamples/ce_inv_gate_02.py`
- **根治建议**：台账记录强制带规范化 `(host, project, iid)` 或 `issue_url`，查询严格按三元组过滤；空台账时 `_has_trusted_manual_reviewer` 必须 **fail-closed 返回 `False`**。

#### 15. `INV-GATE-03` — `_is_debug_or_tiny_exempt()` 误豁免已升级常规/拆单任务及正文偶然字样
- **代码位置**：`scripts/task-record.py` L911–L938。
- **反例与实测**：`DEBUG_ONLY_MODE_RE` 在 L926 抢先返回 `True`，无视 L930 的「已升级常规流程」检查与 `allow_tiny=False`（拆单任务）；且否定窗口仅 8 字符，业务描述里出现「支持切换 debug 模式」或「不走极简，但兼容历史极简模式」即可直接绕过所有独立评审门禁。
- **复现命令**：`python3 verification/counterexamples/ce_inv_gate_03.py`
- **根治建议**：豁免资格绝不能靠自由文本正则嗅探，必须改为 `STATE.md` 顶栏/结构化 JSON 里的显式枚举字段 `workflow_mode ∈ {standard, tiny, debug}`（仅由入口/升级命令写入）。

#### 16. `INV-GATE-04` — `_release_tip_commits()` 仅取 `rev-list -n 1` 致多提交 `release-<iid>` 夹带未审代码通关
- **代码位置**：`scripts/task-record.py` L2406–L2414、L2482–L2488。
- **反例与实测**：真实 git 仓库中，`release-42` 合并了未审提交 `C_unreviewed` 与更新的已过审提交 `C_approved`；`_release_tip_commits` 只执行 `git rev-list --no-merges -n 1 main..release-42` 拿到 `[C_approved]`，`delivery_review_approval_problems()` 直接返回 `[]` 放行未审代码上线。
- **复现命令**：`python3 verification/counterexamples/ce_inv_gate_04.py`
- **根治建议**：核对 `git rev-list --no-merges base..release` 的**全部提交**均被已批准提交的祖先集（或经审核的 tree diff）完整覆盖，不得只看 `-n 1`。

#### 17. `INV-GATE-05` — `dev-review-loop.py` 结论被代码块劫持、升级标志被误吞、`--require-test-evidence` 未执行校验
- **代码位置**：`scripts/dev-review-loop.py` L119–L160（`parse_review_result`）、L305–L324（`review-budget.json` 无锁）、L448–L465（`_validate_user_ruling_url`）、L887/L968/L1053（`--require-test-evidence`）。
- **反例与实测**：(1) 审者在「常规评审需修改」下方贴了一段包含 `通过` 的 ` ``` ` 示例块，`parse_review_result` 不跳过围栏代码块且取最后一条匹配，直接把 `needs_fix` 翻转为 `pass`；(2) `是否需要升级架构师：是（此前误以为不需要升级架构师，现已越界）` 被 `_NEGATED_ESCALATE_RE` 整行吞掉，返回 `escalate=False`；(3) `_validate_user_ruling_url` 离线接受伪造链接且未归一化尾部斜杠；(4) `--require-test-evidence` 仅拼进提示词，代码里从未检查任何 `run.json` / `source_unchanged`。
- **复现命令**：`python3 verification/counterexamples/ce_inv_gate_05.py`
- **根治建议**：评审回复改为结构化尾块（JSON/YAML fence）+ 剥离普通代码块后再解析；否定词仅作用于未命中明确 `是` 之前；启用 `--require-test-evidence` 时硬验 `run.json` 中 `source_unchanged == True` 且 `head == current_HEAD`；`review-budget.json` 加文件锁并按 `(repo_origin, task)` 建键而非 worktree 绝对路径。

#### 18. `INV-GATE-06` — `test-evidence.py` 快照恢复双射违背：`git rm` 暂存删除文件复活，目录改文件崩溃
- **代码位置**：`scripts/test-evidence.py` L41–L67（`source_files`、`scan_manifest`）、L89–L149（`restore_snapshot`）。
- **反例与实测**：(1) 端到端运行 `test-evidence.py` 留证并 `restore_snapshot`：`git rm deleted_file.py` 将文件从索引与工作区同时移除，`git ls-files --cached --others` 完全漏报该文件，还原时 `git archive HEAD` 把已删文件重新解包出来造成幽灵复活；(2) 将已追踪目录 `pkg/` 替换为同名普通文件 `pkg` 后，`restore_snapshot` 在 `victim.unlink()` 上直接抛 `PermissionError` 崩溃。
- **复现命令**：`python3 verification/counterexamples/ce_inv_gate_06.py`
- **根治建议**：`source_files()` 额外合并 `git ls-tree -r --name-only -z HEAD`（从而对所有 `HEAD` 存在但工作区缺失的文件记 `kind="deleted"`）；`restore_snapshot` 删除目录型 `victim` 时先 `shutil.rmtree(victim)`。

#### 19. `INV-GATE-07` — `jev_gates.py` 四重自动进化护栏违背
- **代码位置**：`scripts/jev_gates.py` L429–L468、L560–L565、L635–L650。
- **反例与实测**：
  1. **受保护规则越收越松**：合法 `protected` 规则 `threshold=0.60` 收到收紧请求 `0.56`（通过 `proposed > old_val` 检查），随即被 `max(0.65, 0.56)` 钳位抬升至 **`0.65`**（反而放宽！）；
  2. **同批重复操作突破单轮步长 `0.08`**：单次调用塞入 3 条针对同一规则的 `tune_threshold`，把阈值从 `0.70` 一步推到 `0.94`（净改 `+0.24`）；
  3. **任意绝对路径退役高命中规则**：`superseded_by_script="/etc/hosts"` 令 `(hwf_home / "/etc/hosts").is_file()` 为 `True`，把 30 天命中 40 次的活跃规则直接退役；
  4. **同批 `retire_rule + add_rule` 绕过 14 天冷却**：`retired_recent` 在循环前一次性快照，退役后同批立即重新加回同名规则。
- **复现命令**：`python3 verification/counterexamples/ce_inv_gate_07.py`
- **根治建议**：(1) clamp 后二次校验 `if protected and new_val > old_val: reject`；(2) 每条规则/阈值在单次 `apply_gate_updates` 内最多允许 1 次调参（记录 `tuned_keys` 集合）；(3) `superseded_by_script` 禁止绝对路径与 `..`，必须位于 `hwf_home/scripts/` 或 `hwf_home/tests/` 下；(4) `retire_rule` 成功后实时更新 `retired_recent[rid] = ts`。

#### 20. `INV-PARSE-02` — `find-scheduler.task_id_for()` 跨项目任务 ID 非单射碰撞
- **代码位置**：`scripts/find-scheduler.py` L289–L294。
- **反例与实测**：`group/foo-bar#1`、`group/foo/bar#1`、`group-foo/bar#1` 三张完全不同项目的 issue 全部映射到同一个任务 ID `"group-foo-bar-1"`，导致目录、锁与状态文件串台。
- **复现命令**：`python3 verification/counterexamples/ce_inv_parse_02.py`
- **根治建议**：对 `/` 与 `-` 采用可逆转义或附带短稳定哈希（如 `f"{slug}-{short_sha8(project)}-{iid}"`），并在 `STATE.md` / `progress.json` 中以规范化 `issue_url` 为主外键。

#### 21. `INV-CLEAN-02` — `clean-tmp.py` 活跃/已关匹配正则不对称 + `latest_mtime` 2000 文件上限截断
- **代码位置**：`scripts/clean-tmp.py` L139–L165（`latest_mtime`）、L200–L207（`_matches_active_task`）、L250–L257（`_matches_closed_issue`）。
- **反例与实测**：(1) 属于活跃任务 `#42` 的工作树 `api-1-i42-dev`，`_matches_active_task` 因只认 `^issue-(\d+)` 返回 `False`，而 `_matches_closed_issue` 扫全串命中已关单 `#1` 返回 `True`，令活跃工作树被误删；(2) 超过 2,000 个文件的仓库（现代前端/后端项目常态）在子目录有 1 秒前刚编辑的文件，因 `max_files=2000` 提前终止，`latest_mtime()` 误报 30 天前过期。
- **复现命令**：`python3 verification/counterexamples/ce_inv_clean_02.py`
- **根治建议**：(1) 活跃与已关采用同一套令牌提取器，且任何活跃单号命中均优先否决删除；(2) 结合 `git status` + 目录 `mtime` + 最新 commit 时间判定活跃度，而非只按前 2,000 个文件截断。

#### 22. `INV-CFG-01` — `role_config.py` 可变缓存污染、反向别名不同步与 `thinking` 未校验
- **代码位置**：`scripts/role_config.py` L34、L128–L174、L289–L291、L653–L680。
- **反例与实测**：(1) `load_roles_with_sources()` 直接返回 `_ROLES_CACHE` 内部字典引用，调用方写入即毒化后续全部读取；(2) `roles.local.yaml` 覆盖 `reasoning_effort: high` / `model_timeout_s: 300` 时，`resolve_service_role()` 只单向同步 `thinking -> reasoning_effort`，遗留 `defaults` 里的 `thinking="low"` 与 `timeout_s=60`；(3) `THINKING_LEVELS` 定义了却从未在 `validate_roles_data()` 校验，`"ultra-bogus-level"` 静默通过。
- **复现命令**：`python3 verification/counterexamples/ce_inv_cfg_01.py`
- **根治建议**：(1) 缓存返回 `copy.deepcopy`（或只读 `MappingProxyType`）；(2) 别名归一化收口到一个双向 `normalize_aliases()` 函数；(3) 在 `validate_roles_data()` 补齐 `THINKING_LEVELS` 校验。

---

### C. P2 中危级（3 条）

#### 23. `INV-BRIDGE-02` — `task_intent.validate_intent()` 批量去重仅看裸 IID 导致跨项目同号工单被误拒
- **代码位置**：`scripts/task_intent.py` L107、L123–L125。
- **反例与实测**：批量意图包含 `(group/proj-a, #10)` 与 `(group/proj-b, #10)`，`seen: set[int]` 仅存 `10`，第二项触发重复判定导致整批返回 `None`。
- **复现命令**：`python3 verification/counterexamples/ce_inv_bridge_02.py`
- **根治建议**：将 `seen` 改为 `set[tuple[str, int]]`（键为 `(project, iid)`）。

#### 24. `INV-GATE-08` — `semantic-lint.py` 无法解析 git 默认引号转义的非 ASCII 路径 + 分块缓存污染
- **代码位置**：`scripts/semantic-lint.py` L152–L160、L464、L520–L532。
- **反例与实测**：在 git 默认 `core.quotePath=true` 下，中文文件 `docs/设计文档.md` 与 `docs/测试方案.md` 的 `diff --git` 行带双引号（`"b/docs/..."` 而非 ` b/`），`split(" b/", 1)` 失败，两个文件全部解析为 `path == ""`，既在 `rendered_map` 互相覆盖，又绕过 `is_doc_file()` 被当成 `prod_code` 审查。另缓存写入时把整块 chunk 概率写入每条单文件缓存键，阈值收紧时会污染干净文件。
- **复现命令**：`python3 verification/counterexamples/ce_inv_gate_08.py`
- **根治建议**：`collect_git_diff` 传 `-c core.quotePath=false` 且 `parse_diff_files` 正确解码 git C-style 引号路径；缓存仅记录单文件级评估结果或将 chunk 成员指纹纳入缓存键。

#### 25. `INV-CFG-02` — `test-account.py` `update_account_tags()` 同次传入 `free`+`paid` 破坏套餐互斥
- **代码位置**：`scripts/test-account.py` L170–L184。
- **反例与实测**：`add_tags=["free", "paid"]` 先把 `"free"` 加入 `removed`，随即 L182 `all_removed = (prev_removed | removed) - added` 又把 `"free"` 减掉，最终账号同时持久化 `["free", "paid"]`。
- **复现命令**：`python3 verification/counterexamples/ce_inv_cfg_02.py`
- **根治建议**：在计算 `added` 时就先强制互斥（显式报错拒绝同次传入冲突套餐标签，或付费标签优先覆盖 `added.discard("free")`）。

---

## 四、已形式化证明的不变量（PROVED，11 条）

> 下述每条性质均已通过 `verification/models/` 中对应脚本的机器校验。每条均明确列出**形式化规约**与**显式前置假设（Assumptions）**，以便 Phase 2 核查哪些假设在真实生产环境中可能被打破（已被打破的相关耦合点均已在第三节对应 `COUNTEREXAMPLE` 中标出）。

### 1. `INV-TASK-P1` — `gitlab_projects.plan_stage_label_update()` 阶段标签单阶段性、互斥增量与幂等性
- **验证方法**：完整幂集穷举（直接调用真实函数），校验 `2^5 × 2^3 × 2^1 × 6 × 2^4 =` **49,152** 组全部标签子集 × 目标阶段 × 4 布尔标志组合（含未知脏标签 `"状态:已废弃"` 及 5 阶段/3 类型满集）。
- **形式化规约**：
  - `add ∩ remove = ∅`
  - `next = (current \ remove) ∪ add`
  - `stage_prefixed(next) = [desired(current, target, keep_existing, keep_waiting)]`（严格单阶段，自动清脏状态前缀）
  - `ensure_type ⇒ next ∩ TYPE_LABELS ≠ ∅`，`remove_memo ⇒ 备忘 ∉ next`
  - 幂等性：`plan_stage_label_update(next, target, flags) = ([], [], next)`
- **前置假设**：
  - A1：`target_stage ∈ STAGE_LABELS`（非法值函数显式抛 `ValueError`）。
  - A2：GitLab 端原子应用 `add_labels`/`remove_labels` 且无并发覆盖。
  - A3：`keep_waiting_stage` 仅在 `keep_existing_stage=True` 时起作用（`keep_existing_stage=False` 时强制切至 `target_stage`）。

### 2. `INV-TASK-P2` — `task-record.validate_step_dag()`（原 `_validate_dag()`）有向无环图判定的可靠性与完备性
- **验证方法**：穷举 $N \in \{1, 2, 3, 4\}$ 全部 **66,066** 张有向图（含自环、二元环、多元环、多连通分量）+ 6 类越界/非数字/布尔依赖（共 **66,072** 用例），与 DFS 判环逐一做双向等价校验。
- **形式化规约**：`_validate_dag(G)` 通过 ⟺ `G` 中所有边均满足 `dep ∈ {1..N} ∧ dep ≠ idx` 且 `G` 无环。
- **前置假设**：
  - A1：`steps` 按 `1..N` 连续编号且依赖字段为 `blocked_by`。
  - A2：`blocked_by` 元素为整数编号（注：实现用 `int(raw_dep)` 会把 Python `True`/`False` 静默强转成 `1`/`0`，建议 Phase 2 显式拒绝 `bool`）。

### 3. `INV-TASK-P3` — `task-record.state_compact()` 任意时点崩溃零数据丢失不变式
- **验证方法**：BFS 全可达状态探索（11 可达状态、18 迁移）+ **完整无裁剪笛卡尔全域强归纳不变式验证**（穷举全域 `Phase(7) × 2^All(8) × 2^All(8) × (2^All∪{None})(9) × (2^All∪{None})(9) =` **36,288** 状态、**15,939** 迁移，验证 `Init ⇒ I_strong` 且 `I_strong ∧ Trans ⇒ I_strong'`）。
- **形式化规约**：状态 `(phase, S_disk, H_disk, S_tmp, H_tmp)`；安全目标 `I_safety: (S_all ∪ H_0) ⊆ (S_disk ∪ H_disk)`；显式加强归纳不变式 `I_strong = I_safety ∧ (phase=HIST_TMP ⇒ H_tmp ≠ None ∧ (S_all ∪ H_0) ⊆ ((S_disk ∩ S_keep) ∪ H_tmp)) ∧ (phase=HIST_RENAMED ⇒ (S_all ∪ H_0) ⊆ ((S_disk ∩ S_keep) ∪ H_disk)) ∧ (phase=STATE_TMP ⇒ S_tmp ≠ None ∧ (S_all ∪ H_0) ⊆ (S_tmp ∪ H_disk))`。因 `I_strong ⇒ I_safety`，证得所有单进程崩溃与恢复轨迹恒满足零数据丢失。
- **前置假设**：
  - A1：单进程执行，无并发 `state_set`/`state_compact` 竞争（并发无锁缺陷见 `INV-LOCK-02`）。
  - A2：同文件系统 `Path.replace()` 为 POSIX 原子 rename。
  - A3：保证「不丢数据（at-least-once）」，若在 `rename_hist` 后崩溃并重试，归档段可能重复追加一份到 `STATE-history.md`。

### 4. `INV-LOCK-P1` — `find-scheduler` / `test-account` 单机 `flock` 租约互斥不变式
- **验证方法**：BFS 全可达状态探索（62 状态、108 迁移）+ **强归纳不变式验证**（穷举全域 6,561 状态验证 `Init ⇒ I` 且 `I ∧ Trans ⇒ I'`）。
- **形式化规约**：并发请求者 $R_1, R_2$ 竞争同一空闲调度者/测试账号，在 `flock(LOCK_EX)` 内原子校验与写租约，加强归纳不变式证明安全性质 `¬(p1 ≥ 2 ∧ p2 ≥ 2)` 永不被违背。
- **前置假设**：
  - A1：单机本地文件系统 POSIX `fcntl.flock(LOCK_EX)` 提供严格互斥。
  - A2：系统时钟单调不回拨（实际用 `time.time()`，NTP 大幅回拨会破坏过期判定）。
  - A3：抢占者在 `CLAIM_TTL_S` 内完成 `INDEX.md` 登记。
  - A4：所有分配路径均经过 `claims_locked()`，无绕锁写入方。

### 5. `INV-INBOX-P1` — `gitlab-inbox.poll_origin()` 单源游标单调不减与失败不漏送不变式
- **验证方法**：BFS 全可达状态探索（38 状态、96 迁移）+ **强归纳不变式验证**。
- **形式化规约**：`disk_cursor ≥ prev_disk_cursor` ∧ `0 ≤ disk_cursor ≤ mem_cursor ≤ arrived` ∧ `∀w ∈ Wanted: w ≤ mem_cursor ⇒ w ∈ delivered`。处理失败时立即 `break` 不推进游标，崩溃重启回落到 `disk_cursor` 保证至多重复、绝不漏送。
- **前置假设**：
  - A1：GitLab 单 issue 下 note ID 严格递增。
  - A2：单实例运行 `gitlab-inbox.py`（缺少进程锁风险见 `INV-LOCK-02`）。
  - A3：仅保证 at-least-once（不保证 exactly-once）。
  - A4：新增评论确实推动 issue `updated_at` 变化（同秒跳过见 `INV-INBOX-01`）。

### 6. `INV-BRIDGE-P1` — `secretary.py` `held` 队列至少一次转发与 `standby→active` 转正不丢消息
- **验证方法**：BFS 全可达状态探索（287 状态、849 迁移），覆盖初始 `active` 与初始 `standby` 两条入口、`standby→active` 转正、`patrol_paused` 暂停/恢复及 `forward()` 任意失败序列。
- **形式化规约**：`strictly_increasing(held)` ∧ `held ∩ delivered = ∅` ∧ `(last_note ≠ None ⇒ ∀n ∈ must_deliver: n ≤ last_note ⇒ n ∈ delivered ∪ held)`。
- **前置假设**：
  - A1：`feishu-bridge.py` 在 `poll`/`flush` 抛异常后仍执行 `persist()`（L2540 已保证）。
  - A2：单实例运行（由 `bridge.lock` 保证）。
  - A3：`standby→active` 为单向转正；暂停巡检期间新评论按设计不巡检，但已入队 `held` 仍继续补发（L543–L544）。
  - A4：`standby_since` 本地时间戳与 GitLab `created_at` 无大幅时钟偏移。

### 7. `INV-INTENT-P1` — `task_intent.validate_intent()` 意图动作、模式与目标引用结构安全性
- **验证方法**：有限域穷举（直接调用真实 `validate_intent`，**784** 组动作 × 模式 × 合法引用枚举 × 工单号组合，且校验非空真值通过集）。
- **形式化规约**：任何通过校验的单工单意图必满足：(1) `answer`/`clarify`/`pause_patrol`/`resume_patrol` 强制 `mode == "analyze"`（绝不越权升级为 `deliver`/`debug`）；(2) `create` 强制 `issue is None ∧ reference == "new"`；(3) `relay` 强制目标属于已知候选或关联工单集合。
- **前置假设**：
  - A1：仅针对单工单意图（批量跨项目同号去重缺陷见 `INV-BRIDGE-02`）。
  - A2：上游调用方遵守返回的 `mode` 不擅自覆盖。

### 8. `INV-GATE-P1` — `jev_gates.validate_gates_schema()` 阈值区间与布尔类型拒绝完备性
- **验证方法**：有限域穷举（直接调用真实函数，**1,736** 组含 `True`/`False`/边界/越界/逆序/字符串的输入）。
- **形式化规约**：阈值配置通过校验 ⟺ `lo, val, hi ∈ ℝ \ Bool ∧ 0 < lo ≤ val ≤ hi < 1`；规则阈值通过校验 ⟺ `thr ∈ ℝ \ Bool ∧ 0.50 ≤ thr ≤ 0.98`（因 `False=0.0`、`True=1.0` 落在区间外，Python `bool` 被数学自动排除）。
- **前置假设**：
  - A1：仅涵盖静态 Schema 校验（动态进化 `apply_gate_updates` 缺陷见 `INV-GATE-07`）。
  - A2：输入为标准 JSON 解码值，不含 `NaN`/`Inf`。

### 9. `INV-GATE-P2` — `test-evidence.py` `source_unchanged=True` 时追踪/未忽略源码净零变更
- **验证方法**：BFS 全可达状态探索（21 状态、34 迁移）。
- **形式化规约**：`phase = DONE ∧ (snap_before == snap_checked == snap_after)` ⇒ `(head_final == head_0 ∧ tracked_final == tracked_0)`。
- **前置假设**：
  - A1：SHA-256 抗碰撞。
  - A2：仅覆盖 git-tracked 与未忽略文件，不覆盖 `.gitignore` 文件（如本地 `.env`）。
  - A3：仅保证执行前后净变更一致，无法防测试运行中途临时改源码又在退出前改回。
  - A4：仅限执行留证，不含 `--restore` 恢复（恢复双射缺陷见 `INV-GATE-06`）。

### 10. `INV-CFG-P1` — `role_config._merge_role_entry()` 跨工具零残留与同工具别名互斥清除
- **验证方法**：有限域穷举（直接调用真实函数，**240** 组工具对 × 基础键集 × 本地覆盖组合）。
- **形式化规约**：`local.tool ≠ base.tool` 时，基础配置中无任何工具专属键或 `model` 泄漏到合并结果；同工具覆盖单一别名时（`thinking` ↔ `reasoning_effort`、`timeout_s` ↔ `model_timeout_s`），对偶旧别名严格清除。
- **前置假设**：
  - A1：仅覆盖 `_merge_role_entry` 本身（下游 `resolve_service_role` 反向同步遗漏与缓存污染见 `INV-CFG-01`）。

### 11. `INV-POLL-P1` — `poll_backoff.py` 退避上下界、单调性与成功即刻清零
- **验证方法**：参数网格与 `PollFailureTracker` 状态机穷举（**384** 用例）。
- **形式化规约**：`floor ≤ compute_poll_backoff(base, k, max_b) ≤ cap`、对失败次数 `k` 单调不减，且 `record_success()` 后立即归零恢复 `floor`。
- **前置假设**：A1 单进程调用；A2 失败计数为整数。

---

## 五、Phase 2 架构重构收口建议（按根因归类）

25 条真实反例并非 25 个孤立 bug，而是集中在 **6 类系统性架构债** 上，建议 Phase 2 从根上统一消除而非逐点打补丁：

1. **统一结构化存储层与原子并发原语**（根治 `INV-TASK-01`, `INV-TASK-02`, `INV-TASK-03`, `INV-LOCK-02`, `INV-PARSE-01`, `INV-GUARD-01`）
   - 抽出唯一的 `state_store` 模块：提供 `locked_rw(path)`（`flock` + 唯一临时文件 + `os.replace`）与版本化强类型 Schema（`TaskIndex`, `TaskState`, `ProgressPlan`, `MemberRegistry`）。
   - 消除 `INDEX.md` / `STATE.md` / `progress.json` 多处手写 Markdown/JSON 解析与回写；`gitlab-inbox.py` 补进程级 daemon 锁。
2. **评审门禁 fail-closed 与 Git 覆盖完整性**（根治 `INV-GATE-01`, `INV-GATE-02`, `INV-GATE-03`, `INV-GATE-04`, `INV-GATE-05`, `INV-GUARD-02`）
   - 评审闭环改结构化结果尾块 + 真实 `test-evidence` `run.json` 强核验；`role-ledger` 按 `(host, project, iid)` 严格隔离并要求 `review.ts > dev.ts`；无评审产物时 fail-closed；`release-<iid>` 检查 `rev-list --no-merges base..release` 全部提交；`workflow_mode` 改为显式结构化字段而非正则猜词；Shell 守卫按真实命令段解析主程序。
3. **显式资源归属与精确清理协议**（根治 `INV-CLEAN-01`, `INV-CLEAN-02`, `INV-PARSE-02`, `INV-TASK-04`）
   - 工作树创建时写 `.hwf-owner.json` 声明唯一归属 `(issue_url, task_id)`；任务 ID 对 `/` 与 `-` 保证单射无碰撞；所有数字单号与路径匹配均强制带边界；`clean-tmp` 活跃判定优先且不再靠 2,000 文件硬截断。
4. **锁生命周期原子化与进程身份核验**（根治 `INV-LOCK-01`, `INV-LOCK-02`）
   - `ActiveWorkGuard.cleanup()` 改为先写 cooldown 再 unlink 锁；锁文件绑定 `(pid, start_time)` 防 PID 复用；`_reset_agy` 改读目标窗格自身元数据而非全局 diff `*.db`。
5. **收件箱/飞书桥游标与多项目隔离**（根治 `INV-INBOX-01`, `INV-BRIDGE-01`, `INV-BRIDGE-02`）
   - `poll_user_items` 完整翻页后推进水位；`poll_followed_issue` 用 `(updated_at, notes_count)` 消除同秒跳过；飞书桥严格校验本机 `bot_open_id`、按项目分桶上传附件、已关闭工单转终态、`task_intent` 按 `(project, iid)` 去重。
6. **配置、快照与进化护栏收紧**（根治 `INV-GATE-06`, `INV-GATE-07`, `INV-GATE-08`, `INV-CFG-01`, `INV-CFG-02`）
   - `test-evidence` 合并 `ls-tree HEAD` 捕捉 `git rm` 暂存删除并用 `rmtree` 处理目录改文件；`jev_gates` 在 clamp 后二次验 `protected` 单调性、单轮每键限 1 次调参、限定 `superseded_by_script` 仓内相对路径并实时刷新冷却表；`semantic-lint` 禁用 `core.quotePath` 并修复分块缓存归因；`role_config` 缓存深拷贝 + 双向别名同步 + 校验 `THINKING_LEVELS`；`test-account` 拒绝同次冲突套餐标签。

---

## 六、验证套件文件清单

- 验证引擎与加载器：
  - `/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2/verification/engine.py`（BFS 模型检验器、强归纳不变式校验器、DPLL SAT 求解器、有限域穷举器）
  - `/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2/verification/loader.py`（脚本安全加载器与临时目录隔离守卫）
  - `/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2/verification/run_all.py`（一键全量运行器）
- 形式化模型（5 模块，覆盖 36 条不变量）：
  - `/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2/verification/models/mod_lifecycle.py`
  - `/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2/verification/models/mod_concurrency.py`
  - `/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2/verification/models/mod_inbox_bridge.py`
  - `/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2/verification/models/mod_gates.py`
  - `/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2/verification/models/mod_parse_cleanup_cfg.py`
- 真实代码反例脚本（25 个，全部独立可运行）：
  - `/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2/verification/counterexamples/ce_inv_*.py`

---

## 七、Phase 2 修复后全量复验结果（Wave 3 闭环）

Phase 2 重构完成后，在空白 `HOME` + `PYTHONDONTWRITEBYTECODE=1` 隔离环境下对全量 36 条隐式不变量执行 `python3 verification/run_all.py`（默认 `remediated` 门禁模式），结果 **36 / 36 全部通过（退出码 `0`，空白 `HOME` 0 泄漏）**：

### 7.1 11 条形式化证明（PROVED）持续成立

| 编号 | 领域 | 复验结论 | 探索状态/用例数 | 复验说明 |
| --- | --- | :---: | ---: | --- |
| `INV-TASK-P1` | 任务生命周期 | **PROVED** | 49,152 | `gitlab_projects.py` 阶段标签迁移单阶段性、增删不相交与幂等性持续成立 |
| `INV-TASK-P2` | 任务生命周期 | **PROVED** | 66,072 | 对齐重构后 `hwf_core.state_docs.validate_step_dag()`（经 `task-record.py` 导出），全量 N=1..4 有向图 + 非法/布尔边 100% 等价 |
| `INV-TASK-P3` | 任务生命周期 | **PROVED** | 36,288 | `STATE.md` 压缩强归纳不变式持续成立 |
| `INV-LOCK-P1` | 并发与锁 | **PROVED** | 62 | `flock` 租约互斥强归纳不变式持续成立 |
| `INV-INBOX-P1` | 收件箱与桥 | **PROVED** | 38 | 单源游标单调不减与失败不漏送强归纳不变式持续成立 |
| `INV-BRIDGE-P1` | 收件箱与桥 | **PROVED** | 287 | `secretary.py` `held` 队列至少一次转发与 `standby→active` 转正不丢消息持续成立 |
| `INV-INTENT-P1` | 收件箱与桥 | **PROVED** | 784 | 校准 `reply` 字段与合法 `reference` 枚举后对真实 `task_intent.validate_intent()` 非空真值穷举验证通过 |
| `INV-GATE-P1` | 评审门禁 | **PROVED** | 1,736 | `jev_gates.validate_gates_schema()` 阈值与布尔拒绝完备性持续成立 |
| `INV-GATE-P2` | 评审门禁 | **PROVED** | 21 | `test-evidence.py` `source_unchanged=True` 净零变更持续成立 |
| `INV-CFG-P1` | 配置与工具 | **PROVED** | 240 | 对齐重构后 `role_config.merge_roles_data()`，跨工具零残留与同工具对偶别名互斥清除持续成立 |
| `INV-POLL-P1` | 配置与工具 | **PROVED** | 384 | `poll_backoff.py` 上下界、单调性与成功清零持续成立 |

### 7.2 25 条基线反例（COUNTEREXAMPLE）全量清零（25 / 25 REMEDIATED）

| 编号 | 基线严重度 | 复验状态 | 退出码 | 核心修复与实码阻断证据 |
| --- | :---: | :---: | :---: | --- |
| `INV-GATE-01` | P0 | **REMEDIATED** | 1 | 阶段 1 `arch` 台账不再满足交卷/发布评审；实码拦截 `['缺少独立代码评审记录']` |
| `INV-GUARD-01` | P0 | **REMEDIATED** | 1 | `agy-scheduler-guard.py` 复用 `hwf_core.state_docs`，正确解析真实 `INDEX.md` / `STATE.md` |
| `INV-CLEAN-01` | P0 | **REMEDIATED** | 1 | `.hwf-owner.json` 显式归属 + 路径边界匹配，不再误删活跃任务 `proj-9` 工作树 |
| `INV-TASK-01` | P0 | **REMEDIATED** | 1 | `progress.json` `step['commits']` 跨模块契约统一，正确提取真实 40 位 commit SHA |
| `INV-LOCK-01` | P0 | **REMEDIATED** | 1 | `ActiveWorkGuard` 先写 cooldown 再释放锁，绑定 `(pid, start_time)`，无交接空窗 |
| `INV-LOCK-02` | P0 | **REMEDIATED** | 1 | `wrapup` 统一经 `INDEX_STORE` 持 `INDEX.lock` 原子读写，真并发下保留 `{'task-a': 'done', 'task-b': 'active'}`；`_reset_agy` 不再 diff 全局 `*.db` |
| `INV-PARSE-01` | P0 | **REMEDIATED** | 1 | `INDEX.md` 单元转义覆盖 `\u2028`/`\u2029`/`\x0b`/`\x0c`/`\x85`，`vanish-20` 完整保留 |
| `INV-TASK-02` | P1 | **REMEDIATED** | 1 | `render_steps()` 与 `split_plan()` 状态枚举对齐，不再因「已完成」崩溃 |
| `INV-TASK-03` | P1 | **REMEDIATED** | 1 | `progress()` 在锁内读改写合并，并发步骤状态更新零丢失 |
| `INV-TASK-04` | P1 | **REMEDIATED** | 1 | `_step_merged_in_gitlab()` 强制单号边界匹配，`child_iid=12` 不再误命中 `issue-123` |
| `INV-INBOX-01` | P1 | **REMEDIATED** | 1 | `poll_user_items` 完整翻页后推进水位，`poll_followed_issue` 消除同秒跳过 |
| `INV-BRIDGE-01` | P1 | **REMEDIATED** | 1 | `is_bot_mention` 严格校验本机 `bot_open_id`，不再劫持 `cli_*` 他人机器人；跨项目附件分桶、已关工单终结 |
| `INV-GUARD-02` | P1 | **REMEDIATED** | 1 | agy / omp Shell 守卫按真实命令段校验，拒绝 `# task-record.py` 注释绕过 |
| `INV-GATE-02` | P1 | **REMEDIATED** | 1 | `role-ledger.jsonl` 按仓库/项目隔离，跨仓库裸 `#10` 零串台 |
| `INV-GATE-03` | P1 | **REMEDIATED** | 1 | `_is_debug_or_tiny_exempt()` 严格识别常规升级与拆单约束，3 组伪豁免全返回 `False` |
| `INV-GATE-04` | P1 | **REMEDIATED** | 1 | `_release_tip_commits()` 检查 `base..release` 全部非合并提交，不再被 `-n 1` 漏审 |
| `INV-GATE-05` | P1 | **REMEDIATED** | 1 | `dev-review-loop.py` 剥离代码块围栏、显式升级优先、规范化校验 `#note_` 链接并强制核验 `run.json` |
| `INV-GATE-06` | P1 | **REMEDIATED** | 1 | `test-evidence.py` 合并 `git ls-tree HEAD` 标记 `git rm` 删除并支持同名目录替换清理 |
| `INV-GATE-07` | P1 | **REMEDIATED** | 1 | `jev_gates.apply_gate_updates()` 守住受保护规则不放宽、步长限幅、仓内相对路径与实时冷却表 |
| `INV-PARSE-02` | P1 | **REMEDIATED** | 1 | `task_id_for()` 对 `/` 与 `-` 无歧义编码，三组跨项目 URL 映射为互异 ID |
| `INV-CLEAN-02` | P1 | **REMEDIATED** | 1 | `clean-tmp.py` 活跃任务判定优先且对称，`api-1-i42-dev` 判定 `active=True` 免误删 |
| `INV-CFG-01` | P1 | **REMEDIATED** | 1 | `role_config.py` 深拷贝返回隔离缓存、双向同步别名并校验 `THINKING_LEVELS` |
| `INV-BRIDGE-02` | P2 | **REMEDIATED** | 1 | `task_intent.validate_intent()` 按 `(project, iid)` 去重，合法跨项目同号 batch 通过校验 |
| `INV-GATE-08` | P2 | **REMEDIATED** | 1 | `semantic-lint.py` 禁用 `core.quotePath` 并解码 C 八进制 UTF-8 路径，精准还原 `docs/测试方案.md`、`docs/设计文档.md` |
| `INV-CFG-02` | P2 | **REMEDIATED** | 1 | `test-account.py` `update_account_tags()` 拒绝同次传入互斥套餐标签并抛出 `ValueError` |

### 7.3 Wave 3 反例脚本与验证模型校准记录（如实披露）

在 Wave 3 复验中，我们对以下两处 Phase 1 反例脚本自身的构造瑕疵与两处重构后函数重命名做了如实校准（均只改 `verification/`，未放宽任何生产代码安全校验）：

1. **`verification/counterexamples/ce_inv_bridge_02.py` 与 `verification/models/mod_inbox_bridge.py`**：
   - **原瑕疵**：Phase 1 原脚本构造的 `raw` 使用了非法 schema（外层键 `"items"` 而非 `"actions"`、含多余键 `"project"`/`"reason"`、缺 `"reply"`/`"text"`、用了非法 `"reference": "existing"`），导致在基线 `a686f93` 与重构代码上均在首行严格 schema 校验即被拒绝，并未真正走到批量去重逻辑（同模块 `verify_inv_intent_p1` 亦误写 `"reason"` 导致全量返回 `None`）。
   - **校准与双端验证**：改用 `task_intent.py` 合法严格 schema（`{"action": "batch", "actions": [{"action": "relay", "issue": 10, "mode": "analyze", "reply": "", "reference": "explicit", "evidence": "group/proj-a#10", "text": "..."}, ...]}`），实测单条子动作在基线 `a686f93` 上合法通过、整批在基线 `a686f93` 上因裸 `iid` 去重返回 `None`（真实复现缺陷），而在当前 `refactor/v2` 上返回含 2 项的合法 batch（`rc=1` 确认清零）；同时校准 `verify_inv_intent_p1` 改用 `"reply"` 与合法 `reference` 枚举并加入 `accepted > 0` 非空真值断言。
2. **`verification/counterexamples/ce_inv_lock_02.py`**：
   - **原瑕疵**：Phase 1 原脚本通过 monkeypatch `Path.read_text` 在同一线程内同步重入调用 `tr.index_add()`。当基线 `wrapup.write_index_status()` 未持锁时该重入不会阻塞；但在 Phase 2 为 `wrapup` 正确加上 `INDEX.lock` 排他 `flock` 后，同线程以新 fd 重入请求同一把 `LOCK_EX` 导致测试脚本自身同线程自锁超时。
   - **校准与真并发验证**：改为在 `Path.read_text` 钩子内启动独立后台线程真实并发执行 `tr.index_add("task-b", ...)` 并带有限超时保护（`join(timeout=0.08)` 制造无锁基线的读写空窗，主流程结束后 `join(timeout=5.0)` 核验无死锁）。实测在当前 `refactor/v2` 上后台线程在 `INDEX.lock` 上安全等待至 `wrapup` 释放锁后继续写入，总耗时约 `0.2s`，最终 `INDEX.md` 完整保留 `{'task-a': 'done', 'task-b': 'active'}`（零丢行、`rc=1` 确认清零）。
3. **重构后内部符号适配与 `run_all.py` 门禁升级**：
   - `INV-TASK-P2` 适配 `task-record.py` 导出的 `validate_step_dag()`（保留对旧 `_validate_dag` 的兼容回退）；`INV-CFG-P1` 适配 `role_config.merge_roles_data()`（保留对旧 `_merge_role_entry` 的兼容回退）。
   - `verification/run_all.py` 默认切为 `remediated` 永久防回归门禁模式（要求 11/11 `PROVED` + 25/25 `REMEDIATED`，且严格校验非零退出是由 `AssertionError`/`ValueError` 产生而非 `ImportError`/`AttributeError`/超时），同时保留 `--mode baseline` 供历史基线审计。

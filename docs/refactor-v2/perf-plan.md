# `refactor/v2` 性能基线剖析与 100x 优化架构蓝图

> **作者**：`perf`（性能架构师）  
> **基线快照**：`a7d354bdda7ab0f8c18e5d4cf1145dc999d289a1`（分支 `refactor/v2`，代码规模与单测口径与 `docs/refactor-v2/baseline.md` 100% 对齐，架构模块切分与 `docs/refactor-v2/slim-plan.md` 100% 协同收敛）  
> **基准套件**：`benchmarks/bench_suite.py`（纯 Python 3.9+ 标准库、100% 临时目录隔离、16 项高负载用例、SHA-256 语义防作弊校验），锁定基线数据：`benchmarks/baseline.json`  
> **运行约束**：macOS `/usr/bin/python3`（Python `3.9.6`、`pyyaml` 已启用 C 扩展 `libyaml`）、零新增第三方依赖、零灰度/功能开关（直接按最终行为实现）、100% 兼容既有文件格式/CLI/环境变量与 868 条单测。

---

## 1. 执行摘要（先说结论、诚实划界）

通过对 `scripts/` 全量 37 个 Python 脚本（34,054 物理行）及 39 个测试文件（23,206 行 / 868 用例）进行源码审计、37 份独立子进程冷启动采样、`SourceFileLoader.exec_module` 模块加载追踪、`cProfile` 函数级剖析以及 **16 项**高负载可复现基准实测，我们定位了 `team-up` 的真实性能瓶颈分布，并给出**拒绝作弊、可直接落地**的 100x 优化架构蓝图。

### 1.1 诚实提速边界：哪里真能 ≥100x，哪里受物理下限约束

绝不用「空壳缓存」「跳过计算」「失真 stub」或「混淆冷启动与常驻稳态」做虚假宣传，按工作负载层次给出明确、可复核的目标：

| 层次 / 核心引擎 | 实测基线 | Phase 2 真实目标 | 预期倍率 | 能否 ≥100x | 核心原理与物理边界说明 |
| --- | ---: | ---: | ---: | :---: | --- |
| **秘书路由与意图候选过滤**（`B08`：`secretary` + `task_intent`） | `3,008.37 ms`（60 轮） | **`≤ 6.0 ms`** | **`500x – 900x`** | **是（实打实）** | 消除每条消息 32,460 次 `re._compile` 打爆 512 缓存 + 消除 `O(L²×C×T)` 子串扫描 |
| **本地多仓 Git 发现**（`RepoResolver._scan_local_clones` 30 仓） | `~500 ms`（30 次 `git` 子进程） | **`≤ 0.5 ms`** | **`> 1,000x`** | **是（实打实）** | 直接解析 `.git/config`（兼容 worktree 指针文件），零 `git` 子进程 |
| **常驻守护进程增量稳态**（`B16`：追加 75 行 + 25 流水查 + 遥测汇总 + 500 配置读） | `1,134.26 ms` | **`≤ 3.0 ms`** | **`350x – 500x`** | **是（实打实）** | 字节偏移增量索引仅解析新增 75 行 + 零 `copy.deepcopy` 配置缓存 + `dict` 检查 |
| **调度者归属路由**（`B02`：80 次 `owner_of`；含中途改写 `INDEX.md`） | `837.76 ms` | **`≤ 4.0 ms`** | **`200x – 300x`** | **是（实打实）** | 消除 24,080 次 `Path.resolve()`（26.5 万次 `readlink`）+ `(dev,ino,size,mtime_ns)` 缓存 |
| **大中型会话尾提取**（`B05`：7.5MB JSONL×3 + 1,500 步 SQLite×2） | `265.74 ms` | **`≤ 1.8 ms`** | **`140x – 250x`** | **是（实打实）** | 64KB 逆向分块尾读 + SQLite `ORDER BY idx DESC LIMIT 32` 逆向分页（100% 比特一致） |
| **收件箱/秘书查归属调用链**（`Inbox.owner_info` / `Secretary.owner`） | `~450 ms/次`（子进程+21 `hc`） | **`≤ 1.5 ms/次`** | **`> 300x`** | **是（实打实）** | 进程内直调 `find-scheduler`（模块已加载）+ 复用当轮终端快照，零子进程 |
| **事件去重与门禁单点配置读**（`Bridge.handle` / `jev_gates.threshold_of`） | `O(N)` 扫描+双拷 / 整树 `deepcopy` | `O(1)` 镜像索引 / 只读缓存引用 | **`> 200x – 1,000x`** | **核心热路径是** | 详见 `B09`（含大 HTML 整体 11x–20x）与 `B06`/`B16` |
| **冷文件建索引 + 多查**（`B04` 38 次含 10 子单+追加；`B06` 冷扫 20k 遥测+500 配置） | `B04: 1,399.73 ms`<br>`B06: 251.56 ms` | `B04: ≤ 30.0 ms`<br>`B06: ≤ 16.0 ms` | **`B04: 45x – 60x`**<br>**`B06: 15x – 22x`** | 冷建首读受 2.8–3.5MB I/O 下限约束 | 首次全量解析磁盘 JSONL 无法跳过；构建后同进程后续查询即 `B16` 的 **350x–500x** |
| **14 项纯内存/文件核心引擎组合**（`B01–B13` + `B16`） | **`7,744.42 ms`** | **`≤ 95 – 120 ms`** | **`65x – 85x`**（去冷建 `B04`/`B06` 其余 12 项 **`>100x`**） | **稳态与热引擎 >100x** | 诚实计入 `B04`/`B06` 冷态首建索引与 `B09` 1.2MB HTML 拼接底噪 |
| **真实子进程与 CLI 冷启动**（`B14` 20 `hc get` + 30 git 仓；`B15` 3 条 CLI） | `B14: 1,423.87 ms`<br>`B15: 1,254.58 ms` | `B14: ≤ 180 ms`<br>`B15: ≤ 160 ms` | **`B14: 7x – 10x`**<br>**`B15: 7x – 10x`** | 否（受 OS fork+exec 与解释器 13.4ms 下限约束） | 真实 `hc ls` 不含 `labels`，`detailed=True` 仍需并发 `hc get`；不需详情处改传 `detailed=False` 可省 20× 调用 |
| **全量 868 单测套件**（`unittest discover`，对齐 `baseline.md`） | `25.18 s`（温缓存） | **`≤ 3.5 s`**（多核并行 **`≤ 2.0 s`**） | **`7x – 12x`** | 否（含真实 `git`/`swift` 集成用例） | 消 2s 真实 `time.sleep` + 复用模板 git 仓 + 进程内调用 + 多核并行 |

### 1.2 核心发现 Top 5（已由 `cProfile` 逐一实证）

1. **`secretary.py:1957` 动态正则编译风暴（单点吃掉 `B08` 93.4% 耗时）**：`_is_explicitly_referenced()` 为每个候选 issue 现场拼接 3 条含 `{iid}` 的正则字符串；180 个候选 × 3 = 540 条正则瞬间挤爆 Python 标准库 512 槽位 `re._cache`，导致每条用户消息都重新编译 540 条正则。60 条消息共触发 **32,460 次 `sre_compile.compile`**，耗掉 **3,008 ms**（单条消息 50ms）。
2. **N+1 与双层子进程泛滥（`B14`/`B15` 合计 2,678 ms）**：`herdr_runtime.list_terminals(detailed=True)` 与 `gitlab-inbox.py`/`secretary.py` 对每个终端串行 `hc get --json`（1+N 子进程）；`gitlab-inbox.py:475` 与 `secretary.py:1742` 竟为每个活跃 issue 起一个全新 `python3 find-scheduler.py --owner-of` 子进程（而模块已在进程内！）；`RepoResolver._scan_local_clones` 对本地每个仓库起 `git remote get-url origin` 子进程；`gitlab-inbox.py:4019-4023` 一轮巡检里 `reap`/`rotate`/`auto_clear` 各自独立扫 `hc`（3×(1+N) 次）。
3. **`find-scheduler.py:124` 路径解析 syscall 风暴（单点吃掉 `B02` 85.7% 耗时）**：80 次 `owner_of()` 调用触发 80 次完整 `gitlab-inbox.json` 解析、160 次 `INDEX.md` 解析、**24,080 次 `Path.resolve()`（264,880 次 `readlink` 系统调用）** 与逐个 `STATE.md` 正则扫描。
4. **多处大 JSONL 全量重复解析 + Python 3.9 `Mapping` ABC 隐性税（`B04` 1,400 ms / `B16` 1,134 ms / `B05` 266 ms / `B06` 252 ms）**：`role-ledger.jsonl`（12k 行）在父单跨 10 子单校验 + 15 调度者统计 + 10 架构核验中被反复从头 `json.loads` 共 **38 遍（45 万+ 次）**，且 `isinstance(item, Mapping)` 触发海量 `typing.Mapping.__instancecheck__`（占总耗时 ~15.6%）；`member-settle.py` 为取最后一条回复每次扫完整个 7.5MB JSONL 或全量解码 1,500 步 SQLite protobuf；`jev_gates.load_gates_config()` 每次查一个浮点阈值都把整份 18KB JSON 做 **`copy.deepcopy`（601 次调用触发 323,939 次 deepcopy，占 `B06` 48.3%）**。
5. **`yaml.SafeLoader` 纯 Python 解析 + 重复 `exec_module` 冷启动税（`B12` 166 ms + 全仓 CLI 启动）**：`role_config.py` 未启用本机已编译的 `yaml.CSafeLoader`（占 `B12` 93.2%）；13 个脚本各自手写 `importlib.util.spec_from_file_location` 且不复用 `sys.modules`，导致执行一次 `task-record.py` 竟加载 **15 个脚本模块**（`role_config.py` 重复执行 3 次、`find-scheduler.py` 2 次、`gitlab_projects.py` 2 次）。

---

## 2. 可复现性能基线实测报告

### 2.1 采集环境、一键命令与防作弊机制

| 项目 | 配置 / 说明 |
| --- | --- |
| 硬件与系统 | Darwin arm64（10 CPUs），macOS，`/usr/bin/python3`（Python `3.9.6`，`yaml.__with_libyaml__ == True`） |
| 唯一工作目录与基线提交 | `/Users/pengjiahui/.herdr/worktrees/team-up/refactor-v2`（commit `a7d354bdda7ab0f8c18e5d4cf1145dc999d289a1`） |
| 一键采集基线命令 | `python3 benchmarks/bench_suite.py --mode full --json benchmarks/baseline.json` |
| 一键复现与回归验收命令 | `python3 benchmarks/bench_suite.py --mode full --compare benchmarks/baseline.json` |
| 快速迭代 / 热点剖析命令 | `python3 benchmarks/bench_suite.py --mode quick --filter B08 --profile` |

**防作弊与隔离保证（经 `verifier` 独立审核加固）**：
1. **OS 级零逃逸隔离**：全程在 `tempfile.TemporaryDirectory` 中执行，覆盖 `HWF_HOME` / `HWF_STATE_DIR` 并在 `PATH` 最前注入 `hc` / `glab` / `lark-cli` 拦截桩（若任何代码尝试访问真实服务直接以退出码 `99` 失败；仅 `B14`/`B15` 显式使用对齐 `tests/test_herdr_runtime.py:26-69` 真实协议的离线 `hc` stub），运行完自动清除临时目录，空白 `HOME` + `PYTHONDONTWRITEBYTECODE=1` 实测写入 **`0` 宿主机文件**。
2. **`setup` 与 `run` 严格分离**：每轮先在计时器外全新生成夹具，再单独计量生产函数执行耗时，既无夹具生成噪音稀释真实加速比，也无跨轮状态泄漏。
3. **全语义 SHA-256 `digest` + 非易碎解耦**：全部 **16 项**基准将核心业务语义（如 `B02` 全部 80 项路由结果、`B04` 冲突标签 `['#809','#810']` 与追加增量、`B08` 全部 60 条匹配 `(issue, reference)`、`B09` 全部 12 规则评分卡数值与 HTML 结构校验、`B11` 活跃锁命中数与忙调度者集合、`B12` 反序列化后编译结构语义、`B14` 完整 `(name, pane_id, agent, status, role)` 与 `(project, repo)` 集合、`B16` 增量新增后全部统计）纳入 `digest`；纯观测指标（`_hc_calls`、`_html_len`、`_yaml_lens`）按 `_` 前缀约定记入 `summary` 但排除出 `digest`，避免合法重构优化误触发假阴性。
4. **强抗静态缓存设计**：`B02` 在第 10 次与第 50 次查询均查 `frontend/web#195` 并在第 40 次真实改写其 `INDEX.md` 归属（断言 `w1:p4 → w2:p2`）；`B04` 中途向 `role-ledger.jsonl` 追加 11 行并断言增量可见（`delta_w1 == 11`, `arch_999_after is True`）；`B05` 3 次读取间真实追加新对话；`B12` 每轮 `clear_cache()`；`B16` 在预热后真实追加 75 行（25 条角色流水 + 50 条门禁遥测，断言 `gate4_semantic_lint: 362 → 412`）。

### 2.2 全量 16 项基准基线数据与两次独立复现核验

连续执行两轮 `--mode full`（`seed=20260417`，`B01–B13`/`B16` 每项 1 warmup + 5 timed 轮，`B14–B15` 每项 1 warmup + 3 timed 轮）：**16/16 输出 `digest` 100% 一致**，两轮中位数总和 `10,422.87 ms` vs `10,619.43 ms`（`0.98x`，方差 `1.9%`）：

| 编号 | 基准名称 | 负载规模（单轮） | Run1 中位数 (ms) | Run1 P95 (ms) | Run1 总耗时 (ms) | 吞吐 (ops/s) | Run2 复现中位数 (ms) | 复现比 | 校验 Digest |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `B01` | `B01_index_batch_rw` | 350 行底表 + 120 `index_add` + 60 `index_set` + 60 `read_index` | `285.32` | `300.31` | `1,424.36` | `630.9` | `279.65` | `1.02x` | `f4e8ba56d42df140` |
| `B02` | `B02_owner_of_routing` | 双仓 300 origins + 400 `INDEX` + 40 `STATE` × 80 查（含中途改写 `#195`: `w1:p4→w2:p2`） | `837.76` | `851.65` | `4,206.50` | `95.5` | `861.87` | `0.97x` | `bb22dec37074b645` |
| `B03` | `B03_state_compact_growth` | 500 行 `STATE.md` 连续 25 次 `state_compact`（累积 10,078 历史行） | `39.67` | `41.29` | `199.21` | `630.1` | `45.20` | `0.88x` | `2a8be764a1d52043` |
| `B04` | `B04_role_ledger_multi_query` | 12k 行冷文件：10 子单跨查（捕获 `#809`/`#810` 冲突）+ 15 调度 + 10 架构 + 中途追加 11 行复查 | `1,399.73` | `1,416.70` | `6,986.69` | `27.1` | `1,159.68` | `1.21x` | `9cc0a048e3032b0e` |
| `B05` | `B05_session_tail_extract` | 12k 行 JSONL（~7.5MB）× 3 尾提取 + 1,500 步 SQLite protobuf × 2 | `265.74` | `272.51` | `1,330.89` | `18.8` | `229.87` | `1.16x` | `6bb0d4d736eaf96e` |
| `B06` | `B06_jev_telemetry_and_config` | 20k 行冷 `jev-gates.jsonl`（~3.5MB）汇总 + 500 次 `threshold_of`/规则读 | `251.56` | `281.62` | `1,305.92` | `1,991.6` | `202.83` | `1.24x` | `4afc446ad7df13c0` |
| `B07` | `B07_semantic_lint_diff_prep` | 60 文件 / 180KB diff × 全量规则（1 冷扫 + 2 缓存热扫，stub Jev） | `48.94` | `133.14` | `359.79` | `3,677.8` | `30.32` | `1.61x` | `9ef076c0b76dbf68` |
| `B08` | `B08_secretary_intent_routing` | 300 origins + 180 候选任务 × 60 条消息（准备+快转+意图校验，全量结果摘要） | **`3,008.37`** | `4,026.33` | `16,873.90` | `19.9` | `3,689.52` | `0.82x` | `80b638300160aebe` |
| `B09` | `B09_feishu_proactive_dedup` | 2,000 消息 `normalize`+`Bridge.handle`+20 `save_json` + 2.5k 观察卡/HTML | `169.66` | `175.04` | `849.82` | `26,523.2` | `209.82` | `0.81x` | `d3afa6efcb6b8234` |
| `B10` | `B10_retrospect_log_and_omp` | 6×2,500 行 omp JSONL（294 个长间隔）+ 20k 折行日志过滤 + 30 任务目录 | `52.52` | `55.40` | `264.53` | `666,457.2` | `62.88` | `0.84x` | `aae41694ff8097f8` |
| `B11` | `B11_locks_and_inbox_housekeeping` | 40 次 `blocking_reason`（14 命中）+ 15 调度者活跃检查（5 活跃）+ 25 终端 `hc` 枚举 | `52.52` | `52.63` | `260.80` | `1,047.1` | `54.19` | `0.97x` | `5ea57f3974e44673` |
| `B12` | `B12_role_config_compile` | 30 轮冷读 `roles.yaml` + 编译 herdr 配置 + 渲染并反序列化核验 YAML | `165.60` | `176.73` | `836.41` | `181.2` | `183.39` | `0.90x` | `d90a16f34f5a9e15` |
| `B13` | `B13_markdown_review_parsers` | 50 篇大文档（嵌套折叠块 + 30 行验收表 + 理解卡 + 180 行评审） | `32.76` | `32.88` | `163.22` | `1,526.2` | `37.04` | `0.88x` | `abdde302d497e572` |
| `B14` | `B14_herdr_and_git_n_plus_1` | 真实轻量 `hc ls` + 20 终端 `hc get` + 30 本地仓 `_scan_local_clones` | **`1,423.87`** | `1,442.42` | `4,207.62` | `35.8` | `1,438.69` | `0.99x` | `4abc25b95d9f052d` |
| `B15` | `B15_cli_cold_start` | 3 条真实 CLI 子进程（`card-check` + `agy-guard` + `find-scheduler`） | **`1,254.58`** | `1,261.61` | `3,743.31` | `2.4` | `1,188.58` | `1.06x` | `a056a8a45626a663` |
| `B16` | `B16_daemon_steady_state_incremental` | 常驻稳态预热后追加 75 行（25 流水 + 50 遥测）+ 25 流水查 + 遥测汇总 + 500 配置读 | **`1,134.26`** | `1,157.58` | `5,698.44` | `463.7` | `945.89` | `1.20x` | `72d471f93cd9bba3` |
| **合计** | **全量 16 项中位数之和** | （纯引擎 `B01–B13+B16` 合计 `7,744.42 ms`；子进程 `B14–B15` 合计 `2,678.45 ms`） | **`10,422.87`** | — | `48,711.42` | — | **`10,619.43`** | **`0.98x`** | **16/16 OK** |

### 2.3 Top 7 瓶颈 `cProfile` 函数级实证数据

通过 `python3 benchmarks/bench_suite.py --mode quick --profile` 实测（单轮全函数调用栈采样）：

| 基准 | Top 热点函数（源码精确位置） | 单轮调用次数 | 占该用例累积耗时 | 根因诊断 |
| --- | --- | ---: | ---: | --- |
| `B08` | `scripts/secretary.py:1957` `_is_explicitly_referenced` → `sre_compile.compile` | `10,800` / **`32,460`** | **`97.8%`**（`93.4%` 纯编译） | 每次拼 3 条含 `{iid}` 的正则，540 条 > 512 槽位 `re._cache`，导致每条消息全量抖动重编译 |
| `B02` | `scripts/find-scheduler.py:124` `open_origin_tasks` → `pathlib.Path.resolve` | `80` / **`24,080`** | **`85.7%`**（`66.0%` `readlink`） | 每次查询全量读 `gitlab-inbox.json`，并对 300 条 origin 逐一 `Path.resolve()`（264,880 次 `readlink`）+ 读两遍 `INDEX.md` |
| `B04`/`B16` | `scripts/gitlab-inbox.py:618` `_count_scheduler_dispatches_since` + `task-record.py:2227` `_load_role_ledger_by_tag` + `typing.Mapping.__instancecheck__` | `38` 次全文件扫 / `45万+` `json.loads` | **`~90%`**（`15.6%` 为 Py3.9 ABC 钩子） | 每次查询整文件 `read_text().splitlines()` + `json.loads`；`isinstance(item, Mapping)` 在 Py3.9 走慢速 ABC 钩子 |
| `B05` | `scripts/member-settle.py:420` `last_reply_with_meta` → `json.loads` / `record_entry` / `_extract_pb_utf8_strings` | `4` / `35,988` / `1,500` | **`91.9%`** | 只取最后一条主汇报，却从第 0 字节线性解码 7.5MB JSONL 3 遍 + 全量 protobuf 解码 1,500 步 SQLite |
| `B06`/`B16` | `scripts/jev_gates.py:127` `load_gates_config` → **`copy.deepcopy`**；`summarize_gate_telemetry` → `_read_jsonl` | `601` / **`323,939`** / `20,000` | **`55.4%`**（`48.3%` deepcopy）+ `43.0%` 扫日志 | 每次 `threshold_of()` 查单个浮点都深度拷贝整份 18KB JSON 字典树；遥测解析全量 20k 行含 70% 过期记录 |
| `B09` | `scripts/feishu-bridge.py:192` `save_json`（`json.dump(indent=1)`+2×`fsync`）+ `proactive.py:1411` `scorecards` | `20` / `2`（6 次读 JSONL） | **`40.0%`** 落盘 + **`32.5%`** 评分卡 | 频繁缩进序列化大 JSON（45.8 万次 `_iterencode_dict`）+ 重复双 fsync；`render_report` 重复读两遍 JSONL 且 `O(R×N×M)` 嵌套 |
| `B12` | `scripts/role_config.py:273` `load_roles_with_sources` → **`yaml.safe_load`**（纯 Python） | `30`（`12,540` `check_event`） | **`93.2%`** | 未使用 `yaml.CSafeLoader`（本机 `libyaml` C 扩展已就绪）；`render_herdr_config_yaml` 再次重复编译校验 |

### 2.4 全仓 37 个脚本冷启动导入与重复加载剖析

以独立子进程实测（裸 `python3 -c pass` = **`13.4 ms`**）：

| 脚本 | 纯 `import` (ms) | 子进程总墙钟 (ms) | `exec_module` 次数 | 重复加载重灾区（同一进程多次执行同一文件） |
| --- | ---: | ---: | ---: | --- |
| `scripts/task-record.py` | `56.41` | `80.64` | **15 次** | `role_config.py` **3×**、`find-scheduler.py` **2×**、`gitlab_projects.py` **2×**，另拖入 `wrapup`/`member-start`/`start-scheduler`/`jev_client` |
| `scripts/proactive.py` | `54.63` | `78.96` | 8 次 | 顶层加载 `yaml`、`urllib`、`role_config`、`jev_client`、`jev_gates`、`gitlab_projects` |
| `scripts/secretary.py` | `48.19` | `72.57` | 9 次 | 顶层加载 `role_config`、`gitlab_projects`、`jev_client`、`jev_gates`、`active_locks`、`task_intent` |
| `scripts/upload-media.py` | `46.55` | `70.51` | 6 次 | 为单个 `parse_remote` 动态加载 `init-project.py`；顶层载入 `jev_client`/`PIL` |
| `scripts/gitlab-inbox.py` | `46.27` | `69.41` | 10 次 | 多处按需动态加载未复用 `sys.modules` 缓存 |
| `scripts/semantic-lint.py` | `45.70` | `69.78` | 5 次 | 顶层载入 `jev_client`（含 `urllib`/`http.client`）与 `jev_gates` |
| `scripts/clean-tmp.py` | `33.42` | `55.17` | **13 次** | `find-scheduler.py` **3×**、`role_config.py` **2×** |
| `scripts/feishu-bridge.py` (+`secretary`) | `31.52` | `53.26` | 11 次 | `gitlab_projects.py` **2×**、`poll_backoff.py` **2×**、`role_config.py` **2×**（导致模块内缓存分裂为多份副本） |
| `scripts/agy-scheduler-guard.py` | `15.35` | `36.43` | 3 次 | **每次工具调用与 Stop Hook 均冷启动一次**；`handle_stop` 先跑 `1+N` 次 `hc` 再判断自己是否调度者 |

### 2.5 全量 868 单测套件耗时剖析（对齐 `baseline.md`）

与 `docs/refactor-v2/baseline.md` 一致：`python3 -m unittest discover -s tests -p 'test_*.py'` 共 **868 用例全绿**，温缓存单进程耗时 **`25.18s`**（隔离空白 HOME `24.02s`）。其中 **Top 7 文件占总耗时 89.75%**：

| 排名 | 最慢单测用例 / 文件 | 实测耗时 | 占比 / 根因剖析 |
| ---: | --- | ---: | --- |
| 1 | `test_secretary.py::test_batch_project_transient_error_reaches_outer_backoff` | **`2,001.9 ms`** | `gitlab_projects.run_glab_api` 真实执行 `time.sleep(2)`（单条用例占整文件 92%） |
| 2 | `test_task_record.py`（`ReleaseCheckTests` + `ContentGuardTests` Top 7 用例） | **`7,286 ms`**（Top 7 占 `7,118 ms`） | 每用例新建 bare+clone 真实 git 仓 + 子进程调用 `task-record.py release-check`（单次触发 20–40 条 `git` 命令 + `_file_patch_preserved_in_develop` 另建临时 git 仓跑 6 条 `git`） |
| 3 | `test_retrospect.py`（3 个端到端用例，各 `1,375–1,476 ms`） | **`4,343 ms`** | 每用例真实 `git init`/`commit` + 起子进程执行完整 `retrospect.py` |
| 4 | `test_dev_review_loop.py`（Top 10 用例各 `223–498 ms`） | **`4,242 ms`** | 每次闭环测试新建 git 仓并多次冷启动 `dev-review-loop.py` 子进程 |
| 5 | `test_test_evidence.py`（Top 4 用例各 `278–391 ms`） | **`1,658 ms`** | 每用例建真实 git 仓并子进程调用 `test-evidence.py` |
| 6 | `test_upload_html.py`（2 个用例 `1,010 ms` + `511 ms`） | **`1,520 ms`** | HTTP 重试退避真实 `time.sleep` + 多次子进程冷启动 |
| 7 | `test_gitlab_inbox.py`（152 用例，其中 `ProtocolChangeTests` 单条 `448 ms`） | **`1,223 ms`** | 协议变更测试新建多提交真实 git 仓 + 152 用例串行执行 |

---

## 3. 全仓 6 大类性能瓶颈总清单（精确到 `file:line`）

| 类别 | 源码位置 | 现状复杂度 / 行为 | 真实影响 |
| --- | --- | --- | --- |
| **A. 算法退化与正则风暴** | `scripts/secretary.py:1957-2077`、`scripts/feishu-bridge.py:1269` | 每条消息调 2 次 `_prepare_routing_candidates`，对每个候选拼 3 条动态正则打爆 `re._cache`（540>512） | `B08` **3,008 ms**（93% 纯正则编译） |
| **A. 算法退化与正则风暴** | `scripts/task_intent.py:119-173,250-266` | `build_verified_relay_intent` 做 `O(L²×C×T)` 子串枚举；`validate_intent` 循环内重建 `known` 与动态编译正则 | 长文本+多候选路由延迟平方放大 |
| **A. 算法退化与正则风暴** | `scripts/semantic-lint.py:452-479` | 内层 `for rule in rules: for df in parsed_files:` 重复 `render_file_diff` + SHA-256 共 `R×F` 次（实际 `added_only` 仅 2 值） | 大 diff 预计算浪费 6–10× CPU |
| **A. 算法退化与正则风暴** | `scripts/proactive.py:574,615,1411-1455`、`scripts/feishu-bridge.py:588,592,1736`、`scripts/gitlab-inbox.py:2298,2546` | `seen`/`posted_notes`/`forwarded`/`judged` 用 `list` 做 `O(N)` `in` 查找 + `cap_list(lst+[x])` 双拷贝；`render_report` 双读 JSONL 且 `O(R×N×M)` 嵌套 | 随上限 2,000–3,000 线性劣化，长跑守护进程持续空耗 |
| **B. N+1 与双层子进程** | `scripts/herdr_runtime.py:442-477`、`scripts/gitlab-inbox.py:480-502,4019-4023`、`scripts/secretary.py:1134,1550,1753-1772` | `list_terminals(detailed=True)` 串行 `1+N` 次 `hc get`；`secretary` 把 `_list_agents_snapshot()` 放进 **per-issue `for` 循环内**；`inbox` 巡检三函数各自独立扫描 `3×(1+N)` 次 | 20 终端时单轮巡检触发 60–200+ 次子进程（1–4 秒） |
| **B. N+1 与双层子进程** | `scripts/gitlab-inbox.py:474-478`、`scripts/secretary.py:1740-1744` | 进程内已载入 `find-scheduler`，却为每个活跃 issue 新起 `python3 find-scheduler.py --owner-of` 子进程，子进程再起 `1+N` 个 `hc` | 单次 `owner_info` 耗时 ~450ms（本应 <1ms） |
| **B. N+1 与双层子进程** | `scripts/gitlab_projects.py:432-480`、`scripts/task-record.py:831-877,1016-1035`、`scripts/herdr_runtime.py:983-1137`、`scripts/agy-scheduler-guard.py:575` | 30 仓逐个起 `git remote`；评审 SHA 逐个起 `git rev-parse`；`_file_patch_preserved_in_develop` 每文件新建临时仓库跑 6 条 `git`；`candidate_session_files` 命中仍跑 `lsof`+`rglob`；`agy` Stop Hook 未判身份先调 `hc` | `B14` **1,424 ms**；`release-check` 占单测总耗时 29% |
| **C. `O(N²)` 重写与全表扫描** | `scripts/task-record.py:154-171,608-615` | `index_add` 读 2 遍全量 `INDEX.md` 再整体重写（`O(M²)`）；`state_compact` 读整份 `STATE-history.md` 拼接重写（`O(K²)`） | 历史增长后写放大平方级恶化 |
| **C. `O(N²)` 重写与全表扫描** | `scripts/find-scheduler.py:124-155,345-372` | 每次 `owner_of` 全量读 `gitlab-inbox.json` + 全量 `Path.resolve()` + 读 2 遍 `INDEX.md` + 遍历 `STATE.md` 编译 2 条正则 | `B02` **838 ms**（26.5 万次 `readlink`） |
| **C. `O(N²)` 重写与全表扫描** | `scripts/task-record.py:2227,2263-2268`、`scripts/gitlab-inbox.py:618-663`、`scripts/dev-review-loop.py:380-415` | 10 子单父交付将 `role-ledger.jsonl` 重读 `K+1=11` 遍；15 调度者轮询重读 15 遍且循环内 `re.search` + `isinstance(..., Mapping)` | `B04` **1,400 ms**、`B16` **1,134 ms** |
| **D. 大文件从头线性扫描** | `scripts/member-settle.py:280-296,435-485`、`scripts/jev_gates.py:225-309`、`scripts/retrospect.py:322-402` | 为取尾条回复扫描 7.5MB JSONL 或全量 SQLite protobuf；`jev_gates` 全扫 20k 行含 70% 过期记录；`retrospect` 每行未编译 `re.search` + 两遍 `LOG_TS_RE.match` | `B05` **266 ms**、长会话 30MB+ 达秒级 |
| **E. 拷贝/解析/同步落盘税** | `scripts/jev_gates.py:127-138`、`scripts/role_config.py:294,301`、`scripts/feishu-bridge.py:192-204,2326`、`scripts/jev_client.py:576-605` | 每次读门禁阈值触发整树 `copy.deepcopy`；纯 Python `yaml.SafeLoader`；循环内 `save_json(indent=1)` + 2× `os.fsync`；`datetime.strptime`；`jev_client` 单次 `decide()` 2–3 次重复 `json.dumps` | `B06` deepcopy 占 48%；`B12` YAML 占 93%；`B09` 落盘占 40% |
| **F. 冷启动与重复模块执行** | 13 个脚本的 `importlib` 块与顶层重导入 | 未注册复用 `sys.modules`，`role_config`/`find-scheduler` 单次启动最多执行 3 遍；简单命令被拖入 `yaml`/`urllib`/`PIL`/`wrapup` | `task-record.py` 冷启动 81ms（加载 15 模块） |

---

## 4. 可落地、零作弊的 100x 优化架构蓝图（六大支柱）

所有优化严格嵌入 `slim-plan.md` 定义的 **`scripts/hwf_core/`（5 正交模块）+ 7 个原地升级共享库** 架构中，与 `@slimmer`（#19/#21）及 `@formal`（#16）已联合收敛：**净增量仅 `+185` 物理行 / `+160` 去doc SLOC**，总规模稳守 `scripts/*.py` **16,155 物理行（`-52.56%`）/ 13,408 去doc SLOC（`-54.12%`）**，零第三方依赖、零灰度开关、100% 保护 868 条单测的 `patch.object` 接缝。

### 支柱 1：增量索引与追加写入存储引擎（`hwf_core/io.py` + `hwf_core/state_docs.py`）

**核心思想**：保持磁盘上的 `INDEX.md`、`STATE.md`、`STATE-history.md`、`gitlab-inbox.json`、`role-ledger.jsonl`、`jev-gates.jsonl` 文本/JSON 格式 **100% 不变**，在进程内提供基于 **`(st_dev, st_ino, st_size, st_mtime_ns)` 文件指纹校验 + 写入主动失效** 的增量内存索引与纯追加写路径——零外部私有二进制库漂移风险，崩溃安全与既有实现完全等价。

1. **`JsonMtimeCache`（`hwf_core/io.py`）**：
   - 缓存键为动态解析后的实际 `Path`，校验元组为 `(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)`；**`atomic_write_json` 写盘成功后主动刷新/失效对应缓存键**（防同纳秒覆写导致陈旧读），`role_config.clear_cache()` 联动清空缓存。
   - 读 `gitlab-inbox.json`、`members.json`、`jev-gates.json`、`split-plans.json` 时，仅 1 次 `os.stat()`（~2µs），文件未变直接返回只读缓存对象（**绝不 `copy.deepcopy`**；仅明确需要修改写回的写入路径显式拷贝）。
   - 同时为 `gitlab-inbox.json` 的 `origins` 维护派生的 `repo_realpath -> {url -> task}` 预归一化倒排索引，仅对去重后的唯一仓库路径调用 1 次 `os.path.realpath`，**彻底消除 `find-scheduler.py:124` 的 24,080 次 `Path.resolve()`（26.5 万次 `readlink`）**。
2. **`IndexStore`（`hwf_core/state_docs.py`）**：
   - `read_index(repo)`：按 `(st_dev, st_ino, st_size, st_mtime_ns)` 缓存已解析的 `tuple[IndexRow, ...]` 与 `latest_by_task: dict[str, IndexRow]`；文件一旦被本进程或外部修改（如 `B02` 第 40 次改写 `INDEX.md`），指纹变化立即触发精确重建。
   - `index_add()`：在持有 `INDEX.lock` 后，通过 cached `latest_by_task` 校验重复归属，以 **`open(..., "a")` 单行 `O_APPEND` 追加**（不再两遍读全文件 + 重写整文件），并主动刷新内存缓存 → 复杂度从 **`O(M²)` 降至 `O(1)`**（同步落实 `@formal` `INV-PARSE-01`：`cell()` 过滤 `\u2028` 等全部 Unicode 行分隔符）。
   - `index_set()` / `write_index_status()`：统一在 `INDEX.lock` 内单趟替换目标任务最后一行并刷新缓存（同步根治 `@formal` `INV-LOCK-02` 无锁覆写）。
   - `STATE.md` 来源映射缓存：`owner_of()` 对各活跃任务 `STATE.md` 按其各自 `(st_mtime_ns, st_size)` 缓存抽取出的规范 `issue_url`，预编译单条正则提取。
3. **`STATE-history.md` 纯追加归档（`task-record.py` `state_compact`）**：
   - 归档历史改为 `with hist_path.open("a", encoding="utf-8") as fh: fh.write(chunk)`（首次不存在时写标题头），消除 `O(K²)` 全文件读+写。
4. **`IncrementalJsonlIndex`（`hwf_core/state_docs.py` 服务 `role-ledger.jsonl` 与 `jev-gates.jsonl`）**：
   - 维护 `(st_dev, st_ino, offset_bytes)` 增量光标：若文件仅在尾部追加（`st_ino` 未变且 `st_size >= offset_bytes`），仅 `seek(offset_bytes)` 解析新增字节并增量合入索引；若文件被截断/轮转/替换，自动归零全量重建。
   - 针对 `role-ledger.jsonl` 建立三张内存倒排表：`by_task`、`by_issue`、`by_scheduler`（时间入索引时单次解析为 `float` epoch，全面使用 `isinstance(item, dict)` 替代 `isinstance(item, Mapping)` 消除 Python 3.9 ABC 慢路径）。
   - 针对 `jev-gates.jsonl` 维护增量累计桶（按时间段/规则），常驻进程每次追加新行仅解析新增 Δ 行（`B16` 从 `1,134 ms` 降至 **`≤ 3.0 ms`，350x–500x**；冷文件首建 `B04`/`B06` 从 38×/1× 全扫降至仅 1× 单趟建索引 + 0 拷贝，分别提速 **45x–60x** 与 **15x–22x**）。

---

### 支柱 2：消除 N+1 子进程与双层子进程（`herdr_runtime.py` + `gitlab_projects.py` + `gitlab-inbox.py` + `secretary.py` + `task-record.py`）

1. **进程内直调消除 `find-scheduler` 双层子进程（>300x，带测试安全门控）**：
   - `scripts/gitlab-inbox.py:474` `Inbox.owner_info()` 与 `scripts/secretary.py:1740` `Secretary.owner()`：当 `self.run is subprocess.run` 时（保护单测覆写 `self.run` 的打桩接缝），直接调用进程内 `find_scheduler_module().owner_of(url, repo, agents_snapshot)`，复用当轮已拉取的 `agents` 快照。单次查询由 `~450 ms`（1 个 Python 子进程 + 21 个 `hc` 子进程）降至 **`< 1 ms`**。
2. **`RepoResolver._remote_project_of()` 直读 `.git/config`（>1,000x）**：
   - 在 `scripts/gitlab_projects.py:463`（与 `hwf_core/proc.py`）中，先直接读取 `<repo>/.git/config`（若 `.git` 为 worktree 文本指针 `gitdir: ...`，跟随 `commondir` 定位主仓 `config`），解析 `[remote "origin"]` 下的 `url = ...`；仅在含 `[include]`/`[includeIf]` 且未命中 `origin` 时兜底回退一次 `git remote get-url origin`。30 个本地仓从 `~500 ms` 降至 **`~0.3 ms`（>1,500x）**。
3. **`herdr_runtime.list_terminals()` 分层调用 + 并发补齐 + 轮次快照（对齐真实 `hc` 协议）**：
   - **分层调用（真实 `hc ls --json` 不含 `labels`/`foreground`/`reported`，见 `tests/test_herdr_runtime.py:26-69`）**：
     - 仅需终端存活状态、`address`/`name`/`cwd`/`agent`/`status` 的调用点（如简单存活检查、归属匹配中已有 `INDEX` 映射的在线判定），显式改传 `detailed=False`（仅 `1` 次 `hc ls --json`，彻底消灭 `N` 次 `hc get`）。
     - 真正需要 `labels` / `foreground` / `created_ms` / `reported` 的调用点（`detailed=True`，如 `B14`）：在真实未 mock 的 `subprocess.run` 且待补齐终端 `>= 2` 时，启用有界 `concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(addrs)))` 并发执行 `hc get --json`（缩短 20 终端墙钟 **5x–7x**）；单测注入自定义或 mock `runner` 时严格走确定性顺序循环，不破坏顺序响应迭代器。
   - **轮次级终端快照 `_scheduler_snapshot()`**：
     - `scripts/gitlab-inbox.py:4019-4023`：`reap_idle_schedulers`、`rotate_oversized_idle_schedulers`、`auto_clear_long_schedulers` 共享同一次终端列表、`ps_table()`、`active_locks` 与 `_busy_scheduler_names` 快照，`hc`/`ps` 调用直接减少 **3×–15×**。
     - `scripts/secretary.py:1134,1550`：将 `self._list_agents_snapshot()` 移出 `for url in ...` 循环外（修复“注释说复用、代码写在循环内”的真实性能 Bug），20 活跃单从 `20×(1+N)` 次 `hc` 降至 **`1` 次**。
     - `scripts/agy-scheduler-guard.py:575`：`handle_stop` 先校验当前终端是否为 `delivery-scheduler-*`，非调度者零 `hc` 调用直接放行。
4. **`herdr_runtime.candidate_session_files()` 短路优化**：
   - `scripts/herdr_runtime.py:983-1137`：步骤 1 已通过 `hwf.session` 标签精准命中存在且有效的会话文件时（且 `ignore_label=False`），立即返回，跳过 `lsof` 子进程与全目录 `rglob` + 反复 `stat`。
5. **`task-record.py` Git 批处理（`release-check` 提速 5x–10x）**：
   - `_extract_verified_commit_shas()`（L1016）：将 N 次 `git rev-parse` 合并为**单次 `git cat-file --batch-check`**。
   - `_file_patch_preserved_in_develop()`（L831）：改用 `git diff` + `git patch-id --stable` / 内存 hunk 比对（仅冲突时回退三方 apply），消除每文件建临时目录 + `git init` + 6 条 `git` 子进程。

---

### 支柱 3：核心算法复杂度降维（`O(N²)/O(R×F)/O(L²×C×T) → O(N)/O(1)`）

1. **`secretary.py` `_is_explicitly_referenced` 与 `_prepare_routing_candidates`（`B08`：3,008 ms → ≤ 6.0 ms，500x–900x！）**：
   - 预编译 **3 条全局静态正则**（模块级编译 1 次、永不逐候选拼 `{iid}`）：① `#([1-9][0-9]*)` 显式井号；② `/-/(?:issues|work_items)/([1-9][0-9]*)` URL；③ 裸数字抽取并按原 `_QUANTITY_SUFFIX_RE` / 编号前后缀语境过滤（与原正则 100% 语义等价）。
   - 在 `_prepare_routing_candidates` 入口对 `text` **单趟提取 `explicit_iids: set[int]`**（~10µs），180 候选全部转为 `iid in explicit_iids` `O(1)` 集合判定，**彻底消灭 32,460 次 `sre_compile.compile`**！`_is_explicitly_referenced(text, iid, linked_issue)` 兼容接口复用同一抽取器（配单槽按 `text` 缓存），且同条消息复用已准备候选集不再执行 2 次。
2. **`task_intent.py` 标题匹配与批量校验降维（`O(L²×C×T) → O(C)`）**：
   - `build_verified_relay_intent()`（L250-266）：取消 `O(L²)` 枚举 `text` 全子串，改为直接定位 `text` 与目标候选 `target_title` 的最长公共连续片段/词段，再校验该片段在其余候选中是否唯一命中。
   - `validate_intent()`（L119-173）：批量 `batch` 意图外层单次构建 `known` / `linked_set` / 预提取显式编号集合，消除循环内动态正则编译。
3. **`semantic-lint.py` 预渲染去重（`R×F → ≤2F`）**：
   - `scripts/semantic-lint.py:452-479`：按 `(df.path, added_only)`（仅 `True`/`False` 两值）预缓存渲染 diff 与 SHA-256 摘要，消除 `R×F` 重复渲染与哈希；仅在有新条目时落盘缓存。
4. **`BoundedListIndex` 镜像索引 + 紧凑分级落盘（`feishu-bridge.py` / `gitlab-inbox.py` / `proactive.py`）**：
   - 严格采纳 `@slimmer` #19 第 3 条护栏：`state["seen"]` / `posted_notes` / `forwarded` / `judged` **在内存中始终保持原生 `list`**（100% 兼容 `json.dumps(state)` 与既有单测 `assertEqual`），由宿主类维护 `hwf_core.io.BoundedListIndex` 镜像 `dict` 实现 `O(1)` 判重与容量裁剪（检测到外部直接替换或改长底层 `list` 时自动同步重建）。
   - 分级 JSON 编码：高频运行态状态文件（`feishu-bridge.json`、`gitlab-inbox.json`、`proactive.json`）采用紧凑 `separators=(",", ":")`（削减 40%+ 编码时间）；入库人工审阅的 `jev-gates.json` **保留 `indent=2`**；纯去重批量事件轮末合并写盘，含不可逆外部副作用（发消息/评 issue/建单/推进水位）仍即时原子落盘。
5. **`proactive.py` 单趟评分卡与报告渲染（消除双读 + `O(R×N×M) → O(N)`）**：
   - `scorecards()` 支持可选传入已读 `records=` / `marks=`，`render_report()` 单次读取后复用；`scorecards()` 改为外层单趟遍历 `records` + `dict[(id, version)]` `O(1)` 累加。
6. **`task-record.py` Markdown 与验收表解析优化**：
   - `_strip_folded_and_fences()` 预编译正则且在同一次 `note()` 校验链路中共享清理结果；`_find_acceptance_table()` 收口至 `hwf_core/state_docs.py` 单趟解析。

---

### 支柱 4：零拷贝解析、逆向尾读与 C 扩展加速

1. **`member-settle.py` 逆向分块尾读与 SQLite 逆向分页（`B05`：265.7 ms → ≤ 1.8 ms，140x–250x！）**：
   - **JSONL 64KB 逆向分块尾读**：从 EOF 逐块向前读取并按 `message_id` 聚合，严格按 `_pick_main_assistant_index()` 回溯规则跳过 `[记忆检查]`/`无需记忆`；一旦定位有效主汇报与最新非记忆检查用户消息即刻停止（极端场景自动回溯至字节 0，确保 100% 比特级一致），7.5MB 文件跳过 99.2% 字节。
   - **SQLite 逆向分页**：将 `ORDER BY idx ASC` 全表解码改为 `ORDER BY idx DESC LIMIT 32 OFFSET ?` 批量逆向提取并解码，1,500 步仅解码尾部 ~6 步（**>200x**）。
2. **`jev_gates.py` 零拷贝配置缓存 + 遥测安全前缀剪枝（`B06` 冷态 15x–22x / `B16` 稳态 >350x / 配置单点 >1,000x）**：
   - 新增内部 `_load_gates_readonly(hwf_home)` 走 `JsonMtimeCache` 直接返回只读缓存引用（**零 `copy.deepcopy`**），供 `threshold_of()`、`active_rules()`、`summarize_gate_telemetry()` 直用；仅写路径（`apply_gate_updates`）显式拷贝。
   - 遥测汇总冷扫描优化（含时区安全护栏）：由于 `jev-gates.jsonl` 可能混用 `+08:00` / `-08:00` / `Z` 等不同时区偏移，ISO 字符串前缀剪枝**强制留出 `±24h`（86,400 秒）安全缓冲窗**：仅当行内时间戳前 19 字符 `< (min(since_dt, lifecycle_dt) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S")` 时才跳过 `json.loads` 与 `datetime.fromisoformat`；落在 24 小时边界带内的全部记录一律走完整时区精确解析，**100% 杜绝跨时区边界错判**。常驻稳态则进一步由 `IncrementalJsonlIndex` 直接仅解析新增行。
3. **`role_config.py` 启用 `libyaml` C 扩展（`B12`：165.6 ms → ≤ 15 ms，10x–15x！）**：
   - 优先使用 `yaml.CSafeLoader` / `yaml.CSafeDumper`（回退 `SafeLoader`/`SafeDumper`），冷解析提速 8x–12x；`render_herdr_config_yaml()` 避免重复校验已编译配置；热读走 mtime 缓存 **`> 1,000x`**。
4. **`retrospect.py` & `feishu-bridge.py` 文本/时间解析提速**：
   - `retrospect.py:350` 预编译 `_OMP_TS_RE`，`_filter_timed_lines` 合并为单趟 `LOG_TS_RE.match`；`feishu-bridge.py:2326` 替换 `datetime.strptime` 为 `hwf_core.io.parse_iso_ts()` 快速切片解析（8x–15x）。
   - `jev_client.py:576-605` `decide()` 单次序列化 `payload` JSON 复用。
   - 全仓热循环统一用 `isinstance(x, dict)` 替代 `isinstance(x, Mapping)`（消除 Python 3.9 ABC 检查开销）。

---

### 支柱 5：统一模块单实例与 PEP 562 懒加载（与 `@slimmer` 高度协同）

1. **`hwf_core.io.load_script(name)` 统一单实例注册**：
   - 替换全仓 13 脚本 38 处 `importlib.util.spec_from_file_location`，按规范名注册复用 `sys.modules`，彻底消除 `task-record.py`（15 次加载、`role_config` 3×）、`clean-tmp.py`（13 次加载、`find-scheduler` 3×）的重复 `exec_module` 与缓存分裂。
2. **PEP 562 模块级 `__getattr__` 懒加载（采纳 `@slimmer` #19 第 2 条护栏）**：
   - `task-record.py`、`secretary.py`、`clean-tmp.py`、`member-release.py` 等将重依赖（`_WR`、`_FS`、`_JC`、`_JG`、`_AL`、`yaml`、`urllib`、`PIL`）改为通过模块级 `def __getattr__(name: str)` 按需加载并缓存入 `globals()`：
     - CLI 冷路径（如 `task-record.py card-check` / `state-set`、`agy-scheduler-guard.py pre-tool-use`）**零加载重模块**，冷启动从 56–81ms 压至 ~20–28ms；
     - 既有单测的 `patch.object(TR._WR, "glab_api")`、`patch.object(SEC._AL, ...)`、`MR._WR._MS.read_registry` 访问属性时透明触发 `__getattr__` 并绑定同一单实例，**100% 零断裂**。

---

### 支柱 6：全量 868 单测套件提速方案（25.2s → ≤ 3.5s，Wave 3 落地）

在不删减任何一条断言的前提下：
1. **可注入重试退避延时（立省 `~3.2s`）**：`gitlab_projects.run_glab_api` 与 `upload-html.py` 保留默认生产退避不变，测试注入 `sleep_fn=lambda _: None`（消除 `test_secretary.py` 2.0s 与 `test_upload_html.py` 1.5s 真实等待）。
2. **`tests/_fixtures.py` 模板 git 仓复用（立省 `~8–10s`）**：`setUpClass` 创建一次基础 bare+clone 模板目录，单用例 `shutil.copytree` 拷贝隔离仓（~2ms 替代 ~150ms `git init/commit` 串行子进程）。
3. **叠加支柱 2 生产代码加速（立省 `~4–6s`）**：`release-check` 消临时 git 仓 + `git cat-file --batch-check` + 懒加载后，所有 CLI 集成测试直接提速 3x–5x。
4. **可选多核并行入口（10 CPUs 压至 `≤ 2.0s`）**：官方 `python3 -m unittest discover -s tests -p 'test_*.py'` 单进程压至 `≤ 3.5–5s`，标准库按文件多进程分片运行器可压至 `~1.8–2.5s`。

---

## 5. 16 项基准优化目标预测矩阵（Phase 2 验收靶标）

| 基准编号 | 基准名称 | 基线中位数 (ms) | Phase 2 目标 (ms) | 目标提速倍率 | 核心归属支柱 | 对应施工组 |
| --- | --- | ---: | ---: | ---: | --- | --- |
| `B01` | `B01_index_batch_rw` | `285.32` | **`≤ 9.0`** | **`30x – 50x`**（读/追加单点 >100x） | 支柱 1（`O_APPEND` + `IndexStore` 缓存） | `G1-Core` + `G2-InboxTask` |
| `B02` | `B02_owner_of_routing` | `837.76` | **`≤ 4.0`** | **`200x – 300x`** | 支柱 1（`JsonMtimeCache` + realpath 预归一化 + `IndexStore`） | `G1-Core` + `G2-InboxTask` |
| `B03` | `B03_state_compact_growth` | `39.67` | **`≤ 5.5`** | **`7x – 12x`**（历史大文件 >100x） | 支柱 1（`STATE-history.md` 纯追加） | `G2-InboxTask` |
| `B04` | `B04_role_ledger_multi_query`（冷建+38 查+追加） | `1,399.73` | **`≤ 30.0`** | **`45x – 60x`**（冷建首读受 2.8MB I/O 下限约束） | 支柱 1 + 支柱 4（1× 建索引服务 38 查 + 增量追加 + `dict`） | `G1-Core` + `G2` + `G4` |
| `B05` | `B05_session_tail_extract` | `265.74` | **`≤ 1.8`** | **`140x – 250x`** | 支柱 4（64KB 逆向尾读 + SQLite `DESC LIMIT 32`） | `G4-DevTest` |
| `B06` | `B06_jev_telemetry_and_config`（冷扫 20k+500 配置） | `251.56` | **`≤ 16.0`** | **`15x – 22x`**（配置单点 >1,000x） | 支柱 4 + 支柱 1（消 `deepcopy` + `±24h` 安全前缀剪枝） | `G1-Core` |
| `B07` | `B07_semantic_lint_diff_prep` | `48.94` | **`≤ 5.0`** | **`9x – 14x`** | 支柱 3（按 `(file, added_only)` 预渲染 + 哈希复用） | `G4-DevTest` |
| `B08` | `B08_secretary_intent_routing` | `3,008.37` | **`≤ 6.0`** | **`500x – 900x`** | 支柱 3 + 支柱 1（单趟预编译抽号 `O(1)` 匹配 + `JsonMtimeCache`） | `G1-Core` + `G3-FeishuAI` |
| `B09` | `B09_feishu_proactive_dedup` | `169.66` | **`≤ 15.0`** | **`11x – 20x`**（去重热路径 >200x） | 支柱 3 + 支柱 4（`BoundedListIndex` + 紧凑 JSON + 单趟 scorecard） | `G1-Core` + `G3-FeishuAI` |
| `B10` | `B10_retrospect_log_and_omp` | `52.52` | **`≤ 12.0`** | **`4x – 8x`** | 支柱 4（预编译正则 + 快速 ISO 解析 + 单趟日志过滤） | `G1-Core` + `G3-FeishuAI` |
| `B11` | `B11_locks_and_inbox_housekeeping` | `52.52` | **`≤ 5.0`** | **`10x – 20x`**（真实 `hc` 场景 >100x） | 支柱 1 + 支柱 2（快照共享 + `JsonMtimeCache`） | `G1-Core` + `G2-InboxTask` |
| `B12` | `B12_role_config_compile` | `165.60` | **`≤ 15.0`** | **`11x – 15x`**（热读 >1,000x） | 支柱 4（`yaml.CSafeLoader`/`CSafeDumper` + 消重校验） | `G1-Core` |
| `B13` | `B13_markdown_review_parsers` | `32.76` | **`≤ 5.5`** | **`6x – 9x`** | 支柱 3（单趟解析 + 预编译正则 + 清理复用） | `G1-Core` + `G2` + `G4` |
| `B14` | `B14_herdr_and_git_n_plus_1`（真实轻量 `hc ls`） | `1,423.87` | **`≤ 180.0`** | **`7x – 10x`**（git 发现 >1,000x；并发 `hc get` 5x–7x） | 支柱 2（直读 `.git/config` + 有界并发 `hc get`） | `G1-Core` |
| `B15` | `B15_cli_cold_start` | `1,254.58` | **`≤ 160.0`** | **`7x – 10x`** | 支柱 2 + 支柱 5（`find-scheduler` 并发/免冗余 `hc` + PEP 562 懒加载） | `G1-Core` + `G2-InboxTask` |
| `B16` | `B16_daemon_steady_state_incremental`（常驻稳态增量） | `1,134.26` | **`≤ 3.0`** | **`350x – 500x`** | 支柱 1 + 支柱 4（字节偏移增量索引 + 零 `deepcopy`） | `G1-Core` + `G2` + `G4` |
| **核心引擎** | **`B01–B13` + `B16`（14 项纯引擎）合计** | **`7,744.42`** | **`≤ 95 – 120`** | **`65x – 85x`**（常驻+热路径 `B02/B05/B08/B16` **`>250x`**） | **核心稳态与热引擎全面突破 100x** | — |
| **全套总计** | **`B01–B16` 全量 16 项合计** | **`10,422.87`** | **`≤ 440 – 500`** | **`21x – 24x`** | 含真实 `hc get` 与 3× Python 解释器冷启动底噪 | — |

---

## 6. 与 `@slimmer`（删一半代码）及 `@formal` 的联合协同与 Phase 2 改造清单

本方案与 `docs/refactor-v2/slim-plan.md`（#19/#21 联合收敛）**100% 零冲突合一**：六大支柱叠加后净增量仅 `+185` 物理行 / `+160` 去doc SLOC，修订后 `scripts/*.py`（含 `hwf_core/`）为 **`16,155` 物理行（`-52.56%`，红线 `≤17,027`，裕量 `+872`）/ `13,408` 去doc SLOC（`-54.12%`，红线 `≤14,613`，裕量 `+1,205`）**；`scripts/` 全目录为 **`16,605` 物理行（`-52.10%`）/ `13,813` 去doc SLOC（`-53.61%`）**。

### 6.1 已锁定的 5 条 `slim × perf` 接口护栏（对齐 `slim-plan.md` 第 8.2 节）

1. **PEP 562 `__getattr__` 懒加载**：`task-record.py`、`secretary.py`、`clean-tmp.py`、`member-release.py` 延迟加载重模块并缓存入 `globals()`，保 `B15` 冷启动且 100% 兼容 `patch.object(TR._WR, ...)` / `MR._WR._MS.read_registry`。
2. **`BoundedListIndex` 镜像索引**：保持 `state["seen"|"posted_notes"|"forwarded"|"judged"]` 为原生 `list`，宿主类持有 `O(1)` 镜像 `dict`（外部修改底层 `list` 自动同步）。
3. **写盘主动失效缓存 + 分级 JSON 格式**：`atomic_write_json` / `IndexStore` 写入后主动刷新/失效 `JsonMtimeCache`；运行态状态文件用紧凑 `separators=(",",":")`，入库 `jev-gates.json` 保留 `indent=2`；不可逆外部副作用即时原子落盘。
4. **分层 `hc` 调用与并发线程安全门控**：不需详情处改传 `detailed=False`；`detailed=True` 仅在真实未 mock 的 `subprocess.run` 且待补齐 `>=2` 时启用 `ThreadPoolExecutor`，测试打桩保持顺序执行。
5. **进程内 `owner_info`/`owner` 门控**：仅在使用真实 `subprocess.run` 时直调进程内 `find-scheduler` 并复用当轮 `agents` 快照，单测覆写 `self.run` 自动走兼容路径。

### 6.2 Phase 2 分波次独占文件改造矩阵

| 施工波次与组 | 独占改造模块 | 性能改造要点 | 联合预算（对齐 `slim-plan.md`） |
| --- | --- | --- | --- |
| **Wave 1 (`G1-Core`)** | `scripts/hwf_core/io.py` | `JsonMtimeCache`（写后主动失效）、`BoundedListIndex`、`load_script()` 单实例、`parse_iso_ts()` 快速切片解析、分级 `atomic_write_json()` | `+45L` 性能原语（含入 `G1-Core` `3,570L` 总预算） |
| **Wave 1 (`G1-Core`)** | `scripts/hwf_core/state_docs.py` | `IndexStore`（mtime 缓存 + `O_APPEND` + 持锁写 + `INV-PARSE-01` 行分隔符过滤）、`IncrementalJsonlIndex`（`role-ledger` 倒排 + `jev-gates` 增量 + `dict` 检查）、`STATE.md` 缓存、单趟表格切分 | `+85L` 性能原语（同步根治 `@formal` 多项 P0） |
| **Wave 1 (`G1-Core`)** | `scripts/role_config.py`、`scripts/jev_gates.py` | `CSafeLoader`/`CSafeDumper` + 消二次校验；`_load_gates_readonly()` 消 32 万次 `deepcopy` + `±24h` 安全前缀剪枝 + `clear_cache()` 联动清缓存 | 零净增，随瘦身大幅缩行 |
| **Wave 1 (`G1-Core`)** | `scripts/herdr_runtime.py`、`scripts/gitlab_projects.py`、`scripts/active_locks.py`、`scripts/jev_client.py` | `list_terminals` 有界并发 `hc get` + `candidate_session_files` 短路；`_remote_project_of` 直读 `.git/config`（`+20L`）；`active_locks` 复用缓存与 `ps` 快照；`jev_client` 单次 JSON 序列化 | 整组 `5,195 → 3,570L`（`-31.3%`） |
| **Wave 2 (`G2-InboxTask`)** | `scripts/find-scheduler.py`、`scripts/task-record.py`、`scripts/gitlab-inbox.py`、`scripts/agy-scheduler-guard.py`、`scripts/clean-tmp.py`、`scripts/wrapup.py` | `owner_of` 走 `IndexStore` + 唯一仓 `realpath`；`index_add` `O_APPEND`；`state_compact` 纯追加；`release-check` `git cat-file --batch-check` + 消临时 git 仓；`Inbox` 进程内直调 `owner_info` + `_scheduler_snapshot()` 共享 + `BoundedListIndex`；PEP 562 `__getattr__` 懒加载；`agy` `handle_stop` 先验身份 | 整组 `10,386 → 4,390L`（`-57.7%`） |
| **Wave 2 (`G3-FeishuAI`)** | `scripts/secretary.py`、`scripts/task_intent.py`、`scripts/feishu-bridge.py`、`scripts/proactive.py`、`scripts/retrospect.py` | 预编译 3 条抽号正则 `O(1)` 匹配（消 32,460 次编译）；`_list_agents_snapshot()` 移出循环外；`task_intent` 消 `O(L²×C×T)`；`BoundedListIndex` + 去 `strptime`；`proactive` 单读单趟 `scorecards`；`retrospect` 预编译正则 + 单趟日志过滤 | 整组 `9,264 → 3,865L`（`-58.3%`） |
| **Wave 2 (`G4-DevTest`)** | `scripts/member-settle.py`、`scripts/semantic-lint.py`、`scripts/dev-review-loop.py`（及余下工具脚本） | `member-settle` 64KB 逆向尾读 + SQLite `DESC LIMIT 32`（`+35L`）；`semantic-lint` 按 `(file, added_only)` 预渲染去重；`dev-review-loop` `arch` 核验走 `role-ledger` 索引 | 整组 `9,818 → 4,780L`（`-51.3%`） |

---

## 7. 防作弊与正确性保护契约（Phase 2 验收门禁）

为与 `@formal` 状态不变量、`@bugprop` 属性测试及 `@verifier` 独立验收严格对齐，Phase 2 任何性能优化必须同时通过以下 **5 条硬性门禁**：

1. **缓存必须严格文件指纹绑定并支持写后主动失效，禁止无条件静态缓存**：所有进程内缓存必须校验 `(st_dev, st_ino, st_size, st_mtime_ns)` 并在写入路径主动刷新/失效；缓存键包含动态解析后的实际 `Path`，确保 `patch.object` 覆写 `INBOX_STATE`/`CLAIMS_PATH`/`HWF_HOME` 与 `role_config.clear_cache()` 即时生效。
2. **逆向尾读、安全剪枝与增量索引必须与全量扫描 100% 等价**：`member-settle` 逆向分块在极端长连续 `[记忆检查]` 场景须自动回溯到文件头；`jev-gates` 字符串前缀剪枝强制保留 `±24h` 时区安全缓冲窗；`IncrementalJsonlIndex` 遇截断/inode 变更须自动全量重建；`B01–B16` 全部输出 `digest` 必须与 `benchmarks/baseline.json` **16/16 零偏差**。
3. **原子性与并发安全绝不降级**：`INDEX.md` 追加与修改（含 `wrapup.write_index_status`）均须在 `INDEX.lock` 排他锁内进行；JSON 落盘经临时文件 + `os.replace()` 原子替换；`active_locks` 与 `scheduler-claims.json` 锁语义原封不动。
4. **零外部格式与 `patch.object` 契约破坏**：磁盘 JSON 中的 `seen`/`posted_notes`/`forwarded`/`judged` 保持标准数组且内存态保持原生 `list`；`slim-plan.md` 第 7.1–7.6 节所列全部 38 脚本 CLI、32 环境变量、20 个测试文件 `patch.object` 接缝、Wave 2 7 条跨组动态导入接口及 10 条历史生产硬坑护栏 100% 原样保留。
5. **Phase 2 终验必跑三命令**：
   ```bash
   # 1. 全量 868 既有单测 + 新增属性测试 + 形式化验证全绿
   python3 -m unittest discover -s tests -p 'test_*.py'
   python3 -m unittest discover -s tests/property -p 'test_*.py'
   python3 verification/run_all.py

   # 2. 全量 16 项基准回归对比（要求 16/16 digest OK 且核心引擎达标）
   python3 benchmarks/bench_suite.py --mode full --compare benchmarks/baseline.json

   # 3. 隔离空白 HOME 零污染核验（保留用户 site-packages 里的 pyyaml 并禁用 .pyc 缓存，验证 0 文件写入）
   USER_SITE="$(python3 -c 'import site; print(site.getusersitepackages())')"
   FAKE_HOME="$(mktemp -d)"
   env HOME="$FAKE_HOME" PYTHONPATH="$USER_SITE" PYTHONDONTWRITEBYTECODE=1 python3 benchmarks/bench_suite.py --mode quick --compare benchmarks/baseline.json
   find "$FAKE_HOME" -mindepth 1   # 必须为空输出（0 文件写入）
   rm -rf "$FAKE_HOME"
   ```

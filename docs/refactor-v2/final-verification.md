# refactor/v2 最终全仓独立验收报告（verifier）

- 验收时间：2026-12-13 17:25（北京时间）
- 对象：分支 `refactor/v2`，HEAD `8c5682c`，加上 29 个未提交的改动文件（Wave 2/3 产出和第二轮精简），外加本报告
- 对照基线：`a686f93`（第一阶段检查点，脚本内容和 `a7d354b` 基线一致），计量口径完全沿用 `docs/refactor-v2/baseline.md`
- 隔离环境：所有命令都在空白临时 `HOME` + `PYTHONDONTWRITEBYTECODE=1` 下运行，`PYTHONPATH` 只额外加了本机用户 site-packages（提供 `yaml`/`PIL`）
- 拍板口径（#75）：6 条“减半”行数红线和防作弊红线（平均行长 ≤58、超 120 字符 ≤2%、分号拼行 0、不搬家、38 个原路径全保留）是**强制门槛**；AST 语句数改为**如实披露的参考项**

## 结论：按 #75 门槛通过；有一项“等效压行”风险请拍板

| 验收项 | 结论 |
| --- | --- |
| 1. 全量测试 967 项 | ✅ 967/967 通过 |
| 2. 完整模式性能基准 16 项 | ✅ 16/16 摘要一致，总体 4.97x |
| 3. 形式化验证和 25 个反例回归 | ✅ 11 PROVED + 25 REMEDIATED，都是真实的断言失败 |
| 4. 6 条减半红线 + 防作弊红线 | ✅ 全部通过（SLOC 去doc 余量 74 行） |
| AST 语句数（参考项） | ℹ️ 11,591，减少 46.78%，没到原定的 10,500 |
| 5. 文档与隔离 | ✅ 数字一致，零污染 |
| ⚠️ 等效压行风险 | 元组打包赋值和 `x and f()` 写法大量增加，详见 §4.4 |

> 第一轮终验（#65）发现 SLOC（去doc）超 68 行、AST 超 1,182 条，以及 `invariants-report.md` 有 2 处数字不一致。之后 `formal`（#66）、`g3-fixer`（#73）、`g2-fixer`（#74）做了修正，本报告是第二轮复验的结果。

## 1. 全量测试

命令：`python3 -m unittest discover -s tests -p 'test_*.py' -v`

| 指标 | 实测 |
| --- | --- |
| 总数 | **967**（单元 870 + 属性 97，用 `TestLoader` 分开计数复核过） |
| 结果 | `OK`，rc=0；FAIL 0 / ERROR 0 / expected failure 0 / unexpected success 0 / skipped 0 |
| 耗时 | 49.04s（unittest 自报），进程墙钟 49.99s |
| 空白 HOME 写入 | **0 个文件** |
| 运行前后 `git status` | 完全一致 |

## 2. 完整模式性能基准

命令：`python3 benchmarks/bench_suite.py --mode full --compare benchmarks/baseline.json`（单独运行，没有其他重任务并发）

结果：rc=0，**16/16 `Digest OK`**，空白 HOME 写入 0 个文件，套件墙钟 14.38s。

| 基准 | 基线中位数 | 当前中位数 | 加速比 | P95 |
| --- | ---: | ---: | ---: | ---: |
| B01_index_batch_rw | 285.32ms | 210.82ms | 1.35x | 215.30ms |
| B02_owner_of_routing | 837.76ms | 4.17ms | **200.71x** | 4.25ms |
| B03_state_compact_growth | 39.67ms | 19.87ms | 2.00x | 20.04ms |
| B04_role_ledger_multi_query | 1399.73ms | 119.67ms | 11.70x | 126.29ms |
| B05_session_tail_extract | 265.74ms | 1.00ms | **266.00x** | 1.03ms |
| B06_jev_telemetry_and_config | 251.56ms | 45.73ms | 5.50x | 50.30ms |
| B07_semantic_lint_diff_prep | 48.94ms | 3.01ms | 16.27x | 3.45ms |
| B08_secretary_intent_routing | 3008.37ms | 6.60ms | **455.54x** | 6.87ms |
| B09_feishu_proactive_dedup | 169.66ms | 45.36ms | 3.74x | 60.51ms |
| B10_retrospect_log_and_omp | 52.52ms | 34.37ms | 1.53x | 35.34ms |
| B11_locks_and_inbox_housekeeping | 52.52ms | 31.35ms | 1.68x | 31.85ms |
| B12_role_config_compile | 165.60ms | 23.93ms | 6.92x | 26.85ms |
| B13_markdown_review_parsers | 32.76ms | 20.17ms | 1.62x | 20.20ms |
| B14_herdr_and_git_n_plus_1 | 1423.87ms | 676.02ms | 2.11x | 710.58ms |
| B15_cli_cold_start | 1254.58ms | 845.41ms | 1.48x | 857.00ms |
| B16_daemon_steady_state_incremental | 1134.26ms | 10.63ms | **106.68x** | 10.96ms |

- 16 项中位数合计：10,422.87ms → 2,098.13ms（**4.97x**）
- 核心引擎（B01–B13 + B16，不含子进程类的 B14/B15）合计：7,744.41ms → 576.68ms（**13.43x**）
- 超过 100x 的有 4 项：B08 455.54x、B05 266.00x、B02 200.71x、B16 106.68x
- 两轮 full 实测对比（第一轮 / 第二轮）：B08 519.94x / 455.54x、B05 364.02x / 266.00x、B02 204.63x / 200.71x、B16 108.35x / 106.68x。这几项本身只有个位数毫秒，0.2–0.8ms 的波动就会让倍数明显变化，但两轮都稳定在 100x 以上
- B14/B15 主要耗时在子进程启动；本次关闭了 `.pyc` 写入，比采集基线时更吃亏，加速比属于保守值

## 3. 形式化验证与反例回归

命令：`python3 verification/run_all.py`（以及 `--json`）

- rc=0，`Total: 36 | PROVED: 11/11 | REMEDIATED: 25/25 (P0=7, P1=15, P2=3)`，`reproduced=0`，`failures=[]`，`all_verified=True`，耗时约 9s，空白 HOME 写入 0 个文件。
- **25 个反例逐个单独运行**（第一轮）：全部 rc=1。其中 24 个是 `AssertionError`（漏洞场景的断言不再成立），1 个是 `ValueError: 互斥套餐标签：free 与 paid/plus/pro`（`ce_inv_cfg_02`，生产代码正确拒绝了非法输入）。**没有一个是 `ImportError`/`AttributeError`/超时这类“假修复”**。第二轮 `run_all.py` 依然 25/25。
- **#63 校准的两个脚本，专项核查**：
  - `ce_inv_bridge_02.py`：把原来不合法的 `raw`（用了 `items`、`project`、`reason`、`reference: existing`）改成合法的 `actions` + `reply` + `reference: explicit`，并额外断言“单条动作本身能通过严格校验”，排除了“被格式校验挡住”的假阳性。不变量本身（跨项目同号的批量不应被误拒）没有放宽。
  - `ce_inv_lock_02.py`：把同线程重入（会自己把自己锁死）改成真实后台线程并发调用 `index_add`，并新增“后台线程不能卡死、不能报错”两条断言。修复版实测结果是 `{'task-a': 'done', 'task-b': 'active'}`，零丢行。
  - **反向复现**：把当前的 `verification/` 放到基线 `a686f93` 的脚本上运行，两个脚本都输出 `REPRODUCED`、rc=0，证明它们确实能抓到基线的真实缺陷，不是“怎么跑都失败”。
- 抽查多段式反例 `ce_inv_inbox_01.py`：第 1 段（todo 超过 100 条时翻页）修复后，截断时不再推进水位线，避免永久丢单；第 2 段（同一秒内的新评论）修复后用 `updated_at|user_notes_count` 加 2 秒稳定窗口，代码层面确认已修复。

## 4. 代码减半与防作弊计量

计量脚本严格按 `baseline.md` 的口径（用 `tokenize` 统计代码行，用 `ast` 只扣除独立字符串表达式，也就是 docstring 行）。**用同一个脚本复算基线 `a686f93`，得到 34,054 / 30,330 / 29,226 / 21,778，和 `baseline.md` 完全一致**，说明口径已校准。

### 4.1 `scripts/*.py` + `scripts/hwf_core/`（43 个文件）

| 指标 | 基线（37 个文件） | 当前 | 红线 | 结论 |
| --- | ---: | ---: | ---: | --- |
| 物理行 | 34,054 | **16,502**（-51.54%） | ≤ 17,027 | ✅ 余 525 |
| SLOC（含doc） | 30,330 | **14,600**（-51.86%） | ≤ 15,165 | ✅ 余 565 |
| SLOC（去doc） | 29,226 | **14,539**（-50.25%） | ≤ 14,613 | ✅ 余 74 |
| 非空行平均长度 | 45.69 | **57.45** | ≤ 58.0 | ✅ |
| 超 120 字符行占比 | 0.935%（288 行） | **1.264%**（185 行） | ≤ 2.0% | ✅ |
| 分号拼行 | 0 | **0**（逐文件对比，新增 0） | 0 | ✅ |
| AST 语句数（参考项） | 21,778 | 11,591（-46.78%） | 原定 ≤ 10,500，#75 改为参考项 | ℹ️ 比原目标多 1,091 条 |

### 4.2 `scripts/` 全目录（44 个文件，含 `hwf_record_helper.swift`：287 物理行 / 272 SLOC）

| 指标 | 基线 | 当前 | 红线 | 结论 |
| --- | ---: | ---: | ---: | --- |
| 物理行 | 34,663 | **16,789**（-51.57%） | ≤ 17,331 | ✅ 余 542 |
| SLOC（含doc） | 30,881 | **14,872**（-51.84%） | ≤ 15,440 | ✅ 余 568 |
| SLOC（去doc） | 29,777 | **14,811**（-50.26%） | ≤ 14,888 | ✅ 余 77 |

### 4.3 其他防作弊检查（全部通过）

- 38 个原脚本路径 **100% 保留**，只新增 6 个 `scripts/hwf_core/*.py`；除本报告外没有未跟踪文件。
- 没有把代码搬出 `scripts/`：对比 `a686f93` 的行变化分布，`scripts/` 和 `scripts/hwf_core/` 占 97.7%，`docs/`、`verification/`、`tests/`、`omp-extensions/` 的改动都是文档、测试和验证脚本的正常修改。
- 43 个 `.py` 全部 `py_compile` 通过。
- Swift：`swiftc -parse-as-library -typecheck scripts/hwf_record_helper.swift` rc=0，0 个错误。不加 `-parse-as-library` 时会报 `'main' attribute cannot be used in a module that contains top-level code`，但**基线 `a686f93` 的同一文件用同样命令也报这个错**，这是单文件 `@main` 在 typecheck 时的调用方式问题，不是重构造成的回归；`test_test_record.py` 的真实编译用例也通过了。
- CLI 冒烟（第一轮）：`jev_gates.py validate` rc=0；`role_config.py check` 在只放了 `roles.yaml` 的空白 HOME 下 rc=0，生成的 `herdr/config.yaml` 和基线逐字节一致，也和已提交的 `herdr/config.yaml` 一致。
- 同伴之前自报的 14,587 / 14,570 用的是另一种口径（把多行字符串模板的内部行也扣掉了，同一口径下基线是 28,382）；本报告所有数字都用 `baseline.md` 口径。

### 4.4 ⚠️ 等效压行风险（如实披露，请拍板）

“分号拼行 0”这条字面上是满足的，但我发现另外两种写法也能把多条语句挤进一行，效果和分号拼行类似，而且主要是在 Wave 1/2 期间大量增加的：

| 写法 | 基线 `a686f93` | `8c5682c` | 当前 |
| --- | ---: | ---: | ---: |
| 元组打包赋值 `a, b, c = x, y, z`（条数 / 被合并的赋值个数） | 66 / 158 | 737 / 1,818 | **743 / 1,832** |
| 把 `x and f()` 当 if 语句用 | 0 | 217 | **219** |
| 逻辑行数（`tokenize.NEWLINE`，不受换行排版影响） | 22,544 | 11,983 | **11,897**（-47.23%） |

- 这些写法里有一部分是正常习惯，比如常量组 `EXIT_OK, EXIT_ERROR, ... = 0, 1, ...`、`__init__` 里批量给字段赋值。但也有明显为了省行的，比如 `_is_sc, _idle = (lambda ...), (lambda ...)`，以及 `(s := _try(...)) and busy.add(...)`。
- 粗略估算：如果把新增的元组打包拆回一行一条（约多 997 行），再把 `x and f()` 改回 `if`（约多 219 行），SLOC（去doc）大约会到 15,750，**超过 14,613 的红线**。逻辑行数和 AST 一样，只减了约 47%。
- 第二轮里 `g3-fixer` 的 -68 行中，有 65 行是纯排版合并（AST 没变，#73 自己说明了）；即使把这 65 行全部退回，SLOC（去doc）是 14,604，仍然低于 14,613。
- 判断：按 #75 定下的强制门槛，这一项**不判失败**；但“代码减半”在 AST 和逻辑行这两个看语句数量的指标上只做到了约 47%，部分行数减少来自上面这类写法。是否接受，请 coordinator / 用户拍板。

### 4.5 体量最大的文件（参考）

| 文件 | 物理行 | SLOC（去doc） | AST | 平均行长 |
| --- | ---: | ---: | ---: | ---: |
| `scripts/gitlab-inbox.py` | 1,714 | 1,587 | 1,280 | 62.34 |
| `scripts/feishu-bridge.py` | 1,408 | 1,305 | 1,127 | 59.46 |
| `scripts/secretary.py` | 1,131 | 1,046 | 854 | 61.59 |
| `scripts/task-record.py` | 1,081 | 970 | 707 | 60.45 |

（每个文件的完整明细在下面的 `final_metrics.json` 里。）

## 5. 文档与隔离

- `README.md`：967 项测试、`hwf_core/` 的 5 个模块、16 项基准、36 条不变量、`run_all.py` / `bench_suite.py` 命令，都和实测一致 ✅
- `bug-property-matrix.md`：97/97 硬通过（0 FAIL / 0 ERR / 0 XFAIL / 0 XPASS），和实测一致 ✅
- `invariants-report.md`：11 PROVED + 25 REMEDIATED、P0=7/P1=15/P2=3 一致。第一轮发现的 2 处前后矛盾已由 `formal` 在 #66 修正，复核后 L59/L293/L416 统一为 `66,072`（66,066 张图 + 6 类非法边），L64/L335/L421 统一为 `784`，都和 `run_all.py` 实测一致 ✅
- `/Users/pengjiahui/.hwf`：HEAD `39bb65a`，已跟踪文件 0 改动；未跟踪的 `.DS_Store`（12-11）和 `.hwf/tmp/`（12-03）早于本次 swarm，不是本次产生的 ✅
- 测试、基准、验证、CLI 运行前后，worktree 的 `git status` 都没有变化 ✅

## 复现方式

计量和运行脚本放在仓库外，只读仓库：

- `/Users/pengjiahui/.gemini/antigravity-cli/brain/3bfb4f6f-b463-4acc-aece-c2f448a375da/scratch/final_metrics.py`（SLOC / AST / 编译 / 路径 / diff 分布，结果写入同目录的 `final_metrics.json`）
- `/Users/pengjiahui/.gemini/antigravity-cli/brain/3bfb4f6f-b463-4acc-aece-c2f448a375da/scratch/final_tests.py`（在空白 HOME 里跑全量测试和 `run_all.py`）

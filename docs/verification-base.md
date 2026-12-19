# 通用验证基座与自动迭代（Verification Base）

> 面向任何接入 `team-up` 的仓库（不限语言、不限新老项目）：首次执行交付任务前自动创建并校准确定性验证基座，后续每次交付的评审打回、真机漏网 Bug、debug 修复与线上热修自动沉淀成新的验证项并经四道沙盒校验安全迭代。

## 先说人话

**要解决什么问题**：不同项目技术栈五花八门，靠人工逐仓手写门禁脚本既慢又容易漏，新项目和免评审短路径（极简/`debug`）很容易裸奔；单靠往 `AGENTS.md` 贴文字纸条，Agent 也会照样忘。

**怎么解决**：
1. **一进门自动建基座（`verify-bootstrap.py`）**：任意仓库第一次进入交付（或 `init-project.py --apply`、或 `repo-gate.py` 首次运行），自动扫描语言、构建/CI/lint/测试/已有 guard 脚本与高危目录，在干净基准分支上实跑定标，自动生成一套即开即用的确定性验证基座。
2. **老项目零阵痛（单向棘轮 Ratchet）**：基线分支原本就报错的检查项自动拍摄 `baselines.json` 快照冻结存量旧债（不卡死当前需求，旧债进除草清单），本次 diff 新增任何同类问题零容忍秒拦；顺手消债时自动收紧基线。
3. **全路径统一硬拦截（`repo-gate.py`）**：常规、`dev-review-loop`、极简与 `debug` 全路径跑同一套 `always` 快检 + 命中 `on_paths` 重检 + 通用/演进反垃圾规则；退出码 `2` 秒打回 `dev` 自修（不耗评审预算），退出码 `1` 为环境/工具故障不死循环；终版 SHA 凭证由 `task-record.py release-check` 与 `delivery-done` 硬核验。
4. **后续工作自动迭代（`verify-evolve.py`）**：任务收尾（`wrapup.py`）自动采集评审 `验证沉淀` 行、打回返修 diff、`test-evidence` 回归命令与真机逃逸线索；新规则必须过 **4 道沙盒校验**（正样本必拦 + 负样本必放 + 近 30 次正常 `main` 提交 0 误伤 + 耗时 < 2 秒）才自动生效，未通过防误伤校验的进周复盘待拍板；连续误报 ≥ 2 次或满 30 天零命中自动退场；跨 ≥ 2 个项目复现的通用模式提议升格进内置规则包。

## 双层存储架构

- **本机托管基座层（默认，零污染业务分支）**：`~/.hwf/state/verify-bases/<repo-slug>/`
  - `manifest.yaml`：自动探测并校准后的 `always` / `on_paths` / `high_risk_domains` / `packs` / `degraded`
  - `rules.yaml`：自动演进的声明式规则（`enforced` / `retired`）与待复盘拍板候选（`pending_candidates`）
  - `baselines.json`：单向棘轮存量债务快照
  - `learnings.jsonl` / `telemetry.jsonl` / `changelog.jsonl`：学习账本、门禁遥测与可回滚版本快照
  - `receipts/<sha>.json`：按终版提交 SHA 落盘的通过凭证
- **仓库契约层（可选，并集叠加）**：`<repo>/.team-up/verify.yaml` 或 `<repo>/docs/agents/herdr-project.yaml` 的 `quality_gates`。运行时自动与托管层合并求并集；托管基座跑稳后可随时运行 `--promote` 一键导出 `.team-up/verify.yaml`，以独立 MR 同步进业务仓与 CI。

## 常用命令速查

```sh
# 1. 手动预览或创建/刷新某仓库验证基座（首次运行 repo-gate.py 时也会自动触发）
python3 ~/.hwf/scripts/verify-bootstrap.py --repo ~/code/<仓库> --dry-run
python3 ~/.hwf/scripts/verify-bootstrap.py --repo ~/code/<仓库>

# 2. 对冻结 diff 执行确定性硬门禁（exit=0 通过 / exit=2 代码违规打回 / exit=1 环境故障）
python3 ~/.hwf/scripts/repo-gate.py --repo <worktree> --base origin/main --task <任务标识>

# 3. 登记某条演进规则的误报/豁免（累计 >= 2 次自动退场）
python3 ~/.hwf/scripts/repo-gate.py --repo <仓库> --record-override <rule_id> --reason "误报说明"

# 4. 采集任务教训并执行自动迭代（wrapup.py 与 retrospect.py 会自动调用）
python3 ~/.hwf/scripts/verify-evolve.py capture --repo <仓库> --task <任务标识>
python3 ~/.hwf/scripts/verify-evolve.py evolve --repo <仓库>

# 5. 查看单仓或全部仓库信任度看板 / 一键回滚基座版本
python3 ~/.hwf/scripts/verify-evolve.py status [--repo <仓库>]
python3 ~/.hwf/scripts/verify-evolve.py rollback --repo <仓库> --steps 1

# 6. 将跑稳的托管基座导出为仓库内 .team-up/verify.yaml（供独立 MR 入仓与 CI 共享）
python3 ~/.hwf/scripts/verify-bootstrap.py --repo ~/code/<仓库> --promote --apply
```

## 评审 / 测试 / Debug 写「验证沉淀」的固定格式

在评审报告、真机测试报告或 debug 交接中发现可自动化拦截的问题时，附 1 行即可被 `verify-evolve.py` 自动识别：

```text
验证沉淀：<坏模式一句话描述> ｜ <确定性规则/路径测试/不变量> ｜ <目标路径 glob> ｜ regex:`<可选精准正则>`
```

禁止提议“往 `AGENTS.md` 再加一条纸条”。

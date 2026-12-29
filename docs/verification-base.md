# 通用验证基座与自动迭代（Verification Base）

> 面向任何接入 `team-up` 的仓库（不限语言、不限新老项目）：首次执行交付任务前自动创建并校准确定性验证基座，后续每次交付的评审打回、真机漏网 Bug、debug 修复与线上热修自动沉淀成新的验证项并经四道沙盒校验安全迭代。

## 先说人话

**要解决什么问题**：不同项目技术栈五花八门，靠人工逐仓手写门禁脚本既慢又容易漏，新项目和免评审短路径（极简/`debug`）很容易裸奔；单靠往 `AGENTS.md` 贴文字纸条，Agent 也会照样忘。

**怎么解决**：
1. **一进门自动建基座（`verify-bootstrap.py`）**：任意仓库第一次进入交付（或 `init-project.py --apply`、或 `repo-gate.py` 首次运行），自动扫描语言、构建/CI/lint/测试/已有 guard 脚本与高危目录，在干净基准分支上实跑定标，自动生成一套即开即用的确定性验证基座。支持 **Monorepo 子包自动探测**：解析 `pnpm-workspace.yaml` 与 `package.json` `workspaces`，自动跳过已被根目录 `turbo` / `pnpm -r` 代理的通用脚本，把各子包独有的 lint/守卫/设计审计/不变量/单测与深层高危目录探测为按子包路径隔离的 `on_paths` 门禁（改 A 应用不触发 B 应用检查）。
2. **老项目零阵痛（单向棘轮 Ratchet）**：基线分支原本就报错的检查项自动拍摄 `baselines.json` 快照冻结存量旧债（不卡死当前需求，旧债进除草清单），本次 diff 新增任何同类问题零容忍秒拦；顺手消债时自动收紧基线。
3. **全路径统一硬拦截（`repo-gate.py`）**：常规、`dev-review-loop`、极简与 `debug` 全路径跑同一套 `always` 快检 + 命中 `on_paths` 重检 + 通用/演进反垃圾规则；退出码 `2` 秒打回 `dev` 自修（不耗评审预算），退出码 `1` 为环境/工具故障不死循环；终版 SHA 凭证由 `task-record.py release-check` 与 `delivery-done` 硬核验。
4. **后续工作自动迭代与受控核查合成（`verify-evolve.py`）**：任务收尾（`wrapup.py`）自动采集评审 `验证沉淀` 行、打回返修 diff、`test-evidence` 回归命令与真机逃逸线索；`evolve` 与 `synthesize` 默认先自动 `git fetch` 刷新 `origin/main` 并在临时隔离 detached worktree 中读取最新主分支代码、跑四道沙盒与试跑回归单测（pnpm workspace 仓库使用共享 store 离线重建独立 `node_modules` 并按需编译缺失的 `packages/*` 共享包产物，防 workspace 软链串回主仓旧分支或报缺入口，试跑失败保留脱敏首条报错且禁止零用例假绿，用完自动销毁，绝不触碰主仓分支与未提交改动）。新规则必须过 **4 道沙盒校验**（正样本必拦 + 负样本必放 + 近 30 次正常 `main` 提交 0 误伤 + 耗时 < 2 秒）才自动生效；其余候选进入 `pending_candidates` 后，由周期复盘在分析前（或手动 `verify-evolve.py synthesize`）经只读核查合成层（`services.verify_synth`）分批自动闭环：① 能转精准正则的过四道沙盒生效；② 主干已有专项回归测试的经安全白名单 + 实跑自动绑定到 `on_paths`；③ 经查阅主干代码/测试确认已被既有单测覆盖（外层硬校验证据文件真实存在）或已过时的，自动归档出队至 `resolved_candidates`（可回滚）；④ 仅对确认单行正则拦不住且主干**确实尚缺单测**的真缺口标为 `needs_repo_test` 并附大白话业务影响，在周期复盘中**按仓库打包成 1 条高层提案**（一键派该仓 Agent 核实补测，不再让不懂底层代码的人逐条审代码明细）。连续误报 ≥ 2 次或满 30 天零命中自动退场；跨 ≥ 2 个项目复现的通用模式提议升格进内置规则包。每周二/五周期复盘（`retrospect.py`）同步输出全仓**验证沉淀有效性漏斗**（采集产出 → 自动化转化率与自动归档 → 缺失单测缺口 → 门禁真实拦截/演进回归建功/沉睡规则/7 日热修逃逸）。

## 存储与多机共享架构（零入侵业务仓，严禁共享到 GitHub）

- **本机托管基座层（默认，零污染业务仓）**：`~/.hwf/state/verify-bases/<repo-slug>/`
  - **可跨机共享（便携、无本机路径）**：
    - `manifest.yaml`：自动探测并校准后的 `always` / `on_paths` / `high_risk_domains` / `packs` / `degraded`
    - `rules.yaml`：自动演进的声明式规则（`enforced` / `retired`）与待复盘拍板候选（`pending_candidates`）
    - `baselines.json`：单向棘轮存量债务快照
    - `learnings.jsonl` / `changelog.jsonl`：学习账本（相对路径）与可回滚版本快照
  - **仅留每台机器本地（不入共享仓）**：
    - `local.json`（本机主仓路径 `main_root`）、`receipts/<sha>.json`（提交通过凭证）、`telemetry.jsonl`（高频门禁遥测）、`base.lock`
- **内网 GitLab 独立共享仓（推荐的多机共享方式，零入侵业务仓）**：
  - 在内网 GitLab 单独建一个私有/内部仓库（如 `git@<gitlab-host>:<group>/verify-bases.git`），通过 `verify-sync.py` 挂载到 `~/.hwf/state/verify-bases/`。
  - **三重防泄露红线**：① `verify-sync.py` 硬拒任何 `github.com` 远端及非白名单域名；② `.gitignore` 默认全忽略，仅白名单放行内网 GitLab 项目的上述 5 个共享文件，本机跑过的 GitHub 项目或纯本地项目绝不上传；③ 推送前自动剥离本机绝对路径（`main_root` 迁至 `local.json`，`report_file` 转相对路径）。
  - **自动无感同步与语义合并**：建/刷基座、自动演进、规则豁免或棘轮收紧后自动带锁推送，常驻收件箱每 15 分钟后台拉新，`repo-gate.py` 执行前轻量拉新（5 分钟冷却，断网静默跳过不阻断开发）；多机并发修改同一项目时自动按字段做确定性语义合并（保留双方演进门禁与规则、棘轮取最紧），零冲突标记。
  - **新机接入**：内网 GitLab 克隆的机器跑 `install.sh` 会自动探测同组 `verify-bases.git` 并接入（GitHub 克隆自动跳过），也可手动执行一次 `verify-sync.py init <gitlab-url>`。
- **仓库契约层（可选只读兼容，非默认）**：若个别业务仓已有 `<repo>/.team-up/verify.yaml` 或 `<repo>/docs/agents/herdr-project.yaml` 的 `quality_gates`，运行时仍自动与托管层合并求并集；日常多机共享直接走内网独立共享仓，无需入侵业务仓。

## 从零搭建远程验证护栏共享仓（多机 / 团队共享）

单机使用时无需任何额外配置，首次跑交付会自动在 `~/.hwf/state/verify-bases/` 生成并维护本机验证基座。如果你有多台电脑，或希望团队共享所有项目沉淀下来的验证护栏与自动演进规则，按下面 4 步即可搭好远程共享仓（全程零入侵业务仓库）：

1. **在内网私有 GitLab 创建一个空白私有/内部仓库**
   - 推荐放在与内网 `team-up` 仓库相同的 GitLab 群组下，命名为 `verify-bases`（例如 `git@<gitlab-host>:<group>/verify-bases.git`）——同群组命名可让后续新电脑在跑 `install.sh` 时零配置自动探测接入。
   - **严禁建在 GitHub**：`verify-sync.py` 会对 `github.com`、其子域名以及名为 `github` 的远端执行硬拦截，防止内网项目结构与规则泄露。
2. **在首台电脑绑定并完成首次同步**
   ```sh
   python3 ~/.hwf/scripts/verify-sync.py init git@<gitlab-host>:<group>/verify-bases.git
   # 若本机同时开发多个内网 GitLab 域名下的项目，可追加 --host 指定额外白名单域名：
   # python3 ~/.hwf/scripts/verify-sync.py init git@<gitlab-host>:<group>/verify-bases.git --host git2.internal.example
   ```
   脚本会自动初始化 `~/.hwf/state/verify-bases/` 为独立 Git 仓、生成白名单 `.gitignore`（默认全忽略，仅放行白名单域名项目的 5 个便携文件）、剥离本机路径并推送到远端。
3. **检查共享范围是否符合预期**
   ```sh
   python3 ~/.hwf/scripts/verify-sync.py status
   ```
   确认 `shared_repos` 仅包含内网 GitLab 业务仓，本机跑过的 GitHub 或纯本地仓库落在 `skipped_local_repos` 中不会被上传。
4. **其他电脑 / 团队成员接入**
   - **同群组自动接入**：只要内网克隆了 `team-up` 到 `~/.hwf` 且共享仓位于同群组 `verify-bases.git`，运行 `sh ~/.hwf/install.sh` 会自动调用 `verify-sync.py auto-init` 完成绑定与首次拉取。
   - **手动或配置文件接入**：若共享仓不在同群组，在新电脑跑一次第 2 步的 `verify-sync.py init <url>` 即可；也可在 `~/.hwf/gitlab-inbox.local.json` 中显式配置（不入库）：
     ```json
     {
       "verify_bases_sync": {
         "enabled": true,
         "remote": "git@<gitlab-host>:<group>/verify-bases.git",
         "interval_seconds": 900
       }
     }
     ```
     - 如某台机器不想后台自动拉推，将 `"enabled"` 设为 `false` 即可关闭（仍可手动跑 `pull`/`push`）。

接好后无需人工干预：建基座、自动演进、规则豁免或棘轮收紧时自动带锁推送，`gitlab-inbox.py` 每 15 分钟在后台同步，`repo-gate.py` 执行前 5 分钟冷却轻拉，多机并发改同一项目自动做字段级语义合并零冲突。

## 常用命令速查

```sh
# 1. 手动预览或创建/刷新某仓库验证基座（首次运行 repo-gate.py 时也会自动触发）
python3 ~/.hwf/scripts/verify-bootstrap.py --repo ~/code/<仓库> --dry-run
python3 ~/.hwf/scripts/verify-bootstrap.py --repo ~/code/<仓库>

# 2. 对冻结 diff 执行确定性硬门禁（exit=0 通过 / exit=2 代码违规打回 / exit=1 环境故障）
python3 ~/.hwf/scripts/repo-gate.py --repo <worktree> --base origin/main --task <任务标识>

# 3. 登记某条演进规则的误报/豁免（累计 >= 2 次自动退场）
python3 ~/.hwf/scripts/repo-gate.py --repo <仓库> --record-override <rule_id> --reason "误报说明"

# 4. 采集任务教训、执行自动迭代、主干核查合成与归档销账（wrapup.py 与 retrospect.py 会自动调用）
python3 ~/.hwf/scripts/verify-evolve.py capture --repo <仓库> --task <任务标识>
python3 ~/.hwf/scripts/verify-evolve.py evolve --repo <仓库>
python3 ~/.hwf/scripts/verify-evolve.py synthesize --repo <仓库> --dry-run
python3 ~/.hwf/scripts/verify-evolve.py synthesize --repo <仓库> --max-items 24 [--recheck-manual] [--recheck-rejected]
# 业务仓 Agent 补测完成或确认无需保留后归档清理（支持 --all-gaps 一键清该仓缺口，可 rollback）
python3 ~/.hwf/scripts/verify-evolve.py resolve --repo <仓库或slug> --id <learning_id> --decision promoted_to_repo_test --reason "已补单测"
python3 ~/.hwf/scripts/verify-evolve.py resolve --repo <仓库或slug> --all-gaps --decision promoted_to_repo_test --reason "本仓缺失单测已统一补齐"

# 5. 查看单仓或全部仓库信任度看板 / 一键回滚基座版本
python3 ~/.hwf/scripts/verify-evolve.py status [--repo <仓库>]
python3 ~/.hwf/scripts/verify-evolve.py rollback --repo <仓库> --steps 1

# 6. 仓库改名或合并迁入 Monorepo 时，一键迁移已积累的演进资产（支持 --dry-run 预览，幂等、可回滚）
# 仅迁移 auto-evolved 门禁、high_risk_domains、enforced 演进规则、pending_candidates 与 learnings.jsonl，
# 并自动按 --prefix 改写路径 glob 与执行命令（如 pnpm --dir <prefix> ...）；不迁移 baselines.json 与 auto-probe
python3 ~/.hwf/scripts/verify-evolve.py migrate \
  --from <旧仓路径或仓名> --to <新仓路径或仓名> --prefix apps/<子包> --dry-run
python3 ~/.hwf/scripts/verify-evolve.py migrate \
  --from <旧仓路径或仓名> --to <新仓路径或仓名> --prefix apps/<子包>

# 7. 内网 GitLab 多机共享同步（严禁 GitHub）
python3 ~/.hwf/scripts/verify-sync.py init git@<gitlab-host>:<group>/verify-bases.git
python3 ~/.hwf/scripts/verify-sync.py status
python3 ~/.hwf/scripts/verify-sync.py pull
python3 ~/.hwf/scripts/verify-sync.py push -m "手动同步基座"

# 8. （可选，非默认）将基座导出为业务仓内 .team-up/verify.yaml
python3 ~/.hwf/scripts/verify-bootstrap.py --repo ~/code/<仓库> --promote --apply
```

## 评审 / 测试 / Debug 写「验证沉淀」的固定格式

在评审报告、真机测试报告或 debug 交接中发现可自动化拦截的问题时，附 1 行即可被 `verify-evolve.py` 自动识别：

```text
验证沉淀：<坏模式一句话描述> ｜ <确定性规则/路径测试/不变量> ｜ <目标路径 glob> ｜ regex:`<可选精准正则>`
```

禁止提议“往 `AGENTS.md` 再加一条纸条”。

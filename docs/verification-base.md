# 通用验证基座与自动迭代（Verification Base）

> 面向任何接入 `team-up` 的仓库（不限语言、不限新老项目）：首次执行交付任务前自动创建并校准确定性验证基座，后续每次交付的评审打回、真机漏网 Bug、debug 修复与线上热修自动沉淀成新的验证项并经四道沙盒校验安全迭代。

## 先说人话

**要解决什么问题**：不同项目技术栈五花八门，靠人工逐仓手写门禁脚本既慢又容易漏，新项目和免评审短路径（极简/`debug`）很容易裸奔；单靠往 `AGENTS.md` 贴文字纸条，Agent 也会照样忘。

**怎么解决**：
1. **一进门自动建基座（`verify-bootstrap.py`）**：任意仓库第一次进入交付（或 `init-project.py --apply`、或 `repo-gate.py` 首次运行），自动扫描语言、构建/CI/lint/测试/已有 guard 脚本与高危目录，在干净基准分支上实跑定标，自动生成一套即开即用的确定性验证基座。支持 **Monorepo 子包自动探测**：解析 `pnpm-workspace.yaml` 与 `package.json` `workspaces`，自动跳过已被根目录 `turbo` / `pnpm -r` 代理的通用脚本，把各子包独有的 lint/守卫/设计审计/不变量/单测与深层高危目录探测为按子包路径隔离的 `on_paths` 门禁（改 A 应用不触发 B 应用检查）。
2. **老项目零阵痛（单向棘轮 Ratchet）**：基线分支原本就报错的检查项自动拍摄 `baselines.json` 快照冻结存量旧债（不卡死当前需求，旧债进除草清单），本次 diff 新增任何同类问题零容忍秒拦；顺手消债时自动收紧基线。
3. **全路径统一硬拦截（`repo-gate.py`）**：常规、`dev-review-loop`、极简与 `debug` 全路径跑同一套 `always` 快检 + 命中 `on_paths` 重检 + 通用/演进反垃圾规则；退出码 `2` 秒打回 `dev` 自修（不耗评审预算），退出码 `1` 为环境/工具故障不死循环；终版凭证由 `task-record.py release-check` 与 `delivery-done` 按精确 `head_sha` 或 `tree_sha` 硬核验（严禁旧祖先提交凭证兜底放行新改动）。
4. **受控定向测试覆盖核查与退场机制（`verify-evolve.py`）**：已下线自动生成单行正则与“2单打回自动晋升高危域”（防止高危域与低信噪比正则膨胀）。任务收尾（`wrapup.py`）采集验证线索后，`evolve` 与 `synthesize` 默认先自动 `git fetch` 刷新 `origin/main` 并在临时隔离 detached worktree 中核查最新主干代码与测试配置，按**活跃（未降级）交付门禁的实际覆盖情况**严格三分类（外加过时项清理）：① `already_covered`：仅当活跃交付门禁实际会执行主干单测且证据文件存在时自动归档；② `fixed_test_cmd`：主干已有定向回归单测但活跃门禁跳过/降级（如子包全量测试在 `degraded` 中）时，经安全白名单 + 窄模块路径校验（拒绝 `**/*` 与 `apps/<pkg>/**` 等整应用通配）+ 实跑绑定至 `on_paths`；③ `needs_repo_test`：确认主干尚缺单测的真缺口标明大白话影响并按仓库打包给复盘提案。支持 `verify-evolve.py prune` 退场冗余测试或脏高危域（写入 `retired_gates` / `retired_high_risk_domains` 退场墓碑，经 `verify-bootstrap.py` 与 `verify-sync.py` 多机合并防复活，且保留 `changelog.jsonl` 一键回滚）。

## 存储与多机共享架构（零入侵业务仓，严禁共享到 GitHub）

- **本机托管基座层（默认，零污染业务仓）**：`~/.hwf/state/verify-bases/<repo-slug>/`
  - **可跨机共享（便携、无本机路径）**：
    - `manifest.yaml`：自动探测并校准后的 `always` / `on_paths` / `high_risk_domains` / `packs` / `degraded`
    - `rules.yaml`：自动演进的声明式规则（`enforced` / `retired`）与待复盘拍板候选（`pending_candidates`）
    - `baselines.json`：单向棘轮存量债务快照
    - `learnings.jsonl` / `changelog.jsonl`：学习账本（相对路径）与可回滚版本快照
    - `retrospect-digests/`（多人周期复盘共享区）：`_team.json`（汇总机元数据）与 `<YYYY-MM-DD-HHMM>/<成员>.json`（各成员严格脱敏统计摘要，零本机路径、零私聊与个人记忆正文，超过 60 天由汇总机自动清理）
  - **仅留每台机器本地（不入共享仓）**：
    - `local.json`（本机主仓路径 `main_root`）、`receipts/<sha>.json`（提交通过凭证）、`telemetry.jsonl`（高频门禁遥测）、`base.lock`
- **内网 GitLab 独立共享仓（推荐的多机共享方式，零入侵业务仓）**：
  - 在内网 GitLab 单独建一个私有/内部仓库（如 `git@<gitlab-host>:<group>/verify-bases.git`），通过 `verify-sync.py` 挂载到 `~/.hwf/state/verify-bases/`。
  - **三重防泄露红线**：① `verify-sync.py` 硬拒任何 `github.com` 远端及非白名单域名；② `.gitignore` 默认全忽略，仅白名单放行内网 GitLab 项目的上述 5 个共享文件以及 `retrospect-digests/` 脱敏复盘摘要，本机跑过的 GitHub 项目或纯本地项目绝不上传；③ 推送前自动剥离本机绝对路径（`main_root` 迁至 `local.json`，`report_file` 转相对路径）。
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

## 多人周期复盘汇总与换汇总机运维指南

团队成员共用上述内网 `verify-bases.git` 后，可以把各自周二/周五 `12:00` 的周期复盘汇聚成一份团队报告发到指定飞书群（不再每人单独调模型、单独收私聊）。共享仓内只保存严格脱敏的统计 JSON（`retrospect-digests/<YYYY-MM-DD-HHMM>/<成员>.json`，已剥离 `/Users/...` 与 `/home/...` 路径，不含私聊内容与个人记忆正文，60 天后自动清理）。

### 1. 首次启用团队汇总
确认全员 `~/.hwf` 已接入 `verify-bases.git` 且飞书机器人已在目标群内，然后仅在 **1 台汇总机**执行一次（无需重启常驻收件箱，会热读生效）：
```sh
python3 ~/.hwf/scripts/retrospect.py team-init --chat-id <飞书群ID>
```
- 写入本机不入库的 `~/.hwf/gitlab-inbox.local.json`（含 `team_role`、`feishu_chat_id` 与随机令牌 `team_aggregator_id`），并向 `verify-bases.git` 推送 `retrospect-digests/_team.json`（带单调递增 `revision` 与 `aggregator_id`）。
- 其余成员**零配置**：周二/周五 `12:00` 自动拉取 `_team.json` 后只上传自己的脱敏摘要；汇总机 `12:00` 上传自己摘要、`12:15` 拉齐全队摘要跑一次团队复盘并发群（若复盘本身报错，故障告警仍发汇总机私聊，不刷大群）。

### 2. 更换汇总机（换同事负责，或同一人换新电脑）
只需在**新汇总机**（已接入 `verify-bases.git` 且飞书机器人可用）直接执行一条命令，**其余同事零操作**：
```sh
python3 ~/.hwf/scripts/retrospect.py team-init --chat-id <飞书群ID>
```
- **自动防脑裂原理**：新汇总机生成新的 `aggregator_id` 并把 `_team.json` 的 `revision` 加 1 推上共享仓；旧汇总机在下个周期触发前会先拉取最新 `_team.json`，一旦发现远端汇总人或 `aggregator_id` 与本机不匹配，**自动让权退化为普通上报成员**（只上传脱敏摘要，不重跑汇总、不发群，也绝不反写 `_team.json`）。即使忘了清理旧机、或者同一人换了一台同名账号的新电脑，都不会出现双汇总机重复发群。
- 如希望顺手把旧汇总机本机配置文件也清理干净（可选，不影响运行），可在旧机执行：
  ```sh
  python3 ~/.hwf/scripts/retrospect.py team-off --local-only
  ```

### 3. 更换推送目标飞书群（不换汇总机）
在当前汇总机直接用新群 ID 重跑一次即可（热读生效，无需重启常驻收件箱）：
```sh
python3 ~/.hwf/scripts/retrospect.py team-init --chat-id <新飞书群ID>
```

### 4. 彻底退出团队模式（全员恢复单人私聊复盘）
在任意一台已接入 `verify-bases.git` 的机器执行：
```sh
python3 ~/.hwf/scripts/retrospect.py team-off
```
- 该命令会清理本机汇总配置，并向共享仓推送 `enabled: false`、`aggregator: ""` 且 `revision` 递增的 `_team.json`（不删除文件，防止离线机器重连后复活旧 `_team.json`）；下个周期全员（含旧汇总机）自动恢复单人私聊复盘，绝不再往原飞书群发送。
- 若仅某一位成员想单独退出团队模式、保留其他人的团队汇总，只需在该成员本机 `~/.hwf/gitlab-inbox.local.json` 的 `retrospect` 下显式设置 `"team_role": "solo"` 即可。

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

# 5. 退场冗余演进测试、脏高危域或规则，并持久化收窄路径/超时覆盖（写 gate_overrides 与退场墓碑，防 --force 刷新/多机同步复活，可回滚）
python3 ~/.hwf/scripts/verify-evolve.py prune \
  --repo <仓库或slug> --retire-gate <gate_id> --retire-domain <glob> \
  --retire-rule <rule_id> --narrow-gate <gate_id>=<glob1>,<glob2> \
  --set-timeout <gate_id>=<seconds> --reason "清理原因" [--dry-run]

# 6. 查看单仓或全部仓库信任度看板 / 一键回滚基座版本
python3 ~/.hwf/scripts/verify-evolve.py status [--repo <仓库>]
python3 ~/.hwf/scripts/verify-evolve.py rollback --repo <仓库> --steps 1

# 6. 仓库改名或合并迁入 Monorepo 时，一键迁移已积累的演进资产（支持 --dry-run 预览，幂等、可回滚）
# 仅迁移 auto-evolved 门禁、high_risk_domains、enforced 演进规则、pending_candidates 与 learnings.jsonl，
# 并自动按 --prefix 改写路径 glob 与执行命令（如 pnpm --dir <prefix> ...）；不迁移 baselines.json 与 auto-probe
python3 ~/.hwf/scripts/verify-evolve.py migrate \
  --from <旧仓路径或仓名> --to <新仓路径或仓名> --prefix apps/<子包> --dry-run
python3 ~/.hwf/scripts/verify-evolve.py migrate \
  --from <旧仓路径或仓名> --to <新仓路径或仓名> --prefix apps/<子包>

# 7. 内网 GitLab 多机共享同步（严禁 GitHub）与多人周期复盘汇总
python3 ~/.hwf/scripts/verify-sync.py init git@<gitlab-host>:<group>/verify-bases.git
python3 ~/.hwf/scripts/verify-sync.py status
python3 ~/.hwf/scripts/verify-sync.py pull
python3 ~/.hwf/scripts/verify-sync.py push -m "手动同步基座"
# 在 1 台维护者机器设为团队周期复盘汇总机（重跑可一键换汇总机或换群，旧机自动让权防脑裂）
python3 ~/.hwf/scripts/retrospect.py team-init --chat-id <飞书群ID>
# 全员退出团队模式恢复单人私聊（加 --local-only 仅清理本机汇总配置）
python3 ~/.hwf/scripts/retrospect.py team-off [--local-only]

# 8. （可选，非默认）将基座导出为业务仓内 .team-up/verify.yaml
python3 ~/.hwf/scripts/verify-bootstrap.py --repo ~/code/<仓库> --promote --apply
```

## 评审 / 测试 / Debug 写「验证沉淀」的固定格式

在评审报告、真机测试报告或 debug 交接中发现可自动化拦截的问题时，附 1 行即可被 `verify-evolve.py` 自动识别：

```text
验证沉淀：<坏模式一句话描述> ｜ <路径测试/不变量> ｜ <目标路径 glob>
```

禁止提议“往 `AGENTS.md` 再加一条纸条”。

## 演进边界、受信独立裁判前置与三项验收标尺

为防止验证基座与自进化链路陷入“靠假通过凑指标”或“无限堆补丁”，`team-up` 的自动化演进严格遵循三层边界（与 `agent-worker` 同口径）：

1. **继续自动做（确定性、低风险、可回滚）**：
   - 自动探测与棘轮定标（`verify-bootstrap.py`）、终版 SHA/改动集绑定凭证核验（`repo-gate.py`）；
   - 在**严格隔离 detached worktree**（失败即中止、绝不退回业务主仓，命令仅走安全白名单 `shell=False`）下完成定向回归单测绑定、活跃门禁覆盖三分类（`already_covered` / `fixed_test_cmd` / `needs_repo_test`）与 `prune` 退场墓碑；
   - 周期维护 5 项零打标副产品信号体检、原始失败原件索引采集、确定性记忆锚点自愈（`heal-memory`）与有明确证据的记忆反例记录。
2. **达标再解锁（受信独立裁判前置）**：
   - 在未建立**固定于受信基线提交（trusted commit）的独立裁判**（覆盖 `tests/`、`evals/` 与 `verification/`，阻断候选修改同时篡改裁判或删改基线期望）以及独立留出集（held-out set）成对重放前，不开放任何自动改写协议、自动调参或自动提仓补丁；
   - 解锁后候选改法也仅输出供人工审阅的离线对比或 Draft MR 草稿，绝不跳过独立裁判自动落地。
3. **永久红线（永不自动放权）**：
   - 不自动降低或绕过验收对账表、红绿留证一致性、角色独立性、`repo-gate` 凭证、`semantic-lint` 安全红线（含免审路径 `skipped` 兜底核查）；
   - 不自动改写 `jev-gates.json` 线上规则/阈值，不自动生成低信噪比单行正则或自动晋升高危域，不自动合并 `main`、自动关单或执行远程命令。
4. **三项验收标尺（泛化 / 不退化 / 净收益）**：
   - **泛化**：对独立留出样本或跨任务同类问题确实有效，而非针对单次个案打补丁；
   - **不退化**：`role_config.py check`、全量 `unittest`、`verification/run_all.py` 36 条不变量与 `eval-harness.py run --compare evals/baseline.json`（含单用例摘要防篡改）零回退；
   - **净收益**：真实降低漏检、返工轮次或无效耗时，扣除维护复杂度与误报成本后仍为正收益。

# GitLab 主动接活指南

> 适合谁：已经在用 [Herdr 团队模式](team-mode.md)（收件箱在跑）的同事。
> 本文讲 GitLab 主动接活是什么、扫描哪些范围、命中 `auto` 档会做什么，以及如何查看报告、标注和调整规则。飞书群自动观察与自动接活已停用。

## 先说人话

**遇到的问题**：日常跨项目协作时，经常有人把 issue 指派给你或机器人、在评论里 `@` 你们，或者 `main` / `release-*` 流水线挂了。如果系统只在后台默默记日志、不给排查线索，最后还是得人手动翻代码、看日志。

**怎么解决**：在仓库根目录的 [`proactive-rules.md`](../proactive-rules.md) 里写几条「什么情况 → 做什么」的规则。常驻收件箱（`gitlab-inbox.py`）定时扫描机器人可访问的**全部非归档 GitLab 项目**，发现与本人或机器人相关的未处理 issue 或失败流水线后，先经 TypeSafe Jev 概率初筛，命中候选再交大模型逐条对照规则；命中的规则处于 `auto` 档时，Agent 直接以**只读模式**排查代码/日志，并把中文结论写回对应的 GitLab issue 或 MR 评论。

**为什么这样做**：只读排查能立刻帮人定位根因、补齐上下文，但绝不擅自改代码、建分支或提 MR——真正动手改代码仍然必须由白名单本人发 `/go` 授权。写回 issue 评论后，收件箱会自动把该 issue 纳入评论跟踪（`followed`），本人直接回复 `/go` 或后续追问即可，无需额外 `@机器人`。

```mermaid
flowchart LR
  G[全量非归档 GitLab 项目<br/>本人/机器人指派或 @ 的 issue<br/>本人/机器人触发或合并的失败流水线] --> S[Jev 概率初筛<br/>过滤无关噪音]
  S -->|候选命中| J[逐条对照规则<br/>services.proactive]
  J --> O{规则档位}
  O -->|off| X[不判]
  O -->|observe| R[本机记一笔<br/>不写回 GitLab]
  O -->|auto| A[按需自动 clone 仓库<br/>只读排查并写回 GitLab 评论]
  A --> M[改代码仍等本人 /go]
```

## 扫描范围与过滤规则

| 来源 | 扫描什么 | 什么时候判 | 自动忽略 |
| --- | --- | --- | --- |
| GitLab issue | 机器人有权限访问的**全部非归档项目**里处于打开状态、且指派给本人/机器人或正文/评论 `@` 了本人/机器人的 issue | 创建满 2 小时仍未处理才判；到点前已处理或关闭就不判 | 无指派人且无 `@` 的 issue、仅作记录的 `备忘` 轻单、机器人自己建的 issue、已由收件箱接管的 issue |
| GitLab 流水线 | 上述全量非归档项目中，由本人或机器人触发或合并的 `main`、`release-*` 失败流水线，附失败任务和日志最后 80 行 | 每 10 分钟扫一次 | 允许失败（`allow_failure`）或手动触发任务 |

飞书群自动观察与自动接活已禁用，飞书桥只处理显式私聊或群内 `@机器人` 的白名单消息。另：指派给白名单本人的正式新单已由收件箱在满 `auto_analyze_assigned_delay_seconds`（默认 180 秒 = 3 分钟，可在 `~/.hwf/gitlab-inbox.local.json` 热改）后直接拉起只读调度者进入 `origins`，`proactive.py` 会自动跳过已被收件箱接管的 issue，专注负责 `@` 提及兜底与 `main` / `release-*` 失败流水线分析，不重复发帖。

## 当前规则

规则定义在 [`proactive-rules.md`](../proactive-rules.md)（入库管理）。目前 3 条规则全部开启 `auto` 档（只读分析并回帖，不改代码）：

| 规则 | 什么情况 | 命中 `auto` 后做什么 |
| --- | --- | --- |
| R1 主分支流水线挂了 | 本人或机器人触发/合并的 `main` / `release-*` 流水线失败，且非允许失败或手动任务 | 只读核查失败任务日志与对应提交，在关联 MR（无关联 MR 时在对应提交）下写原因分析评论，不 `@` 任何人、不改代码 |
| R2 有人报了 bug 但没人管 | 指派或 `@` 了本人/机器人的缺陷议题，满 2 小时无人推进 | 按需自动 clone 仓库，用只读工具定位代码路径、复现条件与初步修法并写回 issue 评论；不碰生产数据、不改代码 |
| R3 有人提了需求但没人接 | 指派或 `@` 了本人/机器人的新功能/改进诉求，满 2 小时无人推进 | 按需自动 clone 仓库，用只读工具分析涉及页面/模块、改造思路与待确认问题并写回 issue 评论；不写代码、不估工期 |

每条规则单独设档位：`off`（不判）、`observe`（只记录不回帖）、`auto`（只读分析并写回 GitLab 评论）。改了某条规则的写法后，只有这条规则的成绩按内容指纹重新计算。

## 查看报告、标注与回归验证

命中 `auto` 的事项会直接把中文只读结论写到对应 GitLab issue / MR，平时不额外刷屏；查看历史判定与成绩直接打开交互式报告。

| 要做的事 | 命令 |
| --- | --- |
| 打开交互式报告 | `python3 ~/.hwf/scripts/proactive.py report` |
| 标注：判对了 | `python3 ~/.hwf/scripts/proactive.py mark O-0031 ok` |
| 标注：判错了 | `python3 ~/.hwf/scripts/proactive.py mark O-0032 wrong 这是需求不是缺陷`（理由含「严重」算严重误接） |
| 标注：漏接了 | `python3 ~/.hwf/scripts/proactive.py mark O-0040 should R2 理由` |
| 改规则后拿旧事件验证 | `python3 ~/.hwf/scripts/proactive.py replay R2 --days 14`（对照历史标注重判，不改原记录、不发消息） |
| 立刻手动跑一轮（调试） | `python3 ~/.hwf/scripts/proactive.py tick` |

报告顶部展示每条规则的成绩卡，下方按「本来会接 / 判不了 / 不接」分组，并附每条 `auto` 规则的实际回帖链接或失败原因。每条右侧既保留单条命令，也支持直接点选「判对了 / 判错了 / 标漏接」并填写理由，最后点底部悬浮栏即可一键复制批量命令执行。

## 如何启用与自定义模型

前提：收件箱（`gitlab-inbox.py`）已在 Herdr Desktop 常驻运行（主动接活由收件箱后台定时调用，无需额外开标签页）。

1. 仓库根目录存在 [`proactive-rules.md`](../proactive-rules.md) 即自动启用；首次运行只记下当前时间作为水位起点，不追溯历史旧单。
2. **模型配置**：
   - 初筛使用钥匙串 `typesafe-jev-api` 的 TypeSafe Jev（模型配在 [`roles.yaml`](../roles.yaml) 的 `services.typesafe`，未配钥匙串时自动跳过初筛直接调大模型）。
   - 分诊与只读分析默认使用 `services.proactive`（`pi` + `jc-gpt/gpt-6.1-terra`，思考 `medium`）。只改本机配置可写入不入库的 `~/.hwf/roles.local.yaml`，免重启热生效。
3. **自动克隆缺失仓库**：命中 `auto` 且本地尚未克隆对应仓库时，程序自动把 `git@<host>:<project>.git` 克隆到 `~/code/<repo>`（目录重名时用 `<namespace-slug>-<repo>`）并持久化到 `gitlab-inbox.local.json`。

## 数据存放与保留策略

| 数据 | 路径 | 保留时间 |
| --- | --- | --- |
| 判断记录、执行结果与标注 | `~/.hwf/state/proactive-observe.jsonl`、`proactive-marks.jsonl` | 长期保留（仅摘要与执行结果） |
| 判断输入材料（供 `replay` 复验） | `~/.hwf/state/proactive-inputs.jsonl` | 14 天滚动清理 |

每天最多判定 200 个事件，超额后当天剩余事件记为「超额跳过」，可在交互式报告中查看。

## 常见问题排查

| 现象 | 先查什么 |
| --- | --- |
| 报告一直是空的 | 看收件箱标签页有无 `[proactive]` 日志或 `proactive off`；确认 issue 已指派/`@` 本人或机器人、非 `备忘` 轻单，且创建已满 2 小时 |
| 命中 `auto` 但没写评论 | 瞬时超时或写评论失败会自动重试最多 2 次（仅写评论失败时直接复用已生成的分析，不重跑模型）；查看报告中的 `auto_error` 或收件箱日志 `[proactive] auto execution failed`（常见是未克隆仓库 SSH 权限不足或只读模型超时） |
| 出现大量「判不了」 | 看收件箱日志 `judge ... failed` 原因；在终端直接测 `pi -p --no-session --model jc-gpt/gpt-6.1-terra '你好' < /dev/null` 是否正常返回 |
| 想临时暂停某条规则 | 把 [`proactive-rules.md`](../proactive-rules.md) 里对应规则档位改为 `off`（或 `observe` 只记不回帖），下一轮自动生效，无需重启 |

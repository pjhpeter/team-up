# Herdr 团队模式详解

> 适合谁：想让多个 AI Agent 像真实工程小团队一样，接力把一个 GitLab 需求从分析做到上线的同事。
> 本文讲当前在用的完整做法与运行架构；规则本体是仓库根目录的 [`PROTOCOL.md`](../PROTOCOL.md)，有冲突以它为准。

## 先说人话

**遇到的问题**：让单个 AI 从头做到尾，很容易「自己写、自己评、自己说通过」，像让学生自己批改自己的卷子；需求一复杂，单会话上下文也越滚越长，做到后面就忘了前面定过的边界。

**怎么解决**：像真实团队一样分工——一个「调度者」只负责技术统筹与推进，架构分析、代码实现、代码评审、真机验收分别由不同成员（甚至不同厂家的模型）承担，互相挑刺；进度与验收证据全部沉淀在 GitLab issue 与任务记录里，谁接手都能续跑。

**为什么这样做**：跨模型独立把关能拦住单模型盲点；每个 issue 独立会话、用完即清，上下文保持干净；常规/复杂需求的开头验收清单与全部需求的结尾合 `main` 由你本人亲自拍板，局部简单单进入极简模式免确认自动推进，中间机械守门交给脚本与 Hook 兜底。

**运行底座**：本流程原生运行在 **`herdr-core` / `hc` + 桌面客户端（Herdr Desktop 或 Alma）** 上（未运行 `herdr-app` 时，空间发现、调度者标签页改名与子成员显示名 `i<编号>-<角色>` 同步及关闭清理自动回退走 `herdr-core` 原生 `doc.get`/`doc.set` 读写 `herdr-app` 布局文档）：
- **每个 GitLab issue 占 1 个干净的调度者 Tab**（自动归入对应仓库的 Space，如 `web-v1`）；
- **成员以侧边栏子代理挂载在所属调度者下方**（`hc run --parent <调度者ID> --no-notify --outlive-parent`），默认折叠不刷满标签栏，点击可 Peek 偷看或 Keep 固定成独立标签，进入 `blocked` 时侧边栏自动标红；
- **关闭窗口不断电**：关掉 `Herdr.app` 窗口后，`herdr-core` 后台守护进程继续保活所有调度者、成员与常驻监听服务，重新打开桌面端即刻恢复现场。
- *(旧版终端 `herdr 0.9.5` + `hwf` 的最后一个稳定基线封存在 git tag `1.0.0`，当前 `main` 为 Herdr Desktop + `hc` 单轨架构。)*

## 整体怎么跑

```mermaid
flowchart LR
  U[你在 GitLab 或飞书<br/>打标签+指派] --> I[gitlab-inbox.py<br/>Herdr Desktop 常驻轮询]
  I --> E[start-scheduler.py --launch]
  E --> S[调度者 Tab · agy<br/>自由编排、不写代码]
  S -->|侧边栏子代理| A[arch 架构师<br/>验收卡与风险裁决]
  S -->|侧边栏子代理| L[arch-lite 按需写方案]
  S -->|侧边栏子代理| D[dev / dev-fe / dev-be<br/>实现与真实单测]
  S -->|侧边栏子代理| C[code-review 独立评审]
  S -->|侧边栏子代理| T[test 独立真机录屏验收]
  S --> G[(GitLab<br/>issue / 进度 / MR)]
  U -. 评论回复 .-> I
```

## 角色与模型

全部角色（12 个团队角色 + 5 个后台服务 + 私聊直连 Agent 预设 `direct_agents`）的默认工具、模型与思考强度统一定义在入库的 [`roles.yaml`](../roles.yaml)；**只改自己本机用的模型或工具时，编辑不入库的 `~/.hwf/roles.local.yaml`**（只写要覆盖的角色，不会弄脏 git）：

- **本机个人覆盖（`~/.hwf/roles.local.yaml`，不入库）**：换 `tool`（如 `codex` 换 `agy` / `pi`）时整条角色替换，不串入旧工具专属参数；同 `tool` 或省略 `tool` 时只覆盖所写字段（如单改 `model` 或 `thinking`）。**全部 12 个团队角色（含 `scheduler`、`discuss`）、5 个后台服务与 `direct_agents` 直连预设均在运行时直接热读 `roles.yaml` + `roles.local.yaml`，改完免重启生效**，不再依赖旧版插件软链。
- **改全员默认配置（`~/.hwf/roles.yaml`，入库）**：改完 `team` 段后跑一次 `python3 ~/.hwf/scripts/role_config.py sync` 同步生成参考配置 `herdr/config.yaml` 一同提交。随时可用 `role_config.py show` 查看全部角色当前生效参数与来源（`default` / `local`），用 `role_config.py check` 校验合法性与同步状态。

当前默认配置：

| 角色 | 干什么 | 默认工具 + 模型 |
| --- | --- | --- |
| `scheduler` 调度者 | 本需求技术负责人：先轻量只读摸底，局部简单单直接进入极简短路径（验收清单记入 `STATE.md`，免等用户确认自动推进），跨模块或复杂单立刻升级 `arch`；自主排兵布阵、维护 issue 与状态、推进交付；**严禁直接写业务代码、手工解冲突或自审**，配备 `agy-scheduler-guard.py` Hooks 守卫拦截违规操作与静默躺平 | `agy` + `gemini-4-neon-medium`，medium |
| `arch` 架构师 | 按需升级：仅在轻读摸底命中升级条件时出动（超出少数局部文件、碰公共组件/状态/跨端契约、做法不唯一、不可逆风险、复杂跨链路根因或需拆单），负责查代码起草验收卡、评方案与关键裁决 | `agy` + `gemini-4-neon-xhigh`，xhigh |
| `arch-lite` 方案作者 | 按需启用：做法不唯一或大改造时写技术方案与回滚表，不自审 | `agy` + `claude-opus-5-5-medium`，medium |
| `code-review` 代码评审 | 独立审冻结 diff、**第一优先严查单测真实性（防 mock 核心逻辑凑绿灯）**；常规/复杂单必走，无越界且无不可逆风险直接放行；局部简单单走极简短路径默认免审（中途超界自动升级补审） | `codex` + `gpt-6.2-astra`，medium |
| `dev` / `dev-fe` / `dev-be` | 分别负责通用、前端、后端开发；常规需求一次交付可运行代码与真实单测；`debug`/不可逆高危切片走先红后绿留证 | `codex` + `gpt-6.2-sol`，medium |
| `test` 测试 | 独立执行网页（Ego Lite）和 Electron 真机验收、成段录屏与上传；若本机 `roles.local.yaml` 另配了 `test-desktop`，纯 Web 派 `test`、Electron/需 Computer Use 派 `test-desktop` | `codex` + `gpt-6.2-sol`，medium |
| `precheck` / `test-writer` / `test-herdr` | 按需可选：超大 diff 机械预审 / 复杂改造用例矩阵 / 需访问 Herdr socket 的验证任务 | `codex`（见 `roles.yaml`） |
| `discuss` 临时讨论对手 | 建议/方案讨论工作流（`discuss-peer.py`）拉起的只读异构对手，采用折中盲审（第 1 轮独立先判，分歧时第 2 轮起互亮立场按收敛信号与信息增量动态推进，默认 5 轮阶段汇报保底、可通过 `max_rounds` 热配置）并附最低成本反证与逆转条件，用完即焚、不写交付台账 | `codex` + `gpt-6.3-astra`，xhigh |
| `secretary` 秘书（后台服务） | 飞书消息意图识别、批量传话、巡检管理与总览问答 | `pi` + `jc-gpt/gpt-6.1-terra`，medium |
| `proactive` 主动接活（后台服务） | GitLab 闲置 issue / 失败流水线研判与只读排查 | `pi` + `jc-gpt/gpt-6.1-terra`，medium |
| `retrospect` 周期复盘（后台服务） | 周二/周五中午过程复盘、双向体检、记忆与验证沉淀有效性评估、积压规则受控合成及 Jev 关卡演进（支持 `fallbacks` 自动降级与连续失败飞书强告警） | `agy` + `gemini-4-neon-high`，high（降级 `codex`） |
| `verify_synth` 验证合成器（后台服务） | 只读提炼积压的验证沉淀候选为确定性正则或修正单测命令，全量经四道沙盒/实跑裁决 | `agy` + `gemini-4-neon-medium`，medium（降级 `codex`） |
| `typesafe` Jev（后台服务） | 概率快筛、免打扰补判、红线语义预检 | `typesafe` + `jev-1.14.0` |
| `direct` / `discuss` 直连代理（`direct_agents`） | 飞书私聊直连本机仓库拉起独立 Herdr 交互终端（不建单、不走交付流程）；`@discuss` 预设自动进入跨模型只读建议讨论工作流，支持按需在 `roles.local.yaml` 增配多预设 | `agy` + `gemini-4-neon-xhigh`，xhigh |

**成员与通用作业手册放在 `skills/`**（由 `install.sh` 链接到 `~/.agents/skills/`、`~/.claude/skills/` 和 `~/.codex/skills/`，供各工具含 Pi 单人/团队模式复用）：

| skill | 适用角色 | 管什么 |
| --- | --- | --- |
| `scoped-code-review` | `code-review` | 限定范围代码评审（第一优先查单测真实性，无越界无不可逆风险直接放行）与回改增量核验 |
| `real-browser-acceptance` | `test` | 真实浏览器或 Electron 真机验收、人工登录即刻交接、成段录屏与上传、每轮清理服务 |
| `test-first-evidence` | `dev` / `code-review` | `debug` 修 bug、不可逆高危核心切片及假单测定点反证的先红后绿留证与核验 |
| `acceptance-test-cases` | 按需可选 | 复杂跨模块改造需要提前写测试矩阵时按需启用 |
| `advisory-discussion` | 直连 `@discuss` / 本地终端 | 只读方案与建议讨论工作流：默认 2 人讨论（主控 + 1 个异构对手），可按用户要求加人做多人并行切磋（异步 `discuss-peer.py start` + 主控并行调研同类开源项目与一手规范 + `collect` 收稿），采用折中盲审（第 1 轮隐藏倾向、分歧时第 2 轮起互亮立场与证据），**按收敛信号与信息增量动态决定轮次**（默认 5 轮阶段汇报保底，可通过 `roles.yaml` / `roles.local.yaml` 的 `max_rounds` 或 `--max-rounds` 热配置），附最低成本反证检查与逆转条件、同类开源一手来源、清理窗格与按需 HTML 拍板页 |

派活保持精简：单条 `hc send` 派活消息不超过 2500 字（较长背景或验收清单先写入 `.hwf/tmp/<任务标识>/dispatch-<角色>.md` 并传路径），只写本次独有的目标、范围、版本与交付位置。所有 `agy` 角色（调度者与 `arch` 等成员）启动时自动注入会话级 `--settings`（包含当前目录的 `trustedWorkspaces` 与 `queuedMessages: "send-immediately"`），中途收到调度或用户补充消息时会在当前步骤结束后立即读入，不再等到整轮结束白耗 token。

## 一个需求怎么交付（自由编排 + 四道交卷硬门槛）

**思路**：把重流程收口为单页核心协议 [`PROTOCOL.md`](../PROTOCOL.md)（配合 `protocol/communication.md` 与 `protocol/worktrees.md` 两份底座手册）：中间如何拆分与编排由调度者自主判断，只用**六条铁律红线**和**四道交卷硬门槛**把一头一尾与核心风险锁死。

```mermaid
flowchart TD
  U[收到需求 /go] --> P[调度者轻量只读摸底<br/>1-2 分钟看清局部改动面]
  P -->|局部简单单（极简短路径）| C1[1–3 条验收清单记入 STATE.md<br/>免等确认直接自动推进]
  P -->|跨模块 / 公共组件 / 风险 / 歧义| C2[门槛1：升级 arch 深度分析<br/>起草 4 项验收卡（必要时附拆单计划）]
  C2 --> UC2{{你本人确认验收清单}}
  C1 --> DEV1[dev 实现 + 真实单测 + semantic-lint]
  DEV1 -->|未超界| DEP1[合入 develop 等部署成功]
  DEV1 -->|超界 / 碰公共模块 / 新风险| CR
  UC2 --> DEV2[dev 实现 + 真实单测 + semantic-lint<br/>仅 debug/不可逆高危留先红后绿证据]
  DEV2 --> CR[门槛2：独立 code-review 审 diff 与单测真实性<br/>无越界无不可逆风险直接放行；有风险升级 arch]
  CR --> DEP2[合入 develop 等部署成功]
  DEP1 --> TEST[门槛3：独立 test 真机逐条录屏验收]
  DEP2 --> TEST
  TEST --> REL[门槛4：release-check 同源校验 + 独立性硬门禁<br/>标准单 作者≠审者≠验者 ｜ 极简单 作者≠验者]
  REL --> M{{你本人对照清单验收<br/>决定合并 main 与关单}}
```

关键机制一览：
- **先轻读分流，极简模式免确认自动推进，中途越界自动升级**：一旦进入**极简模式/极简短路径**（摸底判为局部简单单、用户显式发 `/go 极简`/`极简模式`，或中途切换极简），调度者将 1–3 条编号验收清单与路径口径记入 `STATE.md` 后**不再停下等用户确认，直接自动推进**（免独立代码评审，仍保留单测、`semantic-lint` 与独立真机录屏验收）；只要动手后发现超出局部范围、碰公共基础组件/状态或新冒出不可逆风险，立刻自动升级补独立 `code-review`（必要时请 `arch` 裁决或找用户拍板）。
- **把关用在刀刃上**：常规/复杂需求开工前由你确认编号验收清单，极简模式与显式 `debug` 免开工前确认直接推进；全部需求结尾都在折叠区外贴出固定 3 列「验收标准对账表」（第 3 列 `<br>` 纵排实测说明、时间段、独立成行的视频播放器与上传直链，禁拆第 4 列）和待合 `main` MR，由你本人验收后再决定合 `main` 与关单。`main` 的 MR 永不自动合并，也不带自动关单语法。
- **脚本硬守住独立性与红线**：
  - `member-start.py` 每次领人自动落账 `role-ledger.jsonl`，`task-record.py` 在 `release-check` 与 `delivery-done` 自动校验「代码作者 ≠ 代码评审者 ≠ 真机验收者」（极简短路径与 `debug` 豁免评审但硬校验作者 ≠ 验收者；父子拆单跨全部子单联查，子单不因极简免审）。
  - **通用验证基座硬门禁与自进化（全路径必过，含极简/`debug`）**：任何仓库首次运行 `scripts/repo-gate.py`（或 `init-project.py --apply`）时，自动通过 `scripts/verify-bootstrap.py` 探测技术栈/CI/已有脚本、装配通用反垃圾规则并在基线实跑定标（老仓历史旧债套单向棘轮冻结只拦新增，默认落 `~/.hwf/state/verify-bases/<项目>/` 零入侵业务仓，多台机器通过 `scripts/verify-sync.py` 挂载内网 GitLab 独立共享仓无感语义合并同步、硬拒 GitHub，同时保留仓内契约只读叠加）；`dev-review-loop.py` 进评审前必跑 `repo-gate.py` + `semantic-lint.py`（命中退出码 `2` 秒打回 `dev` 自修，不耗评审预算），`release-check` 与 `delivery-done` 硬核验终版 SHA 凭证；任务收尾（`wrapup.py`）与周期复盘（`retrospect.py`）通过 `scripts/verify-evolve.py` 采集打回/真机逃逸/`debug`/7 天热修教训，经四道沙盒校验（正样本必拦、负样本必放、近 30 次 `main` 提交零误伤、耗时达标）自动迭代新验证项并自动退场过期/误报规则（详见 [通用验证基座与自动迭代](verification-base.md)）。
  - **受控自动接力（`dev-review-loop.py`，可与单步评审自由切换）**：后台托管「开发 → `semantic-lint` 报红自修（≤2 次）→ 独立 `code-review` → 打回单趟返修与增量复审」；按「**连续打回 2 轮熔断**」记账（`approved` 立刻清零、`unclear` 自动复检并追问一次不扣次），连续满 2 轮或触发架构师升级时熔断退出 `3`，须由 `arch` 落盘裁定（`--arch-ruling`，核验 `role-ledger.jsonl`）或你拍板（`--user-ruling <评论链接>`）解锁并清零计数。

## 单元测试边界、极简模式与 `debug` 短路线

- **常规需求**：不强制每个切片拍红跑源码快照，`dev` 直接交付可运行代码 + 真实有效单测，由 `code-review` 第一优先严查单测真实性；怀疑假单测时打回走 `test-evidence.py` 补基线红跑反证。
- **`debug` 修 bug 与不可逆高危切片**（资金/数据迁移/鉴权/持久化状态机）：保留 `scripts/test-evidence.py` 先红后绿留证。
- **极简模式 / 极简短路径**（摸底判为局部简单单，或发 `/go 极简`、`极简模式`、`minimal`）：免等待用户确认验收条件与整项代码评审，验收清单写入 `STATE.md` 后直接自动推进 `dev（实现+真实单测+repo-gate+semantic-lint）→ develop 部署 → 独立 test 真机录屏验收 → release-check + delivery-done 交卷`；动手发现超界或不可逆风险立刻自动升级常规评审。
- **显式 `debug` 短路线**（发 `/go debug`、`/go 修bug`、`/go 改bug`）：免等待用户确认验收条件与整项代码评审，走 `dev（先红后绿单测+修复+repo-gate+semantic-lint）→ develop 部署 → 独立 test 真机录屏验收 → release-check + delivery-done 交卷`。

## 开工前分流与验收卡

开工前调度者先做 1–2 分钟轻量只读摸底，按改动面分流（刚在对话模式完成分析转 `/go` 且已覆盖影响面时不重派 `arch` 重写全文）：
- **局部简单单（自动进入极简短路径，免等确认）**：调度者核对 `file:line` 并确认无不可逆风险后，直接把 1–3 条编号验收清单（`<用户可见结果> ｜ 证据：<怎么证明>`，默认只含 `smoke` 中 `default` 不为 `false` 的站点）与路径口径记入 `STATE.md`，**不发 `todo` 等回复，立刻自动推进**（保留单测 + `semantic-lint` + 独立真机录屏）。
- **常规/复杂单（`arch` 起草 4 项验收卡，等你确认后开工）**：① 改哪块、有无不可逆风险与回滚做法；② 编号验收清单；③ 团队造不出来的外部前提；④ 前后端并行时补接口约定（需拆单时同卡附发布方式与子单清单一次拍板）。

## 自动化测试与真机录屏验收

```mermaid
flowchart TD
  S[开新会话] --> P[预检 ≤10 分钟<br/>版本/服务/浏览器/主流程/造数]
  P -->|不满足| B[立即停下报阻塞]
  P -->|部分造不出| H[缺项标阻塞，其余照测]
  P -->|全部就绪| T[逐条实测并成段录屏取证]
  H --> T
```

- **预检与止损**：开测前先做 ≤10 分钟预检；同一验收点造条件连续失败 2 次即标阻塞跳过；阻塞原因未变不原样重派；每次测试（含复测）开新会话。
- **统一录屏与上传核验**：按验收编号成段用 `scripts/test-record.py` 录成紧凑 `.mp4`（界面或文案回改后旧录屏作废必须重录），经 `scripts/upload-media.py create` 上传（自动拦截白屏/崩溃废片与暴露明文密码画面）并用 `check` 核验可访问与 SHA-256；交卷评论必须在 `<details>` 折叠区外贴出固定 3 列「验收标准对账表」（`| 验收标准 | 结果 | 过程录屏与时间段 / 验证证据 |`，严禁将附件直链拆成独立列以免挤扁播放器，第 3 列内用 `<br>` 纵排实测说明、时间段、独立成行的播放器与 `/-/project/<项目ID>/uploads/...` 裸直链）。需要在线直开的长图文 HTML 报告走 `scripts/upload-html.py` 上传并校验 SHA-256。
- **浏览器、桌面端与测试账号**：网页测试只用已运行的默认 Ego Lite（严禁手动多开/重启 `ego lite.app`，遵守 `Fetch.enable` 防自锁约定）；桌面端测试优先通过 `scripts/test-electron.py` 启动独立资料目录与 CDP 端口，首选 `playwright-cli attach --cdp` 驱动界面（复杂编排或主进程校验配合 Playwright `connectOverCDP` / `_electron`）、配合 `scripts/test-record.py --mode cdp` 无遮挡录屏，外部 OAuth 登录走 `test-electron.py oauth-handoff` 在隔离 Ego Lite 空间完成回调（仅系统原生菜单/弹窗按需配合 Computer Use 与 `--mode window` 录屏）；测试账号通过 `scripts/test-account.py` 按标签（`free`/`paid`/`plus-trial`/`region:cn`/`region:intl`）领取并由 `scripts/test-browser.py --mode ego` 脱敏自动登录（同时兼容 Markdown 表格与列表/键值格式，自动过滤历史占位指纹）；遇到真人验证码或人工登录门槛即刻交接，在就绪窗口等你完成登录。
- **部署等待**：代码合入 `develop` 后统一用 `scripts/wait-pipeline.py --repo <主仓库> --ref <分支>` 等待流水线（内置瞬时网络抖动短重试；`--sha` 自动展开短提交号并前缀匹配；未创建流水线默认 180 秒通过 `--create-timeout` 快速止损并给出跨 ref 诊断提示；`--job` 自动沿 `/bridges` 递归追踪下游子流水线中的同名作业或桥接任务，且父子流水线全部结束后仍未命中该作业时立刻止损并列出实际作业与桥接提示）。

## 不可逆风险与前后端并行

- **不可逆风险务实边界**：只针对存量数据改删/迁移、升版本、强制上线顺序/跨端不兼容、资金扣款、放宽鉴权要求可操作回滚方案与上线顺序；无风险常规需求 `code-review` 通过即放行，不再机械拉架构师复签。严禁借防风险索要不存在的隔离环境或改造 CI 基建。
- **前后端并行**：同一需求同时改前后端时，由 `arch` 先定好接口约定（路径、字段、错误码、兼容性），你确认后 `dev-be` 与 `dev-fe` 同步开发、各自独立评审；合并 `develop` 与上线 `main` 均严格「先后端、后前端」，后端部署好后再由 `test` 连真实后端验收前端。

## 大任务拆子单与调度者防爆上下文

```mermaid
flowchart TD
  P[父单：arch 验收卡附拆单清单与发布方式] --> OK{{你一次性拍板父单与拆单}}
  OK --> REG[父单登记 split-plan]
  REG --> INBOX[收件箱自动推进<br/>按依赖解锁，全机最多 2 个活跃子单]
  INBOX --> C1[子单独立调度者 Tab<br/>干净上下文，免重复确认]
  C1 --> MODE{发布方式}
  MODE -->|一起上线 shared| S1[子单过单测 + 独立评审<br/>合入共用 release-父单]
  S1 --> S2[全部子单齐活 → 唤醒父单<br/>统一合 develop 做全链路真机录屏验收]
  S2 --> S3{{父单跨子单独立性硬校验<br/>统一合 main}}
  MODE -->|分开上线 independent| I1[子单独立 release-子单<br/>各自完整真机验收并留档]
  I1 --> I2{{当前批全部待上线 → 自动唤醒父单汇总<br/>只在父单统一验收、合 main 并联动关单}}
```

| 维度 | 一起上线（`shared`） | 分开上线（`independent`） |
| --- | --- | --- |
| 汇总分支 | 共用父单的 `release-<父单>` | 各子单独立 `release-<子单>`（支持跨仓库） |
| 真机验收 | 子单过单测 + 独立评审合入父分支，齐活后父单统一合 `develop` 做全链路录屏验收 | 各子单各自合 `develop` 录屏留档，齐活后自动唤醒父单汇总成一条父单验收评论，用户只在父单验收 |
| 独立性硬校验 | 父单交卷时跨全部关联子单联查「作者 ≠ 审者 ≠ 真机验者」 | 各子单各自过 `delivery-done` 硬门禁 |
| 飞书通知与状态 | 子单过程留 GitLab 不刷飞书（仅阻塞透传）；合入父分支完成后切 `状态:待上线` 并退出独立巡检，关父单时联动关闭 | 交卷留档在子单不直刷飞书（仅阻塞或子单直接答复透传）；待上线后退出独立巡检归口父单统一验收，合 `main` 后关父单联动关闭全部子单 |

- **跨仓库拆单、父单统一验收与关联单关闭提醒**：`independent` 模式支持跨仓库步骤——每步可指定 `project`、直接绑定已有跨仓 `child_url`（不重复建单、自动跳过历史评论水位）、按 `unlock_on: "closed"` 等上游关单解锁，或配置 `wait_for_package`（如 `["@scope/ui@0.1.0"]`）等 GitLab 包仓库发包成功后再自动到目标仓拉起下游调度者（继承 `approved_by` 免重走门槛 1）；首次触达尚未初始化的跨仓目标项目时，收件箱自动补齐 GitLab 10 个标准标签、需求看板与本地 `.git/info/exclude`（不改脏目标业务仓文件），调度者亦可自行调用 `init-project.py <仓库> --apply --no-repo-files` 免打扰用户。收件箱建子单时同步建立 GitLab `/links` 关联，合入判定只认来源分支名（`release-<子单号>`）、关联 MR 或真实 commit（不扫 MR 描述防误判）；无论同仓还是跨仓，当前批次可运行子单全部交卷进入 `状态:待上线` 时自动唤醒父单汇总全部子单对账表、录屏与待合 MR 到父单一条评论，用户只在父单验收与确认关单（返工重交自动再唤醒）。未登记到同一 `split-plan` 的松耦合跨仓关联单，在交付父单正常关闭后由收件箱自动检测（`watched_issues` 与 GitLab `/links`）并经飞书秘书推送「上游已完成，关联单可开工」提醒，引用回复 `/go` 即可开工。
- **分批拆单与防重派单保护**：同一父单追加新批次时，`task-record.py split-plan` 默认拒绝把上一批已完成步骤静默重置为 `pending`（新批次仅列新步骤，或为保留的历史步骤显式带原 `child` 字段），并与收件箱共用 `progress.lock` 互斥锁和增量合并；收件箱建子单前额外核查父单已有 `子任务` issue，命中同标题子单立即拦截并通知父调度者。
- **防重拉精准放行与子单启动熔断**：`start-scheduler.py --launch` 同步返回 `pane_id` 并记入收件箱状态（同时写入 `launch_targets` 与 `scheduler_sessions`）；普通任务在调度者尚未写 `INDEX.md` 时，存活且健康的原窗格直接接管后续追问（若处于 `error`/`blocked` 则先等自愈或人工处理、不吞消息），即使超过 10 分钟冷却期只要原窗格仍存活且未改接他单也绝不盲目双开；10 分钟冷却期内若 `hc` 确认原窗格已退出或已改接他单、且同仓无其他在线调度者接手该单，则立即解除冷却放行重拉（`hc` 异常或无窗格记录时 fail-closed 保留冷却）；同轮多入口扫到同一延迟重试评论自动去重。子单进入 `running` 后若对应窗格在建档（写 `INDEX.md` 或 `STATE.md`）前即退出或进入 `error`（满 60 秒）、持续空闲无进展（满 5 分钟；无窗格记录的遗留态满 10 分钟），收件箱清理该空窗格并自动重派 1 次，仍未建档则熔断并唤醒父调度者（`stage=boot`，绝不无限重派）；后续建档或合入后自动清零。
- **调度者安全断点自动清脑**：任何在途调度者单会话达 **12 轮外部消息**、**自上次清脑后派发成员 ≥8 次**或**会话文件超体积上限**时，收件箱仅在安全断点（调度者 `idle`、手头 0 个活跃/阻塞子代理、无存活的 `active_locks.py` 后台锁且已过 20 秒唤醒冷却期、且 `agy` 底部托盘无运行中后台命令）自动瘦身 `STATE.md`、执行 `reset-session.py` 清空上下文，再从 `STATE.md` 无缝续跑（不再按 4 小时过夜墙钟误清，也不会自激循环）。
- **收尾自动关窗与 24 小时重开缓冲**：任务彻底收尾关单（或 `shared` 子单合入父分支收尾）后，收件箱默认在安全断点自动关闭该调度者 Tab，避免空转会话堆积。已关闭的 issue 会保留 **24 小时高频重开缓冲期**（覆盖交付单 `origins`、对话单 `followed` 与待处理单 `watched_issues`），每轮 60 秒批量检查状态；超过 24 小时后，交付单继续保留 **14 天 / 每 5 分钟**低频重开兜底（遇瞬时网络错不提前推进水位，下轮即补查）。一旦检测到被他人（如验收打回）或无新指令重开，立即恢复跟踪并由飞书秘书推送「已重新打开」提醒（附操作人与最新打回/重开评论摘要），巡检不再误报「已收尾」，等待你回复或 `/go` 再派调度者（若本人重开并同步评论则同轮直接接管，不重复发待确认卡；已 `/取消跟踪` 的单不复活）。

## GitLab 看板、10 标签体系与日常指挥

标签精简为 10 个：`需求`、`子任务`、`备忘`、6 个 `状态:`（`等你处理` / `待开始` / `方案中` / `开发中` / `测试中` / `待上线`）、`herdr-auto`。正式需求/子任务始终只保留 1 个标准 `状态:` 标签：收件箱在开工（含带验收卡上下文的自然确认回复与本地交付态自愈补登）、`shared` 子单合入父分支完成（自动切 `状态:待上线`）以及 `task-record.py` 在发 `todo`/`delivery-done`/`shared` 子单 `step-done`、登记新批准的 `split-plan`（自动清空审批前残留的「待用户事项」并推进父单至 `状态:开发中`）、更新交付期 `当前阶段` 与 `待用户事项` 时均会自动同步对应任务自身的标准进度与类型标签并清理误打的非标 `状态:*` 标签（按任务标识精准匹配 issue 防止子单串改父单，拒绝把「等收件箱/子单自动推进」误写入「待用户事项」，对话模式与已关闭单不动）；父单在拆单推进期间刷新 `progress` 时顶部「现在」自动同步最新子单进度（收件箱每轮将运行中子单的「待上线 / 等你处理 / 进行中」实时同步回 `progress.json` 与父单进度清单，并记录建单、改状态、完成与唤醒事件日志）；与当前需求无关的既有小问题统一建仅带 `备忘` 标签的轻单（不进需求看板、不自动接活，评论 `/go` 自动转正交付，不做直接关单）。

| 看什么 / 做什么 | 怎么做 |
| --- | --- |
| 看需求全局进度 | 项目「需求看板」（`?label_name[]=需求`，地址见 `docs/agents/herdr-project.yaml`） |
| 看单张任务进度与上线清单 | 根 issue 正文顶部（已验证结果/下一步/是否等你处理）、勾选列表与「上线清单」表 |
| 切回长任务 30 秒恢复现场 | `python3 ~/.hwf/scripts/task-record.py brief-html --repo <主仓库> --task <任务标识> --open` |
| 发起任务 | 新建 issue 打 `herdr-auto` 并指派给 Agent（或在任意非归档项目 `@Agent`）立即进入只读**对话模式**；正式新单指派给白名单本人且满 `auto_analyze_assigned_delay_seconds`（默认 180 秒 = 3 分钟，可热配置）无人处理时，收件箱也会自动拉起只读调度者分析（跳过 `备忘`、`子任务`、归属在途交付父单的关联单、声明了未关闭前置依赖的排队单及已手动处理单；前置单关闭后自动推送可开工提醒；改代码仍等 `/go`） |
| 开工交付 | 评论 `/go` 或自然语言明确说开工（`/go 极简`、`极简模式` 走极简模式免确认自动推进；`/go debug`、`/go 修bug` 走 debug 短路线） |
| 常用控制命令 | `/status`（收件箱直答进度不打扰调度者）、`/new`（清脑续跑）、`/免打扰`、`/详尽`；描述写 `/model ...`、`/thinking ...` 指定调度者参数；选项题直接回复数字代选 |

**通知模式**（默认免打扰）：
- **免打扰（默认）**：等你处理、风险、对你提问的实质答复、`/status`、整项交卷立即推飞书私聊；步骤完成汇总、方案/用例存档、正常收尾回执只留 GitLab 备查。
- **详尽（`/详尽`）**：每个小阶段进展、汇总与回执均写 GitLab 并推飞书私聊。

**防卡住与防静默躺平**：
- **统一发送护栏（`herdr_runtime.send_text`）**：新建 `agy` 窗格就绪检测支持模型段稳定宽限（`ready_settle_s=6s`），避开初始空壳早熟 `idle` 竞态；若 `agy` 因产物落盘上报 `blocked (Approve plan)` 但屏幕已回到主输入提示符且仅带 `N artifact(s) · /artifact to review` 提示（无真实确认弹窗），统一通过 `resolve_effective_status` 归并为 `idle`，并在 `send_text` 中自动补 `--force` 越过 `hc send` exit 9 拦截（真实权限弹窗仍严格拒绝绕过）；收件箱转达、飞书秘书催办/撤回通知与各调度脚本发消息前，若目标为非 `working`/`blocked` 态的 `agy` 窗格且底部停在可按 `Esc` 关闭的弹层（如 `/usage` 的 `Models & Quota`，底部无 `? for shortcuts` 且带 `esc Close`/`esc Cancel` 等提示），先自动按 `esc` 清理并复核（清不掉则拒绝盲发）；发完后校验 `hc send --json` 返回的 `started`（斜杠命令与不上报状态的程序自动放行），若 `started=false` 则短轮询复核防慢启动误判，必要时对竞态弹层补清重发或对未提交输入框草稿补按一次 `enter`（不重复粘贴正文），仍未启动则附屏底摘要报失败（新建调度窗格确认旧会话未启动后同窗格重试 1 次再回收），避免收件箱误标「已转交」静默丢消息或重复开窗。
- `member-wait.py` 每次最多等 10 分钟、每 30 秒看一次成员状态与屏幕：遇到 `Verification Required`（如 Google 403 账号校验）或 Herdr `error` 状态时，若是不可自愈的登录/代理/额度硬故障立刻报用户，否则 30 秒内先自动发「继续」尝试续跑（15 分钟滑动窗口内最多 2 次，若画面未动或仍反复中断则立刻升级告警，不再白等 5–15 分钟）；`working`/`unknown` 静止满 3 分钟先调 Jev 诊断是否停在确认框或隐蔽报错，持续断网报错满 5 分钟或静止 15 分钟判为卡住并换新会话重做（鉴权/额度/确认框或 1 小时二次卡住则报阻塞找你）。
- 调度者 `agy` Hooks 与 `omp` 扩展会拦截「进行中且无待用户事项、却 0 活跃成员且 0 后台等待」的静默停止（兼容 `INDEX.md` 中英文在途状态，父单等待未完结子单期间且无熔断升级时自动豁免）；收件箱每 60 秒检查在途调度者（含刚拉起尚未写入 `INDEX.md` 的对话/交付调度者）屏尾瞬时网络报错（含 `agy` 冷启动断网导致的 `plan model not specified` 与 `net/http: TLS handshake timeout`）/`Verification Required`/`error` 状态并自动发「继续」续跑（15 分钟最多 2 次，屏尾未动或登录/额度硬故障立即熔断登记并通知父单与飞书秘书告警）；飞书秘书白天每 5 分钟快检空转与异常中断（排除 `active_locks.py` 后台任务、`agy` 托盘运行态以及等待子单中的父单），满 15 分钟先往调度者终端直接发一条 `[秘书巡检催办]`（只是提醒，不是用户指令，不构成开工、合并或上线授权），再过 15 分钟仍没恢复才私聊告警用户。

## 子代理生命周期、收尾与 worktree 清理

- **阶段中用完即释**：结果交接完且无下一项明确工作就释放子代理。同一任务同角色默认最多保留 1 个空闲候补（跨目录派活时 `member-start.py` 自动切目录重启并回收多余空闲副本）；进入 `状态:待上线` 或长阻塞等待前，统一跑 `member-release.py --issue <编号> --all-idle` 释放本单全部空闲子代理（不删 worktree、分支和证据）。
- **整单收尾核对**：`member-start.py` 通过 `hc` 标签（`hwf.role`、`hwf.issue`、`hwf.scheduler`、`hwf.session`）与 `state/members.json` 精确跟踪成员归属；`wrapup.py` 核对原 issue 无未答用户留言，关父单（`--close-request`）前通过 GitLab `/links` 与 `progress.json` 双路核查同仓及跨仓仍打开的归属子单（`split-plan` 已完成的同仓/跨仓子单自动随父单关闭，其余未表态子单阻断关单并要求显式 `--close-child`（支持 `#编号` 与 `项目#编号`）随关或 `--keep-child` 保留写进回执，防漏关子单），随后通过 `stop-test-services.py` 停止本地测试服务及已脱离编码 Agent 的非监听残留进程（如单测、构建器、Electron，同时保护活跃编码 Agent 及其子进程、交互式 Shell 与桌面应用）、用 `hc kill` + `hc rm` 回收本单全部空闲子代理并回读校验（仍有活跃工作或身份不明成员时保留并报未完成，绝不误关）、清理干净且已推送远端的本单临时 worktree、更新 `INDEX.md` 并留下收尾回执。
- **跨仓历史清理**：收件箱每日例行跑 `clean-tmp.py` 回收超过 10 天、干净且已推送远端的历史 worktree（自动清掉 `.vite`、`__pycache__`、`coverage` 等可再生缓存，删 worktree 前先清其残留进程，并巡检回收指向已删除 worktree 目录的孤儿进程；保留目录按原因分类汇报）。

## 飞书指挥、主动接活与周期复盘

- **飞书指挥与私聊秘书**：详见 [飞书接入与秘书指南](feishu-setup.md)。
- **GitLab 主动接活**：详见 [GitLab 主动接活指南](proactive.md)。
- **通用验证护栏与远程共享仓**：详见 [通用验证基座与远程护栏同步](verification-base.md)。
- **共用记忆系统接入**：详见 [共用记忆系统接入指南](memory-setup.md)。
- **每周二、周五 12:00 周期复盘**：常驻收件箱自动汇总本周期交付流程、飞书桥、收件箱、Jev 五道决策关卡、通用验证基座与验证沉淀有效性（产出/自动化转化漏斗/积压归因/实战拦截与热修逃逸）、共用记忆库有效性（锚点失真/结构错误/条目膨胀/整理间隔/交付引用率）及流程健康度数据，由 `services.retrospect`（默认 `agy` + `gemini-4-neon-high`，`high`，支持 `fallbacks` 自动降级到 `codex` 或本机覆盖为 `pi`；重试耗尽时强制推送飞书私聊告警杜绝静默停摆）围绕「**松绑但不放纵，反对纯打补丁**」输出双向体检、记忆与验证沉淀有效性评估及分类建议，并对各仓积压的验证沉淀触发 `verify-evolve.py synthesize` 受控规则/单测合成。单人模式推送飞书私聊并生成本机交互报告 `~/.hwf/state/retrospect-latest.html`（合盖漏过 12:00 时 72 小时内唤醒自动补跑）；**多人共用内网 `verify-bases.git` 时**，在 1 台汇总机执行一次 `python3 ~/.hwf/scripts/retrospect.py team-init --chat-id <飞书群ID>` 即可启用团队汇总模式——其余成员零配置在 12:00 仅上传脱敏统计摘要至 `retrospect-digests/`（不重跑模型、不刷私聊），汇总机于 12:15 拉齐全队摘要跑一次团队复盘并推送目标飞书群（自动提炼跨人共性痛点与版本漂移、自动清理 60 天前旧摘要）；后续更换汇总机或切换飞书群只需在新机器重跑一次 `team-init`（共享仓 `_team.json` 携带单调版本号与唯一 `aggregator_id`，旧机自动让权防双发），执行 `retrospect.py team-off` 可全员退回单人私聊模式。

## 怎么装与日常运行

前提：安装好 **`herdr-core` / `hc`**（桌面端可用 Herdr Desktop 或 Alma；未装 `herdr-app` 时自动直写 `herdr-core` 布局文档）、`glab`（已登录）以及角色配置里用到的 Agent CLI（`agy` / `codex` / `omp` / `claude` / `pi`）。

```sh
# 1. 克隆到 ~/.hwf 并执行安装（链接 skill、安装 agy Hooks 与 omp 扩展、校验依赖）
git clone git@git.bootingai.net:ai-hub/skills/workflow/team-up.git ~/.hwf
sh ~/.hwf/install.sh

# 2. 每个要接入的业务仓库运行一次（先不加 --apply 可预览）
python3 ~/.hwf/scripts/init-project.py ~/code/<仓库> --apply \
  --smoke "国内=https://<测试环境地址>"

# 3. 打开 Herdr Desktop，在目标仓库 Space（如 web-v1）下开两个常驻标签页：
#    - 标签页「gitlab 监听」：
python3 ~/.hwf/scripts/gitlab-inbox.py
#    - 标签页「飞书监听」（可选，先按 docs/feishu-setup.md 配好）：
python3 ~/.hwf/scripts/feishu-bridge.py
```

`init-project.py` 会自动补齐 10 个标签、需求看板、本机收件箱路径登记与 `docs/agents/herdr-project.yaml`，支持幂等重跑；传 `--no-repo-files` 时仅补齐 GitLab 标签/看板、本机登记、`.git/info/exclude` 与验证基座，不修改业务仓任何受追踪文件（供调度者遇到未初始化仓库时自动调用）。

不走 GitLab 收件箱、想手动为一个仓库拉起调度者时，直接运行：

```sh
python3 ~/.hwf/scripts/start-scheduler.py --launch --repo ~/code/<仓库> --task "<issue 链接或具体需求>"
```

常用运维命令速查：

| 要做的事 | 命令 |
| --- | --- |
| 打开 Herdr Desktop 界面 | `open -a Herdr` |
| 查看全部运行中的调度者与子代理 | `hc ls` |
| 查看桌面端 Space / Tab / 子代理布局 | `herdr-app ls` |
| 查看某个终端详情与最近输出 | `hc get <name\|id>` / `hc read --lines 80 <name\|id>` |
| 查看全部角色当前生效模型与来源 | `python3 ~/.hwf/scripts/role_config.py show` |

> **提示**：首次在 Herdr Desktop 里录屏/截图若提示缺权限，到「系统设置 → 隐私与安全性 → 屏幕录制」勾选 `Herdr.app`；电脑重启后打开 `Herdr.app`，在常驻标签页重跑 `gitlab-inbox.py` 与 `feishu-bridge.py` 即可恢复监听。

## 个性化配置与改动协作

- **替换账号、白名单、指派自动分析延迟或忽略机器人**：在 `~/.hwf/gitlab-inbox.local.json`（不入库）覆盖 `allowed_users`、`auto_analyze_assigned_delay_seconds`（默认 `180` 秒，支持免重启热生效，`0` 为立即拉起只读调度者）等字段；若团队内有非原生 `bot` 标记的自动化服务账号，可配置 `"ignored_actors": ["service-bot"]`，自动跳过其发给机器人的待办以及对本人的纯 `@` 提及待命提醒（仍保留其指派给本人的正式登记单并在满延迟后自动只读分析；GitLab 原生 `bot=true` 账号默认适用同样规则）。
- **调整本机角色模型**：编辑 `~/.hwf/roles.local.yaml`（不入库），仅写要覆盖的角色，全部角色与后台服务免重启热生效。
- **任务记录与证据目录**：统一保存在各业务仓的 `.hwf/tmp/<任务标识>/`（不提交；大包拆检放 `/tmp/hwf-inspect-<编号>/` 用完即删），`STATE.md` 写长后自动把历史阶段无损归档至 `STATE-history.md`。
- **修改流程或文档（开发与线上隔离，按 tag 发版）**：按 [`AGENTS.md`](../AGENTS.md)「本仓维护与发布」在独立开发仓（如 `~/code/team-up`）修改代码、协议与文档并跑通测试，日常先推 `main` 供维护者本机验证（在 `~/.hwf/gitlab-inbox.local.json` 设 `"auto_update": {"channel": "main"}`）；确认稳定后运行 `python3 scripts/release.py publish <X.Y.Z> --notes-file <说明文件>` 统一更新 `CHANGELOG.md`、在 GitLab 与 GitHub 同步打 tag 并创建 Release。全员 `~/.hwf` 首次安装即自动锁定最新正式 tag，常驻 `gitlab-inbox.py` 默认每 15 分钟检查新正式 tag 并在 CI 绿灯后自动受控升级、推送一条飞书升级简报（自检不过自动回滚并拉黑坏 SHA；当前领先最新 tag 时防自动降级；如需纯手动可设 `"enabled": false`），也可随时手动跑 `python3 ~/.hwf/scripts/update-runtime.py` 立刻更新（异常用 `--rollback` 或 `--ref <tag|sha>` 一键回滚）。更新期间脚本自动写 `~/.hwf/state/updating.lock` 暂停热重载、按需重跑 `install.sh` 并做上线自检，删锁后常驻 `gitlab-inbox.py` 与 `feishu-bridge.py` 经独立子进程校验语法、导入与核心入口后一次性整包热重载（校验未通过则跳过本轮，避免半成品导致停机）。

## 已知限制

- 依赖本机运行 Herdr Desktop / `herdr-core`；电脑关机或休眠期间轮询暂停，唤醒后自动补收。
- 收件箱依靠独立的 Agent GitLab 账号区分人类指令与 Agent 发言，暂不建议拿本人账号充当 Agent 账号。
- 交付成员默认以免审批（YOLO）权限运行，请只在受信任的仓库中使用；禁止远程服务器执行命令、保护凭据等全局红线仍然严格生效。
- 多角色跨模型协作的额度消耗高于单 Agent；明确修 bug 可直接发 `/go debug` 走短路线，局部简单单默认走极简短路径（免确认验收条件自动推进）。

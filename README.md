# team-up：Herdr Desktop 自由交付流程

**这是什么**：一套运行在 **Herdr Desktop（`Herdr.app` + `herdr-core` / `hc`）** 上的多 AI Agent 团队交付系统，用「六条铁律红线 + 四道交卷硬门槛 + 角色资源菜单 + 脚本硬底座」把 GitLab 需求从摸底分析推进到真机验收与待上线 MR。

每个 GitLab issue 占 1 个独立的调度者 Tab（默认 `agy` + `gemini-4-neon-medium`），领取的 `arch` / `dev` / `code-review` / `test` 等成员作为 `hc` **侧边栏子代理**折叠挂载在对应调度者下方；常规/复杂需求的开头验收清单与全部需求的结尾真机交付由你本人把关，进入极简模式或 `debug` 模式后免等确认验收条件直接自动推进，中间的独立性、红线预检与防卡死全部由脚本与 Hook 自动兜底。本机 `~/.hwf` 作为只读线上运行目录，日常开发与测试在独立开发仓（如 `~/code/team-up`）完成；全员默认按正式发布 `tag`（如 `2.1.0`）受控升级，不随日常 `main` 提交频繁变动，详见 [CHANGELOG.md](CHANGELOG.md)。

*(注：旧版终端 `herdr 0.9.5` + `hwf` 的最后一个稳定封版保留在 git tag `1.0.0`，当前 `main` 为 Herdr Desktop + `hc` 单轨架构。)*

## 详细文档（`docs/`）

原 Wiki 文档已全部迁入仓库 `docs/` 并按最新代码同步维护，直接在 GitLab / GitHub 阅读即可：

| 文档 | 内容 |
| --- | --- |
| [Herdr 团队模式详解](docs/team-mode.md) | 完整架构与运行指南：角色与模型、四道交卷硬门槛、大任务拆单、10 标签体系、自动清脑与收尾清理 |
| [飞书接入与秘书指南](docs/feishu-setup.md) | 飞书自然语言提需求、工具化智能秘书（半小时巡检 / 空转快检 / 暂停巡检 / 取消跟踪 / 临时静音 / 读写长期记忆 / **私聊直连本机 Agent**）、接入步骤与排障 |
| [GitLab 主动接活指南](docs/proactive.md) | 无人触发时跨全量非归档项目的只读排查（`auto` 档）、交互报告、标注与规则回归验证 |
| [通用验证基座与远程护栏同步](docs/verification-base.md) | 面向任意项目的自动建验证护栏（含 Monorepo 子包探测）、单向棘轮、确定性硬门禁（`repo-gate.py`）、四道沙盒自进化、跨仓迁移（`migrate`）与**内网私有远程共享仓从零搭建指南** |
| [共用记忆系统接入指南](docs/memory-setup.md) | 团队项目记忆多人自动同步（`~/.agents/team-memory/`，仅同步项目层）与个人长期记忆库（`~/.agents/memory/`），包含零配置自动接入、多人无冲突合并、静默保护、复盘体检与代码锚点自愈 |
| [多桌面客户端演进思路](docs/desktop-ideas.md) | 不依赖 Herdr，在 Claude Code 桌面版 / Codex App 中复用同套交付规矩的架构思路（未实现） |

## 快速安装与启动

前提：本机已安装 `herdr-core` / `hc`（搭配 Herdr Desktop 或 Alma 桌面端均可；未运行 `herdr-app` 时标签页命名、子成员显示名同步与空间读取自动走 `herdr-core` 原生布局文档 `doc.get`/`doc.set`）、已登录 `glab`，以及角色配置用到的 Agent CLI（`agy` / `codex` / `omp` / `pi` / `claude`）。

```sh
# 1. 克隆并安装（首次安装自动切至最新正式发版 tag，链接 skills、安装 agy Hooks 与 omp 扩展、校验依赖）
git clone git@git.bootingai.net:ai-hub/skills/workflow/team-up.git ~/.hwf
sh ~/.hwf/install.sh

# 2. 为要接入的业务仓库初始化一次（不加 --apply 可先预览；若不想改脏业务仓文件可加 --no-repo-files，跨仓拆单也会自动补齐 GitLab 标签与看板）
python3 ~/.hwf/scripts/init-project.py ~/code/<仓库> --apply \
  --smoke "国内=https://<测试环境地址>"
```

打开 Herdr Desktop（`open -a Herdr`），在业务仓库 Space（如 `web-v1`）下开两个常驻标签页：

```sh
# 标签页「gitlab 监听」：监听全量非归档项目指派 / @ / 评论，驱动调度者与定时任务
python3 ~/.hwf/scripts/gitlab-inbox.py

# 标签页「飞书监听」（可选，需先按 docs/feishu-setup.md 完成配置）
python3 ~/.hwf/scripts/feishu-bridge.py
```

不想经由 GitLab 收件箱、直接手动为仓库拉起一个调度者时：

```sh
python3 ~/.hwf/scripts/start-scheduler.py --launch --repo ~/code/<仓库> --task "<issue 链接或具体需求>"
```

**推荐的可选配套（让这套体系越用越稳、多机共享）**：
- **搭建远程验证护栏共享仓**：默认每台机器本地自动为接入仓库建确定性验证基座；若希望多机/团队共享所有仓库沉淀的验证护栏与演进规则，在内网 GitLab 建一个私有空仓并运行一次 `python3 ~/.hwf/scripts/verify-sync.py init <gitlab-url>` 即可，详见 [通用验证基座与远程护栏同步](docs/verification-base.md)。
- **接入共用记忆系统**：内网团队只需与 `team-up` 同组新建 `team-memory.git`，所有成员跑 `install.sh` 即自动接入并定时双向同步**项目层记忆**至 `~/.agents/team-memory/`（个人跨项目层 `_global/` 严格留在本机 `~/.agents/memory/` 不共享）；想同时配个人记忆框架可基于 `https://github.com/pjhpeter/memory` 初始化，详见 [共用记忆系统接入指南](docs/memory-setup.md)。

## 仓库结构

| 位置 | 作用 |
| --- | --- |
| `PROTOCOL.md` | 唯一核心交付协议：入口摸底分流、六条铁律红线、四道交卷硬门槛、角色菜单与运行底座速查 |
| `protocol/` | 两份底座手册：`communication.md`（通知模式、独立需求边界与收件箱行为）与 `worktrees.md`（worktree 生命周期与资料保全） |
| `docs/` | 面向人阅读的完整使用与运维文档（团队模式、飞书接入与秘书、主动接活、通用验证基座与远程护栏、共用记忆系统接入、桌面演进思路；`docs/refactor-v2/` 存放 v2 重构设计、基准与验证报告） |
| `skills/` | 成员与通用作业手册（`install.sh` 链接至 `~/.agents/skills/`、`~/.claude/skills/` 与 `~/.codex/skills/`）：`scoped-code-review`、`real-browser-acceptance`、`test-first-evidence`、`acceptance-test-cases`、`advisory-discussion`（跨模型折中盲审建议讨论工作流，按收敛信号与信息增量动态推进，默认 5 轮阶段汇报可配置，含最低成本反证与逆转条件） |
| `roles.yaml` | **全部角色的团队默认配置源（入库）**：定义 12 个团队角色（`team`，含临时只读讨论对手 `discuss`）、5 个后台服务（`services`：`secretary` / `proactive` / `retrospect` / `verify_synth` / `typesafe`，支持 `fallbacks` 自动降级链）与私聊直连本机 Agent 预设（`direct_agents`：`direct` / `discuss`）。本机个人覆盖写在不入库的 `roles.local.yaml`，**全部角色、后台服务与直连预设改完免重启热读生效** |
| `herdr/` | `herdr/config.yaml` 为 `role_config.py sync` 生成的团队默认配置参考（请勿手改）；如需将角色切为 `droid`，会自动托管对应 `droid-<role>.json` |
| `scripts/herdr_runtime.py` | `herdr-core`（`hc`）统一运行时底座：封装终端启停、标签、状态轮询、发送前清理 `agy` 可关弹层（如 `/usage`）与发后启动核验、布局文档读写（优先 `herdr-app`，未运行时自动回退至 `hc` 原生 `doc.get`/`doc.set` 同步标签页与子成员显示名并随关闭自动清理，兼容 Alma）与多工具会话文件反查 |
| `scripts/hwf_core/` | Python 3.9+ 标准库零依赖共享正交底座（`io.py`、`proc.py`、`state_docs.py`、`html_page.py`、`cli.py`、`accounts.py`、`cdp.py`、`memory.py`、`version.py`）：统一收口原子读写与文件锁、子进程/Git 探测、核心状态文档读写、单文件浅色 HTML 渲染、CLI 包装、测试账号多格式解析、本地 CDP 通信、共用长期记忆库受控读写及版本号解析与飞书升级通知 |
| `scripts/` | 全部核心自动化脚本（详见下节分类速查） |
| `CHANGELOG.md` | 按语义化版本（无 `v` 前缀 `X.Y.Z`）记录历次正式发版说明，由 `scripts/release.py` 发版时自动维护 |
| `omp-extensions/` 与 `scripts/agy-scheduler-guard.py` | 调度者双工具硬守卫与秘书工具扩展：`agy-scheduler-guard.py` 挂载至 `~/.gemini/config/hooks.json`（仅对 `delivery-scheduler-*` 生效），拦截手改 `INDEX.md`、直改业务代码/解冲突、在 `.hwf/tmp` 或 `/tmp` 下建 worktree、裸发评论、裸等待、超 2500 字派活、终端弹框、写/通用子代理（放行只读 `research` 子代理）与静默躺平；`omp-extensions/pi-secretary-tools.mjs` 为 `pi` 飞书秘书提供受控原生工具调用；其余扩展兼容 `omp` 调度者 |
| `gitlab-inbox.config.json` / `jev-gates.json` / `proactive-rules.md` | 收件箱共用配置、精简 Jev 安全与初筛基线清单（仅保留免打扰过滤、主动初筛与密钥/远控/自动合 `main` 安全兜底，默认停止自动造规调阈值）、GitLab 主动接活规则 |
| `templates/project/` | `init-project.py` 写入目标业务仓库的配置与说明模板 |
| `tests/` | 全量单元测试与全历史 Bug 属性测试（`tests/property/`，CI 每次推送自动运行） |
| `evals/` | 32 条低维护离线可回放评测集（`evals/cases/*.jsonl` 与 `evals/baseline.json`），覆盖门禁反垃圾、评审结论防劫持、意图路由边界与验证沉淀解析，由 `scripts/eval-harness.py` 在 CI 与本地门禁自动防退化 |
| `benchmarks/` | 16 项全隔离可复现性能基准套件（`benchmarks/bench_suite.py` 与基线 `baseline.json`，含输出 SHA-256 摘要校验） |
| `verification/` | 36 条核心隐式不变量形式化验证套件与一键回归入口（`verification/run_all.py`，已接入 CI 硬门禁） |

**本机私有文件（不入库）**：`state/`（运行状态、滚动日志、项目验证基座 `verify-bases/`、自动演进覆盖 `jev-gates.override.json`、自动更新状态 `auto-update.json` 与部署历史 `deploy-history.jsonl`）、`roles.local.yaml`（本机角色覆盖）、`herdr/config.local.yaml`、`gitlab-inbox.local.json`（项目路径、白名单与本机 `auto_update` 通道覆盖）、`feishu-bridge.local.json`（飞书应用与用户映射）。

### 核心脚本速查（`scripts/`）

| 类别 | 主要脚本 |
| --- | --- |
| 公共底座（`hwf_core/`） | `hwf_core/io.py`、`hwf_core/proc.py`、`hwf_core/state_docs.py`、`hwf_core/html_page.py`、`hwf_core/cli.py`、`hwf_core/accounts.py`、`hwf_core/cdp.py`、`hwf_core/memory.py`、`hwf_core/version.py` |
| 调度与成员编排 | `herdr_runtime.py`、`start-scheduler.py`、`find-scheduler.py`、`name-tab.py`、`reset-session.py`、`role_config.py`、`member-start.py`、`member-wait.py`、`member-settle.py`、`member-release.py`、`discuss-peer.py`、`dev-review-loop.py`、`active_locks.py` |
| 常驻服务与智能体 | `gitlab-inbox.py`、`gitlab_projects.py`、`feishu-bridge.py`、`direct_agent.py`、`secretary.py`、`secretary_agent.py`、`task_intent.py`、`proactive.py`、`retrospect.py`、`repo_rule_audit.py`、`poll_backoff.py` |
| 门禁、自进化与收尾 | `task-record.py`、`verify_base.py`、`verify-bootstrap.py`、`repo-gate.py`、`verify-evolve.py`（含 `synthesize` 受控合成层）、`verify-sync.py`、`eval-harness.py`、`behavior-blind-eval.py`、`self-improve.py`、`semantic-lint.py`、`jev_client.py`、`jev_gates.py`、`wait-pipeline.py`、`wrapup.py`、`clean-tmp.py`、`stop-test-services.py`、`init-project.py`、`update-runtime.py`、`release.py` |
| 测试与证据上传 | `test-account.py`、`test-browser.py`、`test-electron.py`、`test-evidence.py`、`test-record.py`、`upload-media.py`、`upload-html.py`、`upload-snippet.py` |

## 常用能力一览

### 1. 飞书提需求与私聊秘书（可选）
- 私聊机器人或群里 `@机器人` 直接用大白话提需求、追问进度或转发指令（如「让 484 先停止测试」「画布同步那个先别测了」），不必记住固定前缀；群聊按话题隔离，私聊统一走秘书主窗口不乱开话题。
- 私聊秘书内置工具化智能 Agent（使用 `pi` 时通过受控原生工具扩展 `omp-extensions/pi-secretary-tools.mjs` + 单轮本地 Unix Socket 桥接直接调用白名单原子工具，其他 CLI 自动回退 JSON 文本循环；支持按需查单/总览、批量暂停/恢复巡检、彻底移出跟踪清单并联动 GitLab 收件箱退跟、定时静音至指定时间、转达/重开已关闭单/建单、共用长期记忆读写及**私聊直连本机 Agent**（含 `@discuss` 跨模型只读建议讨论工作流，关闭或超时回收主会话时自动级联清理临时对手窗格）自由组合；未接入记忆系统时自动返回未接入提示；已转发评论持久化去重并对异常/异源 `gitlab-inbox.json` 自动保护状态；瞬时失败自动重试并记录诊断日志，配固定预算滑动对话窗口防上下文膨胀），复用 `roles.yaml` / `roles.local.yaml` 的 `services.secretary`；默认免打扰（仅即时推送待办、风险、实质答复与整项交卷；暂停巡检不截断实时评论转发且父单发指令自动联动恢复子单；拆单无论同仓或跨仓均在父单统一汇总验收；已关闭单提供 24 小时高频重开缓冲与 14 天交付单低频兜底，重开立即恢复跟踪并推飞书重开提醒与原因摘要且巡检不再误报「已收尾」），白天（09:00–23:00）每半小时巡检一次、每 5 分钟快检调度者空转与异常中断（排除 `agy` 后台命令与等子单父单；停工先直接催调度者一次，催不动再告警）。
- 详细用法、接入步骤与排障见 [飞书接入与秘书指南](docs/feishu-setup.md)。

### 2. GitLab 主动接活（指派自动只读调度 + `proactive` 巡检）
- **指派给本人的正式新单自动只读分析（`gitlab-inbox.py`）**：任意非归档项目有新 issue 指派给白名单本人（含 `ignored_actors` 等自动化服务账号建的正式单，自动跳过 `备忘`、`子任务`、归属在途交付父单的关联单、显式声明了未关闭前置依赖的排队单及升级前遗留旧单），收件箱登记待命提醒后等待 `auto_analyze_assigned_delay_seconds`（默认 `180` 秒 = 3 分钟，可在 `~/.hwf/gitlab-inbox.local.json` 免重启热改，`0` 表示立即）；到期复核仍打开、仍指派给本人且无人/机器人处理时，自动以只读**对话模式**拉起完整调度者（单轮最多 2 单、失败最多重试 2 次防失控），分析结论经飞书秘书推送，改代码仍等 `/go`。前置依赖单关闭后自动唤醒下游待命单提醒开工。
- **兜底主动巡检（`proactive.py`）**：收件箱每 10 分钟扫描全部非归档项目，对未被收件箱接管的 `@` 提及/长时未处理 issue（自动忽略 `备忘` 轻单）以及本人/机器人触发或合并的 `main` / `release-*` 失败流水线，先经 Jev 初筛再由 `services.proactive` 研判；命中 `auto` 后自动按需克隆仓库、只读排查并写回中文评论，同时由收件箱自动纳入评论跟踪（改代码仍严格等 `/go`，直接回复即可无需 `@机器人`）。
- 报告与标注命令：`proactive.py report` / `mark` / `replay` / `tick`，详见 [GitLab 主动接活指南](docs/proactive.md)。

### 3. 周期维护体检与最小可行 RSI（每周二、周五 12:00）
- 由常驻收件箱自动触发（合盖休眠 72 小时内唤醒自动补跑，长停机按最大回看跨度覆盖并显式报告缺口），调用 `services.retrospect`（默认 `agy` + `gemini-4-neon-high`，`high`，支持 `fallbacks` 自动降级；连续失败满重试上限时强制发飞书告警）围绕 **5 项零人工打标副产品信号**（红绿留证闭环、演进门禁独立建功与热修逃逸、门禁耗时热点、同 SHA 抖动/环境故障、评审收敛与误伤摩擦）产出「松绑但不放纵」双向维护体检，同步评估**共用记忆库有效性**与**验证基座覆盖有效性**。明确停止自动造 Jev 规则/自动调阈值与 L3 自动改仓扩张，`verify-evolve.py synthesize` 仅按活跃/降级门禁实际覆盖做三分类并支持 `prune` 退场墓碑；`self-improve.py` 收敛为确定性低风险维护脚手架（`verify-gate` 与 `heal-memory`）。
- 完后推送飞书私聊（有在线 HTML 直链时仅发极简一句话结论 + 统计 + 链接，不在飞书刷长文），并生成本机浅色单文件交互报告 `~/.hwf/state/retrospect-latest.html`。
- **多人团队汇总模式（零配置全员上报 + 单机汇总发群 + 防脑裂换机）**：团队成员共用内网 `verify-bases.git` 时，只需在 1 台汇总机执行一次 `retrospect.py team-init --chat-id <飞书群ID>`（仅写入本机不入库的 `gitlab-inbox.local.json`，并向共享仓发布带唯一令牌与单调版本号的 `retrospect-digests/_team.json`）。其余成员零额外配置，每周二/周五 12:00 自动仅上传严格脱敏的统计摘要（剥离本机路径，零私聊与个人记忆正文）至 `verify-bases/retrospect-digests/<槽位>/<成员>.json`（不重复调模型、不刷私聊）；汇总机等待 15 分钟后拉齐全队摘要做一次团队复盘（自动提炼 ≥2 人复现的跨人共性痛点与 `team-up` 版本漂移、自动清理 60 天前历史摘要），生成团队报告并推送指定飞书群（故障告警仍发维护者私聊）。**更换汇总机或目标群**只需在新汇总机再跑一条 `team-init`（旧汇总机下个周期拉取 `_team.json` 后自动让权为普通上报成员，即使同账号换新电脑也不会双发）；**退出团队模式**执行 `retrospect.py team-off` 即可全员恢复单人私聊复盘（详见 [通用验证基座与远程护栏同步](docs/verification-base.md)）。
- **2026 演进三层边界与验收标尺（与 `agent-worker` 口径对齐）**：
  - **第一层｜继续自动做**：5 项零打标维护信号、脱敏原件索引与失败轨迹采样、`verify-evolve.py` 活跃门禁三分类与退场墓碑、确定性记忆锚点自愈（`heal-memory`）、有明确证据的记忆反例边界记录，以及人工确认后合入 `evals/cases/` 的离线回归用例。
  - **第二层｜达标再解锁（需先满足受信独立裁判前置）**：只有当**固定在受信基线提交（trusted commit）上的独立裁判**覆盖 `tests/` + `evals/` + `verification/`（防止候选补丁篡改裁判或删改期望），并备妥独立留出集与成对重放门禁后，才可解锁更深层的离线自动优化（如独立留出集驱动的提示词/协议精简对比、隔离沙箱临时工具探索、历史翻车案例回放盲审、带独立单测的 Draft MR 草稿补丁）。
  - **第三层｜永久红线（永不放给自动进化）**：严禁自动放宽验收对账/红绿留证/角色独立性/`repo-gate` 凭证/`semantic-lint` 安全底线，严禁自动合 `main`、自动关单、自动放开远程命令执行或自动新增灰度开关，严禁在无外部真实反馈下自我打分、自动改写 `PROTOCOL.md` / `jev-gates.json` 线上规则或自动合并 `team-up` 自身补丁。
  - **三项验收标尺**：任何进化的规则、脚本或模板变更必须同时过关——① **泛化**（在未见过的独立留出样本上稳定改善，非过拟合单次事故）；② **不退化**（既有 `role_config`、全量 `unittest`、`verification` 36 条不变量与 `evals` 离线基线零回退）；③ **净收益**（真实减少返工/漏检/耗时，扣除维护复杂度与误报摩擦后仍为正收益）。

| 复盘、评测与维护常用命令 | 说明 |
| --- | --- |
| `open ~/.hwf/state/retrospect-latest.html` | 打开最近一期交互式维护体检报告 |
| `python3 ~/.hwf/scripts/jev_gates.py stats --days 3.5` | 查看精简 Jev 关卡近期命中统计 |
| `python3 ~/.hwf/scripts/retrospect.py run --days 3.5 --no-notify --open` | 手动跑一次并打开本地报告（不发通知） |
| `python3 ~/.hwf/scripts/retrospect.py team-init --chat-id <飞书群ID>` | 将本机设为团队复盘汇总机并配置飞书群推送（重跑即可一键更换汇总机或目标群，旧汇总机自动让权防双发） |
| `python3 ~/.hwf/scripts/retrospect.py team-off [--local-only]` | 关闭团队复盘汇总使全员恢复单人私聊复盘（加 `--local-only` 仅清理本机汇总角色配置） |
| `python3 ~/.hwf/scripts/retrospect.py publish` / `run --team` | 手动上传本机脱敏摘要至 `verify-bases.git` / 手动执行一次团队汇总复盘 |
| `python3 ~/.hwf/scripts/verify-evolve.py synthesize --repo ~/code/<仓库> --dry-run` | 预览/消化验证沉淀：按活跃/降级门禁实际覆盖三分类（已覆盖归档 / 补挂窄路径单测 / 真缺口打包） |
| `python3 ~/.hwf/scripts/verify-evolve.py prune --repo <仓库或slug> [--retire-gate <id>] [--retire-domain <glob>] [--retire-rule <rule_id>] [--narrow-gate <id>=<globs>] [--set-timeout <id>=<sec>] --reason "..."` | 退场冗余测试/脏高危域/演进规则并持久化路径收窄与超时覆盖（`gate_overrides`，防 `--force` 刷新与跨机同步覆盖、可回滚） |
| `python3 ~/.hwf/scripts/verify-evolve.py resolve --repo <仓库或slug> --all-gaps --decision promoted_to_repo_test` | 业务仓 Agent 核实或补齐缺失单测后一键归档销账（可回滚、自动同步共享仓） |
| `python3 ~/.hwf/scripts/eval-harness.py run --compare ~/.hwf/evals/baseline.json` | 运行 32 条离线评测集并拦截任何分类得分回退 |
| `python3 ~/.hwf/scripts/self-improve.py heal-memory [--apply]` | 确定性追踪并修复共用记忆库中因文件重命名导致的失效代码锚点 |
| `python3 ~/.hwf/scripts/self-improve.py verify-gate --repo ~/code/team-up` | 一键运行开发仓全套本地硬裁判（配置/单测/形式化/离线评测） |

### 4. 通用验证护栏与远程共享仓（本机自动建，远程同步可选）
- **零配置自动护栏**：任意业务仓库首次跑 `init-project.py --apply` 或交付门禁 `repo-gate.py` 时，`verify-bootstrap.py` 会自动扫描语言、CI、构建/lint/测试与 Monorepo 子包，在基线分支实跑定标，生成确定性验证基座并存放在 `~/.hwf/state/verify-bases/`（零污染业务仓）；老仓历史旧债套单向棘轮冻结只拦新增，后续评审打回、真机漏网与热修教训经四道沙盒校验自动沉淀为新规则。
- **搭建远程共享仓（多机/团队共享护栏）**：在内网私有 GitLab 建一个空白仓库（如与 `team-up` 同组的 `verify-bases.git`，**严禁建在 GitHub**，`verify-sync.py` 域名与远端名双重硬拦截），执行一次绑定即可全自动双向语义合并同步（零冲突，本机路径与 GitHub/本地项目自动过滤不上传）；同群组命名时其他机器跑 `install.sh` 还会自动探测接入：
  ```sh
  python3 ~/.hwf/scripts/verify-sync.py init git@<gitlab-host>:<group>/verify-bases.git
  python3 ~/.hwf/scripts/verify-sync.py status
  ```
- 完整搭建步骤、四道沙盒原理与迁移/回滚命令见 [通用验证基座与远程护栏同步](docs/verification-base.md)。

### 5. 接入共用记忆系统（团队项目层自动同步 + 个人层可选）
- **双层物理隔离**：
  - **团队项目层（`~/.agents/team-memory/<项目>/`，支持 `AGENTS_TEAM_MEMORY_ROOT`）**：仅存放各业务仓库的项目避坑与架构决策，由 `scripts/team_memory_sync.py` 通过内网 GitLab 私有共享仓自动双向同步（同组 `team-memory.git` 在 `install.sh` 时自动探测接入，`gitlab-inbox.py` 每 5 分钟后台拉推；内置三方语义合并与 `MEMORY.md` 索引重建，多人并发新增 0 冲突，严禁同步 `_global/` 与 GitHub）；
  - **个人层（`~/.agents/memory/_global/`，支持 `AGENTS_MEMORY_ROOT`）**：存放个人画像、本机习惯与非共享个人项目，完全留在本机或个人私有仓，不混给团队。
- **与 `team-up` 无缝联动**：
  - 调度者、交付子代理与后台服务启动时自动注入 `AGENTS_MEMORY_QUIET=1`；启动调度者、飞书秘书查写记忆与周期复盘前按冷却自动快拉最新团队项目记忆，未安装个人记忆钩子的同事也会在调度者启动时直接拿到本项目 `MEMORY.md` 索引；
  - 飞书秘书支持在聊天中直接查/读/写/删记忆（项目记忆自动路由至团队仓并立即推送、`_global/` 仅写个人仓，支持 3 分钟撤回自动回滚）；
  - 周二/周五周期复盘自动联合体检团队项目层与个人层的结构、失效代码锚点、体积膨胀、整理间隔与任务引用率；
  - 业务仓重构改名后，运行 `python3 ~/.hwf/scripts/self-improve.py heal-memory --apply` 确定性修复双层失效代码锚点。
- **常用同步命令**：`python3 ~/.hwf/scripts/team_memory_sync.py status` / `pull` / `push -m "说明"` / `init git@<gitlab-host>:<group>/team-memory.git`。完整搭建与个人记忆框架挂接步骤见 [共用记忆系统接入指南](docs/memory-setup.md)。

## Herdr Desktop 日常管理速查

| 要做的事 | 命令 |
| --- | --- |
| 打开 Herdr Desktop 界面 | `open -a Herdr` |
| 查看全部运行中的调度者与子代理 | `hc ls` |
| 查看桌面端 Space / Tab 布局 | `herdr-app ls` |
| 查看某个终端详情 / 最近输出 | `hc get <name\|id>` / `hc read --lines 80 <name\|id>` |
| 查看全部角色当前生效模型与来源 | `python3 ~/.hwf/scripts/role_config.py show` |
| 校验角色配置与同步状态 | `python3 ~/.hwf/scripts/role_config.py check` |
| 查看线上运行版本、更新通道与最新正式 tag | `python3 ~/.hwf/scripts/update-runtime.py --status` |
| 按当前通道立即更新至最新已过 CI 版本（默认正式 tag） | `python3 ~/.hwf/scripts/update-runtime.py` |
| 线上异常一键回滚至上一版本（或指定 tag） | `python3 ~/.hwf/scripts/update-runtime.py --rollback` / `--ref 2.1.0` |

> **使用提醒**：
> 1. 关闭 `Herdr.app` 窗口后 `herdr-core` 后台 daemon 继续保活所有终端与常驻脚本；重开应用即可恢复。
> 2. 首次打开 `Herdr.app` 若录屏/截图提示缺权限，在「系统设置 → 隐私与安全性 → 屏幕录制」勾选 `Herdr.app`。
> 3. 电脑重启后，打开 `Herdr.app` 并在常驻标签页重跑 `gitlab-inbox.py` 与 `feishu-bridge.py` 即可恢复监听。

## 开发、验证与发布更新

开发仓与线上运行目录隔离：日常修改一律在独立开发仓（如 `~/code/team-up`）完成，**不要直接在 `~/.hwf` 编辑受追踪文件**（`install.sh` 会自动安装只读 `pre-commit` 钩子防误提交）。

1. 按 `AGENTS.md`「本仓维护与发布」与「规则维护方式」在开发仓修改对应条款或脚本，不追加事故流水账，同步核对 `README.md` 与 `docs/`。
2. 调整本机个人模型/工具直接改不入库的 `~/.hwf/roles.local.yaml`（免重启热生效）；调整团队默认才在开发仓改 `roles.yaml` 并跑 `python3 scripts/role_config.py sync` 将 `herdr/config.yaml` 一同提交。
3. 在开发仓提交前跑通校验与测试（按需补跑性能基准与形式化不变量回归）：
   ```sh
   cd ~/code/team-up
   python3 scripts/role_config.py check
   python3 -m unittest discover -s tests -p "test_*.py"
   python3 verification/run_all.py
   python3 scripts/eval-harness.py run --compare evals/baseline.json
   # 可选：全隔离性能基准对比（不触碰 ~/.hwf/state）
   python3 benchmarks/bench_suite.py --mode quick --compare benchmarks/baseline.json
   ```
4. **日常提交（不触发全员更新）**：推送 `origin` 与 `github` 的 `main` 分支并核对 GitLab CI 绿灯。全员 `~/.hwf` 默认只追踪正式发版 `tag`（每 15 分钟自动检查，且在当前版本领先最新 tag 时防自动降级，自检失败自动秒回滚并拉黑坏 SHA）；维护者或想先行自测的机器可在不入库的 `~/.hwf/gitlab-inbox.local.json` 里显式配置：
   ```json
   {
     "auto_update": {
       "channel": "main"
     }
   }
   ```
   如需完全改为纯手动升级可设 `"enabled": false`；如需关闭自动升级后的飞书简报可设 `"notify_feishu": false`。
5. **正式打 tag 发版（同步推给全员）**：确认 `main` 改动稳定后，在独立开发仓使用 `scripts/release.py` 一键发版（自动跑全套本地校验、更新并提交 `CHANGELOG.md`、推双远端 `main`、等 GitLab CI 绿灯、在 GitLab 创建 annotated tag + Release，并同步推送单 tag 与 Release 至 GitHub）：
   ```sh
   cd ~/code/team-up
   python3 scripts/release.py status
   python3 scripts/release.py notes 2.1.0 --output /tmp/release-2.1.0.md
   # 润色 /tmp/release-2.1.0.md 后先 dry-run 检查，再正式发布：
   python3 scripts/release.py publish 2.1.0 --notes-file /tmp/release-2.1.0.md --dry-run
   python3 scripts/release.py publish 2.1.0 --notes-file /tmp/release-2.1.0.md
   ```
   发版后全员常驻 `gitlab-inbox.py` 会在 15 分钟内自动将 `~/.hwf` 升级到新 tag 并向飞书私聊发送一条简短升级提醒（含版本号与更新要点；飞书发送 `/help` 也可随时查看当前运行版本号）。如需立刻手动更新、切指定版本或回滚：
   ```sh
   python3 ~/.hwf/scripts/update-runtime.py
   # 如需切到指定发布 tag、临时切 main 或上线后秒回滚：
   python3 ~/.hwf/scripts/update-runtime.py --ref 2.1.0
   python3 ~/.hwf/scripts/update-runtime.py --channel main
   python3 ~/.hwf/scripts/update-runtime.py --rollback
   ```

更新期间脚本会自动写入 `~/.hwf/state/updating.lock` 暂停热重载、按需重跑 `install.sh` 刷新软链接/Hooks 并完成上线自检；删锁后常驻 `gitlab-inbox.py` 与 `feishu-bridge.py` 经独立子进程校验语法、模块导入与核心入口后一次性整包热重载（校验未通过则跳过本轮保留当前进程；改本机 JSON 配置仍需在原标签页 `Ctrl+C` 重启）。协议更新后收件箱也会自动提醒在途调度者查阅差异。

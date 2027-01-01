# 更新日志

本文档按版本记录 `team-up` 的正式发版说明（采用无 `v` 前缀语义化版本号 `X.Y.Z`）。全员 `~/.hwf` 默认追踪已通过 GitLab CI 的最新正式 tag。

## [2.1.10] - 2027-01-01

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像并创建双端 Release）
- 比较范围：2.1.9（810b6f961168）-> 2.1.10（覆盖 35965df34836 及本版更新日志）
- 适用端与环境：本机 Herdr Desktop / `herdr-core (hc)` 调度底座、`@discuss` 直连讨论预设、临时对手编排脚本（`discuss-peer.py`）与 `advisory-discussion` 技能手册

### 新增
- 建议/方案讨论工作流取消固定两轮剧本，改为按收敛信号与信息增量动态推进并支持默认 5 轮可配置：在 `roles.yaml` 与 `scripts/role_config.py` 新增 `max_rounds` 合法性校验（须为 `>= 1` 的整数）与统一热解析 `resolve_discuss_max_rounds()`（默认 `5`，按 `--max-rounds` 命令行覆写 > `roles.local.yaml` 中 `direct_agents.discuss` / `team.discuss` > `roles.yaml` > 默认 `5` 生效，换工具覆盖不丢失默认值）；`scripts/direct_agent.py` 在拉起 `@discuss` 直连会话时自动将 `prompt_prefix` 中的 `{max_rounds}` 渲染为当前生效上限；`scripts/discuss-peer.py` 的 `start`/`ask` 新增 `--max-rounds` 选项，`start`/`ask`/`collect`/`list` 持久化并输出 `round`、`max_rounds` 与 `checkpoint_reached` 阶段汇报信号（触及上限时提示先清窗格并向用户汇报阶段性共识与剩余分歧，不锁死用户拍板后继续深挖）；同步升级 `skills/advisory-discussion/SKILL.md`（保留第 1 轮折中盲审，第 2 轮起以结论收敛、产品/成本/偏好取舍或最近一轮无新证据增量作为即刻收口条件，并顺手修正文档中无效的 `list --mine` 参数），补齐 `tests/test_role_config.py`、`tests/test_discuss_peer.py`、`tests/test_direct_agent.py` 回归单测，并同步更新 `README.md`、`docs/team-mode.md` 与 `docs/feishu-setup.md`（35965df）。

### 验证与注意事项
- 验证：发布前由 `scripts/release.py` 自动跑通全套本地 4 项硬裁判（`role_config.py check`、全量 1,346 项单元测试与属性测试、`verification/run_all.py` 36/36 不变量、`eval-harness.py` 32/32 基线比对）及目标提交 GitLab CI 绿灯。
- 发布前置条件 / 风险：无数据迁移或破坏性配置变更（`max_rounds` 默认 5 轮，如需自定义可在 `~/.hwf/roles.local.yaml` 的 `direct_agents.discuss.max_rounds` 热配置，或在单次讨论传 `--max-rounds`）；全员 `~/.hwf` 默认追踪已通过 CI 的最新正式 tag，发布后 15 分钟内自动升级并推送飞书简报，如遇异常可执行 `python3 ~/.hwf/scripts/update-runtime.py --rollback` 一键回滚。

## [2.1.9] - 2027-01-01

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像并创建双端 Release）
- 比较范围：2.1.8（f6f117cd1458）-> 2.1.9（覆盖 0d99b4c44bbc、71cb8c8cb153 及本版更新日志）
- 适用端与环境：本机 Herdr Desktop / `herdr-core (hc)` 调度底座、GitLab 收件箱（`gitlab-inbox.py`）、飞书桥与私聊秘书（`secretary.py`、`secretary_agent.py`）、周期复盘（`retrospect.py`）与长期记忆同步底座

### 新增
- 支持团队项目记忆多人自动同步并与个人层物理隔离：新增 `scripts/team_memory_sync.py`，参照 `verify-sync` 架构自动绑定同组内网共享仓 `team-memory.git` 至 `~/.agents/team-memory/`，仅同步项目层记忆（`<项目>/MEMORY.md` 与 `<项目>/*.md`），通过 `.gitignore` 与代码白名单双重硬拦截 `_global/` 与 GitHub 远端（公开 GitHub 克隆 `team-up` 时静默跳过）；内置基于共同祖先的三方确定性语义合并引擎，多人同时往同一项目新增记忆时自动重建合并 `MEMORY.md` 索引实现 0 冲突且不复活远端已删条目，同一条目并发改写优先走 `git merge-file` 自动行级合并、极少数同行冲突保留远端并落合规 `--conflict-*.md` 副本避免卡死同步；全链路接入 `install.sh` 自动探测初始化、`gitlab-inbox.py` 每 5 分钟后台拉推、`hwf_core/memory.py` 与飞书秘书双层路由读写（内建静态体检与 3 分钟撤回回滚）、`start-scheduler.py` 启动前冷却快拉且对未装个人记忆钩子的环境自动附带本项目 `MEMORY.md` 索引、`omp`/`agy` 调度者守卫放行 `~/.agents/team-memory/`，以及 `retrospect.py` 与 `self-improve.py heal-memory` 双层联合体检与锚点自愈；补齐 `tests/test_team_memory_sync.py` 及双层/守卫回归单测，并同步更新 `PROTOCOL.md`、`README.md`、`docs/memory-setup.md`、`docs/feishu-setup.md`（71cb8c8）。

### 修复
- 周期复盘输出全面显式标注 `team-up` 品牌前缀：`scripts/retrospect.py` 将周期复盘分析提示词、单人/团队飞书卡片标题（`**team-up 周期复盘**` / `**team-up 团队周期复盘**`）、失败告警消息、交互式 HTML 报告标题及「复制待办指令给 Agent」输出头部统一显式标注 `team-up`，避免在多机器人共用飞书群或跨任务会话中与其他体系复盘混淆，并同步更新 `tests/test_retrospect.py` 断言（0d99b4c）。

### 验证与注意事项
- 验证：发布前由 `scripts/release.py` 自动跑通全套本地 4 项硬裁判（`role_config.py check`、全量 1,333 项单元测试与属性测试、`verification/run_all.py` 36/36 不变量、`eval-harness.py` 32/32 基线比对）及目标提交 GitLab CI 绿灯。
- 发布前置条件 / 风险：无破坏性配置或数据迁移前置条件；团队若已在内网 GitLab 同组创建 `team-memory` 仓，成员自动升级运行 `install.sh` 后即自动接入 `~/.agents/team-memory/` 并开启后台同步（未建仓环境静默跳过，个人 `_global/` 不受影响）；全员 `~/.hwf` 默认追踪已通过 CI 的最新正式 tag，发布后 15 分钟内自动升级并推送飞书简报，如遇异常可执行 `python3 ~/.hwf/scripts/update-runtime.py --rollback` 一键回滚。

## [2.1.8] - 2026-12-31

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像并创建双端 Release）
- 比较范围：2.1.7（bfaa0110cd7f）-> 2.1.8（覆盖 fbda55fda295、2019562af5fc 及本版更新日志）
- 适用端与环境：本机 Herdr Desktop / `herdr-core (hc)` 调度底座、GitLab 收件箱（`gitlab-inbox.py`）、飞书桥与私聊秘书（`secretary.py`、`secretary_agent.py`）

### 新增
- 指派给本人的正式新单满可配置延迟后自动拉起只读调度者分析：在 `gitlab-inbox.config.json` 新增 `auto_analyze_assigned_delay_seconds`（默认 `180` 秒 = 3 分钟，支持在 `~/.hwf/gitlab-inbox.local.json` 免重启热生效，`0` 表示立即）；`scripts/gitlab-inbox.py` 新增 `auto_analyze_standby()`，对任意非归档项目指派给白名单本人的正式新单（含 `ignored_actors` 自动化服务账号创建的登记单）在满延迟后先回查 GitLab 实时状态与最新评论，确认仍打开、仍指派给本人且无人/机器人处理时，直接以只读对话模式拉起完整调度者（支持查看附件/录屏、调用 MCP 与按需升级 `arch`，后续 `/go` 无缝接续），同时跳过 `备忘`、`子任务`、归属在途交付父单的关联单、声明了未关闭前置依赖的排队单及升级前遗留旧 `standby` 单，单轮限流最多拉起 2 单、失败最多重试 2 次防失控；`scripts/secretary.py` 同步优化飞书待命与零延迟已接手提醒文案，补齐回归单测并更新 `README.md`、`docs/team-mode.md`、`docs/feishu-setup.md`、`docs/proactive.md`（fbda55f）。

### 修复
- 前置依赖未完成或纯对话只读单免报退出与空转警告，并修补工具桥 403 断管：在 `scripts/gitlab_projects.py` 新增共享的 `extract_prerequisite_urls()`（识别正文显式声明的「前置依赖 / 前置单 / 上游依赖 / 关联父单 / 阻塞于」完整链接、跨仓 `group/proj#N` 与同仓 `#N`，排除「并列关系」等非前置描述）与 `is_chat_waiting_state()`；`scripts/secretary.py` 的半小时巡检与 5 分钟空转快检对尚未进入交付且存在未关闭前置单的任务直接显示「等待前置 `#N` 完成（暂未开工）」并免报退出/空转/超 3 小时警告，对纯只读对话模式待 `/go` 的任务在调度者退出或空闲时不再误报「调度者已退出，任务还没做完」或空转（进入交付期后照常保留全部告警）；`scripts/gitlab-inbox.py` 的自动分析跳过未关闭前置单并在前置单交付关闭后通过 `_notify_linked_standby_on_parent_close()` 唤醒下游单；`scripts/secretary_agent.py` 的 `_SecretaryToolBridgeServer.do_POST()` 返回 403/404 前先排空请求体，消除 Linux CI 下 Unix Socket 客户端偶发 `BrokenPipeError`（2019562）。

### 验证与注意事项
- 验证：发布前由 `scripts/release.py` 自动跑通全套本地 4 项硬裁判（`role_config.py check`、全量 1,325 项单元测试与属性测试、`verification/run_all.py` 36/36 不变量、`eval-harness.py` 32/32 基线比对）及目标提交 GitLab CI 绿灯。
- 发布前置条件 / 风险：无数据迁移或破坏性配置变更（`auto_analyze_assigned_delay_seconds` 默认 180 秒，老 `standby` 遗留单不会被追溯自动拉起）；全员 `~/.hwf` 默认追踪已通过 CI 的最新正式 tag，发布后 15 分钟内自动升级并推送飞书简报，如遇异常可执行 `python3 ~/.hwf/scripts/update-runtime.py --rollback` 一键回滚。

## [2.1.7] - 2026-12-31

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像并创建双端 Release）
- 比较范围：2.1.6（ae980e4230dd）-> 2.1.7（覆盖 8bbb2304d514 及本版更新日志）
- 适用端与环境：本机 Herdr Desktop / `herdr-core (hc)` 调度底座、飞书桥直连 Agent（`direct_agent.py`）、GitLab 收件箱与成员等待/收取脚本

### 修复
- 识别 `agy` 产物落盘引发的假 `Approve plan` 阻塞并修复飞书直连 `blocked` 续聊死锁：在 `scripts/herdr_runtime.py` 新增 `is_agy_approve_plan_status`、`is_agy_artifact_review_idle` 与 `resolve_effective_status`，当 `agy` 因产物落盘上报 `blocked (Approve plan)` 但屏幕已回到主输入提示符（`? for shortcuts` + `>` 提示符）且仅显示独立 `N artifact(s) · /artifact to review` 状态行时统一归并为 `idle`（真实权限确认弹窗仍严格保留 `blocked` 不误放行），并在 `send_text` 预检与 `hc send` exit 9 竞态兜底中自动补 `--force` 并继续校验启动；在 `scripts/direct_agent.py` 中，将 `poll()`、`inspect_session()`、`clear_session()` 与空闲复用统一接入有效状态判定，遇到此类假阻塞时按正常飞书 Markdown 格式提取并回传回复而非截断裸屏告警，同时用户明确回复处于 `blocked` 的直连会话时自动带 `--force` 发送（假阻塞仍校验启动），彻底解除回复 `blocked` 会话必报 exit 9 的死锁；同步覆盖 `scripts/member-wait.py`、`scripts/member-settle.py`、`scripts/gitlab-inbox.py` 与 `scripts/secretary.py`，补齐回归单测并更新 `docs/team-mode.md`、`docs/feishu-setup.md`（8bbb230）。

### 验证与注意事项
- 验证：发布前由 `scripts/release.py` 自动跑通全套本地 4 项硬裁判（`role_config.py check`、全量 1,318 项单元测试与属性测试、`verification/run_all.py` 36/36 不变量、`eval-harness.py` 32/32 基线比对）及目标提交 GitLab CI 绿灯。
- 发布前置条件 / 风险：无数据迁移或配置变更前置条件；全员 `~/.hwf` 默认追踪已通过 CI 的最新正式 tag，发布后 15 分钟内自动升级并推送飞书简报，如遇异常可执行 `python3 ~/.hwf/scripts/update-runtime.py --rollback` 一键回滚。

## [2.1.6] - 2026-12-31

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像并创建双端 Release）
- 比较范围：2.1.5（16909d6875d1）-> 2.1.6（覆盖 e34129861f5e 及本版更新日志）
- 适用端与环境：本机 Herdr Desktop / `herdr-core (hc)` 调度底座、`@discuss` 直连讨论预设与 `advisory-discussion` 技能手册

### 新增
- 升级 `@discuss` 建议讨论工作流为「异步拉对手 + 主控并行开源与一手规范调研」：在 `skills/advisory-discussion/SKILL.md` 新增「主控与对手双向取证」铁律，覆盖架构设计、插件/扩展机制、协议与工作流改造、技术选型及开源参考等场景；默认改为异步启动临时对手（不加 `--wait`），主控利用等待窗口并行通过 `deepwiki`、`context7`、`exa`、`research` 或联网检索调研 2–4 个同类成熟开源项目与最新官方规范，形成带一手来源的独立草稿后再调用 `discuss-peer.py collect --all-mine --json` 统一收稿做双向纠偏，并在架构/机制/选型类结论中强制输出「同类开源参考与一手来源清单」；同步强化 `roles.yaml` 的 `direct_agents.discuss` 描述与 `prompt_prefix`，更新 `docs/feishu-setup.md`、`docs/team-mode.md` 说明并在 `tests/test_role_config.py` 补齐契约断言（e341298）。

### 验证与注意事项
- 验证：发布前由 `scripts/release.py` 自动跑通全套本地 4 项硬裁判（`role_config.py check`、全量 1,314 项单元测试与属性测试、`verification/run_all.py` 36/36 不变量、`eval-harness.py` 32/32 基线比对）及目标提交 GitLab CI 绿灯。
- 发布前置条件 / 风险：无数据迁移或配置变更前置条件；全员 `~/.hwf` 默认追踪已通过 CI 的最新正式 tag，发布后 15 分钟内自动升级并推送飞书简报，如遇异常可执行 `python3 ~/.hwf/scripts/update-runtime.py --rollback` 一键回滚。

## [2.1.5] - 2026-12-31

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像并创建双端 Release）
- 比较范围：2.1.4（d701b89f4d57）-> 2.1.5（覆盖 fb8e975、6eb8548、745585e 及本版更新日志）
- 适用端与环境：本机 Herdr Desktop / `herdr-core (hc)` 调度底座、飞书桥/私聊秘书、内网验证基座同步（`verify-sync`）与周期复盘服务（`retrospect`）

### 新增
- 多人周期复盘汇总机防脑裂自动让权与 `team-off` 退场命令：在 `scripts/retrospect.py` 与 `scripts/verify-sync.py` 中为 `team-init` 引入随机 `aggregator_id` 令牌与单调递增 `revision` 版本号并写入共享仓 `retrospect-digests/_team.json`（同步合并优先按 `(revision, updated_at)` 判定，防止同秒或时钟偏差下旧机反盖新机）；汇总机跨周期触发前先拉取最新 `_team.json`，检测到汇总人或 `aggregator_id` 已变更时自动让权退化为普通上报成员（跨人换机或同一账号换新电脑均只需在新机运行一条 `team-init`，不重跑汇总、不双发大群）；新增 `retrospect.py team-off [--local-only]` 一键关闭团队汇总使全员恢复单人私聊（加 `--local-only` 仅清本机配置）；补充回归单测并在 `README.md`、`docs/team-mode.md`、`docs/verification-base.md` 补齐启用、换汇总机、换推送群与退出团队模式的完整运维文档（fb8e975）。

### 修复
- 无在跑需求时常规半小时巡检保持静默：修复 `scripts/secretary.py` 的 `patrol()` 原逻辑仅在存在已暂停任务时才静默空巡检的问题，改为常规半小时巡检（`force=False`）只要无在跑任务（`not dg`）即一律静默清空 `last_digest` 与 `patrol_lines` 并跳过发送，不再推送「半小时巡检 · 现在没有在跑的需求。」打扰用户；主动查询（`force=True` 或发「进度」「总览」）仍正常回复空态，新任务进入后自动恢复汇报；更新并补充 `tests/test_secretary.py` 回归单测与 `docs/feishu-setup.md` 说明（745585e）。

### 工程与文档
- 同步合入 `LICENSE` 文本微调（6eb8548）。

### 验证与注意事项
- 验证：发布前由 `scripts/release.py` 自动跑通全套本地 4 项硬裁判（`role_config.py check`、全量 1,314 项单元测试与属性测试、`verification/run_all.py` 36/36 不变量、`eval-harness.py` 32/32 基线比对）及目标提交 GitLab CI 绿灯。
- 发布前置条件 / 风险：无数据迁移或配置变更前置条件；全员 `~/.hwf` 默认追踪已通过 CI 的最新正式 tag，发布后 15 分钟内自动升级并推送飞书简报，如遇异常可执行 `python3 ~/.hwf/scripts/update-runtime.py --rollback` 一键回滚。

## [2.1.4] - 2026-12-31

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像并创建双端 Release）
- 比较范围：2.1.3（ae957c96a133）-> 2.1.4（覆盖 73516f3f9385、156e65032b1b 及本版更新日志）
- 适用端与环境：本机 Herdr Desktop / `herdr-core (hc)` 调度底座、GitLab 收件箱与项目接入脚本（`init-project.py`）

### 新增
- 免脏仓轻量初始化与跨仓拆单自动接入：在 `scripts/init-project.py` 新增 `--no-repo-files` 参数并抽离公共函数 `ensure_gitlab_labels_and_board`、`ensure_local_exclude`，仅补齐 GitLab 10 个标准标签、6 列需求看板、本机收件箱登记、`.git/info/exclude` 本地排除 `.hwf/tmp/` 与项目验证基座并输出实测远端默认/测试分支，零修改业务仓受追踪文件；在 `scripts/gitlab-inbox.py` 跨仓拆单首次触达未初始化目标项目时自动复用上述逻辑补齐 GitLab 标签/看板与本地排除规则（同项目会话内缓存，遇 403 等权限异常仅记日志不阻断建单），并将 `init-project.py` 纳入热重载监听；同步更新 `PROTOCOL.md`、`README.md` 与 `docs/team-mode.md`，取消调度者遇到未初始化仓库时停下要求用户手工执行初始化的旧约束，改为由调度者直接调用 `--no-repo-files` 自动完成并继续推进（仅前端真机冒烟缺少冒烟网址时再问用户），补充回归单测（73516f3）。

### 工程与文档
- 同步合入 GitHub 端新增并完善的许可证文件 `LICENSE`（127f00f、156e650），保持 `origin/main` 与 `github/main` 历史一致。

### 验证与注意事项
- 验证：发布前已跑通全套本地 4 项硬裁判（`role_config.py check`、全量 1,312 项单元测试与属性测试、`verification/run_all.py` 36/36 不变量、`eval-harness.py` 32/32 基线比对）及目标提交 GitLab CI 绿灯。
- 发布前置条件 / 风险：无数据迁移或配置变更前置条件；全员 `~/.hwf` 默认追踪已通过 CI 的最新正式 tag，发布后 15 分钟内自动升级并推送飞书简报，如遇异常可执行 `python3 ~/.hwf/scripts/update-runtime.py --rollback` 一键回滚。

## [2.1.3] - 2026-12-31

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像并创建双端 Release）
- 比较范围：2.1.2（d32159da9889）-> 2.1.3（覆盖 e1bbceabfea3、9a8196e26e73 及本版更新日志）
- 适用端与环境：本机 Herdr Desktop / `herdr-core (hc)` 调度底座、GitLab 收件箱、飞书桥/私聊秘书、内网验证基座同步（`verify-sync`）与周期复盘服务（`retrospect`）

### 新增
- 已关闭 GitLab issue 24 小时高频重开缓冲与即时飞书提醒：在 `scripts/gitlab-inbox.py`、`scripts/secretary.py` 与 `scripts/secretary_agent.py` 中，为已关闭的交付单（`origins`）、对话单（`followed`）与待处理单（`watched_issues`）建立 24 小时高频重开缓冲期（每轮 60 秒批量检查，交付单超 24 小时后继续保留 14 天 / 5 分钟低频兜底，查询异常不误推水位）；检测到他人打回或无新指令重开时立即恢复跟踪，并由飞书秘书推送重开提醒（附操作人与最新非系统评论摘要）等待确认再派工，本人重开并同步评论或经飞书自助重开且无外部新评论时不重复提醒，已 `/取消跟踪` 单绝不复活；恢复交付单记录 `reopened_at`，在调度者重新接手前巡检归入「等你处理」并显示重开状态，不再误报旧的「已收尾」；补充回归单测并同步更新 `README.md`、`docs/team-mode.md`、`docs/feishu-setup.md`（e1bbcea）。
- 基于 `verify-bases.git` 的多人周期复盘脱敏上报与群聊汇总：在 `scripts/verify-sync.py` 白名单中放行 `retrospect-digests/_team.json` 与 `retrospect-digests/<YYYY-MM-DD-HHMM>/<成员>.json`，支持多机并发上传零冲突语义合并及过期槽位删除同步而不复活；在 `scripts/retrospect.py` 新增 `team-init`、`publish` 与 `run --team` 子命令，成员机零配置自动拉取 `_team.json` 后于周二/周五 12:00 仅上传严格脱敏统计摘要（剥离 `/Users/...` 与 `/home/...` 本机路径，不含飞书私聊内容与个人记忆正文），汇总机等待 15 分钟后拉齐全队摘要执行一次团队复盘，自动提炼跨人共性痛点与 `team-up` 版本漂移、清理 60 天前旧摘要，将团队报告推送至本机 `gitlab-inbox.local.json` 配置的飞书群聊（运维故障告警仍发汇总机私聊）；同步修复 `scripts/gitlab-inbox.py` 与 `scripts/retrospect.py` 对共有/私有 `retrospect` 配置的合并与免重启热读，补充单元与双机端到端回归测试并更新 `README.md`、`docs/team-mode.md`、`docs/verification-base.md`（9a8196e）。

### 验证与注意事项
- 验证：发布前由 `scripts/release.py` 自动跑通全套本地 4 项硬裁判（`role_config.py check`、全量 1,310 项单元测试与属性测试、`verification/run_all.py` 36/36 不变量、`eval-harness.py` 32/32 基线比对）及目标提交 GitLab CI 绿灯。
- 发布前置条件 / 启用提示：无数据迁移前置条件；全员 `~/.hwf` 默认追踪已通过 CI 的最新正式 tag，发布后 15 分钟内自动升级并推送飞书简报（异常可执行 `python3 ~/.hwf/scripts/update-runtime.py --rollback` 一键回滚）。如需启用多人周期复盘汇总，请待团队成员升级至 `2.1.3`（或更新版本）后，再在 1 台汇总机执行 `python3 ~/.hwf/scripts/retrospect.py team-init --chat-id <飞书群ID>`，避免旧版 `verify-sync.py` 白名单移出 `retrospect-digests/` 目录。

## [2.1.2] - 2026-12-31

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像并创建双端 Release）
- 比较范围：2.1.1（c77f4d25c510）-> 2.1.2（覆盖 8a70c0521c31 及本版更新日志）
- 适用端与环境：本机 Herdr Desktop / `herdr-core (hc)` 调度底座、业务仓确定性验证基座（`repo-gate` / `verify-evolve`）、语义预检（`semantic-lint`）、共用记忆与线上更新服务

### 修复
- 统一相对路径规范化，修复隐藏目录前导点被误剥离导致的交卷门禁拦截与越界检查缺口：业务仓改动 `.ai/`、`.github/` 等点开头隐藏目录文件时，原 `scripts/verify_base.py` 等 7 个脚本中共 14 处 `lstrip("./")` 会将路径前导 `.` 一并剥离（如 `.ai/project-rules.md` 变成 `ai/project-rules.md`），导致 `repo-gate.py` 凭证中的 `changed_files` 与 `task-record.py` 的 `release-check` / `delivery-done`（读取 `git diff --name-only` 原始路径）比对失败而误拦正式交卷，同时也会误判 `{changed_files}` 文件存在性并使 `../` 越界前缀被静默剥离。现已在 `scripts/hwf_core/io.py` 抽取公共函数 `norm_relpath`（统一斜杠并仅剥离前导 `/` 与 `./`，完整保留隐藏目录前导 `.` 与 `..` 段），统一替换 `verify_base.py`、`semantic-lint.py`、`verify-evolve.py`、`update-runtime.py`、`retrospect.py`、`self-improve.py` 与 `hwf_core/memory.py` 全部 14 处写法，对齐 `has_valid_gate_receipt` 双边路径规范化，并在 `tests/test_verify_base.py`、`tests/test_semantic_lint.py`、`tests/test_memory_store.py` 补充端到端回归单测（8a70c05）。

### 验证与注意事项
- 验证：发布前由 `scripts/release.py` 自动跑通全套本地 4 项硬裁判（`role_config.py check`、全量单元测试、`verification/run_all.py`、`eval-harness.py` 基线比对）及目标提交 GitLab CI 绿灯。
- 发布前置条件 / 风险：无数据迁移或配置变更前置条件；全员 `~/.hwf` 默认追踪已通过 CI 的最新正式 tag，发布后 15 分钟内自动升级并推送飞书简报，如遇异常可执行 `python3 ~/.hwf/scripts/update-runtime.py --rollback` 一键回滚。

## [2.1.1] - 2026-12-31

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像并创建双端 Release）
- 比较范围：2.1.0（63c0213407f0）-> 2.1.1（合入 MR !92 / 关联 #2，覆盖 32de5b854e56 前全部有效变更及本版更新日志；中间临时修改的 .gitignore 已在 7054c0d 完整还原，不计入本次变更）
- 适用端与环境：本机 Herdr Desktop / `herdr-core (hc)` 调度底座、周期复盘服务、建议讨论工作流与离线评测环境

### 新增
- 业务仓规则文档只读自动体检并接入周期复盘：新增 `scripts/repo_rule_audit.py` 及回归单测 `tests/test_repo_rule_audit.py`，通过配置 `repo_rule_audit.repos` 仅使用只读 Git 对象命令检查目标仓库 `origin/main` 下的规则文档（不切分支、不写工作树、不自动克隆或改写规则），自动识别断链/坏锚点、长期滞后的临时态措辞及体量/缺优先级/状态与数值冲突 3 类低误报线索，支持中文与非 ASCII 路径、单仓异常隔离和显式本地路径消歧；同步接入 `scripts/retrospect.py` 的 HTML 报告、飞书简报与流程告警，清晰区分未配置、全跳过、部分失败、有线索与健康状态（!92，2675800、ac1bca8、6f68652、b53b1be）。
- 小规模离线成对行为盲测试点：新增 `scripts/behavior-blind-eval.py`、8 条覆盖 4 类门槛边界的有机用例 `evals/behavior_blind_cases.jsonl`、首版离线回放记录 `evals/behavior_blind_pilot_2026-12.json`、试点说明 `docs/behavior-blind-eval-pilot.md` 及单测 `tests/test_behavior_blind_eval.py`（不挂入每次 CI 必跑门禁），内置防泄词检查、正反翻转位置消偏、严格布尔与枚举动作校验、正文风险信号提取及带 `prompt_sha256` / `evidence_ref` 的 `replay` 回放校验（!92，2675800、ac1bca8、6f68652）。
- 评审打回与架构解锁抽样复核报告：复核 2026-12-25~12-29 窗口内 18 个进入评审统计的任务（含 30 轮 `needs_fix` 与 9 次 `arch_ruling` 解锁），产出脱敏分析文档与单文件浅色 HTML 报告 `docs/review-bounce-audit-2026-12.{md,html}`（!92，2675800、ac1bca8）。

### 优化
- 跨模型建议讨论升级为「折中盲审」：更新 `skills/advisory-discussion/SKILL.md`、`scripts/discuss-peer.py` 以及 `README.md`、`docs/feishu-setup.md`、`docs/team-mode.md`，第 1 轮隐藏主控倾向让异构对手先独立判断，仅在存在实质分歧时于第 2 轮互亮立场，并在输出结构中补齐「最低成本反证检查与逆转条件」（!92，2675800）。
- 评测基线逐例防篡改加固：刷新 `evals/baseline.json` 补齐逐例 `case_digests`，并在 `tests/test_eval_harness.py` 增加回归测试，防止新增用例使总量上升时暗改既有旧用例期望值（!92，2675800）。

### 验证与注意事项
- 验证：发布前由 `scripts/release.py` 自动跑通全套本地 4 项硬裁判（`role_config.py check`、全量单元测试、`verification/run_all.py`、`eval-harness.py` 基线比对）及目标提交 GitLab CI 绿灯。
- 发布前置条件 / 风险：无数据迁移或配置变更前置条件（`repo_rule_audit.repos` 未配置时自动静默跳过）；全员 `~/.hwf` 默认追踪已通过 CI 的最新正式 tag，发布后 15 分钟内自动升级并推送飞书简报，如遇异常可执行 `python3 ~/.hwf/scripts/update-runtime.py --rollback` 一键回滚。

## [2.1.0] - 2026-12-30

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像并创建双端 Release）
- 比较范围：2.0.0（7ee01058d036）-> 2.1.0（覆盖 2.0.0 以来全部 53 个功能、优化与修复提交及本版更新日志）
- 适用端与环境：本机 Herdr Desktop / `herdr-core (hc)` 调度底座、GitLab 收件箱、飞书桥与各业务仓交付门禁环境

### 新增
- 正式 tag 发版模式、一键发版工具与升级飞书简报：将全员默认更新通道从 `main` 切换为正式语义化 `tag`（`X.Y.Z`），`install.sh` 首次安装自动锁定最新正式 tag，`update-runtime.py` 增加领先 tag 防自动降级保护、GitHub 远端免 `glab` CI 校验与升级后飞书私聊简报；新增 `scripts/release.py`（全套本地硬裁判、`CHANGELOG.md` 自动维护、等待 CI 绿灯、双远端 tag 与 GitLab/GitHub Release 发布）及 `scripts/hwf_core/version.py`；飞书 `/help` 与 `/帮助` 首行实时展示当前运行版本号（b1ac99e、b44e2af）。
- 飞书私聊直连本机 Agent 与跨模型建议讨论：新增 `scripts/direct_agent.py` 与 `scripts/discuss-peer.py`，支持私聊直接 `/agent <工作区> <指令>`（或不指定仓库直接问答）、`/clear` 原地清空会话上下文；新增 `advisory-discussion` Skill 与 `/agent @discuss` 跨模型只读建议讨论（默认 2 人对垒，支持按需加人并行切磋，用完自动回收临时对手窗格）；同步增强 `/help` / `/帮助` 显式命令说明（8cb3ebf、d0c48e7、51e2487、b9ef914、dd5cb2a、214c372）。
- 飞书秘书共用记忆读写与重开已关单：支持在飞书私聊中直接查/读/写/删共用长期记忆库并接入撤回回滚（7a9b601、0f3e51b）；支持直接说「重新打开 #123」重开已关闭的 GitLab issue 并转交新问题（9cf096f）；支持 `/取消跟踪` 彻底移出跟踪清单而不关闭工单（8a60221）；所有仓库 issue 展示统一携带项目路径（7d8006e）。
- 通用验证基座、内网远程共享仓与 Monorepo 支持：新增 `verify-bootstrap.py`、`repo-gate.py`、`verify-evolve.py` 与 `verify-sync.py`，为任意业务仓库自动构建不污染业务仓的确定性验证基座、单向棘轮与四道沙盒演进，支持 Monorepo 子包探测与跨仓迁移，并可通过内网私有 GitLab 仓多机共享（硬拦截 GitHub）（c233f70、1f4b5fc、75c9c85）。
- Electron CDP 真机测试与录屏链路：打通 `test-electron.py`、`hwf_core/cdp.py` 与 `hwf_core/accounts.py`，支持 Electron 应用 CDP 自动化测试与录屏、OAuth 隔离接力及多格式账号解析（a1312ec、00f75e5）。
- Pi 成员运行时与 32 条离线评测基线：补齐 `pi` 成员启动授权、会话反查与原文收取（f194809），将 `secretary` 与 `proactive` 默认工具切换为 `pi`（7072c16），团队默认讨论对手 `team.discuss` 升级为 `codex`（b6630dd）；新增 32 条离线回归评测集 `evals/` 与 `scripts/eval-harness.py` 并接入 CI 硬门禁（6e4339c）。

### 优化
- 精简概率关卡、收敛最小可行 RSI 与双向复盘体检：聚焦 5 项零打标副产品信号，在周期复盘新增共用记忆有效性与验证沉淀覆盖体检、待拍板明细表与 `verify-evolve.py resolve / prune` 归档退场机制；飞书复盘推送精简为极简一句话 + 在线 HTML 直链；明确停止自动造 Jev 规则与高风险自动改仓（2351173、d508073、7a0b42f、016f78c、ef2e324）。
- 成员技能瘦身与文档体系补全：将四套成员技能瘦身为目标与红线导向并补齐语义注释核查边界（af62e54、698f7d4）；新增 `docs/memory-setup.md` 与 `docs/verification-base.md`，并更新 `AGENTS.md`、`README.md`、`docs/team-mode.md`、`docs/feishu-setup.md` 与 `CHANGELOG.md`（5f23878、b44e2af）。

### 修复
- 运行时与桌面端兼容：兼容无 `herdr-app` 环境（Alma），直写 `herdr-core` 布局文档同步调度标签页名称，并将子成员显示名同步至布局文档且随关闭自动清理（4593155、4b4d35e）；发送消息前自动清理 `agy` 可关弹层并修复启动竞态失发问题（7bba3bf、f7560c5）。
- 交付门禁与流程安全堵漏：堵住假通过、越界执行与多处保护缺口，补齐 worktree 防误建防误删双防线，校验并规范化 `--scheduler` 参数防止终端号污染 `INDEX.md`，兼容闭环后缀台账与手工评审稿（5015a5a、f50a8a1、c38b081、f88daf5）。
- 流水线等待与收件箱稳定性：`wait-pipeline.py` 支持自动展开短 SHA、追踪下游子流水线并在终态未命中或未创建流水线时快速止损（692dddc、ea9b340）；修复主动分析单自动纳入跟踪、裸 `/go` 静默吞掉、未建档调度者重复派单、首轮断网自愈盲区、跨克隆双开调度及已转发评论去重问题（34a4a78、be08bbf、4edf785、95ae99e、8a60221、0110c80）。
- 验证基座与工具链健壮性：自动补齐工具链 `PATH`，修复 JSONC（如 `tsconfig.*.json`）误拦截、非标准报错空指纹、ENOEXEC 假棘轮、CI 凭据误复活与 `evolve/synthesize` 隔离 worktree 拉取问题（4bd2292、d5eec2d、e0fb7aa、253adeb、9fa9151）。

### 验证与注意事项
- 验证：发布前由 `scripts/release.py` 自动跑通本地 4 项硬裁判（`role_config.py check`、全量 1,279 项单元测试与属性测试、`verification/run_all.py` 36/36 不变量、`eval-harness.py` 32/32 评测基线）及 GitLab CI 绿灯。
- 升级与平滑过渡说明：本次发版后，全员 `~/.hwf` 默认只追踪正式发版 tag（不再因日常推送 `main` 频繁更新）；此前处于 `main` 的同事将在最后一次拉取更新后无缝锁定至 `2.1.0`，后续自动升级至新正式 tag 并收到飞书简报；维护者本机可在不入库的 `~/.hwf/gitlab-inbox.local.json` 中配置 `"auto_update": {"channel": "main"}` 先行自测；异常可随时执行 `python3 ~/.hwf/scripts/update-runtime.py --rollback` 回滚。

## [2.0.0] - 2026-12-18

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像）
- 比较范围：1.1.0（39bb65aa3c83415bb3179920ca8488e9e0becca3）-> 2.0.0（7ee01058d03624f4378c1d827a1e47070b60bdff，共 34 个提交）
- 适用端与环境：本机 Herdr Desktop + herdr-core (hc) 调度底座、GitLab 收件箱与飞书桥服务（含团队交付脚本、技能与扩展守卫）

### 新增
- v2 极速精简与形式化验证重构：合入 `refactor/v2` 主线，抽离 `scripts/hwf_core/`（`cli`、`html_page`、`io`、`proc`、`state_docs`）公共内核，核心脚本精简超 51%（34,054 → 16,502 物理行），16 项性能基准整体提速 4.97x（路由、会话提取、意图分发与常驻增量 4 项核心超 100x）；新增 97 项全历史 Bug 属性测试（`tests/property/`）、16 项基准套件（`benchmarks/`）及 36 条核心不变量形式化验证套件（`verification/`，11 条证明 + 25 条历史反例清零）（a686f93、8c5682c、b2bff78、0f6ff96）。
- 工具化智能飞书秘书与定时静音：新增 `scripts/secretary_agent.py`，以 6 个原子工具（按需查单、总览、批量巡检控制、临时静音、转交、建单）与固定预算滑动对话窗口替代旧单轮 JSON 分类器；`scripts/secretary.py` 新增临时静音模式（仅停巡检 `patrol` 或全量暂存到期补发 `all`），支持多轮自然语言交互与主动推送上下文承接（dc6b086）。
- 跨仓拆单自动接力与发包门禁：`independent` 拆单支持跨仓库步骤（指定目标 `project`、绑定已有跨仓 `child_url` 保留水位不重开单、按 `unlock_on: "closed"` 等上游关单解锁、按 `wait_for_package` 等 GitLab 包仓库发包成功后再自动拉起下游并继承 `approved_by`）；交付父单正常关闭后自动检测未纳入拆单的跨仓关联单并推飞书开工提醒（5799b93）。
- 统一父单验收与父子单联动关单：`independent` 子单交卷留档不刷飞书、退出独立巡检，当前批次可运行子单齐活后自动唤醒父单汇总为一条验收评论；`wrapup.py --close-request` 关父单前核查同仓及跨仓归属未关子单，支持自动随关已完成子单或通过 `--close-child` / `--keep-child` 显式处置（562451e、888bb4d）。
- 异常自动续跑与飞书撤回双向回滚：`member-wait.py` 与 `gitlab-inbox.py` 检出 `error`、瞬时断网或 `Verification Required` 时 30–60 秒内自动发「继续」续跑（15 分钟最多 2 次），硬故障或屏尾未动立即熔断告警（f41015c、888bb4d）；飞书桥补齐落盘前撤回校验与发后 3 分钟自动回滚（自动删未转评论、关误建单或直发撤回通知给在线调度者）（de3c8da）。

### 优化
- 验收对账表固定 3 列规范：`task-record.py` 与协议硬校验交卷对账表固定 3 列与列序，强制内嵌录屏/截图以 `<br>` 独立成行防止超长直链挤扁播放器（7724e26）；真机验收技能补充短提示漏帧与空视频核查方法（c63e9b2）。
- 热重载安全与残留进程清理：`gitlab-inbox.py` 与 `feishu-bridge.py` 监控 `scripts/hwf_core/*.py` 变更，热重载前先经独立子进程校验语法、模块导入、核心入口与写盘稳定性，防半成品文件导致停机（d652942、f6a2a3d）；`stop-test-services.py` 与 `clean-tmp.py` 扩展清理 worktree 非监听残留进程与已删目录孤儿进程（96ff500）。
- 移除废弃通知通路：全仓清理不再使用的 `ntfy` 通知逻辑与协议文档引用（53254c6）。

### 修复
- 拆单状态、标签与并发槽位：修复拆单父单标签滞留、过期提问缓存与跨父单并发饿死（f6291aa）；待上线阶段写入验收待办不再覆写回「状态:等你处理」，「状态:等你处理」子单释放并发槽位（ca3b58f）；已完成 `shared` 子单自动同步「状态:待上线」并退出独立巡检，同步刷新父单顶栏进度（e188bd6）；修复子单引用父单批准链接时串改父单标签及 `split-plan` 后残留待办误将父单翻回「状态:等你处理」（7ee0105）。
- 收件箱评论过滤、关单回收与冷却放行：修复非 `origin` 跟进单手动关闭后未通知在线调度者静默收尾的问题（5787759）；跳过用户仅 `@他人` 未 `@机器人` 的评论及忽略账号/原生 bot 的纯提及待办，保留正式指派单 standby 登记（c746136、71ac141、d49a411）；回收已取消空壳调度并防跨仓关联单误推重拉（0a96c46）；600 秒防重拉冷却期内经 `hc` 确认原窗格已退出且同仓无其他调度接管时立即放行重拉（15012ad）；收紧子单合入 `main` 判定，不再扫描 MR 描述防误判（888bb4d）。
- 启动未建档自愈与中文状态兼容：补齐子单与交付单启动后未建档或窗格早退的自动重派与熔断告警（b630584）；修复中文在途状态下等待子单的父单被误判空闲或 3 小时超时告警，以及带括号无待办文本误切「状态:等你处理」与巡检 `owner_of` 缺参问题（89dc82f、b1532b8）。
- 秘书巡检与私聊队列隔离：解耦暂停巡检与实时评论转发，修复暂停巡检期间吞掉实时交卷/待办评论的问题，补全诊断日志与瞬时失败重试（888bb4d）；恢复 v2 重构期间被压损的系统提示词并按目标任务隔离无话题私聊挂起队列（43a27a0）。
- 跨平台进程表与文件缓存：修复 `stop-test-services.py` 调用 `ps_table` 返回字符串崩溃，消除 Linux 粗时钟下缓存原位覆写漏检（3675a5b、ca7cc0b）。

### 工程与发布
- `.gitlab-ci.yml` 补装 `procps` 支持真实 `ps` 停服单测，开启 `GIT_DEPTH: "0"` 完整历史克隆供历史 Bug 属性覆盖门禁校验（3675a5b、ca7cc0b、0f6ff96）。
- 同步更新 `PROTOCOL.md`、`protocol/communication.md`、`README.md`、`docs/team-mode.md`、`docs/feishu-setup.md` 与 `docs/refactor-v2/`，全量测试规模增至 1,074 项（efd756f、7ee0105）。

### 验证与注意事项
- 验证：目标提交 `7ee0105` 已通过 GitLab CI 流水线 #26869（success，执行全量 1,074 项单元测试与属性测试）；本次打 tag 准备阶段未在本地重新执行全量测试与性能基准。
- 发布前置条件 / 已知风险：`.gitlab-ci.yml` 仅执行单元测试，无部署副作用；`ntfy` 通知通路已移除，如本机或外部仍有旧配置引用可清理；如需回退至 v2 重构前稳定版，可在本地检出 `1.1.0` tag（严禁强推 `main`）。

## [1.1.0] - 2026-12-12

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像）
- 比较范围：1.0.0（d9f764a24a1f6a46fc88606e596e585b65de0da0）-> 1.1.0（39bb65aa3c83415bb3179920ca8488e9e0becca3，共 25 个提交）
- 适用端与环境：本机 Herdr Desktop + herdr-core (hc) 单轨运行环境（v2 重构上线前的线上稳定封版基线）

### 新增
- Herdr 运行时单轨底座：新增 `scripts/herdr_runtime.py`，将成员与调度者启停、屏幕读取、会话发现全面迁移至 Herdr Desktop 与 `herdr-core (hc)` 接口，并统一通过 `terminal.run` 注入 `AGENTS_MEMORY_QUIET`（d6a3e83、fc043d4、5ddd8b1）。
- 秘书与巡检能力增强：秘书支持直接回答可查证的现状问题、停工先催调度者，巡检仅汇报变化项（bd32478）。
- 极简模式与可选角色：支持极简模式免等待用户确认验收条件并自动推进（9511a41）；独立性校验与角色菜单新增可选 `test-desktop` 桌面测试角色（39bb65a）。
- 界面改动设计门禁：涉及界面/样式/令牌改动时，自动要求 `code-review` 复跑本地设计门禁并补齐方案与评审设计规范约束（9050327）。
- 周期复盘门禁演进与文档收口：支持 `jev-gates.json` 周期复盘自动演进关卡（c32518d）；将 Wiki 文档迁入 `docs/` 并同步更新 `README.md`、`CLAUDE.md` 与技能链接脚本（000918c、edd5d12、a361993）。

### 优化
- 协议瘦身与旧组件下线：精简 `PROTOCOL.md` 至 18.6 KB，下线不再使用的 `scripts/member-ask.py` 与 `workflows/team-up.yaml`，修复 `clean-tmp.py` 超时及远古 worktree 回收（b9ce5f0）。
- agy 角色体验：为 `agy` 角色默认注入 `queuedMessages=send-immediately`，及时接收运行中补充消息（fa4a591）。

### 修复
- 拆单与任务状态完整性：修复分批拆单静默重置、同标题重复建单与关单复活问题（a7d354b）；拆单按子单号与标题继承进度并清理跨批次唤醒时间（8fafd32）；自动同步标准进度/类型标签并补齐自然确认交付登记（b5e27f2）。
- 收件箱与跨仓判定：修复裸编号任务标识规范化与收件箱误判双开调度（d1568d6）；支持子单合在其他仓库时仍正确判定完成并唤醒父单（b1a0e60）；自动跳过原生 bot 与 `ignored_actors` 待办，轮询网络抖动短重试并隔离本人待办扫描（0b82c2f、f5c70e2）。
- 飞书桥与运行时稳定：修复白名单外群成员 @ 机器人误开话题问题（accc913）；修复启动期短暂 blocked 误判以兼容 agy OAuth 续期（1963efb）；评审收稿等待后台命令结束、收件箱跳过连带移除子单、台账缺失自愈补建（c30aef4）。
- 单测环境隔离：修复 `test_agy_scheduler_guard` 对外部 `hc` 的依赖及 `test_herdr_runtime` 跨时窗时间戳失效（071250e、30f2051）。

### 验证与注意事项
- 验证：本版本在生产环境持续运行，作为 `refactor/v2` 重大重构合并前的稳定封版基线；推送后将由 `.gitlab-ci.yml` 仅执行 `python3 -m unittest discover -s tests -p 'test_*.py'`，无部署作业副作用。
- 发布前置条件 / 已知风险：无额外部署前置条件；如 v2 上线后需紧急回退，可在 `~/.hwf` 检出此 `1.1.0` tag 或 `git revert` 合并提交（严禁强推 `main`）。

## [1.0.0] - 2026-12-05

### 发布范围
- 项目：ai-hub/skills/workflow/team-up（同步推送至 GitHub 镜像）
- 比较范围：首次基线里程碑（仓库初始提交至 d9f764a24a1f6a46fc88606e596e585b65de0da0，共 316 个提交）
- 适用端与环境：基于旧版 herdr 0.9.5 + hwf 底座的完整团队调度与交付工作流（迁移 Herdr Desktop / herdr-core 前的稳定封版）

### 新增
- 多角色团队调度与交付流程：覆盖调度者（scheduler）、架构师、开发、评审、测试及秘书/周期复盘/主动巡检脚本与 4 道交付门禁（含自由流程松绑、独立「备忘」轻单 20bcfda、周期复盘双向体检 2098f0a、前端错误提示技术串预检 0b58e58）。
- 飞书桥与 GitLab 收件箱联动：支持飞书话题/私聊收发、自动建单与唤醒调度者、已暂停任务移出巡检（cb843a7）、已删工单 404 自动隔离（a4cf212）及子单异常唤醒父调度者（0f19199）。
- 成员技能与验收门禁：沉淀 acceptance-test-cases、test-first-evidence、scoped-code-review、real-browser-acceptance（d9f764a）等内置 skill。

### 优化与修复
- 运行时稳定性：适配 agy hooks/WAL 与后台命令防误判空转（2ce4a8c、6fd9814）、修复 INDEX 历史旧行残留与冷却锁冲突（fd2691b）、任务收尾关单后自动回收调度者 Tab（e371815）及父单等待子单期间免报空转（bb1494f）。
- 轮询与成本优化：合并 GitLab 跟踪查询并降低常驻轮询请求量（7e449f1、5f83e4a），修复飞书共享轮询漏转（e44f02c）。

### 验证与注意事项
- 验证：本里程碑版本（d9f764a）已通过全量 805 项单元测试，并在本机旧版 herdr 0.9.5 环境下长期稳定运行。
- 注意事项：1.0.0 为旧版 herdr 0.9.5 + hwf 底座的最后一个封版基线；后续 main 分支切换为 Herdr Desktop + herdr-core (hc) 单轨架构，如需回退旧底座请检出此 tag。

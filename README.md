# team-up：Herdr 自由交付流程

**这是什么**：一套用「铁律红线 + 四道交卷硬门槛 + 角色资源菜单 + 脚本硬底座」驱动多个 AI Agent 交付 GitLab 需求的系统。调度者（默认 `agy` + `gemini-4-neon-medium`）作为技术负责人，在对话与交付入口先做轻量只读摸底——局部简单需求直接发 3 行极简验收卡并默认走极简短路径（用户确认后免代码评审，保留单测 + `semantic-lint` + 独立真机录屏验收），超限或复杂需求升级 `arch` 深度分析与全独立交付；开头验收清单与结尾真机交付都由用户本人亲自把关，中间交卷硬门槛与独立性由脚本与 Hook 自动兜底。本机的 `~/.hwf` 就是本仓库的副本。

## 装到一台电脑上

```sh
git clone git@git.bootingai.net:ai-hub/skills/workflow/team-up.git ~/.hwf
sh ~/.hwf/install.sh
```

然后让每个要用流程的仓库接入一次（先不加 `--apply` 看一遍要做什么）：

```sh
python3 ~/.hwf/scripts/init-project.py ~/code/<仓库> --apply --smoke "国内=https://<测试环境地址>"
```

## 里面有什么

| 位置 | 作用 |
| --- | --- |
| `PROTOCOL.md` | 唯一核心交付协议：入口模式、六条铁律红线、四道交卷硬门槛、角色资源菜单与运行底座脚本速查 |
| `protocol/` | 两份底座参考手册：`communication.md`（通知模式、独立需求边界与收件箱）与 `worktrees.md`（worktree 生命周期、清理边界与资料保全），按需查阅 |
| `skills/` | 成员干活的具体做法（install.sh 链接到 `~/.agents/skills/` 和 `~/.claude/skills/`，不走团队流程时也能用）：`scoped-code-review` 限定范围的代码评审（第一优先严查单测真实性，无越界且无不可逆风险直接放行），`real-browser-acceptance` 真实浏览器或桌面验收、过程录屏与附件上传、服务清理，`test-first-evidence` 针对 `debug`/不可逆高危切片与假单测反证的测试先行红绿留证，`acceptance-test-cases` 复杂改造按需可选的测试用例矩阵。协议管红线与硬门槛，skill 管怎么做 |
| `workflows/team-up.yaml` | Herdr 启动团队的入口（优先复用空闲调度者，否则统一通过 `start-scheduler.py` 按 `roles.yaml` 新开调度者并为 `agy` 自动注入 `trustedWorkspaces`） |
| `roles.yaml` | **全部角色的团队默认配置源（入库）**：统一配置 11 个交付团队成员（`team`，其中 `scheduler` 默认 `agy` + `gemini-4-neon-medium`）和 4 个后台服务（`services`：`secretary`、`proactive`、`retrospect`、`typesafe`）的 CLI 工具、模型与思考强度；**本机个人调整写在不入库的 `roles.local.yaml`**（只写要覆盖的角色，换 `tool` 整条替换，同 `tool` 逐字段覆盖；10 个成员和 4 个后台服务改完免重启自动生效，改 `scheduler` 跑一次 `python3 ~/.hwf/scripts/role_config.py sync` 同步不入库的 `herdr/config.local.yaml`；可用 `role_config.py show` 一键看来源与生效参数、`check` 校验） |
| `herdr/config.yaml` | 仅由入库 `roles.yaml` 自动生成的团队默认 Herdr 配置（请勿手工编辑；本机合并 `roles.local.yaml` 后生成不入库的 `herdr/config.local.yaml`，`install.sh` 与 `role_config.py sync` 将 Herdr 插件配置软链指向后者，不污染 git） |
| `herdr/droid-arch.json` | 备用 droid 会话配置（架构师现已改用 `agy` + `gemini-4-neon-xhigh`；若在 `roles.yaml` 把任意角色切为 `droid`，`role_config.py sync` 会自动托管生成对应 `herdr/droid-<role>.json`） |
| `member-omp.yml` | 成员的 omp 上下文压缩设置（约 20 万词元压缩；目前没有角色使用） |
| `scheduler-omp.yml` | 调度者的上下文压缩设置 |
| `scripts/` | 跨项目发现与仓库自动克隆公共模块（`gitlab_projects.py`：全量非归档项目发现、缓存、自动 clone 与路径持久化）、收件箱（支持跨全部非归档项目监听本人与机器人的指派与 @、对话模式自然语言开工识别、过期跟进单定期修剪、重开巡检 14 天清理与分批增量查询、每日例行触发过期目录清理、**受控父子单自动编排（双发布模式 + 全机最多 2 个活跃子单并发上限 + 齐活唤醒父单）**、空闲 `agy` 与超大调度者会话自动轮转，以及**长任务安全断点自动瘦身 `STATE.md` 并 `/clear` 续跑（按 12 轮外部消息 / 8 次成员派发 / 会话超体积触发，避免过夜墙钟误清与自激循环）**）、飞书桥（含跨项目议题关联、14 天静默话题自动归档与发言自动恢复、默认过滤已关单并优先路由在途待办任务）、常驻轮询瞬时断网退避与去重（`poll_backoff.py`）、TypeSafe Jev 公共客户端（`jev_client.py`：概率决策、钥匙串读密与图片尺寸自动归一化）、Jev 规则库与遥测演进引擎（`jev_gates.py`：读取 `jev-gates.json`、记录滚动遥测 `state/jev-gates.jsonl`、校验红线并自动演进清单）、团队铁律语义预检（`semantic-lint.py`：进代码评审前按动态清单并行扫描红线与提示项）、周期复盘（`retrospect.py`：含倒序分页防超百条评论漏算、流程健康度体检、可勾选待办复制与核心四问自检 HTML）、主动接活（`proactive.py`：仅面向 GitLab 全量非归档项目，Jev 概率初筛 + 大模型研判 + `auto` 只读分析回帖与有界重试 + 可点选批量标注 HTML 报告）、找调度者、按角色领取与跨目录复用成员（`member-start.py`，同步回收同单各角色多余空闲副本窗格）、成员监听与静默屏幕排障（`member-wait.py`）、**`dev ↔ code-review` 受控自动闭环（`dev-review-loop.py`：后台托管开发 → `semantic-lint` 报红自修 → 独立评审与连续打回 2 轮熔断，支持 `pass` 清零、`unclear` 自动复检不扣次、`--arch-ruling`（核验 `role-ledger`）/ `--user-ruling` 解锁，与单步独立评审自由切换，同步登记 `active-loops/` 防长任务清脑误中断）**、同单成员受限只读问答工具（`member-ask.py`，静默留存观察）、阶段中释放空闲成员（`member-release.py`，支持待上线与长时阻塞前 `--all-idle` 释放空闲成员及已退回命令行的本单空壳窗格）、测试账号分配与套餐标签筛选（`test-account.py`：支持 `free`/`paid`/`plus-trial`/`region:*` 标签筛选、`pool` 脱敏总览与 `tag` 状态标注）、测试浏览器脱敏自动登录（`test-browser.py`：支持独立 Chrome profile 与 `ego-browser` 空间脱敏注入）、给调度者 tab 起名、成员收尾、上传方案和测试用例为 snippet 并回读核对（`upload-snippet.py`）、统一轻量录屏（`test-record.py`：网页 `ego-browser` 与 Electron 单窗口输出 `.mp4`）、测试录屏与截图上传 GitLab 附件并做空白废片/明文密码视觉拦截与回读核对（`upload-media.py`）、单文件 HTML 报告在线直开上传与 SHA-256 回读核验（`upload-html.py`）、任务记录与评论（`task-record.py`：写 INDEX 行、STATE 顶部与进入等待态前倒序分页核对未答用户留言、长记录自动归档 `STATE-history.md`、**`split-plan` 父子拆单登记与 DAG/发布方式校验**、`brief-html` 一键生成 30 秒恢复现场与核心四问交互 HTML、按通知模式发评论、拦截敏感凭据外泄与长文未先写结论、拦截交卷评论缺失或折叠藏匿的逐条验收录屏对账表、**在 `delivery-done` 自动校验「代码作者 ≠ 代码评审者 ≠ 真机验收者」独立性硬门禁（支持父单跨关联子单联查）**、请用户同意前自查权限、核对需求理解卡、核对汇总分支完整性 `release-check`）、交付收尾（`wrapup.py`：倒序分页核对未答用户留言、关成员、删本单与跨仓登记 worktree、发收尾回执、写 INDEX）、跨仓库清理过期临时目录与陈旧 worktree（`clean-tmp.py`：支持安全清掉常见可再生构建/测试缓存后回收并按原因分类汇报保留目录）、新项目接入等脚本 |
| `templates/project/` | 新项目接入时写进仓库的文件模板 |
| `omp-extensions/` 与 `scripts/agy-scheduler-guard.py` | 调度者双工具硬守卫：`agy-scheduler-guard.py`（由 `install.sh` 幂等挂载进 `~/.gemini/config/hooks.json` 的 `hwf-scheduler` 分组，仅对 `delivery-scheduler-*` 窗格生效）拦截手改 `INDEX.md`、直接修改业务代码或 worktree 文件（含手工解冲突）、裸 `glab` 发评论、裸 `herdr agent wait`、超 2500 字派活、终端交互弹框 `ask_question`、内置子代理代干活，以及忘挂后台 `member-wait.py` / 无待办静默躺平；`omp-extensions/` 保留兼容 `omp` 调度者（`install.sh` 链接到 `~/.omp/agent/extensions/`） |
| `tests/` | 脚本的单元测试，CI 每次推送都跑 |
| `gitlab-inbox.config.json` | 收件箱共用配置：省略或清空 `projects` 时动态覆盖机器人可访问的全部非归档项目（也可显式指定列表），配置白名单、开关标签、轮询间隔；`proactive` 段是 GitLab 主动接活运行参数，`retrospect` 段是周二/周五中午周期复盘定时参数，`typesafe` 段是 TypeSafe Jev 钥匙串服务名配置（各服务的工具、模型与思考强度统一在 `roles.yaml` 管理；未配密钥时各关卡自动回退原确定性规则与大模型流程） |
| `jev-gates.json` | Jev 五道决策关卡的阈值与关卡 4/5 检查清单（按文件 mtime 自动热加载，免重启生效；安全与授权红线标 `protected: true` 锁死，其余常规项由周期复盘在数据达标并通过单测后自动新增、调优或淘汰） |
| `proactive-rules.md` | 主动接活的规则：什么情况 → 做什么，每条规则单独一档 |

不入库（每台电脑自己的）：`state/`（运行状态与本机托管 droid 配置）、`roles.local.yaml`（本机个人角色模型/工具覆盖，只需写要改的角色）、`herdr/config.local.yaml`（合并 `roles.yaml` 与 `roles.local.yaml` 生成的本机 Herdr 配置）、`gitlab-inbox.local.json`（每个项目在本机的仓库路径，也可覆盖共用配置里的其他值，比如换成你自己的白名单账号）、`feishu-bridge.local.json`（飞书应用与用户映射）。

收件箱要常驻在一个 Herdr 窗格里：`python3 ~/.hwf/scripts/gitlab-inbox.py`；相关脚本更新后空闲时会自动热重载，改了配置则在那个窗格按 Ctrl+C 再重新运行。

## 从飞书提需求（可选）

接上之后，私聊直接说想做什么，群里 @机器人后直接说，不必记住「需求：」前缀。每条自然消息统一判断“要做什么、针对哪张任务、是否已经授权”，再核对目标并执行，避免不同入口重复判断或误建单。模型可以理解任务名称和本次会话里的指代；目标不清楚时先问，不默认新建或随便选一张。私聊通知保留秘书主窗口单出口；群聊保留群内回复，Agent 团队通过 GitLab 推进交付。

| 在飞书里发 | 结果 |
| --- | --- |
| 「给文件列表加一个按时间筛选」 | 建需求单，先进入正常分析与确认流程 |
| 引用问题说「帮我修复这个 bug」 | 带引用建单，进入修 bug 流程；已有任务不重复建单 |
| 回复机器人关于某个任务的说明，说「先暂停测试」 | 转交原任务，不另建 issue；引用目标不明确时先问清楚 |
| 「让 484 先停止测试，测试环境在维护」 | 转交 #484，不把暂停指令当成新需求，也不发开工命令 |
| 「画布同步那个先别测了」 | 从可见任务中辨认名称；唯一确认后原文转交，多个相似任务先问清楚 |
| 「刚才那个继续」 | 参考本用户在当前会话里谈过的任务；跨群、过期或多个目标不能猜 |
| 「进度怎么样」与「告诉负责人先别改」 | 前者只回答，后者转交指令；引用和历史不能代替本次开工授权 |
| 「修一下这个」但没有可用上下文 | 问缺少的信息，后续回答继续这次请求，不要求重发固定格式 |
| `需求：<内容>` 或 `/需求 <内容>` | 建 issue（打 `herdr-auto`、指派给 Agent），回帖 issue 链接 |
| `#123 <内容>` 或贴 issue 链接 | 关联已有 issue 并把内容写成评论（私聊直接由秘书跟进，群聊建独立话题） |
| 引用回复机器人消息或群内话题回复 | 统一区分问题、补充和执行指令；`/go`、`/status` 等显式命令照常生效 |
| 调度者贴出编号选项后回一个数字（如 `1`） | 收件箱核对界面没变，替你在电脑上选中这一项并回帖结果 |

引用群消息再 @机器人说要做什么，建单会带上引用文字和附件；关联已有 issue、话题内引用回复和私聊转达也使用同一套收集逻辑。引用内容只作背景，不能代替用户本次授权。已带入的话题前文和附件去重，纯 `/go` 等指令不混入引用内容。引用读取失败会在 GitLab 内容中注明缺失，不静默省掉。

群里给机器人下指令时，每句话（包括话题里的回复）都要 @机器人；私聊不用。白名单外的人找机器人，它从 10 句俏皮话里随机回一句（如「给钱我主人，我帮你干活」），什么都不做。

图片或文件可以和文字一起发送，也可以先发附件再说明要做什么；自然语言和显式命令都能带附件。识别服务失败会明确提示「处理失败」，保留原请求供回复「重试」，不会让用户反复补已经给出的编号，也不会擅自转给引用中的另一张任务。真正缺少目标或内容时才追问。飞书桥相关脚本更新后会在队列空闲时自动热重载；改了本机配置则需要在原来的窗格按 Ctrl+C，再运行 `python3 ~/.hwf/scripts/feishu-bridge.py` 才会生效；之前已回复过的消息不会自动重试。

私聊中建单或关联 issue 均采用普通回复并交由秘书统一跟进，不再创建飞书话题（历史已建私聊话题仍兼容）；群聊中建单/关联继续在群内开独立话题，原话题不会因提到别的编号而切换绑定。拆出的独立 issue 同样走私聊秘书跟进（见 `protocol/communication.md`「独立需求与拆单边界」）。`/status` 读取对应 GitLab issue 的当前状态；普通「已收到」回执只代表已转交，不代表执行或交付完成。

### 私聊即秘书：多个需求统一跟进

同时跑的需求一多，挨个话题去看会顾不过来。和机器人的私聊窗口就是秘书，不用开启命令：你在私聊里说过一句话，机器人就记住这个窗口。

| 秘书做什么 | 说明 |
| --- | --- |
| 马上转达 | 默认免打扰下，需要你处理（用户待办、新风险）、对提问或中途修改指令的实质答复、整项交付完成马上转到私聊，开头写「#编号 标题」；步骤完成汇总、方案/用例存档与正常收尾回执只留 GitLab 备查（发 `/详尽` 则每条都转）。大任务拆单后，「一起上线」子单默认留 GitLab 不刷飞书（仅阻塞透传），「分开上线」子单不另建话题，直推私聊并标明「父#X → 子#Y」（引用回复直达该子单） |
| 避免重复 | 私聊建单/关联不再另开话题，统一在秘书主窗口沟通（历史话题保留回复兼容）；固定「已收到」转交回执不重复转，调度者不追加纯确认；群聊仍保留群内话题回复 |
| 半小时巡检与空转快检 | 白天（09:00-23:00）每半小时巡检一次，有变化或异常（等你处理、已待上线但调度者没 @你 请求授权合并、调度者卡住或退出、超过 3 小时没动静）才汇报，没变化不发；同时等你拍板或确认上线的需求达到 3 个及以上时，在顶部提醒先集中批处理完再开新任务；白天另每 5 分钟快检一次进行中任务的调度者空转（满 15 分钟即刻告警）；23:00-次日 09:00 停止巡检与空转播报 |
| 暂停移出巡检 | 已暂停或暂不推进的需求，可发 `/暂停巡检 #编号`（也支持 `/移出巡检`、多编号、`全部`，或直接对巡检/任务消息点回复发 `/暂停巡检`）或自然语言说「把 #494 移出巡检」「这三个都移出巡检」；秘书将其移出半小时巡检与 5 分钟空转告警，且不往 GitLab 写评论、不唤醒已退出调度者。发 `/恢复巡检` 可查看暂停列表或恢复，直接给该任务发实质消息也会自动恢复巡检（纯 `/status` 或切免打扰不会误恢复），任务关闭后自动清理 |
| 快速回复 | 对某条转达点「回复」，机器人知道你指的是哪张任务；提问就回答，指令或补充才转交，`/go` 等显式命令仍可直接发 |
| 替你传话 | 说「告诉 484 和 488，测试环境已恢复，继续工作」，秘书分别在对应 issue 下 @Agent 留言，并合并回报每项结果；不同任务的指令分别转交，不会混发。部分未完成可回复「重试未完成项」，已成功项不会重复发送；发送结果不明时先核对任务评论，不盲目重发 |
| 回答提问 | 发「进度」看总览，发「帮助」看用法；目标已确定的单任务回复优先经 Jev 秒级快转直达对应调度者，新建、批量、追问、巡检移出/恢复与其余总览提问走秘书模型（统一在 `roles.yaml` 的 `services.secretary` 配置，修改后免重启热生效；也可在 `feishu-bridge.local.json` 的 `secretary` 段做本机覆盖） |

「需求：…」、`#编号` 和 `/go` 仍是快捷方式，不是必填格式。群聊里各需求继续按话题隔离，私聊统一在秘书主窗口沟通；想看某个需求的完整经过点开对应 GitLab issue 即可。自然语言开工不包含上线、合并 main 或其他原本需要单独授权的操作。

模型返回一个可校验的决定：新任务、转交已有任务、批量操作（转交与暂停/恢复巡检）、暂停/恢复巡检、回答或追问，并附目标来源和对应的用户原话。批量指令先完整校验，再逐项执行和保存结果；只要有目标或正文校验不通过，整批不执行。代码检查目标确在本会话可用范围内、来源与原话对应，不靠暂停/继续等关键词分流，也不依赖模型自报的“置信度”。明确的多个目标自动拆分，只有目标、内容或授权确实不清楚才澄清。

每人接一套：用 lark-cli 建好机器人应用、存一个本人 GitLab 令牌、写本机配置 `~/.hwf/feishu-bridge.local.json`，然后在一个 Herdr 窗格里常驻 `python3 ~/.hwf/scripts/feishu-bridge.py`。完整步骤、用法和排查见 Wiki [飞书接入](https://git.bootingai.net/ai-hub/skills/workflow/team-up/-/wikis/飞书接入)。

## 主动接活（仅 GitLab，开启 `auto` 只读真接活）

飞书群主动观察已禁用；GitLab 主动接活开启 `auto` 档。收件箱每 10 分钟扫描机器人可访问的**全部非归档 GitLab 项目**，针对「指派给本人/机器人或 `@` 了本人/机器人且创建满 2 小时仍未处理的 issue」以及「由本人或机器人触发/合并的 `main` / `release-*` 失败流水线」，先经 Jev 概率初筛，命中候选再按 `proactive-rules.md` 交大模型逐条研判。命中 `auto` 规则后，按需自动克隆缺失仓库，调用 `roles.yaml` 的 `services.proactive` 对应工具以只读模式完成排查并把中文结论直接写回对应 GitLab issue / MR 评论；**改代码、建分支仍严格等待白名单用户发 `/go`**。

| 要做的事 | 怎么做 |
| --- | --- |
| 看执行与判断报告 | `python3 ~/.hwf/scripts/proactive.py report`（生成交互报告并打开；右侧可直接点选「判对了 / 判错了 / 标漏接」并一键复制批量终端命令或发给 Agent，也保留单条命令） |
| 标注判得对不对 | `proactive.py mark O-0031 ok`、`mark O-0032 wrong 理由`（理由写「严重」算严重误接）、`mark O-0040 should R2 理由`（漏接） |
| 改了规则验证一下 | `proactive.py replay R2 --days 14`：拿旧事件按新规则重判，对照之前的标注，不改原记录 |
| 调整规则档位 | 编辑 `proactive-rules.md` 中每条规则的 `auto` / `observe` / `off`，下一轮自动生效 |

平时不额外刷屏；每天 18 点后当天有新的命中记录时发一条 ntfy 汇总，当天判不了的事件超过 5 个时也发一条。记录都在本机 `state/proactive-*`。搬到 GitLab 的飞书附件上传完立刻删，飞书桥启动时还会清空中转目录。

## 周期复盘（每周二、周五 12:00）

**问题**：日常一单接一单往前赶，像退群后还在空转拉消息、成员窗口和临时目录越积越多、状态记事本越写越厚这类慢性损耗，不集中翻账很难及时发现。
**办法**：常驻收件箱在每周二、周五中午 12:00 自动汇总本周期「交付流程、飞书桥、收件箱、Jev 五道决策关卡、流程健康度」过程数据，按 `roles.yaml` 的 `services.retrospect` 配置（默认 `droid` + `gemini-4-carbon`，思考 `high`）只读核查，围绕**「松绑但不放纵，反对只针对问题叠补丁」**产出双向体检（守住核心硬底线 vs 清理过紧/误伤/零使用/越权污染，所有建议按 `松绑减负 / 修缺陷提效 / 守底线加固 / 新增规则` 分类并过反打补丁自检）；同时对 `jev-gates.json` 执行**受保护自动演进**——锁死安全与授权红线（`protected: true` 不可淘汰、不可放宽），仅将重复出现 ≥2 次的**跨仓通用**工程疏漏沉淀为关卡 4/5 提示项（单仓业务约定归回该仓 `AGENTS.md`），并优先淘汰满 30 天零命中或高豁免误伤的非红线旧规则，跑过回归单测才生效（失败自动回滚）。
**为什么挂在收件箱里**：收件箱本来就常驻在 Herdr 窗格里，随仓库热重载；电脑在中午 12:00 合盖休眠时，72 小时内唤醒会自动补跑当期，不会漏期。

每次跑完做三件事：往飞书秘书私聊窗口发一份带分类标签与「松绑/底线」要点的精简报告及已生效关卡清单、在本机生成浅色单文件图文交互报告 `~/.hwf/state/retrospect-latest.html`（含「松绑但不放纵 · 双向体检」、勾选「要做 / 调整 / 先不做」一键复制待办指令给 Agent、仅做加法时温和提醒与「本周期核心四问自检」）、发一条 `ntfy` 提醒。常驻收件箱与飞书桥的运行日志滚动保存在 `state/gitlab-inbox-events.log` 与 `state/feishu-bridge-events.log`（单个上限 2MB），五道关卡每次判定摘要滚动保存在 `state/jev-gates.jsonl`（上限 4MB）。

| 要做的事 | 命令 |
| --- | --- |
| 打开最近一期 HTML 报告 | `open ~/.hwf/state/retrospect-latest.html` |
| 查看 Jev 五道关卡近 30 天规则命中与淘汰候选 | `python3 ~/.hwf/scripts/jev_gates.py stats --days 3.5` |
| 手动跑一次近 3.5 天复盘（只出本地报告并打开，不发飞书/ntfy） | `python3 ~/.hwf/scripts/retrospect.py run --days 3.5 --no-notify --open` |
| 手动跑一次并推送飞书私聊 + ntfy | `python3 ~/.hwf/scripts/retrospect.py run --days 3.5` |
| 只采集本周期过程数据做检查（不调模型） | `python3 ~/.hwf/scripts/retrospect.py collect --days 3.5` |

## Herdr 后台服务管理（macOS LaunchAgent）

**问题**：平时在 iTerm2 里直接敲 `herdr`，后台服务挂在 iTerm2 名下，不小心按 `Cmd+Q` 退出 iTerm2 会把所有正在跑的窗格和会话一起杀掉。
**办法**：用 macOS 自带的 LaunchAgent（`~/Library/LaunchAgents/dev.herdr.server.plist`）把 `herdr server` 托管给系统后台，登录后自动启动；你在 iTerm2 里敲 `herdr` 只是打开「显示器」连上去看，关掉或退出 iTerm2 后台照常运行。
**为什么配合集成**：安装 `herdr integration install antigravity-cli` 后，`agy` 窗格也会上报会话 ID；电脑重启或服务重启时，`droid`、`agy`、`codex`、`claude` 窗格都会自动恢复对话上下文。

### 日常管理命令速查

| 要做的事 | 命令 |
| --- | --- |
| 打开 Herdr 工作面板（连上后台服务） | `herdr` |
| 查看 `herdr server` 运行状态 | `herdr status server` |
| 手动停止后台服务（正常退出，不会自动重拉） | `herdr server stop` |
| 停掉后重新拉起后台服务 | `launchctl kickstart "gui/$(id -u)/dev.herdr.server"` |
| 查看后台服务日志 | `tail -n 50 ~/.config/herdr/launchd-server.stderr.log ~/.config/herdr/launchd-server.stdout.log` |
| 补装或检查 `agy` 会话恢复集成 | `herdr integration install antigravity-cli && herdr integration status` |
| 重启飞书监听窗格（重拉服务或重启电脑后补跑） | `python3 ~/.hwf/scripts/feishu-bridge.py` |
| 重启 GitLab 监听窗格（重拉服务或重启电脑后补跑） | `python3 ~/.hwf/scripts/gitlab-inbox.py` |
| 彻底取消开机自启并移除后台服务 | `launchctl bootout "gui/$(id -u)/dev.herdr.server" && rm ~/Library/LaunchAgents/dev.herdr.server.plist` |

### 核对是否由系统托管（`PPID` 为 `1` 即正常）

```sh
herdr status server && ps -o pid,ppid,command -p "$(launchctl print "gui/$(id -u)/dev.herdr.server" | awk '/pid =/{print $3; exit}')"
```

### 从普通 iTerm2 切换为系统后台托管（或改完 plist 后重载）

必须在 **Herdr 外面**新开一个普通终端标签页执行（在 Herdr 里面执行会把当前会话一并停掉）：

```sh
herdr server stop && while herdr status server | grep -q "status: running"; do sleep 0.3; done && (launchctl bootout "gui/$(id -u)/dev.herdr.server" 2>/dev/null || true) && launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/dev.herdr.server.plist && sleep 1 && herdr status server
```

> **使用提醒**：
> 1. 电脑重启并输入密码**登录进桌面**后，`herdr server` 会自动在后台启动；请勿在 macOS「系统设置 → 通用 → 登录项与扩展」中关闭它。
> 2. 重启电脑或重拉服务后，已记录会话 ID 的 Agent 窗格会自动恢复，但 `feishu-bridge.py` 与 `gitlab-inbox.py` 两个普通 Python 脚本窗格需切回对应标签页重新运行。
> 3. 升级 `~/.local/bin/herdr` 二进制后若截图或录屏提示无权限，在「系统设置 → 隐私与安全性 → 屏幕录制」重新勾选 `~/.local/bin/herdr` 即可。

## 怎么改

1. 在 `~/.hwf` 里建分支：`git switch -c <改什么>`。
2. 按 `PROTOCOL.md`「规则维护方式」修改对应条款，不追加事故流水账；workflow 用 loader 校验，脚本只跑直接相关的测试文件或用例。
3. 只改自己本机用的模型或工具时，编辑不入库的 `~/.hwf/roles.local.yaml`（只写要覆盖的角色，10 个交付成员与 4 个后台服务改完免重启生效；改动 `scheduler` 跑一次 `python3 ~/.hwf/scripts/role_config.py sync` 刷新不入库的 `herdr/config.local.yaml`，不影响仓库）；只有要调整所有人共用的默认配置时，才改 `~/.hwf/roles.yaml` 并跑 `role_config.py sync` 把 `herdr/config.yaml` 一同提交（其他电脑首次安装或更换环境跑一次 `install.sh` 即可自动同步并建软链）。

协议入口、主题、skill 与角色配置在本机更新后，下次读取时生效；收件箱监听 `PROTOCOL.md`、`protocol/`、`skills/`、`roles.yaml` 与 `herdr/` 的提交变化并提醒在途调度者。新增 skill 后要再跑一次 `install.sh` 才会链接到各 Agent。常驻的 `gitlab-inbox.py` 与 `feishu-bridge.py` 检测到自身及依赖模块（含 `role_config.py`）变化且语法检查通过后，会在空闲时自动重新加载（窗格打印 `hot-reloading ...`）；`roles.yaml`、`roles.local.yaml` 与 `jev-gates.json` 按 mtime 热读，修改后免重启生效；修改本机 JSON 配置仍需在原窗格重启相应进程。

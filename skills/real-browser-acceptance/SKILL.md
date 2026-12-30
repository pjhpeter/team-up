---
name: real-browser-acceptance
description: 在真实浏览器或 Electron 窗口按验收点做端到端自动化验收并交付过程录屏证据（必要时截图补足）。执行网页或 Electron 自动化测试、测试环境冒烟、debug 部署后验收时使用，包括预检、登录准备、造数、过程录屏与 UI 走查、媒体附件上传和每轮清理服务。
---

# 真实浏览器验收

## 目标与完成标准

在真实浏览器或独立 Electron 客户端、连接真实后端，按用户确认的验收清单逐条完成端到端实测，交付可回放的过程录屏（`.mp4`，必要时截图补足）和准确结论，并在回报前把本轮启动的本地服务、录屏、浏览器空间与测试客户端清理干净。单测和 jsdom 不能代替这一步。

先明确本轮模式：
- **部署后验收**（测试环境冒烟、直上测试环境、debug 部署后）：直接测已部署测试地址，**不启动**本地 Web/开发版 Electron，也**不关闭**远端服务；开测前核实部署版本包含本次提交 SHA（前后端都改时分别核对，只凭「已合并」不算）。涉桌面原生能力时用含本次改动的测试客户端并记录版本/SHA/来源。
- **本地验收**（仅限桌面原生能力、会污染公共测试库或无可用测试环境等客观条件）：在本 issue worktree 新启专属隔离服务（不复用他人或旧 issue 服务，无法保证 origin 隔离即报阻塞）。仅涉主进程/preload/安装更新或需求明确要求时才启 Electron。

## 不可妥协的安全与隔离红线

1. **证据目录与大包禁令**：团队任务所有录屏、截图、报告和日志一律写入 `<主仓库>/.hwf/tmp/<任务标识>/testing/<轮次>/`（非团队写 `<仓库根目录>/.tmp/testing/<轮次>/`）；**严禁**在仓库或 worktree 根目录新建 `testing/`、`evidence/`、`test/` 或修改 `.gitignore` 遮盖。拆检 `.asar`/`.dmg`/`.pkg`/`.app` 一律解压到 `/tmp/hwf-inspect-<编号>/`，提取摘要后在本轮清理时删除。
2. **绝不碰用户浏览器与生产会话**：网页验收按全局「浏览器与 Electron 测试铁律」（`~/.agents/rules/topics/04-tool-usage.md`）复用当前运行的默认 Ego Lite 并建独立 `TaskSpace`；**严禁**手动多开、重启或关闭 `ego lite.app` 主进程，**严禁**调用 `Network.clearBrowserCookies`/`clearBrowserCache` 或清一级根域/生产域名（`look-ai.cn`/`lookfashion.ai`/`git.bootingai.net`/`admin.lookai.cc`）Cookie。需要换号或未登录态时按 `references/troubleshooting.md` 做单测试站清理。
3. **测试账号自动登录与脱敏**：使用分配测试账号通过 `test-browser.py` / `test-electron.py oauth-handoff` 自动脱敏登录，不在未尝试自动登录前直接停在登录页叫用户手登，也不以「自动化输入过密码」要求轮换测试号密码。录屏在登录后开启（验登录页本身时不录凭据文件），日志与报告绝不打印明文密码。确需人工接管（真人验证/硬件鉴权/自动登录排障仍败）时，窗口就绪即刻交接。
4. **站点与走查范围匹配改动**：读 `docs/agents/herdr-project.yaml` 的 `smoke` 配置——`default: false` 的站点（如海外站）未点名且未改该站独有逻辑时不测、不查其账号席位，报告注明「<名称>未验（默认不验）」。局部显隐/文案/单行样式微调只验默认桌面视口（≥1200px）目标展示与入口，不硬造大批量假列表或多视口全套重测；新增页面/弹窗、改滚动/响应式或改请求链路时，覆盖视觉对齐、对应视口/操作链路并核查零未捕获控制台/页面报错与零白屏。
5. **证据真实性与「无法判断」边界**：已录有效 `.mp4` 必交（严禁弃用退回纯截图）；界面/文案回改后受影响条目必须基于改后代码重录 `.mp4`；历史失败轮次保留不覆盖。若某条必验项因环境或数据缺失确实无法核实，结果列必须如实标为 `无法判断`（严禁缺省或硬填「通过」，并由调度者保留现场用 `risk`/`todo` 交代缺口与下一步，不得宣告整项完成）；仅外部沙盒固有受限（一次性卡/风控/三方限流）按 `~/.hwf/PROTOCOL.md` 红线 6 与门槛 3 降级闭环并如实披露，不发 `todo` 反复索要真卡。

## 核心工具与协议契约

先读 `<任务目录>/test/howto.md` 与 `<主仓库>/.hwf/test-data.md` 复用已有登录/造数经验（收尾同步沉淀有效经验，不记密码/token，不破坏共用数据）。

- **网页打开与自动登录**：
  ```bash
  HWF_TEST_ACCOUNT=<账号> python3 ~/.hwf/scripts/test-browser.py <worktree> --url <被测地址> --mode ego --space-name <空间名> [--clear-origin] --out <本轮证据目录>
  ```
- **Electron 隔离启动、交互与 OAuth 回调**（自动分配空闲 CDP 端口与独立 profile；渲染界面交互首选 `playwright-cli attach --cdp`，复杂编排或主进程校验再配合 Playwright `connectOverCDP` / `_electron`，仅原生菜单/系统弹窗配合 Computer Use）：
  ```bash
  python3 ~/.hwf/scripts/test-electron.py launch --cwd <worktree>/apps/studio --out <证据目录> -- pnpm run start:develop
  # 打包包用 --app /path/to/LOOK.app；外部浏览器 OAuth 回调配合 test-electron.py oauth-handoff
  # 挂载已分配的 CDP 端口做日常快照、点击、填表与日志/网络检查（收尾执行 detach）：
  playwright-cli -s=<会话> attach --cdp=http://127.0.0.1:<cdp_port>
  playwright-cli -s=<会话> snapshot && playwright-cli -s=<会话> console && playwright-cli -s=<会话> requests
  ```
- **过程录屏（`.mp4`，统一用 `test-record.py`，禁手写 `.mov`）**：按验收编号成段录制（如 `ac1-<场景>.mp4` 或相邻连贯流 `ac1-ac3-<场景>.mp4`，单段建议 ≤3 分钟 / 20 MB），覆盖「操作前 → 关键操作 → 可观测结果」，`stop` 自动校验可解码：
  ```bash
  # 网页（ego）或 Electron（cdp，系统原生弹窗用 --mode window）
  python3 ~/.hwf/scripts/test-record.py start --mode ego --space-id <spaceId> --out <证据目录>/ac1-<场景>.mp4
  python3 ~/.hwf/scripts/test-record.py start --mode cdp --cdp-port <cdp_port> --out <证据目录>/ac1-<场景>.mp4
  python3 ~/.hwf/scripts/test-record.py stop --out <证据目录>/ac1-<场景>.mp4
  ```
- **上传媒体附件**（自动校验 SHA-256，禁手拼 `/<组>/<项目>/uploads/...` 旧路径）：
  ```bash
  python3 ~/.hwf/scripts/upload-media.py create --repo <主仓库路径> --file <证据目录>/ac1-<场景>.mp4 --alt "AC1 <场景说明>"
  ```
- **每轮清理（回报前必做，退出码 0 贴原文进报告）**：
  ```bash
  playwright-cli -s=<会话> detach                               # 若挂载了 Electron CDP 会话
  python3 ~/.hwf/scripts/stop-test-services.py <本 issue worktree> --port <本轮用过的端口>
  python3 ~/.hwf/scripts/test-electron.py stop --out <证据目录>   # 若启动了 Electron
  ```
  同时确认所有 `test-record.py` 已 `stop`、结束自建 `TaskSpace`（`task.finish`）、删除 `/tmp/hwf-inspect-<编号>/`（如有）；不关用户窗口与别人服务。

> 遇特殊故障（单测试站清登录态防并发冲突、`Fetch.enable` 防自锁、Retina 视口缩帧、`Video file is empty` / Swift 120s 编码超时、外部沙盒降级细则）时，按需查阅 `references/troubleshooting.md`。

## 交付与对账表契约（含脚本解析标记）

- **统一固定 3 列「验收标准对账表」**（`gitlab-inbox.py` 依赖该标题，严禁拆第 4 列撑坏播放器；**优先用结构化渲染生成**，避免手拼 `<br>` 出错）：
  ```bash
  # 将结构化验收证据 JSON（含 criterion/result/summary/media[{label,time_range,alt,markdown_path,web_url}]）渲染为标准 3 列对账表：
  python3 ~/.hwf/scripts/task-record.py render-table --evidence-json <证据.json>
  # 调度者发交卷评论时也可直接传 --evidence-json 自动注入折叠区外，无需手拼 Markdown：
  python3 ~/.hwf/scripts/task-record.py note --repo <主仓库> --task <任务> --issue <URL> --kind delivery-done --body-file <正文.md> --evidence-json <证据.json>
  ```
  标准渲染格式如下（每段视频/补图用 `<br>` 独占一行且不包反引号，`web_url` 裸链前后留空格）：
  ```markdown
  | 验收标准 | 结果 | 过程录屏与时间段 / 验证证据 |
  | --- | --- | --- |
  | 1. <验收项描述> | 通过 | <1–2 句实测说明（含环境/SHA 或免录原因）><br>主流程 00:00-00:19：<br>![<说明>](/uploads/<secret>/<file>.mp4)<br>直链： https://<host>/-/project/<数字项目ID>/uploads/<secret>/<file>.mp4 |
  ```
- **Herdr 团队任务**：`test` 只静默调 `upload-media.py` 换取链接，不在 GitLab 发评论或改状态，在报告中交付上述 3 列对账表供调度者放进完成评论折叠区外。单次非团队任务直接附上并回读确认链接可访问。
- **报告核心要素**：被测版本（HEAD 或部署 SHA / 客户端版本）、环境与命令、预检结论（不成立或无条件则及时清理并报阻塞，附原因、已试办法与现场）、3 列对账表与时间段、日志路径、服务/录屏/空间清理确认；若抓到绕过单测和评审的真机逃逸 Bug，附 1 行供验证基座自动沉淀：
  `验证沉淀：<漏网现象> ｜ <路径测试/不变量> ｜ <受影响路径 glob>`

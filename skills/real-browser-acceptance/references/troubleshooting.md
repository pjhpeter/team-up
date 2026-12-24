# 真实浏览器验收排障与专项暗坑参考

仅在遇到对应问题时按需查阅，不作为常规前置必读。

## 1. 测试站点单站清登录态（换号 / 未登录通用）

打开非生产测试站（本地专属端口或 `smoke` 域名，如 `develop.bootingai.net`、`app.develop.lookai.app`）带入已有登录态、需切换账号或验未登录态时：

1. **核对同站点并发**：本地专属端口按 `origin` 天然隔离可直接清理；共享测试域名先查 `listTaskSpaces()` 其他活跃空间 URL（团队任务同步查 `python3 ~/.hwf/scripts/test-account.py list`）。若有其他在途任务正使用同一测试域名，报并发占用等待，不清对方会话。
2. **仅清当前测试站**：在该测试页执行 `localStorage.clear(); sessionStorage.clear()`，调 `Storage.clearDataForOrigin`（`origin` 仅传当前测试站，`storageTypes: "cookies,local_storage"`），并用 `Network.getAllCookies` 过滤出 `domain`（去前导点后）精确等于当前测试站 hostname 或专属测试子域的 Cookie 逐条 `Network.deleteCookies`，刷新即可。
3. **绝对红线**：严禁调 `Network.clearBrowserCookies`、`Network.clearBrowserCache` 或无 `browserContextId` 的 `Storage.clearCookies`；严禁删一级根域、生产域名（`look-ai.cn`、`lookfashion.ai`）或其他子域（`git.bootingai.net`、`admin.lookai.cc`）的 Cookie。

## 2. 录屏异常与编码超时

- **Retina 采样导致 CSS 视口缩小**：记录开录前后 `innerWidth` 和首帧尺寸；若首帧/视口异常，在同一 Ego 受管页用 `Page.captureScreenshot` 取正确帧，按首张正确帧重新编码并校验解码。异常帧片段不能作布局证据。
- **短提示漏帧**：同一轮设视口、取帧并操作；录短提示时用短轮询让出取帧时间，回看出现与消失过程。
- **`Video file is empty` / Swift 120s 编码超时**：检查录屏旁 `.<视频文件名>.recording/` 内的 `manifest.jsonl` 与 `worker.log`（约 90 秒、4 FPS 曾触发 120s 编码超时）。保留原帧和毫秒时间戳用原编码工具重编并验解码；长静态片段可从 1–2 FPS 起录。

## 3. Ego `Fetch.enable` 防自锁

基线就绪前只开被动 `Network.enable`；开启 `Fetch.enable` 期间改用短 `page.evaluate` + 短等待轮询，避免调长阻塞 `page.waitForFunction` 堵死 `page.events()` 导致普通请求挂起超时。

## 4. 套餐/计费账号标签

涉及套餐或计费状态（免费号、试用期、已付费）时，通过 `test-account.py pool` / `claim --require-tag` / `tag` 核对并记录套餐标签。

## 5. 外部沙盒固有受限降级闭环

若预检或首轮实测确认某分支因外部沙盒固有机制（一次性测试卡、绑卡风控拦截、三方验证码/额度限流等）无法重复触发，或继承了前置单已证实的外部沙盒限制：
- 按 `~/.hwf/PROTOCOL.md` 红线 6 与门槛 3 自动切入降级闭环：真实接口契约核对 + 定向单测模拟响应 + 报告如实披露未覆盖生产分支；
- 涉及前端交互时，在真实浏览器挂载同版本已审组件夹具补录 `.mp4` 并注明模拟边界；
- 不发 `todo` 向用户重复索要新沙盒窗口或真卡。

## 6. 阻塞与自理分界

- **先自理再报阻塞**：浏览器空间、登录、遮罩弹窗、端口占用、找入口、造测试数据优先查 `howto.md` 并换思路解决，确实无法推进时附现场证据与已试办法报阻塞；部分验收点受阻时逐点标阻塞，继续其余可测项。
- **直接停下回报**：代码缺陷、账号/积分/权限不足、后端未部署或接口报未部署、测试工具本身不可用。预检核心前置不成立时，不跑验收点，先清理后以「阻塞」回报。

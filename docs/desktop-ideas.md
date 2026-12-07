# 多桌面客户端演进思路（未实现）

> 状态：**设计思路，尚未实现**。
> 当前 `team-up` 已原生运行在 **Herdr Desktop（`Herdr.app` + `herdr-core` / `hc`）** 上（见 [Herdr 团队模式](team-mode.md)）。本文探讨的是：**不依赖 Herdr**，让习惯直接使用 **Claude Code 桌面版** 或 **Codex App** 的同事也能复用同一套交付规矩与 GitLab 进度层的演进方向。

## 先说人话

**遇到的问题**：`team-up` 目前依赖 Herdr Desktop + `herdr-core` 来统一编排不同厂家的命令行 Agent。但不少同事平时直接用 Claude Code 桌面版或 Codex App，不想额外装一套 Herdr 环境。

**打算怎么解决**：把整套工作流拆成三层——**规矩层**（谁都能装）、**进度层**（全部写在 GitLab）、**执行层**（Herdr Desktop / Claude Code 桌面版 / Codex App 各用各的）。非 Herdr 桌面用户用各自客户端自带的「子代理」组小团队，用客户端自带的「定时任务」替代 `gitlab-inbox.py`。

**为什么这样做**：规矩和进度不和某个具体工具绑定，大家就能跨工具接手——你用 Claude 写方案、同事用 Codex 评审，靠 GitLab issue 和统一交卷门槛无缝交接。

## 三层拆分

```mermaid
flowchart TB
  subgraph 规矩层["规矩层：一份 team-up Skill，所有人装"]
    R1[六条铁律红线] --- R2[四道交卷硬门槛] --- R3[issue/标签/上线清单]
  end
  subgraph 进度层["进度层：全部写在 GitLab"]
    P1[10 标签体系] --- P2[根 issue 进度勾选] --- P3[当前阶段/下一步/等谁]
  end
  subgraph 执行层["执行层：各用各的"]
    X1[Herdr Desktop + hc（已落地）]
    X2[Claude Code 桌面版（待探索）]
    X3[Codex App（待探索）]
  end
  规矩层 --> 执行层
  执行层 <--> 进度层
```

| 层 | 内容 | 当前状态 |
| --- | --- | --- |
| 规矩层 | [`PROTOCOL.md`](../PROTOCOL.md) 中与工具无关的部分：入口分流、六条铁律红线、四道交卷硬门槛、角色分工、10 标签与上线清单规范 | 已收口为单页核心协议，但第 4 节「运行底座速查」仍绑定 `hc` 与本地脚本，需按需拆出通用规矩与适配层 |
| 角色单一配置源 | [`roles.yaml`](../roles.yaml) + 本机 `roles.local.yaml` 与 `scripts/role_config.py` | **已落地**；当前服务于 Herdr Desktop，未来只需扩展生成器同时导出 `.claude/agents/*.md` 与 `.codex/agents/*.toml` |
| 进度层 | 10 标签体系、根 issue 进度勾选、上线清单、待定清单、`备忘` 轻单 | 大部分已在 GitLab；「当前阶段 / 下一步 / 等谁处理」仍主要维护在本机 `STATE.md`，迁入根 issue 即可跨端共享 |
| 执行层 | 调度者与成员会话编排 | 已原生落地 Herdr Desktop + `hc`；Claude Code 桌面版与 Codex App 适配尚未实现 |

## 思路一：在单个桌面客户端里组小团队

Claude Code 与 Codex 都支持原生「子代理」，且支持按角色指定模型：

| 工具 | 角色定义位置 | 可配置项 |
| --- | --- | --- |
| Claude Code（CLI / 桌面版） | `.claude/agents/<角色>.md`（项目）或 `~/.claude/agents/`（个人） | `model`（opus / sonnet / haiku / 完整模型名）等 |
| Codex（CLI / App） | `.codex/agents/<角色>.toml`（项目）或 `~/.codex/agents/`（个人） | `model`、`model_reasoning_effort`、沙箱权限等 |

做法：主会话当调度者，读 `team-up` Skill 按四道硬门槛推进；需要分析、开发、评审、测试时派对应角色子代理。角色定义继续以根目录 [`roles.yaml`](../roles.yaml) 为唯一来源，用 `role_config.py` 生成不同客户端的代理配置文件，避免多份配置越改越漂移。

和 Herdr Desktop 相比的取舍：
- 单个客户端内只能用自家模型，「`agy`/`Claude` 架构把关 + `Codex` 开发 + 独立评审」的跨厂家混搭需要借助思路二；
- 子代理不能再派子代理，且跑完即销毁，不如 Herdr Desktop 侧边栏子代理支持中途 Peek、保持后台与跨工具协作；
- 同厂家模型容易「自己评自己」，弥补办法：评审一律交给不带开发上下文的独立子代理，且验收清单与合 `main` 两端必须由人把关。

## 思路二：通过 CLI 混用不同厂家模型

让特定角色（如外部代码评审）在后台调用另一家的命令行工具。例如在 Claude Code 桌面版中，评审角色执行：

```sh
codex exec -m <GPT 模型> "按 team-up 规矩评审这个 MR：<链接>，只输出问题清单和结论"
```

反过来在 Codex 中调用：

```sh
claude -p --model <Claude 模型> "……"
```

前提是本机安装了对方命令行并放行执行权限。这样不用 Herdr 也能保留「跨模型互相挑刺」。

## 思路三：用桌面客户端定时任务替代收件箱

两家桌面端都内置了定时任务能力，可每 5–10 分钟轮询一次 GitLab：

| 对比项 | Claude Code 桌面版 | Codex App |
| --- | --- | --- |
| 功能名 | 定时任务（Schedule / Routines） | Automations |
| 运行方式 | App 打开时按计划新开会话 | 到点运行，有发现进 Triage 收件箱，无发现自动归档 |
| 上下文 | 每次全新 | 可选接着原线程保留上下文 |
| 工作目录 | 本地项目 | 本地项目或新 worktree |
| 前提 | App 打开、电脑未休眠 | 同左 |

```mermaid
sequenceDiagram
  participant 你 as 你（GitLab）
  participant 定时 as 桌面端定时任务
  participant 脚本 as 轻量检查脚本
  participant AI as Agent 会话
  loop 每 5～10 分钟
    定时->>脚本: 有新活吗？
    脚本-->>定时: 没有 → 直接结束
  end
  你->>你: 指派给自己 + 打开关标签<br/>或评论 /agent …
  定时->>脚本: 有新活吗？
  脚本-->>定时: 有：issue #123 / 新评论
  定时->>AI: 读根 issue 的「当前阶段/下一步」接着干
  AI->>你: 结果写回 issue 评论（带机器人标记）
```

落地前需要补齐的三件事：
1. **进度全量上 GitLab**：定时任务经常是全新会话，必须从根 issue 正文顶部读到「当前阶段 / 下一步 / 等谁处理」才能接续。
2. **区分人和 Agent**：桌面端通常复用本人 GitLab 账号，需约定明确触发标记（例如评论以 `/agent` 开头触发，Agent 回复带固定标记供脚本跳过防自循环）。
3. **先轻脚本后大模型**：第一步先跑极轻的 `glab` 检查脚本（水位记本机），没活直接退出，有活才唤醒模型。

固有局限：无法把新评论实时注入正在运行中的会话，响应延迟比常驻 `gitlab-inbox.py` 慢几分钟。

## 思路四（远期）：在 GitLab CI/CD 流水线运行

不依赖个人电脑时，可在服务端流水线中触发（例如 [Claude Code GitLab CI/CD](https://code.claude.com/docs/en/gitlab-ci-cd) 或在 Runner 中调用 `codex exec`）。但在容器内难以起完整本地服务和真机浏览器录屏，更适合小修复、方案初稿与代码评审，不适合替代完整的端到端交付。

## 建议的后续落地顺序

1. 将 [`PROTOCOL.md`](../PROTOCOL.md) 拆分为工具无关的规矩内核与运行时适配层（`Herdr Desktop` / `Claude` / `Codex`）。
2. 扩展 `scripts/role_config.py`，从 [`roles.yaml`](../roles.yaml) 一键导出 `.claude/agents/*.md` 与 `.codex/agents/*.toml`。
3. 把 `STATE.md` 中的「当前阶段 / 下一步 / 等谁处理」同步写进根 issue 顶部维护区，供跨工具无损接续。
4. 补齐桌面端轻量轮询检查脚本与定时任务模板，找非 Herdr 用户拿小需求试跑验证。

## 参考资料

- [Claude Code 桌面版定时任务](https://code.claude.com/docs/en/desktop-scheduled-tasks)
- [Codex App Automations](https://developers.openai.com/codex/app/automations)
- [Codex 子代理](https://developers.openai.com/codex/subagents)
- [Claude Code GitLab CI/CD](https://code.claude.com/docs/en/gitlab-ci-cd)

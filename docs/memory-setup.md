# 共用记忆系统接入与维护指南

> 适合谁：希望把「用户偏好、历史踩坑、架构取舍」沉淀下来让 `team-up` 里的多个 AI Agent 共享，并在周期复盘中自动做健康度体检与代码锚点自愈的个人或团队。
> 本能力为**可选配套**：不接记忆库时 `team-up` 照常完整运行；接好之后即自动融入交付、复盘与自愈闭环。

## 先说人话

**遇到的问题**：`team-up` 会为每个 GitLab issue 开独立的调度者会话，并跨多个工具/模型派活（`agy`、`codex`、`omp`、`pi`、`claude` 等）。如果各自没有长期记忆，你纠正过的习惯、项目踩过的暗坑、团队拍板过的取舍，换个需求或换个工具又得重新说一遍。

**怎么解决**：建一个所有 Agent 共用的纯文本 Markdown 私有 Git 仓库，统一放在本机 `~/.agents/memory/`（可通过环境变量 `AGENTS_MEMORY_ROOT` 改路径）：
- **`_global/`**：跨项目通用经验（个人偏好、通用工具坑等），任何仓库启动都会叠加注入；
- **`<项目>/`**：单仓库专属记忆（按规范仓库名归档，同一项目的不同 worktree 自动共享同一份）；
- **Git 托管 + 零黑盒**：纯文本可审查、多台电脑可同步、改错可回滚，不依赖任何云端黑盒记忆服务。

**为什么和 `team-up` 解耦又联动**：记忆系统本身独立于 `team-up`，单人日常对话也能用；接入后，`team-up` 会自动保护自动化成员不被记忆检查打断，并在每周复盘里帮你盯住记忆库有没有变脏、过时或失效。

```text
~/.agents/memory/（私有 Git 仓）
  ├─ 启动注入 ──▶ 各 Agent（Antigravity / Codex / Claude Code / omp / Pi）
  ├─ 飞书秘书 ──▶ secretary_agent.py 直接查/读/写/删记忆，自动校验、同步与撤回回滚
  ├─ 静默保护 ──▶ team-up 启动团队成员与后台服务时自动注入 AGENTS_MEMORY_QUIET=1
  ├─ 周期体检 ──▶ retrospect.py 每周二/五评估结构、锚点、膨胀与任务引用率
  └─ 自动自愈 ──▶ self-improve.py heal-memory 追踪代码改名并修复失效 anchors
```

## 与 `team-up` 的 5 处联动

1. **自动化会话静默保护（开箱自动生效）**
   - 记忆系统的「回合结束防漏记检查」与「定期整理提醒」只适合真人在对话的场景，放到全自动交付子代理里会打断正常交卷。
   - `team-up` 在启动所有 Herdr 团队成员（`scripts/herdr_runtime.py` 的 `TEAM_TERMINAL_ENV`）及无头后台服务（`scripts/role_config.py` 的 `HEADLESS_QUIET_ENV`）时，都会**自动注入环境变量 `AGENTS_MEMORY_QUIET=1`**（且 Codex 角色默认带 `--no-daemon`，确保 Hook 能继承该变量）。
   - 效果：成员照常收到记忆索引、照常可以查阅和写入记忆，但不会在汇报收尾时被记忆检查钩子拦住。

2. **交付过程中的经验沉淀（`PROTOCOL.md`）**
   - 当调度者或成员在交付中收到用户纠正、明确偏好、关键方案取舍或跨会话避坑根因时，写入 `~/.agents/memory/<项目>/`，并用 `memory-sync.py` 体检、提交并推送到私有记忆仓——单个业务仓库的局部教训留在记忆库或业务仓 `AGENTS.md`，不污染全局 `PROTOCOL.md`。
   - 一旦某条经验正式升格写入了规则文件、`AGENTS.md`、`PROTOCOL.md` 或 `SKILL.md`，应删掉对应记忆条目，保持单一出处。

3. **周期复盘自动体检（`scripts/retrospect.py`）**
   - 每周二、周五 12:00 的周期复盘会自动扫描 `~/.agents/memory/`（或 `AGENTS_MEMORY_ROOT`），在交互式复盘报告 `~/.hwf/state/retrospect-latest.html` 里给出「共用记忆库有效性」专项体检：
     - **结构健康**：索引 `MEMORY.md` 与磁盘 `.md` 文件是否 1:1 匹配、有无重复索引、是否超过 200 行、frontmatter 必填字段与作者名是否规范；
     - **体量与膨胀**：单条正文建议 ≤ 2 KB（>3 KB 记膨胀、>6 KB 判结构错误）；数量上限 `_global` ≤ 15 条（≥13 预警）、单项目 ≤ 60 条（≥50 预警）；
     - **代码锚点与内链**：核对条目 `anchors` 指向的源码文件在业务仓是否仍存在，以及 `[[wikilink]]` 是否断链；
     - **维护活性与实际引用**：超过 30 天未核对的 `project`/`reference` 条目、距上次 `dream` 整理的间隔（建议 ≤14 天）、本周期交付任务的记忆引用率，以及已接入 `team-up` 但尚未建记忆目录的仓库列表。

4. **失效代码锚点确定性自愈（`scripts/self-improve.py heal-memory`）**
   - 业务仓重构导致文件改名或移动、记忆条目里的 `anchors` 标红时，运行 `heal-memory` 会通过 `git log` 追踪唯一新路径并自动回写 frontmatter，写完自动跑 `memory-lint.py` 校验。

5. **飞书秘书直接读写长期记忆（`scripts/hwf_core/memory.py` + `scripts/secretary_agent.py`）**
   - 在飞书私聊或群 `@机器人` 直接说「记住……」「查一下之前记过的……」「删掉某条记忆」，秘书通过受控原子工具（`list_memory` / `read_memory` / `save_memory` / `delete_memory`）维护条目与 `MEMORY.md` 索引，写后自动跑 `memory-lint.py`（失败回滚）与 `memory-sync.py --path` 推送，并接入飞书 3 分钟消息撤回自动回滚。
   - **未接入零侵入**：使用环境未配置 `~/.agents/memory/`（或 `AGENTS_MEMORY_ROOT` 目录不可用）时，直接返回「当前环境未接入可用的长期记忆系统」，不会报错或误建 GitLab 任务单。

## 从零搭建与接入步骤（约 10 分钟）

> **隐私红线**：你的记忆库会记录个人习惯、项目结构与踩坑细节，**必须存放在自己的私有 Git 仓库**（如内网 GitLab 或私有仓库），切勿把包含业务或个人记忆的目录推送到公开仓库。

### 方式 A：基于公开记忆框架首次搭建（推荐）

公开框架仓 `https://github.com/pjhpeter/memory` 提供了开箱即用的脚本（启动注入 `memory-context.py`、防漏记检查 `memory-write-check.py`、静态体检 `memory-lint.py`、并发安全同步 `memory-sync.py`、定时整理技能 `memory-dream` 与 `memory-promotion`），不含任何个人或项目数据。

1. 在你自己的内网 GitLab（或其他私有 Git 托管平台）新建一个**空的私有仓库**，记为 `<你的私有记忆仓地址>`。
2. 拉取框架到本机 `~/.agents/memory`，把 `origin` 改为你的私有仓库并推送初始化骨架：
   ```sh
   git clone https://github.com/pjhpeter/memory.git ~/.agents/memory
   cd ~/.agents/memory
   git remote set-url origin <你的私有记忆仓地址>
   git push -u origin main
   ```
3. 安装配套 skill（将 `memory-dream`、`memory-promotion` 软链到各 Agent 技能目录）：
   ```sh
   sh ~/.agents/memory/install.sh
   ```
4. 建好跨项目目录与首批索引后，跑一次静态体检确认环境正常：
   ```sh
   mkdir -p ~/.agents/memory/_global
   printf '# Global Memory\n' > ~/.agents/memory/_global/MEMORY.md
   python3 ~/.agents/memory/memory-lint.py
   ```

### 方式 B：新电脑 / 同事接入已有私有记忆仓

如果个人换新电脑或团队共享同一份私有记忆仓，直接克隆并安装即可：

```sh
git clone <你的私有记忆仓地址> ~/.agents/memory
sh ~/.agents/memory/install.sh
python3 ~/.agents/memory/memory-lint.py
```

### 方式 C：把记忆注入挂接到各 Agent

不同 Agent 的 Hook / 扩展挂载点如下（具体 JSON / TS 片段详见框架仓 `~/.agents/memory/README.md`）：

| Agent | 启动时注入（SessionStart） | 回合结束检查（Stop） |
| --- | --- | --- |
| Antigravity (`agy`) | `~/.gemini/config/hooks.json` 调用 `memory-context.py antigravity-session-start` | 调用 `memory-write-check.py antigravity-stop` |
| Codex | `~/.codex/hooks.json` 调用 `memory-context.py codex-session-start`（需在 `/hooks` 信任） | 调用 `memory-write-check.py codex-stop` |
| Claude Code | `~/.claude/settings.json` 调用 `memory-context.py claude-session-start` | 调用 `memory-write-check.py claude-stop` |
| omp | `~/.omp/agent/extensions/shared-memory-context.ts` | 同扩展 `session_stop` 调用 `memory-write-check.py omp` |
| Pi | `~/.pi/agent/extensions/shared-memory-context.ts` | 同扩展 `agent_before_settle` 调用 `memory-write-check.py pi` |
| Factory Droid | `~/.factory/settings.json` 调用 `memory-context.py factory-session-start` | 调用 `memory-write-check.py factory-stop` |

> **提示**：全部 Hook 脚本内置容错，异常静默退出码 0，不会卡住任何 Agent 启动。所有自动调度会话已由 `team-up` 自动设置 `AGENTS_MEMORY_QUIET=1`，无需额外配置。

### 最小目录与条目格式约定（用于兼容自建记忆库）

即使不采用上面的框架仓、选择自建极简目录，只要满足以下目录与 frontmatter 规范，`team-up` 的周期复盘体检与 `heal-memory` 锚点自愈即可自动识别并生效：

```text
~/.agents/memory/                  # 可用环境变量 AGENTS_MEMORY_ROOT 覆盖
├── _global/
│   ├── MEMORY.md                  # 跨项目索引（每行 - [标题](文件.md) — 一句话说明）
│   └── <topic>.md
└── <仓库名>/                      # 与 ~/code/<仓库名> 或 GitLab 仓尾名一致
    ├── MEMORY.md                  # 该仓库索引（≤200 行，建议 ≤60 条）
    └── <topic>.md
```

单条笔记 frontmatter 约定：

```markdown
---
name: short-kebab-title
description: 一句话说清结论与适用场景
metadata:
  type: feedback            # 仅限 user / feedback / project / reference
  created_by: codex         # 规范工具名（antigravity / codex / claude / omp / pi / factory），禁写缩写 agy
  updated_by: antigravity
  anchors:                  # 可选：绑定的业务仓相对路径，便于体检与自愈
    - scripts/example.py
---

精简正文（建议 ≤ 2 KB，日期写绝对日期）。
```

## 日常常用命令速查

```sh
# 1. 零 Token 静态体检（写完记忆随时跑）
python3 ~/.agents/memory/memory-lint.py

# 2. 并发安全提交并推送（加锁执行 lint → commit → pull --rebase → push）
python3 ~/.agents/memory/memory-sync.py -m "docs(memory): 记录某避坑根因"

# 3. 预览并自动修复因业务仓文件改名导致的失效 anchors
python3 ~/.hwf/scripts/self-improve.py heal-memory
python3 ~/.hwf/scripts/self-improve.py heal-memory --apply

# 4. 如果记忆库不在默认路径或代码仓不在 ~/code 下，可显式指定目录
AGENTS_MEMORY_ROOT=~/my-memory python3 ~/.hwf/scripts/retrospect.py run --days 3.5 --no-notify --open
python3 ~/.hwf/scripts/self-improve.py heal-memory --memory-root ~/my-memory --code-root ~/workspace --apply
```

## 常见问题排查

- **没有建 `~/.agents/memory/` 会报错吗？**
  不会。`retrospect.py` 会将记忆健康度标记为 `available=false` 并安静跳过，飞书秘书在被要求读写长期记忆时会直接回复「当前环境未接入可用的长期记忆系统」，不影响交付与复盘。
- **团队里只有我自己配了记忆库，会影响其他人吗？**
  不会。记忆库只存在本机 `~/.agents/memory/`，由你自己的私有仓同步；团队其他人未配置时零影响。
- **成员在交付结束时反复被记忆检查钩子拦住怎么办？**
  检查该工具的 Hook 是否能读到 `team-up` 注入的 `AGENTS_MEMORY_QUIET=1`；若是 Codex，确认 `roles.yaml` / `roles.local.yaml` 启动参数包含 `--no-daemon`（默认已配置），避免钩子跑在共享后台 daemon 里丢失会话环境变量。
- **复盘报告里提示「记忆锚点失效」怎么最快修？**
  先跑 `python3 ~/.hwf/scripts/self-improve.py heal-memory` 预览可自动追回的路径，确认无误后加 `--apply` 写回并用 `memory-sync.py` 提交推送；无法自动定位的条目说明对应文件已删除或大幅拆分，人工核对后更新或删掉该记忆即可。

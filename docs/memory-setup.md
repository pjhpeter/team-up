# 共用记忆系统接入与维护指南

> 适合谁：希望让团队多人自动共享各业务仓的「历史踩坑、架构取舍、外部约束」，同时把个人习惯与本机偏好严格隔离在本地的个人或团队。
> 本能力为**可选配套**：未建团队仓也未接个人库时 `team-up` 照常完整运行；接入后即自动融入交付、秘书、复盘与自愈闭环。

## 先说人话

**遇到的问题**：`team-up` 会为每个 GitLab issue 开独立调度者会话，并跨多个工具/模型派活；团队多人一起用 `team-up` 时，如果记忆只留在各人电脑上，或把个人画像也同步进同一个仓库，就会出现「别人看不到新记忆」或「把个人偏好串给同事」的问题。

**怎么解决**：把记忆拆成**物理隔离的两层**，均为纯文本 Markdown + Git，零云端黑盒：
- **团队项目层（`~/.agents/team-memory/<项目>/`，可用 `AGENTS_TEAM_MEMORY_ROOT` 覆盖）**：
  - 绑定内网 GitLab 私有共享仓（如与 `team-up` 同组的 `team-memory.git`），**只同步项目层记忆**（`<项目>/MEMORY.md` 与 `<项目>/*.md`）；
  - 严禁包含 `_global/`、严禁同步 GitHub（`.gitignore` + 代码白名单双重硬拦截）；
  - 由 `scripts/team_memory_sync.py` 自动接入、后台每 5 分钟双向同步，内置三方语义合并与 `MEMORY.md` 索引重建，多人并发新增 0 冲突。
- **个人层（`~/.agents/memory/`，可用 `AGENTS_MEMORY_ROOT` 覆盖，完全可选）**：
  - 存放个人跨项目偏好（`_global/`）、非共享个人/开源项目，以及各 Agent 启动注入框架脚本；
  - 仅个人使用，绝不推送到团队仓。

```text
~/.agents/team-memory/（内网 GitLab 团队共享仓：仅项目层 <项目>/）
  ├─ 自动接入 ──▶ install.sh 探测同组 team-memory.git 自动绑定（GitHub 克隆自动跳过）
  ├─ 后台同步 ──▶ gitlab-inbox.py 每 5 分钟自动拉推 + 三方语义合并（MEMORY.md 0 冲突）
  ├─ 即时拉取 ──▶ 启动调度者 / 飞书秘书查写 / 周期复盘前按冷却自动快拉最新
  ├─ 飞书秘书 ──▶ secretary_agent.py 项目记忆直写团队仓并推送（3 分钟撤回自动回滚）
  └─ 体检自愈 ──▶ retrospect.py 联合体检 + self-improve.py heal-memory 自动修锚点

~/.agents/memory/（可选个人私有仓：_global/ + 个人项目 + Agent Hook 框架）
  ├─ 启动注入 ──▶ memory-context.py 自动叠加「团队项目层 + 个人 _global/」
  └─ 静默保护 ──▶ team-up 启动团队成员与后台服务时自动注入 AGENTS_MEMORY_QUIET=1
```

## 与 `team-up` 的 6 处联动

1. **团队项目记忆零配置自动接入与定时同步（`scripts/team_memory_sync.py`）**
   - 团队管理员只需在与 `team-up` 同组的私有 GitLab 下建一个空白仓库 `team-memory`（`internal` 或同组成员可读写）。
   - 其他同事安装或自动升级 `team-up` 跑 `sh ~/.hwf/install.sh` 时，自动推导并绑定同组 `team-memory.git` 至 `~/.agents/team-memory/`。
   - 常驻 `scripts/gitlab-inbox.py` 每 5 分钟后台执行安全拉取并补推合法本地改动；启动调度者、飞书秘书查/写记忆、周期复盘前按冷却快速拉取。
   - **多人并发合并规则**：不同条目天然并存且尊重远端删除（绝不复活已删旧条目）；`MEMORY.md` 按存活条目自动重建合并（多人并发新增 0 冲突）；极少数两人同时修改同一条目同一行时，先跑 `git merge-file` 自动行级合并，真有同行冲突保留远端并将本地改动另存为合规 `--conflict-<date>-<hash>.md` 副本，永不卡死同步。

2. **没装个人记忆库也能开箱读取（`scripts/start-scheduler.py`）**
   - 即使同事电脑上完全没有安装 `~/.agents/memory/` 和各 Agent Hook，调度者启动时也会先快拉最新团队项目记忆，并自动把当前项目的 `~/.agents/team-memory/<项目>/MEMORY.md` 索引带入启动上下文；已装个人记忆 Hook 时自动避免重复注入。
   - `omp` 与 `agy` 调度者守卫同时放行 `~/.agents/team-memory/` 与 `~/.agents/memory/`。

3. **自动化会话静默保护（开箱自动生效）**
   - `team-up` 在启动所有 Herdr 团队成员（`scripts/herdr_runtime.py`）及无头后台服务（`scripts/role_config.py`）时，自动注入 `AGENTS_MEMORY_QUIET=1`（Codex 角色默认带 `--no-daemon`），照常读取索引但不被回合末防漏记检查打断。

4. **飞书秘书双层路由读写（`scripts/hwf_core/memory.py` + `scripts/secretary_agent.py`）**
   - 飞书私聊或群 `@机器人` 说「记住……」「查一下之前记过的……」「删掉某条记忆」时：
     - 业务项目记忆自动读写 `~/.agents/team-memory/<项目>/`，写后自动执行内建静态体检并通过 `team_memory_sync.py` 立刻推送给全员；
     - `_global` 永远只写本机个人仓 `~/.agents/memory/_global/`（若本机只接了团队仓而未接个人仓，会明确提示改存到具体项目）；
     - 支持 3 分钟内飞书消息撤回自动回滚并同步远端；团队仓与个人仓均未接入时返回未接入提示，绝不误建任务单。

5. **周期复盘双层联合体检（`scripts/retrospect.py`）**
   - 每周二、周五 12:00 复盘前先拉取最新团队项目记忆，再联合扫描团队项目层与个人层，产出结构健康、体积膨胀、失效代码锚点、内链断链、陈旧条目与任务引用率报告。

6. **双层失效代码锚点自愈（`scripts/self-improve.py heal-memory`）**
   - 业务仓重构改名后，默认同时扫描修复 `~/.agents/team-memory/` 与 `~/.agents/memory/` 的失效 `anchors`，写完自动校验。

## 搭建与接入步骤

> **隐私红线**：团队项目记忆与个人记忆都包含业务与习惯信息，**必须存放在内网私有 GitLab 或个人私有仓库**，严禁推送到公开 GitHub。

### 场景 1：团队管理员首次启用多人项目记忆同步（2 分钟）

1. 在内网 GitLab 与 `team-up` 同一群组下新建空白仓 `team-memory`（如 `git@<gitlab-host>:<group>/team-memory.git`，设为 `internal` 或授团队成员读写权限）。
2. 在本机执行一次初始化（若本机 `~/.agents/team-memory/` 已有项目目录会自动校验并推送）：
   ```sh
   python3 ~/.hwf/scripts/team_memory_sync.py init git@<gitlab-host>:<group>/team-memory.git
   python3 ~/.hwf/scripts/team_memory_sync.py status
   ```
3. 其他团队成员**无需任何手动配置**：下次安装或自动升级 `team-up`（跑 `sh ~/.hwf/install.sh`）即自动接入并开启后台每 5 分钟同步。

### 场景 2：可选接入个人记忆库 + 各 Agent 启动 Hook（约 10 分钟）

如果希望在日常终端直接开任意 Agent（不走 `team-up`）时也自动叠加注入「团队项目记忆 + 个人 `_global/`」，可基于公开框架仓 `https://github.com/pjhpeter/memory` 建个人私有仓：

1. 在自己的私有仓库新建空仓 `<你的个人私有记忆仓地址>`：
   ```sh
   git clone https://github.com/pjhpeter/memory.git ~/.agents/memory
   cd ~/.agents/memory
   git remote set-url origin <你的个人私有记忆仓地址>
   git push -u origin main
   sh ~/.agents/memory/install.sh
   ```
2. 建好个人跨项目目录并体检：
   ```sh
   mkdir -p ~/.agents/memory/_global
   printf '# Global Memory\n' > ~/.agents/memory/_global/MEMORY.md
   python3 ~/.agents/memory/memory-lint.py
   ```
3. 按框架仓 `~/.agents/memory/README.md` 把 `memory-context.py` / `memory-write-check.py` 挂接到所用 Agent（Antigravity / Codex / Claude Code / omp / Pi / Factory Droid）：
   - 当 `~/.agents/team-memory/` 存在时，`memory-context.py` 会自动按仓库 `origin` 域名把同内网项目路由到 `~/.agents/team-memory/<项目>/`，把 `_global/` 与 GitHub/纯本地项目留在 `~/.agents/memory/`；
   - 运行 `python3 ~/.agents/memory/memory-sync.py -m "说明"` 会自动把团队项目改动交给 `team_memory_sync.py` 推送，把个人层改动推到个人仓。

### 最小目录与条目格式约定

```text
~/.agents/team-memory/             # 团队共享项目层（可用 AGENTS_TEAM_MEMORY_ROOT 覆盖）
└── <仓库名>/                      # 与 GitLab 仓尾名一致（严禁 _global/）
    ├── MEMORY.md                  # 索引（≤200 行，建议 ≤60 条）
    └── <topic>.md

~/.agents/memory/                  # 可选个人层（可用 AGENTS_MEMORY_ROOT 覆盖）
├── _global/
│   ├── MEMORY.md                  # 个人跨项目索引（严控 ≤15 条）
│   └── <topic>.md
└── <个人或开源仓库名>/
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
# 1. 查看团队项目记忆同步状态 / 手动拉取 / 手动推送
python3 ~/.hwf/scripts/team_memory_sync.py status
python3 ~/.hwf/scripts/team_memory_sync.py pull
python3 ~/.hwf/scripts/team_memory_sync.py push -m "docs(<项目>): 记录某避坑根因"

# 2. 双层静态体检（同时检查团队项目层与个人层）
python3 ~/.agents/memory/memory-lint.py

# 3. 个人+团队一体化同步（自动路由团队仓与个人仓）
python3 ~/.agents/memory/memory-sync.py -m "docs(<项目>): 记录某避坑根因"

# 4. 预览并自动修复失效代码锚点（默认同时扫描团队层与个人层）
python3 ~/.hwf/scripts/self-improve.py heal-memory
python3 ~/.hwf/scripts/self-improve.py heal-memory --apply
```

## 常见问题排查

- **没有建 `team-memory` 仓也没有 `~/.agents/memory/` 会报错吗？**
  不会。`install.sh` 探测不到同组 `team-memory` 仓时静默跳过，`retrospect.py` 与飞书秘书会按未接入处理，不影响交付。
- **我的个人 `_global/` 会被同步给同事吗？**
  不会。`_global/` 只存在个人目录 `~/.agents/memory/_global/`，团队同步器在 `.gitignore`、代码白名单和体检三层都硬拦截 `_global/`。
- **两个人同时往同一项目新增记忆会冲突吗？**
  不会。不同 `.md` 条目自动并存，`MEMORY.md` 索引按存活条目重建合并；极少数两人同时修改同一条目同一行时，保留远端版并将本地改动另存为 `--conflict-*.md` 副本待人工合并，不阻断同步。
- **团队成员如何查看同步是否正常？**
  运行 `python3 ~/.hwf/scripts/team_memory_sync.py status` 可见远端地址、当前提交、已同步项目列表、最近拉推时间及报错（如有）。

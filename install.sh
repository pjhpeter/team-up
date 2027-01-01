#!/bin/sh
# 把本仓库装成本机的 Herdr 交付流程（默认首次安装自动锁定最新正式发版 tag）。可重复运行。
#   git clone git@git.bootingai.net:ai-hub/skills/workflow/team-up.git ~/.hwf
#   sh ~/.hwf/install.sh
set -eu
HWF="$HOME/.hwf"
here=$(cd "$(dirname "$0")" && pwd)
[ "$here" = "$HWF" ] || { echo "本仓库必须克隆在 $HWF（协议和脚本按这个路径找文件），现在在 $here"; exit 1; }

mkdir -p "$HWF/state"

# 0. 首次安装默认锁定最新正式发版 tag（跳过更新器重跑、显式指定 main 通道或已有部署历史的机器）
if [ "${HWF_FROM_UPDATER:-0}" != "1" ] && [ "${HWF_KEEP_CURRENT_REF:-0}" != "1" ] \
   && [ -d "$HWF/.git" ] && [ ! -f "$HWF/state/deploy-history.jsonl" ] \
   && [ -z "$(git -C "$HWF" status --porcelain --untracked-files=no 2>/dev/null || true)" ]; then
  pin_info=$(python3 - "$HWF" <<'PY' 2>/dev/null || true
import json, sys
from pathlib import Path
hwf = Path(sys.argv[1])
sys.path.insert(0, str(hwf / "scripts"))
from hwf_core.version import pick_latest_semver_tag
from hwf_core.proc import git
channel = "tag"
for name in ("gitlab-inbox.config.json", "gitlab-inbox.local.json"):
    p = hwf / name
    if p.is_file():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            ch = str((d.get("auto_update") or {}).get("channel") or "").strip().lower()
            if ch in ("tag", "main"):
                channel = ch
        except Exception:
            pass
if channel != "tag":
    sys.exit(0)
tag = pick_latest_semver_tag(hwf)
if not tag:
    sys.exit(0)
head = (git(hwf, "rev-parse", "HEAD").stdout or "").strip()
tsha = (git(hwf, "rev-parse", f"{tag}^{{commit}}").stdout or "").strip()
br = (git(hwf, "symbolic-ref", "--quiet", "--short", "HEAD").stdout or "").strip()
if not tsha:
    sys.exit(0)
if head != tsha:
    print(f"switch:{tag}")
elif br:
    print(f"detach:{tag}")
PY
  )
  case "$pin_info" in
    switch:*)
      target_tag=${pin_info#switch:}
      echo "[已锁定] 首次安装自动切换至最新正式发版 tag：${target_tag}"
      git -C "$HWF" checkout --quiet --detach "$target_tag"
      HWF_FROM_UPDATER=1 exec sh "$HWF/install.sh"
      ;;
    detach:*)
      target_tag=${pin_info#detach:}
      git -C "$HWF" checkout --quiet --detach "$target_tag"
      echo "[已锁定] 首次安装已绑定正式发版 tag：${target_tag}"
      ;;
  esac
fi

# 1. 收件箱：共用配置 gitlab-inbox.config.json 已入库；本机只需 gitlab-inbox.local.json 写仓库路径
if [ ! -f "$HWF/gitlab-inbox.local.json" ]; then
  printf '{\n  "projects": {}\n}\n' > "$HWF/gitlab-inbox.local.json"
  echo "[已新建] gitlab-inbox.local.json：对每个仓库跑 init-project.py --apply 会自动填上本机路径"
else
  echo "[已有]   gitlab-inbox.local.json"
fi

# 2. 角色本机覆盖模板与 Herdr 插件配置：roles.local.yaml 不入库，只写你想改的角色
if [ ! -f "$HWF/roles.local.yaml" ]; then
  cat <<'EOF' > "$HWF/roles.local.yaml"
# 本机个人角色覆盖配置（不入库，不会随 git 推送到远端）。
# 只需写你想覆盖的角色，未写的角色自动继承 ~/.hwf/roles.yaml：
#   - 换 tool（例如 codex -> droid）时整条角色替换，避免旧工具专属参数串入；
#   - 没换 tool 或省略 tool 时仅覆盖你写的字段（例如单改 thinking 或 model）。
# 10 个交付成员与 4 个后台服务改完免重启自动生效；改动 scheduler 后运行一次：
#   python3 ~/.hwf/scripts/role_config.py sync
# 查看当前生效配置与来源：
#   python3 ~/.hwf/scripts/role_config.py show
#
# team:
#   arch:
#     tool: droid
#     model: gemini-4-carbon
#     thinking: high
#   dev:
#     thinking: high
#
# services:
#   secretary:
#     thinking: low
EOF
  echo "[已新建] roles.local.yaml（本机个人覆盖模板，不入库）"
else
  echo "[已有]   roles.local.yaml"
fi

if [ -f "$HWF/roles.yaml" ] && python3 -c 'import yaml' 2>/dev/null; then
  python3 "$HWF/scripts/role_config.py" sync
fi
echo "[已就绪] 角色配置由 ~/.hwf/roles.yaml（与本机 roles.local.yaml）热读，无需旧 herdr 插件链接"

# 3. omp 扩展 + agy Hooks：调度者改 INDEX、发 issue 评论、停回合忘挂等待或弹框/私开子代理时硬拦截
ext="$HOME/.omp/agent/extensions"
if [ -d "$HOME/.omp/agent" ]; then
  mkdir -p "$ext"
  for f in "$HWF"/omp-extensions/*.ts; do
    ln -sfn "$f" "$ext/$(basename "$f")"
  done
  echo "[已链接] omp 扩展 → $HWF/omp-extensions（新开的 omp 会话生效）"
else
  echo "[注意]   没找到 ~/.omp/agent，omp 扩展未安装（调度者用 omp 时需要）"
fi

if [ -d "$HOME/.gemini" ] || command -v agy >/dev/null 2>&1; then
  python3 "$HWF/scripts/agy-scheduler-guard.py" install-hooks
  echo "[已安装] agy 调度者 Hooks → ~/.gemini/config/hooks.json（仅对 delivery-scheduler-* 生效）"
else
  echo "[注意]   未检测到 agy / ~/.gemini，跳过 agy Hooks 安装"
fi

# 4. 成员 skill：链接到所有 Agent 共用的 ~/.agents/skills；Claude Code 与 Codex/Pi 再按惯例链一层
mkdir -p "$HOME/.agents/skills"
for d in "$HWF"/skills/*/; do
  name=$(basename "$d")
  link="$HOME/.agents/skills/$name"
  if [ -e "$link" ] && [ ! -L "$link" ]; then
    echo "[注意]   $link 是已有的普通目录，没有覆盖；确认可删后重跑本脚本"
    continue
  fi
  ln -sfn "$HWF/skills/$name" "$link"
  if [ -d "$HOME/.claude/skills" ] && { [ ! -e "$HOME/.claude/skills/$name" ] || [ -L "$HOME/.claude/skills/$name" ]; }; then
    ln -sfn "../../.agents/skills/$name" "$HOME/.claude/skills/$name"
  fi
  if [ -d "$HOME/.codex" ]; then
    mkdir -p "$HOME/.codex/skills"
    if [ ! -e "$HOME/.codex/skills/$name" ] || [ -L "$HOME/.codex/skills/$name" ]; then
      ln -sfn "../../.agents/skills/$name" "$HOME/.codex/skills/$name"
    fi
  fi
  echo "[已链接] skill ${name} → $HWF/skills/$name"
done

# 5. 安装线上运行目录只读保护钩子（防止直接在 ~/.hwf 开发提交）
if [ -f "$HWF/scripts/update-runtime.py" ] && [ -d "$HWF/.git" ]; then
  python3 "$HWF/scripts/update-runtime.py" --runtime "$HWF" --install-guard
fi

# 6. 内网 GitLab 验证基座共享仓自动接入（GitHub 克隆或未建共享仓时自动静默跳过）
if [ -f "$HWF/scripts/verify-sync.py" ] && [ -d "$HWF/.git" ] && python3 -c 'import yaml' 2>/dev/null; then
  sync_res=$(python3 "$HWF/scripts/verify-sync.py" auto-init --runtime "$HWF" 2>/dev/null || true)
  case "$sync_res" in
    *'"status": "initialized"'*|*'"status":"initialized"'*)
      echo "[已接入] 验证基座内网共享仓 → $HWF/state/verify-bases" ;;
    *'"status": "already_initialized"'*|*'"status":"already_initialized"'*)
      echo "[已有]   验证基座内网共享仓 → $HWF/state/verify-bases" ;;
  esac
fi

# 7. 内网 GitLab 团队项目记忆共享仓自动接入（仅同步项目层记忆，GitHub 克隆或未建仓时静默跳过）
if [ -f "$HWF/scripts/team_memory_sync.py" ] && [ -d "$HWF/.git" ]; then
  tmem_res=$(python3 "$HWF/scripts/team_memory_sync.py" auto-init --runtime "$HWF" --json 2>/dev/null || true)
  case "$tmem_res" in
    *'"status": "initialized"'*|*'"status":"initialized"'*)
      echo "[已接入] 团队项目记忆共享仓 → ${AGENTS_TEAM_MEMORY_ROOT:-$HOME/.agents/team-memory}" ;;
    *'"status": "already_initialized"'*|*'"status":"already_initialized"'*)
      echo "[已有]   团队项目记忆共享仓 → ${AGENTS_TEAM_MEMORY_ROOT:-$HOME/.agents/team-memory}" ;;
  esac
fi

# 8. 依赖检查
python3 -c 'import yaml' 2>/dev/null && echo "[已有]   python3 + PyYAML（只有测试用到）" || echo "[注意]   测试需要 PyYAML：python3 -m pip install pyyaml"
for c in hc glab swiftc omp claude codex droid agy pi; do
  command -v "$c" >/dev/null 2>&1 && echo "[已有]   $c" || echo "[注意]   没装 $c（角色配置里用到）"
done
if command -v herdr-app >/dev/null 2>&1; then
  echo "[已有]   herdr-app（Herdr Desktop 桌面 IPC）"
else
  echo "[可选]   未装 herdr-app（使用 Alma 等直连 herdr-core 客户端时无需安装，布局自动走 hc doc.get/doc.set）"
fi
ver=$(python3 - "$HWF" <<'PY' 2>/dev/null || echo "unknown"
import sys
from pathlib import Path
hwf = Path(sys.argv[1])
sys.path.insert(0, str(hwf / "scripts"))
from hwf_core.version import runtime_version_display
print(runtime_version_display(hwf, use_cache=False))
PY
)
echo "[版本]   team-up ${ver}（默认每 15 分钟自动检查并升级至最新已过 CI 的正式 tag）"
echo "装好了。每个要接入的仓库跑一次：python3 $HWF/scripts/init-project.py <仓库路径> --apply"

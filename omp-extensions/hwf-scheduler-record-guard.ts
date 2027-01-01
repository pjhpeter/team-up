// Herdr 调度者记录守卫：~/.hwf/PROTOCOL.md 第四节及 protocol/communication.md「通知模式」的机制兜底。
//
// 问题：2026-11-15 #483 调度者手写 INDEX 行没加反引号，收件箱找不到负责人；免打扰模式下仍单独发了 4 条阶段进度评论；
// 先请用户同意合并，之后才发现本账号没有合并权限。这些规则协议里都写了，调度者照样漏。
// 做法：调度者动手改 .hwf/tmp/INDEX.md，或直接用 glab 在 issue 下发新评论时，拦下并告诉它改用 task-record.py。
// 脚本自己用子进程调 glab，不经过这里。只对登记名以 delivery-scheduler- 开头的 pane 生效。
// @ts-nocheck

import { execFile } from "node:child_process";
import os from "node:os";
import path from "node:path";

const SCHEDULER_PREFIX = "delivery-scheduler-";
const RECHECK_MS = 30_000;
const SCRIPT = "python3 ~/.hwf/scripts/task-record.py";
const INDEX_FILE = /(?:^|\/)\.hwf\/tmp\/INDEX\.md$/;
const HWF_TMP_DIR = /(?:^|\/)\.hwf\/tmp\//;
const HWF_TMP_ANY = /(?:^|\/)\.hwf\/tmp(?:\/|$)/;
const SYS_TMP_ANY = /^(?:\/private)?\/tmp(?:\/|$)|^\$\{?TMPDIR\}?(?:\/|$)/;
const GIT_VALUE_FLAGS = new Set(["-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"]);
const WORKTREE_VALUE_FLAGS = new Set(["-b", "-B", "--reason"]);
const INDEX_WRITE = /(>>?\s*["']?[^\s"'|;&]*\.hwf\/tmp\/INDEX\.md)|(\b(sed\s+-i|tee|perl\s+-[a-z]*i)\b[^|;&]*\.hwf\/tmp\/INDEX\.md)/;
const ISSUE_NOTE = /\bglab\s+issue\s+(note|comment)\b/;
const ISSUE_NOTES_API = /\bglab\s+api\b[^|;&]*\/issues\/[^/\s]+\/notes(?![\/\w])/;
const API_WRITE = /(-X|--method)[=\s]+["']?POST|\s(-f|-F|--field|--raw-field)[=\s]/i;
const BARE_WAIT = /(?:\b(?:herdr\s+agent\s+wait|hc\s+wait)\s+(?!--help)\S)|(?:\bhc\s+send\b[^\n;|&]*--wait\b)/;
const AGENT_PROMPT = /\b(?:herdr\s+agent\s+prompt|hc\s+send)\s+(?!--help)\S/;
const MAX_PROMPT_CHARS = 2500;
const WAIT_REASON = "等成员不用裸 hc wait / hc send --wait（成员断网后仍报 working，会干等数小时没人发现）。改用：python3 ~/.hwf/scripts/member-wait.py <成员> [--until …] --repo <主仓库> --task <任务标识>，用 bash async: true 后台运行；它每次最多等 10 分钟，会看屏幕判断卡住，并自动更新 issue 正文。";

function promptLengthReason(len) {
  return `单条派活命令长达 ${len} 字（上限 ${MAX_PROMPT_CHARS} 字）：万字长派活会撑爆调度者与成员上下文。请把长背景、验收清单或代码位置写进 <主仓库>/.hwf/tmp/<任务标识>/dispatch-<角色>.md，hc send 里只写本次目标、可写范围和该文件的绝对路径（见 ~/.hwf/PROTOCOL.md 第四节）。`;
}

function normalizePath(rawPath) {
  let text = String(rawPath ?? "").trim().replace(/^["']|["']$/g, "");
  if (!text) return "";
  if (text === "~" || text.startsWith("~/")) {
    text = path.join(os.homedir(), text.slice(2));
  }
  return path.posix.normalize(text.replace(/\\/g, "/"));
}

function isSchedulerWritablePath(rawPath) {
  const norm = normalizePath(rawPath);
  if (!norm) return true;
  if (HWF_TMP_DIR.test(norm)) return true;
  const homeMemory = normalizePath(path.join(os.homedir(), ".agents/memory")) + "/";
  const teamMemory = normalizePath(path.join(os.homedir(), ".agents/team-memory")) + "/";
  const tmpDir = normalizePath(os.tmpdir()).replace(/\/$/, "") + "/";
  const allowedPrefixes = ["/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/", tmpDir, homeMemory, teamMemory];
  return allowedPrefixes.some((prefix) => norm.startsWith(prefix));
}

function codeEditReason(target) {
  return `调度者禁止直接修改业务代码或仓库文件（目标：${target}，含 worktree 中的 cherry-pick/合并冲突文件）。请通过 member-start.py 派给对应研发角色（如 dev）在目标 worktree 中修改、解冲突并验证；调度者仅可写 .hwf/tmp/<任务>/ 下的派活/评论草稿、/tmp/ 临时文件或 ~/.agents/team-memory/、~/.agents/memory/ 记忆文件。`;
}

const ALLOWED_RECORD_SCRIPTS = new Set(["task-record.py", "wrapup.py"]);
const ENV_ASSIGN = /^[A-Za-z_][A-Za-z0-9_]*=/;
const PY_ARG_FLAGS = new Set(["-W", "-X", "-Q"]);

function splitShellSegments(command) {
  const segs = [];
  let cur = "", q = "", esc = false;
  for (let i = 0; i < command.length; i++) {
    const ch = command[i], prev = i > 0 ? command[i - 1] : "\n";
    if (esc) { cur += ch; esc = false; continue; }
    if (q) {
      if (ch === "\\" && q === '"') { cur += ch; esc = true; continue; }
      if (ch === q) q = "";
      cur += ch;
      continue;
    }
    if (ch === "\\") { cur += ch; esc = true; continue; }
    if (ch === "'" || ch === '"') { q = ch; cur += ch; continue; }
    if (ch === "#" && /[\s;|&(\n]/.test(prev)) {
      while (i < command.length && command[i] !== "\n") i++;
      if (cur.trim()) segs.push(cur.trim());
      cur = "";
      continue;
    }
    if (ch === "\n" || ch === ";" || ch === "|" || (ch === "&" && command[i + 1] === "&")) {
      if (cur.trim()) segs.push(cur.trim());
      cur = "";
      if ((ch === "|" && command[i + 1] === "|") || (ch === "&" && command[i + 1] === "&")) i++;
      continue;
    }
    cur += ch;
  }
  if (cur.trim()) segs.push(cur.trim());
  return segs;
}

function tokenizeSimple(seg) {
  const out = [];
  let cur = "", q = "", esc = false;
  for (let i = 0; i < seg.length; i++) {
    const ch = seg[i];
    if (esc) { cur += ch; esc = false; continue; }
    if (q) {
      if (ch === "\\" && q === '"') { esc = true; continue; }
      if (ch === q) { q = ""; continue; }
      cur += ch; continue;
    }
    if (ch === "\\") { esc = true; continue; }
    if (ch === "'" || ch === '"') { q = ch; continue; }
    if (/\s/.test(ch)) { if (cur) { out.push(cur); cur = ""; } continue; }
    cur += ch;
  }
  if (cur) out.push(cur);
  return out;
}

function isAllowedRecordSegment(seg) {
  if (INDEX_WRITE.test(seg) || seg.includes("$(") || seg.includes("`")) return false;
  const toks = tokenizeSimple(seg);
  let i = 0;
  while (i < toks.length && ENV_ASSIGN.test(toks[i])) i++;
  if (i >= toks.length) return false;
  let base = path.posix.basename(toks[i]).toLowerCase();
  if (base === "env") {
    i++;
    while (i < toks.length && (ENV_ASSIGN.test(toks[i]) || toks[i].startsWith("-"))) i++;
    if (i >= toks.length) return false;
    base = path.posix.basename(toks[i]).toLowerCase();
  }
  if (ALLOWED_RECORD_SCRIPTS.has(base)) return true;
  if (!base.startsWith("python")) return false;
  for (i++; i < toks.length; i++) {
    const t = toks[i];
    if (t === "-c" || t === "-m") return false;
    if (PY_ARG_FLAGS.has(t)) { i++; continue; }
    if (t.startsWith("-")) continue;
    return ALLOWED_RECORD_SCRIPTS.has(path.posix.basename(t).toLowerCase());
  }
  return false;
}

function unsafeWorktreeAddReason(seg) {
  const toks = tokenizeSimple(seg);
  let i = 0;
  while (i < toks.length && ENV_ASSIGN.test(toks[i])) i++;
  if (i < toks.length && path.posix.basename(toks[i]).toLowerCase() === "env") {
    i++;
    while (i < toks.length && (ENV_ASSIGN.test(toks[i]) || toks[i].startsWith("-"))) i++;
  }
  if (i >= toks.length || path.posix.basename(toks[i]).toLowerCase() !== "git") return null;
  i++;
  while (i < toks.length && toks[i].startsWith("-")) {
    i += GIT_VALUE_FLAGS.has(toks[i]) ? 2 : 1;
  }
  if (i + 1 >= toks.length || toks[i] !== "worktree" || toks[i + 1] !== "add") return null;
  i += 2;
  let target = "";
  while (i < toks.length) {
    const tok = toks[i];
    if (tok === "-h" || tok === "--help") return null;
    if (tok === "--") {
      target = i + 1 < toks.length ? toks[i + 1] : "";
      break;
    }
    if (WORKTREE_VALUE_FLAGS.has(tok)) {
      i += 2;
      continue;
    }
    if (tok.startsWith("-")) {
      i++;
      continue;
    }
    target = tok;
    break;
  }
  if (!target) return null;
  const raw = String(target).trim().replace(/^["']|["']$/g, "");
  const norm = normalizePath(raw);
  const sysTmp = normalizePath(os.tmpdir()).replace(/\/$/, "");
  const inSysTmp = SYS_TMP_ANY.test(raw) || SYS_TMP_ANY.test(norm)
    || norm === sysTmp || norm.startsWith(sysTmp + "/");
  if (HWF_TMP_ANY.test(norm) || inSysTmp) {
    return `禁止在 .hwf/tmp 或 /tmp 下创建 git worktree（目标：${raw}；会被清理强删或重启丢失）。跨仓或本仓 worktree 统一建在 ~/.herdr/worktrees/<仓库名>/<任务标识>-<用途>/。`;
  }
  return null;
}

// 返回拦截理由；不该拦返回 null。
export function violation(toolName, input) {
  if (toolName === "bash") {
    const command = String(input?.command ?? "");
    for (const seg of splitShellSegments(command)) {
      if (isAllowedRecordSegment(seg)) continue;
      if (INDEX_WRITE.test(seg)) return indexReason();
      const wtErr = unsafeWorktreeAddReason(seg);
      if (wtErr) return wtErr;
      if (ISSUE_NOTE.test(seg) || (ISSUE_NOTES_API.test(seg) && API_WRITE.test(seg))) return noteReason();
      if (BARE_WAIT.test(seg)) return WAIT_REASON;
      if (AGENT_PROMPT.test(seg) && seg.length > MAX_PROMPT_CHARS) return promptLengthReason(seg.length);
    }
    return null;
  }
  if (toolName === "write" || toolName === "edit") {
    const rawTarget = String(input?.path ?? input?.file_path ?? input?.Path ?? "")
      || (toolName === "edit" ? String(input?.input ?? "").split("\n", 1)[0] : "");
    const norm = normalizePath(rawTarget);
    if (!norm) return null;
    if (INDEX_FILE.test(norm)) return indexReason();
    if (!isSchedulerWritablePath(norm)) return codeEditReason(rawTarget);
    return null;
  }
  return null;
}

function indexReason() {
  return `INDEX.md 不手改（手写漏了反引号，收件箱就找不到负责人）。追加自己的行：${SCRIPT} index-add --repo <主仓库> --task <任务标识> --input <输入原文>；改状态：${SCRIPT} index-set --repo <主仓库> --task <任务标识> --status <状态>；收尾状态只由 wrapup.py 写。`;
}

function noteReason() {
  return `issue 评论不直接用 glab 发。把正文写进文件后运行：${SCRIPT} note --repo <主仓库> --task <任务标识> --issue <issue URL> --kind <todo|risk|answer|step-done|delivery-done|stage|record> --body-file <文件>。请用户同意或授权时用 --kind todo，并用 --will 写明用户同意后你要做的动作（merge=<MR URL>、push=<项目 URL>@<分支>、tag=<项目 URL>@<tag>，只需要用户自己做就写 none），脚本会先查你做不做得了；step-done 与 delivery-done 必须在 <details> 折叠区外附固定 3 列「验收标准对账表」（| 验收标准 | 结果 | 过程录屏与时间段 / 验证证据 |，禁拆附件直链列，第 3 列内用 <br> 纵排说明、时间段、独立成行的播放器 Markdown 与 /-/project/<ID>/uploads/... 直链）；已确认方案、已评审用例或待定清单/归档备忘用 --kind record（只留 GitLab 存档，不刷飞书私聊）。`;
}

function schedulerName(selfPane) {
  const hcBin = process.env.HC_BIN || "hc";
  return new Promise((resolve) => {
    execFile(hcBin, ["get", "--json", selfPane], { timeout: 5000 }, (error, stdout) => {
      if (error) return resolve(null);
      try {
        const parsed = JSON.parse(stdout);
        resolve(String(parsed?.name ?? parsed?.result?.agent?.name ?? ""));
      } catch {
        resolve(null);
      }
    });
  });
}

export default function (pi) {
  const selfPane = process.env.HC_TERMINAL_ID;
  if (!selfPane || process.env.OMPCODE === "1") return;

  let isScheduler = false;
  let checkedAt = 0;

  pi.on("tool_call", async (event) => {
    const reason = violation(event?.toolName, event?.input);
    if (!reason) return;
    // 登记名在会话启动后才改，所以「不是调度者」的结论只短期有效；查不到身份时不拦。
    if (!isScheduler && Date.now() - checkedAt > RECHECK_MS) {
      checkedAt = Date.now();
      isScheduler = (await schedulerName(selfPane))?.startsWith(SCHEDULER_PREFIX) === true;
    }
    if (isScheduler) return { block: true, reason };
  });
}

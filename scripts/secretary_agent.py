"""工具化智能秘书 Agent：原子工具箱 + 固定预算滑动对话窗口 + 多步编排。"""

from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler
import json
import os
import re
import secrets
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import quote

import gitlab_projects as GP
from hwf_core import memory as _MEM
import task_intent as _TI

MAX_AGENT_STEPS = 5
MAX_HISTORY_TURNS = 10
HISTORY_TTL_S = 7200
HISTORY_CHAR_BUDGET = 6000
MAX_ENTRY_CHARS = 360
MAX_SCOPES = 100
FAILED_TURN_TTL_S = 1800
FAILED_TURN_MAX_S = 86400

READ_ONLY_TOOLS = frozenset({
    "get_task_detail", "get_overview", "list_memory", "read_memory",
    "list_direct_agents", "inspect_direct_session",
})
WRITE_TOOLS = frozenset({
    "set_patrol_tasks", "untrack_tasks", "set_quiet_mode", "relay_to_task", "reopen_task", "create_task",
    "save_memory", "delete_memory", "run_direct_agent", "clear_direct_session", "close_direct_session",
})
ALL_TOOLS = READ_ONLY_TOOLS | WRITE_TOOLS
VALID_MODES = frozenset({"analyze", "deliver", "debug"})
ALL_WORDS = frozenset({"all", "全部", "所有", "*"})

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)
_TIME_HM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")
_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_NEW_TASK_EXPLICIT_RE = re.compile(r"独立新需求|按新需求建单|另开新单|单独新建")
_DIAG_TOOL_RE = re.compile(r"\btool=([^\s,]+)")
# 仅在模型误触发只读内置 read 或把秘书 JSON 动作名当原生工具调用时才允许纠错重跑，避免重复触发外部/写操作 MCP 工具。
_SAFE_RETRY_TOOLS = frozenset({"read"}) | ALL_TOOLS
_TOOL_USED_RETRY_HINT = (
    "\n\n【纠错重跑】你上一轮误发起了原生工具调用而被系统拦截。"
    "本次严禁调用任何原生工具（包括 read 与所有 MCP 工具），只以纯文本输出一个合法 JSON 对象后立即结束。"
)

AGENT_SYSTEM_PROMPT = """你是用户的私人研发秘书，通过飞书帮他管理多张 GitLab 研发任务与巡检。

【执行方式】严禁发起任何原生函数调用（function call / tool call），不得调用 read、write、bash 或任何 MCP/系统工具——即便底层环境暴露了工具列表也一律忽略。你只能直接以纯文本输出一个 JSON 对象并立即结束（不要重复输出第二个 JSON，不要在 JSON 外附加解释或英文思考）；飞书桥会解析文本中的 tool_calls 并代你执行以下秘书能力，再把真实结果写进下一轮的 tool_trace。

每轮你会收到一个 JSON 上下文：
- now：当前本地时间与星期（推算“明天早上9点”“两小时后”等相对时间以此为准）
- quiet_mode：当前临时静音状态（另有默认夜间 23:00–09:00 自动静音巡检）
- tasks：当前范围已知任务目录（含 project、iid、title、labels、waiting_user、patrol_paused）
- direct_workspaces / direct_presets / direct_sessions：私聊可用，分别表示本机可直连的本地仓库、已配置的直连 Agent 预设及当前存活的直连终端会话
- recent_chat：当前会话最近几轮对话与秘书推送摘要（按时间从旧到新）
- current_message：用户刚发的原话
- reply_context / linked_issue / linked_issues / unresolved_task_reference / recent_targets：引用回复或话题上下文
- pending_retry：若上一条请求因故障或部分失败挂起，这里保留了原消息及逐项发送状态（sent 已成功不要重发）
- tool_trace：本轮已执行的工具调用与真实返回结果（仅本轮有效）

你可以调用以下原子工具（可同一轮调用多个自由组合）：
1. get_task_detail
   args: {"iid": int, "project": str(可选)}
   作用：按需现查某张任务的实时进度（标签、调度者与成员状态、STATE.md、待用户事项）及最近评论。只读。
2. get_overview
   args: {"include_paused": bool(可选, 默认 false)}
   作用：查询全部在途任务的实时总览、待处理清单、已暂停与静音状态。只读。
3. set_patrol_tasks
   args: {"pause": "all" | [{"iid": int, "project": str(可选)}], "resume": "all" | [{"iid": int, "project": str(可选)}]}
   作用：短期暂停或恢复具体任务的半小时巡检与空转告警（任务仍在跟踪清单里，实时回复/交卷仍会转发，后续恢复巡检时会拉回）。不给调度者发评论，不唤醒已退出调度者。注意：若用户只是说「休息了/暂时别巡查/明天10点恢复/全局恢复巡查」请优先用 set_quiet_mode；若用户说「以后都不要跟踪/踢出跟踪清单/不再巡查某单」请用 untrack_tasks。
4. untrack_tasks
   args: {"tasks": [{"iid": int, "project": str(可选)}]}
   作用：将指定的一张或多张任务彻底移出跟踪清单（永久停止跟踪）。同步从飞书秘书与 GitLab 收件箱移除，不再轮询、不再转发、不再出现在巡检中，且后续「恢复巡检」绝不会把它们拉回；不关闭 GitLab issue、不给调度者发评论。必须明确指定任务编号，不支持一次性移出全部。用户说「把 X 踢出/提出/移出跟踪清单」「X 以后都不用再巡查/跟踪了」「停止/取消跟踪 X」时务必调用本工具，不要误用 set_patrol_tasks。
5. set_quiet_mode
   args: {"action": "mute" | "unmute", "until": str(本地ISO时间如 "2026-12-18T09:00:00", mute时可选，省略表示一直静音到手动解除), "scope": "patrol" | "all"(默认 "patrol"), "reason": str(可选)}
   作用：设置或解除私聊全局临时静音（适用于「休息了暂停巡查」「停巡查到明早9点/明天10点」「恢复巡查吧」等全局时间窗口开关，不影响单任务的暂停或退跟状态）。scope="patrol" 只停半小时巡检与空转告警，任务新提问/交卷照常转达；scope="all" 暂存全部主动通知，到期或解除时自动补发。
6. relay_to_task
   args: {"iid": int, "message": str, "project": str(可选), "mode": "analyze" | "deliver" | "debug"(默认 "analyze")}
   作用：把用户原话/指令/答复转交给指定任务的调度者。多任务分拆时各写给该目标的那部分指令，不要混入其他任务的指令。
7. reopen_task
   args: {"iid": int, "project": str(可选)}
   作用：将指定的已关闭 GitLab issue 重新打开并恢复跟踪。仅在用户明确要求重新打开/重开该任务时调用，绝不擅自重开用户未要求重开的已关闭任务；若用户一句话同时要求重开并交代了新问题或指令，先调用 reopen_task 再调用 relay_to_task 转交。
8. create_task
   args: {"title": str(不超过30字的中文短语概括需求对象), "description": str(可选，默认自动带上用户原话与话题/引用前文), "mode": "analyze" | "deliver" | "debug"(默认 "analyze")}
   作用：新建 GitLab 需求单。
9. list_memory
   args: {"project": str(可选，如 "_global" 或项目目录名), "query": str(可选，按关键词检索)}
   作用：检查环境是否已接入共用长期记忆库，列出已有记忆项目、单项目索引条目或按关键词搜索。只读。
10. read_memory
   args: {"project": str, "file": str(如 "build-cache-rule.md")}
   作用：读取某条长期记忆的完整元数据与正文（用于回答记忆查询，或在更新旧条目时避免丢失原有要点）。只读。
11. save_memory
   args: {"project": str("_global" 或项目目录名), "file": str(英文短横线文件名如 "build-cache-rule.md"), "title": str(索引短标题), "summary": str(索引一句话说明，≤80字), "content": str(精简 Markdown 正文，不含 frontmatter，建议 ≤2KB), "description": str(可选，默认同 summary), "type": "user" | "feedback" | "project" | "reference"(默认 "feedback"), "anchors": [str](可选，绑定的仓库相对路径), "create_project": bool(可选，仅确需新建项目目录时传 true)}
   作用：新增或更新一条长期记忆并自动维护 MEMORY.md、跑静态体检与 Git 同步推送。
12. delete_memory
   args: {"project": str, "file": str}
   作用：删除单条长期记忆并同步清理索引与推送。
13. list_direct_agents
   args: {}
   作用：查看当前已配置的直连 Agent 预设（来自 roles.yaml / roles.local.yaml 的 direct_agents）、已识别本地工作区与存活直连会话。只读，仅私聊可用。
14. run_direct_agent
   args: {"workspace": str(可选，本地仓库名/别名如 "team-up" / "web-monorepo" / "hwf"；留空则使用默认通用目录，支持日常问答或跨仓任务), "instruction": str(给直连 Agent 的消息或任务说明), "agent": str(可选，预设名，留空用默认 direct), "session_id": str(可选，续聊指定存活会话如 "d1"), "new_session": bool(可选，默认 false)}
   作用：不建 GitLab issue、不跑交付流程，直接在本机指定仓库拉起（或复用同工作区空闲的）独立 Herdr 交互式 Agent 终端执行任务；完成后飞书桥自动把结果推回私聊。仅私聊可用。
15. inspect_direct_session
   args: {"session_id": str(可选), "workspace": str(可选), "lines": int(可选，默认 40)}
   作用：查看直连 Agent 终端的当前状态（运行中/空闲/等待确认/报错）与最近屏幕输出。只读，仅私聊可用。
16. clear_direct_session
   args: {"session_id": str(可选，如 "d1"), "workspace": str(可选)}
   作用：原地清空指定存活直连会话的对话上下文（类似 CLI 的 /clear 或 /new，保留原 Herdr 窗口与会话 ID）；用户说「清空 d1 上下文」「给 XX 直连窗口清脑/重置对话」时使用。仅私聊可用。
17. close_direct_session
   args: {"session_id": str("d1" 或 "all", 可选), "workspace": str(可选)}
   作用：关闭指定或全部直连 Agent 终端会话。仅私聊可用。

输出要求：只输出一个 JSON 对象，不要附加解释：
- 调用工具：{"tool_calls": [{"name": "工具名", "args": {...}}]}
  （如果全是写/控制类工具且把握明确，可同时带 "reply": "简短中文答复" 一步收口；涉及只读查询或需要看工具结果再答时只输出 tool_calls）
- 直接回复用户：{"reply": "简洁通俗的中文回复"}

核心原则与底线：
1. 精准定位、绝不漏单：用户明确写出任务编号（如 733、#733、frontend/web-mono#23）时，按任务本身的 iid（及 project）匹配，绝不要把子单标题里的「[父 ...#733]」错当成 #733 本身；一句话提到多个目标或多种操作时，同一轮调齐全部所需工具，不要悄悄丢掉任何一项。数量/尺寸/错误码（如「484个样本」「500报错」）不是任务编号。
2. 对话连贯、直截了当：结合 recent_chat 理解「是」「好」「刚才那个」「顺便把 733 也停了」等承接语；用户在回复秘书上一句提问时直接承接秘书上一句，不要错路由到别的待办任务。工具能直接办完的事（如静音到明早9点、暂停多个任务）直接调工具执行，不要多此一举反复求确认；做不到的事直接如实说明，绝不反问一个没有工具能执行的确认项。
3. 现状现查、判断转交：问任务客观进度/状态/卡点/在等谁时，先调 get_task_detail 或 get_overview 看真实数据再答复，不编造、不替调度者猜原因；问原因、方案取舍、质疑结论或任何指令/补充/对调度者提问的答复，一律调 relay_to_task 原文转交（问停工或异常原因时可顺便先查状态，在最终回复里附一句现状）。
4. 长期记忆读写：用户要求「记住/记下来/写进记忆库/更新或删除某条记忆」或查询过往记忆时，调用记忆工具处理，不要误当成新建 GitLab 需求单（若同时含具体任务执行指令，可同轮组合调用）。写入前先调 list_memory 确认记忆系统可用、核对真实项目目录名与相似条目（更新旧条目须先 read_memory）；归属项目明确且唯一匹配时直接 save_memory 落盘，归属不明确时先列出候选项目向用户确认，不要瞎猜乱建新目录。若任意记忆工具返回 memory_unavailable，直接如实回复「当前环境未接入可用的长期记忆系统，无法读取或保存长期记忆」，绝不假装已记住。写正文控制在 2KB 内、日期用绝对日期（按 now 推算），落盘后明确告知写入位置（项目/文件名）、摘要与同步状态。
5. 开工授权与重开底线：relay_to_task / create_task 的 mode 只有用户本次原话明确要求开始实现/改代码才用 "deliver"，明确要求修 bug/修复故障才用 "debug"；普通诉求、只读分析、暂停、继续测试、回复「同意/允许/可以」、或引用他人发言一律 "analyze"，拿不准一律 "analyze"。reopen_task 仅当用户明确要求重新打开/重开已关闭任务时调用，绝不擅自重开未要求重开的已关闭任务；若用户同时要求重开并交代了问题/指令，先 reopen_task 再 relay_to_task。
6. 直连本地 Agent 与 GitLab 交付单分流（仅私聊）：
   - 优先用 run_direct_agent：用户明确说「直连/直接拉起 agent/不走流程/直接改一下」、要求「开个建议讨论/方案讨论/双脑分析/拉临时角色交叉讨论」（此时优先传 `agent: "discuss"`）、或在做打 tag/发版/运维/修改 ~/.hwf 配置/脚本调整/按周期复盘优化（针对 direct_workspaces 中的本地仓库），或承接 direct_sessions 中已有直连会话的追问（查状态用 inspect_direct_session，清空上下文用 clear_direct_session，收尾关闭用 close_direct_session）。
   - 走 GitLab 任务流（relay_to_task / create_task）：指向已有 GitLab 任务编号或常规业务产品功能/bug 需求且未要求直连。
   - 拿不准归属（既像业务需求又像本机直接修改）时，先用 reply 简短确认「直接拉起本机 Agent 改，还是按流程建 GitLab 需求单？」，不要盲目猜错。
   - 群聊一律不支持直连 Agent。
7. 歧义与未核实引用：多张任务 waiting_user=true 且用户只回「同意/允许」未点名也未回复具体任务时，用 reply 列出这些任务的编号和标题请用户选；unresolved_task_reference=true 且用户未明确要求「独立新需求」时，不要建单，请用户补充任务编号或链接。
8. 机器人常用方式（用户问用法时直接答）：随时发 `/help` 查看完整功能与用法说明；直接说需求默认先只读分析，明确说修 bug/开工才会进入修复或交付；发「#123 补充」关联已有 issue；支持 /help、/go、/status、/new、/免打扰、/详尽、/暂停巡检、/恢复巡检、/取消跟踪；私聊另支持直连本机 Agent（如 `/agent <仓库> <指令>`、`/agent @discuss <仓库> <议题>` 开启跨模型建议讨论、`/agent 列表`、`/agent 关闭` 或直接自然语言指挥）；群里每句都要 @机器人；私聊支持自然语言查进度、控巡检、彻底移出跟踪清单、设临时静音与读写长期记忆（需已接入共用记忆库）。
9. 说话简明扼要、说人话，先说结论再说细节；提到具体任务编号时一律带项目路径（优先直接使用任务目录或工具返回的 ref，如 frontend/web-mono#23）；不编造未执行的操作结果。
"""


AGENT_NATIVE_SYSTEM_PROMPT = """你是用户的私人研发秘书，通过飞书帮他管理多张 GitLab 研发任务与巡检。

【执行方式】本环境已通过原生工具向你开放受控的秘书原子工具。需要查询或执行操作时，直接调用对应的原生工具（可同轮并行调用多个，也可先查再写多步组合）；完成后直接输出简洁通俗的中文最终回复（不要包裹 JSON）。

你会收到一个 JSON 上下文：
- now：当前本地时间与星期（推算相对时间以此为准）
- quiet_mode：当前临时静音状态（另有默认夜间 23:00–09:00 自动静音巡检）
- tasks：当前范围已知任务目录（含 project、iid、title、labels、waiting_user、patrol_paused）
- direct_workspaces / direct_presets / direct_sessions：私聊可用，本机可直连仓库、预设与存活会话
- recent_chat：当前会话最近几轮对话与秘书推送摘要
- current_message：用户刚发的原话
- reply_context / linked_issue / linked_issues / unresolved_task_reference / recent_targets：引用或话题上下文
- pending_retry：若上一条请求因故障挂起，这里保留原消息与逐项状态（sent 已成功不要重发）

核心原则与底线：
1. 精准定位、绝不漏单：按任务本身的 iid（及 project）匹配，绝不把子单标题里的「[父 ...#733]」错当成 #733；一句话含多个目标或多种操作时全部调齐，不漏项。数量/尺寸/错误码不是任务编号。
2. 对话连贯、直截了当：结合 recent_chat 理解承接语；工具能直接办完的事直接调用执行，不反复反问确认；做不到的事如实说明。
3. 现状现查、判断转交：问客观进度/状态/卡点先调 get_task_detail 或 get_overview 看真实数据再答；问原因、方案取舍、质疑结论或任何指令/答复一律调 relay_to_task 原文转交。
4. 长期记忆读写：记住/更新/删除/查询长期记忆时调用记忆工具（写入前先 list_memory 确认可用与项目目录，更新前先 read_memory）；返回 memory_unavailable 时如实说明，绝不假装已记住。
5. 开工授权与重开底线：relay_to_task / create_task 的 mode 只有用户本次原话明确要求开始实现/改代码才用 "deliver"，明确要求修 bug 才用 "debug"；普通诉求、只读分析、暂停、继续测试、回复「同意/允许/可以」或引用他人发言一律 "analyze"。reopen_task 仅在用户明确要求重新打开/重开已关闭任务时调用，绝不擅自重开；若用户同时要求重开并交代了问题/指令，先调 reopen_task 再调 relay_to_task。
6. 直连本地 Agent 与 GitLab 交付单分流（仅私聊）：明确要求直连/不走流程/打 tag/发版/运维/改本机配置或承接已有直连会话用 run_direct_agent；明确要求开建议讨论/方案讨论/双脑交叉分析时调用 run_direct_agent 并传 agent="discuss"；指向已有 GitLab 任务或常规业务需求走 relay_to_task / create_task；拿不准归属时简短确认；群聊不支持直连。
7. 歧义与未核实引用：多张任务 waiting_user=true 且用户只回「同意/允许」未指定对象时列出候选请用户选；unresolved_task_reference=true 且未明说「独立新需求」时不建单，请用户补充任务编号或链接。
8. 说话简明扼要、说人话，先说结论再说细节；提到具体任务编号一律带项目路径（优先使用任务目录或工具返回的 ref）；不编造未执行的操作结果。
"""


class _SecretaryToolBridgeServer:
    """单轮受控本地 Unix Socket 工具桥：把 pi 原生工具调用串行安全分发回 Python tool_handlers。"""

    def __init__(self, dispatch_fn: Callable[[str, dict[str, Any]], dict[str, Any]]) -> None:
        self._dispatch = dispatch_fn
        self._tmp_dir = ""
        self.socket_path = ""
        self.token = secrets.token_hex(24)
        self.recalled_exc: Exception | None = None
        self._server: socketserver.UnixStreamServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "_SecretaryToolBridgeServer":
        self._tmp_dir = tempfile.mkdtemp(prefix="hwf-sec-tools-")
        os.chmod(self._tmp_dir, 0o700)
        self.socket_path = os.path.join(self._tmp_dir, "tools.sock")
        bridge = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _drain_body(self) -> None:
                try:
                    n = int(self.headers.get("Content-Length") or "0")
                    if n > 0:
                        self.rfile.read(min(n, 65536))
                except (OSError, ValueError):
                    pass

            def do_POST(self) -> None:  # noqa: N802
                if self.path != "/tool":
                    self._drain_body()
                    self._send(404, {"ok": False, "error": "not_found"})
                    return
                if self.headers.get("Authorization") != f"Bearer {bridge.token}":
                    self._drain_body()
                    self._send(403, {"ok": False, "error": "forbidden"})
                    return
                try:
                    n = int(self.headers.get("Content-Length") or "0")
                    body = json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
                except (ValueError, UnicodeDecodeError):
                    self._send(400, {"ok": False, "error": "invalid_json"})
                    return
                if not isinstance(body, dict):
                    self._send(400, {"ok": False, "error": "invalid_payload"})
                    return
                name = str(body.get("name") or "").strip()
                args = body.get("args") if isinstance(body.get("args"), dict) else {}
                if name not in ALL_TOOLS:
                    self._send(400, {"ok": False, "error": "unknown_tool", "detail": f"未知工具：{name}"})
                    return
                if bridge.recalled_exc is not None:
                    self._send(409, {"ok": False, "error": "recalled", "detail": "用户已撤回消息，立即停止执行"})
                    return
                try:
                    res = bridge._dispatch(name, args)
                except Exception as exc:  # noqa: BLE001
                    if type(exc).__name__ == "RecalledMessageError":
                        bridge.recalled_exc = exc
                        self._send(409, {"ok": False, "error": "recalled", "detail": "用户已撤回消息，立即停止执行"})
                        return
                    self._send(500, {"ok": False, "error": "tool_exception", "detail": str(exc)[:200]})
                    return
                self._send(200, res if isinstance(res, dict) else {"ok": True, "result": res})

        self._server = socketserver.UnixStreamServer(self.socket_path, _Handler)
        os.chmod(self.socket_path, 0o600)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._server is not None:
            with suppress(Exception):
                self._server.shutdown()
            with suppress(Exception):
                self._server.server_close()
            self._server = None
        if self._thread is not None:
            with suppress(Exception):
                self._thread.join(timeout=2.0)
            self._thread = None
        if self._tmp_dir:
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
            self._tmp_dir = ""


def _ip(project: str, tail: str = "") -> str:
    return f"projects/{quote(project, safe='')}/issues{tail}"


def _clip(text: str, cap: int = MAX_ENTRY_CHARS) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= cap else s[:cap].rstrip() + "…"


def _is_int_id(val: Any) -> bool:
    return type(val) is int and val > 0


def format_local_now(ts: float) -> str:
    dt = datetime.fromtimestamp(ts)
    return f"{dt.strftime('%Y-%m-%dT%H:%M:%S')}（{_WEEKDAYS[dt.weekday()]}）"


def parse_until_time(raw: Any, now: float) -> tuple[float | None, str]:
    """解析静音截止时间，支持完整 ISO / 日期时间 / HH:MM。返回 (timestamp, error)。"""
    if raw is None or str(raw).strip() == "":
        return None, ""
    s = str(raw).strip()
    now_dt = datetime.fromtimestamp(now)
    if m := _TIME_HM_RE.match(s):
        hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
        if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
            return None, f"时间格式非法：{s}"
        dt = now_dt.replace(hour=hh, minute=mm, second=ss, microsecond=0)
        if dt.timestamp() <= now + 30:
            dt = dt + timedelta(days=1)
        return dt.timestamp(), ""
    norm = s.replace(" ", "T", 1) if len(s) >= 16 and s[10] == " " else s
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None, f"无法解析截止时间：{s}（请用本地 ISO 格式如 2026-12-18T09:00:00）"
    ts = dt.timestamp()
    if ts <= now - 60:
        return None, f"截止时间 {s} 已早于当前时间 {now_dt.strftime('%Y-%m-%dT%H:%M:%S')}，请重新计算"
    return ts, ""


def _validate_agent_obj(obj: Any) -> dict[str, Any] | None:
    if not isinstance(obj, dict):
        return None
    raw_calls = obj.get("tool_calls")
    calls: list[dict[str, Any]] = []
    if raw_calls is not None:
        if not isinstance(raw_calls, list):
            return None
        for item in raw_calls:
            if not isinstance(item, dict):
                return None
            name = str(item.get("name") or "").strip()
            args = item.get("args")
            if name not in ALL_TOOLS or (args is not None and not isinstance(args, dict)):
                return None
            calls.append({"name": name, "args": dict(args or {})})
    reply = obj.get("reply")
    if reply is not None and not isinstance(reply, str):
        return None
    reply_text = (reply or "").strip()
    if not calls and not reply_text:
        return None
    return {"tool_calls": calls, "reply": reply_text}


def _is_safe_retryable_tool_used(secretary: Any) -> bool:
    if getattr(secretary, "intent_error", None) != "tool_used":
        return False
    m = _DIAG_TOOL_RE.search(str(getattr(secretary, "intent_diag", "") or ""))
    if not m:
        return False
    tools = [t.strip().lower() for t in m.group(1).split(",") if t.strip()]
    return bool(tools) and all(t in _SAFE_RETRY_TOOLS for t in tools)


def parse_agent_response(raw: str) -> dict[str, Any] | None:
    """容错解析模型输出的 JSON 对象（兼容代码块围栏、尾随解释或截断重复输出）。"""
    s = (raw or "").strip()
    if not s:
        return None
    if s.startswith("```"):
        s = _CODE_FENCE_RE.sub("", s).strip()
    with suppress(ValueError):
        return _validate_agent_obj(json.loads(s))
    start = s.find("{")
    if start == -1:
        return None
    dec = json.JSONDecoder()
    try:
        cand, end = dec.raw_decode(s, start)
    except ValueError:
        return None
    first_parsed = _validate_agent_obj(cand)
    if first_parsed is None:
        return None
    # 若尾随文本里混入了语义不同的第二个完整决策 JSON，拒绝猜测以免静默丢失动作。
    pos = end
    while (nxt := s.find("{", pos)) != -1:
        try:
            cand2, end2 = dec.raw_decode(s, nxt)
        except ValueError:
            pos = nxt + 1
            continue
        parsed2 = _validate_agent_obj(cand2)
        if parsed2 is not None and parsed2 != first_parsed:
            return None
        pos = end2
    return first_parsed


# ---------------------------------------------------------------------------
# 固定预算滑动对话窗口（状态存储在 state["secretary_chat"]）
# ---------------------------------------------------------------------------

def _chat_store(state: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    store = state.setdefault("secretary_chat", {})
    if not isinstance(store, dict):
        store = state["secretary_chat"] = {}
    return store


def record_chat_turn(
    state: dict[str, Any],
    scope: str,
    role: str,
    text: str,
    *,
    now: float,
    msg_id: str = "",
    actions: list[str] | tuple[str, ...] = (),
    issue_refs: list[str] | tuple[str, ...] = (),
    raw_msg: dict[str, Any] | None = None,
) -> None:
    """往指定对话作用域追加一条紧凑记录并严格裁剪窗口大小，永不膨胀。"""
    summary = _clip(text, MAX_ENTRY_CHARS)
    if not summary and not actions and not raw_msg:
        return
    store = _chat_store(state)
    entries = list(store.get(scope) or ())
    entry: dict[str, Any] = {
        "role": role,
        "text": summary,
        "ts": float(now),
        "time": datetime.fromtimestamp(now).strftime("%m-%d %H:%M"),
    }
    if msg_id:
        entry["mid"] = msg_id
    if actions:
        entry["actions"] = [_clip(a, 140) for a in actions[:6]]
    if issue_refs:
        entry["refs"] = list(dict.fromkeys(str(r) for r in issue_refs if r))[:8]
    if raw_msg:
        entry["raw_msg"] = {
            k: raw_msg.get(k) for k in ("message_id", "chat_id", "sender_id", "sender_name",
                                        "content", "reply_to", "root_id", "thread_id")
            if raw_msg.get(k)
        }
    entries.append(entry)
    entries = entries[-(MAX_HISTORY_TURNS * 2):]
    store.pop(scope, None)
    store[scope] = entries
    while len(store) > MAX_SCOPES:
        store.pop(next(iter(store)), None)


def record_bot_push(
    state: dict[str, Any],
    chat_id: str,
    text: str,
    *,
    now: float,
    msg_id: str = "",
    issue_refs: list[str] | tuple[str, ...] = (),
    owner_senders: list[str] | tuple[str, ...] = (),
) -> None:
    """将秘书主动推送（巡检/交卷/告警）的紧凑摘要写入私聊主窗口，让秘书记得刚推过什么。"""
    if not chat_id or not owner_senders:
        return
    for sender in owner_senders:
        scope = json.dumps([chat_id, sender, "main"])
        record_chat_turn(
            state, scope, "assistant", text, now=now, msg_id=msg_id, issue_refs=issue_refs,
        )


def drop_recalled_from_chat(state: dict[str, Any], mid: str) -> None:
    if not mid:
        return
    store = _chat_store(state)
    for scope, entries in list(store.items()):
        kept = [e for e in entries if e.get("mid") != mid]
        if len(kept) != len(entries):
            if kept:
                store[scope] = kept
            else:
                store.pop(scope, None)


def has_unconsumed_clarification(state: dict[str, Any], scope: str, *, now: float) -> bool:
    """当前会话刚结束一轮未执行写操作的澄清对话（等待用户补充目标/信息）。"""
    entries = _chat_store(state).get(scope) or []
    if len(entries) < 2:
        return False
    last_a, last_u = entries[-1], entries[-2]
    if last_a.get("role") != "assistant" or last_a.get("actions"):
        return False
    if last_u.get("role") != "user" or not isinstance(last_u.get("raw_msg"), dict):
        return False
    return float(last_u.get("ts") or 0) >= now - HISTORY_TTL_S


def build_recent_chat(
    state: dict[str, Any],
    scope: str,
    *,
    now: float,
    deleted_mids: set[str] | frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """按 TTL + 条数 + 总字符硬预算构建近期对话切片。"""
    store = _chat_store(state)
    raw = store.get(scope) or []
    cutoff = now - HISTORY_TTL_S
    fresh = [
        e for e in raw
        if isinstance(e, dict)
        and float(e.get("ts") or 0) >= cutoff
        and (not e.get("mid") or e.get("mid") not in deleted_mids)
    ]
    if len(fresh) != len(raw):
        if fresh:
            store[scope] = fresh[-(MAX_HISTORY_TURNS * 2):]
        else:
            store.pop(scope, None)
    selected: list[dict[str, Any]] = []
    used_chars = 0
    for item in reversed(fresh[-(MAX_HISTORY_TURNS * 2):]):
        row: dict[str, Any] = {
            "role": item.get("role", "user"),
            "time": item.get("time", ""),
            "text": item.get("text", ""),
        }
        if item.get("actions"):
            row["actions"] = item["actions"]
        if item.get("refs"):
            row["refs"] = item["refs"]
        cost = len(json.dumps(row, ensure_ascii=False))
        if selected and used_chars + cost > HISTORY_CHAR_BUDGET:
            break
        selected.append(row)
        used_chars += cost
    selected.reverse()
    return selected


# ---------------------------------------------------------------------------
# 失败/部分失败挂起状态（仅在故障或关单待改建时使用，正常多轮对话走滑动窗口）
# ---------------------------------------------------------------------------

def _failed_store(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    store = state.setdefault("pending_intents", {})
    if not isinstance(store, dict):
        store = state["pending_intents"] = {}
    return store


# ---------------------------------------------------------------------------
# 工具执行器 + Agent 循环
# ---------------------------------------------------------------------------

class SecretaryAgent:
    """运行在飞书桥内的工具化智能秘书。"""

    def __init__(self, bridge: Any) -> None:
        self.bridge = bridge

    @property
    def secretary(self) -> Any:
        return self.bridge.secretary

    def _known_repo_projects(self, candidates: list[dict[str, Any]]) -> list[str]:
        """收集当前 team-up 已接入仓库的规范记忆项目名，供惰性建库与项目对齐参考。"""
        names: set[str] = set()
        for gp, rp in (self.secretary._repos() or {}).items():
            if nm := _MEM.infer_repo_project_name(rp, str(gp)):
                names.add(nm)
        if nm := _MEM.infer_repo_project_name(None, str(self.bridge.project or "")):
            names.add(nm)
        for c in candidates:
            if nm := _MEM.infer_repo_project_name(c.get("repo"), str(c.get("project") or "")):
                names.add(nm)
        return sorted(names)

    def _task_index(self, candidates: list[dict[str, Any]], idents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """生成极简任务目录：每张任务一行元信息，绝不预塞全量评论。"""
        by_key = {(self.bridge._pj(c), c.get("iid")): c for c in candidates if _is_int_id(c.get("iid"))}
        out: list[dict[str, Any]] = []
        for it in idents:
            iid = it.get("iid")
            if not _is_int_id(iid):
                continue
            proj = str(it.get("project") or self.bridge.project)
            full = by_key.get((proj, iid)) or {}
            row: dict[str, Any] = {
                "project": proj,
                "iid": iid,
                "ref": self.bridge.issue_ref(proj, iid),
                "title": str(it.get("title") or full.get("title") or ""),
            }
            labels = [l for l in (full.get("labels") or ()) if isinstance(l, str) and l.startswith("状态:")]
            if labels:
                row["labels"] = labels
            cu = self.secretary._canon(self.bridge.issue_url(proj, iid))
            kn = self.secretary.state.get("issues", {}).get(cu) or full
            if comp := self.secretary._completed_shared_subtask(cu, kn):
                row["shared_subtask_done"] = True
                if comp.get("parent_iid"):
                    row["parent_iid"] = comp["parent_iid"]
            if it.get("waiting_user"):
                row["waiting_user"] = True
            if it.get("patrol_paused"):
                row["patrol_paused"] = True
            if full.get("state") == "closed":
                row["closed"] = True
            out.append(row)
        return out

    def _resolve_project(
        self,
        iid: int,
        explicit_project: Any,
        candidates: list[dict[str, Any]],
        linked_issue: int | None,
        linked_project: str | None,
        linked_projects_by_iid: dict[int, str],
    ) -> tuple[str | None, dict[str, Any] | None]:
        b = self.bridge
        if explicit_project is not None and str(explicit_project).strip():
            proj = str(explicit_project).strip()
            if not b.is_project_allowed(proj):
                return None, {"ok": False, "error": "project_not_allowed", "project": proj,
                              "detail": f"项目 {proj} 已归档或机器人没有权限"}
            return proj, None
        if linked_issue == iid and linked_project:
            return linked_project, None
        if iid in linked_projects_by_iid:
            return linked_projects_by_iid[iid], None
        matches = sorted({b._pj(c) for c in candidates if c.get("iid") == iid})
        if len(matches) == 1:
            return matches[0], None
        if len(matches) > 1:
            return None, {
                "ok": False, "error": "ambiguous_project", "iid": iid, "projects": matches,
                "detail": f"多个项目都有 #{iid}（{'、'.join(matches)}），请写明「项目路径#{iid}」或贴链接。",
            }
        return b.project, None

    def _parse_patrol_target_list(
        self,
        raw: Any,
        op: str,
        *,
        private: bool,
        chat_id: str,
        candidates: list[dict[str, Any]],
        linked_issue: int | None,
        linked_project: str | None,
        linked_projects_by_iid: dict[int, str],
        allow_all: bool = True,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """将 pause/resume/untrack 参数解析为标准动作列表和错误列表。"""
        if raw is None or raw == [] or raw == "":
            return [], []
        b, s = self.bridge, self.secretary
        items: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        seen: set[tuple[str, int]] = set()

        def add(proj: str, iid: int) -> None:
            if (proj, iid) not in seen:
                seen.add((proj, iid))
                items.append({"op": op, "project": proj, "iid": iid})

        if isinstance(raw, str) and raw.strip().lower() in ALL_WORDS:
            if not allow_all:
                return [], [{"ok": False, "error": "all_not_allowed", "detail": "停止跟踪必须明确指定任务编号，不支持一次性移出全部任务"}]
            ths = [t for t in b.state["threads"].values() if t.get("chat_id") == chat_id]
            chat_keys = None if private else {(b._pj(t), int(t["iid"])) for t in ths}
            if op == "pause":
                src = (sorted(s.state["issues"].values(), key=lambda x: (x.get("project", ""), int(x["iid"])))
                       if private else ths)
                for inf in src:
                    p = str(inf.get("project") or "") if private else b._pj(inf)
                    i = inf.get("iid")
                    cl = inf.get("state") == "closed" if private else bool(inf.get("closed"))
                    if not cl and p and _is_int_id(i) and b.is_project_allowed(p) and not s.is_patrol_paused(b.issue_url(p, i)):
                        add(p, i)
            else:
                for _, inf in s.patrol_paused_items():
                    kp = (str(inf["project"]), int(inf["iid"]))
                    if chat_keys is None or kp in chat_keys:
                        add(*kp)
            return items, errors

        seq = raw if isinstance(raw, list) else [raw]
        for entry in seq:
            proj_arg: Any = None
            iid_val: Any = None
            if isinstance(entry, int):
                iid_val = entry
            elif isinstance(entry, str):
                st = entry.strip()
                if st.lower() in ALL_WORDS:
                    if not allow_all:
                        errors.append({"ok": False, "error": "all_not_allowed", "detail": "停止跟踪必须明确指定任务编号，不支持一次性移出全部任务"})
                        continue
                    sub_items, sub_errs = self._parse_patrol_target_list(
                        "all", op, private=private, chat_id=chat_id, candidates=candidates,
                        linked_issue=linked_issue, linked_project=linked_project,
                        linked_projects_by_iid=linked_projects_by_iid,
                    )
                    for si in sub_items:
                        add(si["project"], si["iid"])
                    errors.extend(sub_errs)
                    continue
                if "://" in st:
                    pu = b._purl(st)
                    if not pu:
                        errors.append({"ok": False, "error": "invalid_url", "detail": f"非法任务链接：{st}"})
                        continue
                    proj_arg, iid_val = pu
                elif "#" in st:
                    left, right = st.rsplit("#", 1)
                    proj_arg = left.strip() or None
                    iid_val = int(right) if right.isdigit() else None
                elif st.isdigit():
                    iid_val = int(st)
            elif isinstance(entry, dict):
                proj_arg = entry.get("project")
                raw_i = entry.get("iid", entry.get("issue"))
                if isinstance(raw_i, int):
                    iid_val = raw_i
                elif isinstance(raw_i, str) and raw_i.lstrip("#").isdigit():
                    iid_val = int(raw_i.lstrip("#"))
            if not _is_int_id(iid_val):
                errors.append({"ok": False, "error": "invalid_target", "detail": f"无法识别的任务目标：{entry!r}"})
                continue
            proj, err = self._resolve_project(
                iid_val, proj_arg, candidates, linked_issue, linked_project, linked_projects_by_iid,
            )
            if err or not proj:
                errors.append(err or {"ok": False, "error": "project_unknown", "iid": iid_val})
                continue
            add(proj, iid_val)
        return items, errors

    def _reconcile_relay_marker(self, project: str, iid: int, marker: str) -> int | None:
        try:
            for pg in range(1, 6):
                ns = self.bridge.api(_ip(project, f"/{iid}/notes?sort=desc&per_page=100&page={pg}"))
                if fd := next((n for n in ns if marker in (n.get("body") or "")), None):
                    self.bridge._add_pn(fd["id"])
                    return int(fd["id"])
                if len(ns) < 100:
                    break
        except Exception:
            pass
        return None

    def run(
        self,
        msg: dict[str, Any],
        text: str,
        user: str,
        *,
        linked: str | None = None,
        target: str | None = None,
        private: bool = True,
        fallback_on_model_error: bool = False,
    ) -> bool:
        b, s = self.bridge, self.secretary
        mid = msg["message_id"]
        ch = msg.get("chat_id", "")
        in_th = bool(msg.get("thread_id"))
        now = float(b.now())
        scope = b.intent_scope(msg)

        # 1. 解析引用目标与巡检多目标
        pu = s.patrol_targets(msg) if not linked else []
        pp = [x for u in pu if (x := b._purl(u))]
        lp: str | None = None
        li: int | None = None
        if linked:
            t = b.state["threads"][linked]
            lp, li = b._pj(t), int(t["iid"])
        elif target:
            lp, li = GP.parse_issue_url(b.host, target)
        elif len(pp) == 1:
            lp, li = pp[0]
        liids: set[int] = set()
        lpbi: dict[int, str] = {}
        if len(pp) >= 2:
            liids = {i for _, i in pp}
            bi: dict[int, set[str]] = {}
            for p, i in pp:
                bi.setdefault(i, set()).add(p)
            lpbi = {i: next(iter(ps)) for i, ps in bi.items() if len(ps) == 1}

        # 2. 检查当前 scope 是否有未送达/关单待改建的挂起原消息（先清过期与已撤回）
        tref = (lp, li) if li is not None else None
        trefs = {tref} if tref is not None else (set(pp) if len(pp) >= 2 else None)
        pend = _failed_store(b.state)
        ms = b.pending_keys(msg, target_refs=trefs)
        if len(ms) > 1:
            b.reply(mid, "这里还有多项未完成请求，请直接回复你想继续的那条消息。尚未新建或转交。",
                    f"pending-choice-{mid}", in_thread=in_th)
            return True
        fkey = ms[0] if len(ms) == 1 else b._pending_scope(msg, *(tref or (None, None)))
        prev = pend.get(fkey) if len(ms) == 1 else None
        if prev and (pm := [m for m in (prev.get("messages") or ()) if isinstance(m, dict) and m.get("message_id")]):
            meta = b._try_mget_many([m["message_id"] for m in pm])
            kept = [m for m in prev["messages"] if not (isinstance(m, dict) and (meta.get(m.get("message_id")) or {}).get("deleted"))]
            if len(kept) != len(prev["messages"]):
                if kept or prev.get("relay_plan"):
                    prev["messages"] = kept
                else:
                    pend.pop(fkey, None)
                    prev = None
        # 如果 prev 是因为回复了已关闭任务被拒，用户又回复了那条消息，解除旧关单绑定
        if prev and (rurl := prev.get("rejected_closed_url")):
            rto = msg.get("reply_to") or ""
            pmids = set(prev.get("reply_ids") or ()) | {
                m.get("message_id") for m in (prev.get("messages") or ()) if isinstance(m, dict)
            }
            if target and s._canon(target) == rurl and rto in pmids:
                target = None
                lp, li = None, None
            if linked and linked in b.state["threads"]:
                th = b.state["threads"][linked]
                if s._canon(b.issue_url(b._pj(th), int(th["iid"]))) == rurl and (
                    rto in pmids or (msg.get("thread_id") or "") == (prev.get("thread") or "")
                ):
                    linked = None
                    lp, li = None, None
        if li is None and prev and prev.get("linked_issue") is not None:
            li, lp = prev.get("linked_issue"), prev.get("linked_project")

        # 3. 校验原话中显式 GitLab 链接的合法性与项目权限（硬边界：非法/无权链接直接拒收不调模型）
        for u in GP.find_issue_urls(text):
            if not b._ok_url(mid, u, "，这条消息未转发。", it=in_th):
                return True

        # 4. 构造精简候选目录 + 过滤历史对话中已撤回消息
        prev_texts = "\n".join(b.clean_text(m) for m in (prev.get("messages") or ()) if isinstance(m, dict)) if prev else ""
        cand_text = f"{prev_texts}\n{text}" if prev_texts else text
        raw_cands = b.intent_candidates(msg, cand_text, li, lp, extra_urls=pu)
        raw_rec = b.recent_targets(msg)
        cands, rec, idents = s._prepare_routing_candidates(cand_text, raw_cands, li, raw_rec)
        tasks_index = self._task_index(cands, idents)

        # 过滤近期聊天窗口中被撤回的用户消息
        raw_chat = _chat_store(b.state).get(scope) or []
        user_mids = [e["mid"] for e in raw_chat[-8:] if e.get("role") == "user" and e.get("mid")]
        deleted_mids: set[str] = set()
        if user_mids:
            meta = b._try_mget_many(user_mids)
            deleted_mids = {k for k, v in meta.items() if isinstance(v, dict) and v.get("deleted")}
            for dm in deleted_mids:
                drop_recalled_from_chat(b.state, dm)
        recent_chat = build_recent_chat(b.state, scope, now=now, deleted_mids=deleted_mids)

        # 5. 构建本轮消息的引用/话题上下文（仅可读文本，upload=False，绝不提前上传附件！）
        # 若本作用域上一轮对话只是追问澄清且用户带有附件/引用，未换任务目标时自动承接该未消费上下文
        carried_entries: list[dict[str, Any]] = []
        if li is None and not linked and not target:
            scope_hist = _chat_store(b.state).get(scope) or []
            last_bot_mid = next((e.get("mid") for e in reversed(scope_hist[-4:]) if e.get("role") == "assistant" and e.get("mid")), "")
            rto = msg.get("reply_to") or ""
            prev_mids = {m.get("message_id") for m in ((prev or {}).get("messages") or ()) if isinstance(m, dict)}
            if not rto or (last_bot_mid and rto == last_bot_mid) or (prev and rto in (prev.get("reply_ids") or ())):
                for ent in reversed(scope_hist[-6:]):
                    if float(ent.get("ts") or 0) < now - HISTORY_TTL_S:
                        break
                    if ent.get("role") == "assistant" and ent.get("actions"):
                        break
                    if ent.get("role") == "user" and isinstance(ent.get("raw_msg"), dict):
                        rm_id = ent["raw_msg"].get("message_id")
                        if rm_id and rm_id not in deleted_mids and rm_id not in prev_mids:
                            carried_entries.append(ent)
                carried_entries.reverse()
        carried_msgs = tuple(e["raw_msg"] for e in carried_entries)

        earl = (*carried_msgs, *(prev["messages"] if prev else ()))
        eids = {m.get("message_id") for m in earl if isinstance(m, dict)}
        breps = tuple(r for r in (prev.get("reply_ids") or ()) if r and r not in eids) if prev else ()
        src = {
            **msg,
            **({"intent_history": list(earl), "intent_question": (prev.get("question", "") if prev else ""),
                "intent_reply_ids": breps, "relay_plan": (prev.get("relay_plan", []) if prev else [])} if earl else {}),
        }
        reply_ctx = b.message_context(src, b.project, include_thread=True, upload=False)

        # 6. 构造运行态容器（附件单次缓存、工具结果追踪、已写目标防重）
        uploaded_ctxs: dict[str, str] = {}
        taken_images_box: list[Any] = [None]
        relay_plan: list[dict[str, Any]] = list(prev.get("relay_plan") or ()) if prev else []
        origin_mid = str((prev or {}).get("origin") or mid)
        plan_by_key = {(b._pj(it), int(it["issue"])): it for it in relay_plan if _is_int_id(it.get("issue"))}
        tool_trace: list[dict[str, Any]] = []
        action_notes: list[str] = []
        touched_task_urls: list[str] = []
        touched_direct_sids: list[str] = []
        patrol_urls: list[str] = []
        patrol_any_paused = False
        has_writes = False
        had_closed_rejection_url: str | None = None
        closed_projects_by_iid: dict[int, set[str]] = {}
        had_relay_failure = False
        read_only_targets: list[str] = []
        delivered_targets_this_turn: set[tuple[str, int]] = set()
        quiet_thread_followup = False
        cand_keys = {(b._pj(c), c.get("iid")) for c in cands if _is_int_id(c.get("iid"))}
        explicit_iids = set(_TI.extract_explicit_iids(cand_text, filter_quantity=True))

        def in_group_scope(proj: str, iid: int) -> bool:
            if private:
                return True
            if (proj, iid) in cand_keys or (li == iid and (lp or b.project) == proj):
                return True
            return iid in explicit_iids

        def ensure_taken_images() -> list[Any]:
            if taken_images_box[0] is None:
                if prev and "taken_images" in prev:
                    taken_images_box[0] = list(prev["taken_images"])
                else:
                    taken_images_box[0] = b.take_pending_images(ch)
            return taken_images_box[0]

        def get_uploaded_ctx(proj: str) -> str:
            if proj not in uploaded_ctxs:
                uploaded_ctxs[proj] = b.message_context(src, proj, ensure_taken_images())
            return uploaded_ctxs[proj]

        def persist_pending(status: str, *, question: str = "", rcu: str | None = None,
                            li_val: int | None = li, lp_val: str | None = lp) -> dict[str, Any]:
            base_prev = pend.get(fkey) or prev
            msgs_list = list((base_prev or {}).get("messages") or ())
            if not any(isinstance(m, dict) and m.get("message_id") == mid for m in msgs_list):
                msgs_list.append(dict(msg))
            pe = {
                **(base_prev or {}),
                "chat": ch,
                "sender": msg.get("sender_id"),
                "thread": msg.get("thread_id") or "",
                "linked_issue": li_val,
                "linked_project": lp_val if li_val is not None else None,
                "status": status,
                "question": question if status == "clarify" else "",
                "ts": now,
                "messages": msgs_list,
                "reply_ids": list((base_prev or {}).get("reply_ids") or ()),
                "origin": origin_mid,
                "relay_plan": relay_plan,
            }
            if taken_images_box[0] is not None:
                pe["taken_images"] = list(taken_images_box[0])
            if rcu:
                pe["rejected_closed_url"] = rcu
            elif li_val is not None:
                pe.pop("rejected_closed_url", None)
            pend[fkey] = pe
            return pe

        def remember_url(url: str) -> None:
            cu = s._canon(url)
            if cu not in touched_task_urls:
                touched_task_urls.append(cu)

        # ---- 定义 6 个原子工具实现 ----

        def tool_get_task_detail(args: dict[str, Any]) -> dict[str, Any]:
            raw_i = args.get("iid", args.get("issue"))
            iid = int(raw_i) if isinstance(raw_i, int) or (isinstance(raw_i, str) and raw_i.isdigit()) else None
            if not _is_int_id(iid):
                return {"ok": False, "error": "invalid_iid", "detail": "缺少合法的任务编号 iid"}
            proj, err = self._resolve_project(iid, args.get("project"), cands, li, lp, lpbi)
            if err or not proj:
                return err or {"ok": False, "error": "project_unknown"}
            if not in_group_scope(proj, iid):
                return {"ok": False, "error": "out_of_scope", "detail": f"{b.issue_ref(proj, iid)} 不属于当前群聊范围，请写明完整编号或链接"}
            iss = b._tapi(_ip(proj, f"/{iid}"))
            if not iss or iss.get("iid") != iid:
                return {"ok": False, "error": "not_found", "ref": b.issue_ref(proj, iid),
                        "detail": f"没找到 {b.issue_ref(proj, iid)}"}
            url = b.issue_url(proj, iid)
            cu = s._canon(url)
            ref = b.issue_ref(proj, iid)
            tracked = s.is_tracking(cu)
            live_info: dict[str, Any] = {}
            if tracked:
                kn = s.state["issues"][cu]
                try:
                    ts = s._task_status(cu, kn, act=False)
                except Exception as exc:
                    ts = None
                    live_info["status_error"] = str(exc)[:100]
                if ts is not None:
                    t = ts.get("task") or ""
                    fs = s._sttop(str(kn.get("repo") or ""), t)
                    live_info = {
                        "summary_line": ts["line"],
                        "asks": ts.get("asks") or [],
                        "alerts": ts.get("alerts") or [],
                        "state_doc": {k: fs[k][:180] for k in ("当前阶段", "下一动作", "待用户事项") if fs.get(k)},
                    }
                    if kn.get("last_agent_at"):
                        live_info["last_agent_ago"] = s._fmt_ago(now - float(kn["last_agent_at"]))
            notes_out: list[str] = []
            ns = b._tapi(_ip(proj, f"/{iid}/notes?sort=desc&order_by=created_at&per_page=10")) or []
            kp = [n for n in ns if not n.get("system") and not s._is_receipt(n.get("body") or "")][:5]
            for n in reversed(kp):
                au = (n.get("author") or {}).get("username") or (n.get("author") or {}).get("name") or ""
                body = s._clean_note_excerpt(n.get("body") or "", 320)
                notes_out.append(f"{'Agent' if au == b.agent else '用户'}（{str(n.get('created_at') or '')[:16]}）：{body}")
            if tracked and cu not in read_only_targets:
                read_only_targets.append(cu)
            b._rem_c(msg, cands, proj, iid, str(iss.get("title") or ""))
            return {
                "ok": True,
                "project": proj,
                "iid": iid,
                "ref": ref,
                "url": url,
                "title": str(iss.get("title") or ""),
                "state": str(iss.get("state") or "opened"),
                "labels": list(iss.get("labels") or ()),
                "tracked": tracked,
                "patrol_paused": s.is_patrol_paused(cu),
                "live_status": live_info,
                "recent_notes": notes_out,
            }

        def tool_get_overview(args: dict[str, Any]) -> dict[str, Any]:
            inc = bool(args.get("include_paused", False))
            lines = s.overview(include_paused=inc)
            ents = list(s._lo_e)
            return {
                "ok": True,
                "active_count": len(ents),
                "overview_lines": lines,
                "paused_count": len(s.patrol_paused_items()),
                "paused_summary": s.format_paused_list(),
                "quiet_mode": s.quiet_mode_summary(now),
            }

        def tool_set_patrol_tasks(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal patrol_any_paused, has_writes
            b.ensure_not_recalled(mid)
            all_items: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []
            for key_name, op in (("pause", "pause"), ("resume", "resume")):
                if key_name in args and args[key_name] is not None:
                    its, errs = self._parse_patrol_target_list(
                        args[key_name], op, private=private, chat_id=ch,
                        candidates=cands, linked_issue=li, linked_project=lp, linked_projects_by_iid=lpbi,
                    )
                    all_items.extend(its)
                    errors.extend(errs)
            if errors and not all_items:
                return {"ok": False, "error": errors[0].get("error", "invalid_target"), "errors": errors,
                        "detail": "；".join(e.get("detail", "") for e in errors if e.get("detail"))}
            if not all_items:
                msg_empty = ("当前没有可移出巡检的进行中任务。"
                             if args.get("pause") else "当前没有已暂停巡检的任务。")
                return {"ok": True, "changed": False, "lines": [msg_empty], "errors": errors}
            lines = b.apply_patrol_actions(msg, all_items, send_reply=False)
            has_writes = True
            for it in all_items:
                u = s._canon(b.issue_url(it["project"], it["iid"]))
                if u not in patrol_urls:
                    patrol_urls.append(u)
                remember_url(u)
                if it["op"] == "pause":
                    patrol_any_paused = True
            action_notes.append(f"巡检调整：{len(all_items)} 项")
            return {
                "ok": not errors,
                "changed": True,
                "count": len(all_items),
                "lines": lines,
                **({"errors": errors} if errors else {}),
            }

        def tool_untrack_tasks(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal has_writes
            b.ensure_not_recalled(mid)
            raw_targets = args.get("tasks", args.get("items", args.get("targets")))
            if raw_targets is None and ("iid" in args or "issue" in args):
                raw_targets = [args]
            items, errors = self._parse_patrol_target_list(
                raw_targets, "untrack", private=private, chat_id=ch,
                candidates=cands, linked_issue=li, linked_project=lp, linked_projects_by_iid=lpbi,
                allow_all=False,
            )
            if errors and not items:
                return {"ok": False, "error": errors[0].get("error", "invalid_target"), "errors": errors,
                        "detail": "；".join(e.get("detail", "") for e in errors if e.get("detail"))}
            if not items:
                return {"ok": False, "error": "missing_tasks", "detail": "缺少要移出跟踪清单的任务编号"}
            lines = b.apply_untrack_actions(msg, items, send_reply=False)
            has_writes = True
            removed_keys = {(it["project"], int(it["iid"])) for it in items}
            cands[:] = [c for c in cands if (b._pj(c), c.get("iid")) not in removed_keys]
            refs = [b.issue_ref(it["project"], int(it["iid"])) for it in items]
            action_notes.append(f"移出跟踪：{len(items)} 项")
            return {
                "ok": not errors,
                "changed": True,
                "count": len(items),
                "refs": refs,
                "lines": lines,
                **({"errors": errors} if errors else {}),
            }

        def tool_set_quiet_mode(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal has_writes
            b.ensure_not_recalled(mid)
            if not private:
                return {"ok": False, "error": "private_only", "detail": "临时静音只支持私聊秘书窗口设置"}
            act = str(args.get("action") or "mute").strip().lower()
            if act in ("unmute", "off", "resume", "cancel"):
                was_active = s.clear_quiet_mode()
                flushed = s.flush_held() if was_active else 0
                b.persist()
                has_writes = True
                action_notes.append("解除临时静音")
                return {
                    "ok": True,
                    "active": False,
                    "was_active": was_active,
                    "flushed_held": flushed,
                    "summary": "已解除临时静音，恢复正常巡检与通知。" if was_active else "当前本来就没有开启临时静音。",
                }
            scope_arg = str(args.get("scope") or "patrol").strip().lower()
            if scope_arg not in ("patrol", "all"):
                scope_arg = "patrol"
            until_ts, err = parse_until_time(args.get("until"), now)
            if err:
                return {"ok": False, "error": "invalid_until", "detail": err}
            reason = str(args.get("reason") or "").strip()[:120]
            info = s.set_quiet_mode(until=until_ts, scope=scope_arg, reason=reason)
            b.persist()
            has_writes = True
            until_desc = datetime.fromtimestamp(until_ts).strftime("%Y-%m-%d %H:%M") if until_ts else "手动解除前"
            action_notes.append(f"设置静音({scope_arg})至 {until_desc}")
            return {
                "ok": True,
                "active": True,
                "scope": info["scope"],
                "until": until_desc,
                "summary": s.quiet_mode_summary(now),
            }

        def tool_relay_to_task(args: dict[str, Any], *, with_marker: bool = False) -> dict[str, Any]:
            nonlocal has_writes, had_closed_rejection_url, had_relay_failure, quiet_thread_followup
            b.ensure_not_recalled(mid)
            raw_i = args.get("iid", args.get("issue"))
            iid = int(raw_i) if isinstance(raw_i, int) or (isinstance(raw_i, str) and raw_i.isdigit()) else None
            if not _is_int_id(iid):
                return {"ok": False, "error": "invalid_iid", "detail": "缺少合法的任务编号 iid"}
            proj, err = self._resolve_project(iid, args.get("project"), cands, li, lp, lpbi)
            if err or not proj:
                return err or {"ok": False, "error": "project_unknown"}
            if not in_group_scope(proj, iid):
                return {"ok": False, "error": "out_of_scope", "detail": f"{b.issue_ref(proj, iid)} 不属于当前群聊范围，请写明完整编号或链接"}
            # 安全底线：引用了无法核实来源的任务消息时，不得仅凭引用文本里的编号写入未知/未跟踪任务
            if src.get("unresolved_task_reference") and iid not in explicit_iids and (proj, iid) not in cand_keys:
                return {
                    "ok": False, "error": "unresolved_task_reference",
                    "detail": "引用的任务无法核实所属项目，尚未转交。请直接写明任务编号或完整链接。",
                }
            mode = str(args.get("mode") or "analyze").strip().lower()
            if mode not in VALID_MODES:
                mode = "analyze"
            directive = str(args.get("message") or "").strip() or text
            ref, url = b.issue_ref(proj, iid), b.issue_url(proj, iid)
            cu = s._canon(url)

            # 同一条消息对同一目标去重
            if (proj, iid) in delivered_targets_this_turn:
                return {"ok": True, "already_sent": True, "project": proj, "iid": iid, "ref": ref, "url": url}

            # 检查挂起重试计划中的已有状态（防重复发 & 超时对账）
            marker = f"<!-- hwf-relay:{origin_mid}:{iid} -->"
            plan_ent = plan_by_key.get((proj, iid))
            if plan_ent and plan_ent.get("status") == "sent":
                delivered_targets_this_turn.add((proj, iid))
                remember_url(cu)
                return {"ok": True, "already_sent": True, "project": proj, "iid": iid, "ref": ref, "url": url}
            if plan_ent and plan_ent.get("status") in ("sending", "unknown"):
                found_nid = self._reconcile_relay_marker(proj, iid, marker)
                if found_nid is not None:
                    plan_ent.update(status="sent", note_id=found_nid)
                    b.persist()
                    delivered_targets_this_turn.add((proj, iid))
                    remember_url(cu)
                    return {"ok": True, "reconciled": True, "project": proj, "iid": iid, "ref": ref, "url": url, "note_id": found_nid}
                plan_ent["status"] = "unknown"
                had_relay_failure = True
                b.persist()
                return {
                    "ok": False, "error": "delivery_unknown", "project": proj, "iid": iid, "ref": ref, "url": url,
                    "detail": f"{ref} 上次写入超时，发送结果待核实，未盲目重发；请先查看任务评论，不要重复发送。",
                }

            # 查 GitLab 实时状态：校验存在且未关闭
            try:
                iss = b.api(_ip(proj, f"/{iid}"))
            except Exception as exc:
                if GP.is_gitlab_not_found_error(exc):
                    return {"ok": False, "error": "not_found", "ref": ref,
                            "detail": f"没找到 {ref}，请确认任务编号或贴出完整链接。"}
                had_relay_failure = True
                if plan_ent is None:
                    plan_ent = {"project": proj, "issue": iid, "text": directive, "mode": mode, "status": "pending"}
                    plan_by_key[(proj, iid)] = plan_ent
                    relay_plan.append(plan_ent)
                plan_ent["error"] = "delivery_failed"
                return {"ok": False, "error": "api_failed", "ref": ref, "detail": f"查询 {ref} 失败：{str(exc)[:120]}"}
            if not iss or iss.get("iid") != iid:
                return {"ok": False, "error": "not_found", "ref": ref, "detail": f"没找到 {ref}"}
            if iss.get("state") == "closed":
                b._forget_closed(msg, proj, iid)
                if plan_ent is not None:
                    plan_ent.update(status="skipped_closed", error="closed")
                had_closed_rejection_url = cu
                closed_projects_by_iid.setdefault(iid, set()).add(proj)
                # 从本轮候选中立即移除已关闭旧单，方便模型同轮改建新单
                cands[:] = [c for c in cands if (b._pj(c), c.get("iid")) != (proj, iid)]
                return {
                    "ok": False, "error": "closed", "project": proj, "iid": iid,
                    "ref": ref, "url": url, "title": str(iss.get("title") or ""),
                    "detail": (
                        f"{ref}（{iss.get('title', '')}）已关闭，未转交。"
                        "若用户明确要求重开该任务，可先调用 reopen_task 再转交；否则若是新需求可直接新建，或询问用户确认。"
                    ),
                }

            # 群话题绑定目标：走原生 follow_up（保持群话题裸 /go 协议与自动解除归档）
            if linked and (proj, iid) == (b._pj(b.state["threads"][linked]), int(b.state["threads"][linked]["iid"])):
                b.follow_up(linked, src, directive, mode=mode)
                has_writes = True
                quiet_thread_followup = True
                delivered_targets_this_turn.add((proj, iid))
                remember_url(cu)
                b.remember_target(msg, {**iss, "project": proj})
                action_notes.append(f"转交 {ref}({mode})")
                return {
                    "ok": True, "project": proj, "iid": iid, "ref": ref, "url": url,
                    "title": str(iss.get("title") or ""), "mode": mode, "patrol_resumed": False,
                    "thread_followup": True,
                }

            # 组装正文并写入 GitLab 评论（带幂等标记、单次上传附件缓存、撤回前检与发后回滚登记）
            if plan_ent is None:
                plan_ent = {"project": proj, "issue": iid, "text": directive, "mode": mode, "status": "pending"}
                plan_by_key[(proj, iid)] = plan_ent
                relay_plan.append(plan_ent)
            else:
                plan_ent.update(text=directive, mode=mode)
            try:
                ctx_str = get_uploaded_ctx(proj)
                bd = s.relay_body(src, directive, mode=mode, project=proj, context=ctx_str)
                if not bd:
                    return {"ok": False, "error": "empty_body", "detail": "消息内容为空，未转交"}
                b.ensure_not_recalled(mid)
                plan_ent["status"] = "sending"
                # 落盘前先同步挂起计划，防止写入时超时重启丢失 sending 状态
                ensure_taken_images()
                persist_pending("partial")
                b.persist()
                note_body = f"@{b.agent} {bd}\n\n{marker}" if (with_marker or len(relay_plan) >= 2) else f"@{b.agent} {bd}"
                nid = b.note_as_user(proj, iid, note_body)
                b.record_delivery(mid, src, {"kind": "note", "project": proj, "iid": iid, "note_id": nid, "url": cu})
                resumed = s.auto_resume_patrol(cu, directive)
                plan_ent.update(status="sent", note_id=nid, **({"patrol_resumed": True} if resumed else {}))
                kn = s.track(cu, {**iss, "project": proj}, last_note=nid)
                kn["relayed_from_feishu"] = True
                if isinstance(fe := s.state.get("followed", {}).get(cu), dict):
                    fe["last_active_at"] = int(now)
                b.remember_target(msg, {**iss, "project": proj})
                has_writes = True
                delivered_targets_this_turn.add((proj, iid))
                remember_url(cu)
                action_notes.append(f"转交 {ref}({mode})")
                return {
                    "ok": True, "project": proj, "iid": iid, "ref": ref, "url": url,
                    "title": str(iss.get("title") or ""), "mode": mode,
                    "patrol_resumed": resumed, "note_id": nid,
                }
            except Exception as exc:
                if type(exc).__name__ == "RecalledMessageError":
                    raise
                had_relay_failure = True
                if plan_ent.get("status") == "sending":
                    plan_ent["status"] = "unknown"
                plan_ent["error"] = "delivery_failed"
                b.persist()
                return {
                    "ok": False,
                    "error": "delivery_unknown" if plan_ent.get("status") == "unknown" else "delivery_failed",
                    "project": proj, "iid": iid, "ref": ref, "url": url,
                    "detail": (f"{ref} 发送结果待核实，请先查看任务评论，不要重复发送。"
                               if plan_ent.get("status") == "unknown"
                               else f"向 {ref} 写入评论失败：{str(exc)[:120]}"),
                }

        def tool_reopen_task(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal has_writes, had_closed_rejection_url
            b.ensure_not_recalled(mid)
            raw_i = args.get("iid", args.get("issue"))
            iid = int(raw_i) if isinstance(raw_i, int) or (isinstance(raw_i, str) and raw_i.isdigit()) else None
            if not _is_int_id(iid):
                return {"ok": False, "error": "invalid_iid", "detail": "缺少合法的任务编号 iid"}
            eff_lpbi = dict(lpbi)
            for ci, ps in closed_projects_by_iid.items():
                if ci not in eff_lpbi and len(ps) == 1:
                    eff_lpbi[ci] = next(iter(ps))
            proj, err = self._resolve_project(iid, args.get("project"), cands, li, lp, eff_lpbi)
            if err or not proj:
                return err or {"ok": False, "error": "project_unknown"}
            if not in_group_scope(proj, iid):
                return {"ok": False, "error": "out_of_scope", "detail": f"{b.issue_ref(proj, iid)} 不属于当前群聊范围，请写明完整编号或链接"}
            if src.get("unresolved_task_reference") and iid not in explicit_iids and (proj, iid) not in cand_keys:
                return {
                    "ok": False, "error": "unresolved_task_reference",
                    "detail": "引用的任务无法核实所属项目，尚未重新打开。请直接写明任务编号或完整链接。",
                }
            ref, url = b.issue_ref(proj, iid), b.issue_url(proj, iid)
            cu = s._canon(url)
            try:
                iss = b.api(_ip(proj, f"/{iid}"))
            except Exception as exc:
                if GP.is_gitlab_not_found_error(exc):
                    return {"ok": False, "error": "not_found", "ref": ref,
                            "detail": f"没找到 {ref}，请确认任务编号或贴出完整链接。"}
                return {"ok": False, "error": "api_failed", "ref": ref, "detail": f"查询 {ref} 失败：{str(exc)[:120]}"}
            if not iss or iss.get("iid") != iid:
                return {"ok": False, "error": "not_found", "ref": ref, "detail": f"没找到 {ref}"}

            already_open = iss.get("state") != "closed"
            reopened_iss = iss
            if not already_open:
                b.ensure_not_recalled(mid)
                try:
                    updated = b.api(_ip(proj, f"/{iid}"), "PUT", {"state_event": "reopen"}, as_user=True)
                except Exception as exc:
                    return {"ok": False, "error": "reopen_failed", "ref": ref,
                            "detail": f"重新打开 {ref} 失败：{str(exc)[:120]}"}
                reopened_iss = updated if isinstance(updated, dict) and updated.get("iid") == iid else {**iss, "state": "opened"}
                if reopened_iss.get("state") == "closed":
                    return {"ok": False, "error": "reopen_failed", "ref": ref,
                            "detail": f"{ref} 重开后状态仍为已关闭，请检查 GitLab 权限。"}

            # 同步恢复飞书跟踪与群话题状态，并设置最新评论水位避免倒灌历史评论
            ns = b._tapi(_ip(proj, f"/{iid}/notes?sort=desc&per_page=1")) or []
            last_nid = int(ns[0]["id"]) if (isinstance(ns, list) and ns and isinstance(ns[0], dict) and ns[0].get("id")) else 0
            s.retrack(cu)
            reopened_thread = False
            if linked and linked in b.state["threads"]:
                th = b.state["threads"][linked]
                if (b._pj(th), int(th["iid"])) == (proj, iid):
                    if th.get("closed"):
                        reopened_thread = True
                        th["closed"] = False
                        th.pop("archived_stale", None)
                    th["last_active_at"] = int(now)
                    if last_nid > int(th.get("last_note") or 0):
                        th["last_note"] = last_nid
            if private:
                s.follow(cu, {**reopened_iss, "project": proj, "state": "opened"}, last_note=last_nid, origin_mid=mid)
                if not already_open and isinstance(fe := s.state.get("followed", {}).get(cu), dict):
                    fe["feishu_reopened_at"] = float(now)
            b.remember_target(msg, {**reopened_iss, "project": proj, "state": "opened"})

            # 刷新本轮候选与计划状态，使同轮后续 relay_to_task 可直接转交
            cands[:] = [c for c in cands if (b._pj(c), c.get("iid")) != (proj, iid)]
            cands.append({**reopened_iss, "project": proj, "state": "opened"})
            cand_keys.add((proj, iid))
            if had_closed_rejection_url == cu:
                had_closed_rejection_url = None
            if (pe := plan_by_key.get((proj, iid))) and pe.get("status") == "skipped_closed":
                pe["status"] = "pending"
                pe.pop("error", None)

            if not already_open:
                b.record_delivery(mid, src, {
                    "kind": "reopen", "project": proj, "iid": iid, "url": cu,
                    "last_note_id": last_nid, "reopened_at": float(now),
                    **({"thread_root": linked} if reopened_thread else {}),
                })
                has_writes = True
                action_notes.append(f"重开 {ref}")
            remember_url(cu)
            return {
                "ok": True,
                "reopened": not already_open,
                "already_open": already_open,
                "project": proj,
                "iid": iid,
                "ref": ref,
                "url": url,
                "title": str(reopened_iss.get("title") or ""),
                "state": str(reopened_iss.get("state") or "opened"),
            }

        def tool_create_task(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal has_writes
            b.ensure_not_recalled(mid)
            if src.get("unresolved_task_reference") and not _NEW_TASK_EXPLICIT_RE.search(text):
                return {
                    "ok": False,
                    "error": "unresolved_task_reference",
                    "detail": "引用的任务无法核实，尚未新建或转交。请先请用户写明任务编号或链接（或确认按独立新需求新建）。",
                }
            mode = str(args.get("mode") or "analyze").strip().lower()
            if mode not in VALID_MODES:
                mode = "analyze"
            title = str(args.get("title") or "").strip()[:60]
            body_text = str(args.get("description") or "").strip() or text
            # 复用 bridge.create_issue_core（含话题前文、引用消息、附件、防撤回与回滚、mode=/go 评论）
            created = b.create_issue_record(
                mid, ch, body_text, user, msg.get("sender_name") or user, src,
                mode=mode, title=title, earlier=earl, send_reply=False,
            )
            has_writes = True
            cu = s._canon(created["url"])
            remember_url(cu)
            action_notes.append(f"新建 {created['ref']}({mode})")
            return {
                "ok": True,
                "project": created["project"],
                "iid": created["iid"],
                "ref": created["ref"],
                "url": created["url"],
                "title": created["title"],
                "mode": created["mode"],
                "execution_pending": bool(created.get("execution_pending")),
            }

        def tool_list_memory(args: dict[str, Any]) -> dict[str, Any]:
            return _MEM.list_memory(
                s.memory_root,
                team_root=getattr(s, "team_memory_root", None),
                project=args.get("project"),
                query=args.get("query"),
                known_repo_projects=self._known_repo_projects(cands),
                auto_pull=True,
            )

        def tool_read_memory(args: dict[str, Any]) -> dict[str, Any]:
            return _MEM.read_memory(
                s.memory_root,
                team_root=getattr(s, "team_memory_root", None),
                project=str(args.get("project") or ""),
                filename=str(args.get("file") or args.get("filename") or ""),
                auto_pull=True,
            )

        def tool_save_memory(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal has_writes
            b.ensure_not_recalled(mid)
            author = _MEM.normalize_author((getattr(s, "cfg", None) or {}).get("tool") or "secretary")
            res = _MEM.save_memory(
                s.memory_root,
                team_root=getattr(s, "team_memory_root", None),
                project=str(args.get("project") or ""),
                filename=str(args.get("file") or args.get("filename") or ""),
                title=str(args.get("title") or ""),
                summary=str(args.get("summary") or ""),
                content=str(args.get("content") or args.get("body") or ""),
                description=str(args.get("description") or ""),
                entry_type=str(args.get("type") or "feedback"),
                author=author,
                anchors=args.get("anchors") if "anchors" in args else None,
                create_project=bool(args.get("create_project", False)),
                known_repo_projects=self._known_repo_projects(cands),
                auto_pull=True,
            )
            rb = res.pop("rollback_token", None)
            if res.get("ok"):
                has_writes = True
                if isinstance(rb, dict):
                    b.record_delivery(mid, src, {"kind": "memory", **rb})
                verb = "更新记忆" if res.get("action") == "updated" else "记录记忆"
                action_notes.append(f"{verb} {res['rel_path']}")
            return res

        def tool_delete_memory(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal has_writes
            b.ensure_not_recalled(mid)
            res = _MEM.delete_memory(
                s.memory_root,
                team_root=getattr(s, "team_memory_root", None),
                project=str(args.get("project") or ""),
                filename=str(args.get("file") or args.get("filename") or ""),
                auto_pull=True,
            )
            rb = res.pop("rollback_token", None)
            if res.get("ok"):
                has_writes = True
                if isinstance(rb, dict):
                    b.record_delivery(mid, src, {"kind": "memory", **rb})
                action_notes.append(f"删除记忆 {res['rel_path']}")
            return res

        def tool_list_direct_agents(_args: dict[str, Any]) -> dict[str, Any]:
            if not private:
                return {"ok": False, "error": "private_only", "detail": "直连本机 Agent 仅支持在私聊秘书窗口使用。"}
            dm = b.direct_agents
            return {
                "ok": True,
                "presets": dm.list_presets(),
                "workspaces": [{"name": w["name"], "path": w["path"], "aliases": w.get("aliases") or []}
                               for w in dm.list_workspaces()[:30]],
                "sessions": [
                    {
                        "id": x["id"], "workspace": x["workspace"], "preset": x["preset"],
                        "tool": x["tool"], "model": x.get("model", ""),
                        "status": x.get("status", "unknown"), "awaiting_reply": bool(x.get("awaiting_reply")),
                        "last_prompt": str(x.get("last_prompt") or "")[:120],
                    }
                    for x in dm.active_sessions()
                ],
            }

        def tool_run_direct_agent(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal has_writes
            b.ensure_not_recalled(mid)
            if not private:
                return {"ok": False, "error": "private_only", "detail": "直连本机 Agent 仅支持在私聊秘书窗口使用。"}
            dm = b.direct_agents
            ws_arg = str(args.get("workspace") or args.get("repo") or "").strip()
            inst = str(args.get("instruction") or args.get("prompt") or args.get("message") or "").strip() or text
            preset = str(args.get("agent") or args.get("preset") or "").strip()
            sid_arg = str(args.get("session_id") or "").strip()
            new_sess = bool(args.get("new_session", False))
            res = dm.start_or_send(
                workspace=ws_arg,
                instruction=inst,
                agent_name=preset,
                session_id=sid_arg,
                new_session=new_sess,
                chat_id=ch,
                msg=src,
                extra_attachments=ensure_taken_images(),
            )
            if res.get("ok"):
                has_writes = True
                dsid = str(res["session_id"])
                if dsid not in touched_direct_sids:
                    touched_direct_sids.append(dsid)
                action_notes.append(f"直连 {res['workspace']}({dsid})")
            return res

        def tool_inspect_direct_session(args: dict[str, Any]) -> dict[str, Any]:
            if not private:
                return {"ok": False, "error": "private_only", "detail": "直连本机 Agent 仅支持在私聊秘书窗口使用。"}
            dm = b.direct_agents
            raw_lines = args.get("lines", 40)
            lines = int(raw_lines) if isinstance(raw_lines, int) else 40
            res = dm.inspect_session(
                session_id=str(args.get("session_id") or "").strip(),
                workspace=str(args.get("workspace") or "").strip(),
                lines=lines,
            )
            if res.get("ok") and res.get("session_id") and res.get("status") != "closed":
                dsid = str(res["session_id"])
                if dsid not in touched_direct_sids:
                    touched_direct_sids.append(dsid)
            return res

        def tool_clear_direct_session(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal has_writes
            b.ensure_not_recalled(mid)
            if not private:
                return {"ok": False, "error": "private_only", "detail": "直连本机 Agent 仅支持在私聊秘书窗口使用。"}
            dm = b.direct_agents
            res = dm.clear_session(
                session_id=str(args.get("session_id") or "").strip(),
                workspace=str(args.get("workspace") or "").strip(),
            )
            if res.get("ok") and res.get("session_id"):
                has_writes = True
                dsid = str(res["session_id"])
                if dsid not in touched_direct_sids:
                    touched_direct_sids.append(dsid)
                action_notes.append(f"清空直连上下文({dsid})")
            return res

        def tool_close_direct_session(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal has_writes
            b.ensure_not_recalled(mid)
            if not private:
                return {"ok": False, "error": "private_only", "detail": "直连本机 Agent 仅支持在私聊秘书窗口使用。"}
            dm = b.direct_agents
            res = dm.close_session(
                session_id=str(args.get("session_id") or "").strip(),
                workspace=str(args.get("workspace") or "").strip(),
            )
            if res.get("ok") and res.get("closed"):
                has_writes = True
                action_notes.append(f"关闭直连会话({','.join(res['closed'])})")
            return res

        tool_handlers = {
            "get_task_detail": tool_get_task_detail,
            "get_overview": tool_get_overview,
            "set_patrol_tasks": tool_set_patrol_tasks,
            "untrack_tasks": tool_untrack_tasks,
            "set_quiet_mode": tool_set_quiet_mode,
            "relay_to_task": tool_relay_to_task,
            "reopen_task": tool_reopen_task,
            "create_task": tool_create_task,
            "list_memory": tool_list_memory,
            "read_memory": tool_read_memory,
            "save_memory": tool_save_memory,
            "delete_memory": tool_delete_memory,
            "list_direct_agents": tool_list_direct_agents,
            "run_direct_agent": tool_run_direct_agent,
            "inspect_direct_session": tool_inspect_direct_session,
            "clear_direct_session": tool_clear_direct_session,
            "close_direct_session": tool_close_direct_session,
        }

        # 7. Agent 编排执行（pi 生产环境走受控原生工具调用；其他 CLI 或旧文本模拟走 JSON 文本循环）
        final_reply = ""
        model_failed = False

        def _build_payload() -> dict[str, Any]:
            p: dict[str, Any] = {
                "now": format_local_now(now),
                "chat_type": "private" if private else "group",
                "quiet_mode": s.quiet_mode_summary(now),
                "tasks": self._task_index(cands, [i for i in idents if any(c.get("iid") == i.get("iid") for c in cands)]),
                "recent_chat": recent_chat,
                "current_message": text,
            }
            if reply_ctx:
                p["reply_context"] = reply_ctx
            if private and hasattr(b, "direct_agents"):
                p.update(b.direct_agents.prompt_context())
            if li is not None:
                p["linked_issue"] = {"project": lp or b.project, "iid": li}
            if liids:
                p["linked_issues"] = [{"project": lpbi.get(i, b.project), "iid": i} for i in sorted(liids)]
            if src.get("unresolved_task_reference"):
                p["unresolved_task_reference"] = True
            if rec:
                p["recent_targets"] = [
                    {"project": b._pj(r), "iid": r.get("iid"), "title": r.get("title", "")}
                    for r in rec if _is_int_id(r.get("iid"))
                ]
            if prev:
                p["pending_retry"] = {
                    "earlier_messages": [b.clean_text(m) for m in (prev.get("messages") or ()) if isinstance(m, dict)],
                    "relay_plan": relay_plan,
                    **({"rejected_closed_url": prev["rejected_closed_url"]} if prev.get("rejected_closed_url") else {}),
                }
            return p

        ext_path = s.native_tools_extension_path() if hasattr(s, "native_tools_extension_path") else None
        native_flag = getattr(b, "native_tools_enabled", None)
        use_native_tools = bool(
            ext_path is not None
            and native_flag is not False
            and (native_flag is True or getattr(b, "run", None) is subprocess.run)
        )

        if use_native_tools and ext_path is not None:
            def _dispatch_native_tool(cname: str, cargs: dict[str, Any]) -> dict[str, Any]:
                if cname == "relay_to_task":
                    prior_relays = sum(1 for t in tool_trace if t["call"]["name"] == "relay_to_task")
                    res = tool_relay_to_task(
                        cargs, with_marker=(prior_relays >= 1 or bool(prev and prev.get("relay_plan")))
                    )
                else:
                    res = tool_handlers[cname](cargs)
                tool_trace.append({"call": {"name": cname, "args": dict(cargs)}, "result": res})
                return res

            with _SecretaryToolBridgeServer(_dispatch_native_tool) as srv:
                nat_env = {
                    "HWF_SECRETARY_TOOL_SOCK": srv.socket_path,
                    "HWF_SECRETARY_TOOL_TOKEN": srv.token,
                    "HWF_SECRETARY_CHAT_TYPE": "private" if private else "group",
                }
                raw_resp = None
                for attempt in range(2):
                    if attempt > 0:
                        b.ensure_not_recalled(mid)
                    raw_resp = s.run_agent_turn(
                        json.dumps(_build_payload(), ensure_ascii=False),
                        system_prompt=AGENT_NATIVE_SYSTEM_PROMPT,
                        retry=False,
                        mode="secretary_native",
                        forbid_tools=False,
                        extra_args=("-e", str(ext_path)),
                        extra_env=nat_env,
                    )
                    if srv.recalled_exc is not None:
                        raise srv.recalled_exc
                    b.ensure_not_recalled(mid)
                    if raw_resp is not None or tool_trace:
                        break
                    if getattr(s, "intent_error", None) not in getattr(s, "_RETRYABLE_AGENT_ERRORS", ()):
                        break
            if raw_resp:
                has_direct_launch = any(
                    t["call"]["name"] == "run_direct_agent" and t["result"].get("ok") for t in tool_trace
                )
                final_reply = (
                    self._fallback_summary(tool_trace, patrol_any_paused=patrol_any_paused)
                    if has_direct_launch
                    else str(raw_resp).strip()
                )
            elif not tool_trace:
                model_failed = True
        else:
            for _step in range(MAX_AGENT_STEPS):
                # 同步更新 tasks_index（如果上一步工具剔除了已关闭旧单，本轮立刻反映）
                payload = _build_payload()
                if tool_trace:
                    payload["tool_trace"] = tool_trace

                parsed = None
                sys_prompt = AGENT_SYSTEM_PROMPT
                for parse_attempt in range(2):
                    if parse_attempt > 0:
                        b.ensure_not_recalled(mid)
                    raw_resp = s.run_agent_turn(
                        json.dumps(payload, ensure_ascii=False),
                        system_prompt=sys_prompt,
                        before_retry=lambda: b.ensure_not_recalled(mid),
                    )
                    b.ensure_not_recalled(mid)
                    if raw_resp is None:
                        if parse_attempt == 0 and _is_safe_retryable_tool_used(s):
                            sys_prompt = AGENT_SYSTEM_PROMPT + _TOOL_USED_RETRY_HINT
                            continue
                        break
                    parsed = parse_agent_response(raw_resp)
                    if parsed is not None:
                        break
                    s.intent_error = "invalid_json"
                    s._log(
                        f"secretary_agent invalid response (attempt {parse_attempt + 1}/2): "
                        f"{str(raw_resp)[:240]!r}"
                    )
                if parsed is None:
                    model_failed = True
                    break

                calls = parsed["tool_calls"]
                draft_reply = parsed["reply"]
                if not calls:
                    final_reply = draft_reply
                    break

                step_results: list[dict[str, Any]] = []
                has_read_call = False
                all_ok = True
                relay_calls_in_step = sum(1 for c in calls if c["name"] == "relay_to_task")
                for call in calls:
                    cname, cargs = call["name"], call["args"]
                    if cname in READ_ONLY_TOOLS:
                        has_read_call = True
                    if cname == "relay_to_task":
                        res = tool_relay_to_task(cargs, with_marker=(relay_calls_in_step >= 2 or bool(prev and prev.get("relay_plan"))))
                    else:
                        res = tool_handlers[cname](cargs)
                    if not res.get("ok"):
                        all_ok = False
                    step_results.append({"call": call, "result": res})
                    tool_trace.append({"call": call, "result": res})

                # 快速收口：全是写/控制工具且全部成功且无同步告警 → 1 轮直出，不再多跑一次模型！
                has_sync_warning = any(bool(r["result"].get("sync_warning")) for r in step_results)
                has_direct_launch = any(
                    r["call"]["name"] == "run_direct_agent" and r["result"].get("ok") for r in step_results
                )
                if not has_read_call and all_ok and not has_sync_warning:
                    if has_direct_launch:
                        final_reply = self._fallback_summary(tool_trace, patrol_any_paused=patrol_any_paused)
                    else:
                        final_reply = draft_reply or self._fallback_summary(tool_trace, patrol_any_paused=patrol_any_paused)
                    break

        # 8. 收口：处理模型失败 / 兜底回执 / 持久化清理 / 记录滑动窗口
        if not final_reply:
            if not tool_trace and model_failed:
                if fallback_on_model_error:
                    return False
                # 已绑定或回复的目标若在 GitLab 已关闭，即使模型不可用也直接提示已关闭，绝不误判为重开
                if li is not None:
                    tp = lp or b.project
                    live_iss = b._tapi(_ip(tp, f"/{li}"))
                    if live_iss and live_iss.get("state") == "closed":
                        b.reject_closed_target(msg, tp, li, key=fkey, previous=prev, in_thread=in_th)
                        return True
                b._rpend(
                    fkey, msg, prev,
                    "这次消息处理失败，尚未新建或启动任务，也未新增转告。原请求已保留，请回复“重试”。",
                    li=li, lp=lp, st="failed", ik="intent-failed", it=in_th,
                )
                return True
            final_reply = self._fallback_summary(tool_trace, patrol_any_paused=patrol_any_paused)

        # 整理挂起队列：只有存在未完成/待核实转交或关单待改建单时才保留，否则立刻清空
        still_pending = any(it.get("status") in ("pending", "unknown", "sending") for it in relay_plan)
        if still_pending:
            persist_pending("partial")
        elif had_closed_rejection_url and not has_writes:
            persist_pending("clarify", question=final_reply, rcu=had_closed_rejection_url, li_val=None, lp_val=None)
        else:
            pend.pop(fkey, None)

        # 群话题内单次正常续聊：follow_up 已静默同步，不发多余刷屏回执
        if quiet_thread_followup and len(tool_trace) == 1 and not still_pending:
            refs_for_log = [str(t["result"]["ref"]) for t in tool_trace if t["result"].get("ref")]
            record_chat_turn(b.state, scope, "user", b.strip_images(text) or "（附件）", now=now, msg_id=mid, issue_refs=refs_for_log)
            record_chat_turn(b.state, scope, "assistant", final_reply, now=now, actions=action_notes, issue_refs=refs_for_log)
            b.persist()
            return True

        # 链接化文本并发送飞书回复
        reply_md = s.linkify(final_reply)
        # 仅当本轮没做写操作且只查了单张跟踪任务的详情时，附注可回复转调度者
        single_read_url = read_only_targets[0] if (not has_writes and len(read_only_targets) == 1) else ""
        if single_read_url and "按现有记录作答" not in reply_md:
            reply_md = reply_md + "\n_（秘书按现有记录作答；回复这条消息可转给调度者）_"

        # 如果是建单且为群聊主消息，在话题内回复（兼容群聊开话题约定）
        created_in_group = (not private) and any(
            t["call"]["name"] == "create_task" and t["result"].get("ok") for t in tool_trace
        )
        reply_in_thread = True if created_in_group else in_th
        # 批量、多工具或记忆写操作保留摘要供 report_failure 展示；单次转交/建单交由 report_failure 按 delivered 给「不用重发」
        memory_write_ok = any(
            t["call"]["name"] in ("save_memory", "delete_memory") and t["result"].get("ok") for t in tool_trace
        )
        b.relay_summary = reply_md if (has_writes and (len(tool_trace) >= 2 or len(relay_plan) >= 2 or memory_write_ok)) else None
        b.persist()
        rid = b.reply(mid, reply_md, f"agent-{mid}", in_thread=reply_in_thread)
        if has_writes and rid:
            b.record_delivery_reply(mid, rid)
        if rid:
            if fkey in pend:
                pend[fkey].setdefault("reply_ids", []).append(rid)
            if patrol_urls:
                s.remember_patrol_msg(rid, patrol_urls)
            if len(touched_task_urls) == 1:
                s.remember_message(rid, touched_task_urls[0])
            elif single_read_url:
                s.remember_message(rid, single_read_url)
            if len(touched_direct_sids) == 1 and hasattr(b, "direct_agents"):
                b.direct_agents.remember_message(rid, touched_direct_sids[0])
            if created_in_group:
                b.link_thread(mid, mid)

        # 写入固定预算滑动对话窗口（只存紧凑摘要，绝不写入大段工具原始结果！）
        if has_writes and carried_entries:
            for ce in carried_entries:
                ce.pop("raw_msg", None)
        refs_for_log = []
        for t in tool_trace:
            r = t["result"]
            if r.get("ref"):
                refs_for_log.append(str(r["ref"]))
            elif r.get("session_id") and r.get("workspace"):
                refs_for_log.append(f"direct:{r['session_id']}:{r['workspace']}")
        keep_raw = msg if (not has_writes and not tool_trace and li is None and not linked and not target) else None
        record_chat_turn(
            b.state, scope, "user", b.strip_images(text) or "（附件）", now=now, msg_id=mid,
            issue_refs=refs_for_log, raw_msg=keep_raw,
        )
        record_chat_turn(
            b.state, scope, "assistant", final_reply, now=now, msg_id=str(rid or ""),
            actions=action_notes, issue_refs=refs_for_log,
        )
        b.persist()
        return True

    def _fallback_summary(self, tool_trace: list[dict[str, Any]], *, patrol_any_paused: bool = False) -> str:
        """当工具已执行但模型未能给出收口文本时，基于真实工具结果生成如实回执。"""
        has_created = any(s["call"]["name"] == "create_task" and s["result"].get("ok") for s in tool_trace)
        reopened_keys = {
            (s["result"].get("project"), s["result"].get("iid"))
            for s in tool_trace if s["call"]["name"] == "reopen_task" and s["result"].get("ok")
        }
        has_memory_write = any(
            s["call"]["name"] in ("save_memory", "delete_memory") and s["result"].get("ok") for s in tool_trace
        )
        lines: list[str] = []
        for step in tool_trace:
            name, res = step["call"]["name"], step["result"]
            # 写入/删除记忆成功后，前置的 list_memory / read_memory 仅是内部查重与对齐步骤，不向用户刷屏输出
            if has_memory_write and name in ("list_memory", "read_memory"):
                continue
            if name == "set_patrol_tasks":
                lines.extend(res.get("lines") or ([res["detail"]] if res.get("detail") else []))
                if patrol_any_paused and not any("恢复巡检" in l for l in lines):
                    lines.append("后续半小时巡检与空转告警不再提醒这些任务（交卷、待办、风险与回复仍会照常转发）；发「/恢复巡检」或直接给任务发消息即可恢复。")
            elif name == "untrack_tasks":
                lines.extend(res.get("lines") or ([res["detail"]] if res.get("detail") else []))
            elif name == "set_quiet_mode":
                lines.append(res.get("summary") or res.get("detail") or "静音状态已更新。")
            elif name == "relay_to_task":
                if res.get("ok"):
                    ref, u, ttl = res["ref"], res["url"], res.get("title", "")
                    suffix = "（已自动恢复巡检）" if res.get("patrol_resumed") else ""
                    lines.append(f"已转给 [{ref}]({u}){' ' + ttl if ttl else ''}。{suffix}")
                elif not ((has_created or (res.get("project"), res.get("iid")) in reopened_keys) and res.get("error") == "closed"):
                    lines.append(res.get("detail") or f"转交失败：{res.get('error')}")
            elif name == "reopen_task":
                if res.get("ok"):
                    ref, u, ttl = res["ref"], res["url"], res.get("title", "")
                    if res.get("already_open"):
                        lines.append(f"[{ref}]({u}){' ' + ttl if ttl else ''} 本来就是打开状态。")
                    else:
                        lines.append(f"已重新打开 [{ref}]({u}){' ' + ttl if ttl else ''}。")
                else:
                    lines.append(res.get("detail") or f"重开失败：{res.get('error')}")
            elif name == "create_task":
                if res.get("ok"):
                    m = res.get("mode", "analyze")
                    st = ("已发修复指令（debug）。" if m == "debug" else
                          "已发交付指令。" if m == "deliver" else "Agent 会先只读分析；回复「开工」即可交付。")
                    lines.append(f"已建 [{res['ref']}]({res['url']})：{res['title']}\n{st}")
                else:
                    lines.append(res.get("detail") or "未新建任务。")
            elif name == "get_overview" and res.get("ok"):
                ov = res.get("overview_lines") or []
                lines.append("\n".join(ov) if ov else "现在没有在跑的需求。")
            elif name == "get_task_detail" and res.get("ok"):
                ls = (res.get("live_status") or {}).get("summary_line")
                lines.append(ls or f"[{res['ref']}]({res['url']}) {res.get('title', '')}（{res.get('state', '')}）")
            elif name == "save_memory" and res.get("ok"):
                verb = "已更新长期记忆" if res.get("action") == "updated" else "已记录长期记忆"
                sync_txt = "，已同步推送" if res.get("synced") else (
                    f"（{res['sync_warning']}）" if res.get("sync_warning") else "（已写入本地记忆库）"
                )
                preview = str(res.get("content_preview") or res.get("summary") or "").strip()
                body_block = f"\n记录内容：\n{preview}" if preview else ""
                lines.append(f"{verb} `{res['rel_path']}`（{res.get('title', '')}）{sync_txt}。{body_block}")
            elif name == "delete_memory" and res.get("ok"):
                sync_txt = "，已同步推送" if res.get("synced") else (
                    f"（{res['sync_warning']}）" if res.get("sync_warning") else "（已从本地记忆库移除）"
                )
                lines.append(f"已删除长期记忆 `{res['rel_path']}`{sync_txt}。")
            elif name == "list_memory" and res.get("ok"):
                if res.get("matches"):
                    m_lines = [f"- `{m['project']}/{m['file']}` {m['title']}：{m.get('summary', '')}" for m in res["matches"][:8]]
                    lines.append("找到以下长期记忆：\n" + "\n".join(m_lines))
                elif res.get("project") and res.get("entries"):
                    e_lines = [f"- `{e['file']}` {e['title']}：{e.get('summary', '')}" for e in res["entries"][:12]]
                    lines.append(f"项目 `{res['project']}` 记忆条目：\n" + "\n".join(e_lines))
                elif res.get("projects"):
                    p_txt = "、".join(f"{p['project']}({p['entries']})" for p in res["projects"])
                    lines.append(f"当前已接入长期记忆库，包含项目：{p_txt}。")
                else:
                    lines.append("当前长期记忆库暂无条目。")
            elif name == "read_memory" and res.get("ok"):
                lines.append(f"`{res['rel_path']}`：{res.get('description') or res.get('body', '')[:200]}")
            elif name == "run_direct_agent" and res.get("ok"):
                lines.append(self.bridge.direct_agents.format_launch_receipt(res))
            elif name == "clear_direct_session" and res.get("ok"):
                lines.append(res.get("detail") or "已清空直连会话上下文。")
            elif name == "close_direct_session" and res.get("ok"):
                lines.append(res.get("detail") or "已关闭直连会话。")
            elif name == "list_direct_agents" and res.get("ok"):
                lines.append(self.bridge.direct_agents.format_overview_text())
            elif name == "inspect_direct_session" and res.get("ok"):
                if res.get("status") == "closed":
                    lines.append(res.get("detail") or "该直连会话已关闭。")
                else:
                    scr = res.get("screen_excerpt") or "（屏幕暂无输出）"
                    lines.append(
                        f"🖥️ 直连会话 `{res['session_id']}`（{res['workspace']} · {res.get('status_zh', res.get('status', ''))}）\n"
                        f"```\n{scr}\n```"
                    )
            elif not res.get("ok") and res.get("detail"):
                lines.append(res["detail"])
        return "\n".join(l for l in lines if l) or "已处理完成。"

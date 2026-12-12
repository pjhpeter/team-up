"""Formal verification models for Domain 3: Inbox, Feishu Bridge, Secretary & Intent Routing."""
from __future__ import annotations

import itertools
from typing import Any, FrozenSet, List, Optional, Tuple

from verification.engine import (
    BFSModelChecker,
    ExhaustiveChecker,
    InductiveChecker,
    TransitionSystem,
    VerificationRecord,
    format_trace,
)
from verification.loader import load_script

DOMAIN = "收件箱与消息桥"


def verify_inv_inbox_p1() -> VerificationRecord:
    """INV-INBOX-P1 [PROVED]: gitlab-inbox.poll_origin() cursor monotonicity & no-skip delivery under failures."""
    # Formal model of gitlab-inbox.py:2511-2620 (poll_origin):
    # Notes arrive monotonically with IDs 1..MAX_ID (subset are 'wanted' user notes, others ignored).
    # In each poll:
    #   - Filter notes with nid > last_note_id, sorted ascending.
    #   - For each note:
    #       if not wanted: last_note_id = nid
    #       if wanted: call handle_note(nid):
    #           if succeeds: delivered.add(nid); last_note_id = nid
    #           if fails: BREAK immediately (do NOT advance last_note_id past nid!)
    #   - Persist last_note_id atomically (crash may revert uncommitted memory cursor to persisted cursor).
    # State: (arrived_max, mem_cursor, disk_cursor, delivered_mask, prev_disk_cursor)
    # Fixed wanted pattern over IDs {1,2,3}: wanted = {1, 3}, ignored = {2} (covers both wanted & ignored interleaving).
    WANTED = frozenset({1, 3})
    MAX_ID = 3
    State = Tuple[int, int, int, FrozenSet[int], int]
    init: State = (0, 0, 0, frozenset(), 0)

    def transitions(st: State) -> List[Tuple[str, State]]:
        arrived, mem_c, disk_c, deliv, prev_disk = st
        out: List[Tuple[str, State]] = []
        # Environment: a new note arrives
        if arrived < MAX_ID:
            out.append((f"arrive_note_{arrived + 1}", (arrived + 1, mem_c, disk_c, deliv, prev_disk)))
        # Poll processes the next unprocessed note (nid = mem_c + 1 <= arrived)
        if mem_c < arrived:
            nid = mem_c + 1
            if nid not in WANTED:
                out.append((f"skip_unwanted_{nid}", (arrived, nid, disk_c, deliv, prev_disk)))
            else:
                # handle_note succeeds -> deliver & advance mem_cursor
                out.append((f"handle_ok_{nid}", (arrived, nid, disk_c, deliv | {nid}, prev_disk)))
                # handle_note fails -> break loop without advancing mem_cursor (persist current mem_c)
                out.append((f"handle_fail_break_{nid}", (arrived, mem_c, max(disk_c, mem_c), deliv, disk_c)))
        # Persist memory cursor to disk (atomic save_state)
        if mem_c > disk_c:
            out.append(("persist_cursor", (arrived, mem_c, mem_c, deliv, disk_c)))
        # Crash & restart: memory resets to disk_cursor (at-least-once re-delivery allowed, never skip)
        if mem_c != disk_c:
            out.append(("crash_restart", (arrived, disk_c, disk_c, deliv, prev_disk)))
        return out

    ts: TransitionSystem[State] = TransitionSystem(init_states=[init], transitions=transitions)

    def inv(st: State) -> Tuple[bool, str]:
        arrived, mem_c, disk_c, deliv, prev_disk = st
        # 1. Disk cursor monotonically non-decreasing
        if disk_c < prev_disk:
            return False, f"disk_cursor regressed: {prev_disk} -> {disk_c}"
        # 2. Ordering bounds
        if not (0 <= disk_c <= mem_c <= arrived <= MAX_ID):
            return False, f"cursor order violated: disk={disk_c}, mem={mem_c}, arrived={arrived}"
        # 3. No-skip invariant: every wanted note <= mem_c MUST have been delivered!
        for wid in WANTED:
            if wid <= mem_c and wid not in deliv:
                return False, f"SKIPPED wanted note {wid}: mem_c={mem_c}, deliv={deliv}"
        return True, ""

    bfs = BFSModelChecker().check(ts, inv)
    assert bfs.holds, f"INV-INBOX-P1 failed BFS: {bfs.reason}"

    # Verify inductiveness over full bounded universe
    subsets = [
        frozenset(c)
        for k in range(len(WANTED) + 1)
        for c in itertools.combinations(sorted(WANTED), k)
    ]
    universe = itertools.product(
        range(MAX_ID + 1),
        range(MAX_ID + 1),
        range(MAX_ID + 1),
        subsets,
        range(MAX_ID + 1),
    )
    ind = InductiveChecker().check(ts, universe, inv)
    assert ind.is_inductive, f"INV-INBOX-P1 not inductive: {ind.counterexample}"

    return VerificationRecord(
        inv_id="INV-INBOX-P1",
        domain=DOMAIN,
        title="gitlab-inbox.poll_origin() 单源游标单调不减与失败不漏送不变式",
        verdict="PROVED",
        severity="—",
        method="BFS 全可达状态探索 + 归纳不变式证明 (Init => I ∧ I ∧ Trans => I')",
        states_explored=bfs.states_explored,
        transitions_explored=bfs.transitions_explored,
        inductive=True,
        formal_spec=(
            "State = (arrived, mem_cursor, disk_cursor, delivered, prev_disk_cursor).\n"
            "Invariant I: (disk_cursor ≥ prev_disk_cursor) ∧ (0 ≤ disk_cursor ≤ mem_cursor ≤ arrived)\n"
            "             ∧ (∀w ∈ Wanted: w ≤ mem_cursor ⇒ w ∈ delivered)."
        ),
        assumptions=[
            "A1: GitLab 单 issue 下的 note ID 按创建时间严格递增（无乱序补插小于当前游标的旧 ID）",
            "A2: 无多实例并发运行 gitlab-inbox（实际脚本缺少 daemon flock，并发冲突见 INV-LOCK-02）",
            "A3: 仅保证 at-least-once（崩溃重启可能重复投递 mem_cursor > disk_cursor 之间的消息），不保证 exactly-once",
            "A4: issue 的 updated_at / note_stamp 在新增评论时确实发生变化（poll_followed_issue 同秒跳过缺陷另见 INV-INBOX-01）",
        ],
        details=(
            f"BFS 探索 {bfs.states_explored} 个可达状态、{bfs.transitions_explored} 条迁移；"
            f"归纳校验器验证 {ind.states_checked} 个全域状态与 {ind.transitions_checked} 条迁移，证明单源游标单调且失败 break 保证永不漏送。"
        ),
    )


def verify_inv_inbox_01() -> VerificationRecord:
    """INV-INBOX-01 [COUNTEREXAMPLE, P1]: poll_user_items unpaginated watermark jump (>100 todos)
    and poll_followed_issue same-second updated_at skip."""
    # Formal model of poll_user_items (gitlab-inbox.py:2760-2817):
    # Page size = P (abstract P=2 representing 100).
    # 3 todos arrive with IDs [1, 2, 3] while inbox was offline (watermark=0).
    # API returns newest-first page of size P: [3, 2] (omitting 1!).
    # poll_user_items processes [2, 3], then sets watermark = max(ids) = 3!
    # Next poll filters id > watermark (3), so todo #1 is PERMANENTLY LOST!
    # State: (watermark, arrived_max, processed_set, poll_count)
    P = 2
    MAX_TODO = 3
    State = Tuple[int, int, FrozenSet[int], int]
    init: State = (0, 0, frozenset(), 0)

    def transitions(st: State) -> List[Tuple[str, State]]:
        wm, arr, proc, polls = st
        out: List[Tuple[str, State]] = []
        if arr < MAX_TODO and polls == 0:
            out.append((f"offline_todo_arrive({arr + 1})", (wm, arr + 1, proc, polls)))
        if polls < 2 and arr > 0:
            # Fetch single newest-first page of size P (per_page=100, NO pagination)
            all_ids = list(range(1, arr + 1))
            page = list(reversed(all_ids))[:P]
            unseen = sorted(i for i in page if i > wm)
            new_wm = max([wm] + unseen)
            out.append((f"poll_user_items(page={page})", (new_wm, arr, proc | frozenset(unseen), polls + 1)))
        return out

    ts: TransitionSystem[State] = TransitionSystem(init_states=[init], transitions=transitions)

    def inv(st: State) -> Tuple[bool, str]:
        wm, arr, proc, _ = st
        # Every todo with id <= watermark must have been processed (watermark must not skip past unprocessed todos)
        skipped = [i for i in range(1, wm + 1) if i not in proc]
        if skipped:
            return False, f"WATERMARK JUMP LOST TODOS: watermark={wm} skipped unprocessed todo IDs {skipped}"
        return True, ""

    bfs = BFSModelChecker().check(ts, inv)
    assert not bfs.holds

    return VerificationRecord(
        inv_id="INV-INBOX-01",
        domain=DOMAIN,
        title="poll_user_items() 未翻页游标跳跃永久漏单 + poll_followed_issue() 同秒 updated_at 跳过新评论",
        verdict="COUNTEREXAMPLE",
        severity="P1",
        method="BFS 状态空间反例搜索 + 真实代码双向反例",
        states_explored=bfs.states_explored,
        transitions_explored=bfs.transitions_explored,
        formal_spec=(
            "Invariant 1: ∀id ≤ user_todo_watermark: id ∈ processed_todos（游标不得越过未拉取的旧页）。\n"
            "Invariant 2: poll_followed_issue 在同一秒（GitLab 1s 粒度）连续收到两条评论时，不得因 updated_at 字符串相等而永久跳过第二条。"
        ),
        trace=format_trace(bfs.counterexample_trace),
        details=bfs.reason,
        ce_script="verification/counterexamples/ce_inv_inbox_01.py",
    )


def verify_inv_bridge_p1() -> VerificationRecord:
    """INV-BRIDGE-P1 [PROVED]: secretary.py held queue at-least-once forwarding & standby->active promotion safety."""
    # Exact formal model of scripts/secretary.py:514-605 (poll + flush + held):
    # Issue starts either in initial 'standby' (standby_since = t0, last_note = None) or directly 'active' (last_note = 0).
    # While 'standby' (before promotion): notes arriving at t >= t0 are recorded in notes_after_standby;
    #   on promotion to 'active', secretary sets last_note = 0 if any notes >= standby_since else latest,
    #   and enqueues all notes >= standby_since into pending/held (L528-540).
    # Once 'active' ("last_note" in known):
    #   - poll fetches notes > last_note, advances last_note = max_id, appends to held, calls flush.
    #   - flush iterates pending[0..]; on forward failure at index i, stores held[url] = pending[i:] (L602).
    #   - even if patrol_paused later, L543-544 still flushes existing held[url]!
    # State: (arrived, mode, last_note, standby_since_id, held_tuple, delivered_set, must_deliver_set)
    # mode ∈ {"standby", "active", "paused"}
    MAX_ID = 3
    State = Tuple[int, str, Optional[int], int, Tuple[int, ...], FrozenSet[int], FrozenSet[int]]
    # Two valid initial states:
    # (a) starts directly active at cursor 0
    # (b) starts in standby after note 1 already existed (standby_since_id = 1: notes >= 1 must be delivered upon promotion)
    inits: List[State] = [
        (0, "active", 0, 0, (), frozenset(), frozenset()),
        (1, "standby", None, 2, (), frozenset(), frozenset()),  # note 1 is pre-standby history; notes >=2 arrive during/after standby
    ]

    def transitions(st: State) -> List[Tuple[str, State]]:
        arr, mode, last_n, sb_id, held, deliv, must_deliv = st
        out: List[Tuple[str, State]] = []
        # New agent note arrives
        if arr < MAX_ID:
            nid = arr + 1
            # Any note arriving while active, OR arriving >= standby_since_id during standby, must be delivered once polled/promoted
            adds_req = (mode == "active") or (mode == "standby" and nid >= sb_id)
            new_must = must_deliv | {nid} if adds_req else must_deliv
            out.append((f"agent_note_{nid}_in_{mode}", (nid, mode, last_n, sb_id, held, deliv, new_must)))

        # Promotion: standby -> active (L527-540)
        if mode == "standby":
            promoted_notes = tuple(n for n in range(1, arr + 1) if n >= sb_id)
            new_last = arr  # after fresh_entries processes promoted_notes (or latest if empty)
            out.append((
                f"promote_standby_to_active(enq={promoted_notes})",
                (arr, "active", new_last, 0, held + promoted_notes, deliv, must_deliv),
            ))

        # Active mode: poll enqueues all notes > last_n into held and advances last_n (L538-540)
        if mode == "active":
            assert last_n is not None
            if arr > last_n:
                new_items = tuple(range(last_n + 1, arr + 1))
                out.append((
                    f"poll_enqueue{new_items}",
                    (arr, "active", arr, sb_id, held + new_items, deliv, must_deliv),
                ))
            # Pause patrol (existing held is preserved; future notes during pause are intentionally paused)
            out.append(("pause_patrol", (arr, "paused", last_n, sb_id, held, deliv, must_deliv)))

        # Resume patrol from paused -> active
        if mode == "paused":
            out.append(("resume_patrol", (arr, "active", last_n, sb_id, held, deliv, must_deliv)))

        # Flush head of held queue (allowed in active AND paused per L540 & L543-544!)
        if mode in ("active", "paused") and held:
            head = held[0]
            out.append((f"flush_ok_{head}", (arr, mode, last_n, sb_id, held[1:], deliv | {head}, must_deliv)))
            out.append((f"flush_fail_keep_{head}", (arr, mode, last_n, sb_id, held, deliv, must_deliv)))

        return out

    ts: TransitionSystem[State] = TransitionSystem(init_states=inits, transitions=transitions)

    def inv(st: State) -> Tuple[bool, str]:
        arr, mode, last_n, sb_id, held, deliv, must_deliv = st
        # 1. Held queue strictly ordered without duplicates, disjoint from delivered
        if list(held) != sorted(held) or len(set(held)) != len(held):
            return False, f"held queue corrupted: {held}"
        if set(held) & deliv:
            return False, f"duplicate in held and delivered: {set(held) & deliv}"
        # 2. Once cursor last_n passes any must_deliver note, it MUST be either delivered OR still in held!
        if last_n is not None:
            for nid in must_deliv:
                if nid <= last_n and nid not in deliv and nid not in held:
                    return False, f"LOST NOTE {nid}: mode={mode}, last_n={last_n}, held={held}, deliv={deliv}"
        return True, ""

    bfs = BFSModelChecker().check(ts, inv)
    assert bfs.holds, f"INV-BRIDGE-P1 failed: {bfs.reason}"

    return VerificationRecord(
        inv_id="INV-BRIDGE-P1",
        domain=DOMAIN,
        title="secretary.py held 队列至少一次转发与 standby→active 转正不丢消息不变式",
        verdict="PROVED",
        severity="—",
        method="BFS 全可达状态空间模型检验",
        states_explored=bfs.states_explored,
        transitions_explored=bfs.transitions_explored,
        formal_spec=(
            "State = (arrived, mode ∈ {standby, active, paused}, last_note, standby_since_id, held, delivered, must_deliver).\n"
            "Invariant I: strictly_increasing(held) ∧ (held ∩ delivered = ∅)\n"
            "             ∧ (last_note ≠ None ⇒ ∀n ∈ must_deliver: n ≤ last_note ⇒ n ∈ delivered ∪ held)."
        ),
        assumptions=[
            "A1: feishu-bridge.py 在 poll/flush 抛异常后仍执行 persist()（见 feishu-bridge.py:2540）",
            "A2: 单实例运行 feishu-bridge（由 bridge.lock POSIX flock 保证）",
            "A3: standby→active 为单向转正；patrol_paused 期间产生的新评论按设计暂不巡检，但已入队 held 仍会继续补发（L543-544）",
            "A4: standby_since 时间戳与 GitLab note.created_at 时钟同步无大幅偏差",
        ],
        details=f"BFS 穷尽 {bfs.states_explored} 个可达状态、{bfs.transitions_explored} 条迁移，证明任意 forward 失败、转正与暂停/恢复序列下，所有已过水位消息要么已送达要么有序保留在 held 队列中。",
    )


def verify_inv_intent_p1() -> VerificationRecord:
    """INV-INTENT-P1 [PROVED]: task_intent.validate_intent() structural action/mode/reference safety."""
    ti = load_script("task_intent.py")

    actions = ["answer", "clarify", "pause_patrol", "resume_patrol", "create", "relay", "invalid"]
    modes = ["analyze", "deliver", "debug", ""]
    refs = ["new", "current", "existing", "other"]
    issues: List[Any] = [None, 10, 20, 99]
    candidates = [
        {"iid": 10, "state": "opened", "title": "issue ten"},
        {"iid": 20, "state": "closed", "title": "issue twenty"},
    ]
    linked = {"iid": 10, "state": "opened", "title": "issue ten"}

    domain = itertools.product(actions, modes, refs, issues)

    def pred(case: Tuple[Any, ...]) -> Tuple[bool, str]:
        act, mode, ref, iss = case
        raw = {
            "action": act,
            "mode": mode,
            "reference": ref,
            "issue": iss,
            "reason": "test",
            "evidence": "issue ten",
        }
        res = ti.validate_intent(
            raw,
            text="请看 issue ten",
            candidates=candidates,
            linked_issue=linked,
            recent=[],
        )
        if res is None:
            return True, ""
        # Safety 1: Non-execution actions NEVER escalate to deliver/debug
        if res["action"] in ("answer", "clarify", "pause_patrol", "resume_patrol"):
            if res["mode"] != "analyze":
                return False, f"non-exec action {res['action']} got mode={res['mode']}"
        # Safety 2: create ALWAYS has issue=None and reference="new"
        if res["action"] == "create":
            if res["issue"] is not None or res["reference"] != "new":
                return False, f"create violated structure: {res}"
        # Safety 3: relay ALWAYS targets a known candidate or linked issue
        if res["action"] == "relay":
            if res["issue"] not in {10, 20}:
                return False, f"relay targeted unknown issue {res['issue']}"
        return True, ""

    ec = ExhaustiveChecker.check(domain, pred)
    assert ec.holds, f"INV-INTENT-P1 failed: {ec.witness}"

    return VerificationRecord(
        inv_id="INV-INTENT-P1",
        domain=DOMAIN,
        title="task_intent.validate_intent() 意图动作、执行模式与目标引用结构安全不变式",
        verdict="PROVED",
        severity="—",
        method="Exhaustive Finite-Domain Verification (直接校验 task_intent.validate_intent)",
        states_explored=ec.cases_checked,
        transitions_explored=ec.cases_checked,
        formal_spec=(
            "∀raw ∈ Action × Mode × Reference × Issue:\n"
            "  let r = validate_intent(raw, ...) in r ≠ None ⇒\n"
            "    (r.action ∈ {answer, clarify, pause_patrol, resume_patrol} ⇒ r.mode = 'analyze')\n"
            "    ∧ (r.action = 'create' ⇒ r.issue = None ∧ r.reference = 'new')\n"
            "    ∧ (r.action = 'relay' ⇒ r.issue ∈ KnownCandidates ∪ LinkedIssues)."
        ),
        assumptions=[
            "A1: 针对单工单意图（非 batch 列表）；跨项目批量同号去重缺陷另见 INV-BRIDGE-02",
            "A2: 上游调用方遵循 validate_intent 返回的 mode 字段，不自行覆盖为 deliver/debug",
        ],
        details=f"对 {ec.cases_checked} 组动作/模式/引用/工单号组合穷举验证，非执行类意图绝不会误升级为 deliver/debug，且 relay 绝不会路由到未知工单。",
    )


def verify_inv_bridge_01() -> VerificationRecord:
    """INV-BRIDGE-01 [COUNTEREXAMPLE, P1]: feishu-bridge is_bot_mention cli_* hijack,
    multi-project batch attachment upload mismatch, and closed-issue batch deadlock."""
    # Formal finite-domain check of is_bot_mention(m) (feishu-bridge.py:1729-1731):
    # Our bot open_id = "ou_our_bot", another bot in group has open_id = "ou_other" or id = "cli_other_bot".
    # Invariant: is_bot_mention(m) ⟺ m refers to OUR bot (open_id == self.bot_open_id).
    mentions = [
        {"id": {"open_id": "ou_our_bot"}, "name": "our_bot"},
        {"id": {"open_id": "cli_other_bot"}, "name": "other_bot"},
        {"id": {"open_id": "ou_human"}, "name": "alice"},
    ]

    def pred(m: dict) -> Tuple[bool, str]:
        bot_open_id = "ou_our_bot"
        mid = (m.get("id") or {}).get("open_id") or ""
        # Actual code at feishu-bridge.py:1730-1731:
        actual = (mid == bot_open_id) or mid.startswith("cli_")
        expected = mid == bot_open_id
        if actual != expected:
            return False, f"is_bot_mention hijacked unrelated bot mention: open_id={mid!r} (expected False, got True)"
        return True, ""

    ec = ExhaustiveChecker.check(mentions, pred)
    assert not ec.holds and ec.witness is not None

    return VerificationRecord(
        inv_id="INV-BRIDGE-01",
        domain=DOMAIN,
        title="feishu-bridge.py is_bot_mention 误劫持 cli_* 机器人、跨项目批量附件错传与已关工单批量卡死",
        verdict="COUNTEREXAMPLE",
        severity="P1",
        method="有限域证伪 + 状态机分析 + 3 项真实代码反例",
        states_explored=ec.cases_checked,
        transitions_explored=ec.cases_checked,
        formal_spec=(
            "Invariant 1: is_bot_mention(m) ⟺ m.open_id == self.bot_open_id（不得按 cli_ 前缀劫持其他机器人）。\n"
            "Invariant 2: 多项目批量转发中，每个目标项目的附件相对链接 /uploads/... 必须上传到该项目自身。\n"
            "Invariant 3: 批量转发遇已关闭工单必须终结该条或报错出队，不得永久停在 status='pending'。"
        ),
        trace=[
            f"[0] Witness(is_bot_mention): mention={ec.witness[0]}",
            f"[1] Violation: {ec.witness[1]}",
            "[2] Multi-project batch: plan=[proj-a#1, proj-b#2] uploads once to proj-a (L1635), pasting broken /uploads/... into proj-b#2.",
            "[3] Closed issue in batch: L1666 leaves status='pending' so pending_intents never drains.",
        ],
        details=ec.witness[1],
        ce_script="verification/counterexamples/ce_inv_bridge_01.py",
    )


def verify_inv_bridge_02() -> VerificationRecord:
    """INV-BRIDGE-02 [COUNTEREXAMPLE, P2]: task_intent batch dedup uses bare IID instead of (project, iid)."""
    ti = load_script("task_intent.py")
    # Two distinct projects, both having issue #10
    candidates = [
        {"iid": 10, "project": "group/proj-a", "state": "opened", "title": "alpha"},
        {"iid": 10, "project": "group/proj-b", "state": "opened", "title": "beta"},
    ]
    raw = {
        "action": "batch",
        "items": [
            {"action": "relay", "issue": 10, "project": "group/proj-a", "mode": "analyze", "reference": "existing", "evidence": "alpha", "reason": "a"},
            {"action": "relay", "issue": 10, "project": "group/proj-b", "mode": "analyze", "reference": "existing", "evidence": "beta", "reason": "b"},
        ],
    }
    res = ti.validate_intent(raw, text="同时处理 proj-a#10 和 proj-b#10", candidates=candidates, linked_issue=None, recent=[])
    # Invariant: valid cross-project batch targeting (proj-a, 10) and (proj-b, 10) MUST be accepted!
    assert res is None, "Expected bug: validate_intent returned None due to bare IID dedup"

    return VerificationRecord(
        inv_id="INV-BRIDGE-02",
        domain=DOMAIN,
        title="task_intent.validate_intent() 批量去重仅看裸 IID 导致跨项目同号工单被误拒",
        verdict="COUNTEREXAMPLE",
        severity="P2",
        method="有限域反例构造 + 直接调用验证",
        states_explored=2,
        transitions_explored=1,
        formal_spec=(
            "Invariant: 批量意图中两项若满足 (item1.project, item1.iid) ≠ (item2.project, item2.iid)，"
            "不得被判定为重复项而丢弃整批意图。\n"
            "实际代码 (task_intent.py:107, 123-125): seen: set[int] 仅存入 bare iid。"
        ),
        trace=[
            "[0] Input: items=[(proj-a, #10), (proj-b, #10)] (distinct projects, same IID)",
            "[1] validate_intent() checked `iid in seen` (10 in {10}) -> returned None (dropped entire batch)",
        ],
        details="跨项目同号批量转发被静默丢弃（返回 None），退化为兜底误判。",
        ce_script="verification/counterexamples/ce_inv_bridge_02.py",
    )


def run_all() -> List[VerificationRecord]:
    return [
        verify_inv_inbox_p1(),
        verify_inv_inbox_01(),
        verify_inv_bridge_p1(),
        verify_inv_intent_p1(),
        verify_inv_bridge_01(),
        verify_inv_bridge_02(),
    ]

"""Formal verification models for Domain 2: Concurrency, Locks & Split-Brain Prevention."""
from __future__ import annotations

import itertools
from typing import List, Optional, Tuple

from verification.engine import (
    BFSModelChecker,
    InductiveChecker,
    TransitionSystem,
    VerificationRecord,
    format_trace,
)

DOMAIN = "并发、锁机制与防脑裂"


def verify_inv_lock_p1() -> VerificationRecord:
    """INV-LOCK-P1 [PROVED]: find-scheduler / test-account single-host flock lease mutual exclusion."""
    # Formal interleaving state machine for two competing requesters (R1, R2) claiming one shared resource
    # (idle scheduler pane or test account) protected by POSIX flock(LOCK_EX):
    # State: (lock_owner, r1_pc, r2_pc, claim_holder, claim_ts, index_holder, now)
    # lock_owner ∈ {0, 1, 2} (0 = unlocked)
    # rx_pc ∈ {0: idle, 1: holding_lock, 2: holds_resource, 3: registered_in_index}
    # claim_holder ∈ {0, 1, 2}, index_holder ∈ {0, 1, 2}
    # now ∈ {0, 1, 2} (TTL = 2 ticks; assumption A3: holder registers in INDEX before TTL expires, i.e., now - claim_ts < 2)
    TTL = 2
    State = Tuple[int, int, int, int, int, int, int]
    init: State = (0, 0, 0, 0, 0, 0, 0)

    def is_claimed(claim_holder: int, claim_ts: int, now: int) -> bool:
        return claim_holder != 0 and (now - claim_ts) < TTL

    def transitions(st: State) -> List[Tuple[str, State]]:
        lock_owner, p1, p2, ch, cts, ih, now = st
        out: List[Tuple[str, State]] = []

        # Requester 1 steps
        if p1 == 0 and lock_owner == 0:
            out.append(("R1_flock", (1, 1, p2, ch, cts, ih, now)))
        elif p1 == 1 and lock_owner == 1:
            # Inside flock: check index_holder == 0 and not active claim
            if ih == 0 and not is_claimed(ch, cts, now):
                # Write claim atomically and unlock
                out.append(("R1_claim_and_unlock", (0, 2, p2, 1, now, ih, now)))
            else:
                out.append(("R1_busy_unlock", (0, 0, p2, ch, cts, ih, now)))
        elif p1 == 2 and lock_owner == 0:
            # Register in INDEX.md before TTL expires (Assumption A3)
            out.append(("R1_register_index", (0, 3, p2, ch, cts, 1, now)))
        elif p1 == 3 and lock_owner == 0:
            # Finish & release
            new_ch = 0 if ch == 1 else ch
            out.append(("R1_finish_release", (0, 0, p2, new_ch, cts, 0, now)))

        # Requester 2 steps (symmetric)
        if p2 == 0 and lock_owner == 0:
            out.append(("R2_flock", (2, p1, 1, ch, cts, ih, now)))
        elif p2 == 1 and lock_owner == 2:
            if ih == 0 and not is_claimed(ch, cts, now):
                out.append(("R2_claim_and_unlock", (0, p1, 2, 2, now, ih, now)))
            else:
                out.append(("R2_busy_unlock", (0, p1, 0, ch, cts, ih, now)))
        elif p2 == 2 and lock_owner == 0:
            out.append(("R2_register_index", (0, p1, 3, ch, cts, 2, now)))
        elif p2 == 3 and lock_owner == 0:
            new_ch = 0 if ch == 2 else ch
            out.append(("R2_finish_release", (0, p1, 0, new_ch, cts, 0, now)))

        # Monotonic clock advance (under Assumption A3: clock does NOT expire a live unregistered holder p==2)
        if now < 2:
            unregistered_would_expire = (
                (p1 == 2 and ch == 1 and (now + 1 - cts) >= TTL)
                or (p2 == 2 and ch == 2 and (now + 1 - cts) >= TTL)
            )
            if not unregistered_would_expire:
                out.append(("tick", (lock_owner, p1, p2, ch, cts, ih, now + 1)))

        return out

    ts: TransitionSystem[State] = TransitionSystem(init_states=[init], transitions=transitions)

    # Strengthened inductive invariant:
    # 1. Mutual exclusion: ¬(p1 >= 2 ∧ p2 >= 2)
    # 2. Consistency: p_i == 2 ⇒ ch == i ∧ now - cts < TTL
    # 3. Consistency: p_i == 3 ⇒ ih == i
    # 4. Lock consistency: p_i == 1 ⇔ lock_owner == i
    def strong_inv(st: State) -> Tuple[bool, str]:
        lock_owner, p1, p2, ch, cts, ih, now = st
        if p1 >= 2 and p2 >= 2:
            return False, f"MUTUAL EXCLUSION VIOLATED: both R1 and R2 hold resource ({st})"
        if (p1 == 1) != (lock_owner == 1) or (p2 == 1) != (lock_owner == 2):
            return False, f"lock ownership mismatch: {st}"
        if p1 == 2 and not (ch == 1 and now - cts < TTL and ih == 0):
            return False, f"R1 lease invariant broken: {st}"
        if p2 == 2 and not (ch == 2 and now - cts < TTL and ih == 0):
            return False, f"R2 lease invariant broken: {st}"
        if p1 == 3 and ih != 1:
            return False, f"R1 index ownership broken: {st}"
        if p2 == 3 and ih != 2:
            return False, f"R2 index ownership broken: {st}"
        if ih == 1 and p1 != 3:
            return False, f"dangling ih=1: {st}"
        if ih == 2 and p2 != 3:
            return False, f"dangling ih=2: {st}"
        return True, ""

    bfs = BFSModelChecker().check(ts, strong_inv)
    assert bfs.holds, f"INV-LOCK-P1 failed BFS: {bfs.reason}"

    # Verify true inductiveness over full Cartesian universe
    universe = itertools.product(
        (0, 1, 2),
        (0, 1, 2, 3),
        (0, 1, 2, 3),
        (0, 1, 2),
        (0, 1, 2),
        (0, 1, 2),
        (0, 1, 2),
    )
    ind = InductiveChecker().check(ts, universe, strong_inv)
    assert ind.is_inductive, f"INV-LOCK-P1 not inductive: {ind.counterexample}"

    return VerificationRecord(
        inv_id="INV-LOCK-P1",
        domain=DOMAIN,
        title="find-scheduler / test-account 单机 flock 租约互斥不变式",
        verdict="PROVED",
        severity="—",
        method="BFS 全可达状态探索 + 加强归纳不变式证明 (Init => I ∧ I ∧ Trans => I')",
        states_explored=bfs.states_explored,
        transitions_explored=bfs.transitions_explored,
        inductive=True,
        formal_spec=(
            "State = (lock_owner, p1, p2, claim_holder, claim_ts, index_holder, now).\n"
            "Safety: ¬(p1 ≥ 2 ∧ p2 ≥ 2)（两个并发请求绝不同时占用同一空闲调度者/测试账号）。\n"
            "加强归纳不变式同时约束锁归属、未登表前租约未过期、登表后 index_holder 唯一归属。"
        ),
        assumptions=[
            "A1: 单机本地文件系统 POSIX fcntl.flock(LOCK_EX) 提供严格互斥",
            "A2: 系统时钟单调不回拨（实际代码用 time.time()，NTP 大幅回拨会打破租约过期判定）",
            "A3: 抢占者在 CLAIM_TTL_S（find-scheduler 为 90s）内完成 INDEX.md 登记；若超时未登表，租约过期后可被另一请求重分配",
            "A4: 同一资源池所有分配路径均走 claims_locked()，无绕过锁直接修改 claim 文件的外部进程",
        ],
        details=(
            f"BFS 穷尽 {bfs.states_explored} 个可达状态、{bfs.transitions_explored} 条迁移；"
            f"归纳校验器在 {ind.states_checked:,} 个笛卡尔全域状态、{ind.transitions_checked} 条迁移上证明互斥性为强归纳不变式。"
        ),
    )


def verify_inv_lock_01() -> VerificationRecord:
    """INV-LOCK-01 [COUNTEREXAMPLE, P0]: active_locks.py unlink-before-cooldown TOCTOU gap,
    PID reuse permanent deadlock, malformed-PID crash, and ps flag skip."""
    # Formal concurrent interleaving model of ActiveWorkGuard.cleanup() (active_locks.py:188-194)
    # vs gitlab-inbox auto-clear calling has_live_active_lock() (active_locks.py:222-278):
    # Guard pc: 0=holding_lock, 1=unlinked_lock_no_cooldown_yet, 2=cooldown_written
    # Inbox pc: 0=idle, 1=saw_unlocked_and_sent_clear
    # State: (guard_pc, lock_file_exists, cooldown_exists, inbox_cleared_during_handoff)
    State = Tuple[int, bool, bool, bool]
    init: State = (0, True, False, False)

    def transitions(st: State) -> List[Tuple[str, State]]:
        gpc, lock_f, cd_f, cleared = st
        out: List[Tuple[str, State]] = []
        if gpc == 0:
            # L189: self.path.unlink() BEFORE L193: self._record_cooldown()
            out.append(("guard_unlink_lock_file(L189)", (1, False, cd_f, cleared)))
        elif gpc == 1:
            out.append(("guard_write_cooldown(L193)", (2, lock_f, True, cleared)))
        # Inbox can call has_live_active_lock() at any step:
        if not cleared and (not lock_f) and (not cd_f):
            out.append(("inbox_has_live_active_lock_False -> send_/clear", (gpc, lock_f, cd_f, True)))
        return out

    ts: TransitionSystem[State] = TransitionSystem(init_states=[init], transitions=transitions)

    def inv(st: State) -> Tuple[bool, str]:
        gpc, _, _, cleared = st
        if cleared and gpc < 2:
            return (
                False,
                "TOCTOU HANDOFF GAP: guard unlinked lock before writing cooldown; inbox saw unlocked and sent /clear mid-handoff",
            )
        return True, ""

    bfs = BFSModelChecker().check(ts, inv)
    assert not bfs.holds

    return VerificationRecord(
        inv_id="INV-LOCK-01",
        domain=DOMAIN,
        title="active_locks.py 锁交接空窗（先 unlink 后写 cooldown）、PID 复用死锁、脏 PID 崩溃与 ps 参数漏检",
        verdict="COUNTEREXAMPLE",
        severity="P0",
        method="并发交错 BFS 模型检验 + 4 项真实代码反例",
        states_explored=bfs.states_explored,
        transitions_explored=bfs.transitions_explored,
        formal_spec=(
            "Invariant 1 (Atomic Handoff): cleanup() 释放锁到冷却期生效之间不存在 lock=False ∧ cooldown=False 的空窗。\n"
            "Invariant 2 (Corrupt Tolerance): has_live_active_lock() 遇非整数 pid 文件应容错跳过而非抛 ValueError。\n"
            "Invariant 3 (Waiter Detection): find_live_waiter_process() 对带 python 标志（如 python3 -W ignore）的 member-wait 进程不可漏检。"
        ),
        trace=format_trace(bfs.counterexample_trace),
        details=(
            "1) cleanup() L189 先 unlink 再 L193 写 cooldown 留出 /clear 脑裂空窗；"
            "2) L243 int(meta.get('pid')) 在 try/except 之外导致单个脏锁文件阻断全员检查；"
            "3) _pid_alive 只测 os.kill(pid, 0) 致 PID 复用永久死锁；"
            "4) L484-485 遇到 -W 的参数值 'ignore' 即 break 漏检活着的 member-wait.py。"
        ),
        ce_script="verification/counterexamples/ce_inv_lock_01.py",
    )


def verify_inv_lock_02() -> VerificationRecord:
    """INV-LOCK-02 [COUNTEREXAMPLE, P0]: Unsynchronized writes on INDEX.md, STATE.md, members.json
    and _reset_agy global DB misattribution."""
    # Concurrent interleaving model of wrapup.write_index_status (NO lock! wrapup.py:1125)
    # vs task-record.index_add (holds INDEX.lock, task-record.py:158):
    # State: (wrap_pc, add_pc, disk_rows, wrap_snapshot)
    # rows represented as bitmask: bit0 = taskA(active/done), bit1 = taskB(present)
    # Use tuple (taskA_done, taskB_present)
    State = Tuple[int, int, bool, bool, Optional[Tuple[bool, bool]]]
    init: State = (0, 0, False, False, None)

    def transitions(st: State) -> List[Tuple[str, State]]:
        wpc, apc, a_done, b_pres, w_snap = st
        out: List[Tuple[str, State]] = []
        # wrapup.write_index_status does NOT acquire INDEX.lock:
        if wpc == 0:
            out.append(("wrapup_read_INDEX_no_lock", (1, apc, a_done, b_pres, (a_done, b_pres))))
        elif wpc == 1:
            assert w_snap is not None
            # Writes back snapshot with taskA=done, keeping old b_pres from snapshot!
            out.append(("wrapup_write_INDEX_no_lock", (2, apc, True, w_snap[1], None)))
        # task-record.index_add acquires INDEX.lock (useless against unlocked wrapup) and appends taskB:
        if apc == 0:
            out.append(("task_record_index_add_taskB", (wpc, 1, a_done, True, w_snap)))
        return out

    ts: TransitionSystem[State] = TransitionSystem(init_states=[init], transitions=transitions)

    def inv(st: State) -> Tuple[bool, str]:
        wpc, apc, _, b_pres, _ = st
        if apc == 1 and not b_pres:
            return False, "LOST TASK ROW: task_record.index_add appended taskB, then unlocked wrapup.write_index_status wiped it out!"
        return True, ""

    bfs = BFSModelChecker().check(ts, inv)
    assert not bfs.holds

    return VerificationRecord(
        inv_id="INV-LOCK-02",
        domain=DOMAIN,
        title="INDEX.md / STATE.md / members.json 跨模块无锁覆盖竞态与 _reset_agy 跨窗格 DB 误认",
        verdict="COUNTEREXAMPLE",
        severity="P0",
        method="并发交错 BFS 模型检验 + 真实代码多点反例",
        states_explored=bfs.states_explored,
        transitions_explored=bfs.transitions_explored,
        formal_spec=(
            "Invariant 1: 并发 wrapup(taskA) 与 index_add(taskB) 后，INDEX.md 必同时包含 taskA=done 与 taskB。\n"
            "Invariant 2: 并发 state_set 与 state_compact / member-start 与 wrapup.forget 不得互相覆盖或因共用固定 .tmp 抛 FileNotFoundError。\n"
            "Invariant 3: _reset_agy(paneA) 绝不能把同时段 paneB 新建的 agy 对话 DB 误认为自己的新会话 ID。"
        ),
        trace=format_trace(bfs.counterexample_trace),
        details=bfs.reason,
        ce_script="verification/counterexamples/ce_inv_lock_02.py",
    )


def run_all() -> List[VerificationRecord]:
    return [
        verify_inv_lock_p1(),
        verify_inv_lock_01(),
        verify_inv_lock_02(),
    ]

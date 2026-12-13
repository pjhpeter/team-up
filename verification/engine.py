"""Pure Python 3.9+ zero-dependency formal verification engine.

Provides four machine-checkable verification mechanisms:
1. BFSModelChecker: exhaustive reachable state-space exploration with shortest
   counterexample trace reconstruction.
2. InductiveChecker: verifies Init(s) => I(s) and I(s) ∧ Trans(s, s') => I(s')
   over finite transition systems (proving true inductiveness, not just bounded
   reachability).
3. DPLLSolver: exact DPLL SAT solver with unit propagation and pure-literal
   elimination for propositional / finite-domain satisfiability and UNSAT proofs.
4. ExhaustiveChecker: universal quantifier verification (∀x ∈ D. P(x)) over
   explicit finite domains with witness extraction.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Generic, Hashable, Iterable, List, Optional, Sequence, Set, Tuple, TypeVar

S = TypeVar("S", bound=Hashable)


@dataclass
class VerificationRecord:
    inv_id: str
    domain: str
    title: str
    verdict: str  # "PROVED" or "COUNTEREXAMPLE"
    severity: str  # "P0", "P1", "P2", or "—"
    method: str
    states_explored: int
    transitions_explored: int
    formal_spec: str
    assumptions: List[str] = field(default_factory=list)
    trace: List[str] = field(default_factory=list)
    details: str = ""
    ce_script: Optional[str] = None
    inductive: Optional[bool] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "inv_id": self.inv_id,
            "domain": self.domain,
            "title": self.title,
            "verdict": self.verdict,
            "severity": self.severity,
            "method": self.method,
            "states_explored": self.states_explored,
            "transitions_explored": self.transitions_explored,
            "formal_spec": self.formal_spec,
            "assumptions": list(self.assumptions),
            "trace": list(self.trace),
            "details": self.details,
            "ce_script": self.ce_script,
            "inductive": self.inductive,
        }


@dataclass
class TransitionSystem(Generic[S]):
    """Explicit-state transition system (Init, Trans)."""

    init_states: Sequence[S]
    transitions: Callable[[S], Iterable[Tuple[str, S]]]
    format_state: Callable[[S], str] = repr


@dataclass
class BFSResult(Generic[S]):
    holds: bool
    states_explored: int
    transitions_explored: int
    counterexample_trace: List[Tuple[str, S]] = field(default_factory=list)
    violating_state: Optional[S] = None
    reason: str = ""


class BFSModelChecker:
    """Exhaustive BFS explicit-state model checker finding shortest traces."""

    def __init__(self, max_states: int = 200_000) -> None:
        self.max_states = max_states

    def check(
        self,
        ts: TransitionSystem[S],
        invariant: Callable[[S], Tuple[bool, str]],
    ) -> BFSResult[S]:
        visited: Dict[S, Optional[Tuple[S, str]]] = {}
        queue: deque[S] = deque()
        transitions_explored = 0

        for s0 in ts.init_states:
            if s0 in visited:
                continue
            visited[s0] = None
            ok, msg = invariant(s0)
            if not ok:
                return BFSResult(
                    holds=False,
                    states_explored=len(visited),
                    transitions_explored=0,
                    counterexample_trace=[("INIT", s0)],
                    violating_state=s0,
                    reason=msg,
                )
            queue.append(s0)

        while queue:
            cur = queue.popleft()
            for action, nxt in ts.transitions(cur):
                transitions_explored += 1
                if nxt not in visited:
                    if len(visited) >= self.max_states:
                        raise RuntimeError(
                            f"BFS state limit exceeded ({self.max_states}); widen bound or abstract state."
                        )
                    visited[nxt] = (cur, action)
                    ok, msg = invariant(nxt)
                    if not ok:
                        trace = self._reconstruct(visited, nxt)
                        return BFSResult(
                            holds=False,
                            states_explored=len(visited),
                            transitions_explored=transitions_explored,
                            counterexample_trace=trace,
                            violating_state=nxt,
                            reason=msg,
                        )
                    queue.append(nxt)

        return BFSResult(
            holds=True,
            states_explored=len(visited),
            transitions_explored=transitions_explored,
        )

    @staticmethod
    def _reconstruct(
        parent_map: Dict[S, Optional[Tuple[S, str]]], target: S
    ) -> List[Tuple[str, S]]:
        rev: List[Tuple[str, S]] = []
        cur: Optional[S] = target
        while cur is not None:
            info = parent_map[cur]
            if info is None:
                rev.append(("INIT", cur))
                break
            prev, action = info
            rev.append((action, cur))
            cur = prev
        rev.reverse()
        return rev


@dataclass
class InductiveResult(Generic[S]):
    init_holds: bool
    consecution_holds: bool
    states_checked: int
    transitions_checked: int
    counterexample: Optional[Tuple[str, S, Optional[S], str]] = None

    @property
    def is_inductive(self) -> bool:
        return self.init_holds and self.consecution_holds


class InductiveChecker:
    """Checks true inductiveness: (∀s∈Init. I(s)) ∧ (∀s∈Universe. I(s) ∧ T(s,s') => I(s'))."""

    def check(
        self,
        ts: TransitionSystem[S],
        universe: Iterable[S],
        invariant: Callable[[S], Tuple[bool, str]],
    ) -> InductiveResult[S]:
        states_checked = 0
        transitions_checked = 0

        for s0 in ts.init_states:
            ok, msg = invariant(s0)
            if not ok:
                return InductiveResult(
                    init_holds=False,
                    consecution_holds=False,
                    states_checked=1,
                    transitions_checked=0,
                    counterexample=("INIT_FAIL", s0, None, msg),
                )

        for s in universe:
            states_checked += 1
            ok_s, _ = invariant(s)
            if not ok_s:
                continue
            for action, s_next in ts.transitions(s):
                transitions_checked += 1
                ok_next, msg_next = invariant(s_next)
                if not ok_next:
                    return InductiveResult(
                        init_holds=True,
                        consecution_holds=False,
                        states_checked=states_checked,
                        transitions_checked=transitions_checked,
                        counterexample=(action, s, s_next, msg_next),
                    )

        return InductiveResult(
            init_holds=True,
            consecution_holds=True,
            states_checked=states_checked,
            transitions_checked=transitions_checked,
        )


@dataclass
class ExhaustiveResult:
    holds: bool
    cases_checked: int
    witness: Optional[Tuple[Any, str]] = None


class ExhaustiveChecker:
    """Exhaustive universal quantifier checker over finite input domains."""

    @staticmethod
    def check(
        domain: Iterable[Any],
        predicate: Callable[[Any], Tuple[bool, str]],
    ) -> ExhaustiveResult:
        count = 0
        for item in domain:
            count += 1
            ok, msg = predicate(item)
            if not ok:
                return ExhaustiveResult(holds=False, cases_checked=count, witness=(item, msg))
        return ExhaustiveResult(holds=True, cases_checked=count)


class DPLLSolver:
    """Exact pure-Python DPLL SAT solver (CNF clauses over positive/negative ints).

    Variables are named strings mapped to 1..N; negative int denotes logical NOT.
    """

    def __init__(self) -> None:
        self._var_to_id: Dict[str, int] = {}
        self._id_to_var: Dict[int, str] = {}
        self._clauses: List[List[int]] = []
        self.decisions: int = 0

    def var(self, name: str) -> int:
        vid = self._var_to_id.get(name)
        if vid is None:
            vid = len(self._var_to_id) + 1
            self._var_to_id[name] = vid
            self._id_to_var[vid] = name
        return vid

    def add_clause(self, lits: Sequence[int]) -> None:
        self._clauses.append(list(lits))

    def add_implication(self, a: int, b: int) -> None:
        self.add_clause([-a, b])

    def add_equiv(self, a: int, b: int) -> None:
        self.add_implication(a, b)
        self.add_implication(b, a)

    def add_at_most_one(self, lits: Sequence[int]) -> None:
        for i in range(len(lits)):
            for j in range(i + 1, len(lits)):
                self.add_clause([-lits[i], -lits[j]])

    def add_exactly_one(self, lits: Sequence[int]) -> None:
        self.add_clause(list(lits))
        self.add_at_most_one(lits)

    def solve(self) -> Optional[Dict[str, bool]]:
        """Returns satisfying assignment dict[var_name, bool] or None if UNSAT."""
        self.decisions = 0
        assignment: Dict[int, bool] = {}
        clauses = [list(c) for c in self._clauses]
        res = self._dpll(clauses, assignment)
        if res is None:
            return None
        return {
            self._id_to_var[vid]: res.get(vid, False)
            for vid in range(1, len(self._var_to_id) + 1)
        }

    def _dpll(
        self,
        clauses: List[List[int]],
        assignment: Dict[int, bool],
    ) -> Optional[Dict[int, bool]]:
        # Unit propagation
        clauses, assignment, ok = self._unit_propagate(clauses, dict(assignment))
        if not ok:
            return None
        if not clauses:
            return assignment

        # Pure literal elimination
        lit_counts: Set[int] = set()
        for c in clauses:
            for lit in c:
                lit_counts.add(lit)
        for lit in list(lit_counts):
            if -lit not in lit_counts:
                vid = abs(lit)
                val = lit > 0
                if vid not in assignment:
                    assignment[vid] = val
                    clauses, ok2 = self._simplify(clauses, vid, val)
                    if not ok2:
                        return None
                    if not clauses:
                        return assignment

        # Pick first unassigned literal in shortest clause
        shortest = min(clauses, key=len)
        pick_lit = shortest[0]
        pick_var = abs(pick_lit)
        self.decisions += 1

        for val in (pick_lit > 0, pick_lit < 0):
            new_assign = dict(assignment)
            new_assign[pick_var] = val
            new_clauses, ok_branch = self._simplify(clauses, pick_var, val)
            if ok_branch:
                sol = self._dpll(new_clauses, new_assign)
                if sol is not None:
                    return sol
        return None

    @classmethod
    def _simplify(
        cls,
        clauses: List[List[int]],
        vid: int,
        val: bool,
    ) -> Tuple[List[List[int]], bool]:
        true_lit = vid if val else -vid
        false_lit = -true_lit
        out: List[List[int]] = []
        for c in clauses:
            if true_lit in c:
                continue
            reduced = [x for x in c if x != false_lit]
            if not reduced:
                return [], False
            out.append(reduced)
        return out, True

    @classmethod
    def _unit_propagate(
        cls,
        clauses: List[List[int]],
        assignment: Dict[int, bool],
    ) -> Tuple[List[List[int]], Dict[int, bool], bool]:
        changed = True
        while changed:
            changed = False
            for c in clauses:
                if not c:
                    return [], assignment, False
                if len(c) == 1:
                    lit = c[0]
                    vid = abs(lit)
                    val = lit > 0
                    prev = assignment.get(vid)
                    if prev is not None and prev != val:
                        return [], assignment, False
                    assignment[vid] = val
                    clauses, ok = cls._simplify(clauses, vid, val)
                    if not ok:
                        return [], assignment, False
                    changed = True
                    break
        return clauses, assignment, True


def format_trace(
    trace: Sequence[Tuple[str, Any]],
    formatter: Callable[[Any], str] = repr,
) -> List[str]:
    lines: List[str] = []
    for idx, (action, state) in enumerate(trace):
        lines.append(f"[{idx}] {action} => {formatter(state)}")
    return lines

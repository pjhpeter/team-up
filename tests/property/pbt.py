"""Zero-dependency pure Python Property-Based Testing (PBT) engine.

Supports:
- Compositional Rose-tree strategies with automatic shrinking to minimal counterexamples.
- Deterministic reproducible seeds (overridable via PBT_SEED env var).
- Configurable trial counts (default >= 60 examples per property; overridable via PBT_EXAMPLES).
- Domain generators: boundary Unicode, Markdown tables, GitLab issue refs, RFC3339 timestamps,
  JSONL event streams, stateful action sequences, concurrent schedules, and corrupted files.
- Historical bug traceability registry (@bug_property) and XFAIL/FOUND_BUG reporting (@found_bug).
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import random
import threading
import traceback
import unittest
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    Callable,
    Dict,
    Generic,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
)

T = TypeVar("T")
U = TypeVar("U")

DEFAULT_EXAMPLES = 60
DEFAULT_MAX_SHRINKS = 150


class PropertyFailure(AssertionError):
    """Raised when a property test finds a falsifying counterexample."""

    def __init__(
        self,
        message: str,
        *,
        seed: int,
        trial: int,
        original_args: Tuple[Any, ...],
        shrunk_args: Tuple[Any, ...],
        shrink_steps: int,
        cause: BaseException,
    ) -> None:
        super().__init__(message)
        self.seed = seed
        self.trial = trial
        self.original_args = original_args
        self.shrunk_args = shrunk_args
        self.shrink_steps = shrink_steps
        self.cause = cause


# ---------------------------------------------------------------------------
# Lazy Rose Tree for compositional shrinking
# ---------------------------------------------------------------------------


class ShrinkTree(Generic[T]):
    """A drawn value paired with a lazy iterator of strictly simpler values."""

    __slots__ = ("value", "_children_fn")

    def __init__(
        self,
        value: T,
        children_fn: Optional[Callable[[], Iterator["ShrinkTree[T]"]]] = None,
    ) -> None:
        self.value = value
        self._children_fn = children_fn

    def children(self) -> Iterator["ShrinkTree[T]"]:
        if self._children_fn is None:
            return iter(())
        return self._children_fn()

    def map(self, fn: Callable[[T], U]) -> "ShrinkTree[U]":
        val = fn(self.value)
        if self._children_fn is None:
            return ShrinkTree(val)
        orig_children = self._children_fn
        return ShrinkTree(val, lambda: (c.map(fn) for c in orig_children()))

    def filter(self, pred: Callable[[T], bool]) -> "ShrinkTree[T]":
        if self._children_fn is None:
            return self
        orig_children = self._children_fn

        def _gen() -> Iterator["ShrinkTree[T]"]:
            for child in orig_children():
                if pred(child.value):
                    yield child.filter(pred)

        return ShrinkTree(self.value, _gen)

    def flatmap(self, fn: Callable[[T], "ShrinkTree[U]"]) -> "ShrinkTree[U]":
        inner = fn(self.value)
        orig_outer = self._children_fn

        def _gen() -> Iterator["ShrinkTree[U]"]:
            # Try shrinking the outer choice first (larger structural reduction),
            # then shrink the inner choice.
            if orig_outer is not None:
                for outer_child in orig_outer():
                    yield outer_child.flatmap(fn)
            yield from inner.children()

        return ShrinkTree(inner.value, _gen)


# ---------------------------------------------------------------------------
# Strategy base & combinators
# ---------------------------------------------------------------------------


class Strategy(Generic[T]):
    """Base composable generator producing ShrinkTree[T] values."""

    def draw(self, rng: random.Random) -> ShrinkTree[T]:
        raise NotImplementedError

    def map(self, fn: Callable[[T], U]) -> "Strategy[U]":
        parent = self

        class _Map(Strategy[U]):
            def draw(self, rng: random.Random) -> ShrinkTree[U]:
                return parent.draw(rng).map(fn)

        return _Map()

    def filter(self, pred: Callable[[T], bool], max_tries: int = 80) -> "Strategy[T]":
        parent = self

        class _Filter(Strategy[T]):
            def draw(self, rng: random.Random) -> ShrinkTree[T]:
                for _ in range(max_tries):
                    tree = parent.draw(rng)
                    if pred(tree.value):
                        return tree.filter(pred)
                raise RuntimeError("Strategy.filter exhausted retries without matching predicate")

        return _Filter()

    def flatmap(self, fn: Callable[[T], "Strategy[U]"]) -> "Strategy[U]":
        parent = self

        class _FlatMap(Strategy[U]):
            def draw(self, rng: random.Random) -> ShrinkTree[U]:
                # Capture a child seed so shrinking outer re-evaluates deterministically.
                sub_seed = rng.getrandbits(64)
                outer = parent.draw(rng)

                def _bind(val: T) -> ShrinkTree[U]:
                    return fn(val).draw(random.Random(sub_seed))

                return outer.flatmap(_bind)

        return _FlatMap()


class _FnStrategy(Strategy[T]):
    def __init__(self, fn: Callable[[random.Random], ShrinkTree[T]]) -> None:
        self._fn = fn

    def draw(self, rng: random.Random) -> ShrinkTree[T]:
        return self._fn(rng)


def just(value: T) -> Strategy[T]:
    return _FnStrategy(lambda _rng: ShrinkTree(value))


def booleans() -> Strategy[bool]:
    def _draw(rng: random.Random) -> ShrinkTree[bool]:
        v = bool(rng.getrandbits(1))
        if v:
            return ShrinkTree(True, lambda: iter([ShrinkTree(False)]))
        return ShrinkTree(False)

    return _FnStrategy(_draw)


def _int_tree(value: int, target: int) -> ShrinkTree[int]:
    if value == target:
        return ShrinkTree(value)

    def _children() -> Iterator[ShrinkTree[int]]:
        yield ShrinkTree(target)
        diff = value - target
        seen = {target, value}
        # Binary-search steps toward target
        step = diff // 2
        while step != 0:
            cand = value - step
            if cand not in seen:
                seen.add(cand)
                yield _int_tree(cand, target)
            if abs(step) == 1:
                break
            step = int(step / 2)
        # Adjacent step toward target
        adj = value - (1 if diff > 0 else -1)
        if adj not in seen:
            yield _int_tree(adj, target)

    return ShrinkTree(value, _children)


def integers(min_value: int = -1000, max_value: int = 1000) -> Strategy[int]:
    if min_value > max_value:
        raise ValueError(f"min_value ({min_value}) > max_value ({max_value})")
    target = 0 if min_value <= 0 <= max_value else min_value

    def _draw(rng: random.Random) -> ShrinkTree[int]:
        # Bias slightly toward edge cases (min, max, 0, small ints)
        roll = rng.random()
        if roll < 0.08:
            val = min_value
        elif roll < 0.16:
            val = max_value
        elif roll < 0.24 and min_value <= 0 <= max_value:
            val = 0
        elif roll < 0.40 and (max_value - min_value) > 20:
            lo = max(min_value, target - 10)
            hi = min(max_value, target + 10)
            val = rng.randint(lo, hi)
        else:
            val = rng.randint(min_value, max_value)
        return _int_tree(val, target)

    return _FnStrategy(_draw)


def _float_tree(value: float, target: float) -> ShrinkTree[float]:
    if value == target:
        return ShrinkTree(value)

    def _children() -> Iterator[ShrinkTree[float]]:
        yield ShrinkTree(target)
        rounded = float(int(value))
        if rounded != value and rounded != target:
            yield _float_tree(rounded, target)
        mid = (value + target) / 2.0
        if abs(mid - value) > 1e-9 and abs(mid - target) > 1e-9:
            yield _float_tree(mid, target)

    return ShrinkTree(value, _children)


def floats(min_value: float = 0.0, max_value: float = 1.0) -> Strategy[float]:
    target = 0.0 if min_value <= 0.0 <= max_value else min_value

    def _draw(rng: random.Random) -> ShrinkTree[float]:
        roll = rng.random()
        if roll < 0.1:
            val = min_value
        elif roll < 0.2:
            val = max_value
        else:
            val = rng.uniform(min_value, max_value)
        return _float_tree(val, target)

    return _FnStrategy(_draw)


def sampled_from(elements: Sequence[T]) -> Strategy[T]:
    items = list(elements)
    if not items:
        raise ValueError("sampled_from requires a non-empty sequence")

    def _draw(rng: random.Random) -> ShrinkTree[T]:
        idx = rng.randrange(len(items))

        def _tree(i: int) -> ShrinkTree[T]:
            if i == 0:
                return ShrinkTree(items[0])
            return ShrinkTree(items[i], lambda: (_tree(j) for j in (0, i // 2, i - 1) if j < i))

        return _tree(idx)

    return _FnStrategy(_draw)


def one_of(*strategies: Strategy[Any]) -> Strategy[Any]:
    if not strategies:
        raise ValueError("one_of requires at least one strategy")

    def _draw(rng: random.Random) -> ShrinkTree[Any]:
        idx = rng.randrange(len(strategies))
        chosen = strategies[idx].draw(rng)
        if idx == 0:
            return chosen
        fallback_seed = rng.getrandbits(64)

        def _children() -> Iterator[ShrinkTree[Any]]:
            # Shrink inside chosen first, also allow shrinking to strategy 0
            yield from chosen.children()
            yield strategies[0].draw(random.Random(fallback_seed))

        return ShrinkTree(chosen.value, _children)

    return _FnStrategy(_draw)


def _tuple_tree(trees: Tuple[ShrinkTree[Any], ...]) -> ShrinkTree[Tuple[Any, ...]]:
    val = tuple(t.value for t in trees)

    def _children() -> Iterator[ShrinkTree[Tuple[Any, ...]]]:
        for i, t in enumerate(trees):
            for child in t.children():
                yield _tuple_tree(trees[:i] + (child,) + trees[i + 1 :])

    return ShrinkTree(val, _children)


def tuples(*strategies: Strategy[Any]) -> Strategy[Tuple[Any, ...]]:
    def _draw(rng: random.Random) -> ShrinkTree[Tuple[Any, ...]]:
        return _tuple_tree(tuple(s.draw(rng) for s in strategies))

    return _FnStrategy(_draw)


def _list_tree(trees: Tuple[ShrinkTree[T], ...], min_size: int) -> ShrinkTree[List[T]]:
    val = [t.value for t in trees]

    def _children() -> Iterator[ShrinkTree[List[T]]]:
        n = len(trees)
        # 1. Aggressive chunk deletion (delta-debugging style)
        if n > min_size:
            if min_size == 0 and n > 1:
                yield _list_tree((), 0)
            half = max(1, (n - min_size) // 2)
            if n - half >= min_size:
                yield _list_tree(trees[half:], min_size)
                yield _list_tree(trees[: n - half], min_size)
            # 2. Single-element deletion
            for i in range(n):
                if n - 1 >= min_size:
                    yield _list_tree(trees[:i] + trees[i + 1 :], min_size)
        # 3. Shrink individual elements
        for i, t in enumerate(trees):
            for child in t.children():
                yield _list_tree(trees[:i] + (child,) + trees[i + 1 :], min_size)

    return ShrinkTree(val, _children)


def lists(
    elem: Strategy[T],
    *,
    min_size: int = 0,
    max_size: int = 8,
    unique_by: Optional[Callable[[T], Any]] = None,
) -> Strategy[List[T]]:
    def _draw(rng: random.Random) -> ShrinkTree[List[T]]:
        size = rng.randint(min_size, max_size)
        drawn: List[ShrinkTree[T]] = []
        seen: set = set()
        attempts = 0
        while len(drawn) < size and attempts < max(20, size * 10):
            attempts += 1
            t = elem.draw(rng)
            if unique_by is not None:
                k = unique_by(t.value)
                if k in seen:
                    continue
                seen.add(k)
            drawn.append(t)
        tree = _list_tree(tuple(drawn), min_size)
        if unique_by is not None:
            tree = tree.filter(lambda xs: len({unique_by(x) for x in xs}) == len(xs))
        return tree

    return _FnStrategy(_draw)


def dicts(
    keys: Strategy[T],
    values: Strategy[U],
    *,
    min_size: int = 0,
    max_size: int = 6,
) -> Strategy[Dict[T, U]]:
    pair_list = lists(tuples(keys, values), min_size=min_size, max_size=max_size, unique_by=lambda p: p[0])
    return pair_list.map(dict)


# ---------------------------------------------------------------------------
# String & Unicode Strategies
# ---------------------------------------------------------------------------

ASCII_IDENT = "abcdefghijklmnopqrstuvwxyz0123456789_-"
ASCII_PRINTABLE = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _-./:#@|[]()<>`'*\"!?,;+="
CJK_SAMPLE = "需求修复测试验收合并关闭发布状态待开始进行中处理上线备忘子单父单调度成员评审代码通过打回中文标点，。（）【】「」：！？"
UNICODE_EDGE = "\u200b\u200c\ufeff\u00a0—…·✓✅⚠️🔥🚀"
MARKDOWN_SPECIAL = "|`*_~[]()<>#\\!:\n\t "


def _string_tree(s: str, min_size: int) -> ShrinkTree[str]:
    def _children() -> Iterator[ShrinkTree[str]]:
        n = len(s)
        if n > min_size:
            if min_size == 0 and n > 1:
                yield ShrinkTree("")
            half = max(1, (n - min_size) // 2)
            if n - half >= min_size:
                yield _string_tree(s[: n - half], min_size)
                yield _string_tree(s[half:], min_size)
            for i in range(n):
                if n - 1 >= min_size:
                    yield _string_tree(s[:i] + s[i + 1 :], min_size)
        # Simplify characters toward 'a'
        for i, ch in enumerate(s):
            if ch not in ("a", "0", " "):
                yield _string_tree(s[:i] + "a" + s[i + 1 :], min_size)
                break

    return ShrinkTree(s, _children)


def text(
    alphabet: str = ASCII_PRINTABLE,
    *,
    min_size: int = 0,
    max_size: int = 32,
) -> Strategy[str]:
    if not alphabet:
        raise ValueError("alphabet must be non-empty")

    def _draw(rng: random.Random) -> ShrinkTree[str]:
        length = rng.randint(min_size, max_size)
        s = "".join(rng.choice(alphabet) for _ in range(length))
        return _string_tree(s, min_size)

    return _FnStrategy(_draw)


def unicode_text(*, min_size: int = 0, max_size: int = 40) -> Strategy[str]:
    """Mixed ASCII + CJK + Markdown + edge Unicode string generator."""
    return text(ASCII_PRINTABLE + CJK_SAMPLE + UNICODE_EDGE, min_size=min_size, max_size=max_size)


def identifier(*, min_size: int = 1, max_size: int = 14) -> Strategy[str]:
    def _draw(rng: random.Random) -> ShrinkTree[str]:
        first = rng.choice("abcdefghijklmnopqrstuvwxyz")
        rest_len = rng.randint(max(0, min_size - 1), max(0, max_size - 1))
        rest = "".join(rng.choice("abcdefghijklmnopqrstuvwxyz0123456789-_") for _ in range(rest_len))
        return _string_tree(first + rest, max(1, min_size))

    return _FnStrategy(_draw)


# ---------------------------------------------------------------------------
# Domain-Specific Generators for team-up
# ---------------------------------------------------------------------------


def gitlab_project_paths() -> Strategy[str]:
    """Generate valid GitLab group/subgroup/repo paths (1-3 group levels)."""

    def _seg(rng: random.Random) -> str:
        first = rng.choice("abcdefghijklmnopqrstuvwxyz")
        body = "".join(rng.choice("abcdefghijklmnopqrstuvwxyz0123456789-_") for _ in range(rng.randint(1, 8)))
        tail = rng.choice("abcdefghijklmnopqrstuvwxyz0123456789")
        return first + body + tail

    def _draw(rng: random.Random) -> ShrinkTree[str]:
        depth = rng.randint(2, 4)
        parts = [_seg(rng) for _ in range(depth)]
        val = "/".join(parts)

        def _children() -> Iterator[ShrinkTree[str]]:
            if len(parts) > 2:
                yield ShrinkTree("/".join(parts[-2:]))
            yield ShrinkTree("g/p")

        return ShrinkTree(val, _children)

    return _FnStrategy(_draw)


def gitlab_issue_urls(
    *,
    host: str = "git.example.com",
    include_work_items: bool = True,
    include_anchors: bool = False,
) -> Strategy[Dict[str, Any]]:
    """Generate structured GitLab issue URL cases with canonical metadata."""
    forms = ["issues", "work_items"] if include_work_items else ["issues"]

    def _draw(rng: random.Random) -> ShrinkTree[Dict[str, Any]]:
        proj = gitlab_project_paths().draw(rng).value
        iid = rng.randint(1, 99999)
        form = rng.choice(forms)
        dash = rng.choice(["/-/", "/"]) if form == "issues" else "/-/"
        anchor = f"#note_{rng.randint(1, 999999)}" if (include_anchors and rng.random() < 0.5) else ""
        url = f"https://{host}/{proj}{dash}{form}/{iid}{anchor}"
        canon = f"https://{host}/{proj}/-/issues/{iid}"
        return ShrinkTree(
            {
                "host": host,
                "project": proj,
                "iid": iid,
                "form": form,
                "anchor": anchor,
                "url": url,
                "canonical": canon,
            },
            lambda: iter(
                [
                    ShrinkTree(
                        {
                            "host": host,
                            "project": "g/p",
                            "iid": 1,
                            "form": "issues",
                            "anchor": "",
                            "url": f"https://{host}/g/p/-/issues/1",
                            "canonical": f"https://{host}/g/p/-/issues/1",
                        }
                    )
                ]
            ),
        )

    return _FnStrategy(_draw)


def iso_timestamps(
    *,
    base_epoch: int = 1796000000,
    min_offset_s: int = -40 * 86400,
    max_offset_s: int = 10 * 86400,
) -> Strategy[Tuple[float, str]]:
    """Generate (epoch_seconds, RFC3339 string) pairs across diverse timezones."""
    offsets_h = [0, 8, -5, 9, -8]

    def _draw(rng: random.Random) -> ShrinkTree[Tuple[float, str]]:
        delta = rng.randint(min_offset_s, max_offset_s)
        ts = float(base_epoch + delta)
        tz_h = rng.choice(offsets_h)
        tz = timezone(timedelta(hours=tz_h))
        dt = datetime.fromtimestamp(ts, tz=tz)
        if tz_h == 0 and rng.random() < 0.5:
            s = dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:23] + "Z"
        else:
            s = dt.isoformat()
        return ShrinkTree((ts, s))

    return _FnStrategy(_draw)


def markdown_index_tables() -> Strategy[Dict[str, Any]]:
    """Generate INDEX.md tables (| 任务 | 简述 | 调度者 | 状态 |) with handovers, backtick/bold/missing-pipe variants."""
    statuses = [
        "in-progress",
        "done",
        "delivered",
        "closed",
        "cancelled",
        "queued",
        "waiting",
        "blocked",
        "active",
    ]

    def _render(rows: List[Dict[str, Any]], tasks: List[str]) -> Dict[str, Any]:
        lines = [
            "# 任务索引",
            "",
            "| 任务标识 | 简述 | 调度者 | 状态 |",
            "| --- | --- | --- | --- |",
        ]
        for r in rows:
            t_cell = f"`{r['task']}`" if r["use_bt_task"] else r["task"]
            s_cell = f"**{r['status']}**" if r["bold_status"] else r["status"]
            if r["prev_scheduler"] and r["prev_scheduler"] != r["scheduler"]:
                o_cell = (
                    f"`{r['prev_scheduler']}` -> `{r['scheduler']}`"
                    if r["use_bt_sched"]
                    else f"{r['prev_scheduler']} -> {r['scheduler']}"
                )
            else:
                o_cell = f"`{r['scheduler']}`" if r["use_bt_sched"] else r["scheduler"]
            line = f"| {t_cell} | {r['summary']} | {o_cell} | {s_cell}"
            if not r["missing_pipe"]:
                line += " |"
            lines.append(line)
        return {"text": "\n".join(lines) + "\n", "rows": rows, "tasks": tasks}

    def _draw(rng: random.Random) -> ShrinkTree[Dict[str, Any]]:
        n_tasks = rng.randint(1, 5)
        n_rows = rng.randint(n_tasks, n_tasks + 5)
        repo_slug = rng.choice(["web-v1", "api-svc", "desktop", "proj"])
        tasks = list(dict.fromkeys(f"{repo_slug}-{rng.randint(1, 999)}" for _ in range(n_tasks)))
        schedulers = [f"sched-{i}" for i in range(1, 5)]
        rows: List[Dict[str, Any]] = []
        for _ in range(n_rows):
            task = rng.choice(tasks)
            status = rng.choice(statuses)
            sched = rng.choice(schedulers)
            prev_sched = rng.choice(schedulers) if rng.random() < 0.25 else None
            rows.append(
                {
                    "task": task,
                    "status": status,
                    "scheduler": sched,
                    "prev_scheduler": prev_sched,
                    "missing_pipe": rng.random() < 0.3,
                    "bold_status": rng.random() < 0.3,
                    "use_bt_task": rng.random() < 0.5,
                    "use_bt_sched": rng.random() < 0.5,
                    "summary": rng.choice(["修复登录", "拆单子任务", "Refactor API", "中文标题测试"]),
                }
            )

        def _tree(cur_rows: List[Dict[str, Any]]) -> ShrinkTree[Dict[str, Any]]:
            cur_tasks = list(dict.fromkeys(r["task"] for r in cur_rows))
            val = _render(cur_rows, cur_tasks)
            if len(cur_rows) <= 1:
                return ShrinkTree(val)
            return ShrinkTree(
                val,
                lambda: (_tree(cur_rows[:i] + cur_rows[i + 1 :]) for i in range(len(cur_rows))),
            )

        return _tree(rows)

    return _FnStrategy(_draw)


def corrupted_json_bytes() -> Strategy[bytes]:
    """Generate arbitrary corrupted/truncated/wrong-type JSON payloads."""
    samples = [
        b"",
        b"   \n\t",
        b"{",
        b'{"a": 1',
        b"[]",
        b"null",
        b"123",
        b'"just a string"',
        b"\xff\xfe\x00\x01not-utf8",
        b'{"nested": [1, 2, ',
        b"\xef\xbb\xbf{bad}",
    ]

    def _draw(rng: random.Random) -> ShrinkTree[bytes]:
        if rng.random() < 0.65:
            b = rng.choice(samples)
        else:
            raw = json.dumps({"k": rng.randint(0, 99), "arr": [1, 2, 3]}).encode()
            cut = rng.randint(0, max(0, len(raw) - 1))
            b = raw[:cut]
        return ShrinkTree(b, lambda: iter([ShrinkTree(b"")]))

    return _FnStrategy(_draw)


def jsonl_streams(record_strategy: Strategy[Dict[str, Any]], *, inject_corrupt: bool = True) -> Strategy[str]:
    """Generate JSONL text streams optionally interleaved with corrupt/blank lines."""

    def _draw(rng: random.Random) -> ShrinkTree[str]:
        n = rng.randint(1, 10)
        recs = [record_strategy.draw(rng).value for _ in range(n)]
        lines = [json.dumps(r, ensure_ascii=False) for r in recs]
        if inject_corrupt and rng.random() < 0.5:
            pos = rng.randint(0, len(lines))
            lines.insert(pos, rng.choice(["", "{broken json", "[]", "not-json", "   "]))
        return ShrinkTree("\n".join(lines) + "\n")

    return _FnStrategy(_draw)


def action_sequences(
    action_strategy: Strategy[T],
    *,
    min_size: int = 1,
    max_size: int = 18,
) -> Strategy[List[T]]:
    """Generate stateful test action sequences that shrink to minimal failing trace."""
    return lists(action_strategy, min_size=min_size, max_size=max_size)


def run_concurrent_tasks(fns: Sequence[Callable[[], Any]]) -> List[Tuple[Any, Optional[BaseException]]]:
    """Execute callables concurrently via a start barrier and collect (result, exc)."""
    barrier = threading.Barrier(len(fns))
    results: List[Tuple[Any, Optional[BaseException]]] = [(None, None)] * len(fns)

    def _worker(idx: int, fn: Callable[[], Any]) -> None:
        try:
            barrier.wait(timeout=5.0)
            results[idx] = (fn(), None)
        except BaseException as exc:  # noqa: BLE001
            results[idx] = (None, exc)

    threads = [threading.Thread(target=_worker, args=(i, fn), daemon=True) for i, fn in enumerate(fns)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
    return results


# ---------------------------------------------------------------------------
# Shrinking Engine & Property Runner
# ---------------------------------------------------------------------------


def _resolve_seed(name: str, explicit_seed: Optional[int]) -> int:
    env_seed = os.environ.get("PBT_SEED", "").strip()
    if env_seed:
        return int(env_seed)
    if explicit_seed is not None:
        return explicit_seed
    digest = hashlib.sha256(name.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") & 0x7FFFFFFF


def _resolve_examples(default_examples: int) -> int:
    env_ex = os.environ.get("PBT_EXAMPLES", "").strip()
    if env_ex:
        return max(1, int(env_ex))
    return default_examples


def _resolve_max_shrinks(default_shrinks: int) -> int:
    env_ms = os.environ.get("PBT_MAX_SHRINKS", "").strip()
    if env_ms:
        return max(0, int(env_ms))
    return default_shrinks


def _shrink_counterexample(
    trees: Tuple[ShrinkTree[Any], ...],
    check: Callable[[Tuple[Any, ...]], Optional[BaseException]],
    initial_exc: BaseException,
    max_shrinks: int,
) -> Tuple[Tuple[Any, ...], BaseException, int]:
    """Greedily descend the Rose tree to find a locally minimal failing input."""
    current = trees
    best_exc = initial_exc
    steps = 0
    budget = max_shrinks
    while budget > 0:
        improved = False
        for i, t in enumerate(current):
            for child in t.children():
                if budget <= 0:
                    break
                budget -= 1
                cand = current[:i] + (child,) + current[i + 1 :]
                exc = check(tuple(x.value for x in cand))
                if exc is not None:
                    current = cand
                    best_exc = exc
                    steps += 1
                    improved = True
                    break
            if improved:
                break
        if not improved:
            break
    return tuple(x.value for x in current), best_exc, steps


def check_property(
    prop_fn: Callable[..., Any],
    *strategies: Strategy[Any],
    examples: int = DEFAULT_EXAMPLES,
    seed: Optional[int] = None,
    max_shrinks: int = DEFAULT_MAX_SHRINKS,
    name: str = "",
) -> None:
    """Imperative runner: execute `prop_fn` over `examples` generated inputs with shrinking."""
    label = name or getattr(prop_fn, "__qualname__", repr(prop_fn))
    resolved_seed = _resolve_seed(label, seed)
    n_examples = _resolve_examples(examples)
    shrink_cap = _resolve_max_shrinks(max_shrinks)
    rng = random.Random(resolved_seed)

    def _run_one(args: Tuple[Any, ...]) -> Optional[BaseException]:
        try:
            prop_fn(*args)
            return None
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return exc

    for trial in range(1, n_examples + 1):
        trees = tuple(s.draw(rng) for s in strategies)
        orig_args = tuple(t.value for t in trees)
        exc = _run_one(orig_args)
        if exc is not None:
            shrunk_args, shrunk_exc, steps = _shrink_counterexample(trees, _run_one, exc, shrink_cap)
            tb = "".join(traceback.format_exception(type(shrunk_exc), shrunk_exc, shrunk_exc.__traceback__))
            msg = (
                f"Property {label} FAILED on trial {trial}/{n_examples} "
                f"(seed={resolved_seed}, reproduce with PBT_SEED={resolved_seed})\n"
                f"  Shrunk in {steps} step(s) to minimal counterexample:\n"
                f"    args = {shrunk_args!r}\n"
                f"  Original failing args:\n"
                f"    args = {orig_args!r}\n"
                f"  Error: {type(shrunk_exc).__name__}: {shrunk_exc}\n{tb}"
            )
            raise PropertyFailure(
                msg,
                seed=resolved_seed,
                trial=trial,
                original_args=orig_args,
                shrunk_args=shrunk_args,
                shrink_steps=steps,
                cause=shrunk_exc,
            ) from shrunk_exc


def forall(
    *strategies: Strategy[Any],
    examples: int = DEFAULT_EXAMPLES,
    seed: Optional[int] = None,
    max_shrinks: int = DEFAULT_MAX_SHRINKS,
) -> Callable[[Callable[..., Any]], Callable[..., None]]:
    """Decorator turning a unittest method into a shrunk property-based test."""

    def _decorator(fn: Callable[..., Any]) -> Callable[..., None]:
        @functools.wraps(fn)
        def _wrapper(self: Any) -> None:
            check_property(
                lambda *args: fn(self, *args),
                *strategies,
                examples=examples,
                seed=seed,
                max_shrinks=max_shrinks,
                name=f"{type(self).__module__}.{type(self).__name__}.{fn.__name__}",
            )

        return _wrapper

    return _decorator


# ---------------------------------------------------------------------------
# Historical Bug Traceability Registry & XFAIL/FOUND_BUG Support
# ---------------------------------------------------------------------------


@dataclass
class PropertyRecord:
    qualname: str
    module: str
    commits: Tuple[str, ...]
    bug_ids: Tuple[str, ...]
    subsystem: str
    summary: str
    found_bug: bool = False
    found_bug_note: str = ""


PROPERTY_REGISTRY: List[PropertyRecord] = []
FOUND_BUG_FAILURES: List[Dict[str, Any]] = []


def bug_property(
    *,
    commits: Sequence[str],
    bug_ids: Sequence[str] = (),
    subsystem: str = "",
    summary: str = "",
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Annotate a property test with the historical commit SHA(s) it covers."""
    norm_commits = tuple(c[:7] for c in commits)
    norm_ids = tuple(bug_ids)

    def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        rec = PropertyRecord(
            qualname=fn.__qualname__,
            module=fn.__module__,
            commits=norm_commits,
            bug_ids=norm_ids,
            subsystem=subsystem,
            summary=summary or (fn.__doc__ or "").strip().splitlines()[0] if (summary or fn.__doc__) else "",
        )
        PROPERTY_REGISTRY.append(rec)
        setattr(fn, "_pbt_record", rec)
        return fn

    return _decorator


def found_bug(
    *,
    commits: Sequence[str],
    bug_id: str,
    description: str,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Mark a property test that genuinely uncovered a residual bug on refactor/v2 (XFAIL/FOUND_BUG)."""

    def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        rec: Optional[PropertyRecord] = getattr(fn, "_pbt_record", None)
        if rec is not None:
            rec.found_bug = True
            rec.found_bug_note = f"[{bug_id}] {description}"

        @functools.wraps(fn)
        def _wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return fn(self, *args, **kwargs)
            except PropertyFailure as pf:
                FOUND_BUG_FAILURES.append(
                    {
                        "bug_id": bug_id,
                        "commits": list(commits),
                        "test": f"{type(self).__module__}.{type(self).__name__}.{fn.__name__}",
                        "description": description,
                        "seed": pf.seed,
                        "shrunk_args": repr(pf.shrunk_args),
                        "error": f"{type(pf.cause).__name__}: {pf.cause}",
                    }
                )
                raise

        return unittest.expectedFailure(_wrapped)

    return _decorator

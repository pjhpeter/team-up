#!/usr/bin/env python3
"""
team-up (refactor-v2) 可复现性能基准套件（纯 Python 3.9+ 标准库，100% 隔离临时目录）。

设计原则（防作弊、公平、去夹具噪音、可独立复现）：
1. 绝对不读写 ~/.hwf、~/.hwf/state 或任何真实 GitLab / 飞书 / Herdr 服务；所有数据在
   tempfile.TemporaryDirectory 内按固定随机种子确定性生成，并在 PATH 最前注入
   hc / glab / lark-cli 隔离拦截桩，运行结束后自动清理临时目录。
2. 严格分离 setup(work, rng) -> ctx（不计入耗时）与 run(ctx) -> payload（计时区间），
   且每轮都在全新隔离夹具上执行，既避免合成测试数据污染耗时，也杜绝跨轮状态残留。
3. 每个基准项均调用 scripts/ 真实生产代码（仅对外部网络/守护进程 I/O 提供离线 stub），
   并计算规范化输出 SHA-256 摘要（digest）与核心业务不变量断言，防止空壳缓存或跳过计算。
4. 支持 --compare <baseline.json> 自动核算每项与汇总加速比并强制校验 digest 一致性。

用法示例：
  python3 benchmarks/bench_suite.py --mode full --json benchmarks/baseline.json
  python3 benchmarks/bench_suite.py --mode quick --filter B04
  python3 benchmarks/bench_suite.py --compare benchmarks/baseline.json
  python3 benchmarks/bench_suite.py --mode quick --profile --filter B08
"""

from __future__ import annotations

import argparse
import cProfile
import hashlib
import importlib.util
import io
import json
import math
import os
import platform
import pstats
import random
import shutil
import sqlite3
import stat
import statistics
import subprocess
import sys
import tempfile
import time
import types
from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence


REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
DEFAULT_SEED = 20260417


# ---------------------------------------------------------------------------
# 统计与校验工具
# ---------------------------------------------------------------------------

def canonical_digest(obj: Any) -> str:
    # 约定：顶层键以 "_" 开头为仅观测指标（如 _hc_calls / _html_len / _yaml_lens），不参与防作弊语义摘要，
    # 避免优化消除冗余调用或精简 HTML/YAML 排版时误判 digest 失败。
    if isinstance(obj, dict):
        obj = {k: v for k, v in obj.items() if not str(k).startswith("_")}
    payload = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * pct / 100.0
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (rank - lo)


@dataclass
class BenchCase:
    bench_id: str
    category: str
    unit_ops: int
    unit_label: str
    full_iters: int
    quick_iters: int
    setup: Callable[[Path, random.Random], dict[str, Any]]
    run: Callable[[dict[str, Any]], dict[str, Any]]
    warmup: int = 1


# ---------------------------------------------------------------------------
# 隔离模块加载器（将 HWF_HOME / HWF_STATE_DIR 绑定到临时沙盒后再导入 scripts）
# ---------------------------------------------------------------------------

class IsolatedScriptLoader:
    """按隔离沙盒环境动态加载 scripts/*.py，绝不触碰真实 ~/.hwf。"""

    def __init__(self, sandbox_home: Path, state_dir: Path):
        self.sandbox_home = sandbox_home
        self.state_dir = state_dir
        self._modules: dict[str, types.ModuleType] = {}

    def prepare_sandbox(self) -> None:
        self.sandbox_home.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        for rel in ("roles.yaml", "jev-gates.json", "proactive-rules.md"):
            src = REPO_ROOT / rel
            if src.is_file():
                shutil.copy2(src, self.sandbox_home / rel)
        scripts_link = self.sandbox_home / "scripts"
        if not scripts_link.exists():
            os.symlink(str(SCRIPTS_DIR), str(scripts_link))

    def load(self, filename: str) -> types.ModuleType:
        if filename in self._modules:
            return self._modules[filename]
        path = SCRIPTS_DIR / filename
        mod_name = f"_bench_mod_{filename.replace('.py', '').replace('-', '_')}"
        spec = importlib.util.spec_from_file_location(mod_name, str(path))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        scripts_str = str(SCRIPTS_DIR)
        added = False
        if scripts_str not in sys.path:
            sys.path.insert(0, scripts_str)
            added = True
        try:
            spec.loader.exec_module(module)
        finally:
            if added and scripts_str in sys.path:
                sys.path.remove(scripts_str)
        for attr, target in (
            ("HWF_HOME", self.sandbox_home),
            ("STATE_PATH", self.state_dir / "gitlab-inbox.json"),
            ("INBOX_STATE", self.state_dir / "gitlab-inbox.json"),
            ("CLAIMS_PATH", self.state_dir / "scheduler-claims.json"),
        ):
            if hasattr(module, attr) and isinstance(getattr(module, attr), Path):
                setattr(module, attr, target)
        self._modules[filename] = module
        return module


# ---------------------------------------------------------------------------
# Protobuf 编码助手（生成真实 agy SQLite steps 载荷）
# ---------------------------------------------------------------------------

def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_bytes_field(fnum: int, data: bytes) -> bytes:
    return _pb_varint((fnum << 3) | 2) + _pb_varint(len(data)) + data


def _encode_agy_user_step(text: str) -> bytes:
    return _pb_bytes_field(10, _pb_bytes_field(1, text.encode("utf-8")))


def _encode_agy_assistant_step(text: str) -> bytes:
    return _pb_bytes_field(20, _pb_bytes_field(1, text.encode("utf-8")))


# ---------------------------------------------------------------------------
# 15 个代表性高负载基准场景（严格分离 setup 与 timed run）
# ---------------------------------------------------------------------------

def make_benchmarks(loader: IsolatedScriptLoader) -> list[BenchCase]:
    tr = loader.load("task-record.py")
    fs = loader.load("find-scheduler.py")
    ms = loader.load("member-settle.py")
    jg = loader.load("jev_gates.py")
    sl = loader.load("semantic-lint.py")
    ti = loader.load("task_intent.py")
    sec_mod = loader.load("secretary.py")
    fb = loader.load("feishu-bridge.py")
    pr = loader.load("proactive.py")
    rt = loader.load("retrospect.py")
    al = loader.load("active_locks.py")
    gi = loader.load("gitlab-inbox.py")
    rc = loader.load("role_config.py")
    hr = loader.load("herdr_runtime.py")
    gp = loader.load("gitlab_projects.py")
    drl = loader.load("dev-review-loop.py")
    jc = loader.load("jev_client.py")

    if hasattr(tr, "_FS"):
        tr._FS.HWF_HOME = loader.sandbox_home
        tr._FS.INBOX_STATE = loader.state_dir / "gitlab-inbox.json"
        tr._FS.CLAIMS_PATH = loader.state_dir / "scheduler-claims.json"
    if hasattr(tr, "_WR"):
        _stub_agents = [
            {"name": f"delivery-scheduler-w{w}-p{p}", "pane_id": f"w{w}:p{p}", "state": "idle"}
            for w in range(1, 7)
            for p in range(1, 5)
        ]
        tr._WR.list_agents = lambda: list(_stub_agents)

    # ---- B01: INDEX.md 批量写入 + 更新 + 读取（O(M^2) 全表重写与双重读取）----
    def b01_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        repo = work / "repo"
        hwf_tmp = repo / ".hwf" / "tmp"
        hwf_tmp.mkdir(parents=True, exist_ok=True)
        lines = ["# 任务索引", "", "| 任务标识 | 输入原文 | 调度者 | 状态 |", "|---|---|---|---|"]
        for i in range(1, 351):
            st = "done" if i <= 320 else "in-progress"
            w_id, p_id = (i % 6) + 1, (i % 4) + 1
            owner = f"`delivery-scheduler-w{w_id}-p{p_id}` / `w{w_id}:p{p_id}`"
            lines.append(f"| `proj-web-{i}` | 历史需求迭代任务 #{i} 优化渲染管线 | {owner} | {st} |")
        (hwf_tmp / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"repo": str(repo)}

    def b01_run(ctx: dict[str, Any]) -> dict[str, Any]:
        repo = ctx["repo"]
        read_counts: list[int] = []
        with redirect_stdout(io.StringIO()):
            for k in range(120):
                tag = f"proj-web-{1000 + k}"
                sched = f"delivery-scheduler-w{(k % 5) + 1}-p{(k % 3) + 1}"
                tr.index_add(repo, tag, f"新增高并发需求 #{1000 + k}（批量压测）", "in-progress", False, sched)
                if k % 2 == 0:
                    next_st = "reviewing" if k % 4 == 0 else "waiting"
                    tr.index_set(repo, tag, next_st, sched)
                    rows = fs.read_index(repo)
                    read_counts.append(len(rows))
        final_rows = fs.read_index(repo)
        assert len(final_rows) == 470
        return {
            "total_rows": len(final_rows),
            "in_progress": sum(1 for r in final_rows if r.status == "in-progress"),
            "reviewing": sum(1 for r in final_rows if r.status == "reviewing"),
            "waiting": sum(1 for r in final_rows if r.status == "waiting"),
            "read_sum": sum(read_counts),
            "last_task": final_rows[-1].task,
        }

    # ---- B02: find-scheduler.owner_of 高负载路由查询（300 origins + 400 INDEX + 40 STATE）----
    def b02_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        repo_a = work / "repo-frontend"
        repo_b = work / "repo-backend"
        for repo, prefix in ((repo_a, "frontend-web"), (repo_b, "backend-api")):
            tmp = repo / ".hwf" / "tmp"
            tmp.mkdir(parents=True, exist_ok=True)
            idx_lines = ["# 任务索引", "", "| 任务标识 | 输入原文 | 调度者 | 状态 |", "|---|---|---|---|"]
            for i in range(1, 201):
                st = "in-progress" if i > 180 else "done"
                w_id, p_id = (i % 5) + 1, (i % 4) + 1
                owner = f"`delivery-scheduler-w{w_id}-p{p_id}` / `w{w_id}:p{p_id}`"
                idx_lines.append(f"| `{prefix}-{i}` | 业务单 #{i} | {owner} | {st} |")
                if st == "in-progress":
                    tdir = tmp / f"{prefix}-{i}"
                    tdir.mkdir(parents=True, exist_ok=True)
                    url = f"https://git.example.com/{prefix.replace('-', '/')}/-/issues/{i}"
                    state_md = (
                        f"# 任务状态：{prefix}-{i}\n\n"
                        f"- 来源：{url}\n"
                        f"- 当前阶段：开发中（第 {i % 3 + 1} 轮评审）\n"
                        f"- 调度者：{owner}\n"
                        + "".join(f"- 进展记录 {j}: 处理模块 {j} 校验逻辑\n" for j in range(40))
                    )
                    (tdir / "STATE.md").write_text(state_md, encoding="utf-8")
            (tmp / "INDEX.md").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")

        origins: dict[str, dict[str, Any]] = {}
        query_urls: list[tuple[str, str]] = []
        # 两个仓库各 150 条 origin（覆盖 iid 51..200），保证 frontend/web 与 backend/api 均含 170..200 活跃单
        for repo, prefix in ((repo_a, "frontend/web"), (repo_b, "backend/api")):
            for iid in range(51, 201):
                url = f"https://git.example.com/{prefix}/-/issues/{iid}"
                origins[url] = {
                    "repo": str(repo),
                    "project": prefix,
                    "iid": iid,
                    "mode": "deliver",
                    "task": f"{prefix.replace('/', '-')}-{iid}" if iid <= 190 else "",
                }
                if iid >= 170:
                    query_urls.append((url, str(repo)))

        inbox_path = loader.state_dir / "gitlab-inbox.json"
        inbox_path.write_text(json.dumps({"origins": origins}, ensure_ascii=False), encoding="utf-8")
        fs.INBOX_STATE = inbox_path

        agents = [
            {
                "name": f"delivery-scheduler-w{w}-p{p}",
                "pane_id": f"w{w}:p{p}",
                "pane": f"w{w}:p{p}",
                "state": "idle" if (w + p) % 2 == 0 else "busy",
                "labels": {"hwf-role": "scheduler"},
            }
            for w in range(1, 6)
            for p in range(1, 5)
        ]
        target_195 = ("https://git.example.com/frontend/web/-/issues/195", str(repo_a))
        return {"repo_a": repo_a, "query_urls": query_urls, "agents": agents, "target_195": target_195}

    def b02_run(ctx: dict[str, Any]) -> dict[str, Any]:
        repo_a: Path = ctx["repo_a"]
        query_urls: list[tuple[str, str]] = ctx["query_urls"]
        agents: list[dict[str, Any]] = ctx["agents"]
        url_195, repo_195 = ctx["target_195"]
        results: list[tuple[str, Optional[str], Optional[str]]] = []
        before_195_pane: Optional[str] = None
        after_195_pane: Optional[str] = None
        for i in range(80):
            if i == 10:
                url, repo_str = url_195, repo_195
            elif i == 50:
                url, repo_str = url_195, repo_195
            else:
                url, repo_str = query_urls[i % len(query_urls)]
            if i == 40:
                # 中途真实改写 frontend-web-195 归属并追加新行（同时变动 st_size 与 st_mtime_ns），强验证缓存失效
                idx_file = repo_a / ".hwf" / "tmp" / "INDEX.md"
                txt = idx_file.read_text(encoding="utf-8")
                old_row = "| `frontend-web-195` | 业务单 #195 | `delivery-scheduler-w1-p4` / `w1:p4` | in-progress |"
                new_row = "| `frontend-web-195` | 业务单 #195 | `delivery-scheduler-w2-p2` / `w2:p2` | in-progress |"
                assert old_row in txt
                txt = txt.replace(old_row, new_row)
                txt += "| `frontend-web-201` | 中途新增业务单 #201 | `delivery-scheduler-w3-p1` / `w3:p1` | in-progress |\n"
                idx_file.write_text(txt, encoding="utf-8")
            info = fs.owner_of(url, repo_str, agents)
            if i == 10:
                before_195_pane = info.get("pane")
            elif i == 50:
                after_195_pane = info.get("pane")
            short_key = f"{url.split('/-/')[0].rsplit('/', 1)[-1]}#{url.rsplit('/', 1)[-1]}"
            results.append((short_key, info.get("task"), info.get("pane")))
        matched = sum(1 for _, t, p in results if t and p)
        assert matched == 80
        assert before_195_pane == "w1:p4" and after_195_pane == "w2:p2", (before_195_pane, after_195_pane)
        return {
            "queries": len(results),
            "matched": matched,
            "before_195_pane": before_195_pane,
            "after_195_pane": after_195_pane,
            "results": results,
        }

    # ---- B03: STATE.md 重复压缩写入 STATE-history.md（O(K^2) 历史重写）----
    def b03_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        repo = work / "repo"
        task = "frontend-web-900"
        tdir = repo / ".hwf" / "tmp" / task
        tdir.mkdir(parents=True, exist_ok=True)
        states: list[str] = []
        for round_no in range(25):
            parts = [
                f"# 任务状态：{task}", "",
                "- 当前阶段：开发中", "- 待用户事项：无", "",
                "## 背景与目标", "完整重构核心状态存储与索引管道，保持协议不变量不变。", "",
                "## 验收条件",
                "1. 关键路径提速 100 倍 | 证据：benchmarks/bench_suite.py 对比报告",
                "2. 868 单测全绿 | 证据：unittest discover 输出", "",
            ]
            for sec_i in range(1, 16):
                parts.append(f"## 第 {round_no}-{sec_i} 阶段进展")
                for b in range(28):
                    parts.append(f"- [R{round_no}.{sec_i}.{b}] 完成子模块 #{b} 剖析与边界校验，确认无回归问题。")
                parts.append("")
            states.append("\n".join(parts))
        return {"repo": str(repo), "task": task, "tdir": tdir, "states": states}

    def b03_run(ctx: dict[str, Any]) -> dict[str, Any]:
        repo, task, tdir, states = ctx["repo"], ctx["task"], ctx["tdir"], ctx["states"]
        state_path = tdir / "STATE.md"
        archived_total = 0
        for body in states:
            state_path.write_text(body, encoding="utf-8")
            res = tr.state_compact(repo, task, max_lines=160, keep_sections=4, keep_bullets=15)
            assert res.get("compacted") is True
            archived_total += max(0, int(res.get("before_lines", 0)) - int(res.get("after_lines", 0)))
        hist_lines = len((tdir / "STATE-history.md").read_text(encoding="utf-8").splitlines())
        assert hist_lines > 4000 and archived_total > 4000
        return {
            "rounds": len(states),
            "archived_total": archived_total,
            "history_lines": hist_lines,
            "final_state_lines": len(state_path.read_text(encoding="utf-8").splitlines()),
        }

    # ---- B04: role-ledger.jsonl 冷建索引 + 多方高频查询 + 中途追加验证（12,020 行 ~2.8MB）----
    def b04_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        ledger_path = loader.state_dir / "role-ledger.jsonl"
        repo = work / "repo"
        parent_tdir = repo / ".hwf" / "tmp" / "frontend-web-800"
        parent_tdir.mkdir(parents=True, exist_ok=True)
        # 写入真实 progress.json 关联 10 个子单 #801..#810，触发 independence_problems 逐子单联查（K+1=11 次）
        (parent_tdir / "progress.json").write_text(json.dumps({
            "issue": "https://git.example.com/frontend/web/-/issues/800",
            "steps": [
                {"step": idx + 1, "title": f"子单 {cid}", "child": cid, "status": "done"}
                for idx, cid in enumerate(range(801, 811))
            ],
        }, ensure_ascii=False), encoding="utf-8")

        base_ts = datetime(2026, 4, 1, 8, 0, 0, tzinfo=timezone.utc)
        roles = ["dev", "dev-be", "code-review", "arch", "arch-lite", "test"]
        rows: list[str] = []
        for i in range(12000):
            ts = (base_ts + timedelta(seconds=i * 30)).isoformat()
            sched = f"delivery-scheduler-w{(i % 15) + 1}-p{(i % 4) + 1}"
            task_num = 500 + (i % 120)
            role = roles[i % len(roles)]
            rows.append(json.dumps({
                "at": ts, "issue": f"#{task_num}", "profile": role,
                "name": f"m-{role}-{i % 20}",
                "pane_id": f"w{(i % 15) + 1}:p{(i % 4) + 2}",
                "session": f"sess-{i % 50}", "scheduler": sched,
                "cwd": str(repo), "task": f"frontend-web-{task_num}",
            }, ensure_ascii=False))
        # 子单 #801..#808 合规（不同成员/会话/窗格）；#809 刻意同人自审冲突；#810 刻意缺失独立评审
        for child_iid in range(801, 811):
            ts1 = (base_ts + timedelta(days=5, seconds=child_iid)).isoformat()
            rows.append(json.dumps({
                "at": ts1, "issue": f"#{child_iid}", "profile": "dev",
                "name": f"dev-{child_iid}", "pane_id": f"w1:p{child_iid - 799}",
                "session": f"sd-{child_iid}", "scheduler": "delivery-scheduler-w1-p1",
                "cwd": str(repo), "task": f"frontend-web-{child_iid}",
            }, ensure_ascii=False))
            if child_iid == 809:
                rows.append(json.dumps({
                    "at": ts1, "issue": "#809", "profile": "code-review",
                    "name": "dev-809", "pane_id": "w1:p10", "session": "sd-809",
                    "scheduler": "delivery-scheduler-w1-p1", "cwd": str(repo), "task": "frontend-web-809",
                }, ensure_ascii=False))
            elif child_iid != 810:
                rows.append(json.dumps({
                    "at": ts1, "issue": f"#{child_iid}", "profile": "code-review",
                    "name": f"rev-{child_iid}", "pane_id": f"w2:p{child_iid - 799}",
                    "session": f"sr-{child_iid}", "scheduler": "delivery-scheduler-w1-p1",
                    "cwd": str(repo), "task": f"frontend-web-{child_iid}",
                }, ensure_ascii=False))
        ledger_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

        parent_body = (
            "## 交付总结\n\n已完成所有子单汇总：\n"
            + "\n".join(f"- 子单 frontend/web#{cid}（开发 dev-{cid} / 独立评审 rev-{cid}）" for cid in range(801, 811))
            + "\n"
        )
        inbox = gi.Inbox({
            "host": "git.example.com", "allowed_users": ["pengjh"],
            "projects": {}, "dynamic_projects": False,
            "code_root": str(work / "code"), "local_config_path": str(work / "local.json"),
        }, {}, run=lambda *a, **k: None)
        return {
            "repo": str(repo),
            "ledger_path": ledger_path,
            "parent_body": parent_body,
            "inbox": inbox,
            "base_ts": base_ts,
            "since_ts": (base_ts + timedelta(days=2)).timestamp(),
        }

    def b04_run(ctx: dict[str, Any]) -> dict[str, Any]:
        probs = tr.independence_problems(
            ctx["parent_body"],
            kind="delivery-done",
            repo=ctx["repo"],
            task="frontend-web-800",
            issue_url="https://git.example.com/frontend/web/-/issues/800",
        )
        inbox = ctx["inbox"]
        since_ts = ctx["since_ts"]
        dispatch_counts = [
            inbox._count_scheduler_dispatches_since(f"delivery-scheduler-w{w}-p{(w % 4) + 1}", since_ts)
            for w in range(1, 16)
        ]
        arch_checks = [bool(drl._role_ledger_has_arch_for_task(f"frontend-web-{500 + t}")) for t in range(10)]
        before_w1 = dispatch_counts[0]
        before_arch_999 = drl._role_ledger_has_arch_for_task("frontend-web-999")

        # 中途向 role-ledger.jsonl 追加新行，强验证增量索引实时感知新增记录
        append_ts = (ctx["base_ts"] + timedelta(days=6)).isoformat()
        extra_rows = [
            json.dumps({
                "at": append_ts, "issue": f"#{950 + j}", "profile": "dev",
                "name": f"dev-new-{j}", "pane_id": "w1:p2", "session": f"s-new-{j}",
                "scheduler": "delivery-scheduler-w1-p2", "cwd": ctx["repo"],
                "task": f"frontend-web-{950 + j}",
            }, ensure_ascii=False)
            for j in range(10)
        ]
        extra_rows.append(json.dumps({
            "at": append_ts, "issue": "#999", "profile": "arch",
            "name": "arch-999", "pane_id": "w1:p5", "session": "s-arch-999",
            "scheduler": "delivery-scheduler-w1-p2", "cwd": ctx["repo"],
            "task": "frontend-web-999",
        }, ensure_ascii=False))
        with ctx["ledger_path"].open("a", encoding="utf-8") as fh:
            fh.write("\n".join(extra_rows) + "\n")

        after_w1 = inbox._count_scheduler_dispatches_since("delivery-scheduler-w1-p2", since_ts)
        after_arch_999 = bool(drl._role_ledger_has_arch_for_task("frontend-web-999"))

        assert len(probs) >= 2, f"expected >=2 independence problems, got {probs}"
        assert after_w1 == before_w1 + 11, (before_w1, after_w1)
        assert before_arch_999 is None and after_arch_999 is True
        return {
            "problems_count": len(probs),
            "problem_tags": sorted(tag for tag in ("#809", "#810") if any(tag in p for p in probs)),
            "dispatch_counts": dispatch_counts,
            "arch_checks": arch_checks,
            "delta_w1": after_w1 - before_w1,
            "arch_999_after": after_arch_999,
        }

    # ---- B05: member-settle 大型会话尾提取（12,000 行 ~7.5MB JSONL + 1,500 步 SQLite）----
    def b05_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        jsonl_path = work / "big-session.jsonl"
        base_ts = datetime(2026, 4, 10, 10, 0, 0, tzinfo=timezone.utc)
        filler = "分析模块代码与测试输出详情：" + ("src/core/engine.py:123 校验通过；" * 18)
        lines: list[str] = []
        for i in range(11990):
            role = "user" if i % 6 == 0 else "assistant"
            ts = (base_ts + timedelta(seconds=i)).isoformat()
            lines.append(json.dumps({
                "type": "message", "timestamp": ts,
                "message": {"id": f"msg_{i}", "role": role, "content": [{"type": "text", "text": f"[step {i}] {filler}"}]},
            }, ensure_ascii=False))
        tail_records = [
            ("user", "u_final", "请完成模块重构并输出验收报告。"),
            ("assistant", "a_main", "## 主汇报\n已完成全部改动并通过 868 项单测（sha=abc12345）。"),
            ("user", "u_mem", "[记忆检查] 请检查本轮是否需要沉淀长期记忆。"),
            ("assistant", "a_skip", "无需记忆"),
        ]
        for off, (role, mid, txt) in enumerate(tail_records, start=1):
            ts = (base_ts + timedelta(seconds=12000 + off)).isoformat()
            lines.append(json.dumps({
                "type": "message", "timestamp": ts,
                "message": {"id": mid, "role": role, "content": [{"type": "text", "text": txt}]},
            }, ensure_ascii=False))
        jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        db_path = work / "agy-session.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
        batch = []
        for idx in range(1496):
            if idx % 2 == 0:
                batch.append((idx, 14, _encode_agy_user_step(f"用户指令 #{idx}: " + filler[:160])))
            else:
                batch.append((idx, 15, _encode_agy_assistant_step(f"助手回复 #{idx}: " + filler)))
        batch.extend([
            (1496, 14, _encode_agy_user_step("请给出最终评审结论。")),
            (1497, 15, _encode_agy_assistant_step("## 评审结论：通过\n无阻塞缺陷，核心断言完备。")),
            (1498, 14, _encode_agy_user_step("[记忆检查] 是否有新经验写入记忆库？")),
            (1499, 15, _encode_agy_assistant_step("无需记忆")),
        ])
        conn.executemany("INSERT INTO steps VALUES (?, ?, ?)", batch)
        conn.commit()
        conn.close()
        return {"jsonl_path": jsonl_path, "db_path": db_path, "base_ts": base_ts}

    def b05_run(ctx: dict[str, Any]) -> dict[str, Any]:
        jsonl_path: Path = ctx["jsonl_path"]
        db_path: Path = ctx["db_path"]
        base_ts: datetime = ctx["base_ts"]
        replies = []
        for r in range(3):
            if r > 0:
                ts_extra = (base_ts + timedelta(seconds=12100 + r)).isoformat()
                with jsonl_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "type": "message", "timestamp": ts_extra,
                        "message": {"id": f"u_r{r}", "role": "user", "content": [{"type": "text", "text": f"补充检查 #{r}"}]},
                    }, ensure_ascii=False) + "\n")
                    fh.write(json.dumps({
                        "type": "message", "timestamp": ts_extra,
                        "message": {"id": f"a_r{r}", "role": "assistant", "content": [{"type": "text", "text": f"补充汇报 #{r} 完成"}]},
                    }, ensure_ascii=False) + "\n")
            txt, meta = ms.last_reply_with_meta(str(jsonl_path))
            assert txt is not None and meta.get("after_last_user") is True
            replies.append((txt[:40], bool(meta.get("after_last_user"))))

        db_txt, db_meta = ms.last_reply_with_meta(str(db_path))
        db_only = ms.last_agy_reply(str(db_path))
        assert db_txt == db_only and "评审结论：通过" in (db_txt or "")
        return {
            "jsonl_replies": replies,
            "db_reply": db_txt,
            "db_after_user": bool(db_meta.get("after_last_user")),
        }

    # ---- B06: jev_gates 大日志遥测汇总（20,000 行）+ 500 次配置读取（deepcopy 税）----
    def b06_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        tele_path = loader.state_dir / "jev-gates.jsonl"
        now_dt = datetime(2026, 4, 15, 12, 0, 0, tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()
        since_ts = (now_dt - timedelta(days=7)).timestamp()
        gates = ["gate4_semantic_lint", "gate5_media_guard", "gate5_note_guard", "gate2_intent"]
        cfg = jg.load_gates_config(loader.sandbox_home)
        lint_rids = [r["rule_id"] for r in (cfg.get("gate4_semantic_lint") or []) if r.get("enabled", True)]
        note_rids = [r["rule_id"] for r in (cfg.get("gate5_note_guard") or []) if r.get("enabled", True)]

        lines: list[str] = []
        for i in range(20000):
            age_days = 35.0 + (i % 90) if i < 14000 else (i % 29) + 0.1
            at = (now_dt - timedelta(days=age_days)).isoformat()
            gate = gates[i % len(gates)]
            ev = lint_rids[:4] if gate == "gate4_semantic_lint" else note_rids[:2]
            trig = {ev[0]: 0.88} if (i % 19 == 0 and ev) else {}
            near = {ev[-1]: 0.62} if (i % 13 == 0 and ev) else {}
            outcome = "blocked" if trig else ("exempted" if i % 41 == 0 else "clean")
            lines.append(json.dumps({
                "at": at, "gate": gate, "outcome": outcome,
                "eval": ev, "trig": trig, "near": near,
                "ctx": f"frontend/web#{100 + (i % 500)}",
            }, ensure_ascii=False))
        tele_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"since_ts": since_ts, "now_ts": now_ts}

    def b06_run(ctx: dict[str, Any]) -> dict[str, Any]:
        summary = jg.summarize_gate_telemetry(loader.state_dir, loader.sandbox_home, ctx["since_ts"], ctx["now_ts"])
        thr_sum = 0.0
        rule_total = 0
        for i in range(500):
            thr_sum += jg.threshold_of("semantic_lint_block", 0.75, loader.sandbox_home)
            if i % 5 == 0:
                rule_total += len(jg.active_rules("gate4_semantic_lint", loader.sandbox_home))
        assert summary["window_by_gate"]
        return {
            "window_gates": {k: v["total"] for k, v in summary["window_by_gate"].items()},
            "retired_candidates": len(summary["retirement_candidates"]),
            "thr_sum": round(thr_sum, 4),
            "rule_total": rule_total,
        }

    # ---- B07: semantic-lint 大 diff 规则准备与缓存（60 文件 / 180KB × 全量规则）----
    def b07_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        diff_chunks: list[str] = []
        exts = [".py", ".ts", ".vue", ".py", ".ts"]
        for i in range(60):
            ext = exts[i % len(exts)]
            fpath = f"src/module_{i // 10}/component_{i}{ext}"
            hunk_lines = [
                f"diff --git a/{fpath} b/{fpath}",
                f"--- a/{fpath}",
                f"+++ b/{fpath}",
                "@@ -10,15 +10,35 @@ def handle_request(ctx):",
            ]
            for j in range(12):
                hunk_lines.append(f"     val_{j} = ctx.get('field_{j}')")
            for j in range(25):
                hunk_lines.append(f"+    result_{j} = process_item(ctx, {i}, {j})  # deterministic change {i}:{j}")
            for j in range(5):
                hunk_lines.append(f"-    old_val_{j} = legacy_call({j})")
            diff_chunks.append("\n".join(hunk_lines) + "\n")
        return {"diff_text": "".join(diff_chunks), "cache_path": work / "semantic-lint-cache.json"}

    def b07_run(ctx: dict[str, Any]) -> dict[str, Any]:
        class StubJev:
            def __init__(self) -> None:
                self.calls = 0

            def decide(self, state: Any, questions: Mapping[str, Any], **kwargs: Any) -> Any:
                self.calls += 1
                answers = {qid: {"noul": 0.12} for qid in questions}
                return jc.JevResult(model="stub-jev", answers=answers, input_tokens=100, output_tokens=10)

        stub = StubJev()
        diff_text = ctx["diff_text"]
        cache_path = ctx["cache_path"]
        res_cold = sl.run_semantic_lint(
            diff_text, jev=stub, hwf_home=loader.sandbox_home, state_dir=loader.state_dir, cache_path=cache_path
        )
        res_warm1 = sl.run_semantic_lint(
            diff_text, jev=stub, hwf_home=loader.sandbox_home, state_dir=loader.state_dir, cache_path=cache_path
        )
        res_warm2 = sl.run_semantic_lint(
            diff_text, jev=stub, hwf_home=loader.sandbox_home, state_dir=loader.state_dir, cache_path=cache_path
        )
        assert res_cold["files_checked"] == 60
        assert res_warm1["cache_hits"] > 0 and res_warm2["cache_hits"] == res_warm1["cache_hits"]
        return {
            "files_checked": res_cold["files_checked"],
            "cold_status": res_cold["status"],
            "warm_cache_hits": res_warm1["cache_hits"],
            "jev_calls": stub.calls,
        }

    # ---- B08: secretary 路由候选准备 + task_intent 校验与长文本标题匹配 ----
    def b08_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        origins: dict[str, dict[str, Any]] = {}
        candidates: list[dict[str, Any]] = []
        for iid in range(1, 301):
            url = f"https://git.example.com/frontend/web/-/issues/{iid}"
            title = f"工作台第 {iid} 号需求：支持多画布导出与权限校验联动优化"
            origins[url] = {
                "repo": str(work / "repo"),
                "project": "frontend/web",
                "iid": iid,
                "mode": "deliver" if iid % 3 != 0 else "chat",
                "title": title,
            }
            if iid <= 180:
                candidates.append({
                    "iid": iid, "title": title, "project": "frontend/web", "url": url,
                    "state": "opened",
                    "labels": ["需求", "状态:开发中"] if iid % 2 == 0 else ["需求", "状态:等你处理"],
                })
        (loader.state_dir / "gitlab-inbox.json").write_text(
            json.dumps({"origins": origins}, ensure_ascii=False), encoding="utf-8"
        )

        class DummyBridge:
            def __init__(self) -> None:
                self.state: dict[str, Any] = {"bindings": {}, "followed": {}}
                self.cfg: dict[str, Any] = {"projects": ["frontend/web"], "secretary": {}}
                self.project: str = "frontend/web"

        sec = sec_mod.Secretary(DummyBridge(), home=loader.sandbox_home)
        recent = [{"sender": "user", "text": f"之前讨论过 #{10 + i} 多画布导出功能进度如何？"} for i in range(12)]
        queries = []
        for i in range(60):
            target_iid = 20 + (i % 150)
            if i % 3 == 0:
                msg = f"请帮我看一下 #{target_iid} 工作台第 {target_iid} 号需求：支持多画布导出与权限校验联动优化 的开发进度，顺便催下交付。"
                ref_kind, ev_str = "explicit", f"#{target_iid}"
            elif i % 3 == 1:
                msg = f"关于多画布导出与权限校验联动优化（第 {target_iid} 号需求）今天能上测试环境吗？如果阻塞了直接告诉我。"
                ref_kind, ev_str = "name", f"第 {target_iid} 号需求"
            else:
                msg = f"把 #{target_iid} 的验收标准补充一条，宽屏 1440px 下工具栏不要折叠。"
                ref_kind, ev_str = "explicit", f"#{target_iid}"
            queries.append((target_iid, msg, ref_kind, ev_str))
        return {"sec": sec, "candidates": candidates, "recent": recent, "queries": queries}

    def b08_run(ctx: dict[str, Any]) -> dict[str, Any]:
        sec, candidates, recent, queries = ctx["sec"], ctx["candidates"], ctx["recent"], ctx["queries"]
        prep_total = 0
        matched_rows: list[tuple[int, Optional[int], Optional[str], Optional[int], int]] = []
        for target_iid, msg, ref_kind, ev_str in queries:
            visible, active_cands, recent_out = sec._prepare_routing_candidates(msg, candidates, None, recent)
            prep_total += len(visible) + len(active_cands) + len(recent_out)
            relayed = ti.build_verified_relay_intent(msg, target_iid, "deliver", visible, None, recent)
            validated = ti.validate_intent(
                {
                    "action": "relay", "issue": target_iid, "mode": "deliver",
                    "reply": "", "reference": ref_kind, "evidence": ev_str,
                },
                msg, visible, None, recent,
            )
            matched_rows.append((
                target_iid,
                relayed.get("issue") if isinstance(relayed, dict) else None,
                relayed.get("reference") if isinstance(relayed, dict) else None,
                validated.get("issue") if isinstance(validated, dict) else None,
                len(visible),
            ))
        val_hits = sum(1 for row in matched_rows if row[3] is not None)
        assert prep_total > 0 and val_hits == len(queries)
        return {
            "prep_total": prep_total,
            "val_hits": val_hits,
            "matched_rows": matched_rows,
        }

    # ---- B09: feishu-bridge 真实 Bridge.handle 去重/时间归一化/落盘 + proactive 评分卡/HTML 报告 ----
    def b09_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        state_file = work / "feishu-state.json"
        b_state: dict[str, Any] = {
            "seen": [f"om_hist_{i}" for i in range(1800)],
            "posted_notes": [f"note_{i}" for i in range(1800)],
            "threads": {f"om_t_{i}": {"project": "frontend/web", "iid": i + 1, "chat_id": "oc_1"} for i in range(150)},
        }
        bridge = fb.Bridge(
            {
                "gitlab_host": "git.example.com",
                "default_project": "frontend/web",
                "users": {"ou_1": "pengjh"},
                "agent_account": "bot",
            },
            b_state,
            run=lambda *a, **k: subprocess.CompletedProcess([], 0, "{}", ""),
            user_token="",
            persist=lambda: fb.save_json(state_file, b_state),
        )
        raw_msgs = [
            {
                "message_id": f"om_hist_{i % 2400}",
                "chat_id": "oc_1",
                "root_id": "om_root_1",
                "create_time": "2026-04-15 10:23:45",
                "sender": {"sender_type": "app", "id": "cli_other"},
                "content": f"系统播报消息 #{i}",
            }
            for i in range(2000)
        ]

        pdir = work / "proactive_state"
        pdir.mkdir(parents=True, exist_ok=True)
        files = pr.Files(pdir)
        rules = [
            {"id": f"R{i}", "name": f"规则{i}", "mode": "observe" if i % 3 else "auto", "version": "v1"}
            for i in range(1, 13)
        ]
        now_ts = datetime(2026, 4, 15, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        obs_lines = []
        for i in range(2500):
            rid = f"O-{i:04d}"
            hit_rule = rules[i % len(rules)]
            obs_lines.append(json.dumps({
                "id": rid, "at": "2026-04-10T10:00:00+08:00", "kind": "issue",
                "project": "frontend/web", "iid": i + 1,
                "title": f"待观察工单 #{i + 1}",
                "url": f"https://git.example.com/frontend/web/-/issues/{i + 1}",
                "verdict": "would_accept" if i % 4 == 0 else ("accepted" if i % 7 == 0 else "ignore"),
                "rules": [
                    {"id": r["id"], "version": r["version"], "hit": r["id"] == hit_rule["id"], "why": f"命中 {r['id']}"}
                    for r in rules[:6]
                ],
                "summary": "待观察摘要", "reason": "自动判定",
            }, ensure_ascii=False))
        files.records.write_text("\n".join(obs_lines) + "\n", encoding="utf-8")

        mark_lines = []
        for i in range(1000):
            mk = "ok" if i % 5 != 0 else ("wrong" if i % 10 != 0 else "should")
            mark_lines.append(json.dumps({
                "id": f"O-{i:04d}", "at": "2026-04-12T10:00:00+08:00",
                "mark": mk, "rule": f"R{(i % 12) + 1}" if mk == "should" else "",
                "reason": "抽检", "severe": False,
            }, ensure_ascii=False))
        files.marks.write_text("\n".join(mark_lines) + "\n", encoding="utf-8")
        p_state = {"rule_seen": {r["id"]: {"v1": now_ts - 15 * 86400} for r in rules}}
        return {
            "bridge": bridge, "raw_msgs": raw_msgs, "files": files,
            "rules": rules, "p_state": p_state, "now_ts": now_ts,
        }

    def b09_run(ctx: dict[str, Any]) -> dict[str, Any]:
        bridge = ctx["bridge"]
        norm_ok = 0
        for idx, raw in enumerate(ctx["raw_msgs"]):
            norm = fb.normalize_history(raw, default_root="om_root_1")
            if norm.get("message_id"):
                norm_ok += 1
            bridge.handle(norm)
            if idx % 100 == 0:
                bridge.persist()
        cards = pr.scorecards(ctx["files"], ctx["rules"], ctx["p_state"], ctx["now_ts"])
        html_doc = pr.render_report(ctx["files"], ctx["rules"], ctx["p_state"], ctx["now_ts"])
        rules_in_html = sum(1 for r in ctx["rules"] if r["id"] in html_doc)
        sample_rids_in_html = all(rid in html_doc for rid in ("O-0000", "O-1000", "O-2496", "O-2499"))
        assert len(cards) == 12 and rules_in_html == 12 and sample_rids_in_html and "<html" in html_doc.lower()
        seen_list = list(bridge.state["seen"])
        card_tuples = [
            (
                c["id"], c["mode"], c["ok"], c["wrong"], c["severe"],
                c["should"], c["unmarked"], c["days"],
                round(c["precision"], 4) if c["precision"] is not None else None,
                bool(c["ready"]),
            )
            for c in cards
        ]
        return {
            "norm_ok": norm_ok,
            "seen_len": len(seen_list),
            "seen_edges": seen_list[:5] + seen_list[-5:],
            "cards": card_tuples,
            "html_rules_in_doc": rules_in_html,
            "html_samples_ok": sample_rids_in_html,
            "_html_len": len(html_doc),
        }

    # ---- B10: retrospect 日志过滤 + omp 会话扫描 + 任务目录采集 ----
    def b10_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        now_dt = datetime(2026, 4, 15, 12, 0, 0, tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()
        since_ts = (now_dt - timedelta(days=7)).timestamp()

        omp_root = work / "omp_sessions"
        for f_idx in range(6):
            sub = omp_root / (f".herdr-worktrees-repo-{f_idx}" if f_idx % 2 == 0 else f"sched-{f_idx}")
            sub.mkdir(parents=True, exist_ok=True)
            jpath = sub / f"session_{f_idx}.jsonl"
            jlines = []
            elapsed_s = 0
            for l_idx in range(2500):
                elapsed_s += 240 if (l_idx > 0 and l_idx % 50 == 0) else 10
                ts = (now_dt - timedelta(days=3) + timedelta(seconds=elapsed_s)).isoformat()
                extra = ""
                if l_idx % 120 == 0:
                    extra = ',"event":"compaction"'
                if l_idx % 45 == 0:
                    extra += ',"async":true'
                if l_idx % 80 == 0:
                    extra += ',"cmd":"hc send w1:p2 \'请执行第 ' + str(l_idx) + ' 步测试并回传结果\'"'
                jlines.append(f'{{"timestamp":"{ts}","step":{l_idx}{extra},"payload":"{"x" * 260}"}}')
            jpath.write_text("\n".join(jlines) + "\n", encoding="utf-8")
            file_ts = now_ts - 3600 * (f_idx + 1)
            os.utime(jpath, (file_ts, file_ts))

        log_lines: list[str] = []
        for i in range(16000):
            ts_str = (now_dt - timedelta(days=(12 if i < 6000 else 2)) + timedelta(seconds=i)).strftime("%Y-%m-%dT%H:%M:%S")
            log_lines.append(f"{ts_str} [inbox] processed event #{i % 9000} for frontend/web#{(i % 200) + 1}")
            if i % 4 == 0:
                log_lines.append(f"  continuation_detail=step_{i}_payload_wrapped_across_terminal_pane")

        tasks_root = work / "tasks_repo" / ".hwf" / "tmp"
        task_dirs: list[Path] = []
        for t_idx in range(30):
            td = tasks_root / f"frontend-web-{300 + t_idx}"
            td.mkdir(parents=True, exist_ok=True)
            state_fp = td / "STATE.md"
            state_fp.write_text(
                f"# 任务状态：frontend-web-{300 + t_idx}\n- 当前阶段：已完成\n"
                f"- 来源：https://git.example.com/frontend/web/-/issues/{300 + t_idx}\n"
                + "\n".join(f"- 记录 {j}: 完成检查" for j in range(40)),
                encoding="utf-8",
            )
            notes_fp = td / "notes.jsonl"
            notes_fp.write_text("\n".join(
                json.dumps({"ts": (now_dt - timedelta(days=2)).isoformat(), "kind": "step-done", "body": f"步骤 {j} 完成"})
                for j in range(15)
            ) + "\n", encoding="utf-8")
            t_ts = now_ts - 86400 * 2 + t_idx * 60
            os.utime(state_fp, (t_ts, t_ts))
            os.utime(notes_fp, (t_ts, t_ts))
            task_dirs.append(td)

        return {
            "omp_root": omp_root, "log_lines": log_lines,
            "task_dirs": task_dirs, "since_ts": since_ts, "now_ts": now_ts,
        }

    def b10_run(ctx: dict[str, Any]) -> dict[str, Any]:
        omp_stats = rt._collect_omp_sessions(ctx["omp_root"], ctx["since_ts"])
        filtered = rt._filter_timed_lines(ctx["log_lines"], ctx["since_ts"])
        non_null_tasks = [
            t for t in (rt._collect_task_dir(td, ctx["since_ts"], ctx["now_ts"]) for td in ctx["task_dirs"])
            if t is not None
        ]
        assert len(omp_stats) == 6 and len(filtered) > 1000 and len(non_null_tasks) == 30 and sum(x["step_gaps_3m_to_15m"] for x in omp_stats) > 0
        return {
            "omp_files": len(omp_stats),
            "omp_gaps": sum(x["step_gaps_3m_to_15m"] for x in omp_stats),
            "filtered_logs": len(filtered),
            "tasks_collected": len(non_null_tasks),
        }

    # ---- B11: active_locks + gitlab-inbox 调度者巡检（锁/冷却/members/busy/_hc_list_agents）----
    def b11_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        loops_dir = loader.state_dir / "active-loops"
        cool_dir = loops_dir / "cooldown"
        cool_dir.mkdir(parents=True, exist_ok=True)
        now_ts = 1776254400.0  # 固定确定性时间戳
        for i in range(25):
            (loops_dir / f"lock-{i}.json").write_text(json.dumps({
                "kind": "dev-review-loop",
                "pid": 999900 + i,
                "scheduler": f"delivery-scheduler-w{(i % 10) + 1}-p1",
                "pane_id": f"w{(i % 10) + 1}:p1",
                "task": f"frontend-web-{100 + i}",
                "started_at": now_ts - 5,
            }), encoding="utf-8")
        for i in range(15):
            # 前 5 个处于 20s 冷却保护期内（准确使用 active_locks 读取的 finished_at / pane_id 字段），后 10 个已过期
            (cool_dir / f"cd-{i}.json").write_text(json.dumps({
                "kind": "dev-review-loop",
                "scheduler": f"delivery-scheduler-w{(i % 10) + 1}-p1",
                "pane_id": f"w{(i % 10) + 1}:p1",
                "task": f"frontend-web-{100 + i}",
                "finished_at": now_ts - (5 if i < 5 else 60),
            }), encoding="utf-8")
        members = {
            f"w{(i % 12) + 1}:p{(i % 5) + 2}": {
                "scheduler": f"delivery-scheduler-w{(i % 12) + 1}-p1",
                "profile": "dev" if i % 2 == 0 else "code-review",
                "task": f"frontend-web-{100 + (i % 30)}",
                "created_at": now_ts - 120,
            }
            for i in range(120)
        }
        (loader.state_dir / "members.json").write_text(json.dumps(members), encoding="utf-8")

        ps_text = "\n".join(f"{50000 + i} /usr/bin/python3 scripts/worker_{i}.py --task t{i}" for i in range(400))
        terminals = []
        raw_hc_terminals = []
        for i in range(1, 26):
            is_sched = i <= 15
            name = f"delivery-scheduler-w{i}-p1" if is_sched else f"dev-member-w{i - 15}-p2"
            pane = f"w{i}:p1" if is_sched else f"w{i - 15}:p2"
            labels = {"hwf-role": "scheduler"} if is_sched else {"hwf-role": "dev"}
            st_val = "idle" if is_sched else ("working" if i % 2 == 0 else "idle")
            terminals.append({
                "name": name, "pane": pane, "pane_id": pane, "address": pane,
                "state": "live", "alive": True, "agent_state": st_val, "agent_status": st_val,
                "agent_kind": "agy" if i % 2 == 0 else "omp",
                "labels": labels, "idle_seconds": 3600, "cwd": str(work / "repo"),
            })
            raw_hc_terminals.append({
                "address": pane, "name": name, "state": "live", "status": st_val,
                "reported": True, "labels": labels, "cwd": str(work / "repo"),
                "agent": "agy" if i % 2 == 0 else "omp",
            })

        repo = work / "repo"
        (repo / ".hwf" / "tmp").mkdir(parents=True, exist_ok=True)
        (repo / ".hwf" / "tmp" / "INDEX.md").write_text(
            "# 任务索引\n\n| 任务标识 | 输入原文 | 调度者 | 状态 |\n|---|---|---|---|\n"
            + "\n".join(
                f"| `frontend-web-{100 + i}` | 单 #{100 + i} | `delivery-scheduler-w{(i % 15) + 1}-p1` / `w{(i % 15) + 1}:p1` | in-progress |"
                for i in range(20)
            ) + "\n",
            encoding="utf-8",
        )
        origins = {
            f"https://git.example.com/frontend/web/-/issues/{100 + i}": {
                "repo": str(repo), "project": "frontend/web", "iid": 100 + i, "mode": "deliver",
            }
            for i in range(20)
        }
        (loader.state_dir / "gitlab-inbox.json").write_text(json.dumps({"origins": origins}), encoding="utf-8")
        return {
            "work": work, "repo": repo, "now_ts": now_ts, "ps_text": ps_text,
            "terminals": terminals, "raw_hc_terminals": raw_hc_terminals, "origins": origins,
        }

    def b11_run(ctx: dict[str, Any]) -> dict[str, Any]:
        now_ts = ctx["now_ts"]
        ps_text = ctx["ps_text"]
        terminals = ctx["terminals"]
        raw_hc_terminals = ctx["raw_hc_terminals"]
        term_by_pane = {t["address"]: t for t in raw_hc_terminals}
        hc_calls = 0

        def fake_run(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess:
            nonlocal hc_calls
            argv = [str(x) for x in cmd]
            exe = os.path.basename(argv[0]) if argv else ""
            if exe == "hc":
                hc_calls += 1
                if len(argv) >= 2 and argv[1] == "ls":
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"terminals": raw_hc_terminals}), "")
                if len(argv) >= 2 and argv[1] == "get":
                    return subprocess.CompletedProcess(argv, 0, json.dumps(term_by_pane.get(argv[-1], {})), "")
                if len(argv) >= 2 and argv[1] == "read":
                    return subprocess.CompletedProcess(argv, 0, "ready > \n", "")
                return subprocess.CompletedProcess(argv, 0, "{}", "")
            if exe == "ps":
                return subprocess.CompletedProcess(argv, 0, ps_text, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        reasons = [
            al.blocking_reason(
                f"delivery-scheduler-w{(i % 15) + 1}-p1", f"w{(i % 15) + 1}:p1",
                agents=terminals, task=f"frontend-web-{100 + i}", now=now_ts,
                ps_output=ps_text, state_root=loader.state_dir, pane_screen="ready >",
            ) or "none"
            for i in range(1, 41)
        ]
        inbox = gi.Inbox(
            {
                "host": "git.example.com", "allowed_users": ["pengjh"],
                "projects": {"frontend/web": str(ctx["repo"])}, "dynamic_projects": False,
                "code_root": str(ctx["work"] / "code"), "local_config_path": str(ctx["work"] / "local.json"),
            },
            {"origins": ctx["origins"]},
            run=fake_run,
        )
        busy = inbox._busy_scheduler_names(terminals, fs)
        active_flags = [
            inbox._scheduler_has_active_members(f"delivery-scheduler-w{w}-p1", f"w{w}:p1", terminals)
            for w in range(1, 16)
        ]
        detailed_agents = inbox._hc_list_agents(detailed=True)
        reasons_hit = sum(1 for x in reasons if x != "none")
        active_cnt = sum(active_flags)
        assert len(detailed_agents) == 25 and len(busy) > 0 and reasons_hit > 0 and active_cnt > 0, (
            reasons_hit, active_cnt, len(busy)
        )
        return {
            "reasons_non_none": reasons_hit,
            "busy_names": sorted(busy),
            "active_scheds": active_cnt,
            "active_flags": active_flags,
            "_hc_calls": hc_calls,
        }

    # ---- B12: role_config 冷解析 + 编译 herdr 配置 + 渲染 YAML（30 轮）----
    def b12_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        return {"hwf_home": loader.sandbox_home}

    def b12_run(ctx: dict[str, Any]) -> dict[str, Any]:
        import yaml
        hwf_home = ctx["hwf_home"]
        yaml_lens = 0
        role_counts = 0
        last_compiled: dict[str, Any] = {}
        last_rendered = ""
        for _ in range(30):
            rc.clear_cache()
            data = rc.load_roles(hwf_home, include_local=False)
            compiled = rc.compile_herdr_config(data, hwf_home=hwf_home, write_settings=False, portable=True)
            rendered = rc.render_herdr_config_yaml(data, hwf_home=hwf_home, write_settings=False, portable=True)
            role_counts += len(compiled.get("profiles") or {})
            yaml_lens += len(rendered)
            last_compiled = compiled
            last_rendered = rendered
        parsed_rendered = yaml.safe_load(last_rendered)
        assert role_counts > 0 and parsed_rendered == last_compiled
        return {
            "iterations": 30,
            "role_counts": role_counts,
            "default_profile": last_compiled.get("default_profile"),
            "compiled_semantic": last_compiled,
            "_yaml_lens": yaml_lens,
        }

    # ---- B13: Markdown 验收表 / 折叠块清理 / 理解卡 / 评审结果解析（50 篇大文档）----
    def b13_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        acc_rows = "\n".join(
            f"| {i} | 当并发请求达到 {i * 10} QPS 时接口 P95 保持在 {50 + i}ms 以内且返回码 200 | 自动回归日志与压测截图 evidence_{i}.png | 通过 |"
            for i in range(1, 31)
        )
        big_note = (
            "## 交付验收汇总\n\n"
            "<details><summary>完整执行日志（点击展开）</summary>\n\n"
            "```python\n" + "\n".join(f"assert metric_{i} < 100  # line {i}" for i in range(80)) + "\n```\n\n"
            "</details>\n\n"
            "### 验收清单\n\n"
            "| 编号 | 验收条件 | 证据 | 结论 |\n|---|---|---|---|\n"
            f"{acc_rows}\n\n"
            "<details><summary>补充调试信息</summary>\n" + ("调试输出行\n" * 60) + "</details>\n"
        )
        card_text = (
            "## 需求理解卡\n\n"
            "### 现状\n`scripts/find-scheduler.py:345` 每次查询全量读文件\n\n"
            "### 历史与坑\n已检索 `docs/` 与历史 issue，确认无兼容包袱\n\n"
            "### 验收条件\n"
            "1. 核心路径提速 >= 100x ｜ 证据：benchmarks/bench_suite.py 报告\n"
            "2. 868 个既有单测全部通过 ｜ 证据：unittest 输出\n\n"
            "### 验收前提\n无特殊前提\n"
        )
        review_md = (
            "# 代码评审报告\n\n"
            + "\n".join(f"- 检查项 {i}：`scripts/module_{i % 10}.py:{10 + i}` 边界逻辑核验通过" for i in range(180))
            + "\n\n## 阻塞问题\n无\n\n## 结论\n通过\n"
        )
        return {"big_note": big_note, "card_text": card_text, "review_md": review_md}

    def b13_run(ctx: dict[str, Any]) -> dict[str, Any]:
        big_note, card_text, review_md = ctx["big_note"], ctx["card_text"], ctx["review_md"]
        stripped_len = 0
        acc_probs = 0
        card_probs = 0
        pass_cnt = 0
        for _ in range(50):
            stripped_len += len(tr._strip_folded_and_fences(big_note))
            acc_probs += len(tr.acceptance_table_problems(big_note, kind="delivery-done"))
            card_probs += len(tr.card_check(card_text))
            if drl.parse_review_result(review_md).get("verdict") == "pass":
                pass_cnt += 1
        assert stripped_len > 0 and pass_cnt == 50 and card_probs == 0
        return {"stripped_len": stripped_len, "acc_probs": acc_probs, "card_probs": card_probs, "pass_cnt": pass_cnt}

    # ---- B14: N+1 子进程开销（真实轻量 hc ls + 完整 hc get 20 终端 + RepoResolver 30 仓）----
    def b14_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        bin_dir = work / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        # 严格对齐真实 hc 协议（见 tests/test_herdr_runtime.py:26-69）：
        # hc ls --json 仅返回轻量列表字段（不含 labels/foreground/created_ms/reported），完整字段仅由 hc get --json 返回
        ls_terms = [
            {
                "address": f"w{i}:p1",
                "name": f"delivery-scheduler-w{i}-p1",
                "agent": "antigravity-cli",
                "cwd": str(work / "repo"),
                "state": "live",
                "status": "idle",
                "turn": 0,
            }
            for i in range(1, 21)
        ]
        get_terms = {
            f"w{i}:p1": {
                "address": f"w{i}:p1",
                "name": f"delivery-scheduler-w{i}-p1",
                "state": "live",
                "status": {"state": "idle", "app": "antigravity-cli"},
                "cwd": str(work / "repo"),
                "foreground": {"cwd": str(work / "repo"), "name": "agy", "pid": 40000 + i},
                "argv": ["agy", "--model", "opus"],
                "pid": 40000 + i,
                "created_ms": 1700000000000 + i * 1000,
                "reported": True,
                "labels": {"hwf.role": "scheduler", "herdr.space": "sp1", "herdr.tab": f"tb{i}"},
            }
            for i in range(1, 21)
        }
        stub_file = work / "stub_hc_data.json"
        stub_file.write_text(json.dumps({"ls": ls_terms, "get": get_terms}), encoding="utf-8")
        hc_stub = bin_dir / "hc"
        hc_stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"DATA = json.load(open({str(stub_file)!r}))\n"
            "if len(sys.argv) >= 2 and sys.argv[1] == 'ls':\n"
            "    print(json.dumps({'hidden_finished': 0, 'terminals': DATA['ls']}))\n"
            "elif len(sys.argv) >= 2 and sys.argv[1] == 'get':\n"
            "    target = sys.argv[-1]\n"
            "    print(json.dumps(DATA['get'].get(target, {})))\n"
            "else:\n"
            "    print('{}')\n",
            encoding="utf-8",
        )
        hc_stub.chmod(hc_stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        clones_root = work / "code"
        clones_root.mkdir(parents=True, exist_ok=True)
        for i in range(30):
            rdir = clones_root / f"service-{i}"
            gdir = rdir / ".git"
            (gdir / "objects").mkdir(parents=True, exist_ok=True)
            (gdir / "refs").mkdir(parents=True, exist_ok=True)
            (gdir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (gdir / "config").write_text(
                "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
                f"[remote \"origin\"]\n\turl = git@git.example.com:team/service-{i}.git\n",
                encoding="utf-8",
            )
        return {"hc_stub": str(hc_stub), "clones_root": clones_root, "work": work}

    def b14_run(ctx: dict[str, Any]) -> dict[str, Any]:
        agents = hr.list_agents(detailed=True, binary=ctx["hc_stub"])
        resolver = gp.RepoResolver(
            "git.example.com", {},
            code_root=ctx["clones_root"], hwf_home=loader.sandbox_home,
            local_config_path=ctx["work"] / "local.json", run=subprocess.run,
        )
        resolver._scan_local_clones()
        assert len(agents) == 20 and len(resolver.paths) == 30
        assert all((a.get("labels") or {}).get("hwf.role") == "scheduler" for a in agents)
        return {
            "agents": sorted((a["name"], a["pane_id"], a["agent"], a["agent_status"], (a.get("labels") or {}).get("hwf.role")) for a in agents),
            "clones": sorted((proj, os.path.basename(path)) for proj, path in resolver.paths.items()),
        }

    # ---- B15: 端到端 CLI 冷启动（card-check + agy-scheduler-guard + find-scheduler --owner-of）----
    def b15_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        bin_dir = work / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        ls_terms = [
            {
                "address": f"w{i}:p1",
                "name": f"delivery-scheduler-w{i}-p1",
                "agent": "antigravity-cli",
                "cwd": str(work / "repo"),
                "state": "live",
                "status": "idle",
                "turn": 0,
            }
            for i in range(1, 21)
        ]
        get_terms = {
            f"w{i}:p1": {
                "address": f"w{i}:p1",
                "name": f"delivery-scheduler-w{i}-p1",
                "state": "live",
                "status": {"state": "idle", "app": "antigravity-cli"},
                "cwd": str(work / "repo"),
                "foreground": {"cwd": str(work / "repo"), "name": "agy", "pid": 40000 + i},
                "reported": True,
                "labels": {"hwf.role": "scheduler"},
            }
            for i in range(1, 21)
        }
        stub_file = work / "stub_hc_data.json"
        stub_file.write_text(json.dumps({"ls": ls_terms, "get": get_terms}), encoding="utf-8")
        hc_stub = bin_dir / "hc"
        hc_stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"DATA = json.load(open({str(stub_file)!r}))\n"
            "if len(sys.argv) >= 2 and sys.argv[1] == 'ls':\n"
            "    print(json.dumps({'hidden_finished': 0, 'terminals': DATA['ls']}))\n"
            "elif len(sys.argv) >= 2 and sys.argv[1] == 'get':\n"
            "    target = sys.argv[-1]\n"
            "    print(json.dumps(DATA['get'].get(target, {})))\n"
            "else:\n"
            "    print('{}')\n",
            encoding="utf-8",
        )
        hc_stub.chmod(hc_stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        card_file = work / "card.md"
        card_file.write_text(
            "## 需求理解卡\n\n### 现状\n`scripts/a.py:1` 存在瓶颈\n\n"
            "### 历史与坑\n已排查无坑\n\n### 验收条件\n1. 提速 100 倍 ｜ 证据：报告\n\n"
            "### 验收前提\n无特殊前提\n",
            encoding="utf-8",
        )
        repo = work / "repo"
        (repo / ".hwf" / "tmp").mkdir(parents=True, exist_ok=True)
        (repo / ".hwf" / "tmp" / "INDEX.md").write_text(
            "# 任务索引\n\n| 任务标识 | 输入原文 | 调度者 | 状态 |\n|---|---|---|---|\n"
            "| `team-service-1-42` | 需求 42 | `delivery-scheduler-w5-p1` / `w5:p1` | in-progress |\n",
            encoding="utf-8",
        )
        (loader.state_dir / "gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                "https://git.example.com/team/service-1/-/issues/42": {
                    "repo": str(repo), "project": "team/service-1", "iid": 42, "task": "team-service-1-42",
                }
            }
        }), encoding="utf-8")
        env = dict(os.environ)
        env["HWF_HOME"] = str(loader.sandbox_home)
        env["HWF_STATE_DIR"] = str(loader.state_dir)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        return {"env": env, "work": work, "card_file": card_file, "repo": repo}

    def b15_run(ctx: dict[str, Any]) -> dict[str, Any]:
        env = ctx["env"]
        r1 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "task-record.py"), "card-check", "--file", str(ctx["card_file"])],
            capture_output=True, text=True, env=env, timeout=15,
        )
        r2 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "agy-scheduler-guard.py"), "pre-tool-use"],
            input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Read", "cwd": str(ctx["work"])}),
            capture_output=True, text=True, env=env, timeout=15,
        )
        r3 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "find-scheduler.py"), str(ctx["repo"]), "--owner-of",
             "https://git.example.com/team/service-1/-/issues/42"],
            capture_output=True, text=True, env=env, timeout=20,
        )
        assert r1.returncode == 0 and r2.returncode == 0 and r3.returncode == 0
        return {"cli_rcs": [r1.returncode, r2.returncode, r3.returncode], "owner_out": r3.stdout.strip()[:60]}

    # ---- B16: 常驻守护进程稳态增量查询（预热后追加 75 行 + 25 流水查询 + 遥测汇总 + 500 配置读）----
    def b16_setup(work: Path, rng: random.Random) -> dict[str, Any]:
        # 复用 B04/B06 规模数据并在 setup 阶段完成首轮预热，模拟常驻守护进程的下一轮真实增量 tick
        ctx4 = b04_setup(work, rng)
        ctx6 = b06_setup(work, rng)
        # 预热一次（不计入 run 耗时）
        _ = ctx4["inbox"]._count_scheduler_dispatches_since("delivery-scheduler-w1-p2", ctx4["since_ts"])
        _ = drl._role_ledger_has_arch_for_task("frontend-web-500")
        _ = jg.summarize_gate_telemetry(loader.state_dir, loader.sandbox_home, ctx6["since_ts"], ctx6["now_ts"])
        _ = jg.threshold_of("semantic_lint_block", 0.75, loader.sandbox_home)

        cfg = jg.load_gates_config(loader.sandbox_home)
        lint_rids = [r["rule_id"] for r in (cfg.get("gate4_semantic_lint") or []) if r.get("enabled", True)]
        now_dt = datetime(2026, 4, 15, 12, 0, 0, tzinfo=timezone.utc)
        extra_ledger = [
            json.dumps({
                "at": (ctx4["base_ts"] + timedelta(days=6, seconds=j)).isoformat(),
                "issue": f"#{960 + j}", "profile": "arch" if j == 24 else "dev",
                "name": f"inc-{j}", "pane_id": "w1:p2", "session": f"sinc-{j}",
                "scheduler": "delivery-scheduler-w1-p2", "cwd": ctx4["repo"],
                "task": f"frontend-web-{960 + j}",
            }, ensure_ascii=False)
            for j in range(25)
        ]
        extra_tele = [
            json.dumps({
                "at": (now_dt - timedelta(hours=2, minutes=j)).isoformat(),
                "gate": "gate4_semantic_lint",
                "outcome": "blocked" if j % 5 == 0 else "clean",
                "eval": lint_rids[:4],
                "trig": {lint_rids[0]: 0.91} if (j % 5 == 0 and lint_rids) else {},
                "near": {},
                "ctx": f"frontend/web#{900 + j}",
            }, ensure_ascii=False)
            for j in range(50)
        ]
        return {
            "inbox": ctx4["inbox"],
            "ledger_path": ctx4["ledger_path"],
            "tele_path": loader.state_dir / "jev-gates.jsonl",
            "since_ts_ledger": ctx4["since_ts"],
            "since_ts_tele": ctx6["since_ts"],
            "now_ts_tele": ctx6["now_ts"],
            "extra_ledger": "\n".join(extra_ledger) + "\n",
            "extra_tele": "\n".join(extra_tele) + "\n",
        }

    def b16_run(ctx: dict[str, Any]) -> dict[str, Any]:
        # 真实追加 25 行 role-ledger + 50 行 jev-gates 遥测，强验证增量偏移索引与缓存失效
        with ctx["ledger_path"].open("a", encoding="utf-8") as fh:
            fh.write(ctx["extra_ledger"])
        with ctx["tele_path"].open("a", encoding="utf-8") as fh:
            fh.write(ctx["extra_tele"])

        inbox = ctx["inbox"]
        dispatch_counts = [
            inbox._count_scheduler_dispatches_since(f"delivery-scheduler-w{w}-p{(w % 4) + 1}", ctx["since_ts_ledger"])
            for w in range(1, 16)
        ]
        arch_checks = [bool(drl._role_ledger_has_arch_for_task(f"frontend-web-{500 + t}")) for t in range(9)]
        arch_new = bool(drl._role_ledger_has_arch_for_task("frontend-web-984"))
        summary = jg.summarize_gate_telemetry(
            loader.state_dir, loader.sandbox_home, ctx["since_ts_tele"], ctx["now_ts_tele"]
        )
        thr_sum = 0.0
        rule_total = 0
        for i in range(500):
            thr_sum += jg.threshold_of("semantic_lint_block", 0.75, loader.sandbox_home)
            if i % 5 == 0:
                rule_total += len(jg.active_rules("gate4_semantic_lint", loader.sandbox_home))
        assert arch_new is True
        # 验证新增 50 条 gate4_semantic_lint 记录已被增量计入窗口汇总（原本 362 -> 412）
        assert summary["window_by_gate"]["gate4_semantic_lint"]["total"] == 412
        return {
            "dispatch_counts": dispatch_counts,
            "arch_checks": arch_checks,
            "arch_new": arch_new,
            "window_gates": {k: v["total"] for k, v in summary["window_by_gate"].items()},
            "thr_sum": round(thr_sum, 4),
            "rule_total": rule_total,
        }

    return [
        BenchCase("B01_index_batch_rw", "storage_index", 180, "index_ops", 5, 2, b01_setup, b01_run),
        BenchCase("B02_owner_of_routing", "routing_index", 80, "lookups", 5, 2, b02_setup, b02_run),
        BenchCase("B03_state_compact_growth", "storage_state", 25, "compacts", 5, 2, b03_setup, b03_run),
        BenchCase("B04_role_ledger_multi_query", "jsonl_scan", 38, "cold+queries+append", 5, 2, b04_setup, b04_run),
        BenchCase("B05_session_tail_extract", "tail_parse", 5, "sessions(7.5MB+db)", 5, 2, b05_setup, b05_run),
        BenchCase("B06_jev_telemetry_and_config", "telemetry_cfg", 501, "cold_summary+500cfg", 5, 2, b06_setup, b06_run),
        BenchCase("B07_semantic_lint_diff_prep", "lint_engine", 180, "file_passes", 5, 2, b07_setup, b07_run),
        BenchCase("B08_secretary_intent_routing", "routing_nlp", 60, "messages", 5, 2, b08_setup, b08_run),
        BenchCase("B09_feishu_proactive_dedup", "dedup_report", 4500, "events+records", 5, 2, b09_setup, b09_run),
        BenchCase("B10_retrospect_log_and_omp", "log_analysis", 35000, "lines+tasks", 5, 2, b10_setup, b10_run),
        BenchCase("B11_locks_and_inbox_housekeeping", "housekeeping", 55, "checks", 5, 2, b11_setup, b11_run),
        BenchCase("B12_role_config_compile", "yaml_compile", 30, "compiles", 5, 2, b12_setup, b12_run),
        BenchCase("B13_markdown_review_parsers", "text_parse", 50, "docs", 5, 2, b13_setup, b13_run),
        BenchCase("B14_herdr_and_git_n_plus_1", "n_plus_1_proc", 51, "subprocesses", 3, 1, b14_setup, b14_run, warmup=1),
        BenchCase("B15_cli_cold_start", "e2e_cli", 3, "cli_invocations", 3, 1, b15_setup, b15_run, warmup=1),
        BenchCase("B16_daemon_steady_state_incremental", "steady_incremental", 526, "append+queries+500cfg", 5, 2, b16_setup, b16_run),
    ]


# ---------------------------------------------------------------------------
# 执行器、基线对比与剖析报告
# ---------------------------------------------------------------------------

def run_suite(
    *,
    mode: str,
    seed: int,
    name_filter: str,
    do_profile: bool,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="teamup-bench-") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        sandbox_home = tmp_root / "hwf_home"
        state_dir = sandbox_home / "state"

        old_env = {k: os.environ.get(k) for k in ("HWF_HOME", "HWF_STATE_DIR", "PATH")}
        guard_bin = tmp_root / "guard_bin"
        guard_bin.mkdir(parents=True, exist_ok=True)
        for blocked_cmd in ("hc", "glab", "lark-cli"):
            trap = guard_bin / blocked_cmd
            trap.write_text(
                f"#!/bin/sh\necho 'BENCH ISOLATION ERROR: real {blocked_cmd} must never be called!' >&2\nexit 99\n",
                encoding="utf-8",
            )
            trap.chmod(trap.stat().st_mode | stat.S_IXUSR)

        os.environ["HWF_HOME"] = str(sandbox_home)
        os.environ["HWF_STATE_DIR"] = str(state_dir)
        os.environ["PATH"] = f"{guard_bin}:{old_env.get('PATH') or ''}"
        try:
            loader = IsolatedScriptLoader(sandbox_home, state_dir)
            loader.prepare_sandbox()
            cases = make_benchmarks(loader)
            if name_filter:
                cases = [
                    c for c in cases
                    if name_filter.lower() in c.bench_id.lower() or name_filter.lower() in c.category.lower()
                ]

            results: list[dict[str, Any]] = []
            suite_t0 = time.perf_counter()

            for case in cases:
                iters = case.full_iters if mode == "full" else case.quick_iters
                times_ms: list[float] = []
                ref_digest: Optional[str] = None
                last_payload: dict[str, Any] = {}
                profile_top: list[str] = []

                total_runs = case.warmup + iters
                for r_idx in range(total_runs):
                    run_work = tmp_root / "runs" / f"{case.bench_id}_{r_idx}"
                    run_work.mkdir(parents=True, exist_ok=True)
                    for child in list(state_dir.iterdir()):
                        if child.is_dir():
                            shutil.rmtree(child)
                        else:
                            child.unlink()
                    rng = random.Random(seed)
                    # setup 在计时器外准备全新隔离数据
                    ctx = case.setup(run_work, rng)

                    prof = cProfile.Profile() if (do_profile and r_idx == total_runs - 1) else None
                    t0 = time.perf_counter()
                    if prof is not None:
                        prof.enable()
                    payload = case.run(ctx)
                    if prof is not None:
                        prof.disable()
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0

                    digest = canonical_digest(payload)
                    if ref_digest is None:
                        ref_digest = digest
                    else:
                        assert digest == ref_digest, (
                            f"{case.bench_id} 产出不确定！run0={ref_digest}, run{r_idx}={digest}, payload={payload}"
                        )
                    last_payload = payload

                    if r_idx >= case.warmup:
                        times_ms.append(elapsed_ms)

                    if prof is not None:
                        buf = io.StringIO()
                        ps = pstats.Stats(prof, stream=buf).sort_stats("cumulative")
                        ps.print_stats(10)
                        profile_top = [ln for ln in buf.getvalue().splitlines() if ln.strip()][:14]

                    shutil.rmtree(run_work, ignore_errors=True)

                med = statistics.median(times_ms)
                p95 = percentile(times_ms, 95)
                mean = statistics.mean(times_ms)
                tot = sum(times_ms)
                ops_sec = (case.unit_ops / (med / 1000.0)) if med > 0 else 0.0

                results.append({
                    "bench_id": case.bench_id,
                    "category": case.category,
                    "iterations": iters,
                    "unit_ops": case.unit_ops,
                    "unit_label": case.unit_label,
                    "median_ms": round(med, 3),
                    "p95_ms": round(p95, 3),
                    "mean_ms": round(mean, 3),
                    "min_ms": round(min(times_ms), 3),
                    "max_ms": round(max(times_ms), 3),
                    "total_ms": round(tot, 3),
                    "ops_per_sec": round(ops_sec, 1),
                    "digest": ref_digest,
                    "summary": last_payload,
                    "profile_top": profile_top,
                })

            suite_elapsed_ms = (time.perf_counter() - suite_t0) * 1000.0
            return {
                "meta": {
                    "mode": mode,
                    "seed": seed,
                    "python": platform.python_version(),
                    "platform": f"{platform.system()} {platform.machine()}",
                    "cpu_count": os.cpu_count(),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "suite_wall_ms": round(suite_elapsed_ms, 2),
                    "sum_median_ms": round(sum(r["median_ms"] for r in results), 2),
                },
                "benchmarks": results,
            }
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def print_report(data: dict[str, Any], baseline: Optional[dict[str, Any]] = None) -> int:
    meta = data["meta"]
    print(
        f"team-up benchmark suite | mode={meta['mode']} | seed={meta['seed']} | "
        f"Python {meta['python']} ({meta['platform']}, {meta['cpu_count']} CPUs)"
    )
    print(f"Sum of medians: {meta['sum_median_ms']:.2f} ms | Suite wall (incl. isolated setup): {meta['suite_wall_ms']:.2f} ms\n")

    base_map = {b["bench_id"]: b for b in baseline.get("benchmarks", [])} if baseline else {}

    if baseline:
        header = f"{'Benchmark':<34} {'BaseMed':>9} {'CurrMed':>9} {'Speedup':>9} {'P95(ms)':>9} {'Ops/s':>10} {'Digest':>22}"
    else:
        header = f"{'Benchmark':<34} {'Median':>9} {'P95(ms)':>9} {'Total':>9} {'Ops/s':>10} {'Digest':>18}"
    print(header)
    print("-" * len(header))

    digest_mismatches = 0
    for r in data["benchmarks"]:
        bid = r["bench_id"]
        if baseline and bid in base_map:
            b = base_map[bid]
            speedup = (b["median_ms"] / r["median_ms"]) if r["median_ms"] > 0 else 0.0
            d_ok = "OK" if b["digest"] == r["digest"] else "MISMATCH!"
            if d_ok != "OK":
                digest_mismatches += 1
            print(
                f"{bid:<34} {b['median_ms']:>8.2f}ms {r['median_ms']:>8.2f}ms {speedup:>8.2f}x "
                f"{r['p95_ms']:>9.2f} {r['ops_per_sec']:>10.1f} {r['digest']}({d_ok})"
            )
        else:
            print(
                f"{bid:<34} {r['median_ms']:>8.2f}ms {r['p95_ms']:>9.2f} {r['total_ms']:>8.2f}ms "
                f"{r['ops_per_sec']:>10.1f} {r['digest']:>18}"
            )
        if r.get("profile_top"):
            print("  [cProfile top cumulative]")
            for ln in r["profile_top"]:
                print(f"    {ln}")

    if baseline:
        base_sum = sum(base_map[r["bench_id"]]["median_ms"] for r in data["benchmarks"] if r["bench_id"] in base_map)
        curr_sum = sum(r["median_ms"] for r in data["benchmarks"] if r["bench_id"] in base_map)
        overall = (base_sum / curr_sum) if curr_sum > 0 else 0.0
        print(f"\nOverall matched median sum: {base_sum:.2f} ms -> {curr_sum:.2f} ms ({overall:.2f}x)")
        if digest_mismatches:
            print(f"ERROR: {digest_mismatches} benchmark(s) produced different output digest!")
            return 2
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="team-up refactor-v2 可复现性能基准测试套件")
    parser.add_argument("--mode", choices=("quick", "full"), default="full", help="运行模式：full（完整 5 轮）或 quick（快速 2 轮）")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="确定性随机种子")
    parser.add_argument("--filter", default="", help="仅运行 bench_id 或 category 包含该子串的用例")
    parser.add_argument("--json", dest="json_out", default="", help="将结果保存为 JSON 文件")
    parser.add_argument("--compare", default="", help="与指定基线 JSON 文件对比加速比并校验输出 digest")
    parser.add_argument("--profile", action="store_true", help="对每个用例最后一轮输出 cProfile Top 热点")
    args = parser.parse_args()

    baseline = None
    if args.compare:
        baseline = json.loads(Path(args.compare).read_text(encoding="utf-8"))

    data = run_suite(
        mode=args.mode,
        seed=args.seed,
        name_filter=args.filter,
        do_profile=args.profile,
    )
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return print_report(data, baseline=baseline)


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""L3 受控自改与自动 MR 引擎（Self-Improvement Engine）。

安全铁律（硬编码不可绕过）：
  1. 严禁直接修改线上只读目录 ~/.hwf 或在 main/master 分支直接提交；
  2. 所有代码改动必须在独立临时 git worktree 与 `self-improve/<slug>-<ts>` 分支执行；
  3. 必须通过全套硬裁判（role_config check + 全量 unittest + 形式化验证 36 项 + 翻车评测集零退化）才允许留存或推送；
  4. 推送后仅通过 `glab mr create` 创建待人工审阅的 MR（绝不开启自动合并），失败自动销毁临时 worktree。
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from hwf_core.io import append_jsonl, iso_local, read_jsonl
from hwf_core.proc import find_executable

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
MEMORY_ROOT = Path(os.environ.get("AGENTS_MEMORY_ROOT", Path.home() / ".agents" / "memory"))
HISTORY_FILENAME = "self-improve-history.jsonl"

_ANCHOR_INLINE_RE = re.compile(r"^(\s*anchors:\s*\[)(.*)(\]\s*)$")
_ANCHOR_LIST_START_RE = re.compile(r"^\s*anchors:\s*$")
_ANCHOR_ITEM_RE = re.compile(r"^(\s*-\s+)(.+?)\s*$")
_SLUG_BAD_RE = re.compile(r"[^a-z0-9]+")
_PROTECTED_BRANCHES = frozenset({"main", "master", "develop", "stage", "release"})


class SelfImproveError(RuntimeError):
    """受控自改流程阻断或校验失败。"""


def _run(
    cmd: Sequence[str],
    *,
    cwd: Path,
    timeout_s: float = 300.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> subprocess.CompletedProcess[str]:
    return runner(list(cmd), cwd=str(cwd), capture_output=True, text=True, timeout=timeout_s, check=False)


def _slugify(text: str, fallback: str = "change") -> str:
    s = _SLUG_BAD_RE.sub("-", str(text or "").lower()).strip("-")[:36]
    return s or fallback


def _is_same_path(a: Path, b: Path) -> bool:
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except OSError:
        return False


def assert_safe_dev_repo(repo: Path, *, hwf_home: Path = HWF_HOME) -> Path:
    """强拦截只读线上运行目录 ~/.hwf 与非 git 目录。"""
    resolved = repo.expanduser().resolve()
    if not (resolved / ".git").exists():
        raise SelfImproveError(f"目标路径不是 Git 仓库：{resolved}")
    if _is_same_path(resolved, hwf_home):
        raise SelfImproveError(f"严禁直接修改线上只读运行目录 {hwf_home}，请指定独立开发仓（如 ~/code/team-up）")
    return resolved


def run_fitness_gates(
    worktree: Path,
    *,
    with_bench: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    python_bin: str = sys.executable,
) -> dict[str, Any]:
    """在目标 worktree 内依次运行全套 L3 硬裁判，全部通过才返回 ok=True。"""
    checks: list[tuple[str, list[str], float]] = [
        ("role_config_check", [python_bin, str(worktree / "scripts" / "role_config.py"), "--home", str(worktree), "check"], 30.0),
        ("unittest_suite", [python_bin, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"], 240.0),
        ("formal_verification", [python_bin, str(worktree / "verification" / "run_all.py")], 120.0),
        (
            "eval_harness",
            [
                python_bin,
                str(worktree / "scripts" / "eval-harness.py"),
                "run",
                "--compare",
                str(worktree / "evals" / "baseline.json"),
            ],
            60.0,
        ),
    ]
    if with_bench and (worktree / "benchmarks" / "bench_suite.py").is_file() and (worktree / "benchmarks" / "baseline.json").is_file():
        checks.append((
            "benchmark_quick",
            [
                python_bin,
                str(worktree / "benchmarks" / "bench_suite.py"),
                "--mode",
                "quick",
                "--compare",
                str(worktree / "benchmarks" / "baseline.json"),
            ],
            240.0,
        ))

    results: list[dict[str, Any]] = []
    all_ok = True
    for name, cmd, timeout_s in checks:
        t0 = time.perf_counter()
        try:
            proc = _run(cmd, cwd=worktree, timeout_s=timeout_s, runner=runner)
            ok = proc.returncode == 0
            tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-500:]
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            ok, rc, tail = False, 124, f"timeout>{timeout_s:g}s"
        except OSError as exc:
            ok, rc, tail = False, 127, str(exc)
        results.append({
            "gate": name,
            "ok": ok,
            "returncode": rc,
            "elapsed_s": round(time.perf_counter() - t0, 2),
            "output_tail": tail,
        })
        if not ok:
            all_ok = False
    return {"ok": all_ok, "gates": results}


def _find_moved_anchor(repo_dir: Path, missing_rel: str, runner: Callable[..., subprocess.CompletedProcess[str]]) -> Optional[str]:
    """在目标仓中用 git 历史 rename 追踪 + 唯一文件名匹配，定位失效锚点的真实新路径。"""
    if not (repo_dir / ".git").exists():
        return None
    # 1) 先定位修改/删除旧路径的最近提交，再在该提交上开 -M 追踪真实 rename（避免 pathspec 屏蔽重命名目标）
    c_r = _run(
        ["git", "log", "-n", "1", "--format=%H", "--", missing_rel],
        cwd=repo_dir,
        timeout_s=15.0,
        runner=runner,
    )
    if c_r.returncode == 0 and (sha := c_r.stdout.strip()):
        sh = _run(
            ["git", "show", "-M", "--diff-filter=R", "--name-status", "--format=", sha],
            cwd=repo_dir,
            timeout_s=15.0,
            runner=runner,
        )
        if sh.returncode == 0:
            for ln in sh.stdout.splitlines():
                parts = ln.split("\t")
                if len(parts) >= 3 and parts[0].startswith("R") and parts[1].strip() == missing_rel:
                    cand = parts[2].strip()
                    if (repo_dir / cand).exists():
                        return cand
                    # 支持多跳连续重命名：递归追一跳
                    nxt = _find_moved_anchor(repo_dir, cand, runner) if cand != missing_rel else None
                    if nxt:
                        return nxt
    # 2) 按精确文件名在受追踪文件中查唯一迁移位置（非唯一不猜测）
    base_name = Path(missing_rel).name
    if not base_name:
        return None
    ls = _run(["git", "ls-files"], cwd=repo_dir, timeout_s=15.0, runner=runner)
    if ls.returncode == 0:
        matches = [ln.strip() for ln in ls.stdout.splitlines() if ln.strip() and Path(ln.strip()).name == base_name]
        if len(matches) == 1 and (repo_dir / matches[0]).exists():
            return matches[0]
    return None


def _replace_anchors_in_frontmatter(text: str, replacements: Mapping[str, str]) -> str:
    m = re.match(r"^(---\n)(.*?)(\n---\n)", text, re.S)
    if not m or not replacements:
        return text
    fm_lines = m.group(2).splitlines()
    new_lines: list[str] = []
    in_anchors = False
    for ln in fm_lines:
        if im := _ANCHOR_INLINE_RE.match(ln):
            items = [x.strip().strip("'\"") for x in im.group(2).split(",") if x.strip()]
            updated = [replacements.get(x, x) for x in items]
            new_lines.append(f"{im.group(1)}{', '.join(updated)}{im.group(3)}")
            in_anchors = False
            continue
        if _ANCHOR_LIST_START_RE.match(ln):
            in_anchors = True
            new_lines.append(ln)
            continue
        if in_anchors:
            if bm := _ANCHOR_ITEM_RE.match(ln):
                raw_val = bm.group(2).strip()
                quote_ch = raw_val[0] if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ("'", '"') else ""
                inner = raw_val[1:-1] if quote_ch else raw_val
                if inner in replacements:
                    nv = f"{quote_ch}{replacements[inner]}{quote_ch}"
                    new_lines.append(f"{bm.group(1)}{nv}")
                    continue
            else:
                in_anchors = False
        new_lines.append(ln)
    return m.group(1) + "\n".join(new_lines) + m.group(3) + text[m.end():]


def _parse_anchors_from_text(text: str) -> list[str]:
    m = re.match(r"^---\n(.*?)\n---\n", text or "", re.S)
    if not m:
        return []
    anchors: list[str] = []
    in_anc = False
    for ln in m.group(1).splitlines():
        if im := _ANCHOR_INLINE_RE.match(ln):
            anchors.extend(x.strip().strip("'\"") for x in im.group(2).split(",") if x.strip())
            in_anc = False
            continue
        if _ANCHOR_LIST_START_RE.match(ln):
            in_anc = True
            continue
        if in_anc:
            if bm := _ANCHOR_ITEM_RE.match(ln):
                anchors.append(bm.group(2).strip().strip("'\""))
                continue
            in_anc = False
    return anchors


def heal_memory_anchors(
    memory_root: Path = MEMORY_ROOT,
    *,
    repo_map: Optional[Mapping[str, Path]] = None,
    code_root: Path = Path.home() / "code",
    apply: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """确定性记忆代码锚点自愈器：追踪重命名/移动后的唯一真实路径并安全更新 frontmatter。"""
    root = memory_root.expanduser()
    if not root.is_dir():
        return {"ok": False, "error": f"记忆目录不存在：{root}"}

    repaired: list[dict[str, str]] = []
    unresolved: list[dict[str, str]] = []
    touched_files: list[str] = []

    for pdir in sorted(d for d in root.iterdir() if d.is_dir() and not d.name.startswith(".") and d.name not in ("_global", "skills")):
        if not (pdir / "MEMORY.md").is_file():
            continue
        proj = pdir.name
        repo_dir = (
            Path(repo_map[proj]).expanduser()
            if (repo_map and proj in repo_map)
            else (code_root / proj)
        )
        if not repo_dir.is_dir():
            continue
        main_tree: set[str] = set()
        if (repo_dir / ".git").exists():
            for ref in ("origin/main", "origin/master", "main", "master"):
                tr = _run(["git", "ls-tree", "-r", "--name-only", ref], cwd=repo_dir, timeout_s=15.0, runner=runner)
                if tr.returncode == 0 and tr.stdout.strip():
                    main_tree = {ln.strip() for ln in tr.stdout.splitlines() if ln.strip()}
                    break
        for md in sorted(pdir.glob("*.md")):
            if md.name == "MEMORY.md":
                continue
            txt = md.read_text(encoding="utf-8", errors="replace")
            anchors = _parse_anchors_from_text(txt)
            if not anchors:
                continue
            reps: dict[str, str] = {}
            for anc in anchors:
                norm_a = anc.replace("\\", "/").lstrip("./")
                if (repo_dir / anc).exists() or norm_a in main_tree:
                    continue
                moved = _find_moved_anchor(repo_dir, anc, runner)
                if moved:
                    reps[anc] = moved
                    repaired.append({
                        "project": proj,
                        "memory_file": f"{proj}/{md.name}",
                        "old_anchor": anc,
                        "new_anchor": moved,
                    })
                else:
                    unresolved.append({
                        "project": proj,
                        "memory_file": f"{proj}/{md.name}",
                        "missing_anchor": anc,
                    })
            if reps and apply:
                new_txt = _replace_anchors_in_frontmatter(txt, reps)
                if new_txt != txt:
                    md.write_text(new_txt, encoding="utf-8")
                    touched_files.append(f"{proj}/{md.name}")

    lint_ok = True
    lint_out = ""
    lint_script = root / "memory-lint.py"
    if apply and touched_files and lint_script.is_file():
        lr = _run([sys.executable, str(lint_script)], cwd=root, timeout_s=30.0, runner=runner)
        lint_ok = lr.returncode == 0
        lint_out = ((lr.stdout or "") + "\n" + (lr.stderr or "")).strip()[-400:]

    return {
        "ok": lint_ok,
        "apply": apply,
        "memory_root": str(root),
        "repaired_count": len(repaired),
        "unresolved_count": len(unresolved),
        "touched_files": touched_files,
        "repaired": repaired,
        "unresolved": unresolved,
        "lint_ok": lint_ok,
        "lint_output": lint_out,
    }


def load_retrospect_proposal(state_dir: Path, *, slot: str = "", item_index: int = 1) -> dict[str, Any]:
    """从 retrospect-history.jsonl 读取指定槽位（默认最新一次）的第 N 条优化建议。"""
    rows = [r for r in read_jsonl(state_dir / "retrospect-history.jsonl") if isinstance(r, Mapping)]
    if not rows:
        raise SelfImproveError("尚无周期复盘历史记录（retrospect-history.jsonl 为空）")
    target = next((r for r in reversed(rows) if str(r.get("slot") or "") == slot), None) if slot else rows[-1]
    if target is None:
        raise SelfImproveError(f"未找到复盘槽位：{slot}")
    items = [it for it in (target.get("items") or ()) if isinstance(it, Mapping)]
    if item_index < 1 or item_index > len(items):
        raise SelfImproveError(f"复盘槽位 {target.get('slot')} 共有 {len(items)} 条建议，索引 {item_index} 越界")
    it = items[item_index - 1]
    return {
        "slot": str(target.get("slot") or ""),
        "item_index": item_index,
        "priority": str(it.get("priority") or "P2"),
        "area": str(it.get("area") or ""),
        "category": str(it.get("category") or ""),
        "title": str(it.get("title") or ""),
        "symptom_and_evidence": str(it.get("symptom_and_evidence") or ""),
        "root_cause": str(it.get("root_cause") or ""),
        "action": str(it.get("action") or ""),
    }


def _create_mr_description(proposal: Mapping[str, Any], gate_report: Mapping[str, Any], diff_stat: str) -> str:
    gate_lines = [
        f"- `{'PASS' if g['ok'] else 'FAIL'}` `{g['gate']}`（{g['elapsed_s']}s）"
        for g in (gate_report.get("gates") or ())
    ]
    return "\n".join([
        "## 受控自改提案（L3 Self-Improvement）",
        "",
        f"- 来源：`{proposal.get('slot') or 'manual'}`",
        f"- 主题：{proposal.get('title') or '自改提案'}",
        *([f"- 现象与证据：{proposal['symptom_and_evidence']}"] if proposal.get("symptom_and_evidence") else []),
        *([f"- 改法说明：{proposal['action']}"] if proposal.get("action") else []),
        "",
        "## 变更摘要",
        "```text",
        diff_stat.strip() or "(empty)",
        "```",
        "",
        "## 自动裁判验收结果",
        *gate_lines,
        "",
        "> 安全说明：本 MR 由 `scripts/self-improve.py` 在独立临时 worktree 自动生成并跑完硬裁判，**未开启自动合并**，请人工审阅后决定合并。",
    ])


def propose_self_improvement(
    repo: str | Path,
    *,
    title: str,
    plan: str = "",
    proposal_meta: Optional[Mapping[str, Any]] = None,
    base_ref: str = "HEAD",
    patch_file: Optional[Path] = None,
    executor_cmd: str = "",
    push: bool = False,
    create_mr: bool = False,
    draft_mr: bool = True,
    with_bench: bool = False,
    keep_worktree: bool = False,
    state_dir: Optional[Path] = None,
    hwf_home: Path = HWF_HOME,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    python_bin: str = sys.executable,
) -> dict[str, Any]:
    """在独立临时 worktree 执行自改补丁/脚本 → 跑全套硬裁判 → 绿灯才提交（可选推分支与开非自动合并 MR）。"""
    dev_repo = assert_safe_dev_repo(Path(repo), hwf_home=hwf_home)
    if create_mr and not push:
        raise SelfImproveError("--create-mr 需要同时指定 --push")
    if not patch_file and not executor_cmd:
        raise SelfImproveError("必须提供 --patch-file 或 --executor-cmd 之一来在隔离 worktree 内实施改动")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    branch = f"self-improve/{_slugify(title)}-{stamp}"
    if branch in _PROTECTED_BRANCHES:
        raise SelfImproveError(f"非法受保护分支名：{branch}")

    wt_parent = Path(tempfile.mkdtemp(prefix="hwf-self-improve-"))
    wt_dir = wt_parent / "wt"
    st_dir = state_dir or (hwf_home / "state")
    proposal = {
        "title": title,
        "action": plan,
        **(dict(proposal_meta) if proposal_meta else {}),
    }

    def _cleanup_wt(drop_branch: bool) -> None:
        if keep_worktree:
            return
        with suppress(Exception):
            _run(["git", "worktree", "remove", "--force", str(wt_dir)], cwd=dev_repo, timeout_s=30.0, runner=runner)
        with suppress(Exception):
            shutil.rmtree(wt_parent, ignore_errors=True)
        if drop_branch:
            with suppress(Exception):
                _run(["git", "branch", "-D", branch], cwd=dev_repo, timeout_s=15.0, runner=runner)

    add_r = _run(["git", "worktree", "add", "-b", branch, str(wt_dir), base_ref], cwd=dev_repo, timeout_s=60.0, runner=runner)
    if add_r.returncode != 0:
        shutil.rmtree(wt_parent, ignore_errors=True)
        raise SelfImproveError(f"创建临时 worktree 失败：{add_r.stderr.strip()}")

    try:
        # 1) 在隔离 worktree 应用补丁或运行指定执行器
        if patch_file is not None:
            pf = Path(patch_file).expanduser().resolve()
            if not pf.is_file():
                raise SelfImproveError(f"补丁文件不存在：{pf}")
            ap = _run(["git", "apply", "--index", str(pf)], cwd=wt_dir, timeout_s=30.0, runner=runner)
            if ap.returncode != 0:
                raise SelfImproveError(f"git apply 失败：{ap.stderr.strip()}")
        if executor_cmd:
            ex = runner(
                shlex.split(executor_cmd),
                cwd=str(wt_dir),
                capture_output=True,
                text=True,
                timeout=300.0,
                check=False,
            )
            if ex.returncode != 0:
                raise SelfImproveError(f"执行器退出非零 rc={ex.returncode}: {(ex.stderr or ex.stdout).strip()[-300:]}")

        # 2) 校验存在实质改动
        st_r = _run(["git", "status", "--porcelain"], cwd=wt_dir, timeout_s=15.0, runner=runner)
        changed_lines = [ln for ln in st_r.stdout.splitlines() if ln.strip()]
        if not changed_lines:
            _cleanup_wt(drop_branch=True)
            return {
                "ok": False,
                "stage": "no_changes",
                "branch": branch,
                "reason": "执行后无任何工作区改动，已清理临时分支",
            }

        # 3) 运行全套 L3 硬裁判
        gates = run_fitness_gates(wt_dir, with_bench=with_bench, runner=runner, python_bin=python_bin)
        if not gates["ok"]:
            record = {
                "at": iso_local(),
                "ok": False,
                "stage": "fitness_gates_failed",
                "branch": branch,
                "title": title,
                "gates": [{k: g[k] for k in ("gate", "ok", "returncode", "elapsed_s")} for g in gates["gates"]],
            }
            with suppress(OSError):
                append_jsonl(st_dir / HISTORY_FILENAME, record)
            _cleanup_wt(drop_branch=True)
            return {**record, "gate_details": gates["gates"]}

        # 4) 绿灯 -> 在独立分支提交（绝不碰 main）
        _run(["git", "add", "-A"], cwd=wt_dir, timeout_s=30.0, runner=runner)
        diff_stat = _run(["git", "diff", "--cached", "--stat"], cwd=wt_dir, timeout_s=15.0, runner=runner).stdout
        commit_msg = f"chore(self-improve): {title}\n\nVerified by role_config check + unittest + formal verification + eval-harness."
        cm = _run(["git", "commit", "-m", commit_msg], cwd=wt_dir, timeout_s=30.0, runner=runner)
        if cm.returncode != 0:
            raise SelfImproveError(f"git commit 失败：{cm.stderr.strip()}")
        sha = _run(["git", "rev-parse", "--short", "HEAD"], cwd=wt_dir, timeout_s=10.0, runner=runner).stdout.strip()

        pushed = False
        mr_url = ""
        if push:
            pr = _run(["git", "push", "-u", "origin", branch], cwd=wt_dir, timeout_s=60.0, runner=runner)
            if pr.returncode != 0:
                raise SelfImproveError(f"git push 失败：{pr.stderr.strip()}")
            pushed = True

        if create_mr:
            glab = find_executable("glab", extra_paths=("/opt/homebrew/bin/glab", "/usr/local/bin/glab")) or "glab"
            mr_title = f"{'Draft: ' if draft_mr else ''}chore(self-improve): {title}"
            mr_desc = _create_mr_description(proposal, gates, diff_stat)
            # 铁律：绝不传 --merge-when-pipeline-succeeds / auto_merge，必须人工审阅合并
            mr_cmd = [
                glab, "mr", "create",
                "--source-branch", branch,
                "--target-branch", "main",
                "--title", mr_title,
                "--description", mr_desc,
                "--yes",
            ]
            mr_r = _run(mr_cmd, cwd=wt_dir, timeout_s=60.0, runner=runner)
            if mr_r.returncode != 0:
                raise SelfImproveError(f"glab mr create 失败：{(mr_r.stderr or mr_r.stdout).strip()[:300]}")
            m_url = re.search(r"https?://\S+/merge_requests/\d+", (mr_r.stdout or "") + "\n" + (mr_r.stderr or ""))
            mr_url = m_url.group(0) if m_url else (mr_r.stdout or "").strip().splitlines()[-1]

        record = {
            "at": iso_local(),
            "ok": True,
            "stage": "mr_created" if mr_url else ("pushed" if pushed else "committed_local"),
            "branch": branch,
            "sha": sha,
            "title": title,
            "pushed": pushed,
            "mr_url": mr_url,
            "auto_merge": False,
            "gates": [{k: g[k] for k in ("gate", "ok", "elapsed_s")} for g in gates["gates"]],
        }
        with suppress(OSError):
            append_jsonl(st_dir / HISTORY_FILENAME, record)
        _cleanup_wt(drop_branch=False)
        return {**record, "diff_stat": diff_stat.strip(), "worktree": str(wt_dir) if keep_worktree else ""}
    except Exception:
        _cleanup_wt(drop_branch=True)
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    pv = sub.add_parser("verify-gate", help="在指定开发仓一键运行全套 L3 硬裁判")
    pv.add_argument("--repo", type=Path, default=REPO_ROOT)
    pv.add_argument("--with-bench", action="store_true")
    pv.add_argument("--json", action="store_true")

    pm = sub.add_parser("heal-memory", help="确定性扫描并修复共用记忆库中因文件改名/移动导致的失效代码锚点")
    pm.add_argument("--memory-root", type=Path, default=MEMORY_ROOT)
    pm.add_argument("--code-root", type=Path, default=Path.home() / "code")
    pm.add_argument("--apply", action="store_true", help="写入修复并跑 memory-lint.py 校验（默认仅预览）")
    pm.add_argument("--json", action="store_true")

    pl = sub.add_parser("list-proposals", help="查看最近一次周期复盘的可执行提案清单")
    pl.add_argument("--state-dir", type=Path, default=HWF_HOME / "state")
    pl.add_argument("--slot", default="")

    pp = sub.add_parser("propose", help="在独立 worktree 实施受控自改、跑全套硬裁判并按需提交非自动合并 MR")
    pp.add_argument("--repo", type=Path, default=REPO_ROOT)
    pp.add_argument("--from-retrospect", default="", help="复盘槽位 ID（传 latest 取最新一次）")
    pp.add_argument("--item", type=int, default=1, help="复盘建议序号（1-based）")
    pp.add_argument("--title", default="")
    pp.add_argument("--plan", default="")
    pp.add_argument("--base", default="HEAD")
    pp.add_argument("--patch-file", type=Path, default=None)
    pp.add_argument("--executor-cmd", default="")
    pp.add_argument("--push", action="store_true", help="验证全绿后推送自改分支到 origin")
    pp.add_argument("--create-mr", action="store_true", help="推送后创建待审 MR（绝不自动合并）")
    pp.add_argument("--ready", action="store_true", help="创建非 Draft MR（默认 Draft）")
    pp.add_argument("--with-bench", action="store_true")
    pp.add_argument("--keep-worktree", action="store_true")
    pp.add_argument("--state-dir", type=Path, default=HWF_HOME / "state")

    args = ap.parse_args(argv)
    try:
        if args.cmd == "verify-gate":
            res = run_fitness_gates(args.repo.expanduser().resolve(), with_bench=args.with_bench)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["ok"] else 1
        if args.cmd == "heal-memory":
            res = heal_memory_anchors(args.memory_root, code_root=args.code_root, apply=args.apply)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["ok"] else 1
        if args.cmd == "list-proposals":
            rows = [r for r in read_jsonl(args.state_dir / "retrospect-history.jsonl") if isinstance(r, Mapping)]
            target = next((r for r in reversed(rows) if str(r.get("slot") or "") == args.slot), None) if args.slot else (rows[-1] if rows else None)
            if not target:
                print("暂无复盘历史记录")
                return 0
            sid = target.get("slot")
            print(f"复盘槽位：{sid}（共 {len(target.get('items') or ())} 项）")
            for idx, it in enumerate(target.get("items") or (), 1):
                print(f"  #{idx} [{it.get('priority')} · {it.get('area')}] {it.get('title')}")
                print(f"      python3 ~/.hwf/scripts/self-improve.py propose --from-retrospect {sid} --item {idx} --patch-file <diff>")
            return 0
        meta = None
        title, plan = args.title, args.plan
        if args.from_retrospect:
            slot = "" if args.from_retrospect == "latest" else args.from_retrospect
            meta = load_retrospect_proposal(args.state_dir, slot=slot, item_index=args.item)
            title = title or meta["title"]
            plan = plan or meta["action"]
        if not title:
            raise SelfImproveError("请提供 --title 或 --from-retrospect")
        res = propose_self_improvement(
            args.repo,
            title=title,
            plan=plan,
            proposal_meta=meta,
            base_ref=args.base,
            patch_file=args.patch_file,
            executor_cmd=args.executor_cmd,
            push=args.push,
            create_mr=args.create_mr,
            draft_mr=not args.ready,
            with_bench=args.with_bench,
            keep_worktree=args.keep_worktree,
            state_dir=args.state_dir,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    except SelfImproveError as exc:
        print(f"self-improve error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

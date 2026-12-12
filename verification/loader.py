"""Safe script loader & isolated environment helpers for refactor/v2 verification.

Guarantees that no verification or counterexample script ever writes to the live
/Users/pengjiahui/.hwf directory or real ~/.hwf/state.
"""
from __future__ import annotations

import contextlib
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Dict, Iterator, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
FORBIDDEN_LIVE_HOME = Path("/Users/pengjiahui/.hwf").resolve()


def _assert_isolated(path: Path) -> None:
    resolved = path.resolve()
    if resolved == FORBIDDEN_LIVE_HOME or FORBIDDEN_LIVE_HOME in resolved.parents:
        raise RuntimeError(
            f"SAFETY VIOLATION: refusing to use path inside live ~/.hwf: {resolved}"
        )


def load_script(filename: str, module_name: Optional[str] = None) -> ModuleType:
    """Load a script from refactor/v2/scripts/ as a fresh Python module."""
    script_path = SCRIPTS_DIR / filename
    if not script_path.is_file():
        raise FileNotFoundError(f"Script not found: {script_path}")
    scripts_str = str(SCRIPTS_DIR)
    if scripts_str not in sys.path:
        sys.path.insert(0, scripts_str)
    mod_name = module_name or f"_hwf_verify_{filename.replace('-', '_').replace('.', '_')}"
    spec = importlib.util.spec_from_file_location(mod_name, str(script_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot build module spec for {script_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


@contextlib.contextmanager
def isolated_env(extra_env: Optional[Dict[str, str]] = None) -> Iterator[Dict[str, Path]]:
    """Create a completely isolated temporary workspace & HWF env vars."""
    with tempfile.TemporaryDirectory(prefix="hwf-verify-") as raw_tmp:
        tmp = Path(raw_tmp).resolve()
        _assert_isolated(tmp)
        hwf_home = tmp / "hwf_home"
        state_dir = tmp / "hwf_state"
        wt_root = tmp / "worktrees"
        repo_dir = tmp / "repo"
        for d in (hwf_home, state_dir, wt_root, repo_dir):
            d.mkdir(parents=True, exist_ok=True)
        # Copy roles.yaml & jev-gates.json into isolated hwf_home so loaders work without touching live ~/.hwf
        for cfg in ("roles.yaml", "jev-gates.json"):
            src = REPO_ROOT / cfg
            if src.is_file():
                (hwf_home / cfg).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

        env_updates = {
            "HWF_HOME": str(hwf_home),
            "HWF_STATE_DIR": str(state_dir),
            "HWF_WORKTREE_ROOT": str(wt_root),
            "HOME": str(tmp / "fake_home"),
        }
        (tmp / "fake_home").mkdir(parents=True, exist_ok=True)
        if extra_env:
            env_updates.update(extra_env)

        old_env = {k: os.environ.get(k) for k in env_updates}
        os.environ.update(env_updates)
        try:
            yield {
                "tmp": tmp,
                "hwf_home": hwf_home,
                "state_dir": state_dir,
                "wt_root": wt_root,
                "repo": repo_dir,
                "fake_home": tmp / "fake_home",
            }
        finally:
            for k, old_v in old_env.items():
                if old_v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old_v


def run_git(repo: Path, *args: str) -> str:
    _assert_isolated(repo)
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "verify-bot")
    env.setdefault("GIT_AUTHOR_EMAIL", "verify@example.test")
    env.setdefault("GIT_COMMITTER_NAME", "verify-bot")
    env.setdefault("GIT_COMMITTER_EMAIL", "verify@example.test")
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return proc.stdout.strip()


def init_git_repo(repo: Path, branch: str = "main") -> str:
    """Initialize a clean local git repo with one initial commit; return HEAD sha."""
    _assert_isolated(repo)
    repo.mkdir(parents=True, exist_ok=True)
    run_git(repo, "init", "-b", branch)
    run_git(repo, "config", "user.name", "verify-bot")
    run_git(repo, "config", "user.email", "verify@example.test")
    (repo / "README.md").write_text("# test repo\n", encoding="utf-8")
    run_git(repo, "add", "README.md")
    run_git(repo, "commit", "-m", "chore: init")
    return run_git(repo, "rev-parse", "HEAD")

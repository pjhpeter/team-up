"""Isolated module loader and temp-repo fixtures for property tests.

Never touches ~/.hwf/state or /Users/pengjiahui/.hwf.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
OMP_EXT_DIR = REPO_ROOT / "omp-extensions"

_MODULE_CACHE: Dict[str, Any] = {}


def load_script(script_filename: str, module_name: Optional[str] = None) -> Any:
    """Load a script from refactor-v2/scripts/ cleanly via importlib."""
    mod_name = module_name or script_filename.replace(".py", "").replace("-", "_")
    cache_key = f"{script_filename}::{mod_name}"
    if cache_key in _MODULE_CACHE:
        return _MODULE_CACHE[cache_key]
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    path = SCRIPTS_DIR / script_filename
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load script: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    _MODULE_CACHE[cache_key] = mod
    return mod


@contextlib.contextmanager
def isolated_state_env(extra: Optional[Dict[str, str]] = None) -> Iterator[Path]:
    """Provide an isolated temporary HWF_STATE_DIR with automatic env restoration."""
    with tempfile.TemporaryDirectory(prefix="hwf-pbt-state-") as td:
        state_dir = Path(td)
        old = {k: os.environ.get(k) for k in ("HWF_STATE_DIR", "HERDR_PANE_ID", "HC_TERMINAL", "HC_SESSION")}
        if extra:
            for k in extra:
                old.setdefault(k, os.environ.get(k))
        os.environ["HWF_STATE_DIR"] = str(state_dir)
        os.environ.pop("HERDR_PANE_ID", None)
        os.environ.pop("HC_TERMINAL", None)
        if extra:
            for k, v in extra.items():
                os.environ[k] = v
        try:
            yield state_dir
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def init_git_repo(path: Path, *, branch: str = "main", remote_url: str = "https://git.example.com/group/proj.git") -> Path:
    """Create a minimal git repo with one commit and an origin remote."""
    path.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "PBT",
        "GIT_AUTHOR_EMAIL": "pbt@example.com",
        "GIT_COMMITTER_NAME": "PBT",
        "GIT_COMMITTER_EMAIL": "pbt@example.com",
    }
    subprocess.run(["git", "init", "-b", branch], cwd=str(path), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    subprocess.run(["git", "config", "user.name", "PBT"], cwd=str(path), check=True, stdout=subprocess.DEVNULL, env=env)
    subprocess.run(["git", "config", "user.email", "pbt@example.com"], cwd=str(path), check=True, stdout=subprocess.DEVNULL, env=env)
    subprocess.run(["git", "remote", "add", "origin", remote_url], cwd=str(path), check=True, stdout=subprocess.DEVNULL, env=env)
    (path / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(path), check=True, stdout=subprocess.DEVNULL, env=env)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(path), check=True, stdout=subprocess.DEVNULL, env=env)
    return path


class TemplateGitRepo:
    """Creates a template git repo once and clones it via fast copytree for property trials."""

    def __init__(self, *, branch: str = "main", remote_url: str = "https://git.example.com/group/proj.git") -> None:
        self._td = tempfile.TemporaryDirectory(prefix="hwf-pbt-git-tpl-")
        self.template = init_git_repo(Path(self._td.name) / "repo", branch=branch, remote_url=remote_url)

    def copy_to(self, dest: Path) -> Path:
        shutil.copytree(self.template, dest, symlinks=True)
        return dest

    def cleanup(self) -> None:
        self._td.cleanup()

"""统一 CLI 参数定义、单行 JSON 输出与阶段化错误退出包装。"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable, Type

from .proc import StageError


def add_repo_task_args(
    parser: argparse.ArgumentParser, *,
    repo_required: bool = False, task_required: bool = False, repo_default: str = ".",
) -> None:
    parser.add_argument("--repo", required=repo_required, default=None if repo_required else repo_default, help="仓库根目录")
    parser.add_argument("--task", required=task_required, default=None if task_required else "", help="任务标识")


def emit_json(payload: Any, *, stream: Any = None, compact: bool = True) -> None:
    opts = {"separators": (",", ":")} if compact else {"indent": 2}
    print(json.dumps(payload, ensure_ascii=False, **opts), file=stream or sys.stdout, flush=True)


def run_stage_cli(
    fn: Callable[[], int | dict[str, Any] | None], *, stage_error_cls: Type[Exception] = StageError,
    default_stage: str = "cli", error_stream: Any = None,
) -> int:
    try:
        res = fn()
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    except Exception as exc:
        stage = getattr(exc, "stage", default_stage) if isinstance(exc, stage_error_cls) else default_stage
        emit_json({"ok": False, "stage": stage, "error": getattr(exc, "message", str(exc))}, stream=error_stream)
        return 1
    if isinstance(res, dict):
        emit_json(res)
        return 0 if res.get("ok", True) else 1
    return 0 if res is None else int(res)

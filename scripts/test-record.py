#!/usr/bin/env python3
"""统一自动化测试录屏工具：覆盖 ego-browser 网页与 Electron 单窗口（含 CDP 无遮挡抓帧），输出 H.264 .mp4。"""

from __future__ import annotations

import argparse, json, os, platform, shutil, signal, subprocess, sys, time
from contextlib import suppress
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))
from hwf_core.cdp import CdpClient, CdpError, normalize_cdp_url, wait_for_cdp
from hwf_core.cli import run_stage_cli
from hwf_core.io import atomic_write_json, file_lock, read_json_dict, sha256_file
from hwf_core.proc import StageError, pid_alive

SWIFT_SOURCE, BIN_CACHE_DIR = SCRIPTS_DIR / "hwf_record_helper.swift", SCRIPTS_DIR.parent / "state" / "bin"
DEFAULT_EGO_FPS, DEFAULT_CDP_FPS, DEFAULT_WINDOW_FPS, DEFAULT_MAX_DURATION_S, DEFAULT_MAX_WIDTH = 4.0, 4.0, 8, 300, 1440
DEFAULT_BITRATE, WARN_SIZE_BYTES = 600_000, 20 * 1024 * 1024
is_pid_alive = pid_alive
sidecar_dir = lambda out_mp4: out_mp4.parent / f".{out_mp4.name}.recording"
_run = lambda run, argv, timeout=None: run(
    list(argv), capture_output=True, text=True, check=False, **({"timeout": timeout} if timeout is not None else {}),
)


class RecordError(StageError):
    pass


def _req(cond, stage, msg):
    if not cond:
        raise RecordError(stage, msg)


def parse_last_json(text):
    for ln in reversed(text.strip().splitlines()):
        if (s := ln.strip()).startswith("{"):
            with suppress(ValueError):
                if isinstance(d := json.loads(s), dict):
                    return d
    return {}


_diag = lambda wd: (
    raw := next((p.read_text(encoding="utf-8") for p in (wd / "done.json", wd / "worker.log") if p.is_file()), ""),
    parse_last_json(raw),
)


def _helper_call(helper, sub, extra, *, run, timeout, stage, fb):
    r = _run(run, [str(helper), sub, *extra], timeout)
    d = parse_last_json(r.stdout)
    _req(r.returncode == 0 and d.get("ok"), str(d.get("stage") or stage),
         str(d.get("error") or (r.stderr or r.stdout).strip()[:400] or fb))
    return d


def _wait_while(pred, timeout_s, step_s=0.1):
    dl = time.monotonic() + timeout_s
    while pred() and time.monotonic() < dl:
        time.sleep(step_s)


def ensure_helper_binary(swift_src=SWIFT_SOURCE, cache_dir=BIN_CACHE_DIR):
    _req(swift_src.is_file(), "helper-source", f"Missing {swift_src}")
    digest = sha256_file(swift_src)[:12]
    cache_dir.mkdir(parents=True, exist_ok=True)
    binary = cache_dir / f"hwf-record-helper-{digest}"
    if binary.is_file() and os.access(binary, os.X_OK):
        return binary
    with file_lock(cache_dir / "compile.lock"):
        if not (binary.is_file() and os.access(binary, os.X_OK)):
            swiftc = shutil.which("swiftc")
            _req(sys.platform == "darwin" and swiftc, "helper-compile", "swiftc on macOS required")
            tmp = cache_dir / f".hwf-record-helper-{digest}.{os.getpid()}"
            tgt = f"{platform.machine() or 'arm64'}-apple-macosx15.0"
            r = _run(subprocess.run, [swiftc, "-O", "-parse-as-library", "-target", tgt, str(swift_src), "-o", str(tmp)], 120)
            _req(r.returncode == 0 and tmp.is_file(), "helper-compile", (r.stderr or r.stdout).strip()[:500])
            tmp.chmod(0o755)
            tmp.replace(binary)
    return binary


def validate_out_path(out_mp4, run=subprocess.run):
    res = out_mp4.expanduser().resolve()
    _req(res.suffix.lower() == ".mp4", "out-path", f"--out must end with .mp4: {res.name}")
    probe = res.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    top = _run(run, ["git", "-C", str(probe), "rev-parse", "--show-toplevel"])
    if top.returncode == 0:
        repo = Path(top.stdout.strip()).resolve()
        _req(res.parent != repo, "out-path", "Output cannot be in repo root")
        if repo in res.parents:
            _req(_run(run, ["git", "-C", str(repo), "check-ignore", "-q", str(res)]).returncode == 0,
                 "out-path", f"Must be gitignored: {res}")
    return res


def process_tree_pids(root_pid, run=subprocess.run):
    if root_pid <= 0:
        return []
    kids = {}
    for ln in _run(run, ["ps", "-axo", "pid=,ppid="]).stdout.splitlines():
        if len(p := ln.split()) == 2 and p[0].isdigit() and p[1].isdigit():
            kids.setdefault(int(p[1]), []).append(int(p[0]))
    seen, q, vis = [], [root_pid], set()
    while q:
        if (cur := q.pop(0)) not in vis:
            vis.add(cur)
            seen.append(cur)
            q.extend(kids.get(cur, ()))
    return seen


def build_ego_sampler_js(space_id, page_label, frames_dir, manifest_path, ready_path,
                         stop_path, interval_ms, max_duration_ms):
    cfg = json.dumps({"sid": space_id, "pl": page_label, "fd": str(frames_dir), "mf": str(manifest_path),
                      "rp": str(ready_path), "sp": str(stop_path), "iv": max(150, interval_ms), "md": max(1000, max_duration_ms)})
    return "\n".join((
        'const fs = await import("node:fs"), fsp = await import("node:fs/promises"), p = await import("node:path");',
        f"const C = {cfg}, slp = (ms) => new Promise((r) => setTimeout(r, ms));",
        'const fail = (s, e) => { console.error(JSON.stringify({ ok: false, stage: s, error: e })); process.exit(1); };',
        "const findSp = async () => (await listTaskSpaces()).find((s) => s.id === C.sid);",
        'const sp0 = await findSp(); if (!sp0) fail("space-not-found", "missing");',
        'if (sp0.ownership !== "agent") fail("space-ownership", sp0.ownership);',
        "const task = await taskSpace(C.sid), t0 = Date.now(); let seq = 0, rdy = false;",
        "while (Date.now() - t0 < C.md && !fs.existsSync(C.sp)) {",
        "  const ts = Date.now(), spaceEntry = await findSp(); if (!spaceEntry) break;",
        '  if (spaceEntry.ownership !== "agent") { await slp(300); continue; }',
        "  try {",
        '    const lbl = C.pl || (await task.tabs()).find((t) => t.active && t.label)?.label || (await task.pages())[0]?.label || "p1";',
        '    const page = task.page(lbl), ff = p.join(C.fd, `frame-${String(seq).padStart(5, "0")}.png`);',
        "    await page.screenshot({ path: ff });",
        '    await fsp.appendFile(C.mf, JSON.stringify({ path: ff, ms: Math.max(0, Date.now() - t0) }) + "\\n"); seq += 1;',
        '    if (!rdy) { await fsp.writeFile(C.rp, JSON.stringify({ space_id: C.sid, page: lbl })); rdy = true; }',
        '  } catch (e) { if (!rdy && Date.now() - t0 > 6000) fail("ego-capture", String(e)); }',
        "  await slp(Math.max(30, C.iv - (Date.now() - ts)));",
        "} console.log(JSON.stringify({ ok: true, captured_frames: seq }));",
    )) + "\n"


def run_ego_worker(args):
    wd = args.work_dir.resolve()
    fdir, mf, rp, sp, dp = wd / "frames", wd / "manifest.jsonl", wd / "ready.json", wd / "stop", wd / "done.json"
    fdir.mkdir(parents=True, exist_ok=True)
    fail_d = lambda stg, err: (atomic_write_json(dp, {"ok": False, "stage": stg, "error": err}), 1)[1]
    if not (ego := shutil.which("ego-browser")):
        return fail_d("ego-missing", "ego-browser not found")
    js = build_ego_sampler_js(args.space_id, args.page or "", fdir, mf, rp, sp,
                              round(1000.0 / max(0.5, args.fps)), int(args.max_duration * 1000))
    proc = subprocess.Popen([ego, "nodejs"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: sp.touch())
    out_t, err_t = proc.communicate(input=js)
    if not mf.is_file() or mf.stat().st_size == 0:
        comb = f"{out_t}\n{err_t}".strip()
        p = parse_last_json(comb)
        return fail_d(str(p.get("stage") or "ego-capture"), str(p.get("error") or comb[:400] or "0 frames"))
    try:
        enc = _helper_call(args.helper_bin, "encode-frames", ["--manifest", str(mf), "--out", str(args.out),
                           "--max-width", str(args.max_width), "--bitrate", str(args.bitrate)],
                           run=subprocess.run, timeout=120, stage="encode", fb="encode failed")
    except RecordError as exc:
        return fail_d(exc.stage, str(exc))
    atomic_write_json(dp, enc)
    return 0


def run_cdp_worker(args):
    wd = args.work_dir.resolve()
    fdir, mf, rp, sp, dp = wd / "frames", wd / "manifest.jsonl", wd / "ready.json", wd / "stop", wd / "done.json"
    fdir.mkdir(parents=True, exist_ok=True)
    fail_d = lambda stg, err: (atomic_write_json(dp, {"ok": False, "stage": stg, "error": err}), 1)[1]
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: sp.touch())
    try:
        cdp_url = normalize_cdp_url(args.cdp_url or "", args.cdp_port)
        target = wait_for_cdp(cdp_url, match=args.target_match or "", timeout_s=8.0)
    except CdpError as exc:
        return fail_d("cdp-connect", str(exc))

    interval_s = max(0.15, 1.0 / max(0.5, float(args.fps)))
    max_s = max(1.0, float(args.max_duration))
    t0, seq, rdy = time.monotonic(), 0, False
    client: CdpClient | None = None
    last_err = ""
    try:
        while (time.monotonic() - t0) < max_s and not sp.exists():
            tick = time.monotonic()
            try:
                if client is None:
                    ws_url = str(target.get("webSocketDebuggerUrl") or "")
                    client = CdpClient(ws_url, timeout=8.0)
                    client.connect()
                png = client.capture_screenshot(fmt="png", timeout=8.0)
                ff = fdir / f"frame-{seq:05d}.png"
                ff.write_bytes(png)
                ms = max(0, int((time.monotonic() - t0) * 1000))
                with mf.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"path": str(ff), "ms": ms}) + "\n")
                seq += 1
                if not rdy:
                    atomic_write_json(rp, {
                        "cdp_url": cdp_url,
                        "target_url": str(target.get("url") or ""),
                        "title": str(target.get("title") or ""),
                    })
                    rdy = True
            except (CdpError, OSError) as exc:
                last_err = str(exc)
                if client is not None:
                    client.close()
                    client = None
                if not rdy and (time.monotonic() - t0) > 6.0:
                    return fail_d("cdp-capture", last_err)
                # 页面重载或重建窗口时尝试重连目标一次，不立刻中断录制
                with suppress(CdpError):
                    target = wait_for_cdp(cdp_url, match=args.target_match or "", timeout_s=2.0, poll_s=0.2)
            sleep_for = max(0.03, interval_s - (time.monotonic() - tick))
            if not sp.exists():
                time.sleep(sleep_for)
    finally:
        if client is not None:
            client.close()

    if not mf.is_file() or mf.stat().st_size == 0:
        return fail_d("cdp-capture", last_err or "0 frames captured")
    try:
        enc = _helper_call(args.helper_bin, "encode-frames", ["--manifest", str(mf), "--out", str(args.out),
                           "--max-width", str(args.max_width), "--bitrate", str(args.bitrate)],
                           run=subprocess.run, timeout=120, stage="encode", fb="encode failed")
    except RecordError as exc:
        return fail_d(exc.stage, str(exc))
    atomic_write_json(dp, enc)
    return 0


def cmd_windows(args, helper, run=subprocess.run):
    ex = (["--pids", ",".join(str(p) for p in process_tree_pids(args.pid, run=run))] if args.pid else [])
    return _helper_call(helper, "windows", ex + (["--app", args.app] if args.app else []),
                        run=run, timeout=15, stage="windows", fb="list failed")


def cmd_verify(file_path, helper, run=subprocess.run):
    d = _helper_call(helper, "verify", ["--file", str(file_path.expanduser().resolve())],
                     run=run, timeout=30, stage="verify", fb="verify failed")
    return {**d, "warning": "Video exceeds 20 MB"} if int(d.get("bytes") or 0) > WARN_SIZE_BYTES else d


def cmd_start(args, helper, run=subprocess.run):
    out = validate_out_path(args.out, run=run)
    wd, sf = sidecar_dir(out), sidecar_dir(out) / "state.json"
    _req(not (sf.is_file() and pid_alive(int(read_json_dict(sf).get("worker_pid") or 0))),
         "already-running", f"Active recording: {out}")
    shutil.rmtree(wd, ignore_errors=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    wd.mkdir(parents=True, mode=0o700)
    rp, sp, lp = wd / "ready.json", wd / "stop", wd / "worker.log"
    com = ["--out", str(out), "--max-duration", str(args.max_duration),
           "--max-width", str(args.max_width), "--bitrate", str(args.bitrate)]
    if args.mode == "ego":
        fps = str(float(DEFAULT_EGO_FPS if args.fps is None else args.fps))
        cmd = [sys.executable, str(Path(__file__).resolve()), "_ego-worker", "--helper-bin", str(helper),
               "--work-dir", str(wd), "--space-id", str(args.space_id), "--page", args.page or "", "--fps", fps, *com]
        wait_s = 12.0
    elif args.mode == "cdp":
        fps = str(float(DEFAULT_CDP_FPS if args.fps is None else args.fps))
        cdp_url = normalize_cdp_url(args.cdp_url or "", args.cdp_port)
        cmd = [sys.executable, str(Path(__file__).resolve()), "_cdp-worker", "--helper-bin", str(helper),
               "--work-dir", str(wd), "--cdp-url", cdp_url, "--target-match", args.target_match or "", "--fps", fps, *com]
        wait_s = 12.0
    else:
        fps_i = str(max(1, round(DEFAULT_WINDOW_FPS if args.fps is None else args.fps)))
        pids = process_tree_pids(args.pid, run=run) if args.pid else []
        cmd = [str(helper), "record-window", "--ready-file", str(rp), "--stop-file", str(sp), "--fps", fps_i, *com,
               *(["--pids", ",".join(str(p) for p in pids)] if pids else ()),
               *(["--window-id", str(args.window_id)] if args.window_id else ())]
        wait_s = 8.0
    with lp.open("w", encoding="utf-8") as lf:
        proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)
    _wait_while(lambda: not rp.is_file() and proc.poll() is None, wait_s)
    if not rp.is_file():
        if proc.poll() is None:
            proc.terminate()
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=3)
            proc.poll() is None and proc.kill()
        raw, parsed = _diag(wd)
        shutil.rmtree(wd, ignore_errors=True)
        raise RecordError(str(parsed.get("stage") or "start-timeout"),
                          str(parsed.get("error") or raw.strip()[:400] or "Recorder not ready"))
    meta = read_json_dict(rp)
    atomic_write_json(sf, {"mode": args.mode, "worker_pid": proc.pid, "out": str(out),
                           "started_at": time.time(), "ready": meta})
    return {"ok": True, "mode": args.mode, "out": str(out), "worker_pid": proc.pid, **meta}


def cmd_stop(out_arg, helper, run=subprocess.run):
    out = out_arg.expanduser().resolve()
    wd, sf = sidecar_dir(out), sidecar_dir(out) / "state.json"
    if not sf.is_file():
        _req(out.is_file(), "not-running", f"No active recording: {out}")
        return {**cmd_verify(out, helper, run=run), "already_stopped": True}
    state = read_json_dict(sf)
    wpid = int(state.get("worker_pid") or 0)
    (wd / "stop").touch()
    # 对齐 encode-frames 120s 编码上限，避免长视频编码收尾时被过早 SIGTERM。
    _wait_while(lambda: pid_alive(wpid), 125.0, 0.15)
    if pid_alive(wpid):
        with suppress(ProcessLookupError):
            os.kill(wpid, signal.SIGTERM)
        _wait_while(lambda: pid_alive(wpid), 5.0)
    raw, parsed = _diag(wd)
    _req(out.is_file(), str(parsed.get("stage") or "stop-missing-output"),
         str(parsed.get("error") or raw.strip()[:400] or f"Missing {out}"))
    ver = cmd_verify(out, helper, run=run)
    shutil.rmtree(wd, ignore_errors=True)
    ex = {"frames": parsed["frames"]} if "frames" in parsed else {}
    return {**ver, "mode": state.get("mode"), "out": str(out), **ex}


def build_parser():
    p = argparse.ArgumentParser(description="统一自动化测试录屏工具")
    sub = p.add_subparsers(dest="command", required=True)
    w, st, sp, vf, ew, cw = (sub.add_parser(c) for c in ("windows", "start", "stop", "verify", "_ego-worker", "_cdp-worker"))
    for sp0, fl, kw in (
        (w, "--pid", {"type": int}), (w, "--app", {}),
        (st, "--mode", {"choices": ("ego", "window", "cdp"), "required": True}),
        (st, "--page", {}), (st, "--fps", {"type": float}),
        (st, "--cdp-url", {"default": ""}), (st, "--target-match", {"default": ""}),
        (ew, "--page", {"default": ""}), (ew, "--fps", {"type": float, "required": True}),
        (cw, "--cdp-url", {"default": ""}), (cw, "--cdp-port", {"type": int}),
        (cw, "--target-match", {"default": ""}), (cw, "--fps", {"type": float, "required": True}),
    ):
        sp0.add_argument(fl, **kw)
    for sp0, fl in (
        (st, "--out"), (sp, "--out"), (vf, "--file"),
        (ew, "--helper-bin"), (ew, "--work-dir"), (ew, "--out"),
        (cw, "--helper-bin"), (cw, "--work-dir"), (cw, "--out"),
    ):
        sp0.add_argument(fl, type=Path, required=True)
    for fl in ("--space-id", "--pid", "--window-id", "--cdp-port"):
        st.add_argument(fl, type=int)
    for fl, dv in (("--max-duration", DEFAULT_MAX_DURATION_S), ("--max-width", DEFAULT_MAX_WIDTH), ("--bitrate", DEFAULT_BITRATE)):
        st.add_argument(fl, type=int, default=dv)
    for sp0 in (ew, cw):
        for fl in ("--max-duration", "--max-width", "--bitrate"):
            sp0.add_argument(fl, type=int, required=True)
    ew.add_argument("--space-id", type=int, required=True)
    return p


def main(argv=None, run=subprocess.run):
    a = build_parser().parse_args(argv)
    if a.command == "_ego-worker":
        return run_ego_worker(a)
    if a.command == "_cdp-worker":
        return run_cdp_worker(a)

    def _exec():
        if a.command == "windows":
            _req(a.pid or a.app, "args", "windows requires --pid or --app")
        elif a.command == "start":
            validate_out_path(a.out, run=run)
            _req(a.mode != "ego" or a.space_id is not None, "args", "--space-id required")
            _req(a.mode != "window" or a.pid or a.window_id, "args", "--pid/--window-id required")
            _req(a.mode != "cdp" or a.cdp_port or a.cdp_url, "args", "--cdp-port or --cdp-url required")
        h = ensure_helper_binary()
        fns = {"windows": lambda: cmd_windows(a, h, run=run), "start": lambda: cmd_start(a, h, run=run),
               "stop": lambda: cmd_stop(a.out, h, run=run), "verify": lambda: cmd_verify(a.file, h, run=run)}
        return fns[a.command]()

    return run_stage_cli(_exec, stage_error_cls=RecordError)


if __name__ == "__main__":
    sys.exit(main())

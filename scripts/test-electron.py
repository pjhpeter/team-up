#!/usr/bin/env python3
"""统一 Electron 自动化测试助手：独立资料与 CDP 启动、隔离 Ego Lite OAuth 接力与干净清理。"""

from __future__ import annotations

import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlparse

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))
import herdr_runtime as HR
from hwf_core.accounts import lookup_password_in_file
from hwf_core.cdp import CdpError, normalize_cdp_url, wait_for_cdp
from hwf_core.cli import run_stage_cli
from hwf_core.io import atomic_write_json, mask_secret, read_json_dict, read_keychain
from hwf_core.proc import StageError, pid_alive

STATE_FILENAME = "electron-state.json"
KEYCHAIN_SERVICE = "hwf-test-account"
PROTECTED_PROD_HOSTS = frozenset({
    "look-ai.cn", "www.look-ai.cn", "lookfashion.ai", "www.lookfashion.ai",
    "lookai.cc", "www.lookai.cc", "app.lookai.cc", "git.bootingai.net", "admin.lookai.cc",
})
NON_PROD_HINTS = ("localhost", "127.0.0.1", "0.0.0.0", "develop", "test", "staging", "dev", "preview")

_OAUTH_EGO_JS = r"""const fs = await import("node:fs");
const p = __CRED_PATH__, emit = (o) => process.stdout.write(JSON.stringify(o) + "\n");
let c; try { c = JSON.parse(fs.readFileSync(p, "utf8")); } finally { try { fs.unlinkSync(p); } catch {} }
const slp = (ms) => new Promise((r) => setTimeout(r, ms));
const safeUrl = (raw) => { try { const u = new URL(raw); return `${u.origin}${u.pathname}`; } catch { return ""; } };
try {
  const spaces = (await listTaskSpaces()) || [];
  let task;
  if (c.space_id) {
    const sp = spaces.find((s) => String(s.id) === String(c.space_id));
    task = !sp ? await createTaskSpace(c.space_name || "hwf-desktop-oauth")
      : sp.ownership === "user" ? await claimTaskSpace(sp.id)
      : sp.ownership === "agentDelegatedToUser" ? await takeOverTaskSpace(sp.id)
      : await taskSpace(sp.id);
  } else {
    const name = c.space_name || "hwf-desktop-oauth";
    const sp = spaces.find((s) => s.name === name);
    task = !sp ? await createTaskSpace(name)
      : sp.ownership === "user" ? await claimTaskSpace(name)
      : sp.ownership === "agentDelegatedToUser" ? await takeOverTaskSpace(name)
      : await useTaskSpace(name);
  }
  const existingPages = await task.pages();
  let pg = existingPages[0] || task.page("p1");
  if (c.clear_origin) {
    const parsedUrl = new URL(c.url);
    const host = parsedUrl.hostname.toLowerCase();
    const origins = [parsedUrl.origin];
    // 同步清理同测试域站点（如 api.develop.bootingai.net 对应的 develop.bootingai.net / app.develop.lookai.app）
    if (host.startsWith("api.")) {
      const sibling = `${parsedUrl.protocol}//${host.slice(4)}`;
      origins.push(sibling);
      if (host.slice(4).startsWith("develop.")) origins.push(`${parsedUrl.protocol}//app.${host.slice(4)}`);
    }
    for (const ori of origins) {
      await pg.cdp("Storage.clearDataForOrigin", {
        origin: ori,
        storageTypes: "cookies,local_storage,session_storage,indexeddb",
      });
    }
    try {
      const hostSet = new Set(origins.map((o) => new URL(o).hostname.toLowerCase()));
      for (const k of (await pg.cdp("Network.getAllCookies"))?.cookies || []) {
        const dom = String(k.domain || "").replace(/^\./, "").toLowerCase();
        if (hostSet.has(dom)) await pg.cdp("Network.deleteCookies", { name: k.name, domain: k.domain, path: k.path || "/" });
      }
    } catch {}
  }
  await pg.goto(c.url);
  await slp(1500);
  if (c.account) {
    const hasVisiblePwd = () => pg.evaluate(() => {
      const els = [...document.querySelectorAll("input[type='password']")];
      return els.some((el) => el.offsetParent !== null && getComputedStyle(el).visibility !== "hidden");
    });
    if (!(await hasVisiblePwd())) {
      // 国内站可能默认在手机验证码登录，国际站默认在社交登录；先切到账号/邮箱密码表单
      for (const txt of ["Continue with Email", "账号密码登录", "密码登录", "使用邮箱登录", "邮箱登录"]) {
        const clicked = await pg.evaluate((label) => {
          const nodes = [...document.querySelectorAll("button, a, [role='button'], [role='tab'], span, div")];
          const hit = nodes.find((el) => {
            if (el.offsetParent === null) return false;
            const t = (el.textContent || "").trim();
            return t === label || (t.length <= 24 && t.includes(label) && el.children.length === 0);
          });
          if (hit) { hit.click(); return true; }
          return false;
        }, txt);
        if (clicked) { await slp(800); if (await hasVisiblePwd()) break; }
      }
    }
    const deadline = Date.now() + 15000;
    while (!(await hasVisiblePwd()) && Date.now() < deadline) await slp(300);
    if (await hasVisiblePwd()) {
      if (!c.password) { emit({ ok: false, stage: "credentials", message: "未配置本机密码" }); process.exit(1); }
      const tagged = await pg.evaluate(() => {
        const isVis = (el) => el && el.offsetParent !== null && getComputedStyle(el).visibility !== "hidden" && !el.disabled;
        const pw = [...document.querySelectorAll("input[type='password']")].find(isVis);
        if (!pw) return { ok: false, reason: "no-visible-password" };
        const form = pw.closest("form") || pw.closest("[role='dialog']") || document.body;
        const acc = [...form.querySelectorAll("input")].find((el) => el !== pw && isVis(el) && !["checkbox", "radio", "hidden", "submit", "button"].includes(el.type));
        if (!acc) return { ok: false, reason: "no-visible-account" };
        // 若存在未勾选的协议复选框则一并勾选
        for (const cb of form.querySelectorAll("input[type='checkbox']")) {
          if (isVis(cb) && !cb.checked) cb.click();
        }
        const btns = [...form.querySelectorAll("button, [role='button']")].filter(isVis);
        const submit = btns.find((b) => b.type === "submit")
          || btns.find((b) => /^(登录|立即登录|Sign in|Log in|Continue)$/i.test((b.textContent || "").trim()))
          || btns.find((b) => /(登录|Sign in|Log in|Continue)/i.test((b.textContent || "").trim()));
        if (!submit) return { ok: false, reason: "no-visible-submit" };
        acc.setAttribute("data-hwf-oauth-el", "account");
        pw.setAttribute("data-hwf-oauth-el", "password");
        submit.setAttribute("data-hwf-oauth-el", "submit");
        return { ok: true };
      });
      if (!tagged.ok) { emit({ ok: false, stage: "fill-form", message: tagged.reason }); process.exit(1); }
      await pg.fill("css=[data-hwf-oauth-el='account']", c.account);
      await pg.fill("css=[data-hwf-oauth-el='password']", c.password);
      await slp(200);
      await pg.click("css=[data-hwf-oauth-el='submit']");
      const waitEnd = Date.now() + 25000;
      while (Date.now() < waitEnd) {
        const cur = await pg.evaluate(() => location.href);
        if (cur.includes("/oauth/desktop-complete")) break;
        const authClicked = await pg.evaluate(() => {
          const btns = [...document.querySelectorAll("button, [role='button']")].filter((el) => el.offsetParent !== null);
          const hit = btns.find((el) => /^(Authorize|Allow|Confirm|授权|授权登录|同意并继续|确认登录)$/i.test((el.textContent || "").trim()));
          if (hit) { hit.click(); return true; }
          return false;
        });
        await slp(authClicked ? 1000 : 500);
      }
    }
  }
  const finalHref = await pg.evaluate(() => location.href);
  if (c.screenshot_path) await pg.screenshot({ path: c.screenshot_path });
  emit({
    ok: true,
    space_id: task.id ?? c.space_id ?? "",
    space_name: c.space_name || "",
    page_label: pg.label || "p1",
    callback_completed: finalHref.includes("/oauth/desktop-complete"),
    final_url: safeUrl(finalHref),
    screenshot: c.screenshot_path || null,
  });
} catch (e) {
  emit({ ok: false, stage: "ego-oauth", message: String(e?.message || e || "ego oauth failed") });
  process.exit(1);
}"""


class ElectronError(StageError):
    pass


def _req(cond, stage: str, msg: str) -> None:
    if not cond:
        raise ElectronError(stage, msg)


def mask_account(account: str) -> str:
    c = account.strip()
    if not c:
        return "***"
    return f"{c[:1]}***" if ("@" not in c and len(c) <= 4) else (mask_secret(c, keep=2) or "***")


def scrub_secrets(text: str, account: str = "", password: str = "") -> str:
    t = text.replace(password, "***") if password else text
    return t.replace(account.strip(), mask_account(account)) if account and len(account.strip()) >= 3 else t


def pick_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def resolve_app_binary(app_path: Path) -> Path:
    p = app_path.expanduser().resolve()
    _req(p.exists(), "app-path", f"Electron app not found: {p}")
    if p.is_file():
        return p
    if p.suffix.lower() == ".app" and p.is_dir():
        info_plist = p / "Contents/Info.plist"
        exe_name = p.stem
        if info_plist.is_file():
            with suppress(Exception):
                data = plistlib.loads(info_plist.read_bytes())
                if isinstance(data, dict) and data.get("CFBundleExecutable"):
                    exe_name = str(data["CFBundleExecutable"])
        cand = p / "Contents/MacOS" / exe_name
        _req(cand.is_file() and os.access(cand, os.X_OK), "app-path", f"Executable not found inside .app: {cand}")
        return cand
    raise ElectronError("app-path", f"Unsupported Electron app path: {p}")


def validate_clear_origin_url(url: str) -> None:
    host = (urlparse(url).hostname or "").lower().strip(".")
    _req(bool(host), "clear-origin", f"Cannot parse hostname: {url}")
    prod = host in PROTECTED_PROD_HOSTS or (
        host.endswith((".look-ai.cn", ".lookfashion.ai")) and not any(h in host for h in NON_PROD_HINTS)
    )
    _req(not prod, "clear-origin", f"Refuse to clear production origin: {host}")


def resolve_password(account: str, env: dict[str, str], home: Path) -> str:
    if env.get("HWF_TEST_PASSWORD"):
        return env["HWF_TEST_PASSWORD"]
    pool = Path(env["HWF_TEST_ACCOUNTS_FILE"]) if env.get("HWF_TEST_ACCOUNTS_FILE") else (
        home / ".agents/secrets/look-ai-test-accounts.md"
    )
    return lookup_password_in_file(pool, account) or read_keychain(KEYCHAIN_SERVICE, account=account) or ""


def _parse_env_pairs(pairs: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in pairs or ():
        _req("=" in item, "args", f"Invalid --env (expected KEY=VAL): {item}")
        k, v = item.split("=", 1)
        _req(bool(k.strip()), "args", f"Empty env key in {item}")
        out[k.strip()] = v
    return out


def _process_tree_pids(root_pid: int) -> list[int]:
    if root_pid <= 0:
        return []
    res = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, check=False)
    kids: dict[int, list[int]] = {}
    for ln in res.stdout.splitlines():
        parts = ln.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            kids.setdefault(int(parts[1]), []).append(int(parts[0]))
    seen, q, vis = [], [root_pid], set()
    while q:
        cur = q.pop(0)
        if cur not in vis:
            vis.add(cur)
            seen.append(cur)
            q.extend(kids.get(cur, ()))
    return seen


def _tail_file(path: Path, max_chars: int = 800) -> str:
    if not path.is_file():
        return ""
    with suppress(OSError):
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        return text[-max_chars:]
    return ""


def _resolve_state_path(state: Path | None, out: Path | None) -> Path:
    if state is not None:
        return state.expanduser().resolve()
    _req(out is not None, "args", "Provide --state or --out")
    return out.expanduser().resolve() / STATE_FILENAME


def cmd_launch(args: argparse.Namespace) -> dict[str, object]:
    out = args.out.expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    profile_dir = (args.profile_dir.expanduser().resolve() if args.profile_dir else out / "electron-profile")
    shutil.rmtree(profile_dir, ignore_errors=True)
    profile_dir.mkdir(parents=True, mode=0o700)
    oauth_file = None if args.no_oauth_sink else (
        args.oauth_url_file.expanduser().resolve() if args.oauth_url_file else out / "oauth-url.txt"
    )
    if oauth_file is not None:
        oauth_file.parent.mkdir(parents=True, exist_ok=True)
        oauth_file.unlink(missing_ok=True)

    cdp_port = int(args.cdp_port) if args.cdp_port and int(args.cdp_port) > 0 else pick_free_port()
    cdp_url = normalize_cdp_url(cdp_port=cdp_port)

    electron_flags = [
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={profile_dir}",
        *([f"--oauth-url-file={oauth_file}"] if oauth_file is not None else []),
        *(args.extra_arg or ()),
    ]

    cmd_tail = list(args.cmd or ())
    if cmd_tail and cmd_tail[0] == "--":
        cmd_tail = cmd_tail[1:]
    if args.app:
        _req(not cmd_tail, "args", "Use either --app or command args, not both")
        argv = [str(resolve_app_binary(args.app)), *electron_flags]
    else:
        _req(bool(cmd_tail), "args", "Provide --app <path> or -- <launch command>")
        argv = [*cmd_tail, *electron_flags]

    env = dict(os.environ)
    if path := HR.build_terminal_path(env):
        env["PATH"] = path
    if oauth_file is not None:
        env["LOOK_TEST_OAUTH_URL_FILE"] = str(oauth_file)
    env.update(_parse_env_pairs(args.env))

    stdout_log = out / "electron-stdout.log"
    cwd = str(args.cwd.expanduser().resolve()) if args.cwd else None
    with stdout_log.open("w", encoding="utf-8") as lf:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True,
        )

    deadline = time.monotonic() + max(5.0, float(args.ready_timeout))
    target = None
    last_err = ""
    while time.monotonic() < deadline:
        if (rc := proc.poll()) is not None:
            tail = _tail_file(stdout_log)
            raise ElectronError("launch-exited", f"Electron exited early (code={rc}): {tail}")
        try:
            target = wait_for_cdp(cdp_url, match=args.target_match or "", timeout_s=1.0, poll_s=0.2)
            break
        except CdpError as exc:
            last_err = str(exc)

    if target is None:
        _terminate_tree(proc.pid)
        tail = _tail_file(stdout_log)
        raise ElectronError("cdp-timeout", f"CDP not ready on {cdp_url}: {last_err}; log={tail}")

    state_path = out / STATE_FILENAME
    state = {
        "pid": proc.pid,
        "cdp_port": cdp_port,
        "cdp_url": cdp_url,
        "profile_dir": str(profile_dir),
        "log_dir": str(profile_dir / "logs"),
        "oauth_url_file": str(oauth_file) if oauth_file is not None else "",
        "stdout_log": str(stdout_log),
        "started_at": time.time(),
        "target_url": str(target.get("url") or ""),
        "target_title": str(target.get("title") or ""),
    }
    atomic_write_json(state_path, state)
    return {"ok": True, "state_file": str(state_path), **state}


def _wait_oauth_url(url_file: Path, timeout_s: float) -> str:
    deadline = time.monotonic() + max(1.0, float(timeout_s))
    while time.monotonic() < deadline:
        if url_file.is_file():
            raw = url_file.read_text(encoding="utf-8", errors="replace").strip()
            if raw:
                first = raw.splitlines()[0].strip()
                parsed = urlparse(first)
                if parsed.scheme in ("http", "https") and parsed.netloc:
                    with suppress(OSError):
                        url_file.unlink()
                    return first
        time.sleep(0.15)
    raise ElectronError("oauth-url-timeout", f"No OAuth URL written to {url_file} within {timeout_s:.1f}s")


def cmd_oauth_handoff(args: argparse.Namespace) -> dict[str, object]:
    url_file: Path | None = args.oauth_url_file.expanduser().resolve() if args.oauth_url_file else None
    if url_file is None:
        st_path = _resolve_state_path(args.state, args.out)
        st = read_json_dict(st_path, strict=False)
        raw_uf = str(st.get("oauth_url_file") or "")
        _req(bool(raw_uf), "oauth-url-file", f"No oauth_url_file recorded in {st_path}")
        url_file = Path(raw_uf)

    url = _wait_oauth_url(url_file, args.timeout)
    if args.clear_origin:
        validate_clear_origin_url(url)

    account = (args.account or os.environ.get(args.account_env) or "").strip()
    password = resolve_password(account, dict(os.environ), Path.home()) if account else ""
    out_dir = args.out.expanduser().resolve() if args.out else url_file.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    screenshot_path = str((out_dir / "oauth-handoff.png").resolve())

    fd, rp = tempfile.mkstemp(prefix="hwf-oauth-cred-", suffix=".json")
    os.chmod(rp, 0o600)
    cred_path = Path(rp)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({
            "url": url,
            "account": account,
            "password": password,
            "space_id": args.space_id or "",
            "space_name": args.space_name or "hwf-desktop-oauth",
            "clear_origin": bool(args.clear_origin),
            "screenshot_path": screenshot_path,
        }, fh, ensure_ascii=False)

    env = dict(os.environ)
    if path := HR.build_terminal_path(env):
        env["PATH"] = path
    try:
        done = subprocess.run(
            ["ego-browser", "nodejs"],
            input=_OAUTH_EGO_JS.replace("__CRED_PATH__", json.dumps(str(cred_path))),
            capture_output=True, text=True, timeout=90, check=False, env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise ElectronError("ego-oauth", "Timed out waiting for Ego Lite OAuth handoff") from exc
    finally:
        cred_path.unlink(missing_ok=True)

    res: dict[str, object] = {}
    # ego-browser nodejs 会把脚本输出写到 stderr，需合并 stdout/stderr 解析结果 JSON。
    combined = f"{done.stdout}\n{done.stderr}"
    for ln in reversed(combined.splitlines()):
        s = ln.strip()
        if not s.startswith("{"):
            continue
        with suppress(ValueError):
            if isinstance(d := json.loads(s), dict) and "ok" in d:
                res = d
                break
    if done.returncode != 0 or not res.get("ok"):
        raw_err = str(res.get("message") or done.stderr.strip()[-500:] or done.stdout.strip()[-500:] or "ego-browser failed")
        raise ElectronError(f"oauth:{res.get('stage') or 'ego'}", scrub_secrets(raw_err, account, password))
    return {
        "ok": True,
        **({"account": mask_account(account)} if account else {}),
        "space_id": str(res.get("space_id") or args.space_id or ""),
        "space_name": str(res.get("space_name") or args.space_name or ""),
        "page_label": str(res.get("page_label") or "p1"),
        "callback_completed": bool(res.get("callback_completed")),
        "final_url": str(res.get("final_url") or ""),
        "screenshot": res.get("screenshot"),
    }


def _is_alive_non_zombie(pid: int) -> bool:
    with suppress(ChildProcessError, OSError):
        os.waitpid(pid, os.WNOHANG)
    if not pid_alive(pid):
        return False
    res = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True, check=False)
    stat = (res.stdout or "").strip()
    return bool(stat) and not stat.startswith("Z")


def _terminate_tree(root_pid: int) -> list[int]:
    pids = _process_tree_pids(root_pid)
    with suppress(OSError):
        os.killpg(root_pid, signal.SIGTERM)
    for pid in reversed(pids):
        with suppress(OSError):
            os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and any(_is_alive_non_zombie(p) for p in pids):
        time.sleep(0.1)
    still = [p for p in pids if _is_alive_non_zombie(p)]
    if still:
        with suppress(OSError):
            os.killpg(root_pid, signal.SIGKILL)
        for pid in reversed(still):
            with suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.2)
    return [p for p in pids if _is_alive_non_zombie(p)]


def cmd_stop(args: argparse.Namespace) -> dict[str, object]:
    st_path = _resolve_state_path(args.state, args.out)
    _req(st_path.is_file(), "state", f"State file not found: {st_path}")
    st = read_json_dict(st_path, strict=False)
    pid = int(st.get("pid") or 0)
    remaining = _terminate_tree(pid) if pid > 0 else []
    if oauth_file := str(st.get("oauth_url_file") or ""):
        Path(oauth_file).unlink(missing_ok=True)
    if not args.keep_profile and (prof := str(st.get("profile_dir") or "")):
        shutil.rmtree(prof, ignore_errors=True)
    st_path.unlink(missing_ok=True)
    _req(not remaining, "stop", f"Processes still alive: {remaining}")
    return {"ok": True, "stopped_pid": pid, "profile_removed": not args.keep_profile}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    la = sub.add_parser("launch", help="以独立资料目录、CDP 端口与 OAuth 链接隔离启动 Electron")
    la.add_argument("--out", type=Path, required=True)
    la.add_argument("--app", type=Path)
    la.add_argument("--cwd", type=Path)
    la.add_argument("--profile-dir", type=Path)
    la.add_argument("--cdp-port", type=int, default=0)
    la.add_argument("--oauth-url-file", type=Path)
    la.add_argument("--no-oauth-sink", action="store_true")
    la.add_argument("--extra-arg", action="append", default=[])
    la.add_argument("--env", action="append", default=[])
    la.add_argument("--ready-timeout", type=float, default=45.0)
    la.add_argument("--target-match", default="")
    la.add_argument("cmd", nargs=argparse.REMAINDER)

    oh = sub.add_parser("oauth-handoff", help="等待 Electron 写出授权链接并在独立 Ego Lite 空间完成脱敏登录")
    oh.add_argument("--state", type=Path)
    oh.add_argument("--out", type=Path)
    oh.add_argument("--oauth-url-file", type=Path)
    oh.add_argument("--space-id", default="")
    oh.add_argument("--space-name", default="hwf-desktop-oauth")
    oh.add_argument("--account", default="")
    oh.add_argument("--account-env", default="HWF_TEST_ACCOUNT")
    oh.add_argument("--clear-origin", action="store_true")
    oh.add_argument("--timeout", type=float, default=30.0)

    sp = sub.add_parser("stop", help="停止本轮 Electron 进程树并清理临时资料目录")
    sp.add_argument("--state", type=Path)
    sp.add_argument("--out", type=Path)
    sp.add_argument("--keep-profile", action="store_true")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    fns = {"launch": cmd_launch, "oauth-handoff": cmd_oauth_handoff, "stop": cmd_stop}
    return run_stage_cli(lambda: fns[args.command](args), stage_error_cls=ElectronError)


if __name__ == "__main__":
    sys.exit(main())

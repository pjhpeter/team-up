#!/usr/bin/env python3
"""准备已登录的浏览器测试会话（独立 Chrome profile 或 Ego Lite 任务空间），全程脱敏。"""

import argparse, json, os, shutil, subprocess, sys, tempfile
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlparse
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hwf_core.io import mask_secret, read_keychain
from hwf_core.proc import StageError
from hwf_core.state_docs import split_pipe_row

PROJECT_FILE, PROFILE_DIR, LOGIN_TIMEOUT_S = "docs/agents/herdr-project.yaml", "browser-profile", 180
CHROME_ARGS, KEYCHAIN_SERVICE = ["--no-first-run", "--no-default-browser-check"], "hwf-test-account"
PROTECTED_PROD_HOSTS = frozenset({
    "look-ai.cn", "www.look-ai.cn", "lookfashion.ai", "www.lookfashion.ai",
    "lookai.cc", "www.lookai.cc", "app.lookai.cc", "git.bootingai.net", "admin.lookai.cc",
})
NON_PROD_HINTS = ("localhost", "127.0.0.1", "0.0.0.0", "develop", "test", "staging", "dev", "preview")
_ACC_COLS = frozenset(
    {"账号", "测试账号", "邮箱", "手机号", "手机", "用户名", "account", "email", "phone", "username", "user"}
)
_EGO_JS = r"""import fs from "node:fs";
const p = __CRED_PATH__, emit = (o) => process.stdout.write(JSON.stringify(o) + "\n");
let c; try { c = JSON.parse(fs.readFileSync(p, "utf8")); } finally { try { fs.unlinkSync(p); } catch {} }
try {
  let task;
  if (c.space_id) {
    const sp = (await listTaskSpaces())?.find?.((s) => s.id === c.space_id || s.spaceId === c.space_id);
    task = sp?.claimable && typeof claimTaskSpace === "function" ? await claimTaskSpace(c.space_id)
      : sp?.owned === false && typeof takeOverTaskSpace === "function" ? await takeOverTaskSpace(c.space_id)
      : await taskSpace(c.space_id);
  } else task = await taskSpace(c.space_name || "hwf-test");
  let pg = (await task.pages())[0] || null;
  if (!pg && typeof task.tabs === "function") {
    const t = await task.tabs(); pg = t?.[0]?.page ? await task.adopt(t[0].page) : null;
  }
  pg = pg ? (await pg.goto(c.url), pg) : await task.newPage(c.url);
  if (c.clear_origin) {
    const u = new URL(c.url), h = u.hostname.toLowerCase();
    await pg.evaluate(() => { try { localStorage.clear(); sessionStorage.clear(); } catch {} });
    const types = "cookies,local_storage,session_storage,indexeddb";
    await pg.cdp("Storage.clearDataForOrigin", { origin: u.origin, storageTypes: types });
    for (const k of (await pg.cdp("Network.getAllCookies"))?.cookies || [])
      if (String(k.domain || "").replace(/^\./, "").toLowerCase() === h)
        await pg.cdp("Network.deleteCookies", { name: k.name, domain: k.domain, path: k.path || "/" });
    await pg.goto(c.url);
  }
  const s = c.selectors || {}, pwS = s.password || "input[type='password']";
  const acS = s.account || "input[type='email'],input[type='tel'],input[name*='account' i],input[name*='email' i],"
    + "input[name*='phone' i],input[name*='user' i],input[placeholder*='邮箱'],input[placeholder*='手机'],"
    + "input[placeholder*='账号'],input[type='text']";
  const sbS = s.submit || "button[type='submit'],button:has-text('登录'),button:has-text('Sign in')";
  if (await pg.evaluate((q) => Boolean(document.querySelector(q)), pwS)) {
    if (!c.password) { emit({ ok: false, stage: "credentials", message: "未配置本机密码" }); process.exit(1); }
    await pg.fill(acS, c.account); await pg.fill(pwS, c.password); await pg.click(sbS);
    await new Promise((r) => setTimeout(r, 1500));
  }
  if (c.screenshot_path) await pg.screenshot({ path: c.screenshot_path });
  emit({ ok: true, mode: "ego", space_id: task.id || task.spaceId || c.space_id || "",
    page_label: pg.label || "p1", screenshot: c.screenshot_path || null });
} catch (e) {
  emit({ ok: false, stage: "ego-login", message: String(e?.message || e || "ego 失败") }); process.exit(1);
}"""


class ReadyError(StageError):
    pass


def _req(cond, stage, msg):
    if not cond:
        raise ReadyError(stage, msg)


mask_account = lambda a: "***" if not (c := a.strip()) else (
    f"{c[:1]}***" if ("@" not in c and len(c) <= 4) else (mask_secret(c, keep=2) or "***")
)
def scrub_secrets(text, account="", password=""):
    t = text.replace(password, "***") if password else text
    return t.replace(account.strip(), mask_account(account)) if account and len(account.strip()) >= 3 else t
git = lambda worktree, *args: subprocess.run(
    ["git", "-C", str(worktree), *args], capture_output=True, text=True, timeout=30, check=False,
)


def valid_login(data):
    lg = (data.get("test_browser") or {}).get("login")
    return isinstance(lg, list) and len(lg) >= 2 and all(isinstance(a, str) for a in lg)


def validate_clear_origin_url(url):
    _req(host := (urlparse(url).hostname or "").lower().strip("."), "clear-origin", f"无法解析主机名：{url}")
    prod = host in PROTECTED_PROD_HOSTS or (
        host.endswith((".look-ai.cn", ".lookfashion.ai")) and not any(h in host for h in NON_PROD_HINTS)
    )
    _req(not prod, "clear-origin", f"拒绝清理生产域名：{host}")


def lookup_password_in_markdown(path, account):
    if not path.is_file():
        return None
    target, acol, pcol = account.strip().strip("`'\""), None, None
    with suppress(OSError):
        for raw in path.read_text(encoding="utf-8").splitlines():
            cells = [c.strip().strip("`'\"") for c in split_pipe_row(raw)]
            if not cells or all(not c or set(c) <= {"-", ":", " "} for c in cells):
                continue
            low = [c.lower() for c in cells]
            if acol is None and not any("@" in h for h in low) and any(h in _ACC_COLS for h in low):
                acol = next((i for i, h in enumerate(low) if h in _ACC_COLS), 0)
                pcol = next((i for i, h in enumerate(low) if any(k in h for k in ("密码", "password", "口令", "pwd"))),
                            None)
                continue
            if acol is None and len(cells) >= 2 and ("@" in cells[0] or cells[0] == target):
                acol, pcol = 0, 1
            if (acol is not None and pcol is not None and max(acol, pcol) < len(cells)
                    and cells[acol] == target and cells[pcol]):
                return cells[pcol]
    return None


def resolve_password(account, env, home, *, allow_keychain=False):
    if env.get("HWF_TEST_PASSWORD"):
        return env["HWF_TEST_PASSWORD"]
    pool = (Path(env["HWF_TEST_ACCOUNTS_FILE"]) if env.get("HWF_TEST_ACCOUNTS_FILE")
            else home / ".agents/secrets/look-ai-test-accounts.md")
    return lookup_password_in_markdown(pool, account) or (
        read_keychain(KEYCHAIN_SERVICE, account=account) if allow_keychain else None
    )


def main_repo(worktree):
    r = git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    _req(r.returncode == 0, "worktree", f"{worktree} 非 git 仓库")
    return Path(r.stdout.strip()).parent


def from_test_branch(worktree, branch, rel):
    git(worktree, "fetch", "--quiet", "origin", branch)
    shown = git(worktree, "show", f"origin/{branch}:{rel}")
    return shown.stdout if shown.returncode == 0 else None


def load_project(repo, worktree, *, require_login=True):
    if not (path := repo / PROJECT_FILE).exists():
        _req(not require_login, "config", f"找不到 {path}")
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if valid_login(data) or not require_login:
        return data
    br = (data.get("branches") or {}).get("test")
    remote = (yaml.safe_load(t) or {}) if (br and (t := from_test_branch(worktree, br, PROJECT_FILE))) else {}
    _req(valid_login(remote), "config", f"{PROJECT_FILE} 缺 test_browser.login")
    return {**data, "test_browser": remote["test_browser"]}


def resolve_script(worktree, rel, test_branch):
    if (worktree / rel).exists():
        return rel
    text = from_test_branch(worktree, test_branch, rel) if test_branch else None
    _req(text is not None, "login-script", f"缺少 {rel}")
    tgt = worktree / "node_modules/.cache/hwf" / Path(rel).name
    tgt.parent.mkdir(parents=True, exist_ok=True)
    tgt.write_text(text, encoding="utf-8")
    return str(tgt)


def find_chrome(env, home):
    if env.get("CHROME_PATH"):
        return env["CHROME_PATH"]
    root = home / ".omp/puppeteer/chrome"
    sub = "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
    cands = [p / sub for p in sorted(root.iterdir() if root.is_dir() else (), reverse=True) if p.is_dir()]
    cands.append(Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))
    _req(hit := next((c for c in cands if c.exists()), None), "browser", "找不到 Chrome")
    return str(hit)


def _write_cred(payload):
    fd, rp = tempfile.mkstemp(prefix="hwf-tb-cred-", suffix=".json")
    os.chmod(rp, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    return Path(rp)


def _run_login(argv, *, worktree, cred, account, password, stage0, **kw):
    try:
        done = subprocess.run(
            list(argv), cwd=worktree, capture_output=True, text=True, timeout=LOGIN_TIMEOUT_S, check=False, **kw,
        )
    except subprocess.TimeoutExpired as exc:
        raise ReadyError("login", f"超时 {LOGIN_TIMEOUT_S}s") from exc
    finally:
        cred.unlink(missing_ok=True)
    res = {}
    for ln in reversed(done.stdout.strip().splitlines()):
        with suppress(ValueError):
            if isinstance(d := json.loads(ln), dict):
                res = d
                break
    if done.returncode != 0 or not res.get("ok"):
        raw = str(res.get("message") or (done.stderr.strip().splitlines() or ["无输出"])[-1])
        raise ReadyError(f"login:{res.get('stage') or stage0}", scrub_secrets(raw, account, password))
    return res


def ready(worktree, url, account, out, *, mode="auto", space_id=None, space_name=None, clear_origin=False):
    worktree, env = worktree.resolve(), dict(os.environ)
    repo, exp_ego = main_repo(worktree), (mode == "ego" or bool(space_id or space_name))
    proj = load_project(repo, worktree, require_login=not exp_ego)
    out.mkdir(parents=True, exist_ok=True)
    tb = proj.get("test_browser") or {}
    if exp_ego or (mode == "auto" and str(tb.get("mode") or "").lower() == "ego"):
        if clear_origin:
            validate_clear_origin_url(url)
        pwd, ecfg = resolve_password(account, env, Path.home(), allow_keychain=True) or "", (tb.get("ego") or {})
        sname = str(space_name or ecfg.get("space_name") or "hwf-test")
        cred = _write_cred({
            "url": url, "account": account, "password": pwd, "space_id": space_id or "", "space_name": sname,
            "clear_origin": bool(clear_origin), "screenshot_path": str((out / "login-ready.png").resolve()),
            "selectors": ecfg.get("selectors") if isinstance(ecfg, dict) else {},
        })
        res = _run_login(["ego-browser", "nodejs"], worktree=worktree, cred=cred, account=account, password=pwd,
                         stage0="ego", input=_EGO_JS.replace("__CRED_PATH__", json.dumps(str(cred))))
        sid = str(res.get("space_id") or space_id or "")
        return {"ok": True, "mode": "ego", "account": mask_account(account), "url": url, "space_id": sid,
                "space_name": sname, "page_label": res.get("page_label") or "p1",
                "login_screenshot": res.get("screenshot"),
                "open": {"mode": "ego", "space_id": sid, "space_name": sname, "url": url}}
    if not valid_login(proj):
        proj = load_project(repo, worktree, require_login=True)
    login = list(proj["test_browser"]["login"])
    login[1] = resolve_script(worktree, login[1], (proj.get("branches") or {}).get("test"))
    prof = (out / PROFILE_DIR).resolve()
    shutil.rmtree(prof, ignore_errors=True)
    prof.mkdir(parents=True)
    pwd = resolve_password(account, env, Path.home(), allow_keychain=False) or ""
    cred = _write_cred({"account": account, "password": pwd, "url": url, "profile": str(prof)})
    cenv = {**env, "HWF_TEST_ACCOUNT": account, "HWF_TEST_CREDENTIAL_FILE": str(cred),
            **({"HWF_TEST_PASSWORD": pwd} if pwd else {})}
    vals = {"url": url, "account": account, "profile": str(prof)}
    argv = [a.format_map(vals) if any(f"{{{k}}}" in a for k in vals) else a for a in login]
    res = _run_login(argv, worktree=worktree, cred=cred, account=account, password=pwd, stage0="login", env=cenv)
    return {"ok": True, "account": mask_account(account), "url": url, "profile": str(prof),
            "login_screenshot": res.get("screenshot"),
            "open": {"name": "test", "url": url, "headed": True,
                     "app": {"path": find_chrome(env, Path.home()), "args": [f"--user-data-dir={prof}", *CHROME_ARGS]}}}


def main(argv):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("worktree", type=Path)
    for fl in ("--account", "--space-id", "--space-name"):
        p.add_argument(fl)
    for fl, kw in (("--url", {"required": True}), ("--account-env", {"default": "HWF_TEST_ACCOUNT"}),
                   ("--out", {"required": True, "type": Path}),
                   ("--mode", {"choices": ("auto", "profile", "ego"), "default": "auto"}),
                   ("--clear-origin", {"action": "store_true"})):
        p.add_argument(fl, **kw)
    o = p.parse_args(argv)
    acc = (o.account or os.environ.get(o.account_env) or "").strip()
    try:
        _req(acc, "account", f"未提供账号（--account 或 {o.account_env}）")
        out = ready(o.worktree, o.url, acc, o.out, mode=o.mode,
                    space_id=o.space_id, space_name=o.space_name, clear_origin=o.clear_origin)
        print(json.dumps(out, ensure_ascii=False))
        return 0
    except ReadyError as err:
        print(json.dumps({"ok": False, "stage": err.stage, "message": str(err)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

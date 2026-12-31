#!/usr/bin/env python3
"""将 GitLab 仓库接入 Herdr 交付流程（幂等：只补缺失的标签、看板、收件箱登记与仓库文档；支持 --no-repo-files 免脏仓自动接入）。"""

from __future__ import annotations

import argparse, json, re, subprocess, sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gitlab_projects as GP, verify_base as VB
from hwf_core.io import hwf_home, load_script, read_json_dict

HWF_HOME = hwf_home()
TEMPLATES, INBOX_CONFIG, BOARD_NAME = HWF_HOME / "templates/project", HWF_HOME / "gitlab-inbox.config.json", "需求看板"
STATUS_LABELS = list(GP.STAGE_LABELS)
_ST_COLORS = ("#E24329", "#9E9E9E", "#8E44AD", "#E67E22", "#F1C40F", "#108548")
LABELS = [
    ("需求", "#1F75CB", "类型：根 issue"), ("子任务", "#6699CC", "类型：并行子 issue"),
    ("备忘", "#7F8C8D", "类型：备忘轻单"),
    *[(n, c, f"进度：{n.split(':', 1)[-1]}") for n, c in zip(STATUS_LABELS, _ST_COLORS)],
    ("herdr-auto", "#6699CC", "指派给 {me} 自动启动 Herdr"),
]
_dump = lambda p, d: p.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class InitError(Exception):
    pass


def parse_remote(url):
    try:
        return GP.parse_remote(url)
    except ValueError as exc:
        raise InitError(f"看不懂 origin：{url}") from exc


def _has_hwf_tmp_ignore(text: str) -> bool:
    return any(ln.strip().rstrip("/") in (".hwf/tmp", "/.hwf/tmp", ".hwf") for ln in (text or "").splitlines())


def ensure_local_exclude(repo: Path, *, apply: bool = True, run=subprocess.run) -> str:
    """在本地 .git/info/exclude 中幂等忽略 .hwf/tmp/（不改脏业务仓 .gitignore）。"""
    repo = Path(repo)
    gi = repo / ".gitignore"
    if gi.is_file() and _has_hwf_tmp_ignore(gi.read_text(encoding="utf-8", errors="replace")):
        return "gitignore"
    if not (repo / ".git").exists():
        return "no_git"
    ex_path: Path | None = None
    if (repo / ".git").is_dir():
        ex_path = repo / ".git" / "info" / "exclude"
    else:
        r = run(["git", "rev-parse", "--git-path", "info/exclude"], cwd=str(repo), capture_output=True, text=True, timeout=15)
        if r.returncode == 0 and (rel := (r.stdout or "").strip()):
            p = Path(rel)
            ex_path = p if p.is_absolute() else (repo / p)
    if ex_path is None:
        return "no_git"
    cur = ex_path.read_text(encoding="utf-8", errors="replace") if ex_path.is_file() else ""
    if _has_hwf_tmp_ignore(cur):
        return "existing"
    if not apply:
        return "pending"
    ex_path.parent.mkdir(parents=True, exist_ok=True)
    prefix = cur if (not cur or cur.endswith("\n")) else (cur + "\n")
    ex_path.write_text(prefix + ".hwf/tmp/\n", encoding="utf-8")
    return "created"


def ensure_gitlab_labels_and_board(api, pid: str, *, me: str = "", apply: bool = True, add=None, do=None) -> tuple[dict, int | None, int]:
    """幂等补齐目标 GitLab 项目的 10 个标准标签与 6 列需求看板；返回 (label_ids, board_id, created_count)。"""
    _add = add or (lambda _m: None)
    created = 0

    def _do(what, action=None):
        nonlocal created
        if do is not None:
            res = do(what, action)
            if apply and res is not None:
                created += 1
            return res
        if not apply or action is None:
            return None
        res = action()
        created += 1
        return res

    ex, page = {}, 1
    while True:
        chunk = api(f"projects/{pid}/labels?per_page=100&page={page}")
        if not isinstance(chunk, list) or not chunk:
            break
        for lb in chunk:
            if isinstance(lb, dict) and lb.get("name") and lb.get("id") is not None:
                ex[str(lb["name"])] = lb["id"]
        if len(chunk) < 100:
            break
        page += 1
    actor = me
    if not actor and any(nm not in ex for nm, _, _ in LABELS):
        u = api("user")
        actor = str(u.get("username") or "agent") if isinstance(u, dict) else "agent"
    for nm, col, desc in LABELS:
        if nm in ex:
            _add(f"[已有]   标签 {nm}")
            continue
        made = _do(f"标签 {nm}", lambda n=nm, c=col, d=desc: api(
            f"projects/{pid}/labels", "POST", {"name": n, "color": c, "description": d.format(me=actor or "agent")}
        ))
        if isinstance(made, dict) and made.get("id") is not None:
            ex[nm] = made["id"]
        elif apply:
            return ex, None, created
    if extra := sorted(set(ex) - {n for n, _, _ in LABELS}):
        _add(f"[注意]   多余标签：{'、'.join(extra)}")

    boards = api(f"projects/{pid}/boards")
    if not isinstance(boards, list):
        return ex, None, created
    b = next((x for x in boards if isinstance(x, dict) and x.get("name") == BOARD_NAME), None)
    if b:
        _add(f"[已有]   {BOARD_NAME}（{b['id']}）")
    else:
        b = _do(BOARD_NAME, lambda: api(f"projects/{pid}/boards", "POST", {"name": BOARD_NAME}))
        if not (isinstance(b, dict) and b.get("id") is not None):
            if not apply:
                _do(f"{BOARD_NAME}的 6 列")
            return ex, None, created
    cols = {x["label"]["name"] for x in (b.get("lists") or ()) if isinstance(x, dict) and isinstance(x.get("label"), dict)}
    for nm in STATUS_LABELS:
        if nm not in cols:
            _do(f"看板列 {nm}", (lambda n=nm: api(
                f"projects/{pid}/boards/{b['id']}/lists", "POST", {"label_id": str(ex[n])}
            )) if nm in ex else None)
    if cols >= set(STATUS_LABELS):
        _add("[已有]   看板 6 列")
    return ex, b["id"], created


class Init:
    def __init__(self, repo, apply, smoke, test_branch, run=subprocess.run,
                 inbox_config=INBOX_CONFIG, templates=TEMPLATES, *, repo_files: bool = True):
        self.repo, self.apply, self.smoke, self.want_test = repo, apply, smoke, test_branch
        self.want_repo_files = bool(repo_files)
        self.run, self.inbox_config, self.templates, self.lines, self.todo = run, inbox_config, templates, [], 0
        self.add = self.lines.append
        r = run(["git", "remote", "get-url", "origin"], cwd=str(repo), capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise InitError(f"origin 失败：{(r.stderr or r.stdout).strip()[:300]}")
        self.host, self.project = parse_remote(r.stdout.strip())
        self.pid = quote(self.project, safe="")

    def api(self, path, method="GET", fields=None, ok404=False):
        cmd = ["glab", "api", "--hostname", self.host, "-X", method, path]
        cmd += [x for k, v in (fields or {}).items() for x in ("-f", f"{k}={v}")]
        r = GP.run_glab_api(cmd, method=method, run=self.run, cwd=self.repo, timeout=60, text=True)
        if r.returncode != 0:
            if ok404 and "404" in (r.stderr + r.stdout):
                return None
            raise InitError(f"{method} {path} 失败：{(r.stderr or r.stdout).strip()[:300]}")
        return json.loads(r.stdout) if r.stdout.strip() else None

    def do(self, what, action=None):
        self.todo += 1
        if not self.apply or action is None:
            return self.add(f"[将新建] {what}")
        res = action()
        self.add(f"[已新建] {what}")
        return res

    def labels_and_board(self):
        _, board_id, _ = ensure_gitlab_labels_and_board(
            self.api, self.pid, apply=self.apply, add=self.add, do=self.do,
        )
        return board_id

    def local_exclude(self):
        st = ensure_local_exclude(self.repo, apply=False, run=self.run)
        if st in ("gitignore", "existing"):
            self.add("[已有]   .hwf/tmp/ 忽略规则")
        elif st == "pending":
            self.do(".git/info/exclude (.hwf/tmp/)", lambda: ensure_local_exclude(self.repo, apply=True, run=self.run))

    def inbox(self):
        if not self.inbox_config.exists():
            return self.add(f"[注意]   无配置 {self.inbox_config}")
        cfg = read_json_dict(self.inbox_config)
        if cfg.get("host") != self.host:
            return self.add(f"[注意]   收件箱主机 {cfg.get('host')} != {self.host}")
        lp = self.inbox_config.with_name("gitlab-inbox.local.json")
        loc, shared = read_json_dict(lp), cfg.get("projects")
        (self.add("[已有]   全项目动态监听" if shared in (None, []) else f"[已有]   收件箱 {self.project}")
         if shared in (None, []) or self.project in shared else
         self.do(f"收件箱登记 {self.project}", lambda: (
             cfg.__setitem__("projects", sorted(set(shared) | {self.project})), _dump(self.inbox_config, cfg))))
        (self.add(f"[已有]   路径 {self.project}") if loc.get("projects", {}).get(self.project) == str(self.repo) else
         self.do(f"收件箱路径 {self.project}", lambda: (
             loc.setdefault("projects", {}).__setitem__(self.project, str(self.repo)), _dump(lp, loc))))

    def render(self, name, **vals):
        t = (self.templates / name).read_text(encoding="utf-8")
        for k, v in vals.items():
            t = t.replace("{{" + k + "}}", v)
        return t

    def write_new(self, rel, text):
        if (p := self.repo / rel).exists():
            self.add(f"[已有]   {rel}")
            return False
        self.do(rel, lambda: (p.parent.mkdir(parents=True, exist_ok=True), p.write_text(text, encoding="utf-8")))
        return True

    def repo_files(self, board, test_b, main_b):
        rt = lambda p: p.read_text(encoding="utf-8") if p.exists() else ""
        smoke = "\n".join(f"  - name: {n}\n    url: {u}" for n, u in self.smoke) or "  []"
        pyaml = self.render("project.yaml", HOST=self.host, PROJECT=self.project,
                            BOARD=str(board) if board else "null", TEST_BRANCH=test_b or "null",
                            MAIN_BRANCH=main_b, SMOKE=smoke)
        if self.write_new("docs/agents/herdr-project.yaml", pyaml):
            not self.smoke and self.add("[注意]   未配冒烟地址")
        elif board:
            m = re.search(r"^\s*board_id:\s*(\S+)", rt(self.repo / "docs/agents/herdr-project.yaml"), re.M)
            if not m or m.group(1) != str(board):
                self.add(f"[注意]   board_id != {board}")
        for rel in ("issue-tracker.md", "triage-labels.md"):
            self.write_new(f"docs/agents/{rel}", self.render(rel, HOST=self.host, PROJECT=self.project))
        gi, ag, cl = self.repo / ".gitignore", self.repo / "AGENTS.md", self.repo / "CLAUDE.md"
        gl, body = rt(gi).splitlines(), rt(ag)
        (self.add("[已有]   .gitignore") if any(ln.strip().rstrip("/") in (".hwf/tmp", "/.hwf/tmp", ".hwf") for ln in gl)
         else self.do(".gitignore", lambda: gi.write_text("\n".join(gl + [".hwf/tmp/"]) + "\n", encoding="utf-8")))
        head = (body.rstrip() + "\n\n## Agent skills\n\n") if body else "# AGENTS\n\n## Agent skills\n\n"
        (self.add("[已有]   AGENTS.md") if "Herdr Issue 交付流程" in body
         else self.do("AGENTS.md", lambda: ag.write_text(head + rt(self.templates / "agents-snippet.md"), encoding="utf-8")))
        (self.do("CLAUDE.md", lambda: cl.write_text("@AGENTS.md\n", encoding="utf-8")) if not cl.exists()
         else self.add("[已有]   CLAUDE.md" if "AGENTS.md" in rt(cl) else "[注意]   CLAUDE.md 缺 @AGENTS.md"))

    def verify_base(self):
        if not (self.repo / ".git").exists():
            return
        bdir = VB.base_dir_for(self.repo)
        if (bdir / "manifest.yaml").is_file():
            self.add(f"[已有]   项目验证基座（{bdir}）")
            return
        def _build():
            mod = load_script("verify-bootstrap.py", module_name="hwf_verify_bootstrap")
            return mod.bootstrap_repository(self.repo)
        self.do("项目验证基座（自动探测与定标）", _build)

    def main(self):
        self.add(f"项目 {self.host}/{self.project}" + ("" if self.apply else "（预览）"))
        board, main_b = self.labels_and_board(), self.api(f"projects/{self.pid}")["default_branch"]
        test_b = self.want_test or "develop"
        if self.api(f"projects/{self.pid}/repository/branches/{quote(test_b, safe='')}", ok404=True) is None:
            self.add(f"[注意]   无测试分支 {test_b}")
            test_b = None
        self.add(f"[信息]   分支：默认 {main_b} / 测试 {test_b or '无'}")
        self.inbox()
        if self.want_repo_files:
            self.repo_files(board, test_b, main_b)
        else:
            self.local_exclude()
            self.add("[跳过]   仓内交付文档（--no-repo-files，不改脏业务仓文件）")
        self.verify_base()
        if board:
            self.add(f"看板：https://{self.host}/{self.project}/-/boards/{board}?label_name[]=需求")
        self.add(f"备忘轻单：https://{self.host}/{self.project}/-/issues?state=opened&label_name[]=备忘")
        self.add(f"{'已完成' if self.apply else '待做'} {self.todo} 项")
        print("\n".join(self.lines))
        return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    for fl, kw in (
        ("repo", {}),
        ("--apply", {"action": "store_true"}),
        ("--no-repo-files", {"dest": "repo_files", "action": "store_false", "default": True,
                             "help": "仅补齐 GitLab 标签/看板、本机收件箱登记、本地排除规则与验证基座，不写入业务仓文件"}),
        ("--smoke", {"action": "append", "default": []}),
        ("--test-branch", {}),
    ):
        p.add_argument(fl, **kw)
    a = p.parse_args(argv)
    smoke = [(n.strip(), u.strip()) for s in a.smoke
             for n, sep, u in (s.partition("="),) if sep and u.startswith("http")]
    if len(smoke) != len(a.smoke) or not ((repo := Path(a.repo).expanduser().resolve()) / ".git").exists():
        print("参数错误：需合法 git 根目录及 名称=httpURL 格式的 --smoke", file=sys.stderr)
        return 2
    try:
        return Init(repo, a.apply, smoke, a.test_branch, repo_files=a.repo_files).main()
    except InitError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

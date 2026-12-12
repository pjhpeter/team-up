#!/usr/bin/env python3
"""将方案或已评审测试用例上传为 GitLab 项目 internal snippet 并回读核对 SHA-256。"""

import argparse, json, subprocess, sys, tempfile
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gitlab_projects as GP
from hwf_core.cli import run_stage_cli
from hwf_core.io import sha256_bytes as sha256
from hwf_core.proc import StageError

VISIBILITY = "internal"


class SnippetError(StageError):
    pass


def _req(cond, stage, msg):
    if not cond:
        raise SnippetError(stage, msg)


class Uploader:
    def __init__(self, repo, run=subprocess.run):
        self.run = run
        r = run(["git", "-C", str(repo), "remote", "get-url", "origin"], capture_output=True, check=False)
        _req(r.returncode == 0, "origin", f"origin 失败：{r.stderr.decode(errors='replace').strip()}")
        try:
            self.host, self.project = GP.parse_remote(r.stdout.decode().strip())
        except ValueError as exc:
            raise SnippetError("origin", str(exc)) from exc
        self.base = f"projects/{quote(self.project, safe='')}/snippets"

    def api(self, stage, method, path, payload=None, *, as_json=False):
        argv = ["glab", "api", "--hostname", self.host, "-X", method, path]
        with tempfile.TemporaryDirectory(prefix="hwf-snippet-") as tmp:
            if payload is not None:
                body = Path(tmp) / "payload.json"
                body.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                argv += ["--input", str(body), "-H", "Content-Type: application/json"]
            res = GP.run_glab_api(argv, method=method, run=self.run, timeout=60, text=False)
        err = (res.stderr or res.stdout).decode(errors="replace").strip()
        _req(res.returncode == 0, stage, f"{method} {path}: {err}")
        if not as_json:
            return res.stdout
        try:
            return json.loads(res.stdout.decode("utf-8"))
        except ValueError as exc:
            raise SnippetError(stage, f"非 JSON：{res.stdout[:200]!r}") from exc

    _desc = staticmethod(lambda desc, d: desc if d in desc else f"{desc}；SHA-256 {d}")

    def create(self, file, title, description):
        data = file.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SnippetError("create", f"{file} 非 UTF-8") from exc
        d = sha256(data)
        pay = {"title": title, "description": self._desc(description, d), "visibility": VISIBILITY,
               "files": [{"file_path": file.name, "content": text}]}
        out = self.api("create", "POST", self.base, pay, as_json=True)
        _req("id" in out, "create", f"缺少 id：{out}")
        return self.verify(int(out["id"]), file.name, d)

    def mark(self, snippet_id, file, title, description):
        d = sha256(file.read_bytes())
        self.verify(snippet_id, file.name, d)
        self.api("mark", "PUT", f"{self.base}/{snippet_id}",
                 {"title": title, "description": self._desc(description, d)}, as_json=True)
        return self.verify(snippet_id, file.name, d, title=title)

    def verify(self, snippet_id, file_name, digest, title=None):
        meta = self.api("readback", "GET", f"{self.base}/{snippet_id}", as_json=True)
        names = [f.get("path") for f in meta.get("files") or []] or [meta.get("file_name")]
        probs = [m for c, m in (
            (meta.get("visibility") != VISIBILITY, f"visibility={meta.get('visibility')!r}"),
            (names != [file_name], f"files={names}"),
            (title is not None and meta.get("title") != title, f"title={meta.get('title')!r}"),
        ) if c]
        if not probs:
            raw = self.api("readback", "GET", f"{self.base}/{snippet_id}/files/main/{quote(file_name, safe='')}/raw")
            if (online := sha256(raw)) != digest:
                probs.append(f"SHA-256 {online} != {digest}")
        _req(not probs, "readback", f"snippet {snippet_id} 回读不一致：{'；'.join(probs)}")
        return {"ok": True, "id": snippet_id, "web_url": meta.get("web_url"), "file_name": file_name,
                "sha256": digest, "visibility": meta.get("visibility"), "title": meta.get("title")}


def main(argv=None, run=subprocess.run):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("create", "mark", "check"):
        sp = sub.add_parser(name)
        for fl in ("--repo", "--file"):
            sp.add_argument(fl, required=True, type=Path)
        for fl in (("--title", "--description") if name != "check" else ()):
            sp.add_argument(fl, required=True)
        if name != "create":
            sp.add_argument("--id", required=True, type=int)
    a = p.parse_args(argv)
    if not a.file.is_file():
        p.error(f"文件不存在：{a.file}")
    def _run():
        up = Uploader(a.repo, run=run)
        if a.command == "create":
            return up.create(a.file, a.title, a.description)
        if a.command == "mark":
            return up.mark(a.id, a.file, a.title, a.description)
        return up.verify(a.id, a.file.name, sha256(a.file.read_bytes()))

    return run_stage_cli(_run, stage_error_cls=SnippetError)


if __name__ == "__main__":
    sys.exit(main())

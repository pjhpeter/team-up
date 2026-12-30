#!/usr/bin/env python3
"""将测试录屏（.mp4）或截图上传为 GitLab 项目附件，经 Jev 辅助视觉防露密（视频仅抽第 1 秒单帧）并回读核验 SHA-256。"""

import argparse, json, re, shutil, subprocess, sys, tempfile
from contextlib import suppress
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gitlab_projects as GP, jev_client as JC, jev_gates as JG
from hwf_core.cli import run_stage_cli
from hwf_core.io import sha256_bytes as sha256
from hwf_core.proc import StageError

IMAGE_EXTS, VIDEO_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"}), frozenset({".mp4", ".webm"})
ALLOWED_EXTENSIONS, DEFAULT_MAX_MB = IMAGE_EXTS | VIDEO_EXTS, 50.0
_ERR_ALT_RE = re.compile(r"报错|错误|异常|失败|空态|空白|404|500|error|empty|fallback", re.I)
_UPLOAD_PATH_RE = re.compile(r"(/uploads/[0-9a-fA-F]+/[^/?#\s)\"']+)")
_PROJ_UPLOAD_RE = re.compile(r"^/-/project/(\d+)/uploads/")
sanitize_alt = lambda s: " ".join(s.replace("[", "(").replace("]", ")").split()).strip() or "evidence"
_enc_rel = lambda rel: "/".join(quote(unquote(s), safe="") for s in rel.lstrip("/").split("/"))


class MediaUploadError(StageError):
    pass


def _req(cond, stage, msg):
    if not cond:
        raise MediaUploadError(stage, msg)


def extract_upload_path(raw_url):
    s = raw_url.strip()
    cand = urlparse(s).path if s.startswith(("http://", "https://")) else s
    _req(m := _UPLOAD_PATH_RE.search(cand), "url", f"Invalid upload URL: {raw_url}")
    return m.group(1)


def parse_upload_url_target(raw_url):
    if not (s := raw_url.strip()).startswith(("http://", "https://")):
        return None
    p = urlparse(s)
    host, path = p.netloc.strip(), p.path or ""
    if not host or "/uploads/" not in path:
        return None
    if m := _PROJ_UPLOAD_RE.match(path):
        return host, f"projects/{int(m.group(1))}", int(m.group(1))
    pref = path.split("/uploads/", 1)[0].strip("/")
    return (host, f"projects/{quote(pref, safe='')}", None) if (pref and "/" in pref) else None


def validate_local_media(file, max_mb):
    _req(file.is_file(), "file", f"Missing: {file}")
    ext = file.suffix.lower()
    _req(ext != ".mov", "format", f".mov forbidden ({file.name}); use test-record.py")
    _req(ext in ALLOWED_EXTENSIONS, "format", f"Unsupported {ext!r}")
    _req(data := file.read_bytes(), "file", f"Empty: {file}")
    _req(len(data) <= int(max_mb * 1024 * 1024), "size", f"Exceeds {max_mb} MB")
    _req(ext != ".mp4" or b"ftyp" in data[:32], "corrupt", f"Bad MP4: {file.name}")
    return data


def _extract_keyframe(video, out_png):
    # 辅助抽样：仅截第 1 秒单帧（失败回退首帧）供视觉防露密初筛，不能替代录制环境本身隔离凭据
    if not (ff := shutil.which("ffmpeg")):
        return False
    for seek in ("00:00:01", "00:00:00"):
        r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-ss", seek, "-i", str(video),
                            "-frames:v", "1", "-y", str(out_png)], capture_output=True, check=False, timeout=15)
        if r.returncode == 0 and out_png.is_file() and out_png.stat().st_size > 0:
            return True
    return False


def inspect_media_with_jev(file, alt, jev, *, hwf_home=None, state_dir=None):
    eff_home = JG.HWF_HOME if hwf_home is None else hwf_home
    if jev is None or not (rules := JG.active_rules("gate5_media_guard", eff_home, state_dir=state_dir)):
        return
    rules.sort(key=lambda r: (not bool(r.get("protected")), str(r.get("rule_id"))))
    ext = file.suffix.lower()
    with tempfile.TemporaryDirectory(prefix="hwf-media-jev-") as tmp:
        frame = file if ext in IMAGE_EXTS else (Path(tmp) / "keyframe.png")
        if ext not in ALLOWED_EXTENSIONS or (ext in VIDEO_EXTS and not _extract_keyframe(file, frame)):
            return
        lbl = (alt or file.stem).strip()
        qs = {str(r["rule_id"]): JC.Noul(str(r["instructions_en"]),
                                         {"true": str(r["true_en"]), "false": str(r["false_en"])}) for r in rules}
        try:
            res = jev.decide(
                state={"file_name": file.name, "evidence_caption": lbl}, images=[frame], questions=qs, timeout_s=10.0,
            )
        except JC.JevUnavailableError:
            return
        ev, ex, near, allow_err = [str(r["rule_id"]) for r in rules], {}, {}, bool(_ERR_ALT_RE.search(lbl))
        for r in rules:
            rid, prob, cut = str(r["rule_id"]), res.noul(str(r["rule_id"])), float(r.get("threshold", 0.88))
            if prob < cut:
                if prob >= cut - 0.15:
                    near[rid] = prob
            elif allow_err and r.get("allow_on_error_alt"):
                ex[rid] = prob
            else:
                JG.record_gate_event("gate5_media_guard", "blocked", rules_evaluated=ev,
                                     rules_triggered={rid: prob}, state_dir=state_dir)
                raise MediaUploadError("evidence_guard", str(r["error_zh"]).format(prob=prob, file_name=file.name))
        JG.record_gate_event("gate5_media_guard", "exempted" if ex else "clean", rules_evaluated=ev,
                             rules_triggered=ex or None, near_misses=near or None, state_dir=state_dir)


class MediaUploader:
    def __init__(self, repo=None, run=subprocess.run, *, jev=None, host=None, project_api=None,
                 project=None, numeric_project_id=None, state_dir=None):
        self.run, self._pid, self.jev, self._state_dir = (
            run, numeric_project_id, (jev if jev is not None else JC.default_client()), state_dir
        )
        if host and project_api:
            self.host, self.project, self.project_api = host, project or "", project_api
            return
        _req(repo is not None, "origin", "Missing --repo or URL")
        res = run(["git", "-C", str(repo), "remote", "get-url", "origin"], capture_output=True, check=False)
        _req(res.returncode == 0, "origin", f"origin failed: {repo}")
        try:
            self.host, self.project = GP.parse_remote(res.stdout.decode().strip())
        except ValueError as exc:
            raise MediaUploadError("origin", str(exc)) from exc
        self.project_api = f"projects/{quote(self.project, safe='')}"

    def _glab(self, stage, method, ep, extra=(), timeout=180):
        res = GP.run_glab_api(["glab", "api", "--hostname", self.host, "-X", method, ep, *extra],
                              method=method, run=self.run, timeout=timeout, text=False)
        err = (res.stderr or res.stdout).decode(errors="replace").strip()[:260]
        _req(res.returncode == 0, stage, f"{method} {ep}: {err}")
        return res.stdout

    def _web_url(self, rel, hint=None):
        enc = "/" + _enc_rel(rel)
        hp = (urlparse(hint).path if hint.startswith(("http://", "https://")) else hint) if hint else ""
        if hp and (m := _PROJ_UPLOAD_RE.match(hp)):
            self._pid = int(m.group(1))
        if self._pid is None:
            with suppress(ValueError):
                meta = json.loads(self._glab("project", "GET", self.project_api, timeout=60).decode())
                if isinstance(meta, dict) and isinstance(pid := meta.get("id"), int) and pid > 0:
                    self._pid = pid
        if self._pid is not None:
            return f"https://{self.host}/-/project/{self._pid}{enc}"
        return f"https://{self.host}{hint if (hint and hint.startswith('/')) else f'/{self.project}{enc}'}"

    def create(self, file, alt, max_mb):
        res_p = file.expanduser().resolve()
        digest = sha256(validate_local_media(res_p, max_mb=max_mb))
        inspect_media_with_jev(res_p, alt=alt, jev=self.jev, state_dir=self._state_dir)
        with tempfile.TemporaryDirectory(prefix="hwf-upload-") as tmp:
            tgt = Path(tmp) / res_p.name if any(c in str(res_p) for c in (",", ";", "\n")) else res_p
            if tgt != res_p:
                shutil.copyfile(res_p, tgt)
            raw = self._glab("upload", "POST", f"{self.project_api}/uploads", [f"--form=file=@{tgt}"])
        try:
            meta = json.loads(raw.decode())
        except ValueError as exc:
            raise MediaUploadError("upload", f"Non-JSON: {raw[:200]!r}") from exc
        rel, lbl = extract_upload_path(str(meta.get("url") or "")), sanitize_alt(res_p.stem if alt is None else alt)
        ver = self.verify(rel, expected_sha256=digest, full_path=str(meta.get("full_path") or "") or None)
        return {**ver, "file_name": res_p.name, "alt": lbl, "markdown": f"![{lbl}]({rel})"}

    def verify(self, raw_url, expected_sha256=None, full_path=None):
        rel = extract_upload_path(raw_url)
        _req(raw := self._glab("readback", "GET", f"{self.project_api}/{_enc_rel(rel)}"), "readback", f"Empty: {rel}")
        digest = sha256(raw)
        _req(expected_sha256 is None or digest == expected_sha256, "readback", f"SHA-256 mismatch: {digest}")
        return {"ok": True, "url": rel, "web_url": self._web_url(rel, full_path or raw_url),
                "bytes": len(raw), "size_mb": round(len(raw) / (1024 * 1024), 2), "sha256": digest}


def main(argv=None, run=subprocess.run):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    c, k = sub.add_parser("create"), sub.add_parser("check")
    for fl in ("--repo", "--file"):
        c.add_argument(fl, required=True, type=Path)
        k.add_argument(fl, type=Path)
    for sp, fl, kw in ((c, "--alt", {}), (c, "--max-mb", {"type": float, "default": DEFAULT_MAX_MB}),
                       (k, "--url", {"action": "append", "default": []}), (k, "urls", {"nargs": "*"})):
        sp.add_argument(fl, **kw)
    a = p.parse_args(argv)

    def _run():
        if a.command == "create":
            return MediaUploader(a.repo, run=run).create(a.file, alt=a.alt, max_mb=a.max_mb)
        if not (urls := [*a.url, *a.urls]):
            p.error("check 需要至少提供一个 URL")
        exp = None
        if a.file is not None:
            _req(len(urls) == 1 and a.file.is_file(), "file", f"Invalid --file: {a.file}")
            exp = sha256(a.file.read_bytes())
        repo_up, items = (MediaUploader(a.repo, run=run) if a.repo else None), []
        for u in urls:
            up = (repo_up or (MediaUploader(run=run, host=t[0], project_api=t[1], numeric_project_id=t[2])
                              if (t := parse_upload_url_target(u)) else (repo_up := MediaUploader(Path("."), run=run))))
            items.append(up.verify(u, expected_sha256=exp))
        return items[0] if len(items) == 1 else {"ok": True, "count": len(items), "results": items}

    return run_stage_cli(_run, stage_error_cls=MediaUploadError)


if __name__ == "__main__":
    sys.exit(main())

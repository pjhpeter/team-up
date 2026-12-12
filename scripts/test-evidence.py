#!/usr/bin/env python3
"""先保存源码指纹与增量工作树快照再运行测试；不经 shell，保留真实退出码。"""

import argparse, json, os, shutil, subprocess, sys, tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hwf_core.io import iso_utc, sha256_bytes, sha256_file

EXIT_EVIDENCE_ERROR = 125
digest = sha256_file
git = lambda repo, *args: subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE)
manifest_digest = lambda m: sha256_bytes(
    json.dumps(m, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
)


def _req(cond, msg):
    if not cond:
        raise ValueError(msg)


def source_files(repo):
    _req(not any(e.startswith(b"160000 ") for e in git(repo, "ls-files", "--stage", "-z").split(b"\0")),
         "Submodules unsupported")
    raw = (*git(repo, "ls-files", "--cached", "--others", "--exclude-standard", "-z").split(b"\0"),
           *git(repo, "ls-tree", "-r", "--name-only", "-z", "HEAD").split(b"\0"))
    return sorted({os.fsdecode(p) for p in raw if p})


def scan_manifest(repo):
    out = {}
    for name in source_files(repo):
        p = repo / name
        if (not p.exists() and not p.is_symlink()) or (p.is_dir() and not p.is_symlink()):
            out[name] = {"kind": "deleted"}
            continue
        _req(not any(par.is_symlink() for par in p.parents if par != repo and repo in par.parents), f"Symlink: {name}")
        if p.is_symlink():
            out[name] = {"kind": "symlink", "target": os.readlink(p)}
        elif p.is_file():
            out[name] = {"kind": "file", "sha256": digest(p), "mode": p.stat().st_mode & 0o777}
        else:
            raise ValueError(f"Unsupported: {name}")
    return out


def dirty_files(repo, manifest):
    cmds = (("diff", "--name-only", "-z", "HEAD", "--"), ("diff", "--cached", "--name-only", "-z", "--"),
            ("ls-files", "--others", "--exclude-standard", "-z"))
    ch = {os.fsdecode(p) for c in cmds for p in git(repo, *c).split(b"\0") if p}
    return sorted(n for n in ch if n in manifest and manifest[n].get("kind") != "deleted")


def write_dirty_tar(repo, tar_path, names):
    with tarfile.open(tar_path, "w", dereference=False) as arc:
        for name in names:
            arc.add(repo / name, arcname=name, recursive=False)


def restore_snapshot(evidence, target, repo_override=None):
    ev, tgt = evidence.resolve(), target.resolve()
    _req(ev.is_dir(), f"Missing evidence: {ev}")
    _req(not tgt.exists() or (tgt.is_dir() and not any(tgt.iterdir())), "--to must be empty dir")
    tgt.mkdir(parents=True, mode=0o700, exist_ok=True)
    if (leg := ev / "source.tar").exists():
        subprocess.run(["tar", "-xf", str(leg), "-C", str(tgt)], check=True)
        return
    rec, mf = json.loads((ev / "run.json").read_text()), json.loads((ev / "source.json").read_text())
    _req(not rec.get("source_sha256") or manifest_digest(mf) == rec["source_sha256"], "source.json mismatch")
    repo, head = (repo_override or Path(rec["repo"])).resolve(), str(rec["head"])
    with subprocess.Popen(["git", "-C", str(repo), "archive", "--format=tar", head],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as gp:
        tr = subprocess.run(["tar", "-xf", "-", "-C", str(tgt)], stdin=gp.stdout, capture_output=True)
        if gp.stdout:
            gp.stdout.close()
        gerr = gp.stderr.read().decode(errors="replace") if gp.stderr else ""
        err = gerr.strip() or tr.stderr.decode(errors="replace").strip() or "tar failed"
        _req(gp.wait() == 0 and tr.returncode == 0, err)
    dtar, dnames = ev / "dirty.tar", []
    if dtar.exists():
        _req(not rec.get("dirty_sha256") or digest(dtar) == rec["dirty_sha256"], "dirty.tar mismatch")
        with tarfile.open(dtar, "r") as arc:
            dnames = [m.name for m in arc.getmembers()]
    for name in [*(n for n, m in mf.items() if m.get("kind") == "deleted"), *dnames]:
        if (v := tgt / name).is_symlink() or v.is_file():
            v.unlink()
        elif v.is_dir():
            shutil.rmtree(v)
    if dnames:
        subprocess.run(["tar", "-xf", str(dtar), "-C", str(tgt)], check=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for fl in ("--restore", "--to", "--repo", "--out"):
        p.add_argument(fl, type=Path)
    for fl, kw in (("--case", {}), ("--phase", {"choices": ("red", "green")}),
                   ("command", {"nargs": argparse.REMAINDER})):
        p.add_argument(fl, **kw)
    a = p.parse_args()
    if a.restore is not None:
        if a.to is None:
            p.error("--to required with --restore")
        try:
            restore_snapshot(a.restore, a.to, a.repo)
            print(json.dumps({"restored": str(a.to.resolve())}))
            return 0
        except (OSError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError) as err:
            print(f"Evidence restore error: {err}", file=sys.stderr)
            return EXIT_EVIDENCE_ERROR
    cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not all((a.repo, a.out, a.case, a.phase)) or not cmd:
        p.error("--repo, --out, --case, --phase and command required")
    rec = {"schema": 2, "case": a.case, "phase": a.phase, "command": cmd,
           "started_at": iso_utc(), "test_exit_code": None, "source_unchanged": False}
    out, created = a.out.resolve(), False
    try:
        repo = a.repo.resolve()
        top = Path(os.fsdecode(git(repo, "rev-parse", "--show-toplevel")).strip()).resolve()
        _req(repo == top, "--repo must be root")
        chk = ["git", "-C", str(repo), "check-ignore", "-q", f"{out}/"]
        _req(out != repo and not (repo in out.parents and subprocess.run(chk).returncode != 0),
             "Evidence inside repo must be gitignored")
        out.mkdir(parents=True, exist_ok=False, mode=0o700)
        head_of = lambda: git(repo, "rev-parse", "HEAD").decode().strip()
        created, head = True, head_of()
        rec.update(repo=str(repo), head=head)
        for fn, ga in (("status.z", ("status", "--porcelain=v1", "-z", "--untracked-files=all")),
                       ("staged.patch", ("diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv")),
                       ("unstaged.patch", ("diff", "--binary", "--no-ext-diff", "--no-textconv"))):
            (out / fn).write_bytes(git(repo, *ga))
        before = scan_manifest(repo)
        dirty = dirty_files(repo, before)
        write_dirty_tar(repo, out / "dirty.tar", dirty)
        rec.update(source_sha256=manifest_digest(before), dirty_sha256=digest(out / "dirty.tar"), dirty_count=len(dirty))
        (out / "source.json").write_text(json.dumps(before, ensure_ascii=True, indent=2) + "\n")
        _req(before == scan_manifest(repo) and head == head_of(), "Changed while capturing")
        with (out / "output.log").open("wb") as log:
            res = subprocess.run(cmd, cwd=repo, stdout=log, stderr=subprocess.STDOUT)
        after = scan_manifest(repo)
        ok = before == after and head == head_of()
        rec.update(test_exit_code=res.returncode, output_sha256=digest(out / "output.log"),
                   source_unchanged=ok, after_sha256=manifest_digest(after))
        _req(ok, "Source changed during test execution")
        code = res.returncode if res.returncode >= 0 else 128 - res.returncode
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as err:
        rec["error"], code = str(err), EXIT_EVIDENCE_ERROR
        print(f"Evidence error: {err}", file=sys.stderr)
    finally:
        if created:
            rec["finished_at"] = iso_utc()
            (out / "run.json").write_text(json.dumps(rec, ensure_ascii=True, indent=2) + "\n")
            print(json.dumps({"record": str(out / "run.json"), "test_exit_code": rec["test_exit_code"],
                              "source_unchanged": rec["source_unchanged"]}))
    return code


if __name__ == "__main__":
    sys.exit(main())

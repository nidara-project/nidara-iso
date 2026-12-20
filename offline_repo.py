#!/usr/bin/env python3
"""Stage signed packages, then replay each plan with only the staged databases."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from offline_plan import audit, plan, resolve

REPOS = ("core", "extra", "nidara")
NIDARA = "80B0AC8C36A43611A8619959B06B716279F755A9"


def verify(path, keys, repo):
    result = subprocess.run(
        ["gpg", "--homedir", str(keys), "--batch", "--no-auto-check-trustdb",
         "--no-autostart", "--status-fd=1", "--verify", str(path) + ".sig", str(path)],
        capture_output=True, text=True)
    records = [line.split() for line in result.stdout.splitlines() if line.startswith("[GNUPG:] ")]
    valid = [r for r in records if r[1] == "VALIDSIG"]
    trusted = any(r[1] in ("TRUST_FULLY", "TRUST_ULTIMATE") for r in records)
    if (result.returncode or len(valid) != 1 or not trusted
            or (repo == "nidara" and valid[0][-1] != NIDARA)):
        raise ValueError(f"untrusted signature for {path.name}: {result.stderr}")


def replay(root, manifest):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for sub in ("sync", "local", "empty"):
            (work / sub).mkdir()
        config = "[options]\nArchitecture = x86_64\nSigLevel = Required DatabaseOptional\n"
        for repo in REPOS:
            db = f"{repo}.db"
            shutil.copyfile(root / repo / db, work / "sync" / db)
            config += f"[{repo}]\nServer = {(root / repo).as_uri()}\n"
        (work / "pacman.conf").write_text(config)
        for case, info in manifest["variants"].items():
            actual = resolve(work, info["roots"])
            if actual != {name: manifest["packages"][name] for name in info["packages"]}:
                raise ValueError(f"local resolution changed for {case}")
            print(f"{case}: matched {len(actual)} packages", flush=True)


def stage(root, manifest, caches, keys):
    groups = {repo: {} for repo in REPOS}
    for name, info in manifest["packages"].items():
        groups[info["repo"]][name] = info
    for repo, packages in groups.items():
        dest = root / repo
        dest.mkdir()
        for info in packages.values():
            filename = info["filename"]
            for cache in caches:
                if (cache / filename).is_file() and (cache / (filename + ".sig")).is_file():
                    subprocess.run(["cp", "--reflink=auto", "--", cache / filename,
                                    cache / (filename + ".sig"), dest], check=True)
                    break
            else:
                raise ValueError(f"missing package or signature: {filename}")
        errors = audit(packages, dest)
        if errors:
            raise ValueError(f"package integrity: {errors}")
        paths = sorted(dest / info["filename"] for info in packages.values())
        for path in paths:
            verify(path, keys, repo)
        print(f"{repo}: verified {len(paths)} packages, building index", flush=True)
        subprocess.run(["repo-add", "--include-sigs", dest / f"{repo}.db.tar.gz", *paths],
                       check=True, stdout=subprocess.DEVNULL)
    replay(root, manifest)
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--cache", type=Path, action="append")
    mode.add_argument("--verify", action="store_true", help="recheck existing output without host sync databases")
    parser.add_argument("--sync", type=Path, default=Path("/var/lib/pacman/sync"))
    args = parser.parse_args()
    output = args.destination.absolute()
    if not args.verify and (output.exists() or output.is_symlink()):
        parser.error("choose a new destination")
    with tempfile.TemporaryDirectory() as temp:
        keys = Path(temp)
        for filename in ("pubring.gpg", "trustdb.gpg"):
            shutil.copyfile(Path("/etc/pacman.d/gnupg") / filename, keys / filename)
        if args.verify:
            manifest = json.loads((output / "manifest.json").read_text())
            for repo in REPOS:
                packages = {n: p for n, p in manifest["packages"].items() if p["repo"] == repo}
                problems = audit(packages, output / repo)
                if problems:
                    raise ValueError(f"{repo}: {problems}")
                for info in packages.values():
                    verify(output / repo / info["filename"], keys, repo)
            replay(output, manifest)
            return
        manifest = plan(args.sync)
        with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
            root = Path(tmp) / "offline"
            root.mkdir()
            stage(root, manifest, args.cache, keys)
            root.rename(output)


if __name__ == "__main__":
    main()

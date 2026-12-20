#!/usr/bin/env python3
"""Resolve offline target variants against local sync databases without installing anything."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

PROFILE = Path(__file__).resolve().parent / "profile"
BASE = PROFILE / "airootfs/usr/share/nidara-installer/base.json"
# archinstall 4.5, guided + Minimal, systemd-boot, NM and zram. Include
# alternatives chosen by hardware, filesystem, console and accessibility.
COMMON = """base sudo linux-firmware mkinitcpio intel-ucode amd-ucode
btrfs-progs e2fsprogs dosfstools xfsprogs f2fs-tools efibootmgr
networkmanager wpa_supplicant zram-generator brltty espeakup alsa-utils terminus-font""".split()
DESKTOP_PACKAGES = ["nidara-desktop", "nidara-apps", "nidara-system", "yay", "base-devel"]
DRIVERS = {
    "linux": ["nvidia-open"],
    "linux-lts": ["nvidia-open-lts"],
    "linux-zen": ["nvidia-open-dkms", "dkms", "linux-zen-headers"],
}


def variants(config):
    if (config["version"], config["kernels"], config["profile_config"]["profile"]["main"],
        config["network_config"]["type"], config["bootloader_config"]["bootloader"],
        config["swap"]["enabled"]) != ("4.5", ["linux"], "Minimal", "nm", "Systemd-boot", True):
        raise ValueError("review offline roots for the changed archinstall profile")
    # Keep target roots aligned with the two package transactions in base.json.
    transactions = []
    for command in config["custom_commands"]:
        if re.search(r"(?:^|;\s*)pacman\s+-S", command):
            match = re.search(r"(?:^|;\s*)pacman -Sy? --noconfirm (?:--overwrite /[^ ;]+ )*([^;]+)", command)
            if not match or command.count("pacman -S") != 1:
                raise ValueError("unrecognised target package transaction")
            transactions.append(match[1].split())
    if transactions != [DESKTOP_PACKAGES, ["nidara-release"]]:
        raise ValueError("online and offline package transactions differ")
    product = DESKTOP_PACKAGES + ["nidara-release"]
    if not all(re.fullmatch(r"[a-z0-9][a-z0-9@._+-]*", name) for name in product + config["packages"]):
        raise ValueError("unexpected package argument")
    for kernel, drivers in DRIVERS.items():
        roots = COMMON + product + config["packages"] + [kernel]
        yield kernel, roots
        yield kernel + "+nvidia", roots + drivers + ["nvidia-utils", "egl-wayland", "libva-nvidia-driver"]


def resolve(work, roots):
    # Pacman reports remaining download bytes for %s. Both local DB and cache
    # must be empty, even when the build host already runs Nidara.
    cmd = ["pacman", "--config", str(work / "pacman.conf"), "--dbpath", str(work),
           "--cachedir", str(work / "empty"), "-Sp", "--noconfirm",
           "--print-format", "%r\t%n\t%v\t%f\t%s\t%h", *roots]
    result = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, text=True)
    packages = {}
    for line in result.stdout.splitlines():
        repo, name, version, filename, size, digest = line.split("\t")
        if (repo not in ("core", "extra", "nidara") or Path(filename).name != filename
                or not re.fullmatch("[a-f0-9]{64}", digest) or int(size) <= 0):
            raise ValueError(f"invalid metadata for {name}")
        packages[name] = dict(repo=repo, version=version, filename=filename,
                              bytes=int(size), sha256=digest)
    if not set(roots) <= packages.keys() or "nidara-installer" in packages:
        raise ValueError("incomplete resolution or live installer in target")
    return packages


def plan(sync):
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        for sub in ("sync", "local", "empty"):
            (work / sub).mkdir()
        for repo in ("core", "extra", "nidara"):
            for suffix in (".db", ".db.sig"):
                src = sync / (repo + suffix)
                if suffix == ".db" or src.exists():
                    shutil.copyfile(src, work / "sync" / src.name)
        (work / "pacman.conf").write_text(
            "[options]\nArchitecture = x86_64\nSigLevel = Required DatabaseOptional\n"
            "[core]\n[extra]\n[nidara]\n")
        packages, cases = {}, {}
        for case, roots in variants(json.loads(BASE.read_text())):
            selected = resolve(work, roots)
            for name, info in selected.items():
                if packages.setdefault(name, info) != info:
                    raise ValueError(f"inconsistent package across variants: {name}")
            cases[case] = dict(roots=roots, packages=sorted(selected),
                               bytes=sum(p["bytes"] for p in selected.values()))
    return dict(variants=cases, packages=packages)


def audit(packages, cache):
    problems = {}
    for name, info in packages.items():
        path = cache / info["filename"]
        if not path.is_file():
            problems[name] = "missing"
        elif path.stat().st_size != info["bytes"]:
            problems[name] = "size"
        else:
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != info["sha256"]:
                    problems[name] = "sha256"
    return problems


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sync", type=Path, default=Path("/var/lib/pacman/sync"))
    parser.add_argument("--check-cache", type=Path, metavar="DIR")
    args = parser.parse_args()
    result = plan(args.sync)
    packages = result["packages"]
    for case, info in result["variants"].items():
        print(case, len(info["packages"]), info["bytes"], file=sys.stderr)
    print("union", len(packages), sum(p["bytes"] for p in packages.values()), file=sys.stderr)
    json.dump(result, sys.stdout, indent=2, sort_keys=True)
    print()
    if args.check_cache:
        problems = audit(packages, args.check_cache)
        for name, reason in sorted(problems.items()):
            print(reason, packages[name]["filename"], file=sys.stderr)
        print(f"{len(problems)} unavailable or invalid", file=sys.stderr)
        return 2 if problems else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())

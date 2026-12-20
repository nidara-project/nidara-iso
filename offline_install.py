#!/usr/bin/env python3
"""Live-only entry point. archinstall remains the sole owner of partitioning."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from offline_plan import DRIVERS
from offline_repo import replay, NIDARA, REPOS

HERE = Path(__file__).resolve().parent
MEDIA = Path("/run/archiso/bootmnt/nidara")
TARGET = Path("/mnt")
KEY = Path("/usr/local/share/nidara-live/nidara-repo.gpg")
CONF = Path("/etc/pacman.conf")
FLAGS = ["--silent", "--offline", "--skip-ntp", "--skip-wkd"]


def local_config():
    return ("[options]\nArchitecture = auto\nSigLevel = Required DatabaseOptional\n"
            "ParallelDownloads = 5\n" + "".join(
                f"[{repo}]\nServer = {MEDIA.as_uri()}/{repo}\n" for repo in REPOS))


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_config(config, manifest, base):
    kernels = config.get("kernels", [])
    extras = config.get("packages", [])
    if len(kernels) != 1 or config.get("custom_commands") or any(config["mirror_config"].values()):
        raise ValueError("unexpected kernel, command or mirror in offline plan")
    case = kernels[0] + ("+nvidia" if "nvidia-utils" in extras else "")
    for key in ("version", "script", "bootloader_config", "network_config", "swap"):
        if config.get(key) != base[key]:
            raise ValueError(f"offline profile mismatch: {key}")
    expected = set(base["packages"])
    if case.endswith("+nvidia"):
        expected.update(DRIVERS.get(kernels[0], []))
        expected.update(["nvidia-utils", "egl-wayland", "libva-nvidia-driver"])
    if (case not in manifest["variants"] or set(extras) != expected
            or not expected <= set(manifest["variants"][case]["roots"])):
        raise ValueError(f"unsupported offline selection: {case}")
    if not config.get("disk_config"):
        raise ValueError("missing disk plan")


def preflight(root, config, checks, base):
    # The checksum list lives inside airootfs, separate from the ISO payload.
    # This catches unreadable media, including an index or detached signature,
    # before the installer releases a previous target or invokes archinstall.
    for name, expected in checks.items():
        if digest(root / name) != expected:
            raise ValueError(f"damaged offline medium: {name}")
    manifest = json.loads((root / "manifest.json").read_text())
    validate_config(config, manifest, base)
    replay(root, manifest)


def mounted_target():
    # Path.is_mount can miss a Btrfs subvolume on the same filesystem.
    return subprocess.run(["mountpoint", "-q", str(TARGET)]).returncode == 0


def finish(username):
    if not mounted_target():
        raise ValueError("missing target mount")
    if not (TARGET / "etc/arch-release").exists():
        raise ValueError("archinstall did not leave the target mounted")
    # pacstrap reads the medium from the live mount namespace. arch-chroot -S
    # has a private /run and cannot see /run/archiso/bootmnt.
    chroot = ["arch-chroot", str(TARGET)]
    subprocess.run([*chroot, "pacman-key", "--add", "-"], input=KEY.read_bytes(), check=True)
    subprocess.run([*chroot, "pacman-key", "--lsign-key", NIDARA], check=True)
    strap = ["pacstrap", "-K", "-M", "-C", str(CONF), str(TARGET)]
    with (TARGET / "var/log/nidara-install-commands.log").open("a") as log:
        def logged(cmd):
            print(">>", " ".join(cmd), flush=True)
            subprocess.run(cmd, check=True, stdout=log, stderr=subprocess.STDOUT)
        logged([*strap, "nidara-desktop", "nidara-apps", "nidara-system"])
        logged([*strap, "nidara-release", "--overwrite", "/etc/os-release",
                "--overwrite", "/etc/pacman.d/nidara-mirrorlist"])
        if not (TARGET / "etc/pacman.d/nidara-mirrorlist").is_file():
            raise ValueError("nidara-release did not install its mirrorlist")
        shutil.copyfile(HERE / "online.conf", TARGET / "etc/pacman.conf")
        # Never leave the partial ISO indexes as the installed sync databases.
        for repo in REPOS:
            for suffix in (".db", ".db.sig"):
                (TARGET / "var/lib/pacman/sync" / (repo + suffix)).unlink(missing_ok=True)
        logged([*chroot, "env", f"SUDO_USER={username}", "nidara-setup"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--creds", type=Path, required=True)
    parser.add_argument("--silent", action="store_true", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if not Path("/run/archiso").is_dir() or not MEDIA.is_dir() or CONF.read_text() != local_config():
        raise ValueError("offline medium or pacman configuration missing")
    if os.geteuid() != 0:
        raise ValueError("the live installer must run this helper as root")
    config = json.loads(args.config.read_text())
    username = json.loads(args.creds.read_text())["users"][0]["username"]
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", username):
        raise ValueError("invalid account")
    cmd = ["archinstall", "--config", str(args.config), "--creds", str(args.creds), *FLAGS]
    base = json.loads((HERE.parent / "base.json").read_text())
    # The GUI checks before releasing stale mounts. Consume that result once,
    # for the same config and user. A direct invocation must check as well.
    receipt = Path("/run/nidara-offline-checked")
    stamp = digest(args.config) + ":" + username + ":" + digest(HERE / "checks.json")
    if args.dry_run:
        subprocess.run([*cmd, "--dry-run"], check=True)
        return
    checked = receipt.exists() and receipt.read_text() == stamp
    receipt.unlink(missing_ok=True)
    if args.check or not checked:
        preflight(MEDIA, config, json.loads((HERE / "checks.json").read_text()), base)
        subprocess.run(["pacman-key", "--list-keys", NIDARA], check=True)
        subprocess.run([*cmd, "--dry-run"], check=True)
    if args.check:
        receipt.write_text(stamp)
        return
    if mounted_target():
        raise ValueError("previous installation still mounted")
    if digest(MEDIA / "manifest.json") != json.loads((HERE / "checks.json").read_text())["manifest.json"]:
        raise ValueError("the offline repository changed after preflight")
    validate_config(config, json.loads((MEDIA / "manifest.json").read_text()), base)
    subprocess.run(cmd, check=True)
    finish(username)


if __name__ == "__main__":
    main()

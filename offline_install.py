"""What an offline installation checks before it and does after archinstall; install.py runs it."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess

from offline_plan import DESKTOP_PACKAGES, DRIVERS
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
        logged([*strap, *DESKTOP_PACKAGES])
        # With another root, pacman compares these against package paths: no leading slash.
        logged([*strap, "nidara-release", "--overwrite", "etc/os-release",
                "--overwrite", "etc/pacman.d/nidara-mirrorlist"])
        if not (TARGET / "etc/pacman.d/nidara-mirrorlist").is_file():
            raise ValueError("nidara-release did not install its mirrorlist")
        shutil.copyfile(HERE / "online.conf", TARGET / "etc/pacman.conf")
        # Never leave the partial ISO indexes as the installed sync databases.
        for repo in REPOS:
            for suffix in (".db", ".db.sig"):
                (TARGET / "var/lib/pacman/sync" / (repo + suffix)).unlink(missing_ok=True)
        logged([*chroot, "env", f"SUDO_USER={username}", "nidara-setup"])

"""Generate an archiso profile and an uncompressed ISO payload for build.sh -O."""
import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

from offline_install import digest, local_config
from offline_plan import BASE, variants
from offline_repo import REPOS

HERE = Path(__file__).resolve().parent


def prepare(source, work):
    manifest = json.loads((source / "manifest.json").read_text())
    cases = {k: v["roots"] for k, v in manifest["variants"].items()}
    if cases != dict(variants(json.loads(BASE.read_text()))):
        raise ValueError("the repository does not match the current installer profile")
    profile = work / "offline-profile"
    payload = work / "iso/nidara"
    if profile.exists() or payload.exists():
        raise ValueError("use a fresh work directory for the offline image")
    shutil.copytree(HERE / "profile", profile, symlinks=True)
    # archiso's automatic copy-to-RAM can unmount the USB before login.
    entries = [profile / "syslinux/archiso_sys-linux.cfg",
               *(profile / "efiboot/loader/entries").glob("*.conf")]
    for entry in entries:
        text = entry.read_text()
        if "archisosearchuuid=" not in text or "copytoram=" in text:
            raise ValueError(f"review offline boot options in {entry}")
        entry.write_text(text.replace("archisosearchuuid=", "copytoram=n archisosearchuuid="))

    payload.mkdir(parents=True)
    checks = {}
    for repo in REPOS:
        (payload / repo).mkdir()
        for suffix in (".db", ".files"):
            # Avoid depending on symlink support on ISO9660.
            name = f"{repo}/{repo}{suffix}"
            shutil.copyfile(source / name, payload / name)
            checks[name] = digest(payload / name)
    for info in manifest["packages"].values():
        repo, filename = info["repo"], info["filename"]
        if repo not in REPOS or Path(filename).name != filename:
            raise ValueError("invalid package path")
        for suffix in ("", ".sig"):
            name = f"{repo}/{filename}{suffix}"
            subprocess.run(["cp", "--reflink=auto", "--", source / name, payload / name], check=True)
            checks[name] = digest(payload / name) if suffix else info["sha256"]
    shutil.copyfile(source / "manifest.json", payload / "manifest.json")
    checks["manifest.json"] = digest(payload / "manifest.json")
    live = profile / "airootfs"
    helper = live / "usr/share/nidara-installer/offline"
    helper.mkdir()
    for module in ("offline_install.py", "offline_plan.py", "offline_repo.py", "qemu_install.py"):
        shutil.copyfile(HERE / module, helper / module)
    (helper / "checks.json").write_text(json.dumps(checks, sort_keys=True))
    conf = live / "etc/pacman.conf"
    normal = conf.read_text()
    multilib = "[multilib]\nInclude = /etc/pacman.d/mirrorlist"
    normal = normal.replace("#[multilib]\n#Include = /etc/pacman.d/mirrorlist", multilib)
    if multilib not in normal or "file:///run/archiso" in normal:
        raise ValueError("invalid update sources")
    (helper / "online.conf").write_text(normal)
    conf.write_text(local_config())


def check_native(live, bundle):
    # LLVM can inline the argument comparison as several shorter constants.
    # Check the switch in the launcher and the live-only paths in the ELF.
    api = live / "usr/share/nidara-installer/qemu-v1.sha256"
    desktop = live / "usr/share/applications/nidara-installer.desktop"
    if (api.read_text().strip() != hashlib.sha256(bundle).hexdigest()
            or b"/usr/share/nidara-installer/offline/qemu_install.py" not in bundle
            or b"/run/archiso/bootmnt/nidara/manifest.json" not in bundle
            or "Exec=nidara-installer --qemu-offline" not in desktop.read_text().splitlines()
            or (live / "usr/share/nidara-installer/offline/qemu_install.py").read_bytes()
            != (HERE / "qemu_install.py").read_bytes()):
        raise ValueError("the native installer does not match the offline QEMU interface")


def check_live(live):
    if (live / "etc/pacman.conf").read_text() != local_config():
        raise ValueError("the live pacman configuration changed during the build")
    bundle = (live / "usr/bin/nidara-installer").read_bytes()
    if bundle.startswith(b"\x7fELF"):
        check_native(live, bundle)
    else:
        js = base64.b64decode(bundle.split(b"<<'NIDARA_BUNDLE_EOF'\n", 1)[1].split(b"\nNIDARA_BUNDLE_EOF", 1)[0])
        if b"/usr/share/nidara-installer/offline/offline_install.py" not in js:
            raise ValueError("this installer cannot use the offline image; supply the matching installer with -L")
    for package in ("nidara-desktop", "nidara-kit"):
        info = json.loads((live.parents[1] / "iso/nidara/manifest.json").read_text())["packages"][package]
        if not (live / "var/lib/pacman/local" / f"{package}-{info['version']}").is_dir():
            raise ValueError(f"live and target {package} versions differ")


def check_iso(live, image):
    expected = json.loads((live / "usr/share/nidara-installer/offline/checks.json").read_text())
    listing = subprocess.check_output(["bsdtar", "-tf", image], text=True)
    names = {name.removeprefix("./") for name in listing.splitlines()}
    missing = [name for name in expected if f"nidara/{name}" not in names]
    if missing:
        raise ValueError(f"{len(missing)} files absent from ISO, first: {missing[0]}")
    data = subprocess.check_output(["bsdtar", "-xOf", image, "nidara/manifest.json"])
    if hashlib.sha256(data).hexdigest() != expected["manifest.json"]:
        raise ValueError("offline manifest mismatch in ISO")


if __name__ == "__main__":
    if sys.argv[1] == "--check-live":
        check_live(Path(sys.argv[2]))
        if len(sys.argv) < 4:
            raise ValueError("no offline ISO produced")
        for image in sys.argv[3:]:
            check_iso(Path(sys.argv[2]), image)
    else:
        prepare(Path(sys.argv[1]), Path(sys.argv[2]))

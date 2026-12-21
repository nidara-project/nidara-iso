"""Non-booting ISO9660 integration test, with no mounts, installer or root."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from offline_install import preflight
from offline_plan import BASE
from prepare_offline import prepare, check_iso, check_live


def check(source, installer):
    with tempfile.TemporaryDirectory(dir=source.parent) as tmp:
        work = Path(tmp).resolve()
        prepare(source, work)
        live = work / "x86_64/airootfs"
        live.parent.mkdir()
        (work / "offline-profile/airootfs").rename(live)
        subprocess.run(["bsdtar", "-xf", installer, "-C", live, "usr/bin/nidara-installer"], check=True)
        if (live / "usr/bin/nidara-installer").read_bytes().startswith(b"\x7fELF"):
            subprocess.run(["bsdtar", "-xf", installer, "-C", live,
                            "usr/share/nidara-installer/qemu-v1.sha256",
                            "usr/share/applications/nidara-installer.desktop"], check=True)
        manifest = json.loads((source / "manifest.json").read_text())
        # Only the version directories are needed to exercise the live gate.
        for name in ("nidara-desktop", "nidara-kit"):
            version = manifest["packages"][name]["version"]
            (live / "var/lib/pacman/local" / f"{name}-{version}").mkdir(parents=True)
        check_live(live)
        image = work / "payload.iso"
        subprocess.run(["xorriso", "-no_rc", "-report_about", "SORRY", "-as", "mkisofs",
                        "-iso-level", "3", "-joliet", "-joliet-long", "-rational-rock",
                        "-output", image, work / "iso"], check=True)
        check_iso(live, image)
        media = work / "read-back"
        subprocess.run(["xorriso", "-no_rc", "-report_about", "SORRY", "-osirrox", "on",
                        "-indev", image, "-extract", "/nidara", media], check=True)
        base = json.loads(BASE.read_text())
        config = dict(base, custom_commands=[], disk_config={"config_type": "manual_partitioning"})
        checks = json.loads((live / "usr/share/nidara-installer/offline/checks.json").read_text())
        preflight(media, config, checks, base)
        print(f"ISO9660 read-back: {len(checks)} digests OK, {image.stat().st_size} bytes")


if __name__ == "__main__":
    check(Path(sys.argv[1]), Path(sys.argv[2]))

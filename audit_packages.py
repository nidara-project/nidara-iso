"""Measure choices against the current local pacman snapshot without installing."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from offline_plan import BASE, PROFILE, resolve, variants
from offline_install import local_config
from offline_repo import REPOS


def main():
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for directory in ("sync", "local", "empty"):
            (work / directory).mkdir()
        for repo in REPOS:
            for suffix in (".db", ".db.sig"):
                src = Path("/var/lib/pacman/sync") / (repo + suffix)
                if src.exists():
                    shutil.copyfile(src, work / "sync" / src.name)
        conf = work / "pacman.conf"
        conf.write_text(local_config())
        roots = dict(variants(json.loads(BASE.read_text())))["linux"]
        target = resolve(work, roots)
        live_roots = [line.split("#")[0].strip() for line in
                      (PROFILE / "packages.x86_64").read_text().splitlines()]
        cmd = ["pacman", "--config", str(conf), "--dbpath", str(work), "--cachedir",
               str(work / "empty"), "-Sp", "--noconfirm", "--print-format", "%n",
               *filter(bool, live_roots)]
        live = set(subprocess.check_output(cmd, text=True).splitlines())
        print("Linux coverage set:", len(target), "Live:", len(live))
        print("Live only:", " ".join(sorted(live - target.keys())))
        print("Target only:", " ".join(sorted(target.keys() - live)))
        print("Incremental compressed MiB per independent choice")
        for extra in ("sof-firmware", "wireless-regdb", "vulkan-intel", "vulkan-radeon",
                      "intel-media-driver", "linux-firmware-marvell", "modemmanager",
                      "exfatprogs", "ntfs-3g", "fcitx5-chinese-addons"):
            choice = resolve(work, [*roots, extra])
            added = choice.keys() - target.keys()
            size = sum(choice[n]["bytes"] for n in added)
            print(f"{extra:26} {size / 2**20:7.2f}  {' '.join(sorted(added))}")


if __name__ == "__main__":
    main()

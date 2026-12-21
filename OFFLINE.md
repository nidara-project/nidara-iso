# The offline image

The image carries every package of the installed machine, and Nidara's installer (`apps/installer`
in the desktop repository) installs from it with no network. A build with `-O` requires the
matching installer. Building the image itself still needs the distribution mirrors. The
installer stays out of the target.
Run these commands as an ordinary user on x86_64 Arch with Python 3.11+, pacman,
repo-add, GnuPG and an initialized pacman keyring that already trusts Nidara.

Use a separate scratch directory. The ISO builder can delete its own work directory.
Start with locally synchronized core, extra and nidara databases from one build.
The planner never refreshes them or uses the host's installed packages.

```sh
mkdir -p out/experiment
python3 -B offline_plan.py --check-cache /var/cache/pacman/pkg > out/experiment/plan.json
```

Exit 2 lists missing or mismatched archives on stderr. The plan contains the
exact filename, source repository, byte count and SHA-256 for each archive.
Supply missing archives and their detached .sig siblings in another cache
from the same repositories as profile/pacman.conf. If a mirror has rolled past
a version, resolve a fresh consistent snapshot. Never substitute filenames.
The staging command resolves again against the current databases.

```sh
python3 -B offline_repo.py out/experiment/offline --cache /var/cache/pacman/pkg --cache out/experiment/downloads
python3 -B offline_repo.py --verify out/experiment/offline --sync /nonexistent
python3 -B -m unittest -v test_offline
```

Staging copies files with reflinks when available, checks hashes and detached
signatures using a temporary copy of the public pacman keyring and trust database,
and checks the Nidara signing fingerprint. It creates three repo-add indexes
with embedded signatures. It publishes the directory locally only after pacman
resolves every variant against just those indexes from an empty installed DB.
Verification repeats the file checks and compares all six resolutions with the
saved manifest. Run it on trusted build output. The manifest and repository
databases are unsigned and do not authenticate the medium.

## Scope of the test

The roots model archinstall 4.5 Minimal with systemd-boot, NetworkManager and
zram. They include alternative CPU, filesystem and accessibility packages for
coverage. Each kernel is resolved separately with and without its NVIDIA packages
from the desktop installer. The union is what travels on the medium. Never pass
the entire union as an install list. Review these roots when archinstall or the
installer changes. A combined resolution does not exercise pacstrap's successive
transactions, downloads, hooks or hardware detection.

## Build and check an offline test image

Use a fresh work directory outside the repository of packages. Keep the local
installer package alone in its own directory. The desktop repository's
`scripts/dev/build-installer-pkg.sh` builds it. Once a release carries the
installer with `live.sha256`, omit `-L`. The published 0.14.1 does not.

```sh
python3 -B audit_packages.py
python3 -B check_offline_image.py out/experiment/offline out/offline-installer/*.pkg.tar.zst
sudo ./build.sh -O out/experiment/offline -L out/offline-installer -w "$PWD/work-offline" -o "$PWD/out/test-images"
```

The Python test creates a temporary data ISO, extracts the repository, checks
every digest and replays all variants. It checks the actual installer bundle
and uses fixture version directories. It never boots or invokes an installer.
The build checks real live versions, the offline entry point, file list and
manifest in the resulting image. Keep the USB attached throughout installation.
Offline entries disable automatic copy-to-RAM so archiso leaves bootmnt mounted.

## What the helper does

`install.py` travels as `/usr/share/nidara-installer/offline/install.py` and is started by the
installer through sudo with one JSON request on stdin. Before writing it checks the medium, the
request against `base.json`, the packages, and that the disk is still exactly the one the person
saw (path, identity, size and every partition). It releases what a failed attempt left mounted,
runs archinstall's offline dry run and then the real one. Archinstall owns partitioning, users,
encryption, the kernel and the boot loader. The product packages go in with pacstrap from
the live namespace, because the private /run in arch-chroot -S cannot see the USB. Then it imports the
Nidara key, restores the online sources, enables Arch's two worldwide mirrors, drops the partial
indexes, runs `nidara-setup` and finishes the boot entry. The full log is
`/var/log/nidara-installer.log`, on the live system and on the installed one.

## Package decisions

`profile/packages.x86_64` controls the live environment. Keep the installer
and recovery tools there. `base.json` packages are extra target roots. The
desktop, apps, system and release packages own their dependencies. Change
those recipes for universal requirements that must reach already installed
machines. Update the hardware selection in both the frontend and planner for
conditional packages. Both install modes explicitly request `yay` and
`base-devel` on new machines. They become removable with `nidara-system`
12, which drops the hard dependencies. Keep the two pacman transactions in
`base.json` aligned with the offline helper. The planner checks both lists.
Regenerate the plan and the repository after changes.

`audit_packages.py` compares the live closure and Linux coverage set, then
estimates individual additions on the current snapshot. Shared dependencies
count once in a combined plan. The measurements do not establish device support.

## Test the image in QEMU

Run QEMU as an ordinary user with edk2-ovmf and a fresh VM directory.

```sh
./qemu-offline.sh install /path/to/nidara.iso ./guest-01
./qemu-offline.sh boot ./guest-01
```

The guest has no network, its own firmware variables and a new 32 GiB drive; no physical drive
and no host folder. Launch the installer from the live desktop. After success, power off and start
without the medium. Verify boot, the disk passphrase when encrypted, login, keyboard, time zone,
the desktop, `yay` and `base-devel`, and that pacman uses the online repositories. Run
`install` with a disk that already has other partitions to check that they are byte for byte the
same afterwards.

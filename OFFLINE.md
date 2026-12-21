# Offline target repository experiment (#20)

This prepares the packages for the installed machine. The default ISO still installs over the network. A build with
`-O` requires the matching offline-aware installer. Building the live image
still needs the distribution mirrors. The live-only installer stays out of the target.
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
`scripts/dev/build-installer-pkg.sh` builds it. With an already released
offline-aware installer, omit `-L`. The current published 0.14.1 installer
does not understand the offline profile.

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

The live pacman configuration has three file servers. The installer skips GeoIP,
mirror ranking and network availability checks. Before releasing a previous
target it verifies the payload and runs archinstall's offline dry run. The real
invocation skips NTP and WKD waits. Archinstall still owns partitioning, users,
the kernel and bootloader. The helper uses pacstrap from the live namespace
for the two product transactions because the private /run in arch-chroot -S
cannot see the USB. It imports the existing Nidara key into the target,
restores online sources including multilib, drops the partial indexes and
runs nidara-setup. Use a full update after connecting the installed machine.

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

## Rust installer in a disposable QEMU guest

Use the matching desktop branch and this ISO branch. The ordinary Rust build
excludes installation. For UI review use the default build with `--dry-run` and
dummy credentials. Never install the QEMU package on the host. Its desktop
entry requests real execution only inside the marked VM. Setting
`NIDARA_INSTALLER_DRY_RUN=1` forces preview even there.

With sibling checkouts installer-rust and iso-offline, run the first command
from installer-rust. Use a new package directory each time. Rebuild when the installer
changes, even if its package version stays the same. In particular, a package
that plans a 512 MiB ESP is incompatible with the 1 GiB ESP required by the
helper. Stage the offline repository above.

```sh
scripts/dev/build-qemu-installer.sh ../iso-offline/out/qemu-rust
cd ../iso-offline
python3 -B -m unittest test_offline test_qemu
python3 -B check_offline_image.py out/experiment/offline out/qemu-rust/*.pkg.tar.zst
```

The check creates a data image only. It checks the package digest, launcher,
live paths and helper, without running the binary. The compiler may split
the option string in optimized builds. The check cannot verify disk geometry.
Confirm a 1 GiB FAT32 partition mounted at /boot for systemd-boot and a
31,742 MiB root partition on the 32 GiB test drive in the guest.

Build the bootable ISO **only in an
isolated Arch builder** with ample free storage, trusted keyring and mirrors.
The build deletes its scratch directory and runs archinstall validation in
the live root. Reserve a fresh disposable work path.

```sh
sudo ./build.sh -O out/experiment/offline -L out/qemu-rust -w "$PWD/work/qemu-offline" -o "$PWD/out/qemu-images"
```

Run QEMU as an ordinary user with edk2-ovmf and a fresh VM directory.
Replace the image path with the resulting ISO.

```sh
./qemu-offline.sh install /path/to/nidara.iso ./guest-01
```

The guest has no NIC, a dedicated OVMF variable store and a new 32 GiB
qcow2 drive. Launch the installer from the live desktop. Check that the
selected drive is /dev/vda, confirm only in the guest and record phase times.
The privileged helper requires UEFI, the VM marker, the offline CD on /dev/sr0,
an empty target with serial NIDARA-QEMU-TEST and matching disk identity.
It validates the repository, runs archinstall in dry-run mode, rechecks the
guest and disk, then invokes offline installation. Use a new directory after
a failed write. After success power off the guest and start without the CD.

```sh
./qemu-offline.sh boot ./guest-01
```

Verify boot, login, keyboard, timezone, desktop, yay and base-devel, and that
pacman uses normal repositories without requiring the CD. Repeat on a fresh
disk for the other filesystem. Never attach physical drives or host shares.

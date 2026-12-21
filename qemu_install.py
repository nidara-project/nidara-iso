#!/usr/bin/python3
"""Private live ISO entry point for the Rust installer and a disposable QEMU guest."""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
INSTALLED = Path("/usr/share/nidara-installer/offline")
if __name__ == "__main__":
    if HERE != INSTALLED or not sys.flags.isolated or os.geteuid() != 0:
        raise SystemExit(1)
    sys.path.insert(0, str(INSTALLED))

import offline_install as live

DEVICE = "/dev/vda"
SERIAL = "NIDARA-QEMU-TEST"
SIZE = 32 * 1024**3
# The EFI partition at /boot, as the desktop installer creates it: systemd-boot keeps every
# kernel there, and no update can grow it.
ESP_MIB = 1024


def require(ok):
    if not ok:
        raise ValueError("offline VM check failed")


def query(*args):
    result = subprocess.run(args, capture_output=True, check=True, text=True, timeout=10)
    require(not result.stderr)
    return result.stdout.strip()


def check_guest():
    require(HERE == INSTALLED and os.geteuid() == 0 and not os.getenv("NIDARA_INSTALLER_DRY_RUN"))
    require(Path("/sys/firmware/efi").is_dir())
    require(Path("/sys/class/dmi/id/product_name").read_text().strip() == "NidaraOfflineTest")
    require(query("systemd-detect-virt", "--vm") in ("qemu", "kvm"))
    require(query("findmnt", "-rn", "-o", "SOURCE", "--mountpoint", "/run/archiso/bootmnt") == "/dev/sr0")
    require(live.CONF.read_text() == live.local_config() and live.MEDIA.is_dir())
    require(not live.mounted_target() and Path("/mnt").resolve() == Path("/mnt"))
    require(not any(Path("/mnt").iterdir()))


def check_disk(identity):
    require(Path("/sys/block/vda/device/driver").resolve().name == "virtio_blk")
    data = json.loads(query("lsblk", "--json", "--bytes", "--tree", "-o",
                            "NAME,TYPE,DISK-SEQ,WWN,SERIAL,SIZE,LOG-SEC,RO,MOUNTPOINTS,FSTYPE,PTTYPE",
                            DEVICE))
    disk, = data["blockdevices"]
    require(disk["type"] == "disk" and disk["name"] == "vda" and disk["serial"] == SERIAL)
    require(int(disk["disk-seq"]) > 0 and identity == f'{disk["disk-seq"]}:{disk["wwn"] or ""}:{SERIAL}')
    require(disk["size"] == SIZE and disk["log-sec"] == 512 and disk["ro"] is False)
    require(not disk.get("children") and disk["mountpoints"] == [None])
    require(disk["fstype"] is None and disk["pttype"] is None)
    signatures = json.loads(query("wipefs", "--no-act", "--json", "--output", "TYPE", "--", DEVICE))
    require(signatures["signatures"] == [])


def validate(request, base):
    config, creds = request["config"], request["creds"]
    user, = creds["users"]
    require(set(creds) == {"users"} and set(user) == {"username", "enc_password", "sudo"})
    require(user["sudo"] is True and user["username"] not in ("root", "live"))
    require(re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user["username"]))
    require(re.fullmatch(r"\$6\$[./A-Za-z0-9]{1,16}\$[./A-Za-z0-9]{86}", user["enc_password"]))
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", request["layout"]))
    require(re.fullmatch(r"[a-zA-Z0-9_-]{0,64}", request["variant"]))
    require(not re.search(r"[:\x00-\x1f\x7f]", request["full_name"]))
    require(set(config) == (set(base) | {"hostname", "timezone", "locale_config", "disk_config"}))
    for key in ("profile_config", "pacman_config", "network_config", "bootloader_config", "swap", "version", "script"):
        require(config[key] == base[key])
    require(config["silent"] is True and config["ntp"] is False)
    require(config["custom_commands"] == [] and config["mirror_config"] == base["mirror_config"])
    require(re.fullmatch(r"[a-zA-Z0-9-]{1,63}", config["hostname"]))
    require(re.fullmatch(r"[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*", config["timezone"]))
    locale = config["locale_config"]
    require(set(locale) == {"kb_layout", "sys_lang", "sys_enc"} and locale["sys_enc"] == "UTF-8")
    require(re.fullmatch(r"[a-z]{2}_[A-Z]{2}", locale["sys_lang"]))
    # Console names include lt.baltic and fr_CH. Only allow a basename.
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*(?:[.][a-zA-Z0-9_-]+)*", locale["kb_layout"]))
    layout = config["disk_config"]
    require(set(layout) == {"config_type", "device_modifications"} and layout["config_type"] == "manual_partitioning")
    device, = layout["device_modifications"]
    require(set(device) == {"device", "wipe", "partitions"} and device["device"] == DEVICE and device["wipe"] is True)
    esp, root = device["partitions"]
    for part, start, size in ((esp, 1, ESP_MIB), (root, 1 + ESP_MIB, SIZE // 1024**2 - ESP_MIB - 2)):
        require(part["status"] == "create" and part["type"] == "primary" and part["dev_path"] is None)
        for key, value in (("start", start), ("size", size)):
            require(part[key] == {"value": value, "unit": "MiB", "sector_size": {"value": 512, "unit": "B"}})
    require(esp["fs_type"] == "fat32" and esp["mountpoint"] == "/boot" and esp["flags"] == ["boot", "esp"])
    require(esp["mount_options"] == [] and esp["btrfs"] == [] and root["flags"] == [])
    if root["fs_type"] == "btrfs":
        require(root["mountpoint"] is None and root["mount_options"] == ["compress=zstd"])
        require(root["btrfs"] == [{"name": n, "mountpoint": m} for n, m in (
            ("@", "/"), ("@home", "/home"), ("@log", "/var/log"),
            ("@pkg", "/var/cache/pacman/pkg"), ("@snapshots", "/.snapshots"))])
    else:
        require(root["fs_type"] == "ext4" and root["mountpoint"] == "/")
        require(root["btrfs"] == [] and root["mount_options"] == [])
    return user["username"]


def check_mounts():
    require(query("findmnt", "-rn", "-o", "SOURCE", "--mountpoint", "/mnt").split("[")[0] == DEVICE + "2")
    require(query("findmnt", "-rn", "-o", "SOURCE", "--mountpoint", "/mnt/boot") == DEVICE + "1")


def finish(request, username):
    check_mounts()
    if request["full_name"]:
        subprocess.run(["arch-chroot", "/mnt", "usermod", "-c", request["full_name"], username], check=True)
    keyboard = live.TARGET / "etc/X11/xorg.conf.d/00-keyboard.conf"
    keyboard.parent.mkdir(parents=True, exist_ok=True)
    keyboard.write_text('Section "InputClass"\n Identifier "system-keyboard"\n MatchIsKeyboard "on"\n'
                        f' Option "XkbLayout" "{request["layout"]}"\n'
                        f' Option "XkbVariant" "{request["variant"]}"\nEndSection\n')
    require(any((live.TARGET / "boot/loader/entries").glob("*.conf")))
    require((live.TARGET / "boot/EFI/systemd/systemd-bootx64.efi").is_file())
    subprocess.run(["sync"], check=True)


def install(request, event, work):
    check_guest()
    identity = request["identity"]
    check_disk(identity)
    base = json.loads((HERE.parent / "base.json").read_text())
    username = validate(request, base)
    checks = json.loads((HERE / "checks.json").read_text())
    live.preflight(live.MEDIA, request["config"], checks, base)
    subprocess.run(["pacman-key", "--list-keys", live.NIDARA], check=True)
    event("check")
    for key in ("config", "creds"):
        with (work / key).open("x") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(request[key], stream)
    cmd = ["archinstall", "--config", str(work / "config"), "--creds", str(work / "creds"), *live.FLAGS]
    subprocess.run([*cmd, "--dry-run"], check=True)
    require(live.digest(live.MEDIA / "manifest.json") == checks["manifest.json"])
    check_guest()
    check_disk(identity)
    event("install")
    subprocess.run(cmd, check=True)
    (work / "creds").unlink()
    check_mounts()
    event("desktop")
    live.finish(username)
    event("finish")
    finish(request, username)


def main():
    # Keep command output and credentials out of the GUI's event stream.
    with os.fdopen(os.dup(1), "w", buffering=1) as events, open(os.devnull, "w") as null:
        os.dup2(null.fileno(), 1)
        os.dup2(null.fileno(), 2)
        os.environ.update(PATH="/usr/bin", LC_ALL="C.UTF-8")
        check_guest()
        with open("/run/nidara-qemu.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            data = sys.stdin.buffer.read(65537)
            require(len(data) <= 65536)
            with tempfile.TemporaryDirectory(dir="/run", prefix="nidara-") as work:
                install(json.loads(data), lambda phase: print(phase, file=events), Path(work))
        print("complete", file=events)


if __name__ == "__main__":
    main()

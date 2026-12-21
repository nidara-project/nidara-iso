#!/usr/bin/python3
"""Privileged half of the live installer: checks the reviewed plan, runs archinstall, finishes.

The window runs unprivileged and sends one JSON request on standard input. Nothing in it is
trusted: the disk is read again, and the plan must match exactly what is on it now.
Standard output carries one event per line and never a secret.
"""
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
INSTALLED = Path("/usr/share/nidara-installer/offline")
if __name__ == "__main__":
    if HERE != INSTALLED or not sys.flags.isolated or os.geteuid() != 0:
        raise SystemExit(1)
    sys.path.insert(0, str(INSTALLED))

import offline_install as live

LOG = Path("/var/log/nidara-installer.log")
MIB = 1024**2
# systemd-boot keeps every kernel in the EFI partition, and no update can grow it.
ESP_MIB = 1024
MIN_ROOT_MIB = 16 * 1024
SUBVOLUMES = [{"name": n, "mountpoint": m} for n, m in (
    ("@", "/"), ("@home", "/home"), ("@log", "/var/log"),
    ("@pkg", "/var/cache/pacman/pkg"), ("@snapshots", "/.snapshots"))]
# The splash needs both halves: the initramfs hook comes with nidara-system, these with us.
KERNEL_OPTIONS = ("quiet", "splash", "loglevel=3", "systemd.show_status=false",
                  "vt.global_cursor_default=0", "fbcon=nodefer")
COLUMNS = ("NAME,PATH,TYPE,START,SIZE,LOG-SEC,DISK-SEQ,WWN,SERIAL,RO,MOUNTPOINTS,FSTYPE,PTTYPE")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def query(*args):
    return subprocess.run(args, stdout=subprocess.PIPE, check=True, text=True, timeout=30).stdout.strip()


def ancestors(source):
    """The devices a mounted source stands on, itself included."""
    return set(query("lsblk", "-nrspo", "NAME", "--", source.split("[")[0]).splitlines())


def check_live():
    require(HERE == INSTALLED and os.geteuid() == 0 and not os.getenv("NIDARA_INSTALLER_DRY_RUN"),
            "not the installed helper")
    require(Path("/sys/firmware/efi").is_dir(), "the medium was not started in UEFI mode")
    require(live.MEDIA.is_dir() and live.CONF.read_text() == live.local_config(),
            "the offline repository or its configuration is missing")
    require(not live.mounted_target() and Path("/mnt").resolve() == Path("/mnt")
            and not any(Path("/mnt").iterdir()), "/mnt is in use")


def descendants(node):
    for child in node.get("children") or []:
        yield from descendants(child)
        yield child


def read_disk(path):
    disk, = json.loads(query("lsblk", "--json", "--bytes", "--tree", "-o", COLUMNS, "--", path))["blockdevices"]
    return disk


def snapshot(disk):
    """The same facts the window showed, in the same shape."""
    parts = [{"path": p["path"], "start": int(p["start"]) * 512, "bytes": int(p["size"]), "fs": p["fstype"] or ""}
             for p in disk.get("children") or [] if p["type"] == "part"]
    parts.sort(key=lambda p: p["start"])
    data = bool(disk["fstype"]) or any(p["type"] != "part" for p in disk.get("children") or [])
    if not parts and not data:
        out = json.loads(query("wipefs", "--no-act", "--json", "--output", "TYPE", "--", disk["path"]))
        data = any(s["type"] not in ("gpt", "PMBR", "dos") for s in out["signatures"])
    return {"path": disk["path"],
            "identity": f'{disk["disk-seq"]}:{(disk["wwn"] or "").strip()}:{(disk["serial"] or "").strip()}',
            "bytes": int(disk["size"]), "sector_bytes": int(disk["log-sec"]),
            "gpt": disk["pttype"] == "gpt", "data": data, "parts": parts}


def check_disk(target):
    path = target["path"]
    require(re.fullmatch(r"/dev/[A-Za-z0-9]+", path), "invalid disk path")
    require(path not in ancestors(query("findmnt", "-rn", "-o", "SOURCE", "--mountpoint", "/run/archiso/bootmnt")),
            "the target is the installation medium")
    disk = read_disk(path)
    require(disk["type"] == "disk" and disk["path"] == path and disk["ro"] is False
            and int(disk["disk-seq"]) > 0, "the target is not a writable disk")
    require(not any(m for n in [disk, *descendants(disk)] for m in n["mountpoints"]), "the target is mounted")
    # A disk whose emptiness could not be read is shown as holding data. Accept that direction only.
    now = snapshot(disk)
    require(now == target or dict(now, data=True) == target, "the disk changed after it was reviewed")
    return disk


def check_layout(layout, target, passphrase):
    encrypted = {"disk_encryption"} if passphrase else set()
    require(set(layout) == {"config_type", "device_modifications"} | encrypted
            and layout["config_type"] == "manual_partitioning", "unexpected disk plan")
    device, = layout["device_modifications"]
    require(set(device) == {"device", "wipe", "partitions"} and device["device"] == target["path"]
            and isinstance(device["wipe"], bool), "unexpected device")
    esp, root = device["partitions"]

    def mib(part, key):
        value = part[key]
        require(value["unit"] == "MiB" and type(value["value"]) is int
                and value["sector_size"] == {"value": target["sector_bytes"], "unit": "B"}, "unexpected geometry")
        return value["value"]

    start, end = mib(esp, "start"), mib(root, "start") + mib(root, "size")
    require(mib(esp, "size") == ESP_MIB and mib(root, "start") == start + ESP_MIB
            and mib(root, "size") >= MIN_ROOT_MIB, "unexpected partition sizes")
    require(1 <= start and end <= target["bytes"] // MIB - 1, "the plan does not fit the disk")
    if device["wipe"]:
        require(start == 1, "unexpected whole-disk plan")
    else:
        require(target["gpt"] and target["parts"], "this disk can only be used whole")
        require(all(p["start"] + p["bytes"] <= start * MIB or p["start"] >= end * MIB for p in target["parts"]),
                "the plan overlaps an existing partition")
    for part in (esp, root):
        require(part["status"] == "create" and part["type"] == "primary" and part["dev_path"] is None,
                "the plan touches an existing partition")
    require(esp["fs_type"] == "fat32" and esp["mountpoint"] == "/boot" and esp["flags"] == ["boot", "esp"]
            and esp["mount_options"] == [] and esp["btrfs"] == [], "unexpected EFI partition")
    require(root["fs_type"] == "btrfs" and root["mountpoint"] is None and root["flags"] == []
            and root["mount_options"] == ["compress=zstd"] and root["btrfs"] == SUBVOLUMES, "unexpected root")
    if passphrase:
        require(layout["disk_encryption"] == {"encryption_type": "luks", "partitions": [root["obj_id"]],
                                              "lvm_volumes": [], "iter_time": 2000}, "unexpected encryption")
    return device["wipe"]


def validate(request, base):
    """Returns the account name and whether the whole disk is replaced."""
    require(set(request) == {"config", "creds", "target", "layout", "variant", "options", "full_name"}, "unexpected request")
    config, creds = request["config"], request["creds"]
    user, = creds["users"]
    require(set(creds) <= {"users", "encryption_password"} and set(user) == {"username", "enc_password", "sudo"},
            "unexpected credentials")
    passphrase = creds.get("encryption_password")
    # It is typed in the initramfs: only what every console keymap can produce.
    require("encryption_password" not in creds or re.fullmatch(r"[ -~]{8,512}", passphrase), "invalid passphrase")
    require(user["sudo"] is True and user["username"] not in ("root", "live")
            and re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user["username"]), "invalid account")
    require(re.fullmatch(r"\$6\$[./A-Za-z0-9]{1,16}\$[./A-Za-z0-9]{86}", user["enc_password"]), "invalid hash")
    # A layout without Latin letters comes second, after us: account names and passwords need them.
    second = request["options"] != ""
    require(request["options"] in ("", "grp:alt_shift_toggle")
            and re.fullmatch(("us," if second else "") + r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", request["layout"])
            and re.fullmatch(("," if second else "") + r"[a-zA-Z0-9_-]{0,64}", request["variant"]), "invalid keyboard")
    require(not re.search(r"[:\x00-\x1f\x7f]", request["full_name"]), "invalid full name")
    require(set(config) == (set(base) | {"hostname", "timezone", "locale_config", "disk_config"}),
            "unexpected settings")
    for key in ("profile_config", "pacman_config", "network_config", "bootloader_config", "swap", "version", "script"):
        require(config[key] == base[key], f"unexpected {key}")
    require(config["silent"] is True and config["ntp"] is False and config["custom_commands"] == []
            and config["mirror_config"] == base["mirror_config"], "unexpected online step")
    require(re.fullmatch(r"[a-zA-Z0-9-]{1,63}", config["hostname"]), "invalid host name")
    require(re.fullmatch(r"[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*", config["timezone"]), "invalid time zone")
    locale = config["locale_config"]
    require(set(locale) == {"kb_layout", "sys_lang", "sys_enc"} and locale["sys_enc"] == "UTF-8"
            and re.fullmatch(r"[a-z]{2}_[A-Z]{2}", locale["sys_lang"]), "invalid locale")
    # Console names include lt.baltic and fr_CH. Only allow a basename.
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*(?:[.][a-zA-Z0-9_-]+)*", locale["kb_layout"]), "invalid keymap")
    return user["username"], check_layout(config["disk_config"], request["target"], passphrase)


def release(disk):
    """Close volumes the live system assembled from a disk that is about to be erased."""
    for node in descendants(disk):
        kind, path = node["type"], node["path"]
        if kind == "crypt":
            subprocess.run(["cryptsetup", "close", path], check=True)
        elif kind == "lvm":
            subprocess.run(["dmsetup", "remove", "--retry", path], check=True)
        elif kind.startswith("raid"):
            subprocess.run(["mdadm", "--stop", path], check=True)


def check_mounts(disk):
    for path in ("/mnt", "/mnt/boot"):
        require(disk in ancestors(query("findmnt", "-rn", "-o", "SOURCE", "--mountpoint", path)),
                f"{path} is not on the target")


def cleanup(disk):
    """Leave nothing of the target open, whether to restart or to try again."""
    os.sync()
    # The keyring's gpg-agent can outlive its chroot for a moment.
    for _ in range(10):
        if not subprocess.run(["findmnt", "-rn", "--mountpoint", "/mnt"]).returncode:
            subprocess.run(["umount", "-R", "/mnt"])
        subprocess.run(["umount", "/mnt/arch_btrfs"])
        if subprocess.run(["findmnt", "-rn", "--mountpoint", "/mnt"]).returncode:
            break
        time.sleep(1)
    else:
        subprocess.run(["umount", "-R", "--lazy", "/mnt"])
    try:
        os.rmdir("/mnt/arch_btrfs")
    except OSError:
        pass
    mapper = Path("/dev/mapper/root")
    if mapper.exists() and disk in ancestors(str(mapper)):
        subprocess.run(["cryptsetup", "close", "root"])


def boot_entry(text):
    """archinstall's entry under the product's name, starting behind the splash."""
    lines = []
    for line in text.splitlines():
        key, _, value = line.strip().partition(" ")
        if key.startswith("title"):
            line = "title Nidara"
        elif key == "options":
            present = value.split()
            line = " ".join(["options", *present, *(o for o in KERNEL_OPTIONS if o not in present)])
        lines.append(line)
    return "\n".join(lines) + "\n"


def loader_conf(text):
    """Keep archinstall's default entry. Holding a key at power-on still opens the menu."""
    kept = [line for line in text.splitlines()
            if line.split(maxsplit=1)[:1] not in (["timeout"], ["console-mode"], ["#timeout"], ["#console-mode"])]
    return "\n".join([*kept, "timeout 0", "console-mode keep"]) + "\n"


def mirrors(text):
    """Arch ships its mirror list with every server commented out, and an offline install ranks
    none. Its own two worldwide mirrors, which pick a nearby server, are what the system gets."""
    lines = [line[1:] if line.startswith(("#Server = https://geo.mirror.pkgbuild.com/",
                                          "#Server = https://fastly.mirror.pkgbuild.com/")) else line
             for line in text.splitlines()]
    require(any(line.startswith("Server = ") for line in lines), "no download server for the installed system")
    return "\n".join(lines) + "\n"


def keyboard_conf(request):
    """The desktop keyboard, in the file localed writes: the login screen and the desktop read it."""
    values = (("XkbLayout", request["layout"]), ("XkbVariant", request["variant"]), ("XkbOptions", request["options"]))
    return "\n".join(['Section "InputClass"', ' Identifier "system-keyboard"', ' MatchIsKeyboard "on"',
                      *(f' Option "{key}" "{value}"' for key, value in values if value), "EndSection", ""])


def finish(request, username):
    target = live.TARGET
    if request["full_name"]:
        subprocess.run(["arch-chroot", "/mnt", "usermod", "-c", request["full_name"], username], check=True)
    keyboard = target / "etc/X11/xorg.conf.d/00-keyboard.conf"
    keyboard.parent.mkdir(parents=True, exist_ok=True)
    keyboard.write_text(keyboard_conf(request))
    mirrorlist = target / "etc/pacman.d/mirrorlist"
    mirrorlist.write_text(mirrors(mirrorlist.read_text()))
    # The plan skips archinstall's own switch because that one waits for the network.
    subprocess.run(["systemctl", "--root=/mnt", "enable", "systemd-timesyncd.service"], check=True)
    # This EFI partition was created by this run, so every entry on it is ours.
    entries = list((target / "boot/loader/entries").glob("*.conf"))
    require(entries, "archinstall left no boot entry")
    for entry in entries:
        entry.write_text(boot_entry(entry.read_text()))
    loader = target / "boot/loader/loader.conf"
    loader.write_text(loader_conf(loader.read_text()))
    require((target / "boot/EFI/systemd/systemd-bootx64.efi").is_file(), "the boot loader is missing")


class Events:
    """One line per event. The package counter reports from its own thread."""

    def __init__(self, stream):
        self.stream, self.lock, self.stopped = stream, threading.Lock(), threading.Event()

    def __call__(self, *words):
        with self.lock:
            print(*words, file=self.stream, flush=True)

    def count(self, total):
        installed, last = live.TARGET / "var/lib/pacman/local", 0

        def watch():
            nonlocal last
            while not self.stopped.wait(1):
                try:
                    n = sum(1 for p in installed.iterdir() if p.is_dir())
                except OSError:
                    continue
                if n and not last:
                    self("base")
                if n != last:
                    self("packages", min(n, total), total)
                    last = n
        threading.Thread(target=watch, daemon=True).start()


def install(request, event, work):
    base = json.loads((HERE.parent / "base.json").read_text())
    username, wipe = validate(request, base)
    config, target = request["config"], request["target"]
    check_disk(target)
    checks = json.loads((HERE / "checks.json").read_text())
    live.preflight(live.MEDIA, config, checks, base)
    subprocess.run(["pacman-key", "--list-keys", live.NIDARA], check=True)
    for key in ("config", "creds"):
        with (work / key).open("x") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(request[key], stream)
    cmd = ["archinstall", "--config", str(work / "config"), "--creds", str(work / "creds"), *live.FLAGS]
    subprocess.run([*cmd, "--dry-run"], check=True)
    require(live.digest(live.MEDIA / "manifest.json") == checks["manifest.json"], "the medium changed")
    # The checks above take a while. Look again right before writing.
    check_live()
    disk = check_disk(target)
    variants = json.loads((live.MEDIA / "manifest.json").read_text())["variants"]
    case = config["kernels"][0] + ("+nvidia" if "nvidia-utils" in config["packages"] else "")
    event("disk")
    try:
        if wipe:
            release(disk)
        event.count(len(variants[case]["packages"]))
        subprocess.run(cmd, check=True)
        (work / "creds").unlink()
        check_mounts(target["path"])
        event("desktop")
        live.finish(username)
        event("finish")
        finish(request, username)
        shutil.copyfile(LOG, live.TARGET / "var/log/nidara-installer.log")
        os.chmod(live.TARGET / "var/log/nidara-installer.log", 0o600)
    except BaseException:
        commands = live.TARGET / "var/log/nidara-install-commands.log"
        if commands.is_file():
            print(commands.read_text(errors="replace")[-8000:], flush=True)
        raise
    finally:
        event.stopped.set()
        cleanup(target["path"])


def tail(secrets, reason):
    """The end of the log, for the person to copy. A secret should never be there: make sure."""
    text = LOG.read_text(errors="replace")
    for secret in filter(None, secrets):
        text = text.replace(secret, "[…]")
        reason = reason.replace(secret, "[…]")
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
    lines = [re.sub(r"[\x00-\x1f\x7f]", " ", line).strip()[:300] for line in re.split(r"[\r\n]+", text)]
    return [*[line for line in lines if line][-60:], reason[:300].replace("\n", " ")]


def main():
    # Command output goes to the log, never into the window's event stream.
    with os.fdopen(os.dup(1), "w") as stream, open(LOG, "w", opener=lambda p, f: os.open(p, f, 0o600)) as log:
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
        os.environ.update(PATH="/usr/bin", LC_ALL="C.UTF-8")
        event, secrets = Events(stream), []
        try:
            check_live()
            with open("/run/nidara-installer.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                data = sys.stdin.buffer.read(262145)
                require(len(data) <= 262144, "oversized request")
                request = json.loads(data)
                secrets = [request["creds"].get("encryption_password"),
                           *(u.get("enc_password") for u in request["creds"]["users"])]
                with tempfile.TemporaryDirectory(dir="/run", prefix="nidara-") as work:
                    install(request, event, Path(work))
        except BaseException as error:
            sys.stdout.flush()
            for line in tail(secrets, f"{type(error).__name__}: {error}"):
                event("log", line)
            raise SystemExit(1)
        event("complete")


if __name__ == "__main__":
    main()

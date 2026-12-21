"""No device reads or installer launches. Every external command is replaced."""
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from offline_plan import BASE
import prepare_offline as image
import install as helper


BASE_CONFIG = json.loads(BASE.read_text())
SIZE = 100 * 1024 * helper.MIB
SUBVOLUMES = [["@", "/"], ["@home", "/home"], ["@log", "/var/log"],
              ["@pkg", "/var/cache/pacman/pkg"], ["@snapshots", "/.snapshots"]]


def node(name, kind="disk", **values):
    """A device as lsblk prints it."""
    return {"name": name, "path": f"/dev/{name}", "type": kind, "start": None, "size": SIZE, "log-sec": 512,
            "disk-seq": 14, "wwn": None, "serial": "S1", "ro": False, "mountpoints": [None],
            "fstype": None, "pttype": None} | values


def windows():
    """100 GiB: an EFI partition, Windows, 40 GiB unallocated, and its recovery at the end."""
    part = lambda n, start, size, fs: node(f"nvme0n1p{n}", "part", start=start * 2048, size=size * helper.MIB, fstype=fs)
    return node("nvme0n1", pttype="gpt", children=[
        part(1, 1, 100, "vfat"), part(2, 101, 60 * 1024, "ntfs"), part(3, 101 * 1024 - 1724, 700, "ntfs")])


def sample(disk=None, *, wipe=True, passphrase=None):
    disk = disk or node("nvme0n1")
    with patch.object(helper, "query", return_value='{"signatures": []}'):
        target = helper.snapshot(disk)

    def mib(n):
        return dict(value=n, unit="MiB", sector_size=dict(value=512, unit="B"))

    start, end = (1, SIZE // helper.MIB - 1) if wipe else (101 + 60 * 1024, 101 * 1024 - 1724)
    common = dict(status="create", type="primary", dev_path=None)
    parts = [dict(common, obj_id="esp", start=mib(start), size=mib(1024), fs_type="fat32", mountpoint="/boot",
                  flags=["boot", "esp"], btrfs=[], mount_options=[]),
             dict(common, obj_id="root", start=mib(start + 1024), size=mib(end - start - 1024), fs_type="btrfs",
                  mountpoint=None, flags=[], mount_options=["compress=zstd"],
                  btrfs=[dict(name=n, mountpoint=m) for n, m in SUBVOLUMES])]
    layout = dict(config_type="manual_partitioning",
                  device_modifications=[dict(device=target["path"], wipe=wipe, partitions=parts)])
    creds = dict(users=[dict(username="ana", enc_password="$6$salt$" + "a" * 86, sudo=True)])
    if passphrase:
        layout["disk_encryption"] = dict(encryption_type="luks", partitions=["root"], lvm_volumes=[], iter_time=2000)
        creds["encryption_password"] = passphrase
    config = dict(deepcopy(BASE_CONFIG), disk_config=layout, custom_commands=[], ntp=False, hostname="guest",
                  timezone="Europe/Madrid", locale_config=dict(kb_layout="es", sys_lang="es_ES", sys_enc="UTF-8"))
    return dict(target=target, config=config, creds=creds, layout="es", variant="", options="", full_name="Ana")


def change(request, path, value):
    changed = deepcopy(request)
    parent = changed
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = value
    return changed


DEVICE = ("config", "disk_config", "device_modifications", 0)
ESP, ROOT = (*DEVICE, "partitions", 0), (*DEVICE, "partitions", 1)


class HelperTests(unittest.TestCase):
    def refuse(self, request):
        with self.assertRaises((ValueError, KeyError, TypeError)):
            helper.validate(request, BASE_CONFIG)

    def test_native_release_checks_launcher_and_live_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            live = Path(tmp)
            data = live / "usr/share/nidara-installer"
            (data / "offline").mkdir(parents=True)
            script = data / "offline/install.py"
            script.write_bytes((image.HERE / "install.py").read_bytes())
            desktop = live / "usr/share/applications/nidara-installer.desktop"
            desktop.parent.mkdir()
            desktop.write_text("Exec=nidara-installer --live\n")
            api = data / "live.sha256"
            bundle = (b"\x7fELF/run/archiso/bootmnt/nidara/manifest.json\0"
                      b"/usr/share/nidara-installer/offline/install.py\0")
            for marker in (b"manifest.json", b"install.py"):
                wrong = bundle.replace(marker, b"")
                api.write_text(hashlib.sha256(wrong).hexdigest())
                with self.assertRaises(ValueError):
                    image.check_native(live, wrong)
            with self.assertRaises(ValueError):
                image.check_native(live, bundle)
            api.write_text(hashlib.sha256(bundle).hexdigest())
            image.check_native(live, bundle)
            desktop.write_text("Exec=nidara-installer --dry-run\n")
            with self.assertRaises(ValueError):
                image.check_native(live, bundle)

    def test_accepts_the_three_layouts(self):
        self.assertEqual(helper.validate(sample(), BASE_CONFIG), ("ana", True))
        self.assertEqual(helper.validate(sample(windows()), BASE_CONFIG), ("ana", True))
        self.assertEqual(helper.validate(sample(windows(), wipe=False), BASE_CONFIG), ("ana", False))
        self.assertEqual(helper.validate(sample(passphrase="clave de prueba"), BASE_CONFIG), ("ana", True))

    def test_never_overlaps_or_touches_an_existing_partition(self):
        shared = sample(windows(), wipe=False)
        start = (*ESP, "start", "value")
        for path, value in [
            (start, 101 + 60 * 1024 - 1),
            ((*ROOT, "size", "value"), shared["config"]["disk_config"]["device_modifications"][0]
             ["partitions"][1]["size"]["value"] + 1),
            ((*ROOT, "status"), "modify"), ((*ROOT, "status"), "delete"),
            ((*ESP, "dev_path"), "/dev/nvme0n1p1"),
            ((*DEVICE, "wipe"), True), ((*DEVICE, "wipe"), 0),
            ((*DEVICE, "device"), "/dev/sda"),
            (("target", "gpt"), False), (("target", "parts"), []),
        ]:
            with self.subTest(path=path):
                self.refuse(change(shared, path, value))
        # Shifting both partitions keeps the plan consistent, but lands on Windows.
        moved = change(change(shared, start, 90 * 1024), (*ROOT, "start", "value"), 91 * 1024)
        self.refuse(change(moved, (*ROOT, "size", "value"), 10 * 1024 - 1))
        low = change(change(shared, start, 40 * 1024), (*ROOT, "start", "value"), 41 * 1024)
        self.refuse(change(low, (*ROOT, "size", "value"), 17 * 1024))

    def test_refuses_other_settings_credentials_or_commands(self):
        for path, value in [
            ((*ESP, "size", "value"), 512), ((*ROOT, "fs_type"), "ext4"), ((*ROOT, "mountpoint"), "/etc"),
            ((*ROOT, "size", "value"), 200 * 1024), ((*ESP, "start", "sector_size", "value"), 4096),
            (("creds", "users", 0, "username"), "root"), (("creds", "users", 0, "enc_password"), "plaintext"),
            (("creds", "root_enc_password"), "other"), (("config", "custom_commands"), ["unexpected"]),
            (("config", "mirror_config", "custom_servers"), ["remote"]), (("extra",), 1),
            # Encryption needs both halves.
            (("creds", "encryption_password"), "clave de prueba"),
            (("config", "disk_config", "disk_encryption"), {}),
        ]:
            with self.subTest(path=path):
                self.refuse(change(sample(), path, value))
        encrypted = sample(passphrase="clave de prueba")
        for phrase in ("", "corta", "contraseña larga", "con\nsalto de linea", None):
            self.refuse(change(encrypted, ("creds", "encryption_password"), phrase))
        self.refuse(change(encrypted, ("config", "disk_config", "disk_encryption", "partitions"), ["esp"]))

    def test_keyboard_ids_preserve_case_and_are_never_paths(self):
        data = sample()
        data.update(layout="de", variant="T3")
        locale = data["config"]["locale_config"]
        for name in ("lt.baltic", "fr_CH", "tj_alt-UTF8"):
            locale["kb_layout"] = name
            self.assertEqual(helper.validate(data, BASE_CONFIG)[0], "ana")
        for name in ("../us", "/etc/passwd", "de..map", "us;id", "-x", "a\nb"):
            locale["kb_layout"] = name
            self.refuse(data)
        locale["kb_layout"] = "us"
        for field in ("variant", "layout"):
            self.refuse(dict(data, **{field: 'us"\n'}))

    def test_a_layout_without_latin_letters_comes_after_us(self):
        toggle = "grp:alt_shift_toggle"
        data = dict(sample(), layout="us,ru", variant=",phonetic", options=toggle)
        self.assertEqual(helper.validate(data, BASE_CONFIG)[0], "ana")
        conf = helper.keyboard_conf(data)
        for line in ('"XkbLayout" "us,ru"', '"XkbVariant" ",phonetic"', f'"XkbOptions" "{toggle}"'):
            self.assertIn(line, conf)
        self.assertNotIn("XkbOptions", helper.keyboard_conf(sample()))
        for wrong in (dict(options=""), dict(layout="ru"), dict(variant="phonetic"), dict(layout="ru,us"),
                      dict(layout="us,ru,gr"), dict(options="ctrl:nocaps")):
            self.refuse(dict(data, **wrong))

    def check(self, target, disk, medium="/dev/sdb1\n/dev/sdb", signatures="[]"):
        def query(command, *args):
            return {"findmnt": "/dev/sdb1", "wipefs": '{"signatures": %s}' % signatures,
                    "lsblk": medium if "-nrspo" in args else json.dumps({"blockdevices": [disk]})}[command]
        with patch.object(helper, "query", side_effect=query):
            return helper.check_disk(target)

    def test_the_disk_is_read_again_and_must_be_the_reviewed_one(self):
        for disk in (node("nvme0n1"), windows()):
            target = sample(disk)["target"]
            self.assertEqual(self.check(target, disk), disk)
            for other in ({"serial": "S2"}, {"disk-seq": 15}, {"mountpoints": ["/"]}, {"ro": True},
                          {"log-sec": 4096}, {"size": SIZE * 2}, {"fstype": "ext4"}, {"type": "loop"}):
                with self.subTest(other=other), self.assertRaises(ValueError):
                    self.check(target, disk | other)
            with self.assertRaises(ValueError):
                self.check(target, disk, medium="/dev/nvme0n1p1\n/dev/nvme0n1")
        target = sample(windows())["target"]
        for edit in (lambda d: d["children"].pop(), lambda d: d["children"][1].update(size=5),
                     lambda d: d["children"][1].update(fstype="ext4"),
                     lambda d: d["children"][2].update(mountpoints=["/mnt"]),
                     lambda d: d["children"][1].update(children=[node("dm-0", "crypt", mountpoints=["/x"])])):
            disk = windows()
            edit(disk)
            with self.assertRaises(ValueError):
                self.check(target, disk)
        # Shown as empty, found with data: stop. Shown with unreadable data, found empty: go on.
        empty = sample()["target"]
        with self.assertRaises(ValueError):
            self.check(empty, node("nvme0n1"), signatures='[{"type": "ext4"}]')
        self.check(empty, node("nvme0n1"), signatures='[{"type": "gpt"}, {"type": "PMBR"}]')
        self.check(dict(empty, data=True), node("nvme0n1"))
        with self.assertRaises(ValueError):
            self.check(dict(empty, path="/dev/../sda"), node("nvme0n1"))

    def test_open_volumes_are_closed_from_the_inside_out(self):
        disk = node("sda", children=[node("sda1", "part", children=[
            node("md0", "raid1", children=[node("dm-0", "crypt", children=[node("dm-1", "lvm")])])])])
        with patch.object(helper.subprocess, "run") as run:
            helper.release(disk)
        self.assertEqual([call.args[0][0] for call in run.call_args_list], ["dmsetup", "cryptsetup", "mdadm"])

    def test_boot_entries_start_as_nidara_behind_the_splash(self):
        text = ("# Created by: archinstall\ntitle\tArch Linux (linux)\nlinux\t/vmlinuz-linux\n"
                "initrd\t/initramfs-linux.img\noptions rd.luks.name=X=root root=/dev/mapper/root quiet rw\n")
        entry = helper.boot_entry(text)
        self.assertIn("title Nidara\n", entry)
        self.assertIn("linux\t/vmlinuz-linux\n", entry)
        options = entry.splitlines()[-1].split()
        self.assertEqual(options[:5], ["options", "rd.luks.name=X=root", "root=/dev/mapper/root", "quiet", "rw"])
        self.assertEqual(options.count("quiet"), 1)
        self.assertIn("splash", options)
        self.assertEqual(helper.boot_entry(entry), entry)

    def test_the_installed_system_can_download_updates(self):
        text = ("## Worldwide\n#Server = https://fastly.mirror.pkgbuild.com/$repo/os/$arch\n"
                "#Server = https://geo.mirror.pkgbuild.com/$repo/os/$arch\n#Server = https://example.org/$repo\n")
        out = helper.mirrors(text)
        self.assertEqual([l for l in out.splitlines() if l.startswith("Server")],
                         ["Server = https://fastly.mirror.pkgbuild.com/$repo/os/$arch",
                          "Server = https://geo.mirror.pkgbuild.com/$repo/os/$arch"])
        self.assertEqual(helper.mirrors(out), out)
        with self.assertRaises(ValueError):
            helper.mirrors("## nothing\n")
        self.assertEqual(helper.loader_conf("default a.conf\ntimeout 15\n#console-mode keep\n"),
                         "default a.conf\ntimeout 0\nconsole-mode keep\n")

    def test_the_reported_log_never_carries_a_secret(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(helper, "LOG", Path(tmp) / "log"):
            helper.LOG.write_text("\x1b[31muno\x1b[0m\r\nclave de prueba y $6$hash\n\n" + "x\n" * 3)
            lines = helper.tail([None, "clave de prueba", "$6$hash"], "ValueError: clave de prueba\nfin")
        self.assertEqual(lines, ["uno", "[…] y […]", "x", "x", "x", "ValueError: […] fin"])

    def test_reject_host_before_touching_devices(self):
        with patch.object(helper, "query", side_effect=AssertionError), self.assertRaises(ValueError):
            helper.check_live()

    def test_nothing_is_written_until_every_check_has_passed(self):
        for fail in ("repo", "config", "replaced", "install", None):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                offline = root / "offline"
                offline.mkdir()
                (root / "base.json").write_bytes(BASE.read_bytes())
                (offline / "checks.json").write_text('{"manifest.json":"digest"}')
                (root / "manifest.json").write_text('{"variants":{"linux":{"packages":["a","b"]}}}')
                (root / "var/log").mkdir(parents=True)
                (root / "log").write_text("")
                request, calls = sample(windows(), passphrase="clave de prueba"), []

                def run(cmd, **kwargs):
                    if cmd[0] != "archinstall":
                        return
                    calls.append(cmd)
                    self.assertEqual((root / "creds").stat().st_mode & 0o777, 0o600)
                    self.assertEqual(json.loads((root / "creds").read_text()), request["creds"])
                    self.assertTrue(set(helper.live.FLAGS) <= set(cmd))
                    self.assertNotIn("$6$", str(cmd))
                    self.assertNotIn("clave", str(cmd))
                    if fail == ("config" if "--dry-run" in cmd else "install"):
                        raise ValueError("stopped")

                stream = io.StringIO()
                event = helper.Events(stream)
                with (patch.object(helper, "HERE", offline), patch.object(helper, "LOG", root / "log"),
                      patch.object(helper, "check_live"), patch.object(helper, "check_mounts"),
                      patch.object(helper, "check_disk",
                                   side_effect=[windows(), ValueError() if fail == "replaced" else windows()]),
                      patch.object(helper.live, "MEDIA", root), patch.object(helper.live, "TARGET", root),
                      patch.object(helper.live, "preflight", side_effect=ValueError() if fail == "repo" else None),
                      patch.object(helper.live, "digest", return_value="digest"),
                      patch.object(helper.subprocess, "run", side_effect=run),
                      patch.object(helper, "release") as release, patch.object(helper, "cleanup") as cleanup,
                      patch.object(helper.live, "finish") as desktop, patch.object(helper, "finish") as finish):
                    if fail:
                        with self.assertRaises(ValueError):
                            helper.install(request, event, root)
                        desktop.assert_not_called()
                        finish.assert_not_called()
                    else:
                        helper.install(request, event, root)
                        self.assertFalse((root / "creds").exists())
                        desktop.assert_called_once_with("ana")
                        finish.assert_called_once()
                written = fail in ("install", None)
                self.assertEqual(release.called, written)
                self.assertEqual(cleanup.called, written)
                self.assertEqual(stream.getvalue().split(), {"install": ["disk"], None: ["disk", "desktop", "finish"]}
                                 .get(fail, []))
                self.assertEqual(len(calls), {"repo": 0, "config": 1, "replaced": 1}.get(fail, 2))
                if calls:
                    self.assertIn("--dry-run", calls[0])
                if len(calls) == 2:
                    self.assertNotIn("--dry-run", calls[1])


if __name__ == "__main__":
    unittest.main()

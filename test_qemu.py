"""No device reads or installer launches. Every external command is replaced."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from offline_plan import BASE
import prepare_offline as image
import qemu_install as vm


def sample():
    def mib(n):
        return dict(value=n, unit="MiB", sector_size=dict(value=512, unit="B"))

    def part(start, length, fs, mount, flags):
        return dict(status="create", type="primary", dev_path=None, start=mib(start),
                    size=mib(length), fs_type=fs, mountpoint=mount, flags=flags,
                    btrfs=[], mount_options=[])

    config = json.loads(BASE.read_text())
    esp = vm.ESP_MIB
    parts = [part(1, esp, "fat32", "/boot", ["boot", "esp"]), part(1 + esp, 32768 - esp - 2, "ext4", "/", [])]
    disk = dict(config_type="manual_partitioning",
                device_modifications=[dict(device=vm.DEVICE, wipe=True, partitions=parts)])
    config.update(disk_config=disk, custom_commands=[], ntp=False, hostname="guest",
                  timezone="Europe/Madrid", locale_config=dict(kb_layout="es", sys_lang="es_ES", sys_enc="UTF-8"))
    user = dict(username="ana", enc_password="$6$salt$" + "a" * 86, sudo=True)
    return dict(identity="14::" + vm.SERIAL, config=config, creds=dict(users=[user]),
                layout="es", variant="", full_name="Ana")


class VmTests(unittest.TestCase):
    def test_native_release_checks_launcher_and_live_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            live = Path(tmp)
            data = live / "usr/share/nidara-installer"
            (data / "offline").mkdir(parents=True)
            helper = data / "offline/qemu_install.py"
            helper.write_bytes((image.HERE / "qemu_install.py").read_bytes())
            desktop = live / "usr/share/applications/nidara-installer.desktop"
            desktop.parent.mkdir()
            desktop.write_text("Exec=nidara-installer --qemu-offline\n")
            api = data / "qemu-v1.sha256"
            bundle = (b"\x7fELF/run/archiso/bootmnt/nidara/manifest.json\0"
                      b"/usr/share/nidara-installer/offline/qemu_install.py\0")
            for marker in (b"manifest.json", b"qemu_install.py"):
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

    def test_legacy_esp_is_rejected(self):
        request = sample()
        esp, root = request["config"]["disk_config"]["device_modifications"][0]["partitions"]
        self.assertEqual((esp["size"]["value"], root["start"]["value"], root["size"]["value"]),
                         (1024, 1025, 31742))
        esp["size"]["value"], root["start"]["value"], root["size"]["value"] = 512, 513, 32254
        with self.assertRaises(ValueError):
            vm.validate(request, json.loads(BASE.read_text()))

    def test_disk_must_still_be_empty_and_identical(self):
        disk = {"type": "disk", "name": "vda", "serial": vm.SERIAL, "disk-seq": 14,
                "wwn": None, "size": vm.SIZE, "log-sec": 512, "ro": False,
                "mountpoints": [None], "fstype": None, "pttype": None}
        with patch.object(vm, "Path") as path, patch.object(vm, "query") as query:
            path.return_value.resolve.return_value.name = "virtio_blk"
            identity = sample()["identity"]
            for change in [{}, {"serial": "other"}, {"disk-seq": 15}, {"mountpoints": ["/"]},
                           {"children": [{}]}, {"pttype": "gpt"}, {"ro": True}, {"log-sec": 4096}]:
                query.side_effect = [json.dumps({"blockdevices": [disk | change]}), '{"signatures": []}']
                if change:
                    with self.assertRaises(ValueError):
                        vm.check_disk(identity)
                else:
                    vm.check_disk(identity)
            query.side_effect = [json.dumps({"blockdevices": [disk]}), '{"signatures": [{}]}']
            with self.assertRaises(ValueError):
                vm.check_disk(identity)

    def test_keyboard_ids_preserve_case_and_are_never_paths(self):
        base = json.loads(BASE.read_text())
        data = sample()
        data.update(layout="de", variant="T3")
        locale = data["config"]["locale_config"]
        for name in ("lt.baltic", "fr_CH", "tj_alt-UTF8"):
            locale["kb_layout"] = name
            self.assertEqual(vm.validate(data, base), "ana")
        for name in ("../us", "/etc/passwd", "de..map", "us;id", "-x", "a\nb"):
            locale["kb_layout"] = name
            with self.assertRaises(ValueError):
                vm.validate(data, base)
        locale["kb_layout"] = "us"
        for field in ("variant", "layout"):
            with self.assertRaises(ValueError):
                vm.validate(dict(data, **{field: 'us"\n'}), base)

    def test_refuse_other_disk_credentials_or_commands(self):
        base = json.loads(BASE.read_text())
        request = sample()
        self.assertEqual(vm.validate(request, base), "ana")
        for path, value in [
            (("config", "disk_config", "device_modifications", 0, "device"), "/dev/sda"),
            (("config", "disk_config", "device_modifications", 0, "partitions", 1, "mountpoint"), "/etc"),
            (("creds", "users", 0, "username"), "root"),
            (("creds", "users", 0, "enc_password"), "plaintext"),
            (("creds", "root_enc_password"), "other"),
            (("config", "custom_commands"), ["unexpected"]),
            (("config", "mirror_config", "custom_servers"), ["remote"]),
        ]:
            changed = deepcopy(request)
            parent = changed
            for key in path[:-1]:
                parent = parent[key]
            parent[path[-1]] = value
            with self.assertRaises(ValueError):
                vm.validate(changed, base)

    def test_reject_host_before_touching_devices(self):
        with patch.object(vm, "query", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                vm.check_guest()

    def test_preflight_then_recheck_then_real_command_only_in_mock_guest(self):
        for fail in ("repo", "config", "replaced", "install", None):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                helper = root / "offline"
                helper.mkdir()
                (root / "base.json").write_bytes(BASE.read_bytes())
                (helper / "checks.json").write_text('{"manifest.json":"digest"}')
                events = []
                request = sample()
                calls = []

                def run(cmd, **kwargs):
                    if cmd[0] != "archinstall":
                        return
                    calls.append(cmd)
                    self.assertEqual((root / "creds").stat().st_mode & 0o777, 0o600)
                    self.assertEqual(json.loads((root / "creds").read_text()), request["creds"])
                    self.assertTrue(set(vm.live.FLAGS) <= set(cmd))
                    self.assertNotIn("$6$", str(cmd))
                    if fail == ("config" if "--dry-run" in cmd else "install"):
                        raise ValueError("stopped")

                with (patch.object(vm, "HERE", helper),
                      patch.object(vm, "check_guest") as guest,
                      patch.object(vm, "check_disk", side_effect=[None, ValueError() if fail == "replaced" else None]),
                      patch.object(vm.live, "preflight", side_effect=ValueError() if fail == "repo" else None),
                      patch.object(vm.live, "digest", return_value="digest"),
                      patch.object(vm.subprocess, "run", side_effect=run),
                      patch.object(vm, "check_mounts"),
                      patch.object(vm.live, "finish") as desktop,
                      patch.object(vm, "finish") as finish):
                    if fail:
                        with self.assertRaises(ValueError):
                            vm.install(request, events.append, root)
                        desktop.assert_not_called()
                        finish.assert_not_called()
                    else:
                        vm.install(request, events.append, root)
                        self.assertEqual(guest.call_count, 2)
                        self.assertEqual(events, ["check", "install", "desktop", "finish"])
                        self.assertFalse((root / "creds").exists())
                        desktop.assert_called_once_with("ana")
                        finish.assert_called_once()
                    self.assertEqual(len(calls), {"repo": 0, "config": 1, "replaced": 1}.get(fail, 2))
                    if calls:
                        self.assertIn("--dry-run", calls[0])
                    if len(calls) == 2:
                        self.assertNotIn("--dry-run", calls[1])

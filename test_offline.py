import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from offline_plan import BASE, audit, variants
from offline_repo import stage


class OfflineTests(unittest.TestCase):
    def test_driver_matrix(self):
        cases = dict(variants(json.loads(BASE.read_text())))
        self.assertEqual(len(cases), 6)
        for kernel in ("linux", "linux-lts", "linux-zen"):
            self.assertIn(kernel, cases[kernel])
            self.assertNotIn("nvidia-utils", cases[kernel])
            self.assertIn("nvidia-utils", cases[kernel + "+nvidia"])
        self.assertIn("linux-zen-headers", cases["linux-zen+nvidia"])
        self.assertIn("nvidia-open-lts", cases["linux-lts+nvidia"])
        self.assertIn("nvidia-open", cases["linux+nvidia"])

    def test_profile_drift(self):
        for old, new in (("nidara-system", "another-package"),
                         ("yay base-devel", "yay base-devel rust"),
                         ("yay base-devel", "yay"),
                         ("yay base-devel", "base-devel"),
                         ("pacman -Sy --noconfirm", "pacman -Syu --noconfirm"),
                         ("Systemd-boot", "Grub")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                list(variants(json.loads(BASE.read_text().replace(old, new))))

    def test_missing_truncated_and_modified(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            packages = {"sample": dict(filename="file", bytes=2,
                                       sha256=hashlib.sha256(b"ok").hexdigest())}
            self.assertEqual(audit(packages, root), {"sample": "missing"})
            for content, reason in [(b"", "size"), (b"no", "sha256"), (b"ok", None)]:
                (root / "file").write_bytes(content)
                self.assertEqual(audit(packages, root).get("sample"), reason)

    def test_missing_signature_stops_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "file").write_bytes(b"ok")
            manifest = {"packages": {"pkg": dict(repo="core", filename="file")}}
            with self.assertRaisesRegex(ValueError, "missing package or signature"):
                stage(root, manifest, [root], root)
            self.assertFalse((root / "manifest.json").exists())


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.base = json.loads(BASE.read_text())
        self.plan = dict(self.base, disk_config={"config_type": "manual_partitioning"},
                         custom_commands=[], mirror_config=self.base["mirror_config"])
        self.manifest = {"variants": {case: {"roots": roots} for case, roots in variants(self.base)}}

    def test_selected_drivers(self):
        from offline_install import validate_config
        from offline_plan import DRIVERS
        for kernel, drivers in DRIVERS.items():
            config = dict(self.plan, kernels=[kernel])
            validate_config(config, self.manifest, self.base)
            config["packages"] = drivers + ["nvidia-utils", "egl-wayland", "libva-nvidia-driver"]
            validate_config(config, self.manifest, self.base)
            config["packages"] = ["nvidia-utils"]
            with self.assertRaises(ValueError):
                validate_config(config, self.manifest, self.base)

    def test_refuse_network_and_unsupported_plans(self):
        from offline_install import validate_config
        for changes in ({"custom_commands": self.base["custom_commands"]},
                        {"mirror_config": {"optional_repositories": ["multilib"]}},
                        {"packages": ["nidara-installer"]}, {"kernels": ["linux-hardened"]},
                        {"disk_config": None}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_config(dict(self.plan, **changes), self.manifest, self.base)

    def test_media_corruption(self):
        from offline_install import preflight
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checks = {"core.db": hashlib.sha256(b"ok").hexdigest()}
            with self.assertRaises(FileNotFoundError):
                preflight(root, self.plan, checks, self.base)
            (root / "core.db").write_bytes(b"no")
            with self.assertRaisesRegex(ValueError, "damaged offline medium"):
                preflight(root, self.plan, checks, self.base)

    def test_live_sources(self):
        from offline_install import local_config
        text = local_config()
        self.assertNotIn("http", text)
        self.assertNotIn("multilib", text)
        self.assertEqual(text.count("Server = file:///run/archiso/bootmnt/nidara/"), 3)
        self.assertIn("SigLevel = Required DatabaseOptional", text)

    def test_target_handoff_with_mocked_commands(self):
        from unittest.mock import patch
        import offline_install as live
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for directory in ("etc/pacman.d", "var/lib/pacman/sync", "var/log"):
                (root / directory).mkdir(parents=True)
            (root / "etc/arch-release").touch()
            (root / "etc/pacman.d/nidara-mirrorlist").touch()
            (root / "key").write_bytes(b"fixture")
            (root / "online.conf").write_text("normal mirrors")
            db = root / "var/lib/pacman/sync/core.db"
            db.touch()
            with (patch.object(live, "TARGET", root), patch.object(live, "HERE", root),
                  patch.object(live, "KEY", root / "key"),
                  patch.object(live, "mounted_target", return_value=True),
                  patch.object(live.subprocess, "run") as run):
                live.finish("sample")
            calls = [call.args[0] for call in run.call_args_list]
            self.assertIn("--lsign-key", calls[1])
            self.assertEqual(calls[2][-5:], ["nidara-desktop", "nidara-apps", "nidara-system", "yay", "base-devel"])
            self.assertIn("nidara-release", calls[3])
            self.assertEqual(calls[-1][-2:], ["SUDO_USER=sample", "nidara-setup"])
            self.assertFalse(db.exists())
            self.assertEqual((root / "etc/pacman.conf").read_text(), "normal mirrors")

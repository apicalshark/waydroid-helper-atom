#!/usr/bin/env python3
"""Automated unit tests for runtime/waydroid-aio-xapk."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
XAPK_SCRIPT = REPO_ROOT / "runtime" / "waydroid-aio-xapk"


def load_xapk_module():
    loader = importlib.machinery.SourceFileLoader("waydroid_aio_xapk", str(XAPK_SCRIPT))
    spec = importlib.util.spec_from_loader("waydroid_aio_xapk", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["waydroid_aio_xapk"] = module
    loader.exec_module(module)
    return module


xapk = load_xapk_module()


class FakeRunner:
    """Mock subprocess.run capturing invoked ADB commands."""

    def __init__(self, abilist: str = "x86_64,arm64-v8a,armeabi-v7a", fail_on: str | None = None):
        self.abilist = abilist
        self.fail_on = fail_on
        self.commands: list[list[str]] = []

    def __call__(self, cmd, capture_output=True, text=True, check=False):
        cmd_list = list(cmd)
        self.commands.append(cmd_list)
        if "getprop" in cmd_list:
            return subprocess.CompletedProcess(cmd_list, 0, stdout=f"{self.abilist}\n", stderr="")
        if self.fail_on and self.fail_on in cmd_list:
            return subprocess.CompletedProcess(cmd_list, 1, stdout="", stderr="INSTALL_FAILED_TEST")
        return subprocess.CompletedProcess(cmd_list, 0, stdout="Success\n", stderr="")


class TestXapkInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_single_apk_install(self) -> None:
        apk_file = self.tmpdir / "sample.apk"
        apk_file.write_bytes(b"PK\x03\x04fakeapk")

        runner = FakeRunner()
        plan = xapk.install_package(apk_file, serial="192.168.240.10:5555", runner=runner)

        self.assertEqual(plan.package_type, "apk")
        self.assertEqual(
            runner.commands,
            [["adb", "-s", "192.168.240.10:5555", "install", "-r", str(apk_file)]],
        )

    def test_apks_split_selection_prefers_requested_abi(self) -> None:
        apks_file = self.tmpdir / "game.apks"
        with zipfile.ZipFile(apks_file, "w") as zf:
            zf.writestr("base.apk", b"base")
            zf.writestr("split_config.arm64_v8a.apk", b"arm64")
            zf.writestr("split_config.armeabi_v7a.apk", b"armv7")
            zf.writestr("split_config.x86_64.apk", b"x86_64")
            zf.writestr("split_config.xhdpi.apk", b"xhdpi")

        runner = FakeRunner()
        plan = xapk.install_package(
            apks_file,
            serial="192.168.240.11:5555",
            abi="x86_64",
            runner=runner,
        )

        self.assertEqual(plan.package_type, "apks")
        selected_names = [p.name for p in plan.apk_files]
        self.assertEqual(
            selected_names,
            ["base.apk", "split_config.x86_64.apk", "split_config.xhdpi.apk"],
        )
        self.assertEqual(len(runner.commands), 1)
        cmd = runner.commands[0]
        self.assertEqual(cmd[:5], ["adb", "-s", "192.168.240.11:5555", "install-multiple", "-r"])
        self.assertEqual([Path(p).name for p in cmd[5:]], selected_names)

    def test_apkm_split_selection_auto_detects_device_abi(self) -> None:
        apkm_file = self.tmpdir / "app.apkm"
        with zipfile.ZipFile(apkm_file, "w") as zf:
            zf.writestr("base.apk", b"base")
            zf.writestr("config.arm64_v8a.apk", b"arm64")
            zf.writestr("config.x86.apk", b"x86")
            zf.writestr("config.en.apk", b"en")

        runner = FakeRunner(abilist="arm64-v8a,armeabi-v7a")
        plan = xapk.install_package(apkm_file, serial="192.168.241.20:5555", runner=runner)

        self.assertEqual(plan.package_type, "apkm")
        selected_names = [p.name for p in plan.apk_files]
        self.assertEqual(selected_names, ["base.apk", "config.arm64_v8a.apk", "config.en.apk"])
        # First command is getprop ro.product.cpu.abilist, second is install-multiple
        self.assertEqual(
            runner.commands[0],
            ["adb", "-s", "192.168.241.20:5555", "shell", "getprop", "ro.product.cpu.abilist"],
        )
        self.assertEqual(
            runner.commands[1][:5],
            ["adb", "-s", "192.168.241.20:5555", "install-multiple", "-r"],
        )

    def test_xapk_manifest_split_apks_and_obb_push(self) -> None:
        xapk_file = self.tmpdir / "rpg.xapk"
        manifest = {
            "xapk_version": 2,
            "package_name": "com.example.rpg",
            "split_apks": [
                {"file": "com.example.rpg.apk", "id": "base"},
                {"file": "config.arm64_v8a.apk", "id": "config.arm64_v8a"},
                {"file": "config.x86_64.apk", "id": "config.x86_64"},
                {"file": "config.hdpi.apk", "id": "config.hdpi"},
            ],
            "expansions": [
                {
                    "file": "Android/obb/com.example.rpg/main.100.com.example.rpg.obb",
                    "install_location": "EXTERNAL_STORAGE",
                    "install_path": "Android/obb/com.example.rpg/main.100.com.example.rpg.obb",
                }
            ],
        }
        with zipfile.ZipFile(xapk_file, "w") as zf:
            zf.writestr("manifest.json", json.dumps(manifest))
            zf.writestr("com.example.rpg.apk", b"base")
            zf.writestr("config.arm64_v8a.apk", b"arm64")
            zf.writestr("config.x86_64.apk", b"x86_64")
            zf.writestr("config.hdpi.apk", b"hdpi")
            zf.writestr("Android/obb/com.example.rpg/main.100.com.example.rpg.obb", b"obbdata")

        runner = FakeRunner()
        plan = xapk.install_package(
            xapk_file,
            serial="192.168.240.55:5555",
            abi="arm64-v8a",
            runner=runner,
        )

        self.assertEqual(plan.package_type, "xapk")
        self.assertEqual(plan.package_name, "com.example.rpg")
        self.assertEqual(
            [p.name for p in plan.apk_files],
            ["com.example.rpg.apk", "config.arm64_v8a.apk", "config.hdpi.apk"],
        )
        self.assertEqual(len(runner.commands), 3)
        self.assertEqual(
            runner.commands[0][:5],
            ["adb", "-s", "192.168.240.55:5555", "install-multiple", "-r"],
        )
        self.assertEqual(
            runner.commands[1],
            [
                "adb",
                "-s",
                "192.168.240.55:5555",
                "shell",
                "mkdir",
                "-p",
                "/sdcard/Android/obb/com.example.rpg",
            ],
        )
        self.assertEqual(runner.commands[2][:4], ["adb", "-s", "192.168.240.55:5555", "push"])
        self.assertEqual(
            runner.commands[2][5],
            "/sdcard/Android/obb/com.example.rpg/main.100.com.example.rpg.obb",
        )

    def test_xapk_fallback_obb_discovery_without_expansions(self) -> None:
        xapk_file = self.tmpdir / "legacy.xapk"
        with zipfile.ZipFile(xapk_file, "w") as zf:
            zf.writestr("manifest.json", json.dumps({"package_name": "com.example.legacy"}))
            zf.writestr("com.example.legacy.apk", b"base")
            zf.writestr("Android/obb/com.example.legacy/patch.2.com.example.legacy.obb", b"obb")

        runner = FakeRunner()
        plan = xapk.install_package(
            xapk_file, serial="192.168.240.66:5555", abi="x86_64", runner=runner
        )

        self.assertEqual(len(plan.obb_files), 1)
        self.assertEqual(
            plan.obb_files[0][1],
            "/sdcard/Android/obb/com.example.legacy/patch.2.com.example.legacy.obb",
        )
        self.assertEqual(runner.commands[0][3], "install")

    def test_zip_slip_rejected(self) -> None:
        bad_zip = self.tmpdir / "evil.xapk"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../escape.apk", b"evil")

        with self.assertRaises(ValueError):
            xapk.install_package(
                bad_zip, serial="192.168.240.77:5555", abi="x86_64", runner=FakeRunner()
            )

    def test_adb_failure_raises_runtime_error(self) -> None:
        apk_file = self.tmpdir / "fail.apk"
        apk_file.write_bytes(b"fake")

        runner = FakeRunner(fail_on="install")
        with self.assertRaises(RuntimeError):
            xapk.install_package(apk_file, serial="192.168.240.88:5555", runner=runner)

    def test_cli_dry_run_exits_zero(self) -> None:
        apk_file = self.tmpdir / "cli.apk"
        apk_file.write_bytes(b"fake")
        rc = xapk.main(
            ["--serial", "192.168.240.99:5555", "--abi", "x86_64", "--dry-run", str(apk_file)]
        )
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

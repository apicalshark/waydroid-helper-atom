"""Tests for the headless Extensions Engine and `waydroid-aio-bridge run-ext-tx`."""

from __future__ import annotations

import ast
import asyncio
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
APP_DIR = REPO / "app"
EXT_DIR = APP_DIR / "waydroid_aio" / "core" / "extensions"
BRIDGE_SCRIPT = REPO / "runtime" / "waydroid-aio-bridge"

if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def _make_tar_gz(path: Path, members: list[tuple[str, bytes]]) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in members:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return path


def test_bridge_documents_run_ext_tx():
    """runtime/waydroid-aio-bridge must document and dispatch `run-ext-tx`."""
    text = BRIDGE_SCRIPT.read_text(encoding="utf-8")
    assert "run-ext-tx" in text
    assert "cmd_run_ext_tx" in text
    assert "--plan" in text
    # Existing subcommands must remain intact
    for subcmd in (
        "ensure-instance",
        "ensure-instances",
        "stop-instance",
        "stop-all",
        "init-images",
    ):
        assert f"{subcmd})" in text


def test_extension_plan_validator_rejects_path_traversal(tmp_path):
    """validate_tx_plan_paths must accept safe relative paths and reject traversal/absolute paths."""
    from waydroid_aio.core.extensions.manager import validate_tx_plan_paths

    inst_dir = tmp_path / "instances" / "default"
    for sub in ("overlay", "overlay_rw", "data"):
        (inst_dir / sub).mkdir(parents=True, exist_ok=True)

    safe_tar = _make_tar_gz(
        tmp_path / "safe.tar.gz",
        [("system/lib64/libfoo.so", b"ELF"), ("./vendor/etc/foo.conf", b"ok=1\n")],
    )
    src_file = tmp_path / "payload.bin"
    src_file.write_bytes(b"data")

    # Valid plan must pass
    valid_plan = {
        "steps": [
            {"action": "rm_overlay_manifest", "files": ["system/lib64/old.so"]},
            {"action": "extract_overlay", "archive": str(safe_tar)},
            {"action": "rm_overlay_rw", "paths": ["system/priv-app/OldApp"]},
            {"action": "rm_data", "paths": ["app/com.example.old"]},
            {"action": "cp_to_data", "src": str(src_file), "dest": "local/tmp/payload.bin"},
            {"action": "set_props", "set": {"ro.example": "1"}, "remove": ["ro.old"]},
            {"action": "upgrade_offline"},
        ]
    }
    validate_tx_plan_paths(valid_plan, inst_dir)

    # Traversal and absolute paths must all raise ValueError
    malicious_steps = [
        {"action": "rm_overlay_manifest", "files": ["../waydroid.cfg"]},
        {"action": "rm_overlay_manifest", "files": ["system/../../etc/passwd"]},
        {"action": "rm_overlay_manifest", "files": ["/etc/passwd"]},
        {"action": "rm_overlay_rw", "paths": ["../overlay/system/bin/sh"]},
        {"action": "rm_overlay_rw", "paths": ["/etc/shadow"]},
        {"action": "rm_data", "paths": ["../../instances/other/data/app"]},
        {"action": "rm_data", "paths": [str(inst_dir / "data" / "foo")]},
        {"action": "cp_to_data", "src": str(src_file), "dest": "../waydroid.cfg"},
        {"action": "cp_to_data", "src": str(src_file), "dest": "/etc/cron.d/pwn"},
    ]
    for bad_step in malicious_steps:
        with pytest.raises(ValueError):
            validate_tx_plan_paths({"steps": [bad_step]}, inst_dir)

    # Malicious tar archive member with .. or absolute path must raise ValueError
    bad_tar_rel = _make_tar_gz(tmp_path / "bad_rel.tar.gz", [("../escape.txt", b"x")])
    with pytest.raises(ValueError):
        validate_tx_plan_paths(
            {"steps": [{"action": "extract_overlay", "archive": str(bad_tar_rel)}]},
            inst_dir,
        )

    bad_tar_abs = _make_tar_gz(tmp_path / "bad_abs.tar.gz", [("/etc/evil.conf", b"x")])
    with pytest.raises(ValueError):
        validate_tx_plan_paths(
            {"steps": [{"action": "extract_overlay", "archive": str(bad_tar_abs)}]},
            inst_dir,
        )

    # Symlink inside overlay escaping instance_dir must be rejected
    outside = tmp_path / "outside"
    outside.mkdir()
    escape_link = inst_dir / "overlay" / "escape_dir"
    escape_link.symlink_to(outside)
    with pytest.raises(ValueError):
        validate_tx_plan_paths(
            {"steps": [{"action": "rm_overlay_manifest", "files": ["escape_dir/target.txt"]}]},
            inst_dir,
        )

    # Intra-archive symlink traversal (symlink + file under that symlink) must be rejected
    bad_tar_sym = tmp_path / "bad_sym.tar.gz"
    with tarfile.open(bad_tar_sym, "w:gz") as tf:
        sym = tarfile.TarInfo(name="sym_escape")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc"
        tf.addfile(sym)
        child = tarfile.TarInfo(name="sym_escape/evil.conf")
        child.size = 1
        tf.addfile(child, io.BytesIO(b"x"))
    with pytest.raises(ValueError):
        validate_tx_plan_paths(
            {"steps": [{"action": "extract_overlay", "archive": str(bad_tar_sym)}]},
            inst_dir,
        )

    # Top-level jail root symlinks (overlay/data) and symlinked instance_dir must be rejected
    outside_data = tmp_path / "outside_data"
    outside_data.mkdir()
    sym_inst = tmp_path / "instances" / "sym_jail"
    (sym_inst / "overlay").mkdir(parents=True)
    (sym_inst / "overlay_rw").mkdir(parents=True)
    (sym_inst / "data").symlink_to(outside_data)
    with pytest.raises(ValueError):
        validate_tx_plan_paths(
            {"steps": [{"action": "rm_data", "paths": ["app/foo"]}]},
            sym_inst,
        )

    sym_inst_root = tmp_path / "instances" / "sym_root"
    sym_inst_root.symlink_to(outside_data)
    with pytest.raises(ValueError):
        validate_tx_plan_paths(
            {"steps": [{"action": "rm_data", "paths": ["app/foo"]}]},
            sym_inst_root,
        )


def test_extension_manager_has_no_waydroid_cli_reference():
    """app/waydroid_aio/core/extensions/** must have zero gi/waydroid_helper/waydroid-cli refs."""
    assert EXT_DIR.is_dir(), f"Missing extensions directory: {EXT_DIR}"
    expected = {
        "__init__.py",
        "models.py",
        "repository.py",
        "resolver.py",
        "downloader.py",
        "hooks.py",
        "manager.py",
    }
    py_files = sorted(EXT_DIR.rglob("*.py"))
    assert expected.issubset({p.name for p in py_files})

    forbidden_substrings = (
        "waydroid-cli",
        "WAYDROID_CLI_PATH",
        "waydroid_helper",
        "compat_widget",
    )
    forbidden_import_roots = {"gi", "waydroid_helper", "compat_widget"}

    for path in py_files:
        text = path.read_text(encoding="utf-8")
        for token in forbidden_substrings:
            assert token not in text, f"Forbidden reference {token!r} in {path}"
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_import_roots, (
                        f"Forbidden import {alias.name!r} in {path}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden_import_roots, (
                    f"Forbidden from-import {node.module!r} in {path}"
                )


def test_bridge_run_ext_tx_rejects_traversal_plan(tmp_path):
    """waydroid-aio-bridge run-ext-tx must reject traversal/absolute paths before writing."""
    appdir = tmp_path / "AppDir"
    (appdir / "bin").mkdir(parents=True)
    aio_home = tmp_path / "aio-home"
    inst_dir = aio_home / "instances" / "default"
    for sub in ("overlay", "overlay_rw", "data"):
        (inst_dir / sub).mkdir(parents=True)

    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_text("keep", encoding="utf-8")

    # 1. Path traversal plan must fail with non-zero exit and leave sentinel untouched
    bad_plan_rel = tmp_path / "bad_rel.json"
    bad_plan_rel.write_text(
        json.dumps({"steps": [{"action": "rm_data", "paths": ["../../../sentinel.txt"]}]}),
        encoding="utf-8",
    )
    proc_rel = subprocess.run(
        [
            "bash",
            str(BRIDGE_SCRIPT),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "default",
            "--slot",
            "0",
            "--plan",
            str(bad_plan_rel),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_rel.returncode != 0
    assert sentinel.is_file()

    # 2. Absolute path plan must fail with non-zero exit
    bad_plan_abs = tmp_path / "bad_abs.json"
    bad_plan_abs.write_text(
        json.dumps({"steps": [{"action": "rm_overlay_rw", "paths": ["/etc/passwd"]}]}),
        encoding="utf-8",
    )
    proc_abs = subprocess.run(
        [
            "bash",
            str(BRIDGE_SCRIPT),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "default",
            "--slot",
            "0",
            "--plan",
            str(bad_plan_abs),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_abs.returncode != 0

    # 3. Valid plan inside aio_home with --dry-run must pass validation cleanly;
    # a plan outside aio_home must fail closed even in --dry-run.
    cache_plan_dir = aio_home / "cache"
    cache_plan_dir.mkdir(parents=True, exist_ok=True)
    good_plan = cache_plan_dir / "good.json"
    good_plan.write_text(
        json.dumps(
            {
                "steps": [
                    {"action": "rm_overlay_manifest", "files": ["system/lib64/foo.so"]},
                    {"action": "rm_data", "paths": ["app/com.example.foo"]},
                ]
            }
        ),
        encoding="utf-8",
    )
    outside_plan = tmp_path / "outside_good.json"
    outside_plan.write_text(good_plan.read_text(encoding="utf-8"), encoding="utf-8")
    proc_outside = subprocess.run(
        [
            "bash",
            str(BRIDGE_SCRIPT),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "default",
            "--slot",
            "0",
            "--plan",
            str(outside_plan),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_outside.returncode != 0
    proc_good = subprocess.run(
        [
            "bash",
            str(BRIDGE_SCRIPT),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "default",
            "--slot",
            "0",
            "--plan",
            str(good_plan),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_good.returncode == 0, proc_good.stderr

    # 4. Nested symlink escape inside overlay/ must fail bridge validation
    outside = tmp_path / "outside_bridge"
    outside.mkdir()
    (inst_dir / "overlay" / "escape_dir").symlink_to(outside)
    bad_plan_nested_sym = tmp_path / "bad_nested_sym.json"
    bad_plan_nested_sym.write_text(
        json.dumps({"steps": [{"action": "rm_overlay_manifest", "files": ["escape_dir/victim"]}]}),
        encoding="utf-8",
    )
    proc_nested = subprocess.run(
        [
            "bash",
            str(BRIDGE_SCRIPT),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "default",
            "--slot",
            "0",
            "--plan",
            str(bad_plan_nested_sym),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_nested.returncode != 0

    # 5. Malicious tar archive (traversal + intra-archive symlink escape) must fail bridge validation
    bad_tar_sym = tmp_path / "bridge_bad_sym.tar.gz"
    with tarfile.open(bad_tar_sym, "w:gz") as tf:
        sym = tarfile.TarInfo(name="sym_escape")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc"
        tf.addfile(sym)
        child = tarfile.TarInfo(name="sym_escape/evil.conf")
        child.size = 1
        tf.addfile(child, io.BytesIO(b"x"))
    bad_plan_tar = tmp_path / "bad_tar.json"
    bad_plan_tar.write_text(
        json.dumps({"steps": [{"action": "extract_overlay", "archive": str(bad_tar_sym)}]}),
        encoding="utf-8",
    )
    proc_tar = subprocess.run(
        [
            "bash",
            str(BRIDGE_SCRIPT),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "default",
            "--slot",
            "0",
            "--plan",
            str(bad_plan_tar),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_tar.returncode != 0

    # 6. Top-level symlinked jail root (data -> outside) must fail bridge validation
    sym_inst = aio_home / "instances" / "symjail"
    (sym_inst / "overlay").mkdir(parents=True)
    (sym_inst / "overlay_rw").mkdir(parents=True)
    (sym_inst / "data").symlink_to(outside)
    plan_for_sym_jail = tmp_path / "sym_jail_plan.json"
    plan_for_sym_jail.write_text(
        json.dumps({"steps": [{"action": "rm_data", "paths": ["app/foo"]}]}),
        encoding="utf-8",
    )
    proc_sym_jail = subprocess.run(
        [
            "bash",
            str(BRIDGE_SCRIPT),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "symjail",
            "--slot",
            "1",
            "--plan",
            str(plan_for_sym_jail),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_sym_jail.returncode != 0

    # 7. Symlinked instance directory (instances/symroot -> outside) must fail bridge validation
    (aio_home / "instances" / "symroot").symlink_to(outside)
    proc_sym_root = subprocess.run(
        [
            "bash",
            str(BRIDGE_SCRIPT),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "symroot",
            "--slot",
            "2",
            "--plan",
            str(plan_for_sym_jail),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_sym_root.returncode != 0


def test_extension_manager_delegates_tx_to_bridge(tmp_path):
    """ExtensionManager must scope to InstanceConfig and commit via BridgeClient.run_ext_tx."""
    from waydroid_aio.core.bridge_client import BridgeClient
    from waydroid_aio.core.extensions.hooks import ExecutionPlan
    from waydroid_aio.core.extensions.manager import ExtensionManager
    from waydroid_aio.core.extensions.models import InstalledPackage
    from waydroid_aio.core.instance_store import InstanceConfig

    aio_home = tmp_path / "aio"
    cfg = InstanceConfig(id="farm", name="Farm", slot=1)
    inst_dir = cfg.instance_dir(aio_home)
    for sub in ("overlay", "overlay_rw", "data", "helper-config"):
        (inst_dir / sub).mkdir(parents=True)

    calls: list[tuple[str, int, dict]] = []

    class FakeBridge(BridgeClient):
        async def run_ext_tx(self, instance_id: str, slot: int, plan_path: Path) -> str:
            payload = json.loads(plan_path.read_text(encoding="utf-8"))
            calls.append((instance_id, slot, payload))
            return "[TX_STEP 1/1] rm_data\n"

    bridge = FakeBridge(appdir=tmp_path / "AppDir", aio_home=aio_home)
    mgr = ExtensionManager(
        instance_cfg=cfg,
        aio_home=aio_home,
        bridge=bridge,
        host_arch="x86_64",
    )

    pkg = InstalledPackage(
        extension_id="magisk",
        release_id="delta/1.0",
        version="1.0",
        variant="delta",
        package_name="magisk",
        installed_files=["system/bin/magisk"],
    )
    exec_plan = ExecutionPlan(
        host_steps=[{"action": "rm_data", "paths": ["adb/magisk"]}],
    )

    asyncio.run(
        mgr._execute_plan_transactions(
            "magisk",
            "delta/1.0",
            exec_plan,
            new=pkg,
            removed=[],
            host_progress_range=(0.5, 0.9),
        )
    )
    assert len(calls) == 1
    assert calls[0][0] == "farm"
    assert calls[0][1] == 1
    assert calls[0][2]["steps"] == [{"action": "rm_data", "paths": ["adb/magisk"]}]
    assert "magisk" in mgr.installed


def test_apk_package_name_validation_in_manager_and_bridge(tmp_path):
    """rm_apk and clear_apk_data must validate Android package names in both manager and bridge."""
    from waydroid_aio.core.extensions.manager import validate_tx_plan_paths

    appdir = tmp_path / "AppDir"
    (appdir / "bin").mkdir(parents=True)
    aio_home = tmp_path / "aio-home"
    inst_dir = aio_home / "instances" / "default"
    for sub in ("overlay", "overlay_rw", "data"):
        (inst_dir / sub).mkdir(parents=True)

    # Valid package names must pass both validate_tx_plan_paths and bridge --dry-run
    valid_plan = {
        "steps": [
            {"action": "rm_apk", "apks": ["com.example.app_1", "org.microg.gms"]},
            {"action": "clear_apk_data", "apks": ["com.google.android.gms"]},
        ]
    }
    validate_tx_plan_paths(valid_plan, inst_dir)

    (aio_home / "cache").mkdir(parents=True, exist_ok=True)
    valid_plan_file = aio_home / "cache" / "valid_apk.json"
    valid_plan_file.write_text(json.dumps(valid_plan), encoding="utf-8")
    proc_ok = subprocess.run(
        [
            "bash",
            str(BRIDGE_SCRIPT),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "default",
            "--slot",
            "0",
            "--plan",
            str(valid_plan_file),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr

    # Invalid package names (flags, spaces, shell metachars, empty, non-list) must fail both
    invalid_steps = [
        {"action": "rm_apk", "apks": ["-k"]},
        {"action": "rm_apk", "apks": ["--user", "0", "com.example.app"]},
        {"action": "rm_apk", "apks": ["com.example.app;id"]},
        {"action": "rm_apk", "apks": ["com.example.app foo"]},
        {"action": "rm_apk", "apks": [""]},
        {"action": "rm_apk", "apks": "com.example.app"},
        {"action": "clear_apk_data", "apks": ["-f"]},
        {"action": "clear_apk_data", "apks": ["com.example$(id)"]},
        {"action": "clear_apk_data", "apks": [123]},
        {"action": "clear_apk_data"},
    ]
    for idx, bad_step in enumerate(invalid_steps):
        with pytest.raises(ValueError):
            validate_tx_plan_paths({"steps": [bad_step]}, inst_dir)

        bad_plan_file = tmp_path / f"bad_apk_{idx}.json"
        bad_plan_file.write_text(json.dumps({"steps": [bad_step]}), encoding="utf-8")
        proc_bad = subprocess.run(
            [
                "bash",
                str(BRIDGE_SCRIPT),
                "run-ext-tx",
                "--appdir",
                str(appdir),
                "--aio-home",
                str(aio_home),
                "--instance",
                "default",
                "--slot",
                "0",
                "--plan",
                str(bad_plan_file),
                "--dry-run",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_bad.returncode != 0, f"Bridge unexpectedly accepted {bad_step!r}"


def test_seccomp_allowlist_and_cp_to_data_symlink_rejection(tmp_path: Path) -> None:
    """Verify dangerous syscalls and escaping symlinks in cp_to_data are rejected by both layers."""
    from waydroid_aio.core.extensions.manager import validate_tx_plan_paths

    appdir = tmp_path / "appdir"
    (appdir / "bin").mkdir(parents=True)
    aio_home = tmp_path / "aio"
    inst_dir = aio_home / "instances" / "default"
    for sub in ("overlay", "overlay_rw", "data", "lxc"):
        (inst_dir / sub).mkdir(parents=True)
    cache_dir = aio_home / "cache" / "ext-stage"
    cache_dir.mkdir(parents=True)

    # 1. Dangerous syscalls rejected by both local validator and bridge --dry-run
    for dangerous in ("kexec_load", "init_module", "bpf", "mount", "ptrace"):
        plan = {"steps": [{"action": "update_seccomp", "allow": [dangerous]}]}
        with pytest.raises(ValueError, match="disallowed syscall"):
            validate_tx_plan_paths(plan, inst_dir, cache_dir=aio_home / "cache")

        plan_file = tmp_path / f"bad_seccomp_{dangerous}.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        proc = subprocess.run(
            [
                "bash",
                str(BRIDGE_SCRIPT),
                "run-ext-tx",
                "--appdir",
                str(appdir),
                "--aio-home",
                str(aio_home),
                "--instance",
                "default",
                "--slot",
                "0",
                "--plan",
                str(plan_file),
                "--dry-run",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0, f"Bridge unexpectedly allowed dangerous syscall {dangerous}"

    # 2. Allowlisted syscalls pass both local validator and bridge --dry-run
    good_seccomp = {
        "steps": [{"action": "update_seccomp", "allow": ["add_key", "keyctl", "statx"]}]
    }
    validate_tx_plan_paths(good_seccomp, inst_dir, cache_dir=aio_home / "cache")
    good_plan_file = cache_dir / "good_seccomp.json"
    good_plan_file.write_text(json.dumps(good_seccomp), encoding="utf-8")
    proc_ok = subprocess.run(
        [
            "bash",
            str(BRIDGE_SCRIPT),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "default",
            "--slot",
            "0",
            "--plan",
            str(good_plan_file),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr

    # 3. cp_to_data directory containing an escaping symlink is rejected by bridge --dry-run
    evil_dir = cache_dir / "payload_dir"
    evil_dir.mkdir()
    (evil_dir / "escape").symlink_to("/etc/passwd")
    bad_cp_plan = tmp_path / "bad_cp.json"
    bad_cp_plan.write_text(
        json.dumps(
            {"steps": [{"action": "cp_to_data", "src": str(evil_dir), "dest": "media/out"}]}
        ),
        encoding="utf-8",
    )
    proc_cp = subprocess.run(
        [
            "bash",
            str(BRIDGE_SCRIPT),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "default",
            "--slot",
            "0",
            "--plan",
            str(bad_cp_plan),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_cp.returncode != 0, "Bridge unexpectedly accepted cp_to_data with escaping symlink"

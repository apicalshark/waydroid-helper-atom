"""Unit tests for Vertical Slice 1: Host Bridge, privilege boundaries, and D-Bus/Polkit hardening."""

from __future__ import annotations

import asyncio
import stat
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from waydroid_aio.core.bridge_client import BridgeClient, BridgeError
from waydroid_aio.core.instance_store import InstanceConfig


def test_default_socket_path_uses_private_xdg_runtime_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from waydroid_aio.core import host as host_mod

    rt_dir = tmp_path / "xdg-rt"
    rt_dir.mkdir(mode=0o700)
    rt_link = tmp_path / "xdg-rt-link"
    rt_link.symlink_to(rt_dir)
    monkeypatch.setattr(host_mod, "_allowed_user_runtime_root", lambda: rt_dir.resolve())
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt_link))
    aio_a = tmp_path / "aio-a"
    aio_b = tmp_path / "aio-b"
    sock_a = BridgeClient.default_socket_path(aio_home=aio_a)
    sock_b = BridgeClient.default_socket_path(aio_home=aio_b)
    assert sock_a.name == "bridge.sock"
    assert sock_a.parent.parent == rt_dir.resolve() / "waydroid-aio"
    assert sock_a != sock_b
    assert stat.S_IMODE(sock_a.parent.stat().st_mode) == 0o700


def test_default_socket_path_falls_back_when_xdg_runtime_outside_allowed_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside_rt = tmp_path / "outside-rt"
    outside_rt.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(outside_rt))
    aio_home = tmp_path / "aio"
    sock = BridgeClient.default_socket_path(aio_home=aio_home)
    assert sock == aio_home.resolve() / "run" / "bridge.sock"
    assert stat.S_IMODE(sock.parent.stat().st_mode) == 0o700


def test_default_socket_path_falls_back_to_aio_home_when_no_xdg_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    aio_home = tmp_path / "aio"
    sock = BridgeClient.default_socket_path(aio_home=aio_home)
    assert sock == aio_home / "run" / "bridge.sock"
    assert stat.S_IMODE(sock.parent.stat().st_mode) == 0o700


def test_bridge_client_delete_instance_argv(tmp_path: Path) -> None:
    aio_home = tmp_path / "aio"
    client = BridgeClient(
        appdir=Path("/opt/waydroid"),
        aio_home=aio_home,
    )
    cfg = InstanceConfig(id="alpha", name="Alpha", slot=1)
    argv = client.build_argv(
        "delete-instance",
        instance=cfg.id,
        slot=cfg.slot,
        elevate=False,
    )
    assert "delete-instance" in argv
    assert "--aio-home" in argv
    assert str(aio_home) in argv
    assert "--instance" in argv
    assert "alpha" in argv
    assert "--slot" in argv
    assert "1" in argv


def test_bridge_client_cancelled_raises_bridge_error_no_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aio_home = tmp_path / "aio"
    sock = tmp_path / "run" / "bridge.sock"
    sock.parent.mkdir(parents=True, mode=0o700)
    client = BridgeClient(
        appdir=Path("/opt/app"),
        aio_home=aio_home,
        socket_path=sock,
    )

    class _CancelledProc:
        returncode = 126
        stderr = None

        async def wait(self) -> int:
            return 126

    spawn_calls: list[tuple[object, ...]] = []

    async def _fake_exec(*args, **kwargs):
        spawn_calls.append(args)
        return _CancelledProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    async def _run() -> None:
        with pytest.raises(BridgeError) as exc_info:
            await client.stop_all()
        assert exc_info.value.cancelled is True
        assert exc_info.value.returncode == 126
        # Must never fall back to a second pkexec invocation
        assert len(spawn_calls) == 1

    asyncio.run(_run())


def test_bridge_client_timeout_raises_bridge_error_no_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aio_home = tmp_path / "aio"
    sock = tmp_path / "run" / "bridge.sock"
    sock.parent.mkdir(parents=True, mode=0o700)
    client = BridgeClient(
        appdir=Path("/opt/app"),
        aio_home=aio_home,
        socket_path=sock,
    )

    class _HangingProc:
        returncode = None
        stderr = None

        def terminate(self) -> None:
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            return -15

    spawn_calls: list[tuple[object, ...]] = []

    async def _fake_exec(*args, **kwargs):
        spawn_calls.append(args)
        return _HangingProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(return_value=None))

    # Advance monotonic clock rapidly so _ensure_session times out immediately
    t = [0.0]

    def _fast_time() -> float:
        t[0] += 60.0
        return t[0]

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "time", _fast_time)
        with pytest.raises(BridgeError) as exc_info:
            await client._ensure_session()
        assert exc_info.value.timed_out is True
        assert len(spawn_calls) == 1

    asyncio.run(_run())


def test_dbus_policy_is_user_scoped() -> None:
    policy = (REPO_ROOT / "runtime" / "dbus" / "id.waydro.Container.conf").read_text(
        encoding="utf-8"
    )
    assert '<policy context="default">' not in policy
    assert '<policy user="root">' in policy
    assert "@WAYDROID_AIO_USER@" not in policy
    bridge = (REPO_ROOT / "runtime" / "waydroid-aio-bridge").read_text(encoding="utf-8")
    assert "id.waydro.Container.slot${slot}.conf" in bridge
    assert "remove_slot_dbus_policy" in bridge
    apprun = (REPO_ROOT / "runtime" / "AppRun").read_text(encoding="utf-8")
    assert "id.waydro.Container.slot${_slot}.conf" in apprun


def test_polkit_policy_file_exists_and_is_scoped() -> None:
    polkit = REPO_ROOT / "packaging" / "io.github.waydroid_aio.Desktop.bridge.policy"
    assert polkit.is_file()
    content = polkit.read_text(encoding="utf-8")
    assert "io.github.waydroid_aio.Desktop" in content
    assert "org.freedesktop.policykit.exec.path" in content
    assert "waydroid-aio-bridge" in content


def test_dbus_patch_enforces_owner_uid() -> None:
    patch_text = (
        REPO_ROOT / "patches" / "waydroid" / "04-multi-instance-dbus-lxc.patch"
    ).read_text(encoding="utf-8")
    assert "_authorize_sender" in patch_text
    assert "WAYDROID_AIO_OWNER_UID" in patch_text
    assert "get_unix_user" in patch_text
    for method in ("Start", "Stop", "Freeze", "Unfreeze", "GetSession"):
        assert f"def {method}(" in patch_text
    assert patch_text.count("self._authorize_sender(sender, conn)") >= 5


def test_all_waydroid_patches_have_valid_unified_hunk_counts() -> None:
    import re

    patch_files = sorted((REPO_ROOT / "patches").rglob("*.patch"))
    assert patch_files, "Expected at least one patch file under patches/"
    hunk_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
    for patch_file in patch_files:
        lines = patch_file.read_text(encoding="utf-8").splitlines()
        i = 0
        hunk_count = 0
        while i < len(lines):
            match = hunk_re.match(lines[i])
            if match:
                hunk_count += 1
                old_expected = int(match.group(2)) if match.group(2) is not None else 1
                new_expected = int(match.group(4)) if match.group(4) is not None else 1
                hunk_line = i + 1
                i += 1
                old_actual = 0
                new_actual = 0
                while i < len(lines) and not lines[i].startswith(
                    ("@@ ", "diff --git ", "--- ", "+++ ")
                ):
                    line = lines[i]
                    if line.startswith("-"):
                        old_actual += 1
                    elif line.startswith("+"):
                        new_actual += 1
                    elif line.startswith(" ") or line == "":
                        old_actual += 1
                        new_actual += 1
                    elif line.startswith("\\"):
                        pass
                    else:
                        pytest.fail(
                            f"{patch_file.name}:{i + 1}: unexpected diff line prefix {line!r}"
                        )
                    i += 1
                assert (old_actual, new_actual) == (old_expected, new_expected), (
                    f"{patch_file.name}:{hunk_line}: header -{old_expected},+{new_expected} "
                    f"!= actual -{old_actual},+{new_actual}"
                )
            else:
                i += 1
        assert hunk_count > 0, f"{patch_file.name} contained no unified diff hunks"


def test_bridge_script_hardening_invariants() -> None:
    bridge = (REPO_ROOT / "runtime" / "waydroid-aio-bridge").read_text(encoding="utf-8")
    assert "SO_PEERCRED" in bridge
    assert "/run/waydroid-aio/slot-" in bridge
    assert "chown -h" in bridge
    assert "cmd_delete_instance" in bridge
    assert "cleanup_dbus_policy_if_idle" in bridge
    assert "_rollback_failed_start" in bridge
    assert "_pid_matches_cmdline" in bridge


def test_manager_window_defers_pkexec_and_avoids_predictable_tmp_cil() -> None:
    mgr = (
        REPO_ROOT / "app" / "waydroid_aio" / "ui" / "manager" / "instance_manager_window.py"
    ).read_text(encoding="utf-8")
    assert "_init_bridge_session" not in mgr
    assert "/tmp/waydroid-aio-binder.cil" not in mgr


def test_slice1_bridge_security_concurrency_and_cgroup_invariants() -> None:
    bridge = (REPO_ROOT / "runtime" / "waydroid-aio-bridge").read_text(encoding="utf-8")
    # Safe trap handler without SC2064 shell interpolation
    assert "SC2064" not in bridge
    assert "trap '_ensure_single_instance_trap' ERR RETURN" in bridge
    # Root-owned LXC config regeneration & mountinfo validation
    assert "_is_verified_mountpoint" in bridge
    assert "/proc/self/mountinfo" in bridge
    assert "validate_appdir" in bridge
    assert "O_NOFOLLOW" in bridge
    assert "S_ISSOCK" in bridge
    # Concurrent serve with ThreadPoolExecutor, per-slot locks, lockfile, and multi-process leases
    assert "ThreadPoolExecutor" in bridge
    assert "register-lease" in bridge
    assert "release-lease" in bridge
    assert "LOCK_NB" in bridge
    # Fast D-Bus discovery
    assert "NameHasNoOwner" in bridge
    assert "ListNames" in bridge
    assert "seq 0 14" not in bridge
    # Cgroup v2 limits and opt-in Polkit helper
    assert "cmd_apply_limits" in bridge
    assert "/sys/fs/cgroup/lxc.payload.waydroid-slot" in bridge
    assert "cmd_install_polkit_policy" in bridge
    # Dotfile ownership reclamation
    assert ".![!.]*" in bridge or ".[!.]*" in bridge
    # Root-owned tx staging dir
    assert "/run/waydroid-aio" in bridge


def test_slice1_patches_move_lxc_to_runtime_and_fail_closed_dbus() -> None:
    p1 = (REPO_ROOT / "patches" / "waydroid" / "01-instance-root-env.patch").read_text(
        encoding="utf-8"
    )
    p4 = (REPO_ROOT / "patches" / "waydroid" / "04-multi-instance-dbus-lxc.patch").read_text(
        encoding="utf-8"
    )
    assert 'defaults["lxc"] = _aio_runtime_dir + "/lxc"' in p1
    assert "os.replace(tmp_cfg" in p1
    assert "Missing WAYDROID_AIO_OWNER_UID" in p4
    assert "Failed to verify D-Bus sender identity" in p4
    assert 'lxc_path + "/config_session"' in p4


def test_slice1_run_ext_tx_rejects_symlink_waydroid_cfg_and_ini_injection(tmp_path: Path) -> None:
    import json
    import subprocess

    bridge = REPO_ROOT / "runtime" / "waydroid-aio-bridge"
    appdir = tmp_path / "AppDir"
    (appdir / "bin").mkdir(parents=True)
    aio_home = tmp_path / "aio"
    inst_dir = aio_home / "instances" / "inst1"
    for sub in ("overlay", "overlay_rw", "data"):
        (inst_dir / sub).mkdir(parents=True)

    # 1. INI section/newline injection in set_props must fail
    bad_props_plan = aio_home / "bad_props.json"
    bad_props_plan.write_text(
        json.dumps({"steps": [{"action": "set_props", "set": {"foo\n[evil]\nbar": "1"}}]}),
        encoding="utf-8",
    )
    res = subprocess.run(
        [
            "bash",
            str(bridge),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "inst1",
            "--slot",
            "0",
            "--plan",
            str(bad_props_plan),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0

    # 2. Symlinked waydroid.cfg must fail dry-run validation
    outside = tmp_path / "outside.cfg"
    outside.write_text("[waydroid]\n", encoding="utf-8")
    (inst_dir / "waydroid.cfg").symlink_to(outside)
    good_plan = aio_home / "good.json"
    good_plan.write_text(
        json.dumps({"steps": [{"action": "set_props", "set": {"ro.test": "1"}}]}),
        encoding="utf-8",
    )
    res2 = subprocess.run(
        [
            "bash",
            str(bridge),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "inst1",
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
    assert res2.returncode != 0


def test_bridge_client_apply_limits_and_uid_propagation(tmp_path: Path) -> None:
    client = BridgeClient(appdir=Path("/opt/app"), aio_home=tmp_path / "aio")
    argv_limits = client.build_argv("apply-limits", slot=2, cpu_cores=4, ram_mb=4096, eco=True)
    assert argv_limits[2] == "apply-limits"
    assert "--slot" in argv_limits and "2" in argv_limits
    assert "--cpu-cores" in argv_limits and "4" in argv_limits
    assert "--ram-mb" in argv_limits and "4096" in argv_limits
    assert "--eco" in argv_limits and "1" in argv_limits

    argv_stop_all = client.build_argv("stop-all")
    assert "--uid" in argv_stop_all
    assert "--gid" in argv_stop_all


def test_bridge_client_apply_limits_accepts_none_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = BridgeClient(appdir=Path("/opt/app"), aio_home=tmp_path / "aio")
    argv = client.build_argv("apply-limits", slot=1, cpu_cores=None, ram_mb=None, eco=True)
    assert argv[2] == "apply-limits"
    assert argv[argv.index("--slot") + 1] == "1"
    assert argv[argv.index("--cpu-cores") + 1] == "0"
    assert argv[argv.index("--ram-mb") + 1] == "0"
    assert argv[argv.index("--eco") + 1] == "1"

    captured: list[list[str]] = []

    async def _fake_run(cmd: list[str]) -> str:
        captured.append(cmd)
        return ""

    monkeypatch.setattr(client, "_run", _fake_run)
    asyncio.run(client.apply_limits(1, cpu_cores=None, ram_mb=None, eco=True))
    assert len(captured) == 1
    assert captured[0] == argv


def test_validate_images_path_accepts_base_image_generation_symlinks_and_rejects_escapes(
    tmp_path: Path,
) -> None:
    import os
    import subprocess

    from waydroid_aio.core.base_image_service import _commit_generation

    bridge = REPO_ROOT / "runtime" / "waydroid-aio-bridge"
    aio_home = tmp_path / "aio"
    pool_dir = aio_home / "images"
    pool_dir.mkdir(parents=True)

    staged_sys = tmp_path / "staged-system.img"
    staged_vnd = tmp_path / "staged-vendor.img"
    staged_sys.write_bytes(b"SYSIMG")
    staged_vnd.write_bytes(b"VNDIMG")

    gen_dir = _commit_generation(pool_dir, staged_sys, staged_vnd, {"system_type": "VANILLA"})
    uid = str(os.getuid())

    def _run_validate(path: Path, caller_uid: str = uid) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; validate_images_path "$2" "$3" "$4"',
                "--",
                str(bridge),
                str(path),
                str(aio_home),
                caller_uid,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    # 1. Exact layout produced by BaseImageService._commit_generation() must pass
    ok = _run_validate(pool_dir)
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout.strip() == str(pool_dir.resolve())

    # 2. _resolve_pool_gen_file resolves system.img, vendor.img, and image-meta.json into gen_dir
    for name in ("system.img", "vendor.img", "image-meta.json"):
        res = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; _resolve_pool_gen_file "$2" "$3" "$4"',
                "--",
                str(bridge),
                str(pool_dir.resolve()),
                str(pool_dir / name),
                uid,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == str((gen_dir / name).resolve())

    # 3. Wrong caller UID must be rejected
    wrong_uid = str(os.getuid() + 1)
    bad_uid = _run_validate(pool_dir, caller_uid=wrong_uid)
    assert bad_uid.returncode != 0

    # 4. Symlink pointing outside .gen-* (to /tmp or /etc/passwd) must be rejected
    outside = tmp_path / "outside.img"
    outside.write_bytes(b"EVIL")
    (pool_dir / "system.img").unlink()
    (pool_dir / "system.img").symlink_to(outside)
    bad_outside = _run_validate(pool_dir)
    assert bad_outside.returncode != 0

    (pool_dir / "system.img").unlink()
    (pool_dir / "system.img").symlink_to(Path("/etc/passwd"))
    bad_passwd = _run_validate(pool_dir)
    assert bad_passwd.returncode != 0

    # 5. Symlink pointing to a non-regular file (directory) inside .gen-* must be rejected
    subdir = gen_dir / "not-a-file"
    subdir.mkdir()
    (pool_dir / "system.img").unlink()
    (pool_dir / "system.img").symlink_to(subdir)
    bad_dir = _run_validate(pool_dir)
    assert bad_dir.returncode != 0


def test_emulator_window_no_instance_cfg_or_eco_mode_typos() -> None:
    emu = (REPO_ROOT / "app" / "waydroid_aio" / "ui" / "emulator" / "emulator_window.py").read_text(
        encoding="utf-8"
    )
    assert "self.instance_cfg" not in emu
    assert "eco_mode=" not in emu
    assert "eco=self._eco_mode" in emu


def test_slice1_hardened_bridge_and_patch_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Slice 1 security, locking, fast-path, seccomp, and patch invariants."""
    from waydroid_aio.core.instance_service import InstanceService

    bridge = (REPO_ROOT / "runtime" / "waydroid-aio-bridge").read_text(encoding="utf-8")
    assert "resolve_caller_identity()" in bridge
    assert "PKEXEC_UID" in bridge and "SUDO_UID" in bridge
    assert "_dirfd_rmtree()" in bridge
    assert "_dirfd_chown_tree()" in bridge
    assert "restore_instance_config_ownership()" in bridge
    assert "apply_persisted_seccomp_rules()" in bridge
    assert "seccomp_allow.json" in bridge
    assert "class _RWLock:" in bridge
    assert "_run_child_with_timeout(" in bridge
    assert "dbus-policy.lock" in bridge
    assert "local need_init=0" in bridge
    assert 'if [[ "$dir_uid" != "$caller_uid" && "$dir_uid" != "0" ]]' not in bridge
    assert 'run("tar", "-C", "/"' not in bridge
    assert 'run("cp", "-rT"' not in bridge

    p4 = (REPO_ROOT / "patches" / "waydroid" / "04-multi-instance-dbus-lxc.patch").read_text(
        encoding="utf-8"
    )
    assert "_validate_session" in p4
    assert 'clean["waydroid_data"] = tools.config.defaults["data"]' in p4

    p6 = (REPO_ROOT / "patches" / "waydroid" / "06-per-instance-net.patch").read_text(
        encoding="utf-8"
    )
    assert "WAYDROID_AIO_RUNTIME_DIR" in p6
    assert "/run/waydroid-aio/slot-" in p6

    p7 = (REPO_ROOT / "patches" / "waydroid" / "07-prefer-amd-intel-gpu.patch").read_text(
        encoding="utf-8"
    )
    assert "_validate_dri_render_node" in p7
    assert "S_ISCHR" in p7

    svc = InstanceService(instance_id="farm", slot=3)
    assert svc.instance_env()["WAYDROID_AIO_RUNTIME_DIR"] == "/run/waydroid-aio/slot-3"

    # BridgeClient post-session OSError/ConnectionError must raise BridgeError, never re-prompt pkexec
    client = BridgeClient(
        appdir=tmp_path,
        aio_home=tmp_path / "aio",
        socket_path=tmp_path / "bridge.sock",
    )

    async def _ok_ensure() -> bool:
        return True

    async def _broken_call(_argv: list[str]) -> str:
        raise ConnectionError("broken pipe")

    async def _dead_ping() -> bool:
        return False

    async def _forbid_exec(*_a, **_k):
        raise AssertionError("Must not fall back to second pkexec prompt")

    monkeypatch.setattr(client, "_ensure_session", _ok_ensure)
    monkeypatch.setattr(client, "_session_call", _broken_call)
    monkeypatch.setattr(client, "ping_session", _dead_ping)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _forbid_exec)

    with pytest.raises(BridgeError):
        asyncio.run(client._run(["pkexec", "waydroid-aio-bridge", "stop-all"]))
    assert asyncio.run(client.ensure_running()) is True


def test_slice1_and_slice2_security_hardening_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify manifest staging, Polkit digest parity, slot regex, seccomp, and socket bind hardening."""
    import subprocess

    # 1. Packaging manifest + APPIMAGE_EXTRACT_AND_RUN=1 invariant
    packager = (REPO_ROOT / "packaging" / "make-aio-appimage.sh").read_text(encoding="utf-8")
    assert "runtime-manifest.sha256" in packager
    assert "APPIMAGE_EXTRACT_AND_RUN=1" in packager
    assert "fakeroot-tools" in packager

    # 2. AppRun and BridgeClient.resolve_bridge_bin enforce manifest + SHA-256 digest parity
    apprun = (REPO_ROOT / "runtime" / "AppRun").read_text(encoding="utf-8")
    assert "waydroid-aio-runtime.sha256" in apprun
    assert "resolve_bridge_bin" in apprun
    assert "sha256sum" in apprun

    appdir = tmp_path / "appdir"
    (appdir / "bin").mkdir(parents=True)
    bundled_bridge = appdir / "bin" / "waydroid-aio-bridge"
    bundled_bridge.write_text("#!/bin/bash\necho v1\n", encoding="utf-8")
    bundled_bridge.chmod(0o755)

    installed_bridge = tmp_path / "installed-bridge"
    installed_policy = tmp_path / "installed.policy"
    installed_manifest = tmp_path / "installed.sha256"
    installed_bridge.write_text("#!/bin/bash\necho v1\n", encoding="utf-8")
    installed_bridge.chmod(0o755)
    installed_policy.write_text("<policyconfig/>", encoding="utf-8")
    installed_manifest.write_text("0" * 64 + "  bin/waydroid-aio-bridge\n", encoding="utf-8")

    monkeypatch.setattr(BridgeClient, "_POLKIT_BRIDGE_BIN", installed_bridge)
    monkeypatch.setattr(BridgeClient, "_POLKIT_POLICY_FILE", installed_policy)
    monkeypatch.setattr(BridgeClient, "_POLKIT_MANIFEST_FILE", installed_manifest)
    monkeypatch.setattr(
        BridgeClient,
        "_is_verified_root_file",
        classmethod(lambda cls, p, **_kw: p.is_file()),
    )

    client = BridgeClient(appdir=appdir, aio_home=tmp_path / "aio")
    # Matching digest -> uses installed Polkit bridge
    assert client.resolve_bridge_bin() == str(installed_bridge)

    # Mismatched digest (stale installed bridge) -> falls back to bundled bridge
    installed_bridge.write_text("#!/bin/bash\necho stale\n", encoding="utf-8")
    assert client.resolve_bridge_bin() == str(bundled_bridge)

    # Missing manifest -> falls back to bundled bridge even if digest matches
    installed_bridge.write_text("#!/bin/bash\necho v1\n", encoding="utf-8")
    installed_manifest.unlink()
    assert client.resolve_bridge_bin() == str(bundled_bridge)

    # 3. validate_slot rejects leading-zero octal forms and out-of-range slots
    bridge_script = REPO_ROOT / "runtime" / "waydroid-aio-bridge"
    for valid_slot in ("0", "1", "9", "14"):
        proc = subprocess.run(
            ["bash", "-c", f'source "{bridge_script}"; validate_slot "{valid_slot}"'],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Slot {valid_slot} should be valid: {proc.stderr}"
    for bad_slot in ("00", "08", "09", "010", "15", "-1", "abc", ""):
        proc = subprocess.run(
            ["bash", "-c", f'source "{bridge_script}"; validate_slot "{bad_slot}"'],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0, f"Slot {bad_slot!r} should be rejected"

    # 4. Bridge script invariants: staging, atomic install, seccomp root ownership, socket bind
    bridge = bridge_script.read_text(encoding="utf-8")
    assert "set -Eeuo pipefail" in bridge
    assert "_stage_verified_appdir()" in bridge
    assert "_atomic_install_root_file()" in bridge
    assert "SAFE_SECCOMP_ALLOWLIST" in bridge
    assert "os.fchdir(dir_fd)" in bridge
    assert "srv.bind(sock_name)" in bridge
    assert "preserve_root" in bridge

    # 5. D-Bus patch session validation rejects UID 0, foreign GID, and symlinked runtime dir
    p4 = (REPO_ROOT / "patches" / "waydroid" / "04-multi-instance-dbus-lxc.patch").read_text(
        encoding="utf-8"
    )
    assert "os.getgrouplist" in p4
    assert "Symlink component rejected" in p4
    assert "target_uid == 0" in p4
    assert 'clean["waydroid_data"] = tools.config.defaults["data"]' in p4


def test_validate_appdir_polkit_fallback_and_soname_symlink_staging(tmp_path: Path) -> None:
    """Verify Polkit upgrade/fallback does not deadlock on stale manifest and SONAME symlinks stage."""
    import hashlib
    import subprocess

    bridge_script = REPO_ROOT / "runtime" / "waydroid-aio-bridge"
    bridge_text = bridge_script.read_text(encoding="utf-8")

    # 1. Polkit upgrade/fallback condition must key strictly on $self_real == $polkit_bridge
    assert 'if [[ "$self_real" == "$polkit_bridge" ]]; then' in bridge_text
    assert '|| -e "$polkit_manifest"' not in bridge_text

    # 2. Behavioral test of _stage_verified_appdir with SONAME symlinks, '..' in filenames,
    #    and rejection of traversal, symlinked bridge, symlinked parent dir, and escaping leaf symlink.
    appdir = tmp_path / "appdir"
    (appdir / "bin").mkdir(parents=True)
    (appdir / "shared" / "lib").mkdir(parents=True)
    (appdir / "share" / "waydroid-aio").mkdir(parents=True)

    bridge_bin = appdir / "bin" / "waydroid-aio-bridge"
    bridge_bin.write_text("#!/bin/bash\necho bridge-v2\n", encoding="utf-8")
    bridge_bin.chmod(0o755)

    real_lib = appdir / "shared" / "lib" / "libfoo.so.1.2.3"
    real_lib.write_bytes(b"ELF-LIBFOO")
    soname_link = appdir / "shared" / "lib" / "libfoo.so.1"
    soname_link.symlink_to("libfoo.so.1.2.3")
    dotdot_name = appdir / "shared" / "lib" / "foo..bar.so"
    dotdot_name.write_bytes(b"ELF-DOTDOT")

    def _sha256(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    manifest = appdir / "share" / "waydroid-aio" / "runtime-manifest.sha256"
    manifest.write_text(
        f"{_sha256(bridge_bin)}  bin/waydroid-aio-bridge\n"
        f"{_sha256(real_lib)}  shared/lib/libfoo.so.1.2.3\n"
        f"{_sha256(real_lib)}  shared/lib/libfoo.so.1\n"
        f"{_sha256(dotdot_name)}  shared/lib/foo..bar.so\n",
        encoding="utf-8",
    )

    stage_root = tmp_path / "stage-root"

    def _run_stage(
        src_dir: Path, ref_manifest: Path, self_real: Path
    ) -> subprocess.CompletedProcess[str]:
        # Shadow chown and root-only install flags so _stage_verified_appdir can be exercised unprivileged.
        helper = (
            'source "$1"\n'
            "chown() { return 0; }\n"
            "install() {\n"
            "  local -a args=()\n"
            "  while (( $# > 0 )); do\n"
            '    case "$1" in\n'
            "      -o|-g) shift 2 ;;\n"
            '      *) args+=("$1"); shift ;;\n'
            "    esac\n"
            "  done\n"
            '  command install "${args[@]}"\n'
            "}\n"
            '_stage_verified_appdir "$2" "$3" "$4" "$5"\n'
        )
        return subprocess.run(
            [
                "bash",
                "-c",
                helper,
                "--",
                str(bridge_script),
                str(src_dir),
                str(ref_manifest),
                str(self_real),
                str(stage_root),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    ok = _run_stage(appdir, manifest, bridge_bin)
    assert ok.returncode == 0, ok.stderr
    staged_dir = Path(ok.stdout.strip())
    assert staged_dir.is_dir()
    staged_soname = staged_dir / "shared" / "lib" / "libfoo.so.1"
    assert staged_soname.is_file() and not staged_soname.is_symlink()
    assert staged_soname.read_bytes() == b"ELF-LIBFOO"
    assert (staged_dir / "shared" / "lib" / "foo..bar.so").read_bytes() == b"ELF-DOTDOT"

    # Reject path-traversal segments in manifest
    for bad_rel in ("../escape", "shared/../escape", "shared/..", "shared/lib/"):
        bad_manifest = tmp_path / "bad.sha256"
        bad_manifest.write_text(
            f"{_sha256(bridge_bin)}  bin/waydroid-aio-bridge\n{'a' * 64}  {bad_rel}\n",
            encoding="utf-8",
        )
        res = _run_stage(appdir, bad_manifest, bridge_bin)
        assert res.returncode != 0, f"Expected manifest entry {bad_rel!r} to be rejected"

    # Reject escaping leaf symlink
    outside = tmp_path / "outside.so"
    outside.write_bytes(b"OUTSIDE")
    escape_link = appdir / "shared" / "lib" / "escape.so"
    escape_link.symlink_to(outside)
    esc_manifest = tmp_path / "esc.sha256"
    esc_manifest.write_text(
        f"{_sha256(bridge_bin)}  bin/waydroid-aio-bridge\n{_sha256(outside)}  shared/lib/escape.so\n",
        encoding="utf-8",
    )
    res_esc = _run_stage(appdir, esc_manifest, bridge_bin)
    assert res_esc.returncode != 0
    assert "escaping or non-regular symlink" in res_esc.stderr
    escape_link.unlink()

    # Reject symlinked parent directory
    real_parent = appdir / "shared" / "realdir"
    real_parent.mkdir()
    (real_parent / "x.so").write_bytes(b"X")
    sym_parent = appdir / "shared" / "symdir"
    sym_parent.symlink_to("realdir")
    sym_parent_manifest = tmp_path / "symparent.sha256"
    sym_parent_manifest.write_text(
        f"{_sha256(bridge_bin)}  bin/waydroid-aio-bridge\n"
        f"{_sha256(real_parent / 'x.so')}  shared/symdir/x.so\n",
        encoding="utf-8",
    )
    res_sp = _run_stage(appdir, sym_parent_manifest, bridge_bin)
    assert res_sp.returncode != 0
    assert "symlinked parent directory" in res_sp.stderr

    # Reject symlinked bin/waydroid-aio-bridge
    sym_appdir = tmp_path / "sym-appdir"
    (sym_appdir / "bin").mkdir(parents=True)
    real_bridge = sym_appdir / "bin" / "real-bridge"
    real_bridge.write_text("#!/bin/bash\necho real\n", encoding="utf-8")
    real_bridge.chmod(0o755)
    (sym_appdir / "bin" / "waydroid-aio-bridge").symlink_to("real-bridge")
    sym_bridge_manifest = tmp_path / "symbridge.sha256"
    sym_bridge_manifest.write_text(
        f"{_sha256(real_bridge)}  bin/waydroid-aio-bridge\n",
        encoding="utf-8",
    )
    res_sb = _run_stage(sym_appdir, sym_bridge_manifest, real_bridge)
    assert res_sb.returncode != 0
    assert "symlinked bin/waydroid-aio-bridge" in res_sb.stderr


def test_portable_host_and_adb_environment_preserves_portable_xdg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from waydroid_aio.core.host import adb_environment, host_environment

    aio_home = tmp_path / "portable-home"
    aio_home.mkdir()
    monkeypatch.setenv("APPDIR", str(tmp_path / "fake-appdir"))
    monkeypatch.setenv("WAYDROID_AIO_PORTABLE", "1")
    monkeypatch.setenv("WAYDROID_AIO_HOME", str(aio_home))
    monkeypatch.setenv("HOST_HOME", "/home/hostuser")
    monkeypatch.setenv("HOST_XDG_CONFIG_HOME", "/home/hostuser/.config")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(aio_home / "xdg" / "config"))
    monkeypatch.setenv("GSETTINGS_BACKEND", "keyfile")
    monkeypatch.delenv("ANDROID_USER_HOME", raising=False)

    env = host_environment(system_path=True)
    assert env["XDG_CONFIG_HOME"] == str(aio_home / "xdg" / "config")
    assert env["GSETTINGS_BACKEND"] == "keyfile"
    assert env["HOME"] == "/home/hostuser"

    adb_env = adb_environment()
    assert adb_env["ANDROID_USER_HOME"] == str(aio_home / "xdg" / "android")


def test_bridge_validate_instance_path_rejects_symlinked_subdir(tmp_path: Path) -> None:
    import subprocess

    bridge = REPO_ROOT / "runtime" / "waydroid-aio-bridge"
    aio_home = tmp_path / "aio"
    inst = aio_home / "instances" / "default"
    inst.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (inst / "data").symlink_to(outside)

    script = f"source {str(bridge)!r}\nvalidate_instance_path {str(aio_home)!r} default\n"
    res = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "symlink" in res.stderr.lower()


def test_bridge_client_ping_session_rejects_mismatched_aio_home(tmp_path: Path) -> None:
    aio_a = tmp_path / "aio-a"
    aio_b = tmp_path / "aio-b"
    aio_a.mkdir()
    aio_b.mkdir()
    sock = tmp_path / "bridge.sock"
    sock.touch()
    client = BridgeClient(appdir=Path("/opt/waydroid"), aio_home=aio_a, socket_path=sock)

    client._rpc = AsyncMock(  # type: ignore[method-assign]
        return_value={"rc": 0, "aio_home": str(aio_b.resolve())}
    )
    assert asyncio.run(client.ping_session()) is False

    client._rpc = AsyncMock(  # type: ignore[method-assign]
        return_value={"rc": 0, "aio_home": str(aio_a.resolve())}
    )
    assert asyncio.run(client.ping_session()) is True


def test_slice1_path_control_chars_and_symlink_config_rejection(tmp_path: Path) -> None:
    """Verify _assert_safe_path_chars rejects control chars and validate_instance_path rejects config symlinks."""
    import subprocess

    bridge = REPO_ROOT / "runtime" / "waydroid-aio-bridge"

    # 1. Newline / CR / Tab / control characters rejected by _assert_safe_path_chars and _assert_no_symlink_ancestors
    for bad in ("/tmp/a\nb", "/tmp/a\rb", "/tmp/a\tb", "/tmp/a\x1fb"):
        res = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; _assert_no_symlink_ancestors "$2"',
                "--",
                str(bridge),
                bad,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0, f"Expected control-char path {bad!r} to be rejected"

    # 2. Symlinks at waydroid.cfg, waydroid_base.prop, waydroid.prop, and host-permissions/* rejected
    aio_home = tmp_path / "aio"
    inst = aio_home / "instances" / "default"
    (inst / "host-permissions").mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")

    for target in (
        inst / "waydroid.cfg",
        inst / "waydroid_base.prop",
        inst / "waydroid.prop",
        inst / "host-permissions" / "evil.xml",
    ):
        target.symlink_to(outside)
        res = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; validate_instance_path "$2" default',
                "--",
                str(bridge),
                str(aio_home),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0, f"Expected symlink {target} to be rejected"
        target.unlink()


def test_slice1_network_least_privilege_manifest_and_slot_isolation() -> None:
    """Verify nftables drop, non-trusted firewalld, manifest bin/data & etc/lxc, slot ownership, and leases."""
    bridge = (REPO_ROOT / "runtime" / "waydroid-aio-bridge").read_text(encoding="utf-8")
    assert 'iifname "${bridge}" ct state established,related accept' in bridge
    assert 'iifname "${bridge}" drop' in bridge
    assert "--zone=trusted" not in bridge
    assert "--zone=waydroid-aio" in bridge
    assert "claim_slot_owner()" in bridge
    assert "assert_slot_owner()" in bridge
    assert "owner.uid" in bridge
    assert "/run/waydroid-aio/serve-leases" in bridge
    assert (
        '_prune_unreferenced_staged_appdirs "/run/waydroid-aio/staged-appdir" "$appdir"' in bridge
    )
    assert "preserve_ownership: bool = False" in bridge
    assert "preserve_ownership=True" in bridge
    assert "os.O_NONBLOCK" in bridge

    p4 = (REPO_ROOT / "patches" / "waydroid" / "04-multi-instance-dbus-lxc.patch").read_text(
        encoding="utf-8"
    )
    assert "_assert_safe_lxc_path" in p4
    assert "wd_parts = wd.split" in p4
    assert "Wayland display directory must be a non-symlink directory" in p4

    p6 = (REPO_ROOT / "patches" / "waydroid" / "06-per-instance-net.patch").read_text(
        encoding="utf-8"
    )
    assert "ct state established,related accept" in p6
    assert "iifname ${LXC_BRIDGE} drop" in p6

    packager = (REPO_ROOT / "packaging" / "make-aio-appimage.sh").read_text(encoding="utf-8")
    assert 'if [ -d "bin/data" ]' in packager
    assert 'if [ -d "etc/lxc" ]' in packager
    assert "bin/data/" in packager
    assert "etc/lxc/" in packager


def test_slice1_run_ext_tx_fails_fast_on_missing_cp_to_data_and_bad_hardlink(
    tmp_path: Path,
) -> None:
    """Verify validate_plan fails fast on missing cp_to_data source and invalid extract_overlay hardlinks."""
    import io
    import json
    import subprocess
    import tarfile

    bridge = REPO_ROOT / "runtime" / "waydroid-aio-bridge"
    appdir = tmp_path / "AppDir"
    (appdir / "bin").mkdir(parents=True)
    aio_home = tmp_path / "aio"
    inst_dir = aio_home / "instances" / "inst1"
    for sub in ("overlay", "overlay_rw", "data"):
        (inst_dir / sub).mkdir(parents=True)
    cache_dir = aio_home / "cache"
    cache_dir.mkdir(parents=True)

    # 1. Missing cp_to_data source must fail fast in dry-run
    missing_plan = cache_dir / "missing_cp.json"
    missing_plan.write_text(
        json.dumps(
            {
                "steps": [
                    {
                        "action": "cp_to_data",
                        "src": str(cache_dir / "does-not-exist.bin"),
                        "dest": "local/tmp/out.bin",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    res_cp = subprocess.run(
        [
            "bash",
            str(bridge),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "inst1",
            "--slot",
            "0",
            "--plan",
            str(missing_plan),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_cp.returncode != 0
    assert "does not exist" in res_cp.stderr

    # 2. Hardlink targeting missing file in extract_overlay must fail
    bad_hl_tar = cache_dir / "bad_hl.tar.gz"
    with tarfile.open(bad_hl_tar, "w:gz") as tf:
        hl = tarfile.TarInfo(name="system/bin/link")
        hl.type = tarfile.LNKTYPE
        hl.linkname = "system/bin/nonexistent"
        tf.addfile(hl)
    bad_hl_plan = cache_dir / "bad_hl.json"
    bad_hl_plan.write_text(
        json.dumps({"steps": [{"action": "extract_overlay", "archive": str(bad_hl_tar)}]}),
        encoding="utf-8",
    )
    res_hl = subprocess.run(
        [
            "bash",
            str(bridge),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "inst1",
            "--slot",
            "0",
            "--plan",
            str(bad_hl_plan),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_hl.returncode != 0
    assert "hardlink" in res_hl.stderr.lower()

    # 3. Valid hardlink targeting regular file in same archive must pass
    good_hl_tar = cache_dir / "good_hl.tar.gz"
    with tarfile.open(good_hl_tar, "w:gz") as tf:
        reg = tarfile.TarInfo(name="system/bin/real")
        reg.size = 3
        tf.addfile(reg, io.BytesIO(b"abc"))
        hl = tarfile.TarInfo(name="system/bin/link")
        hl.type = tarfile.LNKTYPE
        hl.linkname = "system/bin/real"
        tf.addfile(hl)
    good_hl_plan = cache_dir / "good_hl.json"
    good_hl_plan.write_text(
        json.dumps({"steps": [{"action": "extract_overlay", "archive": str(good_hl_tar)}]}),
        encoding="utf-8",
    )
    res_good = subprocess.run(
        [
            "bash",
            str(bridge),
            "run-ext-tx",
            "--appdir",
            str(appdir),
            "--aio-home",
            str(aio_home),
            "--instance",
            "inst1",
            "--slot",
            "0",
            "--plan",
            str(good_hl_plan),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_good.returncode == 0, res_good.stderr


def test_slice1_cross_slot_isolation_serialized_firewalld_init_images_and_leases() -> None:
    """Verify cross-slot drops, firewalld.lock + idle cleanup, init-images ownership, atomic serve leases, and gi manifest."""
    bridge = (REPO_ROOT / "runtime" / "waydroid-aio-bridge").read_text(encoding="utf-8")
    p6 = (REPO_ROOT / "patches" / "waydroid" / "06-per-instance-net.patch").read_text(
        encoding="utf-8"
    )
    packager = (REPO_ROOT / "packaging" / "make-aio-appimage.sh").read_text(encoding="utf-8")

    # Cross-slot forward drop rules in both bridge and patch
    assert 'iifname "${bridge}" oifname "waydroid*" drop' in bridge
    assert 'iifname "waydroid*" oifname "${bridge}" drop' in bridge
    assert 'iifname ${LXC_BRIDGE} oifname "waydroid*" drop;' in p6
    assert 'iifname "waydroid*" oifname ${LXC_BRIDGE} drop;' in p6

    # Serialized firewalld lifecycle with cross-slot isolation & idle zone cleanup
    assert "/run/waydroid-aio/firewalld.lock" in bridge
    assert "--remove-forward" in bridge
    assert "--add-forward" not in bridge
    assert "waydroid-aio-isolate" in bridge
    assert "--delete-zone=waydroid-aio" in bridge
    assert "--list-interfaces" in bridge

    # cmd_init_images enforces slot ownership and uses ephemeral runtime dir with early trap
    init_idx = bridge.index("cmd_init_images()")
    next_fn = bridge.index("cmd_run_ext_tx()", init_idx)
    init_block = bridge[init_idx:next_fn]
    assert 'assert_slot_owner "$slot" "$uid"' in init_block
    assert "mktemp -d /run/waydroid-aio/.init-images-slotXXXXXX" in init_block
    assert init_block.index('assert_slot_owner "$slot" "$uid"') < init_block.index(
        'mkdir -p "$target_images"'
    )
    assert init_block.index("trap '_init_images_reclaim' EXIT") < init_block.index(
        'mkdir -p "$target_images"'
    )

    # cmd_serve publishes serve leases atomically under .stage.lock and fails closed
    serve_idx = bridge.index("serve_lease_dir = ")
    serve_block = bridge[serve_idx:]
    assert ".stage.lock" in serve_block
    assert "os.fsync(serve_lease_fd)" in serve_block
    assert "os.replace(serve_lease_tmp, serve_lease_path)" in serve_block
    assert "sys.exit(1)" in serve_block

    # Runtime manifest includes site-packages/gi and headless typelibs
    assert "-path '*/site-packages/gi'" not in packager
    assert "GLib-*.typelib" in packager
    assert "GObject-*.typelib" in packager
    assert "Gio-*.typelib" in packager
    assert "GModule-*.typelib" in packager


def test_validate_appdir_fails_closed_on_sha256_mismatch_without_falling_through_to_root_bin(
    tmp_path: Path,
) -> None:
    """Verify validate_appdir aborts on _stage_verified_appdir failure and never checks /bin."""
    import hashlib
    import os
    import subprocess

    bridge_script = REPO_ROOT / "runtime" / "waydroid-aio-bridge"
    packager_text = (REPO_ROOT / "packaging" / "make-aio-appimage.sh").read_text(encoding="utf-8")

    # 1. Packager deduplicates .env BEFORE manifest generation and re-verifies AFTER --make-appimage
    dedup_idx = packager_text.index("awk '!seen[$0]++'")
    gen_idx = packager_text.index('manifest_rel="share/waydroid-aio/runtime-manifest.sha256"')
    pack_idx = packager_text.index('"$QUICK_SHARUN" --make-appimage')
    reverify_idx = packager_text.index("runtime manifest verification failed after --make-appimage")
    assert dedup_idx < gen_idx < pack_idx < reverify_idx

    # 2. Simulate an AppDir whose .env was mutated after runtime-manifest.sha256 was generated
    appdir = tmp_path / "AppDir"
    (appdir / "bin").mkdir(parents=True)
    (appdir / "share" / "waydroid-aio").mkdir(parents=True)
    bridge_bin = appdir / "bin" / "waydroid-aio-bridge"
    bridge_bin.write_text("#!/bin/bash\necho bridge\n", encoding="utf-8")
    bridge_bin.chmod(0o755)
    env_file = appdir / ".env"
    env_file.write_text("FOO=1\nFOO=1\n", encoding="utf-8")

    def _sha256(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    manifest = appdir / "share" / "waydroid-aio" / "runtime-manifest.sha256"
    manifest.write_text(
        f"{_sha256(bridge_bin)}  bin/waydroid-aio-bridge\n{_sha256(env_file)}  .env\n",
        encoding="utf-8",
    )
    # Mutate .env after manifest generation (as quick-sharun _sort_env_file used to do)
    env_file.write_text("FOO=1\n", encoding="utf-8")

    stage_root = tmp_path / "stage-root"
    caller_uid = os.getuid()
    helper = (
        'source "$1"\n'
        "chown() { return 0; }\n"
        "install() {\n"
        "  local -a args=()\n"
        "  while (( $# > 0 )); do\n"
        '    case "$1" in\n'
        "      -o|-g) shift 2 ;;\n"
        '      *) args+=("$1"); shift ;;\n'
        "    esac\n"
        "  done\n"
        '  command install "${args[@]}"\n'
        "}\n"
        # Call validate_appdir inside command substitution just like cmd_ensure_instances does,
        # forcing the root staging branch via EUID=0 simulation in a wrapper.
        f'stage_root_override="{stage_root}"\n'
        "_orig_stage=$(declare -f _stage_verified_appdir)\n"
        'eval "${_orig_stage/\\/run\\/waydroid-aio\\/staged-appdir/$stage_root_override}"\n'
        'resolved="$(_stage_verified_appdir "$2" "$3" "$4" "$5")" || exit $?\n'
        '[[ -n "$resolved" ]] || exit 99\n'
    )
    res = subprocess.run(
        [
            "bash",
            "-c",
            helper,
            "--",
            str(bridge_script),
            str(appdir),
            str(manifest),
            str(bridge_bin),
            str(stage_root),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "Staged --appdir failed SHA-256 manifest verification" in res.stderr
    assert ".env" in res.stderr
    assert "Refusing symlinked bin/ in --appdir: /bin" not in res.stderr

    # 3. Also test validate_appdir itself inside command substitution $(validate_appdir ...)
    #    with a failing _stage_verified_appdir stub to prove it never falls through to /bin
    patched_bridge = tmp_path / "bridge-test.sh"
    patched_bridge.write_text(
        bridge_script.read_text(encoding="utf-8").replace(
            'if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then',
            'if [[ "${FAKE_EUID:-1}" -eq 0 ]]; then',
        ),
        encoding="utf-8",
    )
    validate_helper = (
        'source "$1"\n'
        'PKEXEC_UID="' + str(caller_uid) + '"\n'
        "FAKE_EUID=0\n"
        '_stage_verified_appdir() { die "Staged --appdir failed SHA-256 manifest verification."; }\n'
        'out="$(validate_appdir "$2")"\n'
        'printf "OUT=%s\\n" "$out"\n'
    )
    res_val = subprocess.run(
        ["bash", "-c", validate_helper, str(bridge_bin), str(patched_bridge), str(appdir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_val.returncode != 0
    assert "Staged --appdir failed SHA-256 manifest verification" in res_val.stderr
    assert "Refusing symlinked bin/ in --appdir: /bin" not in res_val.stderr
    assert "OUT=" not in res_val.stdout


def test_pyc_bytecode_excluded_from_manifest_and_staged_appdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify __pycache__/*.pyc files never break or bypass manifest verification."""
    import hashlib
    import subprocess

    from waydroid_aio.core.host import bundled_environment

    bridge_script = REPO_ROOT / "runtime" / "waydroid-aio-bridge"
    packager_text = (REPO_ROOT / "packaging" / "make-aio-appimage.sh").read_text(encoding="utf-8")
    apprun_text = (REPO_ROOT / "runtime" / "AppRun").read_text(encoding="utf-8")
    bridge_text = bridge_script.read_text(encoding="utf-8")

    # 1. Packaging strips __pycache__/*.pyc/*.pyo from WAYDROID_STAGE, sets PYTHONDONTWRITEBYTECODE=1
    #    in .env before manifest generation, excludes bytecode from manifest, and asserts none exist.
    strip_idx = packager_text.index("find \"$WAYDROID_STAGE\" -type d -name '__pycache__'")
    copy_idx = packager_text.index('cp -a --remove-destination "$WAYDROID_STAGE/." "$APPDIR/bin/"')
    pybc_idx = packager_text.index("PYTHONDONTWRITEBYTECODE=1")
    gen_idx = packager_text.index('manifest_rel="share/waydroid-aio/runtime-manifest.sha256"')
    assert strip_idx < copy_idx < pybc_idx < gen_idx
    assert "__pycache__|__pycache__/*|*/__pycache__|*/__pycache__/*|*.pyc|*.pyo" in packager_text
    assert "runtime manifest must not contain Python bytecode" in packager_text

    # 2. AppRun, waydroid-aio-bridge, and bundled_environment() set PYTHONDONTWRITEBYTECODE=1
    assert "export PYTHONDONTWRITEBYTECODE=1" in apprun_text
    assert "export PYTHONDONTWRITEBYTECODE=1" in bridge_text

    monkeypatch.setenv("APPDIR", str(tmp_path / "fake-appdir"))
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    b_env = bundled_environment()
    assert b_env.get("PYTHONDONTWRITEBYTECODE") == "1"

    # 3. Behavioral test of _stage_verified_appdir with mutated .pyc files in src_appdir
    appdir = tmp_path / "AppDir"
    (appdir / "bin" / "tools" / "actions" / "__pycache__").mkdir(parents=True)
    (appdir / "bin" / "tools" / "config" / "__pycache__").mkdir(parents=True)
    (appdir / "lib" / "python3.14" / "site-packages" / "gi" / "__pycache__").mkdir(parents=True)
    (appdir / "share" / "waydroid-aio").mkdir(parents=True)

    bridge_bin = appdir / "bin" / "waydroid-aio-bridge"
    bridge_bin.write_text("#!/bin/bash\necho bridge\n", encoding="utf-8")
    bridge_bin.chmod(0o755)

    cm_py = appdir / "bin" / "tools" / "actions" / "container_manager.py"
    cm_py.write_text("VALUE = 1\n", encoding="utf-8")
    cfg_py = appdir / "bin" / "tools" / "config" / "__init__.py"
    cfg_py.write_text("CFG = True\n", encoding="utf-8")
    gi_py = appdir / "lib" / "python3.14" / "site-packages" / "gi" / "__init__.py"
    gi_py.write_text("# gi\n", encoding="utf-8")

    # Mutated/stale bytecode present in user-owned AppDir (e.g. written at runtime)
    cm_pyc = (
        appdir / "bin" / "tools" / "actions" / "__pycache__" / "container_manager.cpython-314.pyc"
    )
    cm_pyc.write_bytes(b"\x00MUTATED_PYC")
    cfg_pyc = appdir / "bin" / "tools" / "config" / "__pycache__" / "__init__.cpython-314.pyc"
    cfg_pyc.write_bytes(b"\x00MUTATED_CFG_PYC")
    gi_pyc = (
        appdir
        / "lib"
        / "python3.14"
        / "site-packages"
        / "gi"
        / "__pycache__"
        / "__init__.cpython-314.pyc"
    )
    gi_pyc.write_bytes(b"\x00MUTATED_GI_PYC")

    def _sha256(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    manifest = appdir / "share" / "waydroid-aio" / "runtime-manifest.sha256"
    manifest.write_text(
        f"{_sha256(bridge_bin)}  bin/waydroid-aio-bridge\n"
        f"{_sha256(cm_py)}  bin/tools/actions/container_manager.py\n"
        f"{_sha256(cfg_py)}  bin/tools/config/__init__.py\n"
        f"{_sha256(gi_py)}  lib/python3.14/site-packages/gi/__init__.py\n",
        encoding="utf-8",
    )

    stage_root = tmp_path / "stage-root"

    def _run_stage(
        src_dir: Path,
        ref_manifest: Path,
        self_real: Path,
        *,
        mock_root_stat: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        stat_override = ""
        if mock_root_stat:
            stat_override = (
                "stat() {\n"
                '  if [[ "$1" == "-c" && "$2" == "%u" ]]; then printf "0\\n"; return 0; fi\n'
                '  if [[ "$1" == "-c" && "$2" == "%a" ]]; then printf "755\\n"; return 0; fi\n'
                '  command stat "$@"\n'
                "}\n"
            )
        helper = (
            'source "$1"\n'
            "chown() { return 0; }\n"
            "install() {\n"
            "  local -a args=()\n"
            "  while (( $# > 0 )); do\n"
            '    case "$1" in\n'
            "      -o|-g) shift 2 ;;\n"
            '      *) args+=("$1"); shift ;;\n'
            "    esac\n"
            "  done\n"
            '  command install "${args[@]}"\n'
            "}\n"
            f"{stat_override}"
            '_stage_verified_appdir "$2" "$3" "$4" "$5"\n'
        )
        return subprocess.run(
            [
                "bash",
                "-c",
                helper,
                "--",
                str(bridge_script),
                str(src_dir),
                str(ref_manifest),
                str(self_real),
                str(stage_root),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    # Staging must succeed despite .pyc files in src_appdir, and stage_dir must contain zero bytecode.
    ok = _run_stage(appdir, manifest, bridge_bin)
    assert ok.returncode == 0, ok.stderr
    staged_dir = Path(ok.stdout.strip())
    assert (staged_dir / "bin" / "tools" / "actions" / "container_manager.py").is_file()
    assert not list(staged_dir.rglob("__pycache__"))
    assert not list(staged_dir.rglob("*.pyc"))
    assert not list(staged_dir.rglob("*.pyo"))

    # 4. Reject manifests that attempt to include Python bytecode
    for bad_entry, bad_file in (
        ("bin/tools/actions/__pycache__/container_manager.cpython-314.pyc", cm_pyc),
        ("bin/tools/actions/evil.pyo", cm_pyc),
    ):
        bad_manifest = tmp_path / "bad-pyc.sha256"
        bad_manifest.write_text(
            f"{_sha256(bridge_bin)}  bin/waydroid-aio-bridge\n{_sha256(bad_file)}  {bad_entry}\n",
            encoding="utf-8",
        )
        res_bad = _run_stage(appdir, bad_manifest, bridge_bin)
        assert res_bad.returncode != 0
        assert "Refusing Python bytecode entry in runtime manifest" in res_bad.stderr

    # 5. If an unverified .pyc is planted in a cached stage_dir, reuse must reject and rebuild it
    planted_dir = staged_dir / "bin" / "tools" / "actions" / "__pycache__"
    planted_dir.mkdir(parents=True)
    planted_pyc = planted_dir / "container_manager.cpython-314.pyc"
    planted_pyc.write_bytes(b"ROGUE_BYTECODE")
    rebuilt = _run_stage(appdir, manifest, bridge_bin, mock_root_stat=True)
    assert rebuilt.returncode == 0, rebuilt.stderr
    assert not planted_pyc.exists()
    assert not list(staged_dir.rglob("*.pyc"))

    # 6. Tampered .py source file must still fail verification with English FAILED (LC_ALL=C)
    cm_py.write_text("VALUE = 999  # tampered\n", encoding="utf-8")
    tampered = _run_stage(appdir, manifest, bridge_bin)
    assert tampered.returncode != 0
    assert "Staged --appdir failed SHA-256 manifest verification" in tampered.stderr
    assert "bin/tools/actions/container_manager.py: FAILED" in tampered.stderr


def test_dbus_validate_session_accepts_all_session_manager_fields_and_rejects_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Execute _validate_session from patch 04 against all 14 upstream session fields and attack vectors."""
    import os
    import pwd
    import socket
    import textwrap
    import types

    p4_lines = (
        (REPO_ROOT / "patches" / "waydroid" / "04-multi-instance-dbus-lxc.patch")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    method_lines: list[str] = []
    capturing = False
    for line in p4_lines:
        if line.startswith("+    def _validate_session("):
            capturing = True
        elif capturing and line.startswith("+    def "):
            break
        if capturing and line.startswith("+"):
            method_lines.append(line[1:])
    assert method_lines, "Failed to extract _validate_session from 04-multi-instance-dbus-lxc.patch"

    class FakeDBusException(Exception):
        def __init__(self, name: str, message: str) -> None:
            super().__init__(f"{name}: {message}")
            self.dbus_name = name
            self.dbus_message = message

    fake_dbus = types.SimpleNamespace(
        exceptions=types.SimpleNamespace(DBusException=FakeDBusException)
    )
    fake_tools = types.SimpleNamespace(
        config=types.SimpleNamespace(
            defaults={
                "work": "/var/lib/waydroid-aio/instances/default",
                "data": "/var/lib/waydroid-aio/instances/default/data",
            }
        )
    )
    ns: dict[str, object] = {"os": os, "dbus": fake_dbus, "tools": fake_tools}
    exec(textwrap.dedent("\n".join(method_lines)), ns)
    validate_session = ns["_validate_session"]
    assert callable(validate_session)

    # Create a real directory + Unix sockets under tmp_path and map /run/user/1000 -> fake_run_user.
    fake_uid = 1000
    fake_gid = 1000
    fake_run_user = tmp_path / "run_user_1000"
    wl_subdir = fake_run_user / "aio-kgxkatbr"
    pulse_dir = fake_run_user / "pulse"
    wl_subdir.mkdir(parents=True)
    pulse_dir.mkdir(parents=True)

    wl_sock_path = wl_subdir / "wayland-0"
    pa_sock_path = pulse_dir / "native"
    wl_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    pa_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        wl_sock.bind(str(wl_sock_path))
        pa_sock.bind(str(pa_sock_path))

        real_lstat = os.lstat
        real_realpath = os.path.realpath
        real_islink = os.path.islink

        def _map_path(path: str) -> str:
            prefix = f"/run/user/{fake_uid}"
            if path == prefix:
                return str(fake_run_user)
            if path.startswith(prefix + "/"):
                return str(fake_run_user) + path[len(prefix) :]
            return path

        def _fake_lstat(path: str) -> os.stat_result:
            st = real_lstat(_map_path(str(path)))
            # Rewrite st_uid to fake_uid so ownership checks pass regardless of sandbox UID.
            vals = list(st)
            vals[4] = fake_uid
            return os.stat_result(vals)

        def _fake_realpath(path: str) -> str:
            p = str(path)
            mapped = _map_path(p)
            if mapped != p:
                resolved = real_realpath(mapped)
                base = str(fake_run_user)
                if resolved == base:
                    return f"/run/user/{fake_uid}"
                if resolved.startswith(base + "/"):
                    return f"/run/user/{fake_uid}" + resolved[len(base) :]
            return real_realpath(p)

        def _fake_islink(path: str) -> bool:
            p = str(path)
            mapped = _map_path(p)
            if mapped != p:
                return real_islink(mapped)
            return real_islink(p)

        monkeypatch.setattr(os, "lstat", _fake_lstat)
        monkeypatch.setattr(os.path, "realpath", _fake_realpath)
        monkeypatch.setattr(os.path, "islink", _fake_islink)
        monkeypatch.setattr(
            pwd,
            "getpwuid",
            lambda uid: pwd.struct_passwd(
                ("alice", "x", fake_uid, fake_gid, "Alice", "/home/alice", "/bin/bash")
            ),
        )
        monkeypatch.setattr(os, "getgrouplist", lambda user, gid: [fake_gid, 1001])

        # Exact 14-key payload produced by upstream tools/config/__init__.py + session_manager.py
        base_session: dict[str, str] = {
            "user_name": "alice",
            "user_id": str(fake_uid),
            "group_id": str(fake_gid),
            "host_user": "/home/alice",
            "pid": "73398",
            "xdg_data_home": "/home/alice/.local/share",
            "xdg_runtime_dir": f"/run/user/{fake_uid}",
            "wayland_display": "aio-kgxkatbr/wayland-0",
            "pulse_runtime_path": f"/run/user/{fake_uid}/pulse",
            "state": "STOPPED",
            "lcd_density": "240",
            "background_start": "true",
            "waydroid_user_state": "/attacker/injected/state",
            "waydroid_data": "/attacker/injected/data",
        }

        cleaned = validate_session(None, base_session, fake_uid, fake_uid)
        assert cleaned["pid"] == "73398"
        assert cleaned["user_name"] == "alice"
        assert cleaned["wayland_display"] == "aio-kgxkatbr/wayland-0"
        assert cleaned["xdg_runtime_dir"] == f"/run/user/{fake_uid}"
        assert cleaned["pulse_runtime_path"] == f"/run/user/{fake_uid}/pulse"
        assert cleaned["waydroid_user_state"] == "/var/lib/waydroid-aio/instances/default"
        assert cleaned["waydroid_data"] == "/var/lib/waydroid-aio/instances/default/data"

        # Invalid/malicious session payloads must be rejected with InvalidArgs
        bad_cases: list[tuple[dict[str, str], str]] = [
            ({**base_session, "evil_field": "1"}, "Disallowed session field"),
            (
                {k: v for k, v in base_session.items() if k != "pid"},
                "Invalid numeric session field: pid",
            ),
            ({**base_session, "pid": ""}, "Invalid numeric session field: pid"),
            ({**base_session, "pid": "0"}, "Invalid numeric session field: pid"),
            ({**base_session, "pid": "-1"}, "Invalid numeric session field: pid"),
            ({**base_session, "pid": "0123"}, "Invalid numeric session field: pid"),
            ({**base_session, "pid": "abc"}, "Invalid numeric session field: pid"),
            ({**base_session, "pid": "\u00b2"}, "Invalid numeric session field: pid"),
            ({**base_session, "user_name": "root"}, "does not match UID"),
            ({**base_session, "background_start": "yes"}, "Invalid background_start"),
            ({**base_session, "state": "HACKED"}, "Invalid session state"),
            ({**base_session, "lcd_density": "-10"}, "Invalid lcd_density"),
            ({**base_session, "lcd_density": "\u00b2"}, "Invalid lcd_density"),
            ({**base_session, "host_user": "relative/home"}, "Invalid path for host_user"),
            ({**base_session, "host_user": "/home/../etc"}, "Invalid path for host_user"),
            ({**base_session, "xdg_data_home": "relative/share"}, "Invalid path for xdg_data_home"),
            (
                {**base_session, "xdg_data_home": "/home/alice/../etc"},
                "Invalid path for xdg_data_home",
            ),
            ({**base_session, "user_id": "0"}, "not permitted"),
            ({**base_session, "group_id": "9999"}, "not a valid group"),
            ({**base_session, "wayland_display": "../wayland-0"}, "Invalid wayland_display"),
            ({**base_session, "wayland_display": "/tmp/wayland-0"}, "Invalid wayland_display"),
            ({**base_session, "wayland_display": "wayland-0\nfoo"}, "forbidden control characters"),
        ]
        for payload, expected_msg in bad_cases:
            with pytest.raises(FakeDBusException) as exc_info:
                validate_session(None, payload, fake_uid, fake_uid)
            assert exc_info.value.dbus_name == "id.waydro.ContainerManager.InvalidArgs"
            assert expected_msg in exc_info.value.dbus_message, (
                f"Expected {expected_msg!r} in {exc_info.value.dbus_message!r} for {payload!r}"
            )
    finally:
        wl_sock.close()
        pa_sock.close()


def test_patch04_stale_session_recovery_and_pulse_mount_guard() -> None:
    """Verify patch 04 recovers from orphaned D-Bus sessions, surfaces id.waydro.* errors, and guards empty pulse paths."""
    p4 = (REPO_ROOT / "patches" / "waydroid" / "04-multi-instance-dbus-lxc.patch").read_text(
        encoding="utf-8"
    )
    # 1. app_manager.py maybeLaunchLater checks ContainerManager.GetSession() before reusing a stale session
    assert "def maybeLaunchLater(args, launchNow):" in p4
    assert "container_session = cm.GetSession()" in p4
    assert 'if not container_session or container_session.get("state") == "STOPPED":' in p4
    assert "Stale Waydroid session detected without active container" in p4
    assert "session_svc.Stop()" in p4
    assert "cm.Stop(False)" in p4

    # 2. session_manager.py surfaces id.waydro.* D-Bus exceptions and exits non-zero on Start failure
    assert 'dbus_name.startswith(("org.freedesktop.DBus.Python", "id.waydro."))' in p4
    assert "sys.exit(1)" in p4

    # 3. lxc.py generate_session_lxc_config skips PulseAudio bind mount when pulse_runtime_path is empty or socket absent
    assert 'if session.get("pulse_runtime_path"):' in p4
    assert "if os.path.exists(pulse_host_socket):" in p4
    # 4. lxc.py start logs lxc-start exit code when wait_for_running fails
    assert (
        'logging.error("lxc-start failed for %s (returncode=%s)", get_container_name(), rc)' in p4
    )

    # 5. waydroid-aio-bridge appends $appdir/bin to PATH so host LXC is preferred and bundled LXC is fallback
    bridge_text = (REPO_ROOT / "runtime" / "waydroid-aio-bridge").read_text(encoding="utf-8")
    assert (
        'PATH="$PATH:$appdir/bin" nohup "$appdir/bin/python3" -B "$appdir/bin/waydroid" container start'
        in bridge_text
    )
    assert (
        'PATH="$PATH:$appdir/bin" "$appdir/bin/python3" -B "$appdir/bin/waydroid" container stop'
        in bridge_text
    )
    assert (
        'PATH="$PATH:$appdir/bin" "$appdir/bin/python3" -B "$appdir/bin/waydroid" status'
        in bridge_text
    )
    assert (
        'PATH="$PATH:$appdir/bin" "$appdir/bin/python3" -B -u "$appdir/bin/waydroid" init'
        in bridge_text
    )
    assert (
        'PATH="$PATH:$appdir/bin" \\\n    PYTHONPATH="$appdir/bin${PYTHONPATH:+:$PYTHONPATH}" \\\n    "$appdir/bin/python3" -B - "$target_images"'
        in bridge_text
    )


def test_embedded_session_start_retries_status_timeout_and_reports_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify EmbeddedSession.start() retries inner status() timeouts and reports rich diagnostics on outer timeout."""
    import importlib
    import types

    runtime_dir = tmp_path / "run-user"
    runtime_dir.mkdir()

    if "gi" not in sys.modules:
        fake_glib = types.SimpleNamespace(get_user_runtime_dir=lambda: str(runtime_dir))
        fake_repo = types.ModuleType("gi.repository")
        fake_repo.GLib = fake_glib  # type: ignore[attr-defined]
        fake_gi = types.ModuleType("gi")
        fake_gi.require_version = lambda *_args, **_kwargs: None  # type: ignore[attr-defined]
        fake_gi.repository = fake_repo  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "gi", fake_gi)
        monkeypatch.setitem(sys.modules, "gi.repository", fake_repo)
        monkeypatch.delitem(sys.modules, "waydroid_aio.engine.embedded_session", raising=False)

    from waydroid_aio.core.instance_service import SessionInfo, SessionState

    es_mod = importlib.import_module("waydroid_aio.engine.embedded_session")
    monkeypatch.setattr(es_mod, "display_directory", lambda: runtime_dir)
    monkeypatch.setattr(es_mod.GLib, "get_user_runtime_dir", lambda: str(runtime_dir))

    # Case 1: inner TimeoutError on status() is retried and startup completes once IP + boot_completed=1 arrive.
    session = es_mod.EmbeddedSession(instance_id="default", slot=0)
    try:
        fake_proc = types.SimpleNamespace(pid=4242, returncode=None)
        fake_launcher = types.SimpleNamespace(
            process=fake_proc,
            stderr_text=lambda: "",
            stdout_text=lambda: "",
        )
        status_calls = 0

        async def _fake_status():
            nonlocal status_calls
            status_calls += 1
            if status_calls == 1:
                return SessionInfo(SessionState.STOPPED)
            if status_calls == 2:
                raise TimeoutError("transient waydroid status timeout during cold start")
            return SessionInfo(
                SessionState.RUNNING,
                wayland_display=session.socket,
                ip_address="192.168.240.10",
            )

        session.status = _fake_status  # type: ignore[method-assign]
        session.service.show_full_ui = AsyncMock(return_value=fake_launcher)  # type: ignore[method-assign]
        session.properties.get = AsyncMock(return_value="1")  # type: ignore[method-assign]

        ip = asyncio.run(session.start())
        assert ip == "192.168.240.10"
        assert status_calls == 3
    finally:
        session.release_display()

    # Case 2: outer timeout includes last observed state/display/ip/launcher output in TimeoutError message.
    session2 = es_mod.EmbeddedSession(instance_id="default", slot=0)
    try:
        fake_proc2 = types.SimpleNamespace(pid=4243, returncode=None)
        fake_launcher2 = types.SimpleNamespace(
            process=fake_proc2,
            stderr_text=lambda: "Waiting for binder Service Manager...",
            stdout_text=lambda: "",
        )
        first = True

        async def _stalled_status():
            nonlocal first
            if first:
                first = False
                return SessionInfo(SessionState.STOPPED)
            return SessionInfo(
                SessionState.RUNNING,
                wayland_display=session2.socket,
                ip_address=None,
            )

        session2.status = _stalled_status  # type: ignore[method-assign]
        session2.service.show_full_ui = AsyncMock(return_value=fake_launcher2)  # type: ignore[method-assign]
        real_timeout = asyncio.timeout
        monkeypatch.setattr(es_mod.asyncio, "timeout", lambda _secs: real_timeout(0.05))

        with pytest.raises(TimeoutError) as exc_info:
            asyncio.run(session2.start())
        msg = str(exc_info.value)
        assert "state=running" in msg
        assert "ip=None" in msg
        assert "Waiting for binder Service Manager" in msg
    finally:
        session2.release_display()

    # Case 3: fail fast with RuntimeError when container_state stays STOPPED after session becomes active.
    session3 = es_mod.EmbeddedSession(instance_id="default", slot=0)
    try:
        fake_proc3 = types.SimpleNamespace(pid=4244, returncode=None)
        fake_launcher3 = types.SimpleNamespace(
            process=fake_proc3,
            stderr_text=lambda: "",
            stdout_text=lambda: "",
        )
        first3 = True

        async def _dead_container_status():
            nonlocal first3
            if first3:
                first3 = False
                return SessionInfo(SessionState.STOPPED, container_service_state="RUNNING")
            return SessionInfo(
                SessionState.RUNNING,
                wayland_display=session3.socket,
                ip_address=None,
                container_state="STOPPED",
                container_service_state="RUNNING",
            )

        session3.status = _dead_container_status  # type: ignore[method-assign]
        session3.service.show_full_ui = AsyncMock(return_value=fake_launcher3)  # type: ignore[method-assign]
        session3._read_container_log_tail = lambda _max_chars=500: (
            "lxc-start failed for waydroid-slot0 (returncode=1)"
        )  # type: ignore[method-assign]

        async def _fast_sleep(_delay: float) -> None:
            return None

        monkeypatch.setattr(es_mod.asyncio, "sleep", _fast_sleep)

        with pytest.raises(RuntimeError) as exc_info3:
            asyncio.run(session3.start())
        msg3 = str(exc_info3.value)
        assert "container stopped during startup" in msg3.lower()
        assert "lxc-start failed for waydroid-slot0" in msg3
    finally:
        session3.release_display()

    # Case 4: fail fast with RuntimeError when container_service_state stays STOPPED during startup.
    session4 = es_mod.EmbeddedSession(instance_id="default", slot=0)
    try:
        fake_proc4 = types.SimpleNamespace(pid=4245, returncode=None)
        fake_launcher4 = types.SimpleNamespace(
            process=fake_proc4,
            stderr_text=lambda: "WayDroid container is not listening",
            stdout_text=lambda: "",
        )

        async def _dead_service_status():
            return SessionInfo(
                SessionState.STOPPED,
                container_service_state="STOPPED",
            )

        session4.status = _dead_service_status  # type: ignore[method-assign]
        session4.service.show_full_ui = AsyncMock(return_value=fake_launcher4)  # type: ignore[method-assign]
        session4._read_container_log_tail = lambda _max_chars=500: ""  # type: ignore[method-assign]

        with pytest.raises(RuntimeError) as exc_info4:
            asyncio.run(session4.start())
        msg4 = str(exc_info4.value)
        assert "container service is not running" in msg4.lower()
        assert "WayDroid container is not listening" in msg4
    finally:
        session4.release_display()


def test_bridge_umask_repair_stale_serve_detection_and_waydroid_log_tail(tmp_path, monkeypatch):
    """Regression test for cmd_serve umask 0077 leak, 0700 overlay dir repair,
    stale serve bridge_sha256 detection, and EmbeddedSession waydroid.log reading."""
    import asyncio
    import hashlib
    import importlib
    import os
    import stat
    import subprocess

    from waydroid_aio.core.bridge_client import BridgeClient

    bridge_path = REPO_ROOT / "runtime" / "waydroid-aio-bridge"
    bridge_text = bridge_path.read_text(encoding="utf-8")

    # 1. Static checks on bridge umask, log/lease chmods, PATH check, and cmd_serve ping.
    assert "umask 0022" in bridge_text
    assert "os.umask(0o022)" in bridge_text
    assert "umask=0o022," in bridge_text
    assert 'chmod 0644 "$log_file"' in bridge_text
    assert 'chmod 0644 "$lease_file"' in bridge_text
    assert '"bridge_sha256": bridge_sha256' in bridge_text
    assert '":$proc_path:" != *":$appdir/bin:"*' in bridge_text

    # 2. Live execution of prepare_instance_dirs() under umask 0077 repairs pre-existing 0700 dirs.
    inst_dir = tmp_path / "aio" / "instances" / "default"
    inst_dir.mkdir(parents=True, exist_ok=True)
    for rel in (
        "overlay",
        "overlay/vendor",
        "overlay_rw",
        "overlay_rw/system",
        "overlay_rw/vendor",
        "overlay_work",
        "rootfs",
        "data",
        "host-permissions",
    ):
        d = inst_dir / rel
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
    os.chmod(inst_dir, 0o700)

    uid = os.getuid()
    gid = os.getgid()
    script = (
        f"source <(sed '/^main /,$d' {bridge_path})\n"
        f"umask 0077\n"
        f'prepare_instance_dirs "{inst_dir}" "{uid}" "{gid}" ""\n'
    )
    res = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"prepare_instance_dirs failed: {res.stderr}"
    inst_mode = stat.S_IMODE(os.stat(inst_dir).st_mode)
    assert inst_mode == 0o755, f"inst_dir should be repaired to 0755, got {oct(inst_mode)}"
    for rel in (
        "overlay",
        "overlay/vendor",
        "overlay_rw",
        "overlay_rw/system",
        "overlay_rw/vendor",
        "overlay_work",
        "overlay_work/system",
        "overlay_work/vendor",
        "rootfs",
        "data",
        "host-permissions",
    ):
        mode = stat.S_IMODE(os.stat(inst_dir / rel).st_mode)
        assert mode == 0o755, f"{rel} should be repaired to 0755, got {oct(mode)}"

    # 2b. Verify Android-owned subtrees are NOT recursively chowned on stop/init,
    # rootfs / overlayfs upperdir/workdir stay root-owned (never chowned to host uid:gid),
    # AppRun is included in runtime-manifest.sha256, cmd_serve restores cwd to '/',
    # and firewalld configures waydroid-aio-egress for outbound internet access.
    assert 'for sub in ("host-permissions", "helper-config"):' in bridge_text
    assert 'if parent_sub in ("overlay_rw", "overlay_work"):' in bridge_text
    assert 'if sub == "rootfs":' in bridge_text
    assert 'elif sub != "data" and (sst.st_uid != uid or sst.st_gid != gid):' in bridge_text
    assert 'restore_instance_ownership "$inst_dir"' not in bridge_text
    assert 'restore_instance_ownership "$legacy_dir"' not in bridge_text
    assert 'srv.bind(sock_name)\n    os.chdir("/")' in bridge_text
    assert "--new-policy=waydroid-aio-egress" in bridge_text
    assert "--delete-policy=waydroid-aio-egress" in bridge_text

    packaging_text = (REPO_ROOT / "packaging" / "make-aio-appimage.sh").read_text(encoding="utf-8")
    assert "\t\tAppRun \\\n\t\tsharun \\" in packaging_text
    assert "grep -Fq '  AppRun'" in packaging_text

    # 3. BridgeClient.ping_session() rejects stale cmd_serve whose bridge_sha256 mismatches.
    fake_appdir = tmp_path / "appdir"
    fake_bridge = fake_appdir / "bin" / "waydroid-aio-bridge"
    fake_bridge.parent.mkdir(parents=True)
    fake_bridge.write_bytes(b"#!/usr/bin/env bash\necho new-bridge\n")
    expected_sha = hashlib.sha256(fake_bridge.read_bytes()).hexdigest()

    fake_sock = tmp_path / "bridge.sock"
    fake_sock.write_text("", encoding="utf-8")
    client = BridgeClient(appdir=fake_appdir, aio_home=tmp_path / "aio", socket_path=fake_sock)

    rpc_calls: list[str] = []

    async def _stale_rpc(subcmd: str, _args=None, *, timeout: float = 300.0):
        rpc_calls.append(subcmd)
        if subcmd == "ping":
            return {
                "rc": 0,
                "stdout": "pong",
                "stderr": "",
                "aio_home": str(client.aio_home),
                "bridge_sha256": "0" * 64,
            }
        return {"rc": 0, "stdout": "bye", "stderr": ""}

    monkeypatch.setattr(client, "_rpc", _stale_rpc)
    assert asyncio.run(client.ping_session()) is False
    assert rpc_calls == ["ping", "shutdown"]

    async def _fresh_rpc(subcmd: str, _args=None, *, timeout: float = 300.0):
        return {
            "rc": 0,
            "stdout": "pong",
            "stderr": "",
            "aio_home": str(client.aio_home),
            "bridge_sha256": expected_sha,
        }

    monkeypatch.setattr(client, "_rpc", _fresh_rpc)
    assert asyncio.run(client.ping_session()) is True

    # 4. EmbeddedSession._read_container_log_tail() reads <inst_dir>/waydroid.log and lxc.log
    # with labeled per-file tails, and patch 04 writes lxc.log + chmods logs in finally:.
    p4_text = (REPO_ROOT / "patches" / "waydroid" / "04-multi-instance-dbus-lxc.patch").read_text(
        encoding="utf-8"
    )
    assert '"-o", lxc_log, "-l", "WARN"' in p4_text
    assert "finally:\n+" in p4_text
    assert "os.chmod(args.log, 0o644)" in p4_text
    assert "os.chmod(lxc_log, 0o644)" in p4_text

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("WAYDROID_AIO_HOME", str(tmp_path / "aio"))
    monkeypatch.setenv("WAYDROID_AIO_INSTANCE", "default")
    monkeypatch.setenv("WAYDROID_AIO_INSTANCE_DIR", str(inst_dir))
    (inst_dir / "waydroid.log").write_text(
        "(1234) [Mon] lxc-start: waydroid-slot0: failed to mount rootfs\n",
        encoding="utf-8",
    )
    es_mod = importlib.import_module("waydroid_aio.engine.embedded_session")
    monkeypatch.setattr(es_mod.GLib, "get_user_runtime_dir", lambda: str(tmp_path))
    monkeypatch.setattr(es_mod, "display_directory", lambda: tmp_path)
    session = es_mod.EmbeddedSession(instance_id="default", slot=0)
    try:
        tail = session._read_container_log_tail()
        assert "[waydroid.log]" in tail
        assert "lxc-start: waydroid-slot0: failed to mount rootfs" in tail

        class _FakeLauncher:
            def __init__(self, rc=None) -> None:
                self.process = type("_Proc", (), {"returncode": rc})()

            def stderr_text(self) -> str:
                return "[23:54:57] Starting waydroid session"

            def stdout_text(self) -> str:
                return ""

        session.launcher = _FakeLauncher(rc=None)
        combined_detail = session._startup_failure_detail()
        assert "[waydroid.log]" in combined_detail
        assert "Starting waydroid session" in combined_detail

        # check_running() passes when launcher & container are running, and fails fast with logs when stopped.
        from waydroid_aio.core.instance_service import SessionInfo

        async def _status_running():
            return SessionInfo(
                state=es_mod.SessionState.RUNNING,
                wayland_display=session.socket,
                ip_address="192.168.240.112",
                container_state="RUNNING",
                container_service_state="RUNNING",
            )

        async def _status_stopped():
            return SessionInfo(
                state=es_mod.SessionState.RUNNING,
                wayland_display=session.socket,
                ip_address="192.168.240.112",
                container_state="STOPPED",
                container_service_state="RUNNING",
            )

        monkeypatch.setattr(session, "status", _status_running)
        asyncio.run(session.check_running())

        monkeypatch.setattr(session, "status", _status_stopped)
        with pytest.raises(RuntimeError, match="failed to mount rootfs"):
            asyncio.run(session.check_running())

        session.launcher = _FakeLauncher(rc=1)
        with pytest.raises(RuntimeError, match="Starting waydroid session"):
            asyncio.run(session.check_running())
    finally:
        session.launcher = None
        session.release_display()


def test_repair_corrupted_android_data_quarantines_host_uid_wipeout(tmp_path: Path) -> None:
    """Verify legacy host-UID-corrupted Android /data is detected, quarantined, and never false-positives."""
    import os
    import subprocess

    bridge_path = REPO_ROOT / "runtime" / "waydroid-aio-bridge"
    bridge_text = bridge_path.read_text(encoding="utf-8")

    # 1. Footgun function restore_instance_ownership() must be removed, and recovery must be guarded.
    assert "restore_instance_ownership()" not in bridge_text
    assert 'if ! _is_lxc_container_running "$appdir" "$slot"; then' in bridge_text
    assert 'repair_corrupted_android_data "$inst_dir" "$uid" "$gid" "$appdir"' in bridge_text
    assert (
        'repair_corrupted_android_data "$inst_dir" "$owner_uid" "$owner_gid" "$appdir"'
        in bridge_text
    )

    uid = os.getuid()
    gid = os.getgid()
    assert uid > 0, "Test expects non-root execution"

    def _run_repair(
        inst_dir: Path, target_uid: int, target_gid: int
    ) -> subprocess.CompletedProcess:
        script = (
            f"source <(sed '/^main /,$d' {bridge_path})\n"
            f'repair_corrupted_android_data "{inst_dir}" "{target_uid}" "{target_gid}" ""\n'
        )
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )

    # 2. Signal A: /data/data has >= 5 packages all owned by host uid:gid (0 app UIDs >= 10000).
    inst_a = tmp_path / "inst-signal-a"
    for pkg in (
        "com.android.systemui",
        "com.android.launcher3",
        "com.android.settings",
        "com.android.providers.media",
        "com.android.documentsui",
    ):
        (inst_a / "data" / "data" / pkg).mkdir(parents=True)
    (inst_a / "data" / "media" / "0" / "Download").mkdir(parents=True)
    (inst_a / "data" / "media" / "0" / "Download" / "keep.txt").write_text("user-file")

    res_a = _run_repair(inst_a, uid, gid)
    assert res_a.returncode == 0, res_a.stderr
    assert "Detected corrupted Android /data ownership" in res_a.stderr
    assert (inst_a / "data").is_dir()
    assert list((inst_a / "data").iterdir()) == []
    backups_a = sorted(inst_a.glob("data.corrupted-uid-*"))
    assert len(backups_a) == 1
    assert (backups_a[0] / "media" / "0" / "Download" / "keep.txt").read_text() == "user-file"

    # 3. Signal B: non-host Android sentinel dirs (/data/property, /data/misc/adb, /data/misc/keystore)
    # owned by host uid:gid.
    inst_b = tmp_path / "inst-signal-b"
    for rel in ("property", "misc/adb", "misc/keystore"):
        (inst_b / "data" / rel).mkdir(parents=True)

    res_b = _run_repair(inst_b, uid, gid)
    assert res_b.returncode == 0, res_b.stderr
    assert "sentinels owned by" in res_b.stderr
    assert (inst_b / "data").is_dir()
    assert list((inst_b / "data").iterdir()) == []
    assert len(list(inst_b.glob("data.corrupted-uid-*"))) == 1

    # 4. Zero false positives when files are NOT owned by target host uid:gid (simulating healthy Android UIDs).
    inst_ok = tmp_path / "inst-healthy"
    for pkg in (
        "com.android.systemui",
        "com.android.launcher3",
        "com.android.settings",
        "com.android.providers.media",
        "com.android.documentsui",
    ):
        (inst_ok / "data" / "data" / pkg).mkdir(parents=True)
    for rel in ("property", "misc/adb", "misc/keystore"):
        (inst_ok / "data" / rel).mkdir(parents=True)

    res_ok = _run_repair(inst_ok, 99999, 99999)
    assert res_ok.returncode == 0, res_ok.stderr
    assert "Detected corrupted Android /data ownership" not in res_ok.stderr
    assert (inst_ok / "data" / "data" / "com.android.systemui").is_dir()
    assert list(inst_ok.glob("data.corrupted-uid-*")) == []

    # 5. Zero false positives on fresh empty /data, uid=0, or symlinked /data.
    inst_empty = tmp_path / "inst-empty"
    (inst_empty / "data").mkdir(parents=True)
    res_empty = _run_repair(inst_empty, uid, gid)
    assert res_empty.returncode == 0
    assert list(inst_empty.glob("data.corrupted-uid-*")) == []

    inst_root = tmp_path / "inst-root"
    for rel in ("property", "misc/adb"):
        (inst_root / "data" / rel).mkdir(parents=True)
    res_root = _run_repair(inst_root, 0, 0)
    assert res_root.returncode == 0
    assert (inst_root / "data" / "property").is_dir()
    assert list(inst_root.glob("data.corrupted-uid-*")) == []

    inst_sym = tmp_path / "inst-symlink"
    inst_sym.mkdir(parents=True)
    real_target = tmp_path / "real-data"
    for rel in ("property", "misc/adb"):
        (real_target / rel).mkdir(parents=True)
    (inst_sym / "data").symlink_to(real_target)
    res_sym = _run_repair(inst_sym, uid, gid)
    assert res_sym.returncode == 0
    assert (inst_sym / "data").is_symlink()
    assert list(inst_sym.glob("data.corrupted-uid-*")) == []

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
    rt_dir = tmp_path / "xdg-rt"
    rt_dir.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt_dir))
    sock = BridgeClient.default_socket_path(aio_home=tmp_path / "aio")
    assert sock == rt_dir / "waydroid-aio" / "bridge.sock"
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
    assert '<policy user="@WAYDROID_AIO_USER@">' in policy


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
    assert 'os.path.join(_session_tmp_dir, "config_session")' in p4


def test_patch_04_hunk4_stages_config_session_and_supports_waydroid_162_and_163(
    tmp_path: Path,
) -> None:
    import shutil
    import subprocess

    p4 = (REPO_ROOT / "patches" / "waydroid" / "04-multi-instance-dbus-lxc.patch").read_text(
        encoding="utf-8"
    )
    # Extract the generate_session_lxc_config hunk from tools/helpers/lxc.py
    start = p4.index("def generate_session_lxc_config(args, session):")
    end = p4.index("\n@@ ", start)
    hunk = p4[start:end]

    # Must stage config_session under root-owned tools.config.defaults["lxc"], never args.work
    assert '-    config_nodes_tmp_path = args.work + "/config_session"' in hunk
    assert '+    _session_tmp_dir = os.path.join(tools.config.defaults["lxc"],' in hunk
    assert "+    os.makedirs(_session_tmp_dir, mode=0o700, exist_ok=True)" in hunk
    assert '+    config_nodes_tmp_path = os.path.join(_session_tmp_dir, "config_session")' in hunk
    assert "+    config_nodes_tmp_path = args.work" not in hunk
    # Must not delete Waydroid 1.6.3-only `with open(config_nodes_tmp_path, "w")` lines
    # so the hunk applies cleanly against both Waydroid 1.6.2 and 1.6.3
    assert '-    with open(config_nodes_tmp_path, "w")' not in hunk
    assert '-    command = ["mv", config_nodes_tmp_path, lxc_path]' not in hunk

    # Verify GNU patch applies Hunk #4 cleanly against both Waydroid 1.6.2 and 1.6.3 layouts
    if shutil.which("patch"):
        hunk_header_start = p4.rindex("\n@@ ", 0, start) + 1
        mini_patch = (
            "--- a/tools/helpers/lxc.py\n+++ b/tools/helpers/lxc.py\n"
            + p4[hunk_header_start:end]
            + "\n"
        )
        for ver, write_lines in (
            (
                "1.6.2",
                [
                    '    config_nodes = open(config_nodes_tmp_path, "w")',
                    "    for node in nodes:",
                    '        config_nodes.write(node + "\\n")',
                    "    config_nodes.close()",
                ],
            ),
            (
                "1.6.3",
                [
                    '    with open(config_nodes_tmp_path, "w") as f:',
                    '        f.writelines(node + "\\n" for node in nodes)',
                ],
            ),
        ):
            work = tmp_path / f"waydroid-{ver}"
            lxc_py = work / "tools" / "helpers" / "lxc.py"
            lxc_py.parent.mkdir(parents=True)
            lines = (
                ["# pad"] * 217
                + [
                    '    if not make_entry(session["waydroid_data"], "data", options="rbind 0 0"):',
                    '        raise OSError("Failed to bind userdata")',
                    "",
                    '    lxc_path = tools.config.defaults["lxc"] + "/waydroid"',
                    '    config_nodes_tmp_path = args.work + "/config_session"',
                ]
                + write_lines
                + [
                    '    command = ["mv", config_nodes_tmp_path, lxc_path]',
                    "    tools.helpers.run.user(args, command)",
                    "",
                    "def make_base_props(args):",
                ]
            )
            lxc_py.write_text("\n".join(lines) + "\n", encoding="utf-8")
            res = subprocess.run(
                ["patch", "-p1", "--dry-run", "--fuzz=0"],
                input=mini_patch,
                text=True,
                cwd=work,
                capture_output=True,
                check=False,
            )
            assert res.returncode == 0, f"Waydroid {ver}: {res.stdout}\n{res.stderr}"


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

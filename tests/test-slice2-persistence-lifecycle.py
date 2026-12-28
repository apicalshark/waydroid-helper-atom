"""Unit tests for Vertical Slice 2: atomic persistence, BaseImageService, and InstanceStore lifecycle."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tarfile
import threading
import urllib.request
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from waydroid_aio.core.atomic_fs import atomic_write_json, atomic_write_text
from waydroid_aio.core.base_image_service import (
    BaseImageCancelledError,
    BaseImageError,
    BaseImageService,
    detect_images_in_folder,
)
from waydroid_aio.core.host import (
    aio_cache_dir,
    aio_config_dir,
    aio_shared_dir,
    host_environment,
)
from waydroid_aio.core.instance_store import InstanceStore


def _make_zip_bytes(inner_name: str, payload: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(inner_name, payload)
    return buf.getvalue()


def test_atomic_write_helpers_leave_no_temp_files(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    atomic_write_json(target, {"ok": True, "count": 3})
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True, "count": 3}
    assert list(tmp_path.glob("*.tmp")) == []

    txt = tmp_path / "notes.txt"
    atomic_write_text(txt, "hello\n")
    assert txt.read_text(encoding="utf-8") == "hello\n"


def test_base_image_service_rejects_non_https(tmp_path: Path) -> None:
    svc = BaseImageService(
        system_ota_url="http://insecure.example/system.json",
        vendor_ota_url="https://ota.waydro.id/vendor/waydroid_x86_64/MAINLINE.json",
        arch="x86_64",
    )
    with pytest.raises(BaseImageError, match="HTTPS"):
        svc.download_images("GAPPS", tmp_path / "images")


def test_base_image_service_rejects_non_https_redirects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from waydroid_aio.core.base_image_service import OtaEntry, _HttpsOnlyRedirectHandler

    handler = _HttpsOnlyRedirectHandler()
    req = urllib.request.Request("https://ota.example/sys.json")
    with pytest.raises(BaseImageError, match="HTTPS"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://downgraded.example/sys.json")

    https_redirect = handler.redirect_request(
        req, None, 302, "Found", {}, "https://mirror.example/sys.json"
    )
    assert https_redirect is not None
    assert https_redirect.full_url == "https://mirror.example/sys.json"

    class _DowngradedResp(io.BytesIO):
        def __init__(self, data: bytes, final_url: str) -> None:
            super().__init__(data)
            self.headers = {"Content-Length": str(len(data))}
            self._final_url = final_url

        def geturl(self) -> str:
            return self._final_url

        def __enter__(self) -> "_DowngradedResp":
            return self

        def __exit__(self, *_args) -> None:
            self.close()

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda _req, timeout=30.0: _DowngradedResp(b"{}", "http://downgraded.example/sys.json"),
    )
    svc = BaseImageService(
        system_ota_url="https://ota.example/sys.json",
        vendor_ota_url="https://ota.example/vnd.json",
        arch="x86_64",
    )
    with pytest.raises(BaseImageError, match="HTTPS"):
        svc._fetch_ota_entry("https://ota.example/sys.json")

    entry = OtaEntry(
        url="https://cdn.example/system.zip",
        sha256="0" * 64,
        filename="system.zip",
        size=2,
    )
    with pytest.raises(BaseImageError, match="HTTPS"):
        svc._download_verified_zip(
            entry,
            tmp_path / "system.zip",
            label="system image",
            base_fraction=0.0,
            span_fraction=0.5,
            progress_cb=None,
            log_cb=None,
            cancel_event=None,
        )


def test_base_image_service_downloads_verifies_and_extracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys_zip = _make_zip_bytes("system.img", b"SYSTEM-IMAGE-PAYLOAD")
    vnd_zip = _make_zip_bytes("vendor.img", b"VENDOR-IMAGE-PAYLOAD")
    sys_sha = hashlib.sha256(sys_zip).hexdigest()
    vnd_sha = hashlib.sha256(vnd_zip).hexdigest()

    sys_manifest = json.dumps(
        {
            "response": [
                {
                    "url": "https://cdn.example/system.zip",
                    "id": sys_sha,
                    "filename": "system.zip",
                    "size": len(sys_zip),
                    "version": "18.1",
                }
            ]
        }
    ).encode("utf-8")
    vnd_manifest = json.dumps(
        {
            "response": [
                {
                    "url": "https://cdn.example/vendor.zip",
                    "id": vnd_sha,
                    "filename": "vendor.zip",
                    "size": len(vnd_zip),
                    "version": "18.1",
                }
            ]
        }
    ).encode("utf-8")

    routes = {
        "https://ota.example/sys.json": sys_manifest,
        "https://ota.example/vnd.json": vnd_manifest,
        "https://cdn.example/system.zip": sys_zip,
        "https://cdn.example/vendor.zip": vnd_zip,
    }

    class _FakeResp(io.BytesIO):
        def __init__(self, data: bytes) -> None:
            super().__init__(data)
            self.headers = {"Content-Length": str(len(data))}

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_args) -> None:
            self.close()

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=30.0: _FakeResp(routes[req.full_url])
    )

    svc = BaseImageService(
        system_ota_url="https://ota.example/sys.json",
        vendor_ota_url="https://ota.example/vnd.json",
        arch="x86_64",
    )
    target = tmp_path / "pool"
    meta = svc.download_images("GAPPS", target)
    assert meta["system_type"] == "GAPPS"
    assert (target / "system.img").read_bytes() == b"SYSTEM-IMAGE-PAYLOAD"
    assert (target / "vendor.img").read_bytes() == b"VENDOR-IMAGE-PAYLOAD"
    assert (target / "image-meta.json").is_file()
    assert detect_images_in_folder(target) == (target / "system.img", target / "vendor.img")


def test_base_image_service_rejects_sha256_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys_zip = _make_zip_bytes("system.img", b"CORRUPTED")
    sys_manifest = json.dumps(
        {
            "response": [
                {
                    "url": "https://cdn.example/system.zip",
                    "id": "0" * 64,
                    "filename": "system.zip",
                    "size": len(sys_zip),
                }
            ]
        }
    ).encode("utf-8")
    vnd_manifest = json.dumps(
        {
            "response": [
                {
                    "url": "https://cdn.example/vendor.zip",
                    "id": "1" * 64,
                    "filename": "vendor.zip",
                    "size": 10,
                }
            ]
        }
    ).encode("utf-8")

    routes = {
        "https://ota.example/sys.json": sys_manifest,
        "https://ota.example/vnd.json": vnd_manifest,
        "https://cdn.example/system.zip": sys_zip,
        "https://cdn.example/vendor.zip": sys_zip,
    }

    class _FakeResp(io.BytesIO):
        def __init__(self, data: bytes) -> None:
            super().__init__(data)
            self.headers = {"Content-Length": str(len(data))}

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_args) -> None:
            self.close()

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=30.0: _FakeResp(routes[req.full_url])
    )

    svc = BaseImageService(
        system_ota_url="https://ota.example/sys.json",
        vendor_ota_url="https://ota.example/vnd.json",
        arch="x86_64",
    )
    target = tmp_path / "pool"
    with pytest.raises(BaseImageError, match="SHA-256"):
        svc.download_images("VANILLA", target)
    assert not (target / "system.img").exists()


def test_base_image_service_cancellation(tmp_path: Path) -> None:
    src_sys = tmp_path / "src_sys.img"
    src_vnd = tmp_path / "src_vnd.img"
    src_sys.write_bytes(b"sys")
    src_vnd.write_bytes(b"vnd")
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(BaseImageCancelledError):
        BaseImageService().import_local_images(
            src_sys, src_vnd, tmp_path / "dst", cancel_event=cancel
        )


def test_instance_store_slot_cap_and_corrupt_backup(tmp_path: Path) -> None:
    store = InstanceStore(aio_home=tmp_path / "aio")
    # default already uses slot 0; create slots 1..14
    for i in range(1, 15):
        cfg = store.create_instance(f"Inst {i}")
        assert cfg.slot == i
    with pytest.raises(ValueError, match="Maximum of 15"):
        store.create_instance("Overflow")

    # Corrupt instances.json and reload
    store.manifest_path.write_text("{not valid json", encoding="utf-8")
    reloaded = InstanceStore(aio_home=tmp_path / "aio")
    assert reloaded.last_recovery_warning is not None
    backups = list((tmp_path / "aio").glob("instances.json.corrupt.*"))
    assert len(backups) == 1
    assert reloaded.get("default") is not None


def test_instance_store_staged_clone_includes_overlay_rw_and_backup_restore(tmp_path: Path) -> None:
    store = InstanceStore(aio_home=tmp_path / "aio")
    src_dir = store.get("default").instance_dir(store.aio_home)  # type: ignore[union-attr]
    (src_dir / "overlay_rw" / "system").mkdir(parents=True, exist_ok=True)
    (src_dir / "overlay_rw" / "system" / "marker.txt").write_text("rw-data", encoding="utf-8")
    (src_dir / "data" / "app.txt").write_text("user-data", encoding="utf-8")

    cloned = store.clone_instance("default", "Cloned One")
    dst_dir = cloned.instance_dir(store.aio_home)
    assert (dst_dir / "overlay_rw" / "system" / "marker.txt").read_text(
        encoding="utf-8"
    ) == "rw-data"
    assert (dst_dir / "data" / "app.txt").read_text(encoding="utf-8") == "user-data"

    # Backup and restore
    archive = tmp_path / "backups" / "cloned.tar.gz"
    store.export_instance_backup(cloned.id, archive)
    assert archive.is_file()

    restored = store.import_instance_backup(archive, name="Restored One")
    assert restored.slot != cloned.slot
    rdir = restored.instance_dir(store.aio_home)
    assert (rdir / "overlay_rw" / "system" / "marker.txt").read_text(encoding="utf-8") == "rw-data"

    # Malicious traversal backup must be rejected
    bad_tar = tmp_path / "bad.tar.gz"
    with tarfile.open(bad_tar, "w:gz") as tf:
        info = tarfile.TarInfo("../escape.txt")
        data = b"pwn"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    with pytest.raises(ValueError, match="unsafe path"):
        store.import_instance_backup(bad_tar)


def test_portable_paths_and_host_env_preserve_waydroid_aio_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aio = tmp_path / "portable-aio"
    monkeypatch.setenv("WAYDROID_AIO_HOME", str(aio))
    monkeypatch.setenv("WAYDROID_AIO_INSTANCE", "alpha")
    monkeypatch.setenv("WAYDROID_AIO_INSTANCE_DIR", str(aio / "instances" / "alpha"))
    monkeypatch.setenv("WAYDROID_AIO_APPDIR", "/tmp/.mount_test")

    env = host_environment()
    assert env.get("WAYDROID_AIO_HOME") == str(aio)
    assert env.get("WAYDROID_AIO_INSTANCE") == "alpha"
    assert env.get("WAYDROID_AIO_INSTANCE_DIR") == str(aio / "instances" / "alpha")
    assert "WAYDROID_AIO_APPDIR" not in env

    assert aio_cache_dir() == aio / "cache"
    assert aio_config_dir() == aio / "instances" / "alpha" / "helper-config"
    assert aio_shared_dir() == aio / "instances" / "alpha" / "shared"


def test_atomic_fs_copy_stream_and_corrupt_backup(tmp_path: Path) -> None:
    from waydroid_aio.core.atomic_fs import (
        atomic_copy_file,
        atomic_write_stream,
        backup_corrupt_file,
    )

    streamed = tmp_path / "streamed.bin"
    with atomic_write_stream(streamed) as fh:
        fh.write(b"hello ")
        fh.write(b"world")
    assert streamed.read_bytes() == b"hello world"

    copied = tmp_path / "copied.bin"
    atomic_copy_file(streamed, copied)
    assert copied.read_bytes() == b"hello world"

    corrupt = tmp_path / "broken.json"
    corrupt.write_text("{broken", encoding="utf-8")
    b1 = backup_corrupt_file(corrupt)
    b2 = backup_corrupt_file(corrupt)
    assert b1 is not None and b1.is_file()
    assert b2 is not None and b2.is_file() and b2 != b1
    assert b1.read_text(encoding="utf-8") == "{broken"


def test_corrupt_file_backups_across_macro_and_config_loaders(tmp_path: Path) -> None:
    from waydroid_aio.core.macro_store import MacroStore
    from waydroid_aio.engine.config.file_manager import ConfigManager

    macros_path = tmp_path / "macros.json"
    macros_path.write_text("{not valid", encoding="utf-8")
    mstore = MacroStore(macros_path)
    assert mstore.list_macros() == []
    assert mstore.last_recovery_warning is not None
    assert list(tmp_path.glob("macros.json.corrupt.*"))

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "config.json").write_text("{bad json", encoding="utf-8")
    cm = ConfigManager(cfg_dir)
    assert cm.load_config() == {}
    assert cm.last_recovery_warning is not None
    assert list(cfg_dir.glob("config.json.corrupt.*"))


def test_http_transport_rejects_downgrade_and_allows_https() -> None:
    from waydroid_aio.core.http_transport import (
        HttpsOnlyRedirectHandler,
        HttpsTransportError,
        validate_https_url,
    )

    assert validate_https_url("https://example.com/a") == "https://example.com/a"
    with pytest.raises(HttpsTransportError):
        validate_https_url("http://example.com/a")

    handler = HttpsOnlyRedirectHandler()
    req = urllib.request.Request("https://example.com/a")
    with pytest.raises(HttpsTransportError):
        handler.redirect_request(req, None, 302, "Found", {}, "http://downgrade.example/b")


def test_base_image_service_generation_commit_and_version_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys_v1 = _make_zip_bytes("system.img", b"SYS-V1")
    sys_v2 = _make_zip_bytes("system.img", b"SYS-V2")
    vnd_v1 = _make_zip_bytes("vendor.img", b"VND-V1")

    routes = {
        "https://custom.example/sys.json": json.dumps(
            {
                "response": [
                    {
                        "url": "https://custom.example/sys-v2.zip",
                        "id": hashlib.sha256(sys_v2).hexdigest(),
                        "filename": "sys-v2.zip",
                        "size": len(sys_v2),
                        "version": "20.0",
                    },
                    {
                        "url": "https://custom.example/sys-v1.zip",
                        "id": hashlib.sha256(sys_v1).hexdigest(),
                        "filename": "sys-v1.zip",
                        "size": len(sys_v1),
                        "version": "18.1",
                    },
                ]
            }
        ).encode("utf-8"),
        "https://custom.example/vnd.json": json.dumps(
            {
                "response": [
                    {
                        "url": "https://custom.example/vnd-v1.zip",
                        "id": hashlib.sha256(vnd_v1).hexdigest(),
                        "filename": "vnd-v1.zip",
                        "size": len(vnd_v1),
                        "version": "18.1",
                    }
                ]
            }
        ).encode("utf-8"),
        "https://custom.example/sys-v1.zip": sys_v1,
        "https://custom.example/sys-v2.zip": sys_v2,
        "https://custom.example/vnd-v1.zip": vnd_v1,
    }

    class _FakeResp(io.BytesIO):
        def __init__(self, data: bytes) -> None:
            super().__init__(data)
            self.headers = {"Content-Length": str(len(data))}

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_args) -> None:
            self.close()

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=30.0: _FakeResp(routes[req.full_url])
    )

    svc = BaseImageService(arch="x86_64")
    sys_entries, vnd_entries = svc.fetch_manifest_versions(
        "GAPPS",
        system_ota_url="https://custom.example/sys.json",
        vendor_ota_url="https://custom.example/vnd.json",
    )
    assert [e.version for e in sys_entries] == ["20.0", "18.1"]
    assert [e.version for e in vnd_entries] == ["18.1"]

    target = tmp_path / "pool"
    meta = svc.download_images(
        "GAPPS",
        target,
        system_ota_url="https://custom.example/sys.json",
        vendor_ota_url="https://custom.example/vnd.json",
        system_version="18.1",
    )
    assert meta["system_version"] == "18.1"
    assert (target / "current").is_symlink()
    assert (target / "system.img").read_bytes() == b"SYS-V1"
    assert (target / "vendor.img").read_bytes() == b"VND-V1"


def test_instance_store_tombstone_delete_restore_and_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from waydroid_aio.core.instance_store import InstanceOperationCancelled

    store = InstanceStore(aio_home=tmp_path / "aio")
    inst = store.create_instance("Temp One")
    inst_dir = inst.instance_dir(store.aio_home)
    (inst_dir / "data" / "keep.txt").write_text("hi", encoding="utf-8")

    # Simulate rmtree failure -> tombstone must be restored cleanly for bridge fallback
    def _boom(_path: Path, **_kwargs: object) -> None:
        raise PermissionError("simulated root-owned file")

    with monkeypatch.context() as mp:
        mp.setattr("waydroid_aio.core.instance_store.shutil.rmtree", _boom)
        with pytest.raises(PermissionError, match="simulated"):
            store.delete_instance(inst.id)
    assert inst_dir.is_dir()
    assert (inst_dir / "data" / "keep.txt").read_text(encoding="utf-8") == "hi"
    assert store.get(inst.id) is not None

    # Disallowed top-level entry in backup archive must be rejected in single-pass streaming
    bad_top = tmp_path / "bad_top.tar.gz"
    with tarfile.open(bad_top, "w:gz") as tf:
        info = tarfile.TarInfo("lxc/config")
        payload = b"evil"
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    with pytest.raises(ValueError, match="disallowed top-level"):
        store.import_instance_backup(bad_top)

    # Cancelled clone must raise InstanceOperationCancelled
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(InstanceOperationCancelled):
        store.clone_instance("default", "Cancelled Clone", cancel_event=cancel)


def test_apprun_portable_xdg_isolation(tmp_path: Path) -> None:
    import subprocess

    portable = tmp_path / "portable-home"
    portable.mkdir()
    apprun = REPO_ROOT / "runtime" / "AppRun"
    proc = subprocess.run(
        [
            "sh",
            "-c",
            '. "$1"; configure_portable_xdg "$2"; printf "%s|%s|%s|%s|%s\n" '
            '"$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" "$XDG_STATE_HOME" "$XDG_DATA_HOME" "$GSETTINGS_BACKEND"',
            "_",
            str(apprun),
            str(portable),
        ],
        env={
            "PATH": "/usr/bin:/bin",
            "WAYDROID_AIO_SOURCE_ONLY": "1",
            "WAYDROID_AIO_HOME": str(portable),
        },
        capture_output=True,
        text=True,
        check=True,
    )
    parts = proc.stdout.strip().split("|")
    assert parts == [
        str(portable / "xdg" / "config"),
        str(portable / "xdg" / "cache"),
        str(portable / "xdg" / "state"),
        str(portable / "xdg" / "data"),
        "keyfile",
    ]


def test_slice2_instance_store_full_copy_id_truncation_reset_and_disk_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from waydroid_aio.core.base_image_service import _commit_generation
    from waydroid_aio.core.instance_store import InstanceStore

    store = InstanceStore(aio_home=tmp_path)
    # Long name collision must truncate base ID to stay <= 32 chars
    long_name = "a" * 32
    c1 = store.create_instance(long_name)
    c2 = store.create_instance(long_name)
    assert len(c1.id) <= 32
    assert len(c2.id) <= 32
    assert c1.id != c2.id

    # Update all optional fields and verify clone + backup/restore preserve them
    store.update_instance(
        c1.id,
        cpu_cores=4,
        ram_limit_mb=4096,
        fps_limit=60,
        device_profile="Pixel 8 Pro",
        custom_brand="Google",
        custom_model="Pixel 8 Pro",
        clipboard_sync=False,
        capture_dir="/tmp/captures",
    )
    (c1.instance_dir(tmp_path) / "data" / "sample.bin").write_bytes(b"x" * 1024)

    cloned = store.clone_instance(c1.id, "Cloned Full")
    assert cloned.cpu_cores == 4
    assert cloned.ram_limit_mb == 4096
    assert cloned.fps_limit == 60
    assert cloned.device_profile == "Pixel 8 Pro"
    assert cloned.custom_brand == "Google"
    assert cloned.custom_model == "Pixel 8 Pro"
    assert cloned.clipboard_sync is False
    assert cloned.capture_dir == "/tmp/captures"

    backup_archive = tmp_path / "c1.tar.gz"
    store.export_instance_backup(c1.id, backup_archive)
    restored = store.import_instance_backup(backup_archive, name="Restored Full")
    assert restored.cpu_cores == 4
    assert restored.ram_limit_mb == 4096
    assert restored.fps_limit == 60
    assert restored.device_profile == "Pixel 8 Pro"
    assert restored.clipboard_sync is False
    assert restored.capture_dir == ""

    # Disk usage & host free space & reset_instance
    usage = asyncio.run(store.get_instance_disk_usage_async(c1.id))
    assert usage >= 1024
    assert store.get_host_free_space() > 0

    default_data = store.aio_home / "instances" / "default" / "data" / "dirty.txt"
    default_data.write_text("dirty", encoding="utf-8")
    store.reset_instance("default")
    assert not default_data.exists()
    assert (store.aio_home / "instances" / "default" / "waydroid.cfg").is_file()

    # record_image_variant preserves generation symlink
    pool = tmp_path / "images"
    s = tmp_path / "sys.img"
    v = tmp_path / "vnd.img"
    s.write_bytes(b"SYS")
    v.write_bytes(b"VND")
    _commit_generation(pool, s, v, {"system_type": "GAPPS"})
    assert (pool / "image-meta.json").is_symlink()
    store.record_image_variant("VANILLA", target_dir=pool)
    assert (pool / "image-meta.json").is_symlink()
    assert (
        json.loads((pool / "image-meta.json").read_text(encoding="utf-8"))["system_type"]
        == "VANILLA"
    )


def test_slice2_base_image_range_resume_and_diagnostics_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import os

    from waydroid_aio.core.base_image_service import BaseImageService, OtaEntry
    from waydroid_aio.core.diagnostics_service import (
        collect_diagnostics_summary,
        redact_sensitive_text,
    )
    from waydroid_aio.entrypoint import configure_portable_env

    payload = b"0123456789ABCDEF" * 32
    sha = hashlib.sha256(payload).hexdigest()
    entry = OtaEntry(
        url="https://example.com/sys.zip",
        sha256=sha,
        filename="sys.zip",
        size=len(payload),
    )
    dest_zip = tmp_path / "sys.zip"
    part_path = tmp_path / "sys.zip.part"
    part_path.write_bytes(payload[:64])

    seen_ranges: list[str | None] = []

    class _PartialResp(io.BytesIO):
        status = 206
        headers = {"Content-Length": str(len(payload) - 64)}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_open(req, *, timeout):
        seen_ranges.append(req.get_header("Range"))
        return _PartialResp(payload[64:])

    monkeypatch.setattr("waydroid_aio.core.base_image_service._open_https_url", fake_open)
    svc = BaseImageService(arch="x86_64")
    svc._download_verified_zip(
        entry,
        dest_zip,
        label="system image",
        base_fraction=0.0,
        span_fraction=1.0,
        progress_cb=None,
        log_cb=None,
        cancel_event=None,
        resume_part_path=part_path,
    )
    assert seen_ranges == ["bytes=64-"]
    assert dest_zip.read_bytes() == payload
    assert not part_path.exists()

    # Diagnostics redaction
    redacted = redact_sensitive_text(
        f"home={Path.home()} aio={tmp_path} Authorization: Bearer secret1234567890 token=abc123 /run/user/1000",
        aio_home=tmp_path,
    )
    assert "<AIO_HOME>" in redacted
    assert "secret1234567890" not in redacted
    assert "abc123" not in redacted
    assert "/run/user/<UID>" in redacted
    summary = collect_diagnostics_summary(aio_home=tmp_path)
    assert summary["aio_home"] == "<AIO_HOME>"

    # Direct launch portable env isolation
    portable_dir = tmp_path / "direct-portable"
    monkeypatch.setenv("WAYDROID_AIO_HOME", str(portable_dir))
    for k in (
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "XDG_DATA_HOME",
        "ANDROID_USER_HOME",
        "GSETTINGS_BACKEND",
    ):
        monkeypatch.delenv(k, raising=False)
    assert configure_portable_env() is True
    assert os.environ["ANDROID_USER_HOME"] == str(portable_dir / "xdg" / "android")
    assert os.environ["GSETTINGS_BACKEND"] == "keyfile"


def test_slice4_backup_link_validation_and_desktop_shortcut_xdg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tarfile

    from waydroid_aio.core.app_manager_service import AppManagerService
    from waydroid_aio.core.instance_store import InstanceStore

    # Hardlinks resolve relative to archive root; symlinks relative to member parent
    def _ti(name: str, link_type: bytes, linkname: str) -> tarfile.TarInfo:
        info = tarfile.TarInfo(name=name)
        info.type = link_type
        info.linkname = linkname
        return info

    # Valid archive-root-relative hardlink and in-tree symlink
    assert (
        InstanceStore._validate_backup_member(_ti("data/a", tarfile.LNKTYPE, "data/b")) == "data/a"
    )
    assert (
        InstanceStore._validate_backup_member(_ti("data/sub/s", tarfile.SYMTYPE, "../ok"))
        == "data/sub/s"
    )

    # Escaping, absolute, disallowed-top-level, and backup-meta.json targets rejected
    for bad in (
        _ti("data/a", tarfile.LNKTYPE, "../outside"),
        _ti("data/a", tarfile.LNKTYPE, "/etc/passwd"),
        _ti("data/a", tarfile.LNKTYPE, "backup-meta.json"),
        _ti("data/a", tarfile.LNKTYPE, "evil/file"),
        _ti("data/a", tarfile.LNKTYPE, ""),
        _ti("data/sub/s", tarfile.SYMTYPE, "../../backup-meta.json"),
        _ti("data/sub/s", tarfile.SYMTYPE, "../../../etc/passwd"),
        _ti("data/sub/s", tarfile.SYMTYPE, "/etc/passwd"),
    ):
        with pytest.raises(ValueError):
            InstanceStore._validate_backup_member(bad)

    # export_desktop_shortcut respects XDG_DATA_HOME when desktop_dir is omitted
    xdg_data = tmp_path / "portable-xdg-data"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    desktop_file = AppManagerService.export_desktop_shortcut(
        "com.example.game",
        instance_id="default",
        instance_name="Default",
    )
    assert desktop_file.parent == xdg_data / "applications"
    assert desktop_file.is_file()


def test_slice4_multiprocess_locked_store_concurrency(tmp_path: Path) -> None:
    """Verify multi-process concurrent updates to locked stores lose zero entries."""
    import asyncio
    import configparser
    import subprocess
    import sys

    app_path = str(Path(__file__).resolve().parents[1] / "app")
    env = dict(**{"PYTHONPATH": app_path})

    # 1. LocationFavoritesStore concurrent add_favorite across 6 subprocesses
    fav_path = tmp_path / "location-favorites.json"
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "from pathlib import Path; "
                    "from waydroid_aio.core.location_store import LocationFavoritesStore, StoredPlace; "
                    f"s = LocationFavoritesStore(Path({str(fav_path)!r})); "
                    f"s.add_favorite(StoredPlace(name='Place{i}', latitude={10.0 + i}, longitude={20.0 + i}))"
                ),
            ],
            env=env,
        )
        for i in range(6)
    ]
    assert all(p.wait(timeout=15) == 0 for p in procs)
    from waydroid_aio.core.location_store import LocationFavoritesStore

    names = {f.name for f in LocationFavoritesStore(fav_path).list_favorites()}
    assert names == {f"Place{i}" for i in range(6)}

    # 2. MacroStore concurrent save_macro across 6 subprocesses
    macros_path = tmp_path / "macros.json"
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "from pathlib import Path; "
                    "from waydroid_aio.core.macro_store import MacroEntry, MacroStore; "
                    f"s = MacroStore(Path({str(macros_path)!r})); "
                    f"s.save_macro(MacroEntry(id='macro-{i}', name='Macro {i}', commands=('tap 1 1',)))"
                ),
            ],
            env=env,
        )
        for i in range(6)
    ]
    assert all(p.wait(timeout=15) == 0 for p in procs)
    from waydroid_aio.core.macro_store import MacroStore

    ids = {m.id for m in MacroStore(macros_path).list_macros()}
    assert ids == {f"macro-{i}" for i in range(6)}

    # 3. ConfigManager.save_config + apply_device_profile_to_cfg concurrent writes on waydroid.cfg
    cfg_path = tmp_path / "waydroid.cfg"
    cfg_path.write_text("[waydroid]\nimages_path = /tmp/imgs\n[properties]\n", encoding="utf-8")
    p_cm = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "from waydroid_aio.core.instance_service import ConfigManager; "
                "cm = ConfigManager('default', 0); "
                f"cm.load_config({str(cfg_path)!r}); "
                "cm.set('properties', 'persist.waydroid.multi_windows', 'true'); "
                f"assert cm.save_config({str(cfg_path)!r})"
            ),
        ],
        env=env,
    )
    p_dp = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "from pathlib import Path; "
                "from waydroid_aio.core.device_profiles import apply_device_profile_to_cfg; "
                f"apply_device_profile_to_cfg(Path({str(cfg_path)!r}), {{'ro.product.device': 'husky'}}, brand_override='Google', model_override='Pixel 8 Pro')"
            ),
        ],
        env=env,
    )
    assert p_cm.wait(timeout=15) == 0
    assert p_dp.wait(timeout=15) == 0
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment]
    parser.read(cfg_path, encoding="utf-8")
    assert parser.get("properties", "persist.waydroid.multi_windows") == "true"
    assert parser.get("properties", "ro.product.model") == "Pixel 8 Pro"
    assert (tmp_path / ".waydroid.cfg.lock").exists()

    # 4. ExtensionRepository.installed_transaction concurrent saves across 4 subprocesses
    ext_storage = tmp_path / "ext-storage"
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import asyncio; from pathlib import Path; "
                    "from waydroid_aio.core.extensions.models import InstalledPackage; "
                    "from waydroid_aio.core.extensions.repository import ExtensionRepository; "
                    f"r = ExtensionRepository(Path({str(ext_storage)!r})); "
                    f"pkg = InstalledPackage(extension_id='ext-{i}', release_id='r{i}', version='1.0', variant='default', package_name='ext-{i}'); "
                    "asyncio.run(r.save_installed(pkg))"
                ),
            ],
            env=env,
        )
        for i in range(4)
    ]
    assert all(p.wait(timeout=15) == 0 for p in procs)
    from waydroid_aio.core.extensions.models import Catalog
    from waydroid_aio.core.extensions.repository import ExtensionRepository

    installed = asyncio.run(ExtensionRepository(ext_storage).load_installed(Catalog.empty()))
    assert set(installed.keys()) == {f"ext-{i}" for i in range(4)}


def test_clone_instance_handles_readonly_subdirs_and_rollback(tmp_path: Path) -> None:
    import os
    import stat
    import threading

    from waydroid_aio.core.instance_store import InstanceOperationCancelled, InstanceStore

    store = InstanceStore(aio_home=tmp_path)
    src = store.get("default")
    assert src is not None
    src_dir = src.instance_dir(tmp_path)
    ro_dir = src_dir / "data" / "ro-parent"
    ro_nested = ro_dir / "nested"
    ro_nested.mkdir(parents=True)
    ro_file = ro_nested / "payload.bin"
    ro_file.write_bytes(b"readonly-data")

    # Make both nested and parent directories read-only (0o555)
    os.chmod(ro_nested, 0o555)
    os.chmod(ro_dir, 0o555)
    try:
        cloned = store.clone_instance("default", "RO Clone")
        cloned_file = (
            cloned.instance_dir(tmp_path) / "data" / "ro-parent" / "nested" / "payload.bin"
        )
        assert cloned_file.read_bytes() == b"readonly-data"
        assert stat.S_IMODE(os.lstat(cloned_file.parent).st_mode) == 0o555
        assert stat.S_IMODE(os.lstat(cloned_file.parent.parent).st_mode) == 0o555

        # Test rollback with read-only directories via cancellation
        cancel = threading.Event()
        calls = [0]

        def _cancel_after_copy(_frac: float, _msg: str) -> None:
            calls[0] += 1
            if calls[0] >= 2:
                cancel.set()

        with pytest.raises(InstanceOperationCancelled):
            store.clone_instance(
                "default",
                "RO Cancel",
                progress_cb=_cancel_after_copy,
                cancel_event=cancel,
            )
        # Ensure no leftover .clone-* staging dirs remain
        leftovers = list(store.instances_root.glob(".clone-*"))
        assert leftovers == []
    finally:
        # Restore writable bits so pytest tmp_path cleanup succeeds
        for p in (ro_dir, ro_nested):
            if p.exists():
                os.chmod(p, 0o755)
        for p in store.instances_root.rglob("ro-parent"):
            os.chmod(p, 0o755)
            for sub in p.rglob("*"):
                if sub.is_dir():
                    os.chmod(sub, 0o755)

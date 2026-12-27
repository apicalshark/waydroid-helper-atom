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

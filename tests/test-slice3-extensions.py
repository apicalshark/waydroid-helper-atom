"""Tests for Vertical Slice 3: Extension Engine hardening, ABX streaming, bridge tar safety."""

from __future__ import annotations

import asyncio
import io
import struct
import sys
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
APP_DIR = REPO / "app"
BRIDGE_SCRIPT = REPO / "runtime" / "waydroid-aio-bridge"

if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def test_validate_safe_identifier_accepts_and_rejects():
    from waydroid_aio.core.extensions.models import validate_safe_identifier

    assert validate_safe_identifier("libhoudini", "extension_id") == "libhoudini"
    assert validate_safe_identifier("com.example_app-1.0+r2", "version") == "com.example_app-1.0+r2"

    for bad in ("", "..", ".", "../evil", "a/b", "a\\b", "bad id", "-leading", ".hidden"):
        with pytest.raises(ValueError):
            validate_safe_identifier(bad, "extension_id")


def test_extension_repository_enforces_https_and_file_confinement(tmp_path):
    from waydroid_aio.core.extensions.repository import ExtensionRepository

    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    outside_file = tmp_path / "secret.json"
    outside_file.write_text("{}", encoding="utf-8")

    # HTTP remote_base must be rejected
    with pytest.raises(ValueError, match="https://"):
        ExtensionRepository(inst_dir, remote_base="http://insecure.example.com/repo")

    # Unsupported scheme must be rejected
    with pytest.raises(ValueError):
        ExtensionRepository(inst_dir, remote_base="ftp://example.com/repo")

    # file:// remote_base is confined to catalog_dir
    repo = ExtensionRepository(inst_dir, remote_base=catalog_dir.as_uri())
    inside = catalog_dir / "index.json"
    inside.write_text("{}", encoding="utf-8")
    assert repo.resolve_local_catalog_file(inside.as_uri()) == inside.resolve()

    with pytest.raises(ValueError, match="escapes"):
        repo.resolve_local_catalog_file(outside_file.as_uri())

    # _jailed_record_dir rejects traversal IDs
    with pytest.raises(ValueError):
        repo._jailed_record_dir(repo.local_v2_dir, "../escape", "extension_id")


def test_extension_downloader_requires_sha256_on_remote_and_release_files(tmp_path):
    from waydroid_aio.core.extensions.downloader import ExtensionDownloader
    from waydroid_aio.core.extensions.models import Release
    from waydroid_aio.core.extensions.repository import ExtensionRepository

    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    repo = ExtensionRepository(inst_dir, remote_base="https://example.com/repo")
    dl = ExtensionDownloader(tmp_path / "cache", repo)

    # Remote download over plain HTTP rejected
    with pytest.raises(ValueError, match="HTTPS"):
        asyncio.run(
            dl.download_url(
                None,
                "http://example.com/file.bin",
                tmp_path / "out.bin",
                sha256="a" * 64,
            )
        )

    # Remote HTTPS download without SHA-256 rejected
    with pytest.raises(ValueError, match="SHA-256"):
        asyncio.run(
            dl.download_url(
                None,
                "https://example.com/file.bin",
                tmp_path / "out.bin",
                sha256=None,
            )
        )

    # Remote HTTPS download with malformed SHA-256 rejected
    with pytest.raises(ValueError, match="SHA-256"):
        asyncio.run(
            dl.download_url(
                None,
                "https://example.com/file.bin",
                tmp_path / "out.bin",
                sha256="not-a-hash",
            )
        )

    # Release.files without matching file_hashes rejected for remote download
    rel = Release(
        id="demo",
        package_name="demo",
        variant="default",
        version="1.0.0",
        path="demo/1.0.0",
        files=("extra.bin",),
        file_hashes={},
    )
    with pytest.raises(ValueError, match="SHA-256"):
        asyncio.run(dl.download_release("demo", rel, "x86_64", tmp_path / "stage"))


def test_validate_tx_plan_paths_hardening(tmp_path):
    from waydroid_aio.core.extensions.manager import validate_tx_plan_paths

    inst_dir = tmp_path / "instances" / "default"
    for sub in ("overlay", "overlay_rw", "data"):
        (inst_dir / sub).mkdir(parents=True)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()

    # Reject cp_to_data src outside cache_dir
    outside_src = tmp_path / "outside.bin"
    outside_src.write_bytes(b"secret")
    with pytest.raises(ValueError, match="escapes staging cache"):
        validate_tx_plan_paths(
            {
                "steps": [
                    {"action": "cp_to_data", "src": str(outside_src), "dest": "local/tmp/out.bin"}
                ]
            },
            inst_dir,
            cache_dir=cache_dir,
        )

    # Accept cp_to_data src inside cache_dir
    inside_src = cache_dir / "payload.bin"
    inside_src.write_bytes(b"ok")
    validate_tx_plan_paths(
        {"steps": [{"action": "cp_to_data", "src": str(inside_src), "dest": "local/tmp/ok.bin"}]},
        inst_dir,
        cache_dir=cache_dir,
    )

    # Reject tar with FIFO / device node
    fifo_tar = tmp_path / "fifo.tar.gz"
    with tarfile.open(fifo_tar, "w:gz") as tf:
        info = tarfile.TarInfo(name="system/etc/myfifo")
        info.type = tarfile.FIFOTYPE
        tf.addfile(info)
    with pytest.raises(ValueError, match="special file rejected"):
        validate_tx_plan_paths(
            {"steps": [{"action": "extract_overlay", "archive": str(fifo_tar)}]},
            inst_dir,
        )

    # Reject standalone symlink tar member escaping overlay root
    sym_tar = tmp_path / "sym_escape.tar.gz"
    with tarfile.open(sym_tar, "w:gz") as tf:
        sym = tarfile.TarInfo(name="system/lib/badlink")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "../../../../etc/passwd"
        tf.addfile(sym)
    with pytest.raises(ValueError, match="escapes"):
        validate_tx_plan_paths(
            {"steps": [{"action": "extract_overlay", "archive": str(sym_tar)}]},
            inst_dir,
        )

    # Accept safe intra-overlay relative symlink
    safe_sym_tar = tmp_path / "safe_sym.tar.gz"
    with tarfile.open(safe_sym_tar, "w:gz") as tf:
        target = tarfile.TarInfo(name="system/lib/libfoo.so.1")
        target.size = 3
        tf.addfile(target, io.BytesIO(b"ELF"))
        sym = tarfile.TarInfo(name="system/lib/libfoo.so")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "libfoo.so.1"
        tf.addfile(sym)
    validate_tx_plan_paths(
        {"steps": [{"action": "extract_overlay", "archive": str(safe_sym_tar)}]},
        inst_dir,
    )


def _encode_abx_string(s: str) -> bytes:
    raw = s.encode("utf-8")
    return struct.pack(">H", len(raw)) + raw


def _encode_abx_interned(s: str) -> bytes:
    return struct.pack(">h", -1) + _encode_abx_string(s)


def test_abx_streaming_find_package_code_paths(tmp_path):
    from waydroid_aio.core.extensions.hooks import _AbxReader

    # ABX token constants: xml_type (low 4 bits) | data_type (high 4 bits)
    # START_DOCUMENT=0, END_DOCUMENT=1, START_TAG=2, END_TAG=3, ATTRIBUTE=15
    # TYPE_NULL=0x10, TYPE_STRING=0x20
    buf = bytearray(_AbxReader.MAGIC)
    buf.append(0 | 0x10)  # START_DOCUMENT | TYPE_NULL
    buf.append(2 | 0x20)  # START_TAG ("packages")
    buf.extend(_encode_abx_interned("packages"))
    buf.append(2 | 0x20)  # START_TAG ("package")
    buf.extend(_encode_abx_interned("package"))
    buf.append(15 | 0x20)  # ATTRIBUTE ("name") | TYPE_STRING
    buf.extend(_encode_abx_interned("name"))
    buf.extend(_encode_abx_string("com.example.game"))
    buf.append(15 | 0x20)  # ATTRIBUTE ("codePath") | TYPE_STRING
    buf.extend(_encode_abx_interned("codePath"))
    buf.extend(_encode_abx_string("/data/app/~~abc/com.example.game-1"))
    buf.append(3 | 0x20)  # END_TAG ("package")
    buf.extend(_encode_abx_interned("package"))
    buf.append(3 | 0x20)  # END_TAG ("packages")
    buf.extend(_encode_abx_interned("packages"))
    buf.append(1 | 0x10)  # END_DOCUMENT | TYPE_NULL

    abx_file = tmp_path / "packages.xml"
    abx_file.write_bytes(bytes(buf))

    found = _AbxReader(abx_file).find_package_code_paths({"com.example.game"})
    assert found == {"com.example.game": "/data/app/~~abc/com.example.game-1"}


def test_instance_service_get_android_version(tmp_path):
    from waydroid_aio.core.instance_service import InstanceService

    inst = tmp_path / "inst"
    inst.mkdir()
    svc = InstanceService(inst)
    # Empty string when no prop files exist
    assert svc.get_android_version() == ""

    (inst / "waydroid_base.prop").write_text("ro.build.version.release=13\n", encoding="utf-8")
    assert svc.get_android_version() == "13"

    # waydroid.prop overrides waydroid_base.prop
    (inst / "waydroid.prop").write_text("ro.build.version.release=14\n", encoding="utf-8")
    assert svc.get_android_version() == "14"


def test_bridge_run_ext_tx_uses_single_fd_and_tar_filter():
    text = BRIDGE_SCRIPT.read_text(encoding="utf-8")
    assert 'filter="tar"' in text
    assert 'getattr(os, "O_NOFOLLOW", 0)' in text
    assert "Copy source escapes staging cache" in text
    assert "extract_overlay: archive escapes staging cache" in text

"""Slice 5 headless regression tests: TransferController, GsfTarget, DisplayPresets, Diagnostics."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from waydroid_aio.core.diagnostics_service import (
    collect_fast_checks,
    collect_instance_logs_async,
    filter_log_lines,
    run_single_check,
)
from waydroid_aio.core.display_presets import (
    DISPLAY_DPI_BOUNDS,
    DISPLAY_HEIGHT_BOUNDS,
    DISPLAY_PRESET_SPECS,
    DISPLAY_WIDTH_BOUNDS,
    clamp_display_mode,
    match_display_preset,
)
from waydroid_aio.core.gsf_service import GsfTarget, prepare_gsf_instance
from waydroid_aio.core.instance_service import InstanceService
from waydroid_aio.core.instance_store import InstanceConfig
from waydroid_aio.core.transfer_controller import SingleFlightTransferController


def test_single_flight_transfer_controller_rejects_concurrent_and_tracks_generations():
    async def _run() -> None:
        ctrl = SingleFlightTransferController()
        started = asyncio.Event()
        release = asyncio.Event()
        results: list[str] = []

        async def _job1(_gen: int, _cancel: asyncio.Event) -> str:
            started.set()
            await release.wait()
            return "ok-1"

        gen1 = ctrl.start("export", "inst1", _job1, on_success=lambda r: results.append(r))
        assert gen1 == 1
        await started.wait()
        assert ctrl.is_busy

        # Second concurrent start is rejected cleanly
        gen_dup = ctrl.start("import", "inst2", _job1)
        assert gen_dup is None

        release.set()
        await asyncio.sleep(0.02)
        assert not ctrl.is_busy
        assert results == ["ok-1"]

        # Next transfer gets monotonic generation 2 and can be cancelled
        cancelled_called = False

        async def _job2(_gen: int, _cancel: asyncio.Event) -> str:
            await asyncio.sleep(10)
            return "never"

        def _on_cancel() -> None:
            nonlocal cancelled_called
            cancelled_called = True

        gen2 = ctrl.start("ota", "GAPPS", _job2, on_cancelled=_on_cancel)
        assert gen2 == 2
        await asyncio.sleep(0.01)
        assert ctrl.cancel() is True
        await asyncio.sleep(0.02)
        assert cancelled_called is True
        assert not ctrl.is_busy

    asyncio.run(_run())


def test_single_flight_transfer_controller_preflight_failure():
    async def _run() -> None:
        ctrl = SingleFlightTransferController()
        errors: list[str] = []

        async def _bad_preflight() -> None:
            raise RuntimeError("Active mounts detected")

        async def _never_run(_gen: int, _cancel: asyncio.Event) -> str:
            raise AssertionError("Should not run when preflight fails")

        gen = ctrl.start(
            "export",
            "inst1",
            _never_run,
            preflight=_bad_preflight,
            on_error=lambda exc: errors.append(str(exc)),
        )
        assert gen == 1
        await asyncio.sleep(0.02)
        assert errors == ["Active mounts detected"]
        assert not ctrl.is_busy

    asyncio.run(_run())


def test_gsf_target_and_prepare_gsf_instance_enforce_id_slot_consistency():
    cfg_a = InstanceConfig(id="alpha", name="Alpha", slot=1)
    svc_a = InstanceService(instance_id="alpha", slot=1)
    svc_b = InstanceService(instance_id="beta", slot=2)

    target = GsfTarget(config=cfg_a, service=svc_a, label="Alpha (slot 1)")
    assert target.config.id == "alpha"

    with pytest.raises(ValueError, match="mismatch"):
        GsfTarget(config=cfg_a, service=svc_b, label="Broken")

    async def _run_mismatch() -> None:
        with pytest.raises(ValueError, match="mismatch"):
            await prepare_gsf_instance(svc_b, instance_cfg=cfg_a)

    asyncio.run(_run_mismatch())


def test_display_presets_clamp_and_match():
    assert clamp_display_mode(100, 99999, 50) == (
        DISPLAY_WIDTH_BOUNDS[0],
        DISPLAY_HEIGHT_BOUNDS[1],
        DISPLAY_DPI_BOUNDS[0],
    )
    first = DISPLAY_PRESET_SPECS[0]
    assert match_display_preset(first.width, first.height, first.dpi) == 0
    assert match_display_preset(1111, 777, 222) is None


def test_diagnostics_fast_checks_filter_and_async_logs(tmp_path: Path):
    checks = collect_fast_checks(tmp_path)
    ids = {c.check_id for c in checks}
    assert {
        "binder",
        "gpu",
        "wayland",
        "host_bridge",
        "bwrap",
        "tools",
        "base_images",
        "disk",
    } <= ids
    disk_check = run_single_check("disk", tmp_path)
    assert disk_check is not None and disk_check.check_id == "disk"

    sample = (
        "2026-01-01 INFO Boot started\n"
        "2026-01-01 WARNING Low memory\n"
        "2026-01-01 ERROR Binder failed\n"
        "2026-01-01 DEBUG Verbose trace\n"
    )
    assert "Binder failed" in filter_log_lines(sample, severity="error")
    assert "Low memory" not in filter_log_lines(sample, severity="error")
    assert "Low memory" in filter_log_lines(sample, severity="warn")
    assert "Verbose trace" not in filter_log_lines(sample, severity="info")
    assert filter_log_lines(sample, query="binder").strip().endswith("Binder failed")

    logs = asyncio.run(collect_instance_logs_async(tmp_path, serial=None))
    assert set(logs.keys()) == {"app", "waydroid", "android"}


def test_detect_binder_support_shared_across_diagnostics_wizard_and_manager():
    from waydroid_aio.core.diagnostics_service import detect_binder_support

    detected, detail = detect_binder_support()
    assert isinstance(detected, bool)
    assert isinstance(detail, str) and detail

    root = Path(__file__).resolve().parent.parent
    wizard_src = (root / "app/waydroid_aio/ui/manager/setup_wizard_dialog.py").read_text(
        encoding="utf-8"
    )
    manager_src = (root / "app/waydroid_aio/ui/manager/instance_manager_window.py").read_text(
        encoding="utf-8"
    )
    assert "detect_binder_support" in wizard_src
    assert "detect_binder_support" in manager_src
    assert "_refresh_binder_banner" in manager_src


def test_extension_manager_cancel_emits_operation_cancelled_and_serializes_preflight(
    tmp_path: Path,
):
    from waydroid_aio.core.extensions.manager import ExtensionManager
    from waydroid_aio.core.extensions.models import (
        Catalog,
        Extension,
        ExtensionCancelledError,
        Release,
    )

    cfg = InstanceConfig(id="ext-test", name="ExtTest", slot=1)

    class _FakeBridge:
        appdir = tmp_path

    class _FakeRepo:
        def __init__(self) -> None:
            self.fetch_started = asyncio.Event()
            self.release_fetch = asyncio.Event()
            self.fetch_calls = 0

        async def fetch_remote_index(self) -> Catalog:
            self.fetch_calls += 1
            self.fetch_started.set()
            await self.release_fetch.wait()
            rel = Release(
                id="r1",
                version="1.0",
                variant="default",
                package_name="demo",
                path="demo/1.0",
                arch=("x86_64",),
                android_versions=("11",),
            )
            ext = Extension(id="demo", name="Demo", category="tools", releases=(rel,))
            return Catalog(
                schema_version=2,
                generated_at="2026-01-01T00:00:00Z",
                categories=(),
                extensions=(ext,),
            )

        async def fetch_release_hooks(self, _rel: Release):
            return None

    async def _run() -> None:
        repo = _FakeRepo()
        mgr = ExtensionManager(cfg, tmp_path, _FakeBridge())  # type: ignore[arg-type]
        mgr.repository = repo  # type: ignore[assignment]

        cancelled_events: list[tuple[str, str, str]] = []
        failed_events: list[tuple[str, str, str]] = []
        stages: list[str] = []

        mgr.on(
            "operation-cancelled", lambda eid, rid, msg: cancelled_events.append((eid, rid, msg))
        )
        mgr.on("operation-failed", lambda eid, rid, msg: failed_events.append((eid, rid, msg)))
        mgr.on("operation-progress", lambda _e, _r, stage, _m, _f: stages.append(stage))

        task = asyncio.create_task(mgr.install_release("demo", "r1"))
        await repo.fetch_started.wait()
        assert mgr.is_busy()
        assert "preparing" in stages
        assert mgr.request_cancel() is True
        repo.release_fetch.set()

        with pytest.raises(ExtensionCancelledError):
            await task

        assert len(cancelled_events) == 1
        assert failed_events == []
        assert not mgr.is_busy()

    asyncio.run(_run())


def test_slice5_ui_invariants_diagnostics_base_images_extensions_and_manager():
    root = Path(__file__).resolve().parent.parent

    diag_src = (root / "app/waydroid_aio/ui/diagnostics_dialog.py").read_text(encoding="utf-8")
    assert 'check.fix_action == "open_images" and not callable(self._on_open_images)' in diag_src
    assert "No logs available to copy" in diag_src

    base_img_src = (root / "app/waydroid_aio/ui/manager/base_image_dialog.py").read_text(
        encoding="utf-8"
    )
    assert "_start_local_import" in base_img_src
    assert 'self._transfer_controller.start(\n            "import"' in base_img_src
    assert "_can_start_transfer" in base_img_src
    assert "transfer_gen: int | None = None" in base_img_src

    ext_view_src = (root / "app/waydroid_aio/ui/manager/extension_view.py").read_text(
        encoding="utf-8"
    )
    assert '"operation-cancelled"' in ext_view_src
    assert "except ExtensionCancelledError:" in ext_view_src
    assert "_ext_requires_bwrap" in ext_view_src

    mgr_src = (root / "app/waydroid_aio/ui/manager/instance_manager_window.py").read_text(
        encoding="utf-8"
    )
    assert "if row.get_visible()" in mgr_src
    assert "has_stopped_sel" in mgr_src
    assert "refresh_extensions=True" in mgr_src
    assert "set_runtime_mode" in mgr_src


def test_slice4_resolver_clone_inherit_and_manager_dialog_contracts(tmp_path: Path) -> None:
    from waydroid_aio.core.extensions.models import Extension, Release
    from waydroid_aio.core.extensions.resolver import recommend_release
    from waydroid_aio.core.instance_store import InstanceStore

    # 1. recommend_release returns None when no compatible release exists
    ext = Extension(
        id="arm-only",
        name="ARM Only",
        category="other",
        releases=(
            Release(
                id="r1",
                version="1.0",
                package_name="arm-only-1.0",
                variant="arm64",
                path="https://example.invalid/arm-only.zip",
                arch=("arm64",),
                android_versions=("11",),
            ),
        ),
    )
    assert recommend_release(ext, "x86_64", "11") is None
    assert recommend_release(ext, "arm64", "11") is not None

    # 2. clone_instance honors inherit_images_path=False
    store = InstanceStore(aio_home=tmp_path / "aio")
    custom_dir = tmp_path / "custom-images"
    custom_dir.mkdir()
    src = store.create_instance("Src", images_path=str(custom_dir))
    inherited = store.clone_instance(src.id, "Inherited", inherit_images_path=True)
    assert inherited.images_path == str(custom_dir.resolve())
    cleared = store.clone_instance(src.id, "Cleared", inherit_images_path=False)
    assert cleared.images_path is None

    # 3. Structural contracts across Slice 4 UI modules
    root = Path(__file__).resolve().parent.parent
    mgr_src = (root / "app/waydroid_aio/ui/manager/instance_manager_window.py").read_text(
        encoding="utf-8"
    )
    assert "def handle_select_tab(" in mgr_src
    assert "def restore_synced_windows(" in mgr_src
    assert "_tab_search_queries" in mgr_src
    assert "_reset_filters_btn" in mgr_src
    assert 'f"inst:{inst.id}"' in mgr_src
    assert "on_bwrap_status=self._on_bwrap_status_changed" in mgr_src

    ext_src = (root / "app/waydroid_aio/ui/manager/extension_view.py").read_text(encoding="utf-8")
    assert "_OPERATION_LABELS" in ext_src
    assert "on_bwrap_status" in ext_src
    assert "target_rel = recommended" in ext_src

    new_inst_src = (root / "app/waydroid_aio/ui/manager/new_instance_dialog.py").read_text(
        encoding="utf-8"
    )
    assert "_on_source_changed" in new_inst_src
    assert "inherit_images_path=False" in new_inst_src
    assert "Adw.Toast.new" not in new_inst_src

    wizard_src = (root / "app/waydroid_aio/ui/manager/setup_wizard_dialog.py").read_text(
        encoding="utf-8"
    )
    assert "class SetupWizardOutcome" in wizard_src
    assert "DialogTaskTracker" in wizard_src
    assert 'self.connect("closed", self._on_dialog_closed)' in wizard_src
    assert "Adw.Toast.new" not in wizard_src

    diag_src = (root / "app/waydroid_aio/ui/diagnostics_dialog.py").read_text(encoding="utf-8")
    assert "DialogTaskTracker" in diag_src
    assert "_SUPPORTED_INLINE_FIXES" in diag_src
    assert "if self._closed or gen != self._refresh_gen:" in diag_src

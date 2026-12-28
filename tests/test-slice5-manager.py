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

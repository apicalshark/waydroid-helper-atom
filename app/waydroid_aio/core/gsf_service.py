"""Headless Google Services Framework (GSF) certification helpers (zero GTK)."""

from __future__ import annotations

from .instance_service import InstanceService

GOOGLE_SERVICE_PACKAGES: list[str] = [
    "com.google.android.gms",
    "com.android.vending",
]


async def retrieve_gsf_id(service: InstanceService, timeout: int = 30) -> str:
    """Retrieve the Google Services Framework (GSF) Android ID for an instance."""
    return await service.get_android_id(timeout=timeout)


async def clear_google_services(service: InstanceService) -> None:
    """Clear Google Play Services and Play Store data to re-trigger device certification."""
    await service.clear_package_data(list(GOOGLE_SERVICE_PACKAGES))

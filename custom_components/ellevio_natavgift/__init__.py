"""Ellevio elnätsavgift – beräknar elnätskostnaden från en energisensor."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .tracker import NetFeeTracker

PLATFORMS = [Platform.SENSOR]

type EllevioConfigEntry = ConfigEntry[NetFeeTracker]


async def async_setup_entry(hass: HomeAssistant, entry: EllevioConfigEntry) -> bool:
    tracker = NetFeeTracker(hass, entry)
    await tracker.async_start()
    entry.runtime_data = tracker
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: EllevioConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        await entry.runtime_data.async_stop()
    return ok


async def _async_reload(hass: HomeAssistant, entry: EllevioConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)

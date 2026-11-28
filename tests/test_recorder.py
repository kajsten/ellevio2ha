from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.ellevio_natavgift.const import DOMAIN
from custom_components.ellevio_natavgift.tracker import NetFeeTracker

NP = "sensor.nordpool_kwh_se3_sek_3_10_025"


async def test_prices_from_history(recorder_mock, hass: HomeAssistant, freezer, enable_custom_integrations):
    await hass.config.async_set_time_zone("Europe/Stockholm")
    tz = dt_util.get_default_time_zone()
    t0 = datetime(2026, 11, 28, 0, 0, tzinfo=tz)
    for i, price in enumerate([1.0, 2.0, 3.0, 4.0, 2.0, 2.0, 2.0, 2.0]):  # kvartspriser
        freezer.move_to(t0 + timedelta(minutes=15 * i))
        hass.states.async_set(NP, str(price), {"unit_of_measurement": "SEK/kWh"})
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    freezer.move_to(t0 + timedelta(hours=2, minutes=5))

    entry = MockConfigEntry(domain=DOMAIN, data={"energy_sources": ["sensor.x"], "spot_price_entity": NP})
    entry.add_to_hass(hass)
    tracker = NetFeeTracker(hass, entry)
    prices = await tracker._async_prices_from_history(t0, t0 + timedelta(hours=2), 1.0)
    assert round(prices[t0], 4) == 2.5
    assert round(prices[t0 + timedelta(hours=1)], 4) == 2.0

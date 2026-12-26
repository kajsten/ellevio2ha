from datetime import datetime

from freezegun.api import FrozenDateTimeFactory
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.ellevio_natavgift.const import DOMAIN

SRC = "sensor.slimmelezer_energy_consumed"
ATTRS = {"unit_of_measurement": "kWh", "device_class": "energy", "state_class": "total_increasing"}


async def test_flow_and_sensors(hass: HomeAssistant, freezer: FrozenDateTimeFactory, enable_custom_integrations):
    await hass.config.async_set_time_zone("Europe/Stockholm")
    freezer.move_to(dt_util.as_utc(datetime(2026, 11, 28, 17, 5, tzinfo=dt_util.get_default_time_zone())))
    hass.states.async_set(SRC, "10000.0", ATTRS)
    # Nord Pool-sensor ska hittas automatiskt via elområde SE3
    hass.states.async_set("sensor.nord_pool_se3_current_price", "1.20", {"unit_of_measurement": "SEK/kWh"})

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Täby elnät", "energy_sources": [SRC], "fuse": "25", "price_area": "SE3", "spot_excl_vat": True}
    )
    assert result["step_id"] == "prices"
    schema_defaults = {str(k): k.default() for k in result["data_schema"].schema if hasattr(k, "default")}
    assert schema_defaults["fixed_fee"] == 740.0
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"fixed_fee": 740, "transfer_ore": 26.0, "include_energy_tax": True,
         "energy_tax_ore": 36.0, "north_tax_deduction": False,
         "effect_simulation": True, "effect_price": 81.25},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["spot_price_entity"] is None
    await hass.async_block_till_done()

    states = {s.entity_id: s for s in hass.states.async_all("sensor") if s.entity_id != SRC}
    print(sorted(states))
    cost_id = next(e for e in states if "elnatskostnad_denna_manad" in e or "grid_cost_this_month" in e)

    hass.states.async_set(SRC, "10002.5", ATTRS)
    await hass.async_block_till_done()
    freezer.tick(20)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    cost = hass.states.get(cost_id)
    print(cost.state, cost.attributes)
    assert float(cost.state) == round(740 + 2.5 * 0.71, 2)
    spot = next(hass.states.get(e) for e in states if "spot_cost" in e)
    assert float(spot.state) == round(2.5 * 1.20 * 1.25, 2)
    total_price = next(hass.states.get(e) for e in states if "total_electricity_price" in e)
    assert float(total_price.state) == round(1.5 + 0.71, 4)
    print(total_price.attributes)

    # Timbyte -> topp registreras
    freezer.move_to(dt_util.as_utc(datetime(2026, 11, 28, 18, 0, 2, tzinfo=dt_util.get_default_time_zone())))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    peak = next(s for e, s in [(e, hass.states.get(e)) for e in states] if "peak" in e or "effekttopp" in e)
    print(peak.state, peak.attributes)
    assert round(float(peak.state), 3) == round(2.5 / 3, 3)

    assert await hass.config_entries.async_unload(result["result"].entry_id)


async def test_options_flow(hass: HomeAssistant, enable_custom_integrations):
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    hass.states.async_set(SRC, "500", ATTRS)
    entry = MockConfigEntry(domain=DOMAIN, title="Test", data={
        "energy_sources": [SRC], "fuse": "20", "fixed_fee": 590, "transfer_ore": 26.0,
        "include_energy_tax": False, "energy_tax_ore": 36.0, "effect_simulation": False,
        "effect_price": 81.25})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len([s for s in hass.states.async_all("sensor") if s.entity_id != SRC]) == 4

    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"energy_sources": [SRC], "fuse": "35", "price_area": "SE1", "spot_excl_vat": False})
    defaults = {str(k): k.default() for k in r["data_schema"].schema if hasattr(k, "default")}
    assert defaults["fixed_fee"] == 1130.0
    r = await hass.config_entries.options.async_configure(r["flow_id"], {**defaults, "include_energy_tax": True, "effect_simulation": True, "north_tax_deduction": True})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    sensors = [s for s in hass.states.async_all("sensor") if s.entity_id != SRC]
    assert len(sensors) == 7  # ingen spotsensor -> inga spotsensorer
    cost = next(s for s in sensors if "grid_cost_this_month" in s.entity_id)
    assert float(cost.state) == 1130.0
    price = next(s for s in sensors if "variable_grid_price" in s.entity_id)
    assert float(price.state) == 0.59
    assert price.attributes["elområde"] == "SE1"


async def test_validation_bovallstrand_case(hass: HomeAssistant, enable_custom_integrations):
    """Tibber-månadssensor och HACS Nordpool med fel moms ska stoppas i flödet."""
    from homeassistant.helpers import entity_registry as er
    reg = er.async_get(hass)
    tib = reg.async_get_or_create("sensor", "tibber", "kv3_monthly", suggested_object_id="kvadratgatan_3_monthly_net_consumption")
    hass.states.async_set(tib.entity_id, "282.39", ATTRS)
    hass.states.async_set(SRC, "16140.5", ATTRS)
    np = "sensor.nordpool_kwh_se3_sek_3_10_025"
    hass.states.async_set(np, "2.241", {"unit_of_measurement": "SEK/kWh"})

    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    base = {"name": "Bovall", "fuse": "25", "price_area": "SE3"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {**base, "energy_sources": [tib.entity_id], "spot_price_entity": np, "spot_excl_vat": True})
    assert r["errors"] == {"energy_sources": "tibber_delayed", "spot_excl_vat": "spot_vat_mismatch"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {**base, "energy_sources": [SRC], "spot_price_entity": SRC, "spot_excl_vat": False})
    assert r["errors"] == {"spot_price_entity": "spot_unit"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {**base, "energy_sources": [SRC], "spot_price_entity": np, "spot_excl_vat": False})
    assert r["step_id"] == "prices"


async def test_autodetect_hacs_nordpool(hass: HomeAssistant, enable_custom_integrations):
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    hass.states.async_set(SRC, "500", ATTRS)
    hass.states.async_set("sensor.nordpool_kwh_se3_sek_3_10_025", "2.0", {"unit_of_measurement": "SEK/kWh"})
    entry = MockConfigEntry(domain=DOMAIN, title="Auto", data={
        "energy_sources": [SRC], "fuse": "25", "price_area": "SE3", "spot_price_entity": None,
        "spot_excl_vat": True, "fixed_fee": 740, "transfer_ore": 26.0, "include_energy_tax": True,
        "energy_tax_ore": 36.0, "effect_simulation": False, "effect_price": 81.25})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    price = next(s for s in hass.states.async_all("sensor") if "total_electricity_price" in s.entity_id)
    # Auto-detekterad HACS-sensor är inkl. moms -> ingen extra moms trots att rutan var på
    assert price.attributes["spotsensor_automatisk"] is True
    assert float(price.state) == round(2.0 + 0.71, 4)


async def test_stale_source_issue(hass: HomeAssistant, freezer: FrozenDateTimeFactory, enable_custom_integrations):
    from homeassistant.helpers import issue_registry as ir
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    await hass.config.async_set_time_zone("Europe/Stockholm")
    tz = dt_util.get_default_time_zone()
    freezer.move_to(dt_util.as_utc(datetime(2026, 11, 28, 10, 30, tzinfo=tz)))
    hass.states.async_set(SRC, "500", ATTRS)
    entry = MockConfigEntry(domain=DOMAIN, title="Stale", data={"energy_sources": [SRC], "fuse": "25"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    issue_id = f"stale_source_{entry.entry_id}"

    freezer.move_to(dt_util.as_utc(datetime(2026, 11, 28, 13, 0, 2, tzinfo=tz)))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    hass.states.async_set(SRC, "501", ATTRS)
    freezer.move_to(dt_util.as_utc(datetime(2026, 11, 28, 14, 0, 2, tzinfo=tz)))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    cons = next(s for s in hass.states.async_all("sensor") if "consumption_this_month" in s.entity_id)
    assert cons.attributes["källa_inaktuell"] is False


async def test_supplier_cost_sensor(hass: HomeAssistant, freezer: FrozenDateTimeFactory, enable_custom_integrations):
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    await hass.config.async_set_time_zone("Europe/Stockholm")
    tz = dt_util.get_default_time_zone()
    freezer.move_to(dt_util.as_utc(datetime(2026, 11, 28, 9, 0, tzinfo=tz)))
    hass.states.async_set(SRC, "1000", ATTRS)
    hass.states.async_set("sensor.kv3_monthly_cost", "684.59", {"unit_of_measurement": "SEK", "device_class": "monetary"})
    hass.states.async_set("sensor.kv3_monthly_net_consumption", "282.39", ATTRS)
    entry = MockConfigEntry(domain=DOMAIN, title="Bovall", data={
        "energy_sources": [SRC], "fuse": "25", "supplier_cost_entity": "sensor.kv3_monthly_cost",
        "supplier_kwh_entity": "sensor.kv3_monthly_net_consumption"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # 300 kWh denna månad enligt SlimmeLezer
    for v in ("1075", "1150", "1225", "1300"):
        hass.states.async_set(SRC, v, ATTRS)
        await hass.async_block_till_done()
    freezer.tick(20); async_fire_time_changed(hass); await hass.async_block_till_done()
    sup = next(s for s in hass.states.async_all("sensor") if "energy_supplier_cost" in s.entity_id)
    avg = 684.59 / 282.39
    assert float(sup.state) == round(684.59 + (300 - 282.39) * avg, 2)
    tot = next(s for s in hass.states.async_all("sensor") if "total_electricity_cost" in s.entity_id)
    grid = next(s for s in hass.states.async_all("sensor") if "grid_cost_this_month" in s.entity_id)
    assert float(tot.state) == round(float(grid.state) + float(sup.state), 2)
    assert tot.attributes["elhandel_källa"] == "sensor.kv3_monthly_cost"

    # Månadsskifte: Tibber visar fortfarande november -> räknas som 0 i december
    freezer.move_to(dt_util.as_utc(datetime(2026, 12, 1, 0, 30, tzinfo=tz)))
    hass.states.async_set(SRC, "1301", ATTRS)
    await hass.async_block_till_done()
    freezer.tick(20); async_fire_time_changed(hass); await hass.async_block_till_done()
    sup = hass.states.get(sup.entity_id)
    assert float(sup.state) == 0.0  # ingen spotsensor som reserv -> 0
    assert sup.attributes["ej_fakturerad_kwh"] == 1.0


async def test_supplier_pair_required(hass: HomeAssistant, enable_custom_integrations):
    hass.states.async_set(SRC, "1", ATTRS)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"name": "X", "energy_sources": [SRC], "fuse": "25", "price_area": "SE3", "spot_excl_vat": False, "supplier_cost_entity": "sensor.kv3_monthly_cost"})
    assert r["errors"] == {"supplier_kwh_entity": "supplier_pair"}


async def _setup_entry(hass, data):
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    entry = MockConfigEntry(domain=DOMAIN, title="Täby", data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _sensor(hass, part):
    return next(s for s in hass.states.async_all("sensor") if part in s.entity_id)


async def test_auto_prices_switch_at_new_year(hass: HomeAssistant, freezer: FrozenDateTimeFactory, enable_custom_integrations):
    await hass.config.async_set_time_zone("Europe/Stockholm")
    tz = dt_util.get_default_time_zone()
    freezer.move_to(dt_util.as_utc(datetime(2026, 12, 31, 22, 0, tzinfo=tz)))
    hass.states.async_set(SRC, "1000", ATTRS)
    # Gamla manuella värden finns sparade men ska ignoreras med automatiska priser (standard)
    await _setup_entry(hass, {"energy_sources": [SRC], "fuse": "25", "fixed_fee": 740,
                              "transfer_ore": 26.0, "energy_tax_ore": 36.0})
    hass.states.async_set(SRC, "1010", ATTRS)
    await hass.async_block_till_done()
    freezer.tick(20); async_fire_time_changed(hass); await hass.async_block_till_done()
    assert float(_sensor(hass, "grid_cost_this_month").state) == round(740 + 10 * 0.71, 2)

    # Nyårsnatt: ny månad -> 2027 års priser
    freezer.move_to(dt_util.as_utc(datetime(2027, 1, 1, 0, 0, 1, tzinfo=tz)))
    async_fire_time_changed(hass); await hass.async_block_till_done()
    hass.states.async_set(SRC, "1012", ATTRS)
    await hass.async_block_till_done()
    freezer.tick(20); async_fire_time_changed(hass); await hass.async_block_till_done()
    cost = _sensor(hass, "grid_cost_this_month")
    tax = 36.2 / 100 * 1.25
    assert float(cost.state) == round(776 + 2 * (0.272 + tax), 2)
    assert cost.attributes["föregående_månad"]["elnätskostnad_kr"] == round(740 + 10 * 0.71, 2)
    assert "2027" in cost.attributes["prislista"]
    assert float(_sensor(hass, "variable_grid_price").state) == round(0.272 + tax, 4)


async def test_manual_prices_kept(hass: HomeAssistant, freezer: FrozenDateTimeFactory, enable_custom_integrations):
    await hass.config.async_set_time_zone("Europe/Stockholm")
    tz = dt_util.get_default_time_zone()
    freezer.move_to(dt_util.as_utc(datetime(2027, 1, 5, 12, 0, tzinfo=tz)))
    hass.states.async_set(SRC, "1000", ATTRS)
    await _setup_entry(hass, {"energy_sources": [SRC], "fuse": "25", "auto_prices": False,
                              "fixed_fee": 700, "transfer_ore": 20.0, "energy_tax_ore": 30.0})
    assert float(_sensor(hass, "grid_cost_this_month").state) == 700.0
    assert float(_sensor(hass, "variable_grid_price").state) == round(0.20 + 0.30 * 1.25, 4)

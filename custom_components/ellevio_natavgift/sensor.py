"""Sensorer för Ellevio elnätsavgift."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import EllevioConfigEntry
from .const import CONF_EFFECT_SIM, DOMAIN
from .tracker import NetFeeTracker

CURRENCY = "SEK"


@dataclass(frozen=True, kw_only=True)
class EllevioSensorDescription(SensorEntityDescription):
    value_fn: Callable[[NetFeeTracker], Any]
    attrs_fn: Callable[[NetFeeTracker], dict[str, Any]] | None = None
    effect_sim: bool = False
    needs_spot: bool = False
    needs_supplier: bool = False
    needs_spot_or_supplier: bool = False


def _cost_attrs(t: NetFeeTracker) -> dict[str, Any]:
    c = t.calc
    return {
        "månad": c.month.month,
        "förbrukning_kwh": round(c.month.energy_kwh, 3),
        "fast_avgift_kr": round(c.fixed_cost(), 2),
        "överföringsavgift_kr": round(c.transfer_cost(), 2),
        "energiskatt_kr": round(c.energy_tax_cost(), 2),
        "energiskatt_inkluderad": c.tariff.include_energy_tax,
        "energiskatt_öre_exkl_moms": round(c.tariff.effective_energy_tax_ore, 2),
        "skatteavdrag_norra_sverige": c.tariff.north_deduction,
        "elområde": t.area,
        "automatiska_priser": t.auto_prices,
        "prislista": t.price_source,
        "föregående_månad": c.previous_month,
        "återskapad_från_statistik": t.backfilled,
    }


def _spot_attrs(t: NetFeeTracker) -> dict[str, Any]:
    spot = t.spot_price()
    return {
        "elområde": t.area,
        "spotsensor": t.spot_entity,
        "spotsensor_automatisk": t.spot_auto,
        "spotpris_inkl_moms_kr_kwh": (
            None if spot is None else round(t.calc.tariff.spot_incl_vat(spot), 4)
        ),
        "nätpris_kr_kwh": round(t.calc.tariff.variable_price_kr, 4),
    }


def _energy_cost(t: NetFeeTracker) -> tuple[float, str] | None:
    """Elhandelskostnad: elhandlarens månadskostnad om den finns, annars spotkostnad."""
    if (c := t.supplier_cost()) is not None:
        return c["total"], t.supplier_cost_entity or "elhandlare"
    if t.spot_entity:
        return t.calc.spot_cost(), "spotpris"
    return None


def _supplier_attrs(t: NetFeeTracker) -> dict[str, Any]:
    c = t.supplier_cost()
    base = {
        "kostnadssensor": t.supplier_cost_entity,
        "kwh_sensor": t.supplier_kwh_entity,
    }
    if c is None:
        return base
    return {
        **base,
        "elhandlarens_kostnad_kr": round(c["supplier_cost"], 2),
        "täckt_kwh": round(c["covered_kwh"], 3),
        "ej_fakturerad_kwh": round(c["uncovered_kwh"], 3),
        "snittpris_kr_kwh": None if c["avg_price"] is None else round(c["avg_price"], 4),
        "uppskattad_del_kr": round(c["estimate"], 2),
        "elhandlare_uppdaterad": c["updated"],
    }


def _peak_attrs(t: NetFeeTracker) -> dict[str, Any]:
    c = t.calc
    return {
        "toppar": [
            {"datum": d, "timme": f"{h:02d}:00", "kw": kw}
            for d, h, kw in c.month.top_peaks(c.tariff.peak_count)
        ],
        "antal_toppar": c.tariff.peak_count,
        "nattfaktor_22_06": c.tariff.night_factor,
    }


SENSORS: tuple[EllevioSensorDescription, ...] = (
    EllevioSensorDescription(
        key="cost_month",
        translation_key="cost_month",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=2,
        value_fn=lambda t: round(t.calc.total_cost(), 2),
        attrs_fn=_cost_attrs,
    ),
    EllevioSensorDescription(
        key="cost_forecast",
        translation_key="cost_forecast",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=0,
        value_fn=lambda t: (
            None if (f := t.calc.forecast(dt_util.now())) is None else round(f, 2)
        ),
    ),
    EllevioSensorDescription(
        key="energy_month",
        translation_key="energy_month",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value_fn=lambda t: round(t.calc.month.energy_kwh, 3),
        attrs_fn=lambda t: {
            "källor": t.sources,
            "källa_senast_rapporterad": (
                t.source_last_report.isoformat() if t.source_last_report else None
            ),
            "källa_inaktuell": t.source_stale,
        },
    ),
    EllevioSensorDescription(
        key="variable_price",
        translation_key="variable_price",
        native_unit_of_measurement=f"{CURRENCY}/{UnitOfEnergy.KILO_WATT_HOUR}",
        suggested_display_precision=4,
        value_fn=lambda t: round(t.calc.tariff.variable_price_kr, 4),
        attrs_fn=lambda t: {
            "överföringsavgift_kr_kwh": round(t.calc.tariff.transfer_ore / 100, 4),
            "energiskatt_inkl_moms_kr_kwh": round(t.calc.tariff.energy_tax_incl_vat_kr, 4),
            "elområde": t.area,
        },
    ),
    EllevioSensorDescription(
        key="total_price",
        translation_key="total_price",
        native_unit_of_measurement=f"{CURRENCY}/{UnitOfEnergy.KILO_WATT_HOUR}",
        suggested_display_precision=4,
        value_fn=lambda t: (
            None if (p := t.calc.tariff.total_price_kr(t.spot_price())) is None else round(p, 4)
        ),
        attrs_fn=_spot_attrs,
        needs_spot=True,
    ),
    EllevioSensorDescription(
        key="spot_cost_month",
        translation_key="spot_cost_month",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=2,
        value_fn=lambda t: round(t.calc.spot_cost(), 2),
        attrs_fn=lambda t: {
            **_spot_attrs(t),
            "kwh_utan_spotpris": round(t.calc.month.spot_missing_kwh, 3),
        },
        needs_spot=True,
    ),
    EllevioSensorDescription(
        key="supplier_cost_month",
        translation_key="supplier_cost_month",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=2,
        value_fn=lambda t: (
            None if (c := t.supplier_cost()) is None else round(c["total"], 2)
        ),
        attrs_fn=_supplier_attrs,
        needs_supplier=True,
    ),
    EllevioSensorDescription(
        key="total_cost_month",
        translation_key="total_cost_month",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=2,
        value_fn=lambda t: (
            None if (e := _energy_cost(t)) is None else round(t.calc.total_cost() + e[0], 2)
        ),
        attrs_fn=lambda t: {
            "elnät_kr": round(t.calc.total_cost(), 2),
            "elhandel_kr": None if (e := _energy_cost(t)) is None else round(e[0], 2),
            "elhandel_källa": None if (e := _energy_cost(t)) is None else e[1],
            "elområde": t.area,
        },
        needs_spot_or_supplier=True,
    ),
    EllevioSensorDescription(
        key="hour_power",
        translation_key="hour_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=2,
        value_fn=lambda t: round(t.calc.current_hour_projected_kw(dt_util.now()), 3),
        attrs_fn=lambda t: {"kwh_hittills_denna_timme": round(t.calc.current_hour_kwh, 3)},
        effect_sim=True,
    ),
    EllevioSensorDescription(
        key="peak_average",
        translation_key="peak_average",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=2,
        value_fn=lambda t: round(t.calc.month.peak_average(t.calc.tariff.peak_count), 3),
        attrs_fn=_peak_attrs,
        effect_sim=True,
    ),
    EllevioSensorDescription(
        key="effect_fee_sim",
        translation_key="effect_fee_sim",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=CURRENCY,
        suggested_display_precision=0,
        value_fn=lambda t: round(t.calc.simulated_effect_fee(), 2),
        attrs_fn=lambda t: {"pris_kr_per_kw": t.calc.tariff.effect_price},
        effect_sim=True,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EllevioConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    tracker = entry.runtime_data
    sim = {**entry.data, **entry.options}.get(CONF_EFFECT_SIM, True)
    async_add_entities(
        EllevioSensor(tracker, entry, d)
        for d in SENSORS
        if (sim or not d.effect_sim)
        and (tracker.spot_entity or not d.needs_spot)
        and (tracker.has_supplier or not d.needs_supplier)
        and (tracker.spot_entity or tracker.has_supplier or not d.needs_spot_or_supplier)
    )


class EllevioSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    entity_description: EllevioSensorDescription

    def __init__(
        self, tracker: NetFeeTracker, entry: EllevioConfigEntry, description: EllevioSensorDescription
    ) -> None:
        self.entity_description = description
        self._tracker = tracker
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="Ellevio (beräknad)",
            model="Säkringsabonnemang 16–63 A",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._tracker.async_add_listener(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self._tracker)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self._tracker)

    @property
    def last_reset(self):
        if self.entity_description.key in ("cost_month", "spot_cost_month", "total_cost_month", "supplier_cost_month"):
            now = dt_util.now()
            return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return None

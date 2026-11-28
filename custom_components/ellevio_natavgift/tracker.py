"""Lyssnar på energisensorer och matar beräkningen."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    EVENT_HOMEASSISTANT_STOP,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .calc import NetFeeCalculator, Tariff, hour_start, meter_delta, to_kwh
from .calc import DEFAULT_ENERGY_TAX_ORE, DEFAULT_EFFECT_PRICE, DEFAULT_TRANSFER_ORE, FUSE_FIXED_FEES
from .const import (
    CONF_AREA,
    CONF_EFFECT_PRICE,
    CONF_NORTH,
    CONF_SPOT,
    CONF_SPOT_EXCL_VAT,
    CONF_ENERGY_TAX,
    CONF_FIXED_FEE,
    CONF_FUSE,
    CONF_INCLUDE_TAX,
    CONF_SOURCES,
    CONF_TRANSFER,
    DOMAIN,
    SAVE_DELAY,
    STORAGE_VERSION,
)

_LOGGER = logging.getLogger(__name__)
NOTIFY_INTERVAL = 15.0  # sekunder


def tariff_from_entry(entry: ConfigEntry) -> Tariff:
    cfg = {**entry.data, **entry.options}
    fuse = str(cfg.get(CONF_FUSE, "20"))
    return Tariff(
        fixed_fee=float(cfg.get(CONF_FIXED_FEE, FUSE_FIXED_FEES.get(fuse, 590.0))),
        transfer_ore=float(cfg.get(CONF_TRANSFER, DEFAULT_TRANSFER_ORE)),
        energy_tax_ore=float(cfg.get(CONF_ENERGY_TAX, DEFAULT_ENERGY_TAX_ORE)),
        include_energy_tax=bool(cfg.get(CONF_INCLUDE_TAX, True)),
        effect_price=float(cfg.get(CONF_EFFECT_PRICE, DEFAULT_EFFECT_PRICE)),
        north_deduction=bool(cfg.get(CONF_NORTH, False)),
        spot_excl_vat=bool(cfg.get(CONF_SPOT_EXCL_VAT, False)),
    )


def find_nord_pool_entity(hass: HomeAssistant, area: str) -> str | None:
    """Försök hitta Nord Pool-integrationens aktuella pris för elområdet."""
    area_l = area.lower()
    candidates = [
        s.entity_id
        for s in hass.states.async_all("sensor")
        if "nord_pool" in s.entity_id and area_l in s.entity_id and "current_price" in s.entity_id
    ]
    return sorted(candidates)[0] if candidates else None


class NetFeeTracker:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        cfg = {**entry.data, **entry.options}
        self.sources: list[str] = list(cfg[CONF_SOURCES])
        self.area: str = str(cfg.get(CONF_AREA, "SE3"))
        self.spot_entity: str | None = cfg.get(CONF_SPOT) or None
        self.spot_auto: bool = False
        if self.spot_entity is None and (found := find_nord_pool_entity(hass, self.area)):
            self.spot_entity = found
            self.spot_auto = True
        self.calc = NetFeeCalculator(tariff_from_entry(entry), dt_util.now())
        self._last: dict[str, float | None] = {s: None for s in self.sources}
        self._store: Store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[Callable[[], None]] = []
        self.backfilled = False
        self._last_notify: float = 0.0
        self._pending_notify: Callable[[], None] | None = None

    # ---------- livscykel ----------
    async def async_start(self) -> None:
        now = dt_util.now()
        stored = await self._store.async_load()
        stored_last: dict[str, float] = {}
        saved_hour = None
        if stored:
            stored_last = stored.get("last", {}) or {}
            saved_hour = stored.get("calc", {}).get("current_hour")
            try:
                self.calc.restore(stored["calc"], now)
            except (KeyError, ValueError, TypeError) as err:
                _LOGGER.warning("Kunde inte läsa sparat tillstånd: %s", err)

        await self._async_backfill(now)

        # Energi som förbrukats medan HA var nere: räkna in i månaden. Läggs bara
        # på aktuell timme om omstarten skedde inom samma timme (annars falsk topp).
        same_hour = saved_hour == hour_start(now).isoformat()
        for entity_id in self.sources:
            current = self._read_kwh(self.hass.states.get(entity_id))
            if current is None:
                self._last[entity_id] = stored_last.get(entity_id)
                continue
            delta, ref = meter_delta(stored_last.get(entity_id), current)
            self._last[entity_id] = ref
            if delta > 0:
                if same_hour:
                    self.calc.add_energy(now, delta, self.spot_price())
                else:
                    self.calc.month.energy_kwh += delta
                    self.calc.add_spot(delta, self.spot_price())

        self._unsubs.append(
            async_track_state_change_event(self.hass, self.sources, self._on_state_change)
        )
        if self.spot_entity:
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass, [self.spot_entity], self._on_spot_change
                )
            )
        self._unsubs.append(
            async_track_time_change(self.hass, self._on_hour, minute=0, second=1)
        )
        self._unsubs.append(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._on_stop)
        )

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._pending_notify:
            self._pending_notify()
            self._pending_notify = None
        await self._store.async_save(self._data())

    async def _on_stop(self, _event: Event) -> None:
        await self._store.async_save(self._data())

    def _data(self) -> dict[str, Any]:
        return {
            "calc": self.calc.to_dict(),
            "last": {k: v for k, v in self._last.items() if v is not None},
        }

    # ---------- återskapa från recorder ----------
    async def _async_backfill(self, now: datetime) -> None:
        """Bygg om månadens avslutade timmar från långtidsstatistiken."""
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.statistics import statistics_during_period
        except ImportError:
            return

        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = hour_start(now)
        if end <= month_start:
            return
        try:
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                dt_util.as_utc(month_start),
                dt_util.as_utc(end),
                set(self.sources),
                "hour",
                {"energy": "kWh"},
                {"change"},
            )
        except Exception as err:  # noqa: BLE001 – recorder kan saknas eller vara upptagen
            _LOGGER.debug("Ingen statistik att återskapa från: %s", err)
            return

        if not stats or not any(stats.get(s) for s in self.sources):
            return

        prices: dict[datetime, float] = {}
        if self.spot_entity:
            try:
                price_stats = await get_instance(self.hass).async_add_executor_job(
                    statistics_during_period,
                    self.hass,
                    dt_util.as_utc(month_start),
                    dt_util.as_utc(end),
                    {self.spot_entity},
                    "hour",
                    None,
                    {"mean"},
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Ingen prisstatistik: %s", err)
                price_stats = {}
            factor = self._spot_factor()
            for row in price_stats.get(self.spot_entity, []):
                if row.get("mean") is None or row.get("start") is None:
                    continue
                prices[self._row_start(row["start"])] = float(row["mean"]) * factor

        hours: dict[datetime, float] = {}
        for rows in stats.values():
            for row in rows:
                start = row.get("start")
                change = row.get("change")
                if start is None or change is None or change < 0:
                    continue
                start_dt = self._row_start(start)
                hours[start_dt] = hours.get(start_dt, 0.0) + float(change)

        # Behåll ev. pågående timme från sparat tillstånd, men ersätt avslutade timmar
        current_kwh = self.calc.current_hour_kwh
        self.calc.load_completed_hours(hours, prices or None)
        self.calc.month.energy_kwh += current_kwh
        self.backfilled = True
        _LOGGER.debug("Återskapade %d timmar från statistik", len(hours))

    @staticmethod
    def _row_start(start: Any) -> datetime:
        if isinstance(start, (int, float)):
            return dt_util.as_local(dt_util.utc_from_timestamp(start))
        return dt_util.as_local(start)

    # ---------- spotpris ----------
    def _spot_factor(self) -> float:
        """Omräkning till kr/kWh utifrån spotsensorns enhet."""
        if not self.spot_entity:
            return 1.0
        state = self.hass.states.get(self.spot_entity)
        unit = (state.attributes.get(ATTR_UNIT_OF_MEASUREMENT, "") if state else "") or ""
        unit_l = unit.lower()
        factor = 1.0
        if unit_l.startswith("öre") or unit_l.startswith("ore"):
            factor = 0.01
        if unit_l.endswith("/mwh"):
            factor /= 1000
        return factor

    def spot_price(self) -> float | None:
        """Aktuellt spotpris i kr/kWh så som sensorn anger det (moms hanteras i calc)."""
        if not self.spot_entity:
            return None
        state = self.hass.states.get(self.spot_entity)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
            return None
        try:
            return float(state.state) * self._spot_factor()
        except ValueError:
            return None

    # ---------- händelser ----------
    def _read_kwh(self, state: State | None) -> float | None:
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
            return None
        try:
            value = float(state.state)
        except ValueError:
            return None
        return to_kwh(value, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT))

    @callback
    def _on_state_change(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        new = self._read_kwh(event.data["new_state"])
        if new is None:
            return
        delta, ref = meter_delta(self._last.get(entity_id), new)
        self._last[entity_id] = ref
        now = dt_util.now()
        self.calc.roll(now)
        if delta > 0:
            self.calc.add_energy(now, delta, self.spot_price())
            self._store.async_delay_save(self._data, SAVE_DELAY)
        self._notify()

    @callback
    def _on_spot_change(self, _event: Event[EventStateChangedData]) -> None:
        self._notify()

    @callback
    def _on_hour(self, now: datetime) -> None:
        self.calc.roll(dt_util.as_local(now))
        self._store.async_delay_save(self._data, SAVE_DELAY)
        self._notify(force=True)

    # ---------- lyssnare ----------
    @callback
    def async_add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)

        def remove() -> None:
            self._listeners.remove(cb)

        return remove

    @callback
    def _notify(self, force: bool = False) -> None:
        """Uppdatera sensorerna, max en gång per NOTIFY_INTERVAL (skonar recordern)."""
        now = self.hass.loop.time()
        if not force and now - self._last_notify < NOTIFY_INTERVAL:
            if self._pending_notify is None:
                self._pending_notify = async_call_later(
                    self.hass, NOTIFY_INTERVAL - (now - self._last_notify), self._deferred_notify
                )
            return
        self._last_notify = now
        for cb in list(self._listeners):
            cb()

    @callback
    def _deferred_notify(self, _now: datetime) -> None:
        self._pending_notify = None
        self._notify(force=True)

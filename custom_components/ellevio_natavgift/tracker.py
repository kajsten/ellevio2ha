"""Lyssnar på energisensorer och matar beräkningen."""
from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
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
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .calc import (
    NetFeeCalculator,
    Tariff,
    hour_start,
    hourly_time_weighted,
    meter_delta,
    month_key,
    nordpool_custom_vat,
    supplier_month_cost,
    to_kwh,
)
from .calc import DEFAULT_ENERGY_TAX_ORE, DEFAULT_EFFECT_PRICE, DEFAULT_TRANSFER_ORE, FUSE_FIXED_FEES
from .prices import energy_tax_for, fixed_fee_for, price_list_for
from .const import (
    CONF_AUTO_PRICES,
    CONF_AREA,
    CONF_EFFECT_PRICE,
    CONF_NORTH,
    CONF_SPOT,
    CONF_SPOT_EXCL_VAT,
    CONF_SUPPLIER_COST,
    CONF_SUPPLIER_KWH,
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
STALE_AFTER = timedelta(hours=2)  # källa utan rapport så länge räknas som inaktuell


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


def find_nord_pool_entity(hass: HomeAssistant, area: str) -> tuple[str, bool] | None:
    """Hitta spotpris för elområdet. Returnerar (entity_id, pris_exkl_moms).

    Letar först efter core-integrationen Nord Pool (exkl. moms), sedan HACS-integrationen
    Nordpool där momsen framgår av entitets-id:t.
    """
    area_l = area.lower()
    ids = sorted(s.entity_id for s in hass.states.async_all("sensor"))
    for eid in ids:
        if "nord_pool" in eid and area_l in eid and "current_price" in eid:
            return eid, True
    for eid in ids:
        if eid.startswith(f"sensor.nordpool_kwh_{area_l}_sek_"):
            vat = nordpool_custom_vat(eid)
            if vat is not None:
                return eid, vat == 0
    return None


class NetFeeTracker:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        cfg = {**entry.data, **entry.options}
        self.sources: list[str] = list(cfg[CONF_SOURCES])
        self.area: str = str(cfg.get(CONF_AREA, "SE3"))
        self.spot_entity: str | None = cfg.get(CONF_SPOT) or None
        self.spot_auto: bool = False
        self.supplier_cost_entity: str | None = cfg.get(CONF_SUPPLIER_COST) or None
        self.supplier_kwh_entity: str | None = cfg.get(CONF_SUPPLIER_KWH) or None
        self.source_stale: bool = False
        self.source_last_report: datetime | None = None
        self.calc = NetFeeCalculator(tariff_from_entry(entry), dt_util.now())
        self.fuse: str = str(cfg.get(CONF_FUSE, "20"))
        self.auto_prices: bool = bool(cfg.get(CONF_AUTO_PRICES, True))
        self._prices_month: str | None = None
        self.price_source: str | None = None
        self._sync_prices()
        if self.spot_entity is None and (found := find_nord_pool_entity(hass, self.area)):
            self.spot_entity, self.calc.tariff.spot_excl_vat = found
            self.spot_auto = True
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

        self._sync_prices()
        self._unsubs.append(
            async_track_state_change_event(self.hass, self.sources, self._on_state_change)
        )
        watched = [e for e in (self.spot_entity, self.supplier_cost_entity, self.supplier_kwh_entity) if e]
        if watched:
            self._unsubs.append(
                async_track_state_change_event(self.hass, watched, self._on_spot_change)
            )
        self._unsubs.append(
            async_track_time_change(self.hass, self._on_hour, minute=0, second=1)
        )
        self._unsubs.append(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._on_stop)
        )
        self._unsubs.append(
            async_call_later(self.hass, 600, self._on_startup_check)
        )

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        ir.async_delete_issue(self.hass, DOMAIN, f"stale_source_{self.entry.entry_id}")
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
            if not prices:
                # T.ex. HACS Nordpool har ingen medelvärdesstatistik – använd tillståndshistoriken
                prices = await self._async_prices_from_history(month_start, end, factor)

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

    async def _async_prices_from_history(
        self, start: datetime, end: datetime, factor: float
    ) -> dict[datetime, float]:
        try:
            from homeassistant.components.recorder import get_instance, history
        except ImportError:
            return {}
        entity_id = self.spot_entity

        def _load() -> list[State]:
            # En sekund tidigare så att ett pris exakt på timgränsen kommer med
            result = history.state_changes_during_period(
                self.hass,
                dt_util.as_utc(start) - timedelta(seconds=1),
                dt_util.as_utc(end),
                entity_id,
                no_attributes=True,
                include_start_time_state=True,
            )
            return result.get(entity_id, [])

        try:
            states = await get_instance(self.hass).async_add_executor_job(_load)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Ingen prishistorik: %s", err)
            return {}
        points: list[tuple[datetime, float | None]] = []
        for st in states:
            try:
                val: float | None = float(st.state) * factor
            except (TypeError, ValueError):
                val = None
            points.append((dt_util.as_local(st.last_changed), val))
        result = hourly_time_weighted(points, start, end)
        _LOGGER.debug("Spotpris för %d timmar från tillståndshistorik", len(result))
        return result

    # ---------- Ellevios prislista ----------
    @callback
    def _sync_prices(self) -> None:
        """Sätt månadens priser från den inbyggda prislistan (om automatiska priser)."""
        month = self.calc.month.month
        if month == self._prices_month:
            return
        self._prices_month = month
        if not self.auto_prices:
            return
        year, mon = map(int, month.split("-"))
        first = date(year, mon, 1)
        tariff = self.calc.tariff
        tariff.fixed_fee = fixed_fee_for(first, self.fuse)
        tariff.transfer_ore = price_list_for(first).transfer_ore
        tariff.energy_tax_ore = energy_tax_for(first)
        self.price_source = price_list_for(first).source
        _LOGGER.debug(
            "Priser för %s: %.0f kr/mån, %.2f öre/kWh, skatt %.2f öre",
            month, tariff.fixed_fee, tariff.transfer_ore, tariff.energy_tax_ore,
        )

    # ---------- elhandlarens månadskostnad (t.ex. Tibber) ----------
    @property
    def has_supplier(self) -> bool:
        return bool(self.supplier_cost_entity and self.supplier_kwh_entity)

    def _supplier_value(self, entity_id: str | None) -> tuple[float | None, datetime | None]:
        if not entity_id:
            return None, None
        st = self.hass.states.get(entity_id)
        if st is None or st.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
            return None, None
        try:
            return float(st.state), st.last_changed
        except ValueError:
            return None, None

    def supplier_cost(self) -> dict | None:
        if not self.has_supplier:
            return None
        cost, cost_ts = self._supplier_value(self.supplier_cost_entity)
        kwh, kwh_ts = self._supplier_value(self.supplier_kwh_entity)
        if cost is None or kwh is None:
            return None
        # Vid månadsskiftet kan sensorerna fortfarande visa förra månaden
        current = self.calc.month.month
        stamps = [ts for ts in (cost_ts, kwh_ts) if ts is not None]
        if stamps and month_key(dt_util.as_local(max(stamps))) != current:
            cost, kwh = 0.0, 0.0
        fallback = self.calc.tariff.spot_incl_vat(self.spot_price())
        result = supplier_month_cost(cost, kwh, self.calc.month.energy_kwh, fallback)
        if result is not None:
            result["updated"] = max(stamps).isoformat() if stamps else None
        return result

    # ---------- inaktuell källa ----------
    def _source_report_time(self) -> datetime | None:
        times = []
        for entity_id in self.sources:
            st = self.hass.states.get(entity_id)
            if st is None or st.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                continue
            times.append(getattr(st, "last_reported", None) or st.last_updated)
        return max(times) if times else None

    @callback
    def _on_startup_check(self, _now: datetime) -> None:
        self._check_stale(dt_util.utcnow())

    @callback
    def _check_stale(self, now: datetime) -> None:
        self.source_last_report = self._source_report_time()
        stale = self.source_last_report is None or now - self.source_last_report > STALE_AFTER
        issue_id = f"stale_source_{self.entry.entry_id}"
        if stale and not self.source_stale:
            _LOGGER.warning(
                "Energikällan %s har inte rapporterat sedan %s", self.sources, self.source_last_report
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="stale_source",
                translation_placeholders={
                    "name": self.entry.title,
                    "sources": ", ".join(self.sources),
                },
            )
        elif not stale and self.source_stale:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        self.source_stale = stale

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
        self._sync_prices()
        self._notify()

    @callback
    def _on_spot_change(self, _event: Event[EventStateChangedData]) -> None:
        self._notify()

    @callback
    def _on_hour(self, now: datetime) -> None:
        self._check_stale(dt_util.utcnow())
        self.calc.roll(dt_util.as_local(now))
        self._sync_prices()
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

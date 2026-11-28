"""Ren beräkningslogik för Ellevios elnätsavgift (inga Home Assistant-beroenden).

Modell från 1 juni 2026 (säkringsabonnemang 16–63 A):
    elnätsavgift = fast avgift (kr/mån) + överföringsavgift (öre/kWh) × förbrukning
    + energiskatt (öre/kWh exkl. moms) × 1,25 × förbrukning (debiteras på nätfakturan)

Dessutom spåras timmedeleffekt per timme så att den gamla effektavgiften
(snitt av tre högsta timmar på olika dygn, nattetid 22–06 räknas till hälften)
kan simuleras.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import calendar
import re

VAT = 0.25
MAX_DELTA_KWH = 100.0  # större hopp i mätarställning tolkas som fel/mätarbyte

# Ellevio säkringsabonnemang, fast avgift kr/mån inkl. moms, från 2026-06-01
FUSE_FIXED_FEES: dict[str, float] = {
    "16": 450.0,
    "20": 590.0,
    "25": 740.0,
    "35": 1130.0,
    "50": 1730.0,
    "63": 2480.0,
}
DEFAULT_TRANSFER_ORE = 26.0  # öre/kWh inkl. moms
DEFAULT_ENERGY_TAX_ORE = 36.0  # öre/kWh exkl. moms (Skatteverket 2026)
DEFAULT_EFFECT_PRICE = 81.25  # kr/kW/mån inkl. moms (Ellevios effektavgift t.o.m. maj 2026)
DEFAULT_PEAK_COUNT = 3
DEFAULT_NIGHT_FACTOR = 0.5
NORTH_TAX_DEDUCTION_ORE = 9.6  # öre/kWh exkl. moms, vissa kommuner i norra Sverige


@dataclass
class Tariff:
    fixed_fee: float = FUSE_FIXED_FEES["20"]
    transfer_ore: float = DEFAULT_TRANSFER_ORE
    energy_tax_ore: float = DEFAULT_ENERGY_TAX_ORE
    include_energy_tax: bool = True
    effect_price: float = DEFAULT_EFFECT_PRICE
    peak_count: int = DEFAULT_PEAK_COUNT
    night_factor: float = DEFAULT_NIGHT_FACTOR
    north_deduction: bool = False
    spot_excl_vat: bool = False

    @property
    def effective_energy_tax_ore(self) -> float:
        """Energiskatt exkl. moms efter ev. avdrag i norra Sverige."""
        tax = self.energy_tax_ore - (NORTH_TAX_DEDUCTION_ORE if self.north_deduction else 0.0)
        return max(tax, 0.0)

    @property
    def energy_tax_incl_vat_kr(self) -> float:
        if not self.include_energy_tax:
            return 0.0
        return self.effective_energy_tax_ore / 100 * (1 + VAT)

    def spot_incl_vat(self, price_kr: float | None) -> float | None:
        if price_kr is None:
            return None
        return price_kr * (1 + VAT) if self.spot_excl_vat else price_kr

    def total_price_kr(self, spot_price_kr: float | None) -> float | None:
        """Spotpris inkl. moms + rörligt nätpris inkl. moms och skatt, kr/kWh."""
        spot = self.spot_incl_vat(spot_price_kr)
        return None if spot is None else spot + self.variable_price_kr

    @property
    def variable_price_kr(self) -> float:
        """Rörligt nätpris inkl. moms och ev. energiskatt, kr/kWh."""
        return self.transfer_ore / 100 + self.energy_tax_incl_vat_kr


def is_night(hour: int) -> bool:
    return hour >= 22 or hour < 6


def month_key(ts: datetime) -> str:
    return f"{ts.year:04d}-{ts.month:02d}"


def hour_start(ts: datetime) -> datetime:
    return ts.replace(minute=0, second=0, microsecond=0)


@dataclass
class MonthState:
    month: str
    energy_kwh: float = 0.0
    spot_cost_kr: float = 0.0  # spotkostnad inkl. moms (utan elhandlarens påslag)
    spot_missing_kwh: float = 0.0  # kWh utan känt spotpris
    # dag (ISO) -> högsta viktade timmedeleffekt (kW) det dygnet
    daily_peaks: dict[str, float] = field(default_factory=dict)
    # dag (ISO) -> timme (0-23) för toppen
    daily_peak_hours: dict[str, int] = field(default_factory=dict)

    def register_hour(self, start: datetime, kwh: float, night_factor: float) -> None:
        weighted = kwh * (night_factor if is_night(start.hour) else 1.0)
        day = start.date().isoformat()
        if weighted > self.daily_peaks.get(day, -1.0):
            self.daily_peaks[day] = weighted
            self.daily_peak_hours[day] = start.hour

    def top_peaks(self, count: int) -> list[tuple[str, int, float]]:
        items = sorted(self.daily_peaks.items(), key=lambda kv: kv[1], reverse=True)[:count]
        return [(d, self.daily_peak_hours.get(d, 0), round(v, 3)) for d, v in items]

    def peak_average(self, count: int) -> float:
        peaks = self.top_peaks(count)
        if not peaks:
            return 0.0
        # Saknas dagar räknas de som 0 (som hos nätbolagen: snitt av N toppar)
        return sum(p[2] for p in peaks) / count

    def to_dict(self) -> dict:
        return {
            "month": self.month,
            "energy_kwh": self.energy_kwh,
            "spot_cost_kr": self.spot_cost_kr,
            "spot_missing_kwh": self.spot_missing_kwh,
            "daily_peaks": self.daily_peaks,
            "daily_peak_hours": self.daily_peak_hours,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "MonthState":
        return cls(
            month=data["month"],
            energy_kwh=float(data.get("energy_kwh", 0.0)),
            spot_cost_kr=float(data.get("spot_cost_kr", 0.0)),
            spot_missing_kwh=float(data.get("spot_missing_kwh", 0.0)),
            daily_peaks={k: float(v) for k, v in data.get("daily_peaks", {}).items()},
            daily_peak_hours={k: int(v) for k, v in data.get("daily_peak_hours", {}).items()},
        )


class NetFeeCalculator:
    """Håller månadens tillstånd och tar emot energidelta med tidsstämpel."""

    def __init__(self, tariff: Tariff, now: datetime) -> None:
        self.tariff = tariff
        self.month = MonthState(month_key(now))
        self.previous_month: dict | None = None
        self.current_hour: datetime = hour_start(now)
        self.current_hour_kwh: float = 0.0
        self.current_hour_complete: bool = False  # False om timmen startade före uppstart

    # ---------- inmatning ----------
    def roll(self, now: datetime) -> None:
        """Stäng avslutade timmar och byt månad vid behov."""
        new_hour = hour_start(now)
        if new_hour <= self.current_hour:
            return
        if self.current_hour_complete or self.current_hour_kwh > 0:
            self.month.register_hour(
                self.current_hour, self.current_hour_kwh, self.tariff.night_factor
            )
        if month_key(new_hour) != self.month.month:
            self.previous_month = self.summary(final=True)
            self.month = MonthState(month_key(new_hour))
        self.current_hour = new_hour
        self.current_hour_kwh = 0.0
        self.current_hour_complete = True

    def add_energy(self, now: datetime, kwh: float, spot_price_kr: float | None = None) -> None:
        if kwh <= 0:
            return
        self.roll(now)
        self.current_hour_kwh += kwh
        self.month.energy_kwh += kwh
        self.add_spot(kwh, spot_price_kr)

    def add_spot(self, kwh: float, spot_price_kr: float | None) -> None:
        spot = self.tariff.spot_incl_vat(spot_price_kr)
        if spot is None:
            self.month.spot_missing_kwh += kwh
        else:
            self.month.spot_cost_kr += kwh * spot

    def load_completed_hours(
        self, hours: dict[datetime, float], prices: dict[datetime, float] | None = None
    ) -> None:
        """Återskapa månaden från timstatistik (t.ex. recorder). Nycklar = lokal timstart.

        Utan prisstatistik behålls ett tidigare sparat spotbelopp för månaden.
        """
        old = self.month
        self.month = MonthState(old.month)
        for start, kwh in sorted(hours.items()):
            if month_key(start) != self.month.month or start >= self.current_hour:
                continue
            self.month.energy_kwh += kwh
            self.month.register_hour(start, kwh, self.tariff.night_factor)
            if prices:
                self.add_spot(kwh, prices.get(start))
        if not prices:
            self.month.spot_cost_kr = old.spot_cost_kr
            priced_kwh = old.energy_kwh - old.spot_missing_kwh
            self.month.spot_missing_kwh = max(self.month.energy_kwh - priced_kwh, 0.0)

    # ---------- beräkningar ----------
    def fixed_cost(self) -> float:
        return self.tariff.fixed_fee

    def transfer_cost(self) -> float:
        return self.month.energy_kwh * self.tariff.transfer_ore / 100

    def energy_tax_cost(self) -> float:
        return self.month.energy_kwh * self.tariff.energy_tax_incl_vat_kr

    def total_cost(self) -> float:
        return self.fixed_cost() + self.transfer_cost() + self.energy_tax_cost()

    def spot_cost(self) -> float:
        return self.month.spot_cost_kr

    def total_cost_with_spot(self) -> float:
        return self.total_cost() + self.spot_cost()

    def forecast(self, now: datetime) -> float | None:
        year, mon = map(int, self.month.month.split("-"))
        start = now.replace(year=year, month=mon, day=1, hour=0, minute=0, second=0, microsecond=0)
        days = calendar.monthrange(year, mon)[1]
        elapsed_h = (now - start).total_seconds() / 3600
        if elapsed_h < 12:
            return None
        fraction = min(elapsed_h / (days * 24), 1.0)
        variable = self.transfer_cost() + self.energy_tax_cost()
        return self.fixed_cost() + variable / fraction

    def current_hour_projected_kw(self, now: datetime) -> float:
        elapsed = (now - self.current_hour).total_seconds() / 3600
        if elapsed < 1 / 12:
            return self.current_hour_kwh
        return self.current_hour_kwh / min(elapsed, 1.0)

    def simulated_effect_fee(self) -> float:
        return self.month.peak_average(self.tariff.peak_count) * self.tariff.effect_price

    def summary(self, final: bool = False) -> dict:
        return {
            "månad": self.month.month,
            "förbrukning_kwh": round(self.month.energy_kwh, 3),
            "fast_avgift_kr": round(self.fixed_cost(), 2),
            "överföringsavgift_kr": round(self.transfer_cost(), 2),
            "energiskatt_kr": round(self.energy_tax_cost(), 2),
            "elnätskostnad_kr": round(self.total_cost(), 2),
            "simulerad_effektavgift_kr": round(self.simulated_effect_fee(), 2),
            "spotkostnad_kr": round(self.spot_cost(), 2),
        }

    # ---------- persistens ----------
    def to_dict(self) -> dict:
        return {
            "month": self.month.to_dict(),
            "previous_month": self.previous_month,
            "current_hour": self.current_hour.isoformat(),
            "current_hour_kwh": self.current_hour_kwh,
        }

    def restore(self, data: dict, now: datetime) -> None:
        self.previous_month = data.get("previous_month")
        month = MonthState.from_dict(data["month"])
        if month.month == month_key(now):
            self.month = month
        saved_hour = datetime.fromisoformat(data["current_hour"])
        saved_kwh = float(data.get("current_hour_kwh", 0.0))
        if saved_hour == hour_start(now):
            self.current_hour_kwh = saved_kwh
        elif month.month == month_key(now):
            # Timmen som pågick vid nedstängning – registrera det som hann mätas
            self.month.register_hour(saved_hour, saved_kwh, self.tariff.night_factor)
        elif month.month != month_key(now) and month.month == month_key(saved_hour):
            # Sparat från förra månaden – spara undan som föregående månad
            prev = NetFeeCalculator(self.tariff, saved_hour)
            prev.month = month
            self.previous_month = prev.summary(final=True)


def to_kwh(value: float, unit: str | None) -> float:
    if unit == "Wh":
        return value / 1000
    if unit == "MWh":
        return value * 1000
    return value


def meter_delta(last: float | None, new: float) -> tuple[float, float]:
    """Returnerar (delta_kwh, ny_referens). Hanterar nollställning (t.ex. Tibber dygnsräknare)."""
    if last is None:
        return 0.0, new
    if new >= last:
        delta = new - last
    else:
        delta = new  # räknaren har nollställts
    if delta > MAX_DELTA_KWH:
        return 0.0, new
    return delta, new


_NORDPOOL_CUSTOM = re.compile(r"^sensor\.nordpool_[a-z]+_[a-z0-9]+_[a-z]+_\d+_\d+_(\d+)$")


def nordpool_custom_vat(entity_id: str) -> float | None:
    """Momssats i HACS-integrationen Nord Pools entitets-id (…_3_10_025 -> 0,25).

    Returnerar None om entiteten inte följer den namngivningen.
    """
    m = _NORDPOOL_CUSTOM.match(entity_id)
    if not m:
        return None
    return int(m.group(1)) / 100


def is_price_unit(unit: str | None) -> bool:
    unit_l = (unit or "").lower().replace(" ", "")
    return unit_l.endswith("/kwh") or unit_l.endswith("/mwh")


def hourly_time_weighted(
    points: list[tuple[datetime, float | None]], start: datetime, end: datetime
) -> dict[datetime, float]:
    """Tidsviktat medelvärde per timme ur en tillståndshistorik (värde gäller till nästa ändring)."""
    pts = sorted(points, key=lambda p: p[0])
    sums: dict[datetime, float] = {}
    secs: dict[datetime, float] = {}
    for i, (ts, val) in enumerate(pts):
        seg_start = max(ts, start)
        seg_end = min(pts[i + 1][0] if i + 1 < len(pts) else end, end)
        if val is None or seg_end <= seg_start:
            continue
        cur = seg_start
        while cur < seg_end:
            h = hour_start(cur)
            nxt = min(h + timedelta(hours=1), seg_end)
            dur = (nxt - cur).total_seconds()
            sums[h] = sums.get(h, 0.0) + val * dur
            secs[h] = secs.get(h, 0.0) + dur
            cur = nxt
    return {h: sums[h] / secs[h] for h in sums if secs[h] > 0}


def supplier_month_cost(
    supplier_cost: float | None,
    supplier_kwh: float | None,
    own_kwh: float,
    fallback_price: float | None = None,
) -> dict | None:
    """Elhandelskostnad från elhandlarens (fördröjda) månadssensorer, framskriven till nu.

    Elhandlarens kostnad gäller för supplier_kwh. Det som förbrukats efter det
    (own_kwh - supplier_kwh) värderas med elhandlarens snittpris hittills i månaden.
    """
    if supplier_cost is None or supplier_kwh is None:
        return None
    covered = max(supplier_kwh, 0.0)
    uncovered = max(own_kwh - covered, 0.0)
    avg = supplier_cost / covered if covered > 0 else None
    price = avg if avg is not None else fallback_price  # t.ex. månadens första dygn
    estimate = uncovered * price if price is not None else 0.0
    return {
        "total": supplier_cost + estimate,
        "supplier_cost": supplier_cost,
        "covered_kwh": covered,
        "uncovered_kwh": uncovered,
        "avg_price": avg,
        "estimate": estimate,
    }

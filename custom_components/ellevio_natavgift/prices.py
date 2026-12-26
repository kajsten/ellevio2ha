"""Ellevios prislistor och energiskatt med giltighetsdatum.

Priserna gäller säkringsabonnemang 16–63 A, trefas, inkl. moms.
Ellevio och Skatteverket ändrar priser den 1:a i en månad, så integrationen
väljer pris per månad. Lägg till nya rader överst när nya priser aviseras.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class PriceList:
    valid_from: date
    fixed_fees: dict[str, float]  # säkring -> kr/mån inkl. moms
    transfer_ore: float  # öre/kWh inkl. moms
    source: str


PRICE_LISTS: tuple[PriceList, ...] = (
    PriceList(
        valid_from=date(2027, 1, 1),
        fixed_fees={"16": 472, "20": 619, "25": 776, "35": 1185, "50": 1814, "63": 2601},
        transfer_ore=27.20,
        source="https://www.ellevio.se/globalassets/content/priserabonnemang-pdf/2027/sakring/sakring-16-63a_270101.pdf",
    ),
    PriceList(
        valid_from=date(2026, 6, 1),
        fixed_fees={"16": 450, "20": 590, "25": 740, "35": 1130, "50": 1730, "63": 2480},
        transfer_ore=26.0,
        source="https://www.ellevio.se/globalassets/content/priserabonnemang-pdf/2026/sakring/sakringsabonnemang-16-63a_260601.pdf",
    ),
)

# Energiskatt, öre/kWh exkl. moms
ENERGY_TAX: tuple[tuple[date, float], ...] = (
    (date(2027, 2, 1), 36.0),  # föreslaget i prop. 2026/27:34 (återställd skatt)
    (date(2027, 1, 1), 36.2),
    (date(2026, 1, 1), 36.0),
)


def price_list_for(day: date) -> PriceList:
    for pl in PRICE_LISTS:
        if day >= pl.valid_from:
            return pl
    return PRICE_LISTS[-1]


def energy_tax_for(day: date) -> float:
    for valid_from, tax in ENERGY_TAX:
        if day >= valid_from:
            return tax
    return ENERGY_TAX[-1][1]


def fixed_fee_for(day: date, fuse: str) -> float:
    pl = price_list_for(day)
    return float(pl.fixed_fees.get(str(fuse), pl.fixed_fees["20"]))

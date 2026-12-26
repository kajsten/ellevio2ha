from datetime import datetime, timedelta, timezone

from custom_components.ellevio_natavgift.calc import (
    NetFeeCalculator, Tariff, meter_delta,
)

TZ = timezone(timedelta(hours=1))


def t(d, h, m=0):
    return datetime(2026, 11, d, h, m, tzinfo=TZ)


def test_cost_matches_ellevio_example():
    # Ellevios räkneexempel: 20 A, 1500 kWh -> 590 + 0,26*1500 = 980 kr (utan energiskatt)
    c = NetFeeCalculator(Tariff(fixed_fee=590, include_energy_tax=False), t(1, 0))
    c.add_energy(t(1, 0, 30), 1500)
    assert round(c.total_cost(), 2) == 980.0
    # Med energiskatt 36 öre exkl moms = 45 öre inkl
    c.tariff.include_energy_tax = True
    assert round(c.total_cost(), 2) == 980.0 + 675.0
    assert round(c.tariff.variable_price_kr, 4) == 0.71


def test_peaks_three_days_night_half():
    c = NetFeeCalculator(Tariff(), t(1, 0))
    c.current_hour_complete = True
    c.add_energy(t(1, 17, 10), 6)   # dag 1: 6 kW
    c.add_energy(t(1, 18, 10), 8)   # dag 1: 8 kW (samma dygn, bara högsta räknas)
    c.add_energy(t(2, 23, 10), 10)  # dag 2 natt: 10 -> 5 kW
    c.add_energy(t(3, 8, 10), 4)    # dag 3: 4 kW
    c.add_energy(t(4, 9, 10), 2)    # dag 4: 2 kW
    c.roll(t(4, 10, 0))
    peaks = c.month.top_peaks(3)
    assert [p[2] for p in peaks] == [8, 5, 4]
    assert round(c.month.peak_average(3), 4) == round(17 / 3, 4)
    assert round(c.simulated_effect_fee(), 2) == round(17 / 3 * 81.25, 2)


def test_month_rollover():
    c = NetFeeCalculator(Tariff(), datetime(2026, 11, 30, 23, tzinfo=TZ))
    c.add_energy(datetime(2026, 11, 30, 23, 30, tzinfo=TZ), 3)
    c.add_energy(datetime(2026, 12, 1, 0, 30, tzinfo=TZ), 2)
    assert c.month.month == "2026-12"
    assert c.month.energy_kwh == 2
    assert c.previous_month["förbrukning_kwh"] == 3


def test_meter_delta():
    assert meter_delta(None, 100) == (0.0, 100)
    assert meter_delta(100, 101.5) == (1.5, 101.5)
    assert meter_delta(25.0, 0.3) == (0.3, 0.3)       # Tibber nollställning vid midnatt
    assert meter_delta(0.0, 12345.0) == (0.0, 12345.0)  # orimligt hopp ignoreras


def test_forecast():
    c = NetFeeCalculator(Tariff(fixed_fee=590, include_energy_tax=False), t(1, 0))
    c.add_energy(t(1, 1), 100)
    assert c.forecast(t(1, 6)) is None
    # 15 dygn av 30 -> dubbla den rörliga delen
    assert round(c.forecast(t(16, 0)), 2) == round(590 + 2 * 26, 2)


def test_persistence_roundtrip():
    c = NetFeeCalculator(Tariff(), t(5, 10))
    c.add_energy(t(5, 10, 20), 1.2)
    data = c.to_dict()
    c2 = NetFeeCalculator(Tariff(), t(5, 10, 40))
    c2.restore(data, t(5, 10, 40))
    assert c2.month.energy_kwh == 1.2 and c2.current_hour_kwh == 1.2


def test_north_deduction():
    tr = Tariff(north_deduction=True)
    # (36 - 9,6) * 1,25 = 33 öre inkl moms
    assert round(tr.energy_tax_incl_vat_kr, 4) == 0.33
    assert round(tr.variable_price_kr, 4) == 0.59


def test_spot_cost_and_total_price():
    c = NetFeeCalculator(Tariff(spot_excl_vat=True), t(1, 0))
    c.add_energy(t(1, 0, 10), 2, 0.80)   # 0,80 exkl -> 1,00 inkl
    c.add_energy(t(1, 0, 20), 1, None)   # pris saknas
    assert round(c.spot_cost(), 2) == 2.0
    assert c.month.spot_missing_kwh == 1
    assert round(c.tariff.total_price_kr(0.80), 4) == round(1.0 + 0.71, 4)
    assert round(c.total_cost_with_spot(), 2) == round(c.total_cost() + 2.0, 2)


def test_hourly_time_weighted_quarter_prices():
    from custom_components.ellevio_natavgift.calc import hourly_time_weighted
    pts = [(t(2, 0, 0), 1.0), (t(2, 0, 15), 2.0), (t(2, 0, 30), 3.0), (t(2, 0, 45), 4.0),
           (t(2, 1, 0), None), (t(2, 1, 30), 2.0)]
    res = hourly_time_weighted(pts, t(2, 0), t(2, 2))
    assert round(res[t(2, 0)], 4) == 2.5
    assert res[t(2, 1)] == 2.0  # 'unavailable' första halvtimmen hoppas över


def test_nordpool_vat_and_units():
    from custom_components.ellevio_natavgift.calc import nordpool_custom_vat, is_price_unit
    assert nordpool_custom_vat("sensor.nordpool_kwh_se3_sek_3_10_025") == 0.25
    assert nordpool_custom_vat("sensor.nordpool_kwh_se3_sek_3_10_0") == 0.0
    assert nordpool_custom_vat("sensor.nord_pool_se3_current_price") is None
    assert is_price_unit("SEK/kWh") and is_price_unit("öre/kWh") and not is_price_unit("kWh")


def test_supplier_month_cost_bovallstrand():
    from custom_components.ellevio_natavgift.calc import supplier_month_cost
    # Tibber: 684,59 kr för 282,39 kWh, SlimmeLezer: 301,357 kWh
    r = supplier_month_cost(684.59, 282.39, 301.357)
    avg = 684.59 / 282.39
    assert round(r["uncovered_kwh"], 3) == 18.967
    assert round(r["total"], 2) == round(684.59 + 18.967 * avg, 2)
    # Månadens början: Tibber har inget än -> spotpris som reserv
    r0 = supplier_month_cost(0.0, 0.0, 5.0, fallback_price=2.0)
    assert r0["total"] == 10.0


def test_price_schedule():
    from datetime import date
    from custom_components.ellevio_natavgift.prices import energy_tax_for, fixed_fee_for, price_list_for
    assert fixed_fee_for(date(2026, 12, 1), "25") == 740
    assert fixed_fee_for(date(2027, 1, 1), "25") == 776
    assert fixed_fee_for(date(2027, 1, 1), "63") == 2601
    assert price_list_for(date(2026, 12, 31)).transfer_ore == 26.0
    assert price_list_for(date(2027, 1, 1)).transfer_ore == 27.20
    assert energy_tax_for(date(2026, 12, 1)) == 36.0
    assert energy_tax_for(date(2027, 1, 1)) == 36.2
    assert energy_tax_for(date(2027, 2, 1)) == 36.0

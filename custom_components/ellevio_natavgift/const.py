"""Konstanter för Ellevio elnätsavgift."""

DOMAIN = "ellevio_natavgift"

CONF_SOURCES = "energy_sources"
CONF_FUSE = "fuse"
CONF_FIXED_FEE = "fixed_fee"
CONF_TRANSFER = "transfer_ore"
CONF_INCLUDE_TAX = "include_energy_tax"
CONF_ENERGY_TAX = "energy_tax_ore"
CONF_EFFECT_SIM = "effect_simulation"
CONF_EFFECT_PRICE = "effect_price"

CONF_AREA = "price_area"
CONF_SPOT = "spot_price_entity"
CONF_SPOT_EXCL_VAT = "spot_excl_vat"
CONF_NORTH = "north_tax_deduction"
CONF_AUTO_PRICES = "auto_prices"
CONF_SUPPLIER_COST = "supplier_cost_entity"
CONF_SUPPLIER_KWH = "supplier_kwh_entity"

AREA_OPTIONS = ["SE1", "SE2", "SE3", "SE4"]
FUSE_OPTIONS = ["16", "20", "25", "35", "50", "63"]

STORAGE_VERSION = 1
SAVE_DELAY = 60

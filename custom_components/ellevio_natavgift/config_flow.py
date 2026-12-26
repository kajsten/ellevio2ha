"""Konfigurationsflöde för Ellevio elnätsavgift."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import selector

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from homeassistant.util import dt as dt_util

from .calc import is_price_unit, nordpool_custom_vat
from .prices import energy_tax_for, fixed_fee_for, price_list_for
from .calc import DEFAULT_EFFECT_PRICE, DEFAULT_ENERGY_TAX_ORE, DEFAULT_TRANSFER_ORE, FUSE_FIXED_FEES
from .const import (
    AREA_OPTIONS,
    CONF_AREA,
    CONF_AUTO_PRICES,
    CONF_NORTH,
    CONF_SPOT,
    CONF_SPOT_EXCL_VAT,
    CONF_SUPPLIER_COST,
    CONF_SUPPLIER_KWH,
    CONF_EFFECT_PRICE,
    CONF_EFFECT_SIM,
    CONF_ENERGY_TAX,
    CONF_FIXED_FEE,
    CONF_FUSE,
    CONF_INCLUDE_TAX,
    CONF_SOURCES,
    CONF_TRANSFER,
    DOMAIN,
    FUSE_OPTIONS,
)


def _num(minimum: float, maximum: float, step: float, unit: str) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=minimum, max=maximum, step=step,
            unit_of_measurement=unit, mode=selector.NumberSelectorMode.BOX,
        )
    )


def _source_schema(defaults: dict[str, Any], with_name: bool) -> vol.Schema:
    fields: dict[Any, Any] = {}
    if with_name:
        fields[vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "Ellevio elnät"))] = (
            selector.TextSelector()
        )
    fields[vol.Required(CONF_SOURCES, default=defaults.get(CONF_SOURCES, []))] = (
        selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor", device_class="energy", multiple=True)
        )
    )
    fields[vol.Required(CONF_FUSE, default=defaults.get(CONF_FUSE, "20"))] = (
        selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=FUSE_OPTIONS,
                mode=selector.SelectSelectorMode.DROPDOWN,
                translation_key=CONF_FUSE,
            )
        )
    )
    fields[vol.Required(CONF_AREA, default=defaults.get(CONF_AREA, "SE3"))] = (
        selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=AREA_OPTIONS,
                mode=selector.SelectSelectorMode.DROPDOWN,
                translation_key=CONF_AREA,
            )
        )
    )
    fields[
        vol.Optional(CONF_SPOT, description={"suggested_value": defaults.get(CONF_SPOT)})
    ] = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
    fields[vol.Required(CONF_SPOT_EXCL_VAT, default=defaults.get(CONF_SPOT_EXCL_VAT, False))] = (
        selector.BooleanSelector()
    )
    fields[
        vol.Optional(
            CONF_SUPPLIER_COST, description={"suggested_value": defaults.get(CONF_SUPPLIER_COST)}
        )
    ] = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="monetary"))
    fields[
        vol.Optional(
            CONF_SUPPLIER_KWH, description={"suggested_value": defaults.get(CONF_SUPPLIER_KWH)}
        )
    ] = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="energy"))
    return vol.Schema(fields)


def validate_sources(hass: HomeAssistant, user_input: dict[str, Any]) -> dict[str, str]:
    """Kontrollera energikällor och spotsensor. Returnerar fel per fält."""
    errors: dict[str, str] = {}
    sources = user_input.get(CONF_SOURCES) or []
    if not sources:
        errors[CONF_SOURCES] = "no_sources"
    else:
        registry = er.async_get(hass)
        for entity_id in sources:
            entry = registry.async_get(entity_id)
            # Tibbers månads-/dygnssensorer uppdateras i efterhand – bara Pulse-räknaren duger
            if entry and entry.platform == "tibber" and "accumulated_consumption" not in entity_id:
                errors[CONF_SOURCES] = "tibber_delayed"
                break

    if bool(user_input.get(CONF_SUPPLIER_COST)) != bool(user_input.get(CONF_SUPPLIER_KWH)):
        missing = CONF_SUPPLIER_KWH if user_input.get(CONF_SUPPLIER_COST) else CONF_SUPPLIER_COST
        errors[missing] = "supplier_pair"

    spot = user_input.get(CONF_SPOT)
    if spot:
        state = hass.states.get(spot)
        unit = state.attributes.get("unit_of_measurement") if state else None
        if state is not None and not is_price_unit(unit):
            errors[CONF_SPOT] = "spot_unit"
        else:
            excl = bool(user_input.get(CONF_SPOT_EXCL_VAT))
            vat = nordpool_custom_vat(spot)
            core_nord_pool = "nord_pool" in spot and "current_price" in spot
            if (vat is not None and (vat > 0) == excl) or (core_nord_pool and not excl):
                errors[CONF_SPOT_EXCL_VAT] = "spot_vat_mismatch"
    return errors


def _price_schema(defaults: dict[str, Any]) -> vol.Schema:
    fuse = str(defaults.get(CONF_FUSE, "20"))
    today = dt_util.now().date()
    return vol.Schema(
        {
            vol.Required(
                CONF_AUTO_PRICES, default=defaults.get(CONF_AUTO_PRICES, True)
            ): selector.BooleanSelector(),
            vol.Required(
                CONF_FIXED_FEE, default=defaults.get(CONF_FIXED_FEE, fixed_fee_for(today, fuse))
            ): _num(0, 20000, 1, "kr/mån"),
            vol.Required(
                CONF_TRANSFER, default=defaults.get(CONF_TRANSFER, price_list_for(today).transfer_ore)
            ): _num(0, 500, 0.01, "öre/kWh"),
            vol.Required(
                CONF_INCLUDE_TAX, default=defaults.get(CONF_INCLUDE_TAX, True)
            ): selector.BooleanSelector(),
            vol.Required(
                CONF_ENERGY_TAX, default=defaults.get(CONF_ENERGY_TAX, energy_tax_for(today))
            ): _num(0, 200, 0.01, "öre/kWh"),
            vol.Required(
                CONF_NORTH, default=defaults.get(CONF_NORTH, False)
            ): selector.BooleanSelector(),
            vol.Required(
                CONF_EFFECT_SIM, default=defaults.get(CONF_EFFECT_SIM, True)
            ): selector.BooleanSelector(),
            vol.Required(
                CONF_EFFECT_PRICE, default=defaults.get(CONF_EFFECT_PRICE, DEFAULT_EFFECT_PRICE)
            ): _num(0, 1000, 0.01, "kr/kW"),
        }
    )


class EllevioConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_sources(self.hass, user_input)
            if not errors:
                self._data = {
                    CONF_SPOT: None, CONF_SUPPLIER_COST: None, CONF_SUPPLIER_KWH: None, **user_input
                }
                return await self.async_step_prices()
        return self.async_show_form(
            step_id="user", data_schema=_source_schema(user_input or {}, True), errors=errors
        )

    async def async_step_prices(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            data = {**self._data, **user_input}
            name = data.pop(CONF_NAME)
            return self.async_create_entry(title=name, data=data)
        return self.async_show_form(step_id="prices", data_schema=_price_schema(self._data))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return EllevioOptionsFlow()


class EllevioOptionsFlow(OptionsFlow):
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    def _current(self) -> dict[str, Any]:
        return {**self.config_entry.data, **self.config_entry.options}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        current = self._current()
        if user_input is not None:
            errors = validate_sources(self.hass, user_input)
            if not errors:
                self._data = {
                    CONF_SPOT: None, CONF_SUPPLIER_COST: None, CONF_SUPPLIER_KWH: None, **user_input
                }
                # Byts säkring föreslås den nya fasta avgiften
                if str(user_input[CONF_FUSE]) != str(current.get(CONF_FUSE)):
                    current.pop(CONF_FIXED_FEE, None)
                current.update(self._data)
                self._defaults = current
                return await self.async_step_prices()
        return self.async_show_form(
            step_id="init",
            data_schema=_source_schema({**current, **(user_input or {})}, False),
            errors=errors,
        )

    async def async_step_prices(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data={**self._data, **user_input})
        return self.async_show_form(step_id="prices", data_schema=_price_schema(self._defaults))

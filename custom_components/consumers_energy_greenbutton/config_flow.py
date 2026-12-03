"""Config flow for Consumers Energy Green Button integration."""
from __future__ import annotations

import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_TOKEN
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import ConsumersEnergyAPI, UtilityAPIError
from .const import (
    CONF_AUTHORIZATION_UID,
    CONF_INCLUDE_ELECTRIC,
    CONF_INCLUDE_GAS,
    DEFAULT_INCLUDE_ELECTRIC,
    DEFAULT_INCLUDE_GAS,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_TOKEN, description={"suggested_value": ""}): str,
        vol.Optional(CONF_INCLUDE_ELECTRIC, default=DEFAULT_INCLUDE_ELECTRIC): bool,
        vol.Optional(CONF_INCLUDE_GAS, default=DEFAULT_INCLUDE_GAS): bool,
    }
)


def _services_schema(electric: bool, gas: bool) -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(CONF_INCLUDE_ELECTRIC, default=electric): bool,
            vol.Optional(CONF_INCLUDE_GAS, default=gas): bool,
        }
    )


class ConsumersEnergyConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the config flow for Consumers Energy Green Button."""

    VERSION = 1

    def __init__(self) -> None:
        self._api_token: str | None = None
        self._authorizations: list[dict] = []
        self._services: dict[str, bool] = {}

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Allow changing which services are tracked after setup."""
        return ConsumersEnergyOptionsFlow(config_entry.entry_id)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step — enter API token."""
        errors: dict[str, str] = {}

        if user_input is not None and not (
            user_input.get(CONF_INCLUDE_ELECTRIC) or user_input.get(CONF_INCLUDE_GAS)
        ):
            errors["base"] = "no_service_selected"
        elif user_input is not None:
            self._services = {
                CONF_INCLUDE_ELECTRIC: user_input.get(
                    CONF_INCLUDE_ELECTRIC, DEFAULT_INCLUDE_ELECTRIC
                ),
                CONF_INCLUDE_GAS: user_input.get(CONF_INCLUDE_GAS, DEFAULT_INCLUDE_GAS),
            }
            token = user_input[CONF_TOKEN].strip()
            session = async_get_clientsession(self.hass)
            api = ConsumersEnergyAPI(token, session)

            try:
                auths = await api.get_authorizations()
                if not auths:
                    errors["base"] = "no_authorizations"
                else:
                    self._api_token = token
                    self._authorizations = auths

                    if len(auths) == 1:
                        # Only one authorization — skip selection step
                        auth = auths[0]
                        return await self._create_entry(auth)

                    return await self.async_step_select_auth()

            except UtilityAPIError:
                errors["base"] = "invalid_token"
            except aiohttp.ClientError:
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected error during setup")
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_DATA_SCHEMA, user_input
            )
            if user_input
            else STEP_USER_DATA_SCHEMA,
            errors=errors,
            description_placeholders={
                "token_url": "https://utilityapi.com/dashboard"
            },
        )

    async def async_step_select_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Let user pick which authorization to use if multiple exist."""
        errors: dict[str, str] = {}

        auth_options = {
            str(auth["uid"]): f"{auth.get('customer_name', 'Unknown')} "
            f"(Auth #{auth['uid']})"
            for auth in self._authorizations
        }

        if user_input is not None:
            uid = user_input[CONF_AUTHORIZATION_UID]
            auth = next(
                (a for a in self._authorizations if str(a["uid"]) == uid), None
            )
            if auth:
                return await self._create_entry(auth)
            errors["base"] = "invalid_auth"

        return self.async_show_form(
            step_id="select_auth",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_AUTHORIZATION_UID): vol.In(auth_options),
                }
            ),
            errors=errors,
        )

    async def _create_entry(self, auth: dict) -> FlowResult:
        """Create the config entry."""
        uid = str(auth["uid"])
        await self.async_set_unique_id(uid)
        self._abort_if_unique_id_configured()
        customer = auth.get("customer_name", "Consumers Energy")

        return self.async_create_entry(
            title=f"{customer} ({uid})",
            data={
                CONF_TOKEN: self._api_token,
                CONF_AUTHORIZATION_UID: uid,
            },
            options=dict(self._services),
        )


class ConsumersEnergyOptionsFlow(config_entries.OptionsFlow):
    """Options: choose electricity and/or gas."""

    def __init__(self, entry_id: str) -> None:
        # Store only the ID: assigning self.config_entry is deprecated in
        # newer HA, and it isn't set automatically in older HA.
        self._entry_id = entry_id

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(self._entry_id)

        if user_input is not None:
            if user_input.get(CONF_INCLUDE_ELECTRIC) or user_input.get(
                CONF_INCLUDE_GAS
            ):
                return self.async_create_entry(title="", data=user_input)
            errors["base"] = "no_service_selected"

        current = entry.options if entry else {}
        return self.async_show_form(
            step_id="init",
            data_schema=_services_schema(
                current.get(CONF_INCLUDE_ELECTRIC, DEFAULT_INCLUDE_ELECTRIC),
                current.get(CONF_INCLUDE_GAS, DEFAULT_INCLUDE_GAS),
            ),
            errors=errors,
        )

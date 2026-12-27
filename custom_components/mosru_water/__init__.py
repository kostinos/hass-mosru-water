"""Интеграция mosru_water для Home Assistant."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN
from .coordinator import MosRuWaterCoordinator
from .identity import (
    is_generated_legacy_title,
    migrated_unique_id,
    place_title,
    places_match,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "button"]

SERVICE_REPLACE_READINGS = "replace_readings"
SERVICE_RETRY_READINGS = "retry_readings"
ATTR_ENTRY_ID = "entry_id"

_REPLACE_SCHEMA = vol.Schema({
    vol.Optional(ATTR_ENTRY_ID): cv.string,
    vol.Required('confirm', default=False): cv.boolean,
})


_RETRY_SCHEMA = vol.Schema({
    vol.Optional(ATTR_ENTRY_ID): cv.string,
    vol.Required("confirm_checked", default=False): cv.boolean,
})


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Upgrade identity in place without changing entities or settings."""
    if entry.version != 1:
        _LOGGER.error("Unsupported mosru_water entry version: %s", entry.version)
        return False
    if entry.minor_version >= 2:
        return True

    for other in hass.config_entries.async_entries(DOMAIN, include_ignore=False):
        if other.entry_id != entry.entry_id and places_match(
            entry.data,
            other.data,
            left_unique_id=entry.unique_id,
            right_unique_id=other.unique_id,
        ):
            _LOGGER.error(
                "Cannot migrate mosru_water entry %s: duplicate apartment in "
                "entry %s. Resolve the duplicate entries before reloading the "
                "integration",
                entry.entry_id,
                other.entry_id,
            )
            return False

    updates: dict[str, Any] = {"minor_version": 2}
    if unique_id := migrated_unique_id(entry.data, entry.unique_id):
        updates["unique_id"] = unique_id
    if is_generated_legacy_title(entry.title, entry.data):
        updates["title"] = place_title(entry.data)
    hass.config_entries.async_update_entry(entry, **updates)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Настройка интеграции из config entry."""

    hass.data.setdefault(DOMAIN, {})

    coordinator = MosRuWaterCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = coordinator

    _async_register_services(hass)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


def _async_register_services(hass: HomeAssistant) -> None:
    """Зарегистрировать сервисы домена (однократно)."""
    async def handle(call: ServiceCall, *, retry: bool) -> None:
        confirmation = "confirm_checked" if retry else "confirm"
        if call.data.get(confirmation) is not True:
            raise ServiceValidationError(f"Для выполнения операции укажите {confirmation}: true")
        coordinators: dict[str, MosRuWaterCoordinator] = hass.data.get(DOMAIN, {})
        entry_id = call.data.get(ATTR_ENTRY_ID)
        if entry_id:
            coordinator = coordinators.get(entry_id)
            if coordinator is None:
                raise ServiceValidationError(f"Запись {entry_id} не найдена")
        elif len(coordinators) == 1:
            coordinator = next(iter(coordinators.values()))
        else:
            raise ServiceValidationError("Укажите entry_id выбранной квартиры")

        if retry:
            result = await coordinator.async_retry_readings()
        else:
            result = await coordinator.async_replace_readings()
        coordinator.async_set_updated_data({**(coordinator.data or {}), **result})
        if result.get("last_status") == "partial":
            raise ServiceValidationError(
                "Операция выполнена частично. Проверьте показания на mos.ru перед повтором."
            )

    async def handle_replace(call: ServiceCall) -> None:
        await handle(call, retry=False)

    async def handle_retry(call: ServiceCall) -> None:
        await handle(call, retry=True)

    if not hass.services.has_service(DOMAIN, SERVICE_REPLACE_READINGS):
        async_register_admin_service(
            hass, DOMAIN, SERVICE_REPLACE_READINGS, handle_replace, schema=_REPLACE_SCHEMA
        )
    if not hass.services.has_service(DOMAIN, SERVICE_RETRY_READINGS):
        async_register_admin_service(
            hass, DOMAIN, SERVICE_RETRY_READINGS, handle_retry, schema=_RETRY_SCHEMA
        )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Выгрузка интеграции."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is not None and (coordinator._io_lock.locked() or coordinator._manual_pending):
        # A running executor cannot be safely cancelled after an external mutation.
        # Refuse logout/reload until it finishes, so cookies are not cleared mid-write.
        return False
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
        if not hass.data[DOMAIN]:
            hass.services.async_remove(DOMAIN, SERVICE_REPLACE_READINGS)
            hass.services.async_remove(DOMAIN, SERVICE_RETRY_READINGS)
    return unload_ok

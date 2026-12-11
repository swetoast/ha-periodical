"""Periodical integration for Home Assistant."""

from __future__ import annotations

from datetime import datetime
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.typing import ConfigType

from .const import API_PATH, CONF_BASE_URL, CONF_USER_ID, DOMAIN, LEGACY_API_PATH
from .coordinator import PeriodicalCoordinator
from .frontend import PeriodicalFrontendRegistration
from .services import async_register_services

type PeriodicalConfigEntry = ConfigEntry[PeriodicalCoordinator]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions once; they find the loaded entries at call time."""
    async_register_services(hass)
    return True


_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.CALENDAR]

# Kept apart from hass.data[DOMAIN], which holds one coordinator per entry and is
# iterated by the services.
FRONTEND_KEY = f"{DOMAIN}_frontend"


async def _async_register_frontend(hass: HomeAssistant) -> None:
    """Serve the bundled card and add it as a Lovelace resource, once per process.

    The static path can only be registered once, so the registration object
    lives in hass.data across entry reloads.  A failure here only affects the
    card and must not stop the schedule sensors from loading.
    """
    registration = hass.data.get(FRONTEND_KEY)
    if registration is None:
        registration = hass.data[FRONTEND_KEY] = PeriodicalFrontendRegistration(hass)
    try:
        await registration.async_register()
    except Exception:
        _LOGGER.warning("Could not register the Periodical card", exc_info=True)


def _async_migrate_unique_id(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the base URL from the entry unique id.

    Early versions keyed the entry on `<domain>_<base_url>_<user_id>`, so simply
    correcting the API host produced a second entry for the same person.
    """
    desired = f"{DOMAIN}_{entry.data[CONF_USER_ID]}"
    if entry.unique_id == desired:
        return
    # The base-url bug could have produced two entries for one user.  Only one
    # may own the new id; the other keeps its old one rather than colliding.
    taken = any(
        other.unique_id == desired
        for other in hass.config_entries.async_entries(DOMAIN)
        if other.entry_id != entry.entry_id
    )
    if taken:
        _LOGGER.warning(
            "Config entry %s duplicates Periodical user %s; remove one of them",
            entry.title,
            entry.data[CONF_USER_ID],
        )
        return
    _LOGGER.debug("Migrating config entry unique_id %s -> %s", entry.unique_id, desired)
    hass.config_entries.async_update_entry(entry, unique_id=desired)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Version 1 entries point at API v1; move them to /api/v2.

    A v1 key does not work on v2, so the first refresh after this answers 401
    and Home Assistant asks for a v2 key (reauth), keeping every entity.
    """
    if entry.version > 2:
        return False
    if entry.version == 1:
        url = str(entry.data.get(CONF_BASE_URL, "")).rstrip("/")
        if url.endswith(LEGACY_API_PATH):
            url = url[: -len(LEGACY_API_PATH)] + API_PATH
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_BASE_URL: url}, version=2
        )
        _LOGGER.info("Moved Periodical entry %s to API v2", entry.title)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PeriodicalConfigEntry) -> None:
    """Set up Periodical from a config entry."""
    _async_migrate_unique_id(hass, entry)

    coordinator = PeriodicalCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await _async_register_frontend(hass)

    # Day-scoped sensors (today, tomorrow, status) would otherwise keep showing
    # yesterday for up to one polling interval after midnight.
    async def _refresh_after_midnight(_now: datetime) -> None:
        await coordinator.async_request_refresh()

    entry.async_on_unload(
        async_track_time_change(hass, _refresh_after_midnight, hour=0, minute=0, second=30)
    )


async def async_unload_entry(hass: HomeAssistant, entry: PeriodicalConfigEntry) -> None:
    """Unload a config entry."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    entry.runtime_data.async_cancel_refresh_at()

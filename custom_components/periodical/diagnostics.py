"""Periodical diagnostics: connection health and data shape, no personal values."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_API_KEY, CONF_BASE_URL, CONF_USER_NAME, DATA_API_HEALTH

TO_REDACT = {CONF_API_KEY, CONF_BASE_URL, CONF_USER_NAME, "title", "unique_id"}


def _shape(value: Any) -> Any:
    """Types and sizes only: pay, absences, names and co-workers stay out of the file."""
    if isinstance(value, dict):
        return (
            {k: _shape(v) for k, v in value.items()}
            if len(value) <= 40
            else f"<dict {len(value)} keys>"
        )
    if isinstance(value, list):
        return f"<list {len(value)}>"
    return type(value).__name__


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics."""
    coordinator = entry.runtime_data
    data = coordinator.data or {}
    api = getattr(coordinator, "api", None)
    return {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "last_update_success": coordinator.last_update_success,
        "api": getattr(api, "diagnostics", None),
        "health": data.get(DATA_API_HEALTH),
        "data_shape": {k: _shape(v) for k, v in data.items() if k != DATA_API_HEALTH},
    }

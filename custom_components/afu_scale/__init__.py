"""AFU 体脂秤集成入口"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, Platform
from homeassistant.core import HomeAssistant

from .api import async_register_view
from .const import CONF_AGE, CONF_HEIGHT_CM, CONF_PROFILES, CONF_SEX, DOMAIN
from .coordinator import AfuScaleCoordinator
from .db import ScaleDB
from .services import async_register_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SELECT, Platform.SWITCH, Platform.BINARY_SENSOR, Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    address = entry.data[CONF_ADDRESS].upper()
    db = ScaleDB(hass.config.path("afu_scale.db"))
    profiles = entry.options.get(CONF_PROFILES)
    db.seed_profiles(profiles or [])
    coordinator = AfuScaleCoordinator(
        hass,
        address,
        entry.data[CONF_HEIGHT_CM],
        entry.data[CONF_SEX],
        entry.data[CONF_AGE],
        profiles=profiles,
        db=db,
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await async_register_services(hass)
    if hass.http is not None:
        async_register_view(hass, db)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # 启动时以库中最新一条为准刷新实体，避免 RestoreEntity 恢复出过期/已勘误的数值
    coordinator.async_refresh_from_db()
    coordinator.start()
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """选项（成员档案）变更后重载条目。"""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = hass.data[DOMAIN].pop(entry.entry_id)
    await coordinator.stop()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

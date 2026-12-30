"""AFU 体脂秤集成入口"""

from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, Platform
from homeassistant.core import HomeAssistant

from .api import async_register_view
from .const import CONF_AGE, CONF_HEIGHT_CM, CONF_PROFILES, CONF_SEX, DOMAIN
from .coordinator import AfuScaleCoordinator
from .db import ScaleDB
from .services import async_register_services
from .wecom_biz import WeComPush

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SELECT, Platform.SWITCH, Platform.BINARY_SENSOR, Platform.SENSOR]

# 侧边栏面板与集成自带静态资源
PANEL_URL_PATH = "scale-curves"
PANEL_WEBCOMPONENT = "afu-scale-panel"
PANEL_STATIC_URL = "/afu_scale_static"
PANEL_VERSION = "1.5.1"
FRONTEND_DIR = Path(__file__).parent / "frontend"


async def _async_register_frontend(hass: HomeAssistant) -> None:
    """注册集成自带前端静态目录与侧边栏面板（安装集成即可显示）。"""
    if hass.http is None:
        return
    domain_data = hass.data.setdefault(DOMAIN, {})
    if not domain_data.get("_frontend_static"):
        await hass.http.async_register_static_paths(
            [StaticPathConfig(PANEL_STATIC_URL, str(FRONTEND_DIR), False)]
        )
        domain_data["_frontend_static"] = True
    # 兼容旧版 configuration.yaml 的 panel_custom（同一 url_path 会冲突），先移除再注册
    if frontend.async_panel_exists(hass, PANEL_URL_PATH):
        frontend.async_remove_panel(hass, PANEL_URL_PATH, warn_if_unknown=False)
    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_URL_PATH,
        webcomponent_name=PANEL_WEBCOMPONENT,
        sidebar_title="体脂秤",
        sidebar_icon="mdi:scale-bathroom",
        module_url=f"{PANEL_STATIC_URL}/afu-scale-panel.js?v={PANEL_VERSION}",
        config={},
        require_admin=False,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    address = entry.data[CONF_ADDRESS].upper()
    db = ScaleDB(hass.config.path("afu_scale.db"))
    # 一次性从旧 wecom_bridge Store 迁入企微业务数据（幂等，放线程池避免阻塞事件循环）
    await hass.async_add_executor_job(
        db.migrate_wecom_store, hass.config.path(".storage/wecom_bridge_data"))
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
    await _async_register_frontend(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # 启动时以库中最新一条为准刷新实体，避免 RestoreEntity 恢复出过期/已勘误的数值
    coordinator.async_refresh_from_db()
    coordinator.start()
    # 企微推送：监听测量时间变化（需 wecom_bridge 通道在线时才会实际发送）
    pusher = WeComPush(hass, db)
    entry.async_on_unload(hass.bus.async_listen("state_changed", pusher.async_on_state_changed))
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """选项（成员档案）变更后重载条目。"""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = hass.data[DOMAIN].pop(entry.entry_id)
    await coordinator.stop()
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    # 最后一个条目卸载时撤掉侧边栏面板
    remaining = [k for k in hass.data.get(DOMAIN, {}) if not k.startswith("_")]
    if ok and not remaining and frontend.async_panel_exists(hass, PANEL_URL_PATH):
        frontend.async_remove_panel(hass, PANEL_URL_PATH, warn_if_unknown=False)
    return ok

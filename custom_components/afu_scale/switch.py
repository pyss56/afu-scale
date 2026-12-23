"""AFU 体脂秤连接开关。

关闭后立即断开与体脂秤的 BLE 连接并停止重连，把秤释放给蚂蚁阿福 App 使用；
打开后恢复连接。状态会跨 HA 重启保留。
"""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN
from .coordinator import AfuScaleCoordinator


class AfuConnectionSwitch(SwitchEntity, RestoreEntity):
    """控制 HA 是否占用体脂秤的 BLE 连接。"""

    def __init__(self, coordinator: AfuScaleCoordinator) -> None:
        self._coordinator = coordinator
        self._attr_unique_id = f"{DOMAIN}_{coordinator.address}_connection"
        self._attr_name = "AFU 体脂秤连接开关"
        self._attr_should_poll = False
        self._attr_icon = "mdi:bluetooth-connect"
        self._attr_is_on = coordinator.enabled

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._coordinator.address)},
            name="AFU 体脂秤",
            manufacturer="沃莱科技",
            model="AFU-WL-TZ-A1",
        )

    async def async_added_to_hass(self) -> None:
        """恢复上次的开关状态；若上次是关闭，启动前就保持断开。"""
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state == "off":
            await self._coordinator.async_set_enabled(False)
        self._attr_is_on = self._coordinator.enabled

    async def async_turn_on(self, **kwargs) -> None:
        await self._coordinator.async_set_enabled(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._coordinator.async_set_enabled(False)

    @callback
    def async_update_state(self, value: bool) -> None:
        self._attr_is_on = value
        self.async_write_ha_state()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: AfuScaleCoordinator = hass.data[DOMAIN][entry.entry_id]
    entity = AfuConnectionSwitch(coordinator)
    coordinator.enabled_entity = entity
    async_add_entities([entity])

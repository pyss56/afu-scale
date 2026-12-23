"""AFU 体脂秤"称重人"选择实体。

默认"自动识别"：按档案里的参考体重自动归属；
也可以在上秤前手动选一个档案，本次称重记到该成员名下，称完自动回到"自动识别"。
"""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import AUTO_USER_LABEL, DOMAIN
from .coordinator import AfuScaleCoordinator


class AfuUserSelect(SelectEntity):
    """选择本次称重归属的家庭成员。"""

    def __init__(self, coordinator: AfuScaleCoordinator) -> None:
        self._coordinator = coordinator
        self._attr_unique_id = f"{DOMAIN}_{coordinator.address}_user_select"
        self._attr_name = "AFU 体脂秤称重人"
        self._attr_icon = "mdi:account-switch"
        self._attr_should_poll = False
        self._attr_options = [AUTO_USER_LABEL] + [p["name"] for p in coordinator.profiles]
        self._attr_current_option = coordinator.selected_label()

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._coordinator.address)},
            name="AFU 体脂秤",
            manufacturer="沃莱科技",
            model="AFU-WL-TZ-A1",
        )

    async def async_select_option(self, option: str) -> None:
        self._coordinator.set_selected_user(option)

    @callback
    def async_update_state(self, label: str) -> None:
        self._attr_current_option = label
        self.async_write_ha_state()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: AfuScaleCoordinator = hass.data[DOMAIN][entry.entry_id]
    entity = AfuUserSelect(coordinator)
    coordinator.user_select_entity = entity
    async_add_entities([entity])

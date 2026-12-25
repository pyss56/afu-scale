"""AFU 体脂秤集成配置流（含成员档案选项流）"""

from __future__ import annotations

import json

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback

from .const import (
    CONF_AGE,
    CONF_HEIGHT_CM,
    CONF_PROFILES,
    CONF_SEX,
    DEFAULT_AGE,
    DEFAULT_HEIGHT_CM,
    DEFAULT_SEX,
    DOMAIN,
)

DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ADDRESS): str,
        vol.Optional(CONF_HEIGHT_CM, default=DEFAULT_HEIGHT_CM): vol.All(
            vol.Coerce(float), vol.Range(min=50, max=250)
        ),
        vol.Optional(CONF_SEX, default=DEFAULT_SEX): vol.In(["male", "female"]),
        vol.Optional(CONF_AGE, default=DEFAULT_AGE): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=120)
        ),
    }
)


def _default_profiles_text(entry: config_entries.ConfigEntry) -> str:
    profiles = entry.options.get(CONF_PROFILES)
    if not profiles:
        profiles = [
            {
                "name": "默认",
                "height_cm": entry.data.get(CONF_HEIGHT_CM, DEFAULT_HEIGHT_CM),
                "sex": entry.data.get(CONF_SEX, DEFAULT_SEX),
                "age": entry.data.get(CONF_AGE, DEFAULT_AGE),
                "ref_weight": None,
            }
        ]
    return json.dumps(profiles, ensure_ascii=False, indent=2)


def validate_profiles(data) -> list[dict]:
    """校验成员档案列表，返回规范化后的列表；无效时抛 ValueError。"""
    if not isinstance(data, list) or not data:
        raise ValueError("需要是非空数组")
    cleaned: list[dict] = []
    names: set[str] = set()
    for i, item in enumerate(data, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {i} 项不是对象")
        name = str(item.get("name") or "").strip()
        if not name:
            raise ValueError(f"第 {i} 项缺少 name")
        if name in names:
            raise ValueError(f"name 重复: {name}")
        names.add(name)
        try:
            height_cm = float(item.get("height_cm"))
            age = int(item.get("age"))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name}: height_cm/age 无效") from exc
        if not (50 <= height_cm <= 250):
            raise ValueError(f"{name}: height_cm 需在 50~250")
        if not (1 <= age <= 120):
            raise ValueError(f"{name}: age 需在 1~120")
        sex = str(item.get("sex") or "").lower()
        if sex not in ("male", "female"):
            raise ValueError(f"{name}: sex 只能是 male/female")
        ref_weight = item.get("ref_weight")
        if ref_weight in (None, ""):
            ref_weight = None
        else:
            try:
                ref_weight = float(ref_weight)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{name}: ref_weight 无效") from exc
            if not (2 <= ref_weight <= 300):
                raise ValueError(f"{name}: ref_weight 需在 2~300")
        ha_user_id = item.get("ha_user_id")
        ha_user_id = str(ha_user_id).strip() if ha_user_id not in (None, "") else None
        if not ha_user_id:
            ha_user_id = None
        cleaned.append(
            {
                "name": name,
                "height_cm": height_cm,
                "sex": sex,
                "age": age,
                "ref_weight": ref_weight,
                "ha_user_id": ha_user_id,
            }
        )
    return cleaned


def _validate_profiles(text: str) -> list[dict]:
    """解析并校验成员档案 JSON 文本。"""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON 解析失败: {exc}") from exc
    return validate_profiles(data)


class AfuScaleConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """首次添加体脂秤。"""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            address = str(user_input[CONF_ADDRESS]).strip().upper()
            if not self._valid_mac(address):
                errors[CONF_ADDRESS] = "invalid_mac"
            else:
                await self.async_set_unique_id(address)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"AFU 体脂秤 {address}",
                    data=user_input,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=DATA_SCHEMA,
            errors=errors,
        )

    @staticmethod
    def _valid_mac(address: str) -> bool:
        parts = address.split(":")
        return len(address) == 17 and len(parts) == 6 and all(
            len(p) == 2 for p in parts
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        return AfuScaleOptionsFlow()


class AfuScaleOptionsFlow(config_entries.OptionsFlow):
    """编辑家庭成员档案（姓名/身高/性别/年龄/参考体重）。"""

    async def async_step_init(self, user_input=None):
        errors = {}
        error_detail = ""
        if user_input is not None:
            try:
                profiles = _validate_profiles(user_input["profiles_json"])
            except ValueError as exc:
                errors["profiles_json"] = "invalid_profiles"
                error_detail = str(exc)
            else:
                return self.async_create_entry(data={CONF_PROFILES: profiles})
        default_text = (
            user_input["profiles_json"]
            if user_input is not None
            else _default_profiles_text(self.config_entry)
        )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {vol.Required("profiles_json", default=default_text): str}
            ),
            errors=errors,
            description_placeholders={"error_detail": error_detail},
        )

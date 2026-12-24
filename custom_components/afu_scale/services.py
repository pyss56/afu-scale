"""AFU 体脂秤对外服务：查询测量/历史/档案、改归属、忽略、撤销、档案订正。"""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv

from .config_flow import validate_profiles
from .const import CONF_PROFILES, DOMAIN
from .db import ScaleDB

_LOGGER = logging.getLogger(__name__)

SVC_GET_LATEST = "get_latest"
SVC_GET_HISTORY = "get_history"
SVC_GET_DATA = "get_data"
SVC_REASSIGN = "reassign"
SVC_IGNORE = "ignore"
SVC_DELETE = "delete"
SVC_UNDO = "undo"
SVC_SET_PROFILE = "set_profile"
SVC_EDIT_PROFILE = "edit_profile"
SVC_GET_PROFILE_HISTORY = "get_profile_history"
SVC_SAVE_PROFILES = "save_profiles"


def _coord(hass: HomeAssistant):
    for c in hass.data.get(DOMAIN, {}).values():
        if getattr(c, "db", None) is not None:
            return c
    return None


def _db(hass: HomeAssistant) -> ScaleDB | None:
    coord = _coord(hass)
    return getattr(coord, "db", None) if coord is not None else None


def _entry(hass: HomeAssistant):
    entries = hass.config_entries.async_entries(DOMAIN)
    return entries[0] if entries else None


def _option_profiles(hass: HomeAssistant) -> list[dict] | None:
    entry = _entry(hass)
    if entry is None:
        return None
    profiles = entry.options.get(CONF_PROFILES)
    return profiles if profiles else None


def _resolve_meas_id(db: ScaleDB, meas_id: str | None) -> str | None:
    if meas_id:
        return meas_id
    latest = db.latest_measurement()
    return latest["id"] if latest else None


async def async_register_services(hass: HomeAssistant) -> None:
    """注册 afu_scale.* 服务（重载后覆盖注册，确保新增服务生效）。"""

    async def get_latest(call: ServiceCall) -> dict[str, Any]:
        db = _db(hass)
        return {"measurement": db.latest_measurement() if db else None}

    async def get_history(call: ServiceCall) -> dict[str, Any]:
        db = _db(hass)
        person = call.data.get("person")
        days = int(call.data.get("days", 30))
        include_ignored = bool(call.data.get("include_ignored", False))
        if not db:
            return {"measurements": []}
        if person:
            return {"measurements": db.history(person, days, include_ignored)}
        return {"measurements": [
            m for rows in db.all_history(days, include_ignored).values() for m in rows
        ]}

    async def get_data(call: ServiceCall) -> dict[str, Any]:
        """曲线页 / 下游集成一次取齐：档案、当前档案、每人近 days 天历史。"""
        db = _db(hass)
        if not db:
            return {"persons": [], "current_profiles": [], "history": {}, "latest": None}
        days = int(call.data.get("days", 30))
        opts = _option_profiles(hass)
        if opts:
            current = [
                {
                    "profile_name": p.get("name"),
                    "height_cm": p.get("height_cm"),
                    "sex": p.get("sex"),
                    "age": p.get("age"),
                    "ref_weight": p.get("ref_weight"),
                }
                for p in opts
            ]
        else:
            current = db.current_profiles()
        names = [p["profile_name"] for p in current]
        all_hist = db.all_history(days)
        return {
            "persons": names,
            "current_profiles": current,
            "history": {n: all_hist.get(n, []) for n in names},
            "latest": db.latest_measurement(),
        }

    async def reassign(call: ServiceCall) -> dict[str, Any]:
        db = _db(hass)
        if not db:
            return {"ok": False, "error": "db not ready"}
        meas_id = _resolve_meas_id(db, call.data.get("meas_id"))
        person = call.data.get("person")
        if not meas_id or not person:
            return {"ok": False, "error": "need meas_id/person"}
        row = db.reassign(meas_id, person)
        if row is not None:
            coord = _coord(hass)
            if coord is not None:
                coord.async_refresh_from_db()
        return {"ok": row is not None, "measurement": row}

    async def ignore(call: ServiceCall) -> dict[str, Any]:
        db = _db(hass)
        if not db:
            return {"ok": False, "error": "db not ready"}
        meas_id = _resolve_meas_id(db, call.data.get("meas_id"))
        if not meas_id:
            return {"ok": False, "error": "no measurement"}
        row = db.ignore(meas_id)
        return {"ok": row is not None, "measurement": row}

    async def delete(call: ServiceCall) -> dict[str, Any]:
        """硬删除一条测量记录（含体脂率等 BIA 快照与归属日志一并删除）。"""
        db = _db(hass)
        if not db:
            return {"ok": False, "error": "db not ready"}
        meas_id = _resolve_meas_id(db, call.data.get("meas_id"))
        if not meas_id:
            return {"ok": False, "error": "no measurement"}
        row = db.delete_measurement(meas_id)
        if row is not None:
            coord = _coord(hass)
            if coord is not None:
                coord.async_refresh_from_db()
        return {"ok": row is not None, "deleted": row}

    async def undo(call: ServiceCall) -> dict[str, Any]:
        db = _db(hass)
        if not db:
            return {"ok": False, "error": "db not ready"}
        row = db.undo(call.data.get("meas_id"))
        if row is not None:
            coord = _coord(hass)
            if coord is not None:
                coord.async_refresh_from_db()
        return {"ok": row is not None, "measurement": row}

    async def set_profile(call: ServiceCall) -> dict[str, Any]:
        db = _db(hass)
        if not db:
            return {"ok": False, "error": "db not ready"}
        return {"ok": True, **db.set_profile(
            person=call.data["person"],
            height_cm=call.data["height_cm"],
            sex=call.data.get("sex", "male"),
            age=call.data.get("age", 30),
            ref_weight=call.data.get("ref_weight"),
            valid_from=call.data.get("valid_from"),
            recalculate=bool(call.data.get("recalculate", False)),
        )}

    async def edit_profile(call: ServiceCall) -> dict[str, Any]:
        db = _db(hass)
        if not db:
            return {"ok": False, "error": "db not ready"}
        return {"ok": True, **db.edit_profile_row(
            seq=int(call.data["seq"]),
            height_cm=call.data["height_cm"],
            sex=call.data.get("sex", "male"),
            age=call.data.get("age", 30),
            ref_weight=call.data.get("ref_weight"),
            recalculate=bool(call.data.get("recalculate", True)),
        )}

    async def get_profile_history(call: ServiceCall) -> dict[str, Any]:
        db = _db(hass)
        return {"rows": db.profile_history_rows(call.data.get("person")) if db else [],
                "logs": db.recent_logs() if db else []}

    async def save_profiles(call: ServiceCall) -> dict[str, Any]:
        """保存成员主档（页面配置用）：同步集成选项与库内档案生效区间。"""
        db = _db(hass)
        entry = _entry(hass)
        if not db or entry is None:
            return {"ok": False, "error": "集成尚未初始化"}
        try:
            cleaned = validate_profiles(call.data.get("profiles"))
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        cur_map = {p["profile_name"]: p for p in db.current_profiles()}
        created: list[str] = []
        updated: list[str] = []
        for p in cleaned:
            cur = cur_map.get(p["name"])
            if cur is None:
                db.set_profile(p["name"], p["height_cm"], p["sex"], p["age"],
                               p["ref_weight"], recalculate=False)
                created.append(p["name"])
                continue
            cur_ref = cur.get("ref_weight")
            cur_ref = None if cur_ref is None else float(cur_ref)
            changed = (
                float(cur["height_cm"]) != p["height_cm"]
                or cur["sex"] != p["sex"]
                or int(cur["age"]) != p["age"]
                or cur_ref != p["ref_weight"]
            )
            if changed:
                db.set_profile(p["name"], p["height_cm"], p["sex"], p["age"],
                               p["ref_weight"], recalculate=False)
                updated.append(p["name"])

        new_names = {p["name"] for p in cleaned}
        removed = [n for n in cur_map if n not in new_names]
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_PROFILES: cleaned}
        )
        return {"ok": True, "profiles": cleaned,
                "created": created, "updated": updated, "removed": removed}

    hass.services.async_register(
        DOMAIN, SVC_GET_LATEST, get_latest, supports_response=SupportsResponse.ONLY)
    hass.services.async_register(
        DOMAIN, SVC_GET_HISTORY, get_history,
        schema=vol.Schema({
            vol.Optional("person"): cv.string,
            vol.Optional("days", default=30): vol.Coerce(int),
            vol.Optional("include_ignored", default=False): cv.boolean,
        }),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SVC_GET_DATA, get_data,
        schema=vol.Schema({vol.Optional("days", default=30): vol.Coerce(int)}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SVC_REASSIGN, reassign,
        schema=vol.Schema({
            vol.Required("person"): cv.string,
            vol.Optional("meas_id"): cv.string,
        }),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SVC_IGNORE, ignore,
        schema=vol.Schema({vol.Optional("meas_id"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SVC_DELETE, delete,
        schema=vol.Schema({vol.Optional("meas_id"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SVC_UNDO, undo,
        schema=vol.Schema({vol.Optional("meas_id"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SVC_SET_PROFILE, set_profile,
        schema=vol.Schema({
            vol.Required("person"): cv.string,
            vol.Required("height_cm"): vol.Coerce(float),
            vol.Optional("sex", default="male"): cv.string,
            vol.Optional("age", default=30): vol.Coerce(int),
            vol.Optional("ref_weight"): vol.Coerce(float),
            vol.Optional("valid_from"): cv.string,
            vol.Optional("recalculate", default=False): cv.boolean,
        }),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SVC_EDIT_PROFILE, edit_profile,
        schema=vol.Schema({
            vol.Required("seq"): vol.Coerce(int),
            vol.Required("height_cm"): vol.Coerce(float),
            vol.Optional("sex", default="male"): cv.string,
            vol.Optional("age", default=30): vol.Coerce(int),
            vol.Optional("ref_weight"): vol.Coerce(float),
            vol.Optional("recalculate", default=True): cv.boolean,
        }),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SVC_GET_PROFILE_HISTORY, get_profile_history,
        schema=vol.Schema({vol.Optional("person"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SVC_SAVE_PROFILES, save_profiles,
        schema=vol.Schema({vol.Required("profiles"): list}),
        supports_response=SupportsResponse.ONLY,
    )

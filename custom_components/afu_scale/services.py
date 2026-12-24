"""AFU 体脂秤对外服务：查询测量/历史/档案、改归属、忽略、撤销、档案订正。"""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN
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


def _coord(hass: HomeAssistant):
    for c in hass.data.get(DOMAIN, {}).values():
        if getattr(c, "db", None) is not None:
            return c
    return None


def _db(hass: HomeAssistant) -> ScaleDB | None:
    coord = _coord(hass)
    return getattr(coord, "db", None) if coord is not None else None


def _resolve_meas_id(db: ScaleDB, meas_id: str | None) -> str | None:
    if meas_id:
        return meas_id
    latest = db.latest_measurement()
    return latest["id"] if latest else None


async def async_register_services(hass: HomeAssistant) -> None:
    """注册 afu_scale.* 服务（幂等）。"""
    if hass.services.has_service(DOMAIN, SVC_GET_LATEST):
        return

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
        return {
            "persons": [p["profile_name"] for p in db.current_profiles()],
            "current_profiles": db.current_profiles(),
            "history": db.all_history(days),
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

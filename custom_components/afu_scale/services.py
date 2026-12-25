"""AFU 体脂秤对外服务：查询测量/历史/档案、改归属、忽略、撤销、档案订正。"""
from __future__ import annotations

import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv

from . import wecom_biz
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
SVC_HANDLE_WECOM_COMMAND = "handle_wecom_command"
SVC_PUSH_LATEST = "push_latest"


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


def _wecom_bindings(db: ScaleDB | None) -> dict[str, str]:
    """读取本库企微绑定（uid→成员名）。"""
    return db.get_bindings() if db else {}


async def async_build_page_data(hass: HomeAssistant, db: ScaleDB, days: int = 30) -> dict[str, Any]:
    """组装曲线页所需数据：成员档案（含 HA 绑定）、历史、HA 账户列表、企微绑定。"""
    days = max(1, min(int(days), 365))
    opts = _option_profiles(hass)
    if opts:
        current = [
            {
                "profile_name": p.get("name"),
                "height_cm": p.get("height_cm"),
                "sex": p.get("sex"),
                "age": p.get("age"),
                "ref_weight": p.get("ref_weight"),
                "ha_user_id": p.get("ha_user_id"),
            }
            for p in opts
        ]
    else:
        current = [
            {**p, "ha_user_id": p.get("ha_user_id")}
            for p in db.current_profiles()
        ]
    names = [p["profile_name"] for p in current]
    all_hist = db.all_history(days)
    ha_users: list[dict[str, str]] = []
    try:
        for u in await hass.auth.async_get_users():
            if getattr(u, "is_active", True):
                ha_users.append({"id": u.id, "name": u.name or u.id})
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("读取 HA 账户列表失败: %s", err)
    return {
        "persons": names,
        "current_profiles": current,
        "history": {n: all_hist.get(n, []) for n in names},
        "latest": db.latest_measurement(),
        "ha_users": ha_users,
        "wecom_bindings": _wecom_bindings(db),
    }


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
            return {"persons": [], "current_profiles": [], "history": {}, "latest": None,
                    "ha_users": [], "wecom_bindings": {}}
        return await async_build_page_data(hass, db, int(call.data.get("days", 30)))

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
        """保存成员主档（页面配置用）：同步集成选项、库内档案区间与账户绑定。"""
        db = _db(hass)
        entry = _entry(hass)
        if not db or entry is None:
            return {"ok": False, "error": "集成尚未初始化"}
        raw = call.data.get("profiles")
        try:
            cleaned = validate_profiles(raw)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        # HA 账户绑定校验：必须存在且一个账户只绑定一位成员
        try:
            users = {u.id: (u.name or u.id) for u in await hass.auth.async_get_users()}
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("读取 HA 账户列表失败: %s", err)
            users = {}
        seen_ha: dict[str, str] = {}
        for p in cleaned:
            uid = p.get("ha_user_id")
            if not uid:
                continue
            if users and uid not in users:
                return {"ok": False, "error": f"{p['name']}: HA 账户不存在或已失效"}
            if uid in seen_ha:
                nm = users.get(uid, uid)
                return {"ok": False, "error": f"HA 账户 {nm} 不能同时绑定多个成员（{seen_ha[uid]} 与 {p['name']}）"}
            seen_ha[uid] = p["name"]

        # 企业微信账户绑定：整理 uid→成员，写入本库（不再依赖 wecom_bridge）
        wecom_map: dict[str, str] = {}
        wecom_by_name: dict[str, list[str]] = {}
        for raw_item, p in zip(raw, cleaned):
            wc = raw_item.get("wecom_users") if isinstance(raw_item, dict) else None
            if isinstance(wc, str):
                wc = re.split(r"[,，\s]+", wc)
            elif not isinstance(wc, list):
                wc = []
            uids: list[str] = []
            for item in wc:
                uid = str(item).strip()
                if not uid or uid in uids:
                    continue
                if uid in wecom_map and wecom_map[uid] != p["name"]:
                    return {"ok": False, "error": f"企业微信账户 {uid} 不能同时绑定多个成员（{wecom_map[uid]} 与 {p['name']}）"}
                wecom_map[uid] = p["name"]
                uids.append(uid)
            wecom_by_name[p["name"]] = uids

        db.set_bindings(wecom_map, [p["name"] for p in cleaned])
        wecom_synced = True
        wecom_error: str | None = None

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
        resp_profiles = [{**p, "wecom_users": wecom_by_name.get(p["name"], [])} for p in cleaned]
        return {"ok": True, "profiles": resp_profiles,
                "created": created, "updated": updated, "removed": removed,
                "wecom_synced": wecom_synced, "wecom_error": wecom_error,
                "wecom_bindings": wecom_map}

    async def handle_wecom_command(call: ServiceCall) -> dict[str, Any]:
        """wecom_bridge 入站被动回复契约：处理体脂秤文本指令，返回 reply。"""
        db = _db(hass)
        if not db:
            return {"reply": ""}
        reply = await wecom_biz.handle_command(
            hass, db, call.data.get("content", ""), call.data.get("from_user", ""))
        return {"reply": reply}

    async def push_latest(call: ServiceCall) -> dict[str, Any]:
        """手动补发最近一次测量（默认按绑定推送）。"""
        db = _db(hass)
        if not db:
            return {"ok": False, "error": "db not ready"}
        pusher = wecom_biz.WeComPush(hass, db)
        return await pusher.async_push_latest(
            person=call.data.get("person"), to_user=call.data.get("to_user"))

    hass.services.async_register(
        DOMAIN, SVC_HANDLE_WECOM_COMMAND, handle_wecom_command,
        schema=vol.Schema({
            vol.Required("content"): cv.string,
            vol.Optional("from_user", default=""): cv.string,
        }),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SVC_PUSH_LATEST, push_latest,
        schema=vol.Schema({
            vol.Optional("person"): cv.string,
            vol.Optional("to_user"): cv.string,
        }),
        supports_response=SupportsResponse.ONLY,
    )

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

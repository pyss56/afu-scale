"""AFU 体脂秤 BLE 连接协调器。

负责：
  - 通过 HA 蓝牙集成（含 ESP32 蓝牙代理）获取可连接设备
  - 主动连接体脂秤，订阅 0xFFB2 通知
  - 解析 0xAC 报文（体重/稳定/阻抗），按档案计算 BIA 指标
  - 多用户：手动选择称重人，或按参考体重自动匹配；每人一套实体
  - 连接断开后自动重连

"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import TYPE_CHECKING

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection

from homeassistant.components import bluetooth
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import (
    AUTO_MATCH_TOLERANCE_KG,
    AUTO_USER_LABEL,
    CONNECT_ATTEMPTS,
    CONNECT_TIMEOUT,
    DOMAIN,
    HANDSHAKE,
    MEASURE_MODE,
    NOTIFY_CHAR_UUID,
    PACKET_MAGIC,
    RECONNECT_DELAY,
    SERVICE_UUID,
    STABLE_FLAG,
    UNKNOWN_USER_LABEL,
    WRITE_CHAR_UUID,
)
from .db import ScaleDB, compute_bia

if TYPE_CHECKING:
    from .sensor import AfuSensor

_LOGGER = logging.getLogger(__name__)


def _make_slug(name: str, used: set[str]) -> str:
    """生成稳定且唯一的档案标识（英文名直接用，中文名回退 userN）。"""
    base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "user"
    slug = base
    n = 2
    while slug in used:
        slug = f"{base}_{n}"
        n += 1
    used.add(slug)
    return slug


def normalize_profiles(raw_profiles, fallback: dict | None = None) -> list[dict]:
    """把配置里的 profiles 列表规范化；为空时回退到单档案（旧版配置）。"""
    profiles: list[dict] = []
    used: set[str] = set()
    for item in raw_profiles or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        try:
            height_cm = float(item.get("height_cm"))
            age = int(item.get("age"))
        except (TypeError, ValueError):
            continue
        if not (50 <= height_cm <= 250 and 1 <= age <= 120):
            continue
        sex = str(item.get("sex") or "male").lower()
        if sex not in ("male", "female"):
            sex = "male"
        ref_weight = None
        raw_ref = item.get("ref_weight")
        if raw_ref not in (None, ""):
            try:
                ref_weight = float(raw_ref)
            except (TypeError, ValueError):
                ref_weight = None
            if ref_weight is not None and not (2 <= ref_weight <= 300):
                ref_weight = None
        profiles.append(
            {
                "name": name,
                "slug": _make_slug(name, used),
                "height_cm": height_cm,
                "sex": sex,
                "age": age,
                "ref_weight": ref_weight,
            }
        )
    if not profiles:
        fallback = fallback or {}
        profiles.append(
            {
                "name": "默认",
                "slug": "default",
                "height_cm": float(fallback.get("height_cm", 175)),
                "sex": str(fallback.get("sex", "male")).lower(),
                "age": int(fallback.get("age", 29)),
                "ref_weight": None,
            }
        )
    return profiles


def parse_packet(data: bytes):
    """解析 0xAC 体重报文，返回 (weight_kg, is_stable, impedance, battery, charging) 或 None。

      逆向自官方 App（com.afu.afudevicemanager / aijk_hardware_sdk）：
      原始 20 字节报文 = IC V27 分帧（[18] 报文类型、[19] 校验和），实测示例：
        ac 29 80 68 f4 56 02 00 05 40 00 64 00 00 00 00 00 29 d5 1b
      [0]  0xAC 魔数
      [1]  device_type
      [2]  状态字节：bit7=1（0x80）表示读数已锁定/稳定，否则为称重中的瞬时抖动值
      [3]  体重高位 (-0x68 偏移，0x68 为状态位)
      [4:6] 体重中低位
      [6]  模式字节（0x02=测量/锁定模式，整个称重过程不变）
      [7]  mode==1 时的电量字节（bit7=充电中，低 7 位=电量%）
      [8:10] 阻抗 (Big Endian)
      [11] mode==2 时的电量字节（4 字节 support_funs 之后，bit7=充电中，低 7 位=电量%）
    """
    if len(data) < 10 or data[0] != PACKET_MAGIC:
        return None
    raw_weight = (data[3] - 0x68) * 65536 + data[4] * 256 + data[5]
    if raw_weight < 0:
        return None
    weight_kg = raw_weight / 1000.0
    is_stable = bool(data[2] & STABLE_FLAG)
    impedance = (data[8] << 8) | data[9]
    # 过滤无效读数：体重<=0（称重结束）或阻抗过低（人已离开）
    if weight_kg <= 0.0 or impedance < 500.0:
        return None
    battery = None
    charging = False
    # 电量位置取决于 mode 字节：1 在 data[7]，2 在 data[11]
    idx = 11 if data[6] == MEASURE_MODE else 7
    if len(data) > idx:
        raw = data[idx] & 0xFF
        level = raw & 0x7F
        # 0x7F/0xFF 为"未知/无电量数据"，超过 100 的取值同样无效
        if 0 < level <= 100:
            battery = level
            charging = bool(raw & 0x80)
    return weight_kg, is_stable, impedance, battery, charging


class AfuScaleCoordinator:
    """管理与体脂秤的 BLE 连接并分发测量数据。"""

    def __init__(self, hass: HomeAssistant, address: str, height_cm: float,
                 sex: str, age: int, profiles: list[dict] | None = None,
                 db: ScaleDB | None = None) -> None:
        self.hass = hass
        self.address = address
        self.db = db
        self.profiles = normalize_profiles(
            profiles,
            {"height_cm": height_cm, "sex": sex, "age": age},
        )
        self.primary_profile = self.profiles[0]
        # 兼容旧字段
        self.height_cm = self.primary_profile["height_cm"]
        self.male = self.primary_profile["sex"] == "male"
        self.age = self.primary_profile["age"]

        self._client: BleakClient | None = None
        self._connect_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._shutdown = False
        # 连接开关：False 时断开连接并停止重连，把秤释放给阿福 App
        self.enabled = True
        self.enabled_entity = None
        self.entities: dict[str, AfuSensor] = {}

        # 多用户：手动选择的档案 slug（None 表示自动识别）
        self.selected_slug: str | None = None
        # 本次称重会话已归属的档案（None 表示未识别）
        self._session_resolved = False
        self._session_user: dict | None = None
        self._session_manual = False
        self.last_user_label: str | None = None
        self.user_entities: dict[str, dict[str, AfuSensor]] = {}
        self.user_timestamp_entities: dict[str, AfuSensor] = {}
        self.last_user_entity = None
        self.user_select_entity = None

        # 测量中状态：收到有效数据包置 True，无数据超时后置 False
        self.measuring = False
        self._last_data_at: float = 0.0
        self._idle_handle: asyncio.TimerHandle | None = None
        self.measuring_entity = None
        self.charging_entity = None
        self.raw_data_entity = None

    # ------------------------------------------------------------------ 多用户
    def profile_by_slug(self, slug: str | None) -> dict | None:
        for p in self.profiles:
            if p["slug"] == slug:
                return p
        return None

    def profile_by_name(self, name: str | None) -> dict | None:
        for p in self.profiles:
            if p["name"] == name:
                return p
        return None

    def match_profile(self, weight_kg: float) -> dict | None:
        """按参考体重自动匹配档案：容差内取差值最小者，无候选返回 None。"""
        best: dict | None = None
        best_diff: float | None = None
        for p in self.profiles:
            ref = p.get("ref_weight")
            if ref is None:
                continue
            diff = abs(weight_kg - ref)
            if diff <= AUTO_MATCH_TOLERANCE_KG and (best_diff is None or diff < best_diff):
                best, best_diff = p, diff
        return best

    @callback
    def set_selected_user(self, label: str | None) -> None:
        """设置称重人：传档案名或 None/自动识别 表示自动匹配。"""
        if not label or label == AUTO_USER_LABEL:
            self.selected_slug = None
        else:
            prof = self.profile_by_name(label)
            self.selected_slug = prof["slug"] if prof else None
        if self.user_select_entity is not None:
            self.user_select_entity.async_update_state(self.selected_label())

    def selected_label(self) -> str:
        prof = self.profile_by_slug(self.selected_slug)
        return prof["name"] if prof else AUTO_USER_LABEL

    def register_user_entity(self, slug: str, key: str, entity: AfuSensor) -> None:
        self.user_entities.setdefault(slug, {})[key] = entity

    # ------------------------------------------------------------------ 状态
    def _set_measuring(self, value: bool) -> None:
        if self.measuring == value:
            return
        self.measuring = value
        if self.measuring_entity is not None:
            self.measuring_entity.async_update_state(value)

    def _set_charging(self, value: bool) -> None:
        if self.charging_entity is not None:
            self.charging_entity.async_update_state(value)

    @callback
    def register_entity(self, key: str, entity: AfuSensor) -> None:
        self.entities[key] = entity

    @callback
    def async_refresh_from_db(self) -> None:
        """改归 / 删除后，把全局实时实体同步为库中最新一条测量快照。"""
        if self.db is None:
            return
        latest = self.db.latest_measurement()
        if not latest:
            # 库里已无记录（删光了）：把实时实体清空，避免继续显示已删数据
            for key in ("weight", "impedance", "bmi", "body_fat", "water",
                        "muscle", "protein", "bone"):
                entity = self.entities.get(key)
                if entity is not None:
                    entity.async_update_state(None)
            ts_entity = self.entities.get("timestamp")
            if ts_entity is not None:
                ts_entity.async_update_state(None)
            self.last_user_label = UNKNOWN_USER_LABEL
            if self.last_user_entity is not None:
                self.last_user_entity.async_update_state(UNKNOWN_USER_LABEL)
            return
        values = {
            "weight": latest.get("weight"),
            "impedance": latest.get("impedance"),
            "bmi": latest.get("bmi"),
            "body_fat": latest.get("body_fat"),
            "water": latest.get("water"),
            "muscle": latest.get("muscle"),
            "protein": latest.get("protein"),
            "bone": latest.get("bone"),
            "battery": latest.get("battery"),
        }
        for key, entity in self.entities.items():
            if key in values and values[key] is not None:
                entity.async_update_state(values[key])
        ts_entity = self.entities.get("timestamp")
        if ts_entity is not None and latest.get("ts"):
            parsed = dt_util.parse_datetime(str(latest["ts"]))
            if parsed is not None:
                ts_entity.async_update_state(parsed)
        label = latest.get("person") or UNKNOWN_USER_LABEL
        self.last_user_label = label
        if self.last_user_entity is not None:
            self.last_user_entity.async_update_state(label)

    def _set_enabled_state(self, value: bool) -> None:
        if self.enabled_entity is not None:
            self.enabled_entity.async_update_state(value)

    async def async_set_enabled(self, enabled: bool) -> None:
        """打开/关闭蓝牙连接。

        关闭时立即取消重连任务并断开 GATT 连接，把秤释放给阿福 App；
        打开时恢复重连循环。
        """
        if enabled == self.enabled:
            self._set_enabled_state(enabled)
            return
        self.enabled = enabled
        if enabled:
            self._shutdown = False
            if self._task is None or self._task.done():
                self._task = asyncio.create_task(self._run())
        else:
            self._shutdown = True
            task = self._task
            self._task = None
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            if self._client is not None:
                try:
                    await self._client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                self._client = None
            if self._idle_handle is not None:
                self._idle_handle.cancel()
                self._idle_handle = None
            self._set_measuring(False)
        self._set_enabled_state(enabled)

    def start(self) -> None:
        if not self.enabled:
            return
        self._shutdown = False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._shutdown = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._client:
            try:
                await self._client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self._client = None
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    async def _run(self) -> None:
        while not self._shutdown and self.enabled:
            try:
                await self._connect_and_listen()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("AFU Scale 连接异常: %s", exc)
            if self._shutdown:
                break
            await asyncio.sleep(RECONNECT_DELAY)

    async def _connect_and_listen(self) -> None:
        async with self._connect_lock:
            device = bluetooth.async_ble_device_from_address(
                self.hass, self.address, connectable=True
            )
            if device is None:
                _LOGGER.debug("AFU Scale: 设备未在蓝牙集成中出现，等待重试")
                return
            try:
                client = await establish_connection(
                    BleakClient,
                    device,
                    self.address,
                    timeout=CONNECT_TIMEOUT,
                    max_attempts=CONNECT_ATTEMPTS,
                )
            except BleakError as exc:
                _LOGGER.warning("AFU Scale: 连接失败 %s: %s", self.address, exc)
                return
            self._client = client
            _LOGGER.info("AFU Scale: 已连接 %s", self.address)

        try:
            await self._subscribe(client)
            # 保持连接；断开会话自然结束，回到重连循环
            while client.is_connected and not self._shutdown and self.enabled:
                await asyncio.sleep(5)
        finally:
            self._client = None
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    async def _subscribe(self, client: BleakClient) -> None:
        # 发送握手包（写 0xFFB1，无响应写），触发完整数据推送
        try:
            await client.write_gatt_char(WRITE_CHAR_UUID, HANDSHAKE, response=False)
            _LOGGER.debug("AFU Scale: 已发送握手包")
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("AFU Scale: 握手包发送失败（忽略）: %s", exc)

        await client.start_notify(NOTIFY_CHAR_UUID, self._on_notify)
        _LOGGER.debug("AFU Scale: 已订阅 0xFFB2 通知")

    def _resolve_session_user(self, weight_kg: float) -> dict | None:
        """为本次称重会话确定归属档案（一次会话只判定一次）。"""
        if self._session_resolved:
            return self._session_user
        self._session_resolved = True
        if self.selected_slug:
            prof = self.profile_by_slug(self.selected_slug)
            self._session_user = prof
            self._session_manual = prof is not None
            if prof is not None:
                # 手动选择只对本次称重生效，完成后回到自动识别
                self.selected_slug = None
                if self.user_select_entity is not None:
                    self.user_select_entity.async_update_state(AUTO_USER_LABEL)
        else:
            self._session_user = self.match_profile(weight_kg)
            self._session_manual = False
        return self._session_user

    def _on_notify(self, _characteristic, data: bytes) -> None:
        """bleak 通知回调（在事件循环中调用）。"""
        if self.raw_data_entity is not None:
            self.raw_data_entity.async_update_state(data.hex(" "))
        # 测量结束帧（data[2]=0x02 且 mode=0）：结束本次会话，允许紧接着再称一次
        if (len(data) >= 7 and data[0] == PACKET_MAGIC
                and data[2] == MEASURE_MODE and data[6] == 0):
            self._session_resolved = False
            self._session_user = None
            self._session_manual = False
            return
        parsed = parse_packet(bytes(data))
        if parsed is None:
            return
        weight_kg, is_stable, impedance, battery, charging = parsed
        _LOGGER.debug(
            "AFU Scale: %.2fkg stable=%s impedance=%.0fΩ battery=%s",
            weight_kg, is_stable, impedance, battery,
        )
        self._set_measuring(True)
        self._last_data_at = time.monotonic()
        if self._idle_handle is not None:
            self._idle_handle.cancel()
        self._idle_handle = self.hass.loop.call_later(15, self._idle_timeout)

        now = dt_util.utcnow()
        meas_id = now.isoformat()
        values = compute_bia(self.primary_profile, weight_kg, impedance)
        values["weight"] = weight_kg
        values["stable"] = 1.0 if is_stable else 0.0
        values["impedance"] = impedance
        if battery is not None:
            values["battery"] = battery
            self._set_charging(charging)
        for key, entity in self.entities.items():
            if key in values:
                entity.async_update_state(values[key])

        # 稳定读数时定归属，一次称重会话只写一条独立库测量快照（含当时档案与 BIA）
        if is_stable:
            first_of_session = not self._session_resolved
            user = self._resolve_session_user(weight_kg)
            person = user["name"] if user is not None else None
            if first_of_session:
                if self.db is not None:
                    self.db.add_measurement(meas_id, meas_id, weight_kg, impedance, battery, person)
                # 最近测量时间实体仅在写库时更新，作为下游推送的精准触发信号
                ts_entity = self.entities.get("timestamp")
                if ts_entity is not None:
                    ts_entity.async_update_state(now)
                label = person or UNKNOWN_USER_LABEL
                self.last_user_label = label
                if self.last_user_entity is not None:
                    self.last_user_entity.async_update_state(label)

    def _idle_timeout(self) -> None:
        """连续 15 秒无新数据时，把"测量中"置 False 并结束本次会话归属。"""
        self._idle_handle = None
        if time.monotonic() - self._last_data_at >= 15:
            self._set_measuring(False)
            self._session_resolved = False
            self._session_user = None
            self._session_manual = False

    def _compute_bia(self, profile: dict, weight_kg: float, impedance: float) -> dict[str, float]:
        """BIA 身体指标计算（按档案的身高/性别/年龄）。"""
        height_cm = profile.get("height_cm") or 0
        if height_cm <= 0:
            return {}
        male = profile.get("sex") == "male"
        age = profile.get("age") or 30
        height_m = height_cm / 100.0
        bmi = weight_kg / (height_m * height_m)

        if impedance > 0:
            if male:
                fat = 0.18 * bmi + 0.012 * age + 0.018 * impedance - 3.2
            else:
                fat = 0.26 * bmi + 0.011 * age + 0.020 * impedance - 2.5
        else:
            sex_offset = -10.8 if male else 0.0
            fat = 1.20 * bmi + 0.23 * age + sex_offset - 5.4
        fat = max(5.0, min(55.0, fat))

        water = max(35.0, min(75.0, 69.7 - fat * 0.55))
        bone = max(1.5, min(5.5, weight_kg * (0.047 if male else 0.040)))
        protein = max(10.0, min(24.0, 16.0 + (water - 50.0) * 0.12))
        muscle = max(0.0, weight_kg * (1.0 - fat / 100.0) - bone)

        return {
            "bmi": bmi,
            "body_fat": fat,
            "water": water,
            "muscle": muscle,
            "protein": protein,
            "bone": bone,
        }

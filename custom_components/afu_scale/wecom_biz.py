#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""体脂秤企微业务（领域层，迁入自 ha-wecom）。

- 数据真值全部在 afu_scale.db（wecom_meta 存 bindings/persons/objections/last_pushed_id）；
- 趋势图 PNG 写入私有目录 /config/bodyfat_charts（不在 /config/www），
  通过 layout_companion.sign_media 签发 HMAC 短链，企微图文卡片使用签名 URL；
- 出站经 layout_companion.wecom_card 统一编排，由 wecom_bridge 服务发送，
  不持有企微凭据、不依赖 WeCom SDK；
- 入站指令由 wecom_bridge 的 wecom_bridge_message 事件驱动，被动回复经
  wecom_bridge 的 inbound handler 契约返回。
"""
from __future__ import annotations

import glob
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone

from homeassistant.core import HomeAssistant

from . import chart
from .db import ScaleDB

_LOGGER = logging.getLogger(__name__)

TZ = timezone(timedelta(hours=8))
WECOM_DOMAIN = "wecom_bridge"
EID_MEASURE_TIME = "sensor.afu_ti_zhi_cheng_afu_ti_zhi_cheng_zui_jin_ce_liang_shi_jian"


def help_text(persons):
    """体脂秤帮助（独立消息，只含称重相关指令）。"""
    names = " / ".join(persons) if persons else "（未配置称重人）"
    return (
        "⚖️ 体脂秤帮助\n"
        f"• 绑定 {names} —— 绑定你的企微账号到称重人\n"
        "• 解绑 —— 解除绑定\n"
        "• 改归 XXX —— 最近一条测量归属有误，更正为 XXX\n"
        "• 忽略 —— 最近一条测量不计入统计\n"
        "• 删除 —— 删除最近一条测量（含体脂率等指标，不可撤销）\n"
        "• 撤销 —— 撤销最近一次改归/忽略\n"
        "• 状态 —— 查看绑定与最近一次测量\n"
        "• 体脂秤设置 —— 查看体脂秤推送开关与已授权成员\n"
        "• 关闭体脂秤推送 / 开启体脂秤推送\n"
        "• 不接收 成员名 / 接收 成员名 —— 按成员开关\n"
        "• 授权 —— 查看管理员授权范围\n"
        "其他：发「摄像头帮助」「通用帮助」"
    )


def help_index() -> str:
    """「帮助」目录（短消息，分项帮助拆成独立消息）。"""
    return (
        "💬 帮助目录\n"
        "• 体脂秤帮助 —— 称重绑定、记录操作、体脂秤推送设置\n"
        "• 摄像头帮助 —— 摄像头订阅、消息类型、摄像头推送设置\n"
        "• 通用帮助 —— 免打扰、补推、拉取等通用设置\n"
        "• 设置 —— 查看消息设置概览"
    )

def _fmt_time(iso_str):
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00")).astimezone(TZ)
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:  # noqa: BLE001
        return str(iso_str)


def _series(history, key):
    out = []
    for ts, val in history.get(key, []):
        try:
            out.append((datetime.fromisoformat(ts), float(val)))
        except Exception:  # noqa: BLE001
            continue
    out.sort(key=lambda x: x[0])
    return out


def _delta(vals):
    if len(vals) < 2:
        return ""
    d = vals[-1] - vals[-2]
    if abs(d) < 0.005:
        return "持平"
    return f"{'↑' if d > 0 else '↓'} {abs(d):.2f} 较上次"


def _range_pair(series, cutoff30, cutoff365):
    def _fmt(vals):
        if not vals:
            return "—"
        return f"{min(vals):.2f}~{max(vals):.2f}"
    v30 = [v for dt, v in series if dt >= cutoff30]
    v365 = [v for dt, v in series if dt >= cutoff365]
    return _fmt(v30), _fmt(v365)


def _parse_local(iso):
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone(TZ).replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        return None


def _series_dt(history, key):
    out = []
    for ts, val in (history or {}).get(key, []):
        try:
            out.append((datetime.fromisoformat(str(ts)), float(val)))
        except Exception:  # noqa: BLE001
            continue
    out.sort(key=lambda x: x[0])
    return out


def _delta_str(cv, pv):
    if pv is None:
        return ""
    dv = cv - pv
    if abs(dv) < 0.005:
        return "持平"
    return f"{'↑' if dv > 0 else '↓'}{abs(dv):.2f}"


def _range_str(series, cur_dt, days, label, cv, unit):
    cut = cur_dt - timedelta(days=days)
    vals = [v for dt, v in series if dt >= cut]
    if not vals:
        return f"{label} —"
    lo, hi = min(vals), max(vals)
    mark = "↓" if cv < lo else ("↑" if cv > hi else "")
    if abs(hi - lo) < 0.005:
        return f"{label} {lo:.2f}{unit}{mark}"
    return f"{label} {lo:.2f}~{hi:.2f}{unit}{mark}"


def build_news_articles(m, history, history_long=None, image_url=None):
    person = m.get("person") or "未识别"
    cur_dt = _parse_local(m.get("ts")) or _parse_local(m.get("id"))
    if cur_dt is None:
        cur_dt = datetime.now(TZ).replace(tzinfo=None)
    long_h = history_long or history or {}
    series = {
        "weight": [p for p in _series_dt(long_h, "weight") if p[0] < cur_dt],
        "bmi": [p for p in _series_dt(long_h, "bmi") if p[0] < cur_dt],
        "body_fat": [p for p in _series_dt(long_h, "body_fat") if p[0] < cur_dt],
    }
    articles = []
    wv = None
    try:
        if m.get("weight") is not None:
            wv = float(m["weight"])
    except (TypeError, ValueError):
        wv = None
    if image_url and wv is not None:
        delta_w = _delta_str(wv, series["weight"][-1][1] if series["weight"] else None)
        if delta_w == "持平":
            delta_w = " 持平"
        main_title = f"{person}　{cur_dt.strftime('%m-%d %H:%M')} · {wv:.2f}kg{delta_w}"
        articles.append({"title": main_title, "url": image_url, "picurl": image_url})
    for label, metric, unit in [("体重", "weight", "kg"), ("BMI", "bmi", ""), ("体脂率", "body_fat", "%")]:
        raw = m.get(metric)
        if raw is None:
            continue
        try:
            cv = float(raw)
        except (TypeError, ValueError):
            continue
        s = series[metric]
        prev = s[-1][1] if s else None
        delta = _delta_str(cv, prev)
        if delta:
            delta_txt = "持平" if delta == "持平" else f" {delta}"
            head = f"{label} {cv:.2f}{unit}（较上次{delta_txt}）"
        else:
            head = f"{label} {cv:.2f}{unit}"
        line = (f"{_range_str(s, cur_dt, 30, '30天', cv, unit)}"
                f"　{_range_str(s, cur_dt, 365, '365天', cv, unit)}")
        articles.append({"title": f"{head}\n{line}", "description": line})
    return articles


def format_push(m, history, history_long=None):
    w = _series(history, "weight")
    f = _series(history, "body_fat")
    wvals = [v for _, v in w]
    fvals = [v for _, v in f]
    ts = _fmt_time(m.get('id'))
    if len(ts) >= 16:
        ts = ts[5:]
    lines = [f"⚖️ 体脂秤 · {m.get('person') or '未识别'}　{ts}"]
    parts = []
    if m.get("weight") is not None:
        d = _delta(wvals)
        parts.append(f"体重 {m['weight']:.2f} kg" + (f"（{d}）" if d else ""))
    if m.get("body_fat") is not None:
        d = _delta(fvals)
        parts.append(f"体脂率 {m['body_fat']:.2f}%" + (f"（{d}）" if d else ""))
    if parts:
        lines.append("　".join(parts))
    extras = []
    for key, label, unit in [("bmi", "BMI", ""), ("water", "水分", "%"), ("muscle", "肌肉", " kg")]:
        if m.get(key) is not None:
            try:
                extras.append(f"{label} {float(m[key]):.2f}{unit}")
            except (TypeError, ValueError):
                extras.append(f"{label} {m[key]}{unit}")
    if extras:
        lines.append(" · ".join(extras))
    wl = _series(history_long, "weight") if history_long else w
    fl = _series(history_long, "body_fat") if history_long else f
    all_dt = [dt for dt, _ in wl + fl]
    if all_dt:
        anchor = max(all_dt)
        c30 = anchor - timedelta(days=30)
        c365 = anchor - timedelta(days=365)
        w30, w365 = _range_pair(wl, c30, c365)
        f30, f365 = _range_pair(fl, c30, c365)
        rng = []
        if wl:
            rng.append(f"体重 {w30} / {w365} kg")
        if fl:
            rng.append(f"体脂 {f30} / {f365}%")
        if rng:
            lines.append("30/365天区间 " + " · ".join(rng))
    lines.append("归属有误回复「改归 XXX」或「忽略」")
    return "\n".join(lines)


def person_history(db: ScaleDB, person: str, days: int = 30) -> dict:
    """直接从 afu_scale.db 取某人近 days 天体重/体脂率/BMI 快照序列。"""
    if not person:
        return {"weight": [], "body_fat": [], "bmi": []}
    rows = db.history(person, days)
    weight, body_fat, bmi = [], [], []
    for m in rows:
        ts = m.get("ts")
        if not ts:
            continue
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(TZ)
            tstr = dt.strftime("%Y-%m-%d %H:%M:%S.%f")
        except Exception:  # noqa: BLE001
            continue
        if m.get("weight") is not None:
            weight.append((tstr, round(float(m["weight"]), 2)))
        if m.get("body_fat") is not None:
            body_fat.append((tstr, round(float(m["body_fat"]), 2)))
        if m.get("bmi") is not None:
            bmi.append((tstr, round(float(m["bmi"]), 2)))
    return {"weight": weight, "body_fat": body_fat, "bmi": bmi}


def _match_person(raw, persons):
    for p in persons:
        if raw.lower() == str(p).lower():
            return p
    return None


async def _svc(hass: HomeAssistant, service: str, data: dict | None = None,
               domain: str = "afu_scale") -> dict:
    """调用本集成服务并取返回值（确保 coordinator 实体刷新一致）。"""
    try:
        resp = await hass.services.async_call(
            domain, service, data or {}, blocking=True, return_response=True
        )
        return resp or {}
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("调用 %s.%s 失败: %s", domain, service, err)
        return {}


async def handle_command(hass: HomeAssistant, db: ScaleDB, content, uid) -> str:
    """处理入站文本指令，返回回复文本（空串表示不处理，交给自动化）。"""
    persons = db.get_persons() or [p["profile_name"] for p in db.current_profiles()]
    text = (content or "").strip()
    if not text:
        return ""

    m = re.fullmatch(r"绑定\s*([A-Za-z]+)", text)
    if m:
        person = _match_person(m.group(1), persons)
        if not person:
            return f"❌ 未知称重人，可选：{'/'.join(persons) if persons else '（未配置）'}"
        # 统一订阅中心为主真值；库内绑定保留为兼容镜像/降级
        db.set_binding(uid, person)
        if uid and hass.services.has_service("layout_companion", "subscriptions_bind_member"):
            await _svc(hass, "subscriptions_bind_member", {"uid": uid, "person": person},
                       domain="layout_companion")
        return f"✅ 已绑定：{uid} → {person}，之后 {person} 的测量会推送给你"

    if text in ("解绑", "取消绑定"):
        db.remove_binding(uid)
        if uid and hass.services.has_service("layout_companion", "subscriptions_bind_member"):
            await _svc(hass, "subscriptions_bind_member", {"uid": uid, "person": ""},
                       domain="layout_companion")
        return "✅ 已解除绑定"

    m = re.fullmatch(r"改归\s*([A-Za-z]+)", text)
    if m:
        person = _match_person(m.group(1), persons)
        if not person:
            return f"❌ 未知称重人，可选：{'/'.join(persons) if persons else '（未配置）'}"
        latest = db.latest_measurement()
        if not latest or not latest.get("id"):
            return "⚠️ 暂无可更正的测量记录"
        res = await _svc(hass, "reassign", {"meas_id": latest["id"], "person": person})
        if not res.get("ok"):
            return "⚠️ 改归失败，请稍后重试"
        db.add_objection(latest["id"], uid, "改归", f"{latest.get('person')} → {person}")
        return (f"✅ 已更正：{latest.get('weight')}kg 那次测量归 {person}"
                "（已重算该次指标与归属，回复「撤销」可回退）")

    if text in ("忽略", "不计入"):
        latest = db.latest_measurement()
        if not latest or not latest.get("id"):
            return "⚠️ 暂无可忽略的测量记录"
        if latest.get("status") == "ignored":
            return "ℹ️ 最近一次测量已标记为忽略"
        res = await _svc(hass, "ignore", {"meas_id": latest["id"]})
        if not res.get("ok"):
            return "⚠️ 忽略失败，请稍后重试"
        db.add_objection(latest["id"], uid, "忽略",
                         f"原归属 {latest.get('person')}, {latest.get('weight')}kg")
        return f"✅ 已忽略最近一次测量（{latest.get('weight')}kg，原归属 {latest.get('person')}）"

    if text in ("删除", "删除记录"):
        latest = db.latest_measurement()
        if not latest or not latest.get("id"):
            return "⚠️ 暂无可删除的测量记录"
        res = await _svc(hass, "delete", {"meas_id": latest["id"]})
        if not res.get("ok"):
            return "⚠️ 删除失败，请稍后重试"
        db.add_objection(latest["id"], uid, "删除", "删除最近一条测量")
        nxt = db.latest_measurement()
        db.set_last_pushed_id(nxt.get("id") if nxt else None)
        return (f"🗑️ 已删除最近一次测量（{latest.get('weight')}kg，"
                f"原归属 {latest.get('person') or '未识别'}，含体脂率等指标，不可撤销）")

    if text in ("撤销", "撤回", "undo"):
        res = await _svc(hass, "undo")
        if not res.get("ok"):
            return "ℹ️ 暂无可撤销的归属变更"
        row = res.get("measurement") or {}
        return f"✅ 已撤销，最近一次测量恢复为 {row.get('person') or '未识别'} {row.get('weight')}kg"

    if text in ("状态", "查询"):
        binding = db.get_binding(uid)
        if uid and hass.services.has_service("layout_companion", "subscriptions_get"):
            res = await _svc(hass, "subscriptions_get",
                             {"subject_type": "wecom", "subject_id": uid},
                             domain="layout_companion")
            subj = res.get("subject") if isinstance(res, dict) else None
            if isinstance(subj, dict):
                mem = subj.get("members") or {}
                if mem.get("all"):
                    binding = "全部成员"
                elif mem.get("names"):
                    binding = "、".join(str(n) for n in mem.get("names"))
                else:
                    binding = None
        bstr = f"已绑定 {binding}" if binding else "未绑定"
        latest = db.latest_measurement()
        lstr = (f"最近测量：{latest.get('person') or '未识别'} {latest.get('weight')}kg "
                f"体脂 {latest.get('body_fat')}%（{latest.get('status')}）") if latest else "暂无测量记录"
        return f"📋 {bstr}\n{lstr}"

    if text in ("帮助", "?", "？", "help"):
        return help_index()
    if text in ("体脂秤帮助", "称重帮助"):
        return help_text(persons)

    # 摄像头订阅与用户接收偏好指令统一由 layout_companion 订阅/偏好层处理，
    # 避免与体脂秤「绑定 Pavel」语义冲突；wecom_bridge 单一被动回复入口不变。
    if text.startswith((
        "摄像头", "订阅摄像头", "退订摄像头",
        "设置", "我的设置", "消息设置", "推送设置", "接收设置",
        "体脂秤设置", "称重设置", "通用帮助", "消息帮助",
        "授权", "我的授权", "查看授权", "授权查询",
        "免打扰", "关闭免打扰", "取消免打扰", "开启免打扰",
        "补推送", "补推",
        "开启摄像头", "关闭摄像头", "打开摄像头", "停用摄像头",
        "开启体脂秤", "关闭体脂秤", "开启称重", "关闭称重", "停用体脂秤",
        "不接收", "屏蔽", "暂停", "关闭推送",
        "接收", "恢复接收", "开启推送", "加回", "重新接收",
        "拉取", "拉取消息", "查看未读", "未读", "拉取未读",
    )):
        if hass.services.has_service("layout_companion", "wecom_command"):
            res = await _svc(hass, "wecom_command", {"text": text, "uid": uid},
                             domain="layout_companion")
            return str(res.get("reply") or "")
        return "⚠️ 订阅/消息设置服务暂不可用"

    return ""


def _save_chart_png(config_dir: str, person: str | None, png: bytes) -> str:
    """把趋势图写到 /config/bodyfat_charts（私有目录），返回相对文件名。"""
    folder = os.path.join(config_dir, "bodyfat_charts")
    os.makedirs(folder, exist_ok=True)
    safe = "".join(ch for ch in str(person or "unknown") if ch.isalnum() or ch in "-_")[:24] or "unknown"
    name = f"{safe}_{datetime.now(TZ).strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}.png"
    with open(os.path.join(folder, name), "wb") as fp:
        fp.write(png)
    files = sorted(glob.glob(os.path.join(folder, "*.png")), key=os.path.getmtime, reverse=True)
    for old in files[40:]:
        try:
            os.remove(old)
        except OSError:
            pass
    return name


class WeComPush:
    """出站推送编排：监听测量时间变化，生成图文/文案并调用 wecom_bridge 服务发送。"""

    def __init__(self, hass: HomeAssistant, db: ScaleDB):
        self.hass = hass
        self.db = db

    async def _call(self, service: str, data: dict, domain: str = WECOM_DOMAIN):
        if not self.hass.services.has_service(domain, service):
            _LOGGER.warning("%s.%s 服务不可用，跳过", domain, service)
            return None
        try:
            return await self.hass.services.async_call(
                domain, service, data, blocking=True, return_response=True
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("调用 %s.%s 失败: %s", domain, service, err)
            return None

    async def _resolve_targets(self, person):
        """按统一订阅中心解析该成员的企微接收人；不可用时回退库内绑定。"""
        if not person:
            return []
        if self.hass.services.has_service("layout_companion", "subscriptions_resolve"):
            try:
                resp = await self.hass.services.async_call(
                    "layout_companion", "subscriptions_resolve",
                    {"kind": "member", "key": person},
                    blocking=True, return_response=True,
                )
                if isinstance(resp, dict) and isinstance(resp.get("uids"), list):
                    return [str(u) for u in resp["uids"] if str(u).strip()]
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("调用 subscriptions_resolve 失败，回退库内绑定: %s", err)
        bindings = self.db.get_bindings()
        return [uid for uid, p in bindings.items() if p == person]

    async def async_on_state_changed(self, event):
        ev = event.data
        if ev.get("entity_id") != EID_MEASURE_TIME:
            return
        new_state = ev.get("new_state")
        old_state = ev.get("old_state")
        new = getattr(new_state, "state", None)
        old = getattr(old_state, "state", None)
        if not new or new == old:
            return
        import asyncio
        await asyncio.sleep(0.6)
        m = self.db.latest_measurement()
        if not m or not m.get("id") or m.get("weight") is None:
            return
        mid = m["id"]
        if mid == self.db.last_pushed_id():
            return

        def _parse_iso(v):
            try:
                return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            except Exception:  # noqa: BLE001
                return None

        last_dt, mid_dt = _parse_iso(self.db.last_pushed_id()), _parse_iso(mid)
        if last_dt is not None and mid_dt is not None and mid_dt <= last_dt:
            return
        person = m.get("person")
        targets = await self._resolve_targets(person)
        if not targets:
            _LOGGER.info("测量 %s %skg 无绑定用户或未识别，跳过", person, m["weight"])
            self.db.set_last_pushed_id(mid)
            return
        await self.async_push_trend(m, targets)
        self.db.set_last_pushed_id(mid)

    async def async_push_trend(self, m, targets):
        person = m.get("person")
        history = person_history(self.db, person, 30)
        try:
            history_long = person_history(self.db, person, 365)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("获取 365 天历史失败，仅用 30 天: %s", err)
            history_long = None
        image_url = None
        try:
            png = await self.hass.async_add_executor_job(
                chart.render_trend_png, person, history_long or history)
            if png:
                rel = await self.hass.async_add_executor_job(
                    _save_chart_png, self.hass.config.config_dir, person, png)
                resp = await self._call("sign_media", {
                    "kind": "bodyfat", "key": rel, "ttl": 0,
                }, domain="layout_companion")
                image_url = (resp or {}).get("url")
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("趋势图生成/签发失败，降级为文字推送: %s", err)
        articles = build_news_articles(m, history, history_long, image_url) if image_url else []
        content = format_push(m, history, history_long)
        payload = {
            "to_user": targets, "text": content,
            "kind": "weight", "member": person or "",
        }
        if articles:
            payload["articles"] = articles
        res = await self._call("wecom_card", payload, domain="layout_companion")
        results = (res or {}).get("results") or []
        if (res or {}).get("skip") and not results:
            _LOGGER.info("体脂秤推送给 %s 被用户偏好/免打扰拦截: %s",
                         person, (res or {}).get("error"))
        for item in results:
            if item.get("ok"):
                _LOGGER.info("推送给 %s(%s) 成功（%s）", item.get("to_user"), person, item.get("mode"))
            else:
                _LOGGER.warning("推送给 %s(%s) 失败: %s",
                                item.get("to_user"), person, item.get("response"))
        return {"image_url": image_url, "articles": articles, "content": content, "card": res}

    async def async_push_latest(self, person=None, to_user=None):
        """手动补发最近一次测量，不改变已推送游标。"""
        if person:
            rows = self.db.history(person, 30)
            m = rows[-1] if rows else None
        else:
            m = self.db.latest_measurement()
        if not m or not m.get("id") or m.get("weight") is None:
            return {"ok": False, "error": "no measurement"}
        person = m.get("person")
        targets = [to_user] if to_user else await self._resolve_targets(person)
        if not targets:
            return {"ok": False, "error": f"no binding for {person}"}
        res = await self.async_push_trend(m, targets)
        return {"ok": True, "person": person, "id": m.get("id"), **res}

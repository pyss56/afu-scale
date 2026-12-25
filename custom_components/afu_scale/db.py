"""AFU 体脂秤独立测量库（SQLite）。

三张表：
  profile_history : 档案生效区间（长高 / 勘误都体现为区间变更）
  measurements    : 每条测量冻结"当时档案 + BIA 快照"，日常读快照不现算
  ownership_log   : 改归 / 忽略 / 撤销 / 勘误的可追溯日志（含旧快照，可还原）

库文件位于 HA 配置目录 afu_scale.db，与 home-assistant_v2.db 完全解耦。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

_LOGGER = logging.getLogger(__name__)

EPOCH = "1970-01-01T00:00:00+00:00"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def compute_bia(profile: dict | None, weight_kg: float, impedance: float) -> dict[str, float]:
    """按给定档案计算 BIA 指标（从原 coordinator._compute_bia 抽出，逻辑保持一致）。"""
    profile = profile or {}
    height_cm = profile.get("height_cm") or 0
    if height_cm <= 0:
        return {}
    male = str(profile.get("sex", "male")).lower() == "male"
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
        "bmi": round(bmi, 2),
        "body_fat": round(fat, 2),
        "water": round(water, 2),
        "muscle": round(muscle, 2),
        "protein": round(protein, 2),
        "bone": round(bone, 2),
    }


SCHEMA = """
CREATE TABLE IF NOT EXISTS profile_history (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_name TEXT NOT NULL,
    height_cm REAL NOT NULL,
    sex TEXT NOT NULL,
    age INTEGER NOT NULL,
    ref_weight REAL,
    valid_from TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ph_name_from ON profile_history(profile_name, valid_from);

CREATE TABLE IF NOT EXISTS measurements (
    id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    person TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    weight REAL,
    impedance REAL,
    battery INTEGER,
    profile_name TEXT,
    profile_height_cm REAL,
    profile_sex TEXT,
    profile_age INTEGER,
    bmi REAL,
    body_fat REAL,
    water REAL,
    muscle REAL,
    protein REAL,
    bone REAL,
    changed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_m_ts ON measurements(ts);
CREATE INDEX IF NOT EXISTS idx_m_person_ts ON measurements(person, ts);

CREATE TABLE IF NOT EXISTS ownership_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    meas_id TEXT NOT NULL,
    action TEXT NOT NULL,
    from_person TEXT,
    to_person TEXT,
    old_snapshot_json TEXT,
    changed_at TEXT NOT NULL,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_ol_meas ON ownership_log(meas_id, seq);

-- 企微通道业务数据（从 wecom_bridge Store 迁入，属体脂秤领域）
CREATE TABLE IF NOT EXISTS wecom_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# 可被改归属 / 撤销还原的快照字段
SNAPSHOT_FIELDS = (
    "person", "status", "profile_name", "profile_height_cm", "profile_sex",
    "profile_age", "bmi", "body_fat", "water", "muscle", "protein", "bone",
    "changed_at",
)


class ScaleDB:
    """线程安全的 SQLite 存储层；每次操作独立短连接，避免跨线程共享连接。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.RLock()
        with self._lock:
            conn = self._connect()
            conn.executescript(SCHEMA)
            conn.commit()
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    # ------------------------------------------------------------------ 档案
    def seed_profiles(self, profiles: list[dict], valid_from: str = EPOCH) -> None:
        """把 config entry 的档案作为起始生效区间导入（每人只导入一次，不覆盖后续勘误）。"""
        with self._lock:
            conn = self._connect()
            for p in profiles:
                name = str(p.get("name") or "").strip()
                if not name:
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM profile_history WHERE profile_name=? LIMIT 1", (name,)
                ).fetchone()
                if exists:
                    continue
                conn.execute(
                    "INSERT INTO profile_history(profile_name,height_cm,sex,age,ref_weight,valid_from)"
                    " VALUES(?,?,?,?,?,?)",
                    (name, float(p.get("height_cm", 170)), str(p.get("sex", "male")),
                     int(p.get("age", 30)), p.get("ref_weight"), valid_from),
                )
            conn.commit()
            conn.close()

    def profile_at(self, person: str, ts: str) -> dict | None:
        """取某人在 ts 时刻生效的档案。"""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT * FROM profile_history WHERE profile_name=? AND valid_from<=?"
                " ORDER BY valid_from DESC, seq DESC LIMIT 1", (person, ts)
            ).fetchone()
            conn.close()
            return dict(row) if row else None

    def current_profiles(self) -> list[dict]:
        """每个人的最新生效档案（供服务/页面展示）。"""
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT ph.* FROM profile_history ph JOIN ("
                "  SELECT profile_name, MAX(valid_from) AS mv FROM profile_history GROUP BY profile_name"
                ") t ON ph.profile_name=t.profile_name AND ph.valid_from=t.mv"
                " ORDER BY ph.profile_name, ph.seq DESC"
            ).fetchall()
            conn.close()
            seen: set[str] = set()
            out: list[dict] = []
            for r in rows:
                d = dict(r)
                if d["profile_name"] in seen:
                    continue
                seen.add(d["profile_name"])
                out.append(d)
            return out

    def profile_history_rows(self, person: str | None = None) -> list[dict]:
        with self._lock:
            conn = self._connect()
            if person:
                rows = conn.execute(
                    "SELECT * FROM profile_history WHERE profile_name=? ORDER BY valid_from, seq",
                    (person,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM profile_history ORDER BY profile_name, valid_from, seq"
                ).fetchall()
            conn.close()
            return [dict(r) for r in rows]

    def set_profile(self, person: str, height_cm: float, sex: str, age: int,
                    ref_weight: float | None = None, valid_from: str | None = None,
                    recalculate: bool = False) -> dict:
        """新增一条档案生效区间（长高场景 valid_from=now、recalculate=False）。"""
        valid_from = valid_from or utc_now_iso()
        with self._lock:
            conn = self._connect()
            conn.execute(
                "INSERT INTO profile_history(profile_name,height_cm,sex,age,ref_weight,valid_from)"
                " VALUES(?,?,?,?,?,?)",
                (person, float(height_cm), str(sex), int(age), ref_weight, valid_from),
            )
            conn.commit()
            conn.close()
        recalculated = self.recalculate(person, valid_from) if recalculate else 0
        return {"person": person, "valid_from": valid_from, "recalculated": recalculated}

    def edit_profile_row(self, seq: int, height_cm: float, sex: str, age: int,
                         ref_weight: float | None = None, recalculate: bool = True) -> dict:
        """订正某条历史档案区间（身高填错场景），默认重算该区间内所有测量快照。"""
        with self._lock:
            conn = self._connect()
            row = conn.execute("SELECT * FROM profile_history WHERE seq=?", (seq,)).fetchone()
            if not row:
                conn.close()
                return {"error": f"档案区间 seq={seq} 不存在"}
            person = row["profile_name"]
            valid_from = row["valid_from"]
            nxt = conn.execute(
                "SELECT MIN(valid_from) AS mv FROM profile_history"
                " WHERE profile_name=? AND valid_from>?", (person, valid_from)
            ).fetchone()
            conn.execute(
                "UPDATE profile_history SET height_cm=?,sex=?,age=?,ref_weight=? WHERE seq=?",
                (float(height_cm), str(sex), int(age), ref_weight, seq),
            )
            conn.commit()
            conn.close()
        recalculated = 0
        if recalculate:
            recalculated = self.recalculate(person, valid_from, nxt["mv"] if nxt else None)
        return {"person": person, "valid_from": valid_from,
                "valid_to": nxt["mv"] if nxt else None, "recalculated": recalculated}

    # ------------------------------------------------------------------ 测量
    @staticmethod
    def _snapshot_from_row(row: sqlite3.Row) -> dict:
        d = dict(row)
        return {k: d.get(k) for k in SNAPSHOT_FIELDS}

    def add_measurement(self, meas_id: str, ts: str, weight: float, impedance: float,
                        battery: int | None, person: str | None) -> bool:
        """写入一条新测量（冻结当时档案与 BIA 快照）；返回 True 表示新记录。"""
        with self._lock:
            conn = self._connect()
            if conn.execute("SELECT 1 FROM measurements WHERE id=?", (meas_id,)).fetchone():
                conn.close()
                return False
            prof = self.profile_at(person, ts) if person else None
            bia = compute_bia(prof, weight, impedance) if prof else {}
            conn.execute(
                "INSERT INTO measurements("
                " id,ts,person,status,weight,impedance,battery,"
                " profile_name,profile_height_cm,profile_sex,profile_age,"
                " bmi,body_fat,water,muscle,protein,bone,changed_at"
                ") VALUES(?,?,?,'pending',?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (meas_id, ts, person, weight, impedance, battery,
                 (prof or {}).get("profile_name"), (prof or {}).get("height_cm"),
                 (prof or {}).get("sex"), (prof or {}).get("age"),
                 bia.get("bmi"), bia.get("body_fat"), bia.get("water"),
                 bia.get("muscle"), bia.get("protein"), bia.get("bone"), ts),
            )
            conn.commit()
            conn.close()
            return True

    def latest_measurement(self) -> dict | None:
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT * FROM measurements ORDER BY ts DESC, id DESC LIMIT 1"
            ).fetchone()
            conn.close()
            return dict(row) if row else None

    def get_measurement(self, meas_id: str) -> dict | None:
        with self._lock:
            conn = self._connect()
            row = conn.execute("SELECT * FROM measurements WHERE id=?", (meas_id,)).fetchone()
            conn.close()
            return dict(row) if row else None

    def history(self, person: str, days: int = 30, include_ignored: bool = False) -> list[dict]:
        start = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self._lock:
            conn = self._connect()
            if include_ignored:
                rows = conn.execute(
                    "SELECT * FROM measurements WHERE person=? AND ts>=? ORDER BY ts",
                    (person, start),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM measurements WHERE person=? AND status!='ignored'"
                    " AND ts>=? ORDER BY ts", (person, start),
                ).fetchall()
            conn.close()
            return [dict(r) for r in rows]

    def all_history(self, days: int = 30, include_ignored: bool = False) -> dict[str, list[dict]]:
        start = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self._lock:
            conn = self._connect()
            if include_ignored:
                rows = conn.execute(
                    "SELECT * FROM measurements WHERE ts>=? ORDER BY ts", (start,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM measurements WHERE status!='ignored' AND ts>=? ORDER BY ts",
                    (start,),
                ).fetchall()
            conn.close()
        out: dict[str, list[dict]] = {}
        for r in rows:
            d = dict(r)
            if d.get("person"):
                out.setdefault(d["person"], []).append(d)
        return out

    # ------------------------------------------------------------------ 归属变更
    def _log_change(self, conn: sqlite3.Connection, meas_id: str, action: str,
                    from_person: str | None, to_person: str | None,
                    old_snapshot: dict | None, now: str, note: str | None = None) -> None:
        conn.execute(
            "INSERT INTO ownership_log(meas_id,action,from_person,to_person,"
            " old_snapshot_json,changed_at,note) VALUES(?,?,?,?,?,?,?)",
            (meas_id, action, from_person, to_person,
             json.dumps(old_snapshot, ensure_ascii=False) if old_snapshot else None,
             now, note),
        )

    def _recalc_fields(self, person: str, ts: str, weight: float, impedance: float) -> dict:
        prof = self.profile_at(person, ts) if person else None
        bia = compute_bia(prof, weight, impedance) if prof else {}
        return {
            "profile_name": (prof or {}).get("profile_name"),
            "profile_height_cm": (prof or {}).get("height_cm"),
            "profile_sex": (prof or {}).get("sex"),
            "profile_age": (prof or {}).get("age"),
            "bmi": bia.get("bmi"), "body_fat": bia.get("body_fat"),
            "water": bia.get("water"), "muscle": bia.get("muscle"),
            "protein": bia.get("protein"), "bone": bia.get("bone"),
        }

    def reassign(self, meas_id: str, new_person: str) -> dict | None:
        with self._lock:
            conn = self._connect()
            row = conn.execute("SELECT * FROM measurements WHERE id=?", (meas_id,)).fetchone()
            if not row:
                conn.close()
                return None
            now = utc_now_iso()
            self._log_change(conn, meas_id, "reassign", row["person"], new_person,
                             self._snapshot_from_row(row), now)
            fields = self._recalc_fields(new_person, row["ts"], row["weight"], row["impedance"])
            sets = ", ".join(f"{k}=?" for k in fields) + ", person=?, status='reassigned', changed_at=?"
            vals = list(fields.values()) + [new_person, now, meas_id]
            conn.execute(f"UPDATE measurements SET {sets} WHERE id=?", vals)
            conn.commit()
            conn.close()
            return self.get_measurement(meas_id)

    def ignore(self, meas_id: str) -> dict | None:
        with self._lock:
            conn = self._connect()
            row = conn.execute("SELECT * FROM measurements WHERE id=?", (meas_id,)).fetchone()
            if not row:
                conn.close()
                return None
            if row["status"] == "ignored":
                conn.close()
                return dict(row)
            now = utc_now_iso()
            self._log_change(conn, meas_id, "ignore", row["person"], None,
                             self._snapshot_from_row(row), now)
            conn.execute(
                "UPDATE measurements SET status='ignored', changed_at=? WHERE id=?",
                (now, meas_id),
            )
            conn.commit()
            conn.close()
            return self.get_measurement(meas_id)

    def undo(self, meas_id: str | None = None) -> dict | None:
        """撤销最近一次归属/忽略变更，直接从日志里的旧快照还原。"""
        with self._lock:
            conn = self._connect()
            if meas_id:
                log = conn.execute(
                    "SELECT * FROM ownership_log WHERE meas_id=? ORDER BY seq DESC LIMIT 1",
                    (meas_id,),
                ).fetchone()
            else:
                log = conn.execute(
                    "SELECT * FROM ownership_log ORDER BY seq DESC LIMIT 1"
                ).fetchone()
            if not log:
                conn.close()
                return None
            old = json.loads(log["old_snapshot_json"]) if log["old_snapshot_json"] else None
            if old:
                sets = ", ".join(f"{k}=?" for k in SNAPSHOT_FIELDS)
                vals = [old.get(k) for k in SNAPSHOT_FIELDS] + [log["meas_id"]]
                conn.execute(f"UPDATE measurements SET {sets} WHERE id=?", vals)
            conn.execute("DELETE FROM ownership_log WHERE seq=?", (log["seq"],))
            conn.commit()
            conn.close()
            return self.get_measurement(log["meas_id"])

    def recalculate(self, person: str, valid_from: str, valid_to: str | None = None) -> int:
        """档案订正后，重算受影响区间的测量快照（不新增归属日志，属档案级订正）。"""
        with self._lock:
            conn = self._connect()
            if valid_to:
                rows = conn.execute(
                    "SELECT * FROM measurements WHERE person=? AND ts>=? AND ts<? ORDER BY ts",
                    (person, valid_from, valid_to),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM measurements WHERE person=? AND ts>=? ORDER BY ts",
                    (person, valid_from),
                ).fetchall()
            n = 0
            for r in rows:
                fields = self._recalc_fields(person, r["ts"], r["weight"], r["impedance"])
                sets = ", ".join(f"{k}=?" for k in fields) + ", changed_at=?"
                vals = list(fields.values()) + [utc_now_iso(), r["id"]]
                conn.execute(f"UPDATE measurements SET {sets} WHERE id=?", vals)
                n += 1
            conn.commit()
            conn.close()
            return n

    def delete_measurement(self, meas_id: str) -> dict | None:
        """硬删除一条测量记录。

        测量表该行（体重/阻抗 + 档案快照 + 体脂率/BMI 等 BIA 快照）与
        该 meas_id 对应的归属变更日志一并删除，不留快照残留。
        返回被删除的测量行（供调用方提示/留痕），不存在返回 None。
        """
        with self._lock:
            conn = self._connect()
            row = conn.execute("SELECT * FROM measurements WHERE id=?", (meas_id,)).fetchone()
            if not row:
                conn.close()
                return None
            deleted = dict(row)
            conn.execute("DELETE FROM measurements WHERE id=?", (meas_id,))
            conn.execute("DELETE FROM ownership_log WHERE meas_id=?", (meas_id,))
            conn.commit()
            conn.close()
            return deleted

    def recent_logs(self, limit: int = 20) -> list[dict]:
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT seq,meas_id,action,from_person,to_person,changed_at,note"
                " FROM ownership_log ORDER BY seq DESC LIMIT ?", (limit,)
            ).fetchall()
            conn.close()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------ 企微通道业务数据
    # 从 wecom_bridge Store 迁入：bindings / persons / objections / last_pushed_id
    # 统一以 JSON 存于 wecom_meta 键值表，随 afu_scale.db 一起备份/迁移。

    def _wecom_get(self, key: str, default):
        with self._lock:
            conn = self._connect()
            row = conn.execute("SELECT value FROM wecom_meta WHERE key=?", (key,)).fetchone()
            conn.close()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except Exception:  # noqa: BLE001
            return default

    def _wecom_set(self, key: str, value) -> None:
        with self._lock:
            conn = self._connect()
            conn.execute(
                "INSERT INTO wecom_meta(key,value) VALUES(?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )
            conn.commit()
            conn.close()

    def get_bindings(self) -> dict[str, str]:
        data = self._wecom_get("bindings", {})
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def set_bindings(self, bindings: dict[str, str], persons: list[str] | None = None) -> None:
        self._wecom_set("bindings", bindings)
        if persons is not None:
            self._wecom_set("persons", [str(p) for p in persons])

    def get_binding(self, uid: str) -> str | None:
        return self.get_bindings().get(uid)

    def set_binding(self, uid: str, person: str) -> None:
        b = self.get_bindings()
        b[uid] = person
        self._wecom_set("bindings", b)

    def remove_binding(self, uid: str) -> None:
        b = self.get_bindings()
        b.pop(uid, None)
        self._wecom_set("bindings", b)

    def get_persons(self) -> list[str]:
        data = self._wecom_get("persons", [])
        return [str(p) for p in data] if isinstance(data, list) else []

    def set_persons(self, persons: list[str]) -> None:
        self._wecom_set("persons", [str(p) for p in persons])

    def get_objections(self) -> list[dict]:
        data = self._wecom_get("objections", [])
        return data if isinstance(data, list) else []

    def add_objection(self, meas_id: str, uid: str, action: str, detail: str) -> None:
        rows = self.get_objections()
        rows.append({"id": meas_id, "uid": uid, "action": action,
                     "detail": detail, "ts": utc_now_iso()})
        self._wecom_set("objections", rows[-200:])

    def last_pushed_id(self) -> str | None:
        return self._wecom_get("last_pushed_id", None)

    def set_last_pushed_id(self, meas_id: str | None) -> None:
        self._wecom_set("last_pushed_id", meas_id)

    def migrate_wecom_store(self, store_path: str) -> dict:
        """一次性把旧 wecom_bridge Store 的企微业务数据迁入本库。

        仅当 wecom_meta 尚未写入 _migrated 标记时执行，幂等；返回迁移摘要。
        """
        if self._wecom_get("_migrated", False):
            return {"migrated": False, "reason": "already"}
        try:
            with open(store_path, encoding="utf-8") as f:
                raw = json.load(f)
            data = raw.get("data", raw) if isinstance(raw, dict) else {}
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("读取旧 wecom_bridge Store 失败，跳过迁移: %s", err)
            return {"migrated": False, "reason": f"read error: {err}"}
        bindings = data.get("bindings") or {}
        persons = data.get("persons") or []
        objections = data.get("objections") or []
        last_pushed_id = data.get("last_pushed_id")
        if isinstance(bindings, dict):
            self._wecom_set("bindings", {str(k): str(v) for k, v in bindings.items()})
        if isinstance(persons, list):
            self._wecom_set("persons", [str(p) for p in persons])
        if isinstance(objections, list):
            self._wecom_set("objections", objections[-200:])
        if last_pushed_id:
            self._wecom_set("last_pushed_id", last_pushed_id)
        self._wecom_set("_migrated", True)
        _LOGGER.info("已从 wecom_bridge Store 迁入企微业务数据：bindings=%d persons=%d objections=%d",
                     len(bindings) if isinstance(bindings, dict) else 0,
                     len(persons) if isinstance(persons, list) else 0,
                     len(objections) if isinstance(objections, list) else 0)
        return {"migrated": True, "bindings": bindings, "persons": persons,
                "objections": objections, "last_pushed_id": last_pushed_id}

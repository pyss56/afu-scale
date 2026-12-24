"""AFU 体脂秤 HTTP 接口（供自绘曲线页读取独立库快照）。"""
from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import HomeAssistantView

from .db import ScaleDB


class AfuScaleDataView(HomeAssistantView):
    """GET /api/afu_scale/data?days=30 → 档案 + 每人历史快照。"""

    url = "/api/afu_scale/data"
    name = "api:afu_scale:data"
    requires_auth = True

    def __init__(self, db: ScaleDB) -> None:
        self._db = db

    async def get(self, request):
        try:
            days = int(request.query.get("days", "30"))
        except ValueError:
            days = 30
        days = max(1, min(days, 365))
        return self.json({
            "persons": [p["profile_name"] for p in self._db.current_profiles()],
            "current_profiles": self._db.current_profiles(),
            "history": self._db.all_history(days),
            "latest": self._db.latest_measurement(),
        })


def async_register_view(hass: HomeAssistant, db: ScaleDB) -> None:
    hass.http.register_view(AfuScaleDataView(db))

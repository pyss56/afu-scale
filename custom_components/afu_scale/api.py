"""AFU 体脂秤 HTTP 接口（供自绘曲线页读取独立库快照）。"""
from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import HomeAssistantView

from .db import ScaleDB
from .services import async_build_page_data


class AfuScaleDataView(HomeAssistantView):
    """GET /api/afu_scale/data?days=30 → 档案 + 每人历史快照 + 账户绑定。"""

    url = "/api/afu_scale/data"
    name = "api:afu_scale:data"
    requires_auth = True

    def __init__(self, hass: HomeAssistant, db: ScaleDB) -> None:
        self._hass = hass
        self._db = db

    async def get(self, request):
        try:
            days = int(request.query.get("days", "30"))
        except ValueError:
            days = 30
        return self.json(await async_build_page_data(self._hass, self._db, days))


def async_register_view(hass: HomeAssistant, db: ScaleDB) -> None:
    hass.http.register_view(AfuScaleDataView(hass, db))

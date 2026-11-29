from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.const import (
    CONF_ID,
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_NAME,
    CONF_RADIUS,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import DATA_FENCE_MANAGER, DATA_FENCES_SIGNAL, DOMAIN
from .demo_routes import (
    DEMO_ROUTE_A_BACK,
    DEMO_ROUTE_A_OUT,
    DEMO_ROUTE_B_BACK,
    DEMO_ROUTE_B_OUT,
)
from .device_tracker import TrackerManager
from .jt808 import MSG_LOCATION_REPORT, LocationFix
from .storage import GeofenceStore
from .utils.store import async_load_from_store, async_save_to_store

_LOGGER = logging.getLogger(__name__)

DEMO_STORE_KEY = f"{DOMAIN}.demo"

DEMO_TICK_SECONDS = 5

@dataclass(frozen=True)
class DemoDevice:

    sn: str
    name: str
    speed_kmh: float

    route: tuple[float, ...]

    return_route: tuple[float, ...]

DEMO_DEVICES: tuple[DemoDevice, ...] = (
    DemoDevice(
        sn="DEMO-A-0001",
        name="示例设备 A（模拟）",
        speed_kmh=55,

        route=DEMO_ROUTE_A_OUT,

        return_route=DEMO_ROUTE_A_BACK,
    ),
    DemoDevice(
        sn="DEMO-B-0001",
        name="示例设备 B（模拟）",
        speed_kmh=50,

        route=DEMO_ROUTE_B_OUT,

        return_route=DEMO_ROUTE_B_BACK,
    ),
)

@dataclass(frozen=True)
class DemoCircle:

    key: str
    name: str
    latitude: float
    longitude: float
    radius: float

@dataclass(frozen=True)
class DemoPolygon:

    fence_id: str
    name: str
    latitude: float
    longitude: float
    radius: float
    sides: int

DEMO_CIRCLES: tuple[DemoCircle, ...] = (
    DemoCircle("zhongguancun", "中关村（模拟围栏）", 39.983608, 116.316708, 350),
    DemoCircle("wangjing", "望京（模拟围栏）", 39.996428, 116.48011, 450),
)

DEMO_POLYGONS: tuple[DemoPolygon, ...] = (
    DemoPolygon("fence_demo_chegongzhuang", "车公庄（模拟围栏）", 39.932536, 116.359999, 500, 6),
    DemoPolygon("fence_demo_sanlitun", "三里屯（模拟围栏）", 39.93365, 116.45520, 420, 5),
)

_DEMO_SNS = {device.sn for device in DEMO_DEVICES}

_EARTH_RADIUS_M = 6371000.0

def _distance_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:

    rad = math.pi / 180
    d_lat = (lat2 - lat1) * rad
    d_lng = (lng2 - lng1) * rad
    h = (
        math.sin(d_lat / 2) ** 2
        + math.cos(lat1 * rad) * math.cos(lat2 * rad) * math.sin(d_lng / 2) ** 2
    )
    return 2 * _EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))

def _path_stats(route: tuple[float, ...]) -> tuple[list[float], float]:

    cumulative = [0.0]
    for i in range(2, len(route), 2):
        cumulative.append(
            cumulative[-1]
            + _distance_m(route[i - 2], route[i - 1], route[i], route[i + 1])
        )
    return cumulative, cumulative[-1]

_DEMO_PATHS = {
    device.sn: (
        _path_stats(device.route),
        _path_stats(device.return_route),
    )
    for device in DEMO_DEVICES
}

def _point_at(
    route: tuple[float, ...], cumulative: list[float], total: float, dist: float
) -> tuple[float, float]:

    d = max(0.0, min(total, dist))
    lo = 0
    hi = len(cumulative) - 1
    while lo < hi - 1:
        mid = (lo + hi) // 2
        if cumulative[mid] <= d:
            lo = mid
        else:
            hi = mid
    seg = cumulative[hi] - cumulative[lo]
    factor = (d - cumulative[lo]) / seg if seg > 0 else 0.0
    lat = route[lo * 2] + (route[hi * 2] - route[lo * 2]) * factor
    lng = route[lo * 2 + 1] + (route[hi * 2 + 1] - route[lo * 2 + 1]) * factor
    return lat, lng

def _bearing(
    start: tuple[float, float], end: tuple[float, float]
) -> float:

    rad = math.pi / 180
    d_lng = (end[1] - start[1]) * rad
    y = math.sin(d_lng) * math.cos(end[0] * rad)
    x = math.cos(start[0] * rad) * math.sin(end[0] * rad) - math.sin(
        start[0] * rad
    ) * math.cos(end[0] * rad) * math.cos(d_lng)
    return (math.degrees(math.atan2(y, x)) + 360) % 360

def _ring_around(
    latitude: float, longitude: float, radius: float, sides: int
) -> list[dict[str, float]]:

    d_lat = radius / 111320
    d_lng = radius / (111320 * math.cos(latitude * math.pi / 180))
    return [
        {
            "lat": latitude + d_lat * math.sin(math.pi * 2 * i / sides - math.pi / 2),
            "lng": longitude + d_lng * math.cos(math.pi * 2 * i / sides - math.pi / 2),
        }
        for i in range(sides)
    ]

def _zone_collection(hass: HomeAssistant) -> Any | None:

    data = hass.data.get("zone")
    if data is None:
        return None

    return getattr(data, "storage_collection", data)

def _collection_item_id(item: Any) -> str:

    if isinstance(item, dict):
        return str(item.get(CONF_ID) or "")
    return str(getattr(item, CONF_ID, "") or getattr(item, "id", "") or "")

class DemoManager:

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        store: GeofenceStore,
        trackers: TrackerManager,
    ) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._store = store
        self._trackers = trackers
        self._unsub: CALLBACK_TYPE | None = None
        self._state: dict[str, Any] = self._default_state()

    @staticmethod
    def _default_state() -> dict[str, Any]:
        return {
            "imported": False,
            "prompted": False,
            "devices": [],
            "zones": {},
            "fences": [],
        }

    @property
    def imported(self) -> bool:

        return bool(self._state.get("imported"))

    @property
    def prompted(self) -> bool:

        return bool(self._state.get("prompted"))

    async def async_load(self) -> None:

        data = await async_load_from_store(self._hass, DEMO_STORE_KEY) or {}
        state = self._default_state()
        state["imported"] = bool(data.get("imported"))
        state["prompted"] = bool(data.get("prompted"))
        state["devices"] = [str(sn) for sn in data.get("devices") or [] if sn]
        zones = data.get("zones")
        if isinstance(zones, dict):
            state["zones"] = {
                str(key): str(value) for key, value in zones.items() if value
            }
        state["fences"] = [str(fid) for fid in data.get("fences") or [] if fid]
        self._state = state

    async def async_start(self) -> None:

        if not self.imported:
            return

        self._register_devices(self._state.get("devices") or [])
        await self._async_ensure_fences(create_missing=False)
        self._start_timer()

    async def async_import(self) -> dict[str, Any]:

        self._state["imported"] = True
        self._state["prompted"] = True
        self._state["devices"] = [device.sn for device in DEMO_DEVICES]
        self._register_devices(self._state["devices"])
        await self._async_ensure_fences()
        self._start_timer()
        await self._async_save()
        _LOGGER.debug(
            "[demo] 已导入模拟数据：设备 %d 台，模拟围栏 %d 个",
            len(DEMO_DEVICES),
            len(DEMO_CIRCLES) + len(DEMO_POLYGONS),
        )
        return {
            "devices": [device.sn for device in DEMO_DEVICES],
            "fences": len(DEMO_CIRCLES) + len(DEMO_POLYGONS),
        }

    async def async_dismiss(self) -> None:

        self._state["prompted"] = True
        await self._async_save()

    async def async_remove_device(self, device_id: str) -> bool:

        if not device_id.startswith("device_tracker."):
            return False
        sn = self._device_sn(device_id)
        if sn not in _DEMO_SNS:
            return False
        removed = await self._trackers.async_remove_demo_device(sn)
        if removed:
            self._state["devices"] = [
                item for item in self._state["devices"] if item != sn
            ]
            await self._async_save()
        return removed

    def _device_sn(self, entity_id: str) -> str:

        state = self._hass.states.get(entity_id)
        if state is not None:
            sn = state.attributes.get("device")
            if sn:
                return str(sn)
        return ""

    async def async_remove_all(self) -> None:

        self._stop_timer()
        for device in DEMO_DEVICES:
            await self._trackers.async_remove_demo_device(device.sn)
        for zone_id in (self._state.get("zones") or {}).values():
            await self._async_delete_zone(zone_id)
        for fence_id in self._state.get("fences") or []:
            try:
                await self._store.async_delete(fence_id)
            except Exception:
                _LOGGER.warning("[demo] 删除模拟围栏失败 %s", fence_id, exc_info=True)
        async_dispatcher_send(self._hass, DATA_FENCES_SIGNAL)
        self._state = {**self._default_state(), "prompted": True}
        await self._async_save()
        _LOGGER.debug("[demo] 已移除全部模拟数据")

    async def async_stop(self) -> None:

        self._stop_timer()

    @callback
    def _register_devices(self, sns: list[str]) -> None:

        for device in DEMO_DEVICES:
            if device.sn not in sns:
                continue
            self._trackers.register_demo_device(device.sn, device.name)
            if device.sn not in self._state["devices"]:
                self._state["devices"].append(device.sn)

    def _start_timer(self) -> None:

        if self._unsub is not None:
            return
        self._tick(None)
        self._unsub = async_track_time_interval(
            self._hass, self._tick, timedelta(seconds=DEMO_TICK_SECONDS)
        )

    def _stop_timer(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    @callback
    def _tick(self, _now: Any) -> None:

        if not self.imported:
            return
        now = dt_util.now()
        now_ts = dt_util.utcnow().timestamp()
        for device in DEMO_DEVICES:
            if device.sn not in self._trackers.demo_devices:
                continue
            self._trackers.handle_location(device.sn, self._fix_for(device, now, now_ts))

    def _fix_for(
        self, device: DemoDevice, now: Any, now_ts: float
    ) -> LocationFix:

        (out_points, out_total), (back_points, back_total) = _DEMO_PATHS[device.sn]
        speed_mps = max(1.0, device.speed_kmh / 3.6)
        loop = out_total + back_total
        cycle = loop / speed_mps
        travelled = (now_ts % cycle) / cycle * loop

        if travelled <= out_total:
            route, cumulative, total, dist = (
                device.route,
                out_points,
                out_total,
                travelled,
            )
        else:
            route, cumulative, total, dist = (
                device.return_route,
                back_points,
                back_total,
                travelled - out_total,
            )

        point = _point_at(route, cumulative, total, dist)
        ahead = _point_at(route, cumulative, total, dist + 8)
        bearing = _bearing(point, ahead) if ahead != point else 0.0
        return LocationFix(
            latitude=point[0],
            longitude=point[1],
            altitude=50,
            speed_kmh=device.speed_kmh,
            direction=int(bearing),
            alarm=0,

            status=0x02 | 0x400000,
            device_time=now,
            msg_id=MSG_LOCATION_REPORT,
            gps_fix=True,
            moving=True,
            extras={"satellites": 12, "signal_percent": 88},
        )

    async def _async_ensure_fences(self, create_missing: bool = True) -> None:

        zones: dict[str, str] = self._state.setdefault("zones", {})
        changed = False
        for circle in DEMO_CIRCLES:
            zone_id = zones.get(circle.key, "")
            if zone_id and self._hass.states.get(f"zone.{zone_id}") is not None:
                continue
            if not create_missing:
                continue
            zone_id = await self._async_create_zone(circle)
            if zone_id:
                zones[circle.key] = zone_id
                changed = True

        fences: list[str] = self._state.setdefault("fences", [])
        for polygon in DEMO_POLYGONS:
            ring = [
                _ring_around(
                    polygon.latitude,
                    polygon.longitude,
                    polygon.radius,
                    polygon.sides,
                )
            ]
            existing = self._store.get(polygon.fence_id)
            if existing is not None and create_missing:

                if existing.get("polygons") != ring:
                    await self._store.async_save({**existing, "polygons": ring})
                    changed = True
                exists = True
            elif existing is not None:
                exists = True
            elif create_missing:
                await self._store.async_save(
                    {
                        "id": polygon.fence_id,
                        "polygons": ring,
                        "enabled": True,
                    }
                )
                exists = True
                changed = True
            else:
                exists = False
            if not exists:
                continue
            if polygon.fence_id not in fences:
                fences.append(polygon.fence_id)
                changed = True
            manager = self._fence_manager()
            if manager is not None:
                manager.async_set_fence_name(polygon.fence_id, polygon.name)

        if changed:
            async_dispatcher_send(self._hass, DATA_FENCES_SIGNAL)
            await self._async_save()

    async def _async_create_zone(self, circle: DemoCircle) -> str:

        collection = _zone_collection(self._hass)
        if collection is None:
            _LOGGER.warning("[demo] 未找到 zone 存储集合，跳过圆形模拟围栏")
            return ""
        try:
            item = await collection.async_create_item(
                {
                    CONF_NAME: circle.name,
                    CONF_LATITUDE: circle.latitude,
                    CONF_LONGITUDE: circle.longitude,
                    CONF_RADIUS: circle.radius,
                    "passive": False,
                }
            )
        except Exception:
            _LOGGER.warning("[demo] 创建模拟圆形围栏失败 %s", circle.name, exc_info=True)
            return ""
        zone_id = _collection_item_id(item)
        _LOGGER.debug("[demo] 已创建模拟圆形围栏 %s → zone.%s", circle.name, zone_id)
        return zone_id

    async def _async_delete_zone(self, zone_id: str) -> None:

        collection = _zone_collection(self._hass)
        if collection is None or not zone_id:
            return
        try:
            await collection.async_delete_item(zone_id)
        except Exception:

            _LOGGER.debug("[demo] 模拟圆形围栏已不存在 zone.%s", zone_id)

    def _fence_manager(self) -> Any | None:

        entry_data = self._hass.data.get(DOMAIN, {}).get(self._entry_id)
        if isinstance(entry_data, dict):
            return entry_data.get(DATA_FENCE_MANAGER)
        return None

    async def _async_save(self) -> None:
        await async_save_to_store(self._hass, DEMO_STORE_KEY, self._state)

"""주행 시뮬레이터(``gps2cctv simulate``): 실제로 운전하지 않고 켜 둔 serve 에 위치를 보낸다.

Traccar Client 앱과 똑같은 OsmAnd 형식(``POST /?id=..&lat=..&lon=..&timestamp=..``)으로
지정한 지점(카메라 위치 등)을 지나가는 경로를 실시간으로 보낸다. serve 는 실제 주행과 똑같이
앞쪽 카메라를 녹화 대기하고, 지나가면 클립을 저장한다.
"""

from __future__ import annotations

import math
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime
from itertools import pairwise
from urllib.parse import urlencode

from ..errors import Gps2CctvError
from ..geo import bearing_deg, from_local_xy, haversine_m, to_local_xy
from ..timeutil import utc_now

MPS_TO_KNOTS = 1 / 0.514444
MAX_EXTRA_M = 20_000.0
MAX_ROUTE_M = 100_000.0
Point = tuple[float, float]
Sender = Callable[[str], int]


class SimulateError(Gps2CctvError):
    """시뮬레이션 입력 오류."""


def parse_point(text: str) -> Point:
    try:
        lat_text, lon_text = text.replace(" ", "").split(",")
        lat, lon = float(lat_text), float(lon_text)
    except ValueError as exc:
        raise SimulateError(f"좌표는 '위도,경도' 형식이어야 합니다: {text}") from exc
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or not (
        math.isfinite(lat) and math.isfinite(lon)
    ):
        raise SimulateError(f"좌표 범위가 올바르지 않습니다: {text}")
    return lat, lon


def build_route(
    waypoints: list[Point], *, heading_deg: float = 0.0, before_m: float, after_m: float
) -> list[Point]:
    """경유지를 잇고, 처음 경유지 앞 ``before_m``·마지막 경유지 뒤 ``after_m`` 만큼 늘인 경로."""
    if not waypoints:
        raise SimulateError("지나갈 지점을 하나 이상 주세요(--lat/--lon 또는 --via).")
    if not (0 <= before_m <= MAX_EXTRA_M and 0 <= after_m <= MAX_EXTRA_M):
        raise SimulateError(f"--before/--after 는 0~{MAX_EXTRA_M:.0f}m 사이로 주세요.")
    lat0, lon0 = waypoints[0]
    xy = [to_local_xy(lat, lon, lat0, lon0) for lat, lon in waypoints]
    if len(xy) == 1:
        rad = math.radians(heading_deg)
        dx, dy = math.sin(rad), math.cos(rad)
        start_dir = end_dir = (dx, dy)
    else:
        start_dir = _unit(xy[0], xy[1])
        end_dir = _unit(xy[-2], xy[-1])
    start = (xy[0][0] - start_dir[0] * before_m, xy[0][1] - start_dir[1] * before_m)
    end = (xy[-1][0] + end_dir[0] * after_m, xy[-1][1] + end_dir[1] * after_m)
    return [from_local_xy(x, y, lat0, lon0) for x, y in [start, *xy, end]]


def _unit(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(dx, dy)
    if length < 1e-6:
        raise SimulateError("연속된 경유지가 같은 위치입니다.")
    return dx / length, dy / length


def route_length_m(route: list[Point]) -> float:
    return sum(haversine_m(*a, *b) for a, b in pairwise(route))


def position_at(route: list[Point], distance_m: float) -> tuple[Point, float]:
    """경로 시작에서 ``distance_m`` 지점의 위치와 진행 방향."""
    remaining = max(0.0, distance_m)
    for a, b in pairwise(route):
        leg = haversine_m(*a, *b)
        if remaining <= leg or b == route[-1]:
            t = 1.0 if leg == 0 else min(1.0, remaining / leg)
            return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t), bearing_deg(*a, *b)
        remaining -= leg
    return route[-1], 0.0


def fix_url(
    server: str, device_id: str, point: Point, at: datetime, speed_mps: float, heading: float
) -> str:
    params = {
        "id": device_id,
        "timestamp": f"{at.timestamp():.3f}",
        "lat": f"{point[0]:.7f}",
        "lon": f"{point[1]:.7f}",
        "speed": f"{speed_mps * MPS_TO_KNOTS:.2f}",
        "bearing": f"{heading:.1f}",
        "accuracy": "5",
    }
    return f"{server.rstrip('/')}/?{urlencode(params)}"


def default_server(listen: str, port: int) -> str:
    """serve 설정의 수신 주소로 이 컴퓨터에서 접속할 주소."""
    host = "127.0.0.1" if listen in ("0.0.0.0", "", "::") else listen
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def http_post(url: str) -> int:
    request = urllib.request.Request(url, data=b"", method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def run_simulation(
    server: str,
    device_id: str,
    route: list[Point],
    *,
    speed_kmh: float,
    interval_s: float = 1.0,
    send: Sender = http_post,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], datetime] = utc_now,
    out: Callable[[str], None] = print,
) -> int:
    if not 1 <= speed_kmh <= 250:
        raise SimulateError("속도는 1~250 km/h 사이로 주세요.")
    if not 0.2 <= interval_s <= 30:
        raise SimulateError("전송 간격은 0.2~30초 사이로 주세요.")
    speed = speed_kmh / 3.6
    total = route_length_m(route)
    if total > MAX_ROUTE_M:
        raise SimulateError(f"경로가 너무 깁니다({total / 1000:.0f}km). 100km 이하로 주세요.")
    steps = math.ceil(total / (speed * interval_s))
    out(
        f"주행 시뮬레이션: {total / 1000:.2f}km 를 {speed_kmh:.0f}km/h 로 약 {steps * interval_s:.0f}초 동안, "
        f"{interval_s:g}초마다 {server} 로 보냅니다(기기 {device_id})."
    )
    for step in range(steps + 1):
        point, heading = position_at(route, step * speed * interval_s)
        try:
            status = send(fix_url(server, device_id, point, clock(), speed, heading))
        except OSError as exc:
            raise SimulateError(
                f"{server} 에 보낼 수 없습니다({exc}). 다른 창에서 serve 가 켜져 있는지 확인하세요."
            ) from exc
        if status in (400, 404):
            raise SimulateError(
                f"serve 가 위치를 거부했습니다(HTTP {status}). 기기 식별자 '{device_id}' 가 "
                "serve 설정의 [[devices]] id 와 같은지 확인하세요."
            )
        if status != 200:
            raise SimulateError(f"serve 가 위치를 받지 않았습니다(HTTP {status}).")
        if step % 10 == 0 or step == steps:
            left = max(0.0, total - step * speed * interval_s)
            out(
                f"  {step}/{steps}  위치 {point[0]:.5f}, {point[1]:.5f}  남은 거리 {left / 1000:.2f}km"
            )
        if step < steps:
            sleep(interval_s)
    out(
        "끝. serve 창에 '통과 감지'·'클립 saved' 가 나오는지 보세요. "
        "영상이 방송에 들어오기까지 기다렸다 저장하므로 1~2분 걸릴 수 있습니다."
    )
    return 0

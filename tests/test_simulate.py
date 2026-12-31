"""gps2cctv simulate (운전 없이 시험)."""

from __future__ import annotations

import socket
import threading
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from gps2cctv.cli import main
from gps2cctv.geo import haversine_m
from gps2cctv.live.check import render_config
from gps2cctv.live.ingest import GpsHttpServer, parse_query
from gps2cctv.live.simulate import (
    SimulateError,
    build_route,
    parse_point,
    position_at,
    route_length_m,
    run_simulation,
)

CAM = (38.481128, -121.510528)


def test_single_point_route_passes_through_point():
    route = build_route([CAM], heading_deg=0, before_m=1000, after_m=500)
    assert len(route) == 3
    assert route[1] == pytest.approx(CAM)
    assert haversine_m(*route[0], *CAM) == pytest.approx(1000, rel=1e-3)
    assert haversine_m(*CAM, *route[2]) == pytest.approx(500, rel=1e-3)
    assert route[0][0] < CAM[0] < route[2][0]  # 북쪽으로 진행


def test_waypoint_route_extends_along_first_and_last_legs():
    b = (38.495353, -121.51647)
    route = build_route([CAM, b], before_m=300, after_m=200)
    assert route_length_m(route) == pytest.approx(300 + haversine_m(*CAM, *b) + 200, rel=1e-3)
    point, heading = position_at(route, 300)
    assert haversine_m(*point, *CAM) < 1
    assert 330 < heading < 360  # 북북서


def test_parse_point_errors():
    assert parse_point("37.5, 127.0") == (37.5, 127.0)
    for bad in ("37.5", "abc,1", "91,0"):
        with pytest.raises(SimulateError):
            parse_point(bad)
    with pytest.raises(SimulateError):
        build_route([], before_m=1, after_m=1)


def test_run_simulation_sends_traccar_fixes_in_real_time():
    sent: list[str] = []
    slept: list[float] = []
    now = [datetime(2026, 12, 31, 3, 0, tzinfo=UTC)]

    def clock():
        return now[0]

    def sleep(seconds):
        slept.append(seconds)
        now[0] += timedelta(seconds=seconds)

    route = build_route([CAM], heading_deg=90, before_m=100, after_m=100)
    out: list[str] = []
    code = run_simulation(
        "http://127.0.0.1:5055", "dev-1", route, speed_kmh=36, interval_s=2,
        send=lambda url: sent.append(url) or 200, sleep=sleep, clock=clock, out=out.append,
    )  # fmt: skip
    assert code == 0
    assert len(sent) == 11  # 200m / (10m/s * 2s) + 시작점
    assert slept == [2] * 10
    fixes = [parse_query(parse_qs(urlsplit(u).query), now[0]) for u in sent]
    assert all(f.device_id == "dev-1" for f in fixes)
    assert fixes[0].recorded_at == datetime(2026, 12, 31, 3, 0, tzinfo=UTC)
    assert fixes[-1].recorded_at - fixes[0].recorded_at == timedelta(seconds=20)
    assert fixes[5].speed_mps == pytest.approx(10, rel=1e-3)
    assert fixes[5].heading_deg == pytest.approx(90, abs=0.5)
    assert haversine_m(fixes[5].latitude, fixes[5].longitude, *CAM) < 1
    assert "끝." in out[-1]


def test_run_simulation_reports_rejected_device():
    route = build_route([CAM], before_m=50, after_m=50)
    with pytest.raises(SimulateError, match="기기 식별자"):
        run_simulation(
            "http://x", "nope", route, speed_kmh=36, send=lambda url: 400,
            sleep=lambda s: None, out=lambda s: None,
        )  # fmt: skip
    with pytest.raises(SimulateError, match="serve 가 켜져"):
        run_simulation(
            "http://x", "d", route, speed_kmh=36,
            send=lambda url: (_ for _ in ()).throw(ConnectionRefusedError("refused")),
            sleep=lambda s: None, out=lambda s: None,
        )  # fmt: skip
    with pytest.raises(SimulateError):
        run_simulation("http://x", "d", route, speed_kmh=0, send=lambda url: 200)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_simulate_cli_against_real_receiver(tmp_path, capsys):
    port = free_port()
    config = tmp_path / "config.toml"
    config.write_text(
        render_config("testkey1234abcd5678", "phone-abcdef123456").replace(
            "port = 5055", f"port = {port}"
        ),
        encoding="utf-8",
    )
    got = []
    server = GpsHttpServer(
        "127.0.0.1", port, allowed_devices=frozenset({"phone-abcdef123456"}), on_fix=got.append
    )
    thread = threading.Thread(target=server.httpd.serve_forever, daemon=True)
    thread.start()
    try:
        code = main(
            ["--config", str(config), "simulate", "--lat", "38.481128", "--lon", "-121.510528",
             "--speed", "200", "--before", "60", "--after", "60", "--interval", "0.2"]
        )  # fmt: skip
    finally:
        server.httpd.shutdown()
        server.httpd.server_close()
    assert code == 0
    assert len(got) >= 3
    assert got[0].device_id == "phone-abcdef123456"
    assert "끝." in capsys.readouterr().out

    assert main(["--config", str(config), "simulate"]) == 2
    assert main(["--config", str(config), "simulate", "--lat", "38", "--device", "x"]) == 2


def test_limits_and_default_server():
    from gps2cctv.live.simulate import default_server

    with pytest.raises(SimulateError):
        build_route([CAM], before_m=-1, after_m=10)
    with pytest.raises(SimulateError):
        build_route([CAM], before_m=10, after_m=50_000)
    far = build_route([(37.0, 127.0), (38.5, 127.0)], before_m=0, after_m=0)
    with pytest.raises(SimulateError, match="너무 깁니다"):
        run_simulation("http://x", "d", far, speed_kmh=60, send=lambda url: 200)
    assert default_server("0.0.0.0", 5055) == "http://127.0.0.1:5055"
    assert default_server("192.168.0.5", 5055) == "http://192.168.0.5:5055"
    assert default_server("::1", 5055) == "http://[::1]:5055"

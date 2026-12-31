"""gps2cctv setup / check (처음 실행 도우미)."""

from __future__ import annotations

import json
import os
import socket
import stat
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from gps2cctv.cli import main
from gps2cctv.config import ConfigError
from gps2cctv.live.check import render_config, run_check, run_setup
from gps2cctv.live.recorder import FetchError

KEY = "testkey1234abcd5678"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def write_config(tmp_path: Path, key: str = KEY) -> Path:
    path = tmp_path / "config.toml"
    text = render_config(key, "phone-abcdef123456").replace("port = 5055", f"port = {free_port()}")
    path.write_text(text, encoding="utf-8")
    return path


ITS_JSON = json.dumps(
    {
        "response": {
            "coordtype": 1,
            "datacount": 2,
            "data": [
                {
                    "cctvname": "[경부선] 서울TG",
                    "cctvurl": "https://cctv.example/a/master.m3u8",
                    "coordx": 127.04,
                    "coordy": 37.46,
                },
                {
                    "cctvname": "[경부선] 양재",
                    "cctvurl": "https://cctv.example/b/index.m3u8",
                    "coordx": 127.03,
                    "coordy": 37.47,
                },
            ],
        }
    },
    ensure_ascii=False,
).encode()

MASTER = b"""#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=200000
low.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=900000
high.m3u8
"""

MEDIA = b"""#EXTM3U
#EXT-X-TARGETDURATION:2
#EXT-X-MEDIA-SEQUENCE:10
#EXT-X-PROGRAM-DATE-TIME:2026-12-25T09:00:00.000+09:00
#EXTINF:2.0,
seg10.ts
#EXTINF:2.0,
seg11.ts
"""


class FakeWeb:
    def __init__(self, responses: dict[str, bytes | Exception]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def __call__(self, url: str, timeout: float, max_bytes: int) -> bytes:
        self.calls.append(url)
        key = url.split("?", 1)[0]
        value = self.responses.get(key)
        if value is None:
            raise FetchError("HTTP 404", 404)
        if isinstance(value, Exception):
            raise value
        return value


ENDPOINT = "https://openapi.its.go.kr:9443/cctvInfo"


def happy_web() -> FakeWeb:
    return FakeWeb(
        {
            ENDPOINT: ITS_JSON,
            "https://cctv.example/a/master.m3u8": MASTER,
            "https://cctv.example/a/high.m3u8": MEDIA,
            "https://cctv.example/a/seg11.ts": b"\x47" * 188 * 10,
        }
    )


def test_check_all_good(tmp_path, capsys):
    config = write_config(tmp_path)
    web = happy_web()
    code = run_check(config, lat=37.46, lon=127.04, fetch=web)
    out = capsys.readouterr().out
    assert code == 0, out
    assert "준비 완료" in out
    assert "ITS API(고속도로): 점검 위치 주변 카메라 2대" in out
    assert "[경부선] 서울TG" in out
    assert "방송 시각 태그 있음" in out
    # 화질별 목록에서 높은 화질을 골랐다
    assert "https://cctv.example/a/high.m3u8" in web.calls
    assert "https://cctv.example/a/low.m3u8" not in web.calls
    # 요청 범위가 점검 위치를 감싼다
    query = parse_qs(urlparse(web.calls[0]).query)
    assert float(query["minX"][0]) < 127.04 < float(query["maxX"][0])
    assert float(query["minY"][0]) < 37.46 < float(query["maxY"][0])
    assert query["apiKey"] == [KEY]
    assert KEY not in out
    assert "기기 식별자: phone-abcdef123456" in out
    # 점검은 아무것도 저장하지 않는다(저장 폴더만 만듦)
    assert list((tmp_path / "data").iterdir()) == []


def test_check_reports_key_error_and_masks_key(tmp_path, capsys):
    config = write_config(tmp_path)
    error_xml = (
        f"<response><resultCode>99</resultCode><message>인증키 오류 {KEY}</message></response>"
    )
    web = FakeWeb({ENDPOINT: error_xml.encode()})
    code = run_check(config, fetch=web)
    out = capsys.readouterr().out
    assert code == 1
    assert "[문제] ITS API(고속도로)" in out
    assert "API 키를 확인하세요" in out
    assert KEY not in out
    assert "***" in out


def test_check_http_403_hint(tmp_path, capsys):
    config = write_config(tmp_path)
    web = FakeWeb({ENDPOINT: FetchError("HTTP 403", 403)})
    assert run_check(config, fetch=web) == 1
    out = capsys.readouterr().out
    assert "승인되지 않았을 수 있습니다" in out


def test_check_connection_failure_hint(tmp_path, capsys):
    config = write_config(tmp_path)
    web = FakeWeb({ENDPOINT: FetchError("연결 실패: URLError")})
    assert run_check(config, fetch=web) == 1
    assert "9443" in capsys.readouterr().out


def test_check_no_cameras_is_warning(tmp_path, capsys):
    config = write_config(tmp_path)
    web = FakeWeb({ENDPOINT: b'{"response": {"datacount": 0, "data": []}}'})
    assert run_check(config, fetch=web) == 0
    out = capsys.readouterr().out
    assert "[주의] ITS CCTV" in out
    assert "--lat" in out


def test_check_stream_failure_tries_next_camera(tmp_path, capsys):
    config = write_config(tmp_path)
    web = FakeWeb(
        {
            ENDPOINT: ITS_JSON,
            "https://cctv.example/a/master.m3u8": FetchError("HTTP 403", 403),
            "https://cctv.example/b/index.m3u8": MEDIA,
            "https://cctv.example/b/seg11.ts": b"\x47" * 188,
        }
    )
    assert run_check(config, fetch=web) == 0
    assert "[정상] CCTV 영상 받기: [경부선] 양재" in capsys.readouterr().out


def test_check_all_streams_fail(tmp_path, capsys):
    config = write_config(tmp_path)
    web = FakeWeb({ENDPOINT: ITS_JSON})
    assert run_check(config, fetch=web) == 1
    assert "[문제] CCTV 영상 받기" in capsys.readouterr().out


def test_check_missing_config_suggests_setup(tmp_path, capsys):
    assert main(["--config", str(tmp_path / "none.toml"), "check"]) == 1
    out = capsys.readouterr().out
    assert "설정 파일이 없습니다" in out
    assert "gps2cctv setup" in out


def test_render_config_validates():
    with pytest.raises(ConfigError):
        render_config('bad"key"inject', "phone-1234567890")
    with pytest.raises(ConfigError):
        render_config(KEY, "phone with space")


def test_setup_writes_private_config_and_runs_check(tmp_path, capsys):
    config = tmp_path / "config.toml"
    answers = iter(["", "short", KEY, ""])  # 빈 키·짧은 키는 다시 묻고, 기기 식별자는 제안값 사용
    checked: list[Path] = []
    code = run_setup(
        config,
        ask=lambda _prompt: next(answers),
        check=lambda path: checked.append(path) or 0,
    )
    assert code == 0
    assert checked == [config]
    assert os.name == "nt" or stat.S_IMODE(config.stat().st_mode) == 0o600
    text = config.read_text(encoding="utf-8")
    assert f'api_key = "{KEY}"' in text
    assert 'id = "phone-' in text
    out = capsys.readouterr().out
    assert out.count("형식이 이상합니다") == 2


def test_setup_config_is_loadable(tmp_path, monkeypatch):
    from gps2cctv.live.config import load_live_config

    monkeypatch.delenv("GPS2CCTV_ITS_API_KEY", raising=False)
    config = tmp_path / "config.toml"
    answers = iter([KEY, "my-phone-0001"])
    run_setup(config, ask=lambda _p: next(answers), check=lambda _p: 0)
    live = load_live_config(config)
    assert live.its is not None and live.its.api_key == KEY
    assert [d.id for d in live.devices] == ["my-phone-0001"]
    assert live.recording.pre_seconds == 2.0 and live.recording.post_seconds == 2.0


def test_setup_keeps_existing_config(tmp_path):
    config = write_config(tmp_path)
    before = config.read_text(encoding="utf-8")
    checked: list[Path] = []
    code = run_setup(config, ask=lambda _p: "n", check=lambda p: checked.append(p) or 0)
    assert code == 0 and checked == [config]
    assert config.read_text(encoding="utf-8") == before


def test_setup_via_cli_handles_eof(tmp_path, monkeypatch, capsys):
    def eof(_prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    assert main(["--config", str(tmp_path / "config.toml"), "setup"]) == 130
    assert not (tmp_path / "config.toml").exists()


def test_check_shows_tailscale_address(tmp_path, capsys):
    config = write_config(tmp_path)
    web = FakeWeb({ENDPOINT: b'{"response": {"data": []}}'})
    run_check(config, fetch=web, tailscale=lambda: "100.101.102.103")
    out = capsys.readouterr().out
    port = config.read_text(encoding="utf-8").split("port = ")[1].split()[0]
    assert f"서버 주소: http://100.101.102.103:{port}  (Tailscale" in out


def test_tailscale_address_reads_cli(monkeypatch):
    import subprocess

    from gps2cctv.live import check

    monkeypatch.setattr(check.shutil, "which", lambda name: "/usr/bin/tailscale")

    def fake_run(cmd, **kwargs):
        assert cmd == ["/usr/bin/tailscale", "ip", "-4"]
        return subprocess.CompletedProcess(cmd, 0, stdout="100.64.0.7\n", stderr="")

    monkeypatch.setattr(check.subprocess, "run", fake_run)
    assert check.tailscale_address() == "100.64.0.7"

    monkeypatch.setattr(
        check.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not logged in"),
    )
    assert check.tailscale_address() is None
    monkeypatch.setattr(check.shutil, "which", lambda name: None)
    assert check.tailscale_address() is None


def test_config_with_utf8_bom_loads(tmp_path):
    from gps2cctv.live.config import load_live_config

    path = tmp_path / "config.toml"
    path.write_bytes(b"\xef\xbb\xbf" + render_config(KEY, "phone-abcdef123456").encode())
    assert load_live_config(path).devices[0].id == "phone-abcdef123456"
    assert main(["--config", str(path), "--db", str(tmp_path / "db.sqlite3"), "init"]) == 0


def test_serve_port_in_use_is_clear_error(tmp_path):
    from gps2cctv.errors import Gps2CctvError
    from gps2cctv.live.ingest import GpsHttpServer

    first = GpsHttpServer("127.0.0.1", 0, allowed_devices=frozenset({"a"}), on_fix=lambda f: None)
    try:
        with pytest.raises(Gps2CctvError, match="이미 쓰고 있습니다"):
            GpsHttpServer(
                "127.0.0.1", first.port, allowed_devices=frozenset({"a"}), on_fix=lambda f: None
            )
    finally:
        first.httpd.server_close()


def test_check_suggests_simulate_for_working_camera(tmp_path, capsys):
    config = write_config(tmp_path)
    assert run_check(config, fetch=happy_web(), tailscale=lambda: None) == 0
    out = capsys.readouterr().out
    assert "simulate --lat 37.460000 --lon 127.040000" in out


def test_its_endpoint_must_be_https(tmp_path, capsys):
    path = tmp_path / "config.toml"
    path.write_text(
        render_config(KEY, "phone-abcdef123456").replace(
            "[its]\n", '[its]\nendpoint = "http://openapi.its.go.kr:9443/cctvInfo"\n'
        ),
        encoding="utf-8",
    )
    assert run_check(path) == 1
    assert "https://" in capsys.readouterr().out


def test_check_recognizes_running_serve(tmp_path, capsys):
    import re
    import threading

    from gps2cctv.live.ingest import GpsHttpServer

    config = write_config(tmp_path)
    port = int(re.search(r"port = (\d+)", config.read_text(encoding="utf-8")).group(1))
    server = GpsHttpServer(
        "0.0.0.0", port, allowed_devices=frozenset({"phone-abcdef123456"}), on_fix=lambda fix: None
    )
    thread = threading.Thread(target=server.httpd.serve_forever, daemon=True)
    thread.start()
    try:
        assert run_check(config, fetch=happy_web(), tailscale=lambda: None) == 0
    finally:
        server.httpd.shutdown()
        server.httpd.server_close()
    out = capsys.readouterr().out
    assert "[정상] GPS 수신 포트: serve 가 이미 실행 중입니다(받은 위치 0개" in out
    assert "simulate --lat" in out

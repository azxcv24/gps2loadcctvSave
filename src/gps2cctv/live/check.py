"""처음 실행을 돕는 명령: ``gps2cctv setup`` (설정 파일 만들기)과 ``gps2cctv check`` (실행 전 점검).

``check`` 는 설정·저장 폴더·ffmpeg·수신 포트를 확인하고, ITS API를 실제로 한 번 불러
주변 카메라 목록을 받은 뒤 카메라 하나의 영상 조각을 받아 본다. 받은 것은 저장하지 않는다.
출력에는 API 키를 가린다.
"""

from __future__ import annotations

import errno
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..catalog import CameraRecord
from ..config import ConfigError
from ..timeutil import utc_now
from .config import DEVICE_ID_RE, ITS_API_KEY_ENV, LiveConfig, load_live_config
from .hls import MediaPlaylist, PlaylistError, parse_playlist
from .its import ItsError, its_query_url, its_records, parse_its_response
from .recorder import Fetcher, FetchError, http_fetch

# 기본 점검 위치: 서울시청. 자주 다니는 곳은 --lat/--lon 으로 지정한다.
DEFAULT_LAT = 37.5665
DEFAULT_LON = 126.9780
SEARCH_HALF_DEGREES = 0.15  # 점검 위치 주변 약 ±15km
MAX_STREAM_TRIES = 3
API_KEY_RE = re.compile(r"^[A-Za-z0-9_\-+=/.]{8,256}$")
ROAD_NAMES = {"ex": "고속도로", "its": "국도"}

Out = Callable[[str], None]


@dataclass
class CheckResult:
    problems: int = 0
    warnings: int = 0


def _mask(text: str, secret: str | None) -> str:
    return text.replace(secret, "***") if secret else text


def local_addresses(listen: str) -> list[str]:
    """휴대폰이 접속할 이 컴퓨터의 주소 후보."""
    if listen not in ("0.0.0.0", "", "::"):
        return [listen]
    if Path("/.dockerenv").exists():  # 컨테이너 안에서는 내부 주소만 보이므로 안내만 한다
        return ["<Docker를 돌리는 컴퓨터의 IP 주소>"]
    found: list[str] = []
    try:
        # UDP connect 는 패킷을 보내지 않고 바깥으로 나가는 인터페이스 주소만 정한다.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            found.append(sock.getsockname()[0])
    except OSError:
        pass
    return found or ["<이 컴퓨터의 IP 주소>"]


def tailscale_address() -> str | None:
    """Tailscale 이 켜져 있으면 이 컴퓨터의 Tailscale 주소(휴대폰이 LTE 에서도 접속 가능)."""
    exe = shutil.which("tailscale")
    if not exe:
        return None
    try:
        done = subprocess.run(
            [exe, "ip", "-4"], capture_output=True, text=True, timeout=5, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    words = done.stdout.split() if done.returncode == 0 else []
    return words[0] if words else None


def serve_health(listen: str, port: int) -> dict | None:
    """이 포트에서 gps2cctv serve 가 응답하면 /health 내용, 아니면 None."""
    host = "127.0.0.1" if listen in ("0.0.0.0", "", "::") else listen
    host = f"[{host}]" if ":" in host else host
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 시스템 프록시 무시
    try:
        with opener.open(f"http://{host}:{port}/health", timeout=2) as response:
            data = json.loads(response.read(65536))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("ok") is True else None


def _check_port(listen: str, port: int) -> tuple[bool, str]:
    family = socket.AF_INET6 if ":" in listen else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            if os.name == "nt":  # 윈도우의 SO_REUSEADDR 는 사용 중인 포트도 열어 버림
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((listen, port))
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            return False, (
                f"{port} 포트를 이미 다른 프로그램이 쓰고 있습니다. serve 가 이미 켜져 있다면 정상이고, "
                "아니라면 설정의 [server] port 를 바꾸세요."
            )
        if exc.errno == errno.EACCES:
            return False, f"{port} 포트를 열 권한이 없습니다. 1024 이상의 번호(예: 5055)를 쓰세요."
        return False, f"{listen}:{port} 를 열 수 없습니다: {exc.strerror or exc}"
    return True, f"{port} 포트를 열 수 있습니다"


def _check_data_dir(path: Path) -> tuple[bool, str]:
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path, prefix=".check-", delete=True) as handle:
            handle.write(b"ok")
    except OSError as exc:
        return False, f"{path} 에 저장할 수 없습니다: {exc.strerror or exc}"
    free_gb = shutil.disk_usage(path).free / 1e9
    return True, f"{path} (남은 공간 {free_gb:.1f}GB)"


def _fetch_media_playlist(url: str, fetch: Fetcher, timeout: float) -> tuple[MediaPlaylist, str]:
    text = fetch(url, timeout, 2_000_000).decode("utf-8", errors="replace")
    parsed = parse_playlist(text, url)
    if isinstance(parsed, list):  # 화질별 목록이면 가장 높은 화질의 재생목록을 받는다
        if not parsed:
            raise PlaylistError("재생목록에 영상이 없습니다.")
        url = max(parsed, key=lambda v: v.bandwidth).uri
        text = fetch(url, timeout, 2_000_000).decode("utf-8", errors="replace")
        parsed = parse_playlist(text, url)
        if isinstance(parsed, list):
            raise PlaylistError("재생목록 안에 또 화질별 목록이 있습니다.")
    return parsed, url


def _try_stream(cam: CameraRecord, fetch: Fetcher, timeout: float) -> str:
    """카메라 하나의 재생목록과 마지막 영상 조각을 받아 본다. 실패하면 예외."""
    url = cam.stream_url or ""
    if url.startswith(("rtsp://", "rtsps://")):
        raise PlaylistError("RTSP 스트림은 serve 가 ffmpeg 로 녹화합니다(여기서는 확인하지 않음).")
    playlist, _ = _fetch_media_playlist(url, fetch, timeout)
    if playlist.encrypted:
        raise PlaylistError("암호화된 스트림이라 녹화할 수 없습니다.")
    if not playlist.segments:
        raise PlaylistError("재생목록에 영상 조각이 없습니다.")
    last = playlist.segments[-1]
    data = fetch(last.uri, timeout, 50_000_000)
    if not data:
        raise PlaylistError("영상 조각이 비어 있습니다.")
    has_pdt = any(s.program_date_time for s in playlist.segments)
    return (
        f"영상 조각 {len(playlist.segments)}개(각 약 {playlist.target_duration:.0f}초), "
        f"마지막 조각 {len(data) / 1024:.0f}KB 받음, "
        + (
            "방송 시각 태그 있음(시각이 정확함)"
            if has_pdt
            else "방송 시각 태그 없음(받은 시각으로 추정)"
        )
    )


def run_check(
    config_path: Path,
    *,
    lat: float = DEFAULT_LAT,
    lon: float = DEFAULT_LON,
    fetch: Fetcher = http_fetch,
    out: Out = print,
    live: LiveConfig | None = None,
    tailscale: Callable[[], str | None] = tailscale_address,
) -> int:
    result = CheckResult()
    secret = os.environ.get(ITS_API_KEY_ENV) or None

    def line(status: str, title: str, detail: str) -> None:
        if status == "문제":
            result.problems += 1
        elif status == "주의":
            result.warnings += 1
        out(_mask(f"[{status}] {title}: {detail}", secret))

    out(f"gps2cctv 점검 — 설정 파일 {config_path}")
    if live is None:
        try:
            live = load_live_config(config_path)
        except ConfigError as exc:
            line("문제", "설정 파일", str(exc))
            out("설정 파일을 먼저 고치세요. 처음이면 `gps2cctv setup` 으로 만들 수 있습니다.")
            return 1
    if live.its and live.its.api_key:
        secret = live.its.api_key
    line(
        "정상",
        "설정 파일",
        f"기기 {len(live.devices)}대({', '.join(d.id for d in live.devices)}), "
        f"수신 포트 {live.server.port}",
    )
    for warning in live.warnings():
        line("주의", "설정", warning)

    ok, detail = _check_data_dir(live.data_dir)
    line("정상" if ok else "문제", "저장 폴더", detail)

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        line("정상", "ffmpeg", ffmpeg)
    else:
        line(
            "주의",
            "ffmpeg",
            "없습니다. 원본 영상(.ts)은 저장되지만 보기 쉬운 mp4 사본은 만들지 못합니다. "
            "설치: 윈도우 `winget install ffmpeg`, 맥 `brew install ffmpeg`, "
            "우분투 `sudo apt install ffmpeg` (Docker 이미지에는 들어 있음)",
        )

    ok, detail = _check_port(live.server.listen, live.server.port)
    if not ok and (health := serve_health(live.server.listen, live.server.port)) is not None:
        ok, detail = (
            True,
            (
                f"serve 가 이미 실행 중입니다(받은 위치 {health.get('accepted', 0)}개, "
                f"저장한 클립 {health.get('clips_saved', 0)}개)"
            ),
        )
    line("정상" if ok else "주의", "GPS 수신 포트", detail)

    cameras: list[CameraRecord] = []
    if live.its is None:
        line("주의", "ITS CCTV", "설정에 [its] 가 없어 고속도로·국도 CCTV를 쓰지 않습니다.")
    else:
        its = live.its
        now = utc_now()
        for road_type in its.road_types:
            url = its_query_url(
                its,
                road_type,
                min_lon=lon - SEARCH_HALF_DEGREES,
                max_lon=lon + SEARCH_HALF_DEGREES,
                min_lat=lat - SEARCH_HALF_DEGREES,
                max_lat=lat + SEARCH_HALF_DEGREES,
            )
            road = ROAD_NAMES.get(road_type, road_type)
            try:
                body = fetch(url, its.request_timeout_seconds, 10_000_000)
            except FetchError as exc:
                hint = (
                    "API 키가 틀렸거나 아직 승인되지 않았을 수 있습니다."
                    if exc.status in (401, 403)
                    else "인터넷 연결과 방화벽(9443 포트로 나가는 연결)을 확인하세요."
                )
                line("문제", f"ITS API({road})", f"{exc}. {hint}")
                continue
            try:
                found = its_records(parse_its_response(body), its, now, road_type)
            except ItsError as exc:
                snippet = body.decode("utf-8", errors="replace").strip()[:300]
                line(
                    "문제",
                    f"ITS API({road})",
                    f"{exc}. API 키를 확인하세요. 받은 응답 앞부분: {snippet!r}",
                )
                continue
            examples = ", ".join(c.name or "(이름 없음)" for c in found[:3])
            line(
                "정상",
                f"ITS API({road})",
                f"점검 위치 주변 카메라 {len(found)}대"
                + (f" — 예: {examples}" if examples else ""),
            )
            cameras += found
        if not cameras and result.problems == 0:
            line(
                "주의",
                "ITS CCTV",
                "점검 위치 주변에 카메라가 없습니다. 자주 다니는 곳으로 "
                "`--lat 위도 --lon 경도` 를 주고 다시 해 보세요. 그래도 0대면 설정의 "
                "[its] cctv_type 을 1 로 바꿔 보세요.",
            )

    working: CameraRecord | None = None
    if cameras:
        timeout = live.recording.stream_request_timeout_seconds
        errors = []
        for cam in cameras[:MAX_STREAM_TRIES]:
            try:
                detail = _try_stream(cam, fetch, timeout)
            except (FetchError, PlaylistError) as exc:
                errors.append(f"{cam.name or '(이름 없음)'}: {exc}")
                continue
            line("정상", "CCTV 영상 받기", f"{cam.name or '(이름 없음)'} — {detail}")
            working = cam
            break
        else:
            line(
                "문제",
                "CCTV 영상 받기",
                " / ".join(errors) + ". 카메라가 잠시 꺼져 있을 수 있으니 다른 위치로도 해 보세요. "
                "계속 안 되면 [its] cctv_type 을 1 로 바꿔 보세요.",
            )

    addresses = local_addresses(live.server.listen)
    port = live.server.port
    ts = tailscale() if live.server.listen in ("0.0.0.0", "", "::") else None
    out("")
    out("휴대폰 Traccar 앱 설정:")
    if ts:
        out(f"  - 서버 주소: http://{ts}:{port}  (Tailscale — 운전 중 LTE 에서도 접속됨)")
        out(f"    같은 와이파이에서만 쓸 때는 http://{addresses[0]}:{port} 도 됩니다.")
    else:
        out(f"  - 서버 주소: http://{addresses[0]}:{port}")
        out(
            "    (같은 와이파이에서만 됩니다. 운전 중에 쓰려면 이 컴퓨터와 휴대폰에 Tailscale 을 설치해"
        )
        out(
            "     같은 계정으로 로그인한 뒤 다시 점검하면 그 주소를 알려 줍니다. docs/TRACCAR_SETUP.md 참고)"
        )
    out(f"  - 기기 식별자: {live.devices[0].id}")
    out("  - 전송 간격: 1~5초, 위치 정확도: 높음")
    out("")
    if result.problems:
        out(f"문제 {result.problems}건을 고친 뒤 다시 점검하세요.")
        return 1
    windows = os.name == "nt"
    serve_cmd = r"windows\start.bat" if windows else f"gps2cctv --config {config_path} serve"
    out(
        "준비 완료"
        + (f"(주의 {result.warnings}건은 확인만 하세요)" if result.warnings else "")
        + f". 이제 실행하세요: {serve_cmd}"
    )
    if working is not None:
        simulate_cmd = (
            r"windows\simulate.bat" if windows else f"gps2cctv --config {config_path} simulate"
        )
        out(
            f"운전 없이 시험하려면 serve 를 켠 채 다른 창에서 ({working.name or '이 카메라'} 앞을 지나감):\n"
            f"  {simulate_cmd} --lat {working.latitude:.6f} --lon {working.longitude:.6f}"
        )
    return 0


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------


def render_config(api_key: str, device_id: str, device_name: str = "내 휴대폰") -> str:
    if not API_KEY_RE.match(api_key):
        raise ConfigError("API 키 형식이 이상합니다. ITS 누리집에 표시된 키를 그대로 붙여넣으세요.")
    if not DEVICE_ID_RE.match(device_id):
        raise ConfigError("기기 식별자는 영문·숫자·_.:- 1~128자여야 합니다.")
    name = device_name.replace("\\", "").replace('"', "")
    return (
        "# gps2cctv setup 이 만든 설정 파일입니다. API 키가 들어 있으니 다른 사람과 공유하지 마세요.\n"
        "# 적지 않은 값은 기본값을 씁니다. 더 고칠 항목은 config.example.toml 을 참고하세요.\n"
        "\n"
        "[server]\n"
        'listen = "0.0.0.0"\n'
        "port = 5055\n"
        'data_dir = "data"\n'
        "\n"
        "[[devices]]\n"
        f'id = "{device_id}"\n'
        f'name = "{name}"\n'
        "\n"
        "[its]\n"
        f'api_key = "{api_key}"\n'
        "\n"
        "[recording]\n"
        "pre_seconds = 2.0   # 카메라 앞을 지나기 전 더 저장할 시간(초)\n"
        "post_seconds = 2.0  # 지나간 뒤 더 저장할 시간(초)\n"
    )


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    if hasattr(os, "fchmod"):  # 윈도우(3.12 이하)에는 없음
        os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def run_setup(
    config_path: Path,
    *,
    ask: Callable[[str], str] | None = None,
    out: Out = print,
    check: Callable[[Path], int] | None = None,
) -> int:
    ask = ask or input
    out("gps2cctv 처음 설정을 시작합니다.")
    if config_path.exists():
        answer = ask(f"{config_path} 가 이미 있습니다. 새로 만들까요? (y/N): ").strip().lower()
        if answer not in ("y", "yes", "ㅛ"):
            out("기존 설정 파일을 그대로 두고 점검만 합니다.")
            return (check or run_check)(config_path)

    env_key = os.environ.get(ITS_API_KEY_ENV, "").strip()
    while True:
        prompt = "ITS CCTV API 키를 붙여넣으세요"
        prompt += f" (Enter: 환경 변수 {ITS_API_KEY_ENV} 값 사용): " if env_key else ": "
        api_key = ask(prompt).strip() or env_key
        if API_KEY_RE.match(api_key):
            break
        out(
            "  키가 비어 있거나 형식이 이상합니다. its.go.kr 에서 발급받은 키를 그대로 붙여넣으세요."
        )

    suggested = f"phone-{secrets.token_hex(6)}"
    while True:
        device_id = (
            ask(
                f"Traccar 앱의 기기 식별자 (Enter: {suggested} 사용 — 앱에 이 값을 넣으세요): "
            ).strip()
            or suggested
        )
        if DEVICE_ID_RE.match(device_id):
            break
        out("  영문·숫자·_.:- 만 쓸 수 있습니다.")

    _write_private(config_path, render_config(api_key, device_id))
    out(f"설정 파일을 만들었습니다: {config_path} (본인만 읽을 수 있게 저장)")
    out("")
    return (check or run_check)(config_path)

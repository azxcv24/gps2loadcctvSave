# 실제 데이터 시험 기록

자동 테스트(합성 데이터·ffmpeg 테스트 영상)와 별도로, **실제 공공 CCTV 영상과 실제 카메라 위치**로 전체 흐름을 돌려 본 기록입니다.

## 2026-12-31 — 실제 CCTV 영상으로 전체 흐름 시험

### 왜 한국 ITS가 아닌가

개발 서버(해외)에서는 `its.go.kr` 접속이 끊겨 한국 ITS 키 발급·API 호출·영상 수신을 할 수 없었습니다. 그래서 형식이 같은 미국 캘리포니아 교통국(Caltrans)의 공개 CCTV를 대신 썼습니다. 둘 다 카메라 목록(위치·이름·HLS 주소)과 HLS 실시간 영상(시각 태그 없음)을 제공합니다.

### 방법

1. Caltrans D3 공개 카메라 목록(`cctvStatusD03.json`, 274대)을 받아 **ITS API와 똑같은 응답 형식**(`response.data[]` 의 `cctvurl`·`coordx`·`coordy`·`cctvname`)으로 내주는 시험용 HTTPS 서버를 띄웠습니다. 설정의 `[its] endpoint` 만 이 서버로 바꾸고 나머지는 실제 ITS를 쓸 때와 같습니다.
2. 개발 서버에서 Caltrans 영상 서버 연결이 자주 끊겨서, I-5 고속도로 카메라 3대(Pocket, Florin, Gloria)의 실제 영상 조각을 카메라마다 약 2분씩 먼저 받아 두고, 시험 서버가 이를 실시간 HLS 방송처럼 다시 내보냈습니다. 다른 카메라는 실제 Caltrans 주소를 그대로 주었습니다.
3. 깨끗한 가상환경에 설치한 뒤 `check` → `serve` → 다른 창에서 `simulate` 순서로 실행했습니다. `simulate` 는 세 카메라를 차례로 지나는 5.2km 경로를 시속 100km로, Traccar 앱과 같은 형식으로 1초마다 보냈습니다.

```bash
gps2cctv --config config.toml check --lat 38.495 --lon -121.516
gps2cctv --config config.toml serve
gps2cctv --config config.toml simulate --via 38.481128,-121.510528 \
  --via 38.495353,-121.51647 --via 38.509961,-121.522427 --speed 100 --before 1500 --after 300
```

### 결과

| 항목 | 결과 |
|---|---|
| `check` | 정상 — 주변 카메라 34대, 영상 조각 수신 확인, "시각 태그 없음(받은 시각으로 추정)" 표시 |
| GPS 수신 | 188개 모두 받음(거부 0) |
| 녹화 대기 | 다가가는 순서대로 5대 시작(Pocket → Florin → Gloria → 43rd Ave → Seamas) |
| 통과 감지·저장 | 3대 모두 통과 감지 후 저장(예약 3 / 저장 3) |
| 클립 길이 | 3개 모두 29.7초 = 반경 안 12.6초 + 앞뒤 2초 + 시각 오차 앞뒤 6.5초. JSON 의 계산 구간과 ffprobe 길이가 일치 |
| 영상 내용 | 각 클립 화면에 해당 카메라 이름(POCKET-RD-OC, FLORIN-RD-ONR, GLORIA-DR-JNO)이 찍힌 실제 고속도로 야간 영상 |
| 원본 | `.orig.ts` 와 SHA-256 기록, 보기용 `.mp4`(640x480 H.264), `.json` 생성 |
| 실제 Caltrans 주소 카메라(43rd Ave 등) | 개발 서버에서 연결이 끊겨 읽기 실패 경고만 남기고 계속 동작(다른 카메라 녹화에 영향 없음) |
| 종료 | Ctrl+C(SIGINT) 받으면 대기 중 클립 처리 후 정상 종료 |
| Docker | 이미지 안에서 serve·simulate·저장까지 확인(실행 계정 uid 1000). 단, 개발 서버에서 Debian 패키지 서버에 접속할 수 없어 ffmpeg 를 뺀 변형으로 시험했고, 이때는 원본 `.ts` 만 저장되고 `.mp4` 는 만들지 않음 |

시험 중 고친 것:
- `[its] endpoint` 가 `https://` 가 아니면 serve 가 정책상 ITS 갱신을 계속 거부하기만 했습니다 → 설정을 읽을 때 바로 알려 주도록 바꿈.
- `clips list` 가 "통과±여유" 길이(17초)만 보여 주어 실제 영상(30초)과 달라 보였습니다 → 둘 다 표시.

### 아직 실제로 확인하지 못한 것

- 한국 ITS 실제 API 응답 형식과 실제 키 — 집 PC에서 `check` 로 확인해야 합니다.
- 한국 ITS 스트림의 시각 태그 유무와 지연 — 시각 태그가 있으면 클립 앞뒤 여유가 2초 가까이로 줄어듭니다.
- 실제 휴대폰 Traccar 앱 → 집 PC(Tailscale) 경로, 실제 윈도우 PC 설치.

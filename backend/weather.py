"""기상청(KMA) 날씨 연동과 데이터 모델.

환경변수 KMA_SERVICE_KEY로 초단기실황(getUltraSrtNcst)을 조회해 DB에 적재한다.
온도 트렌드(최근 24시간)도 같은 API를 시간대별로 조회해 만든다.
조회에 실패하면 마지막 성공 데이터(메모리, 없으면 DB 최신 행)를 stale=True로 돌려준다.
"""
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import unquote

import requests
from fastapi import HTTPException
from pydantic import BaseModel

from . import database
from .agent_log import KST, log

# 기본 위치: 서울 (nx, ny는 기상청 격자 좌표)
LOCATION = {"name": "서울", "nx": 55, "ny": 127}

KMA_BASE_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"
SOURCE = "Korea Meteorological Administration (KMA)"

# 기상청 강수형태(PTY) 코드
KMA_PTY = {
    "0": "강수 없음", "1": "비", "2": "비/눈", "3": "눈",
    "5": "빗방울", "6": "빗방울/눈날림", "7": "눈날림",
}
# 기상청 하늘상태(SKY) 코드
KMA_SKY = {"1": "맑음", "3": "구름많음", "4": "흐림"}

class TrendPoint(BaseModel):
    time: str
    temperature: float


class Weather(BaseModel):
    location: str
    temperature: float
    condition: str
    humidity: Optional[float] = None
    wind_speed: Optional[float] = None  # m/s
    observed_at: Optional[str] = None  # DB 폴백은 관측 시각을 알 수 없다.
    source: str
    trend: list[TrendPoint] = []
    saved_at: Optional[str] = None  # 데이터를 수신(저장)한 시각
    stale: bool = False  # True면 새 조회에 실패해 보여주는 이전 데이터
    stale_reason: Optional[str] = None


CACHE_TTL = 300  # 초
RETRY_INTERVAL = 60  # 초. 실패 후 이 시간 동안은 자동 요청으로 기상청을 다시 호출하지 않는다.
DB_SOURCE = "weather_logs.db 저장 기록"  # DB에는 원 출처 열이 없다.
_cache: dict = {"data": None, "record": None, "at": 0.0}
_failure: dict = {"reason": None, "at": 0.0}
_lock = threading.Lock()
_history: dict = {}  # 지난 시각의 기온은 바뀌지 않으므로 한 번만 조회한다.


def _kma_items(service_key: str, operation: str, base: datetime, base_time: str) -> list[dict]:
    """기상청 단기예보 서비스를 호출해 item 목록을 반환한다."""
    res = requests.get(f"{KMA_BASE_URL}/{operation}", params={
        "serviceKey": unquote(service_key),  # 인코딩/디코딩 키 모두 허용
        "pageNo": 1,
        "numOfRows": 100,
        "dataType": "JSON",
        "base_date": base.strftime("%Y%m%d"),
        "base_time": base_time,
        "nx": LOCATION["nx"],
        "ny": LOCATION["ny"],
    }, timeout=8)
    res.raise_for_status()
    response = res.json()["response"]
    if response["header"]["resultCode"] != "00":
        raise ValueError(response["header"]["resultMsg"])
    return response["body"]["items"]["item"]


def fetch_kma_sky(service_key: str) -> Optional[str]:
    """초단기예보에서 가장 가까운 시각의 하늘상태를 가져온다. (실황에는 하늘상태가 없다)"""
    # 매시 30분 발표분은 45분 이후에 제공된다.
    base = datetime.now(KST) - timedelta(minutes=45)
    items = _kma_items(service_key, "getUltraSrtFcst", base, base.strftime("%H30"))
    sky = sorted(
        (i for i in items if i["category"] == "SKY"),
        key=lambda i: (i["fcstDate"], i["fcstTime"]),
    )
    now = datetime.now(KST).strftime("%Y%m%d%H00")
    upcoming = [i for i in sky if i["fcstDate"] + i["fcstTime"] >= now] or sky
    return KMA_SKY.get(str(upcoming[0]["fcstValue"])) if upcoming else None


def _error_reason(e: Exception) -> str:
    """로그에 남길 오류 요약. 예외 원문의 요청 URL에는 인증키가 있어 쓰지 않는다."""
    if type(e) is ValueError:  # 기상청이 돌려준 결과 메시지
        return str(e)
    status = getattr(getattr(e, "response", None), "status_code", None)
    return f"{type(e).__name__} {status or ''}".strip()


def _user_reason(e: Exception) -> str:
    """화면과 응답에 보여줄 실패 원인. 인증키가 담길 수 있는 예외 원문은 쓰지 않는다."""
    status = getattr(getattr(e, "response", None), "status_code", None)
    if status in (401, 403):
        return f"기상청 HTTP {status}: 인증키 또는 활용신청 확인 필요"
    if status == 429:
        return "기상청 HTTP 429: 요청 제한 초과"
    if status:
        return f"기상청 HTTP {status} 오류"
    if isinstance(e, requests.Timeout):
        return "기상청 응답 시간 초과"
    # JSONDecodeError는 RequestException이기도 하므로 파싱 오류를 먼저 거른다.
    if isinstance(e, (ValueError, KeyError, TypeError, IndexError)):
        return f"기상청 응답 오류 ({_error_reason(e)})"
    return f"기상청 연결 실패 ({type(e).__name__})"


def fetch_kma_ncst(service_key: str, base: datetime) -> dict:
    """초단기실황의 한 시각 값을 {category: 값} 형태로 반환한다."""
    items = _kma_items(service_key, "getUltraSrtNcst", base, base.strftime("%H00"))
    return {i["category"]: i["obsrValue"] for i in items}


def fetch_kma_trend(service_key: str, latest: datetime, latest_temp: float) -> list[dict]:
    """latest까지 최근 24시간의 시간별 기온. 조회에 실패한 시각은 건너뛴다."""
    latest = latest.replace(minute=0, second=0, microsecond=0)
    # 기상청은 최근 1일치 실황만 제공하므로 24시간이 넘은 시각은 요청하지 않는다.
    limit = datetime.now(KST) - timedelta(hours=24)
    hours = [latest - timedelta(hours=n) for n in range(23, -1, -1)]
    hours = [h for h in hours if h > limit]
    _history[latest] = latest_temp

    def load(hour: datetime) -> None:
        try:
            _history[hour] = float(fetch_kma_ncst(service_key, hour)["T1H"])
        except Exception as e:
            log("KMAAgent", f"{hour:%d일 %H시} 실황 조회 실패 ({_error_reason(e)})", "WARN")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(load, [h for h in hours if h not in _history]))

    for old in [h for h in _history if h < hours[0]]:
        del _history[old]
    return [
        {"time": h.strftime("%Y-%m-%dT%H:00"), "temperature": _history[h]}
        for h in hours if h in _history
    ]


def fetch_kma(service_key: str) -> dict:
    """기상청 초단기실황(현재 기온·강수형태·습도·풍속)과 24시간 트렌드를 가져온다."""
    # 매시 정각 관측값은 10분 이후에 제공되므로 15분 여유를 둔다.
    base = datetime.now(KST) - timedelta(minutes=15)
    values = fetch_kma_ncst(service_key, base)
    temperature = float(values["T1H"])

    condition = KMA_PTY.get(str(values.get("PTY")), "알 수 없음")
    if str(values.get("PTY")) == "0":
        # 비·눈이 없을 때는 하늘상태(맑음/구름많음/흐림)를 보여준다.
        try:
            condition = fetch_kma_sky(service_key) or condition
        except Exception as e:
            log("KMAAgent", f"하늘상태 조회 실패 ({_error_reason(e)})", "WARN")

    return {
        "temperature": temperature,
        "condition": condition,
        "humidity": float(values["REH"]) if "REH" in values else None,
        "wind_speed": float(values["WSD"]) if "WSD" in values else None,
        "observed_at": base.strftime("%Y-%m-%d %H:00"),
        "trend": fetch_kma_trend(service_key, base, temperature),
    }


def _fallback(reason: str) -> Weather:
    """마지막 성공 데이터를 stale 표시해 반환한다. 보여줄 데이터가 없으면 503.

    폴백 값은 DB에 다시 적재하지 않는다.
    """
    if _cache["data"]:
        return _cache["data"].model_copy(update={"stale": True, "stale_reason": reason})
    try:
        rows = database.fetch_logs(1)
        if rows:
            return Weather(
                location=LOCATION["name"], source=DB_SOURCE,
                temperature=rows[0]["temperature"], condition=rows[0]["condition"],
                saved_at=rows[0]["timestamp"], stale=True, stale_reason=reason,
            )
    except Exception as e:
        log("DatabaseAgent", f"DB 폴백 조회 실패 ({type(e).__name__})", "ERROR")
    raise HTTPException(503, f"{reason}. 보여줄 이전 데이터가 없습니다.")


def _fail(reason: str) -> tuple[Weather, None]:
    """실패 시각을 기록하고 이전 데이터를 반환한다."""
    _failure.update(reason=reason, at=time.time())
    weather = _fallback(reason)
    log("KMAAgent", f"이전 데이터로 응답 (저장 시각 {weather.saved_at})", "WARN")
    return weather, None


def collect(force: bool = False) -> tuple[Weather, Optional[dict]]:
    """현재 날씨와 DB에 적재된 행을 반환한다.

    기상청에서 새로 수신할 때만 DB에 적재하며(캐시 응답은 제외), 적재에 실패하면 행은 None이다.
    기상청 조회에 실패하면 이전 데이터(stale=True)와 None을, 이전 데이터도 없으면 503.
    force=True(수동 동기화)는 캐시와 재시도 간격을 무시하고 바로 조회한다.
    """
    with _lock:
        if not force:
            if _cache["data"] and time.time() - _cache["at"] < CACHE_TTL:
                return _cache["data"], _cache["record"]
            if _failure["reason"] and time.time() - _failure["at"] < RETRY_INTERVAL:
                return _fallback(_failure["reason"]), None

        key = os.getenv("KMA_SERVICE_KEY")
        if not key:
            log("KMAAgent", f"{SOURCE}: KMA_SERVICE_KEY가 설정되지 않았습니다.", "ERROR")
            return _fail("KMA_SERVICE_KEY가 설정되지 않았습니다")
        try:
            data = fetch_kma(key)
            weather = Weather(
                location=LOCATION["name"], source=SOURCE,
                saved_at=datetime.now(KST).isoformat(timespec="seconds"), **data,
            )
        except Exception as e:
            log("KMAAgent", f"{SOURCE} 호출 실패 ({_error_reason(e)})", "ERROR")
            return _fail(_user_reason(e))
        log("KMAAgent", f"{SOURCE} 초단기실황 수신 완료")
        _failure.update(reason=None, at=0.0)

        record = None
        try:
            record = database.insert_log(weather.temperature, weather.condition)
            weather.saved_at = record["timestamp"]
            log("DatabaseAgent", f"DB 적재 완료 (id={record['id']})")
        except Exception as e:
            log("DatabaseAgent", f"DB 적재 실패 ({type(e).__name__})", "ERROR")

        _cache.update(data=weather, record=record, at=time.time())
        log("DashboardAgent", f"{weather.location} {weather.temperature}°C · {weather.condition}")
        return weather, record

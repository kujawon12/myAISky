"""기상청(KMA) 날씨 연동과 데이터 모델.

환경변수 KMA_SERVICE_KEY로 초단기실황(getUltraSrtNcst)을 조회해 DB에 적재한다.
온도 트렌드(최근 24시간)도 같은 API를 시간대별로 조회해 만든다.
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
    observed_at: str
    source: str
    trend: list[TrendPoint] = []


CACHE_TTL = 300  # 초
_cache: dict = {"data": None, "record": None, "at": 0.0}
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


def collect(force: bool = False) -> tuple[Weather, Optional[dict]]:
    """현재 날씨와 DB에 적재된 행을 반환한다.

    기상청에서 새로 수신할 때만 DB에 적재하며(캐시 응답은 제외), 적재에 실패하면 행은 None이다.
    기상청 조회에 실패하면 503.
    """
    with _lock:
        if not force and _cache["data"] and time.time() - _cache["at"] < CACHE_TTL:
            return _cache["data"], _cache["record"]

        key = os.getenv("KMA_SERVICE_KEY")
        if not key:
            log("KMAAgent", f"{SOURCE}: KMA_SERVICE_KEY가 설정되지 않았습니다.", "ERROR")
            raise HTTPException(503, "KMA_SERVICE_KEY가 설정되지 않았습니다.")
        try:
            data = fetch_kma(key)
        except Exception as e:
            log("KMAAgent", f"{SOURCE} 호출 실패 ({_error_reason(e)})", "ERROR")
            raise HTTPException(503, "기상청 데이터를 가져올 수 없습니다.")
        log("KMAAgent", f"{SOURCE} 초단기실황 수신 완료")

        weather = Weather(location=LOCATION["name"], source=SOURCE, **data)

        record = None
        try:
            record = database.insert_log(weather.temperature, weather.condition)
            log("DatabaseAgent", f"DB 적재 완료 (id={record['id']})")
        except Exception as e:
            log("DatabaseAgent", f"DB 적재 실패 ({type(e).__name__})", "ERROR")

        _cache.update(data=weather, record=record, at=time.time())
        log("DashboardAgent", f"{weather.location} {weather.temperature}°C · {weather.condition}")
        return weather, record

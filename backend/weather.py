"""날씨 소스 연동과 데이터 모델.

환경변수 KMA_SERVICE_KEY가 있으면 기상청 초단기실황, 없거나 실패하면 Open-Meteo를 쓴다.
온도 트렌드(최근 24시간)는 항상 Open-Meteo 값이다.
"""
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import unquote

import requests
from fastapi import HTTPException
from pydantic import BaseModel

from . import database
from .agent_log import KST, log

# 기본 위치: 서울 (nx, ny는 기상청 격자 좌표)
LOCATION = {"name": "서울", "lat": 37.5665, "lon": 126.9780, "nx": 60, "ny": 127}

KMA_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

# 기상청 강수형태(PTY) 코드
KMA_PTY = {
    "0": "강수 없음", "1": "비", "2": "비/눈", "3": "눈",
    "5": "빗방울", "6": "빗방울/눈날림", "7": "눈날림",
}
# Open-Meteo WMO 날씨 코드
WMO = {
    0: "맑음", 1: "대체로 맑음", 2: "구름 조금", 3: "흐림", 45: "안개", 48: "서리 안개",
    51: "약한 이슬비", 53: "이슬비", 55: "강한 이슬비", 56: "어는 이슬비", 57: "강한 어는 이슬비",
    61: "약한 비", 63: "비", 65: "강한 비", 66: "어는 비", 67: "강한 어는 비",
    71: "약한 눈", 73: "눈", 75: "강한 눈", 77: "싸락눈",
    80: "약한 소나기", 81: "소나기", 82: "강한 소나기", 85: "약한 소낙눈", 86: "강한 소낙눈",
    95: "뇌우", 96: "우박 동반 뇌우", 99: "강한 우박 동반 뇌우",
}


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


def fetch_open_meteo() -> dict:
    """Open-Meteo에서 현재 날씨와 최근 24시간 기온을 가져온다."""
    res = requests.get(OPEN_METEO_URL, params={
        "latitude": LOCATION["lat"],
        "longitude": LOCATION["lon"],
        "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m",
        "hourly": "temperature_2m",
        "past_hours": 24,
        "forecast_hours": 1,
        "wind_speed_unit": "ms",
        "timezone": "Asia/Seoul",
    }, timeout=8)
    res.raise_for_status()
    body = res.json()
    current, hourly = body["current"], body["hourly"]
    return {
        "temperature": current["temperature_2m"],
        "condition": WMO.get(current["weather_code"], "알 수 없음"),
        "humidity": current["relative_humidity_2m"],
        "wind_speed": current["wind_speed_10m"],
        "observed_at": current["time"].replace("T", " "),
        "trend": [
            {"time": t, "temperature": v}
            for t, v in zip(hourly["time"], hourly["temperature_2m"])
            if v is not None
        ],
    }


def fetch_kma(service_key: str) -> dict:
    """기상청 초단기실황(현재 기온·강수형태·습도·풍속)을 가져온다."""
    # 매시 정각 관측값은 10분 이후에 제공되므로 15분 여유를 둔다.
    base = datetime.now(KST) - timedelta(minutes=15)
    res = requests.get(KMA_URL, params={
        "serviceKey": unquote(service_key),  # 인코딩/디코딩 키 모두 허용
        "pageNo": 1,
        "numOfRows": 100,
        "dataType": "JSON",
        "base_date": base.strftime("%Y%m%d"),
        "base_time": base.strftime("%H00"),
        "nx": LOCATION["nx"],
        "ny": LOCATION["ny"],
    }, timeout=8)
    res.raise_for_status()
    response = res.json()["response"]
    if response["header"]["resultCode"] != "00":
        raise ValueError(response["header"]["resultMsg"])
    values = {i["category"]: i["obsrValue"] for i in response["body"]["items"]["item"]}
    return {
        "temperature": float(values["T1H"]),
        "condition": KMA_PTY.get(str(values.get("PTY")), "알 수 없음"),
        "humidity": float(values["REH"]) if "REH" in values else None,
        "wind_speed": float(values["WSD"]) if "WSD" in values else None,
        "observed_at": base.strftime("%Y-%m-%d %H:00"),
    }


def collect(force: bool = False) -> tuple[Weather, Optional[dict]]:
    """현재 날씨와 DB에 적재된 행을 반환한다.

    새로 수신할 때만 DB에 적재하며(캐시 응답은 제외), 적재에 실패하면 행은 None이다.
    모든 날씨 소스가 실패하면 503.
    """
    with _lock:
        if not force and _cache["data"] and time.time() - _cache["at"] < CACHE_TTL:
            return _cache["data"], _cache["record"]

        meteo = kma = None
        try:
            meteo = fetch_open_meteo()
            log("WeatherAgent", "Open-Meteo 수신 완료")
        except Exception as e:
            # 예외 원문에는 요청 URL(인증키 포함)이 들어갈 수 있어 종류만 기록한다.
            log("WeatherAgent", f"Open-Meteo 호출 실패 ({type(e).__name__})", "ERROR")

        key = os.getenv("KMA_SERVICE_KEY")
        if key:
            try:
                kma = fetch_kma(key)
                log("KMAAgent", "기상청 초단기실황 수신 완료")
            except Exception as e:
                log("KMAAgent", f"기상청 호출 실패 ({type(e).__name__}), 대체 소스 사용", "WARN")

        if kma:
            data = {**kma, "source": "기상청", "trend": meteo["trend"] if meteo else []}
        elif meteo:
            data = {**meteo, "source": "Open-Meteo"}
        else:
            raise HTTPException(503, "날씨 데이터를 가져올 수 없습니다.")

        weather = Weather(location=LOCATION["name"], **data)

        record = None
        try:
            record = database.insert_log(weather.temperature, weather.condition)
            log("DatabaseAgent", f"DB 적재 완료 (id={record['id']})")
        except Exception as e:
            log("DatabaseAgent", f"DB 적재 실패 ({type(e).__name__})", "ERROR")

        _cache.update(data=weather, record=record, at=time.time())
        log("DashboardAgent", f"{weather.location} {weather.temperature}°C · {weather.condition}")
        return weather, record

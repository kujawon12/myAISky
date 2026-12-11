"""myAISky - AI Weather & Agent Monitoring Dashboard (FastAPI)

날씨 소스
  1) 환경변수 KMA_SERVICE_KEY(공공데이터포털 인증키)가 있으면 기상청 초단기실황
  2) 키가 없거나 호출이 실패하면 Open-Meteo(키 불필요)
  온도 트렌드(최근 24시간)는 항상 Open-Meteo 값을 사용한다.
"""
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
KST = timezone(timedelta(hours=9))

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


app = FastAPI(title="myAISky", description="AI Weather & Agent Monitoring Dashboard")
app.mount("/images", StaticFiles(directory=BASE_DIR / "images"), name="images")

LOGS: deque = deque(maxlen=100)
CACHE_TTL = 300  # 초
_cache: dict = {"data": None, "at": 0.0}
_lock = threading.Lock()


def log(agent: str, message: str, level: str = "INFO") -> None:
    LOGS.append({
        "time": datetime.now(KST).strftime("%H:%M:%S"),
        "agent": agent, "level": level, "message": message,
    })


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


def get_weather(force: bool = False) -> Weather:
    """캐시를 거쳐 현재 날씨를 반환한다. 모든 소스가 실패하면 503."""
    with _lock:
        if not force and _cache["data"] and time.time() - _cache["at"] < CACHE_TTL:
            return _cache["data"]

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
        _cache.update(data=weather, at=time.time())
        log("DashboardAgent", f"{weather.location} {weather.temperature}°C · {weather.condition}")
        return weather


@app.get("/api/weather", response_model=Weather)
def api_weather():
    return get_weather()


@app.post("/api/sync", response_model=Weather)
def api_sync():
    log("ManualControl", "수동 데이터 동기화 요청")
    return get_weather(force=True)


@app.get("/api/logs")
def api_logs():
    return list(LOGS)


@app.get("/api/report", response_class=PlainTextResponse)
def api_report():
    w = get_weather()
    temps = [p.temperature for p in w.trend]
    lines = [
        "# myAISky 날씨 리포트",
        "",
        f"- 생성 시각: {datetime.now(KST):%Y-%m-%d %H:%M} (KST)",
        f"- 지역: {w.location}",
        f"- 관측 시각: {w.observed_at} ({w.source})",
        f"- 기온: {w.temperature}°C / {w.condition}",
        f"- 습도: {w.humidity if w.humidity is not None else '-'}%",
        f"- 풍속: {w.wind_speed if w.wind_speed is not None else '-'} m/s",
    ]
    if temps:
        lines.append(
            f"- 최근 24시간(Open-Meteo): 최저 {min(temps)}°C, 최고 {max(temps)}°C, "
            f"평균 {sum(temps) / len(temps):.1f}°C"
        )
    log("ReportAgent", "리포트 생성 완료")
    filename = f"myAISky_report_{datetime.now(KST):%Y%m%d_%H%M}.md"
    return PlainTextResponse(
        "\n".join(lines) + "\n",
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>myAISky</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: "Pretendard", "Segoe UI", "Malgun Gothic", sans-serif;
    color: #26304a; min-height: 100vh; padding: 32px 20px;
    background-color: #dfe9f5;
    background-image: url("/images/sky.jpg");
    background-size: cover; background-position: center; background-attachment: fixed;
  }
  .container {
    max-width: 1100px; margin: 0 auto; padding: 28px;
    background: rgba(248, 245, 238, .95); border-radius: 24px;
    box-shadow: 0 20px 50px rgba(38, 48, 74, .22);
  }
  header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; flex-wrap: wrap; }
  h1 { font-size: 32px; letter-spacing: -.5px; }
  .sub, .muted { color: #6b6f7d; font-size: 14px; }
  .badge {
    display: inline-flex; align-items: center; gap: 8px; padding: 8px 14px; border-radius: 999px;
    background: #e5f2e6; color: #1f6b32; font-size: 13px; font-weight: 600;
  }
  .badge::before { content: ""; width: 8px; height: 8px; border-radius: 50%; background: #2e9e4b; }
  .card { background: #fff; border-radius: 16px; padding: 18px; box-shadow: 0 4px 14px rgba(38, 48, 74, .08); }
  .stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; margin: 24px 0 14px; }
  .value { font-size: 28px; font-weight: 700; margin-top: 6px; }
  .main { display: grid; grid-template-columns: 3fr 2fr; gap: 14px; }
  h2 { font-size: 16px; margin-bottom: 10px; }
  #chart { width: 100%; height: auto; display: block; margin-top: 10px; }
  #chart text { font-size: 12px; fill: #6b6f7d; }
  details { margin-top: 8px; font-size: 13px; }
  .table-wrap { max-height: 160px; overflow: auto; }
  table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
  td { padding: 4px 0; border-bottom: 1px solid #eee; }
  td + td { text-align: right; }
  .logs { background: #23262d; color: #d8dbe2; display: flex; flex-direction: column; }
  #logs {
    list-style: none; overflow: auto; height: 320px; flex: 1 0 320px;
    font: 12px/1.7 Consolas, "D2Coding", monospace;
  }
  #logs .WARN { color: #f2c66d; }
  #logs .ERROR { color: #ff8f85; }
  .panel { margin-top: 14px; display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
  .panel h2 { margin: 0 auto 0 0; }
  button {
    border: 0; border-radius: 10px; padding: 11px 18px; font: inherit; font-weight: 600;
    cursor: pointer; background: #2a5db0; color: #fff;
  }
  button.alt { background: #e9e4d8; color: #26304a; }
  button:disabled { opacity: .5; cursor: wait; }
  @media (max-width: 800px) {
    .stats { grid-template-columns: repeat(2, 1fr); }
    .main { grid-template-columns: 1fr; }
    .container { padding: 18px; }
  }
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>myAISky</h1>
      <p class="sub">AI Weather &amp; Agent Monitoring Dashboard</p>
    </div>
    <span class="badge">24/7 Sandbox Active</span>
  </header>

  <section class="stats">
    <div class="card"><div class="muted">현재 기온</div><div class="value" id="temp">--</div></div>
    <div class="card"><div class="muted">날씨 상태</div><div class="value" id="cond">--</div></div>
    <div class="card"><div class="muted">습도</div><div class="value" id="hum">--</div></div>
    <div class="card"><div class="muted">풍속</div><div class="value" id="wind">--</div></div>
  </section>

  <section class="main">
    <div class="card">
      <h2>실시간 기상 데이터 분석 · 온도 트렌드</h2>
      <p class="muted" id="meta">불러오는 중…</p>
      <p id="summary"></p>
      <svg id="chart" viewBox="0 0 600 220" role="img" aria-label="최근 24시간 기온 추이 (°C)"></svg>
      <details><summary>표로 보기</summary><div class="table-wrap"><table id="table"></table></div></details>
    </div>
    <div class="card logs">
      <h2>AI 에이전트 실시간 로그</h2>
      <ul id="logs"></ul>
    </div>
  </section>

  <section class="card panel">
    <h2>Manual Control Panel</h2>
    <span class="muted" id="status" role="status"></span>
    <button id="sync">데이터 동기화</button>
    <button id="report" class="alt">리포트 생성</button>
  </section>
</div>

<script>
const $ = id => document.getElementById(id);
const NS = "http://www.w3.org/2000/svg";

function el(tag, attrs, text) {
  const node = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  if (text !== undefined) node.textContent = text;
  return node;
}

function drawChart(points) {
  const svg = $("chart"), table = $("table");
  svg.replaceChildren();
  table.replaceChildren();
  if (points.length < 2) {
    svg.append(el("text", { x: 300, y: 110, "text-anchor": "middle" }, "트렌드 데이터가 없습니다."));
    return;
  }
  const temps = points.map(p => p.temperature);
  const lo = Math.floor(Math.min(...temps)) - 1, hi = Math.ceil(Math.max(...temps)) + 1;
  const x = i => 40 + i * 545 / (points.length - 1);
  const y = t => 185 - (t - lo) * 170 / (hi - lo);

  for (const t of [lo, (lo + hi) / 2, hi]) {
    svg.append(el("line", { x1: 40, x2: 585, y1: y(t), y2: y(t), stroke: "#e7e5df" }));
    svg.append(el("text", { x: 32, y: y(t) + 4, "text-anchor": "end" }, +t.toFixed(1) + "°"));
  }
  for (let i = points.length - 1; i >= 0; i -= 6) {
    svg.append(el("text", { x: x(i), y: 208, "text-anchor": "middle" }, points[i].time.slice(11, 16)));
  }
  svg.append(el("polyline", {
    points: points.map((p, i) => x(i) + "," + y(p.temperature)).join(" "),
    fill: "none", stroke: "#2a5db0", "stroke-width": 2, "stroke-linejoin": "round"
  }));
  const width = 545 / (points.length - 1);
  points.forEach((p, i) => {
    const label = p.time.slice(5).replace("T", " ") + " · " + p.temperature + "°C";
    const dot = el("circle", { cx: x(i), cy: y(p.temperature), r: 4, fill: "#2a5db0", opacity: 0 });
    const hit = el("rect", { x: x(i) - width / 2, y: 0, width: width, height: 190, fill: "transparent" });
    hit.append(el("title", {}, label));
    hit.onmouseenter = () => dot.setAttribute("opacity", 1);
    hit.onmouseleave = () => dot.setAttribute("opacity", 0);
    svg.append(dot, hit);

    const row = table.insertRow();
    row.insertCell().textContent = p.time.replace("T", " ");
    row.insertCell().textContent = p.temperature + "°C";
  });
}

function render(w) {
  $("temp").textContent = w.temperature + "°C";
  $("cond").textContent = w.condition;
  $("hum").textContent = w.humidity === null ? "-" : w.humidity + "%";
  $("wind").textContent = w.wind_speed === null ? "-" : w.wind_speed + " m/s";
  $("meta").textContent = w.location + " · " + w.observed_at + " 기준 · 현재값 " + w.source + " · 트렌드 Open-Meteo";
  const t = w.trend.map(p => p.temperature);
  $("summary").textContent = t.length
    ? "최근 24시간 최저 " + Math.min(...t) + "°C / 최고 " + Math.max(...t) + "°C"
    : "";
  drawChart(w.trend);
}

async function loadLogs() {
  try {
    const logs = await (await fetch("/api/logs")).json();
    $("logs").replaceChildren(...logs.reverse().map(l => {
      const li = document.createElement("li");
      li.className = l.level;
      li.textContent = `[${l.time}] ${l.agent}: ${l.message}`;
      return li;
    }));
  } catch { $("status").textContent = "서버에 연결할 수 없습니다."; }
}

async function loadWeather(url = "/api/weather", method = "GET") {
  try {
    const res = await fetch(url, { method });
    if (!res.ok) throw new Error();
    render(await res.json());
    $("status").textContent = "업데이트 " + new Date().toLocaleTimeString("ko-KR");
  } catch {
    $("status").textContent = "날씨 데이터를 가져오지 못했습니다.";
    $("meta").textContent = "데이터 없음";
  }
  await loadLogs();
}

$("sync").onclick = async () => {
  $("sync").disabled = true;
  await loadWeather("/api/sync", "POST");
  $("sync").disabled = false;
};
$("report").onclick = () => {
  location.href = "/api/report";
  setTimeout(loadLogs, 1500);
};

loadWeather();
setInterval(loadLogs, 5000);
setInterval(loadWeather, 300000);
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return DASHBOARD_HTML


log("System", "myAISky 서버 시작")

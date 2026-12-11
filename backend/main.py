"""myAISky - AI Weather & Agent Monitoring Dashboard (FastAPI 진입점)

실행(프로젝트 루트에서): uvicorn backend.main:app --reload
"""
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import database
from .agent_log import KST, LOGS, log
from .weather import Weather, collect

ROOT_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = ROOT_DIR / "frontend"


def load_env(path: Path = ROOT_DIR / ".env") -> None:
    """.env 파일의 KEY=VALUE를 환경변수로 읽는다. 이미 설정된 환경변수가 우선한다."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and not name.startswith("#"):
            os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


load_env()  # 인증키(KMA_SERVICE_KEY)는 코드에 적지 않고 환경변수에서 읽는다.


class WeatherLog(BaseModel):
    id: int
    temperature: float
    condition: str
    timestamp: str


@asynccontextmanager
async def lifespan(_: FastAPI):
    database.init_db()
    log("System", "myAISky 서버 시작")
    yield


app = FastAPI(
    title="myAISky",
    description="AI Weather & Agent Monitoring Dashboard",
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


@app.get("/", include_in_schema=False)
def dashboard():
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/api/weather", response_model=Weather)
def api_weather():
    return collect()[0]


@app.post("/api/sync", response_model=Weather)
def api_sync():
    log("ManualControl", "수동 데이터 동기화 요청")
    return collect(force=True)[0]


@app.get("/api/weather/logs", response_model=list[WeatherLog])
def api_weather_logs(limit: int = Query(50, ge=1, le=1000)):
    """적재된 기상 기록 조회 (최신순)."""
    return database.fetch_logs(limit)


@app.post("/api/weather/logs", response_model=WeatherLog, status_code=201)
def api_create_weather_log():
    """현재 날씨를 새로 받아 DB에 적재하고, 저장된 행을 반환한다."""
    weather, record = collect(force=True)
    if weather.stale:  # 이전 데이터는 새로 적재하지 않으므로 성공으로 응답하지 않는다.
        raise HTTPException(503, f"{weather.stale_reason}. 새 데이터를 적재하지 못했습니다.")
    if record is None:
        raise HTTPException(502, "기상청 데이터를 DB에 적재하지 못했습니다. /api/logs를 확인하세요.")
    return record


@app.get("/api/logs")
def api_logs():
    return list(LOGS)


@app.get("/api/report", response_class=PlainTextResponse)
def api_report():
    w, _ = collect()
    temps = [p.temperature for p in w.trend]
    lines = [
        "# myAISky 날씨 리포트",
        "",
        f"- 생성 시각: {datetime.now(KST):%Y-%m-%d %H:%M} (KST)",
        f"- 지역: {w.location}",
        f"- 관측 시각: {w.observed_at or '알 수 없음'} ({w.source})",
        f"- 저장 시각: {w.saved_at}",
        f"- 기온: {w.temperature}°C / {w.condition}",
        f"- 습도: {w.humidity if w.humidity is not None else '-'}%",
        f"- 풍속: {w.wind_speed if w.wind_speed is not None else '-'} m/s",
    ]
    if w.stale:
        lines.insert(2, f"> 주의: 이전 데이터입니다. 최신 조회 실패 ({w.stale_reason})\n")
    if temps:
        lines.append(
            f"- 최근 24시간({w.source}): 최저 {min(temps)}°C, 최고 {max(temps)}°C, "
            f"평균 {sum(temps) / len(temps):.1f}°C"
        )
    log("ReportAgent", "리포트 생성 완료")
    filename = f"myAISky_report_{datetime.now(KST):%Y%m%d_%H%M}.md"
    return PlainTextResponse(
        "\n".join(lines) + "\n",
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

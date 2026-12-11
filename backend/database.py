"""SQLite 적재 허브 (backend/weather_logs.db)."""
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .agent_log import KST

DB_PATH = Path(__file__).resolve().parent / "weather_logs.db"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """DB 파일과 테이블이 없으면 만든다."""
    # closing()은 연결을 닫고, 안쪽의 `with conn`은 커밋/롤백을 처리한다.
    with closing(_connect()) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS weather_logs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                temperature REAL NOT NULL,
                condition   TEXT NOT NULL,
                timestamp   TEXT NOT NULL
            )
            """
        )


def insert_log(temperature: float, condition: str) -> dict:
    timestamp = datetime.now(KST).isoformat(timespec="seconds")
    with closing(_connect()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO weather_logs (temperature, condition, timestamp) VALUES (?, ?, ?)",
            (temperature, condition, timestamp),
        )
    return {
        "id": cur.lastrowid, "temperature": temperature,
        "condition": condition, "timestamp": timestamp,
    }


def fetch_logs(limit: int = 50) -> list[dict]:
    """최신 기록부터 limit건을 반환한다."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT id, temperature, condition, timestamp FROM weather_logs "
            "ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]

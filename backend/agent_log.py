"""대시보드의 'AI 에이전트 실시간 로그' 패널에 보여줄 메모리 로그."""
from collections import deque
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
LOGS: deque = deque(maxlen=100)


def log(agent: str, message: str, level: str = "INFO") -> None:
    LOGS.append({
        "time": datetime.now(KST).strftime("%H:%M:%S"),
        "agent": agent, "level": level, "message": message,
    })

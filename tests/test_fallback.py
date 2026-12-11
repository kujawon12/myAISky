"""기상청 실패 시 캐시 폴백 검증. 실제 API와 weather_logs.db는 쓰지 않는다.

실행(프로젝트 루트에서): .venv/Scripts/python -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException  # noqa: E402

from backend import agent_log, database, main, weather  # noqa: E402

FAKE_KEY = "TEST-FAKE-KEY"


def response(status=200, items=None, text=None):
    """requests.get이 돌려주는 실제 Response 객체를 만든다."""
    res = requests.Response()
    res.status_code = status
    res.url = f"https://example.invalid/?serviceKey={FAKE_KEY}"
    if text is None:
        import json
        text = json.dumps({"response": {
            "header": {"resultCode": "00", "resultMsg": "OK"},
            "body": {"items": {"item": items or []}},
        }})
    res._content = text.encode()
    return res


def kma_ok(url, **_):
    if url.endswith("getUltraSrtNcst"):
        values = {"T1H": "3.5", "PTY": "1", "REH": "60", "WSD": "2.0"}
        return response(items=[{"category": k, "obsrValue": v} for k, v in values.items()])
    return response(items=[])


FAILURES = {
    "401": (dict(return_value=response(401)), "401"),
    "403": (dict(return_value=response(403)), "403"),
    "429": (dict(return_value=response(429)), "429"),
    "500": (dict(return_value=response(500)), "500"),
    "timeout": (dict(side_effect=requests.Timeout()), "시간 초과"),
    "connection": (dict(side_effect=requests.ConnectionError()), "연결 실패"),
    "not json": (dict(return_value=response(text="<xml/>")), "응답 오류"),
    "missing field": (dict(return_value=response(text="{}")), "응답 오류"),
    "no T1H": (dict(return_value=response(items=[])), "응답 오류"),
}


class FallbackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (
            mock.patch.object(database, "DB_PATH", Path(tmp.name) / "test.db"),
            mock.patch.dict(os.environ, {"KMA_SERVICE_KEY": FAKE_KEY}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        database.init_db()
        self.reset()

    def reset(self):
        """서버를 새로 켠 상태로 만든다."""
        weather._cache.update(data=None, record=None, at=0.0)
        weather._failure.update(reason=None, at=0.0)
        weather._history.clear()
        agent_log.LOGS.clear()

    def kma(self, **behavior):
        return mock.patch.object(weather.requests, "get", **(behavior or {"side_effect": kma_ok}))

    def succeed(self):
        with self.kma():
            return weather.collect(force=True)

    def test_success_is_fresh_and_saved(self):
        data, record = self.succeed()
        self.assertFalse(data.stale)
        self.assertEqual(data.saved_at, record["timestamp"])
        self.assertEqual(len(database.fetch_logs()), 1)

    def test_memory_fallback_for_each_failure(self):
        good, _ = self.succeed()
        for name, (behavior, expected) in FAILURES.items():
            with self.subTest(name), self.kma(**behavior):
                data, record = weather.collect(force=True)
                self.assertTrue(data.stale)
                self.assertIn(expected, data.stale_reason)
                self.assertIsNone(record)
                self.assertEqual(
                    (data.temperature, data.observed_at, data.saved_at, data.trend),
                    (good.temperature, good.observed_at, good.saved_at, good.trend),
                )
        self.assertEqual(len(database.fetch_logs()), 1)  # 폴백 값은 적재하지 않는다.
        self.assertFalse(weather._cache["data"].stale)  # 원본 캐시는 바뀌지 않는다.
        self.assertNotIn(FAKE_KEY, str(list(agent_log.LOGS)))

    def test_missing_key_uses_fallback(self):
        self.succeed()
        os.environ["KMA_SERVICE_KEY"] = ""
        with self.kma() as get:
            data, _ = weather.collect(force=True)
        self.assertTrue(data.stale)
        self.assertIn("KMA_SERVICE_KEY", data.stale_reason)
        get.assert_not_called()

    def test_db_fallback_after_restart_uses_latest_row(self):
        database.insert_log(1.0, "맑음")
        latest = database.insert_log(2.0, "흐림")
        with self.kma(return_value=response(403)):
            data = main.api_weather()
        self.assertTrue(data.stale)
        self.assertEqual((data.temperature, data.condition), (2.0, "흐림"))
        self.assertEqual(data.saved_at, latest["timestamp"])
        self.assertEqual(data.source, weather.DB_SOURCE)
        self.assertIsNone(data.observed_at)
        self.assertIsNone(data.humidity)
        self.assertIsNone(data.wind_speed)
        self.assertEqual(data.trend, [])
        self.assertEqual(len(database.fetch_logs()), 2)

    def test_no_data_stays_503(self):
        for name, (behavior, expected) in FAILURES.items():
            self.reset()
            with self.subTest(name), self.kma(**behavior):
                with self.assertRaises(HTTPException) as ctx:
                    weather.collect()
                self.assertEqual(ctx.exception.status_code, 503)
                self.assertIn(expected, ctx.exception.detail)
                self.assertNotIn(FAKE_KEY, ctx.exception.detail)
        self.assertEqual(database.fetch_logs(), [])

    def test_unreadable_db_stays_503_and_is_logged(self):
        database.DB_PATH.write_bytes(b"not a database" * 100)
        with self.kma(return_value=response(403)):
            with self.assertRaises(HTTPException) as ctx:
                weather.collect()
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertIn("DB 폴백 조회 실패", str(list(agent_log.LOGS)))

    def test_retry_interval(self):
        database.insert_log(2.0, "흐림")
        with self.kma(return_value=response(403)) as get:
            weather.collect()
            self.assertTrue(weather.collect()[0].stale)
            self.assertEqual(get.call_count, 1)  # 간격 안의 자동 요청은 호출하지 않는다.
            main.api_sync()
            self.assertEqual(get.call_count, 2)  # 수동 동기화는 바로 시도한다.
            weather._failure["at"] -= weather.RETRY_INTERVAL
            weather.collect()
            self.assertEqual(get.call_count, 3)

    def test_recovery_clears_stale(self):
        database.insert_log(2.0, "흐림")
        with self.kma(return_value=response(403)):
            weather.collect()
        weather._failure["at"] -= weather.RETRY_INTERVAL
        with self.kma():
            data, record = weather.collect()
        self.assertFalse(data.stale)
        self.assertIsNotNone(record)
        self.assertIsNone(weather._failure["reason"])

    def test_post_logs_errors_without_new_data(self):
        self.succeed()
        with self.kma(return_value=response(403)):
            with self.assertRaises(HTTPException) as ctx:
                main.api_create_weather_log()
        self.assertEqual(ctx.exception.status_code, 503)
        with self.kma(), mock.patch.object(database, "insert_log", side_effect=OSError):
            with self.assertRaises(HTTPException) as ctx:
                main.api_create_weather_log()
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertEqual(len(database.fetch_logs()), 1)

    def test_report_marks_previous_data(self):
        database.insert_log(2.0, "흐림")
        with self.kma(return_value=response(403)):
            body = main.api_report().body.decode()
        self.assertIn("이전 데이터", body)
        self.assertIn("저장 시각", body)
        self.assertIn("관측 시각: 알 수 없음", body)


if __name__ == "__main__":
    unittest.main()

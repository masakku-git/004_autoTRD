"""src/data/market_calendar.py: 米国の取引日判定（2026-12-08 に本番 OpenD で確認した応答を使う）"""
import sys
from contextlib import contextmanager
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import src.data.market_calendar as cal
from src.data.fetcher import PriceFetchError

# 11/26 感謝祭は含まれず、11/27 は短縮取引
NOV = [
    {"time": "2026-11-25", "trade_date_type": "WHOLE"},
    {"time": "2026-11-27", "trade_date_type": "MORNING"},
    {"time": "2026-11-30", "trade_date_type": "WHOLE"},
]


@pytest.fixture
def api(monkeypatch):
    """OpenD の応答を差し替える。state["reply"] が例外なら接続失敗を表す。"""
    state = {"reply": (0, NOV), "calls": [], "notices": []}

    class Ctx:
        def request_trading_days(self, market=None, start=None, end=None, code=None):
            state["calls"].append((market, start, end))
            ret, data = state["reply"]
            if ret == 0:
                data = [r for r in data if start <= r["time"] <= end]
            return ret, data

    @contextmanager
    def fake_ctx():
        if isinstance(state["reply"], Exception):
            raise state["reply"]
        yield Ctx()

    monkeypatch.setitem(
        sys.modules, "moomoo",
        SimpleNamespace(RET_OK=0, TradeDateMarket=SimpleNamespace(US="US")),
    )
    monkeypatch.setattr(cal, "moomoo_quote_ctx", fake_ctx)
    monkeypatch.setattr(cal.settings, "dry_run", False)
    monkeypatch.setattr(
        cal, "send_notification", lambda t, m, level="info": state["notices"].append((t, level))
    )
    return state


@pytest.mark.parametrize("d, expected", [
    (date(2026, 11, 25), True),
    (date(2026, 11, 26), False),  # 感謝祭
    (date(2026, 11, 27), True),   # 短縮取引日は実行する
    (date(2026, 11, 30), True),
])
def test_holiday_and_trading_days(api, d, expected):
    assert cal.is_us_market_day(d) is expected
    assert api["calls"][0][0] == "US"
    assert api["notices"] == []


def test_weekend_is_closed_without_query(api):
    assert cal.is_us_market_day(date(2026, 11, 28)) is False
    assert api["calls"] == []


@pytest.mark.parametrize("reply", [
    (-1, "network error"),                   # API がエラーを返す
    (0, []),                                 # 期間全体が空（カレンダー欠落）
    (0, NOV[:1]),                            # 当日より前までしか無い
    PriceFetchError("OpenD に接続できない"),
])
def test_query_failure_continues_as_trading_day(api, reply):
    """照会に失敗した日は休みとみなさない（損切りを止めない）。警告は送る。"""
    api["reply"] = reply
    assert cal.is_us_market_day(date(2026, 11, 26)) is True
    assert [level for _, level in api["notices"]] == ["warning"]


def test_dry_run_does_not_query(api, monkeypatch):
    monkeypatch.setattr(cal.settings, "dry_run", True)
    assert cal.is_us_market_day(date(2026, 11, 26)) is True
    assert api["calls"] == []


def test_today_us_uses_eastern_date(monkeypatch):
    """日本時間 11/27 03:00 は、米国ではまだ 11/26（感謝祭）。"""
    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 27, 3, 0, tzinfo=ZoneInfo("Asia/Tokyo")).astimezone(tz)

    monkeypatch.setattr(cal, "datetime", FakeDatetime)
    assert cal.today_us() == date(2026, 11, 26)


DEC = [{"time": f"2026-12-{n}", "trade_date_type": "WHOLE"} for n in (23, 24, 28, 29, 30, 31)]


def test_new_year_calendar_not_published_yet_continues(api):
    """年初の取引日に新年分のカレンダーが未反映でも、祝日と誤判定して損切りを止めない。"""
    api["reply"] = (0, DEC)
    assert cal.is_us_market_day(date(2027, 1, 4)) is True
    assert [level for _, level in api["notices"]] == ["warning"]


def test_new_years_day_is_holiday_when_calendar_is_published(api):
    api["reply"] = (0, DEC + [{"time": "2027-01-04", "trade_date_type": "WHOLE"}])
    assert cal.is_us_market_day(date(2027, 1, 1)) is False
    assert api["notices"] == []


def test_year_end_query_stays_within_the_year(api):
    """提供範囲（その年の12/31まで）を超えて照会しない。クリスマスは祝日と判定できる。"""
    api["reply"] = (0, DEC)
    assert cal.is_us_market_day(date(2026, 12, 25)) is False
    assert cal.is_us_market_day(date(2026, 12, 31)) is True
    assert [end for _, _, end in api["calls"]] == ["2026-12-31", "2026-12-31"]
    assert api["notices"] == []

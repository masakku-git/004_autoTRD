"""ユーティリティ（JST/UTC日時取得）"""
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo


def now_jst() -> datetime:
    return datetime.now(ZoneInfo("Asia/Tokyo"))


def utcnow() -> datetime:
    """Naive UTC now（datetime.utcnow() のPython 3.12非推奨対応）。

    DBのtimestamp列（timezoneなし）および既存のnaive datetime演算と互換を
    保つため、tzinfoを外したUTC時刻を返す。
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def today_jst() -> date:
    return now_jst().date()

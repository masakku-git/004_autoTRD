"""米国市場の取引日判定（moomoo の取引日カレンダーを照会し、祝日は日次実行を止める）"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from config.settings import settings
from src.data.fetcher import US_MARKET_TZ, moomoo_quote_ctx
from src.notify.notifier import send_notification
from src.utils.logger import logger

# 当日だけでなく先の日付まで照会する。当日が一覧に無いとき、後の取引日が載っていれば
# 「祝日」、載っていなければ「カレンダーが当日まで届いていない」と区別するため。
CALENDAR_LOOKAHEAD_DAYS = 10


def today_us() -> date:
    """米東部時間の今日。障害復旧後に日本時間の深夜に走っても、米国の取引日で判定する。"""
    return datetime.now(US_MARKET_TZ).date()


def fetch_us_trading_days(start: date, end: date) -> set[str]:
    """start〜end（両端含む）の米国の取引日を "YYYY-MM-DD" の集合で返す。失敗時は例外。

    土日・祝日は含まれない。短縮取引日は含まれる（trade_date_type=MORNING）。
    臨時休場は反映されない（公式ドキュメントに明記）。
    https://openapi.moomoo.com/moomoo-api-doc/en/quote/request-trading-days.html
    """
    from moomoo import RET_OK, TradeDateMarket

    with moomoo_quote_ctx() as ctx:
        ret, data = ctx.request_trading_days(
            market=TradeDateMarket.US, start=start.isoformat(), end=end.isoformat()
        )
    if ret != RET_OK:
        raise RuntimeError(f"request_trading_days failed: {data}")
    return {row["time"][:10] for row in data}


def _query_is_trading_day(d: date) -> bool:
    """カレンダーで d が取引日かを判定する。祝日と言い切れないときは例外。

    未来のカレンダーはその年の12/31までしか提供されない。年明けに新年分の反映が遅れると
    取引日でも一覧に載らないため、「載っていない＝祝日」とは扱わない。
    米国の祝日の後には年内に必ず取引日があるので、本物の祝日はこの方法で判定できる。
    """
    end = min(d + timedelta(days=CALENDAR_LOOKAHEAD_DAYS), date(d.year, 12, 31))
    days = fetch_us_trading_days(d, end)
    today = d.isoformat()
    if today in days:
        return True
    if any(day > today for day in days):
        return False
    raise RuntimeError(f"カレンダーに {d} 以降の取引日がありません（{d}〜{end} を照会）")


def is_us_market_day(d: date | None = None) -> bool:
    """d（既定は米東部時間の今日）が米国市場の取引日か。

    照会に失敗したときは休みとみなさず、平日なら取引日として扱う。取引日に損切りが
    止まるほうが、祝日に実行してしまうより危険なため。
    """
    d = d or today_us()
    if d.weekday() >= 5:  # 5=土, 6=日
        return False
    if settings.dry_run:  # OpenD の無い環境でも動かせるよう、照会しない
        return True
    try:
        return _query_is_trading_day(d)
    except Exception as e:
        logger.warning(f"米国の取引日を照会できないため、平日として続行: {type(e).__name__}: {e}")
        send_notification(
            "米国の取引日を確認できません",
            f"{d} が米国の祝日かどうかを moomoo に照会できませんでした。\n"
            "損切りを止めないため、取引日とみなして日次実行を続けます。\n\n"
            f"{type(e).__name__}: {e}",
            level="warning",
        )
        return True

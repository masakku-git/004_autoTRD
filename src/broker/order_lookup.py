"""発注結果が不明な注文を moomoo に照会して確定させる。

タイムアウト等で「失敗」になった注文が、実際には受け付けられていることがある（2026-06-26 GE）。
発注時に remark へ自前の注文IDを入れておき、注文一覧の remark と突き合わせて判定する。
remark は最大64バイトで、注文一覧にそのまま返る（公式）:
https://openapi.moomoo.com/moomoo-api-doc/en/trade/place-order.html
"""
from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError

from config.settings import settings
from src.utils.logger import logger

LOOKUP_TIMEOUT = 30  # seconds
LOOKUP_ATTEMPTS = 3  # 結果不明のときの照会回数（受付が一覧に出るまでの遅れを見込む）
LOOKUP_INTERVAL_SEC = 3

# これ以上約定しない（終了した）注文の状態。CANCELLED_PART のように、終了までに一部が
# 約定していることがあるため、株が動いたかどうかは dealt_qty で判断する
DEAD_STATUSES = (
    "CANCELLED_ALL", "CANCELLED_PART", "FAILED", "SUBMIT_FAILED", "DISABLED", "DELETED",
)
# 受け付けられたか判断できない状態
_UNKNOWN_STATUSES = ("TIMEOUT", "N/A", "UNSUBMITTED")

_REMARK = re.compile(r"^autotrd-(\d+)(?:-L(\d+))?(-T)?$")


def build_remark(order_id: int, lot_id: int | None = None, tp1: bool = False) -> str:
    """autotrd-<orders.id>[-L<trade_log.id>][-T]。-T は段階利確(TP1)の売り。"""
    return f"autotrd-{order_id}" + (f"-L{lot_id}" if lot_id else "") + ("-T" if tp1 else "")


def parse_remark(remark) -> tuple[int, int | None, bool] | None:
    """(orders.id, trade_log.id, TP1か) を返す。自前の remark でなければ None。"""
    m = _REMARK.match(str(remark or ""))
    if not m:
        return None
    return int(m[1]), int(m[2]) if m[2] else None, bool(m[3])


def dealt_qty(row) -> int:
    """注文一覧の1行から約定済みの株数を返す。"""
    try:
        return int(float(row.get("dealt_qty") or 0))
    except (TypeError, ValueError):  # "N/A" や NaN
        return 0


def is_accepted(row) -> bool:
    """受け付けられた注文か。1株でも約定していれば、その後に取り消されていても受付済みとする。"""
    return dealt_qty(row) > 0 or str(row["order_status"]) not in DEAD_STATUSES + _UNKNOWN_STATUSES


def _query_open_orders():
    from moomoo import OpenSecTradeContext, SecurityFirm, TrdEnv, TrdMarket

    ctx = OpenSecTradeContext(
        host=settings.moomoo_host, port=settings.moomoo_port,
        filter_trdmarket=TrdMarket.US, security_firm=SecurityFirm.FUTUJP,
    )
    try:
        ret, df = ctx.order_list_query(
            trd_env=TrdEnv.SIMULATE if settings.moomoo_trade_env == "SIMULATE" else TrdEnv.REAL,
            acc_id=settings.moomoo_acc_id,
            refresh_cache=True,
        )
        if ret != 0:
            raise RuntimeError(f"order_list_query failed: {df}")
        return [row for _, row in df.iterrows()]
    finally:
        ctx.close()


def find_accepted_order(remark: str, result_unknown: bool) -> str | None:
    """remark の注文が受け付けられていれば moomoo の注文IDを返す。例外は投げない。

    result_unknown=True（タイムアウト等）のときは、見つかるまで少し待って照会し直す。
    """
    attempts = LOOKUP_ATTEMPTS if result_unknown else 1
    for i in range(attempts):
        if i:
            time.sleep(LOOKUP_INTERVAL_SEC)
        try:
            with ThreadPoolExecutor(max_workers=1) as ex:
                rows = ex.submit(_query_open_orders).result(timeout=LOOKUP_TIMEOUT)
        except FuturesTimeoutError:
            logger.warning(f"注文の照会がタイムアウト: {remark}")
            continue
        except Exception as e:
            logger.warning(f"注文の照会に失敗: {remark}: {type(e).__name__}: {e}")
            continue
        for row in rows:
            if str(row["remark"]) != remark:
                continue
            if is_accepted(row):
                return str(row["order_id"])
            if str(row["order_status"]) in DEAD_STATUSES:
                return None  # 拒否が確定
    return None

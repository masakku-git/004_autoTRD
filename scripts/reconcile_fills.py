"""約定確認の遅延ジョブ — moomoo の実約定情報で Order/TradeLog を更新する。

main.py が 22:00 JST に発注した成行注文は、米国市場の寄付き（22:30〜23:30 JST）で
約定する。executor._poll_for_fill は60秒で打ち切るため、ほぼ全件で filled_price が
DB に反映されない（status='SUBMITTED' のまま）。

本スクリプトは寄付き完了後（systemd timer で 01:00 JST = 16:00 UTC）に走り、
moomoo から実約定情報を取得して Order と TradeLog を実際の dealt_avg_price で
更新する。

Usage:
    python scripts/reconcile_fills.py              # 当日分（未解決の注文があれば自動で遡る）
    python scripts/reconcile_fills.py --days 30    # 過去N日分（バックフィル用）
    python scripts/reconcile_fills.py --dry-run    # DBは更新せず差分のみ表示
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy import select

from config.settings import settings
from src.broker.order_lookup import DEAD_STATUSES, dealt_qty, is_accepted, parse_remark
from src.models.base import get_session
from src.models.trade import Order, TradeLog
from src.notify.notifier import send_notification
from src.utils.helpers import utcnow
from src.utils.logger import logger

# OpenD が応答不能な場合に無期限ハングしないためのタイムアウト（秒）
_OPEND_TIMEOUT_SEC = 30


def _trd_env():
    from moomoo import TrdEnv
    return TrdEnv.SIMULATE if settings.moomoo_trade_env == "SIMULATE" else TrdEnv.REAL


def _open_ctx():
    from moomoo import OpenSecTradeContext, SecurityFirm, TrdMarket
    return OpenSecTradeContext(
        host=settings.moomoo_host,
        port=settings.moomoo_port,
        filter_trdmarket=TrdMarket.US,
        security_firm=SecurityFirm.FUTUJP,
    )


def _fetch_broker_orders(days: int) -> dict:
    """moomoo から注文一覧を取得し、broker_order_id をキーにした dict を返す。

    OpenD が無応答の場合に備え、broker/account.py と同じ
    ThreadPoolExecutor + タイムアウトのパターンで保護する。
    """

    def _query() -> dict:
        ctx = _open_ctx()
        try:
            ret, df = ctx.order_list_query(
                trd_env=_trd_env(), acc_id=settings.moomoo_acc_id, refresh_cache=True
            )
            if ret != 0:
                raise RuntimeError(f"moomoo query failed: {df}")
            result = {str(row["order_id"]): row for _, row in df.iterrows()}
            if days > 1:
                end = utcnow().date()
                start = end - timedelta(days=days)
                ret, df = ctx.history_order_list_query(
                    start=start.isoformat(),
                    end=end.isoformat(),
                    trd_env=_trd_env(),
                    acc_id=settings.moomoo_acc_id,
                )
                if ret != 0:
                    raise RuntimeError(f"moomoo query failed: {df}")
                for _, row in df.iterrows():
                    result.setdefault(str(row["order_id"]), row)
            return result
        finally:
            ctx.close()

    with ThreadPoolExecutor(max_workers=1) as ex:
        future = ex.submit(_query)
        try:
            return future.result(timeout=_OPEND_TIMEOUT_SEC)
        except FuturesTimeoutError:
            raise RuntimeError(
                f"OpenD接続タイムアウト（{_OPEND_TIMEOUT_SEC}秒）— OpenDのセッションを確認してください"
            )


def broker_time_to_utc(text) -> datetime | None:
    """moomoo の注文時刻（米国東部時間の文字列。例 '2026-06-08 09:30:01.203'）を naive UTC に変換する。

    解釈できなければ None（呼び出し側は現在時刻で代用する）。
    """
    from zoneinfo import ZoneInfo

    if not text or str(text) in ("N/A", "nan"):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            et = datetime.strptime(str(text), fmt).replace(tzinfo=ZoneInfo("America/New_York"))
            return et.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        except ValueError:
            continue
    return None


_PROBE_REF_TICKERS = ("T", "KO")  # 買付余力の照会に使う参照銘柄（株価が低く、1株単位の分解能が細かい順）


def build_probe_line(label: str, funds: dict, ref: tuple | None, sells_today: list[tuple]) -> str:
    """売却約定後に売却代金が買付余力として使えているかを判定するための1行ログを組み立てる（純粋関数）。

    funds: accinfo_query の cash/us_cash/avl_withdrawal_cash/frozen_cash/power
    ref: (参照銘柄, 参照価格, max_cash_buy) または None
    sells_today: 当日約定の売り [(銘柄, 株数, 約定価格)]
    読み方: max_cash_buy(指値・参照価格) が cash/参照価格 とほぼ一致すれば、売却代金を含む現金全体が
    買付余力として使えている。売却代金分だけ少なければ、その分は未受渡で使えていない。
    """
    proceeds = sum(q * px for _, q, px in sells_today)
    parts = [
        f"label={label}",
        f"cash={funds.get('cash')}", f"us_cash={funds.get('us_cash')}",
        f"avl_withdrawal_cash={funds.get('avl_withdrawal_cash')}",
        f"frozen_cash={funds.get('frozen_cash')}", f"power={funds.get('power')}",
        f"sells_today={[f'{s}x{q}@{px:.2f}' for s, q, px in sells_today]}",
        f"sell_proceeds={proceeds:.2f}",
    ]
    if ref is not None:
        tk, px, max_buy = ref
        cash = funds.get("us_cash") if funds.get("us_cash") is not None else funds.get("cash")
        implied = int(float(cash) // px) if cash is not None and px else None
        without = int((float(cash) - proceeds) // px) if cash is not None and px else None
        parts.append(
            f"ref={tk}@{px:.2f} max_cash_buy={max_buy} cash_implied={implied} "
            f"if_proceeds_unusable={without}"
        )
    return "BUYPOWER-PROBE " + " ".join(parts)


def _query_probe(ref_price_lookup) -> tuple[dict, tuple | None]:
    """accinfo_query と acctradinginfo_query（指値, 参照銘柄）で現在の現金と買付余力を読む（読み取りのみ）。"""
    from moomoo import Currency, OrderType

    def _q() -> tuple[dict, tuple | None]:
        ctx = _open_ctx()
        try:
            ret, f = ctx.accinfo_query(trd_env=_trd_env(), currency=Currency.USD, acc_id=settings.moomoo_acc_id)
            if ret != 0:
                raise RuntimeError(f"accinfo_query failed: {f}")
            funds = {k: f[k].iloc[0] for k in ("cash", "us_cash", "avl_withdrawal_cash", "frozen_cash", "power") if k in f}
            funds = {k: (None if v != v or v == "N/A" else v) for k, v in funds.items()}
            ref = None
            for tk in _PROBE_REF_TICKERS:
                px = ref_price_lookup(tk)
                if not px:
                    continue
                ret, d = ctx.acctradinginfo_query(
                    order_type=OrderType.NORMAL, code=f"US.{tk}", price=float(px),
                    trd_env=_trd_env(), acc_id=settings.moomoo_acc_id,
                )
                if ret == 0:
                    ref = (tk, float(px), int(d.iloc[0]["max_cash_buy"]))
                    break
            return funds, ref
        finally:
            ctx.close()

    with ThreadPoolExecutor(max_workers=1) as ex:
        future = ex.submit(_q)
        try:
            return future.result(timeout=_OPEND_TIMEOUT_SEC)
        except FuturesTimeoutError:
            raise RuntimeError(f"OpenD接続タイムアウト（{_OPEND_TIMEOUT_SEC}秒）— 買付余力の照会に失敗")


def probe_buying_power(label: str = "post_fill") -> str:
    """当日約定した売りの代金が買付余力として使えているかを、読み取りのみで記録する。

    売却と購入の実行タイミングを分ける設計（future_improvements.md）の前提確認用。
    reconcile は寄付き約定の後（01:00 JST）に走るので、「同じ米国営業日の約定直後」の状態を見られる。
    失敗しても呼び出し元の処理には影響させない（ログのみ）。
    """
    from src.data.fetcher import get_ohlcv

    def _last_close(tk: str):
        df = get_ohlcv(tk, ensure_updated=False)
        return None if df.empty else float(df["Close"].iloc[-1])

    today = utcnow().date()
    with get_session() as session:
        sold = session.execute(
            select(Order).where(Order.side == "SELL", Order.status == "FILLED", Order.filled_price.isnot(None))
        ).scalars().all()
        sells_today = [(o.ticker, o.quantity, float(o.filled_price)) for o in sold
                       if o.created_at is not None and o.created_at.date() == today]
    funds, ref = _query_probe(_last_close)
    line = build_probe_line(label, funds, ref, sells_today)
    logger.info(line)
    return line


_FEE_BATCH = 400  # order_fee_query は1リクエスト最大400注文（レート制限: 30秒10回）


def _fetch_commissions(broker_order_ids: list[str]) -> dict[str, float]:
    """moomoo order_fee_query で注文ごとの手数料合計(fee_amount)を取得する。

    公式: https://openapi.moomoo.com/moomoo-api-doc/en/trade/order-fee-query.html
    模擬取引口座は手数料を照会できない（REAL のみ）。
    """
    if not broker_order_ids:
        return {}

    def _query() -> dict[str, float]:
        ctx = _open_ctx()
        try:
            result: dict[str, float] = {}
            for i in range(0, len(broker_order_ids), _FEE_BATCH):
                chunk = broker_order_ids[i:i + _FEE_BATCH]
                ret, df = ctx.order_fee_query(
                    order_id_list=chunk, trd_env=_trd_env(), acc_id=settings.moomoo_acc_id
                )
                if ret != 0:
                    raise RuntimeError(f"moomoo order_fee_query failed: {df}")
                for _, row in df.iterrows():
                    fee = row["fee_amount"]
                    if fee == fee:  # NaN除外
                        result[str(row["order_id"])] = round(float(fee), 4)
            return result
        finally:
            ctx.close()

    with ThreadPoolExecutor(max_workers=1) as ex:
        future = ex.submit(_query)
        try:
            return future.result(timeout=_OPEND_TIMEOUT_SEC)
        except FuturesTimeoutError:
            raise RuntimeError(f"OpenD接続タイムアウト（{_OPEND_TIMEOUT_SEC}秒）— 手数料の取得に失敗")


def sync_commissions(dry_run: bool, fetch=_fetch_commissions) -> int:
    """FILLED なのに commission が未取得(NULL)の注文へ、実手数料を記録する。

    約定確認(reconcile)の直後に走らせる。commission が NULL の FILLED 注文を全件対象にするため、
    初回実行で過去分のバックフィルも兼ね、取得に失敗した日があっても翌日以降に自動で埋まる。
    """
    with get_session() as session:
        rows = session.execute(
            select(Order).where(
                Order.status == "FILLED",
                Order.broker_order_id.isnot(None),
                Order.commission.is_(None),
            )
        ).scalars().all()
        if not rows:
            logger.info("手数料が未取得の約定済み注文はありません")
            return 0

        fees = fetch([str(o.broker_order_id) for o in rows])
        updated = 0
        for order in rows:
            fee = fees.get(str(order.broker_order_id))
            if fee is None:
                logger.warning(f"手数料を取得できず: order id={order.id} {order.ticker}")
                continue
            logger.info(f"COMMISSION: order id={order.id} {order.side} {order.ticker} ${fee:.2f}")
            if not dry_run:
                order.commission = fee
            updated += 1
        if not dry_run:
            session.commit()
    logger.info(f"手数料を記録: {updated}/{len(rows)}件 (dry_run={dry_run})")
    return updated


def _update_trade_log(session, order: Order, actual_price: float) -> None:
    """Orderの side に応じて TradeLog の entry_price / exit_price と pnl を更新する。

    - BUY: entry_price を実約定価格に置き換え。CLOSED 済みなら pnl も再計算
    - SELL: trade_log.exit_order_id == order.id の trade を更新

    同一注文を複数の trade_log 行が参照するケースに対応するため全行を更新する
    （段階決済の分割CLOSED行が entry_order_id を共有する / 複数OPEN行の一括
    クローズが exit_order_id を共有する）。
    """
    if order.side == "BUY":
        trades = session.execute(
            select(TradeLog).where(TradeLog.entry_order_id == order.id)
        ).scalars().all()
        for trade in trades:
            old = trade.entry_price
            trade.entry_price = actual_price
            if trade.status == "CLOSED" and trade.exit_price is not None:
                trade.pnl = (trade.exit_price - actual_price) * trade.quantity
                if actual_price > 0:
                    trade.pnl_pct = (trade.exit_price / actual_price - 1) * 100
            logger.info(
                f"  → trade_log id={trade.id} {trade.ticker}: entry_price ${old:.2f} → ${actual_price:.2f}"
            )
    elif order.side == "SELL":
        trades = session.execute(
            select(TradeLog).where(TradeLog.exit_order_id == order.id)
        ).scalars().all()
        for trade in trades:
            old = trade.exit_price
            trade.exit_price = actual_price
            trade.pnl = (actual_price - trade.entry_price) * trade.quantity
            if trade.entry_price > 0:
                trade.pnl_pct = (actual_price / trade.entry_price - 1) * 100
            old_str = f"${old:.2f}" if old is not None else "None"
            logger.info(
                f"  → trade_log id={trade.id} {trade.ticker}: exit_price {old_str} → ${actual_price:.2f} "
                f"(pnl=${trade.pnl:.2f}, {trade.pnl_pct:.2f}%)"
            )


RECOVER_LOOKBACK_DAYS = 7   # 結果不明の注文を照会し直す期間
MAX_LOOKBACK_DAYS = 30      # 未解決の SUBMITTED を自動で遡る上限


def _unconfirmed_filter():
    """発注時に受付を確認できず FAILED と記録した注文。"""
    return (
        Order.status == "FAILED",
        Order.broker_order_id.is_(None),
        Order.created_at >= utcnow() - timedelta(days=RECOVER_LOOKBACK_DAYS),
    )


def _required_days(days: int) -> int:
    """未解決の注文が前日以前にもあれば、そこまで遡る日数を返す（手動の --days を不要にする）。"""
    with get_session() as session:
        created = session.execute(
            select(Order.created_at).where(
                Order.status == "SUBMITTED", Order.broker_order_id.isnot(None)
            )
        ).scalars().all()
        created += session.execute(
            select(Order.created_at).where(*_unconfirmed_filter())
        ).scalars().all()
    today = utcnow().date()
    ages = [(today - c.date()).days for c in created]
    oldest = max([a for a in ages if a > 0], default=0)
    return max(days, min(oldest + 1, MAX_LOOKBACK_DAYS)) if oldest else days


def _rebuild_buy_signal(order: Order):
    """買いの判定を当時と同じ日足でやり直し、SL/TP を得る。再現できなければ SL のみ -5% で置く。"""
    from src.data.fetcher import get_ohlcv
    from src.strategy.base import Signal
    from src.strategy.registry import discover_strategies, get_strategy

    try:
        discover_strategies()
        df = get_ohlcv(
            order.ticker, end=order.created_at.date() - timedelta(days=1), ensure_updated=False
        )
        # 相場の条件は発注時に通過済みなので、ここでは銘柄の条件だけを再現する
        signal = get_strategy(order.strategy_name).generate_signals(
            order.ticker, df, {"sp500_trend": "bull"}
        )
        if signal is not None and signal.action == "BUY":
            return signal
    except Exception as e:
        logger.warning(f"{order.ticker}: 買いシグナルの再現に失敗: {type(e).__name__}: {e}")
    price = order.price or 0.0
    logger.warning(f"{order.ticker}: シグナルを再現できないため SL=-5% のみ設定")
    return Signal(
        ticker=order.ticker, action="BUY", confidence=0.0, stop_loss=round(price * 0.95, 2),
        take_profit=0, reason="受付済み注文の復旧", price=price,
    )


def recover_unconfirmed(broker_orders: dict, dry_run: bool) -> list[str]:
    """FAILED と記録したが moomoo では受け付けられていた注文を、trade_log に反映して復旧する。

    注文は remark（自前の注文ID）で特定する。復旧後は SUBMITTED に戻し、続く reconcile が
    通常の注文と同じ手順で約定価格を反映する。
    """
    from src.broker.executor import close_trade_log_by_id, create_trade_log

    by_order_id = {}
    for broker_id, row in broker_orders.items():
        parsed = parse_remark(row.get("remark"))
        if parsed and is_accepted(row):
            by_order_id[parsed[0]] = (broker_id, parsed[1], parsed[2])

    recovered = []
    with get_session() as session:
        orders = session.execute(select(Order).where(*_unconfirmed_filter())).scalars().all()
        for order in orders:
            if order.id not in by_order_id:
                continue
            broker_id, lot_id, tp1 = by_order_id[order.id]
            desc = f"{order.side} {order.quantity}x {order.ticker} (order id={order.id})"
            logger.warning(f"RECOVERED: 失敗と記録した注文が受付済みでした: {desc}")
            recovered.append(desc)
            if dry_run:
                continue
            order.broker_order_id = broker_id
            order.status = "SUBMITTED"
            is_buy = order.side == "BUY"
            link = TradeLog.entry_order_id if is_buy else TradeLog.exit_order_id
            linked = select(TradeLog).where(link == order.id)
            # 途中で落ちて再実行されても二重に反映しない
            if session.execute(linked).scalars().first() is None:
                if is_buy:
                    create_trade_log(_rebuild_buy_signal(order), order, order.quantity)
                elif lot_id:
                    close_trade_log_by_id(
                        lot_id, order, order.price or 0.0,
                        sold_qty=order.quantity, consume_tp1=tp1,
                    )
                else:
                    _close_lots_before(session, order)
                # 日付は照合日ではなく発注日にそろえる
                for trade in session.execute(linked).scalars().all():
                    if is_buy:
                        trade.entry_date = order.created_at.date()
                    else:
                        trade.exit_date = order.created_at.date()
            session.commit()
    return recovered


def _close_lots_before(session, order: Order) -> None:
    """ロット指定の無い売り（戦略のSELLシグナル）を、発注時点で保有していたロットに古い順で反映する。

    復旧が翌日以降になると、売りの後に買ったロットも OPEN になっているため、
    この売りより前の買い注文のロットに限り、注文株数を上限に決済する。
    """
    from src.broker.executor import close_trade_log_by_id

    lots = session.execute(
        select(TradeLog.id, TradeLog.quantity)
        .where(
            TradeLog.ticker == order.ticker, TradeLog.status == "OPEN",
            TradeLog.entry_order_id < order.id,
        )
        .order_by(TradeLog.entry_date, TradeLog.id)
    ).all()
    remaining = order.quantity
    for lot_id, qty in lots:
        if remaining <= 0:
            break
        sold = min(qty, remaining)
        close_trade_log_by_id(lot_id, order, order.price or 0.0, sold_qty=sold)
        remaining -= sold


def _return_undealt(session, order: Order, dealt: int, remark=None) -> None:
    """終了した注文のうち約定しなかった株数分だけ、trade_log への反映を取り消す。

    売り: 決済済みにした株を保有中へ戻す（分割した行は元のロットへ戻す）。
    買い: 実際には保有していない株を減らす（1株も残らない行は CANCELLED にする）。
    """
    is_buy = order.side == "BUY"
    link = TradeLog.entry_order_id if is_buy else TradeLog.exit_order_id
    query = select(TradeLog).where(link == order.id)
    if is_buy:
        query = query.where(TradeLog.status == "OPEN")
    # 売りは古いロットから約定したとみなし、新しいロットから戻す
    trades = session.execute(
        query.order_by(TradeLog.entry_date.desc(), TradeLog.id.desc())
    ).scalars().all()
    undealt = order.quantity - dealt if dealt else sum(t.quantity for t in trades)
    result = f"{dealt}/{order.quantity}株だけ約定して終了" if dealt else "約定せず終了"

    for trade in trades:
        back = min(trade.quantity, undealt)
        if back <= 0:
            break
        undealt -= back
        if is_buy:
            if back == trade.quantity:
                trade.status = "CANCELLED"
            else:
                trade.quantity -= back
            _add_note(trade, f"買い注文(order id={order.id})が{result}")
        else:
            _reopen(session, order, trade, back, remark, result)
        session.flush()


def _add_note(trade: TradeLog, note: str) -> None:
    trade.notes = f"{trade.notes or ''}\n{note}".strip()


def _reopen(session, order: Order, trade: TradeLog, back: int, remark, result: str) -> None:
    """決済済みにした行 trade のうち back 株を保有中へ戻す。"""
    siblings = session.execute(
        select(TradeLog).where(
            TradeLog.entry_order_id == trade.entry_order_id, TradeLog.id != trade.id
        )
    ).scalars().all()
    target = next((t for t in siblings if t.status == "OPEN"), None)
    whole = back == trade.quantity

    # 1株も約定しなかった TP1 の売りなら、TP1 を未消化に戻す。tp1_hit は残りのロットにも
    # 立つため行だけでは区別できず、remark で判定する（remark の無い旧注文は兄弟行から推定）
    parsed = parse_remark(remark)
    if parsed:
        reset_tp1 = whole and parsed[2]
    else:
        reset_tp1 = whole and trade.tp1_hit and not any(
            t.status == "CLOSED" and t.tp1_hit for t in siblings
        )

    if target is not None:
        target.quantity += back
        if whole:
            session.delete(trade)
        else:
            trade.quantity -= back
    elif whole:
        target = trade
        trade.status = "OPEN"
        trade.exit_order_id = trade.exit_date = trade.exit_price = None
        trade.pnl = trade.pnl_pct = None
    else:
        trade.quantity -= back
        target = TradeLog(
            status="OPEN", quantity=back,
            **{c: getattr(trade, c) for c in (
                "ticker", "entry_order_id", "entry_date", "entry_price", "highest_price",
                "strategy_name", "stop_loss", "take_profit", "take_profit_1", "tp1_hit",
                "max_hold_days",
            )},
        )
        session.add(target)
    if reset_tp1:
        target.tp1_hit = False
    note = f"売り注文(order id={order.id})が{result}したため{back}株を保有中に戻した"
    _add_note(target, note)
    logger.warning(f"  → {order.ticker}: {note}")


def reconcile(days: int, dry_run: bool) -> dict:
    """SUBMITTED な Order を moomoo の実約定情報で更新し、関連 TradeLog も補正する。"""
    broker_orders = _fetch_broker_orders(days)
    lookback_error: list[str] = []
    required = _required_days(days)
    if required > days:
        # 自動で遡る分の照会に失敗しても、取得済みの分の照合は止めない
        try:
            broker_orders = {**_fetch_broker_orders(required), **broker_orders}
            days = required
        except Exception as e:
            logger.warning(f"過去{required}日分の注文照会に失敗、過去{days}日分だけで続行: {e}")
            lookback_error.append(f"過去{required}日分: {e}")
    logger.info(f"moomoo から {len(broker_orders)} 件の注文情報を取得（過去{days}日分）")

    recovered = recover_unconfirmed(broker_orders, dry_run)
    undone: list[str] = []
    settled: list[str] = []   # 一部だけ約定して終了した注文
    partials: list[str] = []  # 一部だけ約定し、まだ確定していない注文
    counts = {"filled": 0, "cancelled": 0, "partial": 0, "pending": 0, "missing": 0}

    with get_session() as session:
        rows = session.execute(
            select(Order).where(
                Order.status == "SUBMITTED",
                Order.broker_order_id.isnot(None),
            )
        ).scalars().all()

        logger.info(f"DB に SUBMITTED 状態の注文が {len(rows)} 件")

        for order in rows:
            broker = broker_orders.get(str(order.broker_order_id))
            if broker is None:
                logger.debug(f"order id={order.id}: moomoo側に該当なし（範囲外）")
                counts["missing"] += 1
                continue

            broker_status = str(broker["order_status"])
            dealt_price = float(broker.get("dealt_avg_price", 0) or 0)
            dealt = dealt_qty(broker)

            if broker_status == "FILLED_ALL" and dealt_price > 0:
                ref = order.price or 0.0
                ref_str = (
                    f"ref=${ref:.2f}, diff={(dealt_price - ref):+.2f}/{(dealt_price / ref - 1) * 100:+.2f}%"
                    if ref > 0 else "ref=なし"
                )
                logger.info(
                    f"FILLED: order id={order.id} {order.side} {order.ticker} "
                    f"@ ${dealt_price:.2f} ({ref_str})"
                )
                if not dry_run:
                    order.filled_price = dealt_price
                    # 約定時刻は moomoo の updated_time を使う（過去分をバックフィルしても実際の約定時刻が入る）
                    order.filled_at = broker_time_to_utc(broker.get("updated_time")) or utcnow()
                    order.status = "FILLED"
                    _update_trade_log(session, order, dealt_price)
                counts["filled"] += 1

            elif broker_status in DEAD_STATUSES and dealt <= 0:
                logger.warning(
                    f"CANCELLED/FAILED: order id={order.id} {order.ticker} broker_status={broker_status}"
                )
                if not dry_run:
                    order.status = "CANCELLED"
                    _return_undealt(session, order, 0, broker.get("remark"))
                undone.append(f"{order.side} {order.quantity}x {order.ticker} ({broker_status})")
                counts["cancelled"] += 1

            elif broker_status in DEAD_STATUSES and dealt_price > 0:
                desc = f"{order.side} {order.ticker} {dealt}/{order.quantity}株 ({broker_status})"
                logger.warning(f"PARTIAL-END: order id={order.id} {desc} avg=${dealt_price:.2f}")
                settled.append(desc)
                if not dry_run:
                    if dealt < order.quantity:
                        _return_undealt(session, order, dealt, broker.get("remark"))
                        order.quantity = dealt  # 以降の集計は実際に約定した株数で行う
                    order.filled_price = dealt_price
                    order.filled_at = broker_time_to_utc(broker.get("updated_time")) or utcnow()
                    order.status = "FILLED"
                    _update_trade_log(session, order, dealt_price)
                counts["partial"] += 1

            elif broker_status == "FILLED_PART" or broker_status in DEAD_STATUSES:
                partials.append(f"{order.side} {order.ticker} {dealt}/{order.quantity}株")
                logger.warning(
                    f"PARTIAL: order id={order.id} {order.ticker} "
                    f"dealt_qty={dealt}, avg=${dealt_price:.2f} — 未確定のため次回の照合で反映"
                )
                counts["partial"] += 1

            else:
                logger.info(f"PENDING: order id={order.id} {order.ticker} broker_status={broker_status}")
                counts["pending"] += 1

        if not dry_run:
            session.commit()

    if not dry_run and (recovered or undone or settled or partials or lookback_error):
        sections = [
            ("失敗と記録したが受付済みだった注文（記録を自動で修正済み）", recovered),
            ("約定せずに終わった注文（記録を自動で元に戻しました）", undone),
            ("一部だけ約定して終わった注文（約定した株数に合わせて記録を修正済み）", settled),
            ("一部だけ約定し、まだ確定していない注文（確定後の照合で自動修正します。"
             "売りの場合、それまで残りの株は損切り判定の対象外です）", partials),
            ("過去の注文を照会できませんでした（取得できた分の照合は完了。次回の実行で再試行します）",
             lookback_error),
        ]
        send_notification(
            "一部約定の注文があります" if partials
            else "注文の記録を moomoo に合わせました" if recovered or undone or settled
            else "過去の注文の照会失敗 (reconcile_fills)",
            "\n\n".join(f"{t}:\n" + "\n".join(v) for t, v in sections if v),
            level="warning",
        )

    logger.info(
        f"完了: filled={counts['filled']}, cancelled={counts['cancelled']}, "
        f"partial={counts['partial']}, pending={counts['pending']}, missing={counts['missing']} "
        f"(dry_run={dry_run})"
    )
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="moomoo の実約定情報で Order/TradeLog を更新")
    parser.add_argument("--days", type=int, default=1, help="遡る日数（1=当日のみ、>=2でhistory_order_list_query）")
    parser.add_argument("--dry-run", action="store_true", help="DBを更新せず差分のみ表示")
    args = parser.parse_args()
    try:
        reconcile(days=args.days, dry_run=args.dry_run)
        try:
            probe_buying_power("post_fill")
        except Exception:
            logger.exception("買付余力の記録に失敗（約定照合には影響なし）")
        try:
            sync_commissions(dry_run=args.dry_run)
        except Exception as e:
            # 手数料の取得失敗は約定照合の成否に影響させない（翌日以降に自動で再取得される）
            logger.exception("手数料の記録に失敗")
            send_notification(
                "手数料の記録失敗 (reconcile_fills)",
                "約定済み注文の手数料(commission)をmoomooから取得できませんでした。\n"
                "影響: 手数料の集計が一時的に欠けるだけで、売買・損益(pnl)には影響しません。\n"
                "翌日の実行で未取得分は自動的に再取得されます。\n\n"
                f"{type(e).__name__}: {e}",
                level="warning",
            )
    except Exception as e:
        logger.exception("reconcile_fills failed")
        send_notification(
            "約定情報の照合失敗 (reconcile_fills)",
            "moomooの実約定価格がOrder/TradeLogに反映されていません。\n"
            "影響: entry/exit価格と実現損益(pnl)が仮値のままです。\n"
            "対応: scripts/reconcile_fills.py --days 2 を手動再実行してください。\n\n"
            f"{type(e).__name__}: {e}",
            level="error",
        )
        raise


if __name__ == "__main__":
    main()

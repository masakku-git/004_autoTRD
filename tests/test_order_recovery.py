"""発注結果が不明・取消になった注文を、moomoo の実態に自動で合わせる処理"""
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

import reconcile_fills as rf  # noqa: E402
import src.broker.executor as executor  # noqa: E402
import src.broker.order_lookup as lookup  # noqa: E402
import src.models.base as models_base  # noqa: E402
from src.models.base import Base, get_session  # noqa: E402
from src.models.trade import Order, TradeLog  # noqa: E402
from src.strategy.base import Signal  # noqa: E402
from src.utils.helpers import utcnow  # noqa: E402


@pytest.fixture(autouse=True)
def notes(monkeypatch):
    eng = create_engine("sqlite://")
    monkeypatch.setattr(models_base, "engine", eng)
    monkeypatch.setattr(models_base, "SessionLocal", sessionmaker(bind=eng, expire_on_commit=False))
    Base.metadata.create_all(eng, tables=[Order.__table__, TradeLog.__table__])
    monkeypatch.setattr(executor.settings, "dry_run", False)
    monkeypatch.setattr(lookup.time, "sleep", lambda s: None)
    sent = []
    monkeypatch.setattr(rf, "send_notification", lambda t, m, level="info": sent.append((t, m)))
    return sent


def _add(obj):
    with get_session() as s:
        s.add(obj)
        s.commit()
        return obj.id


def _order(side, status="FAILED", qty=6, broker_id=None, age=0, strategy="unknown"):
    return _add(Order(ticker="GE", side=side, order_type="MARKET", quantity=qty, price=100.0,
                      status=status, broker_order_id=broker_id, strategy_name=strategy,
                      created_at=utcnow() - timedelta(days=age)))


def _lot(qty=6, entry_order=999, **kw):
    return _add(TradeLog(ticker="GE", entry_order_id=entry_order, entry_date=utcnow().date(),
                         entry_price=90.0, highest_price=95.0, quantity=qty, stop_loss=85.0,
                         take_profit_1=100.0, strategy_name="breakout", status="OPEN", **kw))


def _row(remark="", status="FILLED_ALL", price=101.0, dealt=6):
    return {"remark": remark, "order_status": status, "dealt_avg_price": price, "dealt_qty": dealt}


def _run(monkeypatch, orders):
    monkeypatch.setattr(rf, "_fetch_broker_orders", lambda days: orders)
    return rf.reconcile(days=1, dry_run=False)


def _trades():
    with get_session() as s:
        return s.execute(select(TradeLog).order_by(TradeLog.id)).scalars().all()


def _get_order(i):
    with get_session() as s:
        return s.get(Order, i)


def test_remark_roundtrip():
    assert lookup.parse_remark(lookup.build_remark(207)) == (207, None, False)
    assert lookup.parse_remark(lookup.build_remark(207, 103, True)) == (207, 103, True)
    assert lookup.parse_remark("buy00700") is None
    assert lookup.parse_remark(float("nan")) is None


# --- 発注時 ---

def _place(monkeypatch, error, results):
    """results: 照会のたびに返す order_status（None=一覧に無い, 例外=照会失敗）"""
    sent = {}

    def submit(signal, qty, remark=None):
        sent["remark"] = remark
        raise RuntimeError(error)

    def query():
        r = results.pop(0)
        if isinstance(r, Exception):
            raise r
        return [] if r is None else [
            {"remark": sent["remark"], "order_status": r, "order_id": "B1"}]

    monkeypatch.setattr(executor, "_submit_to_moomoo", submit)
    monkeypatch.setattr(lookup, "_query_open_orders", query)
    sig = Signal(ticker="GE", action="SELL", confidence=1, stop_loss=0, take_profit=0,
                 reason="SL", price=100.0)
    return executor.place_order(sig, 6, lot_id=5), sent["remark"]


def test_timeout_but_accepted_becomes_submitted(monkeypatch):
    order, remark = _place(monkeypatch, "NN_ProtoRet_TimeOut", [RuntimeError("x"), None, "SUBMITTED"])
    assert (order.status, order.broker_order_id) == ("SUBMITTED", "B1")
    assert remark == f"autotrd-{order.id}-L5"


@pytest.mark.parametrize("error, results", [
    ("Insufficient buying power", [None]),          # 明確な拒否は1回だけ照会
    ("Insufficient buying power", ["FAILED"]),
    ("NN_ProtoRet_TimeOut", [None, None, None]),
    ("NN_ProtoRet_TimeOut", ["TIMEOUT", "TIMEOUT", "TIMEOUT"]),
])
def test_not_accepted_stays_failed(monkeypatch, error, results):
    order, _ = _place(monkeypatch, error, results)
    assert (order.status, order.broker_order_id) == ("FAILED", None)
    assert results == []


# --- 翌 01:00 の照合: 受付済みだった注文の復旧 ---

def test_recover_sell_closes_only_the_marked_lot(monkeypatch, notes):
    other, lot = _lot(entry_order=1), _lot(entry_order=2)
    oid = _order("SELL")
    rows = {"B1": _row(lookup.build_remark(oid, lot))}
    _run(monkeypatch, rows)
    a, b = _trades()
    assert (a.id, a.status) == (other, "OPEN")
    assert (b.status, b.exit_price, b.pnl) == ("CLOSED", 101.0, 66.0)
    assert (_get_order(oid).status, _get_order(oid).broker_order_id) == ("FILLED", "B1")
    assert "受付済み" in notes[0][1]
    _run(monkeypatch, rows)  # 再実行しても変わらない
    assert len(_trades()) == 2 and len(notes) == 1


def test_recover_tp1_sell_splits_lot(monkeypatch):
    lot = _lot()
    oid = _order("SELL", qty=3)
    _run(monkeypatch, {"B1": _row(lookup.build_remark(oid, lot, True), dealt=3)})
    parent, part = _trades()
    assert (parent.status, parent.quantity, parent.tp1_hit) == ("OPEN", 3, True)
    assert (part.status, part.quantity, part.exit_price) == ("CLOSED", 3, 101.0)


def test_recover_buy_creates_lot_with_rebuilt_levels(monkeypatch):
    import src.data.fetcher as fetcher
    import src.strategy.registry as registry
    sig = Signal(ticker="GE", action="BUY", confidence=0.6, stop_loss=95.0, take_profit=120.0,
                 reason="r", price=100.0, take_profit_1=110.0, max_hold_days=60)
    strat = type("S", (), {"generate_signals": lambda self, *a: sig})()
    monkeypatch.setattr(registry, "discover_strategies", lambda: 1)
    monkeypatch.setattr(registry, "get_strategy", lambda n: strat)
    monkeypatch.setattr(fetcher, "get_ohlcv", lambda t, **kw: None)
    oid = _order("BUY", strategy="breakout", age=1)
    _run(monkeypatch, {"B1": _row(lookup.build_remark(oid))})
    (t,) = _trades()
    assert (t.status, t.quantity, t.entry_price, t.strategy_name) == ("OPEN", 6, 101.0, "breakout")
    assert (t.stop_loss, t.take_profit, t.take_profit_1, t.max_hold_days) == (95.0, 120.0, 110.0, 60)
    assert t.entry_date == (utcnow() - timedelta(days=1)).date()


def test_recover_buy_falls_back_to_stop_loss_only(monkeypatch):
    import src.strategy.registry as registry
    monkeypatch.setattr(registry, "discover_strategies", lambda: 0)
    oid = _order("BUY", strategy="gone")
    _run(monkeypatch, {"B1": _row(lookup.build_remark(oid))})
    (t,) = _trades()
    assert (t.status, t.stop_loss) == ("OPEN", 95.0)


def test_rejected_or_foreign_orders_are_not_recovered(monkeypatch, notes):
    lot = _lot()
    oid = _order("SELL")
    _run(monkeypatch, {"B1": _row(lookup.build_remark(oid, lot), "FAILED", 0, 0), "B2": _row("")})
    assert _trades()[0].status == "OPEN" and _get_order(oid).status == "FAILED" and notes == []


# --- 翌 01:00 の照合: 約定せずに終わった注文の取り消し ---

def test_cancelled_full_sell_reopens_lot(monkeypatch, notes):
    lot = _lot()
    oid = _order("SELL", "SUBMITTED", broker_id="B1")
    executor.close_trade_log_by_id(lot, _get_order(oid), 100.0, sold_qty=6)
    _run(monkeypatch, {"B1": _row("", "CANCELLED_ALL", 0, 0)})
    (t,) = _trades()
    assert (t.status, t.quantity, t.exit_order_id, t.exit_date, t.exit_price, t.pnl, t.pnl_pct) == (
        "OPEN", 6, None, None, None, None, None)
    assert _get_order(oid).status == "CANCELLED" and "元に戻しました" in notes[0][1]


def test_cancelled_tp1_sell_merges_back(monkeypatch):
    lot = _lot()
    oid = _order("SELL", "SUBMITTED", qty=3, broker_id="B1")
    executor.close_trade_log_by_id(lot, _get_order(oid), 100.0, sold_qty=3, consume_tp1=True)
    assert len(_trades()) == 2
    _run(monkeypatch, {"B1": _row("", "FAILED", 0, 0)})
    (t,) = _trades()
    assert (t.id, t.status, t.quantity, t.tp1_hit) == (lot, "OPEN", 6, False)


def test_cancelled_buy_removes_phantom_lot(monkeypatch):
    oid = _order("BUY", "SUBMITTED", broker_id="B1")
    _lot(entry_order=oid)
    _run(monkeypatch, {"B1": _row("", "CANCELLED_ALL", 0, 0)})
    assert _trades()[0].status == "CANCELLED"


def test_tp1_is_unconsumed_even_if_rest_of_lot_was_sold(monkeypatch):
    """TP1 の売りが取り消され、残りの株は売れていた場合、戻した株の TP1 は未消化に戻す。"""
    lot = _lot()
    tp1 = _order("SELL", "SUBMITTED", qty=3, broker_id="B1")
    executor.close_trade_log_by_id(lot, _get_order(tp1), 100.0, sold_qty=3, consume_tp1=True)
    rest = _order("SELL", "SUBMITTED", qty=3, broker_id="B2")
    executor.close_trade_log_by_id(lot, _get_order(rest), 100.0, sold_qty=3)
    _run(monkeypatch, {
        "B1": _row(lookup.build_remark(tp1, lot, True), "CANCELLED_ALL", 0, 0),
        "B2": _row(lookup.build_remark(rest, lot), dealt=3),
    })
    sold, back = _trades()
    assert (sold.status, sold.quantity) == ("CLOSED", 3)
    assert (back.status, back.quantity, back.tp1_hit) == ("OPEN", 3, False)


# --- 一部だけ約定して終わった注文 ---

def test_partial_sell_reopens_rest_and_notifies_once(monkeypatch, notes):
    lot = _lot()
    oid = _order("SELL", "SUBMITTED", broker_id="B1")
    executor.close_trade_log_by_id(lot, _get_order(oid), 100.0, sold_qty=6)
    rows = {"B1": _row("", "CANCELLED_PART", 101.0, 2)}
    _run(monkeypatch, rows)
    _run(monkeypatch, rows)
    sold, rest = _trades()
    assert (sold.status, sold.quantity, sold.exit_price, sold.pnl) == ("CLOSED", 2, 101.0, 22.0)
    assert (rest.status, rest.quantity, rest.stop_loss, rest.entry_price, rest.exit_order_id) == (
        "OPEN", 4, 85.0, 90.0, None)
    order = _get_order(oid)
    assert (order.status, order.quantity, order.filled_price) == ("FILLED", 2, 101.0)
    assert len(notes) == 1 and "2/6株" in notes[0][1]


def test_partial_tp1_sell_returns_rest_to_parent(monkeypatch):
    lot = _lot()
    oid = _order("SELL", "SUBMITTED", qty=3, broker_id="B1")
    executor.close_trade_log_by_id(lot, _get_order(oid), 100.0, sold_qty=3, consume_tp1=True)
    _run(monkeypatch, {"B1": _row(lookup.build_remark(oid, lot, True), "CANCELLED_PART", 101.0, 1)})
    parent, part = _trades()
    assert (parent.status, parent.quantity, parent.tp1_hit) == ("OPEN", 5, True)
    assert (part.status, part.quantity, part.pnl) == ("CLOSED", 1, 11.0)


def test_partial_sell_of_multiple_lots_keeps_oldest_closed(monkeypatch):
    _lot(qty=3, entry_order=901), _lot(qty=3, entry_order=902)
    oid = _order("SELL", "SUBMITTED", broker_id="B1")
    executor.close_trade_log("GE", _get_order(oid), 100.0)
    _run(monkeypatch, {"B1": _row("", "CANCELLED_PART", 101.0, 4)})
    assert [(t.entry_order_id, t.status, t.quantity) for t in _trades()] == [
        (901, "CLOSED", 3), (902, "CLOSED", 1), (902, "OPEN", 2)]


def test_partial_buy_keeps_only_dealt_shares(monkeypatch):
    oid = _order("BUY", "SUBMITTED", broker_id="B1")
    _lot(entry_order=oid)
    _run(monkeypatch, {"B1": _row("", "CANCELLED_PART", 101.0, 2)})
    (t,) = _trades()
    assert (t.status, t.quantity, t.entry_price) == ("OPEN", 2, 101.0)
    assert (_get_order(oid).status, _get_order(oid).quantity) == ("FILLED", 2)


def test_still_open_partial_is_left_for_next_run(monkeypatch, notes):
    oid = _order("BUY", "SUBMITTED", broker_id="B1")
    _lot(entry_order=oid)
    _run(monkeypatch, {"B1": _row("", "FILLED_PART", 101.0, 2)})
    assert _trades()[0].quantity == 6 and _get_order(oid).status == "SUBMITTED"
    assert "2/6株" in notes[0][1]


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_failed_order_with_partial_fill_is_recovered(monkeypatch, notes, side):
    """失敗と記録した注文が一部約定していた場合も、約定した株数だけ反映する。"""
    import src.data.fetcher as fetcher
    import src.strategy.registry as registry
    monkeypatch.setattr(registry, "discover_strategies", lambda: 0)
    # インメモリSQLiteは接続を共有するため、DBエラーを起こすと外側の更新まで巻き戻る
    monkeypatch.setattr(fetcher, "get_ohlcv", lambda t, **kw: None)
    lot = _lot() if side == "SELL" else None
    oid = _order(side, strategy="gone")
    _run(monkeypatch, {"B1": _row(lookup.build_remark(oid, lot), "CANCELLED_PART", 101.0, 2)})
    got = [(t.status, t.quantity) for t in _trades()]
    assert got == ([("OPEN", 2)] if side == "BUY" else [("CLOSED", 2), ("OPEN", 4)])
    assert _get_order(oid).status == "FILLED" and len(notes) == 1


def test_place_order_accepts_partially_filled_cancel(monkeypatch):
    monkeypatch.setattr(lookup, "_query_open_orders", lambda: [
        {"remark": "autotrd-1", "order_status": "CANCELLED_PART", "order_id": "B1", "dealt_qty": 2}])
    assert lookup.find_accepted_order("autotrd-1", result_unknown=False) == "B1"


# --- 遅れて復旧する場合 ---

def test_late_signal_sell_recovery_spares_newer_lot(monkeypatch):
    buy1 = _order("BUY", "FILLED", age=5)
    old = _lot(entry_order=buy1)
    sell = _order("SELL", age=2)
    buy2 = _order("BUY", "FILLED", age=1)
    new = _lot(entry_order=buy2)
    _run(monkeypatch, {"B1": _row(lookup.build_remark(sell))})
    assert [(t.id, t.status, t.quantity) for t in _trades()] == [
        (old, "CLOSED", 6), (new, "OPEN", 6)]


def test_signal_sell_recovery_is_capped_at_order_quantity(monkeypatch):
    buys = [_order("BUY", "FILLED", age=5) for _ in range(2)]
    for b in buys:
        _lot(entry_order=b)
    sell = _order("SELL", qty=8)
    _run(monkeypatch, {"B1": _row(lookup.build_remark(sell), dealt=8)})
    trades = _trades()
    assert sum(t.quantity for t in trades if t.status == "CLOSED") == 8
    assert sum(t.quantity for t in trades if t.status == "OPEN") == 4


def test_history_failure_does_not_block_todays_orders(monkeypatch, notes):
    _order("BUY", age=2)  # 過去に失敗した注文があるため、履歴まで遡ろうとする
    oid = _order("BUY", "SUBMITTED", broker_id="B1")
    _lot(entry_order=oid)

    def fetch(days):
        if days > 1:
            raise RuntimeError("history down")
        return {"B1": _row()}

    monkeypatch.setattr(rf, "_fetch_broker_orders", fetch)
    rf.reconcile(days=1, dry_run=False)
    assert _get_order(oid).status == "FILLED" and _trades()[0].entry_price == 101.0
    assert "history down" in notes[0][1]


def test_lookback_extends_to_oldest_unresolved_order():
    assert rf._required_days(1) == 1
    _order("SELL", "SUBMITTED", broker_id="B1")
    assert rf._required_days(1) == 1
    _order("SELL", "SUBMITTED", broker_id="B2", age=3)
    assert rf._required_days(1) == 4

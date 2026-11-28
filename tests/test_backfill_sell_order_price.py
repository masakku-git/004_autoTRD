"""scripts/backfill_sell_order_price.py: SELL 注文の判定価格の埋め戻し"""
import sys
from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

import backfill_sell_order_price as bf  # noqa: E402
import src.models.base as models_base  # noqa: E402
from src.models.base import Base, get_session  # noqa: E402
from src.models.price import PriceCache  # noqa: E402
from src.models.trade import Order  # noqa: E402


def _px(ticker, d, close):
    return PriceCache(ticker=ticker, date=d, open=close, high=close, low=close, close=close,
                      adj_close=close, volume=1)


@pytest.fixture(autouse=True)
def _db(monkeypatch):
    eng = create_engine("sqlite://")
    monkeypatch.setattr(models_base, "engine", eng)
    monkeypatch.setattr(models_base, "SessionLocal", sessionmaker(bind=eng, expire_on_commit=False))
    Base.metadata.create_all(eng, tables=[Order.__table__, PriceCache.__table__])
    with get_session() as s:
        # GE: 11/20(金) 終値 309.62、11/23(月) 終値は判定に使われていない
        s.add_all([_px("GE", date(2026, 11, 19), 315.0), _px("GE", date(2026, 11, 20), 309.62),
                   _px("GE", date(2026, 11, 23), 318.0),
                   _px("JPM", date(2026, 4, 14), 311.1199951171875)])
        # 11/23 22:00 JST = 13:00 UTC の発注
        s.add(Order(id=201, ticker="GE", side="SELL", order_type="LIMIT", quantity=1, price=0,
                    status="FILLED", strategy_name="unknown", filled_price=320.58, created_at=datetime(2026, 11, 23, 13, 0, 23)))
        # 戦略の売りシグナル: 利確ターゲットが入っていた
        s.add(Order(id=11, ticker="JPM", side="SELL", order_type="LIMIT", quantity=4, price=290.92,
                    status="FILLED", strategy_name="unknown", filled_price=309.0, created_at=datetime(2026, 4, 15, 13, 1)))
        # 手動・買いは対象外
        s.add(Order(id=300, ticker="GE", side="SELL", order_type="MANUAL", quantity=1, price=None,
                    status="FILLED", strategy_name="unknown", created_at=datetime(2026, 11, 23, 13, 0)))
        s.add(Order(id=196, ticker="GE", side="BUY", order_type="LIMIT", quantity=1, price=331.93,
                    status="FILLED", strategy_name="unknown", created_at=datetime(2026, 11, 23, 13, 0)))
        # 終値が無い銘柄
        s.add(Order(id=400, ticker="ZZZ", side="SELL", order_type="LIMIT", quantity=1, price=0,
                    status="FILLED", strategy_name="unknown", created_at=datetime(2026, 11, 23, 13, 0)))
        s.commit()


def _price(oid):
    with get_session() as s:
        return s.get(Order, oid).price


def test_dry_run_changes_nothing():
    counts = bf.backfill(apply=False)
    assert counts == {"updated": 2, "unchanged": 0, "no_price": 1}
    assert _price(201) == 0


def test_apply_sets_previous_close_and_is_idempotent():
    bf.backfill(apply=True)
    assert _price(201) == pytest.approx(309.62)
    assert _price(11) == pytest.approx(311.12)
    assert _price(300) is None
    assert _price(196) == pytest.approx(331.93)
    assert _price(400) == 0
    assert bf.backfill(apply=True) == {"updated": 0, "unchanged": 2, "no_price": 1}

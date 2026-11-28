"""place_order が orders.price に判定価格を、order_type に実際の発注種別を記録するか"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import src.broker.executor as executor  # noqa: E402
import src.models.base as models_base  # noqa: E402
from src.models.base import Base  # noqa: E402
from src.models.trade import Order  # noqa: E402
from src.strategy.base import Signal  # noqa: E402


@pytest.fixture(autouse=True)
def _db(monkeypatch):
    eng = create_engine("sqlite://")
    monkeypatch.setattr(models_base, "engine", eng)
    monkeypatch.setattr(models_base, "SessionLocal", sessionmaker(bind=eng, expire_on_commit=False))
    Base.metadata.create_all(eng, tables=[Order.__table__])
    # 本番の発注経路を通す（DRY_RUN では早期 return するため）。moomoo への送信だけ差し替える
    monkeypatch.setattr(executor.settings, "dry_run", False)
    monkeypatch.setattr(executor, "_submit_to_moomoo", lambda signal, qty: "BROKER-1")


def test_forced_exit_sell_records_judgment_price():
    # main.py の強制決済と同じ形: take_profit=0, price=判定時の終値
    sig = Signal(ticker="GE", action="SELL", confidence=1.0, stop_loss=0, take_profit=0,
                 reason="ストップロス発動", price=309.62)
    order = executor.place_order(sig, 1)
    assert order.price == pytest.approx(309.62)
    assert order.order_type == "MARKET"
    assert order.status == "SUBMITTED"


def test_strategy_sell_records_judgment_price_not_take_profit():
    sig = Signal(ticker="JPM", action="SELL", confidence=0.6, stop_loss=280.0, take_profit=290.92,
                 reason="strategy sell", price=311.12)
    order = executor.place_order(sig, 4)
    assert order.price == pytest.approx(311.12)


def test_buy_records_judgment_price():
    sig = Signal(ticker="AAPL", action="BUY", confidence=0.7, stop_loss=330.0, take_profit=380.0,
                 reason="pullback", price=352.78)
    order = executor.place_order(sig, 1)
    assert order.price == pytest.approx(352.78)
    assert order.order_type == "MARKET"

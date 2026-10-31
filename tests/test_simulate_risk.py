"""シミュレータのリスク判定（approve_trade_local）が本番ルールを再現することのテスト。"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

import simulate  # noqa: E402
import src.risk.manager as risk_manager  # noqa: E402
from config.settings import settings  # noqa: E402
from src.strategy.base import Signal  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch):
    monkeypatch.setattr(settings, "max_positions", 3)
    monkeypatch.setattr(settings, "risk_per_trade_pct", 0.02)
    monkeypatch.setattr(settings, "max_portfolio_exposure_pct", 0.90)
    monkeypatch.setattr(settings, "market_order_cash_reserve_pct", 0.18)
    monkeypatch.setattr(settings, "max_single_ticker_pct", 0.25)
    monkeypatch.setattr(settings, "ignored_tickers", [])
    # approve_trade_local が差し替える _open_trade_tickers をテスト後に元へ戻す
    monkeypatch.setattr(risk_manager, "_open_trade_tickers", lambda: set())


def _signal(ticker: str, price: float, stop: float) -> Signal:
    return Signal(
        ticker=ticker, action="BUY", confidence=0.8,
        stop_loss=stop, take_profit=price * 1.1, reason="t", price=price,
    )


def test_single_ticker_limit_applies_in_simulator():
    """保有銘柄の評価額が渡され、銘柄別の保有額上限が本番と同じく効く。"""
    res = simulate.approve_trade_local(
        _signal("PLTR", price=184.0, stop=175.0),
        total_equity=3400.0, cash=2000.0, market_value=1474.4,
        positions=[{"ticker": "PLTR", "market_value": 1474.4}],
    )
    assert not res["approved"]
    assert "Single ticker limit reached" in res["reason"]


def test_single_ticker_limit_ignores_other_tickers_in_simulator():
    res = simulate.approve_trade_local(
        _signal("PLTR", price=100.0, stop=95.0),
        total_equity=3400.0, cash=2000.0, market_value=1400.0,
        positions=[{"ticker": "AAPL", "market_value": 1400.0}],
    )
    assert res["approved"]

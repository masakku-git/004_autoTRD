"""_get_peak_equity が直近 N 営業日（スナップショット N 件）のピークを返すことの確認"""
from datetime import date, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import src.main as main
import src.models.base as models_base
from config.settings import settings


@pytest.fixture
def add_snapshots(monkeypatch):
    eng = create_engine("sqlite://")
    monkeypatch.setattr(models_base, "engine", eng)
    monkeypatch.setattr(models_base, "SessionLocal", sessionmaker(bind=eng, expire_on_commit=False))
    # positions_json が JSONB で SQLite の create_all に対応しないため、必要な列だけ作る
    with eng.begin() as c:
        c.execute(text("CREATE TABLE portfolio_snapshots (id INTEGER PRIMARY KEY, date DATE, total_equity FLOAT)"))

    def _add(equities):
        with eng.begin() as c:
            for i, eq in enumerate(equities):
                c.execute(text("INSERT INTO portfolio_snapshots (date, total_equity) VALUES (:d, :e)"),
                          {"d": (date(2026, 1, 1) + timedelta(days=i)).isoformat(), "e": eq})
    return _add


def test_no_snapshots_returns_zero(add_snapshots):
    assert main._get_peak_equity() == 0.0


def test_peak_inside_window_is_used(add_snapshots, monkeypatch):
    monkeypatch.setattr(settings, "drawdown_peak_window_days", 60)
    add_snapshots([3500.0] + [3000.0] * 59)  # ピークはちょうど60件目
    assert main._get_peak_equity() == 3500.0


def test_peak_older_than_window_is_ignored(add_snapshots, monkeypatch):
    monkeypatch.setattr(settings, "drawdown_peak_window_days", 60)
    add_snapshots([3500.0] + [3000.0] * 60)  # ピークは61件目
    assert main._get_peak_equity() == 3000.0


def test_zero_window_uses_all_history(add_snapshots, monkeypatch):
    monkeypatch.setattr(settings, "drawdown_peak_window_days", 0)
    add_snapshots([3500.0] + [3000.0] * 100)
    assert main._get_peak_equity() == 3500.0

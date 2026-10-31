"""リスク管理（ポジションサイズ算出・5段階ルールチェック・日次損失制限）"""
from __future__ import annotations

from dataclasses import dataclass

from config.settings import settings
from src.broker.account import AccountInfo
from src.strategy.base import Signal
from src.utils.logger import logger


@dataclass
class TradeApproval:
    approved: bool
    quantity: int
    reason: str
    reduced_from: int | None = None  # 銘柄上限・現金制約で数量を切り下げた場合の元の数量
    reduce_reason: str | None = None  # 切り下げの理由（"銘柄上限" / "現金制約" / 両方なら "・" 区切り）


def _open_trade_tickers() -> set[str]:
    """trade_log で OPEN 状態のティッカー集合（自動売買管理下にある銘柄）を返す。"""
    from sqlalchemy import select

    from src.models.base import get_session
    from src.models.trade import TradeLog

    with get_session() as session:
        rows = session.execute(
            select(TradeLog.ticker).where(TradeLog.status == "OPEN")
        ).scalars().all()
    return {t.upper() for t in rows}


def _count_managed_positions(positions: list[dict]) -> int:
    """ポジション数を集計する。

    ignored_tickers にあるティッカーは「自動売買管理下にある（trade_log に OPEN レコードがある）」
    場合のみカウントする。純粋に保有しているだけ（キャンペーン取得株など）は枠を消費しない。
    """
    ignored = {t.upper() for t in settings.ignored_tickers}
    managed = _open_trade_tickers() if ignored else set()

    count = 0
    for p in positions:
        ticker = p["ticker"].replace("US.", "").upper()
        if ticker in ignored and ticker not in managed:
            continue
        count += 1
    return count


def _regime_risk_multiplier(market_condition: dict | None) -> float:
    """市場レジームに応じてリスク量を調整する乗数を返す。

    勝率が低いレジーム（ベア相場・高VIX）では投資額を自動的に縮小し、
    良好なレジームでは通常通りのサイズでエントリーする。

    Returns:
        1.0: 通常（bull + VIX<25）
        0.75: やや慎重（neutral or VIX 25-30）
        0.5: 縮小（bear相場 or VIX>=30）
    """
    if market_condition is None:
        return 1.0

    sp500_trend = market_condition.get("sp500_trend", "neutral")
    vix = market_condition.get("vix_level", 20.0)
    if isinstance(vix, str):
        vix = 20.0  # フォールバック

    # ベア相場は常に半分
    if sp500_trend == "bear":
        return 0.5

    # VIX >= 30: 高恐怖指数 → 半分
    if vix >= 30:
        return 0.5

    # VIX 25-30 or neutral市場: やや慎重
    if vix >= 25 or sp500_trend == "neutral":
        return 0.75

    return 1.0


def approve_trade(
    signal: Signal,
    account: AccountInfo,
    market_condition: dict | None = None,
) -> TradeApproval:
    """Evaluate whether a trade should be executed based on risk rules.

    Rules:
    1. Max simultaneous positions
    2. Per-trade risk limit (2% of equity, adjusted by market regime)
    3. Max portfolio exposure (90%)
    4. Position must have stop-loss
    5. Single order cannot exceed 20% of equity
    5b. Single ticker (existing lots + this order) cannot exceed max_single_ticker_pct of equity
    """
    # Only validate BUY signals (SELL is always allowed for exits)
    if signal.action == "SELL":
        return TradeApproval(approved=True, quantity=0, reason="Exit signal approved")

    # Rule 1: Max positions
    # ignored_tickers のうち trade_log に OPEN レコードがない銘柄（純キャンペーン株等）は
    # 枠を消費しない。システムが買い増ししたら trade_log 経由でカウント対象に戻る。
    current_positions = _count_managed_positions(account.positions)
    if current_positions >= settings.max_positions:
        return TradeApproval(
            approved=False,
            quantity=0,
            reason=f"Max positions reached ({current_positions}/{settings.max_positions})",
        )

    # Rule 2: Check stop-loss exists
    if signal.stop_loss <= 0:
        return TradeApproval(
            approved=False, quantity=0, reason="No stop-loss defined"
        )

    # Rule 3: Max portfolio exposure
    max_investment = account.total_equity * settings.max_portfolio_exposure_pct
    available_cash = min(account.cash, max_investment - account.market_value)
    if available_cash <= 0:
        return TradeApproval(
            approved=False,
            quantity=0,
            reason=f"Exposure limit reached (cash={account.cash:.2f}, limit={max_investment:.2f})",
        )

    # Rule 4: Position sizing based on risk (環境適応型サイジング)
    # risk_amount = equity * risk_per_trade_pct * regime_multiplier
    # 勝率が低いレジームでは自動的に投資額を縮小する
    regime_mult = _regime_risk_multiplier(market_condition)
    risk_amount = account.total_equity * settings.risk_per_trade_pct * regime_mult
    # エントリー価格はシグナル生成時の実際の現在値を使う。
    # 修正前: (stop_loss + take_profit) / 2 → SL/TPの中間値を使っていたため、
    #         戦略によってはATR倍率が非対称（例: SL=2ATR, TP=3ATR）な場合に
    #         実際の価格と大きくズレてポジションサイズが不正確になっていた。
    # 修正後: signal.price（戦略が設定した現在値）を優先し、未設定（0）の場合のみ
    #         SL/TP中間値にフォールバックして互換性を維持する。
    entry_estimate = signal.price if signal.price > 0 else (signal.stop_loss + signal.take_profit) / 2
    risk_per_share = abs(entry_estimate - signal.stop_loss)

    if risk_per_share <= 0:
        return TradeApproval(
            approved=False, quantity=0, reason="Invalid risk per share (stop too close)"
        )

    quantity = int(risk_amount / risk_per_share)
    if quantity <= 0:
        return TradeApproval(
            approved=False,
            quantity=0,
            reason=f"Calculated quantity is 0 (risk=${risk_amount:.2f}, risk/share=${risk_per_share:.2f})",
        )

    # Rule 5: Position cost cannot exceed 20% of equity
    position_cost = quantity * entry_estimate
    max_position_cost = account.total_equity * 0.20
    if position_cost > max_position_cost:
        quantity = int(max_position_cost / entry_estimate)
        if quantity <= 0:
            return TradeApproval(
                approved=False,
                quantity=0,
                reason=f"Stock price too high for position limit (${entry_estimate:.2f})",
            )

    # Rule 5b: 1銘柄の保有額上限（既存ロットの評価額＋今回の購入額）
    # Rule 5 は今回の注文額しか見ないため、同一銘柄を複数ロットに分けると集中する。
    reduced_from = None
    reduce_reasons: list[str] = []
    if settings.max_single_ticker_pct > 0:
        ticker_key = signal.ticker.replace("US.", "").upper()
        held_value = sum(
            float(p.get("market_value") or 0)
            for p in account.positions
            if p["ticker"].replace("US.", "").upper() == ticker_key
        )
        ticker_room = account.total_equity * settings.max_single_ticker_pct - held_value
        max_qty_by_ticker = int(ticker_room / entry_estimate) if ticker_room > 0 else 0
        if max_qty_by_ticker <= 0:
            return TradeApproval(
                approved=False,
                quantity=0,
                reason=(
                    f"Single ticker limit reached ({signal.ticker}: 保有${held_value:.2f}, "
                    f"上限${account.total_equity * settings.max_single_ticker_pct:.2f}"
                    f"[総資産の{settings.max_single_ticker_pct:.0%}])"
                ),
            )
        if quantity > max_qty_by_ticker:
            reduced_from = quantity
            quantity = max_qty_by_ticker
            reduce_reasons.append("銘柄上限")

    # Rule 6: Cannot exceed available cash
    # 成行買いは発注時に「現在値×(1+market_order_cash_reserve_pct)」で現金を拘束される
    # ため、現金の判定はその上乗せ後の単価で行う（exposure枠は実コストで判定）。
    # 上乗せを見込まないと承認後にブローカーが "Insufficient buying power" で拒否する。
    cash_unit = entry_estimate * (1 + settings.market_order_cash_reserve_pct)
    max_qty_by_cash = int(account.cash / cash_unit)
    max_qty_by_exposure = int((max_investment - account.market_value) / entry_estimate)
    max_qty = min(max_qty_by_cash, max_qty_by_exposure)
    if quantity > max_qty:
        if max_qty <= 0:
            return TradeApproval(
                approved=False,
                quantity=0,
                reason=(
                    f"Insufficient cash (cash=${account.cash:.2f}, "
                    f"1株の拘束額=${cash_unit:.2f}"
                    f"[現在値${entry_estimate:.2f}+成行拘束{settings.market_order_cash_reserve_pct:.0%}])"
                ),
            )
        if reduced_from is None:
            reduced_from = quantity
        quantity = max_qty
        reduce_reasons.append("現金制約")

    reduce_reason = "・".join(reduce_reasons) or None
    regime_info = f", regime_mult={regime_mult}" if regime_mult < 1.0 else ""
    if reduced_from is not None:
        regime_info += f", {reduce_reason}で{reduced_from}→{quantity}株に縮小"
    logger.info(
        f"Trade approved: {signal.ticker} qty={quantity}, "
        f"risk=${risk_amount:.2f}, est_cost=${quantity * entry_estimate:.2f}{regime_info}"
    )
    return TradeApproval(
        approved=True,
        quantity=quantity,
        reason=f"Approved: {quantity} shares, risk=${risk_amount:.2f}{regime_info}",
        reduced_from=reduced_from,
        reduce_reason=reduce_reason,
    )


def check_daily_loss_limit(account: AccountInfo, prev_equity: float) -> bool:
    """Check if daily loss limit has been breached.

    Returns True if trading should be halted.
    """
    if prev_equity <= 0:
        return False

    daily_pnl_pct = (account.total_equity / prev_equity - 1)
    if daily_pnl_pct < -settings.daily_loss_limit_pct:
        logger.warning(
            f"DAILY LOSS LIMIT BREACHED: {daily_pnl_pct*100:.2f}% "
            f"(limit: -{settings.daily_loss_limit_pct*100:.1f}%)"
        )
        return True
    return False


def check_drawdown(current_equity: float, peak_equity: float) -> tuple[str, float]:
    """ピーク資産比の下落率から歯止めの段階を返す。

    Returns:
        ("ok" | "halt" | "severe", 下落率[0-1])
        halt  : drawdown_halt_pct 超 → 新規エントリー停止（売却・損切りは継続）
        severe: drawdown_alert_pct 超 → 停止に加えて緊急通知（自動の強制縮小はしない）
    ピークが取れない（<=0）場合は判定しない。入出金は区別できないため、
    大きな出金があるとドローダウンに見える点に注意。
    """
    if peak_equity <= 0 or current_equity <= 0:
        return "ok", 0.0
    dd = max(0.0, 1 - current_equity / peak_equity)
    if settings.drawdown_alert_pct > 0 and dd > settings.drawdown_alert_pct:
        return "severe", dd
    if settings.drawdown_halt_pct > 0 and dd > settings.drawdown_halt_pct:
        return "halt", dd
    return "ok", dd


def register_pending_buy(account: AccountInfo, ticker: str, est_cost: float) -> None:
    """発注済み（未約定）の買いを、以降の承認判断に見える形で account に反映する。

    account.cash だけ差し引いて market_value / positions を更新しないと、同じ実行内の
    後続の買いが「エクスポージャ上限」「最大ポジション数」を過小評価して承認される。
    （2026-09-11: 時価$2,118・上限$3,012 の状態でVZ$650とV$367を続けて承認し、
    エクスポージャが94%に達した）
    """
    account.market_value += est_cost
    held = {p["ticker"].replace("US.", "").upper() for p in account.positions}
    if ticker.upper() not in held:
        account.positions.append(
            {"ticker": ticker, "qty": 0, "avg_price": 0.0, "market_value": est_cost, "pnl": 0.0}
        )
    else:
        # 銘柄別の保有額上限（max_single_ticker_pct）が同一実行内の追加購入を見えるようにする
        for p in account.positions:
            if p["ticker"].replace("US.", "").upper() == ticker.upper():
                p["market_value"] = float(p.get("market_value") or 0) + est_cost
                break

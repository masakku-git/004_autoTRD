"""過去の SELL 注文の orders.price を、判定に使った価格で埋め戻す（一回限り）。

src/broker/executor.py の place_order は、SELL のとき orders.price に signal.take_profit を
入れていた。決済シグナル（ストップロス・段階利確・戦略エグジット）は take_profit=0 なので
ほぼ全件が 0 になり、戦略の売りシグナルでは判定価格ではなく利確ターゲットが入っていた。
そのため reconcile_fills.py の FILLED ログが `ref=$0.00` になり、売りの約定乖離が分からなかった。

判定価格 = daily run（22:00 JST, 米国の寄り付き前）が使った「発注日の前営業日の終値」。
price_cache から引く。2026-11-28 時点の検証で、ログに判定価格（`現在=$X` / `price=X`）が
残っている 59 件はすべて price_cache の前営業日終値と一致し、段階利確 9 件も
ログの PnL からの逆算値と一致した。

対象: side='SELL' かつ order_type='LIMIT'（システム発注分。手動分は order_type='MANUAL' で対象外）。
order_type は変更しない（過去行の種別表記は別途判断）。

使い方:
    python scripts/backfill_sell_order_price.py            # dry-run（DBは変更しない）
    python scripts/backfill_sell_order_price.py --apply    # 実際に更新する

冪等: 既に埋め戻し値と一致している行は飛ばす。
"""
from __future__ import annotations

import argparse
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy import select

from src.models.base import get_session
from src.models.price import PriceCache
from src.models.trade import Order
from src.utils.logger import logger

_JST_OFFSET = timedelta(hours=9)


def judgment_price(session, order: Order) -> float | None:
    """発注日（JST）より前の直近営業日の終値。created_at は naive UTC。"""
    run_date_jst = (order.created_at + _JST_OFFSET).date()
    close = session.execute(
        select(PriceCache.close)
        .where(PriceCache.ticker == order.ticker, PriceCache.date < run_date_jst)
        .order_by(PriceCache.date.desc())
        .limit(1)
    ).scalar_one_or_none()
    return round(float(close), 2) if close is not None else None


def backfill(apply: bool) -> dict:
    counts = {"updated": 0, "unchanged": 0, "no_price": 0}
    with get_session() as session:
        orders = session.execute(
            select(Order).where(Order.side == "SELL", Order.order_type == "LIMIT").order_by(Order.id)
        ).scalars().all()
        for o in orders:
            new = judgment_price(session, o)
            if new is None:
                logger.warning(f"order id={o.id} {o.ticker}: price_cache に前営業日の終値がないため飛ばす")
                counts["no_price"] += 1
                continue
            if o.price is not None and abs(o.price - new) < 0.005:
                counts["unchanged"] += 1
                continue
            filled = f"${o.filled_price:.2f}" if o.filled_price else "-"
            logger.info(
                f"order id={o.id} {o.ticker} {o.created_at:%Y-%m-%d}: price {o.price} → {new:.2f} "
                f"(filled {filled})"
            )
            if apply:
                o.price = new
            counts["updated"] += 1
        if apply:
            session.commit()
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="実際にDBを更新する（省略時は dry-run）")
    args = parser.parse_args()
    counts = backfill(args.apply)
    mode = "適用" if args.apply else "dry-run"
    logger.info(f"[{mode}] 更新 {counts['updated']} 件 / 変更不要 {counts['unchanged']} 件 / "
                f"終値なし {counts['no_price']} 件")


if __name__ == "__main__":
    main()

"""アプリケーション設定（.envファイルから環境変数を読み込み）"""
from typing import Annotated

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode


class Settings(BaseSettings):
    # ブローカー接続（moomoo OpenDゲートウェイ）
    moomoo_host: str = "127.0.0.1"
    moomoo_port: int = 11111
    moomoo_trade_password_md5: str = ""
    moomoo_trade_env: str = "SIMULATE"  # SIMULATE=模擬取引, REAL=本番取引
    # 発注・口座照会時の acc_id。0 = 先頭口座（get_acc_list()結果の1つ目）を使用。
    # 明示指定する場合は scripts/check_acc_list.py の結果から該当 acc_id を控えて .env に設定する。
    moomoo_acc_id: int = 0
    # JP口座区分（SubAccType）。JP_GENERAL=一般 / JP_TOKUTEI=特定 / JP_NISA_GENERAL=一般NISA 等。
    # place_order() に jp_acc_type として渡される。
    # 公式ドキュメント: https://openapi.moomoo.com/moomoo-api-doc/en/trade/trade.html
    # デフォルトは JP_TOKUTEI（特定口座・源泉徴収あり）。税務処理が自動化される安全側の既定値。
    moomoo_jp_acc_type: str = "JP_TOKUTEI"

    # 株価データ取得元。"yfinance"（既定）or "moomoo"。
    # moomoo を指定しても OpenD に接続できない場合は yfinance に自動フォールバック
    # する（Slack に警告を送ったうえで日次実行は継続）。既定を yfinance にしている
    # のは、OpenD を持たない環境で無駄な接続待ちを発生させないため。moomoo を使う
    # 環境では .env で明示的に DATA_SOURCE=moomoo を指定すること。
    # moomoo は履歴K線取得にクォータ制限があるため、切替前/デプロイ直後は
    # scripts/fetch_test_moomoo.py の get_history_kl_quota() で残量を確認すること。
    data_source: str = "yfinance"

    # トレーディング基本設定
    dry_run: bool = True                    # True: 注文を実際には送信しない
    max_positions: int = 3                  # 同時保有ポジション数の上限
    risk_per_trade_pct: float = 0.01        # 1トレードあたりのリスク（資産の1%）
    max_portfolio_exposure_pct: float = 0.90  # ポートフォリオ全体のエクスポージャー上限（90%）
    # 1銘柄の保有額（既存ロットの評価額＋今回の購入額）の上限（総資産比）。0で無効。
    # 同一銘柄を複数ロットに分けて買うと、1回ごとの注文額上限（20%）をすり抜けて
    # 集中するため（2026-10: PLTR 3ロットで総資産の約43%）、銘柄単位で合算して判定する。
    max_single_ticker_pct: float = 0.25
    daily_loss_limit_pct: float = 0.03      # 日次損失上限（3%超で新規エントリー停止）
    # ピーク資産（portfolio_snapshots の直近 drawdown_peak_window_days 件の最大 total_equity）
    # からの下落率による歯止め。率は0で無効。
    drawdown_alert_pct: float = 0.08        # 8%超で通知のみ（新規エントリーは継続）
    drawdown_halt_pct: float = 0.20         # 20%超で新規エントリー停止（売却・損切りは継続）
    # ピークを探す期間（営業日）。全期間にすると、停止中に全額現金になったとき総資産が動かず
    # 自動で再開できなくなるため期間を区切る。0で全期間。
    drawdown_peak_window_days: int = 60
    # 成行買い注文が発注時に拘束する現金の上乗せ率。moomoo(JP現物口座)は成行買いで
    # 「現在値×数量」ではなく現在値より約15〜17%高い額で買付余力を見積もる。
    # 実測(2026-09-19, acctradinginfo_query MARKET, 現金$788.76): T/VZ/PFE/BAC の最大買付数から
    # 上乗せ率は 15.1%〜17.2% の範囲。安全側に切り上げて 18%。
    # これを見込まないと、現金の83〜87%を超える買い注文が "Insufficient buying power" で失敗する
    # （2026-09-11 WFC/KO/C、09-17 GILD、09-18 CVX/GOOGL）。
    market_order_cash_reserve_pct: float = 0.18

    # 同一銘柄への買い増し制御（Critic の check_position_history。BUYのみ対象、却下は hard reject）
    # 含み損中（現在値 < OPENロットの加重平均取得単価）の買い増し＝ナンピンを禁止する
    block_averaging_down: bool = True
    # 同一銘柄の同時OPENロット数の上限（0で無効）
    max_open_lots_per_ticker: int = 3
    # 損失決済した銘柄への再エントリーを、決済日から何営業日ブロックするか（0で無効）
    reentry_cooldown_business_days: int = 5

    # 自動売買のポジション数カウントから除外するティッカー（キャンペーン取得株など、
    # 保有しているがシステム管理下ではない銘柄）。
    # ただし、システム自身が新規エントリーして trade_log に OPEN レコードを持つ場合は
    # 通常通りカウントされ、重複買い増しを防ぐ。
    # .env では カンマ区切りで指定: IGNORED_TICKERS=PAYP,NVDA,MSFT
    # NoDecode: pydantic-settings の自動 JSON パースを抑止し、field_validator で CSV を解析する
    ignored_tickers: Annotated[list[str], NoDecode] = []

    @field_validator("ignored_tickers", mode="before")
    @classmethod
    def _parse_ignored_tickers(cls, v):
        if isinstance(v, str):
            return [t.strip().upper() for t in v.split(",") if t.strip()]
        return v

    # データベース接続
    database_url: str = "postgresql://autotrd:password@localhost:5432/autotrd"

    # Slack Webhook通知
    slack_webhook_url: str = ""  # Incoming Webhook URL

    # タイムゾーン
    tz: str = "Asia/Tokyo"

    # 外部API (Wikipedia等) アクセス時の User-Agent に含める連絡先
    # Wikimedia User-Agent policy: https://meta.wikimedia.org/wiki/User-Agent_policy
    contact_email: str = ""

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


# アプリ全体で使うシングルトン設定インスタンス
settings = Settings()

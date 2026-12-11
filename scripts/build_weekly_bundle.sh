#!/bin/bash
# ============================================================
# autoTRD 週報用データパッケージ作成スクリプト（VPS側で実行）
# 保存先: Google Drive gdrive:autoTRD/weekly/<YYYY-Www>/ (rclone 経由)
#
# 使い方:
#   bash scripts/build_weekly_bundle.sh              # 今日が属する週
#   bash scripts/build_weekly_bundle.sh 2026-12-07   # 指定日が属する週（作り直し用）
#
# 自動実行: systemd/autotrader_weekly_bundle.timer（毎週土曜 08:00 JST）
#
# 期間: 月曜 00:00 〜 土曜朝（JST）。金曜夜の取引の約定確認（土曜 01:00）と
#       EOD スナップショット（土曜 07:00）まで含める。
# 中身: 生ログ + 期間で絞った CSV + git log + README。集計・下書きは作らない
#       （分析は Claude Duet 側で行う）。
# ============================================================

set -euo pipefail

# ── 設定 ────────────────────────────────────────────────────
PROJECT_DIR="/home/trader/autoTRD"
LOG_DIR="${PROJECT_DIR}/data"
BUNDLE_ROOT="/home/trader/weekly_bundle"
GDRIVE_REMOTE="gdrive"                        # rclone remote 名
GDRIVE_DIR="autoTRD/weekly"                  # Google Drive 上のフォルダパス
KEEP_LOCAL_WEEKS=8                            # ローカルに残す週数
PSQL_OPTS=(-h localhost -U autotrd -d autotrd -v ON_ERROR_STOP=1)

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

# ── 期間の計算（JST の日付） ─────────────────────────────────
BASE_DATE="${1:-$(TZ=Asia/Tokyo date +%F)}"
if ! date -d "$BASE_DATE" +%F >/dev/null 2>&1; then
  echo "エラー: 日付の形式が正しくありません: ${BASE_DATE}（YYYY-MM-DD で指定してください）" >&2
  exit 1
fi
DOW=$(date -d "$BASE_DATE" +%u)                          # 1=月 … 7=日
MON=$(date -d "$BASE_DATE -$((DOW - 1)) days" +%F)
SAT=$(date -d "$MON +5 days" +%F)
SUN=$(date -d "$MON +6 days" +%F)
PREV_FRI=$(date -d "$MON -3 days" +%F)
WEEK=$(date -d "$MON" +%G-W%V)
TODAY=$(TZ=Asia/Tokyo date +%F)

OUT="${BUNDLE_ROOT}/${WEEK}"
log "週報パッケージ作成開始: ${WEEK}（${MON} 〜 ${SAT} 朝）→ ${OUT}"
rm -rf "$OUT"
mkdir -p "$OUT/logs" "$OUT/data"

# ── ログ（月〜土） ───────────────────────────────────────────
LOG_STATUS=""
for i in 0 1 2 3 4 5; do
  d=$(date -d "$MON +${i} days" +%F)
  dst="$OUT/logs/autotrd.log.${d}"
  if [ -f "${LOG_DIR}/autotrd.log.${d}" ]; then
    cp "${LOG_DIR}/autotrd.log.${d}" "$dst"
    LOG_STATUS+="- autotrd.log.${d}: あり"$'\n'
  elif [ "$d" = "$TODAY" ] && [ -f "${LOG_DIR}/autotrd.log" ]; then
    # 当日分はまだローテーションされていないので autotrd.log から作る
    cp "${LOG_DIR}/autotrd.log" "$dst"
    LOG_STATUS+="- autotrd.log.${d}: あり（作成時点までの当日分）"$'\n'
  else
    LOG_STATUS+="- autotrd.log.${d}: 無し（祝日・休場、または未実行）"$'\n'
  fi
done
log "✅ ログ収集完了"

# ── CSV（期間で絞る） ─────────────────────────────────────────
# orders.created_at は UTC 保存のため、JST の期間を 9 時間ずらして比較する
export_csv() {
  local name="$1" query="$2"
  psql "${PSQL_OPTS[@]}" -q -c "\\copy (${query}) TO '${OUT}/data/${name}.csv' CSV HEADER"
}
export_csv trade_log \
  "SELECT * FROM trade_log WHERE status = 'OPEN' OR exit_date BETWEEN '${MON}' AND '${SAT}' OR entry_date BETWEEN '${MON}' AND '${SAT}' ORDER BY id"
export_csv orders \
  "SELECT * FROM orders WHERE created_at >= TIMESTAMP '${MON} 00:00:00' - INTERVAL '9 hours' AND created_at < TIMESTAMP '${SUN} 00:00:00' - INTERVAL '9 hours' ORDER BY id"
export_csv portfolio_snapshots \
  "SELECT * FROM portfolio_snapshots WHERE date BETWEEN '${PREV_FRI}' AND '${SAT}' ORDER BY date"
export_csv market_conditions \
  "SELECT * FROM market_conditions WHERE date BETWEEN '${MON}' AND '${SAT}' ORDER BY date"
log "✅ CSV 出力完了"

# ── git log（システム変更点） ─────────────────────────────────
git -C "$PROJECT_DIR" log --oneline \
  --after="${MON} 00:00:00 +0900" --before="${SUN} 00:00:00 +0900" \
  > "$OUT/git_log.txt" || true
[ -s "$OUT/git_log.txt" ] || echo "（期間内のコミットなし）" > "$OUT/git_log.txt"

# ── README ─────────────────────────────────────────────────
csv_rows() { echo $(( $(wc -l < "$OUT/data/$1.csv") - 1 )); }
cat > "$OUT/README.md" <<README
# autoTRD 週報データ ${WEEK}

- 対象期間: ${MON}（月）00:00 〜 ${SAT}（土）朝 / 日本時間
  - 金曜夜（22:00 JST）の取引の約定確認（土曜 01:00）と EOD スナップショット（土曜 07:00）まで含む
- 作成日時: $(TZ=Asia/Tokyo date '+%Y-%m-%d %H:%M') JST

## ファイル

### logs/ — 日次ログ（時刻は JST）
${LOG_STATUS}
決済理由は \`Strategy exit\` / \`Forced exit\` / \`Staged TP1\` / \`FORCED-EXIT\` / \`Trade closed\` の行、
発注・約定は \`Order submitted\` / \`FILLED\`（ref=判定価格, diff=乖離）、Critic の判定は \`Critic:\`、
銘柄上限による見送りは \`Max positions\` の行にある。

### data/ — DB から抽出した CSV
- trade_log.csv（$(csv_rows trade_log) 行）: 保有中（status=OPEN）と、期間内にエントリー・決済したトレード。段階利確の結果は notes 列
- orders.csv（$(csv_rows orders) 行）: 期間内に出した注文。created_at / filled_at は UTC。price=判定価格, filled_price=実約定価格
- portfolio_snapshots.csv（$(csv_rows portfolio_snapshots) 行）: ${PREV_FRI} 〜 ${SAT} の総資産・現金・保有内訳（positions_json）。前週末の値は週間増減の比較用
- market_conditions.csv（$(csv_rows market_conditions) 行）: 期間内の市況（sp500_trend, vix_level, regime）

### git_log.txt
期間内のシステム変更（コミット一覧）
README
log "✅ README 作成完了"

# ── Google Drive へアップロード ───────────────────────────────
log "Google Drive アップロード開始: ${GDRIVE_REMOTE}:${GDRIVE_DIR}/${WEEK}/"
rclone sync "$OUT" "${GDRIVE_REMOTE}:${GDRIVE_DIR}/${WEEK}/" \
  --stats-one-line --stats-log-level NOTICE
log "✅ アップロード完了"

# ── ローカルの古いパッケージを削除 ────────────────────────────
OLD_DIRS=$(ls -1d "${BUNDLE_ROOT}"/*-W* 2>/dev/null | sort | head -n -"${KEEP_LOCAL_WEEKS}" || true)
if [ -n "$OLD_DIRS" ]; then
  while IFS= read -r dir; do
    log "ローカル削除: ${dir}"
    rm -rf "$dir"
  done <<< "$OLD_DIRS"
fi

log "🎉 週報パッケージ ${WEEK} の作成が完了しました"

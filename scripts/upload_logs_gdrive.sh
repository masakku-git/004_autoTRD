#!/bin/bash
# ============================================================
# autoTRD ログ自動アップロードスクリプト
# 保存先: Google Drive (rclone 経由、backup_db_gdrive.sh と同じ remote)
#
# 使い方:
#   bash scripts/upload_logs_gdrive.sh
#
# 自動実行: systemd/autotrader_log_upload.timer（毎日 08:00 JST）
#
# - rclone copy は差分転送のみ。ローテーション済みログは初回だけ送られる。
# - 当日分の autotrd.log は毎回上書きされ、最新状態になる。
# - Drive 側は KEEP_REMOTE_DAYS を超えたファイルを削除する。
# ============================================================

set -euo pipefail

# ── 設定 ────────────────────────────────────────────────────
LOG_DIR="/home/trader/autoTRD/data"
GDRIVE_REMOTE="gdrive"                        # rclone remote 名
GDRIVE_DIR="autoTRD/logs"                    # Google Drive 上のフォルダパス
KEEP_REMOTE_DAYS=365                          # Google Drive に保持する日数

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

log "ログアップロード開始: ${LOG_DIR}/autotrd.log* -> ${GDRIVE_REMOTE}:${GDRIVE_DIR}/"
rclone copy "$LOG_DIR" "${GDRIVE_REMOTE}:${GDRIVE_DIR}/" \
  --include "autotrd.log*" \
  --stats-one-line --stats-log-level NOTICE
log "✅ アップロード完了"

log "Google Drive 上の ${KEEP_REMOTE_DAYS} 日より古いログを削除中..."
rclone delete "${GDRIVE_REMOTE}:${GDRIVE_DIR}/" \
  --include "autotrd.log.*" \
  --min-age "${KEEP_REMOTE_DAYS}d"
log "✅ 整理完了"

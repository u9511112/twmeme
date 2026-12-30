#!/usr/bin/env bash
# TWmeme social posting pipeline - daily cron entry.
# Schedule: 20:00 Asia/Taipei = 19:00 Asia/Ho_Chi_Minh = 12:00 UTC (see crontab).
# Live posting is enabled (owner approved): run-due selects, auto-approves, and
# publishes live. Requires --live --ack-live AND SOCIAL_LIVE_PUBLISH_ACK set.
set -euo pipefail

REPO_DIR="/home/ubuntu/twmeme-social"
DB_PATH="${REPO_DIR}/social_state.db"
LOG_DIR="${REPO_DIR}/logs"

export TZ="Asia/Taipei"
export PYTHONUTF8=1
export SOCIAL_SQLITE_PATH="${DB_PATH}"
export SOCIAL_LIVE_PUBLISH_ACK="YES_POST_TO_SOCIAL"

mkdir -p "${LOG_DIR}"

echo "=== social daily run: $(TZ=Asia/Taipei date '+%Y-%m-%d %H:%M:%S %Z') | UTC $(date -u '+%Y-%m-%d %H:%M:%S') ==="
cd "${REPO_DIR}"

# doppler run injects twmeme/prd secrets (token scoped to this repo dir in ~/.doppler).
# Absolute venv python because "python" is not on PATH in cron.
doppler run -- "${REPO_DIR}/.venv/bin/python" -m social.cli run-due \
  --db "${DB_PATH}" \
  --live \
  --ack-live \
  --auto-approve \
  --verify-media \
  --json >> "${LOG_DIR}/social-cron.log" 2>&1

echo "=== exit=$? done: $(TZ=Asia/Taipei date '+%Y-%m-%d %H:%M:%S %Z') ==="

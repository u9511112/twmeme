#!/usr/bin/env bash
# TWmeme social pipeline - patrol. Reads the LOCAL SQLite queue
# (social_state.db) and the doppler credential status. It does NOT read Neon
# social_runs: the local queue is the source of truth for runs and posts.
# Output is human-readable; cron appends to a patrol log.
set -euo pipefail

REPO_DIR="/home/ubuntu/twmeme-social"
DB_PATH="${REPO_DIR}/social_state.db"
LOG_DIR="${REPO_DIR}/logs"
PY="${REPO_DIR}/.venv/bin/python"

export TZ="Asia/Taipei"
export PYTHONUTF8=1
export SOCIAL_SQLITE_PATH="${DB_PATH}"

mkdir -p "${LOG_DIR}"

echo "=== social patrol: $(TZ=Asia/Taipei date '+%Y-%m-%d %H:%M:%S %Z') ==="
cd "${REPO_DIR}"

# 1) Pipeline summary (queue, schedule, credentials) - reads local SQLite.
doppler run -- "${PY}" -m social.cli summary --db "${DB_PATH}" --json \
  >> "${LOG_DIR}/social-patrol.log" 2>&1

# 2) Local SQLite run ledger: last run per platform + missed-run detection.
"${PY}" - "${DB_PATH}" <<'PY' >> "${LOG_DIR}/social-patrol.log" 2>&1
import sqlite3, sys, datetime, zoneinfo
db = sys.argv[1]
tz = zoneinfo.ZoneInfo("Asia/Taipei")
now = datetime.datetime.now(tz)
today = now.date()
conn = sqlite3.connect(db)
conn.row_factory = sqlite3.Row
print("[runs-ledger]")
rows = conn.execute("""
    SELECT platform, run_date, dry_run, started_at, finished_at
    FROM social_runs ORDER BY run_date DESC, platform
""").fetchall()
seen = set()
if not rows:
    print("  no runs recorded yet")
for r in rows:
    seen.add((r["platform"], r["run_date"]))
    print(f"  {r['platform']:<10} run_date={r['run_date']} dry_run={r['dry_run']} started={r['started_at']}")
# Missed-run detection: after 20:00 Taipei a run is expected today per platform.
if now.hour >= 20:
    for p in ("threads", "instagram", "facebook"):
        if (p, str(today)) in seen:
            print(f"  OK: {p} ran for {today}")
        else:
            print(f"  MISSING: {p} has no run for {today} yet (expected after 20:00 Taipei)")
else:
    print(f"  pre-20:00 Taipei ({now.strftime('%H:%M')}): no missed-run check yet today")
# Queue status counts
print("[queue-status]")
for row in conn.execute("SELECT status, COUNT(*) AS n FROM social_posts GROUP BY status ORDER BY status"):
    print(f"  {row['status']:<22} {row['n']}")
# Facebook first-comment health: comment missing or failed on posted FB rows.
print("[fb-first-comment]")
for row in conn.execute(
    "SELECT id, meme_id, remote_post_id, fb_comment_id, fb_comment_error, posted_at "
    "FROM social_posts WHERE platform = 'facebook' AND status = 'posted' "
    "ORDER BY posted_at DESC LIMIT 10"
):
    cid = row["fb_comment_id"] or ""
    err = row["fb_comment_error"] or ""
    if cid:
        state = f"OK comment_id={cid}"
    elif err:
        state = f"FAILED error={err}"
    else:
        state = "MISSING (no comment_id, no error)"
    print(f"  {row['id']} posted={row['posted_at']} {state}")
conn.close()
PY

echo "=== patrol done ==="

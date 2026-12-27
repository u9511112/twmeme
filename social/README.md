# TWmeme 社群自動發文管線（`social/`）

本目錄是隔離開發中的社群發文管線：從既有 Neon／R2 唯讀選圖、進入審核佇列、用官方 API 發佈到 Threads／Instagram／Facebook 粉專，含重試、去重與摘要。

**目前狀態：只完成實作與本機 dry-run／測試。未套用正式 Neon migration、未啟用排程、未對外發文。**

## 架構

```
Neon（唯讀 session：default_transaction_read_only=on）
  └─ social/neon_source.py        只 SELECT image + cached_url 資料列
       └─ social/selector.py      內容／風險過濾、同來源 engagement 百分位、每日選片、去重
            └─ social/scheduler.py 時間閘門（台北 20:00）→ 寫 pending_review → 呼叫 Publisher
                 └─ social/publisher.py 審核狀態機、claim、重試／verify_required
                      └─ social/platforms/{threads,instagram,facebook,base}.py
                           └─ 官方 Graph／Threads API（stdlib urllib）
本地佇列：SQLite（social/store.py；migration：social/migrations/001_social_queue.sql）
Neon 對應 migration（未套用）：supabase/migrations/neon/005_social_posting.sql
```

### 模組

| 檔案 | 職責 |
|---|---|
| `social/config.py` | `Settings`（env 可調）、憑證名稱／權限、平台允許副檔名、`.env` 載入、台北時區 |
| `social/models.py` | `Candidate`、`SocialPost`、`PlatformRequest`、錯誤型別 |
| `social/taxonomy.py` | 七類標籤與風險／非迷因過濾、hashtags |
| `social/captions.py` | 只用資料列真實欄位產生文案；缺 OCR／描述就省略，不捏造 |
| `social/neon_source.py` | 唯一 Neon 讀取入口；強制唯讀交易，只執行 SELECT |
| `social/selector.py` | 過濾、同來源 platform engagement 百分位、加權分數、跨平台／歷史去重 |
| `social/store.py` | SQLite 佇列、claim、attempts、runs、摘要查詢 |
| `social/publisher.py` | 核准／退回、發佈 claim、指數退避、`verify_required`、容器重用 |
| `social/scheduler.py` | 每日 tick：時間閘門、選片入佇列、呼叫 Publisher、記錄 run |
| `social/summary.py` | 佇列／報告文字與 JSON 輸出、憑證狀態（只報名稱） |
| `social/cli.py` | CLI 入口（`python -m social.cli ...`） |
| `tests/social/` | 52 個 stdlib unittest 測試 |

## 五項決策

1. **平台**：Threads、Instagram（professional account，官方文件寫 JPEG only）、Facebook 粉專。皆用官方 API，不碰瀏覽器自動化。
   - Threads：`POST https://graph.threads.com/v1.0/{user-id}/threads`（`media_type=IMAGE`、`image_url`、`text`）→ `POST .../threads_publish`（`creation_id`）。
   - Instagram：`POST https://graph.facebook.com/v27.0/{ig-id}/media`（`image_url`、`caption`）→ `POST .../media_publish`（`creation_id`）。`IG_API_BASE_URL` 可覆寫成 `graph.instagram.com`（Instagram Login 流程）。
   - Facebook 粉專：`POST https://graph.facebook.com/v27.0/{page-id}/photos`（`url`、`caption`、`published=true`；`/feed` 的 `message` 與 `scheduled_publish_time` 不採用）。
2. **頻率**：預設每平台每日 1 篇、台北時間 20:00（`Asia/Taipei`；Windows 無 tzdata 時固定 UTC+8），由 `SOCIAL_PER_PLATFORM_PER_DAY`／`SOCIAL_SCHEDULE_TIME` 可調。非排程時間可用 `--force` 手動 tick。
3. **篩選**：只用 `media_type='image'`、有 `cached_url`、副檔名符合平台（IG 僅 `.jpg/.jpeg`；Threads／FB 可 `.png`）、有 tags 且可審核、標題非 `[公告]/[情報]/[新聞]...`、有迷因訊號（可用 `SOCIAL_REQUIRE_MEME_SIGNAL=0` 關閉）。風險過濾比網站嚴格，涵蓋 `18+`／`hide-adult`／`adult-reviewed` 與 `TITLE_RISK_RE`（少女、學生、制服、色情等），檢查 title／OCR／description／tags。分數：engagement 0.45（**只在同來源 platform 內做百分位**）、recency 0.25（14 天半衰期）、meme signal 0.20、內容豐富度 0.10；低迷因格式扣 0.15。缺值列入 `missing_fields`，不假裝有值。
4. **執行方式**：預設 **dry-run**；正式發佈需同時具備 CLI `--live --ack-live` 與環境變數 `SOCIAL_LIVE_PUBLISH_ACK=YES_POST_TO_SOCIAL`。使用 `scraper/.venv` Python 3.12（已裝 asyncpg／dotenv；HTTP 用 stdlib urllib，不加新依賴）。佇列用本地 SQLite，Neon 只讀；正式 Neon 寫入留在未套用的 `005_social_posting.sql`。狀態機：`pending_review → approved/rejected`；發佈 claim 進 `publishing`，成功 `posted`；可重試錯誤 → `retry_wait`（base 60s、指數退避、上限 3600s、最多 3 次）；永久錯誤／次數耗盡 → `failed`；網路逾時等不確定錯誤 → `verify_required`（不自動重發）；缺憑證 → `blocked_missing_credentials`（不 claim、不扣次數）。兩步驟平台只存 `remote_container_id`，重試重用容器。
5. **憑證（只列名稱，不列值）**：
   - Threads：`THREADS_USER_ID`、`THREADS_ACCESS_TOKEN`；權限 `threads_basic`、`threads_content_publish`。
   - Instagram：`IG_USER_ID`、`IG_ACCESS_TOKEN`；Facebook Login 權限 `instagram_basic`、`instagram_content_publish`（Instagram Login 改 `instagram_business_basic`、`instagram_business_content_publish`）。
   - Facebook 粉專：`FB_PAGE_ID`、`FB_PAGE_ACCESS_TOKEN`（Page token）；權限 `pages_manage_posts`、`pages_read_engagement`、`pages_show_list`。
   - 可選：`META_GRAPH_VERSION`（預設 `v27.0`）、`THREADS_API_BASE_URL`、`META_GRAPH_BASE_URL`、`IG_API_BASE_URL`。
   - 本機與 Doppler 目前**全部缺少**上述 Meta 憑證，也無 `SOCIAL_LIVE_PUBLISH_ACK`。Doppler 僅有 `hermes/prd`，其 `DATABASE_URL` 屬其他專案 DB，勿使用。

## CLI

所有指令預設不發佈、不寫正式 Neon。資料庫路徑用 `SOCIAL_SQLITE_PATH` 或 `--db`（相對路徑以 repo 根目錄為基準）。本機請用 `D:\aiproject\core\TWmeme\scraper\.venv\Scripts\python.exe` 並設 `PYTHONUTF8=1`。

```powershell
$py = "D:\aiproject\core\TWmeme\scraper\.venv\Scripts\python.exe"
$env:PYTHONUTF8 = "1"

# 憑證名稱與缺口（不輸出值）
& $py -m social.cli check-credentials
& $py -m social.cli check-credentials --json

# 讀 Neon 選片；不加 --dry-run 會寫入本地 SQLite pending_review
& $py -m social.cli select --dry-run --now "2026-12-26T20:00:00+08:00"
& $py -m social.cli select

# 審核
& $py -m social.cli review list --status pending_review
& $py -m social.cli review approve <POST_ID>
& $py -m social.cli review reject <POST_ID> --reason "不適合"

# 預覽已核准項目的 API payload（不連網、不改狀態）
& $py -m social.cli publish --dry-run --now "2026-12-26T20:10:00+08:00"

# 一日排程 tick：時間未到不動作；--force 可手動；預設只選 pending_review
& $py -m social.cli run-due --dry-run --force --now "2026-12-26T20:00:00+08:00"
# 只有明確接受時才自動核准（仍預設 dry-run）
& $py -m social.cli run-due --dry-run --force --auto-approve

# 佇列／排程／憑證摘要
& $py -m social.cli summary --json
```

正式發佈（**目前不應執行；憑證未設定，且屬不可逆對外動作**）：

```powershell
$env:SOCIAL_LIVE_PUBLISH_ACK = "YES_POST_TO_SOCIAL"
& $py -m social.cli publish --live --ack-live
```

live 但缺憑證時，Publisher 只會回報 `blocked_missing_credentials`，不 claim、不扣嘗試次數、不呼叫網路。

## 環境變數

| 名稱 | 預設 | 說明 |
|---|---|---|
| `NEON_DATABASE_URL` | （必要，供讀取） | 本機可放 `scraper/.env`；不會被輸出 |
| `SOCIAL_SQLITE_PATH` | `social_state.db` | 本地佇列檔 |
| `SOCIAL_PLATFORMS` | `threads,instagram,facebook` | 啟用平台 |
| `SOCIAL_SCHEDULE_TIME` | `20:00` | 台北時間排程 |
| `SOCIAL_PER_PLATFORM_PER_DAY` | `1` | 每平台每日篇數（目前選片一次一篇／平台） |
| `SOCIAL_RECENT_DAYS` | `30` | 候選時間窗；若無資料才回退全期 |
| `SOCIAL_MAX_ATTEMPTS` | `3` | 最大嘗試次數 |
| `SOCIAL_RETRY_BASE_SECONDS` | `60` | 退避基數（上限 3600s） |
| `SOCIAL_REQUEST_TIMEOUT_SECONDS` | `30` | HTTP 逾時 |
| `SOCIAL_DISTINCT_ACROSS_PLATFORMS` | `1` | 同日不同平台不選同一 meme |
| `SOCIAL_REQUIRE_MEME_SIGNAL` | `1` | 要求迷因訊號 tag 或標題／描述 |
| `SOCIAL_SITE_BASE` | `https://tw-meme.com` | 文案導流網址 |
| `SOCIAL_LIVE_PUBLISH_ACK` | （無） | 必須等於 `YES_POST_TO_SOCIAL` 才能 live |

## 排程註冊（範例，**未執行**）

正式啟用前先確認：Meta 憑證與權限齊全、人工看過至少一輪 `pending_review`、Neon migration 若需搬移佇列已另行審核套用。以下僅供日後參考，不要直接執行：

```powershell
$action = New-ScheduledTaskAction -Execute "D:\aiproject\core\TWmeme\scraper\.venv\Scripts\python.exe" `
  -Argument "-m social.cli run-due" -WorkingDirectory "D:\aiproject\core\TWmeme"
$trigger = New-ScheduledTaskTrigger -Daily -At "20:00"
Register-ScheduledTask -TaskName "TWmeme-Social-Posting" -Action $action -Trigger $trigger
```

現階段只建議手動 dry-run；排程需先有人工審核流程或明確同意 `--auto-approve` 的日常運作。

## 佇列／migration

- SQLite migration 由 `QueueStore` 自動套用（`social/migrations/001_social_queue.sql`）。
- Neon 對應檔 `supabase/migrations/neon/005_social_posting.sql` **尚未套用到正式 Neon**，也沒有被本管線寫入；正式切換前須另案審核。
- 去重：`UNIQUE(platform, meme_id)`、`idempotency_key = "{platform}:{meme_id}"`、每平台記錄 `meme_phash`、每日 active slot 部分唯一索引（`rejected` 可補選）。

## 測試

```powershell
cd <worktree>
$env:PYTHONUTF8 = "1"
& "D:\aiproject\core\TWmeme\scraper\.venv\Scripts\python.exe" -m unittest discover -s tests/social -t . -v
```

測試涵蓋：空佇列、風險／非迷因／副檔名過濾、同來源 engagement 百分位、缺值欄位、去重與每日 slot、缺憑證不扣次數、503 重試成功、重試耗盡、400 永久失敗、網路逾時轉 `verify_required`、兩步驟容器重用、重複執行不重發、官方 API endpoint／參數、CLI live 雙閘門與憑證只輸出名稱。

## 安全邊界

- Neon 連線強制 `default_transaction_read_only=on`，只 SELECT。
- 憑證值永不寫入 log／報告；CLI 只印名稱、是否齊全與缺哪些。
- 預設 dry-run；live 需 CLI 雙旗標與環境變數 ack。
- 不確定是否已發佈成功的網路錯誤轉 `verify_required`，不自動重試避免重複貼文。
- 缺憑證時回 `blocked_missing_credentials`，不消耗嘗試次數。

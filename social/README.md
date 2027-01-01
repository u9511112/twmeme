# TWmeme 社群自動發文管線（`social/`）

從既有 Neon／R2 唯讀選圖、進入人工審核佇列、用官方 API 發佈到 Threads／Instagram／Facebook 粉專，含容器狀態輪詢、重試、去重、防重與三平台模擬。

**目前狀態：實作、測試、本機模擬與 Windows 入口完成；三平台 Meta 憑證、`SOCIAL_LIVE_PUBLISH_ACK` 與 Doppler `twmeme` 存取均尚未具備，因此未真實發文、未套用正式 Neon migration、未啟用排程、未 push／merge／deploy。**

## 架構

```
Neon（唯讀 session：default_transaction_read_only=on）
  └─ social/neon_source.py        只 SELECT image + cached_url 資料列
       └─ social/selector.py      強迷因訊號／低迷因素材／風險／非迷因過濾、每日選片、可選 GET 驗圖退回
            └─ social/scheduler.py 時間閘門（台北 20:00）→ 跨日 backlog 檢查 → 寫 pending_review → Publisher
                 └─ social/publisher.py 審核狀態機、claim、stale 回收、每日上限、重試／verify_required
                      └─ social/platforms/{threads,instagram,facebook,base}.py
                           └─ 官方 Graph／Threads API（stdlib urllib）
╰─ 本地佇列：SQLite（social/store.py；migration：social/migrations/001_social_queue.sql）
╰─ 對應 Neon migration（未套用）：supabase/migrations/neon/005_social_posting.sql
```

### 模組

| 檔案 | 職責 |
|---|---|
| `social/config.py` | `Settings`（env 可調）、憑證名稱／權限、授權 runbook `AUTHORIZATION_GUIDE`、`.env` 載入、台北時區 |
| `social/models.py` | `Candidate`、`SocialPost`、`PlatformRequest`、`PlatformError`（含 `reset_container`、`container_status`） |
| `social/taxonomy.py` | 七類標籤、風險／非迷因／低迷因素材偵測、強迷因訊號、hashtags |
| `social/captions.py` | 只用資料列真實欄位產生文案；缺 OCR／描述就省略，不捏造 |
| `social/neon_source.py` | 唯一 Neon 讀取入口；強制唯讀交易，只執行 SELECT |
| `social/selector.py` | 過濾、同來源平台 engagement 百分位、加權分數、跨平台／歷史去重、`media_validator` 退回候選（最多 8 次） |
| `social/store.py` | SQLite WAL／busy timeout 佇列、原子 claim、attempts、runs、stale 回收、每日已發計數、backlog 查詢 |
| `social/publisher.py` | 核准／退回、stale 回收、每日上限、媒體 preflight、重試、`verify_required`、容器重用與重設 |
| `social/scheduler.py` | 每日 tick：時間閘門、跨日 backlog 跳過、選片入佇列、選片前驗圖、呼叫 Publisher、記錄 run |
| `social/authcheck.py` | `check-auth`：只用 GET 的身分／配額唯讀檢查，token 不外洩、錯誤訊息 redact |
| `social/simulate.py` | 三平台完整流程模擬（temp SQLite＋scripted transport，0 網路呼叫） |
| `social/cli.py` | CLI 入口（`python -m social.cli ...`） |
| `social/summary.py` | 佇列／報告文字與 JSON 輸出、憑證狀態（只報名稱） |
| `scripts/social/` | Windows 直接入口：`run-social.ps1`、`run-social.cmd`、`verify-social.ps1`、`check-auth.ps1`、`simulate-social.ps1` |
| `tests/social/` | 111 個 stdlib unittest 測試 |

## 官方 Meta 規格（2026-12-27 以 Keenable 網頁工具重查）

Graph API 最新版本為 **v27.0**（`META_GRAPH_VERSION` 預設值）。

| 平台 | 官方文件（來源） | 實作要點 |
|---|---|---|
| 通用 changelog | https://developers.facebook.com/documentation/development/graph-api/changelog/version27.0 | 確認最新為 v27.0 |
| Threads | https://developers.facebook.com/documentation/threads/posts 、https://developers.facebook.com/documentation/threads/troubleshooting | `POST /{threads-user-id}/threads`（`media_type=IMAGE`、`image_url`、`text`）→ 輪詢 → `POST /{threads-user-id}/threads_publish`（`creation_id`） |
| Threads 容器狀態 | 同上 troubleshooting | `GET /{threads-container-id}?fields=status,error_message`；`status` 為 `IN_PROGRESS`／`FINISHED`／`ERROR`／`EXPIRED`／`PUBLISHED`；只有 `FINISHED` 可發佈（約等 30 秒、每分鐘查一次、最多 5 分鐘）；`PUBLISHED` 代表已發，同 `creation_id` 再呼叫 `threads_publish` 會回傳既有 ID、不重複發文 |
| Instagram | https://developers.facebook.com/documentation/instagram-platform/content-publishing 、https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/media 、https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-container | `POST /{ig-user-id}/media`（`image_url`、`caption`）→ 輪詢 → `POST /{ig-user-id}/media_publish`（`creation_id`）；僅接受 JPEG、檔 ≤ 8 MB、比例 4:5～1.91:1、寬 ≥ 320（超過 1440 縮放）、公開 URL；資料庫缺寬高時以實圖 bytes 判定 |
| Instagram 容器狀態 | 同上 ig-container reference | `GET /{ig-container-id}?fields=status_code`；`status_code` 為 `IN_PROGRESS`／`FINISHED`／`ERROR`／`EXPIRED`／`PUBLISHED`；只有 `FINISHED` 可發佈，錯誤 2207027（media not ready）可重試／查狀態；若為 `PUBLISHED` 絕不重送 `media_publish`，本管線轉 `verify_required` 由人工確認 |
| Facebook 粉專 | https://developers.facebook.com/documentation/pages-api/posts 、https://developers.facebook.com/docs/graph-api/reference/page/photos | 單步驟 `POST /{page-id}/photos`（`url`、`caption`、`published=true`）；`caption` 支援、照片檔 ≤ 10 MB（本機 preflight 以 10 MiB 擋）、無容器輪詢；5xx／網路逾時結果不確定，不自動重試、轉 `verify_required` |

輪詢預設：先等 `SOCIAL_CONTAINER_POLL_INITIAL_WAIT_SECONDS=30` 秒再查第一次，之後每 `SOCIAL_CONTAINER_POLL_INTERVAL_SECONDS=60` 秒查一次，最多 `SOCIAL_CONTAINER_POLL_MAX_CHECKS=5` 次且總等待不超過 `SOCIAL_CONTAINER_POLL_TIMEOUT_SECONDS=300` 秒（可調整；測試以模擬時鐘驗證，不真的等待）。未到 `FINISHED` 或輪詢次數用盡時，保留 `remote_container_id` 進 `retry_wait`，下次重用同一容器；`ERROR`／`EXPIRED` 清空容器，下次重建。

## 選圖品質與篩選

- 只用 `media_type='image'`、有 `cached_url`、副檔名符合平台（IG 僅 `.jpg/.jpeg`；Threads／FB 可 `.png`）、有 tags 且可審核。
- **強迷因訊號**（預設必要，`SOCIAL_REQUIRE_MEME_SIGNAL=1`）：tag 先以 `、，,;；/|\s` 拆成 token，只做整 token 精確比對，避免 `迷因角色`、`遊戲梗圖` 等複合雜訊通過；核心 tag 為 `迷因`／`梗圖`／`迷因圖`／`搞笑`／`自嘲`／`吐槽`／`顏藝`／`幽默`／`惡搞`／`笑死`／`好笑`／`黑色幽默`／`荒謬`／`大笑`／`表情包`／`日常梗圖` 等。單有 VLM 雜訊 tag `反應圖` **不算**強訊號；`反應圖` 需搭配 OCR 文字（圖片上的對白／哏）或標題／描述中的迷因字詞才算。標題比對 `迷因／梗圖／笑死／傻眼／無言／崩潰／吐槽／自嘲／顏藝／表情包／搞笑／幽默／荒謬／惡搞／反差／有梗／玩梗`；描述只比對明確迷因字詞（不含「搞笑氛圍」等描述語）。
- **排除低迷因素材**（預設開啟，`SOCIAL_EXCLUDE_LOW_MEME_FORMAT=1`）：
  - tag：排行榜、投票、抽卡、轉蛋、卡池、應用商店、商店頁面、數據圖表／統計圖、遊戲／動畫截圖、遊戲介面／界面、遊戲畫面、遊戲梗圖、遊戲迷因、遊戲功能介紹、遊戲宣傳、遊戲攻略、遊戲安裝、遊戲地圖、遊戲直播／實況、影片截圖、實況截圖、新聞、表格、通知、純文字、社群貼文截圖、推文截圖、討論、回憶討論、語錄、勵志、勸勉、哀悼、標誌、設計圖、開箱、數據分析、速通排名、任務、通關、卡牌、手辦、模型、玩具、收藏、周邊、合集、遊戲、直播、實況、排隊、人龍、障礙者手帳、證件、執照、病歷等。
  - **原始漫畫／動畫情境**：tag 含 `漫畫`／`漫畫分鏡`／`動漫`／`動畫`／`二次元`／`對話`／`對白`／`對話框` 等且**沒有**核心強迷因 tag 時，視為原始截圖或漫畫分鏡而排除（有 `搞笑`／`吐槽`／`迷因` 等核心 tag 的四格／反應漫畫仍保留）。
  - 文字（title／description／OCR）：影片平台與浮水印（`bilibili`、`youtube`、`抖音`、`進度條`、`浮水印`）、社群貼文截圖（`推特`、`社交媒體上發文`、`社群貼文截圖`、`翻譯自`）、遊戲介面／表格／排行榜／虛擬數據、`純文字`、`通知信`、`語錄`、`訃聞`，以及身分證件／病歷等 PII 文件（`身心障礙者手帳`、`證件`、`病歷` 等）。
- **非迷因標題前綴**排除：`[公告]`、`[情報]`、`[新聞]`、`[討論]`、`[轉錄]`、`[訃聞]` 等及 `Re:`。
- **風險過濾**比網站嚴格，涵蓋 `18+`／`hide-adult`／`adult-reviewed`、`TITLE_RISK_RE`（少女、學生、制服、約炮、人妻、偷拍、外流、調教、色情等），檢查 title／OCR／description／tags。
- **`--verify-media`**：選片前真實 GET 圖片 bytes，嗅探 JPEG／PNG magic、解析實際寬高（資料庫 `width`／`height` 缺值時以實圖 bytes 為準）、檢查大小與平台比例／格式限制；不合格就退回下一候選（最多 8 次），記錄 `media_verification` 與 `rejected_before`（含錯誤代碼）。
- 分數：engagement 0.45（**只在同來源 platform 內做百分位**）、recency 0.25（14 天半衰期）、一項強迷因訊號 0.20、內容豐富度 0.10。缺值列入 `missing_fields`，不假裝有值。
- 文案 hashtags 去重；只用資料列真實欄位，不捏造。

### 資料統計（同一口徑：依 `web/db.js` 相同安全過濾條件 `SAFE`）

- 全期：`all_total` 13,363；`safe_total` 10,062。
- 全期安全延伸檔名：jpeg 7,950、png 1,971、webp 87、jpg 54（合計 10,062）。
- 近 30 天：`safe_total` 1,037；jpeg 829、png 201、webp 7（合計 1,037）。
- 全部來源平台為 `ptt`。

## 發佈安全模型與狀態機

- 預設 **dry-run**。正式發佈需同時具備 CLI `--live --ack-live` 與環境變數 `SOCIAL_LIVE_PUBLISH_ACK=YES_POST_TO_SOCIAL`。
- 預設人工審核：選片寫入 `pending_review`，須 `review approve` 才會出現在可發佇列；`--auto-approve` 為明確 opt-in。
- 狀態機：`pending_review → approved/rejected`；發佈 claim 進 `publishing`；成功 `posted`；可重試錯誤 → `retry_wait`（base 60s、指數退避、上限 3600s、最多 3 次）；永久錯誤／次數耗盡 → `failed`；不確定錯誤 → `verify_required`（不自動重發）；缺憑證 → `blocked_missing_credentials`（不 claim、不扣次數、不呼叫網路）。
- **崩潰／斷線防重**：`recover_stale_publishing` 將超過 `SOCIAL_PUBLISHING_STALE_SECONDS`（預設 900 秒）仍停在 `publishing` 的列轉 `verify_required`，不自動重發。
- **每日上限**：`per_platform_per_day`（預設 1）以成功 `posted_at` 的台北日期計數；同日多列 due 時其餘標為 `deferred_daily_limit`，不 claim。
- **跨日積壓**：某平台若仍有較早 `run_date` 的未完成列（`pending_review`／`approved`／`publishing`／`retry_wait`／`verify_required`），當日不為該平台選新片，避免補跑時爆量。
- **併發**：SQLite WAL＋busy timeout，`claim_for_publish` 以條件式 UPDATE 保證單一贏家。
- **防重**：`UNIQUE(platform, meme_id)`、`idempotency_key = "{platform}:{meme_id}"`、每平台 `meme_phash` 去重、每日 active slot 部分唯一索引（`rejected` 可補選）、兩步驟平台重用 `remote_container_id`；IG 容器已 `PUBLISHED` 不重送、Threads `PUBLISHED` 依官方 idempotent 取回既有 ID。

## 憑證與授權（登入授權前最後一步）

| 平台 | 環境變數（只列名稱） | 必要權限 | 建議權限 | Token 類型／流程 |
|---|---|---|---|---|
| Threads | `THREADS_USER_ID`、`THREADS_ACCESS_TOKEN` | `threads_basic`、`threads_content_publish`（非測試者需 Advanced Access） | — | Threads user access token；Meta app 的 Threads API use case |
| Instagram | `IG_USER_ID`、`IG_ACCESS_TOKEN` | 預設 Facebook Login flow：`instagram_basic`、`instagram_content_publish`、`pages_read_engagement`（非測試者需 Advanced Access）；若 `IG_API_BASE_URL=https://graph.instagram.com` 走 Instagram Login flow：只准用 `instagram_business_basic`、`instagram_business_content_publish`，不可混用 | — | 預設 Facebook Login flow：連結 IG professional account 的 Page access token（`graph.facebook.com/v27.0`）；app user 需對該連結粉專具 `MANAGE` 或 `CREATE_CONTENT` 任務，目標須為連結粉專的 IG 專業帳號。Instagram Login flow 用 Instagram User access token（`graph.instagram.com/v27.0`） |
| Facebook 粉專 | `FB_PAGE_ID`、`FB_PAGE_ACCESS_TOKEN` | `pages_manage_posts`、`pages_read_engagement`、`pages_show_list`、`pages_manage_engagement`（第一則留言必需） | `pages_read_user_content` | Facebook Page access token；Facebook Login for Business |

- 官方 API base：Threads `https://graph.threads.com/v1.0`；Instagram／Facebook `https://graph.facebook.com/v27.0`，版本可用 `META_GRAPH_VERSION` 覆寫。
- 目前狀態：本機 repo 根與 `scraper/.env`、四個設定檔、GitHub 均**沒有**任何 Meta 憑證，`SOCIAL_LIVE_PUBLISH_ACK` 未設。Doppler 專案 `twmeme` 存在，但本機現有 token 無權限讀取（`Doppler Error: This token does not have access to requested project 'twmeme'`），不可輸出任何 token 值。
- 完整登入授權前清單可用 `& $py -m social.cli auth-plan --json` 取得（含 env 名稱、權限、登入流程、media 限制、容器狀態、pre-login 步驟與官方文件 URL）。

### 業主登入授權前最後一步清單

1. 確認三個目標帳號：Threads 帳號、IG professional account（連結 Facebook 粉專）、Facebook 粉專；IG 連結粉專上 app user 需具 `MANAGE` 或 `CREATE_CONTENT`，Facebook 粉專可執行 CREATE_CONTENT／MANAGE，必要時完成 Page Publishing Authorization。
2. 在 Meta App Dashboard 建立／確認 app，啟用 Threads API use case、Instagram Graph API、Facebook Login for Business；加入目標帳號為開發角色。
3. 加入上表必要權限並申請 Advanced Access（IG Facebook Login flow 需含 `pages_read_engagement`，且不可混入 `instagram_business_*`；只有改用 `IG_API_BASE_URL=https://graph.instagram.com` 時才用 Instagram Login scopes）；用 App Dashboard Token Debugger 或 `check-auth` 確認實際 scope。
4. 取得三組 env 值（ID＋token），只透過 Doppler／環境變數注入，不寫入 repo、log、報告或 commit。
5. 設定完成後先跑 `scripts/social/check-auth.ps1 -ReadOnlyApiCheck`（只 GET 身分／配額、缺憑證自動跳過）與 `check-credentials --json`（全部 `complete=true`）。
6. 以 temp SQLite 跑 `--verify-media` 選片、人工目視圖片與文案、`review approve`、`publish --dry-run --verify-media` 確認三平台 payload 與圖片 valid。
7. 最後才設定 `SOCIAL_LIVE_PUBLISH_ACK=YES_POST_TO_SOCIAL` 並以 `--live --ack-live` 單筆刻意發佈；排程註冊另案確認。

## Windows 入口

所有腳本路徑：`scripts/social/`。PowerShell 腳本為 ASCII，避免 Windows PowerShell 5.1 編碼問題；Python 以 `SOCIAL_PYTHON`、本地 `scraper/.venv`、共用 `D:\aiproject\core\TWmeme\scraper\.venv`、`python` 依序嘗試。

```powershell
cd <worktree>

# 一鍵驗證：compileall → 111 測試（隔離 temp SQLite）→ 三平台模擬
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\social\verify-social.ps1
# 加入真實 Neon 唯讀＋R2 圖片 GET 驗證（需先設 NEON_DATABASE_URL 或 -EnvFile，不輸出值）
$env:NEON_DATABASE_URL = "<set from scraper/.env or Doppler>"
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\social\verify-social.ps1 -Neon
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\social\verify-social.ps1 -Neon -EnvFile "D:\aiproject\core\TWmeme\scraper\.env"

# 三平台模擬（temp SQLite、0 網路、不碰正式 social_state.db）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\social\simulate-social.ps1 -Json

# 憑證名稱／授權清單／唯讀身分檢查（不輸出 token 值）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\social\check-auth.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\social\check-auth.ps1 -ReadOnlyApiCheck -Json

# 日常操作（cmd 包裝或直接 PowerShell）
scripts\social\run-social.cmd -Action select -DbPath C:\path\to\queue.db -DryRun -VerifyMedia
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\social\run-social.ps1 -Action select -DbPath C:\path\to\queue.db -VerifyMedia
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\social\run-social.ps1 -Action review-list -DbPath C:\path\to\queue.db
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\social\run-social.ps1 -Action approve -PostId <POST_ID> -DbPath C:\path\to\queue.db
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\social\run-social.ps1 -Action publish-dry -DbPath C:\path\to\queue.db -VerifyMedia
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\social\run-social.ps1 -Action run-due -DbPath C:\path\to\queue.db -Force -VerifyMedia
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\social\run-social.ps1 -Action summary -Json
```

- `verify-social.ps1` 使用隨機 temp SQLite，結束後確認沒有建立正式 `social_state.db`，並清理暫存檔。
- `run-social.ps1 -Action publish-live` 需加 `-AckLive` 且環境變數已設 `SOCIAL_LIVE_PUBLISH_ACK=YES_POST_TO_SOCIAL`；目前不應執行。
- `run-social.ps1 -InjectDoppler` 會在無權限時靜默略過，不印出錯誤或密鑰。

## CLI

所有指令預設不發佈、不寫正式 Neon。資料庫路徑用 `SOCIAL_SQLITE_PATH` 或 `--db`（相對路徑以 repo 根目錄為基準）。本機請用 `D:\aiproject\core\TWmeme\scraper\.venv\Scripts\python.exe` 並設 `PYTHONUTF8=1`。

```powershell
$py = "D:\aiproject\core\TWmeme\scraper\.venv\Scripts\python.exe"
$env:PYTHONUTF8 = "1"

# 憑證名稱、缺口、授權清單
& $py -m social.cli check-credentials --json
& $py -m social.cli auth-plan --json
& $py -m social.cli check-auth --json   # 只 GET；缺憑證回 skipped_missing_credentials

# 讀 Neon 選片（--verify-media 真實 GET 驗圖並可退回候選）
& $py -m social.cli select --dry-run --verify-media --now "2026-12-27T20:00:00+08:00"
& $py -m social.cli select --verify-media

# 審核
& $py -m social.cli review list --status pending_review
& $py -m social.cli review approve <POST_ID>
& $py -m social.cli review reject <POST_ID> --reason "不適合"

# 預覽已核准項目的 API payload（含 status_checks 說明；--verify-media 驗圖）
& $py -m social.cli publish --dry-run --verify-media --now "2026-12-27T20:10:00+08:00"

# 一日排程 tick
& $py -m social.cli run-due --dry-run --force --verify-media --now "2026-12-27T20:00:00+08:00"
& $py -m social.cli run-due --dry-run --force --auto-approve

# 三平台完整模擬
& $py -m social.simulate --json

# 佇列／排程／憑證摘要
& $py -m social.cli summary --json
```

正式發佈（**目前不應執行；憑證未設定，且屬不可逆對外動作**）：

```powershell
$env:SOCIAL_LIVE_PUBLISH_ACK = "YES_POST_TO_SOCIAL"
& $py -m social.cli publish --live --ack-live
```

## 環境變數

| 名稱 | 預設 | 說明 |
|---|---|---|
| `NEON_DATABASE_URL` | （必要，供讀取） | 本機可放 `scraper/.env`；絕不輸出值 |
| `SOCIAL_SQLITE_PATH` | `social_state.db` | 本地佇列檔；測試與模擬一律用隔離 temp DB |
| `SOCIAL_PLATFORMS` | `threads,instagram,facebook` | 啟用平台 |
| `SOCIAL_SCHEDULE_TIME` | `20:00` | 台北時間排程 |
| `SOCIAL_PER_PLATFORM_PER_DAY` | `1` | 每平台每日上限 |
| `SOCIAL_RECENT_DAYS` | `30` | 候選時間窗 |
| `SOCIAL_MAX_ATTEMPTS` | `3` | 最大嘗試次數 |
| `SOCIAL_RETRY_BASE_SECONDS` | `60` | 退避基數（上限 3600s） |
| `SOCIAL_REQUEST_TIMEOUT_SECONDS` | `30` | HTTP 逾時 |
| `SOCIAL_DISTINCT_ACROSS_PLATFORMS` | `1` | 同日不同平台不選同一 meme |
| `SOCIAL_REQUIRE_MEME_SIGNAL` | `1` | 要求強迷因訊號 |
| `SOCIAL_EXCLUDE_LOW_MEME_FORMAT` | `1` | 排除低迷因素材 |
| `SOCIAL_CONTAINER_POLL_INITIAL_WAIT_SECONDS` | `30` | 建容器後第一次查狀態前等待秒數 |
| `SOCIAL_CONTAINER_POLL_INTERVAL_SECONDS` | `60` | 容器狀態輪詢間隔 |
| `SOCIAL_CONTAINER_POLL_MAX_CHECKS` | `5` | 容器狀態最多查詢次數 |
| `SOCIAL_CONTAINER_POLL_TIMEOUT_SECONDS` | `300` | 容器輪詢總等待上限（最多 5 分鐘） |
| `SOCIAL_PUBLISHING_STALE_SECONDS` | `900` | `publishing` 超過此秒數回收為 `verify_required` |
| `META_GRAPH_VERSION` | `v27.0` | Graph API 版本 |
| `THREADS_API_BASE_URL` | `https://graph.threads.com/v1.0` | Threads API base |
| `META_GRAPH_BASE_URL` | `https://graph.facebook.com` | Graph API base |
| `IG_API_BASE_URL` | （無） | 設為 `https://graph.instagram.com` 才走 Instagram Login flow |
| `SOCIAL_SITE_BASE` | `https://tw-meme.com` | 文案導流網址 |
| `SOCIAL_LIVE_PUBLISH_ACK` | （無） | 必須等於 `YES_POST_TO_SOCIAL` 才能 live |

## 三平台模擬（`social/simulate.py`）

使用暫存 SQLite 與 scripted transport，不呼叫網路、不碰正式佇列；10 個情境：

1. 選片只入 `pending_review`，不自動發文。
2. 容器輪詢（預設模擬時鐘）：Threads 前 5 次 `IN_PROGRESS`（等待 30／60／60／60／60 秒）排入重試並保留容器、不提前發佈；IG 等待 30／60 秒後 `FINISHED` 發佈；FB 單步發佈。
3. 重試重用同一容器並僅發佈一次；重跑 due 為 0、不再呼叫 API。
4. 狀態查詢使用官方欄位（`status,error_message`／`status_code,status`）。
5. 崩潰殘留 `publishing` 超過 stale 門檻回收為 `verify_required`，不自動重發。
6. 併發 claim 單一贏家。
7. 跨日積壓：前一日未完成列存在時，今日跳過該平台選片且不抓候選。
8. 每日上限：同日第二列 `deferred_daily_limit`，只發一篇。
9. 缺憑證：`blocked_missing_credentials`，不 claim、不扣次數、0 網路。
10. IG 容器 `PUBLISHED`：不再呼叫 `media_publish`，轉 `verify_required`。

## 排程註冊（範例，**未執行**）

正式啟用前先確認：Meta 憑證與權限齊全、人工看過至少一輪 `pending_review`、Neon migration 若需搬移佇列已另行審核套用。以下僅供日後參考，不要直接執行：

```powershell
$action = New-ScheduledTaskAction -Execute "D:\aiproject\core\TWmeme\scraper\.venv\Scripts\python.exe" `
  -Argument "-m social.cli run-due" -WorkingDirectory "D:\aiproject\core\TWmeme"
$trigger = New-ScheduledTaskTrigger -Daily -At "20:00"
Register-ScheduledTask -TaskName "TWmeme-Social-Posting" -Action $action -Trigger $trigger
```

## 佇列／migration

- SQLite migration 由 `QueueStore` 自動套用（`social/migrations/001_social_queue.sql`），WAL 模式＋busy timeout。
- Neon 對應檔 `supabase/migrations/neon/005_social_posting.sql` **尚未套用到正式 Neon**，也沒有被本管線寫入；正式切換前須另案審核。

## 測試

```powershell
cd <worktree>
$env:PYTHONUTF8 = "1"
& "D:\aiproject\core\TWmeme\scraper\.venv\Scripts\python.exe" -m unittest discover -s tests/social -t . -v
```

目前 111 個測試全過。涵蓋：核心強迷因訊號（複合 tag 拆 token、`反應圖` 需搭 OCR／文字）、迷因文字、低迷因素材（遊戲梗圖／功能介紹／`遊戲`／原始漫畫情境／影片截圖／社群貼文截圖／PII 文件）、風險／非迷因前綴過濾、`--verify-media` 退回候選（含 DB 缺寬高時以實圖 bytes 判定 IG 比例）、同來源 engagement 百分位、缺值欄位、去重與每日 slot、容器輪詢（IN_PROGRESS／FINISHED／ERROR／EXPIRED／PUBLISHED）、預設輪詢時序（30 秒後首次查、每 60 秒、最多 5 次、300 秒上限；以 fake sleep 驗證不實際等待）、重試重用容器、IG PUBLISHED 不重發、Facebook 5xx／逾時不確定不重試、stale `publishing` 回收、每日上限、跨日 backlog、併發 claim、缺憑證不扣次數、preflight GET bytes 格式／尺寸／比例驗證（IG ≤ 8 MiB 與 4:5～1.91:1 邊界、FB ≤ 10 MiB）、IG Facebook Login／Instagram Login 權限分流不混用、auth-plan／check-auth token 不外洩、hashtags 去重、三平台模擬 10 情境、CLI live 雙閘門。

## 安全邊界

- Neon 連線強制 `default_transaction_read_only=on`，只 SELECT。
- 憑證值永不寫入 log／報告／commit；CLI 只印名稱、是否齊全與缺哪些；`check-auth` 錯誤訊息會 redact token。
- 預設 dry-run；live 需 CLI 雙旗標與環境變數 ack。
- 不確定是否已發佈成功的網路錯誤／5xx 轉 `verify_required`，不自動重試避免重複貼文。
- 缺憑證時回 `blocked_missing_credentials`，不消耗嘗試次數。
- 測試／模擬使用暫存或記憶體 SQLite，不碰正式 `social_state.db`。

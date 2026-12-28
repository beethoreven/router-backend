# 中文

## router-backend — 好幾個 App 共用的後端服務

一個部署在 Render 的 Flask 服務，把好幾個 App 的後端放在同一個行程裡，每個 App 掛在自己的網址前綴底下。這份文件分成兩個獨立的部分，請依需求閱讀:

- **[專案報告](#專案報告)**：服務怎麼分給各 App、共用了哪些機制、為什麼這樣設計
- **[架設 SOP](#架設-sop)**：在本機跑起來、跑測試、部署到 Render 的步驟

這兩部分刻意分開，不要交叉閱讀；報告是背景知識，SOP 是操作手冊。

---

## 專案報告

### 這是什麼

好幾個個人專案都需要一個小後端，但 Render 免費方案的時數是整個 workspace 共用的，每個專案各開一個服務會很快用完。所以把它們合成一個服務：

```
https://router-backend-3hl2.onrender.com
  /health            保活用，不載入任何 App、不碰資料庫
  /ready             每個 App 載不載得起來（不碰資料庫）
  /all-mo-diary/...  全心日記（apps/all_mo_diary）
  /mama-fufood/...   媽媽記副食品（apps/mama_fufood）
  /mama-stocker/...  LINE 股票資訊 bot（apps/mama_stocker）
  /fireless-war/...  願浮沉2：無火戰爭（apps/fireless_war）
  /way-for-fun/...   寶寶走走（apps/way_for_fun）
  /all-know-note/... 全知筆記（apps/all_know_note）
  /find-my-family/... 你在哪兒（apps/find_my_family）
```

各 App 的 API、資料與上線步驟，寫在各自專案的 README。

### 系統架構

```
wsgi.py               gunicorn 進入點
router/
  root.py             MOUNTS（有哪些 App）、/health、/ready
  ip_gate.py          每個 IP 每天的總次數，在分派給各 App 之前計數
  dispatcher.py       每個 App 延遲載入；載入失敗只有那個前綴回 503
  settings.py         讀 <APP>__ 前綴的環境變數；設定寫錯服務直接起不來
shared/               各 App 共用的安全機制與基礎設施（見下一節）
apps/<套件>/          每個 App 一個套件，進入點是 create_app(settings)
tests/                router 與 shared 的測試；tests/<套件>/ 是各 App 自己的
```

**一個 App 壞掉不拖垮其他 App。** 每個 App 在第一次有請求時才載入；載入失敗，只有那個前綴回 503，其他前綴照常。`/health` 不載入任何 App，所以保活不會因為某個 App 的問題而失敗。

**每個 IP 每天有總次數上限。** Render 免費方案每月的對外流量是固定的，所有 App 共用，被拒絕的請求（401、404）一樣要回資料。所以在分派給各 App 之前先計數，不存在的網址也算；超過 `ROUTER_REQUESTS_PER_IP_PER_DAY`（預設 10,000）就回沒有內容的 429，台北時間隔天恢復。兩種請求不受限：`GET /health`（Render 的健康檢查，擋到它服務會一直被重啟），以及 App 驗過簽章的 webhook（訊息都從少數幾個 IP 送來，擋到就會漏訊息；路徑寫在 `MOUNTS` 的 `signed_paths`，App 驗過簽章後呼叫 `ip_limit.mark_trusted_sender`）。

### 共用的部分（`shared/`）

API 每個 App 不同，留在各自的 App；跟 API 沒有直接關係的安全機制與基礎設施只寫一份：

| 模組 | 做什麼 |
|---|---|
| `google_auth` | 驗 Google ID Token：形狀與 `kid` 先擋、Google 公鑰快取、抓公鑰 10 秒逾時；「無效」回 None、「Google 連不上」丟 `VerificationUnavailable`（回 503，不登出） |
| `app_pass` | App 自己的無狀態登入通行證（HMAC、180 天、30 天後換新） |
| `pass_revocations` | 「登出所有裝置」：某個帳號在某個時間以前拿到的通行證都失效；每個帳號只存一個時間（帳號編號存的是加了金鑰的雜湊），讀進記憶體，驗通行證不查資料庫 |
| `admin_auth` | 管理後台：session（只存 token 的 SHA-256、滑動到期，可另設從登入算起的絕對效期）、管理員名單（登入時先看記憶體裡的副本，不是管理員的不查資料庫）、`require_admin` 門 |
| `audit_log` | 管理後台的操作紀錄：每個寫入與被拒絕的請求，以及 App 指定要記的讀取（例如打開一則意見回饋），不記內容與 IP |
| `database` | 每次開一條連線、每個 App 與整個行程兩層上限、逾時、advisory lock 下建表一次 |
| `payload` | 請求大小上限、解析後最多幾個值、gzip 解壓上限（防壓縮炸彈） |
| `quota` | 每人每天的次數、今天收過的編號（記憶體、台北時間） |
| `own_links` | 連結是不是 App 自己的網站或 GitHub Release 頁面（後台存更新連結時用） |
| `ip_limit` | 從 Render 前面的代理標頭讀出真正的來源 IP（偽造的 `X-Forwarded-For` 換不掉）、每個 IP 的次數上限與封鎖；IP 只當記憶體裡計數的鍵 |
| `rejections` | 被拒絕的請求只計數，每分鐘一行彙總 |
| `snapshot_cache` | 公用資料的記憶體副本，熱路徑不碰資料庫 |
| `flask_app` | `new_app`：統一的 JSON 錯誤、大小上限；`allow_cors`：只收精確的來源 |
| `edits` | 後台存檔時，打開之後已經被別人改成別的內容的欄位不蓋掉，回 409 並說明是哪一欄 |
| `feedback_logs` | 意見回饋附的記錄檔：形狀與巢狀深度檢查、整個行程同時只解析一份、後台讀到壞的舊資料改顯示純文字 |
| `old_export` | 把舊版匯出檔轉成最新格式：另開一個有記憶體與時間上限的行程來做，不保存內容；每個帳號一天幾份、同時幾份、一天的回應總量都有上限 |
| `timeutil`、`textutil` | 現在時間、台北的「今天」、版本戳記；字素計數（時間只隨長度成長）、JSON 的巢狀深度與能不能存進資料庫 |

只有一個 App 用到的東西留在那個 App，就算跟安全有關也一樣（例如 LINE webhook 簽章）；等第二個 App 也要用，才搬進 `shared/`。`shared/` 的改動會同時影響每個 App。

### 設定：每個 App 一組前綴

所有 App 在同一份環境變數裡，所以每個變數都帶 App 的前綴：App 名稱轉大寫、連字號換成底線，再加兩個底線，例如 `MAMA_FUFOOD__DATABASE_URL`。App 不自己讀 `os.environ`，只從 `create_app(settings)` 拿到屬於自己的那一組。

**寫錯就起不來，不猜。** 下面這些情況服務直接啟動失敗，不會猜一個值繼續跑：沒有前綴的 `DATABASE_URL` 這類變數、前綴對不上任何 App（例如打錯字）、兩個 App 指到同一個資料庫或同一把 session 秘密、值被引號包住。猜錯的代價是一個 App 讀到另一個 App 的資料。在 Render 上，新版起不來時會繼續跑舊版。錯誤訊息只寫變數名稱，不寫值。

### 同一個行程裡的隔離

- **模組不互相蓋掉。** App 裡的 import 一律用相對路徑或 `apps.<套件>.…`；兩個 App 都有 `db.py` 時，裸的 `import db` 會讓其中一個拿到另一個的模組。測試會檢查這點。
- **App 之間不互相 import**，`shared/` 也不 import 任何 App、不讀環境變數、模組層不放可變的狀態。
- **秘密沒有隔離，這是刻意的取捨。** 所有 App 在同一個行程、同一份環境變數裡，任何一個 App 或它用的套件能執行任意程式，就讀得到每個 App 的秘密。要隔離就得拆成好幾個服務，超出免費方案。所以加進來的 App 與套件，都用「它出事等於全部出事」的標準看。
- **共用 16 條執行緒。** 一個卡住的對外連線就佔走一條，所以對外連線一律設逾時；App 載入時不開執行緒、不連資料庫。
- **只能一個 worker。** 每日次數上限與快取記在行程的記憶體裡，開兩個 worker 就會各算各的。

### 不記的東西

不印、不記秘密與使用者寫的內容；錯誤 log 只記例外的型別與位置。不保存 IP（gunicorn 的 access log 關掉）。回應格式統一是 `{"error": 給人看的訊息, "code": 代碼}`。

### 檔案結構

見上面「系統架構」。套件版本：直接相依寫在 `requirements.in`、`requirements-dev.in`；`requirements.txt`、`requirements-dev.txt` 是產生出來的，每個間接相依都釘版本、附雜湊。

### 已知限制

- 秘密在 App 之間沒有隔離（見上）。
- 只能一個 worker、16 條執行緒，所有 App 共用。
- 推到 `main` 就會部署整個服務，所有 App 一起重啟。
- Render 免費方案閒置會休眠，第一個請求要等服務醒來；需要即時回應的 App 要另外保活。

---

# 架設 SOP / Setup Guide

## Part A. 本機開發

### 1. 準備工具

- Python：版本寫在 `.python-version`，本機與 Render 用同一個。
- PostgreSQL 18（跟 Neon 同一個主版本），macOS 用 `brew install postgresql@18`。只有要跑資料庫相關的測試才需要。
- [uv](https://docs.astral.sh/uv/)：只有要重新產生鎖定檔時才需要。

### 2. 建虛擬環境、裝套件

虛擬環境是這個專案專用的 Python 套件資料夾（`.venv/`），不會影響電腦上其他專案。

```bash
python3.15 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
```

### 3. 本機設定

設定寫在 `router-backend/.env`（不進版本控制）。格式跟 Render 上的環境變數一樣，每個變數都要有 App 的前綴，例如：

```
ALL_MO_DIARY__DATABASE_URL=postgresql://postgres@localhost:5434/amd_dev
```

每個 App 需要哪些變數，見各自專案的 README。

### 4. 本機資料庫與服務

```bash
tools/local_db.sh start              # 在 .localdb/ 開一個 Postgres 18（port 5434），第一次會建好 amd_dev、amd_test
.venv/bin/python -m router.root      # 服務開在 http://localhost:5010
```

`tools/local_db.sh stop` 停掉資料庫。它不是系統服務，電腦重開後要再 `start` 一次。

### 5. 跑測試

```bash
TEST_DATABASE_URL=postgresql://postgres@localhost:5434/amd_test .venv/bin/python -m pytest
```

- 沒設 `TEST_DATABASE_URL` 時，需要資料庫的測試會略過，其他照跑。
- 每次跑測試都會在同一台資料庫伺服器上另外建一個 `amd_test_run_<行程編號>`，測試只用它，跑完就刪掉；`amd_test` 本身不會被寫入。所以幾個視窗或幾份 checkout 同時跑也不會互相清掉資料。中途被強制結束而留下的，下次跑時會一併刪掉。`TEST_DATABASE_URL` 不能指向正式資料庫的伺服器。

### 6. 更新套件

改了 `requirements.in` 或 `requirements-dev.in` 之後，重新產生鎖定檔：

```bash
uv pip compile requirements.in --generate-hashes --python-version 3.15 --no-header --annotation-style line -o requirements.txt
uv pip compile requirements-dev.in --generate-hashes --python-version 3.15 --no-header --annotation-style line -o requirements-dev.txt
```

檔案裡有雜湊時，pip 會要求每個套件都比對雜湊，Render 照常 `pip install -r requirements.txt` 就好。

## Part B. 部署到 Render

1. 到 [Render](https://dashboard.render.com/) 按 **New → Web Service**，選這個 repo。這個服務要單獨放在一個 workspace：免費方案的 750 小時是整個 workspace 共用的。
2. **Region** 選 Singapore（跟 Neon 的資料庫同一區），**Instance Type** 選 Free。
3. **Build Command**：`pip install -r requirements.txt`。Python 版本會從 `.python-version` 讀。
4. **Start Command**：`gunicorn wsgi:app --workers 1 --threads 16 --timeout 120`。只能一個 worker（見專案報告）。
5. **Health Check Path**：`/health`。
6. **Environment**：照各 App 專案 README 的環境變數表填，每個都帶 App 的前綴。
7. 推到 `main` 就會自動部署。設定檢查不過時，新版起不來，Render 繼續跑舊版。
8. 確認：

   ```bash
   curl https://<服務網址>/health    # {"commit": "...", "ok": true}
   curl https://<服務網址>/ready     # 每個 App 都要是 loaded: true
   curl https://<服務網址>/all-mo-diary/ready    # old_exports 要是 ok：舊版匯出檔在這裡轉得動
   curl https://<服務網址>/mama-fufood/ready     # 同上
   ```

## Part C. 環境變數總覽

每個變數都要加上 App 的前綴（`ALL_MO_DIARY__`、`MAMA_FUFOOD__`、`MAMA_STOCKER__`、`FIRELESS_WAR__`、`WAY_FOR_FUN__`、`ALL_KNOW_NOTE__`、`FIND_MY_FAMILY__` 這種形式，見上面的規則）。各變數的意思與是否必填，見各 App 專案的 README。

| App | 用到的變數 |
|---|---|
| all-mo-diary | `DATABASE_URL`、`GOOGLE_CLIENT_ID`、`SESSION_SECRET`、`ALLOWED_ORIGINS`、`FIRST_ADMIN_EMAIL`、`GITHUB_TOKEN`、`FONTS_REPO`、`APP_REPO`，以及幾個選填的上限與逾時 |
| mama-fufood | `DATABASE_URL`、`GOOGLE_CLIENT_ID`、`SESSION_SECRET`、`ALLOWED_ORIGINS`、`FIRST_ADMIN_EMAIL`、`APP_REPO`，以及幾個選填的上限與逾時 |
| mama-stocker | `DATABASE_URL`、`LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN`、選填的 `DRY_RUN_KEY` 與逾時 |
| fireless-war | `GOOGLE_CLIENT_ID`、`PERMITTED_USERS`、`SERVICE_ACCOUNT_JSON`、`DRIVE_FOLDER_ID`、`APPS_SCRIPT_URL`、`APPS_SCRIPT_SECRET`、`ALLOWED_ORIGINS`，以及 demo 用的 `DEMO_DRIVE_FOLDER_ID`、`DEMO_APPS_SCRIPT_URL`、`DEMO_APPS_SCRIPT_SECRET` |
| way-for-fun | `DATABASE_URL`、`GOOGLE_MAPS_API_KEY`、`ALLOWED_ORIGINS`、`FAMILY_KEY`（至少 32 個字元的亂數），以及幾個選填的每日上限與逾時（`ANTHROPIC_API_KEY` 只在本機的離線分類用，不放 Render） |
| all-know-note | `DATABASE_URL`、`GOOGLE_CLIENT_ID`、`SESSION_SECRET`、`ALLOWED_ORIGINS`、`FIRST_ADMIN_EMAIL`、`GITHUB_TOKEN`、`FONTS_REPO`、`APP_REPO`，以及幾個選填的上限與逾時 |
| find-my-family | `DATABASE_URL`、`GOOGLE_CLIENT_ID`、`SESSION_SECRET`、`ALLOWED_ORIGINS`、`FIRST_ADMIN_EMAIL`，以及幾個選填的回報門檻與上限 |

`DATABASE_URL` 與 `SESSION_SECRET` 每個 App 都必須不同，相同的話服務起不來。

整個服務共用、不加 App 前綴的只有一個，選填：`ROUTER_REQUESTS_PER_IP_PER_DAY`，每個 IP 每天（台北時間）最多幾次請求，預設 10,000。

---

# English

## router-backend — one backend service shared by several apps

A Flask service on Render that runs the backends of several apps in one process, each under its own URL prefix. This document has two independent parts; read whichever you need:

- **[Project Report](#project-report)**: how the service is split between apps, what they share, and why it is designed this way
- **[Setup Guide](#setup-guide)**: running it locally, running the tests, and deploying to Render

The two parts are deliberately separate; the report is background, the guide is the manual.

---

## Project Report

### What This Is

Several personal projects each need a small backend, but Render's free hours are shared by the whole workspace, so one service per project would use them up quickly. They are combined into one service:

```
https://router-backend-3hl2.onrender.com
  /health            keep-alive; loads no app and never touches a database
  /ready             whether each app loads (no database)
  /all-mo-diary/...  all-mo-diary (apps/all_mo_diary)
  /mama-fufood/...   mama-fufood (apps/mama_fufood)
  /mama-stocker/...  mama-stocker, a LINE stock-info bot (apps/mama_stocker)
  /fireless-war/...  fireless-war (apps/fireless_war)
  /way-for-fun/...   way-for-fun (apps/way_for_fun)
  /all-know-note/... all-know-note (apps/all_know_note)
  /find-my-family/... find-my-family (apps/find_my_family)
```

Each app's API, data and go-live steps are in its own project's README.

### Architecture

```
wsgi.py               gunicorn entry point
router/
  root.py             MOUNTS (which apps exist), /health, /ready
  ip_gate.py          the daily request count per IP, taken before any app is reached
  dispatcher.py       loads each app lazily; a failed load answers 503 on that prefix only
  settings.py         reads <APP>__-prefixed environment variables; a wrong setting stops the service
shared/               security mechanisms and infrastructure shared by the apps (next section)
apps/<package>/       one package per app; the entry point is create_app(settings)
tests/                tests for router and shared; tests/<package>/ holds each app's own
```

**One broken app does not take the others down.** Each app is loaded on its first request; if loading fails, only that prefix answers 503 and the others keep working. `/health` loads no app, so keep-alive never fails because of one app's problem.

**Each IP has a daily request limit.** Render's free plan includes a fixed amount of outbound traffic a month, shared by every app, and a refused request (401, 404) still costs a response. Requests are therefore counted before they reach an app, unknown URLs included; past `ROUTER_REQUESTS_PER_IP_PER_DAY` (default 10,000) the answer is a 429 with no body, until the next day in Taipei time. Two kinds of request are exempt: `GET /health` (Render's health check; refusing it would make Render restart the service over and over) and webhooks whose signature the app has verified (they all come from a few IPs, and a refused one is a lost message; the path is declared in `signed_paths` in `MOUNTS`, and the app calls `ip_limit.mark_trusted_sender` after checking the signature).

### Shared Code (`shared/`)

APIs differ per app and stay in each app; security mechanisms and infrastructure that are not part of an API are written once:

| Module | What it does |
|---|---|
| `google_auth` | Verifies Google ID tokens: shape and `kid` checked first, Google's keys cached, 10 s timeout on fetching them; "invalid" returns None, "Google unreachable" raises `VerificationUnavailable` (answered 503, no sign-out) |
| `app_pass` | Each app's own stateless sign-in pass (HMAC, 180 days, renewed after 30) |
| `pass_revocations` | "Sign out of all devices": the passes an account got before a given time stop working; one time stored per account (the account id as a keyed hash), read into memory, so checking a pass needs no database lookup |
| `admin_auth` | Admin dashboards: sessions (only the token's SHA-256 is stored, sliding expiry, optionally an absolute limit counted from sign-in), the admin list (sign-in goes by a copy in memory first, so a non-admin costs no database lookup), the `require_admin` gate |
| `audit_log` | The admin dashboards' audit log: every write and every refused request, plus the reads an app marks (such as opening one feedback report), without contents or IPs |
| `database` | One connection per use, two caps (per app and per process), timeouts, tables created once under an advisory lock |
| `payload` | Request size limit, how many values a body may hold once parsed, and a gzip decompression limit (against compression bombs) |
| `quota` | Per-person daily counts and the ids taken today (in memory, Taipei time) |
| `own_links` | Whether a link leads to an app's own website or GitHub releases (for the update link saved in an admin console) |
| `ip_limit` | Reads the caller's real IP from the headers of the proxies in front of Render (a forged `X-Forwarded-For` doesn't change it); per-IP limits and blocking; an IP is only a counting key in memory |
| `rejections` | Refused requests are only counted, summarised in one line per minute |
| `snapshot_cache` | In-memory copy of public data so hot paths skip the database |
| `flask_app` | `new_app`: uniform JSON errors and size limit; `allow_cors`: exact origins only |
| `edits` | A save in an admin console doesn't overwrite a field someone else has changed since the page was drawn: a 409 that says which one |
| `feedback_logs` | The log bundle attached to feedback: shape and nesting checks, one parsed at a time in the whole process, broken old reports shown as text in the admin console |
| `old_export` | Converts an old export file to the latest format in a process of its own with limits on memory and time, keeping nothing; files per account and day, files at once and a day's answers are limited |
| `timeutil`, `textutil` | Current time, Taipei's "today", version stamps; grapheme counting (time grows only with length), JSON nesting depth and whether the database takes it |

Code only one app needs stays in that app, even when it is security-related (for example LINE webhook signatures); it moves into `shared/` once a second app needs it. A change in `shared/` affects every app at once.

### Settings: one prefix per app

All apps share one set of environment variables, so every variable carries its app's prefix: the app name upper-cased, hyphens turned into underscores, followed by two underscores, e.g. `MAMA_FUFOOD__DATABASE_URL`. Apps never read `os.environ` themselves; they get only their own set from `create_app(settings)`.

**A mistake stops the service instead of being guessed around.** The service refuses to start on: a variable such as `DATABASE_URL` without a prefix, a prefix that matches no app (a typo, say), two apps pointing at the same database or the same session secret, or a value wrapped in quotes. A wrong guess would mean one app reading another app's data. On Render, a version that fails to start leaves the previous one running. Error messages name the variable, never its value.

### Isolation inside one process

- **Modules don't overwrite each other.** Imports inside an app are relative or `apps.<package>.…`; with two apps each having a `db.py`, a bare `import db` would hand one app the other's module. Tests check this.
- **Apps never import each other**, and `shared/` imports no app, reads no environment variables and keeps no mutable state at module level.
- **Secrets are not isolated; this is a deliberate trade-off.** All apps share one process and one set of environment variables, so any app or library that can run arbitrary code can read every app's secrets. Isolation would mean several services, beyond the free plan. Every app and library added is therefore judged as "if it goes wrong, everything does".
- **16 shared threads.** A stuck outside call holds one, so every outside call has a timeout, and apps start no threads and open no database connections while loading.
- **A single worker only.** Daily limits and caches live in process memory; two workers would each keep their own.

### What is never logged

Secrets and user-written content are never printed or logged; error logs record only the exception type and location. IPs are not kept (gunicorn's access log is off). Responses always use `{"error": message for people, "code": code}`.

### File Structure

See "Architecture" above. Package versions: direct dependencies are in `requirements.in` and `requirements-dev.in`; `requirements.txt` and `requirements-dev.txt` are generated, with every transitive dependency pinned and hashed.

### Known Limitations

- Secrets are not isolated between apps (see above).
- One worker and 16 threads, shared by every app.
- Pushing to `main` deploys the whole service and restarts every app.
- Render's free plan sleeps when idle, so the first request waits for the service to wake; apps that must answer promptly need their own keep-alive.

---

# Setup Guide

## Part A. Local development

### 1. Tools

- Python: the version is in `.python-version`; use the same one locally and on Render.
- PostgreSQL 18 (the same major version as Neon); on macOS `brew install postgresql@18`. Only needed for the database tests.
- [uv](https://docs.astral.sh/uv/): only needed to regenerate the lock files.

### 2. Virtual environment and packages

A virtual environment is a Python package folder just for this project (`.venv/`); it doesn't affect other projects on the computer.

```bash
python3.15 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
```

### 3. Local settings

Settings go in `router-backend/.env` (not in version control). The format matches Render's environment variables, and every variable needs its app's prefix, for example:

```
ALL_MO_DIARY__DATABASE_URL=postgresql://postgres@localhost:5434/amd_dev
```

Which variables each app needs is in that project's README.

### 4. Local database and service

```bash
tools/local_db.sh start              # a Postgres 18 in .localdb/ (port 5434); the first run creates amd_dev and amd_test
.venv/bin/python -m router.root      # the service runs at http://localhost:5010
```

`tools/local_db.sh stop` stops the database. It is not a system service; after a restart, run `start` again.

### 5. Tests

```bash
TEST_DATABASE_URL=postgresql://postgres@localhost:5434/amd_test .venv/bin/python -m pytest
```

- Without `TEST_DATABASE_URL`, the database tests are skipped and the rest still run.
- Each run creates its own `amd_test_run_<pid>` on the same database server, uses only that, and drops it at the end; `amd_test` itself is never written to. So several windows or checkouts can run the tests at once without emptying each other's data. Copies left by a run that was killed are dropped by the next run. Never point `TEST_DATABASE_URL` at a production server.

### 6. Updating packages

After changing `requirements.in` or `requirements-dev.in`, regenerate the lock files:

```bash
uv pip compile requirements.in --generate-hashes --python-version 3.15 --no-header --annotation-style line -o requirements.txt
uv pip compile requirements-dev.in --generate-hashes --python-version 3.15 --no-header --annotation-style line -o requirements-dev.txt
```

With hashes in the file, pip requires every package to match its hash; Render's plain `pip install -r requirements.txt` works as is.

## Part B. Deploying to Render

1. On [Render](https://dashboard.render.com/), click **New → Web Service** and pick this repo. Keep this service in a workspace of its own: the free plan's 750 hours are shared by the whole workspace.
2. **Region**: Singapore (the same region as the Neon databases); **Instance Type**: Free.
3. **Build Command**: `pip install -r requirements.txt`. The Python version is read from `.python-version`.
4. **Start Command**: `gunicorn wsgi:app --workers 1 --threads 16 --timeout 120`. One worker only (see the report).
5. **Health Check Path**: `/health`.
6. **Environment**: fill in each app's variables from its project README, each with the app's prefix.
7. Every push to `main` deploys automatically. If the settings check fails, the new version doesn't start and Render keeps running the old one.
8. Check:

   ```bash
   curl https://<service URL>/health    # {"commit": "...", "ok": true}
   curl https://<service URL>/ready     # every app should show loaded: true
   curl https://<service URL>/all-mo-diary/ready    # old_exports should be ok: old export files convert here
   curl https://<service URL>/mama-fufood/ready     # the same
   ```

## Part C. Environment variables

Every variable needs the app's prefix (`ALL_MO_DIARY__`, `MAMA_FUFOOD__`, `MAMA_STOCKER__`, `FIRELESS_WAR__`, `WAY_FOR_FUN__`, `ALL_KNOW_NOTE__`, `FIND_MY_FAMILY__`, following the rule above). What each variable means and whether it is required is in each app's project README.

| App | Variables it uses |
|---|---|
| all-mo-diary | `DATABASE_URL`, `GOOGLE_CLIENT_ID`, `SESSION_SECRET`, `ALLOWED_ORIGINS`, `FIRST_ADMIN_EMAIL`, `GITHUB_TOKEN`, `FONTS_REPO`, `APP_REPO`, plus some optional limits and timeouts |
| mama-fufood | `DATABASE_URL`, `GOOGLE_CLIENT_ID`, `SESSION_SECRET`, `ALLOWED_ORIGINS`, `FIRST_ADMIN_EMAIL`, `APP_REPO`, plus some optional limits and timeouts |
| mama-stocker | `DATABASE_URL`, `LINE_CHANNEL_SECRET`, `LINE_CHANNEL_ACCESS_TOKEN`, optional `DRY_RUN_KEY` and timeouts |
| fireless-war | `GOOGLE_CLIENT_ID`, `PERMITTED_USERS`, `SERVICE_ACCOUNT_JSON`, `DRIVE_FOLDER_ID`, `APPS_SCRIPT_URL`, `APPS_SCRIPT_SECRET`, `ALLOWED_ORIGINS`, and the demo's `DEMO_DRIVE_FOLDER_ID`, `DEMO_APPS_SCRIPT_URL`, `DEMO_APPS_SCRIPT_SECRET` |
| way-for-fun | `DATABASE_URL`, `GOOGLE_MAPS_API_KEY`, `ALLOWED_ORIGINS`, `FAMILY_KEY` (random, at least 32 characters), plus some optional daily limits and timeouts (`ANTHROPIC_API_KEY` is only for the offline classification on a local machine, not on Render) |
| all-know-note | `DATABASE_URL`, `GOOGLE_CLIENT_ID`, `SESSION_SECRET`, `ALLOWED_ORIGINS`, `FIRST_ADMIN_EMAIL`, `GITHUB_TOKEN`, `FONTS_REPO`, `APP_REPO`, plus some optional limits and timeouts |
| find-my-family | `DATABASE_URL`, `GOOGLE_CLIENT_ID`, `SESSION_SECRET`, `ALLOWED_ORIGINS`, `FIRST_ADMIN_EMAIL`, plus some optional reporting thresholds and limits |

`DATABASE_URL` and `SESSION_SECRET` must differ between apps; if two match, the service won't start.

One optional variable belongs to the whole service and takes no app prefix: `ROUTER_REQUESTS_PER_IP_PER_DAY`, the most requests one IP may send per day (Taipei time); default 10,000.

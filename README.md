# poe2-pricer-public

按需查詢的 Path of Exile 2 物品估價服務：貼上裝備文字或截圖，查詢官方市集並排除釣魚單後給出價格區間。

## 架構原則

- **純按需查詢**：只有使用者主動送出估價時才呼叫外部 API。
- **無任何背景定時查詢**：不得加入排程器、輪詢或常駐背景工作。
- **非 root 容器**：容器映像必須以非 root 使用者執行（`appuser`，UID/GID 1000）。
- **API Key 僅存後端**：New API 金鑰與 `POESESSID` 只從後端環境變數讀取，不得回傳前端、寫入日誌或提交至版本庫。
- **不對公網開放**：`BIND_HOST` 預設為 `127.0.0.1`，部署時須明確指定區網或 Tailscale IP；`0.0.0.0`、`::` 與公網 IP 會在載入設定時被拒絕。

## 快速開始（自行部署）

需要 [uv](https://docs.astral.sh/uv/) 與 Python 3.12+。本專案不包含任何預先配置的 API 憑證、私人服務、使用者資料或估價歷史。

```sh
git clone https://github.com/coolwei/poe2-pricer-public.git
cd poe2-pricer-public
uv sync --frozen
cp .env.example .env   # Windows PowerShell: Copy-Item .env.example .env
```

編輯自己的 `.env`：

| 變數 | 如何填寫 |
| --- | --- |
| `NEW_API_BASE_URL` | 自己的 OpenAI 相容 API Base URL（通常至 /v1） |
| `NEW_API_API_KEY` | 自己的 API Key |
| `NEW_API_VISION_MODEL` | 支援圖片輸入的模型 ID（網頁截圖辨識需要） |
| `NEW_API_TEXT_MODEL` | 用於挑選核心詞綴的文字模型 ID（可空白，使用本地規則） |
| `NEW_API_REASONING_EFFORT` | 預設 medium；模型不支援時留空 |
| `POE2_REALM` | intl 國際服或 tw 台服 |
| `POE2_LEAGUE` | 自己查詢的聯盟名稱，預設 Standard |
| `POE2_POESESSID` | 如官方市集需要登入，使用自己對應伺服器的 Session Cookie；先留空測試 |
| `BIND_HOST` / `BIND_PORT` | 預設 127.0.0.1:8088 |
| `DB_PATH` | 估價歷史與快取，預設 data/poe2_pricer.db |

若只使用 MCP 或貼上純文字查價，不必配置 AI API；網頁截圖辨識則須填寫自己的 Vision 端點與模型。不要把任何憑證留在程式碼、提交紀錄或公開 Issue。

```sh
uv run uvicorn poe2_pricer.web.app:app --host 127.0.0.1 --port 8088 --no-access-log
```

開啟 http://127.0.0.1:8088/；健康檢查為 http://127.0.0.1:8088/health。

## 隱私與網路安全

- 本機 SQLite 僅保存自己執行後產生的查價紀錄與快取；不會繼承其他部署的紀錄。不分享 `.env`、`data/` 或瀏覽器 Session Cookie。
- 查價時會向指定伺服器的官方 Trade2 API 查詢，並可能向 poe2scout 查詢行情。若配置 AI API，網頁截圖及部分物品文字/詞綴資料會送至自己設定的供應商；請先確認該供應商的資料處理方式，避免上傳含個資的畫面。
- 預設僅監聽本機。Web API（含歷史讀取與刪除）及 HTTP MCP 均**無登入驗證**，只適合自己或受信任的私有網路使用。切勿設定反向代理、公開端口或暴露於 Internet。
- 不使用 AI API 的 MCP 及本地文字規則不會向 AI 供應商傳送資料；官方市集查詢仍需要網路。

## 開發與測試

```sh
uv run pytest
node tests/frontend_races.mjs
```

測試使用模擬的 API 回應與合成圖片，不需真實 API Key 或遊戲帳號。

### 國際服繁中裝備

國際服可直接貼上繁體中文裝備：傳奇名稱與基底以 `appraiser/zh_tw_names.json` 換成英文後查價，結果保留中文原文，並在備註列出對應的英文。對照表隨程式打包，查詢時不連網；遊戲新增物品後可手動更新並提交：

```sh
uv run python scripts/update_zh_names.py
```

名稱取自 [repoe-fork/poe2](https://github.com/repoe-fork/poe2) 與 [Exiled-Exchange-2](https://github.com/Kvan7/Exiled-Exchange-2)（皆為 MIT 授權），並以官方市集的物品表校對。來源內容相同時輸出必定相同；依基底推定而非直接收錄的傳奇列在 `inferred`，查價時會提醒確認。

### 傳奇裝備的變動詞綴

傳奇只以**變動詞綴**（有 Roll 區間者）查價，固定詞綴每件相同，不會列入條件。區間來自 `appraiser/unique_rolls.json`，每條詞綴都有英文與繁中兩種寫法，查詢時不連網；以 `Ctrl+Alt+C` 複製的文字若自帶區間（`18(10-20)%`），則以該區間為準。

- 採用 Roll 至少六成的詞綴，最多 3 條；全部偏低時只用最好的一條。Roll 愈高門檻愈接近實際數值，條件愈多則放得愈寬。數值愈低愈好的詞綴（例如自己身上的流血持續時間）改設上限。
- 符合條件的掛單少於 3 筆時，自動降級一次為傳奇名稱搜尋，此時 `selected_mods` 為空，備註會說明原因與原本的 Roll。
- 備註格式為 `變動詞綴：to Dexterity 19 (10–20, 90% Roll)`。

遊戲改版後可手動更新並提交：

```sh
uv run python scripts/update_unique_rolls.py
```

詞綴文字取自 [PoE 2 編年史](https://poe2db.tw)的中英文列表頁，並以 [Path of Building PoE2](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2)（MIT 授權）校正區間，因為前者有部分數值與遊戲不符。來源內容相同時輸出必定相同；腳本會列出所有校正、標記為愈低愈好的詞綴，以及來源未收錄的傳奇。

### 截圖處理

貼上、拖放或選擇的截圖會先在瀏覽器內偵測裝備框並裁切，再壓縮為 JPEG（長邊至多 2400 px、3.5 MB 以內）。沒有把握時保留完整畫面；誤裁時可按「改用原圖（僅壓縮）」，或點縮圖手動框選。裁切失敗時不會改送原圖：該圖會標示為失敗並阻止送出，直到重試成功或明確選擇「改用原圖（僅壓縮）」。

一次最多 10 張截圖、20 件裝備；文字上限為 100,000 字元，單行 1,000 字元。後端接受單張 30 MB、總計 60 MB、5,000 萬像素以內的截圖，超過 4 MB 或長邊超過 2400 px 時以同一套演算法裁切壓縮後才送往 New API。前後端的偵測邏輯分別在 `web/static/image_tools.js` 與 `parser/image_preprocess.py`，修改時須同步，測試會比對兩者的結果。

## 部署

`docker-compose.yml` 可用於 Docker 與 Rootless Podman。預設以 `127.0.0.1` 綁定本機；需要由受信任的裝置連線時，才在 `.env` 將 `BIND_HOST` 設為自己的主機區網或 Tailscale IPv4 位址；未設定時不會啟動，設為 `0.0.0.0` 或公網 IP 時應用程式會拒絕啟動。

容器以 UID 1000 寫入 `./data`，啟動前須先建立目錄並設定擁有者：

```sh
mkdir -p data

# Docker
sudo chown 1000:1000 data
docker compose up -d --build

# Rootless Podman（UID 1000 會對應到使用者的 subuid，須在其命名空間內變更）
podman unshare chown 1000:1000 data
podman compose up -d --build
```

`docker compose config` 會印出 `.env` 內的密鑰，請勿張貼其輸出。

## MCP Server

讓 Claude Code、Codex 等 Agent 直接查價。全程不呼叫 New API：截圖由 Agent 自行閱讀後，以結構化資料傳入。

| 工具 | 用途 |
| --- | --- |
| `poe2_appraise_text` | 以遊戲內複製的文字鑑價，可一次多件 |
| `poe2_appraise_structured` | 以 Agent 從截圖讀出的物品陣列鑑價，可用 `selected_mod_texts` 指定至多 4 條核心詞綴 |
| `poe2_search_stats` | 模糊搜尋官方 `stat_id`，至多 25 筆；總長低於 1,200 字元，省略部分結果時附上 `truncated: true` |
| `poe2_get_leagues_and_status` | 聯盟清單與限流狀態 |

一次最多鑑價 20 件，結果會寫入與網頁相同的歷史紀錄。單件回傳低於 1,200 字元：過長的文字會截短，仍超過時省略市集網址，完整內容保留在歷史紀錄。詞綴表與聯盟清單讀取本地快取；快取不存在或過期（24 小時）時，該次呼叫會向官方取得一次。指定的 `stat_id` 若不存在於查詢的伺服器，會改以詞綴文字比對。

網頁與 MCP 的輸入若含有已設定的 API Key 或 `POESESSID`，會在送出任何外部請求前拒絕。

### 連線到自己的自架主機（HTTP）

容器啟動後，`/mcp` 與網頁使用同一個埠，並共用快取、限流器與歷史紀錄。將 `<BIND_HOST>` 換成你自己的主機 `.env` 中設定的區網或 Tailscale IP；網址必須使用該 IP，以主機名稱連線會被拒絕（HTTP 421）。

此端點沒有身分驗證，能連到該 IP 的裝置都可以查價，請勿經由反向代理或通訊埠轉發對外公開。

Claude Code：

```sh
claude mcp add --scope user --transport http poe2-pricer http://<BIND_HOST>:8088/mcp
```

Codex（`~/.codex/config.toml`）：

```toml
[mcp_servers.poe2-pricer]
url = "http://<BIND_HOST>:8088/mcp"
tool_timeout_sec = 600  # 多件鑑價可能需要等待官方限流
```

### 本機 stdio

`--directory` 讓程式讀取專案內的 `.env` 與資料庫。每個 stdio 行程各有自己的限流器，同時開啟多個 Agent 時請改用上面的 HTTP 連線，以免合計超出官方額度。

Claude Code：

```sh
claude mcp add --scope user poe2-pricer -- uv run --directory /path/to/poe2-pricer poe2-pricer-mcp
```

Codex（`~/.codex/config.toml`）：

```toml
[mcp_servers.poe2-pricer]
command = "uv"
args = ["run", "--directory", "/path/to/poe2-pricer", "poe2-pricer-mcp"]
startup_timeout_sec = 60  # 首次啟動需安裝相依套件
tool_timeout_sec = 600
```

不使用容器時，也可以只啟動 HTTP 版 MCP，僅監聽 `BIND_HOST:BIND_PORT`：

```sh
uv run poe2-pricer-mcp --transport streamable-http
```

## 第三方資料來源

遊戲名稱與詞綴範圍表為公共資料來源整理的參考表，不是任何玩家的物品、帳號或估價紀錄。見 [第三方來源與通知](THIRD_PARTY_NOTICES.md) 與上方資料更新說明。本專案為非官方工具。

## 結構

| 路徑 | 用途 |
| --- | --- |
| `src/poe2_pricer/config.py` | 環境設定，透過 `get_settings()` 取得 |
| `src/poe2_pricer/schemas.py` | 各模組共用的資料合約 |
| `src/poe2_pricer/trade/` | 交易市集查詢 |
| `src/poe2_pricer/appraiser/` | 估價 |
| `src/poe2_pricer/parser/` | 物品解析 |
| `src/poe2_pricer/llm/` | New API 客戶端 |
| `src/poe2_pricer/web/` | FastAPI 介面 |
| `src/poe2_pricer/mcp_server.py` | MCP Server |
| `scripts/` | 手動維護工具 |
| `tests/` | 測試 |

# 台北（松山／桃園）出發日韓便宜機票監控工具

完全免費、免 API Key 的 Python 機票監控工具（支援本機 Windows 排程與 GitHub Actions＋GitHub Pages 線上互動看板），定期掃描**未來 120 天（約四個月）**從台北松山（`TSA`）與桃園（`TPE`）直飛日本與韓國 7 大熱門城市的來回含稅機票。

系統依**航空公司分類**（傳統航空 vs 廉價航空）、**實付含行李口徑**、**台灣國定連假與請假天數**、**私人歷史低價資料庫**與 **Google Price Insights** 進行分級評比，自動產出互動式 HTML 報表與 Excel CSV，並在出現真正必搶神價時透過 Gmail 寄出精選快報。

---

## 核心特色

- **松山＋桃園雙機場覆蓋**：涵蓋 `TPE` 飛東京成田（`NRT`）、東京羽田（`HND`）、大阪（`KIX`）、福岡（`FUK`）、沖繩（`OKA`）、札幌（`CTS`）、首爾仁川（`ICN`）、釜山（`PUS`），以及 `TSA` 直飛東京羽田（`HND`）與首爾金浦（`GMP`）。
- **傳航／廉航分池與含行李實付比價**：傳航與廉航分開設定門檻與行情中位數；純廉航預設加計來回 20kg 托運行李估計費（`TWD 2,200`；真航空／Air Premia 免加計、混搭折半），讓傳航與廉航能在公平基礎上比出「傳航倒贏廉航」神票。
- **假日／連假、請假天數與紅眼過濾**：自動辨識平日／週末／台灣國定連假，計算每組行程需請幾天假（預設 `≤ 3 天`），自動排除紅眼班機（`00:00–05:59`），並標記是否撞到日韓當地假日。
- **私人 SQLite 歷史庫 ＋ Google Price Insights 雙重驗證**：追蹤 90 天同季節（出發日 `±30 天`）歷史低價、P5（前 5% 低檔）與單日跳水，並整合 Google Flights 近 62 天低價與典型價格區間。
- **互動式 HTML 報表 ＋ CSV ＋ Gmail 必搶快報**：支援單機離線與 GitHub Pages 開啟，附 Google Flights／Skyscanner／Trip.com 一鍵比價連結。

---

## 必搶分級與推薦篩選邏輯

系統由底層到呈現分為四個階段：**基礎過濾 → S/A/B 評級與強訊號判定 → 網頁 Top 3 必搶神票 → Email Top 5 必搶快報**。

### 1. 基礎過濾與計價口徑
所有抓回來的航班必須先通過基本條件，才會進入後續評級與推薦（見 [src/analyzer.py](src/analyzer.py)）：
- **硬性排除**：紅眼班機（去程 `00:00–05:59`）、請假超過上限（預設 `max_pto_days: 3`）、未收錄於白名單的航空（保守標記 `unknown`，不參與特價與必搶推播）。
- **雙口徑計價**：
  - **裸價**：Google Flights 即時含稅來回價，用來比對 `config.yaml` 的**價格天花板門檻**（`is_below_threshold`）。
  - **實付價**：傳航＝裸價；純廉航＝裸價 + `2,200` 元托運行李估計（真航空／Air Premia 為 `0`、混搭減半），用來計算同級行情省下比例（`save_pct`）與「傳航含行李倒贏廉航」。
- **同級行情基準**：以「同城市 × 同航空類型（傳航/廉航分池）× 同假別」的本批中位數作為參考行情，避免廉航與傳航混池失真；私人歷史低價則限定比對出發日 `±30 天` 的同季節樣本（累計滿 7 天歷史庫後解鎖 90 天新低與 P5）。

### 2. S / A / B 評級與「必搶強訊號」判定
**前提天花板**：要拿到 `S` 或 `A` 級，**裸價必須先低於 `config.yaml` 對應的該城市／航種／假別門檻**（避免連假天價拉高中位數造成假便宜）。

| 等級 | 判定條件（滿足任一即可） | 備註與防誤判護欄 |
| :--- | :--- | :--- |
| **S 級（必搶）** | 1. 比同級行情省 `≥ 35%`（且低於門檻 `≥ $800` 或 `≥ 10%`）<br>2. **傳航裸價倒贏**同檔期最便宜廉航裸價（`inv_bare > 0`）<br>3. **傳航打穿 Google Flights 典型低價下緣**（`price ≤ range_low`）<br>4. **台灣連假且請假 `≤ 2 天`**，且省 `≥ 28%`（具實質價差）或傳航含行李倒贏廉航 `≥ $2,000`<br>5. 低於設定門檻達 `≥ 25%`<br>6. 歷史神價：破 90 天新低、落入 90 天前 5%（P5）、或單日跳水 `≥ 15% 且 ≥ $1,000` | **晚去降級保護**：去程 `18:00`（含）後起飛者，即使符合上述條件也會自動降為 **A 級**，不搶佔早／午去黃金班的 S 級名額。 |
| **A 級（超值）** | 低於門檻且（比同級行情省 `≥ 15%` **或** 傳航含行李倒贏廉航 `≥ $1,000`），或由 S 級因晚去降級而來 | 仍屬優質達標特價。 |
| **B 級（達標）** | 低於設定門檻（或異常大跌達標）的一般特價 | 顯示於報表「僅看特價」，不主動推播。 |

> **什麼是「必搶強訊號（`is_strong_signal`）」？**  
> 凡是已分類航空、低於價格天花板，且符合 **「S 級」**、**「傳航裸價倒贏」**、**「傳航含行李倒贏 `≥ $1,000`」**、**「傳航打穿 Google 典型低價」**、**「破 90 天新低／P5／單日跳水」** 任一項者，即進入 Email 必搶候選池。

### 3. 網頁頂部「本期 3 張必搶神票」推薦規則
HTML 報表頂部的毛玻璃推薦面板（見 [src/reporter.py](src/reporter.py)）會從所有達標特價（`S / A / B`）中，固定挑出 **3 個不重複席次**，且會隨使用者切換「含 20kg 行李／手提裸價」或「免紅眼」按鈕即時重算：

1. **第 1 席｜傳航倒贏廉航王**：從符合傳航倒贏的航班（含行李模式看裸價倒贏或含行李省 `≥ $1,000`；裸價模式僅看裸價倒贏）中，依 **`免紅眼 → 倒贏價差最大 → 價格最低`** 選出第 1 名。
2. **第 2 席｜連假神票王**：從剩餘的 **台灣國定連假且請假 `≤ 2 天`** 航班中，依 **`免紅眼 → 評級（S > A > B）→ 省下比例最高 → 價格最低`** 選出第 1 名。
3. **第 3 席｜免紅眼破盤低價王**：從剩餘免紅眼達標票中，依 **`評級（S > A > B）→ 省下比例最高 → 價格最低`** 選出第 1 名。

*(若當期完全沒有達標特價，面板會自動降級顯示全場參考最低價，並標明「暫無達標特價」。)*

### 4. Email「必搶快報」推薦與防洗版規則
寄信漏斗（見 [src/notifier.py](src/notifier.py) 與 `config.yaml` 的 `alerts` 區塊）確保信箱只收到最值得下手、不重複轟炸的精選：

1. **資格與防洗版去重**：必須同時通過「必搶強訊號」與「請假 `≤ 3 天`」；同一筆 `deal_key`（同航線、日期、航空）一旦實際寄出，之後**不再重複推播**（`renotify_on_cooldown_expiry: false`），除非該票**再降價 `≥ $500`** 才會重新觸發通知並標示「再降價」。
2. **8 層排序優先順序**（由高至低）：
   1. **再降價** / 90 天新低 / 單日跳水 / 歷史 P5
   2. **傳航倒贏廉航**（裸價倒贏 > 含行李倒贏 `≥ $1,000` > 其他）
   3. **評級**（`S` > `A` > `B`）
   4. **出發時段**：**日間班機（`< 18:00`）優先於晚去班機（`≥ 18:00`）**
   5. 比同級行情省下比例（高者優先）
   6. 低於門檻比例（高者優先）
   7. 實付價（低者優先）
   8. 請假天數（少者優先）
3. **多樣性與數量封頂**：**每個城市最多只取 1 張最強代表卡**（`email_max_per_city: 1`），整封信最多 **5 張**（`email_max_total_deals: 5`）。若當次沒有新的必搶強訊號，則依設定寄出精簡版「各城市目前最低價日報」。

---

## 快速使用方式

所有指令皆在專案根目錄執行：

### 1. 預覽未來 120 天連假與掃描日期（免連網）
```powershell
.\.venv\Scripts\python.exe main.py --show-calendar
```

### 2. 手動執行快速測試（例如只掃描東京與首爾，開啟 HTML 報表且先不寄信）
```powershell
.\.venv\Scripts\python.exe main.py --cities TYO SEL --no-email --open-report
```

### 3. 完整掃描未來 120 天所有日韓城市（純本機，也可雙擊 `scripts\run_now.bat`）
```powershell
.\.venv\Scripts\python.exe main.py --open-report
```
報表會儲存於 `reports\latest.html`（互動式網頁）與 `reports\latest.csv`（Excel 可直接開啟）。

### 4. 本機全量掃描 ＋ 一鍵同步雲端資料庫與 GitHub Pages 線上看板（也可雙擊 `scripts\run_and_sync.bat`）
```powershell
# 全流程：拉最新雲端 DB -> 本機掃描寄信 -> 上傳 DB -> 同步更新 GitHub Pages 線上看板
powershell -ExecutionPolicy Bypass -File .\scripts\sync_and_run.ps1

# 若剛已在本機跑完，只想立刻把 reports\latest.html 與 DB 同步上線（不重掃）
powershell -ExecutionPolicy Bypass -File .\scripts\sync_and_run.ps1 -PublishOnly
```
> 需先安裝並登入 GitHub CLI（`gh auth login`）。此流程透過 Release `db-snapshot` 傳遞檔案並觸發 `.github/workflows/publish-pages.yml`，不產生多餘 Git commit、約 20 秒內完成線上看板更新。

---

## 設定 Gmail 特價通知

1. 登入您的 Google 帳戶，開啟「**兩步驟驗證**」。
2. 前往 Google 帳戶「安全性」→ 搜尋「**應用程式密碼**」（App Passwords），建立一組名為 `FlightDeals` 的 16 碼密碼。
3. 複製 `.env.example` 為 `.env`，填入以下內容：
   ```env
   GMAIL_SENDER=你的信箱@gmail.com
   GMAIL_APP_PASSWORD=xxxx xxxx xxxx xxxx
   GMAIL_RECIPIENT=接收通知的信箱@gmail.com
   ```
4. 執行測試寄信確認連線正常：
   ```powershell
   .\.venv\Scripts\python.exe main.py --test-email
   ```

---

## 開啟 Windows 每日早晚自動排程

預設為每天 **08:30** 與 **20:30** 自動在背景執行掃描，有達標新特價才寄 Gmail：

```powershell
# 安裝每日早晚排程（可自行加 -MorningTime "09:00" -EveningTime "21:30" 自訂時間）
powershell -ExecutionPolicy Bypass -File .\scripts\install_schedule.ps1

# 若日後想移除排程
powershell -ExecutionPolicy Bypass -File .\scripts\remove_schedule.ps1
```

---

## 自訂城市、天數與特價門檻

直接用記事本或 VS Code 打開 `config.yaml` 即可修改：
- `general.trip_durations`：平日／週末預設停留天數（如 `[5]` 或 `[4, 5, 6]`）。
- `general.max_stops`：`0` 表示僅直飛，`1` 表示允許最多轉機 1 次。
- `destinations`：可自由增減日韓城市，並調整每個城市 `lcc`（廉航）與 `fsc`（傳航）在 `weekday` / `weekend` / `holiday` 的新台幣門檻價。
- `holidays.custom_tw_holidays` / `tw_makeup_workdays`：可配合行政院人事行政總處每年公告自由增補連假與補班日。

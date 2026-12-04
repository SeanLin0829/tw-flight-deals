# 台北（松山／桃園）出發日韓便宜機票監控工具

完全免費、免 API Key 的本機 Windows Python 工具，定期掃描**未來三個月**從台北松山（`TSA`）與桃園（`TPE`）直飛日本與韓國熱門城市的來回含稅機票，依**航空公司分類**（區分傳統航空與廉價航空），並自動結合**台灣國定假日／連假／週末與請假天數**進行分級特價比對，達標時自動透過 Gmail 寄出通知並產出互動式 HTML 報表與 Excel CSV。

---

## 核心特色

- **松山＋桃園雙機場覆蓋**：自動涵蓋 `TPE` 飛東京成田、大阪、福岡、沖繩、札幌、首爾仁川、釜山，以及 `TSA` 直飛東京羽田（`HND`）與首爾金浦（`GMP`）。
- **依航空公司分類（傳航 vs 廉航）**：支援長榮、華航、星宇、日航、全日空、大韓、韓亞、台灣虎航、樂桃、酷航、捷星、濟州、德威、真航空、釜山航空、易斯達等，傳航與廉航分開設定合理特價門檻。
- **完整考量假日／連假與請假天數**：
  - 自動辨識「平日」、「週末」、「台灣國定連假」（如元旦、春節、228、清明、端午、中秋、國慶），連假門檻自動放寬避免漏掉好價。
  - 自動計算每組去回日期**需請幾天假（PTO）**，並同步提醒行程是否撞到日本／韓國當地國定假日。
- **SQLite 歷史追蹤與防洗版去重**：同一組特價在 72 小時冷卻期內不重複轟炸；若期間**再降價超過 500 元**則立即重發通知。
- **互動式 HTML 報表 ＋ CSV**：支援單機離線開啟，可依城市、航空公司、傳航/廉航、假別即時篩選，附一鍵前往 Google Flights 訂票連結。

---

## 快速使用方式

所有指令皆在專案根目錄（`C:\Users\Sean\.gemini\antigravity\scratch\tw-flight-deals`）執行：

### 1. 預覽未來三個月連假與掃描日期（免連網）
```powershell
.\.venv\Scripts\python.exe main.py --show-calendar
```

### 2. 手動執行快速測試（例如只掃描東京與首爾，開啟 HTML 報表且先不寄信）
```powershell
.\.venv\Scripts\python.exe main.py --cities TYO SEL --no-email --open-report
```

### 3. 完整掃描未來三個月所有日韓城市（也可直接雙擊 `scripts\run_now.bat`）
```powershell
.\.venv\Scripts\python.exe main.py --open-report
```
報表會儲存於 `reports\latest.html`（互動式網頁）與 `reports\latest.csv`（Excel 可直接開啟）。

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

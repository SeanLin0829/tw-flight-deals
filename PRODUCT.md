# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

- **主要使用者**：居住於台灣的上班族（專案作者本人），規劃未來 4 個月內的中短期出國旅遊，受限於有限特休（預設請假 ≤ 3 天），習慣透過手機或電腦接收 Gmail 必搶快報，並開啟互動看板比價與決策。
- **次要使用者**：親友與旅伴小圈圈，透過轉傳的 GitHub Pages 看板連結或特價資訊一起挑票、對照日期與請假天數；非面向不特定大眾公開推廣（部署站台已設定 `robots.txt` 禁止搜尋引擎收錄）。

## Product Purpose

- 持續免費監控從台北松山（`TSA`）與桃園（`TPE`）直飛日本、韓國、泰國、越南 10 大熱門城市（沖繩、首爾、釜山、福岡、大阪、東京、札幌、曼谷、胡志明市、河內）未來 7–120 天的來回含稅經濟艙機票。
- 涵蓋兩個互動與閱讀介面：**單一靜態 HTML 互動看板**（部署於 GitHub Pages，亦可本機離線開啟）與 **Gmail 響應式 HTML 必搶快報**（另附 Excel 相容 CSV 報表）。
- **成功定義**：使用者與親友打開快報或看板後，能在 **30 秒內**辨識出真正值得下手的「必搶神票」，看懂含行李實付總價與請假成本，並一鍵跳轉至 Google Flights、Skyscanner 或 Trip.com 完成比價與訂票。

## Positioning

- **公平的含行李實付比價（傳航倒贏廉航偵測）**：將傳統航空（FSC）與廉價航空（LCC）分池設定門檻與行情中位數，純廉航預設加計來回 20kg 托運行李估計費（TWD 2,200；真航空／Air Premia 豁免、混搭折半），讓傳航與廉航在相同口徑下直接對比，自動抓出「傳航含行李反而比廉航便宜」的稀缺神票。
- **台灣請假與連假脈絡內建**：自動對應台灣國定連假與補假、計算每組行程實際需請假天數（預設上限 3 天）、排除紅眼班機（00:00–05:59）、將晚去班機（≥ 18:00）降級保護不佔 S 級名額，並標註目的地當地假日。
- **雙重歷史驗證與防洗版漏斗**：結合私人 SQLite 90 天同季節（出發日 ±30 天）歷史低價／P5／單日跳水偵測與 Google Price Insights（近 62 天低價與典型區間），搭配嚴格價格天花板與 72 小時去重機制（僅再降價 ≥ $500 才重新推播，每城最多 1 張、每封信最多 5 張）。

## Operating Context

- **日常觸發流程**：透過 Windows 本機早晚排程（08:30／20:30）或 GitHub Actions（由 Google Apps Script 定時觸發 `workflow_dispatch`）自動分片抓取 Google Flights，合併評級後同步 SQLite 快照至 GitHub Release `db-snapshot`，並部署最新靜態報表至 GitHub Pages。
- **閱讀與決策場景**：
  1. 收到 Gmail 必搶快報（或無達標特價時的各城最低價日報）→ 快速掃描 Top 5 代表卡 → 點連結進線上看板或直接跳轉訂票網站。
  2. 主動開啟 GitHub Pages 線上看板或本機 `reports/latest.html`（支援離線瀏覽）→ 切換「含 20kg 行李／手提裸價」與「排除紅眼」、依國家／城市／連假／請假天數篩選、查看價格走勢圖、以瀏覽器 `localStorage` 收藏候選航班，並分享連結給旅伴討論。

## Capabilities and Constraints

- **單一自包含靜態 HTML 報表（硬性約束）**：必須維持零後端、單一獨立 HTML 檔案（由 Python + Jinja2 於 `src/reporter.py` 產出，將精簡報價 JSON 內嵌於頁面），同時支援本機 `file://` 離線開啟與 GitHub Pages 靜態託管，且完全不依賴付費 API。
- **Gmail 郵件技術限制**：Email 模板位於 `src/notifier.py`，須控制在 Gmail 102KB 截斷線以下（程式目前上限 92KB），僅能使用純 HTML 與 inline CSS，不依賴外部 JavaScript。
- **資料與評級單一真實來源**：後端 `src/analyzer.py` 與 `config.yaml` 定義所有價格門檻、S/A/B 分級、強訊號判定與紅眼／請假規則；前端嚴格沿用後端評級，不得自行漂移或覆寫門檻邏輯。
- **語言與幣別**：全介面與通知皆為繁體中文（`zh-Hant`），金額統一以新台幣（`TWD`）來回含稅計價。
- **核心領域術語**：傳航（FSC）、廉航（LCC）、裸價、實付價（含 20kg 行李）、傳航倒贏廉航、必搶神票（S 級）、超值（A 級）、達標（B 級）、紅眼班機、晚去降級、連假神票、請假天數（PTO）。
- **待整理項目**：`README.md` 與部分註解仍標示舊版「日韓 7 城」，實際設定（`config.yaml`）與看板（`src/reporter.py`）已涵蓋日韓泰越 10 城，後續文件更新需以 `config.yaml` 為準。

## Brand Commitments

- **專案與站台命名**：`tw-flight-deals`／「台北飛日韓泰越特價機票」（Email 主旨前綴 `[機票快報]`）。
- **語氣**：務實、精準、直接給結論的台灣旅遊工具口吻（如「必搶神票」、「傳航倒贏廉航」、「省 XX%」），避免空泛行銷話術。
- **既有素材歸屬**：城市代表風景照目前透過外連方式引用於 `src/reporter.py`（`CITY_PHOTOS`），包含 JNTO（大阪）、Visit Busan（釜山）、Wikimedia Commons（曼谷、胡志明市、河內）與其他旅遊指南公開圖片，頁尾必須保留對應圖源標註（CC BY-SA／公開觀光素材）。

## Evidence on Hand

- **真實歷史與即時資料**：
  - 本機 SQLite 歷史資料庫：`data/flight_prices.db`（與 GitHub Release `db-snapshot` 同步，120 天滾動保留）。
  - 既有產出報表範例：`reports/latest.html`、`reports/latest.csv` 與歷史時間戳報表。
  - 設定與門檻真實來源：`config.yaml`（10 城航線配對、分池門檻、台灣 2026–2027 國定連假清單）。
  - 自動化測試套件：`tests/test_core.py`、`tests/test_optimizations.py`、`tests/test_refactor_suite.py`。
- **禁止捏造項目**：嚴禁虛構即時票價、歷史低價紀錄、假評論、假使用者見證或未實際監控之航點與航空公司折扣。

## Product Principles

1. **30 秒內給出可行動結論**：無論打開 Email 或 HTML 看板，最稀缺、最划算的班次與關鍵決策指標（實付價、省幅、請假天數、出發時段）必須一眼看清，並提供一鍵比價訂票入口。
2. **實付口徑透明且公平**：清楚區分裸價與含 20kg 行李實付價，讓使用者隨時切換驗證，不被廉航低裸價誤導。
3. **請假成本與票價同等重要**：台灣上班族的時間與特休是稀缺資源，連假、請假天數與出發時段（避開紅眼、區分日／晚班）必須與價格並列決策。
4. **零伺服器依賴與抗斷線韌性**：靜態 HTML 報表在離線或外部 CDN 無法載入時仍須完整可用，Gmail 快報須防截斷且相容常見信箱客戶端。
5. **寧缺勿濫、拒絕洗版**：只把通過價格天花板與雙重驗證的真特價標為必搶；無達標特價時誠實顯示參考最低價與空狀態，絕不硬推假便宜。

## Accessibility & Inclusion

- 需兼顧手機（接收 Email 後即時點擊）與桌面（深入篩選與比價）瀏覽體驗。
- 報表 HTML 已支援 `prefers-reduced-motion`（關閉動畫與捲動特效）、鍵盤焦點指示（`:focus-visible`）與語意化 ARIA 屬性（`aria-pressed`、`aria-expanded`、`role="status"`），後續修改須持續保留，確保小螢幕與減少動態需求者皆可順暢操作。

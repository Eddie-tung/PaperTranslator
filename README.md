# Paper 雙語閱讀（Paper Translator）

用 LLM 逐段翻譯 PDF 論文，原文下方顯示譯文（類似沉浸式翻譯）；圖、表、公式保留原圖，行內公式排成數學式。
可以匯出四種 PDF：雙語、只有譯文、中文版（保留論文原版面）、左右對照。

兩種用法：

| 用法 | 適合 | 說明 |
|---|---|---|
| **本機版** | 一個人，用自己電腦或一台有 GPU 的伺服器上的 Ollama | 下面「本機安裝」 |
| **共用伺服器版** | 實驗室多人共用一台 Linux 伺服器的 GPU，每個人的論文彼此看不到 | 見 [DEPLOY.md](DEPLOY.md) |

用 Claude Code 架設：在這個資料夾開 Claude Code，說「幫我架設」，它會照 [CLAUDE.md](CLAUDE.md) 的步驟做。

## 本機安裝

| 系統 | 開啟 |
|---|---|
| Windows | 雙擊 `run.bat`（第一次會建立 `.venv` 並安裝套件），瀏覽器會開 http://127.0.0.1:8765 |
| macOS / Linux | `./run.sh` |

需要 Python 3.10 以上。之後在網頁右上角 ⚙ 設定 LLM。

### 推薦：Google Gemini 免費 API（不用 GPU、不用伺服器帳號）

1. 用 Google 帳號登入 https://aistudio.google.com/apikey → 「Create API key」，複製 key
2. 翻譯程式右上角 ⚙ 設定：

   | 欄位 | 填什麼 |
   |---|---|
   | 翻譯服務設定檔 | 按「＋ 新增」，取名 `Gemini` |
   | 服務商 | `Google Gemini`（Base URL 會自動填成 `https://generativelanguage.googleapis.com/v1beta/openai`） |
   | API Key | 剛剛複製的 key |
   | 模型 | 先按「**檢查全部**」，從標示能用的模型裡選，推薦 `models/gemini-3.5-flash-lite` |
   | 備援模型 | 另一個能用的 Flash Lite，例如 `models/gemini-3.1-flash-lite` |
   | 每次請求合併段落數 | `20`（免費額度算的是**請求次數**，不是字數） |
   | 同時翻譯段落數 | `2`–`4` |

3. 按「儲存」，開一篇論文試試看

說明：

- 免費額度是**每個模型各自**計算的，例如 Flash Lite 一天約幾百次請求。合併段落數設 20 的話，一篇論文大約只要十幾次請求。
  一個模型當天的額度用完，程式會自動改用「備援模型」，額度恢復後再換回來（Gemini 在美西時間午夜重設，也就是台灣下午 3–4 點）。
- 列出來的模型不一定都能用：有些新帳號不能用，有些根本沒有免費額度。所以選模型前一定要先按「檢查全部」。
- 免費方案的內容可能被 Google 拿去改進模型。未公開的論文或稿件請改用本機或實驗室的 Ollama。
- 可以同時存好幾個設定檔（例如 `Gemini`、`實驗室 Ollama`），用上方工具列的 🤖 切換。

### 其他選項

- **本機 Ollama**：Base URL `http://localhost:11434/v1`，模型例如 `gemma3:12b`
- **伺服器上的 Ollama（透過 SSH）**：Base URL `http://localhost:11435/v1`，填入「實驗室 SSH 帳號」（`你的帳號@伺服器`），
  程式會自己建立 `localhost:11435 → 伺服器:11434` 的 SSH 通道（需要 SSH 金鑰登入，Windows 可用 `setup_ssh.ps1` 設定）
- **其他 OpenAI 相容 API**（LM Studio、vLLM…）：填它的 Base URL 與 API key

按「測試連線」確認。模型輸出亂碼或不是中文時會顯示錯誤、不寫入快取，按 ↻ 重試即可。

### Windows 額外功能

- **右鍵開 PDF**：在**檔案總管**裡雙擊 `安裝右鍵選單.bat`（不要從 Claude Code 或它開的終端機執行：Claude 桌面版是
  MSIX 應用程式，它啟動的程式寫入的登錄檔會被隔離，檔案總管看不到）。之後 PDF 右鍵 →「用 Paper 雙語閱讀開啟」。
  移除：`powershell -File install_context_menu.ps1 -Uninstall`
- **不開黑色視窗啟動**：雙擊 `開啟翻譯程式.vbs`
- **Intel Arc 筆電的 IPEX-LLM Ollama**：`start-ollama.bat`（`OLLAMA_NUM_PARALLEL` 必須是 1，同時處理多個請求會輸出亂碼；
  ⚙ 設定的「同時翻譯段落數」也要設 1）

## 瀏覽器擴充功能（Chrome / Edge）

1. 開 `chrome://extensions`（Edge：`edge://extensions`）→ 右上角開啟「開發人員模式」
2. 「載入未封裝項目」→ 選 `extension` 資料夾
3. 看論文 PDF 時按工具列的「譯」圖示（或 Alt+Shift+T），或在 PDF 連結上按右鍵

PDF 是瀏覽器帶著你的登入 cookie 下載的，所以 IEEE / ACM 等需要學校帳號的論文也能開。
本機版和共用伺服器版都適用（兩者的網址都是 http://127.0.0.1:8765）。

## 使用

- 「開啟 PDF」、把 PDF 拖進視窗、貼 arXiv / PDF 連結，或左側「資料夾」直接點
- 先翻譯畫面附近的段落，再背景翻完整篇；「全部翻譯」可暫停 / 繼續
- 雙語 / 原文 / 譯文 / 原版面 / 對照 五種檢視；滑到譯文上按 ↻ 重新翻譯
- 連按三下段落：看那段在 PDF 裡的原文截圖（公式多的段落對照用）
- 圖片裁切不對：圖片上的 ✂ 可以調整或刪除，重新分析也會保留
- 譯文快取在 `data/cache.sqlite`，重開論文不用重翻；解析規則改了重新分析時，譯文會自動沿用

### 匯出 PDF

右上角「匯出 PDF」先開預覽，確認後按「下載 PDF」。**整篇翻譯完才能下載**（沒翻完時下載按鈕是灰的，旁邊有「全部翻譯」）。

- **雙語（同網頁排版）**：每段原文下面接譯文，圖、表、公式用原圖插在原位
- **只有譯文（同網頁排版）**：同上，只保留譯文（參考文獻等不翻譯的部分保留原文）
- **中文版（保留論文原版面）**：段落的英文換成中文（字太多會自動縮小），圖、表、公式、底色框不動
- **左右對照**：左邊原文、右邊中文原版面

### 哪些不翻譯

`rules.py` 決定，改完重新整理頁面即生效：作者、參考文獻不翻；**底色和頁面不同的區塊**（Takeaway 框、prompt 框）
直接用原文截圖（`SHADED_BOX_AS_IMAGE`，這個要重新分析論文才生效）。

## 版面偵測（DocLayout-YOLO）

圖、表、獨立公式的範圍由 DocLayout-YOLO 決定（CPU 約 1.5 秒／頁，結果快取在 `data/layout_cache/`）。
其餘細節（行內公式、pseudo code、prompt 框、參考文獻、標題作者）用規則。模型檔不存在時自動退回純規則。
模型檔 `models/doclayout_yolo_docstructbench_imgsz1024.onnx` 已在 repo 裡；要從原始權重重新匯出見 `requirements.txt` 的註解。

## 檔案

| 檔案 | 功能 |
|---|---|
| `app.py` | FastAPI 伺服器 |
| `pdf_parser.py` | PDF → 段落／標題／圖說／公式／圖表（雙欄閱讀順序、跨欄跨頁接段、行內公式） |
| `translator.py` | OpenAI 相容串流呼叫、`<think>` 過濾、SQLite 快取、prompt |
| `rules.py` | 哪些區塊要翻譯 |
| `export_pdf.py` | 四種 PDF 匯出 |
| `static/` | 閱讀介面 |
| `deploy/`、`client/` | 共用伺服器版（[DEPLOY.md](DEPLOY.md)） |
| `tools/math_report.py` | 行內公式判讀品質報表（見 `數學式子改進計畫.md`） |

除錯解析結果：`python pdf_parser.py some.pdf` 會列出每個區塊的類型。
開發時存檔任何 `.py`，執行中的伺服器會自動重新啟動（`dev_reload.py`）；網頁右上角「⟳ 連線 → 重新啟動伺服器」也可以手動重啟。

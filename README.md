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

先取得程式（或在 GitHub 頁面按 Code → Download ZIP）：

```bash
git clone https://github.com/Eddie-tung/PaperTranslator.git
cd PaperTranslator
```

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
   | 模型 | 貼上 Key 後會自動檢查，選單只列出能用的模型（最快的在最上面），推薦 `models/gemini-3.5-flash-lite` |
   | 備援模型 | 另一個能用的 Flash Lite，例如 `models/gemini-3.1-flash-lite` |
   | 每次請求合併段落數 | `20`（免費額度算的是**請求次數**，不是字數） |
   | 同時翻譯段落數 | `2`–`4` |

3. 按「儲存」，開一篇論文試試看

說明：

- 免費額度是**每個模型各自**計算的，例如 Flash Lite 一天約幾百次請求。合併段落數設 20 的話，一篇論文大約只要十幾次請求。
  一個模型當天的額度用完，程式會自動改用「備援模型」，額度恢復後再換回來（Gemini 在美西時間午夜重設，也就是台灣下午 3–4 點）。
  撞到**每分鐘**上限（或模型過載）時也不等待，馬上改用下一個備援模型，這篇論文剩下的段落都留在後面的模型；
  下一篇論文（或 15 分鐘後再開同一篇）又從第一個模型開始試。只剩最後一個模型時，才照舊等它的每分鐘額度恢復。
- 列出來的模型不一定都能用（有些新帳號不能用、有些沒有免費額度），所以貼上新 Key 時程式會每個文字模型各試翻一句，選單只留能用的；之後想更新就按「重新檢查」。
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

### 📋 論文摘要

開啟論文時，最上方先出現一張摘要卡片：一句話總結、要解決的問題、大致作法、實驗設定、主要結論、限制／存疑處、
跟研究領域（⚙ 設定的「領域」）的關聯。格式和 Claude Code 的 `paper-summary` skill 相同，用來在精讀前判斷值不值得讀。

- **每篇 1 個請求**（Gemini 約 10–20 秒）。摘要好了才開始背景翻譯全文，看完覺得不用讀就按「暫停」，剩下的額度就省下來了
  （畫面上的段落照樣會先翻）。不想自動摘要：⚙ 取消「開啟論文時自動產生 📋 摘要」，要的時候按卡片上的「產生摘要」
- 存在 `data/docs/<id>/summary.json`；論文在「資料夾」裡的話，PDF 旁邊也會存一份 `<檔名>.summary.md`
- PDF 旁邊已經有 Claude 用 skill 寫的 `.summary.md`，就直接顯示那份（不打 LLM，↻ 也不會覆蓋它）
- **送給模型的內容**：解析好的文字（不含參考文獻），加上圖和表的截圖，放在原本的位置（表格優先，最多 16 張、12 MB，
  長邊縮到 1600 px）。純文字時表格多半是截圖，模型看不到數字就會自己編；整份 PDF 直接丟給 Gemini 的話，頁面會被縮小成約
  520 token 一頁的圖，小數字會讀錯。2026-12-07 用 4 篇論文比較三種方式，表格數字的正確性如下：

  | 送的內容 | 表格數字 | prompt token（6 頁論文） |
  |---|---|---|
  | 純文字 | 3 篇有 2 篇是編的 | ~7k |
  | **文字 + 圖表截圖（採用）** | 5 次中 4 次全對、1 次把兩欄數字弄混 | ~12–15k |
  | 整份 PDF（Gemini 原生 API） | 5 次中 1 次沒抄數字、1 次讀錯小數 | ~4k |

- 公式：模型照 prompt 寫成 LaTeX（`$…$`、`$$…$$`），閱讀器用 [Temml](https://temml.org)（`static/vendor/temml/`，MIT）轉成
  瀏覽器原生的 MathML，不用網路；寫錯的 LaTeX 顯示成原始碼
- Gemini 的串流偶爾回答到一半就停了（沒有 `finish_reason`，也沒有錯誤），這時會自動重問，最多 3 次
- 雲端模型最多送約 14 萬字（約 35k token），本機模型 2.4 萬字；超過時卡片會註明「論文太長，後段未讀」
- 額度：翻一篇論文的請求數中位數約 9 個（batch 40），加上摘要約多 1 成

**本機 Ollama 的已知問題（目前只用 Gemini 測過，遇到再處理）**

- `localhost` 的服務預設**不送圖**（`config.json` 的 `summary_images`：`"auto"` / `true` / `false`）。要送的話模型必須看得懂圖：
  `gemma3` 有視覺能力，`qwen2.5` 沒有（沒有實測會回錯誤還是直接忽略圖片）
- Ollama 透過 OpenAI 相容介面時用預設 context（`num_ctx`，通常 2k–8k token），超過的部分會**默默從前面截掉**，
  模型可能只看到論文後半。所以本機只送 2.4 萬字；要更多就在 Ollama 端把 `num_ctx` 調大，再設 `summary_max_chars`
- 12B 以下的模型常常不照模板回答，或寫成簡體字（摘要只做逐字簡轉繁）；不像模板（沒有 `##` 標題）時會顯示「摘要失敗」，按 ↻ 重試
- 本機一次輸出約 1500 token，以 Arc 130V 跑 gemma3:12b 的速度推估要幾分鐘（沒有實測），這段時間會佔住翻譯的請求名額

### 🎧 論文講解（podcast）

工具列的 🎧 把整篇論文寫成一份約 10–15 分鐘的講解稿：像教授在研究所課堂上講這篇論文，依序講背景、方法、實驗和評論，
再念成 mp3。面板停在論文旁邊，邊聽邊標示目前念到的段落，點任何一段就從那裡開始播；也可以下載 mp3。

- **講解稿每篇 1 個請求**（送給模型的內容和 📋 摘要相同）
- **語音預設用 Gemini TTS**（`gemini-3.8-flash-tts`，比 edge-tts 自然），用 Gemini 設定檔的 key，講稿每約 2400 字一個請求
  （一篇約 2 個），再用 ffmpeg 轉成 mp3（需要 ffmpeg）。TTS 的免費額度很少、每個模型分開算，用完就依序換下一個：
  `gemini-3.8-flash-tts` → `gemini-3.8-flash-lite-tts` → `gemini-3.1-flash-tts-preview` → `gemini-2.5-flash-preview-tts`
  （聲音聽起來差不多），全部失敗才用 edge-tts（Microsoft 線上語音，文字會送到 Microsoft）
- 只送講稿本身給 TTS：TTS 模型不接受 systemInstruction，放在講稿前面的語氣說明會被一起念出來
- 存在 `data/docs/<id>/podcast.json`（講解稿、每段的起始秒數）和 `podcast.mp3`
- 每日論文推播（另一個專案 paper_digest）在 server 上前一晚做好明天那幾篇的講解，早上推播時把 mp3 附在 Discord 訊息下面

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
| `summary.py` | 📋 摘要：prompt（同 paper-summary skill 的模板）、文字＋圖表截圖的組裝、存檔位置 |
| `podcast.py` | 🎧 講解：作者口吻的講解稿 prompt、Gemini TTS / edge-tts 合成 mp3 |
| `rules.py` | 哪些區塊要翻譯 |
| `export_pdf.py` | 四種 PDF 匯出 |
| `static/` | 閱讀介面 |
| `static/vendor/temml/` | LaTeX → MathML（摘要裡的公式；版本見 `VERSION`） |
| `deploy/`、`client/` | 共用伺服器版（[DEPLOY.md](DEPLOY.md)） |
| `tools/math_report.py` | 行內公式判讀品質報表（見 `數學式子改進計畫.md`） |

除錯解析結果：`python pdf_parser.py some.pdf` 會列出每個區塊的類型。
開發時存檔任何 `.py`，執行中的伺服器會自動重新啟動（`dev_reload.py`）；網頁右上角「⟳ 連線 → 重新啟動伺服器」也可以手動重啟。

## 授權

程式碼採用 [MIT License](LICENSE)。repo 裡附帶的第三方檔案各有自己的授權：Noto 字型是 SIL OFL 1.1（[fonts/OFL.txt](fonts/OFL.txt)），
Temml 是 MIT，DocLayout-YOLO 的模型權重是 Apache-2.0。詳見 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

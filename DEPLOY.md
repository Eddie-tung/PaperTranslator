# 架設在共用的 Linux 伺服器（多人使用）

一台 Linux 伺服器跑 Ollama（大家共用 GPU），每個人用**自己的 Linux 帳號**在上面各跑一份 Paper Translator。
論文、譯文、設定放在各自的家目錄，**由作業系統的檔案權限隔開**，別人讀不到。全程不需要 sudo（Ollama 除外，見 1.）。

```
 筆電（Windows / macOS / Linux）                 Linux 伺服器
 ┌─────────────────────────────┐   SSH    ┌──────────────────────────────────────────┐
 │ 瀏覽器 → http://127.0.0.1:8765 ├────────►│ alice: ~/.paper_translator/  (700)       │
 │ client/connect.py           │          │          app.sock (600) ← alice 的伺服器   │
 │  ├ 維持 SSH 通道，斷線自動重連  │          │ bob:   ~/.paper_translator/  (700)       │
 │  └ 127.0.0.1:8764 給網頁按鈕用 │          │ 共用程式碼 /path/shared/paper_translator   │
 └─────────────────────────────┘          │ Ollama 127.0.0.1:11434（系統服務，共用）     │
                                          └──────────────────────────────────────────┘
```

為什麼不開 port：多人共用的 Linux 上，任何人開在 `127.0.0.1` 的 port 其他登入者都連得到；
開在自己 700 資料夾裡的 Unix socket 檔案，只有自己的帳號能連。SSH 把筆電的 `127.0.0.1:8765`
轉到那個 socket，所以筆電上的網址、Chrome 擴充功能、右鍵開 PDF 都和本機版一樣。

---

## 1. Ollama（管理員，一次）

伺服器上要有一個 Ollama 系統服務，聽在 `127.0.0.1:11434`。已經有就跳過。

```bash
curl -fsSL https://ollama.com/install.sh | sh        # 需要 sudo，會裝成 systemd 服務
ollama pull gemma3:12b                                 # 預設翻譯模型（約 8 GB）
```

多人同時翻譯時，在 Ollama 的服務設定加大同時處理數（`sudo systemctl edit ollama`）：

```ini
[Service]
Environment="OLLAMA_NUM_PARALLEL=4"
```

每個人的翻譯程式預設同時送 2 段（⚙ 設定 →「同時翻譯段落數」），GPU 不夠時調低。

## 2. 共用程式碼（維護者，一次；不用 sudo）

裝在你有寫入權、其他人可以讀的地方，例如共用硬碟：

```bash
git clone https://github.com/Eddie-tung/PaperTranslator.git /path/shared/paper_translator
/path/shared/paper_translator/deploy/install.sh
```

`install.sh` 會建立 `.venv`、安裝套件、把權限設成「大家可讀、只有你能改」，最後檢查 Ollama。
需要 Python 3.10 以上；系統的太舊時用 `PYTHON=/path/to/python3.11 deploy/install.sh`。

**更新版本**：

```bash
cd /path/shared/paper_translator && git pull && deploy/install.sh
```

之後每個人在網頁右上角「⟳ 連線 → 重新啟動伺服器」載入新版本（不會強制重啟別人的）。

## 3. 每位使用者（用自己的帳號）

### 3.1 伺服器上（第一次，可以讓筆電的連線程式代勞）

```bash
/path/shared/paper_translator/deploy/ptctl start     # 啟動自己的那份，印出 SOCKET=...
/path/shared/paper_translator/deploy/ptctl status    # 有沒有在跑、資料在哪
/path/shared/paper_translator/deploy/ptctl log       # 出問題時看紀錄
/path/shared/paper_translator/deploy/ptctl restart   # 載入新版本
/path/shared/paper_translator/deploy/ptctl stop
```

資料在 `~/.paper_translator/`（權限 700）。**不要用 sudo 執行 ptctl**：那會把資料放進 root 的家目錄，也打破了帳號隔離（ptctl 會拒絕）。

### 3.2 筆電：SSH 金鑰登入

連線程式要能不輸入密碼登入伺服器：

```bash
ssh-keygen -t ed25519            # 已經有 ~/.ssh/id_ed25519 就跳過
ssh-copy-id yourname@server      # Windows 沒有 ssh-copy-id：見 setup_ssh.ps1
ssh yourname@server echo ok      # 不問密碼就印出 ok 才算成功
```

### 3.3 筆電：取得程式、設定連線

```bash
git clone https://github.com/Eddie-tung/PaperTranslator.git paper_translator
cd paper_translator/client
cp config.example.json config.json
```

編輯 `client/config.json`：

```json
{
  "host": "yourname@server.example.edu",
  "remote_dir": "/path/shared/paper_translator",
  "ssh_options": []
}
```

`ssh_options` 可以放額外的 ssh 參數，例如跳板機：`["-J", "you@gateway.example.edu"]`。

### 3.4 筆電：開啟

| 系統 | 開啟方式 |
|---|---|
| Windows | 雙擊 `開啟翻譯程式.vbs`（有 `client/config.json` 時自動改成連線伺服器）；右鍵選單：雙擊 `安裝右鍵選單.bat` |
| macOS | 雙擊 `client/Paper Translator.command`（第一次：右鍵 →「打開」允許執行） |
| Linux | `python3 client/connect.py` |

開一個本機 PDF：`python3 client/connect.py --open 論文.pdf`（Windows 右鍵選單就是這樣做的）。
關閉連線：`python3 client/connect.py --stop`。連線紀錄在 `client/connect.log`。

筆電上**只需要 Python 3.8 以上和 ssh**，不用安裝任何套件（`connect.py` 只用標準函式庫）。
Windows 的 `開啟翻譯程式.vbs` 用的是專案的 `.venv`，所以 Windows 仍需要先執行一次 `run.bat` 建立環境。

## 4. 網頁上的「⟳ 連線」

| 選項 | 什麼時候用 | 做什麼 |
|---|---|---|
| 重新連線 | SSH 斷了（睡眠喚醒、換 Wi-Fi） | 請筆電的 `connect.py` 立刻重建 SSH 通道，連上後重新整理 |
| 重新啟動伺服器 | 程式更新了（`git pull` 之後），或伺服器卡住 | 伺服器上自己那份重新啟動、載入新程式碼；卡住到連 API 都不回應時，改由 `connect.py` 透過 SSH 執行 `ptctl restart` |

斷線也會自動處理：SSH 約 30 秒內偵測到斷線並重連，網頁每 10 秒檢查一次，斷線時上方出現紅色提示條。

## 5. 疑難排解

| 狀況 | 原因 / 解法 |
|---|---|
| 「連不到伺服器上的翻譯程式」 | 看 `client/connect.log`。`Permission denied`：SSH 金鑰沒設好（3.2）；`ptctl: not found`：`remote_dir` 路徑錯 |
| 「本機的 8765 埠已被占用」 | 本機版翻譯程式還開著：⚙ 設定 →「關閉翻譯程式」，或關掉 `run.bat` 的視窗 |
| 伺服器重開機後連不上 | 不用處理：`connect.py` 每次連線都會先 `ptctl start` |
| 登出伺服器後程式被關掉 | 伺服器設定了 `KillUserProcesses=yes`：請管理員執行 `sudo loginctl enable-linger <帳號>`（每人一次）；或不處理，下次連線會自動再啟動 |
| 翻譯很慢、排隊 | 多人共用 GPU：提高 Ollama 的 `OLLAMA_NUM_PARALLEL`（1.），或請大家把同時翻譯段落數調低 |
| `ssh: ... forwarding ... Unix socket` 錯誤 | 伺服器的 sshd 關掉了 `AllowStreamLocalForwarding`：請管理員改回預設（yes） |

## 6. 安全性說明

- 每個人的伺服器程式用自己的帳號執行，只能讀寫自己的 `~/.paper_translator`。
- socket 檔案權限 600、資料夾 700：同一台機器的其他帳號（包括其他使用者的翻譯程式）都連不到。
- 共用程式碼只有維護者能改（`install.sh` 設成 `go-w`）。
- Ollama 是共用的：別人看不到你的論文，但 Ollama 的管理員理論上看得到送去翻譯的段落文字。

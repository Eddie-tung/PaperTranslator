# 設定實驗室伺服器的 SSH 金鑰登入（只需要做一次）。由「設定實驗室帳號.bat」啟動。
#  1. 問帳號  2. 已經能免密碼登入就直接完成  3. 否則把公鑰裝到伺服器（輸入一次密碼）
#  4. 確認免密碼登入成功  5. 把帳號寫進翻譯程式的設定
param([string]$HostName = "")  # 預設伺服器：留空 = 一律輸入 帳號@位址
$root = $PSScriptRoot
$key = Join-Path $env:USERPROFILE ".ssh\id_ed25519"
$py = if (Test-Path (Join-Path $root "python\python.exe")) { Join-Path $root "python\python.exe" } else { Join-Path $root ".venv\Scripts\python.exe" }

function Test-KeyLogin([string]$target) {
    $out = & ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new $target "echo paper-ok" 2>$null
    return ($out -match "paper-ok")
}

Write-Host ""
Write-Host "=== Paper 雙語閱讀：實驗室伺服器帳號設定 ===" -ForegroundColor Cyan
if (-not (Get-Command ssh -ErrorAction SilentlyContinue)) {
    Write-Host "找不到 ssh：請到 Windows「設定 > 系統 > 選用功能」新增「OpenSSH 用戶端」後再執行一次。" -ForegroundColor Red
    exit 1
}
if ($HostName) { Write-Host "用 $HostName ：只輸入帳號。用別台伺服器：輸入 帳號@位址（例如 yourname@192.0.2.10）" }
else { Write-Host "輸入 帳號@伺服器位址（例如 yourname@192.0.2.10；位址請問實驗室管理員）" }
$user = (Read-Host "帳號").Trim()
if (-not $user) { Write-Host "沒有輸入帳號。"; exit 1 }
if (-not $HostName -and $user -notmatch "@") { Write-Host "請輸入完整的 帳號@伺服器位址。" -ForegroundColor Red; exit 1 }
$target = if ($user -match "@") { $user } else { "$user@$HostName" }

Write-Host "檢查是否已經可以免密碼登入 $target ..."
if (Test-KeyLogin $target) {
    Write-Host "已經可以免密碼登入。" -ForegroundColor Green
} else {
    if (-not (Test-Path "$key.pub")) { Write-Host "找不到金鑰 $key.pub（應由 .bat 產生）。" -ForegroundColor Red; exit 1 }
    Write-Host ""
    Write-Host "要把這台電腦的公鑰加到伺服器上：接下來會問一次你的伺服器密碼（輸入時不會顯示字元）。" -ForegroundColor Yellow
    # tr -d '\r': Windows PowerShell pipes text with CRLF line ends
    Get-Content "$key.pub" | & ssh -o StrictHostKeyChecking=accept-new $target "umask 077; mkdir -p ~/.ssh && tr -d '\r' >> ~/.ssh/authorized_keys"
    if (-not (Test-KeyLogin $target)) {
        Write-Host ""
        Write-Host "還是無法免密碼登入。請確認帳號密碼正確、網路可以連到 $target（校外需先連學校 VPN），再執行一次。" -ForegroundColor Red
        exit 1
    }
    Write-Host "金鑰設定完成，之後都不用再輸入密碼。" -ForegroundColor Green
}

# save the account into data/config.json (Python writes it: Windows PowerShell would add a BOM)
if (Test-Path $py) {
    & $py -c @"
import json, pathlib, sys
p = pathlib.Path(sys.argv[1]) / 'data' / 'config.json'
p.parent.mkdir(exist_ok=True)
c = json.loads(p.read_text(encoding='utf-8')) if p.exists() else {}
c['lab_ssh'] = sys.argv[2]
c.setdefault('base_url', 'http://localhost:11435/v1')
p.write_text(json.dumps(c, ensure_ascii=False, indent=2), encoding='utf-8')
"@ $root $target
    Write-Host "已把帳號 $target 存進翻譯程式的設定。" -ForegroundColor Green
} else {
    Write-Host "請到翻譯程式的 ⚙ 設定，把「實驗室 SSH 帳號」填成 $target" -ForegroundColor Yellow
}
Write-Host ""
Write-Host "完成！雙擊 run.bat 開始使用。"

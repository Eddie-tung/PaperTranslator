# Adds Paper 雙語閱讀 to the right-click menu of .pdf files (current user only, no admin):
#   * Windows 11 short menu : 開啟檔案 (Open with) -> Paper 雙語閱讀
#   * full menu (顯示其他選項 / Shift+right-click) : 用 Paper 雙語閱讀開啟
# Remove everything again with:  .\install_context_menu.ps1 -Uninstall
param([switch]$Uninstall)

$verbKey = "HKCU:\Software\Classes\SystemFileAssociations\.pdf\shell\PaperTranslator"
$progId = "PaperTranslator.PDF"
$progKey = "HKCU:\Software\Classes\$progId"
$openWith = "HKCU:\Software\Classes\.pdf\OpenWithProgids"

if ($Uninstall) {
    Remove-Item -Path $verbKey -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -Path $progKey -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -Path "HKCU:\Software\Classes\Applications\PaperTranslator.exe" -Recurse -Force -ErrorAction SilentlyContinue
    if (Test-Path $openWith) { Remove-ItemProperty -Path $openWith -Name $progId -ErrorAction SilentlyContinue }
    $fe = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.pdf\OpenWithProgids"
    if (Test-Path $fe) { Remove-ItemProperty -Path $fe -Name $progId -ErrorAction SilentlyContinue }
    Write-Host "已移除右鍵選單項目"
    return
}

$root = $PSScriptRoot
# share package: bundled portable Python; developer copy: the virtual environment
$pyDir = if (Test-Path (Join-Path $root "python\pythonw.exe")) { Join-Path $root "python" } else { Join-Path $root ".venv\Scripts" }
$pythonw = Join-Path $pyDir "pythonw.exe"
$script = Join-Path $root "open_pdf.py"
$icon = Join-Path $root "app.ico"
if (-not (Test-Path $pythonw)) { throw "找不到 $pythonw，請先執行一次 run.bat 建立環境" }
# Windows 11's "Open with" submenu identifies apps by executable and hides generic interpreters
# like pythonw.exe, so use a copy of the launcher under our own name (next to it, so it finds its DLL / venv).
$exe = Join-Path $pyDir "PaperTranslator.exe"
Copy-Item $pythonw $exe -Force
$command = "`"$exe`" `"$script`" `"%1`""
$appKey = "HKCU:\Software\Classes\Applications\PaperTranslator.exe"
$fileExts = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.pdf\OpenWithProgids"

# 1) classic verb (full menu)
New-Item -Path "$verbKey\command" -Force | Out-Null
Set-ItemProperty -Path $verbKey -Name "(default)" -Value "用 Paper 雙語閱讀開啟"
Set-ItemProperty -Path $verbKey -Name "Icon" -Value $icon
Set-ItemProperty -Path "$verbKey\command" -Name "(default)" -Value $command

# 2) ProgID listed under 開啟檔案 / Open with (shown in the Windows 11 short menu)
New-Item -Path "$progKey\shell\open\command" -Force | Out-Null
New-Item -Path "$progKey\DefaultIcon" -Force | Out-Null
New-Item -Path "$progKey\Application" -Force | Out-Null
Set-ItemProperty -Path $progKey -Name "(default)" -Value "PDF 論文（Paper 雙語閱讀）"
Set-ItemProperty -Path "$progKey\DefaultIcon" -Name "(default)" -Value $icon
Set-ItemProperty -Path "$progKey\Application" -Name "ApplicationName" -Value "Paper 雙語閱讀"
Set-ItemProperty -Path "$progKey\Application" -Name "ApplicationIcon" -Value $icon
Set-ItemProperty -Path "$progKey\shell\open" -Name "FriendlyAppName" -Value "Paper 雙語閱讀"
Set-ItemProperty -Path "$progKey\shell\open\command" -Name "(default)" -Value $command
New-Item -Path $openWith -Force | Out-Null
New-ItemProperty -Path $openWith -Name $progId -PropertyType String -Value "" -Force | Out-Null

# 3) the executable as a registered application that supports .pdf, and the per-user Open-with list
New-Item -Path "$appKey\shell\open\command" -Force | Out-Null
New-Item -Path "$appKey\SupportedTypes" -Force | Out-Null
New-Item -Path "$appKey\DefaultIcon" -Force | Out-Null
Set-ItemProperty -Path $appKey -Name "FriendlyAppName" -Value "Paper 雙語閱讀"
Set-ItemProperty -Path "$appKey\DefaultIcon" -Name "(default)" -Value $icon
Set-ItemProperty -Path "$appKey\shell\open" -Name "FriendlyAppName" -Value "Paper 雙語閱讀"
Set-ItemProperty -Path "$appKey\shell\open\command" -Name "(default)" -Value $command
New-ItemProperty -Path "$appKey\SupportedTypes" -Name ".pdf" -PropertyType String -Value "" -Force | Out-Null
New-Item -Path $fileExts -Force | Out-Null
New-ItemProperty -Path $fileExts -Name $progId -PropertyType None -Value ([byte[]]@()) -Force | Out-Null

# Explorer keeps menu icons cached by path: after app.ico changed (tools/make_icon.py) it would keep the old one
ie4uinit.exe -show 2>$null

Write-Host "已加入："
Write-Host "  右鍵 → 開啟檔案 → Paper 雙語閱讀"
Write-Host "  右鍵 → 顯示其他選項 → 用 Paper 雙語閱讀開啟"

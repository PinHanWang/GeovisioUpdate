# GeoVisio 上傳 API：一個指令完成部署（Windows PowerShell 5.1 以上，需要 Docker Desktop）
#
#   .\deploy.ps1            建立並啟動（預設；可重複執行）
#   .\deploy.ps1 rebuild    用目前的原始碼重新建置映像檔並重建容器（git pull 之後用；只能在專案內）
#   .\deploy.ps1 status     狀態與就緒檢查
#   .\deploy.ps1 logs       最近 100 行日誌
#   .\deploy.ps1 key        顯示服務金鑰（Swagger 的 Authorize 要用）
#   .\deploy.ps1 down       停止並移除容器（資料保留在 .\data）
#   .\deploy.ps1 purge      停止並刪除容器、映像檔與 .\data（會先要你輸入 yes）
#
# 第一次執行會自動：載入映像檔（image\*.tar.gz）、建立 .\data 資料夾、產生含隨機金鑰的 .env、啟動並自我檢查。
# 第一次的 .env 不含資料庫連線與 GeoVisio token：容器沒有寫入正式環境的能力，只能預演與測試。
# 若執行原則擋住腳本：powershell -ExecutionPolicy Bypass -File .\deploy.ps1

param([string]$Command = "up")

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

$Project = "geovisio-uploader"
$Version = "V2.20.0-dev"
if (Test-Path "VERSION") { $v = (Get-Content "VERSION" -Raw).Trim(); if ($v) { $Version = $v } }
$Image = "geovisio-uploader:$Version"
$env:IMAGE_TAG = $Version   # 映像檔標籤只以 VERSION 檔為準（覆蓋 .env），升級時複製舊的 .env 也不會誤用舊版本

function Say($text) { Write-Host $text }
function Die($text) { Write-Host "錯誤：$text" -ForegroundColor Red; exit 1 }
function Dc { & docker compose -p $Project @args; if ($LASTEXITCODE -ne 0) { Die "docker compose 失敗（結束碼 $LASTEXITCODE）" } }

# 執行「可能失敗」的原生指令並只回傳結束碼。Windows PowerShell 5.1 在 $ErrorActionPreference = "Stop" 時，
# 原生指令寫到 stderr 就會讓腳本中止（例如映像檔不存在時的 docker image inspect），所以暫時改成 Continue
function Test-Native([scriptblock]$Block) {
  $previous = $ErrorActionPreference
  $ErrorActionPreference = "Continue"
  try { & $Block *> $null; return $LASTEXITCODE } finally { $ErrorActionPreference = $previous }
}

function Get-EnvValue($name) {
  if (-not (Test-Path ".env")) { return $null }
  $line = Get-Content ".env" -Encoding UTF8 | Where-Object { $_ -match "^$name=" } | Select-Object -First 1
  if ($line) { return $line.Substring($name.Length + 1) }
  return $null
}

# 手動建立的 .env 可以不寫埠：compose 的預設是 8000，這裡要一致
function Get-Port { $p = Get-EnvValue "SERVICE_HOST_PORT"; if ($p) { return $p } else { return "8000" } }

function Get-BindAddress { $a = Get-EnvValue "SERVICE_BIND_ADDRESS"; if ($a) { return $a } else { return "127.0.0.1" } }

# 服務對區網開放時提醒（預設只綁 127.0.0.1，不會顯示）
function Show-ExposedWarning {
  $addr = Get-BindAddress
  if (@("127.0.0.1", "localhost", "::1") -notcontains $addr) {
    Say ""
    Write-Host "警告：服務綁定在 $addr，區網內的其他機器連得到埠 $(Get-Port)，只靠金鑰保護。" -ForegroundColor Yellow
    Write-Host "      請用防火牆只允許特定來源 IP；測完在 .env 刪掉 SERVICE_BIND_ADDRESS 再執行 .\deploy.ps1 改回只開放本機。" -ForegroundColor Yellow
  }
}

function Test-PortInUse($port) {
  $listeners = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
  return [bool]($listeners | Where-Object { $_.Port -eq $port })
}

function Assert-Docker {
  if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { Die "找不到 docker，請先安裝並啟動 Docker Desktop。" }
  if ((Test-Native { docker info }) -ne 0) { Die "連不上 Docker：請確認 Docker Desktop 已啟動。" }
  if ((Test-Native { docker compose version }) -ne 0) { Die "需要 Docker Compose v2（docker compose version 要有輸出）。" }
}

function Ensure-Image {
  if ((Test-Native { docker image inspect $Image }) -eq 0) { Say "映像檔：$Image 已存在"; return }
  $archive = Get-ChildItem -Path "image\*" -Include *.tar.gz, *.tar -File -ErrorAction SilentlyContinue | Select-Object -First 1
  if (-not $archive) {
    # 從 git 取得專案（沒有部署包）時：上一層就有 Dockerfile，直接建置
    if (-not (Test-Path "Dockerfile")) { Die "找不到映像檔 $Image，也沒有 image\*.tar.gz。請用 docker/make-bundle.sh 產生完整的部署包。" }
    Say "沒有映像檔壓縮檔，改用專案原始碼建置 $Image（需要連外網下載套件，第一次約數分鐘）"
    & docker build -t $Image -f Dockerfile ..
    if ($LASTEXITCODE -ne 0) { Die "建置失敗，請看上面的輸出。" }
    return
  }
  Say "載入映像檔：$($archive.Name)（約 1.2 GB，需要一兩分鐘）"
  & docker load -i $archive.FullName | Out-Null
  if ((Test-Native { docker image inspect $Image }) -ne 0) { Die "載入後仍找不到 $Image；部署包的 VERSION 與映像檔標籤不一致。" }
}

# 資料資料夾：.env 的 HOST_VOLUME_DIR（相對路徑以這個資料夾為準），沒設定就用 .\data
function Get-VolumeDir { $v = Get-EnvValue "HOST_VOLUME_DIR"; if ($v) { return $v } else { return "data" } }

function Ensure-Dirs {
  $volume = Get-VolumeDir
  $dirs = "input\tms", "input\standard", "input\pano", "images\tms", "images\standard", "images\pano", "state", "output", "logs"
  # 影片資料夾：有指定 HOST_VIDEO_DIR 就由使用者自己管理，否則放在資料資料夾裡
  if (-not (Get-EnvValue "HOST_VIDEO_DIR")) { $dirs += "video" }
  foreach ($d in $dirs) { New-Item -ItemType Directory -Force -Path (Join-Path $volume $d) | Out-Null }
}

function Ensure-Env {
  if (Test-Path ".env") {
    if (-not (Get-EnvValue "SERVICE_API_KEY")) { Die ".env 沒有設定 SERVICE_API_KEY（服務沒有金鑰會拒絕啟動）。請填一組隨機字串，或刪掉 .env 讓腳本重新產生。" }
    Say ".env：沿用既有的"; return
  }
  $bytes = New-Object byte[] 24
  [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
  $key = -join ($bytes | ForEach-Object { $_.ToString("x2") })
  $port = 8000
  while (Test-PortInUse $port) { $port++; if ($port -gt 8100) { Die "8000 到 8100 的埠都被占用，請手動在 .env 設定 SERVICE_HOST_PORT。" } }
  $label = (Join-Path (Get-Location).Path "data")
  $lines = @(
    "# 由 deploy.ps1 產生。這個檔案含服務金鑰，不要提交到 git、不要貼到對話。",
    "SERVICE_API_KEY=$key",
    "SERVICE_HOST_PORT=$port",
    "RUN_USER=1000:1000",
    "HOST_VOLUME_LABEL=$($label -replace '\\', '/')",
    "",
    "# GeoVisio 網址（正式機的 api-gunicorn）。沒有 token 與資料庫連線，所以只能預演與測試，寫不進去",
    "TMS_GEOVISIO_URL=http://192.168.61.1:3000",
    "SERVICE_PREPARE_MIN_FREE_GIB=15",
    "",
    "# 要連資料庫與認證時才加（加了就具備寫入能力，請先確認）：",
    "# DATABASE_URL=postgresql://...",
    "# ENABLE_AUTH=true",
    "# GEOVISIO_API_TOKEN=...",
    "# 資料要放別的地方（例如 F 槽）時取消註解（用正斜線）：",
    "# HOST_VOLUME_DIR=F:/geovisio_volume",
    "# 影片在別的固定磁碟時（用正斜線；抽取式磁碟掛不進容器）：",
    "# HOST_VIDEO_DIR=F:/videos"
  )
  [System.IO.File]::WriteAllLines((Join-Path (Get-Location).Path ".env"), $lines, (New-Object System.Text.UTF8Encoding($false)))
  Say ".env：已建立（金鑰是隨機產生的；用 .\deploy.ps1 key 查看）"
}

function Assert-ContainerName {
  $name = Get-EnvValue "SERVICE_CONTAINER_NAME"; if (-not $name) { $name = "geovisio-uploader" }
  $previous = $ErrorActionPreference
  $ErrorActionPreference = "Continue"
  $json = & docker inspect --format '{{json .Config.Labels}}' $name 2>$null
  $code = $LASTEXITCODE
  $ErrorActionPreference = $previous
  $owner = $null
  if ($code -eq 0 -and $json) { $owner = ($json | ConvertFrom-Json).'com.docker.compose.project' }
  if ($code -eq 0 -and $owner -ne $Project) {
    Die "已經有另一個名為 $name 的容器（不是這個部署包建立的）。請在 .env 加 SERVICE_CONTAINER_NAME=其他名稱 後再執行。"
  }
}

function Invoke-Api($path) {
  $port = Get-Port
  Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/v1/$path" -Headers @{ "X-API-Key" = (Get-EnvValue "SERVICE_API_KEY") } -TimeoutSec 10
}

function Self-Check {
  $port = Get-Port
  Say "自我檢查："
  try { Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/v1/health" -TimeoutSec 10 | Out-Null; Say "  健康檢查       OK" }
  catch { Die "健康檢查失敗，請看 .\deploy.ps1 logs" }
  try {
    $ready = Invoke-Api "ready"
    if ($ready.ready) { Say "  就緒檢查       OK（volume、寫入權限、金鑰、exiftool、GeoVisio 網址）" } else { Say "  就緒檢查       未通過：$($ready | ConvertTo-Json -Compress)" }
    $tools = $ready.prepare_tools
    if ($tools.ffmpeg -and $tools.ffprobe) { Say "  前處理工具     OK（ffmpeg、ffprobe）" } else { Say "  前處理工具     不完整：請確認映像檔是 V2.20.0 之後的建置" }
  } catch { Say "  就緒檢查       無法取得：$($_.Exception.Message)" }
}

function Show-Summary {
  $port = Get-Port
  Say ""
  Say "完成。"
  Say "  Swagger：   http://127.0.0.1:$port/docs（右上角 Authorize，金鑰用 .\deploy.ps1 key 查看）"
  Say "  資料位置：  $((Resolve-Path (Get-VolumeDir)).Path)"
  Say "              input、images 放要上傳的檔案（容器內唯讀）；video 放前處理的原始影片"
  Say "  從別台電腦連（SSH 通道，不需要開放埠）："
  Say "              ssh -N -L ${port}:127.0.0.1:${port} <使用者>@<這台機器的 IP>"
  Say "  停止：      .\deploy.ps1 down        狀態：.\deploy.ps1 status"
}

switch ($Command) {
  "up" {
    Assert-Docker; Ensure-Image; Ensure-Env; Ensure-Dirs; Assert-ContainerName
    Dc up -d --wait
    Self-Check; Show-Summary; Show-ExposedWarning
  }
  "rebuild" {
    # 映像檔已存在時 up 不會重新建置，git pull 之後容器仍是舊程式碼；要明確重建
    Assert-Docker
    if (-not (Test-Path "Dockerfile")) { Die "rebuild 只能在專案裡使用（docker 資料夾要有 Dockerfile）；部署包請換成新的部署包。" }
    Ensure-Env; Ensure-Dirs; Assert-ContainerName
    Say "重新建置 $Image（用目前的原始碼）"
    & docker build -t $Image -f Dockerfile ..
    if ($LASTEXITCODE -ne 0) { Die "建置失敗，請看上面的輸出。" }
    Dc up -d --wait --force-recreate
    Self-Check; Show-Summary; Show-ExposedWarning
  }
  "status" { Assert-Docker; Dc ps; try { Invoke-Api "ready" | ConvertTo-Json -Depth 5 } catch { Say $_.Exception.Message } }
  "logs"   { Assert-Docker; Dc logs --tail 100 }
  "key"    { if (-not (Test-Path ".env")) { Die "還沒有 .env，請先執行 .\deploy.ps1" }; Get-EnvValue "SERVICE_API_KEY" }
  "down"   { Assert-Docker; Dc down; Say "已停止並移除容器。資料還在 .\data；再次執行 .\deploy.ps1 即可啟動。" }
  "purge"  {
    Assert-Docker
    $custom = Get-EnvValue "HOST_VOLUME_DIR"
    if ($custom) { $prompt = "資料在 .env 指定的 $custom，purge 不會刪它（避免誤刪）。這會刪除容器與映像檔 $Image。輸入 yes 確認" }
    else { $prompt = "這會刪除容器、映像檔 $Image 與 .\data（含所有任務與前處理輸出）。輸入 yes 確認" }
    $answer = Read-Host $prompt
    if ($answer -ne "yes") { Die "已取消。" }
    $null = Test-Native { docker compose -p $Project down --remove-orphans }
    $null = Test-Native { docker rmi $Image }
    if (-not $custom) { Remove-Item -Recurse -Force "data" -ErrorAction SilentlyContinue; Say "已清除容器、映像檔與 .\data。" }
    else { Say "已清除容器與映像檔；資料保留在 $custom。" }
    Say ".env 與這個資料夾本身保留；要連同刪除請自己刪掉。"
  }
  default { Die "不認得的指令：$Command（可用：up、rebuild、status、logs、key、down、purge）" }
}

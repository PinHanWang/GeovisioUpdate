#!/usr/bin/env bash
# GeoVisio 上傳 API：一個指令完成部署（Linux、macOS、Windows 的 Git Bash）
#
#   ./deploy.sh            建立並啟動（預設；可重複執行）
#   ./deploy.sh rebuild    用目前的原始碼重新建置映像檔並重建容器（git pull 之後用；只能在專案內）
#   ./deploy.sh status     狀態與就緒檢查
#   ./deploy.sh logs       最近 100 行日誌
#   ./deploy.sh key        顯示服務金鑰（Swagger 的 Authorize 要用）
#   ./deploy.sh down       停止並移除容器（資料保留在 ./data）
#   ./deploy.sh purge      停止並刪除容器、映像檔與 ./data（會先要你輸入 yes）
#
# 第一次執行會自動：載入映像檔（image/*.tar.gz）、建立 ./data 資料夾、產生含隨機金鑰的 .env、啟動並自我檢查。
# 第一次的 .env 不含資料庫連線與 GeoVisio token：容器沒有寫入正式環境的能力，只能預演與測試。

set -euo pipefail
cd "$(dirname "$0")"

PROJECT="geovisio-uploader"
VERSION=""
[ -f VERSION ] && VERSION="$(tr -d '[:space:]' < VERSION)"   # 部署包才有 VERSION；從 git 專案執行時用預設值
VERSION="${VERSION:-V2.20.0-dev}"
IMAGE="geovisio-uploader:${VERSION}"
CMD="${1:-up}"

say() { printf '%s\n' "$*"; }
die() { printf '錯誤：%s\n' "$*" >&2; exit 1; }
# 映像檔標籤只以 VERSION 檔為準（覆蓋 .env），升級時複製舊的 .env 也不會誤用舊版本
dc() {
  local run_user
  run_user="$(env_get RUN_USER)"
  if [ -z "$run_user" ]; then
    if [ "$(uname -s)" = "Linux" ]; then run_user="$(id -u):$(id -g)"; else run_user="1000:1000"; fi
  fi
  RUN_USER="$run_user" IMAGE_TAG="$VERSION" docker compose -p "$PROJECT" "$@"
}
bind_address() { local a; a="$(env_get SERVICE_BIND_ADDRESS)"; printf '%s' "${a:-127.0.0.1}"; }

# 服務對區網開放時提醒（預設只綁 127.0.0.1，不會顯示）
warn_exposed() {
  local addr
  addr="$(bind_address)"
  case "$addr" in
    127.0.0.1|localhost|::1) ;;
    *)
      say ""
      say "警告：服務綁定在 ${addr}，區網內的其他機器連得到埠 $(host_port)，只靠金鑰保護。"
      say "      請用防火牆只允許特定來源 IP；測完在 .env 刪掉 SERVICE_BIND_ADDRESS 再執行 ./deploy.sh 改回只開放本機。"
      ;;
  esac
}

# 手動建立的 .env 可以不寫埠：compose 的預設是 8000，這裡要一致
host_port() { local p; p="$(env_get SERVICE_HOST_PORT)"; printf '%s' "${p:-8000}"; }
env_get() { [ -f .env ] && grep -E "^$1=" .env | head -1 | cut -d= -f2- || true; }
port_in_use() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

need_docker() {
  command -v docker >/dev/null 2>&1 || die "找不到 docker，請先安裝 Docker。"
  docker info >/dev/null 2>&1 || die "連不上 Docker（沒啟動，或這個使用者沒有權限；Linux 可試 sudo 或把使用者加入 docker 群組）。"
  docker compose version >/dev/null 2>&1 || die "需要 Docker Compose v2（docker compose version 要有輸出）。"
}

ensure_image() {
  if docker image inspect "$IMAGE" >/dev/null 2>&1; then
    say "映像檔：$IMAGE 已存在"
    return
  fi
  local archive
  archive="$(ls image/*.tar.gz image/*.tar 2>/dev/null | head -1 || true)"
  if [ -z "$archive" ]; then
    # 從 git 取得專案（沒有部署包）時：旁邊就有 Dockerfile，直接建置
    [ -f Dockerfile ] || die "找不到映像檔 $IMAGE，也沒有 image/*.tar.gz。請用 docker/make-bundle.sh 產生完整的部署包。"
    say "沒有映像檔壓縮檔，改用專案原始碼建置 $IMAGE（需要連外網下載套件，第一次約數分鐘）"
    docker build -t "$IMAGE" -f Dockerfile .. || die "建置失敗，請看上面的輸出。"
    return
  fi
  say "載入映像檔：$archive（約 1.2 GB，需要一兩分鐘）"
  docker load -i "$archive" >/dev/null
  docker image inspect "$IMAGE" >/dev/null 2>&1 || die "載入後仍找不到 $IMAGE；部署包的 VERSION 與映像檔標籤不一致。"
}

# 資料資料夾：.env 的 HOST_VOLUME_DIR（相對路徑以這個資料夾為準），沒設定就用 ./data
volume_dir() { local v; v="$(env_get HOST_VOLUME_DIR)"; printf '%s' "${v:-data}"; }

ensure_dirs() {
  local v
  v="$(volume_dir)"
  mkdir -p "$v"/input/{tms,standard,pano} "$v"/images/{tms,standard,pano} "$v"/state "$v"/output "$v"/logs
  # 影片資料夾：有指定 HOST_VIDEO_DIR 就由使用者自己管理，否則放在資料資料夾裡
  [ -n "$(env_get HOST_VIDEO_DIR)" ] || mkdir -p "$v/video"
}

ensure_env() {
  if [ -f .env ]; then
    [ -n "$(env_get SERVICE_API_KEY)" ] || die ".env 沒有設定 SERVICE_API_KEY（服務沒有金鑰會拒絕啟動）。請填一組隨機字串（openssl rand -hex 24），或刪掉 .env 讓腳本重新產生。"
    say ".env：沿用既有的"
    return
  fi
  local key port run_user
  key="$(openssl rand -hex 24 2>/dev/null || head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  port=8000
  while port_in_use "$port"; do
    port=$((port + 1))
    [ "$port" -le 8100 ] || die "8000 到 8100 的埠都被占用，請手動在 .env 設定 SERVICE_HOST_PORT。"
  done
  # Linux 以主機使用者的 uid 執行容器，./data 才不需要 chown；Docker Desktop（Windows、macOS）不看 uid
  if [ "$(uname -s)" = "Linux" ]; then run_user="$(id -u):$(id -g)"; else run_user="1000:1000"; fi
  cat > .env <<EOF
# 由 deploy.sh 產生。這個檔案含服務金鑰，不要提交到 git、不要貼到對話。
SERVICE_API_KEY=${key}
SERVICE_HOST_PORT=${port}
RUN_USER=${run_user}
HOST_VOLUME_LABEL=$(pwd)/data
# 資料要放別的地方（例如 F 槽）時改這一行並取消註解（用正斜線）：
# HOST_VOLUME_DIR=F:/geovisio_volume

# GeoVisio 網址（正式機的 api-gunicorn）。沒有 token 與資料庫連線，所以只能預演與測試，寫不進去
TMS_GEOVISIO_URL=http://192.168.61.1:3000
SERVICE_PREPARE_MIN_FREE_GIB=15

# 要連資料庫與認證時才加（加了就具備寫入能力，請先確認）：
# DATABASE_URL=postgresql://...
# ENABLE_AUTH=true
# GEOVISIO_API_TOKEN=...
# 影片在別的固定磁碟時：
# HOST_VIDEO_DIR=/path/to/videos
EOF
  chmod 600 .env
  say ".env：已建立（金鑰是隨機產生的；用 ./deploy.sh key 查看）"
}

check_container_name() {
  local name owner
  name="$(env_get SERVICE_CONTAINER_NAME)"; name="${name:-geovisio-uploader}"
  if docker inspect "$name" >/dev/null 2>&1; then
    # 容器已存在：必須是這個部署包（compose 專案 geovisio-uploader）建立的；沒有標籤的容器 owner 是空字串，也要擋
    owner="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$name" 2>/dev/null || true)"
    [ "$owner" = "$PROJECT" ] || die "已經有另一個名為 $name 的容器（不是這個部署包建立的）。請在 .env 加 SERVICE_CONTAINER_NAME=其他名稱 後再執行。"
  fi
}

api() { curl -fsS --max-time 10 -H "X-API-Key: $(env_get SERVICE_API_KEY)" "http://127.0.0.1:$(host_port)/api/v1/$1"; }

self_check() {
  local port ready
  port="$(host_port)"; port="${port:-8000}"
  say "自我檢查："
  curl -fsS --max-time 10 "http://127.0.0.1:${port}/api/v1/health" >/dev/null && say "  健康檢查       OK" || die "健康檢查失敗，請看 ./deploy.sh logs"
  ready="$(api ready 2>/dev/null || true)"
  case "$ready" in
    *'"ready":true'*) say "  就緒檢查       OK（volume、寫入權限、金鑰、exiftool、GeoVisio 網址）" ;;
    *) say "  就緒檢查       未通過：$ready" ;;
  esac
  case "$ready" in
    *'"ffmpeg":true'*'"ffprobe":true'*) say "  前處理工具     OK（ffmpeg、ffprobe）" ;;
    *) say "  前處理工具     不完整：請確認映像檔是 V2.20.0 之後的建置" ;;
  esac
}

summary() {
  local port
  port="$(host_port)"
  cat <<EOF

完成。
  Swagger：   http://127.0.0.1:${port}/docs（右上角 Authorize，金鑰用 ./deploy.sh key 查看）
  資料位置：  $(cd "$(volume_dir)" && pwd)
              input/、images/ 放要上傳的檔案（容器內唯讀）；video/ 放前處理的原始影片
  從別台電腦連（SSH 通道，不需要開放埠）：
              ssh -N -L ${port}:127.0.0.1:${port} <使用者>@<這台機器的 IP>
              然後開 http://127.0.0.1:${port}/docs
  停止：      ./deploy.sh down        狀態：./deploy.sh status
EOF
}

case "$CMD" in
  up)
    need_docker
    ensure_image
    ensure_env
    ensure_dirs
    check_container_name
    dc up -d --wait
    self_check
    summary
    warn_exposed
    ;;
  rebuild)
    # 映像檔已存在時 up 不會重新建置，git pull 之後容器仍是舊程式碼；要明確重建
    need_docker
    [ -f Dockerfile ] || die "rebuild 只能在專案裡使用（docker/ 資料夾要有 Dockerfile）；部署包請換成新的部署包。"
    ensure_env
    ensure_dirs
    check_container_name
    say "重新建置 $IMAGE（用目前的原始碼）"
    docker build -t "$IMAGE" -f Dockerfile .. || die "建置失敗，請看上面的輸出。"
    dc up -d --wait --force-recreate
    self_check
    summary
    warn_exposed
    ;;
  status)
    need_docker
    dc ps
    api ready || true
    echo
    ;;
  logs)
    need_docker
    dc logs --tail 100
    ;;
  key)
    [ -f .env ] || die "還沒有 .env，請先執行 ./deploy.sh"
    env_get SERVICE_API_KEY
    ;;
  down)
    need_docker
    dc down
    say "已停止並移除容器。資料還在 ./data；再次執行 ./deploy.sh 即可啟動。"
    ;;
  purge)
    need_docker
    custom="$(env_get HOST_VOLUME_DIR)"
    if [ -n "$custom" ]; then
      printf '資料在 .env 指定的 %s，purge 不會刪它（避免誤刪）。這會刪除容器與映像檔 %s。輸入 yes 確認：' "$custom" "$IMAGE"
    else
      printf '這會刪除容器、映像檔 %s 與 ./data（含所有任務與前處理輸出）。輸入 yes 確認：' "$IMAGE"
    fi
    read -r answer
    [ "$answer" = "yes" ] || die "已取消。"
    dc down --remove-orphans || true
    docker rmi "$IMAGE" >/dev/null 2>&1 || true
    if [ -z "$custom" ]; then rm -rf data; say "已清除容器、映像檔與 ./data。"; else say "已清除容器與映像檔；資料保留在 $custom。"; fi
    say ".env 與這個資料夾本身保留；要連同刪除請自己刪掉。"
    ;;
  *)
    die "不認得的指令：$CMD（可用：up、rebuild、status、logs、key、down、purge）"
    ;;
esac

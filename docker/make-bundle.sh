#!/usr/bin/env bash
# 在開發機產生「完整部署包」：映像檔＋compose＋部署腳本，整包複製到目標機器即可部署。
#
#   docker/make-bundle.sh [版本標籤]        例如 docker/make-bundle.sh V2.20.0-dev（預設）
#
# 產出：dist/geovisio-uploader-bundle-<版本>.tar.gz（解開後執行 ./deploy.sh）
# 需要：docker、gzip、tar（Windows 請用 Git Bash）

set -euo pipefail
cd "$(dirname "$0")/.."

VERSION="${1:-V2.20.0-dev}"
IMAGE="geovisio-uploader:${VERSION}"
NAME="geovisio-uploader-bundle-${VERSION}"
OUT="dist/${NAME}"

command -v docker >/dev/null 2>&1 || { echo "錯誤：找不到 docker" >&2; exit 1; }

echo "1/4 建置映像檔 ${IMAGE}"
docker build -q -t "$IMAGE" -f docker/Dockerfile . >/dev/null

echo "2/4 組裝部署包 ${OUT}"
rm -rf "$OUT"
mkdir -p "$OUT/image"
cp docker/docker-compose.yml docker/deploy.sh docker/deploy.ps1 docker/README.md docker/.env.example "$OUT/"
printf '%s\n' "$VERSION" > "$OUT/VERSION"
# 保險：在 Windows 上 checkout 若被轉成 CRLF，Linux 的 bash 與 compose 會壞掉，這裡一律轉回 LF
sed -i 's/\r$//' "$OUT/deploy.sh" "$OUT/docker-compose.yml" "$OUT/VERSION"
chmod +x "$OUT/deploy.sh"

echo "3/4 匯出映像檔（壓縮，需要一兩分鐘）"
docker save "$IMAGE" | gzip -6 > "$OUT/image/geovisio-uploader-${VERSION}.tar.gz"

echo "4/4 打包"
tar -C dist -czf "dist/${NAME}.tar.gz" "$NAME"

echo
echo "完成："
ls -lh "dist/${NAME}.tar.gz" | awk '{print "  " $5 "  " $9}'
echo "複製到目標機器、解開後執行：  tar xzf ${NAME}.tar.gz && cd ${NAME} && ./deploy.sh"
echo "（Windows 目標機器解開後執行 .\\deploy.ps1）"

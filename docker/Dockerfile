# GeoVisio 上傳 API（src/service）映像
#
# 建置（在專案根目錄，建置內容是整個專案）：docker build -f docker/Dockerfile -t geovisio-uploader:V2.20.0-dev .
# 通常不用手動建置：執行 docker/deploy.sh 會自動建置或載入。
# 注意：
#   1. 必須單一 worker：任務管理器在行程內，多 worker 會各有一份、互相看不到。
#   2. .env 不進映像（見 .dockerignore）；機密由 compose 的 env_file 在執行時傳入。
#   3. 裝 exiftool（360 上傳前的中繼資料檢查）與 ffmpeg（360 影片前處理抽幀；映像檔因此增加約 630 MB）。

FROM python:3.10-slim

ENV TZ=Asia/Taipei \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# exiftool：360 上傳前的影像中繼資料檢查與前處理寫入中繼資料需要
# ffmpeg（含 ffprobe）：360 影片前處理抽幀需要
RUN apt-get update \
    && apt-get install -y --no-install-recommends libimage-exiftool-perl ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/*

# 非 root 使用者。Windows 掛載資料夾的寫入權限列為階段 6 人工實測項
RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid app --create-home --shell /usr/sbin/nologin app

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

# config.toml 作為預設；各機器差異以環境變數覆蓋
COPY config.toml ./
COPY src ./src

# 容器內固定值：volume 位置、綁定所有介面（由 compose 只發布到主機的 127.0.0.1）、埠
# HOME：部署包會以主機使用者的 uid 執行容器（user: 見 docker/docker-compose.yml），該 uid 在映像內沒有家目錄，
# 給一個任何 uid 都能寫的位置，避免 exiftool、Python 找不到可寫的 HOME
ENV HOME=/tmp \
    SERVICE_VOLUME_DIR=/volume \
    SERVICE_BIND_HOST=0.0.0.0 \
    SERVICE_PORT=8000 \
    PYTHONPATH=/app

# 工作目錄設為 /volume：程式用相對路徑 `logs/` 寫日誌與處理結果 CSV，這樣它們會落在 volume 的 logs/
# （可寫、持久化，使用者在主機上看得到），而不是唯讀、重建即消失的 /app。
# /volume 在映像內先建好給 app 使用者；執行時由 compose 掛載覆蓋。
RUN mkdir /volume && chown app:app /volume
WORKDIR /volume

EXPOSE 8000
USER app

HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=4).status == 200 else 1)"

# 單一 worker（python -m src.service 以單一 uvicorn 行程執行）
CMD ["python", "-m", "src.service"]

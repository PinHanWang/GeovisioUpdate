"""
GeoVisio 上傳與屬性回填流程主程式入口

支援指令列參數：
- `python -m src.main`                  (依 config.toml / .env 預設模式執行，預設為 upload)
- `python -m src.main --mode backfill`  (針對已上傳至 GeoVisio 的既有照片補寫方位角、Semantics 與 Annotations)
- `python -m src.main --mode upload`    (執行標準上傳與斷點續傳)
"""

import argparse
import asyncio
import logging.config
import sys
from pathlib import Path
from urllib.parse import urlparse

# ========================================
# 動態調整 Python Path（支援直接執行）
# ========================================
# 取得專案根目錄 (GeovisioUpdate)
_current_file = Path(__file__).resolve()
_project_root = _current_file.parent.parent  # src -> GeovisioUpdate

# 如果專案根目錄不在 sys.path 中，加入它
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

# ========================================
# 導入 Pipeline 與配置
# ========================================
from src.upload_pipeline import GeoVisioUploadPipeline
from src.config.logging_config import LOGGING_CONFIG
from src.config.settings import Settings
from src.monitoring.docker_monitor import HawserDockerMonitor

# 設定日誌配置
logging.config.dictConfig(LOGGING_CONFIG)
logger = logging.getLogger(__name__)


def parse_args(argv=None):
    """解析指令列參數"""
    parser = argparse.ArgumentParser(description="GeoVisio 批次影像上傳與屬性回填系統")
    parser.add_argument(
        "--mode",
        choices=["upload", "backfill"],
        default=None,
        help="執行模式：'upload' (標準上傳與續傳) 或 'backfill' (已上傳照片屬性回填)",
    )
    parser.add_argument(
        "--adapter",
        default=None,
        choices=["tms_csv", "standard"], default=None, help="資料來源轉接器名稱 (預設: tms_csv)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="回填模式 dry-run 預覽（不對 API 送出任何修改請求，僅計算並輸出預計變更統計）",
    )
    return parser.parse_args(argv)


async def main(argv=None):
    """主程式入口"""
    args = parse_args(argv)
    if args.mode:
        Settings.PIPELINE_MODE = args.mode
    if args.adapter:
        Settings.INPUT_ADAPTER = args.adapter
    if args.dry_run:
        Settings.BACKFILL_DRY_RUN = True

    if Settings.BACKFILL_DRY_RUN and Settings.PIPELINE_MODE.lower() != "backfill":
        error_msg = f"錯誤: --dry-run 僅支援回填模式 (backfill)，目前執行模式為 '{Settings.PIPELINE_MODE}'"
        logger.error(error_msg)
        print(error_msg, file=sys.stderr)
        sys.exit(1)

    if Settings.BACKFILL_DRY_RUN:
        parsed_db = urlparse(Settings.DATABASE_URL) if Settings.DATABASE_URL else None
        db_target = f"{parsed_db.hostname}:{parsed_db.port or 5432}" if parsed_db and parsed_db.hostname else "未設定"
        logger.info("[DRY-RUN] 不會對 API 寫入任何資料 (目標 API: %s, 資料庫: %s)", Settings.TMS_GEOVISIO_URL, db_target)

    pipeline = GeoVisioUploadPipeline(mode=args.mode, adapter_name=args.adapter)
    monitor = HawserDockerMonitor()
    
    # 使用 Settings 讀取監控間隔
    monitor_task = asyncio.create_task(monitor.start(interval=Settings.MONITOR_INTERVAL))
    
    try:
        logger.info("GeoVisio 流程開始 (模式=%s)，背景監控已啟動...", pipeline.pipeline_mode)
        await pipeline.run()
        
    except KeyboardInterrupt:
        logger.warning("程式被使用者中斷")
    except Exception as e:
        logger.error("程式執行失敗: %s", str(e), exc_info=True)
        sys.exit(1)
    finally:
        logger.info("正在關閉服務與監控任務...")
        monitor.stop()
        
        try:
            await asyncio.wait_for(monitor_task, timeout=5.0)
        except asyncio.TimeoutError:
            monitor_task.cancel()
            
        await pipeline.cleanup()
        logger.info("所有流程已結束。")


if __name__ == "__main__":
    asyncio.run(main())

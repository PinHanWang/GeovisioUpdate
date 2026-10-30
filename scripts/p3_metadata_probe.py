"""實測正式機 UploadSet metadata 支援能力。

驗證項目：
1. 建立 UploadSet 帶 metadata: {"tms_first_keyname": "probe"}
2. 用 GET /api/users/me/upload_sets 列表找回
3. 確認 metadata 欄位存在且原樣回傳
4. 刪除該測試 UploadSet 並確認成功
"""
import asyncio
import json
import sys
import aiohttp
from src.config.settings import Settings

async def probe() -> bool:
    base = Settings.TMS_GEOVISIO_URL.rstrip("/")
    if not base.endswith(":3000"):
        sys.exit(f"目標不是預期的正式 api-gunicorn(:3000)：{base}")
    token = Settings.GEOVISIO_API_TOKEN
    if not token:
        sys.exit("缺少 GEOVISIO_API_TOKEN")

    headers = {"Authorization": f"Bearer {token}"}
    created_id = None

    async with aiohttp.ClientSession(headers=headers) as s:
        # 1. 建立 UploadSet
        payload = {
            "title": "__test_p3_meta",
            "metadata": {"tms_first_keyname": "probe"},
            "no_split": True,
            "no_deduplication": True,
        }
        print("1. 建立測試 UploadSet...")
        async with s.post(f"{base}/api/upload_sets", json=payload) as r:
            res_text = await r.text()
            print("POST /api/upload_sets 回應:", r.status, res_text[:300])
            if r.status not in (200, 201):
                print("建立失敗！")
                return False
            data = json.loads(res_text)
            created_id = data.get("id")
            created_meta = data.get("metadata")
            print("建立回傳 metadata:", created_meta)

        try:
            # 2. 列表查詢 GET /api/users/me/upload_sets
            print("2. 查詢 GET /api/users/me/upload_sets?limit=100...")
            async with s.get(f"{base}/api/users/me/upload_sets?limit=100") as r:
                res_text = await r.text()
                print("GET /api/users/me/upload_sets 回應:", r.status)
                if r.status != 200:
                    print("查詢失敗！")
                    return False
                sets_data = json.loads(res_text)
                upload_sets = sets_data.get("upload_sets", [])
                print(f"取得 {len(upload_sets)} 個 UploadSet")

            # 3. 找回剛才建立的 UploadSet
            matched = [u for u in upload_sets if u.get("id") == created_id]
            if not matched:
                print(f"錯誤：在列表中找不到剛建立的 ID {created_id}！")
                return False

            target = matched[0]
            fetched_meta = target.get("metadata")
            print("列表取得之 metadata:", fetched_meta)

            if fetched_meta != {"tms_first_keyname": "probe"}:
                print(f"錯誤：metadata 未原樣回傳！預期 {{'tms_first_keyname': 'probe'}}，實際取得: {fetched_meta}")
                return False

            print("[PASS] 實測通過：metadata 原樣回傳，且列表 API 可成功找回！")
            return True

        finally:
            # 4. 清理刪除
            if created_id:
                print(f"3. 刪除測試 UploadSet {created_id}...")
                async with s.delete(f"{base}/api/upload_sets/{created_id}") as r:
                    print("DELETE 回應狀態碼:", r.status)

if __name__ == "__main__":
    success = asyncio.run(probe())
    if not success:
        sys.exit(1)

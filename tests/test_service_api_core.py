"""API 核心：認證、錯誤格式、啟動檢查、系統端點（A）與任務端點（E）。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.config.settings import Settings
from src.service.api import create_app
from src.service.errors import VOLUME_NOT_MOUNTED, ServiceError
from src.service.jobs.models import JOB_TYPES
from src.service.jobs.store import JobStore
from src.service.service_config import ServiceConfig
from src.service.volume import VolumeLayout

KEY = "test-key-123"
HEADERS = {"X-API-Key": KEY}
PREFIX = "/api/v1"


async def _ok(job, sink):
    sink.event("sequence_started", sequence_id="s1", index=1, total=1)
    sink.event("sequence_finished", sequence_id="s1", ok=True)
    return {"done": True}


async def _fail(job, sink):
    raise ServiceError("GUARD_REJECTED", "測試用護欄拒絕", http_status=422)


def _fake_executors() -> dict:
    return {t: _ok for t in JOB_TYPES}


async def _fake_probe(config):
    return {"geovisio": {"reachable": True, "status": 200}, "auth": {"checked": False}, "database": {"checked": False}}


class ApiCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config = ServiceConfig(volume_dir=self.root, api_key=KEY, host_volume_label="F:\\vol")

    def tearDown(self):
        self._tmp.cleanup()

    def client(self, executors=None, **kwargs) -> TestClient:
        app = create_app(
            self.config, check_mount=False,
            executors=executors if executors is not None else _fake_executors(),
            probe=_fake_probe, **kwargs,
        )
        return TestClient(app)

    @staticmethod
    def submit(client: TestClient, job_type: str, params: dict | None = None, key: str | None = None):
        """在應用的事件迴圈內提交任務（尚無提交用的 HTTP 端點時使用）。"""
        manager = client.app.state.service.manager
        return client.portal.call(lambda: manager.submit(job_type, params or {}, {"input": "x"}, idempotency_key=key))

    @staticmethod
    def wait_for(client: TestClient, job_id: str, status: str, timeout: float = 5.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            body = client.get(f"{PREFIX}/jobs/{job_id}", headers=HEADERS).json()
            if body["status"] == status:
                return body
            time.sleep(0.02)
        raise AssertionError(f"任務 {job_id} 沒有在 {timeout} 秒內變成 {status}: {body}")


class TestAuthAndErrors(ApiCase):
    def test_health_is_public_and_everything_else_needs_the_key(self):
        with self.client() as client:
            self.assertEqual(client.get(f"{PREFIX}/health").json(), {"status": "ok"})
            for path in ("/ready", "/config", "/mounts", "/geovisio/status", "/jobs"):
                with self.subTest(path=path):
                    response = client.get(PREFIX + path)
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(response.json()["code"], "UNAUTHORIZED")
                    wrong = client.get(PREFIX + path, headers={"X-API-Key": "nope"})
                    self.assertEqual(wrong.status_code, 401)
                    self.assertNotEqual(client.get(PREFIX + path, headers=HEADERS).status_code, 401)

    def test_error_format_is_code_message_details(self):
        with self.client() as client:
            body = client.get(f"{PREFIX}/jobs/job_20260101T000000Z_00000000", headers=HEADERS).json()
            self.assertEqual(set(body), {"code", "message", "details"})
            self.assertEqual(body["code"], "JOB_NOT_FOUND")
            unknown_route = client.get(f"{PREFIX}/nope", headers=HEADERS)
            self.assertEqual((unknown_route.status_code, unknown_route.json()["code"]), (404, "NOT_FOUND"))

    def test_validation_errors_do_not_echo_the_input(self):
        with self.client() as client:
            response = client.get(f"{PREFIX}/jobs?limit=abc-secret-value", headers=HEADERS)
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()["code"], "VALIDATION_ERROR")
            self.assertNotIn("abc-secret-value", response.text)

    def test_docs_and_openapi_are_open_and_declare_the_key_scheme(self):
        with self.client() as client:
            self.assertEqual(client.get("/docs").status_code, 200)
            spec = client.get("/openapi.json").json()
        self.assertIn("APIKeyHeader", spec["components"]["securitySchemes"])
        self.assertEqual(spec["components"]["securitySchemes"]["APIKeyHeader"]["name"], "X-API-Key")
        self.assertIn(f"{PREFIX}/jobs", spec["paths"])
        self.assertNotIn("security", spec["paths"][f"{PREFIX}/health"]["get"])


class TestStartupChecks(ApiCase):
    def test_refuses_to_start_without_api_key(self):
        app = create_app(ServiceConfig(volume_dir=self.root, api_key=""), check_mount=False, executors={})
        with self.assertRaisesRegex(RuntimeError, "SERVICE_API_KEY"):
            with TestClient(app):
                pass

    def test_refuses_to_start_when_volume_is_not_a_mount_point(self):
        app = create_app(self.config, check_mount=True, executors={})
        with self.assertRaises(ServiceError) as ctx:
            with TestClient(app):
                pass
        self.assertEqual(ctx.exception.code, VOLUME_NOT_MOUNTED)

    def test_default_executors_cover_all_nine_job_types(self):
        app = create_app(self.config, check_mount=False, probe=_fake_probe)  # 不注入 executors：用真實的
        with TestClient(app) as client:
            self.assertEqual(set(client.app.state.service.manager._executors), set(JOB_TYPES))

    def test_startup_creates_writable_dirs_and_marks_leftover_jobs_interrupted(self):
        volume = VolumeLayout(self.root)
        volume.ensure_structure()
        store = JobStore(volume)
        from src.service.jobs.models import Job, JobStatus
        from src.service.jobs.store import new_job_id

        leftover = store.create(Job(id=new_job_id(), type="tms_upload", params={}, status=JobStatus.RUNNING))
        store.save(leftover)
        with self.client() as client:
            for directory in volume.writable_dirs:
                self.assertTrue(directory.is_dir())
            body = client.get(f"{PREFIX}/jobs/{leftover.id}", headers=HEADERS).json()
        self.assertEqual(body["status"], "interrupted")


class TestSystemEndpoints(ApiCase):
    def test_ready_ok_and_not_ready(self):
        with self.client() as client, patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:3000"), \
             patch("src.service.api.routers.system.shutil.which", return_value="/usr/bin/exiftool"):
            response = client.get(f"{PREFIX}/ready", headers=HEADERS)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["ready"])
        with self.client() as client, patch("src.service.api.routers.system.shutil.which", return_value=None), \
             patch("src.service.api.routers.system.Path.is_file", return_value=False):
            response = client.get(f"{PREFIX}/ready", headers=HEADERS)
            self.assertEqual(response.status_code, 503)
            self.assertFalse(response.json()["checks"]["exiftool"]["ok"])

    def test_config_masks_every_secret(self):
        secrets = {
            "GEOVISIO_API_TOKEN": "SECRET-TOKEN-AAA",
            "DISCORD_BOT_TOKEN": "SECRET-DISCORD-BBB",
            "DATABASE_URL": "postgresql://dbuser:SECRET-DBPASS-CCC@db:5446/geovisio",
            "TMS_GEOVISIO_URL": "http://apiuser:SECRET-URLPASS-DDD@192.168.61.1:3000",
        }
        patches = [patch.object(Settings, k, v) for k, v in secrets.items()]
        for p in patches:
            p.start()
        try:
            with self.client() as client:
                response = client.get(f"{PREFIX}/config", headers=HEADERS)
        finally:
            for p in patches:
                p.stop()
        text = response.text
        for secret in ("SECRET-TOKEN-AAA", "SECRET-DISCORD-BBB", "SECRET-DBPASS-CCC", "SECRET-URLPASS-DDD", KEY):
            self.assertNotIn(secret, text)
        body = response.json()
        self.assertEqual(body["app"]["environment"]["api_token"], "***")
        self.assertIn("192.168.61.1:3000", body["app"]["environment"]["geovisio_url"])
        self.assertNotIn("api_key", body["service"])

    def test_config_shows_guard_state(self):
        with self.client() as client:
            guards = client.get(f"{PREFIX}/config", headers=HEADERS).json()["guards"]
        self.assertEqual(guards["allowed_ports"], [3000])
        self.assertEqual(guards["hard_max_concurrent"], 2)
        self.assertTrue(guards["pano_state_dir_fixed_by_service"])
        self.assertTrue(guards["pano_state_dir"].endswith("pano"))
        self.assertGreaterEqual(len(guards["protected_collection_ids"]), 2)

    def test_mounts(self):
        with self.client() as client:
            body = client.get(f"{PREFIX}/mounts", headers=HEADERS).json()
        self.assertEqual(body["host_label"], "F:\\vol")
        paths = {e["path"]: e for e in body["structure"]}
        self.assertTrue(paths["state/jobs"]["exists"])
        self.assertFalse(paths["input/tms"]["exists"])

    def test_geovisio_status_uses_the_probe(self):
        with self.client() as client:
            body = client.get(f"{PREFIX}/geovisio/status", headers=HEADERS).json()
        self.assertTrue(body["geovisio"]["reachable"])

    def test_config_masking_helpers(self):
        from src.service.api.routers.system import mask_config, mask_url

        self.assertEqual(mask_url("http://u:p@h:3000/x"), "http://***:***@h:3000/x")
        self.assertEqual(mask_url("http://h:3000"), "http://h:3000")
        self.assertEqual(mask_url(None), None)
        self.assertEqual(mask_config({"api_token": "x", "nested": [{"discord_bot_token": ""}]}),
                         {"api_token": "***", "nested": [{"discord_bot_token": ""}]})


class TestJobEndpoints(ApiCase):
    def test_get_events_logs_and_progress(self):
        with self.client() as client:
            job = self.submit(client, "standard_upload", {"dry_run": True})
            body = self.wait_for(client, job.id, "succeeded")
            self.assertEqual(body["result"], {"done": True})
            self.assertEqual(body["progress"]["done_sequences"], 1)
            self.assertNotIn("idempotency_key", body)
            events = client.get(f"{PREFIX}/jobs/{job.id}/events", headers=HEADERS).json()
            self.assertEqual([e["kind"] for e in events["events"]], ["sequence_started", "sequence_finished"])
            after = client.get(f"{PREFIX}/jobs/{job.id}/events?after=1", headers=HEADERS).json()
            self.assertEqual([e["seq"] for e in after["events"]], [2])
            logs = client.get(f"{PREFIX}/jobs/{job.id}/logs?tail=5", headers=HEADERS)
            self.assertEqual(logs.status_code, 200)
            self.assertTrue(logs.headers["content-type"].startswith("text/plain"))

    def test_list_filters_and_cursor_pagination(self):
        with self.client() as client:
            ids = [self.submit(client, "standard_upload").id for _ in range(3)]
            ids.append(self.submit(client, "pano_verify").id)
            for job_id in ids:
                self.wait_for(client, job_id, "succeeded")
            page1 = client.get(f"{PREFIX}/jobs?limit=2", headers=HEADERS).json()
            self.assertEqual(len(page1["items"]), 2)
            self.assertIsNotNone(page1["next_cursor"])
            page2 = client.get(f"{PREFIX}/jobs?limit=2&cursor={page1['next_cursor']}", headers=HEADERS).json()
            self.assertEqual(len(page2["items"]), 2)
            self.assertIsNone(page2["next_cursor"])
            seen = [j["id"] for j in page1["items"] + page2["items"]]
            self.assertEqual(sorted(seen), sorted(ids))
            only_verify = client.get(f"{PREFIX}/jobs?type=pano_verify", headers=HEADERS).json()
            self.assertEqual([j["id"] for j in only_verify["items"]], [ids[3]])
            self.assertEqual(client.get(f"{PREFIX}/jobs?type=nope", headers=HEADERS).status_code, 422)
            self.assertEqual(client.get(f"{PREFIX}/jobs?cursor=job_x", headers=HEADERS).status_code, 422)
            self.assertEqual(client.get(f"{PREFIX}/jobs?status=failed", headers=HEADERS).json()["items"], [])

    def test_failed_job_carries_the_error_code(self):
        with self.client(executors={**_fake_executors(), "pano_upload": _fail}) as client:
            job = self.submit(client, "pano_upload", {"dry_run": False})
            body = self.wait_for(client, job.id, "failed")
        self.assertEqual(body["error"]["code"], "GUARD_REJECTED")

    def test_artifacts_list_and_download_and_traversal_is_rejected(self):
        with self.client() as client:
            job = self.submit(client, "standard_upload")
            self.wait_for(client, job.id, "succeeded")
            store = client.app.state.service.store
            (store.artifacts_dir(job.id) / "failures.csv").write_bytes(b"a,b\n1,2\n")
            listed = client.get(f"{PREFIX}/jobs/{job.id}/artifacts", headers=HEADERS).json()
            self.assertEqual(listed, [{"name": "failures.csv", "size": 8}])
            download = client.get(f"{PREFIX}/jobs/{job.id}/artifacts/failures.csv", headers=HEADERS)
            self.assertEqual((download.status_code, download.text), (200, "a,b\n1,2\n"))
            # 純 ".." 會被 HTTP 客戶端先規整掉，到不了服務端；這裡只放真正會送達的寫法
            for bad in ("%2e%2e", "..%5Cjob.json", "missing.csv", "..%2Fjob.json", "job.json"):
                with self.subTest(name=bad):
                    self.assertEqual(
                        client.get(f"{PREFIX}/jobs/{job.id}/artifacts/{bad}", headers=HEADERS).status_code, 404
                    )

    def test_unknown_job_never_creates_a_folder(self):
        with self.client() as client:
            fake_id = "job_20260101T000000Z_deadbeef"
            for suffix in ("", "/events", "/logs", "/artifacts"):
                self.assertEqual(client.get(f"{PREFIX}/jobs/{fake_id}{suffix}", headers=HEADERS).status_code, 404)
            self.assertFalse((self.root / "state" / "jobs" / fake_id).exists())

    def test_cancel_running_and_conflict_on_finished(self):
        import asyncio

        async def slow(job, sink):
            await asyncio.sleep(30)

        with self.client(executors={**_fake_executors(), "tms_upload": slow}) as client:
            running = self.submit(client, "tms_upload", {"dry_run": False})
            self.wait_for(client, running.id, "running")
            self.assertEqual(client.post(f"{PREFIX}/jobs/{running.id}/cancel", headers=HEADERS).status_code, 200)
            self.assertEqual(self.wait_for(client, running.id, "cancelled")["error"]["code"], "CANCELLED")
            conflict = client.post(f"{PREFIX}/jobs/{running.id}/cancel", headers=HEADERS)
            self.assertEqual((conflict.status_code, conflict.json()["code"]), (409, "JOB_STATE_CONFLICT"))

    def test_resume_returns_202_with_a_new_job_and_honours_idempotency_key(self):
        import asyncio

        async def slow(job, sink):
            await asyncio.sleep(30)

        with self.client(executors={**_fake_executors(), "tms_upload": slow, "standard_upload": _ok}) as client:
            old = self.submit(client, "tms_upload", {"dry_run": False})
            self.wait_for(client, old.id, "running")
            client.post(f"{PREFIX}/jobs/{old.id}/cancel", headers=HEADERS)
            self.wait_for(client, old.id, "cancelled")
            first = client.post(f"{PREFIX}/jobs/{old.id}/resume", headers={**HEADERS, "Idempotency-Key": "k1"})
            again = client.post(f"{PREFIX}/jobs/{old.id}/resume", headers={**HEADERS, "Idempotency-Key": "k1"})
            self.assertEqual(first.status_code, 202)
            self.assertEqual(first.json()["job_id"], again.json()["job_id"])
            self.assertNotEqual(first.json()["job_id"], old.id)
            self.assertTrue(first.json()["status_url"].endswith(first.json()["job_id"]))
            new = client.get(f"{PREFIX}/jobs/{first.json()['job_id']}", headers=HEADERS).json()
            self.assertEqual(new["resumed_from"], old.id)
            client.post(f"{PREFIX}/jobs/{new['id']}/cancel", headers=HEADERS)
            done = self.submit(client, "standard_upload")
            self.wait_for(client, done.id, "succeeded")
            self.assertEqual(client.post(f"{PREFIX}/jobs/{done.id}/resume", headers=HEADERS).status_code, 409)


if __name__ == "__main__":
    unittest.main()

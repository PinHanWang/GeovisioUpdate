"""360 前處理的 API 端點：請求驗證、安全檢查、閘門、看圖與端對端流程（假 CLI，不讀真實影片）。"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.service.api import create_app
from src.service.jobs.models import JOB_TYPES
from src.service.jobs.prepare_executor import make_prepare_executor
from src.service.jobs.store import JobStore
from src.service.service_config import ServiceConfig
from src.service.volume import KINDS, VolumeLayout
from test_service_api_endpoints import HEADERS, KEY, P, EndpointCase
from test_service_prepare_executor import FAKE_PREPARE

BODY = {
    "project": "專案A",
    "insv": ["a.insv", "b.insv"],
    "mp4": "x.mp4",
    "sequence_id": "pano_projA",
    "sequence_title": "全景影像巡檢",
}


class PrepareApiCase(EndpointCase):
    """在 EndpointCase 的基礎上加一個影片專案，並讓 `pano_prepare` 用真的執行函式（搭配假 CLI），其餘任務只記錄參數。"""

    min_free_gib = 0.0
    host_label = ""

    def setUp(self):
        super().setUp()
        project = self.root / "video" / "專案A"
        project.mkdir(parents=True)
        for name in ("a.insv", "b.insv", "x.mp4", "t.gpx"):
            (project / name).write_bytes(b"data")
        script = self.root / "fake_prepare.py"
        script.write_text(FAKE_PREPARE, encoding="utf-8")
        volume = VolumeLayout(self.root)
        volume.ensure_structure()
        real = make_prepare_executor(
            volume, JobStore(volume), [sys.executable, str(script)], min_free_gib=self.min_free_gib, poll_seconds=0.05
        )

        async def capture(job, sink):
            self.seen.append({"type": job.type, "params": dict(job.params), "resolved": dict(job.resolved)})
            return {}

        self.config = ServiceConfig(
            volume_dir=self.root, api_key=KEY, stable_seconds=0.0,
            prepare_min_free_gib=self.min_free_gib, host_volume_label=self.host_label,
        )
        self.app = create_app(self.config, check_mount=False, executors={**{t: capture for t in JOB_TYPES}, "pano_prepare": real})
        which = patch("src.service.prepare.shutil.which", return_value="/usr/bin/tool")
        which.start()
        self.addCleanup(which.stop)

    def real_body(self, **overrides) -> dict:
        return {**BODY, "dry_run": False, **overrides}

    def start(self, client: TestClient, **overrides):
        return client.post(f"{P}/pano/prepare", json=self.real_body(**overrides), headers=HEADERS)

    def run_to_gate(self, client: TestClient) -> str:
        response = self.start(client)
        self.assertEqual(response.status_code, 202, response.text)
        job_id = response.json()["job_id"]
        body = self.finish(client, job_id)
        self.assertEqual(body["status"], "succeeded", body)
        self.assertEqual(body["result"]["outcome"], "awaiting_direction_confirmation")
        return job_id

    def continue_(self, client: TestClient, job_id: str, confirmed=True):
        return client.post(f"{P}/pano/prepare/{job_id}/continue", json={"direction_confirmed": confirmed}, headers=HEADERS)


class TestAuthAndValidation(PrepareApiCase):
    def test_every_prepare_endpoint_requires_the_key(self):
        with TestClient(self.app) as client:
            for method, path, body in (
                ("post", "/pano/prepare", BODY),
                ("post", "/pano/prepare/job_x/continue", {"direction_confirmed": True}),
                ("get", "/pano/prepare/專案A/direction-check", None),
                ("get", "/pano/prepare/專案A/direction-check/pair1_a_front.jpg", None),
            ):
                with self.subTest(path=path):
                    response = client.request(method, P + path, json=body)
                    self.assertEqual((response.status_code, response.json()["code"]), (401, "UNAUTHORIZED"))
            self.assertEqual(self.seen, [])

    def test_default_is_a_dry_run_and_resolved_shows_what_will_be_used(self):
        with TestClient(self.app) as client:
            response = client.post(f"{P}/pano/prepare", json=BODY, headers=HEADERS)
        self.assertEqual(response.status_code, 202, response.text)
        body = response.json()
        self.assertTrue(body["dry_run"])
        self.assertEqual(body["type"], "pano_prepare")
        resolved = body["resolved"]
        self.assertEqual((resolved["kind"], resolved["project"], resolved["mp4"]), ("video", "專案A", "x.mp4"))
        self.assertEqual(resolved["insv"], ["a.insv", "b.insv"])
        self.assertTrue(resolved["output_dir"].endswith("專案A"))
        self.assertIsNone(resolved["host_output_dir"])

    def test_dry_run_reports_the_plan_and_writes_nothing(self):
        with TestClient(self.app) as client:
            job_id = client.post(f"{P}/pano/prepare", json=BODY, headers=HEADERS).json()["job_id"]
            job = self.finish(client, job_id)
        self.assertEqual(job["status"], "succeeded", job)
        self.assertEqual(job["result"]["outcome"], "dry_run")
        self.assertEqual(len(job["result"]["steps"]), 4)  # 預覽到方向確認為止
        self.assertFalse((self.root / "output" / "prepare" / "專案A").exists())

    def test_request_models_reject_unknown_fields_so_no_guard_can_be_loosened(self):
        with TestClient(self.app) as client:
            for field in ("direction_confirmed", "out", "force", "state_dir", "seq_start", "mandatory_frames_file"):
                with self.subTest(field=field):
                    response = client.post(f"{P}/pano/prepare", json={**BODY, field: "x"}, headers=HEADERS)
                    self.assertEqual((response.status_code, response.json()["code"]), (422, "VALIDATION_ERROR"))
            response = client.post(f"{P}/pano/prepare/job_x/continue", json={"direction_confirmed": True, "dry_run": False}, headers=HEADERS)
            self.assertEqual(response.status_code, 422)
            self.assertEqual(self.seen, [])

    def test_field_validation(self):
        bad = (
            {"project": "../x"}, {"project": ""}, {"project": "a b"}, {"insv": []}, {"insv": ["a.insv"] * 9},
            {"sequence_id": "有中文"}, {"sequence_id": ""}, {"sequence_title": ""}, {"sequence_title": "x" * 201},
            {"interval_sec": 0}, {"interval_sec": 61}, {"min_move_m": -1},
            {"expected_duration_sec": 0}, {"expected_duration_sec": -5}, {"expected_duration_sec": 86401},
            {"duration_tolerance_sec": 0}, {"duration_tolerance_sec": 3601},
            {"expected_timecode": "8:2:36"}, {"expected_timecode": "--no-timecode-check"}, {"expected_timecode": ""},
        )
        with TestClient(self.app) as client:
            for overrides in bad:
                with self.subTest(overrides=overrides):
                    response = client.post(f"{P}/pano/prepare", json={**BODY, **overrides}, headers=HEADERS)
                    self.assertEqual(response.status_code, 422)

    def test_video_check_values_are_optional_and_reach_the_job_when_given(self):
        given = {"expected_duration_sec": 3621.7, "duration_tolerance_sec": 5, "expected_timecode": "08:02:36:29"}
        with TestClient(self.app) as client:
            plain = client.post(f"{P}/pano/prepare", json=BODY, headers=HEADERS)
            self.assertEqual(plain.status_code, 202, plain.text)
            detail = client.get(f"{P}/jobs/{plain.json()['job_id']}", headers=HEADERS).json()
            self.assertTrue(all(detail["params"].get(key) is None for key in given))
            response = client.post(f"{P}/pano/prepare", json={**BODY, **given}, headers={**HEADERS, "Idempotency-Key": "k-given"})
            self.assertEqual(response.status_code, 202, response.text)
            detail = client.get(f"{P}/jobs/{response.json()['job_id']}", headers=HEADERS).json()
            self.assertEqual({key: detail["params"][key] for key in given}, given)

    def test_missing_project_and_files_are_404_with_what_is_available(self):
        with TestClient(self.app) as client:
            response = client.post(f"{P}/pano/prepare", json={**BODY, "project": "不存在"}, headers=HEADERS)
            self.assertEqual((response.status_code, response.json()["code"]), (404, "BATCH_NOT_FOUND"))
            self.assertEqual(response.json()["details"]["available"], ["專案A"])
            response = client.post(f"{P}/pano/prepare", json={**BODY, "mp4": "none.mp4"}, headers=HEADERS)
            self.assertEqual(response.json()["details"]["available"], ["x.mp4"])

    def test_file_names_only_and_extensions_are_checked(self):
        with TestClient(self.app) as client:
            for field, value, status, code in (
                ("mp4", "../x.mp4", 422, "VALIDATION_ERROR"), ("mp4", "sub/x.mp4", 422, "VALIDATION_ERROR"),
                ("mp4", "a.insv", 422, "WRONG_FILE_TYPE"), ("gpx", "x.mp4", 422, "WRONG_FILE_TYPE"),
            ):
                with self.subTest(field=field, value=value):
                    response = client.post(f"{P}/pano/prepare", json={**BODY, field: value}, headers=HEADERS)
                    self.assertEqual((response.status_code, response.json()["code"]), (status, code))

    def test_no_video_folder_at_all_explains_the_removable_drive_limit(self):
        shutil.rmtree(self.root / "video" / "專案A")
        with TestClient(self.app) as client:
            response = client.post(f"{P}/pano/prepare", json=BODY, headers=HEADERS)
        self.assertEqual(response.status_code, 404)
        self.assertIn("抽取式磁碟", response.json()["message"])


class TestHostLabel(PrepareApiCase):
    host_label = "F:\\geovisio_volume"

    def test_resolved_shows_the_path_on_the_host(self):
        with TestClient(self.app) as client:
            resolved = client.post(f"{P}/pano/prepare", json=BODY, headers=HEADERS).json()["resolved"]
        self.assertEqual(resolved["host_output_dir"], "F:\\geovisio_volume\\output\\prepare\\專案A")


class TestSafetyChecks(PrepareApiCase):
    def test_frozen_project_cannot_be_started_again(self):
        out = self.root / "output" / "prepare" / "專案A"
        out.mkdir(parents=True)
        (out / "SHA256SUMS.txt").write_text("x", encoding="utf-8")
        with TestClient(self.app) as client:
            response = self.start(client)
            self.assertEqual((response.status_code, response.json()["code"]), (409, "PREPARE_OUTPUT_FROZEN"))
            self.assertEqual(self.seen, [])
            self.assertEqual(client.post(f"{P}/pano/prepare", json=BODY, headers=HEADERS).status_code, 202)  # 預演仍可看狀態

    def test_changed_input_under_the_same_project_name_is_refused(self):
        with TestClient(self.app) as client:
            self.run_to_gate(client)
            (self.root / "video" / "專案A" / "x.mp4").write_bytes(b"a different, longer video")
            response = self.start(client)
        self.assertEqual((response.status_code, response.json()["code"]), (409, "PREPARE_PARAMS_MISMATCH"))

    def test_missing_tools_are_503_for_a_real_start_only(self):
        with patch("src.service.prepare.shutil.which", return_value=None), TestClient(self.app) as client:
            response = self.start(client)
            self.assertEqual((response.status_code, response.json()["code"]), (503, "PREPARE_TOOLS_MISSING"))
            self.assertEqual(response.json()["details"]["missing"], ["ffmpeg", "ffprobe", "exiftool"])
            self.assertEqual(client.post(f"{P}/pano/prepare", json=BODY, headers=HEADERS).status_code, 202)

    def test_a_second_real_start_for_the_same_project_is_refused_while_one_is_active(self):
        async def slow(job, sink):
            import asyncio
            await asyncio.sleep(0.4)
            return {"outcome": "awaiting_direction_confirmation"}

        app = create_app(self.config, check_mount=False, executors={**{t: slow for t in JOB_TYPES}})
        with patch("src.service.prepare.shutil.which", return_value="/usr/bin/tool"), TestClient(app) as client:
            first = self.start(client)
            self.assertEqual(first.status_code, 202)
            second = self.start(client)
            self.assertEqual((second.status_code, second.json()["code"]), (409, "JOB_STATE_CONFLICT"))
            self.assertEqual(second.json()["details"]["job_id"], first.json()["job_id"])

    def test_idempotent_replay_returns_the_same_job(self):
        with TestClient(self.app) as client:
            keyed = {**HEADERS, "Idempotency-Key": "k-1"}
            a = client.post(f"{P}/pano/prepare", json=BODY, headers=keyed)
            b = client.post(f"{P}/pano/prepare", json=BODY, headers=keyed)
            c = client.post(f"{P}/pano/prepare", json={**BODY, "sequence_title": "不同的標題"}, headers=keyed)
        self.assertEqual(a.json()["job_id"], b.json()["job_id"])
        self.assertEqual((c.status_code, c.json()["code"]), (409, "IDEMPOTENCY_CONFLICT"))


class TestDiskSpace(PrepareApiCase):
    min_free_gib = 10 ** 9

    def test_insufficient_space_is_507_and_creates_no_job(self):
        with TestClient(self.app) as client:
            response = self.start(client)
            self.assertEqual((response.status_code, response.json()["code"]), (507, "INSUFFICIENT_DISK_SPACE"))
            self.assertEqual(client.get(f"{P}/jobs", headers=HEADERS).json()["items"], [])
            dry = client.post(f"{P}/pano/prepare", json=BODY, headers=HEADERS)
            self.assertEqual(dry.status_code, 202)  # 預演只回報，不擋


class TestGateAndContinue(PrepareApiCase):
    def test_full_flow_start_look_confirm_freeze_then_upload_from_the_same_name(self):
        with TestClient(self.app) as client:
            gate_job = self.run_to_gate(client)

            # 看圖：先列出，再取單張
            listed = client.get(f"{P}/pano/prepare/專案A/direction-check", headers=HEADERS)
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual(listed.json()["count"], 1)
            self.assertEqual(listed.json()["items"][0]["name"], "pair1_a_front.jpg")
            image = client.get(f"{P}/pano/prepare/專案A/direction-check/pair1_a_front.jpg", headers=HEADERS)
            self.assertEqual((image.status_code, image.headers["content-type"], image.content), (200, "image/jpeg", b"\xff\xd8"))
            self.assertEqual(image.headers["cache-control"], "no-store")

            # 確認方向：建立新任務，記錄是接續哪個任務
            response = self.continue_(client, gate_job)
            self.assertEqual(response.status_code, 202, response.text)
            new_id = response.json()["job_id"]
            self.assertNotEqual(new_id, gate_job)
            done = self.finish(client, new_id)
            self.assertEqual(done["status"], "succeeded", done)
            self.assertEqual((done["result"]["outcome"], done["result"]["frozen"]), ("ok", True))
            self.assertEqual(done["resumed_from"], gate_job)
            self.assertTrue(done["params"]["direction_confirmed"])

            # 凍結之後：不能再開始、不能再確認
            self.assertEqual(self.start(client).json()["code"], "PREPARE_OUTPUT_FROZEN")
            self.assertEqual(self.continue_(client, gate_job).json()["code"], "PREPARE_OUTPUT_FROZEN")

            # 同一個專案名稱現在可以當 pano 批次：列出、解析
            listed = client.get(f"{P}/batches", params={"kind": "pano"}, headers=HEADERS).json()
            self.assertIn("專案A", str(listed))
            upload = client.post(f"{P}/pano/uploads", json={"batch": "專案A"}, headers=HEADERS)
            self.assertEqual(upload.status_code, 202, upload.text)
            resolved = upload.json()["resolved"]
            self.assertTrue(resolved["input"].replace("\\", "/").endswith("output/prepare/專案A/pano_out"), resolved)
            self.assertEqual(resolved["input"], resolved["images"])

    def test_the_initial_request_never_carries_a_confirmation(self):
        with TestClient(self.app) as client:
            job_id = self.start(client).json()["job_id"]
            job = self.finish(client, job_id)
        self.assertFalse(job["params"]["direction_confirmed"])
        self.assertEqual(job["result"]["outcome"], "awaiting_direction_confirmation")

    def test_confirmation_must_be_an_explicit_true(self):
        with TestClient(self.app) as client:
            gate_job = self.run_to_gate(client)
            response = self.continue_(client, gate_job, confirmed=False)
            self.assertEqual((response.status_code, response.json()["code"]), (422, "GUARD_REJECTED"))
            self.assertEqual(response.json()["details"]["guard"], "direction_confirmed")
            self.assertEqual(
                client.post(f"{P}/pano/prepare/{gate_job}/continue", json={}, headers=HEADERS).status_code, 422
            )
            # 沒有確認就沒有新任務
            self.assertEqual(len([j for j in client.get(f"{P}/jobs", headers=HEADERS).json()["items"]]), 1)

    def test_only_a_real_prepare_job_waiting_at_the_gate_can_continue(self):
        with TestClient(self.app) as client:
            self.assertEqual(self.continue_(client, "job_nope").json()["code"], "JOB_NOT_FOUND")

            dry = client.post(f"{P}/pano/prepare", json=BODY, headers=HEADERS).json()["job_id"]
            self.finish(client, dry)
            self.assertEqual(self.continue_(client, dry).json()["code"], "JOB_STATE_CONFLICT")  # 預演不能繼續

            self.batch("pano", "p1")
            upload = client.post(f"{P}/pano/uploads", json={"batch": "p1"}, headers=HEADERS).json()["job_id"]
            self.finish(client, upload)
            self.assertEqual(self.continue_(client, upload).json()["code"], "JOB_STATE_CONFLICT")  # 別種任務不能繼續

    def test_a_job_that_already_finished_cannot_continue_again_into_a_second_run(self):
        with TestClient(self.app) as client:
            gate_job = self.run_to_gate(client)
            finished = self.continue_(client, gate_job).json()["job_id"]
            self.finish(client, finished)
            # 已完成（有結果 ok）的任務不是停在閘門的任務
            self.assertEqual(self.continue_(client, finished).json()["code"], "JOB_STATE_CONFLICT")

    def test_continue_refuses_when_inputs_changed_since_the_gate(self):
        with TestClient(self.app) as client:
            gate_job = self.run_to_gate(client)
            (self.root / "video" / "專案A" / "a.insv").write_bytes(b"replaced with something else")
            response = self.continue_(client, gate_job)
        self.assertEqual((response.status_code, response.json()["code"]), (409, "PREPARE_PARAMS_MISMATCH"))

    def test_an_unfrozen_project_cannot_be_used_as_a_pano_batch(self):
        with TestClient(self.app) as client:
            self.run_to_gate(client)
            response = client.post(f"{P}/pano/uploads", json={"batch": "專案A"}, headers=HEADERS)
        self.assertEqual((response.status_code, response.json()["code"]), (409, "PREPARE_NOT_FROZEN"))


class TestDirectionCheckEndpoints(PrepareApiCase):
    def setUp(self):
        super().setUp()
        self.directory = self.root / "output" / "prepare" / "專案A" / "geo" / "direction_check"
        self.directory.mkdir(parents=True)
        (self.directory / "pair1_a_front.jpg").write_bytes(b"\xff\xd8front")
        (self.directory / "notes.md").write_text("secret", encoding="utf-8")

    def get(self, client, path):
        return client.get(f"{P}/pano/prepare/{path}", headers=HEADERS)

    def test_only_whitelisted_names_are_listed_and_served(self):
        with TestClient(self.app) as client:
            self.assertEqual([i["name"] for i in self.get(client, "專案A/direction-check").json()["items"]], ["pair1_a_front.jpg"])
            self.assertEqual(self.get(client, "專案A/direction-check/pair1_a_front.jpg").content, b"\xff\xd8front")
            for name in ("notes.md", "pair1_c_front.jpg", ".hidden.jpg"):
                with self.subTest(name=name):
                    self.assertEqual(self.get(client, f"專案A/direction-check/{name}").status_code, 422)
            self.assertEqual(self.get(client, "專案A/direction-check/pair9_a_front.jpg").status_code, 404)

    def test_path_tricks_cannot_reach_other_files(self):
        with TestClient(self.app) as client:
            for tricky in ("..%2Fnotes.md", "..%2F..%2F..%2F..%2Fvideo%2F專案A%2Fx.mp4", "%2e%2e/notes.md"):
                with self.subTest(tricky=tricky):
                    response = self.get(client, f"專案A/direction-check/{tricky}")
                    self.assertIn(response.status_code, (404, 422))
                    self.assertNotIn(b"secret", response.content)
                    self.assertNotEqual(response.content, b"data")

    def test_bad_or_unknown_project(self):
        with TestClient(self.app) as client:
            self.assertEqual(self.get(client, "不存在/direction-check").status_code, 404)
            # `..%2F` 會被解碼成路徑分隔而匹配不到路由（404），或進到處理函式後被專案名稱檢查擋下（422）；兩者都沒有讀到任何檔案
            self.assertIn(self.get(client, "..%2F專案A/direction-check").status_code, (404, 422))
            self.assertEqual(self.get(client, ".hidden/direction-check").status_code, 422)


class TestSystemEndpoints(PrepareApiCase):
    def test_ready_shows_prepare_tools_without_affecting_ready(self):
        with patch("src.service.prepare.shutil.which", return_value=None), TestClient(self.app) as client:
            body = client.get(f"{P}/ready", headers=HEADERS).json()
        self.assertEqual(body["prepare_tools"], {"ffmpeg": False, "ffprobe": False, "exiftool": False})
        self.assertNotIn("prepare_tools", body["checks"])  # 不納入 ready 的判斷

    def test_mounts_lists_the_new_folders(self):
        with TestClient(self.app) as client:
            structure = {e["path"]: e for e in client.get(f"{P}/mounts", headers=HEADERS).json()["structure"]}
        self.assertFalse(structure["video"]["writable_by_service"])
        self.assertTrue(structure["output/prepare"]["writable_by_service"])

    def test_default_pano_resolution_is_unchanged_when_there_is_no_prepare_output(self):
        self.batch("pano", "p1")
        with TestClient(self.app) as client:
            response = client.post(f"{P}/pano/uploads", json={"batch": "p1"}, headers=HEADERS)
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json()["resolved"]["input"].replace("\\", "/").endswith("input/pano/p1"))


if __name__ == "__main__":
    unittest.main()

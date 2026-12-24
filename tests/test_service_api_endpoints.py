"""API 端點：批次與檔案（B）、平面（C）、360（D）。

用「記錄參數的假執行函式」驗證請求如何變成任務；執行函式本身的行為在 test_service_executors.py。
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.config.settings import Settings
from src.service.api import create_app
from src.service.jobs.models import JOB_TYPES
from src.service.service_config import ServiceConfig
from src.service.volume import KINDS

KEY = "test-key-123"
HEADERS = {"X-API-Key": KEY}
P = "/api/v1"
PANO_URL = "http://192.168.61.1:3000"
PROTECTED = "a581d3fe-7656-4dd9-a6e7-7ce04d7d2b2d"
OTHER_UUID = "11111111-2222-3333-4444-555555555555"


class EndpointCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        for kind in KINDS:
            (self.root / "input" / kind).mkdir(parents=True)
            (self.root / "images" / kind).mkdir(parents=True)
        self.seen: list[dict] = []

        async def capture(job, sink):
            self.seen.append({"type": job.type, "params": dict(job.params), "resolved": dict(job.resolved)})
            return {}

        self.config = ServiceConfig(volume_dir=self.root, api_key=KEY, stable_seconds=0.0)
        self.app = create_app(self.config, check_mount=False, executors={t: capture for t in JOB_TYPES})

    def tearDown(self):
        self._tmp.cleanup()

    def batch(self, kind: str, name: str, *, input_name: str = "records.jsonl", images: list[str] | None = None) -> None:
        folder = self.root / "input" / kind / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / input_name).write_text(
            "\n".join(json.dumps({"keyname": k}) for k in (images or ["k1"])) + "\n", encoding="utf-8"
        )
        image_dir = self.root / "images" / kind / name
        image_dir.mkdir(parents=True, exist_ok=True)
        for k in images or ["k1"]:
            (image_dir / f"{k}.jpg").write_bytes(b"\xff\xd8\xff\xd9")

    @staticmethod
    def finish(client: TestClient, job_id: str) -> dict:
        deadline = time.time() + 5
        while time.time() < deadline:
            body = client.get(f"{P}/jobs/{job_id}", headers=HEADERS).json()
            if body["status"] in ("succeeded", "failed"):
                return body
            time.sleep(0.02)
        raise AssertionError("任務沒有在 5 秒內結束")


class TestOpenApi(EndpointCase):
    def test_there_are_exactly_31_endpoints_and_every_write_returns_202(self):
        with TestClient(self.app) as client:
            spec = client.get("/openapi.json").json()
        operations = [(path, method) for path, ops in spec["paths"].items() for method in ops]
        self.assertEqual(len(operations), 31)
        posts_with_job = {
            "/api/v1/tms/uploads", "/api/v1/tms/backfills", "/api/v1/standard/uploads", "/api/v1/standard/backfills",
            "/api/v1/pano/uploads", "/api/v1/pano/annotate", "/api/v1/pano/heading", "/api/v1/pano/visibility",
            "/api/v1/pano/verify", "/api/v1/jobs/{job_id}/resume",
        }
        for path in posts_with_job:
            self.assertIn("202", spec["paths"][path]["post"]["responses"], path)

    def test_dry_run_defaults_to_true_in_the_schema(self):
        with TestClient(self.app) as client:
            schemas = client.get("/openapi.json").json()["components"]["schemas"]
        for name in ("TmsUploadIn", "StandardUploadIn", "FlatBackfillIn", "PanoUploadIn", "PanoBackfillIn", "PanoVisibilityIn"):
            self.assertIs(schemas[name]["properties"]["dry_run"]["default"], True, name)

    def test_no_request_model_has_a_way_to_loosen_guards(self):
        with TestClient(self.app) as client:
            schemas = client.get("/openapi.json").json()["components"]["schemas"]
        forbidden = {"state_dir", "allowed_ports", "blocked_ports", "protected_collection_ids", "adapter"}
        for name, schema in schemas.items():
            if name.endswith("In"):
                self.assertFalse(forbidden & set(schema.get("properties", {})), name)
                self.assertIs(schema.get("additionalProperties"), False, f"{name} 必須拒絕未知欄位")


class TestBatchEndpoints(EndpointCase):
    def test_list_and_detail(self):
        self.batch("standard", "b1", images=["k1", "k2"])
        (self.root / "images" / "tms" / "only_images").mkdir()
        with TestClient(self.app) as client:
            items = client.get(f"{P}/batches?kind=standard", headers=HEADERS).json()["items"]
            self.assertEqual([i["name"] for i in items], ["b1"])
            self.assertEqual((items[0]["has_input"], items[0]["image_count"]), (True, 2))
            self.assertEqual(items[0]["input_files"], ["records.jsonl"])
            self.assertIsNotNone(items[0]["modified"])
            everything = client.get(f"{P}/batches", headers=HEADERS).json()["items"]
            self.assertEqual({(i["kind"], i["name"]) for i in everything}, {("standard", "b1"), ("tms", "only_images")})
            detail = client.get(f"{P}/batches/standard/b1", headers=HEADERS).json()
            self.assertEqual(detail["image_count"], 2)
            missing = client.get(f"{P}/batches/standard/nope", headers=HEADERS)
            self.assertEqual((missing.status_code, missing.json()["code"]), (404, "BATCH_NOT_FOUND"))
            self.assertEqual(missing.json()["details"]["available"], ["b1"])
            self.assertEqual(client.get(f"{P}/batches/other/x", headers=HEADERS).status_code, 422)

    def test_validate_reports_missing_images_and_wrong_file_type(self):
        self.batch("standard", "b1", images=["k1", "k2"])
        (self.root / "images" / "standard" / "b1" / "k2.jpg").unlink()
        (self.root / "input" / "standard" / "b1" / "stray.csv").write_text("KeyName\n", encoding="utf-8")
        with TestClient(self.app) as client:
            body = client.post(f"{P}/batches/validate", headers=HEADERS, json={"kind": "standard", "batch": "b1"}).json()
        self.assertFalse(body["ok"])
        codes = {e["code"] for e in body["errors"]}
        self.assertEqual(codes, {"VALIDATION_ERROR", "WRONG_FILE_TYPE"})
        self.assertEqual(body["missing_images"], ["k2"])
        self.assertTrue(body["resolved"]["input"].endswith("b1"))

    def test_validate_ok_and_unknown_field_is_rejected(self):
        self.batch("standard", "b1")
        with TestClient(self.app) as client:
            ok = client.post(f"{P}/batches/validate", headers=HEADERS, json={"kind": "standard", "batch": "b1"}).json()
            self.assertTrue(ok["ok"], ok)
            bad = client.post(f"{P}/batches/validate", headers=HEADERS, json={"kind": "standard", "batch": "b1", "x": 1})
            self.assertEqual(bad.status_code, 422)

    def test_files_lists_only_input_images_and_video(self):
        self.batch("tms", "b1", input_name="a.csv")
        with TestClient(self.app) as client:
            roots = client.get(f"{P}/files", headers=HEADERS).json()
            self.assertEqual(roots["roots"], ["input", "images", "video"])
            listing = client.get(f"{P}/files?path=input/tms/b1", headers=HEADERS).json()
            self.assertEqual([e["name"] for e in listing["entries"]], ["a.csv"])
            self.assertEqual(listing["path"], "input/tms/b1")
            for bad in ("state/jobs", "..", "input/../state", "/etc", "logs"):
                with self.subTest(path=bad):
                    response = client.get(f"{P}/files", params={"path": bad}, headers=HEADERS)
                    self.assertIn(response.status_code, (403, 404, 422))
                    self.assertNotEqual(response.status_code, 200)
            self.assertEqual(client.get(f"{P}/files?path=input/tms/nope", headers=HEADERS).status_code, 404)
            self.assertEqual(client.get(f"{P}/files?path=input/tms/b1/a.csv", headers=HEADERS).status_code, 422)


    def test_files_can_browse_the_video_projects(self):
        project = self.root / "video" / "專案A"
        project.mkdir(parents=True)
        (project / "a.insv").write_bytes(b"123")
        (project / "x.mp4").write_bytes(b"12345")
        with TestClient(self.app) as client:
            roots = client.get(f"{P}/files?path=video", headers=HEADERS).json()
            self.assertEqual([(e["name"], e["type"]) for e in roots["entries"]], [("專案A", "dir")])
            listing = client.get(f"{P}/files", params={"path": "video/專案A"}, headers=HEADERS).json()
            self.assertEqual({e["name"]: e["size"] for e in listing["entries"]}, {"a.insv": 3, "x.mp4": 5})
            self.assertEqual(listing["path"], "video/專案A")

    def test_files_error_lists_every_allowed_place_not_just_the_last_one_tried(self):
        with TestClient(self.app) as client:
            for bad in ("state/jobs", "output/prepare", "logs", "/etc"):
                with self.subTest(path=bad):
                    response = client.get(f"{P}/files", params={"path": bad}, headers=HEADERS)
                    body = response.json()
                    self.assertEqual((response.status_code, body["code"]), (403, "PATH_NOT_ALLOWED"))
                    for name in ("input/", "images/", "video/"):
                        self.assertIn(name, body["message"])
                    self.assertEqual(body["details"]["allowed"], ["input", "images", "video"])
            # 含 `..` 時仍然回具體的原因
            response = client.get(f"{P}/files", params={"path": "input/../state"}, headers=HEADERS)
            self.assertEqual(response.status_code, 403)
            self.assertIn("..", response.json()["message"])

    def test_control_characters_in_paths_are_rejected_not_a_500(self):
        with TestClient(self.app) as client:
            for bad in ("input/\x00", "video/a\x00b", "images/\x1f"):
                with self.subTest(path=bad):
                    response = client.get(f"{P}/files", params={"path": bad}, headers=HEADERS)
                    self.assertEqual((response.status_code, response.json()["code"]), (403, "PATH_NOT_ALLOWED"))
            response = client.post(f"{P}/batches/validate", headers=HEADERS,
                                   json={"kind": "tms", "batch": "x", "input": "input/\x00"})
            self.assertEqual(response.status_code, 403)

    def test_files_does_not_follow_a_video_symlink_out_of_the_volume(self):
        import os
        import tempfile

        (self.root / "video").mkdir()
        with tempfile.TemporaryDirectory() as outside:
            (Path(outside) / "secret.txt").write_text("x", encoding="utf-8")
            try:
                os.symlink(outside, self.root / "video" / "evil", target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("此環境無法建立符號連結")
            with TestClient(self.app) as client:
                response = client.get(f"{P}/files?path=video/evil", headers=HEADERS)
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("secret.txt", response.text)


class TestFlatEndpoints(EndpointCase):
    def test_tms_upload_returns_202_and_defaults_to_dry_run(self):
        self.batch("tms", "b1", input_name="a.csv")
        with TestClient(self.app) as client:
            response = client.post(f"{P}/tms/uploads", headers=HEADERS, json={"batch": "b1"})
            self.assertEqual(response.status_code, 202)
            body = response.json()
            self.assertTrue(body["dry_run"])
            self.assertEqual(body["type"], "tms_upload")
            self.assertTrue(body["resolved"]["input"].endswith("b1"))
            self.assertTrue(body["resolved"]["images"].endswith("b1"))
            self.assertEqual(body["status_url"], f"{P}/jobs/{body['job_id']}")
            self.finish(client, body["job_id"])
        self.assertEqual(self.seen[0]["params"], {"batch": "b1", "use_upload_set": False, "dry_run": True})

    def test_all_options_reach_the_job(self):
        self.batch("tms", "b1", input_name="a.csv")
        payload = {
            "batch": "b1", "vehicle_type": "MOTORCYCLE", "project_name": "專案", "specified_dates": ["2026-01-02"],
            "cutoff_date": "2026-02-01", "use_upload_set": True, "dry_run": False,
            "features": {"enable_annotations_upload": False, "overwrite_existing_semantics": True},
        }
        with TestClient(self.app) as client:
            job = client.post(f"{P}/tms/uploads", headers=HEADERS, json=payload).json()["job_id"]
            self.finish(client, job)
        self.assertEqual(
            self.seen[0]["params"],
            {**payload, "features": {"enable_annotations_upload": False, "overwrite_existing_semantics": True}},
        )

    def test_vehicle_type_exists_only_on_tms(self):
        self.batch("standard", "b1")
        with TestClient(self.app) as client:
            response = client.post(f"{P}/standard/uploads", headers=HEADERS, json={"batch": "b1", "vehicle_type": "CAR"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["code"], "VALIDATION_ERROR")

    def test_no_adapter_parameter_and_features_whitelist(self):
        self.batch("standard", "b1")
        with TestClient(self.app) as client:
            for body in ({"batch": "b1", "adapter": "tms_csv"}, {"batch": "b1", "features": {"enable_md5_check": True}},
                         {"batch": "b1", "cutoff_date": "tomorrow"}, {"batch": "b1", "specified_dates": ["1/2/2026"]},
                         {"batch": "b1", "dry_run": "maybe"}):
                with self.subTest(body=body):
                    self.assertEqual(client.post(f"{P}/standard/uploads", headers=HEADERS, json=body).status_code, 422)

    def test_backfills_do_not_need_images_and_have_no_images_field(self):
        (self.root / "input" / "standard" / "only_input").mkdir()
        (self.root / "input" / "standard" / "only_input" / "a.jsonl").write_text("{}", encoding="utf-8")
        with TestClient(self.app) as client:
            ok = client.post(f"{P}/standard/backfills", headers=HEADERS, json={"batch": "only_input"})
            self.assertEqual(ok.status_code, 202)
            self.assertIsNone(ok.json()["resolved"]["images"])
            with_images = client.post(f"{P}/tms/backfills", headers=HEADERS, json={"batch": "x", "images": "y"})
            self.assertEqual(with_images.status_code, 422)

    def test_errors_carry_codes(self):
        self.batch("tms", "b1", input_name="a.csv")
        with TestClient(self.app) as client:
            missing = client.post(f"{P}/tms/uploads", headers=HEADERS, json={"batch": "nope"})
            self.assertEqual((missing.status_code, missing.json()["code"]), (404, "BATCH_NOT_FOUND"))
            nothing = client.post(f"{P}/tms/uploads", headers=HEADERS, json={})
            self.assertEqual((nothing.status_code, nothing.json()["code"]), (422, "VALIDATION_ERROR"))
            escape = client.post(f"{P}/tms/uploads", headers=HEADERS, json={"input": "../x", "images": "images/tms/b1"})
            self.assertEqual((escape.status_code, escape.json()["code"]), (403, "PATH_NOT_ALLOWED"))
            (self.root / "input" / "tms" / "dup").mkdir()
            (self.root / "input" / "tms" / "dup.csv").write_text("KeyName\n", encoding="utf-8")
            (self.root / "images" / "tms" / "dup").mkdir()
            ambiguous = client.post(f"{P}/tms/uploads", headers=HEADERS, json={"batch": "dup"})
            self.assertEqual((ambiguous.status_code, ambiguous.json()["code"]), (409, "AMBIGUOUS_NAME"))
            # 名稱帶副檔名可以明確指定檔案
            explicit = client.post(f"{P}/tms/uploads", headers=HEADERS, json={"input": "dup.csv", "images": "dup"})
            self.assertEqual(explicit.status_code, 202)

    def test_idempotency_key_prevents_a_double_submit(self):
        self.batch("tms", "b1", input_name="a.csv")
        with TestClient(self.app) as client:
            headers = {**HEADERS, "Idempotency-Key": "double-click"}
            first = client.post(f"{P}/tms/uploads", headers=headers, json={"batch": "b1"}).json()["job_id"]
            second = client.post(f"{P}/tms/uploads", headers=headers, json={"batch": "b1"}).json()["job_id"]
            self.assertEqual(first, second)
            self.finish(client, first)
        self.assertEqual(len(self.seen), 1)


class TestPanoEndpoints(EndpointCase):
    def setUp(self):
        super().setUp()
        self.batch("pano", "p1")
        self._settings = [
            patch.object(Settings, "TMS_GEOVISIO_URL", PANO_URL),
            patch.object(Settings, "GEOVISIO_API_TOKEN", "SECRET-GEOVISIO-TOKEN"),
        ]
        for p in self._settings:
            p.start()

    def tearDown(self):
        for p in self._settings:
            p.stop()
        super().tearDown()

    def post(self, client, path, **body):
        return client.post(f"{P}/pano/{path}", headers=HEADERS, json={"batch": "p1", **body})

    def real_upload(self, **overrides) -> dict:
        return {"dry_run": False, "confirm_target": PANO_URL, "title_prefix": "__test_360_", **overrides}

    def test_dry_run_needs_no_guard_fields(self):
        with TestClient(self.app) as client:
            response = self.post(client, "uploads")
            self.assertEqual(response.status_code, 202)
            self.assertTrue(response.json()["dry_run"])
            self.finish(client, response.json()["job_id"])
        self.assertEqual(self.seen[0]["params"], {"batch": "p1", "limit": 100, "concurrency": 1, "dry_run": True})

    def test_real_upload_passes_when_every_guard_is_satisfied(self):
        with TestClient(self.app) as client:
            response = self.post(client, "uploads", **self.real_upload(limit=5, concurrency=2))
            self.assertEqual(response.status_code, 202, response.text)
            self.finish(client, response.json()["job_id"])
        self.assertEqual(self.seen[0]["params"]["confirm_target"], PANO_URL)
        self.assertEqual((self.seen[0]["params"]["limit"], self.seen[0]["params"]["concurrency"]), (5, 2))

    def test_each_guard_rejects_with_422_and_names_itself(self):
        cases = [
            ("confirm_target", self.real_upload(confirm_target=None)),
            ("confirm_target", self.real_upload(confirm_target="http://192.168.61.1:3001")),
            ("title_prefix", self.real_upload(title_prefix="   ")),
            ("title_prefix", self.real_upload(title_prefix=None)),
        ]
        with TestClient(self.app) as client:
            for guard, body in cases:
                with self.subTest(guard=guard, body=body):
                    response = self.post(client, "uploads", **{k: v for k, v in body.items() if v is not None})
                    self.assertEqual(response.status_code, 422)
                    self.assertEqual(response.json()["code"], "GUARD_REJECTED")
                    self.assertEqual(response.json()["details"]["guard"], guard)
        self.assertEqual(self.seen, [], "被護欄擋下的請求不得建立任務")

    def test_blocked_port_is_rejected_by_target_url_guard(self):
        with patch.object(Settings, "TMS_GEOVISIO_URL", "http://192.168.61.1:5000"), TestClient(self.app) as client:
            response = self.post(client, "uploads", **self.real_upload(confirm_target="http://192.168.61.1:5000"))
        self.assertEqual((response.status_code, response.json()["details"]["guard"]), (422, "target_url"))

    def test_protected_collection_cannot_be_targeted(self):
        with TestClient(self.app) as client:
            response = self.post(client, "annotate", **self.real_upload(collection_id=PROTECTED))
            self.assertEqual((response.status_code, response.json()["details"]["guard"]), (422, "protected_collection"))
            allowed = self.post(client, "annotate", **self.real_upload(collection_id=OTHER_UUID))
            self.assertEqual(allowed.status_code, 202)

    def test_pydantic_ranges_and_unknown_fields(self):
        with TestClient(self.app) as client:
            for body in ({"limit": 101}, {"limit": 0}, {"concurrency": 3}, {"state_dir": "D:/x"},
                         {"allowed_ports": [5000]}, {"unknown": 1}):
                with self.subTest(body=body):
                    response = self.post(client, "uploads", **body)
                    self.assertEqual((response.status_code, response.json()["code"]), (422, "VALIDATION_ERROR"))

    def test_visibility_requires_confirm_publish_to_go_public(self):
        with TestClient(self.app) as client:
            no_confirm = self.post(client, "visibility", **self.real_upload(visible=True))
            self.assertEqual((no_confirm.status_code, no_confirm.json()["details"]["guard"]), (422, "confirm_publish"))
            missing_visible = self.post(client, "visibility", **self.real_upload())
            self.assertEqual(missing_visible.status_code, 422)
            hide = self.post(client, "visibility", **self.real_upload(visible=False))
            self.assertEqual(hide.status_code, 202)
            publish = self.post(client, "visibility", **self.real_upload(visible=True, confirm_publish=True))
            self.assertEqual(publish.status_code, 202)
            for job in (hide, publish):
                self.finish(client, job.json()["job_id"])
        visibles = sorted(s["params"]["visible"] for s in self.seen)
        self.assertEqual(visibles, ["false", "true"], "CLI 的 --visible 是字串")

    def test_heading_and_annotate_and_verify_create_the_right_job_types(self):
        with TestClient(self.app) as client:
            ids = [
                self.post(client, "heading").json()["job_id"],
                self.post(client, "annotate").json()["job_id"],
                self.post(client, "verify", collection_id=OTHER_UUID).json()["job_id"],
            ]
            for job_id in ids:
                self.finish(client, job_id)
        self.assertEqual(sorted(s["type"] for s in self.seen), ["pano_annotate", "pano_heading", "pano_verify"])
        verify = next(s for s in self.seen if s["type"] == "pano_verify")
        self.assertEqual((verify["params"]["heading_tol"], verify["params"]["tile_sample"]), (1.0, 20))
        self.assertIsNone(verify["resolved"]["images"])

    def test_verify_needs_a_uuid_collection_id(self):
        with TestClient(self.app) as client:
            self.assertEqual(self.post(client, "verify").status_code, 422)
            self.assertEqual(self.post(client, "verify", collection_id="abc").status_code, 422)

    def test_collections_lists_registry_and_flags_protected(self):
        state = self.root / "state" / "pano"
        state.mkdir(parents=True)
        (state / "pano_collections.jsonl").write_text(
            json.dumps({"collection_id": PROTECTED, "sequence_id": "s0", "title": "舊的"}) + "\n"
            + json.dumps({"collection_id": OTHER_UUID, "sequence_id": "s1", "title": "新的"}) + "\n"
            + "壞掉的一行\n",
            encoding="utf-8",
        )
        with TestClient(self.app) as client:
            body = client.get(f"{P}/pano/collections", headers=HEADERS).json()
        flags = {i["collection_id"]: i["protected"] for i in body["items"]}
        self.assertEqual(flags, {PROTECTED: True, OTHER_UUID: False})
        self.assertEqual(body["unreadable_lines"], 1)

    def test_collections_with_no_registry_is_empty(self):
        with TestClient(self.app) as client:
            self.assertEqual(client.get(f"{P}/pano/collections", headers=HEADERS).json()["items"], [])

    def test_no_secret_is_written_anywhere_under_the_volume(self):
        with TestClient(self.app) as client:
            ids = [self.post(client, "uploads", **self.real_upload()).json()["job_id"]]
            client.get(f"{P}/config", headers=HEADERS)
            for job_id in ids:
                self.finish(client, job_id)
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"SECRET-GEOVISIO-TOKEN", path.read_bytes(), str(path))
                self.assertNotIn(KEY.encode(), path.read_bytes(), str(path))


if __name__ == "__main__":
    unittest.main()

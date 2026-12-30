"""Swagger 說明的覆蓋率與正確性測試。

新增端點、欄位或錯誤碼卻忘了寫說明，這裡會失敗。範例也會用請求模型驗證，避免範例過期。
"""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from src.service.api import create_app, requests as request_models, schemas
from src.service.api.openapi_docs import API_PREFIX, APP_DESCRIPTION, ENDPOINTS, ERRORS, TAGS
from src.service.service_config import ServiceConfig

HTTP_METHODS = ("get", "post", "put", "patch", "delete")
GENERIC = {"Successful Response", "Validation Error", ""}


def build_spec() -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        config = ServiceConfig(volume_dir=Path(tmp), api_key="k")
        return create_app(config, check_mount=False, executors={}).openapi()


class TestDocsCoverage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spec = build_spec()
        cls.operations = {
            (method, path[len(API_PREFIX):]): op
            for path, ops in cls.spec["paths"].items()
            for method, op in ops.items()
            if method in HTTP_METHODS
        }

    def test_every_operation_has_a_doc_entry_and_vice_versa(self):
        self.assertEqual(len(self.operations), 31)
        self.assertEqual(set(self.operations), set(ENDPOINTS))

    def test_every_operation_has_summary_and_description(self):
        for key, op in self.operations.items():
            with self.subTest(endpoint=key):
                self.assertTrue(op["summary"].strip())
                self.assertLessEqual(len(op["summary"]), 40, "摘要要短，細節放說明")
                self.assertGreaterEqual(len(op["description"]), 40)
                self.assertTrue(op.get("tags"), "要有分類標籤")

    def test_success_responses_are_described(self):
        for key, op in self.operations.items():
            with self.subTest(endpoint=key):
                ok = op["responses"].get("202") or op["responses"].get("200")
                self.assertIsNotNone(ok)
                self.assertNotIn(ok["description"], GENERIC)

    def test_success_responses_have_an_example_or_a_model(self):
        no_example_needed = {
            ("get", "/jobs/{job_id}/logs"), ("get", "/jobs/{job_id}/artifacts/{name}"),
            ("get", "/pano/prepare/{project}/direction-check/{name}"),  # 回傳圖片，沒有 JSON 範例
        }
        for key, op in self.operations.items():
            if key in no_example_needed:
                continue
            with self.subTest(endpoint=key):
                ok = op["responses"].get("202") or op["responses"].get("200")
                content = ok.get("content", {}).get("application/json", {})
                self.assertTrue(
                    "example" in content or "$ref" in content.get("schema", {}) or "items" in content.get("schema", {}),
                    "要有範例或回應模型",
                )

    def test_every_parameter_is_described(self):
        for key, op in self.operations.items():
            for parameter in op.get("parameters", []):
                with self.subTest(endpoint=key, parameter=parameter["name"]):
                    self.assertTrue(parameter.get("description", "").strip())

    def test_every_endpoint_except_health_documents_401(self):
        for key, op in self.operations.items():
            with self.subTest(endpoint=key):
                if key == ("get", "/health"):
                    self.assertNotIn("401", op["responses"])
                else:
                    self.assertIn("401", op["responses"])

    def test_error_responses_use_the_unified_format_and_known_codes(self):
        for key, op in self.operations.items():
            for status, response in op["responses"].items():
                if not status.startswith(("4", "5")) or "content" not in response:
                    continue
                content = response["content"]["application/json"]
                if "examples" not in content:
                    continue
                self.assertEqual(content["schema"], {"$ref": "#/components/schemas/ErrorOut"})
                for name, example in content["examples"].items():
                    with self.subTest(endpoint=key, code=name):
                        self.assertIn(name, ERRORS)
                        self.assertEqual(set(example["value"]), {"code", "message", "details"})
                        self.assertEqual(example["value"]["code"], name)
                        self.assertEqual(ERRORS[name][0], int(status))

    def test_every_post_with_a_body_has_examples_that_pass_validation(self):
        for key, op in self.operations.items():
            body = op.get("requestBody")
            if not body:
                continue
            with self.subTest(endpoint=key):
                content = body["content"]["application/json"]
                self.assertGreaterEqual(len(content["examples"]), 1)
                model = getattr(request_models, content["schema"]["$ref"].rsplit("/", 1)[-1])
                for name, example in content["examples"].items():
                    with self.subTest(example=name):
                        self.assertTrue(example["summary"])
                        model.model_validate(example["value"])  # 範例必須是合法請求

    def test_dry_run_examples_never_default_to_a_real_run(self):
        """第一個範例（Swagger 預設帶入的）一律是預演，避免按下 Execute 就真的寫入。"""
        for key, op in self.operations.items():
            body = op.get("requestBody")
            if not body or key == ("post", "/batches/validate"):
                continue
            first = next(iter(body["content"]["application/json"]["examples"].values()))["value"]
            with self.subTest(endpoint=key):
                self.assertTrue(first.get("dry_run", True) is True)

    def test_accepted_example_matches_the_model(self):
        example = self.operations[("post", "/standard/uploads")]["responses"]["202"]["content"]["application/json"]["example"]
        schemas.JobAccepted.model_validate(example)

    def test_every_model_field_is_described(self):
        for name, schema in self.spec["components"]["schemas"].items():
            if not (hasattr(request_models, name) or hasattr(schemas, name)):
                continue  # FastAPI 內建的 HTTPValidationError 等
            for field, definition in schema.get("properties", {}).items():
                with self.subTest(model=name, field=field):
                    self.assertTrue(definition.get("description", "").strip() or "$ref" in definition or "allOf" in definition
                                    or any("$ref" in part for part in definition.get("anyOf", [])),
                                    "欄位要有說明")

    def test_tags_are_declared_and_described(self):
        used = {tag for op in self.operations.values() for tag in op["tags"]}
        declared = {t["name"]: t["description"] for t in self.spec["tags"]}
        self.assertEqual(used, set(declared))
        self.assertTrue(all(declared.values()))
        self.assertEqual([t["name"] for t in TAGS], [t["name"] for t in self.spec["tags"]])

    def test_app_description_covers_the_essentials(self):
        for heading in ("快速開始", "共通約定", "錯誤格式", "批次與路徑", "任務"):
            self.assertIn(heading, APP_DESCRIPTION)
        for code in ERRORS:
            self.assertIn(f"`{code}`", APP_DESCRIPTION, f"總說明的錯誤碼表漏了 {code}")
        for phrase in ("X-API-Key", "dry_run", "Idempotency-Key", "202"):
            self.assertIn(phrase, APP_DESCRIPTION)

    def test_description_is_applied_only_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(ServiceConfig(volume_dir=Path(tmp), api_key="k"), check_mount=False, executors={})
            first = json.dumps(app.openapi(), sort_keys=True)
            self.assertEqual(first, json.dumps(app.openapi(), sort_keys=True))


class TestWordingGuard(unittest.TestCase):
    """簡單的用語把關：規格文字不得出現簡體字或常見的大陸用語（完整審稿用 zhtw-ui-review）。"""

    SIMPLIFIED = set("这个为时开关录调点见对应实务据络线图选项态层库网务护认证览载")
    # 上列中同時也是繁體字的（例如「點」「見」不在清單內）已排除；以下是常見的大陸用語
    MAINLAND = ["默认", "默認", "服務器", "服务器", "信息", "文件夾", "接口", "調用", "日志", "登錄", "數據", "緩存", "視頻", "軟件", "支持",
                "回顯", "嵌套", "端到端", "存活檢查", "切片"]

    def test_spec_text_has_no_simplified_characters_or_mainland_terms(self):
        text = json.dumps(build_spec(), ensure_ascii=False)
        found_chars = sorted(set(text) & self.SIMPLIFIED)
        self.assertEqual(found_chars, [], f"出現簡體字: {found_chars}")
        for term in self.MAINLAND:
            self.assertNotIn(term, text, f"出現大陸用語: {term}")

    def test_no_secret_looking_values_in_examples(self):
        text = json.dumps(build_spec(), ensure_ascii=False)
        self.assertIsNone(re.search(r"(?i)bearer\s+\w{10,}", text))
        self.assertNotIn("gvspwd", text)


if __name__ == "__main__":
    unittest.main()

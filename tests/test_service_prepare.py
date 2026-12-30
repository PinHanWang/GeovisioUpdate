"""360 前處理的服務層測試：volume 的前處理來源（pano 批次的第三個來源）與 `src/service/prepare.py` 的純函式。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.service import prepare
from src.service.errors import (
    AMBIGUOUS_NAME,
    BATCH_NOT_FOUND,
    INSUFFICIENT_DISK_SPACE,
    PATH_NOT_ALLOWED,
    PREPARE_NOT_FROZEN,
    PREPARE_OUTPUT_FROZEN,
    PREPARE_PARAMS_MISMATCH,
    PREPARE_TOOLS_MISSING,
    VALIDATION_ERROR,
    WRONG_FILE_TYPE,
    ServiceError,
)
from src.service.volume import KINDS, VolumeLayout


def make_volume(root: Path) -> VolumeLayout:
    for kind in KINDS:
        (root / "input" / kind).mkdir(parents=True, exist_ok=True)
        (root / "images" / kind).mkdir(parents=True, exist_ok=True)
    return VolumeLayout(root)


def make_prepared(volume: VolumeLayout, project: str, *, frozen: bool = True) -> Path:
    """建立一個前處理輸出：`pano_out/` 內有 records.jsonl 與一張 JPG；frozen 時加上 SHA256SUMS.txt。"""
    out = volume.prepare_root / project
    pano_out = out / "pano_out"
    pano_out.mkdir(parents=True)
    (pano_out / "records.jsonl").write_text("{}\n", encoding="utf-8")
    (pano_out / "a.jpg").write_bytes(b"\xff\xd8x")
    if frozen:
        (out / "SHA256SUMS.txt").write_text("x  pano_out/a.jpg\n", encoding="utf-8")
    return pano_out


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.volume = make_volume(self.root)

    def code_of(self, call, *args, **kwargs) -> str:
        with self.assertRaises(ServiceError) as ctx:
            call(*args, **kwargs)
        return ctx.exception.code

    def error_of(self, call, *args, **kwargs) -> ServiceError:
        with self.assertRaises(ServiceError) as ctx:
            call(*args, **kwargs)
        return ctx.exception


def symlink_or_skip(test: unittest.TestCase, link: Path, target: Path, *, directory: bool) -> None:
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError):
        test.skipTest("此環境無法建立符號連結（Windows 需要開發人員模式或系統管理員權限）")


# ------------------------------------------------------------------ volume

class TestVolumeStructure(Base):
    def test_new_folders_are_in_the_structure_and_prepare_root_is_writable(self):
        self.volume.ensure_structure()
        self.assertTrue(self.volume.prepare_root.is_dir())
        self.assertIn(self.volume.prepare_root, self.volume.writable_dirs)
        self.assertNotIn(self.volume.video_root, self.volume.writable_dirs)  # 影片唯讀，服務不建立也不寫入
        by_path = {e["path"]: e for e in self.volume.expected_structure()}
        self.assertFalse(by_path["video"]["writable_by_service"])
        self.assertTrue(by_path["output/prepare"]["writable_by_service"])

    def test_service_can_write_under_output_prepare_but_not_under_input_video(self):
        self.volume.assert_writable_path(self.volume.prepare_root / "p" / "x")
        with self.assertRaises(ServiceError):
            self.volume.assert_writable_path(self.volume.video_root / "p" / "x")


class TestPreparedAsPanoSource(Base):
    def test_frozen_output_resolves_by_name_for_both_input_and_images(self):
        pano_out = make_prepared(self.volume, "proj")
        resolved = self.volume.resolve_batch("pano", batch="proj")
        self.assertEqual(resolved.input_path, pano_out.resolve())
        self.assertEqual(resolved.images_dir, pano_out.resolve())

    def test_unfrozen_output_is_refused_with_a_clear_error_and_not_listed(self):
        make_prepared(self.volume, "proj", frozen=False)
        self.assertEqual(self.code_of(self.volume.resolve_batch, "pano", batch="proj"), PREPARE_NOT_FROZEN)
        self.assertEqual(self.code_of(self.volume.resolve_batch, "pano", batch="PROJ"), PREPARE_NOT_FROZEN)
        self.assertEqual(self.volume.list_batches("pano"), {"input": [], "images": []})

    def test_a_project_still_in_progress_without_pano_out_is_not_frozen_either(self):
        (self.volume.prepare_root / "proj" / "geo").mkdir(parents=True)  # 停在方向確認：只有前面步驟的輸出
        self.assertEqual(self.code_of(self.volume.resolve_batch, "pano", batch="proj"), PREPARE_NOT_FROZEN)
        self.assertEqual(self.code_of(self.volume.resolve_batch, "pano", batch="nope"), BATCH_NOT_FOUND)

    def test_frozen_projects_are_listed_for_pano_only(self):
        make_prepared(self.volume, "proj")
        (self.root / "input" / "pano" / "other").mkdir()
        self.assertEqual(self.volume.list_batches("pano")["input"], ["other", "proj"])
        self.assertEqual(self.volume.list_batches("pano")["images"], ["proj"])
        self.assertEqual(self.volume.list_batches("standard"), {"input": [], "images": []})

    def test_same_name_in_input_and_prepare_is_ambiguous_and_labels_the_source(self):
        make_prepared(self.volume, "b1")
        (self.root / "input" / "pano" / "b1").mkdir()
        (self.root / "images" / "pano" / "b1").mkdir()
        error = self.error_of(self.volume.resolve_batch, "pano", batch="b1")
        self.assertEqual(error.code, AMBIGUOUS_NAME)
        self.assertEqual(error.details["candidates"], ["b1", "prepare/b1"])

    def test_path_form_can_pick_the_prepared_output_even_when_the_name_is_ambiguous(self):
        pano_out = make_prepared(self.volume, "b1")
        (self.root / "input" / "pano" / "b1").mkdir()
        (self.root / "images" / "pano" / "b1").mkdir()
        path = "output/prepare/b1/pano_out"
        resolved = self.volume.resolve_batch("pano", input=path, images=path)
        self.assertEqual((resolved.input_path, resolved.images_dir), (pano_out.resolve(), pano_out.resolve()))

    def test_path_form_into_an_unfrozen_output_is_refused(self):
        make_prepared(self.volume, "p", frozen=False)
        path = "output/prepare/p/pano_out"
        self.assertEqual(self.code_of(self.volume.resolve_batch, "pano", input=path, images=path), PREPARE_NOT_FROZEN)

    def test_other_output_folders_stay_off_limits(self):
        (self.root / "output" / "reports").mkdir(parents=True)
        self.assertEqual(
            self.code_of(self.volume.resolve_batch, "pano", input="output/reports", images="output/reports"),
            PATH_NOT_ALLOWED,
        )

    def test_flat_kinds_never_see_prepared_outputs(self):
        make_prepared(self.volume, "proj")
        for kind in ("tms", "standard"):
            self.assertEqual(self.code_of(self.volume.resolve_batch, kind, batch="proj"), BATCH_NOT_FOUND)
            self.assertEqual(
                self.code_of(self.volume.resolve_batch, kind, input="output/prepare/proj/pano_out", images="output/prepare/proj/pano_out"),
                PATH_NOT_ALLOWED,
            )

    def test_without_any_prepare_folder_pano_behaves_exactly_as_before(self):
        (self.root / "input" / "pano" / "b1").mkdir()
        (self.root / "images" / "pano" / "b1").mkdir()
        resolved = self.volume.resolve_batch("pano", batch="b1")
        self.assertEqual(resolved.input_path, (self.root / "input" / "pano" / "b1").resolve())
        self.assertEqual(self.code_of(self.volume.resolve_batch, "pano", batch="nope"), BATCH_NOT_FOUND)

    def test_symlink_in_prepare_root_pointing_outside_is_rejected(self):
        with tempfile.TemporaryDirectory() as other:
            outside = Path(other) / "pano_out"
            outside.mkdir()
            (Path(other) / "SHA256SUMS.txt").write_text("x", encoding="utf-8")
            self.volume.prepare_root.mkdir(parents=True)
            symlink_or_skip(self, self.volume.prepare_root / "evil", Path(other), directory=True)
            self.assertEqual(self.code_of(self.volume.resolve_batch, "pano", batch="evil"), PATH_NOT_ALLOWED)


# ------------------------------------------------------------------ prepare.py

class TestProjectName(Base):
    def test_accepts_chinese_digits_dots_and_dashes(self):
        for name in ("專案A", "proj-1.2", "a", "_x", "A" * 64):
            self.assertEqual(prepare.check_project_name(name), name)

    def test_rejects_paths_traversal_hidden_and_too_long(self):
        for name in ("", ".hidden", "a/b", "a\\b", "..", "a b", "A" * 65, "a\n", "a:b", None, 5):
            with self.subTest(name=name):
                self.assertEqual(self.code_of(prepare.check_project_name, name), VALIDATION_ERROR)


class TestResolveInputs(Base):
    def setUp(self):
        super().setUp()
        self.proj = self.volume.video_root / "p"
        self.proj.mkdir(parents=True)
        for name in ("a.insv", "b.insv", "x.mp4", "t.gpx", "notes.txt"):
            (self.proj / name).write_bytes(b"data")

    def resolve(self, **kw):
        args = dict(project="p", insv=["a.insv", "b.insv"], mp4="x.mp4", gpx=None)
        args.update(kw)
        return prepare.resolve_inputs(self.volume, **args)

    def test_resolves_files_keeps_insv_order_and_fixes_the_output_location(self):
        inputs = self.resolve(insv=["b.insv", "a.insv"], gpx="t.gpx")
        self.assertEqual([p.name for p in inputs.insv], ["b.insv", "a.insv"])
        self.assertEqual(inputs.mp4.name, "x.mp4")
        self.assertEqual(inputs.gpx.name, "t.gpx")
        self.assertEqual(inputs.out_dir, self.volume.prepare_root / "p")

    def test_unknown_project_lists_available_ones(self):
        error = self.error_of(self.resolve, project="nope")
        self.assertEqual((error.code, error.details["available"]), (BATCH_NOT_FOUND, ["p"]))

    def test_empty_video_folder_explains_the_removable_drive_limit(self):
        empty = make_volume(Path(tempfile.mkdtemp()))
        self.addCleanup(lambda: __import__("shutil").rmtree(empty.root, ignore_errors=True))
        error = self.error_of(prepare.resolve_inputs, empty, "p", ["a.insv"], "x.mp4")
        self.assertEqual(error.code, BATCH_NOT_FOUND)
        self.assertIn("抽取式磁碟", error.message)
        self.assertIn("HOST_VIDEO_DIR", error.message)

    def test_missing_file_lists_files_with_the_same_extension(self):
        error = self.error_of(self.resolve, insv=["zzz.insv"])
        self.assertEqual((error.code, error.details["available"]), (BATCH_NOT_FOUND, ["a.insv", "b.insv"]))

    def test_wrong_extension(self):
        self.assertEqual(self.code_of(self.resolve, mp4="notes.txt"), WRONG_FILE_TYPE)
        self.assertEqual(self.code_of(self.resolve, insv=["x.mp4"]), WRONG_FILE_TYPE)

    def test_only_plain_file_names_are_accepted(self):
        for bad in ("../x.mp4", "sub/x.mp4", "sub\\x.mp4", "/etc/x.mp4", ".x.mp4", ""):
            with self.subTest(bad=bad):
                self.assertEqual(self.code_of(self.resolve, mp4=bad), VALIDATION_ERROR)

    def test_insv_count_and_duplicates(self):
        self.assertEqual(self.code_of(self.resolve, insv=[]), VALIDATION_ERROR)
        self.assertEqual(self.code_of(self.resolve, insv=["a.insv", "a.insv"]), VALIDATION_ERROR)
        self.assertEqual(self.code_of(self.resolve, insv=[f"{i}.insv" for i in range(9)]), VALIDATION_ERROR)

    def test_bad_project_name_is_rejected_before_touching_the_disk(self):
        self.assertEqual(self.code_of(self.resolve, project="../p"), VALIDATION_ERROR)

    def test_file_symlink_escaping_the_project_folder_is_rejected(self):
        with tempfile.TemporaryDirectory() as other:
            target = Path(other) / "secret.mp4"
            target.write_bytes(b"x")
            symlink_or_skip(self, self.proj / "evil.mp4", target, directory=False)
            self.assertEqual(self.code_of(self.resolve, mp4="evil.mp4"), PATH_NOT_ALLOWED)

    def test_project_symlink_escaping_input_video_is_rejected(self):
        with tempfile.TemporaryDirectory() as other:
            symlink_or_skip(self, self.volume.video_root / "evil", Path(other), directory=True)
            self.assertEqual(self.code_of(self.resolve, project="evil"), PATH_NOT_ALLOWED)


class TestFingerprintAndFreeze(Base):
    PARAMS = dict(sequence_id="s1", sequence_title="標題", interval_sec=1.0, min_move_m=None)

    def setUp(self):
        super().setUp()
        proj = self.volume.video_root / "p"
        proj.mkdir(parents=True)
        for name in ("a.insv", "x.mp4"):
            (proj / name).write_bytes(b"data")
        self.inputs = prepare.resolve_inputs(self.volume, "p", ["a.insv"], "x.mp4")

    def fp(self, **overrides):
        return prepare.request_fingerprint(self.inputs, {**self.PARAMS, **overrides})

    def test_unset_video_check_values_do_not_change_the_fingerprint(self):
        """沒填新欄位的請求，指紋要和加入這幾個欄位之前相同，既有的輸出資料夾才能續跑。"""
        base = self.fp()
        self.assertEqual(self.fp(expected_duration_sec=None, duration_tolerance_sec=None, expected_timecode=None), base)

    def test_given_video_check_values_change_the_fingerprint(self):
        base = self.fp()
        for key, value in (("expected_duration_sec", 3621.7), ("duration_tolerance_sec", 5.0), ("expected_timecode", "08:02:36:29")):
            with self.subTest(key=key):
                self.assertNotEqual(self.fp(**{key: value}), base)

    def test_same_inputs_give_the_same_fingerprint_and_parameters_change_it(self):
        self.assertEqual(self.fp(), self.fp())
        for key, value in (("sequence_id", "s2"), ("sequence_title", "別的"), ("interval_sec", 2.0), ("min_move_m", 3.0)):
            with self.subTest(key=key):
                self.assertNotEqual(self.fp(), self.fp(**{key: value}))

    def test_changed_video_changes_the_fingerprint(self):
        before = self.fp()
        self.inputs.mp4.write_bytes(b"a different and longer video")  # 大小改變
        self.assertNotEqual(before, self.fp())

    def test_request_status_new_match_and_mismatch(self):
        out = self.inputs.out_dir
        self.assertEqual(prepare.request_status(out, "f1"), "new")
        prepare.write_request(out, "f1", {"project": "p"})
        self.assertEqual(prepare.request_status(out, "f1"), "match")
        self.assertEqual(prepare.request_status(out, "f2"), "mismatch")
        self.assertEqual(self.code_of(prepare.check_request_matches, out, "f2"), PREPARE_PARAMS_MISMATCH)
        prepare.check_request_matches(out, "f1")  # 相符不會拋例外
        self.assertEqual(list(out.glob(".*tmp")), [])  # 沒有留下暫存檔

    def test_corrupt_request_file_counts_as_mismatch(self):
        out = self.inputs.out_dir
        out.mkdir(parents=True)
        (out / "prepare_request.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(prepare.request_status(out, "f1"), "mismatch")

    def test_frozen_output_cannot_be_started_again(self):
        out = self.inputs.out_dir
        prepare.check_not_frozen(out)  # 還沒有輸出：通過
        out.mkdir(parents=True)
        (out / "SHA256SUMS.txt").write_text("x", encoding="utf-8")
        self.assertEqual(self.code_of(prepare.check_not_frozen, out), PREPARE_OUTPUT_FROZEN)


class TestEnvironmentChecks(Base):
    def test_disk_space(self):
        prepare.check_disk_space(self.volume.prepare_root, 0.0)  # 資料夾尚未建立時看最近的上層
        error = self.error_of(prepare.check_disk_space, self.volume.prepare_root, 10 ** 9)
        self.assertEqual(error.code, INSUFFICIENT_DISK_SPACE)
        self.assertEqual(error.http_status, 507)

    def test_missing_tools_are_listed_together(self):
        with patch("src.service.prepare.shutil.which", side_effect=lambda t: None if t != "exiftool" else "/bin/exiftool"):
            error = self.error_of(prepare.check_tools)
        self.assertEqual(error.code, PREPARE_TOOLS_MISSING)
        self.assertEqual(error.details["missing"], ["ffmpeg", "ffprobe"])
        with patch("src.service.prepare.shutil.which", return_value="/bin/x"):
            prepare.check_tools()
            self.assertEqual(prepare.tool_status(), {"ffmpeg": True, "ffprobe": True, "exiftool": True})

    def test_host_path_follows_the_style_of_the_volume_label(self):
        self.assertEqual(prepare.host_path("F:\\vol", "output", "prepare", "p"), "F:\\vol\\output\\prepare\\p")
        self.assertEqual(prepare.host_path("F:/vol/", "output", "prepare", "p"), "F:/vol\\output\\prepare\\p")
        self.assertEqual(prepare.host_path("/srv/vol", "output", "p"), "/srv/vol/output/p")
        self.assertIsNone(prepare.host_path("", "output"))

    def test_preflight_reports_every_check_without_writing_anything(self):
        proj = self.volume.video_root / "p"
        proj.mkdir(parents=True)
        for name in ("a.insv", "x.mp4"):
            (proj / name).write_bytes(b"data")
        inputs = prepare.resolve_inputs(self.volume, "p", ["a.insv"], "x.mp4")
        report = prepare.preflight(self.volume, inputs, "fp", 0.0)
        self.assertEqual(report["request"], "new")
        self.assertFalse(report["frozen"])
        self.assertTrue(report["enough_space"])
        self.assertEqual(report["inputs"]["mp4"], {"name": "x.mp4", "size_bytes": 4})
        self.assertFalse(inputs.out_dir.exists())  # 預演不建立輸出資料夾


class TestDirectionChecks(Base):
    def setUp(self):
        super().setUp()
        self.directory = self.volume.prepare_root / "p" / "geo" / "direction_check"
        self.directory.mkdir(parents=True)
        for name in ("pair1_a_front.jpg", "pair1_a_full.jpg", "pair2_b_front.jpg", "pair10_a_full.jpg"):
            (self.directory / name).write_bytes(b"\xff\xd8" + name.encode())
        # 白名單以外的檔案（報告、其他類型、藏起來的檔案）一律不列出、不服務
        for name in ("notes.md", "pair1_a_front.png", ".secret.jpg", "pair1_c_front.jpg"):
            (self.directory / name).write_bytes(b"x")

    def test_lists_only_whitelisted_names_in_pair_order(self):
        items = prepare.list_direction_checks(self.volume, "p")
        self.assertEqual(
            [(i["pair"], i["role"], i["variant"]) for i in items],
            [(1, "a", "front"), (1, "a", "full"), (2, "b", "front"), (10, "a", "full")],
        )
        self.assertEqual(items[0]["name"], "pair1_a_front.jpg")
        self.assertEqual(items[0]["size_bytes"], len(b"\xff\xd8pair1_a_front.jpg"))

    def test_returns_the_file_path_for_a_whitelisted_name(self):
        path = prepare.direction_check_file(self.volume, "p", "pair1_a_front.jpg")
        self.assertEqual(path, (self.directory / "pair1_a_front.jpg").resolve())

    def test_rejects_names_outside_the_whitelist(self):
        for name in ("notes.md", "..", "../x.jpg", "pair1_a_front.png", ".secret.jpg", "pair1_c_front.jpg", "pair1_a_front.jpg\n"):
            with self.subTest(name=name):
                self.assertEqual(self.code_of(prepare.direction_check_file, self.volume, "p", name), VALIDATION_ERROR)

    def test_missing_file_project_or_folder(self):
        self.assertEqual(self.code_of(prepare.direction_check_file, self.volume, "p", "pair9_a_front.jpg"), BATCH_NOT_FOUND)
        self.assertEqual(self.code_of(prepare.list_direction_checks, self.volume, "nope"), BATCH_NOT_FOUND)
        self.assertEqual(self.code_of(prepare.list_direction_checks, self.volume, "../p"), VALIDATION_ERROR)

    def test_symlinked_file_pointing_outside_is_rejected(self):
        with tempfile.TemporaryDirectory() as other:
            target = Path(other) / "secret.jpg"
            target.write_bytes(b"\xff\xd8secret")
            symlink_or_skip(self, self.directory / "pair3_a_front.jpg", target, directory=False)
            self.assertEqual(self.code_of(prepare.direction_check_file, self.volume, "p", "pair3_a_front.jpg"), PATH_NOT_ALLOWED)

    def test_symlinked_direction_folder_pointing_outside_is_rejected(self):
        with tempfile.TemporaryDirectory() as other:
            (Path(other) / "pair1_a_front.jpg").write_bytes(b"\xff\xd8")
            geo = self.volume.prepare_root / "q" / "geo"
            geo.mkdir(parents=True)
            symlink_or_skip(self, geo / "direction_check", Path(other), directory=True)
            self.assertEqual(self.code_of(prepare.list_direction_checks, self.volume, "q"), PATH_NOT_ALLOWED)


if __name__ == "__main__":
    unittest.main()

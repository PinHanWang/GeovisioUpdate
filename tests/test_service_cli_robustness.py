"""子行程輸出處理的穩健性，與前處理進度輪詢的成本（用假腳本，不連任何服務）。"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from src.service.jobs import executors, prepare_executor
from src.service.jobs.executors import run_cli
from src.service.jobs.progress import NullSink


class Recorder:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def event(self, kind, **data):
        self.events.append((kind, data))


class CliCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.log = self.root / "out.log"

    def script(self, body: str) -> list[str]:
        path = self.root / "child.py"
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        return [sys.executable, str(path)]

    def run_child(self, argv, **kwargs):
        return asyncio.run(run_cli(argv, env=dict(os.environ), sink=kwargs.pop("sink", NullSink()), output_log=self.log, **kwargs))


class TestLongLines(CliCase):
    def test_a_line_longer_than_the_limit_is_split_instead_of_breaking_the_reader(self):
        argv = self.script('''
            import sys
            sys.stdout.write("x" * (3 << 20))   # 3 MiB 沒有換行的輸出（例如沒有換行的進度條）；舊寫法在 1 MiB 就會拋 ValueError
            sys.stdout.write("\\nlast line\\n")
        ''')
        result = self.run_child(argv)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["tail"][-1], "last line")
        longest = max(len(line) for line in result["tail"])
        self.assertLessEqual(longest, executors.MAX_LINE_BYTES + (1 << 16))  # 單行記憶體有上限
        self.assertEqual(sum(len(line) for line in result["tail"][:-1]), 3 << 20)  # 一個字元都沒掉
        self.assertGreaterEqual(len(result["tail"]), 4)  # 被切成多段

    def test_normal_lines_progress_events_and_crlf_are_unchanged(self):
        argv = self.script('''
            import sys
            sys.stdout.write("進度: 10/40 張 | 已用 1.0s\\r\\n")
            sys.stdout.write("進度: 40/40 張 | 已用 4.0s\\n")
            sys.stdout.write("沒有換行的最後一行")
        ''')
        recorder, seen = Recorder(), []
        result = self.run_child(argv, sink=recorder, on_line=seen.append)
        self.assertEqual(seen, ["進度: 10/40 張 | 已用 1.0s", "進度: 40/40 張 | 已用 4.0s", "沒有換行的最後一行"])
        self.assertEqual([d for k, d in recorder.events], [{"done": 10, "total": 40}, {"done": 40, "total": 40}])
        self.assertEqual(Path(result["output_log"]).read_text(encoding="utf-8").splitlines(), seen)

    def test_output_larger_than_the_pipe_buffer_does_not_deadlock(self):
        argv = self.script('''
            import sys
            for i in range(20000):
                print(f"line {i} " + "y" * 60)
        ''')
        result = self.run_child(argv)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["tail"][-1], "line 19999 " + "y" * 60)


class TestChildIsStoppedOnAnyError(CliCase):
    def test_an_exception_in_the_line_callback_terminates_the_child(self):
        heartbeat = self.root / "heartbeat.txt"
        argv = self.script('''
            import os, time
            print("started", flush=True)
            while True:
                with open(os.environ["HEARTBEAT"], "a") as handle:
                    handle.write("x")
                time.sleep(0.05)
        ''')

        def boom(line: str) -> None:
            raise RuntimeError("callback failed")

        async def scenario():
            with patch.dict(os.environ, {"HEARTBEAT": str(heartbeat)}):
                with self.assertRaises(RuntimeError):
                    await run_cli(argv, env=dict(os.environ), sink=NullSink(), output_log=self.log, on_line=boom)
            await asyncio.sleep(0.4)
            first = heartbeat.stat().st_size
            await asyncio.sleep(0.4)
            return first, heartbeat.stat().st_size

        first, second = asyncio.run(scenario())
        self.assertEqual(first, second, "回呼出錯後子行程不應繼續執行")


class TestWatchFrames(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.out = Path(self._tmp.name)
        (self.out / "frames").mkdir()

    def frames(self, count: int) -> None:
        for i in range(1, count + 1):
            (self.out / "frames" / f"pano_{i:06d}.jpg").write_bytes(b"\xff\xd8")

    def watch(self, duration: float, recorder: Recorder, mutate=None):
        async def scenario():
            task = asyncio.create_task(prepare_executor.watch_frames(self.out, recorder, poll_seconds=0.02))
            await asyncio.sleep(duration)
            if mutate:
                mutate()
                await asyncio.sleep(duration)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(scenario())

    def test_the_total_is_parsed_once_not_on_every_poll(self):
        (self.out / "frame_numbers.txt").write_text("# c\n1\n2\n3\n4\n", encoding="utf-8")
        self.frames(2)
        parses = []
        real = prepare_executor._count_frame_numbers

        def counting(path):
            parses.append(1)
            return real(path)

        recorder = Recorder()
        with patch.object(prepare_executor, "_count_frame_numbers", counting):
            self.watch(0.3, recorder)  # 約 15 輪輪詢
        self.assertEqual(len(parses), 1)
        self.assertEqual([d for _, d in recorder.events], [{"done": 2, "total": 4}])  # 沒有變化就不重複送事件

    def test_progress_follows_new_frames_and_a_changed_numbers_file(self):
        (self.out / "frame_numbers.txt").write_text("1\n2\n", encoding="utf-8")
        recorder = Recorder()

        def change():
            self.frames(2)
            (self.out / "frame_numbers.txt").write_text("1\n2\n3\n4\n5\n", encoding="utf-8")

        self.watch(0.15, recorder, mutate=change)
        self.assertEqual([d for _, d in recorder.events][-1], {"done": 2, "total": 5})

    def test_partial_files_and_other_files_are_not_counted(self):
        (self.out / "frame_numbers.txt").write_text("1\n2\n3\n", encoding="utf-8")
        self.frames(1)
        (self.out / "frames" / ".partial_pano_000002.jpg").write_bytes(b"\xff\xd8")
        (self.out / "frames" / "manifest.csv").write_text("x", encoding="utf-8")
        self.assertEqual(prepare_executor._count_frames(self.out / "frames"), 1)

    def test_no_event_before_the_total_is_known(self):
        recorder = Recorder()
        self.frames(3)
        self.watch(0.1, recorder)
        self.assertEqual(recorder.events, [])


if __name__ == "__main__":
    unittest.main()

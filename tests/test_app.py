import os
import platform
import queue
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from simple_ytdlp.app import DownloadJob, SimpleYTDLPApp, check_folder_writable, stop_process_tree


class DownloaderTests(unittest.TestCase):
    def make_app(self, directory: Path) -> SimpleYTDLPApp:
        app = SimpleYTDLPApp.__new__(SimpleYTDLPApp)
        app.paths = SimpleNamespace(downloader_dir=directory / "downloader")
        return app

    def test_build_command_ignores_external_config_and_delimits_url(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(Path(directory))
            downloader = Path(directory) / "yt-dlp.exe"
            downloader.touch()

            with (
                patch.object(app, "find_yt_dlp", return_value=downloader),
                patch.object(app, "find_ffmpeg_dir", return_value=None),
                patch.object(app, "find_deno", return_value=None),
            ):
                command = app.build_command(
                    DownloadJob("https://www.youtube.com/watch?v=NIsGNDjijvI", "video", "best"),
                    Path(directory),
                )

            self.assertIn("--ignore-config", command)
            self.assertEqual(command[-2:], ["--", "https://www.youtube.com/watch?v=NIsGNDjijvI"])

    def test_build_command_configures_bundled_deno(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = self.make_app(root)
            downloader = root / "yt-dlp.exe"
            deno = root / "deno.exe"

            with (
                patch.object(app, "find_yt_dlp", return_value=downloader),
                patch.object(app, "find_ffmpeg_dir", return_value=None),
                patch.object(app, "find_deno", return_value=deno),
            ):
                command = app.build_command(
                    DownloadJob("https://www.youtube.com/watch?v=test", "video", "best"),
                    root,
                )

            option_index = command.index("--js-runtimes")
            self.assertEqual(command[option_index + 1], f"deno:{deno}")

    def test_403_download_failure_triggers_update_retry(self) -> None:
        output = "ERROR: unable to download video data: HTTP Error 403: Forbidden"
        self.assertTrue(SimpleYTDLPApp.should_update_and_retry(output))
        self.assertFalse(SimpleYTDLPApp.should_update_and_retry("ERROR: HTTP Error 403: Forbidden"))
        self.assertFalse(SimpleYTDLPApp.should_update_and_retry("ERROR: unable to download video data"))

    def test_error_summary_returns_last_downloader_error(self) -> None:
        output = "WARNING: first\nERROR: first failure\nERROR: final failure\n"
        self.assertEqual(
            SimpleYTDLPApp.summarize_downloader_error(output),
            "ERROR: final failure",
        )

    def test_update_uses_writable_managed_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = self.make_app(root)
            bundled = root / "bundled" / "yt-dlp.exe"
            bundled.parent.mkdir()
            bundled.write_bytes(b"bundled downloader")
            completed = subprocess.CompletedProcess([], 0, "updated", "")

            with (
                patch.object(app, "bundled_yt_dlp", return_value=bundled),
                patch("simple_ytdlp.app.subprocess.run", return_value=completed) as run,
            ):
                result, managed = app.update_downloader_engine()

            self.assertEqual(result.returncode, 0)
            self.assertEqual(managed.read_bytes(), b"bundled downloader")
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], [str(managed), "-U"])

    def command_for(self, root: Path, mode: str, quality: str) -> list[str]:
        app = self.make_app(root)
        with (
            patch.object(app, "find_yt_dlp", return_value=root / "yt-dlp.exe"),
            patch.object(app, "find_ffmpeg_dir", return_value=None),
            patch.object(app, "find_deno", return_value=None),
        ):
            return app.build_command(DownloadJob("https://example.test/v", mode, quality), root)

    def test_each_type_and_quality_saves_to_its_own_file(self) -> None:
        templates = set()
        for mode in ("video", "audio"):
            for quality in ("best", "small"):
                command = self.command_for(Path("videos"), mode, quality)
                templates.add(command[command.index("-o") + 1])
        self.assertEqual(len(templates), 4)

    def test_downloader_output_is_requested_as_utf8(self) -> None:
        command = self.command_for(Path("videos"), "video", "best")
        self.assertEqual(command[command.index("--encoding") + 1], "utf-8")

    def test_newest_downloader_copy_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = self.make_app(root)
            bundled = root / "bundled.exe"
            bundled.write_bytes(b"bundled")
            managed = app.managed_yt_dlp()
            managed.parent.mkdir()
            managed.write_bytes(b"managed")

            with patch.object(app, "bundled_yt_dlp", return_value=bundled):
                os.utime(bundled, (1000, 1000))
                os.utime(managed, (2000, 2000))
                self.assertEqual(app.find_yt_dlp(), managed)

                os.utime(bundled, (3000, 3000))
                self.assertEqual(app.find_yt_dlp(), bundled)

                completed = subprocess.CompletedProcess([], 0, "", "")
                with patch("simple_ytdlp.app.subprocess.run", return_value=completed):
                    app.update_downloader_engine()
                self.assertEqual(managed.read_bytes(), b"bundled")
                self.assertEqual(app.find_yt_dlp(), managed)

    def run_worker(self, exit_codes: list[int], history_error: OSError | None = None) -> tuple[str, str]:
        app = self.make_app(Path("unused"))
        app.jobs = [DownloadJob(str(code), "video", "best") for code in exit_codes]
        app.message_queue = queue.Queue()
        app.cancel_requested = False

        def fake_command(job: DownloadJob, _save_dir: Path) -> list[str]:
            return [sys.executable, "-c", f"print('ERROR: broken link'); raise SystemExit({job.url})"]

        with (
            patch.object(app, "build_command", fake_command),
            patch.object(app, "append_history", side_effect=history_error),
        ):
            app.download_worker(Path("videos"))
        messages = list(app.message_queue.queue)
        self.assertEqual(messages[-1][0], "done")
        return messages[-1][1]

    def test_failed_downloads_are_not_reported_as_complete(self) -> None:
        outcome, message = self.run_worker([1])
        self.assertEqual(outcome, "failed")
        self.assertNotIn("complete", message.lower())
        self.assertIn("broken link", message)

        outcome, message = self.run_worker([0, 1])
        self.assertEqual(outcome, "partial")
        self.assertIn("1 of 2", message)

        self.assertEqual(self.run_worker([0])[0], "success")

    def test_unwritable_history_does_not_fail_a_saved_download(self) -> None:
        outcome, message = self.run_worker([0], PermissionError(13, "Permission denied"))
        self.assertEqual(outcome, "success")
        self.assertIn("1 of 1", message)

    def test_permission_error_is_explained(self) -> None:
        error = "ERROR: unable to open for writing: [Errno 13] Permission denied: 'clip.mp4.part'"
        message = SimpleYTDLPApp.summarize_downloader_error(error)
        self.assertIn("different save folder", message)
        self.assertIn(error, message)

    def test_folder_write_check(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            check_folder_writable(folder)
            self.assertEqual(list(folder.iterdir()), [])
            with self.assertRaises(OSError):
                check_folder_writable(folder / "missing")

    @unittest.skipUnless(platform.system() == "Windows", "yt-dlp.exe's launcher process is Windows-only")
    def test_stopping_the_launcher_also_stops_its_child(self) -> None:
        child = "import time; print('ready', flush=True); time.sleep(60)"
        launcher = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
        process = subprocess.Popen([sys.executable, "-c", launcher], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(), "ready")
            stop_process_tree(process)
            # The child holds the pipe open, so this only returns once it has gone too.
            process.communicate(timeout=20)
        finally:
            process.kill()
            process.stdout.close()


if __name__ == "__main__":
    unittest.main()

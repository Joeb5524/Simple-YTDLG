import os
import platform
import queue
import subprocess
import sys
import tempfile
import tkinter as tk
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from simple_ytdlp.app import (
    PROGRESS_RE,
    URL_RE,
    DownloadJob,
    SimpleYTDLPApp,
    check_folder_writable,
    download_label,
    friendly_date,
    friendly_eta,
    stop_process_tree,
)
from simple_ytdlp.theme import BANNER_KINDS, DARK, LIGHT, contrast_ratio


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
        self.assertIn("did not work", message)
        self.assertIn("broken link", message)

        outcome, message = self.run_worker([0, 1])
        self.assertEqual(outcome, "partial")
        self.assertIn("1 of 2", message)

        self.assertEqual(self.run_worker([0])[0], "success")

    def test_unwritable_history_does_not_fail_a_saved_download(self) -> None:
        outcome, message = self.run_worker([0], PermissionError(13, "Permission denied"))
        self.assertEqual(outcome, "success")
        self.assertIn("ready", message)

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


class TextTests(unittest.TestCase):
    def test_links_are_split_on_commas_and_lines(self) -> None:
        text = "https://a.test/1,https://a.test/2, https://a.test/3;\nsee https://a.test/v?x=1,2&y=3"
        self.assertEqual(
            URL_RE.findall(text),
            ["https://a.test/1", "https://a.test/2", "https://a.test/3", "https://a.test/v?x=1,2&y=3"],
        )

    def test_progress_line(self) -> None:
        match = PROGRESS_RE.search("[download]  45.2% of  310.00MiB at    2.10MiB/s ETA 01:20")
        self.assertEqual(match.groups(), ("45.2", "01:20"))
        self.assertEqual(PROGRESS_RE.search("[download] 100% of 3.00MiB in 00:00:01").groups(), ("100", None))

    def test_friendly_text(self) -> None:
        self.assertEqual(friendly_eta("00:20"), "less than a minute left")
        self.assertEqual(friendly_eta("01:05"), "about 2 minutes left")
        self.assertEqual(friendly_eta("02:00:00"), "about 2 hours left")
        self.assertEqual(friendly_eta("Unknown"), "")
        today = date(2026, 1, 1)
        self.assertEqual(friendly_date("2026-01-01 09:00:00", today), "Today")
        self.assertEqual(friendly_date("2025-12-31 09:00:00", today), "Yesterday")
        self.assertEqual(friendly_date("nonsense", today), "")

    def test_download_labels(self) -> None:
        self.assertEqual(download_label("", "My_video [a-1_b].mp4"), "My video")
        self.assertEqual(download_label("", "My_video [ab] (audio) (smaller).mp3"), "My video (audio) (smaller)")
        self.assertEqual(download_label("Gran's party", "Gran_s_party [ab] (audio).mp3"), "Gran's party (audio)")
        self.assertEqual(download_label("Gran's party", "Gran_s_party [ab] (smaller).mp4"), "Gran's party (smaller)")

    def test_text_is_readable_in_both_themes(self) -> None:
        for name, c in (("light", LIGHT), ("dark", DARK)):
            pairs = [("text", key) for key in ("window", "card", "field", "button", "button_hover", "accent_tint")]
            pairs += [("subtle", "card"), ("subtle", "field"), ("ok_text", "card"), ("bad_text", "card")]
            pairs += [("on_accent", key) for key in ("accent", "accent_hover", "danger", "danger_hover")]
            pairs += [("text", f"{kind}_bg") for kind in BANNER_KINDS]
            for foreground, background in pairs:
                with self.subTest(theme=name, foreground=foreground, background=background):
                    self.assertGreaterEqual(contrast_ratio(c[foreground], c[background]), 4.5)


class WindowTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        environment = patch.dict(os.environ, {"LOCALAPPDATA": directory.name, "HOME": directory.name})
        environment.start()
        self.addCleanup(environment.stop)
        try:
            self.app = SimpleYTDLPApp()
        except tk.TclError as exc:
            self.skipTest(f"No display available: {exc}")
        self.addCleanup(self.app.destroy)
        for pending in self.app.tk.splitlist(self.app.tk.call("after", "info")):
            self.app.after_cancel(pending)

    def assert_nothing_is_clipped(self) -> None:
        self.app.update()
        waiting = [self.app]
        while waiting:
            widget = waiting.pop()
            waiting.extend(widget.winfo_children())
            if widget.winfo_ismapped() and widget.winfo_class() in ("TButton", "TRadiobutton", "TMenubutton"):
                label = str(widget.cget("text"))
                self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth(), label)
                self.assertGreaterEqual(widget.winfo_height(), widget.winfo_reqheight(), label)
                bottom = widget.winfo_rooty() + widget.winfo_height()
                self.assertLessEqual(bottom, self.app.winfo_rooty() + self.app.winfo_height(), label)

    def test_smallest_window_shows_every_control_in_both_themes(self) -> None:
        width, height = self.app.minsize()
        self.app.geometry(f"{width}x{height}")
        self.app.jobs = [DownloadJob("https://a.test/1", "video", "best")]
        for dark in (False, True):
            self.app.dark_mode_var.set(dark)
            self.app.toggle_dark_mode()
            for running in (False, True):
                with self.subTest(dark=dark, running=running):
                    self.app.set_running(running)
                    self.app.show_banner("error", "Something went wrong.\nTry again.", ("Show Details", print))
                    self.assert_nothing_is_clipped()
                    line_height = self.app.url_text.dlineinfo("1.0")[3]
                    self.assertGreaterEqual(self.app.url_text.winfo_height(), 2 * line_height)

    def test_finishing_keeps_only_links_that_failed(self) -> None:
        self.app.url_text.insert("1.0", "https://a.test/1\nhttps://a.test/2\n")
        self.app.jobs = [
            DownloadJob("https://a.test/1", "video", "best", "Complete", "One [1].mp4"),
            DownloadJob("https://a.test/2", "video", "best", "Failed"),
        ]
        self.app.finish_downloads("partial", "1 of 2 downloads were saved.\n\nPrivate video.\n\nDetails: raw")
        self.assertEqual(self.app.extract_urls(), ["https://a.test/2"])
        self.assertEqual(self.app.banner_kind, "warning")
        self.assertNotIn("raw", self.app.banner_message)

    def test_progress_never_goes_backwards_within_a_download(self) -> None:
        self.app.jobs = [DownloadJob(f"https://a.test/{n}", "video", "best") for n in range(2)]
        self.app.refresh_downloads()
        seen = []
        for index, percent in ((0, 50.0), (0, 100.0), (0, 3.0), (1, None), (1, 40.0)):
            self.app.show_progress(index, percent, "")
            seen.append(self.app.progress_var.get())
        self.assertEqual(seen, [25, 50, 50, 50, 70])

    def test_damaged_history_is_ignored(self) -> None:
        self.app.paths.history_file.write_text('["x", {"url": "https://a.test/1"}]', encoding="utf-8")
        self.app.refresh_downloads()
        self.assertEqual(len(self.app.downloads_tree.get_children()), 1)


if __name__ == "__main__":
    unittest.main()

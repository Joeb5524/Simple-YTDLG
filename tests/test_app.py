import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from simple_ytdlp.app import DownloadJob, SimpleYTDLPApp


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


if __name__ == "__main__":
    unittest.main()

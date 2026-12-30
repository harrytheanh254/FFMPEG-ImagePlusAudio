"""Offline regression tests: no file.io links are redeemed."""
import asyncio
import functools
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import wave
import zipfile

import download_audio as subject


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


def make_audio(path):
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 8000, 16000, "NONE", "not compressed"))
        audio.writeframes(b"\0" * 32000)


class DownloadTests(unittest.TestCase):
    def test_fileio_hosts_and_fragment(self):
        self.assertTrue(subject.is_fileio("https://www.file.io/d/example#key"))
        self.assertTrue(subject.is_fileio("https://file.io/d/example#key"))
        self.assertFalse(subject.is_fileio("https://file.io.example.com/d/x"))
        self.assertFalse(subject.is_fileio("https://example.com/file.io/d/x"))

    def test_actual_curl_and_ffprobe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_audio(root / "source.wav")
            (root / "preview").write_text("<html>not audio</html>")
            handler = functools.partial(QuietHandler, directory=directory)
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                subject.download_audio(base + "/source.wav", root / "input-audio")
                self.assertEqual((root / "input-audio").read_bytes(),
                                 (root / "source.wav").read_bytes())
                with self.assertRaisesRegex(RuntimeError, "no readable audio stream"):
                    subject.download_audio(base + "/preview", root / "invalid")
                self.assertFalse((root / "invalid").exists())
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_archive_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_audio(root / "source.wav")
            with zipfile.ZipFile(root / "single.zip", "w") as archive:
                archive.write(root / "source.wav", "folder/source.wav")
                archive.writestr("readme.txt", "test")
            subject.prepare_audio(root / "single.zip", root / "prepared")
            self.assertEqual((root / "prepared").read_bytes(),
                             (root / "source.wav").read_bytes())
            with zipfile.ZipFile(root / "multiple.zip", "w") as archive:
                archive.write(root / "source.wav", "one.wav")
                archive.write(root / "source.wav", "two.wav")
            with self.assertRaisesRegex(RuntimeError, "exactly one"):
                subject.prepare_audio(root / "multiple.zip", root / "ambiguous")

    def test_fileio_dispatch_preserves_key(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "audio"
            url = "https://www.file.io/d/example?referrer=example#key"
            async def decrypted_download(actual_url, path):
                self.assertEqual(actual_url, url)
                make_audio(path)
            with patch.object(subject, "download_fileio", side_effect=decrypted_download) as call:
                subject.download_audio(url, output)
                call.assert_awaited_once()
            subject.validate_audio(output)
            with self.assertRaisesRegex(RuntimeError, "including the part after #"):
                subject.download_audio("https://file.io/d/example", output)

    def test_browser_download_event_clicks_once_and_preserves_bytes(self):
        # Exercise the Playwright control flow with a simulated DOM/download event.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_audio(root / "browser-download")
            from playwright import async_api

            manager = AsyncMock()
            context = AsyncMock()
            browser = AsyncMock()
            page = MagicMock()
            response = MagicMock()
            response.status = 200
            page.goto = AsyncMock(return_value=response)
            body = MagicMock()
            body.inner_text = AsyncMock(return_value="Your shared file Download")
            page.locator.return_value = body
            choice = MagicMock()
            choice.count = AsyncMock(return_value=1)
            choice.nth.return_value = choice
            choice.is_visible = AsyncMock(return_value=True)
            choice.is_enabled = AsyncMock(return_value=True)
            page.get_by_role.return_value = choice
            page.get_by_text.return_value = choice
            handlers = {}
            page.on.side_effect = lambda event, fn: handlers.update({event: fn})
            def on_page(event, fn):
                if event == "page":
                    handlers["page"] = fn
            context.on = MagicMock(side_effect=on_page)
            async def make_page():
                handlers["page"](page)
                return page
            context.new_page = AsyncMock(side_effect=make_page)
            context.pages = [page]
            context.__aenter__.return_value = context
            browser.new_context = AsyncMock(return_value=context)
            browser.__aenter__.return_value = browser
            playwright = MagicMock()
            playwright.chromium.launch = AsyncMock(return_value=browser)
            manager.__aenter__.return_value = playwright
            download = MagicMock()
            download.path = AsyncMock(return_value=root / "browser-download")
            async def click(**_kwargs):
                handlers["download"](download)
            choice.click = AsyncMock(side_effect=click)
            url = "https://file.io/d/example#secret"
            with patch.object(async_api, "async_playwright", return_value=manager):
                asyncio.run(subject.download_fileio(url, root / "final", timeout_seconds=5))
            page.goto.assert_awaited_once_with(url, wait_until="domcontentloaded", timeout=60000)
            choice.click.assert_awaited_once()
            subject.validate_audio(root / "final")


if __name__ == "__main__":
    unittest.main()

"""Download one audio file for the static-image video workflow."""

import argparse
import asyncio
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
import zipfile


AUDIO_SUFFIXES = {
    ".mp3", ".wav", ".m4a", ".m4b", ".aac", ".flac", ".ogg", ".opus",
    ".wma", ".aif", ".aiff", ".mp4", ".webm", ".mka", ".amr", ".alac",
}
# Prefer individual downloads over a download-all button (which may make a ZIP).
DOWNLOAD_NAMES = (
    re.compile(r"^(?:download|download file|download audio|save file)$", re.I),
    re.compile(r"^download\s+(?!all\b)(?:\d+\s+)?files?\b.*$", re.I),
    re.compile(r"^download\s+.+\.(?:mp3|wav|m4a|m4b|aac|flac|ogg|opus|wma|aiff?|mp4|webm|mka)\b.*$", re.I),
    re.compile(r"^(?:download all\b.*|download(?: all)? as zip\b.*|download files\b.*)$", re.I),
)
EXPIRED_TEXT = re.compile(
    r"(?:this (?:link|transfer|file) (?:has )?(?:expired|been deleted|already been used)|"
    r"(?:link|transfer|file) (?:is no longer available|not found|has expired)|"
    r"file (?:has )?already been downloaded)", re.I
)


def is_fileio(url):
    parsed = urlsplit(url.strip())
    return parsed.scheme.lower() in {"http", "https"} and (
        parsed.hostname or ""
    ).lower() in {"file.io", "www.file.io"}


def validate_audio(path):
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError("Downloaded file is empty.")
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=codec_name", "-of",
         "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True,
    )
    if result.returncode or not result.stdout.strip():
        raise RuntimeError(
            "Downloaded data has no readable audio stream. The link may have "
            "expired, returned a preview/HTML page, or supplied an invalid file."
        )


def prepare_audio(downloaded, output):
    """Rename a valid download or stream one audio member out of a ZIP."""
    if zipfile.is_zipfile(downloaded):
        with zipfile.ZipFile(downloaded) as archive:
            members = [info for info in archive.infolist()
                       if not info.is_dir()
                       and not info.filename.startswith("__MACOSX/")
                       and Path(info.filename).suffix.lower() in AUDIO_SUFFIXES]
            if len(members) != 1:
                raise RuntimeError(
                    "The download is a ZIP but does not contain exactly one "
                    "supported audio file. Share a single audio file."
                )
            with archive.open(members[0]) as source, output.open("wb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
    else:
        shutil.move(str(downloaded), str(output))
    validate_audio(output)


async def download_fileio(url, output, timeout_seconds=14400):
    """Use the website's own browser-side decryption, preserving the URL fragment."""
    from playwright.async_api import async_playwright, Error as BrowserError

    async def transfer():
        async with async_playwright() as playwright:
            # Full Chromium in new headless mode, including service workers.
            browser = await playwright.chromium.launch(
                channel="chromium", headless=True,
                args=["--disable-dev-shm-usage"],
            )
            async with browser:
                context = await browser.new_context(
                    accept_downloads=True,
                    locale="en-US",
                )
                async with context:
                    download_ready = asyncio.get_running_loop().create_future()

                    def on_download(download):
                        if not download_ready.done():
                            download_ready.set_result(download)

                    def watch_page(page):
                        page.on("download", on_download)

                    context.on("page", watch_page)
                    page = await context.new_page()
                    try:
                        response = await page.goto(url, wait_until="domcontentloaded",
                                                   timeout=60000)
                    except BrowserError:
                        # A direct attachment can interrupt navigation while
                        # emitting a valid download event.
                        await asyncio.sleep(1)
                        if not download_ready.done():
                            raise RuntimeError("Could not open the file.io share page.") from None
                        response = None
                    if response and response.status >= 400 and not download_ready.done():
                        raise RuntimeError(
                            f"file.io returned HTTP {response.status}; the link may "
                            "have expired or reached its download limit."
                        )

                    # Give JS time to render the share UI or start a download.
                    # No repeated click or retry: file.io can be single-use.
                    clicked = False
                    start = asyncio.get_running_loop().time()
                    while not download_ready.done() and not clicked:
                        if asyncio.get_running_loop().time() - start > 120:
                            raise RuntimeError("No usable download button appeared on file.io.")
                        for candidate_page in context.pages:
                            try:
                                body = await candidate_page.locator("body").inner_text(timeout=1000)
                                if EXPIRED_TEXT.search(body):
                                    raise RuntimeError(
                                        "file.io says the share is expired, deleted, or already used."
                                    )
                                for pattern in DOWNLOAD_NAMES:
                                    choices = [
                                        candidate_page.get_by_role("button", name=pattern),
                                        candidate_page.get_by_role("link", name=pattern),
                                        candidate_page.get_by_text(pattern, exact=True),
                                    ]
                                    for choice in choices:
                                        for i in range(min(await choice.count(), 20)):
                                            control = choice.nth(i)
                                            if (await control.is_visible()
                                                    and await control.is_enabled()):
                                                # Click at most once, even if
                                                # navigation interrupts the click.
                                                clicked = True
                                                print("file.io download requested; waiting for decryption.",
                                                      flush=True)
                                                try:
                                                    await control.click(timeout=10000)
                                                except BrowserError:
                                                    # The click can start a file
                                                    # transfer before the page changes.
                                                    pass
                                                break
                                        if clicked:
                                            break
                                    if clicked:
                                        break
                            except BrowserError:
                                pass
                            if clicked or download_ready.done():
                                break
                        if not clicked and not download_ready.done():
                            await asyncio.sleep(0.5)

                    download = await download_ready
                    print("Browser started the download; waiting for the file to finish.",
                          flush=True)
                    # path() waits for completion. Moving avoids an extra disk
                    # copy when Chromium and the working directory share a volume.
                    path = Path(await download.path())
                    shutil.move(str(path), str(output))

    try:
        await asyncio.wait_for(transfer(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        raise RuntimeError("file.io download did not finish within 4 hours.") from None
    except BrowserError:
        # Do not include Playwright's raw diagnostics: they can expose the
        # full share URL, including its decryption key.
        raise RuntimeError(
            "Chromium could not complete the file.io download. Check that the "
            "share is still valid and downloads in a normal browser."
        ) from None


def download_direct(url, output):
    subprocess.run(
        ["curl", "--fail", "--location", "--silent", "--show-error",
         "--retry", "4", "--retry-all-errors", "--connect-timeout", "30",
         "--max-time", "14400", "-o", str(output), "--", url],
        check=True,
    )


def download_audio(url, output):
    url = url.strip()
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise RuntimeError("Provide a valid HTTP or HTTPS audio URL.")
    output = output.resolve()
    # Do not leave a partial or unvalidated input-audio behind.
    with tempfile.TemporaryDirectory(prefix=".audio-download-", dir=output.parent) as directory:
        downloaded = Path(directory) / "downloaded"
        prepared = Path(directory) / "prepared"
        if is_fileio(url):
            if not parsed.fragment:
                raise RuntimeError(
                    "file.io shares need the complete link, including the part after #."
                )
            print("Audio source: file.io (browser download).", flush=True)
            asyncio.run(download_fileio(url, downloaded))
        else:
            print("Audio source: direct HTTP download.", flush=True)
            download_direct(url, downloaded)
        prepare_audio(downloaded, prepared)
        os.replace(prepared, output)
    print(f"Audio stream verified; downloaded {output.stat().st_size:,} bytes.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--is-fileio", action="store_true",
                        help="Exit 0 for file.io shares, 1 for other URLs.")
    parser.add_argument("--output", type=Path, default=Path("input-audio"))
    args = parser.parse_args()
    url = os.environ.get("AUDIO_URL", "").strip()
    if args.is_fileio:
        return 0 if is_fileio(url) else 1
    try:
        download_audio(url, args.output)
    except subprocess.CalledProcessError:
        print("::error::Direct audio download failed. Check the URL and its permissions.",
              file=sys.stderr)
        return 1
    except (RuntimeError, OSError, ValueError, zipfile.BadZipFile) as error:
        # Avoid outputting the share URL or fragment from unexpected exceptions.
        msg = str(error) if isinstance(error, RuntimeError) else "Audio download or validation failed."
        print(f"::error::{msg}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

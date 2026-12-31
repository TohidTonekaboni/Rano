#!/usr/bin/env python3
"""Save Farsi captions as <video title>.txt, falling back to English.

Run:      python crawling/farsi_captions.py
          python crawling/farsi_captions.py <channel, playlist or video URL> -o folder
"""
import argparse
import json
import random
import shutil
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import yt_dlp
from yt_dlp.utils import sanitize_filename

# DEFAULT_URL = "https://www.youtube.com/@SalarReviews/videos"
# DEFAULT_URL = "https://www.youtube.com/@SRP.PERFORMANCE/videos"
# DEFAULT_URL = "https://www.youtube.com/@AkharinKhodro/videos"
DEFAULT_URL = "https://www.youtube.com/@asbe-bokhar/videos"
# DEFAULT_URL = "https://www.youtube.com/@khodrobank/videos"

class ExtractionLogger:
    """yt-dlp can return partial metadata after a YouTube sign-in warning."""
    blocked = False
    expired = False

    def debug(self, message):
        pass

    def warning(self, message):
        lower = message.lower()
        if "youtube account cookies are no longer valid" in lower:
            self.expired = True
        elif "sign in to confirm" in lower and "bot" in lower:
            self.blocked = True
        else:
            print(f"WARNING: {message}", file=sys.stderr)

    def error(self, message):
        self.warning(message)


class CaptionSession(ExitStack):
    """Reuse the downloader until YouTube reports rotated browser cookies."""

    def __init__(self, opts):
        super().__init__()
        self.opts = opts
        self.ydl = None

    def extract(self, url):
        logger = self.opts["logger"]
        for attempt in range(2):
            logger.blocked = logger.expired = False
            if self.ydl is None:
                self.ydl = self.enter_context(yt_dlp.YoutubeDL(self.opts.copy()))
            try:
                info = self.ydl.extract_info(url, download=False)
            except yt_dlp.utils.DownloadError:
                if not (logger.blocked or logger.expired):
                    raise
            if logger.expired and not attempt and self.opts.get("cookiesfrombrowser"):
                print("YouTube cookies expired. Reloading browser cookies and retrying once.")
                self.close()
                self.ydl = None
                continue
            if logger.expired or logger.blocked:
                browser = self.opts.get("cookiesfrombrowser", ("chrome",))[0]
                sys.exit(f"YouTube requires fresh sign-in cookies. Confirm playback in {browser}, "
                         f"then rerun with --cookies-from-browser {browser}. "
                         "Saved progress is preserved.")
            return info


def pick_track(info):
    """Prefer Farsi over English, and uploaded tracks over automatic ones."""
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    for language in ("fa", "en"):
        for source in (manual, auto):
            preferred = [language] if source is manual else [language + "-orig", language]
            variants = [key for key in source
                        if key.startswith(language + "-") and key not in preferred]
            for key in preferred + variants:
                for fmt in source.get(key, []):
                    if fmt.get("ext") == "json3" and fmt.get("url"):
                        return fmt["url"]
    return None


def to_text(data):
    """Turn YouTube's json3 captions into plain lines without timestamps."""
    lines = []
    for event in data.get("events", []):
        line = "".join(s.get("utf8", "") for s in event.get("segs", []))
        line = " ".join(line.split())
        if line:
            lines.append(line)
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", nargs="?", default=DEFAULT_URL)
    parser.add_argument("-o", "--output", default="corpus")
    parser.add_argument("--cookies-from-browser", metavar="BROWSER",
                        help="chrome, firefox, edge... (if YouTube blocks you)")
    args = parser.parse_args()

    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    done_file = out / "done.txt"  # finished video IDs, so reruns resume
    done = set(done_file.read_text().split()) if done_file.exists() else set()
    # Old no_captions.txt entries may still have English captions.
    none_file = out / "no_fa_or_en_captions.txt"
    if none_file.exists():
        done |= set(none_file.read_text().split())

    logger = ExtractionLogger()
    opts = {"logger": logger, "quiet": True, "skip_download": True,
            "ignore_no_formats_error": True}
    if shutil.which("node"):
        opts["js_runtimes"] = {"deno": {}, "node": {}}
    if args.cookies_from_browser:
        opts["cookiesfrombrowser"] = (args.cookies_from_browser,)

    with CaptionSession({**opts, "extract_flat": "in_playlist"}) as session:
        listing = session.extract(args.url)
    videos = list(listing.get("entries") or [listing])
    print(f"Found {len(videos)} videos")

    with CaptionSession(opts) as session:
        first_request = True
        for i, video in enumerate(videos, 1):
            vid = video["id"]
            if vid in done:
                continue
            if not first_request:
                time.sleep(random.uniform(3, 7))
            first_request = False
            try:
                info = session.extract(f"https://www.youtube.com/watch?v={vid}")
                title = info.get("title") or vid
                if not any(info.get(k) for k in ("formats", "subtitles", "automatic_captions")):
                    print(f"[{i}/{len(videos)}] Incomplete metadata, will retry: {title}")
                    continue
                track = pick_track(info)
                if not track:
                    print(f"[{i}/{len(videos)}] No Farsi or English captions: {title}")
                    # Record only if YouTube returned other captions, so that
                    # a blocked request is retried on the next run
                    if info.get("subtitles") or info.get("automatic_captions"):
                        with none_file.open("a") as f:
                            f.write(vid + "\n")
                    continue

                text = to_text(json.load(session.ydl.urlopen(track)))
                if not text:
                    print(f"[{i}/{len(videos)}] Empty captions: {title}")
                    continue

                # Persian letters can take 2 bytes; keep the name within OS limits
                name = sanitize_filename(title)[:100].strip() or vid
                path = out / f"{name}.txt"
                # Same title but different text means a different video
                if path.exists() and path.read_text(encoding="utf-8-sig") != text:
                    path = out / f"{name} [{vid}].txt"
                # Write to a temp file first, so an interruption never leaves
                # a half-written .txt. utf-8-sig opens fine in Notepad.
                tmp = out / f"{vid}.part"
                tmp.write_text(text, encoding="utf-8-sig")
                tmp.replace(path)

                with done_file.open("a") as f:
                    f.write(vid + "\n")
                print(f"[{i}/{len(videos)}] Saved: {path.name}")
            except Exception as e:
                print(f"[{i}/{len(videos)}] Failed {vid}: {e}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to continue.")

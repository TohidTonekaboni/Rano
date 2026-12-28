#!/usr/bin/env python3
"""Save the Farsi captions of every video on a YouTube channel as <video title>.txt

Run:      python crawling/farsi_captions.py
          python crawling/farsi_captions.py <channel, playlist or video URL> -o folder
"""
import argparse
import json
import random
import shutil
import sys
import time
from pathlib import Path

import yt_dlp
from yt_dlp.utils import sanitize_filename

DEFAULT_URL = "https://www.youtube.com/@SalarReviews/videos"


class ExtractionLogger:
    """yt-dlp can return partial metadata after a YouTube sign-in warning."""
    blocked = False

    def debug(self, message):
        pass

    def warning(self, message):
        if "sign in to confirm" in message.lower() and "bot" in message.lower():
            self.blocked = True
        else:
            print(f"WARNING: {message}", file=sys.stderr)

    def error(self, message):
        self.warning(message)


def extract(ydl, url, logger):
    logger.blocked = False
    try:
        info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError:
        if not logger.blocked:
            raise
    if logger.blocked:
        sys.exit("YouTube requires sign-in. Stopping without marking this video done. "
                 "Confirm playback in a signed-in browser, then rerun with "
                 "--cookies-from-browser chrome (or your browser name).")
    return info


def pick_track(info):
    """Best Farsi track: uploaded captions, then original auto, then auto-translated."""
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    candidates = [
        (manual, "fa"), (manual, "fa-IR"),
        (auto, "fa-orig"), (auto, "fa"),
    ]
    for source, lang in candidates:
        for fmt in source.get(lang, []):
            if fmt.get("ext") == "json3":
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
    none_file = out / "no_captions.txt"  # delete this file to check them again
    if none_file.exists():
        done |= set(none_file.read_text().split())

    logger = ExtractionLogger()
    opts = {"logger": logger, "quiet": True, "skip_download": True,
            "ignore_no_formats_error": True}
    if shutil.which("node"):
        opts["js_runtimes"] = {"deno": {}, "node": {}}
    if args.cookies_from_browser:
        opts["cookiesfrombrowser"] = (args.cookies_from_browser,)

    with yt_dlp.YoutubeDL({**opts, "extract_flat": "in_playlist"}) as ydl:
        listing = extract(ydl, args.url, logger)
    videos = list(listing.get("entries") or [listing])
    print(f"Found {len(videos)} videos")

    with yt_dlp.YoutubeDL(opts) as ydl:
        first_request = True
        for i, video in enumerate(videos, 1):
            vid = video["id"]
            if vid in done:
                continue
            if not first_request:
                time.sleep(random.uniform(3, 7))
            first_request = False
            try:
                info = extract(ydl, f"https://www.youtube.com/watch?v={vid}", logger)
                title = info.get("title") or vid
                if not any(info.get(k) for k in ("formats", "subtitles", "automatic_captions")):
                    print(f"[{i}/{len(videos)}] Incomplete metadata, will retry: {title}")
                    continue
                track = pick_track(info)
                if not track:
                    print(f"[{i}/{len(videos)}] No Farsi captions: {title}")
                    # Record only if YouTube returned other captions, so that
                    # a blocked request is retried on the next run
                    if info.get("subtitles") or info.get("automatic_captions"):
                        with none_file.open("a") as f:
                            f.write(vid + "\n")
                    continue

                text = to_text(json.load(ydl.urlopen(track)))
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

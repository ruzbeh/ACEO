#!/usr/bin/env python3
"""Record the live landing-page transformation reel into Facebook ad videos.

Points a headless Chrome at headshot-studio's /ad-reel surface and captures
it with the CDP screencast, so the creative is the exact component the
landing page runs rather than a hand-matched rebuild. Frames arrive with
paint timestamps, which are replayed through ffmpeg's concat demuxer and
then resampled to a constant frame rate — recording jitter never reaches
the finished file.

    python3 scripts/render_ad_reel.py --ratio 4x5 --ratio 9x16
    python3 scripts/render_ad_reel.py --variant women --base-url http://localhost:3111

Needs: playwright (with a local Google Chrome) and ffmpeg on PATH.
"""

import argparse
import base64
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

RATIOS = {
    "4x5": {"css": (540, 675), "out": (1080, 1350)},
    "9x16": {"css": (540, 960), "out": (1080, 1920)},
    "1x1": {"css": (540, 540), "out": (1080, 1080)},
}

PHASE_CYCLE_MS = 8500
DEFAULT_STYLES = 2
DEVICE_SCALE = 2
OUTPUT_FPS = 30


def capture_frames(base_url, ratio, variant, seconds, frame_dir):
    css_width, css_height = RATIOS[ratio]["css"]
    url = f"{base_url.rstrip('/')}/ad-reel?ratio={ratio}&variant={variant}"
    frames = []

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        context = browser.new_context(
            viewport={"width": css_width, "height": css_height},
            device_scale_factor=DEVICE_SCALE,
            reduced_motion="no-preference",
        )
        page = context.new_page()
        page.goto(url, wait_until="networkidle")
        page.wait_for_selector(".reel-stage")
        page.wait_for_function(
            "() => [...document.images].every(i => i.complete && i.naturalWidth > 0)"
        )

        session = context.new_cdp_session(page)
        started = time.monotonic()

        def on_frame(event):
            frames.append((time.monotonic() - started, event["data"]))
            try:
                session.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]})
            except Exception:
                pass

        session.on("Page.screencastFrame", on_frame)
        session.send(
            "Page.startScreencast",
            {"format": "jpeg", "quality": 92, "everyNthFrame": 1},
        )
        # The reel only advances while its stage is on screen and the tab is
        # foregrounded, so hold the page open rather than sleeping the browser.
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            page.wait_for_timeout(200)
        session.send("Page.stopScreencast")
        context.close()
        browser.close()

    if not frames:
        raise RuntimeError("screencast produced no frames")

    written = []
    for index, (offset, data) in enumerate(frames):
        path = frame_dir / f"frame_{index:05d}.jpg"
        path.write_bytes(base64.b64decode(data))
        written.append((offset, path))
    return written


def write_concat_list(frames, seconds, list_path):
    lines = []
    for i, (offset, path) in enumerate(frames):
        next_offset = frames[i + 1][0] if i + 1 < len(frames) else seconds
        duration = max(next_offset - offset, 1.0 / 120)
        lines.append(f"file '{path.as_posix()}'")
        lines.append(f"duration {duration:.5f}")
    lines.append(f"file '{frames[-1][1].as_posix()}'")
    list_path.write_text("\n".join(lines) + "\n")


def encode(list_path, ratio, out_path):
    width, height = RATIOS[ratio]["out"]
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(list_path),
            "-vf", f"fps={OUTPUT_FPS},scale={width}:{height}:flags=lanczos,format=yuv420p",
            "-c:v", "libx264", "-profile:v", "high", "-preset", "slow", "-crf", "20",
            "-movflags", "+faststart",
            str(out_path),
        ],
        check=True,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="https://www.headshot-generators.com")
    parser.add_argument("--variant", default="default", choices=["default", "women"])
    parser.add_argument("--ratio", action="append", choices=sorted(RATIOS), default=None)
    parser.add_argument("--styles", type=int, default=DEFAULT_STYLES,
                        help="how many style cycles to record (one cycle is 8.5s)")
    parser.add_argument("--out-dir", default="output/ad_reels")
    args = parser.parse_args()

    if shutil.which("ffmpeg") is None:
        sys.exit("ffmpeg not found on PATH")

    ratios = args.ratio or ["4x5"]
    seconds = args.styles * PHASE_CYCLE_MS / 1000
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    for ratio in ratios:
        out_path = out_dir / f"reel_{args.variant}_{ratio}.mp4"
        print(f"recording {ratio} ({seconds:.1f}s) from {args.base_url} ...", flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            frames = capture_frames(args.base_url, ratio, args.variant, seconds, tmp_dir)
            list_path = tmp_dir / "frames.txt"
            write_concat_list(frames, seconds, list_path)
            encode(list_path, ratio, out_path)
        size_mb = out_path.stat().st_size / 1_000_000
        print(f"  {len(frames)} frames -> {out_path} ({size_mb:.1f} MB)")


if __name__ == "__main__":
    main()

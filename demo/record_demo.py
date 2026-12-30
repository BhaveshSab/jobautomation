"""Record demo/demo-reel.html to a narrated MP4 using a headless Chromium.

Nothing on the desktop is captured: the browser is headless and renders only the
local HTML file, so no personal files, folders or windows can appear in the video.

Narration (demo/_audio/n*.wav, made with the local Windows speech synthesiser)
is laid under the clip and the scene cuts are stretched to fit each line.

Usage:  .venv/Scripts/python.exe demo/record_demo.py
        .venv/Scripts/python.exe demo/record_demo.py --no-narration
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
HTML = HERE / "demo-reel.html"
VOICE = HERE / "_audio"
OUT_DIR = HERE / "_recording"
RAW = HERE / "jobauto-demo.webm"
SILENT = HERE / "jobauto-demo-silent.mp4"
FINAL = HERE / "jobauto-demo.mp4"

W, H = 1600, 900

# animation lengths that are fixed inside play() (ms)
ANIM2 = 5200      # terminal lines
ANIM3 = 4400      # 9 pipeline cards
ANIM4 = 2700      # card hold + approve press
ANIM5 = 3100      # 5 form fields


def ffmpeg() -> str:
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def wav_seconds(p: Path) -> float:
    with wave.open(str(p), "rb") as w:
        return w.getnframes() / float(w.getframerate())


def plan():
    """Return (timing, offsets, total) in milliseconds / seconds."""
    d = [wav_seconds(VOICE / f"n{i}.wav") for i in range(1, 7)]
    gap, lead = 0.55, 0.45

    T2 = max(4200.0, (lead + d[0] + gap) * 1000)                    # end of scene 1
    off2 = T2 + 250
    T3 = max(T2 + ANIM2 + 1200, off2 + d[1] * 1000 + gap * 1000)     # end of scene 2
    off3 = T3 + 250
    T4 = max(T3 + ANIM3 + 2000, off3 + d[2] * 1000 + gap * 1000)
    off4 = T4 + 300
    T5 = max(T4 + ANIM4 + 1200, off4 + d[3] * 1000 + gap * 1000)
    off5 = T5 + 300
    T6 = max(T5 + ANIM5 + 1800, off5 + d[4] * 1000 + gap * 1000)
    off6 = T6 + 300
    total = max(T6 + 3800, off6 + d[5] * 1000 + 900)

    timing = {
        "s1": round(T2),
        "s2": round(T3 - (T2 + ANIM2)),
        "s3": round(T4 - (T3 + ANIM3)),
        "s4pre": 2400,
        "s4hold": round(T5 - (T4 + ANIM4)),
        "s5": round(T6 - (T5 + ANIM5)),
        "s6": round(total - T6),
    }
    offsets = [450, round(off2), round(off3), round(off4), round(off5), round(off6)]
    return timing, offsets, total / 1000.0


def record(timing) -> Path:
    from playwright.sync_api import sync_playwright

    if OUT_DIR.exists():
        shutil.rmtree(OUT_DIR)
    OUT_DIR.mkdir(parents=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--hide-scrollbars", "--force-color-profile=srgb"])
        ctx = browser.new_context(
            viewport={"width": W, "height": H},
            record_video_dir=str(OUT_DIR),
            record_video_size={"width": W, "height": H},
            device_scale_factor=1,
        )
        ctx.add_init_script(f"window.__TIMING = {timing!r};")
        page = ctx.new_page()
        page.goto(HTML.as_uri())
        page.wait_for_function("window.__DONE === true", timeout=180_000)
        page.wait_for_timeout(900)
        page.close()
        ctx.close()
        browser.close()

    vids = sorted(OUT_DIR.glob("*.webm"), key=lambda f: f.stat().st_mtime)
    if not vids:
        raise SystemExit("no video was recorded")
    shutil.copyfile(vids[-1], RAW)
    return RAW


def encode(src: Path, dst: Path, extra_in: list[str] | None = None,
           filter_complex: str | None = None) -> bool:
    cmd = [ffmpeg(), "-y", "-i", str(src)]
    for a in extra_in or []:
        cmd += ["-i", a]
    if filter_complex:
        cmd += ["-filter_complex", filter_complex, "-map", "0:v", "-map", "[aout]",
                "-c:a", "aac", "-b:a", "160k"]
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "20",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dst)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print("ffmpeg failed:\n", r.stderr[-1500:])
        return False
    return True


def main() -> None:
    narrate = "--no-narration" not in sys.argv
    if not narrate:
        timing = {"s1": 4200, "s2": 2600, "s3": 2200, "s4pre": 2400,
                  "s4hold": 3200, "s5": 2000, "s6": 3800}
        raw = record(timing)
        ok = encode(raw, FINAL)
        print("silent video:", FINAL if ok else "ENCODE FAILED")
        return

    timing, offsets, total = plan()
    print("timing:", timing, "planned length", round(total, 1), "s")
    raw = record(timing)
    print("recorded:", raw)

    wavs = [str(VOICE / f"n{i}.wav") for i in range(1, 7)]
    parts = [f"[{i+1}:a]adelay={off}:all=1[a{i}]" for i, off in enumerate(offsets)]
    graph = ";".join(parts) + ";" + "".join(f"[a{i}]" for i in range(6)) \
        + "amix=inputs=6:normalize=0:duration=longest,volume=1.6[aout]"
    if encode(raw, FINAL, extra_in=wavs, filter_complex=graph):
        print("narrated video:", FINAL)
    else:
        print("narrated encode failed; falling back to silent mp4")
        encode(raw, FINAL)

    if encode(raw, SILENT):
        print("silent copy:", SILENT)


if __name__ == "__main__":
    main()

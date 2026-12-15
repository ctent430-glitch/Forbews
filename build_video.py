import base64
import json
import os
import subprocess
from pathlib import Path
import requests

WORKER_JOB_URL = os.environ.get(
    "WORKER_JOB_URL", "https://tutaw-proxy.ctent430.workers.dev/news-job"
)
OUT_DIR = Path("output")
OUT_DIR.mkdir(exist_ok=True)


def run_cmd(cmd):
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\nSTDERR: {res.stderr}")
    return res.stdout


def main():
    print("Fetching news job from Cloudflare Worker...")
    resp = requests.get(WORKER_JOB_URL, timeout=120)
    resp.raise_for_status()
    payload = resp.json()

    if not payload.get("ok"):
        raise RuntimeError(f"Worker returned error: {payload}")

    data = payload["data"]
    image_b64 = payload.get("image_base64", "")
    voice_script = data.get("voice_script", "").strip()
    title = data.get("title", "HeartNews").strip()

    if not voice_script:
        raise RuntimeError("voice_script is empty")

    # 1. Save AI Image
    img_path = OUT_DIR / "news_image.jpg"
    img_bytes = base64.b64decode(image_b64)
    img_path.write_bytes(img_bytes)
    print(f"Saved image: {img_path}")

    # Save JSON data for reference
    (OUT_DIR / "news_data.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 2. Generate Burmese Voice via Edge TTS
    audio_path = OUT_DIR / "voice.mp3"
    voice_name = os.environ.get("EDGE_TTS_VOICE", "my-MM-NilarNeural")
    script_txt = OUT_DIR / "voice_script.txt"
    script_txt.write_text(voice_script, encoding="utf-8")

    print(f"Generating Burmese voice with {voice_name}...")
    run_cmd([
        "edge-tts",
        "--voice", voice_name,
        "--file", str(script_txt),
        "--write-media", str(audio_path),
    ])

    # 3. Get audio duration
    probe_out = run_cmd([
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(audio_path),
    ]).strip()
    duration = max(5.0, float(probe_out))
    print(f"Audio duration: {duration:.2f}s")

    # 4. Render 1080p MP4 with subtle zoom motion
    video_path = OUT_DIR / "heartnews_episode.mp4"
    fps = 30
    total_frames = int(duration * fps)

    vf_filter = (
        f"scale=1920:1080:force_original_aspect_ratio=increase,"
        f"crop=1920:1080,"
        f"zoompan=z='min(zoom+0.0008,1.12)':d={total_frames}:s=1920x1080:fps={fps},"
        f"format=yuv420p"
    )

    print("Rendering MP4 with FFmpeg...")
    run_cmd([
        "ffmpeg", "-y",
        "-loop", "1",
        "-i", str(img_path),
        "-i", str(audio_path),
        "-vf", vf_filter,
        "-t", str(duration),
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "23",
        "-c:a", "aac",
        "-b:a", "128k",
        "-shortest",
        str(video_path),
    ])

    print(f"Done! Video created: {video_path} | Title: {title}")


if __name__ == "__main__":
    main()

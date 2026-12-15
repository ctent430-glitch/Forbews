import base64
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import requests


WORKER_URL = os.getenv("WORKER_URL", "https://tutaw-proxy.ctent430.workers.dev/news-job")
VOICE_NAME = os.getenv("TTS_VOICE", "my-MM-NilarNeural")
FONT_NAME = os.getenv("BURMESE_FONT", "Noto Sans Myanmar")
TARGET_DURATION = float(os.getenv("TARGET_DURATION", "60.0"))


def run_cmd(cmd: list[str]) -> str:
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed ({' '.join(cmd)}):\n{res.stderr}")
    return res.stdout.strip()


def get_media_duration(file_path: str) -> float:
    out = run_cmd([
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        file_path,
    ])
    val = float(out.strip())
    return max(1.0, val)


def format_ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    centis = int(round((seconds - math.floor(seconds)) * 100))
    if centis == 100:
        secs += 1
        centis = 0
    if secs == 60:
        minutes += 1
        secs = 0
    if minutes == 60:
        hours += 1
        minutes = 0
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def split_burmese_lines(subtitles: list[str], voice_script: str) -> list[str]:
    cleaned = [s.strip() for s in (subtitles or []) if s and s.strip()]
    # Expand any overly long subtitle line into shorter, easy-to-read phrases
    expanded: list[str] = []
    source_chunks = cleaned if cleaned else [
        p.strip()
        for p in (voice_script or "")
        .replace("။", "။\n")
        .replace("၊", "၊\n")
        .splitlines()
        if p.strip()
    ]

    for chunk in source_chunks:
        if len(chunk) <= 55:
            expanded.append(chunk)
        else:
            # Split long sentences roughly around spaces/clauses
            words = chunk.split(" ")
            buf = []
            for w in words:
                buf.append(w)
                if len(" ".join(buf)) >= 42:
                    expanded.append(" ".join(buf).strip())
                    buf = []
            if buf:
                expanded.append(" ".join(buf).strip())

    return [x for x in expanded if x] or ["HeartNews သတင်းတင်ဆက်မှု"]


def build_synced_ass(
    subtitles: list[str],
    voice_script: str,
    subtitle_duration: float,
    ass_path: str,
    font_name: str = FONT_NAME,
) -> None:
    lines = split_burmese_lines(subtitles, voice_script)
    total_dur = max(1.0, subtitle_duration)

    weights = [max(4, len(line.replace(" ", ""))) for line in lines]
    total_weight = sum(weights)

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font_name},44,&H00FFFFFF,&H000000FF,&H00000000,&HA0000000,-1,0,0,0,100,100,0,0,3,2,0,2,50,50,34,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events = []
    cursor = 0.0
    for idx, line in enumerate(lines):
        seg_dur = (weights[idx] / total_weight) * total_dur
        start_t = cursor
        end_t = total_dur if idx == len(lines) - 1 else min(total_dur, cursor + seg_dur)
        if end_t > start_t + 0.12:
            safe_text = (
                line.replace("{", "")
                .replace("}", "")
                .replace("\r", " ")
                .replace("\n", " ")
                .strip()
            )
            events.append(
                f"Dialogue: 0,{format_ass_time(start_t)},{format_ass_time(end_t)},Default,,0,0,0,,{safe_text}"
            )
        cursor = end_t

    Path(ass_path).write_text(header + "\n".join(events) + "\n", encoding="utf-8")


def generate_tts(script_text: str, out_mp3: str) -> None:
    text = (script_text or "").strip()
    if not text:
        text = "HeartNews မှ နောက်ဆုံးရ နိုင်ငံတကာသတင်းများကို တင်ဆက်ပေးနေပါသည်။"
    run_cmd([
        "edge-tts",
        "--voice",
        VOICE_NAME,
        "--text",
        text,
        "--write-media",
        out_mp3,
    ])


def save_base64_images(images_b64: list[str], out_dir: Path) -> list[str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    saved_paths = []
    for idx, b64 in enumerate(images_b64):
        if not b64:
            continue
        raw = base64.b64decode(b64)
        img_path = out_dir / f"scene_{idx + 1}.png"
        img_path.write_bytes(raw)
        saved_paths.append(str(img_path))
    return saved_paths


def render_scene_clip(img_path: str, duration: float, out_mp4: str, zoom_in: bool = True) -> None:
    fps = 25
    total_frames = max(25, int(round(duration * fps)))
    if zoom_in:
        zp = f"zoompan=z='min(zoom+0.0008,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={total_frames}:s=1280x720:fps={fps}"
    else:
        zp = f"zoompan=z='if(lte(zoom,1.0),1.15,max(1.0,zoom-0.0008))':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={total_frames}:s=1280x720:fps={fps}"

    run_cmd([
        "ffmpeg",
        "-y",
        "-loop",
        "1",
        "-i",
        img_path,
        "-vf",
        f"scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,{zp},format=yuv420p",
        "-t",
        f"{duration:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "23",
        "-an",
        out_mp4,
    ])


def main() -> None:
    work_dir = Path("build_out")
    work_dir.mkdir(parents=True, exist_ok=True)

    print("Fetching news job from Cloudflare Worker...")
    resp = requests.get(WORKER_URL, timeout=120)
    resp.raise_for_status()
    payload = resp.json()

    if not payload.get("ok"):
        raise RuntimeError(f"Worker returned ok=false: {payload}")

    data = payload.get("data", {})
    voice_script = data.get("voice_script", "")
    subtitles = data.get("subtitles", [])

    images_b64 = payload.get("images_base64") or []
    if not images_b64 and payload.get("image_base64"):
        images_b64 = [payload["image_base64"]]

    image_paths = save_base64_images(images_b64, work_dir / "scenes")
    if not image_paths:
        raise RuntimeError("No images received from Worker")

    raw_audio = str(work_dir / "voice_raw.mp3")
    synced_audio = str(work_dir / "voice_60s.mp3")
    generate_tts(voice_script, raw_audio)

    raw_dur = get_media_duration(raw_audio)
    # Fit or pad/trim audio cleanly to TARGET_DURATION (60s)
    if raw_dur < TARGET_DURATION:
        pad_sec = TARGET_DURATION - raw_dur
        run_cmd([
            "ffmpeg",
            "-y",
            "-i",
            raw_audio,
            "-af",
            f"apad=pad_dur={pad_sec:.3f}",
            "-t",
            f"{TARGET_DURATION:.3f}",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            synced_audio,
        ])
    else:
        # Slightly speed up if longer than 60s so narration finishes within 60s
        tempo = min(1.25, raw_dur / TARGET_DURATION)
        run_cmd([
            "ffmpeg",
            "-y",
            "-i",
            raw_audio,
            "-filter:a",
            f"atempo={tempo:.4f}",
            "-t",
            f"{TARGET_DURATION:.3f}",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            synced_audio,
        ])

    final_dur = get_media_duration(synced_audio)
    # Match subtitle span to actual spoken content length (capped at TARGET_DURATION)
    spoken_span = min(final_dur, raw_dur if raw_dur <= TARGET_DURATION else TARGET_DURATION)
    ass_path = str(work_dir / "subtitles.ass")
    build_synced_ass(subtitles, voice_script, spoken_span, ass_path, FONT_NAME)

    # Render scene clips dividing TARGET_DURATION evenly across available images
    scene_clips = []
    each_dur = final_dur / len(image_paths)
    for idx, img_p in enumerate(image_paths):
        clip_p = str(work_dir / f"clip_{idx + 1}.mp4")
        render_scene_clip(img_p, each_dur, clip_p, zoom_in=(idx % 2 == 0))
        scene_clips.append(clip_p)

    concat_list = work_dir / "clips.txt"
    concat_list.write_text(
        "\n".join(f"file '{Path(c).resolve()}'" for c in scene_clips) + "\n",
        encoding="utf-8",
    )

    merged_video = str(work_dir / "merged_no_sub.mp4")
    run_cmd([
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_list),
        "-c",
        "copy",
        merged_video,
    ])

    final_output = "heartnews_episode.mp4"
    escaped_ass = ass_path.replace("\\", "/").replace(":", "\\:")
    run_cmd([
        "ffmpeg",
        "-y",
        "-i",
        merged_video,
        "-i",
        synced_audio,
        "-vf",
        f"subtitles='{escaped_ass}'",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "22",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        final_output,
    ])

    print(f"Successfully built {final_output} ({final_dur:.1f}s)")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

import base64
import json
import math
import os
import re
import subprocess
from pathlib import Path
import requests

WORKER_JOB_URL = os.environ.get(
    "WORKER_JOB_URL", "https://tutaw-proxy.ctent430.workers.dev/news-job"
)
TARGET_DURATION = float(os.environ.get("TARGET_DURATION", "60.0"))
OUT_DIR = Path("output")
OUT_DIR.mkdir(exist_ok=True)


def run_cmd(cmd):
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\nSTDERR: {res.stderr}")
    return res.stdout


def format_ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = seconds % 60
    return f"{hours}:{minutes:02d}:{secs:05.2f}"


def split_into_subtitle_chunks(script: str, max_chars: int = 42):
    # Split by sentence endings or punctuation first, then chunk by length
    raw_parts = re.split(r"(?<=[။!?\.])\s*|\n+", script.strip())
    chunks = []
    for part in raw_parts:
        part = part.strip()
        if not part:
            continue
        if len(part) <= max_chars:
            chunks.append(part)
        else:
            words = part.split(" ")
            cur = ""
            for w in words:
                test = f"{cur} {w}".strip() if cur else w
                if len(test) <= max_chars:
                    cur = test
                else:
                    if cur:
                        chunks.append(cur)
                    cur = w
            if cur:
                chunks.append(cur)
    return chunks if chunks else [script.strip()]


def build_ass_subtitles(script: str, total_duration: float, ass_path: Path):
    chunks = split_into_subtitle_chunks(script, max_chars=44)
    per_chunk = total_duration / max(1, len(chunks))

    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Noto Sans Myanmar,54,&H00FFFFFF,&H0000FFFF,&H00101010,&H96000000,-1,0,0,0,100,100,0,0,3,2,1,2,80,80,75,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header.strip()]
    for idx, text in enumerate(chunks):
        start_t = idx * per_chunk
        end_t = min(total_duration, (idx + 1) * per_chunk)
        clean_text = text.replace("{", "").replace("}", "").replace("\n", " ")
        lines.append(
            f"Dialogue: 0,{format_ass_time(start_t)},{format_ass_time(end_t)},Default,,0,0,0,,{clean_text}"
        )

    ass_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    print("Fetching news job from Cloudflare Worker...")
    resp = requests.get(WORKER_JOB_URL, timeout=180)
    resp.raise_for_status()
    payload = resp.json()

    if not payload.get("ok"):
        raise RuntimeError(f"Worker returned error: {payload}")

    data = payload.get("data", {})
    voice_script = (data.get("voice_script") or payload.get("voice_script") or "").strip()
    title = (data.get("title") or payload.get("title") or "HeartNews").strip()

    if not voice_script:
        raise RuntimeError("voice_script is empty")

    (OUT_DIR / "news_data.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 1. Collect images (supports images_base64 list or single image_base64)
    images_b64 = payload.get("images_base64") or data.get("images_base64") or []
    if not images_b64:
        single_b64 = payload.get("image_base64") or data.get("image_base64") or ""
        if single_b64:
            images_b64 = [single_b64]

    if not images_b64:
        raise RuntimeError("No image base64 data received from worker")

    img_paths = []
    for i, b64_str in enumerate(images_b64):
        if "," in b64_str and b64_str.strip().startswith("data:"):
            b64_str = b64_str.split(",", 1)[1]
        p = OUT_DIR / f"scene_{i+1}.jpg"
        p.write_bytes(base64.b64decode(b64_str))
        img_paths.append(p)
    print(f"Saved {len(img_paths)} scene image(s).")

    # 2. Generate Burmese Voice via Edge TTS
    raw_audio = OUT_DIR / "voice_raw.mp3"
    voice_name = os.environ.get("EDGE_TTS_VOICE", "my-MM-NilarNeural")
    script_txt = OUT_DIR / "voice_script.txt"
    script_txt.write_text(voice_script, encoding="utf-8")

    print(f"Generating Burmese voice with {voice_name}...")
    run_cmd([
        "edge-tts",
        "--voice", voice_name,
        "--file", str(script_txt),
        "--write-media", str(raw_audio),
    ])

    probe_out = run_cmd([
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(raw_audio),
    ]).strip()
    raw_duration = max(1.0, float(probe_out))
    print(f"Raw TTS duration: {raw_duration:.2f}s | Target duration: {TARGET_DURATION:.2f}s")

    # Adjust audio speed gently if needed so total episode is ~60s without sounding unnatural
    final_audio = OUT_DIR / "voice_60s.mp3"
    tempo = raw_duration / TARGET_DURATION
    # Clamp tempo between 0.85 and 1.25 to keep voice natural
    clamped_tempo = max(0.85, min(1.25, tempo))

    if abs(clamped_tempo - 1.0) > 0.02:
        run_cmd([
            "ffmpeg", "-y",
            "-i", str(raw_audio),
            "-filter:a", f"atempo={clamped_tempo:.4f}",
            "-c:a", "libmp3lame",
            "-b:a", "128k",
            str(final_audio),
        ])
    else:
        final_audio = raw_audio

    # Pad with silence or trim to exact TARGET_DURATION (60s)
    synced_audio = OUT_DIR / "voice_final.mp3"
    run_cmd([
        "ffmpeg", "-y",
        "-i", str(final_audio),
        "-af", f"apad=whole_dur={TARGET_DURATION},atrim=0:{TARGET_DURATION}",
        "-c:a", "libmp3lame",
        "-b:a", "128k",
        str(synced_audio),
    ])

    # 3. Build Burmese subtitles (.ass)
    ass_path = OUT_DIR / "subtitles.ass"
    build_ass_subtitles(voice_script, TARGET_DURATION, ass_path)

    # 4. Build scene clips (each scene gets an equal slice of TARGET_DURATION)
    fps = 30
    num_scenes = len(img_paths)
    scene_duration = TARGET_DURATION / num_scenes
    scene_clips = []

    for idx, img_p in enumerate(img_paths):
        clip_p = OUT_DIR / f"clip_{idx+1}.mp4"
        frames = max(30, int(round(scene_duration * fps)))
        # Alternate subtle zoom-in and pan motion per scene
        if idx % 2 == 0:
            motion = f"zoompan=z='min(zoom+0.001,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=1920x1080:fps={fps}"
        else:
            motion = f"zoompan=z='1.10':x='(iw-iw/zoom)*on/{max(1,frames)}':y='ih/2-(ih/zoom/2)':d={frames}:s=1920x1080:fps={fps}"

        vf_scene = (
            f"scale=1920:1080:force_original_aspect_ratio=increase,"
            f"crop=1920:1080,"
            f"{motion},"
            f"format=yuv420p"
        )
        run_cmd([
            "ffmpeg", "-y",
            "-loop", "1",
            "-i", str(img_p),
            "-vf", vf_scene,
            "-t", f"{scene_duration:.3f}",
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "23",
            "-an",
            str(clip_p),
        ])
        scene_clips.append(clip_p)

    concat_list = OUT_DIR / "clips.txt"
    concat_list.write_text(
        "\n".join([f"file '{c.resolve()}'" for c in scene_clips]) + "\n",
        encoding="utf-8",
    )

    merged_video = OUT_DIR / "merged_no_sub.mp4"
    run_cmd([
        "ffmpeg", "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_list),
        "-t", f"{TARGET_DURATION:.3f}",
        "-c:v", "copy",
        str(merged_video),
    ])

    # 5. Burn Burmese subtitles + attach 60s audio -> final 1080p MP4
    final_video = OUT_DIR / "heartnews_episode.mp4"
    ass_escaped = str(ass_path.resolve()).replace("\\", "/").replace(":", "\\:")

    run_cmd([
        "ffmpeg", "-y",
        "-i", str(merged_video),
        "-i", str(synced_audio),
        "-vf", f"subtitles='{ass_escaped}'",
        "-t", f"{TARGET_DURATION:.3f}",
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "22",
        "-c:a", "aac",
        "-b:a", "128k",
        "-movflags", "+faststart",
        str(final_video),
    ])

    print(f"Done! 60s video with subtitles created: {final_video} | Title: {title}")


if __name__ == "__main__":
    main()

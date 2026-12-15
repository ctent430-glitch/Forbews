import base64
import json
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


def split_sentences_burmese(script: str):
    # Split cleanly at Burmese/English sentence delimiters while preserving meaning
    parts = re.split(r"(?<=[။!?\.])\s*|\n+", script.strip())
    sentences = []
    for p in parts:
        p = re.sub(r"\s+", " ", p).strip()
        if not p:
            continue
        if len(p) <= 48:
            sentences.append(p)
        else:
            # Break long sentences on commas/spaces into readable phrases
            subparts = re.split(r"(?<=[၊,])\s*", p)
            cur = ""
            for sp in subparts:
                sp = sp.strip()
                if not sp:
                    continue
                if len(cur) + len(sp) + 1 <= 48:
                    cur = f"{cur} {sp}".strip()
                else:
                    if cur:
                        sentences.append(cur)
                    if len(sp) <= 48:
                        cur = sp
                    else:
                        words = sp.split(" ")
                        cur = ""
                        for w in words:
                            test = f"{cur} {w}".strip()
                            if len(test) <= 48:
                                cur = test
                            else:
                                if cur:
                                    sentences.append(cur)
                                cur = w
            if cur:
                sentences.append(cur)
    return sentences if sentences else [script.strip()]


def build_synced_ass_subtitles(script: str, total_duration: float, ass_path: Path):
    chunks = split_sentences_burmese(script)
    weights = [max(1, len(c)) for c in chunks]
    total_weight = sum(weights)

    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Noto Sans Myanmar,52,&H00FFFFFF,&H0000FFFF,&H00101010,&HA0000000,-1,0,0,0,100,100,0,0,3,2,1,2,90,90,70,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header.strip()]
    cursor = 0.0
    for idx, (text, w) in enumerate(zip(chunks, weights)):
        seg_dur = (w / total_weight) * total_duration
        start_t = cursor
        end_t = total_duration if idx == len(chunks) - 1 else min(total_duration, cursor + seg_dur)
        clean_text = text.replace("{", "").replace("}", "").strip()
        lines.append(
            f"Dialogue: 0,{format_ass_time(start_t)},{format_ass_time(end_t)},Default,,0,0,0,,{clean_text}"
        )
        cursor = end_t

    ass_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def extract_images_base64(payload: dict, data: dict):
    candidates = []
    for container in (payload, data):
        if not isinstance(container, dict):
            continue
        for key in ("images_base64", "images", "scene_images_base64"):
            val = container.get(key)
            if isinstance(val, list) and val:
                candidates.extend(val)
        if not candidates:
            single = container.get("image_base64")
            if isinstance(single, str) and single.strip():
                candidates.append(single.strip())
    cleaned = []
    for item in candidates:
        if isinstance(item, str) and item.strip():
            s = item.strip()
            if "," in s and s.startswith("data:"):
                s = s.split(",", 1)[1]
            cleaned.append(s)
    return cleaned


def main():
    print("Fetching news job from Cloudflare Worker...")
    resp = requests.get(WORKER_JOB_URL, timeout=180)
    resp.raise_for_status()
    payload = resp.json()

    if not payload.get("ok"):
        raise RuntimeError(f"Worker returned error: {payload}")

    data = payload.get("data", {}) if isinstance(payload.get("data"), dict) else {}
    voice_script = (
        data.get("voice_script")
        or payload.get("voice_script")
        or data.get("script")
        or ""
    ).strip()
    title = (data.get("title") or payload.get("title") or "HeartNews").strip()

    if not voice_script:
        raise RuntimeError("voice_script is empty")

    (OUT_DIR / "news_data.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    images_b64 = extract_images_base64(payload, data)
    if not images_b64:
        raise RuntimeError("No image base64 data received from worker")

    img_paths = []
    for i, b64_str in enumerate(images_b64):
        p = OUT_DIR / f"scene_{i+1}.jpg"
        p.write_bytes(base64.b64decode(b64_str))
        img_paths.append(p)
    print(f"Saved {len(img_paths)} scene image(s).")

    # Generate Burmese Voice via Edge TTS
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

    # Fit audio to TARGET_DURATION (60s) cleanly
    final_audio = OUT_DIR / "voice_final.mp3"
    if raw_duration > TARGET_DURATION + 1.0:
        # Speed up slightly so full news is heard within 60s
        ratio = raw_duration / TARGET_DURATION
        atempo_filters = []
        while ratio > 2.0:
            atempo_filters.append("atempo=2.0")
            ratio /= 2.0
        atempo_filters.append(f"atempo={min(2.0, max(0.5, ratio)):.4f}")
        run_cmd([
            "ffmpeg", "-y",
            "-i", str(raw_audio),
            "-filter:a", ",".join(atempo_filters),
            "-t", f"{TARGET_DURATION:.3f}",
            "-c:a", "libmp3lame",
            "-b:a", "128k",
            str(final_audio),
        ])
    else:
        run_cmd([
            "ffmpeg", "-y",
            "-i", str(raw_audio),
            "-af", f"apad=whole_dur={TARGET_DURATION},atrim=0:{TARGET_DURATION}",
            "-c:a", "libmp3lame",
            "-b:a", "128k",
            str(final_audio),
        ])

    # Build subtitles matched to TARGET_DURATION (60s)
    ass_path = OUT_DIR / "subtitles.ass"
    build_synced_ass_subtitles(voice_script, TARGET_DURATION, ass_path)

    # Render each scene clip with distinct camera motion
    fps = 30
    num_scenes = len(img_paths)
    scene_duration = TARGET_DURATION / num_scenes
    scene_clips = []

    for idx, img_p in enumerate(img_paths):
        clip_p = OUT_DIR / f"clip_{idx+1}.mp4"
        frames = max(30, int(round(scene_duration * fps)))
        mode = idx % 3
        if mode == 0:
            motion = f"zoompan=z='min(zoom+0.0012,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=1920x1080:fps={fps}"
        elif mode == 1:
            motion = f"zoompan=z='1.12':x='(iw-iw/zoom)*on/{max(1,frames)}':y='ih/2-(ih/zoom/2)':d={frames}:s=1920x1080:fps={fps}"
        else:
            motion = f"zoompan=z='1.12':x='(iw-iw/zoom)*(1-on/{max(1,frames)})':y='ih/3-(ih/zoom/3)':d={frames}:s=1920x1080:fps={fps}"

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

    final_video = OUT_DIR / "heartnews_episode.mp4"
    ass_escaped = str(ass_path.resolve()).replace("\\", "/").replace(":", "\\:")

    run_cmd([
        "ffmpeg", "-y",
        "-i", str(merged_video),
        "-i", str(final_audio),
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

    print(f"Done! Created 60s video: {final_video} | Scenes: {num_scenes} | Title: {title}")


if __name__ == "__main__":
    main()

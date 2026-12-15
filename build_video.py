import base64
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

import requests


WORKER_URL = (
    os.getenv("WORKER_URL")
    or os.getenv("WORKER_JOB_URL")
    or "https://tutaw-proxy.ctent430.workers.dev/news-job"
)
VOICE_NAME = os.getenv("TTS_VOICE") or os.getenv("EDGE_TTS_VOICE") or "my-MM-NilarNeural"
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
    return max(0.05, float(out.strip()))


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


def clean_ass_text(text: str) -> str:
    return (
        (text or "")
        .replace("{", "")
        .replace("}", "")
        .replace("\r", " ")
        .replace("\n", " ")
        .strip()
    )


def normalize_subtitle_lines(subtitles: list[str], voice_script: str) -> list[str]:
    raw_lines = [clean_ass_text(s) for s in (subtitles or []) if clean_ass_text(s)]
    if not raw_lines and voice_script:
        raw_lines = [
            clean_ass_text(p)
            for p in voice_script.replace("။", "။\n")
            .replace("၊", "၊\n")
            .splitlines()
            if clean_ass_text(p)
        ]

    lines: list[str] = []
    for item in raw_lines:
        if len(item) <= 38:
            lines.append(item)
        else:
            words = item.split(" ")
            buf: list[str] = []
            for w in words:
                candidate = (" ".join(buf + [w])).strip()
                if len(candidate) > 36 and buf:
                    lines.append(" ".join(buf).strip())
                    buf = [w]
                else:
                    buf.append(w)
            if buf:
                lines.append(" ".join(buf).strip())

    # If still very few lines (e.g. < 8), split long lines further by spaces
    while len(lines) < 8:
        longest_idx = max(range(len(lines)), key=lambda i: len(lines[i]))
        target = lines[longest_idx]
        parts = target.split(" ")
        if len(parts) < 2:
            break
        mid = len(parts) // 2
        left = " ".join(parts[:mid]).strip()
        right = " ".join(parts[mid:]).strip()
        if left and right:
            lines[longest_idx : longest_idx + 1] = [left, right]
        else:
            break

    return [x for x in lines if x] or ["HeartNews သတင်းတင်ဆက်မှု"]


def build_per_line_audio_and_ass(
    lines: list[str],
    news_title: str,
    audio_dir: Path,
    merged_audio_path: str,
    ass_path: str,
    target_duration: float,
    font_name: str = FONT_NAME,
) -> float:
    audio_dir.mkdir(parents=True, exist_ok=True)
    part_files: list[str] = []
    part_durations: list[float] = []

    for idx, line in enumerate(lines):
        part_mp3 = str(audio_dir / f"line_{idx:03d}.mp3")
        run_cmd([
            "edge-tts",
            "--voice",
            VOICE_NAME,
            "--text",
            line,
            "--write-media",
            part_mp3,
        ])
        dur = get_media_duration(part_mp3)
        part_files.append(part_mp3)
        part_durations.append(dur)

    total_raw_speech = sum(part_durations)
    if total_raw_speech > target_duration and total_raw_speech > 0:
        tempo = min(1.25, total_raw_speech / target_duration)
        scaled_files: list[str] = []
        scaled_durations: list[float] = []
        for idx, pf in enumerate(part_files):
            sf = str(audio_dir / f"line_{idx:03d}_fast.mp3")
            run_cmd([
                "ffmpeg",
                "-y",
                "-i",
                pf,
                "-filter:a",
                f"atempo={tempo:.4f}",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "128k",
                sf,
            ])
            scaled_files.append(sf)
            scaled_durations.append(get_media_duration(sf))
        part_files = scaled_files
        part_durations = scaled_durations

    concat_txt = audio_dir / "audio_concat.txt"
    concat_txt.write_text(
        "\n".join(f"file '{Path(p).resolve()}'" for p in part_files) + "\n",
        encoding="utf-8",
    )
    joined_mp3 = str(audio_dir / "joined_speech.mp3")
    run_cmd([
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_txt),
        "-c:a",
        "libmp3lame",
        "-b:a",
        "128k",
        joined_mp3,
    ])

    joined_dur = get_media_duration(joined_mp3)
    if joined_dur < target_duration:
        pad_sec = target_duration - joined_dur
        run_cmd([
            "ffmpeg",
            "-y",
            "-i",
            joined_mp3,
            "-af",
            f"apad=pad_dur={pad_sec:.3f}",
            "-t",
            f"{target_duration:.3f}",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            merged_audio_path,
        ])
    else:
        run_cmd([
            "ffmpeg",
            "-y",
            "-i",
            joined_mp3,
            "-t",
            f"{target_duration:.3f}",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            merged_audio_path,
        ])

    # ASS Header with styles for:
    # 1) Default: Bottom animated Burmese subtitles
    # 2) Badge: Top-left red/crimson HeartNews badge
    # 3) Headline: Top-left/next-to-badge dark glass headline banner
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font_name},43,&H00FFFFFF,&H000000FF,&H00090C14,&HC8080D18,-1,0,0,0,100,100,0,0,3,3,0,2,56,56,42,1
Style: Badge,{font_name},24,&H00FFFFFF,&H000000FF,&H001818C8,&HF01818C8,-1,0,0,0,100,100,1,0,3,2,0,7,36,36,34,1
Style: Headline,{font_name},26,&H00FFFFFF,&H000000FF,&H0010141D,&HD810141D,-1,0,0,0,100,100,0,0,3,2,0,7,205,40,34,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events: list[str] = []

    clean_title = clean_ass_text(news_title)
    if len(clean_title) > 54:
        clean_title = clean_title[:51].rstrip() + "..."
    if not clean_title:
        clean_title = "နိုင်ငံတကာ သတင်းအကျဉ်းချုပ်"

    banner_end = format_ass_time(target_duration)
    events.append(
        f"Dialogue: 2,0:00:00.00,{banner_end},Badge,,0,0,0,,{{\\fad(250,250)\\move(36,22,36,34,0,350)}}HEART NEWS"
    )
    events.append(
        f"Dialogue: 2,0:00:00.15,{banner_end},Headline,,0,0,0,,{{\\fad(300,250)\\move(235,34,205,34,0,400)}}{clean_title}"
    )

    cursor = 0.0
    for idx, (line, seg_dur) in enumerate(zip(lines, part_durations)):
        start_t = cursor
        end_t = min(target_duration, cursor + seg_dur)
        if idx == len(lines) - 1:
            end_t = min(target_duration, max(end_t, start_t + 1.5))
        if end_t - start_t >= 0.15:
            fade_ms = min(130, int(((end_t - start_t) * 1000) * 0.25))
            anim_tag = f"{{\\fad({fade_ms},{fade_ms})\\fscx104\\fscy104\\t(0,160,\\fscx100\\fscy100)}}"
            events.append(
                f"Dialogue: 0,{format_ass_time(start_t)},{format_ass_time(end_t)},Default,,0,0,0,,{anim_tag}{line}"
            )
        cursor = end_t

    Path(ass_path).write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return get_media_duration(merged_audio_path)


def save_base64_images(images_b64: list[str], out_dir: Path) -> list[str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: list[str] = []
    for idx, b64 in enumerate(images_b64):
        if not b64:
            continue
        raw = base64.b64decode(b64)
        p = out_dir / f"scene_{idx + 1}.png"
        p.write_bytes(raw)
        saved.append(str(p))
    return saved


def render_pro_scene(img_path: str, duration: float, out_mp4: str, scene_index: int) -> None:
    fps = 25
    total_frames = max(25, int(round(duration * fps)))

    mode = scene_index % 3
    if mode == 0:
        motion = (
            f"zoompan=z='min(zoom+0.0009,1.16)':"
            f"x='iw/2-(iw/zoom/2)+sin(on/25)*14':"
            f"y='ih/2-(ih/zoom/2)':d={total_frames}:s=1280x720:fps={fps}"
        )
    elif mode == 1:
        motion = (
            f"zoompan=z='1.13':"
            f"x='(iw-iw/zoom)*(0.5+0.35*cos(on/{max(25, total_frames)}*3.14159))':"
            f"y='(ih-ih/zoom)*0.45':d={total_frames}:s=1280x720:fps={fps}"
        )
    else:
        motion = (
            f"zoompan=z='if(lte(zoom,1.0),1.16,max(1.0,zoom-0.0008))':"
            f"x='iw/2-(iw/zoom/2)':"
            f"y='ih/2-(ih/zoom/2)+cos(on/30)*10':d={total_frames}:s=1280x720:fps={fps}"
        )

    grade = (
        f"scale=1400:788:force_original_aspect_ratio=increase,crop=1400:788,"
        f"{motion},"
        f"eq=contrast=1.06:brightness=0.01:saturation=1.12,"
        f"vignette=PI/5,"
        f"drawbox=x=0:y=0:w=1280:h=24:color=black@0.75:t=fill,"
        f"drawbox=x=0:y=696:w=1280:h=24:color=black@0.75:t=fill,"
        f"format=yuv420p"
    )

    run_cmd([
        "ffmpeg",
        "-y",
        "-loop",
        "1",
        "-i",
        img_path,
        "-vf",
        grade,
        "-t",
        f"{duration:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "21",
        "-an",
        out_mp4,
    ])


def merge_scenes_with_xfade(scene_clips: list[str], out_mp4: str, fade_sec: float = 0.5) -> None:
    if len(scene_clips) == 1:
        shutil.copyfile(scene_clips[0], out_mp4)
        return

    inputs: list[str] = []
    durations: list[float] = []
    for c in scene_clips:
        inputs.extend(["-i", c])
        durations.append(get_media_duration(c))

    filter_parts: list[str] = []
    prev_label = "[0:v]"
    accumulated = durations[0]

    for idx in range(1, len(scene_clips)):
        offset = max(0.1, accumulated - fade_sec)
        next_label = f"[v{idx}]"
        transition = "fade" if idx % 2 == 1 else "smoothleft"
        filter_parts.append(
            f"{prev_label}[{idx}:v]xfade=transition={transition}:duration={fade_sec:.2f}:offset={offset:.2f}{next_label}"
        )
        prev_label = next_label
        accumulated = offset + durations[idx]

    filter_complex = ";".join(filter_parts) + f",{prev_label.strip('[]')}fps=25,format=yuv420p[vout]"

    run_cmd([
        "ffmpeg",
        "-y",
        *inputs,
        "-filter_complex",
        filter_complex,
        "-map",
        "[vout]",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "21",
        "-an",
        out_mp4,
    ])


def main() -> None:
    work_dir = Path("build_out")
    work_dir.mkdir(parents=True, exist_ok=True)

    print(f"Fetching news job from: {WORKER_URL}")
    resp = requests.get(WORKER_URL, timeout=120)
    resp.raise_for_status()
    payload = resp.json()

    if not payload.get("ok"):
        raise RuntimeError(f"Worker returned ok=false: {payload}")

    data = payload.get("data", {})
    news_title = data.get("title") or payload.get("source", {}).get("title") or ""
    voice_script = data.get("voice_script", "")
    subtitles = data.get("subtitles", [])

    images_b64 = payload.get("images_base64") or []
    if not images_b64 and payload.get("image_base64"):
        images_b64 = [payload["image_base64"]]

    image_paths = save_base64_images(images_b64, work_dir / "scenes")
    if not image_paths:
        raise RuntimeError("No images received from Worker")

    lines = normalize_subtitle_lines(subtitles, voice_script)
    merged_audio = str(work_dir / "voice_synced.mp3")
    ass_path = str(work_dir / "subtitles.ass")

    final_dur = build_per_line_audio_and_ass(
        lines=lines,
        news_title=news_title,
        audio_dir=work_dir / "tts_parts",
        merged_audio_path=merged_audio,
        ass_path=ass_path,
        target_duration=TARGET_DURATION,
        font_name=FONT_NAME,
    )

    fade_sec = 0.5
    n_scenes = len(image_paths)
    total_overlap = fade_sec * max(0, n_scenes - 1)
    each_clip_dur = (TARGET_DURATION + total_overlap) / n_scenes

    scene_clips: list[str] = []
    for idx, img_p in enumerate(image_paths):
        clip_p = str(work_dir / f"scene_{idx + 1}.mp4")
        render_pro_scene(img_p, each_clip_dur, clip_p, scene_index=idx)
        scene_clips.append(clip_p)

    merged_video = str(work_dir / "merged_scenes.mp4")
    merge_scenes_with_xfade(scene_clips, merged_video, fade_sec=fade_sec)

    final_output = "heartnews_episode.mp4"
    escaped_ass = ass_path.replace("\\", "/").replace(":", "\\:")

    run_cmd([
        "ffmpeg",
        "-y",
        "-i",
        merged_video,
        "-i",
        merged_audio,
        "-vf",
        f"subtitles='{escaped_ass}'",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-t",
        f"{TARGET_DURATION:.3f}",
        final_output,
    ])

    print(f"Successfully built {final_output} ({final_dur:.1f}s)")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

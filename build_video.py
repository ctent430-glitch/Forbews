import argparse
import base64
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

import requests


DEFAULT_WORKER_URL = (
    os.getenv("WORKER_URL")
    or os.getenv("WORKER_JOB_URL")
    or "https://tutaw-proxy.ctent430.workers.dev/news-job"
)
DEFAULT_VOICE = os.getenv("TTS_VOICE") or os.getenv("EDGE_TTS_VOICE") or "my-MM-NilarNeural"
DEFAULT_FONT = os.getenv("BURMESE_FONT", "Noto Sans Myanmar")
DEFAULT_FONTS_DIR = os.getenv("FONTS_DIR", "/usr/share/fonts")
DEFAULT_DURATION = float(os.getenv("TARGET_DURATION", "60.0"))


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


def normalize_subtitle_lines(subtitles: list[str], voice_script: str, min_lines: int = 10) -> list[str]:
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
        if len(item) <= 36:
            lines.append(item)
        else:
            words = item.split(" ")
            buf: list[str] = []
            for w in words:
                candidate = (" ".join(buf + [w])).strip()
                if len(candidate) > 34 and buf:
                    lines.append(" ".join(buf).strip())
                    buf = [w]
                else:
                    buf.append(w)
            if buf:
                lines.append(" ".join(buf).strip())

    while len(lines) < min_lines and lines:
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


def create_click_sfx(out_wav: str) -> None:
    expr = (
        "if(lt(t,0.018),"
        "(sin(2*PI*2400*t)*exp(-t*380)*0.85 + sin(2*PI*980*t)*exp(-t*220)*0.45 + sin(2*PI*160*t)*exp(-t*140)*0.55),"
        "0)"
    )
    run_cmd([
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"aevalsrc='{expr}':s=44100:d=0.06",
        "-af",
        "highpass=f=120,lowpass=f=7500,volume=1.6",
        "-c:a",
        "pcm_s16le",
        out_wav,
    ])


def build_synced_audio_and_ass(
    lines: list[str],
    news_title: str,
    transition_times: list[float],
    audio_dir: Path,
    merged_audio_path: str,
    ass_path: str,
    target_duration: float,
    voice_name: str,
    font_name: str,
) -> float:
    audio_dir.mkdir(parents=True, exist_ok=True)
    part_files: list[str] = []
    part_durations: list[float] = []

    for idx, line in enumerate(lines):
        part_mp3 = str(audio_dir / f"line_{idx:03d}.mp3")
        run_cmd([
            "edge-tts",
            "--voice",
            voice_name,
            "--text",
            line,
            "--write-media",
            part_mp3,
        ])
        part_files.append(part_mp3)
        part_durations.append(get_media_duration(part_mp3))

    total_raw_speech = sum(part_durations)
    if total_raw_speech > target_duration and total_raw_speech > 0:
        tempo = min(1.22, total_raw_speech / target_duration)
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

    actual_speech_end = min(target_duration, get_media_duration(joined_mp3))

    click_wav = str(audio_dir / "click_sfx.wav")
    create_click_sfx(click_wav)

    bed_mp3 = str(audio_dir / "speech_bed.mp3")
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
            bed_mp3,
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
            bed_mp3,
        ])

    if transition_times:
        inputs = ["-i", bed_mp3]
        filter_nodes = ["[0:a]volume=1.0[a0]"]
        mix_labels = ["[a0]"]
        for idx, t_sec in enumerate(transition_times):
            delay_ms = max(0, int(round(t_sec * 1000)))
            inputs.extend(["-i", click_wav])
            lbl = f"[sfx{idx}]"
            filter_nodes.append(f"[{idx + 1}:a]adelay={delay_ms}|{delay_ms},volume=1.25{lbl}")
            mix_labels.append(lbl)

        filter_nodes.append(
            f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:dropout_transition=0[aout]"
        )
        run_cmd([
            "ffmpeg",
            "-y",
            *inputs,
            "-filter_complex",
            ";".join(filter_nodes),
            "-map",
            "[aout]",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            "-t",
            f"{target_duration:.3f}",
            merged_audio_path,
        ])
    else:
        shutil.copyfile(bed_mp3, merged_audio_path)

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font_name},44,&H00FFFFFF,&H005CE1FF,&H00090604,&HC8140A06,-1,0,0,0,100,100,0,0,3,3,0,2,54,54,48,1
Style: AccentSub,{font_name},44,&H0066E6FF,&H00FFFFFF,&H00090604,&HD2180C08,-1,0,0,0,100,100,0,0,3,3,0,2,54,54,48,1
Style: Badge,{font_name},23,&H0066E6FF,&H00FFFFFF,&H001E1ED8,&HF01E1ED8,-1,0,0,0,100,100,1,0,3,2,0,7,32,32,32,1
Style: Headline,{font_name},25,&H00FFFFFF,&H0066E6FF,&H00120B08,&HDC1C100A,-1,0,0,0,100,100,0,0,3,2,0,7,198,36,32,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events: list[str] = []

    clean_title = clean_ass_text(news_title)
    if len(clean_title) > 68:
        clean_title = clean_title[:65].rstrip() + "..."
    if not clean_title:
        clean_title = "နိုင်ငံတကာ သတင်းအကျဉ်းချုပ်"

    banner_end = format_ass_time(target_duration)
    events.append(
        f"Dialogue: 2,0:00:00.00,{banner_end},Badge,,0,0,0,,{{\\fad(220,250)\\fscx110\\fscy110\\t(0,220,\\fscx100\\fscy100)\\t(220,1200,\\fscx103\\fscy103)\\t(1200,2200,\\fscx100\\fscy100)}}HEART NEWS"
    )
    events.append(
        f"Dialogue: 2,0:00:00.12,{banner_end},Headline,,0,0,0,,{{\\fad(260,250)\\move(235,32,198,32,0,380)}}{clean_title}"
    )

    cursor = 0.0
    total_lines = len(lines)
    for idx, (line, seg_dur) in enumerate(zip(lines, part_durations)):
        start_t = cursor
        if start_t >= actual_speech_end - 0.08:
            break
        end_t = min(actual_speech_end, cursor + seg_dur)
        if idx == total_lines - 1:
            end_t = min(target_duration, max(end_t, actual_speech_end))
        if end_t - start_t >= 0.14:
            fade_ms = min(120, int(((end_t - start_t) * 1000) * 0.22))
            style_name = "AccentSub" if idx % 3 == 1 else "Default"
            slide_y = 56 if idx % 2 == 0 else 44
            anim_tag = (
                f"{{\\fad({fade_ms},{fade_ms})"
                f"\\move(640,{slide_y},640,48,0,160)"
                f"\\fscx108\\fscy108\\t(0,160,\\fscx100\\fscy100)}} "
            ).rstrip()
            events.append(
                f"Dialogue: 0,{format_ass_time(start_t)},{format_ass_time(end_t)},{style_name},,0,0,0,,{anim_tag}{line}"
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

    mode = scene_index % 4
    if mode == 0:
        motion = (
            f"zoompan=z='min(zoom+0.0014,1.22)':"
            f"x='iw/2-(iw/zoom/2)+sin(on/18)*22':"
            f"y='ih/2-(ih/zoom/2)+cos(on/24)*10':d={total_frames}:s=1280x720:fps={fps}"
        )
    elif mode == 1:
        motion = (
            f"zoompan=z='1.18':"
            f"x='(iw-iw/zoom)*(0.5+0.42*sin(on/{max(25, total_frames)}*6.28318))':"
            f"y='(ih-ih/zoom)*(0.5+0.15*cos(on/20))':d={total_frames}:s=1280x720:fps={fps}"
        )
    elif mode == 2:
        motion = (
            f"zoompan=z='if(lte(zoom,1.0),1.22,max(1.0,zoom-0.0013))':"
            f"x='iw/2-(iw/zoom/2)+cos(on/20)*16':"
            f"y='ih/2-(ih/zoom/2)+sin(on/22)*14':d={total_frames}:s=1280x720:fps={fps}"
        )
    else:
        motion = (
            f"zoompan=z='min(1.05+on/{max(25, total_frames)}*0.16,1.21)':"
            f"x='(iw-iw/zoom)*(0.35+0.3*cos(on/25))':"
            f"y='(ih-ih/zoom)*(0.35+0.3*sin(on/25))':d={total_frames}:s=1280x720:fps={fps}"
        )

    sweep_x = "mod(t*420,1600)-320"
    scan_y = "mod(t*190,720)"
    grade = (
        f"scale=1480:832:force_original_aspect_ratio=increase,crop=1480:832,"
        f"{motion},"
        f"eq=contrast=1.08:brightness=0.015:saturation=1.16,"
        f"drawbox=x='{sweep_x}':y=0:w=180:h=720:color=white@0.06:t=fill,"
        f"drawbox=x=0:y='{scan_y}':w=1280:h=3:color=#38bdf8@0.12:t=fill,"
        f"vignette=PI/5,"
        f"drawbox=x=0:y=0:w=1280:h=20:color=black@0.82:t=fill,"
        f"drawbox=x=0:y=700:w=1280:h=20:color=black@0.82:t=fill,"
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


def merge_scenes_with_xfade(
    scene_clips: list[str], out_mp4: str, fade_sec: float = 0.25
) -> list[float]:
    if len(scene_clips) == 1:
        shutil.copyfile(scene_clips[0], out_mp4)
        return []

    inputs: list[str] = []
    durations: list[float] = []
    for c in scene_clips:
        inputs.extend(["-i", c])
        durations.append(get_media_duration(c))

    filter_parts: list[str] = []
    transition_offsets: list[float] = []
    prev_label = "[0:v]"
    accumulated = durations[0]

    for idx in range(1, len(scene_clips)):
        offset = max(0.1, accumulated - fade_sec)
        transition_offsets.append(round(offset, 3))
        next_label = f"[v{idx}]"
        transition = "fade" if idx % 2 == 1 else "slideleft"
        filter_parts.append(
            f"{prev_label}[{idx}:v]xfade=transition={transition}:duration={fade_sec:.2f}:offset={offset:.2f}{next_label}"
        )
        prev_label = next_label
        accumulated = offset + durations[idx]

    filter_complex = ";".join(filter_parts) + f";{prev_label}fps=25,format=yuv420p[vout]"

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

    return transition_offsets


def build_episode(
    worker_url: str = DEFAULT_WORKER_URL,
    voice_name: str = DEFAULT_VOICE,
    font_name: str = DEFAULT_FONT,
    fonts_dir: str = DEFAULT_FONTS_DIR,
    target_duration: float = DEFAULT_DURATION,
    output_path: str = "heartnews_episode.mp4",
    work_dir_path: str = "build_out",
) -> str:
    work_dir = Path(work_dir_path)
    work_dir.mkdir(parents=True, exist_ok=True)

    print(f"Fetching news job from: {worker_url}")
    resp = requests.get(worker_url, timeout=180)
    if resp.status_code != 200:
        raise RuntimeError(f"Worker HTTP {resp.status_code}: {resp.text[:1500]}")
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

    fade_sec = 0.25
    n_scenes = len(image_paths)
    total_overlap = fade_sec * max(0, n_scenes - 1)
    each_clip_dur = (target_duration + total_overlap) / n_scenes

    scene_clips: list[str] = []
    for idx, img_p in enumerate(image_paths):
        clip_p = str(work_dir / f"scene_{idx + 1}.mp4")
        render_pro_scene(img_p, each_clip_dur, clip_p, scene_index=idx)
        scene_clips.append(clip_p)

    merged_video = str(work_dir / "merged_scenes.mp4")
    transition_times = merge_scenes_with_xfade(scene_clips, merged_video, fade_sec=fade_sec)

    lines = normalize_subtitle_lines(subtitles, voice_script)
    merged_audio = str(work_dir / "voice_synced.mp3")
    ass_path = str(work_dir / "subtitles.ass")

    final_dur = build_synced_audio_and_ass(
        lines=lines,
        news_title=news_title,
        transition_times=transition_times,
        audio_dir=work_dir / "tts_parts",
        merged_audio_path=merged_audio,
        ass_path=ass_path,
        target_duration=target_duration,
        voice_name=voice_name,
        font_name=font_name,
    )

    escaped_ass = ass_path.replace("\\", "/").replace(":", "\\:")
    sub_filter = f"subtitles='{escaped_ass}'"
    if fonts_dir and Path(fonts_dir).exists():
        escaped_fonts = str(fonts_dir).replace("\\", "/").replace(":", "\\:")
        sub_filter = f"{sub_filter}:fontsdir={escaped_fonts}"

    prog_w = f"max(12,min(1280,1280*t/{max(1.0, target_duration):.3f}))"
    motion_vf = (
        f"drawbox=x=0:y=696:w=1280:h=4:color=#1e293b@0.85:t=fill,"
        f"drawbox=x=0:y=696:w='{prog_w}':h=4:color=#facc15@0.95:t=fill,"
        f"{sub_filter}"
    )

    run_cmd([
        "ffmpeg",
        "-y",
        "-i",
        merged_video,
        "-i",
        merged_audio,
        "-vf",
        motion_vf,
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
        f"{target_duration:.3f}",
        output_path,
    ])

    print(f"Successfully built {output_path} ({final_dur:.1f}s)")
    return output_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Render HeartNews video using skill editing rules.")
    parser.add_argument("--worker-url", default=DEFAULT_WORKER_URL)
    parser.add_argument("--voice", default=DEFAULT_VOICE)
    parser.add_argument("--font", default=DEFAULT_FONT)
    parser.add_argument("--fonts-dir", default=DEFAULT_FONTS_DIR)
    parser.add_argument("--duration", type=float, default=DEFAULT_DURATION)
    parser.add_argument("--output", default="heartnews_episode.mp4")
    parser.add_argument("--work-dir", default="build_out")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    build_episode(
        worker_url=args.worker_url,
        voice_name=args.voice,
        font_name=args.font,
        fonts_dir=args.fonts_dir,
        target_duration=args.duration,
        output_path=args.output,
        work_dir_path=args.work_dir,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

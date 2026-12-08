"""The ffmpeg argument recipes: one function per operation, pure list builders.

Moved out of bot.py without changes. Nothing here runs a process; the runner
and the encoder paths stay in bot.py.
"""
ASPECTS = {
    "9:16": (720, 1280),
    "1:1": (720, 720),
    "16:9": (1280, 720),
    "4:5": (720, 900),
}


def args_mp4(inp, out):
    # cap the width: a 256 MB host cannot encode 1080p in one thread
    return ["-i", inp, "-vf", "scale='min(1280,iw)':-2",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", out]


def args_audio(inp, out, codec="libmp3lame", bitrate="128k", extra=None):
    a = ["-i", inp, "-vn", "-c:a", codec, "-b:a", bitrate]
    if extra:
        a += extra
    return a + [out]


def args_aspect(inp, out, ratio):
    w, h = ASPECTS[ratio]
    vf = (f"scale={w}:{h}:force_original_aspect_ratio=increase,"
          f"crop={w}:{h}")
    return ["-i", inp, "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "26", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", out]


def args_frame(inp, out, t):
    return ["-ss", str(t), "-i", inp, "-frames:v", "1", "-q:v", "2", out]


def args_gif(inp, out, start, dur, width=480):
    return ["-ss", str(start), "-t", str(dur), "-i", inp,
            "-vf", f"fps=12,scale={width}:-1:flags=lanczos", "-loop", "0", out]


def args_merge(video, audio, out):
    return ["-i", video, "-i", audio, "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-shortest",
            "-movflags", "+faststart", out]


def args_mute(inp, out):
    return ["-i", inp, "-c:v", "copy", "-an", out]


def args_rotate(inp, out, deg):
    vf = {90: "transpose=1", 180: "transpose=1,transpose=1", 270: "transpose=2"}[deg]
    return ["-i", inp, "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "26", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", out]


# --------------------------------------------------------------------------
# keyboards
# --------------------------------------------------------------------------


def args_speed(inp, out, factor):
    return ["-i", inp, "-filter_complex",
            f"[0:v]setpts=PTS/{factor}[v];[0:a]atempo={factor}[a]",
            "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "26", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", out]


def args_trim(inp, out, start, dur, kind):
    a = ["-ss", str(start), "-i", inp, "-t", str(dur)]
    if kind == "video":
        a += ["-vf", "scale='min(1280,iw)':-2",
              "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
              "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k"]
    else:
        a += ["-vn", "-c:a", "libmp3lame", "-b:a", "128k"]
    return a + ["-movflags", "+faststart", out]


def args_voice(inp, out):
    return ["-i", inp, "-vn", "-c:a", "libopus", "-b:a", "48k", "-ar", "48000",
            "-ac", "1", out]


def args_compress(inp, out):
    return ["-i", inp,
            "-vf", "scale='min(1280,iw)':-2",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart", out]

"""对本地成品作只读检测。输出采样事实，不代替审美验收。"""
import argparse
import json
import math
from pathlib import Path
import subprocess
import sys


def run(*args):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                          check=True, timeout=45).stdout


def inspect(path, video=False):
    if not path.is_file():
        raise ValueError("需要本地媒体文件")
    source = str(path.resolve())
    formats = "mov,matroska,webm,avi,png_pipe,jpeg_pipe,webp_pipe,bmp_pipe,gif"
    options = ["-v", "error", "-protocol_whitelist", "file", "-format_whitelist", formats]
    data = json.loads(run("ffprobe", *options, "-show_streams", "-show_format",
                          "-of", "json", source))
    streams = data.get("streams", [])
    stream = next((s for s in streams if s["codec_type"] == "video"
                   and not s.get("disposition", {}).get("attached_pic")), None)
    if not stream:
        raise ValueError("没有可审核的画面")
    duration = float(data["format"].get("duration", 0))
    if video and (not math.isfinite(duration) or duration <= 0):
        raise ValueError("视频时长无效")
    result = dict(width=stream["width"], height=stream["height"], duration=duration,
                  codec=stream["codec_name"], fps=stream.get("avg_frame_rate"),
                  audio=any(s["codec_type"] == "audio" for s in streams), samples=[])
    # 顺序解码整段视频，避免仅首帧有效的损坏文件通过抽样。
    if video:
        run("ffmpeg", *options, "-xerror", "-i", source, "-map", f'0:{stream["index"]}',
            "-map", "0:a?", "-f", "null", "-")
    rate = stream.get("avg_frame_rate", "0/0").split("/")
    interval = int(rate[1]) / max(1, int(rate[0]))
    times = [max(0, duration - interval) * i / 4 for i in range(5)] if video else [0]
    previous = None
    for t in times:
        pixels = run("ffmpeg", *options, "-xerror", "-noautorotate", "-i", source,
                     "-ss", str(t), "-map", f'0:{stream["index"]}', "-frames:v", "1",
                     "-vf", "scale=96:96", "-pix_fmt", "rgba", "-f", "rawvideo", "-")
        if len(pixels) != 96 * 96 * 4:
            raise ValueError(f"无法解码 {t:.3f} 秒的画面")
        alpha = pixels[3::4]
        light = [(54*r + 183*g + 19*b) // 256
                 for r, g, b in zip(pixels[::4], pixels[1::4], pixels[2::4])]
        sample = dict(seconds=round(t, 4), alpha_range=[min(alpha), max(alpha)],
                      transparent_fraction=alpha.count(0) / len(alpha),
                      mean_luma=round(sum(light) / len(light), 2))
        if previous is not None:
            sample["mean_luma_change"] = round(
                sum(abs(a-b) for a, b in zip(previous, light)) / len(light), 2)
        result["samples"].append(sample)
        previous = light
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--video", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(inspect(args.file, args.video), allow_nan=False))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(f"检测未完成，请人工复核：{exc}")

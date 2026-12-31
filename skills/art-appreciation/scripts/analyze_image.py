"""Measure a local image without writing to it."""
import argparse
import json

from PIL import Image, ImageOps


class CropError(ValueError):
    """The requested statistics area is outside the artwork or empty."""


def add_crop_argument(parser):
    parser.add_argument("--crop", nargs=4, type=int, metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"),
                        help="仅统计校正方向后的原图像素框，右、下边界不包含在内")


def flattened(image):
    image.thumbnail((1800, 1800))
    rgba = image.convert("RGBA")
    preview = Image.new("RGB", image.size, "white")
    preview.paste(rgba, mask=rgba.getchannel("A"))
    return preview


def analyze(path, crop=None):
    with Image.open(path, formats=("PNG", "JPEG", "WEBP")) as source:
        if source.width * source.height > 40_000_000:
            raise ValueError("图片过大，请提供不超过 4000 万像素的副本")
        image = ImageOps.exif_transpose(source)
        size = image.size
        if crop is not None:
            if (len(crop) != 4 or any(type(v) is not int for v in crop)
                    or not 0 <= crop[0] < crop[2] <= image.width
                    or not 0 <= crop[1] < crop[3] <= image.height):
                raise CropError(f"裁剪框无效，请检查左、上、右、下边界，原图尺寸为 {size}")
            # Crop before downsampling so interface pixels cannot bleed into the sample.
            sample = flattened(image.crop(crop))
        preview = flattened(image)
    if crop is None:
        sample = preview.copy()
    sample.thumbnail((400, 400))
    indexed = sample.quantize(colors=6)
    rgb = indexed.getpalette()
    palette = []
    for count, i in sorted(indexed.getcolors(), reverse=True):
        color = "#" + bytes(rgb[i*3:i*3+3]).hex().upper()
        palette.append((color, round(count * 100 / (sample.width * sample.height), 1)))
    hist = sample.convert("L").histogram()
    levels = [round(sum(hist[i:j]) * 100 / sum(hist), 1)
              for i, j in [(0, 85), (85, 170), (170, 256)]]
    stats = dict(size=size, palette=palette, dark_mid_light=levels)
    if crop is not None:
        stats["crop"] = list(crop)
    return preview, stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("image")
    add_crop_argument(parser)
    args = parser.parse_args()
    try:
        print(json.dumps(analyze(args.image, args.crop)[1]))
    except CropError as exc:
        parser.error(str(exc))

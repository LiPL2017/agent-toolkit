"""Measure a local image without writing to it."""
import argparse
import json

from PIL import Image, ImageOps


def analyze(path):
    with Image.open(path, formats=("PNG", "JPEG", "WEBP")) as source:
        if source.width * source.height > 40_000_000:
            raise ValueError("图片过大，请提供不超过 4000 万像素的副本")
        image = ImageOps.exif_transpose(source)
        size = image.size
        image.thumbnail((1800, 1800))
        rgba = image.convert("RGBA")
        preview = Image.new("RGB", image.size, "white")
        preview.paste(rgba, mask=rgba.getchannel("A"))
    preview.info.clear()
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
    return preview, dict(size=size, palette=palette, dark_mid_light=levels)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("image")
    print(json.dumps(analyze(parser.parse_args().image)[1]))

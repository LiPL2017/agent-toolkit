"""Build a self-contained report from host observations and local measurements."""
import argparse
import base64
from html import escape
from io import BytesIO
import json
import math
from pathlib import Path
from string import Template

from analyze_image import CropError, add_crop_argument, analyze

ROOT = Path(__file__).resolve().parents[1]


def validate(data):
    def check(ok, field):
        if not ok:
            raise ValueError("请检查报告字段 " + field)

    def fields(obj, required, optional):
        check(isinstance(obj, dict) and required <= obj.keys()
              and obj.keys() <= required | optional, str(sorted(required)))
        for key in required - {"findings"}:
            check(isinstance(obj[key], str) and obj[key].strip(), key)

    fields(data, {"title", "summary", "experiment", "findings"}, {"questions", "prompt"})
    items = data["findings"]
    check(isinstance(items, list) and 3 <= len(items) <= 6, "findings")
    for item in items:
        fields(item, {"topic", "observation", "effect", "practice"}, {"point"})
        if "point" in item:
            p = item["point"]
            check(isinstance(p, list) and len(p) == 2 and all(
                type(n) in (int, float) and 0 <= n <= 100 and math.isfinite(n)
                for n in p), "point")
    questions = data.get("questions", [])
    check(isinstance(questions, list) and all(isinstance(q, str) and q.strip()
                                             for q in questions), "questions")
    if "prompt" in data:
        check(isinstance(data["prompt"], str) and data["prompt"].strip(), "prompt")


def render(path, data, crop=None):
    validate(data)
    image, stats = analyze(path, crop)
    buf = BytesIO()
    image.save(buf, format="PNG")
    marks, cards = [], []
    for i, item in enumerate(data["findings"], 1):
        if "point" in item:
            x, y = item["point"]
            marks.append(f'<a href="#f{i}" style="left:{x}%;top:{y}%">{i}</a>')
        card = f'<article id="f{i}"><h2>{i} · {escape(item["topic"])}</h2>'
        for key, label in [("observation", "看哪里"), ("effect", "为什么有效"),
                           ("practice", "自己试试")]:
            card += f'<b>{label}</b><p>{escape(item[key])}</p>'
        cards.append(card + "</article>")
    extra = ""
    if data.get("questions"):
        extra = "<h2>还不能确定</h2>" + "".join(
            f"<p>{escape(q)}</p>" for q in data["questions"])
    if "prompt" in data:
        extra += "<h2>复现提示词</h2><p>" + escape(data["prompt"]) + "</p>"
    palette = "".join(f'<div><i style="background:{c}"></i>{c}<br>{pct}%</div>'
                      for c, pct in stats["palette"])
    template = Template((ROOT / "templates/report.html").read_text(encoding="utf-8"))
    return template.substitute(
        title=escape(data["title"]), summary=escape(data["summary"]),
        experiment=escape(data["experiment"]), extra=extra,
        image=base64.b64encode(buf.getvalue()).decode("ascii"),
        marks="".join(marks), cards="".join(cards), palette=palette,
        scope=("仅统计框内像素（左、上、右、下）" + str(stats["crop"]) + " · "
               if "crop" in stats else ""),
        size=" × ".join(map(str, stats["size"])),
        levels=" / ".join(f"{v}%" for v in stats["dark_mid_light"]))


def generate(image, source, output, crop=None):
    html = render(image, json.loads(Path(source).read_text(encoding="utf-8")), crop)
    with Path(output).open("x", encoding="utf-8") as stream:
        stream.write(html)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("image", "source", "output"):
        parser.add_argument(name)
    add_crop_argument(parser)
    args = parser.parse_args()
    try:
        generate(args.image, args.source, args.output, args.crop)
    except CropError as exc:
        parser.error(str(exc))

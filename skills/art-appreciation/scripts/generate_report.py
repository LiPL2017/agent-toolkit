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
    marks, cards, choices, tabs, rules = [], [], [], [], []

    def panel(key, label, content):
        checked = " checked" if key == "overview" else ""
        choices.append(f'<input type="radio" name="reading" id="{key}"'
                       f' aria-label="{label}" aria-controls="panel-{key}"{checked}>')
        tabs.append(f'<label for="{key}">{label}</label>')
        cards.append(f'<article id="panel-{key}">{content}</article>')
        rules.append(f'#{key}:checked ~ section #panel-{key} {{display:block}}'
                     f'#{key}:checked ~ * label[for="{key}"] {{background:#6446d8;color:white}}'
                     f'#{key}:focus-visible ~ section label[for="{key}"] {{outline:3px solid #231268}}')

    panel("overview", "整体", "<h2>先看整体</h2><p>" + escape(data["summary"]) + "</p>")
    for i, item in enumerate(data["findings"], 1):
        topic = escape(item["topic"])
        if "point" in item:
            x, y = item["point"]
            marks.append(f'<label for="f{i}" title="{topic}" '
                         f'style="left:{x}%;top:{y}%">{i}</label>')
            rules.append(f'#f{i}:checked ~ aside figure label[for="f{i}"] '
                         '{box-shadow:0 0 0 6px #ffffff66,0 2px 12px #19104299;z-index:2}')
        card = f'<h2>{i} · {topic}</h2>'
        for key, label in [("observation", "看哪里"), ("effect", "为什么有效"),
                           ("practice", "自己试试")]:
            card += f'<b>{label}</b><p>{escape(item[key])}</p>'
        panel(f"f{i}", str(i), card)
    panel("experiment", "练习", "<h2>换个画法会怎样？</h2><p>"
          + escape(data["experiment"]) + "</p>")
    if data.get("questions"):
        panel("questions", "疑问", "<h2>还不能确定</h2>" + "".join(
            f"<p>{escape(q)}</p>" for q in data["questions"]))
    if "prompt" in data:
        panel("prompt", "提示词", "<h2>复现提示词</h2><p>" + escape(data["prompt"]) + "</p>")
    palette = "".join(f'<div><i style="background:{c}"></i>{c}<br>{pct}%</div>'
                      for c, pct in stats["palette"])
    scope = ("仅统计框内像素（左、上、右、下）" + str(stats["crop"]) + " · "
             if "crop" in stats else "")
    size = " × ".join(map(str, stats["size"]))
    levels = " / ".join(f"{v}%" for v in stats["dark_mid_light"])
    panel("colors", "色板", f'<h2>代表色与面积估计</h2><div class="colors">{palette}</div>'
          f'<b>暗 / 中 / 亮</b><p>{levels}</p><small>原图 {size} · {scope}'
          '按缩略图统计，透明处以白底合成。灰度分段为 0–84、85–169、170–255。</small>')
    template = Template((ROOT / "templates/report.html").read_text(encoding="utf-8"))
    return template.substitute(
        title=escape(data["title"]), rules="\n".join(rules),
        choices="".join(choices), tabs="".join(tabs),
        hint="点击图中编号查看解读" if marks else "选择编号查看解读",
        image=base64.b64encode(buf.getvalue()).decode("ascii"),
        marks="".join(marks), cards="".join(cards))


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

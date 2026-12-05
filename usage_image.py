"""Create an importable HubX quota snapshot. Requires Pillow >= 10.1."""
import argparse
from datetime import datetime
from pathlib import Path
import re

from PIL import Image, ImageDraw, ImageFont

from hmhub import claude, codex


def draw_row(draw, y, title, report, labels, accent):
    draw.text((14, y), title, font=ImageFont.load_default(size=24), fill=accent)
    values = re.findall(r"(?:primary|secondary|5h|7d) (--|[0-9.]+%)", report)
    sample = re.search(r"\(sample ([^)]+)\)", report)
    if sample:
        draw.text((304, y + 5), sample[1], font=ImageFont.load_default(size=17),
                  fill="#bdc9d7", anchor="rt")
    for x, label, value in zip((14, 164), labels, (values + ["--", "--"])[:2]):
        draw.text((x, y + 34), f"{label}  {value}", font=ImageFont.load_default(size=17),
                  fill="white")
        draw.rectangle((x, y + 59, x + 132, y + 64), fill="#354657")
        if value.endswith("%"):
            width = round(132 * float(value[:-1]) / 100)
            if width:
                draw.rectangle((x, y + 59, x + width - 1, y + 64), fill=accent)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="use explicitly labelled sample values")
    parser.add_argument("--output", type=Path, default=Path("usage.png"))
    args = parser.parse_args()
    reports = ("primary 32% secondary 9%", "5h 48% 7d 16%") if args.demo else (codex(), claude())
    image = Image.new("RGB", (320, 180), "#101923")
    draw = ImageDraw.Draw(image)
    draw_row(draw, 4, "Codex", reports[0], ("Primary", "Secondary"), "#69e3c3")
    draw_row(draw, 80, "Claude Code", reports[1], ("5h", "7d"), "#ffb185")
    footer = "DEMO - sample values" if args.demo else "Used %  |  Snapshot " + datetime.now().strftime("%H:%M")
    draw.text((14, 155), footer, font=ImageFont.load_default(size=15), fill="#bdc9d7")
    image.save(args.output, format="PNG")
    print(args.output.resolve())


if __name__ == "__main__":
    main()

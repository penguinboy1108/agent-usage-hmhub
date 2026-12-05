"""Render Codex and Claude quota usage as a 320x170 HubX image."""

from __future__ import annotations

import argparse
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from hmhub import all_usage


WIDTH = 320
HEIGHT = 170


@lru_cache(maxsize=None)
def _font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    names = ["seguisb.ttf", "arialbd.ttf"] if bold else ["segoeui.ttf", "arial.ttf"]
    fonts = Path("C:/Windows/Fonts")
    for name in names:
        try:
            return ImageFont.truetype(fonts / name, size=size)
        except OSError:
            pass
    return ImageFont.load_default(size=size)


def display_percent(value: Any) -> int | None:
    """Whole-percent precision shared by the screen and the change signature."""
    return None if value is None else int(round(float(value)))


def _percent(value: Any) -> str:
    shown = display_percent(value)
    return "--" if shown is None else f"{shown}%"


def _sample(item: dict[str, Any]) -> str:
    value = item.get("sample_time")
    if not value:
        return "waiting"
    try:
        stamp = datetime.fromisoformat(value)
        label = stamp.strftime("%m-%d" if (datetime.now().astimezone() - stamp).days else "%H:%M")
        return ("old " if item.get("stale") else "") + label
    except ValueError:
        return "sampled"


def _bar(draw: ImageDraw.ImageDraw, x: int, y: int, width: int,
         value: float | None, color: str) -> None:
    draw.rounded_rectangle((x, y, x + width, y + 6), radius=3, fill="#26394b")
    if value is None:
        return
    used = round(width * max(0.0, min(100.0, value)) / 100)
    if used:
        draw.rounded_rectangle((x, y, x + used, y + 6), radius=3, fill=color)


def _row(draw: ImageDraw.ImageDraw, y: int, item: dict[str, Any], color: str) -> None:
    draw.text((12, y), item["name"], font=_font(20, bold=True), fill=color)
    draw.text((307, y + 4), _sample(item), font=_font(12),
              fill="#edbf69" if item.get("stale") else "#8fa5ba", anchor="rt")
    values = [item["short"]["used"], item["long"]["used"]]
    for x, label, value in zip((12, 164), ("5H", "7D"), values):
        draw.text((x, y + 29), label, font=_font(13, bold=True), fill="#9fb3c7")
        draw.text((x + 29, y + 27), _percent(value), font=_font(16, bold=True), fill="white")
        _bar(draw, x, y + 51, 132, value, color)


def render_image(demo: bool = False, usage: dict[str, Any] | None = None) -> Image.Image:
    """Draw the screen in memory; callers convert it without a PNG round trip."""
    usage = all_usage() if usage is None else usage
    if demo:
        usage["codex"]["short"]["used"] = 25.0
        usage["codex"]["long"]["used"] = 4.0
        usage["claude"]["short"]["used"] = 48.0
        usage["claude"]["long"]["used"] = 16.0
        now = datetime.now().astimezone().isoformat()
        usage["codex"]["sample_time"] = now
        usage["claude"]["sample_time"] = now

    image = Image.new("RGB", (WIDTH, HEIGHT), "#0c1620")
    draw = ImageDraw.Draw(image)
    draw.text((12, 5), "DEMO USAGE" if demo else "AI USAGE",
              font=_font(13, bold=True), fill="#c7d5e3")
    draw.text((307, 5), "Last update at " + datetime.now().strftime("%H:%M"), font=_font(13),
              fill="#c7d5e3", anchor="rt")
    draw.line((12, 24, 308, 24), fill="#26394b", width=1)
    _row(draw, 29, usage["codex"], "#53d9b7")
    _row(draw, 96, usage["claude"], "#f3a678")
    return image


def save_preview(image: Image.Image, output: Path) -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    image.save(output, format="PNG")
    return output.resolve()


def render(output: Path, demo: bool = False, usage: dict[str, Any] | None = None) -> Path:
    return save_preview(render_image(demo, usage), output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("usage.png"))
    args = parser.parse_args()
    print(render(args.output, args.demo))


if __name__ == "__main__":
    main()

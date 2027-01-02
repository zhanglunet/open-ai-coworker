"""把核对过的内容画成一张 PNG 信息图（见 work_content、making）：流程、要点、条形图三种版式。

不用生成图片的模型：字由程序写上去，不会写错字；数字和条的长短由程序按数值算。需要可选依赖 Pillow
（requirements-images.txt）和一个中文字体，缺了就如实说画不了。
"""
from __future__ import annotations

import importlib.util
import io
import os
import re
from pathlib import Path

from .work_content import BARS, STEPS, TooMuch, number_text

FONT_ENV = "COWORKER_FONT"
_FONTS = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/google-noto-sans-cjk-fonts/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
)

WIDTH = 1600
_MARGIN = 96
INK, MUTED, ACCENT, PALE, LINE, NAVY, WHITE = (
    "#1F2937", "#6B7280", "#2563EB", "#F1F5FD", "#D5DCE8", "#14284B", "#FFFFFF")


class CannotDraw(TooMuch):
    """画不了。说明可以直接告诉提出人。"""


def font_path() -> str:
    """要用的中文字体文件；没有则为空。环境变量指定的优先，指定了却不存在也算没有。"""
    if chosen := os.environ.get(FONT_ENV, "").strip():
        return chosen if Path(chosen).is_file() else ""
    return next((path for path in _FONTS if Path(path).is_file()), "")


def missing() -> str:
    """还缺什么，给管理员看；能画则为空。"""
    lacks = []
    if importlib.util.find_spec("PIL") is None:
        lacks.append("安装 requirements-images.txt")
    if not font_path():
        lacks.append(f"安装中文字体，或用环境变量 {FONT_ENV} 指定字体文件")
    return "；".join(lacks)


def image_available() -> bool:
    return not missing()


class _Canvas:
    """先量后画：draw 为 None 时只算高度。"""

    def __init__(self, path: str):
        from PIL import ImageFont

        self._path, self._module, self._fonts = path, ImageFont, {}
        self.draw = None

    def font(self, size: int):
        if size not in self._fonts:
            try:
                # 固定用基本排版，结果不随有没有装 raqm 而变
                self._fonts[size] = self._module.truetype(self._path, size, layout_engine=self._module.Layout.BASIC)
            except OSError as exc:
                raise CannotDraw("字体文件读不了，请联系管理员") from exc
        return self._fonts[size]

    def check(self, text: str) -> None:
        """字体里没有的字会画成方框，画之前就拦下。"""
        font = self.font(40)
        box = bytes(font.getmask("\U0010fffd"))
        if lost := [c for c in dict.fromkeys(text) if not c.isspace() and bytes(font.getmask(c)) == box]:
            raise CannotDraw(f"字体里没有这些字，画不出来：{''.join(lost[:10])}")

    def wrap(self, text: str, size: int, width: int) -> list[str]:
        """按宽度折行。英文单词和数字不从中间断开，除非一行都放不下；标点不放在行首。"""
        font, lines, line = self.font(size), [], ""
        for piece in re.findall(r"[A-Za-z0-9.,%+\-_/:@#]+|.", text):
            if not line or font.getlength(line + piece) <= width or piece in "，。、；：！？）」』】》%":
                line += piece
            else:
                lines.append(line.rstrip())
                line = piece.lstrip()
            while font.getlength(line) > width * 1.06:  # 单词太长，或标点挤不下
                cut = len(line) - 1
                while cut > 1 and font.getlength(line[:cut]) > width:
                    cut -= 1
                lines.append(line[:cut])
                line = line[cut:]
        return [*lines, line] if line else lines or [""]

    def text(self, x: float, y: float, lines: list[str], size: int, color: str, bold: bool = False,
             anchor: str = "ls") -> int:
        """从 y 往下写几行，返回占的高度。"""
        height = round(size * 1.45)
        for n, line in enumerate(lines):
            if self.draw is not None:
                self.draw.text((x, y + n * height + round(size * 1.08)), line, font=self.font(size), fill=color,
                               anchor=anchor, stroke_width=max(1, size // 40) if bold else 0, stroke_fill=color)
        return height * len(lines)


def _steps(canvas: _Canvas, y: int, content: dict) -> int:
    draw, items, left = canvas.draw, content["items"], _MARGIN + 120
    previous = None
    for number, item in enumerate(items, 1):
        note = canvas.wrap(item["note"], 32, WIDTH - _MARGIN - left - 80) if item["note"] else []
        height = max(120, 36 + 58 + (len(note) * 46 + 8 if note else 0) + 30)
        centre = (_MARGIN + 40, y + height // 2)
        if draw is not None:
            if previous is not None:
                draw.line([(centre[0], previous + 40), (centre[0], centre[1] - 40)], fill=LINE, width=6)
            draw.rounded_rectangle([left, y, WIDTH - _MARGIN, y + height], 16, fill=PALE)
            draw.ellipse([centre[0] - 40, centre[1] - 40, centre[0] + 40, centre[1] + 40], fill=ACCENT)
            draw.text(centre, str(number), font=canvas.font(38), fill=WHITE, anchor="mm")
        previous = centre[1]
        block = 58 + (len(note) * 46 + 8 if note else 0)
        top = y + (height - block) // 2
        canvas.text(left + 36, top, [item["title"]], 40, NAVY, True)
        if note:
            canvas.text(left + 36, top + 66, note, 32, INK)
        y += height + 28
    return y - 28


def _cards(canvas: _Canvas, y: int, content: dict) -> int:
    gap, items = 32, content["items"]
    width = (WIDTH - 2 * _MARGIN - gap) // 2
    for row in range(0, len(items), 2):
        pair = items[row:row + 2]
        last = len(pair) == 1  # 单独一个时占满整行
        wide = WIDTH - 2 * _MARGIN if last else width
        notes = [canvas.wrap(item["note"], 32, wide - 88) if item["note"] else [] for item in pair]
        height = max(36 + 58 + (len(note) * 46 + 14 if note else 0) + 36 for note in notes)
        for column, (item, note) in enumerate(zip(pair, notes)):
            x = _MARGIN + column * (width + gap)
            if canvas.draw is not None:
                canvas.draw.rounded_rectangle([x, y, x + wide, y + height], 16, fill=PALE)
                canvas.draw.rounded_rectangle([x + 28, y + 42, x + 36, y + 90], 4, fill=ACCENT)
            canvas.text(x + 56, y + 36, [item["title"]], 40, NAVY, True)
            if note:
                canvas.text(x + 56, y + 108, note, 32, INK)
        y += height + gap
    return y - gap


def _bars(canvas: _Canvas, y: int, content: dict) -> int:
    """横条，从 0 开始，每条末尾直接写数值；按模型给的顺序，不重新排。"""
    items, font = content["items"], canvas.font(34)
    names = max(font.getlength(item["title"]) for item in items)
    values = [number_text(item["value"]) + content["unit"] for item in items]
    left = _MARGIN + round(names) + 32
    room = WIDTH - _MARGIN - left - round(max(font.getlength(v) for v in values)) - 24
    most = max(item["value"] for item in items)
    for item, value in zip(items, values):
        length = round(room * item["value"] / most)
        if canvas.draw is not None:
            canvas.draw.text((left - 32, y + 28), item["title"], font=font, fill=INK, anchor="rm")
            if length:
                # 圆角只在末端，起点是直的
                canvas.draw.rounded_rectangle([left, y + 4, left + max(length, 8), y + 52], 6, fill=ACCENT,
                                              corners=(False, True, True, False))
            canvas.draw.text((left + length + 20, y + 28), value, font=font, fill=INK, anchor="lm")
        y += 56 + 28
    if canvas.draw is not None:
        canvas.draw.line([(left, y - 84 * len(items) - 8), (left, y - 20)], fill=MUTED, width=2)
    y -= 28
    if content.get("remark"):
        y += 28 + canvas.text(_MARGIN, y + 28, canvas.wrap(f"备注：{content['remark']}", 30, WIDTH - 2 * _MARGIN), 30, INK)
    return y


def render_image(content: dict, footer: str) -> bytes:
    """footer 写在图的底部，说明是谁整理的。"""
    if lacks := missing():
        raise CannotDraw(f"服务器上还不能画图，请管理员{lacks}")
    from PIL import Image, ImageDraw

    canvas = _Canvas(font_path())
    canvas.check("".join([content["title"], footer, content.get("unit", ""), "备注：" + content.get("remark", ""),
                          *(item["title"] + item.get("note", "") for item in content["items"])]))
    body = _bars if content["layout"] == BARS else _steps if content["layout"] == STEPS else _cards

    def paint() -> int:
        y = 80
        y += canvas.text(_MARGIN, y, canvas.wrap(content["title"], 60, WIDTH - 2 * _MARGIN), 60, NAVY, True) + 16
        if canvas.draw is not None:
            canvas.draw.rounded_rectangle([_MARGIN, y, _MARGIN + 96, y + 8], 4, fill=ACCENT)
        y = body(canvas, y + 60, content) + 56
        return y + canvas.text(_MARGIN, y, [footer], 26, MUTED) + 48

    image = Image.new("RGB", (WIDTH, paint()), WHITE)
    canvas.draw = ImageDraw.Draw(image)
    paint()
    buffer = io.BytesIO()
    image.save(buffer, "PNG", optimize=True)
    return buffer.getvalue()

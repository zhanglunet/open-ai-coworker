"""把核对过的内容排成 .pptx（见 work_content、making）。只用标准库，按 OOXML 直接写文件。

同样的内容每次得到的文件逐字节相同：审批人看到的，和批准后发到群里的，靠这一点核对是同一份。
文字、表格都是真的文字和表格，拿到后可以在 PowerPoint 或 WPS 里接着改；没有宏、外链和图片。
"""
from __future__ import annotations

import io
import math
import zipfile
from xml.sax.saxutils import escape, quoteattr

from .work_content import BULLETS, COMPARE, TooMuch, text_width

WIDTH, HEIGHT = 12192000, 6858000  # 16:9，单位 EMU
_POINT = 12700
_LEFT, _INNER = 640080, WIDTH - 2 * 640080
_TOP, _BOTTOM = 1645920, 6217920  # 正文区域

INK, MUTED, ACCENT, PALE, LINE, NAVY = "1F2937", "6B7280", "2563EB", "F1F5FD", "D5DCE8", "14284B"

_NS = ('xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
       'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
       'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"')
_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
_CT = "application/vnd.openxmlformats-officedocument.presentationml."
_GROUP = ('<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm>'
          '<a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>')


def _fill(color: str) -> str:
    return f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill>'


# 每段字都写明字体：只有标题会从母版继承，其余的由打开它的软件自己挑，同一页里就不一致。
# panose 和 pitchFamily 说明是无衬线体，电脑上没装微软雅黑时照着挑相近的
_FONT = ('<a:latin typeface="Arial" panose="020B0604020202020204" pitchFamily="34" charset="0"/>'
         '<a:ea typeface="Microsoft YaHei" panose="020B0503020204020204" pitchFamily="34" charset="-122"/>'
         '<a:cs typeface="Arial" panose="020B0604020202020204" pitchFamily="34" charset="0"/>')


def _run(text: str, size: float, color: str, bold: bool = False) -> str:
    return (f'<a:r><a:rPr lang="zh-CN" altLang="en-US" sz="{round(size * 100)}" b="{int(bold)}" dirty="0">{_fill(color)}{_FONT}</a:rPr>'
            f"<a:t>{escape(text)}</a:t></a:r>")


def _paragraph(text: str, size: float, color: str = INK, bold: bool = False, bullet: bool = False,
               align: str = "l", after: float = 0) -> str:
    indent = round(size * 1.1 * _POINT)
    margin = f' marL="{indent}" indent="-{indent}"' if bullet else ' marL="0" indent="0"'
    mark = (f'<a:buClr><a:srgbClr val="{ACCENT}"/></a:buClr><a:buFont typeface="Arial"/><a:buChar char="•"/>'
            if bullet else "<a:buNone/>")
    return (f'<a:p><a:pPr{margin} algn="{align}"><a:lnSpc><a:spcPct val="110000"/></a:lnSpc>'
            f'<a:spcBef><a:spcPts val="0"/></a:spcBef><a:spcAft><a:spcPts val="{round(after * 100)}"/></a:spcAft>'
            f"{mark}</a:pPr>{_run(text, size, color, bold)}</a:p>")


class _Slide:
    """一页里的图形，按加入的顺序编号。"""

    def __init__(self) -> None:
        self.shapes: list[str] = []

    def _id(self) -> int:
        return len(self.shapes) + 2

    def box(self, name: str, x: int, y: int, w: int, h: int, paragraphs: str = "", fill: str = "",
            anchor: str = "t", placeholder: str = "", inset: int = 0, rounded: bool = False) -> None:
        shape = '<a:prstGeom prst="roundRect"><a:avLst><a:gd name="adj" fmla="val 4000"/></a:avLst></a:prstGeom>' \
            if rounded else '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
        nv = f'<p:nvPr><p:ph type="{placeholder}"/></p:nvPr>' if placeholder else "<p:nvPr/>"
        locks = '<p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>' if placeholder else "<p:cNvSpPr/>"
        self.shapes.append(
            f'<p:sp><p:nvSpPr><p:cNvPr id="{self._id()}" name={quoteattr(name)}/>{locks}{nv}</p:nvSpPr>'
            f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm>{shape}'
            f'{_fill(fill) if fill else "<a:noFill/>"}<a:ln><a:noFill/></a:ln></p:spPr>'
            f'<p:txBody><a:bodyPr wrap="square" lIns="{inset}" tIns="{inset}" rIns="{inset}" bIns="{inset}" '
            f'anchor="{anchor}"><a:normAutofit/></a:bodyPr><a:lstStyle/>'
            f'{paragraphs or "<a:p><a:endParaRPr lang=" + chr(34) + "zh-CN" + chr(34) + "/></a:p>"}</p:txBody></p:sp>')

    def table(self, x: int, y: int, widths: list[int], heights: list[int], rows: list[list[str]], size: float) -> None:
        def border(tag: str, color: str = "") -> str:
            return f'<a:{tag} w="9525">{_fill(color)}</a:{tag}>' if color else f'<a:{tag} w="0"><a:noFill/></a:{tag}>'

        def cell(text: str, head: bool, shaded: bool) -> str:
            paragraph = _paragraph(text, size, "FFFFFF" if head else INK, head) if text else (
                f'<a:p><a:endParaRPr lang="zh-CN" sz="{round(size * 100)}"/></a:p>')
            return (f"<a:tc><a:txBody><a:bodyPr/><a:lstStyle/>{paragraph}</a:txBody>"
                    f'<a:tcPr marL="109728" marR="109728" marT="54864" marB="54864" anchor="ctr">'
                    f'{border("lnL")}{border("lnR")}{border("lnT")}{border("lnB", LINE)}'
                    f'{_fill(NAVY if head else PALE if shaded else "FFFFFF")}</a:tcPr></a:tc>')

        grid = "".join(f'<a:gridCol w="{w}"/>' for w in widths)
        body = "".join(
            f'<a:tr h="{h}">{"".join(cell(text, not n, n % 2 == 0) for text in row)}</a:tr>'
            for n, (row, h) in enumerate(zip(rows, heights)))
        self.shapes.append(
            f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{self._id()}" name="表格"/>'
            f'<p:cNvGraphicFramePr><a:graphicFrameLocks noGrp="1"/></p:cNvGraphicFramePr><p:nvPr/></p:nvGraphicFramePr>'
            f'<p:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{sum(widths)}" cy="{sum(heights)}"/></p:xfrm><a:graphic>'
            f'<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table"><a:tbl>'
            f'<a:tblPr firstRow="1" bandRow="1"/><a:tblGrid>{grid}</a:tblGrid>{body}</a:tbl></a:graphicData></a:graphic>'
            f"</p:graphicFrame>")

    def xml(self, background: str = "") -> str:
        bg = f"<p:bg><p:bgPr>{_fill(background)}<a:effectLst/></p:bgPr></p:bg>" if background else ""
        return (f'{_HEAD}<p:sld {_NS}><p:cSld>{bg}<p:spTree>{_GROUP}{"".join(self.shapes)}</p:spTree></p:cSld>'
                "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>")


def _lines(text: str, size: float, width: int) -> int:
    """这段字大约排几行。略微多估，免得挤出框外。"""
    return max(1, math.ceil(text_width(text) * size * _POINT * 1.04 / width))


def _height(items: list[str], width: int, size: int, gap: float) -> int:
    used = sum(_lines(t, size, width - round(size * 1.1 * _POINT)) * size * 1.32 + size * gap for t in items)
    return round(used * _POINT)


def _fit(items: list[str], width: int, height: int, sizes: tuple[int, ...], gap: float) -> int:
    """放得下的最大字号；上限（见 work_content）保证最小的一定放得下。"""
    for size in sizes:
        if _height(items, width, size, gap) <= height:
            return size
    return sizes[-1]


def _bullets(items: list[str], size: float, gap: float) -> str:
    return "".join(_paragraph(item, size, bullet=True, after=size * gap) for item in items)


def _cover(content: dict, footer: str) -> str:
    slide = _Slide()
    size = 44 if text_width(content["title"]) <= 18 else 36
    slide.box("标题", _LEFT, 1737360, _INNER, 1645920, _paragraph(content["title"], size, "FFFFFF", True),
              anchor="b", placeholder="ctrTitle")
    slide.box("装饰线", _LEFT, 3566160, 914400, 54864, fill="60A5FA")
    if content["subtitle"]:
        slide.box("副标题", _LEFT, 3794760, _INNER, 914400, _paragraph(content["subtitle"], 20, "D6E2F7"),
                  placeholder="subTitle")
    slide.box("说明", _LEFT, 5943600, _INNER, 365760, _paragraph(footer, 12, "A9BBDB"))
    return slide.xml(NAVY)


def _content_slide(page: dict, number: int, total: int, footer: str) -> str:
    slide = _Slide()
    slide.box("标题", _LEFT, 502920, _INNER, 777240,
              _paragraph(page["title"], 28 if text_width(page["title"]) <= 27 else 24, NAVY, True),
              anchor="ctr", placeholder="title")
    slide.box("装饰线", _LEFT, 1307592, 594360, 45720, fill=ACCENT)
    height = _BOTTOM - _TOP
    if page["layout"] == BULLETS:
        few = len(page["bullets"]) <= 3  # 条数少就写大些、隔开些，免得挤在上面一角
        gap = 1.0 if few else 0.7
        size = _fit(page["bullets"], _INNER, height, (28, 24, 22, 20, 18, 16) if few else (24, 22, 20, 18, 16), gap)
        slide.box("要点", _LEFT, _TOP, _INNER, height, _bullets(page["bullets"], size, gap))
    elif page["layout"] == COMPARE:
        gap, inset = 320040, 228600
        width = (_INNER - gap) // 2
        room = height - 2 * inset - 594360
        sizes = (24, 20, 18, 16, 14) if all(len(side["bullets"]) <= 3 for side in page["sides"]) else (20, 18, 16, 14)
        size = min(_fit(side["bullets"], width - 2 * inset, room, sizes, 0.55) for side in page["sides"])
        # 底色随内容多少变高矮，两边一样高
        used = max(_height(side["bullets"], width - 2 * inset, size, 0.55) for side in page["sides"])
        room = min(room, max(used, 1371600))
        height = room + 2 * inset + 594360
        for n, side in enumerate(page["sides"]):
            x = _LEFT + n * (width + gap)
            slide.box("底色", x, _TOP, width, height, fill=PALE, rounded=True)
            slide.box("小标题", x + inset, _TOP + inset, width - 2 * inset, 457200,
                      _paragraph(side["title"], 20, ACCENT, True), anchor="ctr")
            slide.box("要点", x + inset, _TOP + inset + 594360, width - 2 * inset, room, _bullets(side["bullets"], size, 0.55))
    else:
        _table(slide, page)
    slide.box("说明", _LEFT, 6400800, _INNER - 914400, 274320, _paragraph(footer, 10, MUTED), anchor="ctr")
    slide.box("页码", WIDTH - _LEFT - 914400, 6400800, 914400, 274320,
              _paragraph(f"{number} / {total}", 10, MUTED, align="r"), anchor="ctr")
    return slide.xml()


def _table(slide: _Slide, page: dict) -> None:
    rows = [page["head"], *page["rows"]]
    # 列宽按内容多少分，最窄的也有平均宽度的六成
    need = [max(4.0, max(text_width(row[c]) for row in rows)) for c in range(len(page["head"]))]
    least = sum(need) / len(need) * 0.6
    need = [max(n, least) for n in need]
    widths = [round(_INNER * n / sum(need)) for n in need]
    for size in (18, 16, 14, 12, 11):
        heights = [max(round(size * 2.3), round(max(_lines(t, size, w - 219456) for t, w in zip(row, widths)) * size * 1.35 + 10))
                   * _POINT for row in rows]
        if sum(heights) <= _BOTTOM - _TOP:
            break
    else:
        raise TooMuch(f"表格「{page['title']}」内容太多，一页放不下，请少要几列或说得更短些")
    slide.table(_LEFT, _TOP, widths, heights, rows, size)


# ---- 固定部分 ----

def _theme() -> str:
    colors = {"dk1": INK, "lt1": "FFFFFF", "dk2": NAVY, "lt2": PALE, "accent1": ACCENT, "accent2": "0F9D8A",
              "accent3": "D97706", "accent4": "7C3AED", "accent5": "DC2626", "accent6": MUTED,
              "hlink": ACCENT, "folHlink": "7C3AED"}
    scheme = "".join(f'<a:{name}><a:srgbClr val="{value}"/></a:{name}>' for name, value in colors.items())
    font = '<a:latin typeface="Arial"/><a:ea typeface="Microsoft YaHei"/><a:cs typeface=""/>'
    solid = '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    line = f'<a:ln w="9525" cap="flat" cmpd="sng" algn="ctr">{solid}<a:prstDash val="solid"/></a:ln>'
    return (f'{_HEAD}<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="AI 同事"><a:themeElements>'
            f'<a:clrScheme name="AI 同事">{scheme}</a:clrScheme><a:fontScheme name="AI 同事"><a:majorFont>{font}</a:majorFont>'
            f'<a:minorFont>{font}</a:minorFont></a:fontScheme><a:fmtScheme name="AI 同事"><a:fillStyleLst>{solid * 3}</a:fillStyleLst>'
            f'<a:lnStyleLst>{line * 3}</a:lnStyleLst><a:effectStyleLst>{"<a:effectStyle><a:effectLst/></a:effectStyle>" * 3}'
            f"</a:effectStyleLst><a:bgFillStyleLst>{solid * 3}</a:bgFillStyleLst></a:fmtScheme></a:themeElements></a:theme>")


def _placeholder(number: int, kind: str, name: str, x: int, y: int, w: int, h: int) -> str:
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="{number}" name="{name}"/><p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr><p:nvPr><p:ph type="{kind}"/>'
            f'</p:nvPr></p:nvSpPr><p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm>'
            f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr><p:txBody><a:bodyPr><a:normAutofit/></a:bodyPr><a:lstStyle/>'
            f'<a:p><a:r><a:rPr lang="zh-CN"/><a:t>{name}</a:t></a:r></a:p></p:txBody></p:sp>')


def _layout(kind: str, name: str, shapes: str) -> str:
    return (f'{_HEAD}<p:sldLayout {_NS} type="{kind}" preserve="1"><p:cSld name="{name}"><p:spTree>{_GROUP}{shapes}</p:spTree></p:cSld>'
            "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>")


def _master() -> str:
    def level(size: int) -> str:
        return (f'<a:lvl1pPr marL="0" indent="0" algn="l"><a:buNone/><a:defRPr sz="{size}"><a:solidFill><a:schemeClr val="tx1"/>'
                '</a:solidFill><a:latin typeface="+mn-lt"/><a:ea typeface="+mn-ea"/><a:cs typeface="+mn-cs"/></a:defRPr></a:lvl1pPr>')

    shapes = (_placeholder(2, "title", "标题", _LEFT, 502920, _INNER, 777240)
              + _placeholder(3, "body", "正文", _LEFT, _TOP, _INNER, _BOTTOM - _TOP))
    return (f'{_HEAD}<p:sldMaster {_NS}><p:cSld><p:bg><p:bgPr>{_fill("FFFFFF")}<a:effectLst/></p:bgPr></p:bg><p:spTree>{_GROUP}{shapes}'
            '</p:spTree></p:cSld><p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" '
            'accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
            '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/><p:sldLayoutId id="2147483650" r:id="rId2"/></p:sldLayoutIdLst>'
            f"<p:txStyles><p:titleStyle>{level(2800)}</p:titleStyle><p:bodyStyle>{level(2000)}</p:bodyStyle>"
            f"<p:otherStyle>{level(1800)}</p:otherStyle></p:txStyles></p:sldMaster>")


def _rels(*targets: tuple[str, str]) -> str:
    items = "".join(f'<Relationship Id="rId{n}" Type="{kind if kind.startswith("http") else _REL + kind}" Target="{target}"/>'
                    for n, (kind, target) in enumerate(targets, 1))
    return f'{_HEAD}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{items}</Relationships>'


def render_slides(content: dict, footer: str) -> bytes:
    """footer 写在每页底部，说明是谁整理的。"""
    total = len(content["pages"]) + 1
    slides = [_cover(content, footer), *(
        _content_slide(page, n, total, footer) for n, page in enumerate(content["pages"], 2))]
    numbers = range(1, total + 1)
    override = "".join(f'<Override PartName="{part}" ContentType="{kind}"/>' for part, kind in [
        ("/ppt/presentation.xml", _CT + "presentation.main+xml"),
        ("/ppt/slideMasters/slideMaster1.xml", _CT + "slideMaster+xml"),
        *((f"/ppt/slideLayouts/slideLayout{n}.xml", _CT + "slideLayout+xml") for n in (1, 2)),
        *((f"/ppt/slides/slide{n}.xml", _CT + "slide+xml") for n in numbers),
        ("/ppt/theme/theme1.xml", "application/vnd.openxmlformats-officedocument.theme+xml"),
        ("/docProps/core.xml", "application/vnd.openxmlformats-package.core-properties+xml"),
        ("/docProps/app.xml", "application/vnd.openxmlformats-officedocument.extended-properties+xml"),
    ])
    title = _placeholder(2, "title", "标题", _LEFT, 502920, _INNER, 777240)
    cover = (_placeholder(2, "ctrTitle", "标题", _LEFT, 1737360, _INNER, 1645920)
             + _placeholder(3, "subTitle", "副标题", _LEFT, 3794760, _INNER, 914400))
    parts = {
        "[Content_Types].xml": f'{_HEAD}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        f'<Default Extension="xml" ContentType="application/xml"/>{override}</Types>',
        "_rels/.rels": _rels(
            ("officeDocument", "ppt/presentation.xml"),
            ("http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties", "docProps/core.xml"),
            ("extended-properties", "docProps/app.xml")),
        "docProps/core.xml": f'{_HEAD}<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        f'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><dc:title>{escape(content["title"])}</dc:title>'
        f"<dc:creator>{escape(footer)}</dc:creator></cp:coreProperties>",
        "docProps/app.xml": f'{_HEAD}<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        f"<Slides>{total}</Slides></Properties>",
        "ppt/presentation.xml": f'{_HEAD}<p:presentation {_NS}><p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
        f'<p:sldIdLst>{"".join(f"<p:sldId id={chr(34)}{255 + n}{chr(34)} r:id={chr(34)}rId{n + 1}{chr(34)}/>" for n in numbers)}</p:sldIdLst>'
        f'<p:sldSz cx="{WIDTH}" cy="{HEIGHT}"/><p:notesSz cx="{HEIGHT}" cy="9144000"/></p:presentation>',
        "ppt/_rels/presentation.xml.rels": _rels(
            ("slideMaster", "slideMasters/slideMaster1.xml"),
            *(("slide", f"slides/slide{n}.xml") for n in numbers), ("theme", "theme/theme1.xml")),
        "ppt/slideMasters/slideMaster1.xml": _master(),
        "ppt/slideMasters/_rels/slideMaster1.xml.rels": _rels(
            ("slideLayout", "../slideLayouts/slideLayout1.xml"), ("slideLayout", "../slideLayouts/slideLayout2.xml"),
            ("theme", "../theme/theme1.xml")),
        "ppt/slideLayouts/slideLayout1.xml": _layout("title", "封面", cover),
        "ppt/slideLayouts/slideLayout2.xml": _layout("titleOnly", "正文", title),
        "ppt/theme/theme1.xml": _theme(),
    }
    for n in (1, 2):
        parts[f"ppt/slideLayouts/_rels/slideLayout{n}.xml.rels"] = _rels(("slideMaster", "../slideMasters/slideMaster1.xml"))
    for n, xml in zip(numbers, slides):
        parts[f"ppt/slides/slide{n}.xml"] = xml
        parts[f"ppt/slides/_rels/slide{n}.xml.rels"] = _rels(("slideLayout", f"../slideLayouts/slideLayout{1 if n == 1 else 2}.xml"))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, xml in parts.items():
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))  # 时间固定，内容相同文件就相同
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, xml.encode("utf-8"))
    return buffer.getvalue()

"""测试和试跑用的虚构文件，用标准库现做，仓库里不放二进制文件。"""
from __future__ import annotations

import io
import struct
import zipfile
import zlib
from xml.sax.saxutils import escape

_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def zipped(members: dict[str, str | bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return out.getvalue()


def docx(body: str, **members) -> bytes:
    """body 是 w:body 里的 XML；纯文字用 paragraphs()。"""
    return zipped({"word/document.xml": f"<w:document {_W}><w:body>{body}</w:body></w:document>",
                   **members})


def paragraphs(*lines: str) -> str:
    return "".join(f"<w:p><w:r><w:t>{escape(line)}</w:t></w:r></w:p>" for line in lines)


def xlsx(sheets: dict[str, str], shared: list[str] = (), styles: str = "", state: str = "") -> bytes:
    """sheets 是 工作表名 -> sheetData 里的 XML；纯文字用 rows()。state 用在最后一张表上。"""
    entries, links, members = "", "", {}
    for number, (name, data) in enumerate(sheets.items(), 1):
        hidden = f' state="{state}"' if state and number == len(sheets) else ""
        entries += f'<sheet name="{escape(name)}" sheetId="{number}"{hidden} r:id="rId{number}"/>'
        links += f'<Relationship Id="rId{number}" Target="worksheets/sheet{number}.xml"/>'
        members[f"xl/worksheets/sheet{number}.xml"] = \
            f"<worksheet {_S}><sheetData>{data}</sheetData></worksheet>"
    if shared:
        members["xl/sharedStrings.xml"] = f"<sst {_S}>" + "".join(
            f"<si><t>{escape(text)}</t></si>" for text in shared) + "</sst>"
    if styles:
        members["xl/styles.xml"] = f"<styleSheet {_S}>{styles}</styleSheet>"
    return zipped({
        "xl/workbook.xml": f'<workbook {_S} xmlns:r="{_R}"><sheets>{entries}</sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f"<Relationships>{links}</Relationships>", **members})


def rows(*lines: list[str]) -> str:
    return "".join(f'<row r="{r}">' + "".join(
        f'<c r="{chr(65 + c)}{r}" t="inlineStr"><is><t>{escape(text)}</t></is></c>'
        for c, text in enumerate(line)) + "</row>" for r, line in enumerate(lines, 1))


def pdf(*pages: str) -> bytes:
    """每页一行 ASCII 文字的 PDF；空串是没有文字的页。"""
    count = len(pages)
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               f"<< /Type /Pages /Count {count} /Kids [{' '.join(f'{4 + 2 * i} 0 R' for i in range(count))}] >>".encode(),
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode() if text else b""
        objects += [f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {5 + 2 * i} 0 R "
                    "/Resources << /Font << /F1 3 0 R >> >> >>".encode(),
                    b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start)
    return bytes(out)


def png(*colors: tuple[int, int, int], size: int = 64) -> bytes:
    """几条竖色块，从左到右。"""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    line = b"\0" + b"".join(bytes(color) * size for color in colors)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size * len(colors), size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(line * size)) + chunk(b"IEND", b""))

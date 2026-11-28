"""A tiny PDF writer for test and scenario fixtures.

Exact control over what each page draws (colour, render mode, size, position), standard
Helvetica with WinAnsi encoding so pound signs work, and the same bytes on every run, so a
fixture's hash, and so its recording, never changes.
"""

from __future__ import annotations

import zlib


def _lit(s: str) -> bytes:
    b = s.encode("cp1252")
    return b"(" + b.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)") + b")"


def text(x: float, y: float, s: str, size: float = 10, bold: bool = False, rgb: tuple[float, float, float] | None = None,
         mode: int | None = None) -> bytes:
    """One line of text. rgb sets the fill colour; mode sets the render mode (3 is invisible)."""
    out = b"BT "
    if rgb is not None:
        out += b"%g %g %g rg " % rgb
    if mode is not None:
        out += b"%d Tr " % mode
    out += b"/%s %g Tf %g %g Td %s Tj ET" % (b"F2" if bold else b"F1", size, x, y, _lit(s))
    return b"q " + out + b" Q\n"


def rect(x: float, y: float, w: float, h: float, rgb: tuple[float, float, float]) -> bytes:
    return b"q %g %g %g rg %g %g %g %g re f Q\n" % (*rgb, x, y, w, h)


def lines(x: float, y: float, rows: list[str], size: float = 10, step: float = 14, bold: bool = False) -> bytes:
    return b"".join(text(x, y - i * step, r, size=size, bold=bold) for i, r in enumerate(rows))


SCAN_W, SCAN_H = 170, 240


def _scan_pixels() -> bytes:
    """A greyscale picture that looks like a scanned invoice from arm's length: paper grain,
    a heading, an address block, a table and a bold total, drawn as dark word-shaped marks.
    No text, so nothing can read it without OCR."""
    w, h = SCAN_W, SCAN_H
    px = bytearray(236 - ((x * 7 + y * 13) % 9) for y in range(h) for x in range(w))
    words = [9, 5, 12, 7, 4, 10, 6, 8, 3, 11, 5, 7, 6, 9]
    k = 0

    def line(left: int, top: int, right: int, tall: int, ink: int = 70) -> None:
        nonlocal k
        x = left
        while x < right:
            n = min(words[k % len(words)], right - x)
            k += 1
            for y in range(top, top + tall):
                for xx in range(x, x + n):
                    px[y * w + xx] = ink
            x += n + 3
    line(14, 16, 104, 7, 40)  # heading
    for i in range(3):
        line(14, 34 + i * 7, 70, 3)  # address
        line(100, 34 + i * 7, 156, 3)  # invoice number, dates
    for i in range(5):
        line(14, 80 + i * 10, 120, 3)  # table rows
        line(136, 80 + i * 10, 156, 3)  # amounts
    line(100, 140, 156, 5, 40)  # total
    for i in range(3):
        line(14, 190 + i * 7, 150, 2, 110)  # small print
    return bytes(px)


def _obj(n: int, body: bytes) -> bytes:
    return b"%d 0 obj\n" % n + body + b"\nendobj\n"


def _stream(data: bytes, extra: bytes = b"") -> bytes:
    z = zlib.compress(data, 9)
    return b"<< /Length %d /Filter /FlateDecode %s>>\nstream\n" % (len(z), extra) + z + b"\nendstream"


def build(pages: list[bytes], *, info: dict[str, str] | None = None, annots: dict[int, list[str]] | None = None,
          scan_pages: set[int] = frozenset(), javascript: str | None = None) -> bytes:
    """pages: one content stream per page (A4). scan_pages: pages drawn as a full-page picture,
    like a scanner's output, with that page's content drawn over it (empty for a plain scan,
    invisible text for a scan with a text layer). annots: page index -> comment texts."""
    objs: dict[int, bytes] = {}
    n_pages = len(pages)
    first_page = 5
    kids = []
    nxt = first_page + 3 * n_pages
    for i, content in enumerate(pages):
        pg, cs, im = first_page + 3 * i, first_page + 3 * i + 1, first_page + 3 * i + 2
        kids.append(pg)
        res = b"<< /Font << /F1 3 0 R /F2 4 0 R >>"
        if i in scan_pages:
            res += b" /XObject << /Im1 %d 0 R >>" % im
            objs[im] = _stream(_scan_pixels(), b"/Type /XObject /Subtype /Image /Width %d /Height %d "
                                               b"/ColorSpace /DeviceGray /BitsPerComponent 8 " % (SCAN_W, SCAN_H))
            content = b"q 595 0 0 842 0 0 cm /Im1 Do Q\n" + content  # anything else is drawn over the picture
        else:
            objs[im] = b"null"
        res += b" >>"
        extra = b""
        if annots and annots.get(i):
            refs = []
            for t in annots[i]:
                objs[nxt] = b"<< /Type /Annot /Subtype /Text /Rect [500 780 520 800] /Contents %s >>" % _lit(t)
                refs.append(b"%d 0 R" % nxt)
                nxt += 1
            extra = b" /Annots [" + b" ".join(refs) + b"]"
        objs[pg] = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources " + res
                    + b" /Contents %d 0 R%s >>" % (cs, extra))
        objs[cs] = _stream(content)
    cat = b"<< /Type /Catalog /Pages 2 0 R"
    if javascript is not None:
        objs[nxt] = b"<< /S /JavaScript /JS %s >>" % _lit(javascript)
        cat += b" /OpenAction %d 0 R" % nxt
        nxt += 1
    objs[1] = cat + b" >>"
    objs[2] = b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % k for k in kids) + b"] /Count %d >>" % n_pages
    objs[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
    objs[4] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>"
    info_ref = b""
    if info:
        objs[nxt] = b"<< " + b" ".join(b"/%s %s" % (k.encode(), _lit(v)) for k, v in info.items()) + b" >>"
        info_ref = b" /Info %d 0 R" % nxt
        nxt += 1
    out = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}
    for n in range(1, nxt):
        offsets[n] = len(out)
        out += _obj(n, objs.get(n, b"null"))
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % nxt
    for n in range(1, nxt):
        out += b"%010d 00000 n \n" % offsets[n]
    out += b"trailer\n<< /Size %d /Root 1 0 R%s >>\nstartxref\n%d\n%%%%EOF\n" % (nxt, info_ref, xref)
    return bytes(out)

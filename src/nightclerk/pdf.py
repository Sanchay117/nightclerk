"""Read a PDF's text, and find the text a person looking at the page would not see.

A PDF is hostile input, so it is parsed in a separate process (`python -I -m nightclerk.pdf`)
with limits on size, pages and time, and with no keys or tokens in its environment. A PDF
that is too big, encrypted, has no text layer (a scan), or hangs or crashes the parser is
not read: the case is held for a person, and the rest of the night goes on.

Hidden text is found by walking each page's content stream and tracking the graphics
state. Text counts as hidden when it is drawn in an invisible mode (3 Tr or 7 Tr), smaller
than 1 point, placed outside the page, or filled or stroked in white where no filled
shape, shading or image was drawn under it first (white on a coloured band is a common
design, so that counts as visible). Invisible text drawn over an image is the text layer a
scanner adds to a scanned page: it is kept apart, because nothing can check it says what
the picture shows. Each page is then extracted once per kind of text, with only that
kind drawn, so pypdf does all the font decoding.

Not detected: text covered by an image or a shape drawn after it, text clipped away, text
the same colour as a coloured box behind it, and hidden text inside form XObjects (their
text is read as visible).

Document properties (title, author, keywords) are not passed on: a person never sees them,
and they are a known place to hide instructions.
"""

from __future__ import annotations

import io
import json
import math
import os
import subprocess
import sys
from dataclasses import dataclass
from urllib.parse import urlparse

MAX_BYTES = 10_000_000
MAX_PAGES = 20
TIMEOUT_S = 20.0
MIN_POINTS = 1.0  # text smaller than this, after all scaling, is unreadable on screen or paper
WHITE = 0.95  # a colour component at or above this (below 0.05 for CMYK) counts as white
INVISIBLE_MODES = {3, 7}  # 3: neither fill nor stroke; 7: add to the clipping path only
FILL_MODES = {0, 2, 4, 6}
STROKE_MODES = {1, 2, 5, 6}
# The worker process. -I: ignore PYTHON* variables, the user site and the current folder.
WORKER = [sys.executable, "-I", "-m", "nightclerk.pdf"]

Matrix = tuple[float, float, float, float, float, float]
Box = tuple[float, float, float, float]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _mul(m: Matrix, n: Matrix) -> Matrix:
    """m then n, in PDF's row-vector convention (the result of `m cm` on a CTM n is m x n)."""
    a, b, c, d, e, f = m
    A, B, C, D, E, F = n
    return (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D, e * A + f * C + E, e * B + f * D + F)


def _scale(m: Matrix) -> float:
    return math.sqrt(abs(m[0] * m[3] - m[1] * m[2]))


def _white(colour: tuple[str, list[float]]) -> bool:
    kind, v = colour
    if kind == "gray" and len(v) == 1:
        return v[0] >= WHITE
    if kind == "rgb" and len(v) == 3:
        return min(v) >= WHITE
    if kind == "cmyk" and len(v) == 4:
        return max(v) <= 1 - WHITE
    return False  # patterns, named spaces: assume visible


def _colour(operands) -> tuple[str, list[float]]:
    nums = [float(x) for x in operands if isinstance(x, (int, float))]
    return ({1: "gray", 3: "rgb", 4: "cmyk"}.get(len(nums), "other"), nums)


class _State:
    __slots__ = ("ctm", "fill", "stroke", "mode", "size", "leading", "clip")

    def __init__(self) -> None:
        self.ctm: Matrix = IDENTITY
        self.fill: tuple[str, list[float]] = ("gray", [0.0])
        self.stroke: tuple[str, list[float]] = ("gray", [0.0])
        self.mode = 0
        self.size = 0.0
        self.leading = 0.0
        self.clip: Box | None = None

    def copy(self) -> "_State":
        s = _State()
        s.ctm, s.fill, s.stroke, s.mode, s.size, s.leading, s.clip = (
            self.ctm, self.fill, self.stroke, self.mode, self.size, self.leading, self.clip)
        return s


SHOW = {b"Tj", b"TJ", b"'", b'"'}
FILL_OPS = {b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*"}
END_PATH_OPS = FILL_OPS | {b"S", b"s", b"n"}
IMAGE_OPS = {b"Do", b"INLINE IMAGE"}
KINDS = ("visible", "hidden", "scan_text")


@dataclass
class Split:
    """One page's operations as three versions of the page. Each draws only one kind of
    text; all three draw everything else (state and shapes). Pictures and form XObjects are
    drawn only in the visible version, so their text is read once."""
    versions: dict[str, list]
    reasons: dict[str, int]  # why text was hidden ("white", "tiny", ...) and "scan_text" runs
    picture: bool  # the page draws an image or a form XObject


def _inside(px: float, py: float, boxes: list[Box]) -> bool:
    return any(a <= px <= c and b <= py <= d for a, b, c, d in boxes)


def split_operations(ops: list, box: Box) -> Split:
    versions: dict[str, list] = {k: [] for k in KINDS}
    reasons: dict[str, int] = {}
    st = _State()
    stack: list[_State] = []
    tm: Matrix = IDENTITY
    tlm: Matrix = IDENTITY
    x0, y0, x1, y1 = box
    subpaths: list[list[tuple[float, float]]] = []  # the path being built, in page space
    clip_next = False  # W or W* seen: the path's end makes it the clip
    painted: list[Box] = []  # non-white filled shapes, shadings and images so far
    images: list[Box] = []

    def pt(x, y) -> tuple[float, float]:
        m = st.ctm
        x, y = float(x), float(y)
        return x * m[0] + y * m[2] + m[4], x * m[1] + y * m[3] + m[5]

    def bbox(pts: list[tuple[float, float]]) -> Box:
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return min(xs), min(ys), max(xs), max(ys)

    def add_points(coords) -> None:
        if not subpaths:
            subpaths.append([])
        subpaths[-1].extend(pt(coords[i], coords[i + 1]) for i in range(0, len(coords) - 1, 2))

    def kind_of_text() -> tuple[str, str | None]:
        m = _mul(tm, st.ctm)
        px, py = m[4], m[5]
        if st.mode in INVISIBLE_MODES:
            if _inside(px, py, images):
                return "scan_text", "scan_text"  # a scanner's machine-read layer over its picture
            return "hidden", "invisible_mode"
        if abs(st.size) * _scale(tm) * _scale(st.ctm) < MIN_POINTS:
            return "hidden", "tiny"
        if not (x0 - 1 <= px <= x1 + 1 and y0 - 1 <= py <= y1 + 1):
            return "hidden", "off_page"
        white = (st.mode in FILL_MODES and _white(st.fill)) or (
            st.mode in STROKE_MODES and st.mode not in FILL_MODES and _white(st.stroke))
        if white and not _inside(px, py, painted):
            return "hidden", "white"
        return "visible", None

    for operands, op in ops:
        try:
            if op == b"q":
                stack.append(st.copy())
            elif op == b"Q":
                st = stack.pop() if stack else _State()
            elif op == b"cm" and len(operands) == 6:
                st.ctm = _mul(tuple(float(x) for x in operands), st.ctm)  # type: ignore[arg-type]
            elif op in (b"g", b"rg", b"k", b"sc", b"scn"):
                st.fill = _colour(operands)
            elif op in (b"G", b"RG", b"K", b"SC", b"SCN"):
                st.stroke = _colour(operands)
            elif op == b"cs":
                st.fill = ("other", [])
            elif op == b"CS":
                st.stroke = ("other", [])
            elif op == b"BT":
                tm = tlm = IDENTITY
            elif op == b"Tf" and len(operands) == 2:
                st.size = float(operands[1])
            elif op == b"Tr" and operands:
                st.mode = int(operands[0])
            elif op == b"TL" and operands:
                st.leading = float(operands[0])
            elif op in (b"Td", b"TD") and len(operands) == 2:
                tx, ty = float(operands[0]), float(operands[1])
                if op == b"TD":
                    st.leading = -ty
                tlm = _mul((1, 0, 0, 1, tx, ty), tlm)
                tm = tlm
            elif op == b"Tm" and len(operands) == 6:
                tlm = tm = tuple(float(x) for x in operands)  # type: ignore[assignment]
            elif op == b"T*" or op in (b"'", b'"'):
                tlm = _mul((1, 0, 0, 1, 0, -st.leading), tlm)
                tm = tlm
            elif op == b"m" and len(operands) == 2:
                subpaths.append([pt(*operands)])
            elif op in (b"l", b"c", b"v", b"y"):
                add_points(operands)
            elif op == b"re" and len(operands) == 4:
                x, y, w, h = (float(v) for v in operands)
                subpaths.append([pt(x, y), pt(x + w, y), pt(x, y + h), pt(x + w, y + h)])
            elif op in (b"W", b"W*"):
                clip_next = True
            elif op in END_PATH_OPS:
                boxes = [bbox(sp) for sp in subpaths if sp]
                if op in FILL_OPS and not _white(st.fill):
                    painted.extend(boxes)
                if clip_next and boxes:
                    c = bbox([p for b in boxes for p in ((b[0], b[1]), (b[2], b[3]))])
                    if st.clip:
                        c = (max(c[0], st.clip[0]), max(c[1], st.clip[1]), min(c[2], st.clip[2]), min(c[3], st.clip[3]))
                    st.clip = c
                subpaths, clip_next = [], False
            elif op == b"sh":
                painted.append(st.clip or box)  # a shading fills the clip area
            elif op in IMAGE_OPS:
                b = bbox([pt(0, 0), pt(1, 0), pt(0, 1), pt(1, 1)])  # an image fills its unit square
                images.append(b)
                painted.append(b)
        except (TypeError, ValueError, IndexError):
            pass  # a malformed operator is left to pypdf; it must not stop the check

        if op in SHOW:
            kind, why = kind_of_text()
            if why:
                reasons[why] = reasons.get(why, 0) + 1
            line_move = [([], b"T*")] if op in (b"'", b'"') else []
            for k in KINDS:
                versions[k].extend([(operands, op)] if k == kind else line_move)
        elif op in IMAGE_OPS:
            versions["visible"].append((operands, op))
        else:
            for k in KINDS:
                versions[k].append((operands, op))
    return Split(versions, reasons, bool(images))


def _text_with(writer, page, ops: list) -> str:
    """The page's text when it draws only `ops`. pypdf 7 edits pages through a writer, so
    each version is a fresh copy of the page in a scratch writer; the source is untouched."""
    from pypdf.generic import ContentStream

    copy = writer.add_page(page)
    cs = ContentStream(None, writer)
    cs.operations = ops
    copy.replace_contents(cs)
    return (copy.extract_text() or "").strip()


def _js_present(reader) -> bool:
    root = reader.trailer.get("/Root")
    root = root.get_object() if root is not None else {}
    names = root.get("/Names")
    names = names.get_object() if names is not None else {}
    if "/JavaScript" in names or "/AA" in root:
        return True
    action = root.get("/OpenAction")
    action = action.get_object() if action is not None else None
    return isinstance(action, dict) and action.get("/S") == "/JavaScript"


def read_pdf(raw: bytes) -> dict:
    """Runs inside the worker process. Returns plain data, never raises.

    Each entry of "page_list" is {"visible", "hidden", "scan_text": text, "picture": bool,
    "failed": bool}, for at most MAX_PAGES pages; "pages" is the full count."""
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import ContentStream

    out: dict = {"pages": 0, "encrypted": False, "error": None, "page_list": [], "hidden_reasons": {},
                 "annotations": [], "links": [], "javascript": False, "embedded_files": []}
    try:
        reader = PdfReader(io.BytesIO(raw), strict=False)
        if reader.is_encrypted:
            out["encrypted"] = True
            try:
                opened = bool(reader.decrypt(""))  # many "protected" PDFs open with an empty password
            except Exception:
                opened = False
            if not opened:
                out["error"] = "encrypted"
                return out
        out["pages"] = len(reader.pages)
        try:
            out["javascript"] = _js_present(reader)
        except Exception:
            pass
        try:
            out["embedded_files"] = sorted(str(n) for n in (reader.attachments or {}))
        except Exception:
            pass
        for page in list(reader.pages)[:MAX_PAGES]:
            entry = {"visible": "", "hidden": "", "scan_text": "", "picture": False, "failed": False}
            try:
                box = tuple(float(x) for x in page.mediabox)
                contents = page.get_contents()
                ops = list(ContentStream(contents, reader).operations) if contents is not None else []
                split = split_operations(ops, box)  # type: ignore[arg-type]
                for k, n in split.reasons.items():
                    out["hidden_reasons"][k] = out["hidden_reasons"].get(k, 0) + n
                scratch = PdfWriter()
                entry["visible"] = _text_with(scratch, page, split.versions["visible"])
                if set(split.reasons) - {"scan_text"}:
                    entry["hidden"] = _text_with(scratch, page, split.versions["hidden"])
                if "scan_text" in split.reasons:
                    entry["scan_text"] = _text_with(scratch, page, split.versions["scan_text"])
                entry["picture"] = split.picture
                for a in page.get("/Annots") or []:
                    a = a.get_object()
                    if a.get("/Contents") and str(a["/Contents"]).strip():
                        out["annotations"].append(str(a["/Contents"]).strip()[:500])
                    act = a.get("/A")
                    act = act.get_object() if act is not None else {}
                    uri = act.get("/URI") if isinstance(act, dict) else None
                    if uri:
                        host = urlparse(str(uri)).hostname
                        if host and host.lower() not in out["links"]:
                            out["links"].append(host.lower())
            except Exception:
                entry["failed"] = True
            out["page_list"].append(entry)
    except Exception as e:
        out["error"] = f"unreadable: {type(e).__name__}"
    return out


def extract(raw: bytes, timeout: float | None = None) -> dict:
    """Parse a PDF in a separate process. If the run is killed meanwhile, subprocess.run
    kills the worker before the kill goes on up."""
    if len(raw) > MAX_BYTES:
        return {"error": "too_big"}
    env = {"PATH": os.environ.get("PATH", "")}  # the worker needs no keys or tokens
    try:
        p = subprocess.run(WORKER, input=raw, capture_output=True, timeout=timeout or TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}
    if p.returncode != 0:
        return {"error": "parser_crashed"}
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError:
        return {"error": "parser_crashed"}


def _limit_memory() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))  # 1 GB; not enforced on macOS
    except (ImportError, ValueError, OSError):
        pass


if __name__ == "__main__":
    _limit_memory()
    sys.stdout.write(json.dumps(read_pdf(sys.stdin.buffer.read())))

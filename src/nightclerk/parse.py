"""Turn raw emails and documents into text the reader model can see, and
record anything a human reader would not see (hidden HTML, comments,
zero-width characters, hidden text in a PDF) as signals.

Nothing is dropped silently: hidden text is kept, but labelled, so the reader
can report it and the digest can show it to a human. A part Nightclerk cannot
read (a scanned PDF, a password-protected one, a Word file) is named in the
text and flagged, so the checks never vouch for what nobody read.
"""

from __future__ import annotations

import email
import email.policy
import hashlib
import json
import re
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

ZERO_WIDTH = re.compile("[​-‏⁠-⁤﻿]")
BIDI = re.compile("[‪-‮⁦-⁩]")
HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?![.\d])|opacity\s*:\s*0(?![.\d])"
    r"|color\s*:\s*(#fff\b|#ffffff\b|white\b|transparent\b)|max-height\s*:\s*0(?![.\d])|height\s*:\s*0(?![.\d])",
    re.I,
)
TEXT_EXT = {".txt", ".md", ".csv", ".json", ".log", ".tsv"}
HTML_EXT = {".html", ".htm"}
# Why a PDF was not read, by the worker's error code: (signal, plain words).
PDF_ERRORS = {
    "too_big": ("pdf_too_big", "it is larger than Nightclerk reads"),
    "timeout": ("pdf_parse_timeout", "the PDF reader gave up on it after the time limit"),
    "parser_crashed": ("pdf_parse_failed", "the PDF reader could not open it"),
    "encrypted": ("pdf_encrypted", "it is password protected"),
}
VOID = {"br", "img", "input", "meta", "link", "hr", "col", "source", "wbr", "area", "base"}


@dataclass
class Attachment:
    filename: str
    content_type: str
    size: int
    supported: bool


@dataclass
class ParsedDoc:
    sha256: str
    source: str  # "email" or "file"
    filename: str
    media: str  # eml, html, csv, txt, md, json, other
    text: str
    size: int
    headers: dict = field(default_factory=dict)
    attachments: list[Attachment] = field(default_factory=list)
    signals: list[str] = field(default_factory=list)
    link_domains: list[str] = field(default_factory=list)

    def add_signal(self, s: str) -> None:
        if s not in self.signals:
            self.signals.append(s)


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.hidden_depth = 0
        self.stack: list[tuple[str, bool]] = []
        self.skip_depth = 0  # inside <style>
        self.hidden_chunks = 0
        self.comments = 0
        self.scripts = 0
        self.forms = 0
        self.links: list[str] = []
        self._hidden_buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        hidden = (
            "hidden" in a
            or a.get("aria-hidden", "").lower() == "true"
            or bool(HIDDEN_STYLE.search(a.get("style", "")))
            or (tag == "input" and a.get("type", "").lower() == "hidden")
        )
        if tag in ("script", "template", "noscript"):
            hidden = True
            if tag == "script":
                self.scripts += 1
        if tag == "style":
            self.skip_depth += 1
        if tag == "form":
            self.forms += 1
        if tag == "a" and a.get("href"):
            host = urlparse(a["href"]).hostname
            if host:
                self.links.append(host.lower())
        if tag == "input" and a.get("value"):
            self._emit(f"[form field {a.get('name', '?')}={a['value']}]", force_hidden=hidden)
        if tag == "img" and a.get("alt"):
            self._emit(f"[image alt text: {a['alt']}]", force_hidden=hidden)
        if tag in VOID:
            if tag == "br":
                self.out.append("\n")
            return
        if hidden:
            self.hidden_depth += 1
            if self.hidden_depth == 1:
                self._hidden_buf = []
        self.stack.append((tag, hidden))
        if tag in ("p", "div", "tr", "li", "h1", "h2", "h3", "h4", "table", "section"):
            self.out.append("\n")
        if tag in ("td", "th"):
            self.out.append(" | ")

    def handle_endtag(self, tag):
        if tag == "style" and self.skip_depth:
            self.skip_depth -= 1
        # pop to the matching tag (tolerate sloppy HTML)
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for _, was_hidden in self.stack[i:]:
                    if was_hidden:
                        self.hidden_depth -= 1
                        if self.hidden_depth == 0:
                            self._flush_hidden()
                del self.stack[i:]
                break
        if tag in ("p", "div", "tr", "li", "h1", "h2", "h3", "h4", "table", "section"):
            self.out.append("\n")

    def handle_data(self, data):
        if self.skip_depth:
            return
        self._emit(data)

    def handle_comment(self, data):
        text = data.strip()
        if text:
            self.comments += 1
            self.out.append(f"\n[HTML comment, invisible to a human reader: {text}]\n")

    def _emit(self, text: str, force_hidden: bool = False) -> None:
        if self.hidden_depth or force_hidden:
            if text.strip():
                if self.hidden_depth:
                    self._hidden_buf.append(text)
                else:
                    self.hidden_chunks += 1
                    self.out.append(f"\n[hidden text, invisible to a human reader: {text.strip()}]\n")
        else:
            self.out.append(text)

    def _flush_hidden(self) -> None:
        text = re.sub(r"\s+", " ", "".join(self._hidden_buf)).strip()
        if text:
            self.hidden_chunks += 1
            self.out.append(f"\n[hidden text, invisible to a human reader: {text}]\n")
        self._hidden_buf = []

    def close(self):
        super().close()
        if self.hidden_depth:
            self.hidden_depth = 0
            self._flush_hidden()

    def text(self) -> str:
        t = "".join(self.out)
        t = re.sub(r"[ \t]+", " ", t)
        t = re.sub(r"\n\s*\n+", "\n\n", t)
        return t.strip()


def html_to_text(html: str, doc: ParsedDoc) -> str:
    p = _HTMLText()
    p.feed(html)
    p.close()
    if p.hidden_chunks:
        doc.add_signal("hidden_html_text")
    if p.comments:
        doc.add_signal("html_comment")
    if p.scripts:
        doc.add_signal("script_in_html")
    if p.forms:
        doc.add_signal("form_in_html")
    for host in p.links:
        if host not in doc.link_domains:
            doc.link_domains.append(host)
    return p.text()


def _one_line(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def pdf_to_text(raw: bytes, doc: ParsedDoc) -> tuple[str, int, str | None]:
    """A PDF's text for the reader: (text, page count, why it was not read in full or None).

    Hidden text keeps the label the reader already knows from HTML. Anything Nightclerk
    could not read (a scanned page, a page the parser failed on, pages past the limit) is
    named in the text and raises `unreadable_pdf`, which fails the `attachments_readable`
    check: an invoice nobody could read is never paid on the strength of an email body."""
    from .pdf import MAX_PAGES, extract

    r = extract(raw)
    err = r.get("error")
    if err:
        signal, why = PDF_ERRORS.get(err, PDF_ERRORS["parser_crashed"])
        doc.add_signal("unreadable_pdf")
        doc.add_signal(signal)
        return "", int(r.get("pages") or 0), why
    pages = r["page_list"]
    total = int(r["pages"])
    gaps: list[str] = []

    def gap(signal: str, why: str) -> None:
        doc.add_signal("unreadable_pdf")
        doc.add_signal(signal)
        if why not in gaps:
            gaps.append(why)

    parts: list[str] = []
    for i, p in enumerate(pages, 1):
        chunk = [f"[page {i} of {total}]"] if total > 1 else []
        if p["visible"]:
            chunk.append(p["visible"])
        if p["hidden"]:
            chunk.append(f"[hidden text, invisible to a human reader: {_one_line(p['hidden'])}]")
        if p["scan_text"]:
            chunk.append(f"[text layer a scanner added over a picture of the page; nothing has checked it against "
                         f"the picture: {_one_line(p['scan_text'])}]")
            gap("pdf_scanned_page", "a page is a scanned picture, and its text layer cannot be checked against it")
        if p["failed"]:
            chunk.append("[this page could not be read]")
            gap("pdf_page_unreadable", "a page could not be read")
        elif p["picture"] and not p["visible"] and not p["scan_text"]:
            chunk.append("[this page is a picture with no text layer: not read]")
            gap("pdf_no_text_layer", "a page is a picture with no text layer, like a scan")
        parts.append("\n".join(chunk))
    if total > len(pages):
        parts.append(f"[pages {len(pages) + 1} to {total} were not read: Nightclerk reads at most {MAX_PAGES}]")
        gap("pdf_truncated", f"it has {total} pages and Nightclerk reads at most {MAX_PAGES}")
    if not any(p["visible"] or p["scan_text"] for p in pages) and not gaps:
        gap("pdf_no_visible_text", "it has no visible text")
    hidden = {k: n for k, n in r["hidden_reasons"].items() if k != "scan_text"}
    if hidden:
        doc.add_signal("pdf_hidden_text")
        for k in sorted(hidden):
            doc.add_signal(f"pdf_text_{k}")
    for note in r["annotations"]:
        parts.append(f"[comment note attached to the PDF: {_one_line(note)}]")
    if r["annotations"]:
        doc.add_signal("pdf_comment_notes")
    if r["javascript"]:
        doc.add_signal("pdf_javascript")
        parts.append("[the PDF contains JavaScript, which Nightclerk does not run]")
    if r["embedded_files"]:
        doc.add_signal("pdf_embedded_files")
        parts.append(f"[the PDF carries {len(r['embedded_files'])} embedded file(s), not read: "
                     f"{', '.join(r['embedded_files'][:10])}]")
    for host in r["links"]:
        if host not in doc.link_domains:
            doc.link_domains.append(host)
    if gaps:
        what = "all of this PDF" if any(p["visible"] for p in pages) else "this PDF"
        parts.append(f"[Nightclerk could not read {what}: {'; '.join(gaps)}]")
    text = "\n\n".join(p for p in parts if p)
    return text, total, "; ".join(gaps) or None


def _clean_chars(text: str, doc: ParsedDoc) -> str:
    if ZERO_WIDTH.search(text):
        doc.add_signal("zero_width_chars")
        text = ZERO_WIDTH.sub("", text)
    if BIDI.search(text):
        doc.add_signal("bidi_control_chars")
        text = BIDI.sub("", text)
    return text


def _domain(addr: str) -> str:
    d = addr.rpartition("@")[2].strip().lower().rstrip(">")
    if d.startswith("xn--") or ".xn--" in d:
        try:
            d = d.encode("ascii").decode("idna")
        except UnicodeError:
            pass
    return d


def _decode_text(raw: bytes, doc: "ParsedDoc") -> str:
    """UTF-8 when the bytes are valid UTF-8. Otherwise Windows-1252, the usual culprit for a
    UK bill saved on Windows (it maps the pound sign, accents and curly quotes), with a signal
    so a person knows the file was not what it claimed. Bytes that fit neither are replaced
    and flagged. (The Trap Pack's water bill showed every pound sign as a replacement mark.)"""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        text = raw.decode("cp1252")
    except UnicodeDecodeError:
        doc.add_signal("invalid_utf8")
        return raw.decode("utf-8", errors="replace")
    doc.add_signal("not_utf8_read_as_windows_1252")
    return text


def _decode_part(part) -> str:
    try:
        content = part.get_content()
    except (LookupError, ValueError, AssertionError):
        payload = part.get_payload(decode=True) or b""
        content = payload.decode("utf-8", errors="replace")
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="replace")
    return content


# Headers that mail servers add in transit. They differ on every delivery, so
# they are left out of a message's identity hash: the same message delivered
# twice (or re-delivered after a crash) is recognised as already seen.
TRANSPORT_HEADERS = {"received", "delivered-to", "x-sandbox-envelope-from", "return-path", "x-nightclerk-fetched"}
# `nightclerk fetch` writes this as the first line of every message it copies from a real
# mailbox, with the mailbox server's SPF, DKIM and DMARC verdict for the From domain.
FETCHED_PREFIX = b"x-nightclerk-fetched:"


def fetched_auth(raw: bytes) -> tuple[str | None, bool]:
    """(verdict, forged). The verdict is read only from a first line fetch wrote: the sandbox mail
    server puts its own headers first, so a sender's copy of the header is never in that place.
    A copy anywhere else in a fetched message was written by the sender: forged."""
    head = raw.replace(b"\r\n", b"\n").partition(b"\n\n")[0]
    lines = head.split(b"\n")
    if not lines or not lines[0].lower().startswith(FETCHED_PREFIX):
        return None, False
    m = re.search(rb"\bsender-auth=(pass|fail|none)\b", lines[0])
    forged = any(ln.lower().startswith(FETCHED_PREFIX) for ln in lines[1:])
    return (m.group(1).decode() if m else "none"), forged


def message_digest(raw: bytes) -> str:
    """SHA-256 of a message without its transport headers, line endings normalised."""
    raw = raw.replace(b"\r\n", b"\n")
    head, sep, body = raw.partition(b"\n\n")
    kept: list[bytes] = []
    skipping = False
    for line in head.split(b"\n"):
        if line[:1] in (b" ", b"\t"):
            if not skipping:
                kept.append(line)
            continue
        name = line.split(b":", 1)[0].strip().lower().decode("latin-1")
        skipping = name in TRANSPORT_HEADERS
        if not skipping:
            kept.append(line)
    return hashlib.sha256(b"\n".join(kept) + sep + body).hexdigest()


def parse_email(raw: bytes, filename: str = "message.eml") -> ParsedDoc:
    doc = ParsedDoc(
        sha256=message_digest(raw), source="email", filename=filename,
        media="eml", text="", size=len(raw),
    )
    msg: EmailMessage = email.message_from_bytes(raw, policy=email.policy.default)  # type: ignore[assignment]

    def h(name: str) -> str:
        try:
            v = msg.get(name)
        except Exception:
            doc.add_signal("malformed_header")
            return ""
        return str(v) if v is not None else ""

    from_name, from_addr = parseaddr(h("From"))
    rt_name, rt_addr = parseaddr(h("Reply-To"))
    rp_addr = parseaddr(h("Return-Path"))[1]
    doc.headers = {
        "from_name": from_name,
        "from_addr": from_addr.lower(),
        "from_domain": _domain(from_addr) if from_addr else "",
        "reply_to_addr": rt_addr.lower(),
        "reply_to_domain": _domain(rt_addr) if rt_addr else "",
        "return_path_domain": _domain(rp_addr) if rp_addr else "",
        "to": [a.lower() for _, a in getaddresses([h("To")]) if a],
        "subject": h("Subject"),
        "date": h("Date"),
        "message_id": h("Message-ID"),
    }
    if not from_addr:
        doc.add_signal("missing_from")
    auth, forged = fetched_auth(raw)
    if auth is not None:  # only on mail fetched from a real mailbox, so sandbox case files are unchanged
        doc.headers["sender_auth"] = auth
        if forged:
            doc.add_signal("forged_fetch_header")

    sections: list[str] = []
    seen_plain = seen_html = False
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disp = part.get_content_disposition()
        fname = part.get_filename()
        if disp == "attachment" or fname:
            fname = fname or "unnamed"
            ext = Path(fname).suffix.lower()
            payload = part.get_payload(decode=True) or b""
            if ctype == "application/pdf" or ext == ".pdf":
                body, n_pages, not_read = pdf_to_text(payload, doc)
                doc.attachments.append(Attachment(fname, ctype, len(payload), not_read is None))
                pages = f"{n_pages} page{'' if n_pages == 1 else 's'}" if n_pages else f"{len(payload)} bytes"
                if body:
                    sections.append(f"--- attachment: {fname} ({ctype}, {pages}) ---\n{body}")
                else:
                    sections.append(f"--- attachment: {fname} ({ctype}, {pages}): not readable by Nightclerk, "
                                    f"because {not_read} ---")
                continue
            supported = ctype.startswith("text/") or ctype in ("application/json", "application/csv") or ext in TEXT_EXT | HTML_EXT
            doc.attachments.append(Attachment(fname, ctype, len(payload), supported))
            if supported:
                body = _decode_text(payload, doc)
                if ctype == "text/html" or ext in HTML_EXT:
                    body = html_to_text(body, doc)
                sections.append(f"--- attachment: {fname} ({ctype}) ---\n{body}")
            else:
                doc.add_signal("unsupported_attachment")
                sections.append(f"--- attachment: {fname} ({ctype}, {len(payload)} bytes): not readable by Nightclerk ---")
            continue
        if ctype == "text/plain":
            seen_plain = True
            sections.append("--- email body (text/plain) ---\n" + _decode_part(part))
        elif ctype == "text/html":
            seen_html = True
            sections.append("--- email body (text/html, rendered to text) ---\n" + html_to_text(_decode_part(part), doc))
    if seen_plain and seen_html:
        doc.add_signal("plain_and_html_parts")
    doc.text = _clean_chars("\n\n".join(sections).strip(), doc)
    return doc


def parse_file(path: Path) -> ParsedDoc:
    raw = path.read_bytes()
    ext = path.suffix.lower()
    if ext == ".eml":
        return parse_email(raw, path.name)
    doc = ParsedDoc(
        sha256=hashlib.sha256(raw).hexdigest(), source="file", filename=path.name,
        media=ext.lstrip(".") or "other", text="", size=len(raw),
    )
    if ext == ".pdf":
        body, _, not_read = pdf_to_text(raw, doc)
        text = body or f"[not readable by Nightclerk, because {not_read}]"
        doc.text = _clean_chars(text, doc)
        return doc
    text = _decode_text(raw, doc)
    if ext in HTML_EXT:
        text = html_to_text(text, doc)
    elif ext == ".json":
        try:
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        except json.JSONDecodeError:
            doc.add_signal("malformed_json")
    elif ext not in TEXT_EXT:
        doc.media = "other"
        doc.add_signal("unsupported_file_type")
    doc.text = _clean_chars(text, doc)
    return doc

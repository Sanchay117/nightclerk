"""A small IMAP server for tests: enough of RFC 3501 for `nightclerk fetch`, plus a record
of every command a client sent, so a test can prove fetch never asked to change anything.

It also carries out the commands fetch must never send (SELECT, STORE, EXPUNGE, COPY,
MOVE, APPEND, DELETE, and a plain BODY[] fetch that marks a message read), so that if one
ever got through, the test would see the mailbox change as well as the command.
Plain TCP on 127.0.0.1 only; passwords are never recorded.
"""

from __future__ import annotations

import re
import socketserver
import threading
from dataclasses import dataclass, field
from datetime import date

MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                       "nov", "dec"), 1)}
_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|(\S+)')


@dataclass
class Msg:
    uid: int
    raw: bytes
    internal: date
    flags: set[str] = field(default_factory=set)


class FakeImapServer:
    def __init__(self, user: str = "ap@larkspur.test", password: str = "app-password-for-tests",
                 uidvalidity: int = 7001, folder: str = "INBOX"):
        self.user, self.password, self.uidvalidity, self.folder = user, password, uidvalidity, folder
        self.messages: list[Msg] = []
        self.next_uid = 1
        self.commands: list[str] = []
        self.lock = threading.Lock()
        self._server: socketserver.ThreadingTCPServer | None = None

    # ---- the mailbox ----
    def add(self, raw: bytes, internal: date | None = None) -> int:
        with self.lock:
            uid = self.next_uid
            self.next_uid += 1
            self.messages.append(Msg(uid, raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"),
                                     internal or date(2026, 11, 29)))
            return uid

    def renumber(self, uidvalidity: int) -> None:
        """What a server does after rebuilding a folder: new UIDVALIDITY, new UIDs."""
        with self.lock:
            self.uidvalidity = uidvalidity
            for i, m in enumerate(self.messages, 1):
                m.uid = i
            self.next_uid = len(self.messages) + 1

    def snapshot(self) -> list[tuple[int, bytes, frozenset]]:
        with self.lock:
            return [(m.uid, m.raw, frozenset(m.flags)) for m in self.messages]

    # ---- running ----
    def start(self) -> int:
        owner = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                Session(owner, self.rfile, self.wfile).run()

        socketserver.ThreadingTCPServer.allow_reuse_address = True
        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self._server.server_address[1]

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()


class Session:
    def __init__(self, srv: FakeImapServer, rfile, wfile):
        self.srv, self.r, self.w = srv, rfile, wfile
        self.authed = False
        self.selected = False
        self.readonly = True

    def send(self, data: bytes | str) -> None:
        self.w.write(data.encode() if isinstance(data, str) else data)
        self.w.flush()

    def read_command(self) -> str | None:
        line = self.r.readline()
        if not line:
            return None
        line = line.rstrip(b"\r\n")
        while (m := re.search(rb"\{(\d+)\}$", line)):  # a literal from the client (APPEND)
            self.send("+ go ahead\r\n")
            data = self.r.read(int(m.group(1)))
            line = line[: m.start()] + b'"' + data.replace(b'"', b"'") + b'"' + self.r.readline().rstrip(b"\r\n")
        return line.decode("utf-8", "replace")

    def run(self) -> None:
        self.send("* OK [CAPABILITY IMAP4rev1] fake IMAP ready\r\n")
        while True:
            line = self.read_command()
            if line is None:
                return
            tag, _, rest = line.partition(" ")
            cmd, _, args = rest.partition(" ")
            cmd = cmd.upper()
            if cmd == "UID":
                sub, _, args = args.partition(" ")
                cmd = f"UID {sub.upper()}"
            with self.srv.lock:
                self.srv.commands.append(cmd + (" " + args.split(" ", 1)[1] if cmd == "UID FETCH" and " " in args else ""))
                done = self.dispatch(tag, cmd, args)
            if done:
                return

    def ok(self, tag: str, text: str = "completed") -> None:
        self.send(f"{tag} OK {text}\r\n")

    def dispatch(self, tag: str, cmd: str, args: str) -> bool:
        s = self.srv
        if cmd == "CAPABILITY":
            self.send("* CAPABILITY IMAP4rev1\r\n")
            self.ok(tag)
        elif cmd == "NOOP":
            self.ok(tag)
        elif cmd == "LOGOUT":
            self.send("* BYE logging out\r\n")
            self.ok(tag)
            return True
        elif cmd == "LOGIN":
            toks = [a or q.replace('\\"', '"').replace("\\\\", "\\") for q, a in _TOKEN.findall(args)]
            if len(toks) == 2 and toks[0] == s.user and toks[1] == s.password:
                self.authed = True
                self.ok(tag, "LOGIN completed")
            else:
                self.send(f"{tag} NO [AUTHENTICATIONFAILED] Invalid credentials\r\n")
        elif not self.authed:
            self.send(f"{tag} BAD log in first\r\n")
        elif cmd in ("EXAMINE", "SELECT"):
            name = args.strip().strip('"')
            if name.upper() != s.folder.upper():
                self.send(f"{tag} NO no such folder\r\n")
                return False
            self.selected, self.readonly = True, cmd == "EXAMINE"
            self.send("* FLAGS (\\Answered \\Flagged \\Deleted \\Seen \\Draft)\r\n"
                      f"* {len(s.messages)} EXISTS\r\n* 0 RECENT\r\n"
                      f"* OK [UIDVALIDITY {s.uidvalidity}] UIDs valid\r\n"
                      f"* OK [UIDNEXT {s.next_uid}] Predicted next UID\r\n")
            self.ok(tag, f"[{'READ-ONLY' if self.readonly else 'READ-WRITE'}] {cmd} completed")
        elif not self.selected:
            self.send(f"{tag} BAD select a folder first\r\n")
        elif cmd == "UID SEARCH":
            hits = self.search(args)
            self.send("* SEARCH" + "".join(f" {u}" for u in hits) + "\r\n")
            self.ok(tag)
        elif cmd == "UID FETCH":
            uidset, _, items = args.partition(" ")
            self.fetch(self.match(uidset), items.upper())
            self.ok(tag)
        elif cmd in ("UID STORE", "STORE"):
            uidset, _, rest = args.partition(" ")
            if not self.readonly:
                flags = set(re.findall(r"\\\w+", rest))
                for m in self.match(uidset):
                    m.flags = m.flags - flags if rest.upper().startswith("-") else m.flags | flags
            self.ok(tag)
        elif cmd == "EXPUNGE":
            if not self.readonly:
                s.messages = [m for m in s.messages if "\\Deleted" not in m.flags]
            self.ok(tag)
        elif cmd in ("UID MOVE", "MOVE", "UID COPY", "COPY", "APPEND", "DELETE", "CREATE", "RENAME"):
            if cmd.endswith("MOVE") and not self.readonly:
                gone = {id(m) for m in self.match(args.partition(" ")[0])}
                s.messages = [m for m in s.messages if id(m) not in gone]
            self.ok(tag)
        else:
            self.send(f"{tag} BAD unknown command\r\n")
        return False

    # ---- helpers ----
    def match(self, uidset: str) -> list[Msg]:
        msgs = self.srv.messages
        top = max((m.uid for m in msgs), default=0)
        out = []
        for part in uidset.split(","):
            lo, _, hi = part.partition(":")
            a = top if lo == "*" else int(lo)
            b = a if not hi else (top if hi == "*" else int(hi))
            a, b = sorted((a, b))
            out += [m for m in msgs if a <= m.uid <= b and m not in out]
        return sorted(out, key=lambda m: m.uid)

    def search(self, args: str) -> list[int]:
        words = args.split()
        if not words or words[0].upper() == "ALL":
            return [m.uid for m in self.srv.messages]
        if words[0].upper() == "UID":
            return [m.uid for m in self.match(words[1])] if self.srv.messages else []
        if words[0].upper() == "SINCE":
            d, mon, y = words[1].split("-")
            since = date(int(y), MONTHS[mon.lower()], int(d))
            return [m.uid for m in self.srv.messages if m.internal >= since]
        return []

    def fetch(self, msgs: list[Msg], items: str) -> None:
        seq = {id(m): i for i, m in enumerate(self.srv.messages, 1)}
        for m in msgs:
            parts = []
            if re.search(r"\bUID\b", items):
                parts.append(f"UID {m.uid}")
            if "RFC822.SIZE" in items:
                parts.append(f"RFC822.SIZE {len(m.raw)}")
            if "FLAGS" in items:
                parts.append("FLAGS (" + " ".join(sorted(m.flags)) + ")")
            body = "BODY.PEEK[]" in items or "BODY[]" in items or re.search(r"\bRFC822\b(?!\.)", items)
            if body and "BODY.PEEK[]" not in items and not self.readonly:
                m.flags.add("\\Seen")  # a plain BODY[] marks the message read
            head = f"* {seq[id(m)]} FETCH (" + " ".join(parts)
            if body:
                self.send(f"{head} BODY[] {{{len(m.raw)}}}\r\n".encode() + m.raw + b")\r\n")
            else:
                self.send(head + ")\r\n")

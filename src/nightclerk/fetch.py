"""Read-only mailbox connector: copy new mail from a real mailbox into the AP inbox.

Every run reads var/mail/ap/. `nightclerk fetch` logs in to a real mailbox over IMAP with
TLS and copies each new message there, oldest first. It never changes the mailbox:

  * the folder is opened with EXAMINE, the read-only form of SELECT, so the mail server
    itself refuses any change to messages or flags for the whole session;
  * messages are read with BODY.PEEK[], which leaves them unread;
  * the client refuses to send any command except CAPABILITY, STARTTLS, LOGIN, EXAMINE,
    UID SEARCH, UID FETCH (with only the two item lists below), NOOP and LOGOUT. STORE,
    COPY, MOVE, EXPUNGE, DELETE, APPEND, SELECT and every other command raise before a
    byte is sent. tests/test_fetch.py runs fetch against an IMAP server that records
    every command it receives.

The first fetch from a mailbox only sets a starting point: what is already there is left
alone, so a backlog of old invoices is never paid by surprise. `--since DATE` takes mail
that arrived on or after that date instead. Each later fetch takes messages with a higher
UID than the last one it dealt with. If the server renumbers the folder (a new
UIDVALIDITY), fetch sets a new starting point and says so rather than guess.

Sender authentication. The mailbox's own server checked SPF, DKIM and DMARC when each
message arrived, and wrote the result at the top of the message in an
Authentication-Results header. fetch reads the top one only (a sender can add fake ones
lower down), decides pass, fail or none for the From domain, and records that in an
X-Nightclerk-Fetched header it puts above everything else on the copy. The
`sender_authenticated` check then holds any fetched message that did not pass.

Limits: NIGHTCLERK_IMAP_MAX_MESSAGES per fetch (default 50; the rest come next time) and
NIGHTCLERK_IMAP_MAX_BYTES per message (default 10 MB; a bigger one stays in the mailbox,
logged and reported). Every fetch and every message is logged in var/fetch-log.jsonl.
The password is read from the environment or .env, sent only inside the TLS session, and
never printed or logged.
"""

from __future__ import annotations

import email
import email.policy
import fcntl
import imaplib
import json
import re
import ssl
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from email.utils import getaddresses
from pathlib import Path
from typing import Callable

from .config import Paths, env
from .mail.server import deliver_maildir
from .parse import message_digest

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
SIZE_ITEMS = "(UID RFC822.SIZE)"
BODY_ITEMS = "(UID BODY.PEEK[])"
READ_ONLY_COMMANDS = {"CAPABILITY", "STARTTLS", "LOGIN", "EXAMINE", "UID", "NOOP", "LOGOUT"}
READ_ONLY_UID = {"SEARCH", "FETCH"}
FETCHED_HEADER = "X-Nightclerk-Fetched"
# The server that writes Authentication-Results, for hosts where we know it. Elsewhere set
# NIGHTCLERK_IMAP_AUTHSERV_ID, or the top header is taken as the server's own.
KNOWN_AUTHSERV = {"imap.gmail.com": "mx.google.com"}
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class FetchError(Exception):
    """Something a person must fix (settings, login, folder). The message says what."""


class ReadOnlyViolation(FetchError):
    """A command that could change the mailbox was about to be sent. It never is."""


# ---- settings -------------------------------------------------------------
@dataclass(frozen=True)
class ImapSettings:
    host: str
    user: str
    password: str = field(repr=False)
    port: int = 993
    folder: str = "INBOX"
    tls: str = "ssl"  # ssl | starttls | none (none only for a server on this machine)
    max_messages: int = 50
    max_bytes: int = 10_000_000
    authserv_id: str | None = None
    timeout: float = 60.0

    @property
    def key(self) -> str:
        """Which mailbox and folder a starting point belongs to."""
        return f"{self.user.lower()}@{self.host.lower()}:{self.port}/{self.folder}"


def settings_from_env() -> ImapSettings:
    host, user, password = env("NIGHTCLERK_IMAP_HOST"), env("NIGHTCLERK_IMAP_USER"), env("NIGHTCLERK_IMAP_PASSWORD")
    missing = [n for n, v in (("NIGHTCLERK_IMAP_HOST", host), ("NIGHTCLERK_IMAP_USER", user),
                              ("NIGHTCLERK_IMAP_PASSWORD", password)) if not v]
    if missing:
        raise FetchError(f"set {', '.join(missing)} in .env to fetch from a real mailbox (see .env.example). "
                         "Without them, mail reaches the AP inbox through the sandbox mail server only.")
    tls = (env("NIGHTCLERK_IMAP_TLS", "ssl") or "ssl").lower()
    if tls not in ("ssl", "starttls", "none"):
        raise FetchError(f"NIGHTCLERK_IMAP_TLS must be ssl, starttls or none, not {tls!r}")
    if tls == "none" and host.lower() not in LOCAL_HOSTS:
        raise FetchError("NIGHTCLERK_IMAP_TLS=none is allowed only for a server on this machine (127.0.0.1 or "
                         "localhost): a password must never cross a network unencrypted.")

    def number(name: str, default: int) -> int:
        raw = env(name)
        try:
            value = int(raw) if raw else default
        except ValueError:
            raise FetchError(f"{name} must be a whole number, not {raw!r}") from None
        if value < 1:
            raise FetchError(f"{name} must be at least 1")
        return value

    return ImapSettings(
        host=host, user=user, password=password, tls=tls,
        port=number("NIGHTCLERK_IMAP_PORT", 993 if tls == "ssl" else 143),
        folder=env("NIGHTCLERK_IMAP_FOLDER", "INBOX") or "INBOX",
        max_messages=number("NIGHTCLERK_IMAP_MAX_MESSAGES", 50),
        max_bytes=number("NIGHTCLERK_IMAP_MAX_BYTES", 10_000_000),
        authserv_id=env("NIGHTCLERK_IMAP_AUTHSERV_ID") or KNOWN_AUTHSERV.get(host.lower()),
        timeout=float(number("NIGHTCLERK_IMAP_TIMEOUT", 60)),
    )


# ---- a client that can only read --------------------------------------------
class _ReadOnly:
    """Every command imaplib sends goes through _command, so this is the one door out."""

    def __init__(self, *args, **kwargs):
        self.commands_sent: list[str] = []
        super().__init__(*args, **kwargs)

    def _command(self, name, *args):
        name = str(name).upper()
        shown = name
        if name == "UID":
            sub = str(args[0]).upper() if args else ""
            shown = f"UID {sub}"
            if sub not in READ_ONLY_UID:
                raise ReadOnlyViolation(f"refused to send UID {sub}: nightclerk fetch only reads")
            if sub == "FETCH" and (len(args) != 3 or args[2] not in (SIZE_ITEMS, BODY_ITEMS)):
                raise ReadOnlyViolation("refused to send a FETCH that is not one of the two read-only forms "
                                        f"{SIZE_ITEMS} and {BODY_ITEMS}")
        elif name not in READ_ONLY_COMMANDS:
            raise ReadOnlyViolation(f"refused to send {name}: nightclerk fetch only reads")
        self.commands_sent.append(shown)
        return super()._command(name, *args)


class ReadOnlyIMAP4(_ReadOnly, imaplib.IMAP4):
    pass


class ReadOnlyIMAP4_SSL(_ReadOnly, imaplib.IMAP4_SSL):
    pass


def connect(s: ImapSettings):
    try:
        if s.tls == "ssl":
            return ReadOnlyIMAP4_SSL(s.host, s.port, ssl_context=ssl.create_default_context(), timeout=s.timeout)
        client = ReadOnlyIMAP4(s.host, s.port, timeout=s.timeout)
        if s.tls == "starttls":
            client.starttls(ssl_context=ssl.create_default_context())
        return client
    except (OSError, imaplib.IMAP4.error) as e:
        raise FetchError(f"could not connect to {s.host}:{s.port} ({e})") from None


def _quoted(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _uids(data) -> list[int]:
    words = b" ".join(d for d in data if isinstance(d, bytes)).split()
    return sorted({int(w) for w in words if w.isdigit()})


def _sizes(client, uids: list[int]) -> dict[int, int]:
    typ, data = client.uid("FETCH", ",".join(map(str, uids)), SIZE_ITEMS)
    if typ != "OK":
        raise FetchError(f"the server refused to list message sizes ({data})")
    out: dict[int, int] = {}
    for item in data:
        line = item[0] if isinstance(item, tuple) else item
        if not isinstance(line, bytes):
            continue
        u, n = re.search(rb"\bUID (\d+)", line), re.search(rb"\bRFC822\.SIZE (\d+)", line)
        if u and n:
            out[int(u.group(1))] = int(n.group(1))
    return out


def _body(client, uid: int) -> bytes:
    typ, data = client.uid("FETCH", str(uid), BODY_ITEMS)
    if typ != "OK":
        raise FetchError(f"the server refused to return message UID {uid} ({data})")
    parts = [d for d in data if isinstance(d, tuple) and len(d) == 2]
    for meta, raw in parts:
        if re.search(rb"\bUID %d\b" % uid, meta):
            return raw
    if len(parts) == 1:  # some servers put the UID after the message
        return parts[0][1]
    raise FetchError(f"the server returned no message for UID {uid}")


# ---- sender authentication ----------------------------------------------------
def _domain(addr: str) -> str:
    return addr.strip().strip("<>").rpartition("@")[2].lower().rstrip(".")


def sender_auth(raw: bytes, authserv_id: str | None = None) -> str:
    """pass, fail or none: what the receiving server's own Authentication-Results says about
    the From domain. Only the top header counts, and only if it names the expected server."""
    msg = email.message_from_bytes(raw, policy=email.policy.compat32)
    froms = [a for _, a in getaddresses([str(v) for v in msg.get_all("From", [])]) if "@" in a]
    results = msg.get_all("Authentication-Results", [])
    if len(froms) != 1 or not results:
        return "none"
    dom = _domain(froms[0])
    top = re.sub(r"\([^()]*\)", " ", " ".join(str(results[0]).split()))  # unfold, drop comments
    fields = [f.strip() for f in top.split(";")]
    server = fields[0].split()[0].lower() if fields and fields[0].split() else ""
    if authserv_id and server != authserv_id.lower() and not server.endswith("." + authserv_id.lower()):
        return "none"

    def aligned(d: str) -> bool:
        d = _domain(d)
        return bool(d) and (d == dom or d.endswith("." + dom) or dom.endswith("." + d))

    found: dict[str, list[tuple[str, dict]]] = {}
    for f in fields[1:]:
        m = re.match(r"(dkim|spf|dmarc)\s*=\s*([a-z]+)", f, re.I)
        if m:
            props = {k.lower(): v for k, v in re.findall(r"\b((?:header|smtp)\.[a-z]+)\s*=\s*([^\s;]+)", f, re.I)}
            found.setdefault(m.group(1).lower(), []).append((m.group(2).lower(), props))
    for result, props in found.get("dmarc", []):
        if result == "pass" and _domain(props.get("header.from", dom)) == dom:
            return "pass"
        if result == "fail":
            return "fail"
    for result, props in found.get("dkim", []):
        if result == "pass" and aligned(props.get("header.d") or props.get("header.i") or ""):
            return "pass"
    for result, props in found.get("spf", []):
        if result == "pass" and aligned(props.get("smtp.mailfrom") or ""):
            return "pass"
    return "fail" if found else "none"


def stamp(raw: bytes, *, uidvalidity: int, uid: int, auth: str, at: str) -> bytes:
    """Our header goes above everything the sender wrote, so the first copy of it is always ours."""
    eol = b"\r\n" if b"\r\n" in raw[:4096] else b"\n"
    line = f"{FETCHED_HEADER}: imap; uidvalidity={uidvalidity}; uid={uid}; sender-auth={auth}; fetched-at={at}"
    return line.encode("ascii") + eol + raw


# ---- state and log ------------------------------------------------------------
def state_file(paths: Paths) -> Path:
    return paths.var / "imap-state.json"


def log_file(paths: Paths) -> Path:
    return paths.var / "fetch-log.jsonl"


def _load_state(paths: Paths) -> dict:
    p = state_file(paths)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        raise FetchError(f"{p} is damaged. Move it aside to set a new starting point "
                         "(the next fetch then copies nothing it has not been asked to).") from None


def _save_state(paths: Paths, state: dict) -> None:
    p = state_file(paths)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(p)


def _log(paths: Paths, **entry) -> None:
    with log_file(paths).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _copied_before(paths: Paths, key: str, uidvalidity: int) -> set[int]:
    p = log_file(paths)
    out: set[int] = set()
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("mailbox") == key and e.get("uidvalidity") == uidvalidity and e.get("action") == "copied":
                out.add(e["uid"])
    return out


@contextmanager
def _lock(paths: Paths):
    paths.var.mkdir(parents=True, exist_ok=True)
    with open(paths.var / "fetch.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise FetchError("another fetch is running") from None
        yield


def _imap_date(d: date) -> str:
    return f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year}"


def _mb(n: int) -> str:
    return f"{n / 1_000_000:.1f} MB"


# ---- the fetch ------------------------------------------------------------------
def fetch(paths: Paths, s: ImapSettings, *, since: date | None = None, check_only: bool = False,
          connector: Callable[[ImapSettings], object] = connect, now: datetime | None = None) -> dict:
    """Copy new messages into var/mail/ap. Returns {"copied", "skipped", "waiting", "lines", ...}."""
    now = now or datetime.now(timezone.utc)
    at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    with _lock(paths):
        state = _load_state(paths)
        client = connector(s)
        try:
            try:
                client.login(s.user, s.password)
            except imaplib.IMAP4.error as e:
                raise FetchError(f"{s.host} refused the login for {s.user} ({e}). Use an app password "
                                 "where the provider offers one (Gmail, Fastmail and iCloud do).") from None
            try:
                typ, data = client.select(_quoted(s.folder), readonly=True)
                if typ != "OK":
                    raise FetchError(f"could not open the folder {s.folder!r} read-only ({data})")
                exists = int(data[0]) if data and data[0] and data[0].isdigit() else 0
                uv = client.response("UIDVALIDITY")[1]
                if not uv or not uv[0]:
                    raise FetchError("the server did not report UIDVALIDITY, so fetch cannot keep track of "
                                     "what it has copied. Nothing was copied.")
                uidvalidity = int(uv[0])
                nxt = client.response("UIDNEXT")[1]
                if nxt and nxt[0]:  # every UID from here on is new mail
                    highest = int(nxt[0]) - 1
                else:
                    typ, data = client.uid("SEARCH", "UID", "*") if exists else ("OK", [b""])
                    highest = max(_uids(data), default=0) if typ == "OK" else 0
                result = _fetch_selected(paths, s, client, state, uidvalidity=uidvalidity, highest=highest,
                                         exists=exists, since=since, check_only=check_only, at=at)
            except (imaplib.IMAP4.error, OSError) as e:
                raise FetchError(f"the session with {s.host} failed ({e}). Messages copied before that are in "
                                 "the AP inbox; the next fetch carries on from there.") from None
        finally:
            try:
                client.logout()
            except Exception:
                pass
        result["commands_sent"] = list(getattr(client, "commands_sent", []))
        return result


def _fetch_selected(paths: Paths, s: ImapSettings, client, state: dict, *, uidvalidity: int, highest: int,
                    exists: int, since: date | None, check_only: bool, at: str) -> dict:
    key = s.key
    st = state.get(key)
    lines = [f"Logged in to {s.host} as {s.user}. {s.folder} opened read-only: {exists} message"
             f"{'' if exists == 1 else 's'}."]
    out = {"copied": [], "skipped": [], "waiting": 0, "lines": lines, "starting_point": None}
    renumbered = st is not None and st.get("uidvalidity") != uidvalidity
    if check_only:
        if st is None or renumbered:
            lines.append(f"No starting point yet: the first fetch leaves these {exists} alone and copies only mail "
                         "that arrives after it (or use --since). Nothing copied.")
        else:
            lines.append(f"Last fetch dealt with everything up to UID {st['last_uid']} ({st.get('updated_at', '?')}). "
                         "Nothing copied: --check only looks.")
        return out
    if st is None or renumbered:
        st = {"uidvalidity": uidvalidity, "last_uid": highest if since is None else 0, "started_at": at,
              "updated_at": at, "started_with": "since " + since.isoformat() if since else "now",
              "label": f"{s.user} on {s.host}:{s.port}, folder {s.folder}"}
        state[key] = st
        _save_state(paths, state)
        if renumbered:
            lines.append(f"The server renumbered {s.folder} (UIDVALIDITY is now {uidvalidity}), so fetch cannot "
                         "tell old mail from new. It set a new starting point.")
        if since is None:
            out["starting_point"] = highest
            _log(paths, at=at, mailbox=key, event="starting_point", uidvalidity=uidvalidity, last_uid=highest,
                 renumbered=renumbered)
            lines.append(f"First fetch from this folder: starting point set at UID {highest}. The {exists} message"
                         f"{'' if exists == 1 else 's'} already there are left alone; mail that arrives from now on is "
                         "copied by the next fetch. To take earlier mail, run `nightclerk fetch --since YYYY-MM-DD`.")
            return out

    last = int(st["last_uid"])
    if since is not None:
        typ, data = client.uid("SEARCH", "SINCE", _imap_date(since))
        found = _uids(data) if typ == "OK" else []
        done = _copied_before(paths, key, uidvalidity)
        todo = [u for u in found if u not in done]
    else:
        typ, data = client.uid("SEARCH", "UID", f"{last + 1}:*")
        todo = [u for u in (_uids(data) if typ == "OK" else []) if u > last]  # n:* always matches the last one
    batch, out["waiting"] = todo[: s.max_messages], max(0, len(todo) - s.max_messages)
    sizes = _sizes(client, batch) if batch else {}
    inbox = paths.mail / "ap"
    auths: dict[str, int] = {}
    for uid in batch:
        size = sizes.get(uid, 0)
        raw = None if size > s.max_bytes else _body(client, uid)
        if raw is None or len(raw) > s.max_bytes:
            size = max(size, len(raw or b""))
            out["skipped"].append({"uid": uid, "size": size})
            _log(paths, at=at, mailbox=key, uidvalidity=uidvalidity, uid=uid, action="left_in_mailbox_too_large",
                 size=size, limit=s.max_bytes)
        else:
            auth = sender_auth(raw, s.authserv_id)
            copy = stamp(raw, uidvalidity=uidvalidity, uid=uid, auth=auth, at=at)
            name = deliver_maildir(inbox, copy)
            froms = getaddresses([str(v) for v in email.message_from_bytes(raw, policy=email.policy.compat32)
                                 .get_all("From", [])])
            _log(paths, at=at, mailbox=key, uidvalidity=uidvalidity, uid=uid, action="copied", size=len(raw),
                 sha256=message_digest(copy), maildir_name=name, sender_auth=auth,
                 from_domain=_domain(froms[0][1]) if froms else "")
            out["copied"].append({"uid": uid, "size": len(raw), "sender_auth": auth})
            auths[auth] = auths.get(auth, 0) + 1
        st["last_uid"] = max(int(st["last_uid"]), uid)
        st["updated_at"] = at
        _save_state(paths, state)  # after every message: a crash repeats at most one, and the ledger dedupes it
    if not batch:
        st["updated_at"] = at
        _save_state(paths, state)
    _log(paths, at=at, mailbox=key, event="fetch", uidvalidity=uidvalidity, copied=len(out["copied"]),
         left_too_large=len(out["skipped"]), waiting=out["waiting"], since=since.isoformat() if since else None)

    n = len(out["copied"])
    if n:
        uids = [c["uid"] for c in out["copied"]]
        span = f"UID {uids[0]}" if n == 1 else f"UIDs {uids[0]} to {uids[-1]}"
        words = {"pass": "passed", "fail": "failed", "none": "gave no verdict"}
        how = ", ".join(f"{auths[k]} {words[k]}" for k in ("pass", "fail", "none") if k in auths)
        lines.append(f"Copied {n} message{'' if n == 1 else 's'} into the AP inbox ({span}). "
                     f"The mail server's sender checks (SPF, DKIM, DMARC): {how}; an invoice that did not pass is "
                     "held for you. Run `nightclerk run` to process them.")
    else:
        lines.append("No new mail." if not out["skipped"] else "Nothing copied.")
    for sk in out["skipped"]:
        lines.append(f"Left UID {sk['uid']} in the mailbox: it is {_mb(sk['size'])}, over the {_mb(s.max_bytes)} limit. "
                     "Deal with it by hand.")
    if out["waiting"]:
        lines.append(f"{out['waiting']} more new message{'' if out['waiting'] == 1 else 's'} waiting: the next fetch "
                     f"takes them ({s.max_messages} per fetch).")
    lines.append("Nothing in the mailbox was changed: read-only session, messages left unread.")
    return out


def describe_state(paths: Paths) -> list[str]:
    """For `nightclerk status`."""
    try:
        state = _load_state(paths)
    except FetchError as e:
        return [str(e)]
    return [f"{v.get('label', k)}: dealt with up to UID {v['last_uid']}, last fetch {v.get('updated_at', '?')}"
            for k, v in state.items()]

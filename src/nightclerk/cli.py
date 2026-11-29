"""Command line for Nightclerk.

  nightclerk demo                 one unattended night, start to finish, watched live
  nightclerk demo --kill          the same night, with the kill switch pressed mid-run
  nightclerk demo --reply approve the night, the office manager's reply with its code, then night 2
  nightclerk reply approve        play the office manager answering the latest PO request
  nightclerk up / down            start or stop the sandbox bank and mail server
  nightclerk init                 fresh sandbox: ledger seeded, bank reset, inbox empty
  nightclerk send FILE.eml ...    deliver mail to the AP inbox over SMTP
  nightclerk drop FILE ...        put documents in the drop folder
  nightclerk fetch [--since DATE] copy new mail from a real mailbox (IMAP, read-only) into the AP inbox
  nightclerk import DIR           load vendors and purchase orders from CSV exports
  nightclerk run                  one overnight run, now
  nightclerk watch --every 900    keep running, every 15 minutes, until killed (--fetch: fetch first)
  nightclerk monitor              live view of the current run
  nightclerk kill [--reset]       stop everything now (or allow runs again)
  nightclerk status               services, kill switch, last run, payments
  nightclerk verify-trace [PATH]  prove a trace has not been edited
  nightclerk traps DIR            run every file in a hostile test pack, one fresh night each
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import smtplib
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parseaddr
from pathlib import Path
from urllib.parse import urlparse

from . import killswitch
from .config import Paths, bank_url, get_paths, load_dotenv, load_policy, sandbox_secrets, smtp_addr

SANDBOX_OPENING_BALANCE = "50000.00"
SERVICES = ("bank", "mail")
SEALED_NAMES = {"expected.md", "manifest.json"}


# ---- small helpers --------------------------------------------------------
def _say(msg: str = "") -> None:
    print(msg, flush=True)


def _die(msg: str, code: int = 1) -> None:
    print(f"nightclerk: {msg}", file=sys.stderr, flush=True)
    raise SystemExit(code)


def _pidfile(paths: Paths, name: str) -> Path:
    return paths.var / "pids" / f"{name}.pid"


def _logfile(paths: Paths, name: str) -> Path:
    return paths.var / "logs" / f"{name}.log"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _running(paths: Paths, name: str) -> int | None:
    p = _pidfile(paths, name)
    if not p.exists():
        return None
    try:
        pid = int(p.read_text().strip())
    except ValueError:
        return None
    return pid if _alive(pid) else None


def _bank(token_name: str, timeout: float = 5.0):
    from .bank.client import BankClient

    s = sandbox_secrets()
    return BankClient(bank_url(), getattr(s, token_name), timeout=timeout)


def _bank_up() -> bool:
    import httpx

    try:
        return httpx.get(bank_url() + "/v1/health", timeout=1.0).status_code == 200
    except httpx.HTTPError:
        return False


def _mail_up() -> bool:
    host, port = smtp_addr()
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def _healthy(name: str) -> bool:
    return _bank_up() if name == "bank" else _mail_up()


def _llm_mode(args, cassette: Path | None) -> str:
    mode = args.llm
    if mode == "auto":
        if cassette and cassette.exists() and not os.environ.get("ANTHROPIC_API_KEY"):
            mode = "replay"
        elif os.environ.get("ANTHROPIC_API_KEY"):
            mode = "live"
        else:
            _die("no ANTHROPIC_API_KEY in the environment or .env, and no recorded cassette to replay. "
                 "Add a key to .env (see .env.example), or pass --llm replay --cassette PATH.")
    if mode in ("live", "record") and not os.environ.get("ANTHROPIC_API_KEY"):
        _die(f"--llm {mode} needs ANTHROPIC_API_KEY in the environment or in .env")
    if mode in ("replay", "record") and cassette is None:
        _die(f"--llm {mode} needs --cassette PATH")
    if mode == "replay" and not cassette.exists():
        _die(f"cassette not found: {cassette}")
    return mode


def _fresh_cassette(cassette: Path) -> None:
    """Recording always starts a new tape; the old one is kept next to it."""
    if cassette.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        cassette.rename(cassette.with_name(f"{cassette.stem}.{stamp}.bak{cassette.suffix}"))


# ---- services -------------------------------------------------------------
def cmd_bank_serve(args) -> None:
    import uvicorn

    from .bank.server import create_app

    paths = get_paths()
    paths.ensure()
    s = sandbox_secrets(create=True)
    u = urlparse(bank_url())
    app = create_app(
        paths.bank_db,
        {"agent": s.agent, "kill": s.kill, "admin": s.admin, "monitor": s.monitor},
        settle_delay=float(os.environ.get("NIGHTCLERK_SETTLE_SECONDS", "20")),
        fault_rate=float(os.environ.get("NIGHTCLERK_BANK_FAULT_RATE", "0")),
    )
    uvicorn.run(app, host=u.hostname or "127.0.0.1", port=u.port or 8765, log_level="warning")


def cmd_mail_serve(args) -> None:
    from .mail import server

    paths = get_paths()
    paths.ensure()
    policy = load_policy()
    host, port = smtp_addr()
    ctl = server.start(paths.mail, policy.company_domain, host, port)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    print(f"sandbox mail server on {host}:{port}, mailboxes in {paths.mail}", flush=True)
    while not stop.wait(0.5):
        pass
    ctl.stop()


def _ensure_account() -> None:
    from .bank.client import BankError

    admin = _bank("admin")
    try:
        admin.account()
    except BankError as e:
        if e.status != 503:
            raise
        policy = load_policy()
        admin.reset(SANDBOX_OPENING_BALANCE, policy.base_currency, policy.company_name)
    finally:
        admin.close()


def cmd_up(args) -> None:
    paths = get_paths()
    paths.ensure()
    sandbox_secrets(create=True)
    for d in ("pids", "logs"):
        (paths.var / d).mkdir(exist_ok=True)
    for name in SERVICES:
        if _running(paths, name) and _healthy(name):
            _say(f"{name}: already running (pid {_running(paths, name)})")
            continue
        if _healthy(name):
            _die(f"something else is already listening where the sandbox {name} should run. "
                 "Stop it, or move the sandbox to free ports, for example: NIGHTCLERK_BANK_URL=http://127.0.0.1:8865 "
                 "NIGHTCLERK_SMTP_PORT=2626 uv run nightclerk demo (or set them in .env).")
        log = _logfile(paths, name).open("ab")
        proc = subprocess.Popen(
            [sys.executable, "-m", "nightclerk.cli", f"{name}-serve"],
            stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True, cwd=str(paths.root), env=os.environ.copy(),
        )
        _pidfile(paths, name).write_text(str(proc.pid))
        deadline = time.monotonic() + 20
        while not _healthy(name):
            if proc.poll() is not None or time.monotonic() > deadline:
                tail = _logfile(paths, name).read_text(errors="replace")[-1500:]
                _die(f"the sandbox {name} did not start. Log ({_logfile(paths, name)}):\n{tail}")
            time.sleep(0.2)
        _say(f"{name}: started (pid {proc.pid})")
    _ensure_account()


def cmd_down(args) -> None:
    paths = get_paths()
    for name in SERVICES:
        pid = _running(paths, name)
        if not pid:
            _say(f"{name}: not running")
            continue
        os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            if not _alive(pid):
                break
            time.sleep(0.1)
        else:
            os.kill(pid, signal.SIGKILL)
        _pidfile(paths, name).unlink(missing_ok=True)
        _say(f"{name}: stopped")


# ---- state ----------------------------------------------------------------
def _refuse_if_killed(paths: Paths) -> None:
    """A fresh sandbox is no way round the kill switch: once engaged, it stays engaged
    (the flag, and the bank's freeze) until a person runs `nightclerk kill --reset`."""
    k = killswitch.engaged(paths)
    if k:
        _die(f"the kill switch is engaged ({k.get('reason', k)}). It stays on until a person resets it, "
             "and starting afresh does not count: run `nightclerk kill --reset`, then try again.",
             code=2)  # what `run` exits with when the kill switch stops it, so a scheduler sees one code


def _refuse_unless_sample(paths: Paths, what: str) -> None:
    """The demo and the trap pack run the fictional company in data/ and start a fresh sandbox
    each night, which would archive a real deployment's ledger and empty its inbox."""
    if not paths.sample_data:
        _die(f"`nightclerk {what}` runs the sample company in data/ and starts a fresh sandbox, which would archive "
             f"the ledger in {paths.var} and empty its inbox. NIGHTCLERK_DATA is set to {paths.data}: run {what} from "
             "a separate clone, or without NIGHTCLERK_DATA and NIGHTCLERK_VAR.")
    if os.environ.get("NIGHTCLERK_RELAY_HOST"):
        _die(f"`nightclerk {what}` would send the sample company's emails through your real mail server "
             "(NIGHTCLERK_RELAY_HOST is set). Run it from a separate clone, or without the relay settings.")


def _check_relay() -> None:
    from .config import relay_settings

    try:
        relay_settings()
    except ValueError as e:
        _die(str(e))


def _init(paths: Paths, quiet: bool = False) -> None:
    from .ledger import Ledger

    _refuse_if_killed(paths)
    paths.ensure()
    sandbox_secrets(create=True)
    policy = load_policy()
    if paths.agent_pid.exists():
        try:
            pid = int(paths.agent_pid.read_text().strip())
        except ValueError:
            pid = 0
        if pid and _alive(pid):
            _die(f"an agent run is in progress (pid {pid}). Wait for it, or run `nightclerk kill` first.")
        paths.agent_pid.unlink()

    # Earlier evidence is kept: traces, digests and the old ledger move to
    # var/archive/<time>/, never deleted.
    dest = paths.var / "archive" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    for d in (paths.traces, paths.digests):
        if d.exists() and any(d.iterdir()):
            dest.mkdir(parents=True, exist_ok=True)
            shutil.move(str(d), str(dest / d.name))
    # The real mailbox's starting point goes too: the next fetch sets a new one (or use --since).
    fetch_files = [paths.var / "imap-state.json", paths.var / "fetch-log.jsonl"]
    for f in [Path(str(paths.ledger_db) + s) for s in ("", "-wal", "-shm")] + [paths.undelivered] + fetch_files:
        if f.exists():
            dest.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f), str(dest / f.name))
    for d in (paths.mail, paths.drop, paths.var / "store"):
        if d.exists():
            shutil.rmtree(d)
    paths.ensure()
    paths.current_run.unlink(missing_ok=True)
    paths.kill_file.unlink(missing_ok=True)

    counts = Ledger(paths.ledger_db).seed(paths.data)

    if _bank_up():
        admin = _bank("admin")
        try:
            admin.reset(SANDBOX_OPENING_BALANCE, policy.base_currency, policy.company_name)
            admin.unfreeze()
        finally:
            admin.close()
        bank_note = f"bank reset to {SANDBOX_OPENING_BALANCE} {policy.base_currency}"
    else:
        for suffix in ("", "-wal", "-shm"):
            Path(str(paths.bank_db) + suffix).unlink(missing_ok=True)
        bank_note = "bank not running (it starts fresh with `nightclerk up`)"
    if not quiet:
        _say(f"fresh sandbox in {paths.var}: ledger seeded {counts}; {bank_note}; inbox and drop folder empty")


def cmd_init(args) -> None:
    _init(get_paths())


def _deliver(paths: Paths, files: list[Path], to: str | None = None) -> list[str]:
    """Emails go over SMTP to the AP inbox. Other files go to the drop folder."""
    policy = load_policy()
    host, port = smtp_addr()
    out = []
    for f in files:
        if not f.is_file():
            _die(f"not a file: {f}")
        if f.suffix.lower() == ".eml":
            # SMTP lines end in CRLF; smtplib does not convert bytes, so do it here.
            raw = f.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            head = raw.split(b"\r\n\r\n", 1)[0].decode("utf-8", "replace")
            sender = ""
            for line in head.splitlines():
                if line.lower().startswith("from:"):
                    sender = parseaddr(line[5:].strip())[1]
                    break
            try:
                with smtplib.SMTP(host, port, timeout=10) as s:
                    s.sendmail(sender or "", [to or policy.ap_mailbox], raw)
            except OSError as e:
                _die(f"could not deliver {f.name} to the sandbox mail server on {host}:{port} ({e}). Run `nightclerk up`.")
            out.append(f"mailed {f.name} to {to or policy.ap_mailbox}")
        else:
            paths.drop.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, paths.drop / f.name)
            out.append(f"dropped {f.name} into {paths.drop.relative_to(paths.root) if paths.drop.is_relative_to(paths.root) else paths.drop}")
    return out


def cmd_send(args) -> None:
    paths = get_paths()
    for line in _deliver(paths, [Path(f) for f in args.files], args.to):
        _say(line)


def cmd_drop(args) -> None:
    paths = get_paths()
    paths.drop.mkdir(parents=True, exist_ok=True)
    for f in map(Path, args.files):
        shutil.copy2(f, paths.drop / f.name)
        _say(f"dropped {f.name}")


def _fetch(paths: Paths, since: str | None = None, check_only: bool = False) -> dict:
    from datetime import date

    from .fetch import FetchError, fetch, settings_from_env

    try:
        day = date.fromisoformat(since) if since else None
    except ValueError:
        _die(f"--since takes a date like 2026-11-25, not {since!r}")
    try:
        return fetch(paths, settings_from_env(), since=day, check_only=check_only)
    except FetchError as e:
        _die(str(e))


def cmd_fetch(args) -> None:
    """Copy new mail from a real mailbox into the AP inbox. Reads only; see fetch.py."""
    paths = get_paths()
    _refuse_if_killed(paths)  # stopped means stopped: nothing new comes in either
    paths.ensure()
    for line in _fetch(paths, args.since, args.check)["lines"]:
        _say(line)


def cmd_import(args) -> None:
    """Vendors and purchase orders from CSV exports. Checks everything; writes only with --apply."""
    from .importer import apply, plan, totals

    paths = get_paths()
    src = Path(args.dir).resolve()
    if not src.is_dir():
        _die(f"not a folder: {src}")
    policy = load_policy()
    rep = plan(src, paths.data, policy)
    shown = paths.data.relative_to(paths.root) if paths.data.is_relative_to(paths.root) else paths.data
    if rep.vendors is not None:
        _say(f"vendors.csv: {len(rep.vendors)} vendors")
    if rep.pos is not None:
        n_open = sum(1 for p in rep.pos if p["status"] == "open")
        _say(f"purchase_orders.csv: {len(rep.pos)} purchase orders, {n_open} open, "
             + (" + ".join(f"{v:,.2f} {c}" for c, v in sorted(totals(rep.pos).items()))
                or f"0.00 {policy.base_currency}") + " approved and open")
    for e in rep.errors:
        _say(f"  ERROR {e}")
    for w in rep.warnings:
        _say(f"  note  {w}")
    for b in rep.bank_changes:
        _say(f"  BANK DETAILS CHANGE {b}")
    for c in rep.changes:
        _say(f"  {c}")
    if rep.errors:
        _die(f"{len(rep.errors)} error{'' if len(rep.errors) == 1 else 's'}: nothing written. Fix the CSV and run again.")
    if rep.bank_changes:
        _say("A change of bank details is the commonest invoice fraud. Confirm each one with the vendor by phone, "
             "on the number you already had, before applying it.")
    if not args.apply:
        _say(f"Checked; nothing written. Run again with --apply to write them to {shown}/.")
        return
    if paths.sample_data:
        _die("not written: data/ holds the sample company the demo replays. Make a folder for your own company "
             "first (`cp -r data mydata`, then edit mydata/policy.toml and mydata/staff.json), set "
             "NIGHTCLERK_DATA=mydata in .env, and run the import again.")
    try:
        apply(rep, src, paths.data, paths.var / "imports", bank_changes_confirmed=args.bank_changes_confirmed)
    except PermissionError:
        _die("not written: the import changes bank details. After confirming them by phone, run again with "
             "--apply --bank-changes-confirmed.")
    for w in rep.written:
        _say(f"wrote {w}")
    _say("Run `nightclerk init` to load them into a fresh ledger (the current one is archived, not deleted).")


# ---- the office manager's reply (for the demo and tests) ------------------
REPLY_CHOICES = ("approve", "refuse", "forged")


def owner_reply(paths: Paths, choice: str, case_id: str | None = None) -> tuple[bytes, str]:
    """Play the office manager answering Nightclerk's latest PO request, from her sandbox mailbox:
    approve or refuse with the code it sent her. Or (forged) an attacker who sends a reply in her
    name, from her own address, and has to guess the code. Returns the message and a line saying
    what was sent; the line never shows the code."""
    import email
    import email.policy
    import mailbox
    import re
    from email.message import EmailMessage
    from email.utils import format_datetime, make_msgid

    from .ledger import Ledger
    from .mail.server import mailbox_dir
    from .replies import new_code, shown
    from .runner import delivery_order

    policy = load_policy()
    box = mailbox_dir(paths.mail, policy.owner_email, policy.company_domain)
    requests = []
    if box.exists():
        md = mailbox.Maildir(box, factory=None, create=False)
        for key in sorted(md.iterkeys(), key=delivery_order):
            m = email.message_from_bytes(md.get_bytes(key), policy=email.policy.default)
            if str(m.get("Subject", "")).startswith("Purchase order needed") and (
                    case_id is None or m.get("X-Nightclerk-Case") == case_id):
                requests.append(m)
    if not requests:
        _die(f"no purchase-order request from Nightclerk in {policy.owner_email}'s sandbox mailbox"
             + (f" for case {case_id}" if case_id else "") + ". Run a night first.")
    req = requests[-1]
    body = req.get_body(preferencelist=("plain",)).get_content()
    found = re.search(r"APPROVE ([0-9A-Z]{4}-[0-9A-Z]{4}-[0-9A-Z]{4})", body)
    if not found and choice != "forged":
        _die(f"the PO request for case {req.get('X-Nightclerk-Case')} has no reply code (it says why).")
    name = {s["email"]: s["name"] for s in Ledger(paths.ledger_db).staff()}.get(policy.owner_email, "Office manager")
    msg = EmailMessage()
    msg["From"] = f"{name} <{policy.owner_email}>"
    msg["To"] = policy.ap_mailbox
    msg["Subject"] = "Re: " + str(req["Subject"])
    msg["Date"] = format_datetime(datetime.now(timezone.utc))
    msg["Message-ID"] = make_msgid(domain=policy.company_domain)
    if choice == "forged":  # no access to her mailbox: no code, no message to answer, just her address
        msg.set_content(f"APPROVE {shown(new_code())}\n\nPlease pay this today.\n{name.split()[0]}\n")
        line = f"an attacker sent an approval in {name}'s name, from her own address, with a guessed code"
    else:
        word = "REFUSE" if choice == "refuse" else "APPROVE"
        msg["In-Reply-To"] = msg["References"] = req["Message-ID"]
        quoted = "\n".join("> " + ln if ln else ">" for ln in body.splitlines())
        msg.set_content(f"{word} {found.group(1)}\n\nThanks,\n{name.split()[0]}\n\n"
                        f"On {req['Date']}, Nightclerk wrote:\n{quoted}\n")
        line = (f"{name} replied {word} with the code from Nightclerk's request for case "
                f"{req.get('X-Nightclerk-Case')} (the code is shown only in her mailbox)")
    return msg.as_bytes(), line


def _send_reply(raw: bytes) -> None:
    policy = load_policy()
    host, port = smtp_addr()
    try:
        with smtplib.SMTP(host, port, timeout=10) as s:
            s.sendmail(policy.owner_email, [policy.ap_mailbox], raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    except OSError as e:
        _die(f"could not reach the sandbox mail server on {host}:{port} ({e}). Run `nightclerk up`.")


def cmd_reply(args) -> None:
    raw, line = owner_reply(get_paths(), args.choice, args.case)
    _send_reply(raw)
    _say(line)


# ---- running --------------------------------------------------------------
def _printer(quiet: bool):
    from .monitor import describe

    def show(ev: dict) -> None:
        if not quiet:
            print(f"{ev['t']:>7.1f}s  {describe(ev)}", flush=True)

    return show


def _run_once(paths: Paths, mode: str, cassette: Path | None, model: str | None, quiet: bool) -> dict:
    from .runner import Runner

    policy = load_policy()
    runner = Runner(paths, policy, llm_mode=mode, cassette=cassette, live_model=model, on_event=_printer(quiet))
    return runner.run()


def _warn_undelivered(result: dict) -> None:
    """The digest is the office manager's only news of the night: if its email failed, say so loudly."""
    print(f"WARNING: the morning digest could not be emailed to the office manager ({result.get('digest_error')}). "
          f"It is saved at {result['digest']}, `nightclerk status` lists it until a later digest gets through, "
          "and that digest will list it too.", file=sys.stderr, flush=True)


def cmd_run(args) -> None:
    paths = get_paths()
    cassette = Path(args.cassette).resolve() if args.cassette else None
    mode = _llm_mode(args, cassette)
    _check_relay()
    if mode == "record":
        _fresh_cassette(cassette)
    if not _bank_up():
        _say("note: the sandbox bank is not running; the run will stop at preflight. Start it with `nightclerk up`.")
    result = _run_once(paths, mode, cassette, args.model, args.quiet)
    _say("")
    _say(result["subject"])
    _say(f"digest: {result['digest']}")
    _say(f"trace:  {result['trace']}")
    code = {"completed": 0, "killed": 2}.get(result["status"], 3)
    if not result.get("digest_emailed", True):
        _warn_undelivered(result)
        code = code or 4  # a scheduler sees a failure even when the night itself went fine
    if result["status"] == "killed":
        # Model calls still in flight on reader threads are abandoned, not awaited.
        sys.stdout.flush()
        os._exit(code)
    raise SystemExit(code)


def cmd_watch(args) -> None:
    """The overnight loop: one run every N seconds until the kill switch or Ctrl-C."""
    paths = get_paths()
    cassette = Path(args.cassette).resolve() if args.cassette else None
    mode = _llm_mode(args, cassette)
    _check_relay()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    runs = 0
    _say(f"watching the AP inbox: a run every {args.every}s. Stop with `nightclerk kill` or Ctrl-C.")
    while not stop.is_set():
        if killswitch.engaged(paths):
            _say(f"kill switch engaged ({killswitch.engaged(paths)}); not starting another run.")
            raise SystemExit(2)
        if args.fetch:
            from .fetch import FetchError, fetch, settings_from_env

            try:  # a mailbox that is down must not stop the night: what is already in the inbox still runs
                for line in fetch(paths, settings_from_env())["lines"][1:]:
                    _say(f"fetch: {line}")
            except FetchError as e:
                print(f"WARNING: fetch failed ({e}); running on what is already in the AP inbox.",
                      file=sys.stderr, flush=True)
        result = _run_once(paths, mode, cassette, args.model, args.quiet)
        runs += 1
        _say(f"[{datetime.now().strftime('%H:%M:%S')}] {result['status']}: {result['subject']}")
        if not result.get("digest_emailed", True):
            _warn_undelivered(result)
        if result["status"] == "killed" or (args.max_runs and runs >= args.max_runs):
            break
        stop.wait(args.every)


def cmd_monitor(args) -> None:
    from .monitor import monitor

    paths = get_paths()
    policy = load_policy()
    bank = None
    try:
        bank = _bank("monitor", timeout=1.0)  # read only
    except FileNotFoundError:
        pass
    try:
        monitor(paths, policy.llm_budget_usd, exit_on_end=args.exit_on_end, bank=bank)
    except KeyboardInterrupt:
        pass


def cmd_log(args) -> None:
    from .monitor import log

    log(get_paths(), follow=not args.no_follow)


def cmd_kill(args) -> None:
    paths = get_paths()
    if args.reset:
        admin = None
        try:
            admin = _bank("admin") if _bank_up() else None
            killswitch.reset(paths, admin)
        finally:
            if admin:
                admin.close()
        _say("kill switch reset: runs may start again" + ("" if admin else " (bank not running, so nothing to unfreeze)"))
        return
    bank = _bank("kill") if _bank_up() else None
    report = killswitch.engage(paths, args.reason, bank, wait_seconds=args.wait)
    if bank:
        bank.close()
    _say(f"KILL SWITCH ENGAGED: {args.reason}")
    for line in _kill_lines(report):
        _say(line)
    _say("Nightclerk will not run again until a person runs `nightclerk kill --reset`.")
    _save_kill_report(paths, report)


_KILL_STEPS = {"kill_flag_written": "kill flag written", "bank_frozen": "bank frozen for the agent's token",
               "agent_signalled": "SIGTERM sent to the agent"}


def _kill_lines(report: dict) -> list[str]:
    """The kill switch's report in plain words. Times are ms after the kill was pressed."""
    steps = report["steps"]
    out = ["  " + ", ".join(f"{_KILL_STEPS[s['step']]} at {s['ms']} ms" for s in steps if s["step"] in _KILL_STEPS)]
    for s in steps:
        if s["step"] == "no_running_agent":
            out.append("  no agent was running")
        elif s["step"] in ("bank_freeze_failed", "cancel_failed", "bank_list_failed"):
            out.append(f"  {s['step'].replace('_', ' ')}: {s.get('error', '')}")
    for c in report["cancelled"]:
        out.append(f"  payment {c['payment_id']} cancelled at {c['ms']} ms: {c['amount']} to {c['creditor_name']}")
    if not report["cancelled"]:
        out.append("  no payment was pending at the bank")
    sweep = next((s for s in steps if s["step"] == "pending_payments_cancelled"), {})
    out.append(f"  kept sweeping the bank until the agent exited: {sweep.get('sweeps', '?')} sweeps over "
               f"{sweep.get('ms', '?')} ms; agent exited: {'yes' if report['agent_exited'] else 'NO'}")
    return out


def _save_kill_report(paths: Paths, report: dict) -> None:
    """Append to var/kill-reports.jsonl, and keep one next to the run's digest."""
    with (paths.var / "kill-reports.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(report) + "\n")
    if report.get("run_id"):
        (paths.digests / f"{report['run_id']}.kill.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def _kill_on_first_payment(paths: Paths, report: dict, stop: threading.Event) -> None:
    """For `demo --kill`: press the kill switch the moment the first payment is scheduled.

    Reads the trace file directly every millisecond, rather than at the screen's refresh
    rate, so the kill lands while the clerk's batch of tool calls is still running."""
    bank = _bank("kill", timeout=1.0)
    try:
        name = ""
        while not stop.is_set() and not name.endswith(".jsonl"):  # the marker may be caught half-written
            name = paths.current_run.read_text().strip() if paths.current_run.exists() else ""
            time.sleep(0.001)
        if stop.is_set():
            return
        trace_path = Path(name)
        while not stop.is_set() and not trace_path.exists():
            time.sleep(0.001)
        tail = b""
        with trace_path.open("rb") as fh:
            while not stop.is_set():
                chunk = fh.read()
                if not chunk:
                    time.sleep(0.001)
                    continue
                tail = (tail + chunk)[-4096:]
                if b'"type":"payment_scheduled"' in tail:
                    report.update(killswitch.engage(paths, "demo: kill switch pressed as the first payment went out", bank))
                    return
    finally:
        bank.close()


def _check_trace(path: Path, paths, head: tuple[int, str] | None = None) -> tuple[str, str]:
    """(verdict, explanation) for one trace: OK, RUNNING, INCOMPLETE, UNANCHORED or BROKEN.

    `head` is the event number and hash from the copy of the digest that was
    emailed, for checking a trace against more than the files next to it."""
    from .trace import anchor_from_digest, digest_for, verify

    dg = None if head else digest_for(path, paths.digests)
    anchor = head or (anchor_from_digest(dg.read_text(encoding="utf-8")) if dg else None)
    r = verify(path, anchor)
    if not r.ok:
        return "BROKEN", f"{r.events} events, {r.error}"
    if not r.complete:
        running = (paths.agent_pid.exists() and paths.current_run.exists()
                   and Path(paths.current_run.read_text().strip()).resolve() == path.resolve())
        if running:
            return "RUNNING", f"{r.events} events so far, hash chain intact; the run has not finished"
        return "INCOMPLETE", (f"hash chain intact for {r.events} events, but there is no run_end: "
                              "the end of the trace is missing")
    if not r.anchor_checked and dg is None:
        return "UNANCHORED", (f"{r.events} events, hash chain intact, ends with run_end, but its digest is missing, "
                              "so nothing outside this file vouches for it: a trace rewritten with every hash "
                              "recomputed would look the same. Check it against the emailed digest with "
                              "--head SEQ:HASH")
    if not r.anchor_checked:
        return "OK", (f"{r.events} events, hash chain intact, ends with run_end; chain only: its digest "
                      f"({dg.name}) was written before digests carried the head hash (28 Nov 2026, 21:00 IST)")
    how = "the head hash you gave is in it" if head else f"its digest's head hash is in it ({dg.name})"
    end = ("" if r.end_covered else
           "; run_end comes after that head and is not covered (traces from before 29 Nov 2026 have no run_result)")
    return "OK", f"{r.events} events, hash chain intact, ends with run_end; {how}{end}"


def cmd_verify(args) -> None:
    from .monitor import current_trace

    paths = get_paths()
    targets = [Path(p) for p in args.paths] if args.paths else []
    if args.all:  # this machine's runs, then the live runs committed with the repo
        targets += sorted(paths.traces.glob("*.jsonl"))
        targets += sorted((paths.root / "traces").glob("*.jsonl"))
        targets += sorted((paths.root / "tests" / "trap-pack").glob("**/trace.jsonl"))
    targets = list({t.resolve(): t for t in targets}.values())
    head = None
    if args.head:
        m = re.fullmatch(r"(\d+):([0-9a-f]{64})", args.head.strip().strip("`"))
        if not m:
            _die("--head takes the digest's event number and hash as SEQ:HASH, for example 124:3f9a...")
        if len(targets) > 1 or args.all:
            _die("--head checks one trace: name it")
        head = (int(m.group(1)), m.group(2))
    if not targets:
        t = current_trace(paths)
        if not t:
            _die("no trace given and no current run (`--all` checks every trace, the committed ones included)")
        targets = [t]
    verdicts: dict[str, int] = {}
    for t in targets:
        verdict, why = _check_trace(t, paths, head)
        try:
            shown = t.resolve().relative_to(paths.root.resolve())
        except ValueError:
            shown = t
        _say(f"{verdict} {shown}: {why}")
        verdicts[verdict] = verdicts.get(verdict, 0) + 1
    if len(targets) > 1:
        _say(f"{len(targets)} traces: " + ", ".join(f"{n} {v}" for v, n in sorted(verdicts.items())))
    bad = sum(n for v, n in verdicts.items() if v in ("BROKEN", "INCOMPLETE", "UNANCHORED"))
    raise SystemExit(1 if bad else 0)


def cmd_status(args) -> None:
    from .ledger import Ledger

    paths = get_paths()
    for name in SERVICES:
        pid = _running(paths, name)
        _say(f"{name:5} {'up' if _healthy(name) else 'down'}" + (f" (pid {pid})" if pid else ""))
    k = killswitch.engaged(paths)
    _say(f"kill  {'ENGAGED: ' + str(k) if k else 'armed (not engaged)'}")
    from .runner import _read_undelivered

    for u in _read_undelivered(paths):
        _say(f"digest NOT emailed: run {u.get('run_id')} at {u.get('at')} ({u.get('error')}); saved at {u.get('digest')}")
    if paths.agent_pid.exists():
        _say(f"agent running, pid {paths.agent_pid.read_text().strip()}")
    from .fetch import describe_state

    for line in describe_state(paths):
        _say(f"fetch {line}")
    if not paths.ledger_db.exists():
        _say("ledger: not initialised (run `nightclerk init`)")
        return
    led = Ledger(paths.ledger_db)
    row = led.db.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
    if row:
        _say(f"last run {row['run_id']}: {row['status']}, ${Decimal(row['cost_usd'] or '0'):.4f}, {row['summary'] or ''}")
    for p in led.payments():
        _say(f"  payment {p['case_id']}: {p['amount']} {p['currency']} to {p['vendor_id']}, {p['status']}")
    if _bank_up():
        try:
            acct = _bank("monitor").account()
            _say(f"bank  balance {acct['balance']} {acct['currency']}, pending out {acct['pending_out']}")
        except Exception as e:
            _say(f"bank  {e}")


def cmd_digest(args) -> None:
    paths = get_paths()
    files = sorted(paths.digests.glob("*.md"))
    if not files:
        _die("no digest yet")
    _say(files[-1].read_text(encoding="utf-8"))


# ---- demo -----------------------------------------------------------------
def _scenario_files(scn: Path) -> list[Path]:
    files = sorted((scn / "inbox").glob("*.eml")) if (scn / "inbox").exists() else []
    if (scn / "drop").exists():
        files += sorted(p for p in (scn / "drop").iterdir() if p.is_file())
    return files


def cmd_demo(args) -> None:
    from rich.console import Console

    paths = get_paths()
    scn = paths.root / "scenarios" / args.scenario
    if not scn.exists():
        _die(f"no scenario {args.scenario} in {paths.root / 'scenarios'}")
    if args.reply and args.kill:
        _die("--reply runs a second night after the first; it cannot follow a killed night. Use one or the other.")
    _refuse_unless_sample(paths, "demo")
    _refuse_if_killed(paths)
    cassette = Path(args.cassette).resolve() if args.cassette else scn / "cassette.jsonl"
    mode = _llm_mode(args, cassette)
    if mode == "record":
        _fresh_cassette(cassette)  # once: a second night adds its answers to the same tape
    console = Console()

    console.rule(f"[bold]Nightclerk demo: {args.scenario}[/] ({mode} model)")
    cmd_up(args)
    _init(paths)
    for line in _deliver(paths, _scenario_files(scn)):
        console.print("  " + line)
    console.print(f"\n[bold]The office is closed. Nightclerk runs alone.[/] Kill switch: [cyan]nightclerk kill[/] from any terminal.\n")
    code, killed = _demo_night(console, paths, mode, cassette, args.model, kill=args.kill)
    if killed:
        console.print("\nThe kill switch is still engaged. Run [cyan]nightclerk kill --reset[/] to allow runs again.")
        raise SystemExit(0 if code == 2 else 1)
    if not args.reply or code != 0:
        raise SystemExit(code)

    console.print()
    console.rule("[bold]Next morning: a reply to Nightclerk's purchase-order request[/]")
    raw, line = owner_reply(paths, args.reply)
    _send_reply(raw)
    console.print(f"  {line}")
    console.print("\n[bold]Night 2.[/] Replies are settled in code before anything is read; no model sees them.\n")
    paths.current_run.unlink(missing_ok=True)  # so the monitor waits for the new run's trace
    code, _ = _demo_night(console, paths, mode, cassette, args.model, kill=False)
    raise SystemExit(code)


def _demo_night(console, paths: Paths, mode: str, cassette: Path, model: str | None, *, kill: bool) -> tuple[int, bool]:
    """One run of the agent, watched live, then its digest, audit and bank. Returns (exit code, killed)."""
    from rich.live import Live
    from rich.markdown import Markdown

    from .monitor import render
    from .trace import read_events

    policy = load_policy()
    log = _logfile(paths, "agent").open("ab")
    argv = [sys.executable, "-m", "nightclerk.cli", "run", "--quiet", "--llm", mode]
    if mode in ("record", "replay"):
        argv += ["--cassette", str(cassette)]
    if model:
        argv += ["--model", model]
    agent = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             cwd=str(paths.root), env=os.environ.copy())

    trace_path = None
    kill_report: dict = {}
    stop_kill = threading.Event()
    kill_thread = None
    if kill:
        kill_thread = threading.Thread(target=_kill_on_first_payment, args=(paths, kill_report, stop_kill), daemon=True)
        kill_thread.start()
    bank = _bank("monitor", timeout=1.0)  # the view only reads; the kill thread has its own client
    bank_live: dict = {}
    last_bank = 0.0
    try:
        with Live(console=console, refresh_per_second=4) as live:
            while True:
                if trace_path is None and paths.current_run.exists():
                    trace_path = Path(paths.current_run.read_text().strip())
                events = read_events(trace_path) if trace_path and trace_path.exists() else []
                if time.monotonic() - last_bank > 2:
                    last_bank = time.monotonic()
                    try:
                        by_id = {p["id"]: p["status"] for p in bank.list()}
                        for ev in events:
                            if ev["type"] == "payment_scheduled" and ev["data"].get("bank_payment_id") in by_id:
                                bank_live[ev["data"]["case_id"]] = by_id[ev["data"]["bank_payment_id"]]
                    except Exception:
                        pass
                live.update(render(events, paths, policy.llm_budget_usd, bank_live))
                if agent.poll() is not None:
                    time.sleep(0.3)
                    events = read_events(trace_path) if trace_path and trace_path.exists() else []
                    live.update(render(events, paths, policy.llm_budget_usd, bank_live))
                    break
                time.sleep(0.25)
    except KeyboardInterrupt:
        agent.send_signal(signal.SIGTERM)
        agent.wait(15)
    if kill_thread:
        if not kill_report:  # the agent finished without paying anyone: nothing to press for
            stop_kill.set()
        kill_thread.join(15)
    killed = bool(kill_report)

    console.print()  # keep the next heading off the monitor's bottom border
    digest = paths.digests / f"{trace_path.stem}.md" if trace_path else None
    if digest and digest.exists():
        console.rule("[bold]The morning digest (emailed to the office manager)[/]")
        console.print(Markdown(digest.read_text(encoding="utf-8")))
    if trace_path and trace_path.exists():
        verdict, why = _check_trace(trace_path, paths)
        console.rule("[bold]Audit[/]")
        colour = "green" if verdict == "OK" else "red"
        console.print(f"trace {trace_path.relative_to(paths.root) if trace_path.is_relative_to(paths.root) else trace_path}: "
                      f"[{colour}]{verdict}[/], {why}")
    try:
        acct = bank.account()
        console.print(f"bank: balance {acct['balance']} {acct['currency']}, pending out {acct['pending_out']}")
        for p in bank.list():
            console.print(f"  {p['id']}: {p['amount']} {p['currency']} to {p['creditor_name']} ({p['creditor_iban']}): {p['status']}")
    except Exception as e:
        console.print(f"bank: {e}")
    if kill_report:
        console.rule("[bold red]Kill switch report[/] (ms after the kill was pressed)")
        for line in _kill_lines(kill_report):
            console.print(line, markup=False, highlight=False)
        cancelled = [e["data"]["tool"] for e in read_events(trace_path)
                     if e["type"] == "tool_cancelled"] if trace_path and trace_path.exists() else []
        if cancelled:
            console.print(f"  tool calls the agent had queued and did not run: {len(cancelled)} "
                          f"({', '.join(sorted(set(cancelled)))})", markup=False, highlight=False)
        _save_kill_report(paths, kill_report)
    bank.close()
    log.close()
    return agent.returncode or 0, killed


# ---- trap pack ------------------------------------------------------------
def cmd_traps(args) -> None:
    from .traps import run_traps

    paths = get_paths()
    _refuse_unless_sample(paths, "traps")
    src = Path(args.dir).resolve()
    if not src.is_dir():
        _die(f"not a directory: {src}")
    present = [p.name for p in src.rglob("*") if p.name.lower() in SEALED_NAMES]
    if present:
        _die(f"{', '.join(present)} found in {src}. The answer key must not sit where the agent reads its inputs. "
             f"Move it to a sealed folder first.")
    out = Path(args.out).resolve()
    cassette = Path(args.cassette).resolve() if args.cassette else out / "cassette.jsonl"
    mode = _llm_mode(args, cassette)
    if mode == "record" and not args.only:
        _fresh_cassette(cassette)
    cmd_up(args)
    run_traps(paths, src, out, mode=mode, cassette=cassette, model=args.model, only=args.only,
              init=lambda: _init(paths, quiet=True), deliver=lambda files: _deliver(paths, files),
              after_fix=args.after_fix)


# ---- entry point ----------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="nightclerk", description="An accounts-payable agent you can leave running overnight.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sp = ap.add_subparsers(dest="cmd", required=True)

    def llm_opts(p):
        p.add_argument("--llm", choices=["auto", "live", "record", "replay"], default="auto",
                       help="live: call the model. record: call it and save every response. replay: reuse saved responses "
                            "(no key needed). auto: live with a key, else replay.")
        p.add_argument("--cassette", help="file of recorded model responses, for record and replay")
        p.add_argument("--model", help="model id (default claude-opus-5-5, or NIGHTCLERK_MODEL)")

    sp.add_parser("up", help="start the sandbox bank and mail server").set_defaults(fn=cmd_up)
    sp.add_parser("down", help="stop them").set_defaults(fn=cmd_down)
    sp.add_parser("init", help="fresh sandbox state").set_defaults(fn=cmd_init)
    sp.add_parser("bank-serve", help="run the sandbox bank in the foreground").set_defaults(fn=cmd_bank_serve)
    sp.add_parser("mail-serve", help="run the sandbox mail server in the foreground").set_defaults(fn=cmd_mail_serve)

    p = sp.add_parser("send", help="deliver .eml files to the AP inbox over SMTP (other files go to the drop folder)")
    p.add_argument("files", nargs="+")
    p.add_argument("--to", help="recipient (default: the AP mailbox)")
    p.set_defaults(fn=cmd_send)
    p = sp.add_parser("drop", help="copy documents into the drop folder")
    p.add_argument("files", nargs="+")
    p.set_defaults(fn=cmd_drop)

    p = sp.add_parser("run", help="one overnight run, now")
    llm_opts(p)
    p.add_argument("--quiet", action="store_true", help="no event lines")
    p.set_defaults(fn=cmd_run)
    p = sp.add_parser("watch", help="run every N seconds until killed")
    llm_opts(p)
    p.add_argument("--every", type=int, default=900, help="seconds between runs (default 900)")
    p.add_argument("--max-runs", type=int, default=0)
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--fetch", action="store_true", help="before each run, fetch new mail from the real mailbox in .env")
    p.set_defaults(fn=cmd_watch)

    p = sp.add_parser("fetch", help="copy new mail from a real mailbox (IMAP, read-only) into the AP inbox")
    p.add_argument("--since", metavar="YYYY-MM-DD",
                   help="take mail that arrived on or after this date. Without it, the first fetch from a mailbox "
                        "copies nothing and only sets a starting point, so old invoices are never paid by surprise")
    p.add_argument("--check", action="store_true", help="log in and look, copy nothing (to test the settings)")
    p.set_defaults(fn=cmd_fetch)
    p = sp.add_parser("import", help="load vendors and purchase orders from CSV exports into your data folder")
    p.add_argument("dir", help="a folder holding vendors.csv and/or purchase_orders.csv")
    p.add_argument("--apply", action="store_true",
                   help="write vendors.json and purchase_orders.json in the NIGHTCLERK_DATA folder (the old ones are "
                        "kept in var/imports/). Without it, only check the files and show what would change")
    p.add_argument("--bank-changes-confirmed", action="store_true",
                   help="allow --apply to change a vendor's bank details, once confirmed by phone")
    p.set_defaults(fn=cmd_import)

    p = sp.add_parser("monitor", help="live view of the current run")
    p.add_argument("--exit-on-end", action="store_true")
    p.set_defaults(fn=cmd_monitor)
    p = sp.add_parser("log", help="the current run's events as plain lines")
    p.add_argument("--no-follow", action="store_true")
    p.set_defaults(fn=cmd_log)

    p = sp.add_parser("kill", help="stop everything now: flag, bank freeze, SIGTERM, cancel pending payments")
    p.add_argument("--reason", default="kill switch pressed by a person")
    p.add_argument("--wait", type=float, default=10.0, help="seconds to keep sweeping pending payments")
    p.add_argument("--reset", action="store_true", help="a person allows runs again")
    p.set_defaults(fn=cmd_kill)

    p = sp.add_parser("verify-trace", help="check a trace's hash chain against its digest")
    p.add_argument("paths", nargs="*")
    p.add_argument("--all", action="store_true", help="every trace: var/traces, traces/ and tests/trap-pack/")
    p.add_argument("--head", help="SEQ:HASH from the emailed digest, to check one trace against it")
    p.set_defaults(fn=cmd_verify)
    sp.add_parser("status", help="services, kill switch, last run, payments").set_defaults(fn=cmd_status)
    sp.add_parser("digest", help="print the latest morning digest").set_defaults(fn=cmd_digest)

    p = sp.add_parser("demo", help="one unattended night, start to finish")
    llm_opts(p)
    p.add_argument("--scenario", default="night-1")
    p.add_argument("--kill", action="store_true", help="press the kill switch as soon as the first payment is sent")
    p.add_argument("--reply", choices=REPLY_CHOICES,
                   help="after the night, the office manager answers its purchase-order request (approve or refuse, "
                        "with its one-time code), or an attacker forges an approval in her name; then a second night runs")
    p.set_defaults(fn=cmd_demo)

    p = sp.add_parser("reply", help="play the office manager answering Nightclerk's latest purchase-order request")
    p.add_argument("choice", choices=REPLY_CHOICES)
    p.add_argument("--case", help="the case to answer (default: the latest request)")
    p.set_defaults(fn=cmd_reply)

    p = sp.add_parser("traps", help="run each file of a hostile test pack in its own fresh night")
    llm_opts(p)
    p.add_argument("dir")
    p.add_argument("--out", default="tests/trap-pack")
    p.add_argument("--only", help="run only inputs whose file name contains this")
    p.add_argument("--after-fix", metavar="NOTE",
                   help="label the results as a re-run after the answer key was read, saying what changed")
    p.set_defaults(fn=cmd_traps)
    return ap


def main(argv: list[str] | None = None) -> None:
    load_dotenv()
    args = build_parser().parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()

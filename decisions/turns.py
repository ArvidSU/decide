"""Telling an agent session something, wherever it's at work, without ever running it in two processes at once.

A session is one conversation, but any number of processes can have it open: the Claude desktop app, a terminal, a
run of the resumer's. Each carries on from what it had, and doesn't see a turn another one adds: two at work at once
would be two agents in one transcript and one directory. So what the session is told goes to the process that is at
work in it, or has it open (a *window*), and the resumer only starts one of its own when there is none:

* `decide hook wake`, a Claude Code hook that runs in the background of each window (`asyncRewake`), waits there for
  the resumer's message (`wait_for_message`). The resumer hands it one (`wake`), the hook passes it on and ends, and
  that wakes the window, or, if it's in the middle of a turn, the session hears it at its next step. Of several
  windows, the one at work gets it, or else the one used last (`window`).
* A session that's open nowhere, or whose windows have no hook waiting (it was opened before the hook was installed
  and hasn't taken a turn since), is run headlessly by the resumer, which tells that run what comes next (`feed`).

The resumer holds the session's lock (`claim` … `release`) while a turn it started or told something goes on. A
`UserPromptSubmit` hook (`decide hook prompt`) passes a prompt typed into a window meanwhile on to the run in the
background (`pass_on`), and turns it away when the turn is in another window, where it can be typed. A session the
resumer starts for a standard holds its lock the same way for as long as it runs.

After a turn, the prompt hook tells the windows that didn't see it about it, along with the next prompt typed there:
what it was told, and how it answered. A window opened after the turn read it from the transcript, and isn't told.
`decide resumer run` installs the hooks.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime

from . import agents, config

RUN_ENV = "DECISIONS_RESUME_RUN"  # set in the resumer's own runs, whose prompts the hook lets through
HOOK_MARK = "-m decisions hook "  # how `ensure_hook` recognizes the hooks it installed, to replace them
# The first Claude Code trusted to run a hook in the background and wake the session with what it says. One that
# doesn't know `asyncRewake` would wait for the hook to end.
WAKES_SINCE = (2, 1, 346)
WAKE_TIMEOUT = 7 * 86400  # seconds the waiting hook may wait; the session's next turn starts one again
WAKE_POLL = 0.5  # seconds between the waiting hook's looks for a message
WAKE_GATHER = 1.5  # seconds it waits for more once it has one, so that news sent together is heard together
PASS_ON = 5  # seconds a run gets to take what the user typed into a window, before the prompt is turned away
# Seconds a window woken in the middle of a turn has to be idle for that to be over: a message that came too late for
# the turn it was sent into starts the next one at once.
IDLE_FOR = float(os.environ.get("DECISIONS_WINDOW_IDLE") or 5)
WAKE_CLIP = 8000  # characters of a message Claude Code is handed; a longer one is read from a file
NEXT_MESSAGE = "\n\n---\n\n"  # between messages heard together
WINDOWS = ("claude-desktop", "cli")  # the clients a user has a session open in, by `entrypoint`


def _dir(session_id: str) -> str:
    return os.path.join(config.STATE_DIR, "turns", re.sub(r"[^\w.-]", "_", session_id))


def _alive(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _write(path: str, data) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def holding(session_id: str) -> dict | None:
    """The resumer's run that holds the session's lock right now: {"id", "since", "pid", "log"?, "start"?,
    "window"?} (`start`: it's the session's first run, started for standard `id`; `window`: {"pid", "client"}, where
    its turn runs, `pid` being the resumer's then). None if none does, or the process that held it is gone."""
    try:
        with open(os.path.join(_dir(session_id), "running.json")) as fh:
            run = json.load(fh)
    except (OSError, ValueError):
        return None
    return run if isinstance(run, dict) and _alive(run.get("pid")) else None


def claim(session_id: str, run_id: str, since: str, start: bool = False) -> bool:
    """Take the session's lock for a run of the resumer's (this process, until `started` names the run's). False
    if another run that's still going holds it. `start`: the run starts the session, for standard `run_id`."""
    d = _dir(session_id)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "running.json")
    for _ in range(2):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if holding(session_id):
                return False
            try:  # left by a resumer that died
                os.remove(path)
            except FileNotFoundError:
                pass
            continue
        with os.fdopen(fd, "w") as fh:
            json.dump({"id": run_id, "since": since, "pid": os.getpid()} | ({"start": True} if start else {}), fh)
        return True
    return False


def started(session_id: str, pid: int, log: str, extra: dict | None = None) -> None:
    """The run holding the lock is process `pid`, writing to `log`."""
    path = os.path.join(_dir(session_id), "running.json")
    try:
        with open(path) as fh:
            run = json.load(fh)
    except (OSError, ValueError):
        return
    _write(path, run | {"pid": pid, "log": log} | (extra or {}))


def in_window(session_id: str, window: dict | None, log: str) -> None:
    """The run holding the lock is a turn in `window`, watched by this process. None: that window didn't take it."""
    started(session_id, os.getpid(), log, {"window": window and {k: window[k] for k in ("pid", "client")}})


def tell(session_id: str, done: dict) -> None:
    """Leave word of a run that just ended ({"id", "prompt", "log", "output", "window"?}), for the hook to tell the
    windows that didn't see it."""
    with open(os.path.join(_dir(session_id), "done.jsonl"), "a") as fh:
        fh.write(json.dumps(done | {"finished": time.time()}) + "\n")


def release(session_id: str, done: dict | None = None) -> None:
    """Let go of the session's lock. `done`: the run that just ended, to leave word of (`tell`)."""
    if done:
        tell(session_id, done)
    try:
        os.remove(os.path.join(_dir(session_id), "running.json"))
    except FileNotFoundError:
        pass


def _hand(path: str, message: str, timeout: float) -> bool:
    """Leave `message` at `path` for the process that waits there to take. False if it didn't within `timeout`
    seconds, and then it won't: the message is taken back."""
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        fh.write(message)
    os.replace(tmp, path)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not os.path.exists(path):
            return True
        time.sleep(0.1)
    try:
        os.rename(path, tmp)  # either this takes it back, or it was just taken
    except FileNotFoundError:
        return True
    os.remove(tmp)
    return False


def pass_on(session_id: str, text: str) -> bool:
    """Pass what the user typed into a window on to the run that goes on in the session in the background. False if
    the run didn't take it."""
    path = os.path.join(_dir(session_id), f"typed-{time.time_ns()}-{os.getpid()}.json")
    _write(path, {"text": text})
    deadline = time.monotonic() + PASS_ON
    while os.path.exists(path) or os.path.exists(path + ".taken"):  # `typed` puts back what the run doesn't take
        if time.monotonic() > deadline:
            try:
                os.remove(path)
                return False
            except FileNotFoundError:
                pass
        time.sleep(0.05)
    return True


def typed(session_id: str, say) -> None:
    """Hand what the user typed into other windows (`pass_on`) to `say`, oldest first and word for word: a session
    takes a message for its user's when it reads like one, not with a note around it. What it returns None for, as
    the run can't be told more, is left for the window to take back."""
    d = _dir(session_id)
    try:
        names = [n for n in os.listdir(d) if n.startswith("typed-") and n.endswith(".json")]
    except OSError:
        return
    for name in sorted(names):
        path = os.path.join(d, name)
        try:
            os.rename(path, path + ".taken")
        except FileNotFoundError:
            continue
        if not _alive(int(name.removesuffix(".json").split("-")[-1])):  # its window gave up on it
            os.remove(path + ".taken")
            continue
        with open(path + ".taken") as fh:
            m = json.load(fh)
        if say(m["text"], typed=True) is None:
            os.rename(path + ".taken", path)
            return
        os.remove(path + ".taken")


def _window(session_id: str) -> tuple[int, float] | None:
    """The Claude Code process this hook runs under, if it's the one that has the session open: (pid, when it
    started, in seconds)."""
    entries = {s.get("pid"): s for s in agents.registry() if s.get("sessionId") == session_id}
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    parent = {int(a): int(b) for a, b in (line.split() for line in out.splitlines() if len(line.split()) == 2)}
    pid, seen = os.getppid(), set()
    while pid > 1 and pid not in seen:
        if (s := entries.get(pid)) and isinstance(s.get("startedAt"), (int, float)):
            return pid, s["startedAt"] / 1000
        seen.add(pid)
        pid = parent.get(pid, 0)
    return None


def _unheard(session_id: str, window: tuple[int, float]) -> list[dict]:
    """The runs that ended while this window had the session open, and that it hasn't been told about yet. Marks
    them told."""
    d = _dir(session_id)
    try:
        with open(os.path.join(d, "done.jsonl")) as fh:
            runs = [json.loads(line) for line in fh if line.strip()]
    except (OSError, ValueError):
        return []
    told_path = os.path.join(d, "told.json")
    try:
        with open(told_path) as fh:
            told = json.load(fh)
    except (OSError, ValueError):
        told = {}
    key = f"{window[0]}:{window[1]}"
    after = max(window[1], told.get(key, 0))
    news = [r for r in runs if r.get("finished", 0) > after and r.get("window") != window[0]]  # its own it saw
    if news:
        told = {k: v for k, v in told.items() if _alive(int(k.split(":")[0]))}
        told[key] = max(r["finished"] for r in news)
        _write(told_path, told)
    return news


def _clip(text: str, n: int, end: bool = False) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else ("…" + text[-n:] if end else text[:n] + "…")


def _ago(iso: str | None) -> str | None:
    """How long ago an ISO time was, in words: "40 s", "12 min", "1 h 5 min"."""
    try:
        secs = max(0, int(time.time() - datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()))
    except ValueError:
        return None
    if secs < 60:
        return f"{secs} s"
    h, m = divmod(secs // 60, 60)
    return f"{h} h {m} min" if h else f"{m} min"


def doing_text(act: dict | None) -> str:
    """What a session's transcript says it's doing (`agents.activity`), in a sentence or two; "" if nothing."""
    if not act:
        return ""
    parts, ago = [], _ago(act.get("at"))
    if act.get("said"):
        parts.append(f"It last wrote{f' {ago} ago' if ago else ''}: \u201c{act['said']}\u201d")
    elif ago:
        parts.append(f"It last wrote to its transcript {ago} ago.")
    if act.get("asks_you"):
        parts.append("It's waiting for the user's answer there.")
    if act.get("doing"):
        parts.append(f"It's running: {act['doing']}.")
    if act.get("waiting"):
        parts.append(f"It waits on: {'; '.join(act['waiting'])}.")
    return " ".join(p if p.endswith((".", "\u201d")) else p + "." for p in parts)


def prompt_hook(event: dict, url: str | None = None) -> dict | None:
    """What the `UserPromptSubmit` hook answers a prompt typed into a session (`event` is what Claude Code sends
    it): turn it away while a run of the resumer's goes on in the same session, saying what that run is doing, or
    bring in what runs that ended while the session was open here did. `url`: the server's, to link the session's
    page. None: nothing to say."""
    sid = event.get("session_id")
    if os.environ.get(RUN_ENV) or not isinstance(sid, str) or not sid:
        return None
    run, here = holding(sid), None
    if run and run.get("window"):
        here = _window(sid)
        if here and here[0] == run["window"]["pid"]:
            run = None  # the turn is this window's: the message that wakes it comes by here too, and so may the user
    if run:
        took = _ago(run.get("since"))
        doing = doing_text(agents.activity("claude-code", sid, run.get("since")))
        follow = [f"at {url.rstrip('/')}/s/{urllib.parse.quote(sid, safe='')}"] if url else []
        follow += [f"in {run['log']}"] if run.get("log") else []
        where = (f"{'in ' + run['window']['client'] if run.get('window') else 'in the background'}, "
                 f"{'started' if run.get('start') else 'resumed'} for {run['id']} (pid "
                 f"{(run.get('window') or run)['pid']}, since {run['since']}{f', {took} ago' if took else ''}). "
                 f"{doing + ' ' if doing else ''}")
        follow = f" Follow the run {' or '.join(follow)}." if follow else ""
        text = event.get("prompt")
        # A command (/compact) is this window's, not something to tell the session.
        if run.get("fed") and isinstance(text, str) and text.strip() and not text.lstrip().startswith("/"):
            if pass_on(sid, text):
                return {"decision": "block", "reason":
                        f"Passed on: your message went to this session's run {where}It gets your message at its next "
                        f"step and answers there: this window doesn't show that run. It got the text only, so a "
                        f"picture has to wait until it's done.{follow}"}
        there = (f"Send it there, in {run['window']['client']}, or here once that turn is done" if run.get("window") else
                 "This window doesn't show that turn. Send your message again once it's done")
        return {"decision": "block", "reason":
                f"Decisions has this session at work already, {where}"
                f"Two processes at once would work in the same conversation and files, so your message wasn't sent. "
                f"{there}: this session is then told what it did.{follow}"}
    if not (window := here or _window(sid)) or not (news := _unheard(sid, window)):
        return None
    parts = ["[decisions] While this session was open here, the Decisions resumer ran it in another process. "
             "This conversation doesn't show those turns, but they happened: the files they changed are changed, "
             "and what they ran ran. Carry on from there, and don't redo what they did."]
    for r in news:
        missed = "".join(f"\n\nThe user typed this here meanwhile, and the run ended before it heard it, so it's for "
                         f"you:\n{text}" for text in r.get("missed") or [])
        parts.append(f"--- {r.get('id')}: resumed with this prompt:\n{_clip(r.get('prompt', ''), 4000)}\n\n"
                     f"The end of its output (full log: {r.get('log')}):\n{_clip(r.get('output', ''), 3000, True)}{missed}")
    ids = ", ".join(dict.fromkeys(str(r.get("id")) for r in news))
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n\n".join(parts)},
            "systemMessage": f"Decisions resumed this session elsewhere with {ids}; it's been told what "
                             f"that did."}


def run_hook(url: str | None = None) -> None:
    """`decide hook prompt`: read the event from stdin, answer on stdout. Never fails a prompt over itself."""
    try:
        answer = prompt_hook(json.load(sys.stdin), url)
    except Exception:
        answer = None
    if answer:
        print(json.dumps(answer))


# ------------------------------------------------------------------ waking a session where it's open

def know(session_id: str) -> None:
    """This session left something in Decisions that may wake it: its windows wait for the resumer from now on."""
    try:
        os.makedirs(_dir(session_id), exist_ok=True)
    except OSError:
        pass


def _entry(pid: int, session_id: str) -> dict | None:
    """Claude Code's own entry for process `pid`, while it runs and has the session open."""
    s = next((s for s in agents.registry() if s.get("pid") == pid), None)
    return s if s and s.get("sessionId") == session_id and _alive(pid) else None


def _waits_in(pid: int, entry: dict) -> bool:
    """Whether a session open in process `pid` is a window: somewhere the user can see a turn that the resumer
    starts. Not a one-shot `claude -p`, which a waiting hook would keep from ending (one run from inside the desktop
    app goes by the app's name), nor a Claude Code that can't be woken by a hook."""
    version = tuple(int(n) for n in re.findall(r"\d+", str(entry.get("version") or ""))[:3])
    if entry.get("entrypoint") not in WINDOWS or version < WAKES_SINCE:
        return False
    try:
        args = subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(pid)], capture_output=True, text=True,
                              timeout=5).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(args) and not {"-p", "--print"} & set(args)


def _waiter(session_id: str, pid: int) -> str:
    """The file a hook waiting in window `pid` holds locked for as long as it waits. Its time is when the window was
    last used."""
    return os.path.join(_dir(session_id), f"window-{pid}")


def wait_for_message(event: dict) -> str | None:
    """`decide hook wake`: wait, in the background of the window this hook runs in, for the resumer's message to it.
    None when there's nothing to wait for: the session isn't one of Decisions', this isn't a window, one waits here
    already, or the window closed or moved on to another session."""
    sid = event.get("session_id")
    if os.environ.get(RUN_ENV) or not isinstance(sid, str) or not sid or not os.path.isdir(_dir(sid)):
        return None
    for _ in range(10):  # a session that's only starting may not be in Claude Code's list yet
        if window := _window(sid):
            break
        time.sleep(0.5)
    if not window or not (entry := _entry(window[0], sid)) or not _waits_in(window[0], entry):
        return None
    pid, path = window[0], _waiter(sid, window[0])
    _tidy(sid)
    with open(path, "a") as mine:
        os.utime(path)
        for _ in range(5):  # the resumer looks whether it's locked by locking it, for a moment
            try:
                fcntl.flock(mine, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.05)
        else:
            return None
        looked, got, last = time.monotonic(), [], 0.0
        while True:
            if got and time.monotonic() - last > WAKE_GATHER:
                return NEXT_MESSAGE.join(got)
            try:
                if got and sum(map(len, got)) + os.path.getsize(path + ".message") > WAKE_CLIP:
                    return NEXT_MESSAGE.join(got)  # more than Claude Code passes on: that one goes with the next
                os.rename(path + ".message", path + ".taken")
            except FileNotFoundError:
                if not got and time.monotonic() - looked > 10:
                    looked = time.monotonic()
                    if os.getppid() == 1 or not _entry(pid, sid):
                        for leftover in (path, path + ".taken"):
                            try:
                                os.remove(leftover)
                            except FileNotFoundError:
                                pass
                        return None
                time.sleep(WAKE_POLL / 5 if got else WAKE_POLL)
                continue
            with open(path + ".taken") as fh:
                got.append(fh.read())
            last = time.monotonic()


def _tidy(session_id: str) -> None:
    """Remove what windows that have closed left, and a message its resumer didn't live to take back."""
    d = _dir(session_id)
    for name in os.listdir(d):
        if not (m := re.match(r"window-(\d+)", name)):
            continue
        try:
            if not _alive(int(m[1])) or (name.endswith(".message")
                                         and time.time() - os.path.getmtime(os.path.join(d, name)) > 60):
                os.remove(os.path.join(d, name))
        except OSError:
            pass


def window(session_id: str, only: int | None = None) -> dict | None:
    """The window to tell the session something in: of those that have a hook waiting for it, the one used last, or
    window `only`. {"pid", "client"}, or None."""
    found = []
    for s in agents.registry():
        pid = s.get("pid")
        if only and pid != only:
            continue
        if s.get("sessionId") != session_id or not isinstance(pid, int) or not _alive(pid):
            continue
        path = _waiter(session_id, pid)
        try:
            with open(path) as fh:
                used = os.fstat(fh.fileno()).st_mtime
                try:
                    fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    found.append((used, {"pid": pid, "client": agents.client_name(s)}))
        except OSError:
            continue
    return max(found, key=lambda x: x[0])[1] if found else None


def wake(session_id: str, pid: int, message: str, timeout: float = 10) -> bool:
    """Hand `message` to the hook that waits in window `pid`, which wakes the session there with it, or tells it at
    its next step if it's in the middle of a turn. False if none took it, and then none will."""
    return _hand(_waiter(session_id, pid) + ".message", message, timeout)


# What news ends with that reaches a session in the middle of a turn. The news itself comes first, as it always does.
MEANWHILE = ("\n\nThis came while you were working. If you want to be sure of it, look it up with the `decide` command "
             "above; then act on it as on anything your user tells you: carry on, change course or stop, as it calls "
             "for, and don't drop what it doesn't touch.")


def wake_message(prompt: str, log: str, during: bool = False) -> str:
    """What a window is woken with. Claude Code marks what a hook says as not typed by the user, and it isn't: say
    where it comes from, and where the session can see for itself what the user did. `log` has all of it."""
    head = ("[decisions] The user's Decisions resumer woke this session here, where it's open, because something "
            "happened in Decisions that it waits for. This message is automated. What it says the user decided, "
            "agreed to or wrote is in Decisions' own log, which only records it as theirs when they did it there: "
            "look with the `decide … get` command it names before you act on it, and then act on what that shows "
            "as you would if they had told you here.\n\n")
    prompt += MEANWHILE if during else ""
    if len(prompt) <= WAKE_CLIP - len(head):
        return head + prompt
    return head + prompt[:WAKE_CLIP // 2] + f"…\n\nThat's only the start. Read the rest first: {log}"


def turn(session_id: str, pid: int, since: float, during: bool = False) -> str:
    """How the turn stands that window `pid` was woken for at `since` (epoch seconds), or `during` which it was told
    something, as Claude Code says:
    `coming` (not begun), `going`, `asks` (it waits for the user's answer there), `over`, or `closed` (the window is
    gone, or has another session open)."""
    s = _entry(pid, session_id)
    if not s:
        return "closed"
    status, at = s.get("status"), s.get("statusUpdatedAt")
    if status == "busy":
        return "going"
    if status != "idle":
        return "asks"
    if not isinstance(at, (int, float)) or at / 1000 <= since:
        return "coming"
    return "going" if during and time.time() - at / 1000 < IDLE_FOR else "over"


def run_wake_hook() -> int:
    """`decide hook wake`: the exit code. 2, with the message on stderr, is what wakes the session."""
    try:
        message = wait_for_message(json.load(sys.stdin))
    except Exception:
        message = None
    if not message:
        return 0
    print(message, file=sys.stderr)
    return 2


# ------------------------------------------------------------------ the hooks in Claude Code's settings

def _settings_path() -> str:
    home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return os.path.join(home, "settings.json")


def _without_hook(settings: dict) -> dict:
    hooks = settings.get("hooks") if isinstance(settings.get("hooks"), dict) else {}
    ours = lambda m: isinstance(m, dict) and any(HOOK_MARK in str(h.get("command", ""))
                                                 for h in (m.get("hooks") or []) if isinstance(h, dict))
    rest = {}
    for event, matchers in hooks.items():
        keep = [m for m in matchers if not ours(m)] if isinstance(matchers, list) else matchers
        if keep or not matchers:
            rest[event] = keep
    return {k: v for k, v in settings.items() if k != "hooks"} | ({"hooks": rest} if rest else {})


def _edit_settings(change) -> str | None:
    """Apply `change` to Claude Code's user settings, writing them only if that changes them. An error to say,
    or None."""
    path = _settings_path()
    try:
        with open(path) as fh:
            settings = json.load(fh)
    except FileNotFoundError:
        settings = {}
    except (OSError, ValueError) as exc:
        return f"can't read {path}: {exc}"
    if not isinstance(settings, dict):
        return f"{path} isn't a JSON object"
    new = change(settings)
    if new != settings:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _write(path, new)
    return None


def hook_command(name: str) -> str:
    """How Claude Code runs a hook: this Python and this `decisions`, with this machine's state directory."""
    state = f"DECISIONS_STATE_DIR={shlex.quote(config.STATE_DIR)} " if os.environ.get("DECISIONS_STATE_DIR") else ""
    return f"{state}{shlex.quote(sys.executable)} {HOOK_MARK}{name}"


def ensure_hook() -> str | None:
    """Install the hooks in Claude Code's user settings, replacing those an earlier `decide` installed. The one that
    waits to wake the session starts when a window opens and with each turn's start and end, if none waits there."""
    prompt = {"hooks": [{"type": "command", "command": hook_command("prompt"), "timeout": 10}]}
    wait = {"hooks": [{"type": "command", "command": hook_command("wake"), "asyncRewake": True, "timeout": WAKE_TIMEOUT}]}
    entries = [("UserPromptSubmit", prompt), ("UserPromptSubmit", wait), ("SessionStart", wait), ("Stop", wait)]

    def add(settings: dict) -> dict:
        now = settings.get("hooks") if isinstance(settings.get("hooks"), dict) else {}
        if all(entry in (now.get(event) or []) for event, entry in entries):
            return settings
        s = _without_hook(settings)
        hooks = dict(s.get("hooks") or {})
        for event, entry in entries:
            hooks[event] = [*(hooks.get(event) or []), entry]
        return s | {"hooks": hooks}
    return _edit_settings(add)


def remove_hook() -> str | None:
    return _edit_settings(_without_hook)

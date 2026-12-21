"""One turn at a time in an agent session.

The resumer runs a session headlessly, and the session may also be open in the Claude desktop app or a terminal.
That's fine while the open one is idle, but two turns at once would be two agents in one transcript and one
directory. So the resumer waits while the session is in the middle of a turn there (`agents.live_session`), and
holds the session's lock (`claim` … `release`) while a run of its own goes on: a Claude Code `UserPromptSubmit`
hook (`decide hook prompt`, which `decide resumer run` installs) turns away a prompt typed into the open session
meanwhile. A session the resumer starts for a standard holds its lock the same way for as long as it runs, so what
the user answers it meanwhile resumes it when it's over, not beside it.

An open session doesn't see a turn another process added to its transcript: it carries on from what it had. So
after a run, the hook tells the open session about it along with the next prompt typed there: what the run was
told, and how it answered. A session opened after the run read it from the transcript, and isn't told.
"""
from __future__ import annotations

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
HOOK_MARK = "-m decisions hook prompt"  # how `ensure_hook` recognizes the hook it installed, to replace it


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
    """The resumer's run that holds the session's lock right now: {"id", "since", "pid", "log"?, "start"?}
    (`start`: it's the session's first run, started for standard `id`). None if none does, or the process that
    held it is gone."""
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


def started(session_id: str, pid: int, log: str) -> None:
    """The run holding the lock is process `pid`, writing to `log`."""
    path = os.path.join(_dir(session_id), "running.json")
    try:
        with open(path) as fh:
            run = json.load(fh)
    except (OSError, ValueError):
        return
    _write(path, run | {"pid": pid, "log": log})


def release(session_id: str, done: dict | None = None) -> None:
    """Let go of the session's lock. `done`: the run that just ended ({"id", "prompt", "log", "output"}), for the
    hook to tell the open session about."""
    d = _dir(session_id)
    if done:
        with open(os.path.join(d, "done.jsonl"), "a") as fh:
            fh.write(json.dumps(done | {"finished": time.time()}) + "\n")
    try:
        os.remove(os.path.join(d, "running.json"))
    except FileNotFoundError:
        pass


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
    news = [r for r in runs if r.get("finished", 0) > after]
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
    if run := holding(sid):
        took = _ago(run.get("since"))
        doing = doing_text(agents.activity("claude-code", sid))
        follow = [f"at {url.rstrip('/')}/s/{urllib.parse.quote(sid, safe='')}"] if url else []
        follow += [f"in {run['log']}"] if run.get("log") else []
        return {"decision": "block", "reason":
                f"Decisions is running this session in the background right now, "
                f"{'started' if run.get('start') else 'resumed'} for {run['id']} (pid "
                f"{run['pid']}, since {run['since']}{f', {took} ago' if took else ''}). "
                f"{doing + ' ' if doing else ''}"
                f"Two turns at once would work in the same conversation and files, so your message wasn't sent. "
                f"Send it again once that run is done: this session is then told what it did."
                f"{' Follow the run ' + ' or '.join(follow) + '.' if follow else ''}"}
    if not (window := _window(sid)) or not (news := _unheard(sid, window)):
        return None
    parts = ["[decisions] While this session was open here, the Decisions resumer ran it in the background. "
             "This conversation doesn't show those turns, but they happened: the files they changed are changed, "
             "and what they ran ran. Carry on from there, and don't redo what they did."]
    for r in news:
        parts.append(f"--- {r.get('id')}: resumed with this prompt:\n{_clip(r.get('prompt', ''), 4000)}\n\n"
                     f"The end of its output (full log: {r.get('log')}):\n{_clip(r.get('output', ''), 3000, True)}")
    ids = ", ".join(dict.fromkeys(str(r.get("id")) for r in news))
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n\n".join(parts)},
            "systemMessage": f"Decisions resumed this session in the background with {ids}; it's been told what "
                             f"that did."}


def run_hook(url: str | None = None) -> None:
    """`decide hook prompt`: read the event from stdin, answer on stdout. Never fails a prompt over itself."""
    try:
        answer = prompt_hook(json.load(sys.stdin), url)
    except Exception:
        answer = None
    if answer:
        print(json.dumps(answer))


def _settings_path() -> str:
    home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return os.path.join(home, "settings.json")


def _without_hook(settings: dict) -> dict:
    hooks = settings.get("hooks") if isinstance(settings.get("hooks"), dict) else {}
    keep = [m for m in hooks.get("UserPromptSubmit") or []
            if not any(HOOK_MARK in str(h.get("command", "")) for h in (m.get("hooks") or []) if isinstance(h, dict))]
    rest = {k: v for k, v in hooks.items() if k != "UserPromptSubmit"} | ({"UserPromptSubmit": keep} if keep else {})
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


def hook_command() -> str:
    """How Claude Code runs the hook: this Python and this `decisions`, with this machine's state directory."""
    state = f"DECISIONS_STATE_DIR={shlex.quote(config.STATE_DIR)} " if os.environ.get("DECISIONS_STATE_DIR") else ""
    return f"{state}{shlex.quote(sys.executable)} {HOOK_MARK}"


def ensure_hook() -> str | None:
    """Install the prompt hook in Claude Code's user settings, replacing one an earlier `decide` installed."""
    entry = {"hooks": [{"type": "command", "command": hook_command(), "timeout": 10}]}

    def add(settings: dict) -> dict:
        if entry in ((settings.get("hooks") or {}).get("UserPromptSubmit") or []):
            return settings
        s = _without_hook(settings)
        hooks = dict(s.get("hooks") or {})
        hooks["UserPromptSubmit"] = [*(hooks.get("UserPromptSubmit") or []), entry]
        return s | {"hooks": hooks}
    return _edit_settings(add)


def remove_hook() -> str | None:
    return _edit_settings(_without_hook)

"""A background run of Claude Code that can be told more while it works.

`claude -p --input-format stream-json` reads what it's told from its standard input, one message a line, for as long as
that stays open. So the resumer starts a run with its prompt there and holds on to it: what comes meanwhile (another
outcome, a comment, what the user types into a window that has the same session open) is written to the run, which
gets it at its next step, as a message of the user's. `--replay-user-messages` has the run repeat each message when it
takes it up, which is how we know it was heard.

The run ends once its input is closed, its turn is over and its background tasks are done. So the input is closed when
a turn ends with nothing left to hear and nothing going on in the background (`Feed._settle`). A message that comes
after that isn't taken (`say` returns None): it waits for the run to end, as one for a run without a feed does.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
import uuid

from . import agents

POLL = 0.3  # seconds between looks for what was typed elsewhere, and at whether the run is done
# Seconds a run whose last background task ended gets to begin the turn that hears of it. Closing its input too early
# breaks nothing: the turn runs all the same, but can't be told more.
SETTLE = 20


class Said:
    """A message given to a run. `heard`: None until it's known, True once the run took it up, False when it ended
    without."""

    def __init__(self):
        self.heard: bool | None = None
        self.known = threading.Event()

    def _settle(self, heard: bool):
        if self.heard is None:
            self.heard = heard
            self.known.set()


class Feed:
    """One run: `proc`, started with its stdin and stdout piped, and `log`, the open file that what it says goes to,
    in words. `typed`: called every so often with this feed while it can be told more, to pass on what the user typed
    elsewhere."""

    def __init__(self, proc: subprocess.Popen, log, typed=None):
        self.proc, self.log, self.typed = proc, log, typed
        self.lock = threading.Lock()
        self.open = True
        self.unheard: dict[str, tuple[Said, str, bool]] = {}
        self.heard: list[str] = []  # what it was told and took up, its prompt first
        self.missed: list[str] = []  # what the user typed that it ended without hearing
        self.tasks = False  # whether it has background tasks going
        self.idle: float | None = None  # since when no turn goes on (monotonic), None while one does
        self.result: str | None = None  # what its last turn ended with
        self.failed = False  # whether that turn broke off
        self.plain: list[str] = []  # output that isn't Claude Code's JSON: an error at startup, say
        self.ended = threading.Event()  # the run is over, and `done` says how
        self.done: dict | None = None  # what the one who runs it made of it (`cli._run_resume`), for those who joined

    def say(self, text: str, typed: bool = False) -> Said | None:
        """Tell the run something: what the user `typed` elsewhere, or news. None if it can't be told more."""
        said, uid = Said(), str(uuid.uuid4())
        line = json.dumps({"type": "user", "uuid": uid, "message": {"role": "user", "content": text}}) + "\n"
        with self.lock:
            if not self.open:
                return None
            self.unheard[uid] = said, text, typed
            try:
                self.proc.stdin.write(line)
                self.proc.stdin.flush()
            except (OSError, ValueError):  # it's gone
                del self.unheard[uid]
                self._close()
                return None
        return said

    def follow(self) -> int:
        """Read what the run says until it's over: its exit code."""
        threading.Thread(target=self._tend, daemon=True).start()
        for line in self.proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                event = None
            if isinstance(event, dict) and isinstance(event.get("type"), str):
                self._hear(event)
            else:
                self.plain.append(line)
                self._write(line)
        code = self.proc.wait()
        with self.lock:
            self._close()
            left, self.unheard = list(self.unheard.values()), {}
        for said, text, typed in left:
            said._settle(False)
            if typed:
                self.missed.append(text)
        return code

    @property
    def output(self) -> str:
        """What the run ended with: its last answer, with whatever it said besides that isn't Claude Code's JSON when
        it broke off."""
        if self.result is None:
            return "".join(self.plain)
        return "".join([*self.plain, self.result]) if self.failed else self.result

    # ---- below, what the reading thread and `_tend` do

    def _hear(self, e: dict):
        kind, sub = e["type"], e.get("subtype")
        message = e.get("message") if isinstance(e.get("message"), dict) else {}
        said = None
        with self.lock:
            if kind == "result":
                self.result, self.failed = str(e.get("result") or ""), bool(e.get("is_error"))
                self.idle = time.monotonic()
            elif kind == "system" and sub == "background_tasks_changed":
                self.tasks = bool(e.get("tasks"))
                if self.idle is not None:  # a task that ended has a turn start that hears of it
                    self.idle = time.monotonic() + SETTLE
            elif kind in ("assistant", "user") and not e.get("parent_tool_use_id"):
                self.idle = None
                said, text, _ = self.unheard.pop(e.get("uuid"), (None, "", False)) if kind == "user" else (None, "", False)
                if said:
                    self.heard.append(text)
            self._settle()
        if said:
            said._settle(True)
            self._write(f"\n> {_line(message.get('content'))}\n\n")
        if kind == "assistant" and not e.get("parent_tool_use_id"):
            for b in message.get("content") if isinstance(message.get("content"), list) else []:
                if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip():
                    self._write(b["text"].strip() + "\n")
                elif isinstance(b, dict) and b.get("type") == "tool_use":
                    self._write(f"[{agents.tool_text(str(b.get('name') or 'tool'), b.get('input'))}]\n")
        elif kind == "result" and self.failed:
            self._write(self.result.strip() + "\n")

    def _settle(self):
        """Close the input if the run has nothing more to do or hear. With the lock held."""
        if self.open and self.idle is not None and time.monotonic() >= self.idle and (
                self.failed or not (self.tasks or self.unheard)):
            self._close()

    def _close(self):
        self.open = False
        try:
            self.proc.stdin.close()
        except (OSError, ValueError):
            pass

    def _tend(self):
        while self.open and self.proc.poll() is None:
            if self.typed:
                self.typed(self)
            time.sleep(POLL)
            with self.lock:
                self._settle()

    def _write(self, text: str):
        self.log.write(text)
        self.log.flush()


def _line(content) -> str:
    """The start of a message, on one line."""
    if isinstance(content, list):
        content = " ".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    text = " ".join(str(content or "").split())
    return text if len(text) <= 300 else text[:300] + "…"

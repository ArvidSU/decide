"""Coding agents decisions knows how to pick back up.

Each agent says how `decide create` recognizes a session of it (an env var the agent sets for the
commands it runs), how the resumer continues that session headlessly, how it asks a fork of the
session for feedback, how a person resumes it by hand, and where it reads skills from. Any other agent works too: set DECISIONS_AGENT and
DECISIONS_SESSION_ID (or pass --agent/--session), and give the resumer a command for it with
`--agent-command NAME=CMD`.
"""
from __future__ import annotations

import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class Agent:
    name: str
    binary: str
    session_env: str        # set by the agent in the environment of the commands it runs
    resume_command: str     # headless; gets $RESUME_SESSION_ID, $RESUME_PROMPT, $RESUME_CWD, $DECISION_*
    feedback_command: str   # headless, in a fork of the session; gets what resume_command gets, may only run decide
    manual_command: str     # what a person pastes into a terminal; {session} is shell-quoted
    skills_dir: str
    dirs_option: str = ""   # how to give a session directories besides its cwd, in place of {dirs} in the commands
    permissions: str = ""   # what a resumed session may do when the session's own permissions aren't known ({mode})
    mode_option: str = ""   # how to give a session its permissions, in place of {mode} in the commands
    # how to let a session use tools its permissions alone don't, in place of {allow}; none if the agent has no such rules
    allow_option: str = ""
    # headless, a new session, for a standard's change of condition or as a goal's steward; gets $RESUME_PROMPT, $RESUME_CWD, and
    # $RESUME_SESSION_ID when the agent takes the new session's id up front
    start_command: str = ""
    # whether those two read what the session is told from their standard input, and more of it while they run (`feed`)
    fed: bool = False


# Claude Code reading what it's told from its standard input, one JSON message a line, and saying what it does the same way.
_FED = "-p --input-format stream-json --output-format stream-json --verbose --replay-user-messages"

AGENTS = {a.name: a for a in [
    Agent("claude-code", "claude", "CLAUDE_CODE_SESSION_ID",
          f'claude --resume "$RESUME_SESSION_ID" {_FED}' '{mode} --allowedTools "Bash(decide:*)"{allow}{dirs}',
          'claude --resume "$RESUME_SESSION_ID" --fork-session -p "$RESUME_PROMPT" --allowedTools "Bash(decide:*)"',
          "claude --resume {session}{mode}{allow}{dirs}", "~/.claude/skills", "claude", "acceptEdits", "claude", "claude",
          start_command=f'claude {_FED} --session-id "$RESUME_SESSION_ID"' '{mode} '
                        '--allowedTools "Bash(decide:*)"{allow}{dirs}', fed=True),
    # The session's sandbox (workspace-write if unknown), plus network so `decide` can reach the server.
    Agent("codex", "codex", "CODEX_THREAD_ID",
          'codex exec resume{mode} -c sandbox_workspace_write.network_access=true{dirs} '
          '"$RESUME_SESSION_ID" "$RESUME_PROMPT"',
          'codex exec fork -c sandbox_mode=workspace-write -c sandbox_workspace_write.network_access=true '
          '"$RESUME_SESSION_ID" "$RESUME_PROMPT"',
          "codex resume{mode}{dirs} {session}", "~/.agents/skills", "codex", "workspace-write", "codex",
          start_command='codex exec{mode} -c sandbox_workspace_write.network_access=true{dirs} "$RESUME_PROMPT"'),
]}

# The cross-agent skills location, for agents not listed above.
SHARED_SKILLS_DIR = "~/.agents/skills"

# What a resumed run gets in its environment, unless the resumer's own environment says otherwise. Claude Code in
# print mode stops the background subagents a turn started 10 minutes after the turn ends; 0 lets them finish, as
# they would in an open session. Meanwhile the run still takes what the session is told next (`feed`).
RUN_ENV = {"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0"}

# How an agent says a run ended on its usage limit, at the end of its output: Claude Code ("You've hit your 5-hour
# limit · resets 4:50pm (Europe/Stockholm)", "Claude AI usage limit reached|<epoch>") and Codex ("You've hit your
# usage limit. … try again in 2 hours 5 minutes").
USAGE_LIMIT = re.compile(r"(?i)you(?:'|’)ve hit your (?:[\w-]+ )*?limit|usage limit reached")
USAGE_LIMIT_TAIL = 600  # characters at the end of the output the message must be in: not the agent's own words
USAGE_LIMIT_RETRY = 30 * 60  # seconds to wait when the message doesn't say when the limit resets
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                       "dec"), 1)}
_CLOCK = r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap])?\.?m?\.?"
_RESETS = re.compile(r"(?i)\bresets\s+(?:at\s+|on\s+)?(?:(?P<mon>[a-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?"
                     r",?\s+(?:at\s+)?)?" + _CLOCK + r"(?:\s*\((?P<tz>[A-Za-z_]+(?:/[A-Za-z0-9_+-]+)*)\))?")
_TRY_AT = re.compile(r"(?i)\btry again at\s+" + _CLOCK)
_TRY_IN = re.compile(r"(?i)\btry again in\s+((?:\d+\s*[a-z]+[\s,]*(?:and\s+)?)+)")
_EPOCH = re.compile(r"(?i)limit reached\|(\d{9,11})")
_UNITS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def usage_limit(output: str, now: float | None = None) -> float | None:
    """When the agent's usage limit resets, as epoch seconds, if its output ends saying a run stopped on it (a time
    `USAGE_LIMIT_RETRY` from now when it doesn't say when). None if the run didn't end on one."""
    tail = output[-USAGE_LIMIT_TAIL:]
    if not USAGE_LIMIT.search(tail):
        return None
    now = time.time() if now is None else now
    if m := _EPOCH.search(tail):
        return float(m[1])
    if m := _TRY_IN.search(tail):
        secs = sum(int(n) * _UNITS.get(unit[0].lower(), 0) for n, unit in re.findall(r"(\d+)\s*([a-z]+)", m[1], re.I))
        if secs:
            return now + secs
    if m := (_RESETS.search(tail) or _TRY_AT.search(tail)):
        try:
            tz = ZoneInfo(m["tz"]) if m.groupdict().get("tz") else None
        except (ZoneInfoNotFoundError, ValueError):
            tz = None
        here = datetime.fromtimestamp(now, tz).astimezone(tz) if tz else datetime.fromtimestamp(now).astimezone()
        hour = int(m["h"]) % 12 + (12 if (m["ap"] or "").lower() == "p" else 0) if m["ap"] else int(m["h"])
        if hour < 24 and int(m["m"] or 0) < 60:
            at = here.replace(hour=hour, minute=int(m["m"] or 0), second=0, microsecond=0)
            if m.groupdict().get("mon") and m["mon"].lower() in _MONTHS:
                try:
                    at = at.replace(month=_MONTHS[m["mon"].lower()], day=int(m["day"]))
                except ValueError:
                    pass
                if at < here - timedelta(days=1):
                    at = at.replace(year=at.year + 1)
            elif at <= here:
                at += timedelta(days=1)
            return at.timestamp()
    return now + USAGE_LIMIT_RETRY


def keep_awake(pid: int) -> subprocess.Popen | None:
    """Keep the machine from sleeping while process `pid` runs: a resume or a proof shouldn't freeze halfway because
    the lid was closed. On a Mac, `caffeinate` holds off idle sleep, and on power system sleep too, lid closed or
    not, until `pid` exits. Elsewhere nothing (None)."""
    if sys.platform != "darwin" or not (exe := shutil.which("caffeinate")):
        return None
    try:
        return subprocess.Popen([exe, "-i", "-s", "-w", str(pid)], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None


def detect_session() -> tuple[str, str] | None:
    """(agent, session_id) of the agent session this process runs in, if any."""
    if sid := os.environ.get("DECISIONS_SESSION_ID"):
        return os.environ.get("DECISIONS_AGENT") or "agent", sid
    for a in AGENTS.values():
        if sid := os.environ.get(a.session_env):
            return a.name, sid
    return None


def detect_agent() -> str | None:
    return os.environ.get("DECISIONS_AGENT") or (s[0] if (s := detect_session()) else None)


def dir_args(agent: Agent, dirs: list[str]) -> str:
    """The options that let a session of `agent` reach `dirs` as well as its cwd, shell-quoted, with a leading space."""
    if not dirs:
        return ""
    if agent.dirs_option == "claude":
        return "".join(f" --add-dir {shlex.quote(d)}" for d in dirs)
    if agent.dirs_option == "codex":  # a TOML array; JSON strings are TOML strings
        return " -c " + shlex.quote("sandbox_workspace_write.writable_roots=" + json.dumps(dirs))
    return ""


PERMISSIONS = re.compile(r"[A-Za-z][\w-]{0,39}")  # a permission mode or sandbox mode, safe in a shell command


def mode_args(agent: Agent, mode: str | None) -> str:
    """The options that give a session of `agent` the permissions `mode` (its default if None), with a leading space."""
    mode = mode or agent.permissions
    if not mode or not PERMISSIONS.fullmatch(mode):
        return ""
    if agent.mode_option == "claude":
        return f" --permission-mode {mode}"
    if agent.mode_option == "codex":
        return f" -c sandbox_mode={mode}"
    return ""


def allow_args(allow: list[str] | None) -> str:
    """Rules for what a session may do besides what its permission mode lets it, shell-quoted, with a leading space.
    They follow the commands' own `--allowedTools "Bash(decide:*)"`."""
    return "".join(" " + shlex.quote(r) for r in allow or [])


def leash(target: dict) -> str:
    """What a session of a resume or start target may do, in words: what the resumer runs it with. The agent's
    own settings on that machine apply too."""
    a = AGENTS.get(target["agent"])
    mode = target.get("permissions")
    out = f"permissions {mode}" if mode else (
        f"permissions {a.permissions} (the default: none were set, and the session's own couldn't be read)" if a else
        "whatever permissions the resumer's --agent-command gives it")
    allow = [*(["Bash(decide:*)"] if a and a.allow_option else []), *target.get("allow", [])]
    return out + (f", also allowed: {', '.join(allow)}" if allow else "")


def more_words(wants: dict) -> str:
    """What a session asks for besides what it may do, in words."""
    return ", ".join([*([f"permissions {wants['permissions']}"] if wants.get("permissions") else []),
                      *(f"allowed {x}" for x in wants.get("allow", [])),
                      *(f"reaching {d}" for d in wants.get("add_dirs", []))])


def detect_permissions(agent: str, session_id: str) -> str | None:
    """What the session may do right now, as the agent records it in the session's transcript: Claude Code's
    permission mode (default, acceptEdits, auto, plan, bypassPermissions, …), Codex's sandbox mode (read-only,
    workspace-write, danger-full-access). None if the transcript isn't on this machine or doesn't say."""
    files = _transcripts(agent, session_id)
    if agent == "claude-code":
        found = _last(files, re.compile(rb'"permissionMode"\s*:\s*"([^"]+)"'))
    elif agent == "codex":
        # Older Codex writes the sandbox policy; newer a permission profile (":workspace", …).
        found = _last(files, re.compile(rb'"(?:sandbox_policy"\s*:\s*\{\s*"type"|active_permission_profile"\s*:\s*'
                                        rb'\{\s*"id")\s*:\s*"([^"]+)"'))
        found = {":workspace": "workspace-write"}.get(found, found and found.lstrip(":"))
        found = found if found in ("read-only", "workspace-write", "danger-full-access") else None
    else:
        return None
    return found if found and PERMISSIONS.fullmatch(found) else None


def _transcripts(agent: str, session_id: str) -> list[str]:
    """The files on this machine the agent keeps the session's transcript in."""
    if not session_id or "/" in session_id or session_id.startswith("."):
        return []
    if agent == "claude-code":
        home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
        return glob.glob(os.path.join(glob.escape(home), "projects", "*", glob.escape(session_id) + ".jsonl"))
    if agent == "codex":
        home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
        return glob.glob(os.path.join(glob.escape(home), "sessions", "*", "*", "*", f"*{glob.escape(session_id)}.jsonl"))
    return []


def has_transcript(agent: str, session_id: str) -> bool:
    """Whether the session has run on this machine, and can be resumed."""
    return bool(_transcripts(agent, session_id))


ACTIVITY_TAIL = 1 << 20  # bytes at the end of a transcript to look at for what the session did last


def tool_text(name: str, args) -> str:
    """A tool call in a line: what its caller said it does, else the command it runs, else its name."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    if not isinstance(args, dict):
        args = {}
    cmd = args.get("command") or args.get("cmd")
    cmd = " ".join(map(str, cmd)) if isinstance(cmd, list) else cmd
    text = args.get("description") or cmd or args.get("file_path") or args.get("path") or args.get("url") or ""
    text = " ".join(str(text).split())
    return f"{name}: {text}" if text and name not in ("Bash", "shell", "exec_command") else text or name


def activity(agent: str, session_id: str, since: str | None = None, clip: int = 600) -> dict | None:
    """What the session's transcript says it did last: {"at": its latest message's time (ISO), "said": the latest
    thing it wrote to the user, "doing": the tool call it is in the middle of, if any, "waiting": the background
    tasks it started that haven't ended (Claude Code's), "error": whether that latest thing is Claude Code's own word
    that the turn broke off (a usage limit, a failed request)}. Claude Code's and Codex's transcripts. None if the
    session's transcript isn't on this machine. `since`: when the process whose tasks they are took the session up
    (ISO). Another copy of the session opened after that writes that the tasks it doesn't have stopped with "the
    previous session", though they're still running in this one."""
    files = _transcripts(agent, session_id)
    if not files:
        return None
    path = max(files, key=os.path.getmtime)
    try:
        mtime = os.path.getmtime(path)
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - ACTIVITY_TAIL))
            lines = fh.read().splitlines()[1 if size > ACTIVITY_TAIL else 0:]
    except OSError:
        return None
    said, error, calls, done, background, ended, tasks, at = None, False, {}, set(), {}, set(), {}, None
    # A copy says so as it opens, and so does the process itself, in its first seconds: that one counts.
    copies = _epoch(since) + 10 if since and _epoch(since) else None
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if b"<task-notification>" in line and not (  # a background task ended; the notification names the call
                copies and b"before the previous session ended" in line and (_epoch(e.get("timestamp")) or 0) > copies):
            ended.update(m.decode() for m in re.findall(rb"<tool-use-id>([\w-]+)</tool-use-id>", line))
        # The agent's bookkeeping (cost, last prompt) is written to the file without anything happening: only a
        # message says when the session last did something.
        if e.get("type") in ("assistant", "user", "response_item") and isinstance(e.get("timestamp"), str):
            at = e["timestamp"]
        msg = e.get("message") if isinstance(e.get("message"), dict) else {}
        payload = e.get("payload") if isinstance(e.get("payload"), dict) else {}
        blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
        if e.get("type") == "assistant":  # Claude Code
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and b.get("text", "").strip():
                    said, error = b["text"], bool(e.get("isApiErrorMessage"))
                elif b.get("type") == "tool_use" and b.get("name") == "TaskStop":  # ends a background task
                    ended.add(tasks.get(str((b.get("input") or {}).get("task_id"))))
                elif b.get("type") == "tool_use" and b.get("id"):
                    text = tool_text(str(b.get("name") or "tool"), b.get("input"))
                    if isinstance(b.get("input"), dict) and b["input"].get("run_in_background"):
                        background[b["id"]] = text
                    else:
                        calls[b["id"]] = text
        elif e.get("type") == "user":
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    done.add(b.get("tool_use_id"))
                    if b.get("tool_use_id") in background and (m := re.search(r"in background with ID: (\w+)",
                                                                                json.dumps(b.get("content")))):
                        tasks[m.group(1)] = b["tool_use_id"]
        elif e.get("type") == "response_item":  # Codex
            kind = payload.get("type")
            if kind == "message" and payload.get("role") == "assistant":
                text = "".join(c.get("text", "") for c in payload.get("content") or [] if isinstance(c, dict))
                said = text if text.strip() else said
            elif kind in ("function_call", "custom_tool_call", "local_shell_call") and payload.get("call_id"):
                calls[payload["call_id"]] = tool_text(str(payload.get("name") or "shell"),
                                                       payload.get("arguments") or payload.get("input")
                                                       or payload.get("action"))
            elif kind in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
                done.add(payload.get("call_id"))
    doing = next((text for cid, text in reversed(calls.items()) if cid not in done), None)
    try:
        at = datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(ZoneInfo("UTC")) if at else None
    except ValueError:
        at = None
    at = (at or datetime.fromtimestamp(mtime, ZoneInfo("UTC"))).isoformat(timespec="seconds").replace("+00:00", "Z")
    # A background call's result comes at once, saying it started: only the notification says it ended.
    waiting = [_squeeze(text, 200) for cid, text in background.items() if cid not in ended][-3:]
    return {"at": at, "said": _squeeze(said, clip), "doing": _squeeze(doing, 300), "waiting": waiting, "error": error}


def _epoch(iso) -> float | None:
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _squeeze(text: str | None, n: int) -> str | None:
    """`text` on fewer lines, its first `n` characters."""
    if not text or not text.strip():
        return None
    text = re.sub(r"\n\s*\n+", "\n", text.strip())
    return text if len(text) <= n else text[:n].rstrip() + "…"


def _last(files: list[str], pattern: re.Pattern) -> str | None:
    """The last match of `pattern`'s group in the newest of `files`: from the end of the file, where the session's
    latest turns are, and the whole file if it isn't there."""
    if not files:
        return None
    path = max(files, key=os.path.getmtime)
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            for start in ((max(0, size - (4 << 20)), 0) if size > 4 << 20 else (0,)):
                fh.seek(start)
                if found := pattern.findall(fh.read()):
                    return found[-1].decode("utf-8", "replace")
    except OSError:
        pass
    return None


# Where a Claude Code session runs, from the `entrypoint` it records in its entry in ~/.claude/sessions.
CLIENTS = {"claude-desktop": "the Claude desktop app", "cli": "a terminal", "claude-vscode": "VS Code",
           "sdk-ts": "an Agent SDK app", "sdk-py": "an Agent SDK app"}


def client_name(entry: dict) -> str:
    """Where a session of Claude Code's list (`registry`) runs, in words."""
    return CLIENTS.get(entry.get("entrypoint"), entry.get("entrypoint") or "Claude Code")


def codex_writer(session_id: str) -> bool:
    """Codex desktop can hold a thread without naming it in argv. Lock files survive the writer."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", session_id):
        return False
    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    try:
        with open(os.path.join(home, "thread-writer-locks", session_id + ".lock"), "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except OSError:
        pass  # Older versions may have no lock. Codex still arbitrates at startup.
    return False


def codex_idle(resume: dict) -> bool | None:
    """Only queue into a known idle thread in the intended project. An ambiguous tail waits for close."""
    sid = resume["session_id"]
    # queue also accepts names. Never resolve a name to some other thread.
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", sid):
        return None
    files = _transcripts("codex", sid)
    if not files or not resume.get("cwd"):
        return None
    try:
        with open(max(files, key=os.path.getmtime), "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - (4 << 20)))
            lines = fh.read().splitlines()
        if not lines:
            return None
        last = json.loads(lines[-1])
        if last.get("type") != "event_msg" or last["payload"].get("type") != "task_complete":
            return False if last.get("type") in ("event_msg", "response_item", "turn_context") else None
        for line in reversed(lines):
            if b'"turn_context"' in line:
                row = json.loads(line)
                if row.get("type") == "turn_context":
                    if not os.path.samefile(row["payload"]["cwd"], resume["cwd"]):
                        return None
                    mode = resume.get("permissions")
                    return True if not mode or mode == detect_permissions("codex", sid) else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def live_session(session_id: str, besides: int | None = None) -> dict | None:
    """A process on this machine that has the session open right now: one that Claude Code lists among its running
    sessions (~/.claude/sessions/<pid>.json, which is how the desktop app's sessions show), or any process whose
    command line names the session (`claude --resume <id>`, `codex resume <id>`). Processes under `besides` (the
    resumer, whose own runs and feedback forks name the session too) don't count, nor do the commands a listed one runs
    itself. {"pid", "client", "busy"}: where
    it runs, for saying so, and whether it's in the middle of a turn: True or False as Claude Code says, None when
    nothing says (a Codex session, an entry from a Claude Code that doesn't). None if there's none."""
    if not session_id:
        return None
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,args="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    procs: dict[int, tuple[int, str]] = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            procs[int(parts[0])] = (int(parts[1]), parts[2] if len(parts) > 2 else "")

    def chain(pid: int) -> list[int]:
        seen: list[int] = []
        while pid in procs and pid not in seen and pid > 1:
            seen.append(pid)
            pid = procs[pid][0]
        return seen

    ours = lambda pid: besides in chain(pid)
    found, registered, listed = [], set(), set()
    for s in registry():
        pid = s.get("pid")
        if s.get("sessionId") != session_id or not isinstance(pid, int):
            continue
        # An entry outlives a session that crashed: only a process that is still the one that wrote it counts.
        if pid in procs and not ours(pid) and _started(pid, s.get("procStart")):
            registered.update(chain(pid))  # and the desktop app's wrapper around it, which names the session too
            listed.add(pid)
            status = s.get("status")
            found.append({"pid": pid, "client": client_name(s),
                          # Any other status is a turn that waits for the user's answer there.
                          "busy": status != "idle" if isinstance(status, str) else None})
    named = {pid for pid, (_, args) in procs.items()
             if any(t == session_id or t.endswith("=" + session_id) for t in args.split())
             and not ours(pid) and pid not in registered and not listed & set(chain(pid))}
    # The outermost of them: the desktop app runs each session's `claude` under a wrapper that names it too.
    for pid in sorted(named):
        if procs[pid][0] not in named:
            args = procs[pid][1]
            client = "the Claude desktop app" if "/Claude.app/" in args else f"`{os.path.basename(args.split()[0])}`"
            found.append({"pid": pid, "client": client, "busy": None})
    # The one that stands in the way most: mid-turn, then not saying, then idle.
    return min(found, key=lambda x: {True: 0, None: 1, False: 2}[x["busy"]], default=None)


def registry() -> list[dict]:
    """Claude Code's entries for the sessions it runs on this machine (~/.claude/sessions/<pid>.json)."""
    home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    entries = []
    for path in glob.glob(os.path.join(glob.escape(home), "sessions", "*.json")):
        try:
            with open(path) as fh:
                s = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(s, dict):
            entries.append(s)
    return entries


def _started(pid: int, when: str | None) -> bool:
    """Whether process `pid` started at `when` (as `ps -o lstart` says it; Claude Code writes it in UTC), so it isn't
    another that got its pid."""
    if not when:
        return True
    said = []
    for tz in ({"TZ": "UTC"}, {}):
        try:
            said.append(subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                                       timeout=10, env=os.environ | tz).stdout.split())
        except (OSError, subprocess.SubprocessError):
            return True
    return not said[0] or when.split() in said


def resume_command(agent: str, overrides: dict[str, str] | None = None, dirs: list[str] | None = None,
                   permissions: str | None = None, allow: list[str] | None = None) -> str | None:
    """The headless resume command, with the permissions recorded for the session. An --agent-command override gets
    the directories in $RESUME_ADD_DIRS, the permissions in $RESUME_PERMISSIONS and the rules in $RESUME_ALLOW (one
    a line) instead."""
    if overrides and agent in overrides:
        return overrides[agent]
    a = AGENTS.get(agent)
    return _fill(a, a.resume_command, dirs, permissions, allow) if a else None


def _fill(a: Agent, command: str, dirs: list[str] | None, permissions: str | None, allow: list[str] | None) -> str:
    return command.replace("{mode}", mode_args(a, permissions)).replace("{dirs}", dir_args(a, dirs or [])).replace(
        "{allow}", allow_args(allow))


def start_command(agent: str, overrides: dict[str, str] | None = None, dirs: list[str] | None = None,
                  permissions: str | None = None, allow: list[str] | None = None) -> str | None:
    """The headless command that starts a new session, for a standard or as a goal's steward: like resume_command,
    without a session to pick up."""
    if overrides and agent in overrides:
        return overrides[agent]
    a = AGENTS.get(agent)
    return _fill(a, a.start_command, dirs, permissions, allow) if a and a.start_command else None


def takes_session_id(agent: str) -> bool:
    """Whether the agent's start command is given the new session's id ($RESUME_SESSION_ID)."""
    return "$RESUME_SESSION_ID" in (AGENTS[agent].start_command if agent in AGENTS else "")


def feedback_command(agent: str, overrides: dict[str, str] | None = None) -> str | None:
    if overrides and agent in overrides:
        return overrides[agent]
    return AGENTS[agent].feedback_command if agent in AGENTS else None


def manual_command(resume: dict | None) -> str | None:
    """`cd <cwd> && <agent> resume <session>`, for the GUI's "Copy resume command"."""
    if not resume:
        return None
    a = AGENTS.get(resume["agent"])
    if not a:
        return None
    cmd = a.manual_command.format(session=shlex.quote(resume["session_id"]),
                                  mode=mode_args(a, resume.get("permissions")) if resume.get("permissions") else "",
                                  allow=" --allowedTools" + allow_args(resume["allow"])
                                  if a.allow_option and resume.get("allow") else "",
                                  dirs=dir_args(a, resume.get("add_dirs", [])))
    return f"cd {shlex.quote(resume['cwd'])} && {cmd}" if resume.get("cwd") else cmd

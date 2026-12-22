"""`decide` command line: run the server, and give agents create / wait / listen primitives.

Client commands find the server from DECISIONS_URL / DECISIONS_TOKEN, else from
~/.config/decisions/client.toml (written by `decide connect`), else http://127.0.0.1:8787.
DECISIONS_ACTOR names who is acting (default: the agent `decide` runs under, if recognized).
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import errno
import http.client
import json
import os
import re
import secrets
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from datetime import datetime, timedelta, timezone
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import agents, turns
from .config import STATE_DIR, load_config
from .feed import Feed
from .markdown import FIELDS
from .store import (APPOINTED, FILL_TRIGGERS, GOAL_EVENTS, MAX_VISUAL, MAX_VISUALS, NOTICE_EXIT, PERMISSION_ANSWERS, PROOF_RESUME_TRIGGERS, SPACE_COLORS,
                    START_AGAIN_LIMIT, STATUSES, TOLD_EVENTS,
                    VISUAL_TYPES, WAIT_SETTLING, ApiError, clock_minutes, event_matches, event_types, iso, now_iso, parse_ts, script_hash, start_name, start_words,
                    start_opens)
from .webhooks import verify

EXIT_TIMEOUT = 124


CLIENT_CONFIG = os.path.expanduser(os.environ.get("DECISIONS_CLIENT_CONFIG", "~/.config/decisions/client.toml"))


def _client_config() -> dict:
    try:
        with open(CLIENT_CONFIG, "rb") as fh:
            return tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def machine_name() -> str:
    """Identifies this machine, so a decision is resumed where its session lives."""
    import socket
    return os.environ.get("DECISIONS_MACHINE") or socket.gethostname()


class Client:
    def __init__(self, url=None, token=None, actor=None):
        file = _client_config()
        self.url = (url or os.environ.get("DECISIONS_URL") or file.get("url") or "http://127.0.0.1:8787").rstrip("/")
        self.token = token if token is not None else os.environ.get("DECISIONS_TOKEN", file.get("token", ""))
        self.actor = actor or os.environ.get("DECISIONS_ACTOR") or agents.detect_agent() or ""

    def call(self, method, path, body=None, timeout=30, raw=False):
        try:
            return self.request(method, path, body, timeout, raw)
        except Unreachable as exc:
            sys.exit(f"error: {exc}")

    def request(self, method, path, body=None, timeout=30, raw=False):
        """Like call, but raises Unreachable when the server can't be reached or drops the connection, so the
        caller can try again."""
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.actor:
            headers["X-Actor"] = self.actor.encode()  # bytes: a header given as text must be latin-1
        if session := agents.detect_session():
            headers["X-Session"] = session[1]
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = resp.read().decode()
        except urllib.error.HTTPError as exc:
            if exc.code in (502, 503, 504):  # a proxy in front of a server that's restarting
                raise Unreachable(f"{self.url} answered {exc.code} {exc.reason}") from None
            msg = exc.read().decode()
            try:
                msg = json.loads(msg)["error"]
            except Exception:
                pass
            if exc.code == 401:
                msg += " (run `decide connect <url> --token <token>`, or set DECISIONS_TOKEN)"
            sys.exit(f"error: {exc.code} {msg}")
        except urllib.error.URLError as exc:
            raise Unreachable(f"cannot reach {self.url} ({exc.reason}). Is `decide serve` running?") from None
        except (http.client.HTTPException, ConnectionError, TimeoutError) as exc:  # e.g. server restarted mid-request
            raise Unreachable(f"lost connection to {self.url} ({type(exc).__name__}: {exc})") from None
        return text if raw else json.loads(text)


class Unreachable(Exception):
    """The server can't be reached, or dropped the connection (it restarted, say)."""


def _long_poll(c: Client, path: str, chunk: float, reconnect: float, quiet: bool, gave_up):
    """GET a long-poll that outlives a server restart. When the connection drops or the server can't be reached,
    tries again with backoff for up to `reconnect` seconds; a wait re-reads from its cursor, so nothing happened
    meanwhile is missed. After that it calls gave_up(reason), which exits."""
    down_since, delay = None, 1.0
    while True:
        try:
            res = c.request("GET", path, timeout=chunk + 30)
        except Unreachable as exc:
            now = time.monotonic()
            if down_since is None:
                down_since = now
                if not quiet:
                    print(f"{exc}; reconnecting for up to {reconnect:.0f}s", file=sys.stderr, flush=True)
            if now - down_since >= reconnect:
                gave_up(exc)
            time.sleep(min(delay, max(0.0, down_since + reconnect - now)))
            delay = min(delay * 2, 15.0)
            continue
        if down_since is not None and not quiet:
            print(f"reconnected to {c.url}", file=sys.stderr, flush=True)
        return res


def _gave_up(c: Client, subject: str, again: str, resumes: bool):
    """Exits a wait that lost the server for good, saying what that means and how to carry on."""
    def gave_up(exc):
        installed = os.path.exists(_service_path(RESUMER_SERVICE))
        print(f"error: {exc}. Stopped waiting.\n"
              f"{subject} is unaffected: it's kept on the server, and nothing that happens to it meanwhile is missed "
              f"by waiting again from the same cursor.", file=sys.stderr)
        if resumes and installed:
            print("This machine's resumer service is installed. It catches up from where it left off once the server "
                  "is back, so this session is still resumed when it happens.", file=sys.stderr)
        elif resumes:
            print("No resumer service is installed on this machine, so nothing resumes this session by itself.",
                  file=sys.stderr)
        print(f"to wait again: {again}", file=sys.stderr)
        sys.exit(1)
    return gave_up


def _print(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _until(iso: str) -> str:
    """'in 3d 4h' / '2h ago' for an ISO timestamp."""
    try:
        s = datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() - time.time()
    except ValueError:
        return iso
    a = abs(s)
    text = (f"{int(a // 86400)}d {int(a % 86400 // 3600)}h" if a >= 86400 else
            f"{int(a // 3600)}h {int(a % 3600 // 60)}m" if a >= 3600 else f"{int(a // 60)}m")
    return f"in {text}" if s >= 0 else f"{text} ago"


def _expires(iso: str) -> str:
    """'expires in 3d 4h'; 'expiring now' once the deadline passed and the server's sweep hasn't closed it yet."""
    left = _until(iso)
    return "expiring now" if left.endswith(" ago") else f"expires {left}"


def _fallback_text(f: dict) -> str:
    """What a decision's `fallback` says happens if nobody decides."""
    option = f["option"] and f"{f['option']}: {f['label']}" + (" (which the user has excluded)" if f["excluded"] else "")
    return ". ".join(x for x in (option, f["note"]) if x)


def _summary(d: dict) -> str:
    by_id = {o["id"]: o for o in d["options"]}
    high = " [high priority]" if d["priority"] == "high" else ""
    lines = [f"{d['id']}  [{d['status']}]{high}  {d['title']}", f"  {d['url']}"]
    for g in d.get("goals", []):
        lines.append(f"  toward {g['goal']} [{g['status']}] {g['title']}")
    for x in d.get("depends_on", []):
        cond = f", only applies if it picks {' or '.join(x['when'])}" if x["when"] else ""
        state = {"waiting": "locked until it's decided", "met": "settled", "unmet": "doesn't apply"}[x["state"]]
        note = f" ({x['note']})" if x.get("note") else ""
        lines.append(f"  depends on {x['decision']} [{x['status']}] {x['title']}{cond}: {state}{note}")
    for x in d.get("affects", []):
        cond = f" (only if this picks {' or '.join(x['when'])})" if x["when"] else ""
        lines.append(f"  affects {x['decision']} [{x['status']}] {x['title']}{cond}")
    if d.get("outdated_by"):
        lines.append(f"  outdated: {', '.join(d['outdated_by'])} changed after this was decided")
    if d.get("waiting_on"):
        lines.append(f"  waiting on {', '.join(d['waiting_on'])}: it can't be decided or expire until then")
    elif d.get("due_at") and d["status"] == "open":
        lines.append(f"  {_expires(d['due_at'])} ({d['due_at']}) unless decided"
                     + (f": {d['due_reason']}" if d["due_reason"] else ""))
    elif d["status"] == "open" and d["priority"] == "high":
        lines.append("  never expires: it waits until it's decided")
    elif d["status"] == "expired":
        lines.append(f"  expired {_until(d['due_at']) if d.get('due_at') else ''}: nobody decided before the deadline"
                     + (f" ({d['due_reason']})" if d["due_reason"] else ""))
    if d["status"] == "open" and d.get("remind_at") and not d.get("waiting_on"):
        lines.append(f"  reminds the user {_until(d['remind_at'])}")
    if d["fallback"] and d["status"] in ("open", "expired"):
        lead = (("fallback, not taken" if d["fallback"]["excluded"] else "fell back on") if d["status"] == "expired" else "if nobody decides" if d.get("due_at") else
                "until it's decided")
        lines.append(f"  {lead}: {_fallback_text(d['fallback'])}")
    if d.get("resume") and d["status"] == "open":
        lines.append(_leash_line(d["resume"], "when decided"))
    if d["permission_asks"]:
        lines.append(_ask_lines(d["permission_asks"]))
    rs = d.get("resume_state") or {}
    if rs.get("status") == "waiting":
        lines.append(f"  {'told the agent' if rs['detail'].get('told') else 'resume waits'}: {rs['detail'].get('reason')}")
    elif rs.get("status") == "queued":
        lines.append("  message queued in the open Codex thread")
    elif rs.get("status") == "failed":
        why = rs["detail"].get("error") or (f"exit {rs['detail']['exit_code']}" if "exit_code" in rs["detail"] else "")
        lines.append(f"  resume failed {_until(rs['since'])}{f': {why}' if why else ''}; `decide resume {d['id']}` "
                     f"runs it again")
    elif rs.get("requested"):
        lines.append(f"  resume asked for again by {rs['requested']['actor']} {_until(rs['requested']['ts'])}")
    if d.get("resolution"):
        r = d["resolution"]
        chosen = ", ".join(f"{s}: {by_id[s]['label']}" if s in by_id else s for s in r["selected"])
        lines.append(f"  decided: {chosen or 'nothing'}" + (f"  — {r['note']}" if r.get("note") else ""))
    elif d["status"] == "cancelled" and d.get("closed"):
        x = d["closed"]
        lines.append(f"  cancelled by {x['by']} {_until(x['at'])} ({x['at']})" + (f"  — {x['note']}" if x["note"] else ""))
    for i in d.get("issues", []):
        lines.append(f"  acted on in {i['key']}: {i['url']}")
    if d.get("visuals"):
        lines.append(f"  shows {', '.join(v['path'] for v in d['visuals'])}")
    for o in d["options"]:
        if o["suggested_by"] and d["status"] == "open":
            more = "".join(f" — {x}" for x in (o["description"], o["url"]) if x)
            lines.append(f"  option {o['id']!r} suggested by {o['suggested_by']}: {o['label']}{more}")
    for key, p in d.get("pending_attribute_requests", {}).items():
        what = f" ({p['description']})" if p["description"] else ""
        lines.append(f"  attribute requested: {key!r}{what} missing on options {', '.join(p['missing'])}")
    if d.get("pending_attribute_requests"):
        lines.append(f"    -> fill with: decide fill {d['id']}  (stdin: [{{\"id\": ..., \"attributes\": {{...}}}}])")
    if d["status"] == "open" and (bare := d.get("pending_descriptions")):
        lines.append(f"  description missing on the user's own option{'s' if len(bare) > 1 else ''} {', '.join(bare)}")
        lines.append(f"    -> fill with: decide fill {d['id']} -o {bare[0]} --describe \"…\"")
    return "\n".join(lines)


# ---------------------------------------------------------------------------- commands

def cmd_serve(args):
    from .server import serve
    from .store import SchemaError
    cfg = load_config(args.config, {"host": args.host, "port": args.port, "db": args.db, "token": args.token})
    try:
        serve(cfg, insecure=args.insecure)
    except SchemaError as exc:
        raise SystemExit(f"error: {exc}")
    except sqlite3.DatabaseError as exc:
        raise SystemExit(_unreadable(cfg.db_path, exc))
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        raise SystemExit(f"error: port {cfg.port} on {cfg.host} is taken: a server may be running already. "
                         "Stop it, or pick another with --port (`port` in the config).")


def _unreadable(db_path: str, exc: Exception) -> str:
    return (f"error: {db_path}: {exc}. It was left as it is: point --db (`db` in the config) at the database, "
            "or put one back from backups/ next to it.")


def _schema_change(store) -> str:
    """What opening the database did to its schema, in words."""
    from .store import SCHEMA_VERSION
    if store.schema_was is None:
        return f"created at schema version {SCHEMA_VERSION}"
    if store.schema_was == SCHEMA_VERSION:
        return f"already at schema version {SCHEMA_VERSION}"
    return f"upgraded from schema version {store.schema_was or 'unrecorded'} to {SCHEMA_VERSION}"


def cmd_migrate(args):
    """Upgrade the database without starting the server (`decide serve` does the same on startup)."""
    from .store import SchemaError, Store
    cfg = load_config(args.config, {"db": args.db})
    try:
        store = Store(cfg)
    except SchemaError as exc:
        raise SystemExit(f"error: {cfg.db_path}: {exc}")
    except sqlite3.DatabaseError as exc:
        raise SystemExit(_unreadable(cfg.db_path, exc))
    print(f"{cfg.db_path}: {_schema_change(store)}")


def cmd_connect(args):
    """Point this machine's `decide` at a server and remember it."""
    url = args.url.rstrip("/")
    if "://" not in url:
        url = "http://" + url
    try:
        cfg = Client(url=url, token=args.token or "").call("GET", "/api/config")
        cfg["admin"], cfg["auth"]
    except (ValueError, KeyError, TypeError):  # something else answered: a page of the GUI, or another app
        sys.exit(f"error: {url.split('#')[0]} doesn't answer like a Decisions server. Give the server's own "
                 "address, e.g. http://homeserver:8787, without a page's path or `#token=…` (the token goes in "
                 "--token).")
    os.makedirs(os.path.dirname(CLIENT_CONFIG), exist_ok=True)
    fd = os.open(CLIENT_CONFIG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(f"# written by `decide connect`\nurl = {json.dumps(url)}\n")
        if args.token:
            fh.write(f"token = {json.dumps(args.token)}\n")
    space = "all spaces" if cfg["admin"] else f"space {cfg['space']}"
    print(f"connected to {url} (server {cfg.get('version', '?')}, auth {'on' if cfg['auth'] else 'off'}, {space}); "
          f"saved to {CLIENT_CONFIG}")
    if os.environ.get("DECISIONS_URL") and os.environ["DECISIONS_URL"].rstrip("/") != url:
        print(f"note: DECISIONS_URL={os.environ['DECISIONS_URL']} is set and takes precedence", file=sys.stderr)


def _skill_dirs(args) -> list[str]:
    """Where to install the skill: --dir, the --agent(s) named, or every agent found on this machine
    plus the shared ~/.agents/skills that most other agents read."""
    import shutil
    if args.dir:
        return [args.dir]
    if args.agent:
        unknown = [a for a in args.agent if a not in agents.AGENTS]
        if unknown:
            sys.exit(f"error: unknown agent {', '.join(unknown)} (known: {', '.join(agents.AGENTS)}); use --dir")
        roots = [agents.AGENTS[a].skills_dir for a in args.agent]
    else:
        roots = [a.skills_dir for a in agents.AGENTS.values()
                 if shutil.which(a.binary) or os.path.isdir(os.path.dirname(os.path.expanduser(a.skills_dir)))]
        roots.append(agents.SHARED_SKILLS_DIR)
    return [os.path.join(r, "decisions") for r in dict.fromkeys(roots)]


def cmd_skill_install(args):
    """Install the skill that teaches agents to use decisions."""
    from .dist import SKILL
    for dest in _skill_dirs(args):
        dest = os.path.expanduser(dest)
        target = os.path.join(dest, "SKILL.md")
        # A link to a checkout's skill is a developer's choice: keep it. One that leads nowhere (the checkout
        # moved) leaves the agent without the skill, so it's replaced.
        if os.path.islink(target) and not args.force:
            if os.path.exists(target):
                print(f"{target} is a symlink to {os.path.realpath(target)}; leaving it (use --force to replace)")
                continue
            print(f"{target} was a symlink to {os.readlink(target)}, which doesn't exist; replacing it")
        os.makedirs(dest, exist_ok=True)
        if os.path.lexists(target):
            os.remove(target)
        with open(target, "w") as fh:
            fh.write(SKILL.read_text())
        print(f"installed skill: {target}")


def cmd_skill_show(args):
    from .dist import SKILL
    print(SKILL.read_text(), end="")


def _read_json(path: str, what: str):
    """What a --json flag names: a file, or `-` for stdin."""
    try:
        return json.loads(sys.stdin.read() if path == "-" else open(path).read())
    except (OSError, ValueError) as exc:
        sys.exit(f"error: --json {path}: {exc}. Give it a file holding {what} as JSON")


def cmd_create(args):
    if args.json:
        body = _read_json(args.json, "the request body")
        if not isinstance(body, dict):
            sys.exit(f"error: --json {args.json}: the body is a JSON object, like {{\"title\": …, \"options\": […]}}")
    else:
        if not args.title:
            sys.exit("error: --title (or --json) is required")
        body = {"title": args.title}
    if args.title:
        body["title"] = args.title
    if args.context:
        body["context"] = args.context
    if args.options_spec:
        body.setdefault("options", []).extend(args.options_spec)
    for key, field in ((k, f) for f in ("unit", "better", "label") for k in (getattr(args, f"attr_{f}") or {})):
        body.setdefault("attributes", {}).setdefault(key, {})[field] = getattr(args, f"attr_{field}")[key]
    if args.multi:
        body["max_select"] = None
    _attach_images(body, args.visual or [])
    if args.source:
        body["source"] = args.source
    if args.space or os.environ.get("DECISIONS_SPACE"):
        body["space"] = args.space or os.environ["DECISIONS_SPACE"]
    if args.webhook:
        body.setdefault("webhooks", []).append({"url": args.webhook, **({"require_ack": True} if args.require_ack else {})})
    if args.meta:
        body.setdefault("metadata", {}).update(args.meta)
    _importance(args, body)
    if args.goal:
        body["goals"] = [*body.get("goals", []), *args.goal]
    if args.issue:
        body["issues"] = [*body.get("issues", []), *args.issue]
    if args.tag:
        body["tags"] = list(dict.fromkeys([*body.get("tags", []), *args.tag]))
    for dep in args.depends_on or []:
        up, _, when = dep.partition("=")
        body.setdefault("depends_on", []).append({"decision": up, **({"when": when.split(",")} if when else {})})
    # Inside an agent session, remember how to resume it once the decision is made.
    if "resume" not in body and (target := _resume_target(args)):
        body["resume"] = target
    d = Client().call("POST", "/api/decisions", body)
    if d["resume"]:  # not on stdout, which is the id or JSON
        print("\n".join(x for x in (_leash_line(d["resume"], "when decided"), _ask_lines(d["permission_asks"])) if x), file=sys.stderr)
    if args.quiet:
        print(d["id"])
    else:
        _print(d)


def _attach_images(body: dict, specs: list[str], have=()):
    """Adds the --visual files to `body["visuals"]`, and the files here that the decision shows otherwise: the
    options' images (a URL, or one of the decision's visuals, which the option names by its path) and what the
    context places with ![caption](PATH). `have` are the paths the decision has already."""
    shown = body.setdefault("visuals", [])
    shown += _read_visuals(specs, os.getcwd())

    def attach(path):
        if path not in have and path not in {v["path"] for v in shown} and os.path.isfile(path):
            shown.extend(_read_visuals([path], os.getcwd()))

    for o in body.get("options") or []:
        image = o.get("image") if isinstance(o, dict) else None
        if image and not re.match(r"(?i)(https?://|data:image/)", image):
            o["image"] = os.path.relpath(image)
            attach(o["image"])
    for path in re.findall(r"!\[[^\]]*\]\(([^)\s]+)\)", body.get("context") or ""):
        if not re.match(r"(?i)[a-z][a-z0-9+.-]*:", path) and path == os.path.relpath(path):
            attach(path)
    # A visual is kept by its path from here, so a context that names it otherwise (absolute, ./x.svg) says that one.
    paths = {v["path"] for v in shown} | set(have)

    def place(m):
        url = re.match(r"(?i)[a-z][a-z0-9+.-]*:", m[2])
        return m[0] if url or os.path.relpath(m[2]) not in paths else f"![{m[1]}]({os.path.relpath(m[2])})"

    if body.get("context"):
        body["context"] = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", place, body["context"])
    if not shown:
        del body["visuals"]


class _OptionPart(argparse.Action):
    """Builds options from flags, in the order given: --option starts one (its label in `decide create`, its id in
    `decide fill`), and the flags after it, up to the next --option, describe it. For agents that can't pass JSON:
    a heredoc or inline JSON is often refused by an agent's permission check."""

    def __call__(self, parser, ns, value, option_string=None):
        items = ns.options_spec
        if self.dest == "option":
            items.append({self.const: value})
            return
        if not items:
            parser.error(f"{option_string} describes an option: put it after the --option it belongs to")
        item = items[-1]
        if self.dest in ("describe", "url", "image", "option_id", "label"):
            item[{"describe": "description", "option_id": "id"}.get(self.dest, self.dest)] = value
            return
        key, sep, raw = value.partition("=")
        if not key or (not sep and self.dest != "unknown"):
            parser.error(f"{option_string} takes KEY=VALUE, not {value!r}")
        if self.dest == "unknown":
            item.setdefault("attribute_meta", {})[key] = {"unknown": True, **({"note": raw} if raw else {})}
            return
        item.setdefault("attributes", {})[key] = _flag_value(raw)
        if self.dest == "estimate":
            item.setdefault("attribute_meta", {})[key] = {"estimate": True}


def _flag_value(raw: str):
    """An attribute value from a flag: a number or true/false as such, anything else as the text it is."""
    try:
        v = json.loads(raw)
    except ValueError:
        return raw
    return v if isinstance(v, (int, float, bool)) else raw


class _KeyValue(argparse.Action):
    """KEY=VALUE, repeatable, into a dict."""

    def __call__(self, parser, ns, value, option_string=None):
        key, sep, val = value.partition("=")
        if not key or not sep:
            parser.error(f"{option_string} takes KEY=VALUE, not {value!r}")
        if self.choices_ and val not in self.choices_:
            parser.error(f"{option_string} {key}= must be one of {', '.join(self.choices_)}")
        setattr(ns, self.dest, (getattr(ns, self.dest) or {}) | {key: val})

    def __init__(self, *a, values=None, **kw):
        self.choices_ = values
        super().__init__(*a, **kw)


def _option_flags(s, start: str):
    """The flags that build options one by one; `start` is what --option names ("label" or "id")."""
    s.set_defaults(options_spec=[])
    if start == "label":
        s.add_argument("--option", "-o", action=_OptionPart, const="label", metavar="LABEL",
                       help="start an option (repeatable); the flags below, up to the next --option, describe it")
        s.add_argument("--id", dest="option_id", action=_OptionPart, metavar="ID",
                       help="the option's id (default: 1, 2, 3, …)")
    else:
        s.add_argument("--option", "-o", action=_OptionPart, const="id", metavar="ID",
                       help="the option to change (repeatable); the flags below, up to the next --option, change it")
        s.add_argument("--label", action=_OptionPart, metavar="TEXT", help="rename the option")
    s.add_argument("--describe", action=_OptionPart, metavar="TEXT", help="the option's description (markdown)")
    s.add_argument("--url", action=_OptionPart, help="the option's link")
    s.add_argument("--image", action=_OptionPart, metavar="FILE|URL",
                   help="the option's picture: an image file here (attached to the decision as a visual) or a URL")
    s.add_argument("--attr", action=_OptionPart, metavar="KEY=VALUE",
                   help="an attribute of the option (repeatable). Numbers and true/false are kept as such")
    s.add_argument("--estimate", action=_OptionPart, metavar="KEY=VALUE",
                   help="like --attr, for a value you estimated rather than looked up")
    s.add_argument("--unknown", action=_OptionPart, metavar="KEY[=NOTE]",
                   help="an attribute you can't determine for the option, and why")


def _session(args) -> tuple[str, str] | None:
    """(agent, session_id) of the agent session this command runs in: --session (with --agent), or its env var."""
    return (args.agent or agents.detect_agent() or "agent", args.session) if args.session else agents.detect_session()


def _resume_target(args) -> dict | None:
    """The agent session this command runs in (from its env var, or --agent/--session), as a resume target the
    resumer can pick back up on this machine. None outside a session, or with --no-resume."""
    detected = _session(args)
    if not detected or args.no_resume:
        return None
    target = {"session_id": detected[1], "cwd": _resume_cwd(getattr(args, "cwd", None)), "agent": detected[0],
              "machine": machine_name()}
    # Resumed with what it's given here, or the permissions it has now, so a session the user let run freely isn't
    # resumed on a shorter leash.
    target |= _permissions(getattr(args, "permissions", None), getattr(args, "allow", None))
    if "permissions" not in target and (mode := agents.detect_permissions(detected[0], detected[1])):
        target["permissions"] = mode
    if detected[0] == "claude-code":
        turns.know(detected[1])
    # An agent that names its own sessions (Codex) runs under another id than the one the resumer started it with.
    if (run := os.environ.get("RESUME_SESSION_ID")) and os.environ.get("RESUME_AGENT") == detected[0] and run != detected[1]:
        target["started_as"] = run
    elif started := os.environ.get(STARTED_AS):
        target["started_as"] = started
    if why := getattr(args, "why", None):
        target["why"] = why
    return target | ({"add_dirs": dirs} if (dirs := _add_dirs(getattr(args, "add_dir", None))) else {})


# What a session that a standard started, and that names itself (Codex), is known by until it says who it is.
STARTED_AS = "DECISIONS_STARTED_AS"


def _permissions(mode: str | None, allow: list[str] | None) -> dict:
    """--permissions and --allow (or a standard's --start-…) as a target has them. An empty rule forgets the rules."""
    if mode is not None and not agents.PERMISSIONS.fullmatch(mode):
        sys.exit(f"error: {mode!r} isn't a permission mode (like bypassPermissions) or sandbox mode (like workspace-write)")
    return ({"permissions": mode, "permissions_set": True} if mode else {}) | (
        {"allow": [r for r in allow if r]} if allow is not None else {})


def _keep_given(target: dict, old: dict | None) -> dict:
    """The same session recorded again keeps what it was given before (--add-dir, --permissions, --allow) and isn't
    given anew. For a standard's sessions, which are new each time, the same agent."""
    if not old or old["agent"] != target["agent"] or old.get("session_id") != target.get("session_id"):
        return target
    kept = {k: old[k] for k in ("add_dirs", "allow") if k in old and k not in target}
    if old.get("permissions_set") and not target.get("permissions_set"):
        kept |= {k: old[k] for k in ("permissions", "permissions_set")}
    return target | kept


def _leash_line(target: dict | None, when: str, new: bool = False) -> str:
    """Who the resumer wakes `when`, where, and exactly what that session may do."""
    if not target:
        return ""
    who = f"starts a new {target['agent']} session" if new else f"resumes {target['agent']} session {target['session_id']}"
    # An agent the resumer knows is told where it's open, if it still is then: a new session never is.
    still_open = "" if new or target["agent"] not in agents.AGENTS else (
        ", unless it's still open: then it hears it there, with the permissions it has there")
    return (f"  {who} on {target['machine']}" + (f" in {target['cwd']}" if target.get("cwd") else "") + f" {when}\n"
            f"    with {agents.leash(target)}. Nobody is there to allow it more{still_open}")


def _ask_lines(asks: list[dict]) -> str:
    """What the user is asked to allow besides, a line or two each."""
    out = []
    for x in asks:
        who, what = (f"session {x['session_id']}", agents.more_words(x["wants"])) if x["for"] == "session" else (
            "the sessions it starts", "; ".join(line for line in x["diff"].splitlines() if line[:1] in ("+", "-")))
        out.append(f"  asks the user to allow {who} more: {what} ({x['id']})\n    why: {x['why']}\n"
                   f"    until they answer on {x['subject']}'s page, it goes on with what it has")
    return "\n".join(out)


def _add_dirs(raw: list[str] | None) -> list[str]:
    """--add-dir: directories besides cwd that the resumed session may reach."""
    dirs = [os.path.abspath(d) for d in raw or []]
    for d in dirs:
        if not os.path.isdir(d):
            sys.exit(f"error: --add-dir {d} is not a directory on this machine")
    return dirs


def _resume_cwd(raw: str | None) -> str:
    """The directory a session is resumed in: --cwd, or the one this command runs in."""
    cwd = os.path.abspath(raw) if raw else os.getcwd()
    if not os.path.isdir(cwd):
        sys.exit(f"error: --cwd {cwd} is not a directory on this machine")
    return cwd


def _parse_due(raw: str) -> str:
    """'36h', '2d', '90m', '1w' from now, or an ISO timestamp as is."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([mhdw])\s*", raw)
    if not m:
        return raw
    seconds = float(m.group(1)) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)]
    return datetime.fromtimestamp(time.time() + seconds, timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z")


def _parse_every(raw: str, flag: str = "--every") -> int:
    """'1h', '1d', '2w' (or seconds) as seconds: how often a standard is checked."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhdw]?)\s*", raw)
    if not m:
        sys.exit(f"error: {flag} {raw!r}: give it like 1h, 6h, 1d or 1w")
    return int(float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)])


def _start_target(args, old: dict | None, checked: bool) -> dict | None:
    """Where a standard starts a fresh session when its condition changes: this session's agent and permissions (or
    --agent alone, where there's no session), this directory and machine, and a new session each time, so
    --no-resume doesn't touch it. Kept as it was when there's no agent to take, and when the standard has a check
    already (`checked`) that starts none: only a --start-… asks for them then."""
    if args.no_start:
        return None
    given = _permissions(args.start_permissions, args.start_allow)
    on = {"on": [c.strip() for c in args.start_on.split(",")]} if args.start_on else {}
    never = (args.start_again or "").strip() == "never"
    told = _start_instructions(args.start_instructions)
    hours = _start_between(args.start_between)
    if checked and not old and not (given or on or args.start_again or told or hours):
        return None
    # How often they start, in which hours and what they're told stay as they were unless given anew, whoever
    # proposes it.
    again = lambda t: t and ({k: v for k, v in t.items() if k not in ("again", "instructions", "between")} | (
        {"between": hours} if hours else
        {"between": old["between"]} if old and old.get("between") and hours is None else {}) | (
        {"again": _parse_every(args.start_again, "--start-again")} if args.start_again and not never
        else {"again": old["again"]} if old and old.get("again") and not never else {}) | (
        {"instructions": told} if told else
        {"instructions": old["instructions"]} if old and old.get("instructions") and not args.no_start_instructions else {}))
    detected = _session(args)
    agent = detected[0] if detected else args.agent
    if not agent:
        if not old and (given or on or args.start_again or told or hours):
            sys.exit("error: --start-on, --start-again, --start-between, --start-permissions, --start-allow and "
                     "--start-instructions need to know which agent to start, and this isn't inside an agent session: add --agent "
                     f"({' or '.join(agents.AGENTS)}). The sessions start in this directory, on this machine")
        return again(old and old | given | on)
    target = {"cwd": _resume_cwd(None), "agent": agent, "machine": machine_name()}
    # --permissions and --allow are for the session that proposes the check, not for the ones it starts: those get
    # --start-permissions, or what the proposing session has now.
    if detected and (mode := agents.detect_permissions(*detected)):
        target["permissions"] = mode
    if dirs := _add_dirs(args.add_dir):
        target["add_dirs"] = dirs
    return again(_keep_given(target | given, old) | (on or {"on": (old or {}).get("on", ["breached"])}))


def _start_between(raw: str | None) -> list[str] | None:
    """--start-between 10:00-02:45 as the two times; [] for `any`, None when it isn't given."""
    if raw is None or raw.strip() == "any":
        return None if raw is None else []
    ends = [t.strip() for t in raw.split("-")]
    if len(ends) != 2 or None in (minutes := [clock_minutes(t) for t in ends]) or minutes[0] == minutes[1]:
        sys.exit(f"error: --start-between {raw!r}: give the hours sessions start in like 10:00-02:45 (from the first "
                 "time to the second, past midnight if need be, on this machine's clock), or `any`")
    return ends


def _start_instructions(path: str | None) -> str | None:
    """--start-instructions FILE (- for stdin): what a standard's sessions do in place of the usual steps."""
    if path is None:
        return None
    try:
        text = sys.stdin.read() if path == "-" else open(path, encoding="utf-8").read()
    except (OSError, UnicodeDecodeError) as exc:
        sys.exit(f"error: can't read the instructions in {path}: {exc}")
    if not text.strip():
        sys.exit(f"error: {path} is empty. --no-start-instructions goes back to the usual steps")
    return text.strip()


def _importance(args, body: dict):
    """--priority, --due, --due-reason and --fallback, as `decide create` and `decide edit` send them."""
    if args.priority:
        body["priority"] = args.priority
    if args.due:
        body["due_at"] = _parse_due(args.due)
    if args.due_reason is not None:
        body["due_reason"] = args.due_reason
    if args.fallback or args.fallback_note:
        body["fallback"] = {"option": args.fallback, "note": args.fallback_note}


def _importance_flags(p, due_help: str):
    p.add_argument("--priority", choices=("normal", "high"),
                   help="how much it matters to the user, which is not how soon. high: goes first, never expires for lack "
                        "of an answer (unless it has a --due), and reminds the user until it's decided")
    p.add_argument("--due", help=due_help)
    p.add_argument("--due-reason", metavar="WHY",
                   help="what makes an answer after --due useless, e.g. \"the release is cut then\"; the user sees it")
    p.add_argument("--fallback", metavar="OPTION_ID",
                   help="the option you'll go with if nobody decides; the user sees it")
    p.add_argument("--fallback-note", metavar="TEXT",
                   help="what it means for the user if nobody decides, e.g. \"existing installs stay exposed\"")


def cmd_edit(args):
    """Change a decision that already exists: its title, context, deadline, the goals it's a step toward, or the
    session resumed when it's decided."""
    c = Client()
    path = f"/api/decisions/{args.id}"
    body = {}
    if args.title:
        body["title"] = args.title
    if args.context is not None:
        body["context"] = args.context
    _importance(args, body)
    if "fallback" in body and not (args.fallback and args.fallback_note):  # the part not given stays as it was
        old = c.call("GET", path)["fallback"] or {}
        body["fallback"] = {k: v or old.get(k) for k, v in body["fallback"].items()}
    if args.options_spec:
        body["options"] = args.options_spec  # for _attach_images, then sent as add_options
    if args.visual or args.context or args.options_spec:
        _attach_images(body, args.visual or [], {v["path"] for v in c.call("GET", path)["visuals"]})
    if args.options_spec:
        body["add_options"] = body.pop("options")
    if args.drop_option:
        body["remove_options"] = args.drop_option
    if args.depends_on or args.drop_depends_on:
        deps = {x["decision"]: {"decision": x["decision"], "when": x["when"], "note": x.get("note") or ""}
                for x in c.call("GET", path)["depends_on"]}
        for raw in args.drop_depends_on or []:
            up = f"D-{int(re.sub(r'(?i)^d-?', '', raw))}" if re.fullmatch(r"(?i)(d-?)?\d+", raw) else raw
            if not deps.pop(up, None):
                sys.exit(f"error: {args.id} doesn't depend on {raw}")
        for dep in args.depends_on or []:
            up, _, when = dep.partition("=")
            up = f"D-{int(re.sub(r'(?i)^d-?', '', up))}" if re.fullmatch(r"(?i)(d-?)?\d+", up) else up
            deps[up] = {"decision": up, "when": when.split(",") if when else None,
                        "note": (deps.get(up) or {}).get("note", "")}
        body["depends_on"] = list(deps.values())
    if args.drop_visual:
        body["remove_visuals"] = [os.path.relpath(p) for p in args.drop_visual]
    if args.goal or args.drop_goal:
        goal_id = lambda raw: f"G-{int(re.sub(r'(?i)^g-?', '', raw))}" if re.fullmatch(r"(?i)(g-?)?\d+", raw) else raw
        goals = [g["goal"] for g in c.call("GET", path)["goals"]]
        for raw in args.drop_goal or []:
            if goal_id(raw) not in goals:
                sys.exit(f"error: {args.id} isn't linked to {raw}")
            goals.remove(goal_id(raw))
        body["goals"] = list(dict.fromkeys([*goals, *map(goal_id, args.goal or [])]))
    if args.tag or args.drop_tag:
        tags = c.call("GET", path)["tags"]
        for tag in args.drop_tag or []:
            if tag not in tags:
                sys.exit(f"error: {args.id} has no tag {tag}" + (f"; it has {', '.join(tags)}" if tags else ""))
            tags.remove(tag)
        body["tags"] = list(dict.fromkeys([*tags, *(args.tag or [])]))
    if args.no_resume:
        body["resume"] = None
    elif args.session:
        body["resume"] = _resume_target(args)
    elif args.cwd or args.add_dir or args.no_add_dirs or args.permissions or args.allow is not None:
        # Only its directories or permissions change: the session that asked is still the one to resume, on its own machine.
        target = c.call("GET", path).get("resume") or _resume_target(args)
        if not target:
            sys.exit(f"error: {args.id} has no session to resume; name one with --session (and --agent)")
        if target["machine"] != machine_name() and (args.cwd or args.add_dir):
            sys.exit(f"error: {args.id} resumes a session on {target['machine']}; run this there")
        target = target | _permissions(args.permissions, args.allow) | ({"why": args.why} if args.why else {})
        if args.cwd:
            target = target | {"cwd": _resume_cwd(args.cwd)}
        if args.add_dir or args.no_add_dirs:
            target = {k: v for k, v in target.items() if k != "add_dirs"} | (
                {"add_dirs": _add_dirs(args.add_dir)} if args.add_dir else {})
        body["resume"] = target
    if not body:
        sys.exit("error: nothing to change; give --title, --context, --option, --drop-option, --depends-on, "
                 "--drop-depends-on, --goal, --drop-goal, --tag, --drop-tag, --priority, --due, --due-reason, --fallback, "
                 "--fallback-note, --visual, --drop-visual, --cwd, --add-dir, --no-add-dirs, --permissions, --allow, --session or --no-resume. To change an option that's there, use `decide fill`")
    print(_summary(c.call("PATCH", path, body)))


def cmd_get(args):
    c = Client()
    if re.fullmatch(r"(?i)w-?\d+", args.id):
        w = c.call("GET", f"/api/waits/{args.id}")
        return _print(w) if args.json else print(_wait_summary(w))
    if args.markdown or args.include:
        query = f"?include={urllib.parse.quote(args.include)}" if args.include else ""
        print(c.call("GET", f"/api/decisions/{args.id}/markdown{query}", raw=True), end="")
    elif args.json:
        _print(c.call("GET", f"/api/decisions/{args.id}"))
    else:
        print(_summary(c.call("GET", f"/api/decisions/{args.id}")))


def cmd_cancel(args):
    """Close open decisions without a choice, each with the note saying why."""
    c = Client()
    ds = [c.call("GET", f"/api/decisions/{i}") for i in dict.fromkeys(args.id)]
    # Checked before any is closed: cancelling a decided one would throw the user's choice away.
    if closed := [d for d in ds if d["status"] != "open"]:
        sys.exit("error: " + ", ".join(f"{d['id']} is {d['status']}" for d in closed) + ": only an open decision "
                 "can be cancelled, and nothing was. To withdraw one that's closed, `decide reopen` it first")
    for d in ds:
        print(_summary(c.call("POST", f"/api/decisions/{d['id']}/cancel", {"note": args.note})))


def cmd_reopen(args):
    """Open closed decisions again (cancelled, expired or decided), to be decided anew."""
    c = Client()
    ds = [c.call("GET", f"/api/decisions/{i}") for i in dict.fromkeys(args.id)]
    if still := [d["id"] for d in ds if d["status"] == "open"]:
        sys.exit(f"error: {', '.join(still)} {'is' if len(still) == 1 else 'are'} open already; nothing was reopened")
    for d in ds:
        print(_summary(c.call("POST", f"/api/decisions/{d['id']}/reopen", {"note": args.note or ""})))


def cmd_resume(args):
    """Have the resumer wake the sessions behind decisions, goals or waits again, with the latest news each has
    for its session: after a resume failed or was skipped, or when one wasn't picked up."""
    c = Client()
    for sid in dict.fromkeys(x.strip().upper() for x in args.id):
        x = c.call("POST", f"{_subject_path(sid)}/resume-events",
                   {"status": "requested", **({"note": args.note} if args.note else {})})
        resume, state = x["steward" if sid.startswith("G-") else "resume"], _wake_state(x)
        machine = resume.get("machine")
        online = bool(machine) and c.call("GET", f"/api/resumer?machine={urllib.parse.quote(machine)}&space={x['space']}")["online"]
        print(f"{sid}: the {resume['agent']} session {resume['session_id']} is resumed again with {state['trigger']}, "
              + (f"by the resumer on {machine} within {RESUMER_BEAT:g}s" if online else
                 f"once the resumer on {machine or 'its machine'} is running (it's offline)"))


def cmd_issue(args):
    """Link or unlink an issue on a decision (`decide issue`) or a goal (`decide goal issue`)."""
    if args.id.strip().upper().startswith("G-" if args.kind == "decisions" else "D-"):
        goal = args.kind == "decisions"
        sys.exit(f"error: {args.id} is a {'goal' if goal else 'decision'}: use `decide {'goal ' if goal else ''}issue`")
    c = Client()
    path = f"/api/{args.kind}/{args.id}"
    issues = c.call("GET", path)["issues"]
    if args.remove:
        keep = [i for i in issues if args.url not in (i["url"], i["key"])]
        if len(keep) == len(issues):
            sys.exit(f"error: {args.id} isn't linked to {args.url}")
        issues = keep
    else:
        issues = [*issues, {"url": args.url, **({"key": args.key} if args.key else {})}]
    x = c.call("PATCH", path, {"issues": issues})
    for i in x["issues"]:
        print(f"{i['key']}  {i['url']}")


def cmd_list(args):
    resume = "none" if args.no_resume else args.resumes
    q = urllib.parse.urlencode({"status": args.status, "limit": args.limit} | {
        k: v for k, v in (("space", args.space), ("source", args.source), ("tag", args.tag), ("resume", resume)) if v})
    decisions = Client().call("GET", f"/api/decisions?{q}")["decisions"]
    # On stderr, so that what's listed stays all there is on stdout: a short list shouldn't pass for a complete one.
    left_out = ["resolved, cancelled and expired ones aren't listed: --status all"] * (args.status == "open") + [
        f"older ones aren't listed: --limit {args.limit * 2}"] * (len(decisions) == args.limit)
    if left_out:
        what = f"{args.status} " if args.status != "all" else ""
        print(f"{len(decisions)} {what}decision{'' if len(decisions) == 1 else 's'}; {'; '.join(left_out)}",
              file=sys.stderr)
    if args.json:
        return _print(decisions)
    # Show which space each is in only when the token sees more than one.
    show_space = len({d["space"] for d in decisions}) > 1
    for d in decisions:
        pending = " (attributes requested)" if d["pending_attribute_requests"] else ""
        due = (f"  [waiting on {', '.join(d['waiting_on'])}]" if d.get("waiting_on") else
               f"  [{_expires(d['due_at'])}]" if d.get("due_at") and d["status"] == "open" else "")
        if d.get("outdated_by"):
            due += f"  [outdated by {', '.join(d['outdated_by'])}]"
        space = f"{d['space']:<10} " if show_space else ""
        high = "[high] " if d["priority"] == "high" else ""
        r = d.get("resume")
        about = ", ".join([f"from {d['source']}"] * bool(d["source"]) + [f"#{t}" for t in d["tags"]]
                          + [f"resumes {r['agent']} on {r['machine']}" if r else "resumes nobody"])
        print(f"{d['id']:>7}  {space}{d['status']:<9} {high}{d['title']}{pending}{due}  ({about})")


def _goal_line(g: dict) -> str:
    n = g["decisions"]
    counts = f"{n['total']} decision{'' if n['total'] == 1 else 's'}" + (f", {n['open']} open" if n["open"] else "")
    kind = f"standard, {_condition_words(g['standard'])}; " if g.get("kind") == "standard" else ""
    return f"{g['id']:>6}  {g['status']:<9} {g['title']}  ({kind}{counts})"


def cmd_goal_list(args):
    q = f"status={args.status}" + (f"&space={args.space}" if args.space else "") + (
        f"&tag={args.tag}" if args.tag else "") + (f"&kind={args.kind}" if args.kind else "")
    goals = Client().call("GET", f"/api/goals?{q}")["goals"]
    # Indented under the goals they serve; a goal serving several shows under each.
    ids = {g["id"] for g in goals}
    children = {}
    for g in goals:
        for up in g["serves"] or [None]:
            children.setdefault(up if up in ids else None, []).append(g)

    def show(parent, depth):
        for g in children.get(parent, []):
            print("  " * depth + _goal_line(g))
            show(g["id"], depth + 1)
    show(None, 0)


def cmd_goal_create(args):
    body = {"title": args.title, "serves": args.serves or [], "tags": args.tag or [], "issues": args.issue or [],
            "kind": args.kind}
    if args.description:
        body["description"] = args.description
    if args.space or os.environ.get("DECISIONS_SPACE"):
        body["space"] = args.space or os.environ["DECISIONS_SPACE"]
    # The session that creates a goal tends it, until another takes it on.
    if target := _resume_target(args):
        body["steward"] = target
    g = Client().call("POST", "/api/goals", body)
    if g["steward"]:  # not on stdout, which is the id or JSON
        print("\n".join(x for x in (_steward_line(g), _ask_lines(g["permission_asks"])) if x), file=sys.stderr)
    if args.quiet:
        print(g["id"])
    else:
        _print(g)


def cmd_goal_get(args):
    g = Client().call("GET", f"/api/goals/{args.id}")
    if args.json:
        return _print(g)
    print(f"{g['id']}  [{g['status']}]  {g['title']}\n  {g['url']}")
    if g["status_note"]:
        print(f"  {g['status']}: {g['status_note']}")
    if g["standard"]:
        print("  " + _standard_line(g))
        for line in _pause_lines(g):
            print("  " + line)
    for i in g["issues"]:
        print(f"  acted on in {i['key']}: {i['url']}")
    for x in g["serves"]:
        print(f"  serves {x['goal']} [{x['status']}] {x['title']}")
    for x in g["subgoals"]:
        print(f"  subgoal {x['goal']} [{x['status']}] {x['title']}")
    for x in g["decisions"]:
        picked = f": {', '.join(x['outcome'])}" if x["outcome"] else ""
        print(f"  decision {x['decision']} [{x['status']}] {x['title']}{picked}")
    if g["proof"]:
        print("  " + _proof_line(g["proof"]))
        for v in g["proof"]["visuals"]:
            print(f"    shows {v['path']}" + (f": {v['caption']}" if v["caption"] else ""))
    if g["status"] == "active":
        print(_goal_leash(g), end="")
    if (g["steward_state"] or {}).get("status") == "queued":
        print("  message queued in the open Codex thread")
    if g["description"]:
        print("\n" + g["description"])


def _goal_leash(g: dict) -> str:
    """A goal's steward and, for a standard, the sessions it starts, a line each with what they may do."""
    p = g["proof"] or {}
    start = p.get("start")
    return "".join(line + "\n" for line in (
        _steward_line(g),
        _leash_line(start, f"when it's {' or '.join(start['on'])}", new=True) if start else
        "  starts no sessions: its changes only get logged (--start-on breached starts one)" if p.get("every") else "",
        (f"  and another {_every_words(start['again'])} after one ended, while it stays {' or '.join(start['on'])}"
         if start.get("again") else f"  once for each change: while it stays {' or '.join(start['on'])} after that "
         "session ended, no other starts (--start-again 6h starts more)") if start else "",
        (f"  only between {' and '.join(start['between'])}, {start['machine']}'s time: one that's due outside those "
         "hours waits for them, while the checks go on (--start-between any: at any hour)")
        if start and start.get("between") else "",
        *(["  told what to do by the standard's own instructions, in place of an outcome for each incident and its "
           "proof (--start-instructions FILE, agreed to by the user):",
           *(f"    {line}".rstrip() for line in start["instructions"].splitlines())]
          if start and start.get("instructions") else []), _ask_lines(g["permission_asks"])) if line)


def _steward_line(g: dict) -> str:
    """Who hears what happens to a goal, and what that session may do."""
    s = g["steward"]
    if not s:
        return (f"  no steward: nobody hears when the user agrees to its proof or comments on it. `decide goal steward "
                f"{g['id']}` makes this session its steward")
    return _leash_line(s, _steward_hears(g)).replace("  resumes", "  steward: resumes", 1)


def _steward_hears(g: dict) -> str:
    """What a goal's steward is resumed with from now on (the server's STEWARD_HEARS, in words)."""
    if g["status"] != "active":
        return "with the user's comments on it"
    if g["standard"]:  # its check never passes or fails: what it finds goes to the sessions it starts
        return "with the user's comments on it, and when they agree to its check"
    return "with the user's comments on it, when they agree to its proof, and with how that went"


def _condition_words(s: dict) -> str:
    """A standard's condition in a few words. A paused one never reads as holding: what it says is what its last
    check found, before the pause."""
    asked = ", a pause is asked for" if s.get("pause_asked") else ""
    if not (paused := s.get("paused")):
        return s["condition"] + asked
    # `unchecked`: nothing has checked it as it stands, so there's no earlier finding to tell.
    last = "" if s["condition"] == "unchecked" else f": {s['condition']} when last checked"
    return f"paused until {paused['until']} ({paused['reason']}), not checked{last}{asked}"


def _pause_lines(g: dict) -> list[str]:
    """The pause a standard is in, and the one that's asked for."""
    s, out = g["standard"], []
    if paused := s.get("paused"):
        last = "" if s["condition"] == "unchecked" else f"; [{s['condition']}] is what its last check found"
        out.append(f"paused until {paused['until']} ({_until(paused['until'])}) by {paused['by']}: {paused['reason']}. "
                   f"It isn't checked and starts no sessions until then{last}. To end it now: decide goal unpause {g['id']}")
    if asked := s.get("pause_asked"):
        out.append(f"{asked['by']} asks to pause it until {asked['until']}: {asked['reason']}. That takes effect only "
                   f"when the user agrees, on {g['url']}; until then it's "
                   f"{'paused as it is' if s.get('paused') else 'checked as before'}")
    return out


def _standard_line(g: dict) -> str:
    """A standard's condition, since when, its latest check, and whether a session was started for it."""
    s, p = g["standard"], g["proof"] or {}
    out = f"standard [{s['condition']}" + (f" since {s['since']}" if s["since"] else "") + "]"
    if s.get("paused"):
        out = "standard [paused], before that " + out[len("standard "):]
    if p.get("every"):
        out += f", checked every {_every_words(p['every'])} on {p['machine']}"
    if c := s["check"]:
        out += f", last {c['at']}" + (f" ({c['checks']} check{'s' if c['checks'] != 1 else ''} in this condition)"
                                      if c.get("checks") else "")
    if s["overdue"]:
        out += ", overdue: is the resumer on " + p.get("machine", "?") + " running?"
    st = s["start"]
    if st["status"] in ("started", "ended", "failed", "busy", "due"):
        nth = f" (session {st['attempt']} for this change)" if st.get("attempt", 1) > 1 else ""
        out += {"started": f"; session {st.get('session_id') or '(new)'} started for it {st.get('at', '')}{nth}",
                "ended": f"; session {st.get('session_id') or ''} started for it ended "
                         f"{(st.get('ended') or {}).get('at', '')}{nth}".replace("  ", " "),
                "failed": f"; starting a session failed: {st.get('error', '')}{nth}",
                "busy": f"; {st.get('outcome')} from the last incident is still active",
                "due": f"; a session is to be started on {st['machine']}{nth}" + (
                    f", at {st['waits']['until']}: its sessions start only between "
                    f"{' and '.join(st['waits']['between'])} there" if st.get("waits") else "")}[st["status"]]
        if st["status"] in ("ended", "failed"):
            out += ", " + _start_next(st, s["condition"])
    return out


def _start_next(st: dict, condition: str) -> str:
    """What happens now that the session started for a standard is over and it's still in that condition."""
    held = st.get("held")
    if not held:
        return (f"the next starts {st['next_at']}" if st.get("next_at") else
                f"and no other starts while it stays {condition} (`decide goal proof … --start-again 6h` starts more)")
    return {"decision": f"no other starts while {held.get('id')} is open",
            "outcome": f"no other starts while {held.get('id')}'s proof waits for the user or its session",
            "limit": f"no other starts: {held.get('starts')} in a row achieved no outcome toward it (an outcome "
                     f"achieved, a change of condition or setting --start-again anew starts them again)"}[held["by"]]


def _every_words(seconds: int) -> str:
    for unit, n in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60)):
        if seconds % n == 0:
            return f"{seconds // n}{unit}"
    return f"{seconds}s"


def _proof_line(p: dict) -> str:
    """Where a goal's proof stands, and who has to do what next."""
    run = p["run"] if p["run"] and p["run"]["hash"] == p["hash"] else None
    failed = run and run["status"] == "failed"
    why = failed and (run["detail"].get("reason") or run["detail"].get("error")
                      or "exit %s" % run["detail"].get("exit_code"))
    if p.get("every"):
        state = ("agreed: checked every " + _every_words(p["every"])) if p["agreed"] else "waiting for the user to agree"
    elif p["busy"]:
        state = "running" if p["run"]["status"] == "started" else f"asked for: the resumer on {p['machine']} runs it"
    elif run and run["status"] == "passed":
        state = f"passed {run['since']}"
    elif p["awaiting_verdict"]:
        state = "waiting for the user's verdict on the result"
    elif not p["agreed"]:
        state = ("the user said the proof itself was wrong: propose it anew; " if failed and run["detail"].get("wrong_proof")
                 else "") + "waiting for the user to agree"
    elif not p["ready"]:
        state = (f"failed {run['since']} ({why}); " if failed else "agreed; ") + "not flagged ready"
    else:
        state = "agreed and ready, but no run of it reported back: flag it ready again to run it"
    how = (f"`{p['command']}` on {p['machine']}" if p["command"] else "no command") + (
        f", {len(p['visuals'])} visual{'s' if len(p['visuals']) != 1 else ''}" if p["visuals"] else "") + (
        ", judged by the user" if p["judged"] else "")
    return f"proof {p['hash'][:12]} [{state}] {how}"


def _read_visuals(specs: list[str], cwd: str) -> list[dict]:
    """PATH or PATH=CAPTION, each an image or HTML page, as the API takes them. Paths are kept relative to `cwd`."""
    out = []
    for spec in specs:
        path, _, caption = spec.partition("=")
        if os.path.splitext(path)[1].lower() not in VISUAL_TYPES:
            sys.exit(f"error: {path}: a visual is an image ({', '.join(sorted(k for k in VISUAL_TYPES if k != '.htm'))}) "
                     f"or an HTML page; render diagrams and charts to SVG or HTML first")
        try:
            with open(path, "rb") as fh:
                content = fh.read()
        except OSError as exc:
            sys.exit(f"error: can't read visual {path}: {exc.strerror}")
        if len(content) > MAX_VISUAL:
            sys.exit(f"error: {path} is larger than {MAX_VISUAL // 2 ** 20} MB")
        out.append({"path": os.path.relpath(path, cwd), "caption": caption.strip(),
                    "content_base64": base64.b64encode(content).decode()})
    return out


def cmd_goal_proof(args):
    """Propose how a goal is proved achieved, or change it. What's left out stays as it was, and scripts are
    read again, so after editing one, `decide goal proof G-3` alone records the change."""
    c = Client()
    if args.remove:
        return _print(c.call("DELETE", f"/api/goals/{args.id}/proof"))
    goal = c.call("GET", f"/api/goals/{args.id}")
    old = goal["proof"] or {}
    command, success = args.command if args.command is not None else old.get("command"), args.success or old.get("success")
    judged = args.judged if args.judged is not None else old.get("judged", False)
    if not success or not (command or judged):
        sys.exit("error: a proof needs --success (what success looks like) and --command (what to run), "
                 "or --judged for one the user judges by looking at the result")
    cwd = os.getcwd()
    # Visuals are read again too; captions stay unless they're given again.
    kept = [v["path"] + (f"={v['caption']}" if v["caption"] else "") for v in old.get("visuals", [])]
    shown = _read_visuals([] if args.no_visuals else args.visual if args.visual is not None else kept, cwd)
    scripts = []
    for path in args.script if args.script is not None else [s["path"] for s in old.get("scripts", [])]:
        try:
            with open(path, "rb") as fh:
                scripts.append({"path": os.path.relpath(path, cwd), "content": fh.read().decode()})
        except (OSError, UnicodeDecodeError) as exc:
            sys.exit(f"error: can't read script {path}: {exc}")
    body = {"command": command or "", "success": success, "scripts": scripts, "cwd": cwd, "machine": machine_name(),
            "timeout": args.timeout or old.get("timeout"), "visuals": shown, "judged": judged}
    if args.why:
        body["why"] = args.why
    if goal["kind"] == "standard":
        body["every"] = _parse_every(args.every) if args.every else old.get("every")
        # The session that proposes it hears that it was agreed to; each change of condition starts a new one, and
        # with --start-again a condition that lasts starts more.
        body["start"] = _start_target(args, old.get("start"), bool(old))
    elif (args.every or args.start_on or args.no_start or args.start_again or args.start_between or args.start_permissions
          or args.start_allow is not None or args.start_instructions or args.no_start_instructions):
        sys.exit(f"error: {args.id} is an outcome: --every, --no-start and --start-… are for a standard's check. To make "
                 f"it a standard: `decide goal proof {args.id} --remove` if it has a proof, then "
                 f"`decide goal set {args.id} --kind standard`")
    # Inside an agent session: that session hears that the proof was agreed to, and how it went, through the resumer.
    if target := _resume_target(args):
        body["steward"] = _keep_given(target, goal["steward"])
    # A `start` of None says --no-start: left out, the one there is would be kept.
    g = c.call("PUT", f"/api/goals/{args.id}/proof", {k: v for k, v in body.items() if v is not None or k == "start"},
               timeout=180)
    if args.json:
        return _print(g)
    print(f"{g['id']}  {_proof_line(g['proof'])}\n  {g['url']}")
    print(_goal_leash(g), end="")
    if g["proof"].get("start_widened"):
        print(f"  the user agrees to what its sessions may do along with the check: until then {g['id']} isn't checked and "
              "starts no sessions")


def cmd_goal_ready(args):
    body = {"ready": not args.no, "note": args.note or ""}
    if args.visual and not args.no:
        body["visuals"] = _read_visuals(args.visual, os.getcwd())
    # The session that claims the work done is the one to wake with the result.
    c = Client()
    if not args.no and (target := _resume_target(args)):
        body["steward"] = _keep_given(target, c.call("GET", f"/api/goals/{args.id}")["steward"])
    g = c.call("POST", f"/api/goals/{args.id}/proof/ready", body, timeout=180)
    print(f"{g['id']}  {_proof_line(g['proof'])}\n  {g['url']}")
    if g["proof"]["busy"]:  # from the request on: a quick proof is over before a wait begins
        print(f"  the result resumes the goal's steward, so end your turn; or, to hear it in this one: decide goal wait "
              f"{g['id']} --on proof.passed,proof.failed,goal.told --after {g['proof']['run']['seq']}")
    print(_goal_leash(g), end="")


def cmd_goal_steward(args):
    """This session takes a goal on: from now on it's the one resumed with what happens to it."""
    c = Client()
    if args.none:
        g = c.call("DELETE", f"/api/goals/{args.id}/steward")
        return print(f"{g['id']}  {g['title']}\n{_steward_line(g)}")
    target = _resume_target(args)
    if not target:
        sys.exit("error: a goal's steward is an agent session, and this isn't one: run it in the session that should tend "
                 "the goal, or name it with --agent and --session. The user can have a new one started on the goal's page")
    g = c.call("POST", f"/api/goals/{args.id}/steward",
               {"steward": _keep_given(target, c.call("GET", f"/api/goals/{args.id}")["steward"])})
    print(f"{g['id']}  [{g['status']}]  {g['title']}\n  {g['url']}")
    if g["proof"]:
        print("  " + _proof_line(g["proof"]))
    print("\n".join(x for x in (_steward_line(g), _ask_lines(g["permission_asks"])) if x))
    if said := (g["steward_state"] or {}).get("comments"):
        print(f"  nobody heard these comments of the user's yet, so you're resumed with them once this turn is over:\n"
              f"{_comment_lines(g['steward_state'])}")


def cmd_goal_comment(args):
    c = Client().call("POST", f"/api/goals/{args.id}/comments", {"text": args.text, "quiet": True})
    print(f"commented on {args.id.upper()} (#{c['seq']})")


def cmd_comment(args):
    client = Client()
    c = client.call("POST", f"/api/decisions/{args.id}/comments", {"text": args.text, "quiet": True})
    d = client.call("GET", f"/api/decisions/{args.id}")
    print(f"commented on {d['id']} (#{c['seq']})")
    if d["status"] == "open":
        print(f"{d['id']} is still open, and the user decides from what it asks and offers, not from its comments. If "
              f"what you wrote changes the question, the context or the options, change the decision itself: `decide "
              f"edit {d['id']}` (--title, --context, -o to add an option, --drop-option, --depends-on) or `decide fill "
              f"{d['id']} -o ID` (an option's --label, --describe, --attr).", file=sys.stderr)


def cmd_goal_wait(args):
    """Block until something happens to a goal's proof, or the goal is closed. Exit 0 when a watched event happened (the first output
    line names it), 124 on timeout, 1 on error."""
    c = Client()
    after = args.after if args.after is not None else c.call("GET", "/api/config")["cursor"]
    g = c.call("GET", f"/api/goals/{args.id}")
    if args.after is None and event_matches(args.on.split(","), GOAL_EVENTS[g["status"]]) and g["status"] != "active":
        # Closed already: that won't happen again while somebody waits for it.
        print(f"event: {GOAL_EVENTS[g['status']]}\n{g['id']}  [{g['status']}]  {g['title']}" + (
            f"\n  {g['status_note']}" if g["status_note"] else ""))
        return
    gave_up = _gave_up(c, g["id"], f"decide goal wait {g['id']} --on {args.on} --after {after}",
                       bool(g["steward"]))
    deadline = time.monotonic() + args.timeout if args.timeout else None
    while True:
        chunk = 60.0 if deadline is None else max(0.0, min(60.0, deadline - time.monotonic()))
        res = _long_poll(c, f"/api/events?goal={args.id}&types={args.on}&after={after}&wait={chunk}&limit=1",
                         chunk, args.reconnect, False, gave_up)
        if res["events"]:
            break
        if deadline is not None and time.monotonic() >= deadline:
            print(f"timed out waiting for {args.id}", file=sys.stderr)
            sys.exit(EXIT_TIMEOUT)
    ev = res["events"][0]
    g = c.call("GET", f"/api/goals/{args.id}")
    print(f"event: {ev['type']} by {ev['actor']}")
    if ev["type"] == "goal.told":
        print(f"{ev['actor']} commented, for you: {ev['data']['text']}")
    if ev["type"] in PERMISSION_ANSWERS:
        print(_answer_lines({"permissions": [ev["data"] | {"type": ev["type"], "actor": ev["actor"]}]}, g["id"]))
    print(f"{g['id']}  [{g['status']}]  {g['title']}")
    if ev["type"] in GOAL_EVENTS.values() and ev["data"].get("note"):
        print(f"  {ev['data']['note']}")
    if g["proof"]:
        print("  " + _proof_line(g["proof"]))
    if ev["type"] in ("proof.passed", "proof.failed") and ev["data"].get("judged"):
        print(f"\n{ev['actor']}'s verdict: {ev['data'].get('reason') or '(no reason given)'}")
        if ev["data"].get("wrong_proof"):
            print("They say the proof itself was wrong: propose it anew with `decide goal proof`.")
    tail = ev["data"].get("output_tail") if ev["type"] == "proof.failed" else None
    if tail:
        print("\n" + tail.rstrip())
    if g["status"] == "active":
        print(f"\nto keep waiting: decide goal wait {g['id']} --on {args.on} --after {ev['seq']}")


def cmd_goal_set(args):
    body = {k: v for k, v in (("title", args.title), ("description", args.description), ("status", args.status),
                              ("kind", args.kind),
                              ("note", args.note)) if v is not None}
    if args.serves is not None:
        body["serves"] = [x for x in args.serves if x]
    if args.tags is not None:
        body["tags"] = [x for x in args.tags if x]
    _print(Client().call("PATCH", f"/api/goals/{args.id}", body))


def _pause_until(raw: str) -> str:
    """--until as a time: how long from now (2d, 6h) or a timestamp (2026-01-05T08:00, this machine's time unless
    it names a zone)."""
    if re.fullmatch(r"\s*\d+(?:\.\d+)?\s*[smhdw]\s*", raw):
        return iso(datetime.now(timezone.utc) + timedelta(seconds=_parse_every(raw, "--until")))
    try:
        return iso(datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).astimezone())
    except ValueError:
        sys.exit(f"error: --until {raw!r}: give how long from now, like 6h, 2d or 1w, or a time like 2026-01-05T08:00")


def cmd_permissions(args):
    asks = Client().call("GET", "/api/permissions")["asks"]
    if getattr(args, "json", False):
        return _print(asks)
    for x in asks:
        print(f"{x['subject']}  {x['title']}\n{_ask_lines([x])}")
    if not asks:
        print("nobody asks the user to be allowed more")


def cmd_permissions_ask(args):
    """This session runs unattended and needs more than the user agreed to: ask them."""
    target = _resume_target(argparse.Namespace(**vars(args) | {"no_resume": False}))
    if not target:
        sys.exit("error: no agent session here to ask for: run this in the session that needs more, or name it with --session "
                 "and --agent")
    if not (args.permissions or args.allow or args.add_dir):
        sys.exit("error: say what it needs: --allow 'Bash(gh:*)', --permissions MODE or --add-dir DIR")
    x = Client().call("POST", "/api/permissions", {"session": target} | ({"on": args.on} if args.on else {}))
    if args.json:
        return _print(x)
    then = ("The answer comes with the decision" if x["subject"].startswith("D-") and x["subject_status"] == "open" else
            "You're resumed with the answer, and what they allow holds from then on")
    print(f"asked on {x['subject']}:\n{_ask_lines([x])}\n{then}: do what you can without it, then end your turn. Don't wait for it "
          f"here: a session that runs doesn't get more.\nto take it back: decide permissions drop {x['id']}")


def cmd_permissions_drop(args):
    x = Client().call("DELETE", f"/api/permissions/{args.id}")
    print(f"{x['subject']}: what was asked for is taken back")


def cmd_goal_pause(args):
    g = Client().call("POST", f"/api/goals/{args.id}/pause", {"until": _pause_until(args.until), "reason": args.reason})
    asked = g["standard"]["pause_asked"]
    print(f"asked: {g['id']} is paused until {asked['until']} ({_until(asked['until'])}) once the user agrees, on "
          f"{g['url']}. Until they do it's {'paused as it is' if g['standard']['paused'] else 'checked as before'}, "
          f"and without an answer by then there's no pause.\n"
          f"to hear what they say: decide goal wait {g['id']} --on standard.paused,standard.pause_declined\n"
          + (f"`decide goal unpause {g['id']}` ends the pause it's in now, and takes back what you asked with it"
             if g["standard"]["paused"] else f"to take it back: decide goal unpause {g['id']}"))


def cmd_goal_unpause(args):
    c = Client()
    was = c.call("GET", f"/api/goals/{args.id}")["standard"] or {}
    g = c.call("DELETE", f"/api/goals/{args.id}/pause")
    print(f"{g['id']} is no longer paused: it's checked again, at once, and what that finds counts as a new change of "
          f"condition" if was.get("paused") else f"{g['id']}: the pause that was asked for is dropped")


def cmd_map(args):
    q = "&".join(x for x in (f"focus={args.focus}" if args.focus else "", f"space={args.space}" if args.space else "",
                             "all=1" if args.all else "", *(f"tag={t}" for t in args.tag or [])) if x)
    g = Client().call("GET", f"/api/graph?{q}")
    if args.json:
        return _print(g)
    verbs = {"serves": "serves", "toward": "toward", "depends_on": "depends on"}
    out = {}
    for e in g["edges"]:
        out.setdefault(e["from"], []).append(f"{verbs[e['kind']]} {e['to']}")
    for n in g["nodes"]:
        picked = f" -> {', '.join(n['outcome'])}" if n.get("outcome") else ""
        changed = f"  (changed {n['changed']}x)" if n.get("changed") else ""
        context = "  (context: it leads up to what matches)" if n.get("context") else ""
        cond = f"  ({'paused, ' if n.get('paused') else ''}{n['condition']})" if n.get("condition") and n["status"] == "active" else ""
        print(f"{n['id']:>6}  {n['status']:<9} {n['title']}{cond}{picked}{changed}{context}")
        for e in out.get(n["id"], []):
            print(f"{'':>8}{e}")


def cmd_insights(args):
    q = "&".join([*([f"space={args.space}"] if args.space else []), *(f"tag={t}" for t in args.tag or [])])
    i = Client().call("GET", "/api/insights" + (f"?{q}" if q else ""))
    if args.json:
        return _print(i)
    print("Dead ends: options picked and later dropped, or picked for a goal that was abandoned")
    for x in i["dead_ends"]:
        print(f"  {x['label']}: {x['dead_ends']} of {x['picked']} picks were dead ends "
              f"({x['reversed']} reversed, {x['abandoned']} for an abandoned goal), ruled out {x['ruled_out']} "
              f"of {x['offered']} times offered  [{', '.join(d['decision'] for d in x['decisions'])}]")
    print("\nReversals: decisions that changed their mind")
    for x in i["reversals"]:
        to = "withdrawn" if x["withdrawn"] else ", ".join(x["to"])
        print(f"  {x['decision']} {x['title']}: {', '.join(x['from'])} -> {to}  ({x['at'][:10]}, {x['by']})"
              + (f"  — {x['note']}" if x["note"] else ""))
        if x["upstream"]:
            print(f"      led there by: {', '.join(x['upstream'])}")
        if x["invalidated"]:
            print(f"      already decided on top of it: {', '.join(x['invalidated'])}")
    print("\nAbandoned goals")
    for x in i["abandoned_goals"]:
        print(f"  {x['goal']} {x['title']}: {x['decisions']} decision{'' if x['decisions'] == 1 else 's'} went into it"
              + (f"  — {x['note']}" if x["note"] else ""))


def _subject_line(x: dict) -> str:
    """One decision or goal a wait is for, and how it went (a wait's `subjects` entry)."""
    line = f"{x['id']:>6}  [{x['status']}]  {x['title']}"
    if x.get("outcome"):
        line += f" -> {'; '.join(x['outcome'])}"
    if x.get("by"):
        line += f"  (by {x['by']}" + (f": {x['note']}" if x.get("note") else "") + ")"
    return line


def _as_subject(x: dict) -> dict:
    """A decision or goal as fetched, in the shape of a wait's `subjects` entry."""
    if x["id"].startswith("G-"):
        out = {"id": x["id"], "kind": "goal", "title": x["title"], "status": x["status"],
               "settled": x["status"] != "active"}
        return out | ({"note": x["status_note"]} if out["settled"] and x["status_note"] else {})
    labels = [o["label"] for o in x.get("selected_options") or []]
    return {"id": x["id"], "kind": "decision", "title": x["title"], "status": x["status"],
            "settled": x["status"] != "open", "outcome": labels,
            **({"by": x["resolution"]["resolved_by"], "note": x["resolution"].get("note") or ""}
               if x.get("resolution") else {})}


def _wait_summary(w: dict) -> str:
    r, st = w["resume"], w["resume_state"]
    n = len(w["subjects"])
    lines = [f"{w['id']}  [{w['status']}]  {w['settled']} of {n} settled"]
    if w["status"] == "waiting":
        lines.append(_leash_line(r, "once, when all of these are settled"))
    elif w["status"] == "done":
        lines.append(f"  all settled {w['closed_at']}; resuming {r['agent']} session {r['session_id']}: {st['status']}"
                     + (f" ({st['detail']['reason']})" if st["status"] == "waiting" else ""))
    lines += ["  " + _subject_line(x) for x in w["subjects"]]
    return "\n".join(lines)


def cmd_after(args):
    """Resume this session once, when every decision named is closed and every goal achieved or abandoned; or
    call such a wait off."""
    c = Client()
    if args.cancel:
        w = c.call("POST", f"/api/waits/{args.cancel}/cancel", {"note": args.note or ""})
        print(f"{w['id']} is called off: nothing resumes this session for it.")
        if w["unheard"]:
            print("It held back this news, which you hadn't heard yet:")
            print("\n".join("  " + _subject_line(x) for x in w["unheard"]))
        return
    if not args.ids:
        sys.exit("error: name the decisions and goals to wait for, e.g. `decide after D-12 D-13 G-7`")
    target = _resume_target(args)
    if not target:
        sys.exit("error: no agent session to resume here. Run it inside Claude Code or Codex, or pass --session "
                 f"and --agent. To wait while the session is still running instead: decide wait {' '.join(args.ids)}")
    if args.prompt:
        target["prompt"] = args.prompt
    w = c.call("POST", "/api/waits", {"on": args.ids, "resume": target})
    print(w["id"] if args.quiet else _wait_summary(w))
    if args.why and (asks := [x for x in c.call("GET", "/api/permissions")["asks"] if x["session_id"] == w["resume"]["session_id"]]):
        print(_ask_lines(asks), file=sys.stderr)
    for x in w["subjects"]:
        if x["kind"] == "goal" and not x["settled"] and c.call("GET", f"/api/goals/{x['id']}")["kind"] == "standard":
            print(f"{x['id']} is a standard: it's never achieved, so {w['id']} isn't done until it's retired. To wait "
                  f"for work on it, call this off (`decide after --cancel {w['id']}`) and name the outcomes or "
                  f"decisions toward it.", file=sys.stderr)
    if nudge := _dependency_nudge(c, [x for x in w["subjects"] if x["kind"] == "decision" and not x["settled"]]):
        print(nudge, file=sys.stderr)


def _dependency_nudge(c: Client, open_: list[dict]) -> str | None:
    """Open decisions waited for together with no dependency between them: the user may answer them in any order.
    Asks the agent to think through whether one hangs on another, and how to say so."""
    if len(open_) < 2:
        return None
    ds = {x["id"]: c.call("GET", f"/api/decisions/{x['id']}") for x in open_}
    group = {i: i for i in ds}  # union-find over the dependencies among them
    find = lambda i: i if group[i] == i else find(group[i])
    for i, d in ds.items():
        for x in d["depends_on"]:
            if x["decision"] in ds:
                group[find(i)] = find(x["decision"])
    apart = {}
    for i in ds:
        apart.setdefault(find(i), []).append(i)
    if len(apart) < 2:
        return None
    firsts = [ids[0] for ids in apart.values()]
    up, down = ds[firsts[0]], ds[firsts[1]]
    opt = next((o["id"] for o in up["options"] if not o["excluded"]), "OPTION")
    names = ", ".join(f'{i} "{ds[i]["title"]}"' for i in firsts)
    return (f"Before you end your turn, think through whether these depend on each other: {names} are open side "
            f"by side, with no dependency between them, so the user may answer them in any order. If one's answer "
            f"could change another's options, or make it moot, say so: the user then gets them in order, and the one "
            f"that depends is told whenever the other is edited.\n"
            f"  decide edit {down['id']} --depends-on {up['id']}        any outcome of {up['id']} matters to {down['id']}\n"
            f"  decide edit {down['id']} --depends-on {up['id']}={opt}  {down['id']} only applies if {up['id']} picks {opt}\n"
            f"If two only make sense together, merge them into one decision whose options are the combinations. If "
            f"they're independent, there's nothing to do.")


# What a live wait on several things acts on unless --on says otherwise: what needs an answer while they're open.
WAIT_ACT_ON = "decision.told,goal.told,attributes.requested,options.suggested,dependency.edited"


def _wait_many(args, ids: list[str]):
    """Block until every decision is closed and every goal achieved or abandoned, or until one of them asks
    something of the agent meanwhile (a comment for it, a request to fill values in: --on). Exit 0 either way;
    the first line says which (`event: wait.done`, or the event)."""
    c = Client()
    given = list(ids)
    for x in [x for x in ids if re.fullmatch(r"(?i)w-?\d+", x)]:
        ids = [*ids[:ids.index(x)], *(s["id"] for s in c.call("GET", f"/api/waits/{x}")["subjects"]), *ids[ids.index(x) + 1:]]
    ids = list(dict.fromkeys(ids))
    act = (args.on or WAIT_ACT_ON).split(",")
    types = ",".join(dict.fromkeys([*act, *WAIT_SETTLING, "decision.reopened", "goal.reactivated"]))
    after = args.after if args.after is not None else c.call("GET", "/api/config")["cursor"]
    again = lambda cur: f"decide wait {' '.join(given)}" + (f" --on {args.on}" if args.on else "") + f" --after {cur}"
    deadline = time.monotonic() + args.timeout if args.timeout else None

    def gave_up(exc):
        _gave_up(c, ", ".join(ids), again(after), any(x.upper().startswith("W") for x in given))(exc)

    fetch = lambda x: _as_subject(c.call("GET", f"/api/{'goals' if x.upper().startswith('G') else 'decisions'}/{x}"))
    def ack_all():
        for x in now if args.ack else ():
            if x["kind"] == "decision":
                c.call("POST", f"/api/decisions/{x['id']}/ack")

    while True:
        now = [fetch(x) for x in ids]
        if all(x["settled"] for x in now):
            ack_all()
            if args.json:
                return _print({"event": "wait.done", "subjects": now, "cursor": after})
            if not args.quiet:
                print("event: wait.done: all of them are settled")
                print("\n".join(_subject_line(x) for x in now))
            sys.exit(0)
        chunk = 60.0 if deadline is None else max(0.0, min(60.0, deadline - time.monotonic()))
        res = _long_poll(c, f"/api/watch?on={','.join(ids)}&types={types}&after={after}&timeout={chunk}", chunk,
                         args.reconnect, args.quiet, gave_up)
        for ev in res["events"]:
            after = ev["seq"]
            if event_matches(act, ev["type"]):
                subject = ev["decision_id"] or ev["goal_id"]
                now = [fetch(x) for x in ids]
                ack_all()
                if args.json:
                    return _print({"event": ev, "subjects": now, "cursor": after})
                if not args.quiet:
                    print(f"event: {ev['type']} on {subject}")
                    if ev["type"] in TOLD_EVENTS:
                        print(f"{ev['actor']} commented, for you: {ev['data']['text']}")
                    if ev["type"] == "dependency.edited":
                        print(_upstream_lines([ev["data"]]) + "\n" + _upstream_check(subject))
                    if subject.startswith("D-"):
                        print(_summary(c.call("GET", f"/api/decisions/{subject}")))
                    print("\nWhere they all stand:\n" + "\n".join(_subject_line(x) for x in now))
                    print(f"\nto keep waiting: {again(after)}")
                sys.exit(0)
        if not res["events"]:
            after = max(after, res["cursor"])
        if deadline is not None and time.monotonic() >= deadline:
            if not args.quiet:
                print(f"timed out waiting for {', '.join(ids)}", file=sys.stderr)
            sys.exit(EXIT_TIMEOUT)


def cmd_wait(args):
    """Block until the decision resolves (or another chosen event happens). Given several decisions or goals (or
    a wait, W-3), until they're all settled: see `_wait_many`.

    Exit 0 whenever a watched event happened (the first output line names it), 124 on timeout,
    1 on error. Ends with the exact command to keep waiting without re-waking on this event.
    """
    if len(args.id) > 1 or not re.fullmatch(r"(?i)(d-?)?\d+", args.id[0]):
        return _wait_many(args, args.id)
    args.id, args.on = args.id[0], args.on or ("decision.resolved,decision.cancelled,decision.expired,decision.told,"
                                               "dependency.edited")
    c = Client()
    types = args.on.split(",")
    deadline = time.monotonic() + args.timeout if args.timeout else None
    after, chunk = args.after, 0.0  # the first poll returns at once, with a cursor to wait (and reconnect) from
    state = {}

    def gave_up(exc):
        d = state.get("decision") or {"id": args.id}
        _gave_up(c, d["id"], f"decide wait {d['id']} --on {args.on} --after {after}", bool(d.get("resume")))(exc)

    while True:
        q = f"types={','.join(types)}&timeout={chunk}" + (f"&after={after}" if after is not None else "")
        if after is None:
            res = c.call("GET", f"/api/decisions/{args.id}/wait?{q}")
        else:
            res = _long_poll(c, f"/api/decisions/{args.id}/wait?{q}", chunk, args.reconnect, args.quiet, gave_up)
        state["decision"] = res["decision"]
        if not res["timed_out"]:
            break
        after = res["cursor"]
        chunk = 60.0 if deadline is None else max(0.0, min(60.0, deadline - time.monotonic()))
        if deadline is not None and time.monotonic() >= deadline:
            if not args.quiet:
                print(f"timed out waiting for {args.id}", file=sys.stderr)
            sys.exit(EXIT_TIMEOUT)
    etype = res["event"]["type"] if res["event"] else res["decision"]["status"]
    d = res["decision"]
    if args.json:
        _print(res)
    elif not args.quiet:
        print(f"event: {etype}")
        if etype == "decision.told":
            print(f"{res['event']['actor']} commented, for you: {res['event']['data']['text']}")
        if etype == "dependency.edited":
            print(_upstream_lines([res["event"]["data"]]) + "\n" + _upstream_check(d["id"]))
        print(_summary(d))
        if d["status"] == "open":
            print(f"\nto keep waiting: decide wait {d['id']} --on {args.on} --after {res['cursor']}")
    if args.ack:
        c.call("POST", f"/api/decisions/{args.id}/ack")
    sys.exit(0)


def _payload_env(payload: dict, payload_file: str) -> dict:
    d = payload.get("decision") or {}
    by_id = {o["id"]: o for o in d.get("options", [])}
    res = d.get("resolution") or {}
    env = {
        "DECISION_EVENT": payload["event"]["type"],
        "DECISION_COMMENT": (payload["event"].get("data") or {}).get("text", ""),
        "DECISION_DELIVERY_ID": payload["delivery"]["id"],
        "DECISION_ID": d.get("id", ""),
        "DECISION_TITLE": d.get("title", ""),
        "DECISION_STATUS": d.get("status", ""),
        "DECISION_URL": d.get("url", ""),
        "DECISION_SELECTED": ",".join(res.get("selected", [])),
        "DECISION_SELECTED_LABELS": "; ".join(by_id[s]["label"] for s in res.get("selected", []) if s in by_id),
        "DECISION_NOTE": res.get("note") or "",
        "DECISION_PAYLOAD_FILE": payload_file,
        "DECISION_JSON": json.dumps(payload, ensure_ascii=False),
    }
    for k, v in (d.get("metadata") or {}).items():
        if isinstance(v, (str, int, float, bool)):
            env["DECISION_META_" + "".join(ch if ch.isalnum() else "_" for ch in k).upper()] = str(v)
    return env


def _receive(host, port, secret, events, exec_cmd, once, on_ready=None, emit=None):
    """Run a webhook receiver until stopped (or, with once, until one event is handled).

    For each matching event: run exec_cmd (decision data only in DECISION_* env vars, never
    interpolated into the command string) or call emit(payload); then, if that succeeded and the
    delivery requires it, ack it. A failed command is not acked, so the next re-fire retries it.
    Returns the last successfully handled payload.
    """
    done: dict[str, bool] = {}
    done_lock = threading.Lock()
    finished = threading.Event()
    result: dict = {}
    client = Client()
    emit = emit or (lambda payload: print(json.dumps(payload, ensure_ascii=False), flush=True))

    def handle(payload: dict):
        delivery = payload["delivery"]
        with done_lock:
            if delivery["id"] in done:
                # Re-fired delivery we already handled: just ack again.
                if done[delivery["id"]] and delivery.get("require_ack"):
                    client.call("POST", f"/api/deliveries/{delivery['id']}/ack")
                return
            if once and finished.is_set():
                return
            done[delivery["id"]] = False
        ok = True
        if exec_cmd:
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            proc = subprocess.run(exec_cmd, shell=True, env=os.environ | _payload_env(payload, fh.name))
            ok = proc.returncode == 0
            print(f"[decide] {payload['event']['type']} {delivery['id']}: command exited {proc.returncode}",
                  file=sys.stderr, flush=True)
        else:
            emit(payload)
        with done_lock:
            if ok:
                done[delivery["id"]] = True
            else:
                del done[delivery["id"]]
        if ok and delivery.get("require_ack"):
            client.call("POST", f"/api/deliveries/{delivery['id']}/ack")
        if ok:
            result["payload"] = payload
            if once:
                finished.set()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if secret and not verify(secret, body, self.headers.get("X-Decisions-Signature")):
                self.send_response(401)
                self.end_headers()
                return
            try:
                payload = json.loads(body)
            except json.JSONDecodeError:
                self.send_response(400)
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            if not events or any(event_matches([e], payload["event"]["type"]) for e in events):
                threading.Thread(target=handle, args=(payload,), daemon=True).start()

    try:
        httpd = ThreadingHTTPServer((host, port), H)
    except OSError as e:
        sys.exit(f"error: can't listen on {host}:{port} ({e.strerror}): pick another port with --port")
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        if on_ready:
            on_ready(httpd.server_port)
        finished.wait()
        time.sleep(0.2)  # let the final ack/response flush
    finally:
        httpd.shutdown()
    return result.get("payload")


def cmd_listen(args):
    """Long-running receiver for webhooks you registered yourself (e.g. a session-resume daemon)."""
    secret = args.secret or os.environ.get("DECISIONS_WEBHOOK_SECRET", "")
    try:
        events = event_types([e.strip() for e in args.events.split(",") if e.strip()])
    except ApiError as e:
        sys.exit(f"error: {e}")
    ready = lambda port: print(f"[listen] receiving webhooks on http://{args.host}:{port}/", file=sys.stderr, flush=True)
    try:
        _receive(args.host, args.port, secret, events,
                 args.exec, args.once, on_ready=ready)
    except KeyboardInterrupt:
        pass


def _is_local(host: str) -> bool:
    return host in ("localhost", "::1") or host.startswith("127.")


def _local_ip_towards(host: str) -> str:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((socket.gethostbyname(host), 9))  # UDP: no packet is sent, just picks the route
        return sock.getsockname()[0]


def cmd_watch(args):
    """Register a throwaway webhook on one decision, wait for it, act, clean up.

    Exits 0 once an event is handled. If --exec fails, the delivery is not acked and the
    command is retried on the next re-fire.
    """
    client = Client()
    secret = secrets.token_hex(16)  # in memory only
    events = args.on.split(",")
    sub: dict = {}
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    listen_host, callback_host = args.host or "127.0.0.1", args.host or "127.0.0.1"
    server_host = urllib.parse.urlparse(client.url).hostname or "127.0.0.1"
    if not args.host and not args.callback_url and not _is_local(server_host):
        # The server is on another machine: listen on all interfaces and give it the address
        # this machine uses to reach it. (Needs that machine to be able to connect back to us.)
        listen_host, callback_host = "0.0.0.0", _local_ip_towards(server_host)
    elif not args.host and not args.callback_url:
        # Same machine, but the server may be in a container, where 127.0.0.1 is the container.
        # It then says how it reaches us (e.g. host.docker.internal), and we listen beyond loopback
        # (on Linux that name is the Docker bridge, not 127.0.0.1). Deliveries are signed either way.
        via = client.call("GET", "/api/config").get("callback_host")
        if via:
            listen_host, callback_host = "0.0.0.0", via

    def register(port):
        url = args.callback_url or f"http://{callback_host}:{port}/"
        sub.update(client.call("POST", f"/api/decisions/{args.id}/webhooks", {
            "url": url, "secret": secret, "events": events, "require_ack": True,
            "description": f"decide watch (pid {os.getpid()})",
        }))
        print(f"[watch] {args.id}: webhook {sub['id']} -> {url}, waiting for {', '.join(events)}",
              file=sys.stderr, flush=True)

    def emit(payload):
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
        else:
            replay = " (already decided before watch started)" if payload["delivery"].get("replayed") else ""
            event, d = payload["event"], payload["decision"]
            print(f"event: {event['type']}{replay}")
            # As `decide wait` says it: the summary doesn't have the comment or what changed upstream.
            if event["type"] in TOLD_EVENTS:
                print(f"{event['actor']} commented, for you: {event['data']['text']}")
            if event["type"] == "dependency.edited":
                print(_upstream_lines([event["data"]]) + "\n" + _upstream_check(d["id"]))
            print(_summary(d), flush=True)

    try:
        payload = _receive(listen_host, args.port, secret, events, args.exec, not args.forever,
                           on_ready=register, emit=emit)
    except KeyboardInterrupt:
        payload = None
    finally:
        if sub and not args.keep:
            client.call("DELETE", f"/api/webhooks/{sub['id']}")
    sys.exit(130 if payload is None else 0)


def cmd_fill(args):
    """Patch options, from flags (--option ID --attr KEY=VALUE …) or JSON: [{"id": "1", "attributes": {...}}, ...]."""
    if args.options_spec and args.json:
        sys.exit("error: give the options as flags or with --json, not both")
    if args.options_spec:
        patch = args.options_spec
    else:
        patch = _read_json(args.json or "-", "the option patches")
    c = Client()
    # Images that are files here are attached to the decision first, for the options to show.
    attach = {"options": patch if isinstance(patch, list) else []}
    _attach_images(attach, [], {v["path"] for v in c.call("GET", f"/api/decisions/{args.id}")["visuals"]})
    if attach.get("visuals"):
        c.call("PATCH", f"/api/decisions/{args.id}", {"visuals": attach["visuals"]})
    print(_summary(c.call("PATCH", f"/api/decisions/{args.id}/options", patch)))


def cmd_feedback_send(args):
    """Feedback on Decisions itself. Inside an agent session, it records which session it came from."""
    body = {"kind": args.kind, "title": args.title}
    if args.body_file:
        try:
            body["body"] = sys.stdin.read() if args.body_file == "-" else open(args.body_file, encoding="utf-8").read()
        except (OSError, UnicodeDecodeError) as exc:
            sys.exit(f"error: can't read the body in {args.body_file}: {exc}. Write the file first, or give "
                     "the text with --body")
    elif args.body:
        body["body"] = args.body
    if args.space or os.environ.get("DECISIONS_SPACE"):
        body["space"] = args.space or os.environ["DECISIONS_SPACE"]
    if session := agents.detect_session():
        body["session"] = {"session_id": session[1], "agent": session[0], "cwd": os.getcwd(),
                           "machine": machine_name()}
    f = Client().call("POST", "/api/feedback", body)
    print(f"{f['id']} sent: {f['url']}")


# The `decide` commands that failed in each agent session on this machine, one JSON object per line. A resumer
# that asks sessions for feedback asks about these, and leaves a session without any alone.
MAX_BUMPS = 30


def _file_name(session_id: str) -> str:
    """A session id as part of a file name."""
    return re.sub(r"[^\w.-]", "_", session_id)


def _bumps_file(session_id: str) -> str:
    return os.path.join(STATE_DIR, "bumps", _file_name(session_id) + ".jsonl")


def _record_bump(argv: list[str], error: str):
    """Note that a `decide` command failed in the agent session it ran in. Never gets in the command's way."""
    session = agents.detect_session()
    if not session:
        return
    import shlex
    try:
        path = _bumps_file(session[1])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as fh:
            fh.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                                 "command": ("decide " + shlex.join(argv))[:400], "error": error.strip()[:600]}) + "\n")
    except OSError:
        pass


def _read_bumps(session_id: str) -> list[dict]:
    try:
        with open(_bumps_file(session_id)) as fh:
            return [json.loads(line) for line in fh if line.strip()][-MAX_BUMPS:]
    except (OSError, ValueError):
        return []


def _feedback_line(f: dict) -> str:
    return f"{f['id']:<6} {f['kind']:<12} {f['status']:<10} {f['title']}  ({f['actor']}, {_until(f['created_at'])})"


def _session_activity(x: dict) -> str:
    """What one thing a session left here means for it now (`now` entry of `GET /api/sessions/{id}`)."""
    st = x.get("resume_state") or {}
    window = (st.get("detail") or {}).get("window")
    where = f"in {window['client']}, pid {window['pid']}" if window else "in the background"
    left = [y for y in x.get("subjects", []) if y not in x.get("settled", [])] if x["activity"] == "waiting" else []
    appointed = st.get("trigger") == "steward.appointed"  # a new session, that the resumer starts
    if x["activity"] == "waiting" and x.get("waiting_on"):
        return f"locked until {', '.join(x['waiting_on'])} {'are' if len(x['waiting_on']) > 1 else 'is'} decided"
    if st.get("status") == "capped":
        return (f"not resumed: the proof failed {st['failures']} times in a row (`decide resume {x['id']}` resumes "
                "it anyway)")
    return {"working": f"the session is working on it {where} (resumed {_until(st.get('since') or '')})"
                       + ("; it waits for the user's answer there" if (st.get("progress") or {}).get("asks_you") else ""),
            "to_wake": ("to be started: the user appointed it" if appointed else "to be resumed with the news") + (f": waits, {st['detail']['reason']}"
                                                         if st.get("status") == "waiting" and (st.get("detail") or {}).get("reason") else ""),
            "failed": ("starting" if appointed else "resuming") + " the session failed" + (f": {st['detail']['error']}" if (st.get("detail") or {}).get("error") else ""),
            "asks_you": "waits for the user" + {"agree": " to agree to the proof", "judge": " to give a verdict",
                                                "rerun": " to run the proof again: it never reported back",
                                                "pause": " to agree to a pause",
                                                "permissions": " to allow the session more"}.get(x.get("asks"), "")
                        + (", high priority" if x.get("priority") == "high" else "")
                        + (f", due {_until(x['due_at'])}" if x.get("due_at") else ""),
            "waiting": "resumes once " + ", ".join(left) + f" {'are' if len(left) > 1 else 'is'} settled",
            "open": "the agent works toward it"}.get(x["activity"], x["activity"])


def _session_head(s: dict) -> str:
    r = s["session"]
    return (f"{r.get('agent', 'agent')} session {s['session_id']} on {r.get('machine', '?')}  [{s['state']}]  "
            f"last activity {_until(s['last_at']) if s['last_at'] else 'never'}")


def cmd_session(args):
    """What an agent session (this one, by default) is doing now, and what happened to what it asked."""
    sid = args.id or (agents.detect_session() or (None, None))[1]
    if not sid:
        sys.exit("error: no agent session here to show. Name one: decide session <session id>, or list them with "
                 "decide sessions")
    s = Client().call("GET", f"/api/sessions/{urllib.parse.quote(sid, safe='')}?history={args.history}")
    if args.json:
        return _print(s)
    print(_session_head(s))
    print(f"  {s['url']}")
    if s["session"].get("cwd"):
        print(f"  in {s['session']['cwd']}")
    print(f"  {len(s['decisions'])} decisions, {len(s['goals'])} goals, {len(s['waits'])} waits; "
          f"resumed {s['resumes']} times")
    print("\nNow:" if s["now"] else "\nNothing going on: everything it asked is settled, and it has heard.")
    for x in s["now"]:
        print(f"  {x['id']:>6}  {x.get('title') or ', '.join(x.get('subjects', []))}  -- {_session_activity(x)}")
    if s.get("history"):
        print("\nHistory, newest first:")
        for e in s["history"]:
            x = e["data"]
            # A wait's or feedback's event has no decision or goal of its own.
            about = (e["decision_id"] or e["goal_id"] or x.get("wait")
                     or (x.get("feedback", {}).get("id") or x.get("id") if e["type"].startswith("feedback.") else ""))
            print(f"  {_until(e['ts']):>10}  {about or '':>6}  "
                  f"{e['type']:<22} {e['actor']}")


def cmd_sessions(args):
    res = Client().call("GET", f"/api/sessions?limit={args.limit}")
    if args.json:
        return _print(res["sessions"])
    for s in res["sessions"]:
        now = " ".join(x["id"] for x in s["now"])
        print(_session_head(s) + (f"  now: {now}" if now else ""))
    if not res["sessions"]:
        print("no agent sessions yet")


def _listener_line(x: dict, subject: str) -> str:
    """One listener of a decision or goal: who it is, how it's reached, and the events it hears."""
    if x["kind"] == "webhook":
        who = f"webhook {x['url']}" + (" (hears every decision and goal)" if x["scope"] == "global" else "")
    elif x["kind"] == "long-poll":
        who = f"{x['actor']}{' session ' + x['session_id'] if x['session_id'] else ''}, waiting live"
    else:
        left = [y for y in x.get("left", []) if y != subject]
        how = {"requester": "asked it", "steward": "its steward", "start": "started new each time",
               "wait": f"{x.get('id')}, resumed once " + (f"{', '.join(left)} {'are' if len(left) > 1 else 'is'} settled too"
                                                          if left else "this is settled")}[x["kind"]]
        who = (f"{'a new ' if x['kind'] == 'start' else ''}{x['agent']} session"
               f"{' ' + x['session_id'] if x['session_id'] else ''} on {x['machine']} ({how})"
               + ("" if x["online"] else ", but the resumer there is offline"))
    held = f"\n      with {x['held']['wait']} instead: {', '.join(x['held']['events'])}" if x.get("held") else ""
    return f"  {who}\n      hears {', '.join(x['events'])}{held}"


def cmd_listeners(args):
    """Which sessions (and webhooks) hear which events about goals and decisions."""
    q = "?on=" + urllib.parse.quote(",".join(args.id)) if args.id else ""
    subjects = Client().call("GET", f"/api/listeners{q}")["subjects"]
    if args.json:
        return _print(subjects)
    for s in subjects:
        print(f"{s['id']}  [{s['status']}]  {s['title']}")
        print("\n".join(_listener_line(x, s["id"]) for x in s["listeners"]) or "  nobody is listening")
    if not subjects:
        print("no active goals or open decisions")
    elif not args.id and not all(s["listeners"] for s in subjects):
        print("(webhooks that hear every goal and decision aren't listed here: name one to see them)")


def cmd_feedback_list(args):
    q = urllib.parse.urlencode({"status": args.status} | ({"space": args.space} if args.space else {}))
    res = Client().call("GET", f"/api/feedback?{q}")
    if args.json:
        return _print(res["feedback"])
    for f in res["feedback"]:
        print(_feedback_line(f))
    if not res["feedback"]:
        print("no feedback" if args.status == "all" else f"no {args.status} feedback")


def cmd_feedback_get(args):
    f = Client().call("GET", f"/api/feedback/{args.id}")
    if args.json:
        return _print(f)
    print(_feedback_line(f))
    print(f"  {f['uid']}: its id on every server. Code that addresses it lists this in decisions/fixed.txt.")
    if f["session"]:
        print(f"  from {f['session']['agent']} session {f['session']['session_id']} on {f['session']['machine']}")
    if f["status_note"]:
        print(f"  {f['status']}: {f['status_note']}")
    if f["body"]:
        print("\n" + f["body"].rstrip())


def cmd_feedback_set(args):
    f = Client().call("PATCH", f"/api/feedback/{args.id}", {"status": args.status, "note": args.note or ""})
    print(_feedback_line(f))


# ---------------------------------------------------------------------------- resumer

RESUMER_SERVICE = "com.decisions.resumer"
RESUMER_GRACE = 90  # seconds after the server starts in which an unseen resumer may just not have reconnected yet
SERVER_SERVICE = "com.decisions.server"
UPDATE_SERVICE = "com.decisions.server-update"
# A `decide goal wait` that disconnected this recently (seconds) is taken to have heard the result itself.
LIVE_WAIT_GRACE = 5


def _comment_lines(state: dict) -> str:
    return "\n".join(f'- {c["actor"]}: {c["text"]}' for c in state.get("comments") or [])


def _upstream_lines(updates: list[dict]) -> str:
    """Edits to decisions this one depends on (`dependency.edited` data), as an agent reads them."""
    return "\n".join(f'{u["decision"]} "{u["title"]}", edited by {u["by"]}:\n' + "\n".join("  " + x for x in u["diff"])
                     for u in updates)


def _upstream_check(did: str) -> str:
    return (f'Check that {did} still asks the right question, with the right options, given that: its context, its '
            f'options, and the options its dependency names (`decide get {did}` shows them). If it doesn\'t, change '
            f'{did} itself now (`decide edit {did} --context … -o … --drop-option …`, `decide fill {did} -o ID --label '
            f'…`), not in a comment: the user decides from the page. If it still fits, leave it.')


def _upstream_prompt(d: dict) -> str:
    """What the session behind a decision is told when one it depends on was edited while both are open."""
    st, did = d["resume_state"], d["id"]
    out = (f'[decisions] {did} "{d["title"]}" depends on a decision that was edited while both are still open:\n'
           f'{_upstream_lines(st.get("updates") or [])}\n\n{_upstream_check(did)}')
    if st.get("comments"):
        out += (f"\n\nThe user also sent you comments on {did} that you haven't heard yet; do what they ask:\n"
                f"{_comment_lines(st)}")
    if st.get("also"):
        return out + "\n\nThere's also this, which you haven't heard yet:\n\n" + _decision_news(d)
    return out + (f'\n\nIt\'s undecided: don\'t act on it yet. Then end your turn without waiting: you\'ll be '
                  f'resumed when it\'s decided. Full details: `decide get {did} --json`.')


def _answer_lines(state: dict, subject: str) -> str:
    """The user's answers to what a session (or for a standard, its steward) asked to be allowed, that it hasn't heard."""
    out = []
    for x in state.get("permissions") or []:
        mine = x.get("session_id")
        what = agents.more_words(x["wants"]) if mine else f"what the sessions {subject} starts may do ({start_words(x['wants']['start']).replace(chr(10), '; ')})"
        said = f' They said: "{x["note"]}".' if x.get("note") else ""
        if x["type"] == "permissions.allowed":
            out.append(f"- {x['actor']} allowed what you asked for: {what}.{said} " + (
                f"This session has it now, and keeps it: {agents.leash(x['given'])}." if mine else "The next one it starts has it."))
        elif x["type"] == "permissions.declined":
            out.append(f"- {x['actor']} declined what you asked for: {what}.{said} " + (
                "This session goes on with what it had" if mine else "They go on with what they had")
                + ": do the work another way, or say what can't be done without it. Don't ask for the same again unless something "
                  "changed.")
        else:
            out.append(f"- You asked for {what}, and got no answer: go on with what you had. If the work gets stuck without it, "
                       f"finish what you can and ask again with `decide permissions ask --on {subject} … --why …`.")
    return "\n".join(out)


def _with_answers(text: str, state: dict, subject: str) -> str:
    """The news, with the answers it comes with."""
    lines = _answer_lines(state, subject)
    return f"{text}\n\nAbout what this session may do:\n{lines}" if lines else text


def _resume_prompt(d: dict) -> str:
    st = d["resume_state"]
    if st["trigger"] not in PERMISSION_ANSWERS:
        return _with_answers(_decision_prompt(d), st, d["id"])
    text = f'[decisions] {d["id"]} "{d["title"]}": the user answered what you asked to be allowed.\n{_answer_lines(st, d["id"])}'
    if st.get("comments"):
        text += f"\n\nThey also sent you comments that you haven't heard yet:\n{_comment_lines(st)}"
    if st.get("also"):
        return text + "\n\nThere's also this, which you haven't heard yet:\n\n" + _decision_news(d)
    return text + (f'\n\nCarry on with the work that followed from the decision. Full details: `decide get {d["id"]} --json`.')


def _decision_prompt(d: dict) -> str:
    """What the session that asked is told: the outcome, a request to fill values in, an edit to a decision it
    depends on, or comments the user sent it, with whatever of the first two it hasn't heard yet."""
    st = d["resume_state"]
    if st["trigger"] == "dependency.edited":
        return _upstream_prompt(d)
    if st["trigger"] != "decision.told":
        news = _decision_news(d)
        if st.get("comments"):
            news += f"\n\nBefore that, the user sent you comments on it that you haven't heard yet:\n{_comment_lines(st)}"
        return news
    head = (f'[decisions] {d["id"]} "{d["title"]}": the user commented on the decision as a whole, for you:\n'
            f'{_comment_lines(st)}\n\n')
    if st.get("updates"):
        head += (f'A decision it depends on was also edited, which you haven\'t heard yet:\n'
                 f'{_upstream_lines(st["updates"])}\n{_upstream_check(d["id"])}\n\n')
    if st.get("also"):
        return head + "Do what it asks. There's also this, which you haven't heard yet:\n\n" + _decision_news(d)
    reply = f'If it needs an answer in words, reply with `decide comment {d["id"]} "…"`.'
    if d["status"] == "open":
        return head + (f'It\'s still open. Do what the comment asks: change the decision (`decide edit`, `decide '
                       f'fill`, its options or visuals) or the work behind it. {reply} Then end your turn without '
                       f'waiting: you\'ll be resumed when it\'s decided, or with the next comment. Don\'t act on the '
                       f'decision yet. Full details: `decide get {d["id"]} --json`.')
    if st.get("held"):
        where = (f'It\'s {d["status"]}, which you\'ll hear along with the rest of {st["held"]}, once everything '
                 f'that waits for is settled: don\'t act on that yet.')
    elif d["status"] == "resolved":
        r = d["resolution"]
        labels = "; ".join(o["label"] for o in d["selected_options"]) or "(nothing)"
        where = f'It was resolved by {r["resolved_by"]}: {labels}. Note: {r.get("note") or "(none)"}.'
    elif d["status"] == "cancelled" and (x := d.get("closed")):
        where = f'It was cancelled by {x["by"]}' + (f': {x["note"].rstrip(".")}.' if x["note"] else ".")
    else:
        where = f'It\'s {d["status"]}.'
    return head + (f'{where} Do what the comment asks, in the work that followed from it. {reply} '
                   f'Full details: `decide get {d["id"]} --json`.')


def _expired_advice(x: dict) -> str:
    """What a session should make of a decision of its own that nobody decided in time: why it expired, and what to do."""
    when = f'({x.get("due_at")})'
    if x["due_reason"]:
        why = (f'expired: its best-before passed {when}, with the reason "{x["due_reason"]}", and nobody had decided. '
               f'That says nothing about how much it matters. ')
    else:
        why = f'expired: nobody decided before its deadline {when}. Treat it as not important enough to block on. '
    f = x["fallback"]
    if f and f["option"] and not f["excluded"]:
        do = f'Go with the fallback you gave: {f["option"]} ({f["label"]})' + (f'. {f["note"]}' if f["note"] else "")
    elif f and f["option"]:
        do = (f'The fallback you gave, {f["option"]} ({f["label"]}), is one the user has excluded, so don\'t take it: '
              f'use your own best judgement where the task needs an answer (or drop that part)')
    elif f:
        do = f'What you said would happen then: {f["note"]}'
    else:
        do = 'Use your own best judgement where the task needs an answer (or drop that part)'
    do = do.rstrip(".") + ", and say in your final message what you did and why."
    if x["priority"] == "high":
        do += (" It was high priority: do nothing that can't be undone or that needs the user's say-so, and put what's "
               "still undecided first in that message.")
    return why + do


def _cancelled_with(d: dict) -> str:
    """The decisions that how this one went cancelled: the session that asked them isn't told of each by itself."""
    gone = [f'{x["decision"]} "{x["title"]}"' for x in d["cancelled_with"]]
    return f' That cancelled {", ".join(gone)}, which no longer appl{"y" if len(gone) > 1 else "ies"}.' if gone else ""


def _decision_news(d: dict) -> str:
    instruction = d["resume"].get("prompt") or "Continue the task that was waiting on this decision."
    if d["status"] == "open":
        asked = [f'their own option "{o["label"]}"' for o in d["options"] if o["suggested_by"] and not o["excluded"]
                 and any(o["id"] in p["missing"] for p in d["pending_attribute_requests"].values())]
        asked += [f'"{k}"' for k, v in d["attribute_defs"].items() if v.get("requested") and k in d["pending_attribute_requests"]]
        asked += [f'a description of their own option "{o["label"]}"' for o in d["options"] if o["id"] in d["pending_descriptions"]]
        return (f'[decisions] {d["id"]} "{d["title"]}" is still open, and the user asked you to fill in '
                f'{", ".join(asked) or "some values"}. `decide get {d["id"]}` lists what\'s missing. Fill it in as in '
                f'step 3 of the decisions skill, then end your turn without waiting: you\'ll be resumed again when '
                f'it\'s decided. Don\'t act on the decision yet.')
    if d["status"] == "expired":
        return (f'[decisions] {d["id"]} "{d["title"]}" {_expired_advice(d)}{_cancelled_with(d)} {instruction} '
                f'Full details: `decide get {d["id"]} --json`.')
    if d["status"] == "cancelled":
        return (f'[decisions] {d["id"]} "{d["title"]}" was cancelled for you, by a decision it depended on. '
                f'{d["closed"]["note"]}{_cancelled_with(d)} Stop that part of the work, and carry on with what doesn\'t need it; '
                f'say in your final message what you left out and why. Full details: `decide get {d["id"]} --json`.')
    r = d["resolution"]
    labels = "; ".join(o["label"] for o in d["selected_options"]) or "(nothing)"
    return (f'[decisions] {d["id"]} "{d["title"]}" was resolved by {r["resolved_by"]}: {labels}. '
            f'Note: {r.get("note") or "(none)"}.{_cancelled_with(d)} {instruction} '
            f'Full details: `decide get {d["id"]} --json`.')


def _goal_resume_prompt(g: dict) -> str:
    state = g["steward_state"]
    if _is_new(g) or state["trigger"] not in PERMISSION_ANSWERS or (state.get("also") or {}).get("trigger") == APPOINTED:
        return _with_answers(_goal_prompt(g), state, g["id"])
    text = f'[decisions] {g["id"]} "{g["title"]}": the user answered what you asked to be allowed.\n{_answer_lines(state, g["id"])}'
    if state.get("comments"):
        text += f"\n\nThey also sent you comments that you haven't heard yet:\n{_comment_lines(state)}"
    if state.get("also"):
        return text + "\n\nThere's also this, which you haven't heard yet:\n\n" + _proof_news(g, state["also"])
    return text + (f'\n\nCarry on where you were. What\'s next: {_next_step(g)} Then end your turn. Don\'t run `decide goal wait`. '
                   f'Details: `decide goal get {g["id"]} --json`.')


def _goal_prompt(g: dict) -> str:
    """What a goal's steward is told when its proof was agreed to or has run, or the user sent it comments on the
    goal: what happened, and what to do now. A new one is told where the goal stands."""
    p, state = g["proof"], g["steward_state"]
    if _is_new(g) or APPOINTED in (state["trigger"], (state.get("also") or {}).get("trigger")):
        return _steward_prompt(g)
    if state["trigger"] != "goal.told":
        news = _proof_news(g, state)
        if state.get("comments"):
            news += f"\n\nBefore that, the user sent you comments on the goal that you haven't heard yet:\n{_comment_lines(state)}"
        return news
    head = (f'[decisions] {g["id"]} "{g["title"]}": the user commented on the goal as a whole, for you:\n'
            f'{_comment_lines(state)}\n\n')
    if state.get("also"):
        return head + ("Do what it asks. There's also this, which you haven't heard yet:\n\n"
                       + _proof_news(g, state["also"]))
    answer = f'If it needs an answer in words, reply with `decide goal comment {g["id"]} "…"`. '
    if g["status"] != "active":
        return head + (f'Do what the comment asks, in the work that was done toward it. {answer}The goal is {g["status"]}: '
                       f'don\'t prove it or flag it ready. Then end your turn. Details: `decide goal get {g["id"]} --json`.')
    if not p:
        return head + (f'Do what the comment asks. {answer}The goal is {g["status"]} and has no '
                       f'{"check" if g["standard"] else "proof"} yet: '
                       f'{_next_step(g)} Then end your turn: you\'ll be resumed with what the user says or agrees to. Don\'t '
                       f'run `decide goal wait`. Details: `decide goal get {g["id"]} --json`.')
    command = f' `{p["command"]}`' if p["command"] else ""
    if g["standard"]:
        return head + (f'Do what the comment asks. If it changes the check{command}, what holding means or what it starts, '
                       f'record that with `decide goal proof {g["id"]} …` and say why: the user has to agree to it again. '
                       f'{answer}It is a standard, {_condition_words(g["standard"])} now, and its check '
                       f'{"is agreed on" if p["agreed"] else "waits for the user to agree to it"}. Then end your turn. '
                       f'Don\'t run `decide goal wait`. Details: `decide goal get {g["id"]} --json`.')
    return head + (f'Do what the comment asks. If it changes the proof (its command, a script, what success looks '
                   f'like), record that with `decide goal proof {g["id"]} …` and say why: the user has to agree to it '
                   f'again. {answer}The goal '
                   f'is {g["status"]}, and its proof{command} {_proof_state_words(p)}. '
                   f'Then carry on as before: '
                   f'when you believe the goal is achieved, run the command yourself, and when it passes run `decide '
                   f'goal ready {g["id"]} --note "what you did"` and end your turn. Don\'t run `decide goal wait`. '
                   f'Details: `decide goal get {g["id"]} --json`.')


def _is_new(g: dict) -> bool:
    """Whether the goal's steward is a session the user appointed that hasn't run here: it's started, not resumed."""
    s = g["steward"]
    return bool(s.get("appointed")) and not agents.has_transcript(s["agent"], s["session_id"])


def _next_step(g: dict) -> str:
    """What the steward of a goal does next, from where its proof stands."""
    gid, p = g["id"], g["proof"]
    if g["status"] != "active":
        return f"the goal is {g['status']}, so there's no work left toward it."
    if g["standard"]:
        if not p:
            return (f"if you know what holding means and how to check it, propose that with `decide goal proof {gid} --command … "
                    f"--success … --every 1d`, and the user agrees to it.")
        return ("its check is agreed on and runs by itself." if p["agreed"] else
                "its check waits for the user to agree to it: see that it's right, and change it if it isn't.") + (
            " Restoring it when it's breached is for the sessions it starts." if p["start"] else "")
    if not p:
        return (f"work out what achieved means and how to show it, and propose that with `decide goal proof {gid} --command … "
                f"--success …`. Break the goal down first if it's more than one piece of work. Don't start the work before the "
                f"user agreed.")
    if p["awaiting_verdict"]:
        return "the result of its proof is the user's to judge: there's nothing to do until they do."
    if p["busy"]:
        return "it's flagged ready and its proof runs by itself: there's nothing to do until you're resumed with the result."
    if p["agreed"] and p["ready"]:
        return (f"it's flagged ready, but no run of its proof reported back. See that it's still achieved, and run `decide "
                f"goal ready {gid}` again: that runs the proof.")
    if not p["agreed"]:
        return ("its proof waits for the user to agree to it. See that it's right, and change it with `decide goal proof "
                f"{gid}` if it isn't. Don't start the work before they agreed.")
    if not p["command"]:
        return (f"its proof is agreed on, so do the work. When you believe the goal is achieved, run `decide goal ready "
                f"{gid} --visual shot.png --note \"what you did\"` with pictures of the result: they're what the user judges.")
    return (f"its proof is agreed on, so do the work. When you believe the goal is achieved, run the command yourself, and "
            f"when it passes run `decide goal ready {gid} --note \"what you did\"`.")


ASK_FOR_MORE = ("If the work needs more, don't work around it: do what you can, ask with `decide permissions ask --allow "
                "'Bash(gh:*)' --why \"…\"` (or --permissions, --add-dir), and end your turn. You're resumed with the user's answer.")


def _steward_prompt(g: dict) -> str:
    """What a new session is told that the user appointed as a goal's steward: it knows nothing else."""
    gid, s, state, p = g["id"], g["steward"], g["steward_state"], g["proof"]
    lines = [f"[decisions] {gid} \"{g['title']}\" ({g['url']}): the user appointed this session its steward. You're the one "
             f"session that tends this goal: you're resumed {_steward_hears(g)}. Nobody is watching this session live: the "
             "user answers through Decisions.",
             "", f"This session works in {s.get('cwd') or '~'} on {s['machine']}, with {agents.leash(s)}. Nobody is there to "
                 f"allow it more while it runs. {ASK_FOR_MORE}"]
    if g["description"].strip():
        lines += ["", "What the goal is:", g["description"].strip()]
    if g["serves"]:
        lines += ["", "It serves:", *(f"- {x['goal']} [{x['status']}] {x['title']}" for x in g["serves"])]
    if g["subgoals"]:
        lines += ["", "Toward it, the latest last:", *(f"- {x['goal']} [{x['status']}] {x['title']}" for x in g["subgoals"][-10:])]
    if g["decisions"]:
        lines += ["", "Decisions toward it, the latest last (`decide get D-n` has the reasons):",
                  *(f"- {x['decision']} [{x['status']}] {x['title']}" + (f": {', '.join(x['outcome'])}" if x["outcome"] else "")
                    for x in g["decisions"][-10:])]
    if p:
        lines += ["", f"What {'holding' if g['standard'] else 'achieved'} means, as proposed: {p['success'].strip()}",
                  f"  {_proof_line(p)}"]
    if state.get("comments"):
        lines += ["", "What the user said about it that nobody has heard yet:", _comment_lines(state)]
    steps = [] if agents.takes_session_id(s["agent"]) else [
        f"Run `decide goal steward {gid}`: it records this session as the one to resume."]
    steps += [f"Find out where it stands: `decide goal get {gid}`, `decide map --focus {gid}`, and what's in this directory."]
    if state.get("comments"):
        steps.append(f"Do what the user's comments ask, and answer them with `decide goal comment {gid} \"…\"`.")
    steps += [f"What's next: {_next_step(g)}",
              "End your turn when it's the user's turn: you'll be resumed. Don't run `decide goal wait`. The decisions skill "
              "(`decide skill show`) has the details."]
    return "\n".join([*lines, "", "What to do:", *(f"{i}. {x}" for i, x in enumerate(steps, 1))])


def _proof_state_words(p: dict) -> str:
    run = p["run"] if p["run"] and p["run"]["hash"] == p["hash"] else None
    if run and run["status"] in ("passed", "failed"):
        return f'last {run["status"]}'
    if p["awaiting_verdict"]:
        return "waits for the user's verdict on its result"
    if p["ready"] and p["agreed"]:
        return "is flagged ready, and runs by itself"
    return "is agreed on" if p["agreed"] else "waits for the user to agree to it"


def _proof_news(g: dict, state: dict) -> str:
    p, run = g["proof"], g["proof"]["run"]
    if state["trigger"] == "proof.agreed" and not p["command"]:  # judged by looking: there's nothing to run
        return (f'[decisions] {g["id"]} "{g["title"]}": {p["agreed"]["by"]} agreed to its proof, which they judge by '
                f'looking at the result. Do the work now. If what success looks like has to change, record it with '
                f'`decide goal proof {g["id"]} …` and say why: they have to agree to it again. When you believe the goal '
                f'is achieved, run `decide goal ready {g["id"]} --visual shot.png --note "what you did"` with pictures '
                f'of the result, which are what they judge, and end your turn: you\'ll be resumed with their verdict. '
                f'Don\'t run `decide goal wait`. Details: `decide goal get {g["id"]} --json`.')
    if state["trigger"] == "proof.agreed" and g["standard"]:  # there's no work to do, and nothing to flag ready
        return (f'[decisions] {g["id"]} "{g["title"]}": {p["agreed"]["by"]} agreed to its check `{p["command"]}`. The '
                f'resumer on {p["machine"]} runs it every {_every_words(p["every"])} from now, and nobody flags it ready. '
                + ("Restoring it when it's breached is for the sessions it starts. " if p["start"] else
                   "It starts no sessions: its changes of condition are only logged. ")
                + f'If you have to change the check, record it with `decide goal proof {g["id"]} …` and say why: the user '
                f'has to agree to it again. Otherwise end your turn. Don\'t run `decide goal wait`. Details: `decide goal '
                f'get {g["id"]} --json`.')
    if state["trigger"] == "proof.agreed":
        return (f'[decisions] {g["id"]} "{g["title"]}": {p["agreed"]["by"]} agreed to its proof `{p["command"]}`. '
                f'Do the work now. If you have to change the command or a script, record it with `decide goal proof '
                f'{g["id"]} …` and say why: the user has to agree to it again. When you believe the goal is achieved, '
                f'run the command yourself, and when it passes run `decide goal ready {g["id"]} --note "what you '
                f'did"` and end your turn: that runs the proof, and you\'ll be resumed with the result. '
                f'Don\'t run `decide goal wait`. Details: `decide goal get {g["id"]} --json`.')
    x = run["detail"]
    how = ", ".join(s for s in (f'exit {x["exit_code"]}' if x.get("exit_code") is not None else None,
                                f'{x["duration_s"]}s' if x.get("duration_s") is not None else None) if s)
    where = f' on {p["machine"]}' if p["machine"] != g["steward"]["machine"] else ""
    log = f' Full log: {x["log"]}{where}.' if x.get("log") else ""
    tail = f'\n\nOutput (tail):\n{x["output_tail"].rstrip()}' if x.get("output_tail") else ""
    if x.get("judged"):
        return _judged_prompt(g, run, state)
    if run["status"] == "passed":
        return (f'[decisions] {g["id"]} "{g["title"]}" is achieved: its proof `{p["command"]}` passed'
                f'{f" ({how})" if how else ""}, and the goal was marked achieved. Continue with the next piece of work '
                f'the user asked for; if there is none, end your turn. Don\'t run `decide goal wait`.'
                f'{log} Details: `decide goal get {g["id"]} --json`.{tail}')
    n, cap = state["failures"], state["max_failures"]
    error = f': {x["error"]}' if x.get("error") else ""
    guard = (f'This is failure {n} of {cap} in a row. ' + (
        "After this one you won't be resumed again until the proof passes, or is proposed anew and agreed on again."
        if n >= cap else f"After {cap} in a row you won't be resumed again until the proof passes, or is proposed "
                         f"anew and agreed on again."))
    return (f'[decisions] {g["id"]} "{g["title"]}": its proof `{p["command"]}` failed{f" ({how})" if how else ""}'
            f'{error}. {guard} Fix the work, not the proof; if the proof itself was wrong, change it with '
            f'`decide goal proof {g["id"]} …`, say so, and the user has to agree to it again. Then run the command '
            f'yourself, and when it passes run `decide goal ready {g["id"]} --note "what you changed"` and end your '
            f'turn: that runs the proof again, and you\'ll be resumed with the result. Don\'t run `decide '
            f'goal wait`.{log} Details: `decide goal get {g["id"]} --json`.{tail}')


def _judged_prompt(g: dict, run: dict, state: dict) -> str:
    """What a goal's steward is told when the user gave their verdict on a judged proof's result."""
    x, gid = run["detail"], g["id"]
    said = f' They said: "{x["reason"]}".' if x.get("reason") else ""
    if run["status"] == "passed":
        return (f'[decisions] {gid} "{g["title"]}" is achieved: the user looked at the result of its proof and '
                f'passed it.{said} The goal was marked achieved. Continue with the next piece of work the user asked '
                f'for; if there is none, end your turn. Don\'t run `decide goal wait`. Details: `decide goal get {gid} '
                f'--json`.')
    n, cap = state["failures"], state["max_failures"]
    guard = f'This is failure {n} of {cap} in a row; after {cap} you won\'t be resumed again until it passes or is proposed anew.'
    if x.get("wrong_proof"):
        return (f'[decisions] {gid} "{g["title"]}": the user looked at the result of its proof and failed it, and '
                f'said the proof itself was wrong: what you agreed on (its words and visuals) isn\'t what they '
                f'want.{said} {guard} Their agreement is taken back. Don\'t keep working toward the old proof. Work '
                f'out what they do want from what they said, make new visuals (a mockup of the result, a diagram) '
                f'that show it, and propose the proof anew with `decide goal proof {gid} --visual …`, saying what '
                f'changed and why. Then end your turn: you\'ll be resumed when they agree, to do the work. Details: '
                f'`decide goal get {gid} --json`.')
    # Without a command, the pictures given with `ready` are the result: the last ones went with the claim.
    visual = "" if g["proof"]["command"] else " --visual shot.png"
    return (f'[decisions] {gid} "{g["title"]}": the user looked at the result of its proof and failed it: it '
            f'doesn\'t match what was agreed on.{said} {guard} Compare the result with the proof\'s visuals '
            f'(`decide goal get {gid} --json`), fix the work, not the proof, and when it matches, run `decide goal '
            f'ready {gid}{visual} --note "what you changed"` and end your turn: you\'ll be resumed with their next verdict. '
            f'Don\'t run `decide goal wait`.')


def _wait_news(x: dict) -> str:
    """How one thing a wait waited for went, for the session it wakes."""
    head = f'- {x["id"]} "{x["title"]}"'
    by = f' by {x["by"]}' if x.get("by") else ""
    note = f' Note: {x["note"].rstrip(".")}.' if x.get("note") else ""
    if not x["settled"]:  # reopened or taken up again after the wait was done, before its session heard it
        how = "was reopened and is open" if x["kind"] == "decision" else "was taken up again and is active"
        return (f'{head} {how}, so don\'t act on how it went before. `decide after {x["id"]}` if you need to be '
                f'resumed with the new outcome.')
    if x["kind"] == "goal":
        return f'{head} was {x["status"]}{by}.{note}'
    if x["status"] == "resolved":
        return f'{head} was resolved{by}: {"; ".join(x["outcome"]) or "(nothing)"}.{note}'
    if x["status"] == "expired":
        return f'{head} {_expired_advice(x)}'
    return f'{head} was cancelled{by}: stop that part.{note}'


def _wait_resume_prompt(w: dict) -> str:
    """What a session that waited for several decisions and goals (`decide after`) is told once they're all
    settled: how each went, and what to do now."""
    instruction = w["resume"].get("prompt") or "Continue the task that was waiting on them."
    details = ", ".join(f'`decide {"goal " if x["kind"] == "goal" else ""}get {x["id"]} --json`' for x in w["subjects"])
    return (f'[decisions] {w["id"]}: everything you waited for is settled.\n'
            + "\n".join(_wait_news(x) for x in w["subjects"])
            + f'\n\n{instruction} Where the user revised one since, the latest outcome counts. Details: {details}.')


def _feedback_prompt(s: dict) -> str:
    """What a fork of a session is told once everything the session waited on has happened: the `decide`
    commands that failed in it, and to say which of them were Decisions' doing."""
    bumps = "\n".join(f'{i}. `{b["command"]}`\n   {b["error"]}' for i, b in enumerate(s["bumps"], 1))
    n = len(s["bumps"])
    return (f'[decisions] Everything this session was waiting on in Decisions has happened ({", ".join(s["about"])}), '
            f'and {n} `decide` command{"s" if n > 1 else ""} failed along the way:\n\n{bumps}\n\n'
            f'The user collects what trips agents up in Decisions itself (the `decide` CLI, the decisions skill\'s '
            f'instructions, the prompts you were resumed with), to improve it. This is a fork of the session, only '
            f'for that: don\'t continue the task and don\'t change any files. For each failure, look at what led '
            f'you to run the command that way. Was it Decisions\' doing (the skill or a prompt told you wrong or '
            f'didn\'t say, the error didn\'t tell you what to do instead, it can\'t do what you needed), or a slip '
            f'of your own that the error made easy to fix? Only the first kind is feedback. Run `decide feedback '
            f'list` to see what was sent before, then for each such point that isn\'t there yet: `decide feedback '
            f'send "<one-line title>" --kind bug|improvement|feature --body "<the command and what it answered, '
            f'what led you to it, and what you\'d change>"`. Write it so it can be passed on to the app\'s '
            f'developers: leave out the project\'s names, paths and anything private the point doesn\'t need. If '
            f'something else in Decisions got in your way without a failed command, that counts too, as long as you '
            f'can quote where in the session. If all of it was a slip of your own, send nothing and say so. Then end '
            f'your turn.')


def _agent_commands(items, flag: str = "--agent-command") -> dict[str, str]:
    """NAME=CMD flags as {agent: command}."""
    out = {}
    for item in items or []:
        name, sep, cmd = item.partition("=")
        if not sep or not name or not cmd:
            sys.exit(f"error: {flag} expects NAME=COMMAND, got {item!r}")
        out[name] = cmd
    return out


def _decision_wakeup(d: dict) -> dict:
    """What `_resume_when_free` needs to wake the session behind a decision."""
    state = d["resume_state"]
    payload = {"event": {"type": state.get("trigger", "decision.resolved"), "seq": state["trigger_seq"]},
               "delivery": {"id": ""}, "decision": d}
    return {"id": d["id"], "path": f"/api/decisions/{d['id']}", "resume": d["resume"], "state": state,
            "prompt": _resume_prompt(d), "env": _payload_env(payload, "")}


def _goal_wakeup(g: dict) -> dict:
    """What `_resume_when_free` needs to wake a goal's steward. `new`: it's started, not resumed."""
    p, state = g["proof"] or {}, g["steward_state"]
    payload = {"event": {"type": state["trigger"], "seq": state["trigger_seq"]}, "delivery": {"id": ""},
               "decision": None, "goal": g}
    env = _payload_env(payload, "") | {"GOAL_ID": g["id"], "GOAL_TITLE": g["title"], "GOAL_URL": g["url"],
                                       "PROOF_HASH": p.get("hash", ""),
                                       "PROOF_RESULT": state["trigger"].removeprefix("proof.") if
                                       state["trigger"].startswith("proof.") else ""}
    return {"id": g["id"], "path": f"/api/goals/{g['id']}", "resume": g["steward"], "state": state,
            "prompt": _goal_resume_prompt(g), "env": env, "new": _is_new(g)}


def _wait_wakeup(w: dict) -> dict:
    """What `_resume_when_free` needs to wake the session behind a wait, once everything it waited for is settled."""
    state = w["resume_state"]
    payload = {"event": {"type": "wait.done", "seq": state["trigger_seq"]}, "delivery": {"id": ""},
               "decision": None, "wait": w}
    env = _payload_env(payload, "") | {"WAIT_ID": w["id"], "WAIT_ON": ",".join(x["id"] for x in w["subjects"])}
    return {"id": w["id"], "path": f"/api/waits/{w['id']}", "resume": w["resume"], "state": state,
            "prompt": _wait_resume_prompt(w), "env": env}


def _subject_path(sid: str) -> str:
    return f"/api/{ {'G': 'goals', 'W': 'waits'}.get(sid[0], 'decisions')}/{sid}"


def _wakeup(x: dict) -> dict:
    """The wake-up for a decision, goal or wait as fetched."""
    return {"G": _goal_wakeup, "W": _wait_wakeup}.get(x["id"][0], _decision_wakeup)(x)


def _wake_state(x: dict) -> dict:
    """Where waking the session behind a decision, goal or wait stands."""
    return x.get("steward_state" if x["id"].startswith("G-") else "resume_state") or {}


# Seconds between looks at whether a session that is open elsewhere has been closed (tests shorten it).
RESUME_WAIT_POLL = float(os.environ.get("DECISIONS_RESUME_WAIT_POLL") or 15)
# Seconds between the resumer's heartbeats, each of which also looks for what's still to be woken (tests shorten it).
RESUMER_BEAT = float(os.environ.get("DECISIONS_RESUMER_BEAT") or 30)
# Seconds past the moment an agent says its usage limit resets before running it again, for its clock and ours.
LIMIT_GRACE = float(os.environ.get("DECISIONS_LIMIT_GRACE") or 60)
# Seconds the event feed has to wake a session with fresh news, before the heartbeat's look counts it as missed.
SWEEP_GRACE = float(os.environ.get("DECISIONS_SWEEP_GRACE") or 60)


def _sweep_due(x: dict, args) -> bool:
    """Whether the heartbeat's look wakes one of `/api/resumer/due`: anything held off or asked for again, and
    pending news the feed should have woken it with by now, unless this resumer leaves that kind alone."""
    if x["status"] == "waiting" or x["requested"]:
        return True
    if (x["trigger"] == "decision.expired" and args.no_expired) or (x["trigger"] in FILL_TRIGGERS and args.no_fill):
        return False
    return time.time() - datetime.fromisoformat(x["since"].replace("Z", "+00:00")).timestamp() > SWEEP_GRACE


class _Runs:
    """The resumer's wake-ups in flight. `locks`: one wake-up of a session is told at a time, and a run in the
    background holds its session's for as long as it goes on. `running`: the run each session is in, or its turn in a
    window (that has a `client`): the `ids` of what it was told in it, and the `feed` to tell it more by. `holders`:
    how many wake-ups were told in the turn that goes on in a session's window; the last to see it end lets go of the
    session's lock (`turns`). `idle`: threads that are only waiting, which a restart doesn't wait for (the server lists what
    they waited on, so the restarted resumer picks it up again). `queued`: the wake-ups being handled, by subject
    and trigger, so one picked up again isn't handled twice, and news that comes while the subject's last news is
    still being told is handled too. `limits`: each agent's usage limit, while a run of it on this machine has hit
    one that hasn't reset: no run of that agent starts until it has."""

    def __init__(self):
        self.mutex = threading.Lock()
        self.locks: dict[str, threading.Lock] = {}
        self.running: dict[str, dict] = {}
        self.holders: dict[str, int] = {}
        self.idle: set[threading.Thread] = set()
        self.queued: set[tuple[str, int]] = set()
        self.limits: dict[str, dict] = {}
        self.restarting = False

    def limit(self, agent: str, state: dict) -> dict | None:
        """The usage limit a wake-up for a session of `agent` waits out: one a run of that agent here hit, or the
        one its own state says it waits for (picked up again by a restarted resumer). None once it has reset."""
        now = time.time()
        with self.mutex:
            mine = self.limits.get(agent)
        if mine and mine["until_ts"] > now:
            return mine
        detail = state.get("detail") or {}
        if state.get("status") == "waiting" and detail.get("limited_until"):
            until = datetime.fromisoformat(detail["limited_until"].replace("Z", "+00:00")).timestamp()
            if until > now:
                return {"reason": detail.get("reason") or "", "until": detail["limited_until"], "until_ts": until}
        return None

    def restart_now(self, work: list[threading.Thread]) -> bool:
        """Whether nothing but waiting is in flight; if so, no run starts from now on."""
        with self.mutex:
            self.restarting = self.restarting or all(t in self.idle for t in work)
            return self.restarting

    def take(self, sid: str, wid: str) -> str | None:
        """Take a session's lock to tell it `wid`: "alone", or "beside" what it's hearing in a window already. None
        if a run in the background that isn't ours to tell has it."""
        with self.mutex:
            if sid not in self.holders and not turns.claim(sid, wid, now_iso()):
                return None
            self.holders[sid] = self.holders.get(sid, 0) + 1
            return "alone" if self.holders[sid] == 1 else "beside"

    def leave(self, sid: str):
        """Done with what `take` took it for."""
        with self.mutex:
            self.holders[sid] -= 1
            if not self.holders[sid]:
                del self.holders[sid]
                self.running.pop(sid, None)
                turns.release(sid)

    def start_run(self) -> bool:
        """A thread is done waiting and about to run something; False if the resumer is restarting instead."""
        with self.mutex:
            self.idle.discard(threading.current_thread())
            return not self.restarting


CODEX_OPEN = "the session is open in Codex and will resume when Codex releases the thread"
CODEX_LIVE = {"client": "Codex", "busy": None}


def _queue_codex(client: Client, wake: dict) -> bool:
    """Hand off to the writer. Codex serializes the message even if a turn starts after our idle check.
    A rejection (including an older CLI) leaves the usual wait-for-close path available."""
    target = wake["resume"]
    try:
        result = subprocess.run(["codex", "queue", "--thread", target["session_id"], "--message", wake["prompt"]],
                                cwd=target["cwd"], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except (OSError, ValueError):
        return False
    except subprocess.TimeoutExpired:
        # The message might already be persisted. Never automatically send a second copy.
        detail = {"status": "failed", "error": "Codex queue timed out. Check the thread before retrying."}
    else:
        if result.returncode:
            return False
        detail = {"status": "queued"}
    if _report_told(client, wake, detail, ("waiting", "pending")):
        print(f"[resumer] {wake['id']}: Codex queue {detail['status']}", flush=True)
    return True


def _report_told(client: Client, wake: dict, detail: dict, before: tuple[str, ...]) -> bool:
    """Report on a message that's already outside Decisions, in a session: when the server can't be reached, try the
    report again, never the message. `before`: the states the report follows on. False if it was in the log already,
    or something newer is."""
    seq, check = wake["state"]["trigger_seq"], False
    while True:
        try:
            if check:
                state = _wake_state(client.request("GET", wake["path"]))
                if state.get("trigger_seq") != seq or state.get("status") not in before:
                    return False
            client.request("POST", f"{wake['path']}/resume-events", {"trigger_seq": seq, **detail})
            return True
        except Unreachable:
            check = True
            time.sleep(RESUME_WAIT_POLL)


def _resume_when_free(client: Client, w: dict, command: str | None, log_dir: str, runs: _Runs):
    """Tell the session one wake-up, if that's still the thing to tell it: by then it may have been resumed by hand,
    or have something newer to hear, which its own wake-up tells it along with this. Never by starting a second
    process beside one that works in the session: two agents would share one conversation and one directory. So:

    * Open in a window (the desktop app, a terminal), it's told there (`_tell_window`), in the middle of a turn too:
      it hears it at its next step. A window that can't be told that now is tried again until its turn is over.
    * While a run of ours goes on in the background, it's told to that run (`_tell_run`), which hears it at its next
      step. One that can't be told more is waited for.
    * Otherwise it's resumed here, in the background.

    We hold the session's lock (`turns`) while a turn or run of ours goes on, so a prompt typed in another window is
    passed on to the run, or turned away. A run that stops on the agent's usage limit runs again once the limit
    resets, and no other run of that agent starts here meanwhile. Until the session has heard it, the wake-up's state
    is `waiting`, and says why."""
    me, sid, seq = threading.current_thread(), w["resume"]["session_id"], w["state"]["trigger_seq"]
    agent = w["resume"]["agent"]
    with runs.mutex:
        if (w["path"], seq) in runs.queued:
            return
        runs.queued.add((w["path"], seq))
        runs.idle.add(me)
        lock = runs.locks.setdefault(sid, threading.Lock())
    said = None
    can_queue = w.get("codex_queue", False)

    def wait(why: str, **detail):
        nonlocal said
        if why != said:  # once per reason: the event log isn't a heartbeat
            client.call("POST", f"{w['path']}/resume-events",
                        {"status": "waiting", "trigger_seq": seq, "reason": why, **detail})
            print(f"[resumer] {w['id']}: waiting, {why}", flush=True)
            said = why

    def look() -> tuple[dict, dict] | None:
        """The subject and its state now, or None if there's nothing left to tell."""
        x = client.call("GET", w["path"])
        state = _wake_state(x)
        return (x, state) if state.get("status") in ("pending", "waiting") and state.get("trigger_seq") == seq else None

    try:
        while True:
            if not lock.acquire(blocking=False):
                # A run of ours goes on in the background, or another wake-up is just being told.
                while True:
                    if (run := runs.running.get(sid)) and not run.get("client"):
                        if not (now := look()):
                            return
                        wake, more = _wakeup(now[0]), ""
                        if run["feed"] and run["feed"].open:
                            if _has_what_it_needs(run, wake["resume"], now[1]):
                                if done := _tell_run(client, w, wake, run, wait, runs):
                                    if not done.get("waiting"):
                                        return
                                    said = done["waiting"]
                                if lock.acquire(timeout=0.2):  # it's over, or about to be
                                    break
                                continue
                            more = "; it's resumed after that, with the permissions set for this"
                        wait(f"{_run_name(run)} is still running (pid {run['pid']}, since {run['since']}){more}",
                             behind={k: run[k] for k in ("id", "pid", "since", "start") if k in run})
                    if lock.acquire(timeout=RESUME_WAIT_POLL):
                        break
            held = live = limit = idle = told = took = None
            try:
                if not (now := look()):
                    return
                x, state = now
                if said is None and state["status"] == "waiting":
                    said = (state.get("detail") or {}).get("reason")  # picked up again: don't say it twice
                limit = runs.limit(agent, state)
                if not limit:
                    wake = _wakeup(x) | {"dirs": w["dirs"], "fed": w.get("reuse")}
                    # The lock first, then the look: a prompt typed in a window from now on is ours to deal with.
                    if not (took := runs.take(sid, w["id"])):
                        held = turns.holding(sid)
                    else:
                        live = (CODEX_LIVE if agent == "codex" and agents.codex_writer(sid)
                                else agents.live_session(sid, os.getpid()))
                        if live == CODEX_LIVE and can_queue:
                            idle = agents.codex_idle(wake["resume"])
                        if idle:
                            if not runs.start_run() or _queue_codex(client, wake):
                                return
                            can_queue = False
                            with runs.mutex:
                                runs.idle.add(me)
                        elif live and live["busy"] is not None and w.get("reuse") and (
                                window := turns.window(sid, live["pid"] if live["busy"] else None)):
                            if not runs.start_run():
                                return
                            told = _tell_window(client, wake, window, live["busy"], log_dir, runs)
                            if not told:  # it may have begun a turn there meanwhile
                                live = agents.live_session(sid, os.getpid())
                        if not idle and not told and took == "alone" and (not live or live["busy"] is False):
                            if not runs.start_run():
                                return
                            # Looked at again each time: one cut short by a usage limit has run, and is resumed.
                            done = _run_resume(client, wake, w.get("start_command") if wake.get("new") else command,
                                               log_dir, runs)
                            if not (done and done.get("waiting")):
                                return
                            said, live = done["waiting"], done.get("live")
                            with runs.mutex:
                                runs.idle.add(me)
                            if not live:
                                continue  # Recheck the agent's usage limit.
            finally:
                if took and not told:
                    runs.leave(sid)
                lock.release()
            if told:  # others can be told there too, meanwhile
                try:
                    done = _follow_window(client, wake, told, runs)
                finally:
                    runs.leave(sid)
                if not done.get("waiting"):
                    return
                said = done["waiting"]
                with runs.mutex:
                    runs.idle.add(me)
                continue
            with runs.mutex:
                runs.idle.add(me)
            if limit:
                wait(limit["reason"], limited_until=limit["until"])
            elif held:
                wait(f"{_run_name(held)} is still running (pid {held['pid']}, since {held['since']})",
                     behind={k: held[k] for k in ("id", "pid", "since", "start") if k in held})
            elif live == CODEX_LIVE:
                if idle is False:
                    wait("waiting for the Codex thread to become idle or close", awaiting_idle=True)
                else:
                    wait(CODEX_OPEN, live=live, prompt=wake["prompt"])
            elif live and live["busy"]:
                wait(f"the session is in the middle of a turn in {live['client']} (pid {live['pid']})", live=live)
            elif live and live["busy"] is None:
                # Open somewhere that doesn't say whether it's mid-turn (Codex): not run beside it. The prompt goes
                # with the reason, for the user to paste there, or it's resumed here once that session is closed.
                wait(f"the session is open in {live['client']} (pid {live['pid']})", live=live, prompt=wake["prompt"])
            # Else a turn we follow in a window is just ending there: look again.
            time.sleep(min(RESUME_WAIT_POLL, max(0.0, limit["until_ts"] - time.time())) if limit else
                       RESUME_WAIT_POLL if held or live and live["busy"] is None else min(RESUME_WAIT_POLL, BUSY_POLL))
    finally:
        with runs.mutex:
            runs.queued.discard((w["path"], seq))
            runs.idle.discard(me)


def _may(target: dict) -> dict:
    """What a run of a resume or start target may do, to compare (`_has_what_it_needs`)."""
    agent = agents.AGENTS.get(target["agent"])
    return {"mode": target.get("permissions") or (agent.permissions if agent else ""),
            "allow": set(target.get("allow") or []), "dirs": set(target.get("add_dirs") or [])}


def _has_what_it_needs(run: dict, target: dict, state: dict) -> bool:
    """Whether a run going on may do what the session's next wake-up is recorded to let it, so that it can be told
    that now. What a session may do is set when it's resumed: a run doesn't get more by being told it has it."""
    has, needs = run["may"], _may(target)
    return (has["mode"] == needs["mode"] and needs["allow"] <= has["allow"] and needs["dirs"] <= has["dirs"]
            and not any(a["type"] == "permissions.allowed" for a in state.get("permissions") or [])
            and state["trigger"] != "permissions.allowed")


def _run_name(held: dict) -> str:
    """The run that holds a session's lock (`turns.holding`), for saying what a wake-up waits behind."""
    return (f"the session started for {held['id']}" if held.get("start") else
            f"{held['id']}'s resume of the same session")


# Seconds between looks at a turn going on in a window (tests shorten it), and those it gets to begin.
WINDOW_POLL = float(os.environ.get("DECISIONS_WINDOW_POLL") or 2)
WINDOW_BEGINS = float(os.environ.get("DECISIONS_WINDOW_BEGINS") or 60)
# Seconds before another try at a window that couldn't be told something in the middle of its turn. The hook that
# waits there ends with each message it passes on, and another starts once the session has heard it, at its next step.
BUSY_POLL = 3


def _tell_window(client: Client, w: dict, window: dict, during: bool, log_dir: str, runs: _Runs) -> dict | None:
    """Tell the session a wake-up in the window the user has it open in: that wakes it there, or, `during` a turn, it
    hears it at its next step. None if the window didn't take it: the session isn't told yet."""
    seq, sid, agent, pid = w["state"]["trigger_seq"], w["resume"]["session_id"], w["resume"]["agent"], window["pid"]
    log, since = os.path.join(log_dir, f"{w['id']}-{seq}.log"), now_iso()
    with open(log, "w") as fh:
        fh.write(f"{'Told' if during else 'Woke'} the session in {window['client']} (pid {pid}) at {since}"
                 f"{', in the middle of a turn,' if during else ''} with:\n\n{w['prompt']}\n")
    before = turns.holding(sid) or {}
    turns.in_window(sid, window, log)
    told = time.time()
    if not turns.wake(sid, pid, turns.wake_message(w["prompt"], log, during)):
        turns.in_window(sid, before.get("window"), before.get("log") or log)
        return None
    with runs.mutex:
        run = runs.running.setdefault(sid, {"ids": [], "pid": pid, "since": since, "agent": agent,
                                            "client": window["client"], "feed": None})
        run["ids"].append(w["id"])
    detail = {"log": log, "window": window} | ({"during": True} if during else {})
    _report_told(client, w, {"status": "started", "pid": pid, **detail}, ("pending", "waiting"))
    print(f"[resumer] {w['id']}: {'told' if during else 'woke'} {agent} session {sid} in {window['client']} "
          f"(pid {pid}, log {log})", flush=True)
    return {"window": window, "during": during, "at": told, "since": since, "run": run, "detail": detail}


def _follow_window(client: Client, w: dict, told: dict, runs: _Runs) -> dict:
    """Follow the turn in which the session heard a wake-up in a window (`_tell_window`) until it's over."""
    sid, agent, window, at = w["resume"]["session_id"], w["resume"]["agent"], told["window"], told["at"]
    log, client_name = told["detail"]["log"], window["client"]
    awake = agents.keep_awake(window["pid"])
    try:
        while (stands := turns.turn(sid, window["pid"], at, told["during"])) not in ("over", "closed"):
            if stands == "coming" and time.time() - at > WINDOW_BEGINS:
                break
            told["run"]["asks_you"] = stands == "asks"
            time.sleep(WINDOW_POLL)
    finally:
        _stop(awake)
    report = lambda status, **detail: _report_told(client, w, {"status": status, **told["detail"], **detail}, ("started",))
    act = agents.activity(agent, sid, told["since"], 3000) or {}
    output = act.get("said") or ""
    with open(log, "a") as fh:
        fh.write(f"\nHow the turn ended ({stands}):\n\n{output}\n")
    if act.get("error") and (limited := _limited(runs, agent, output)):
        report("waiting", reason=limited["reason"], limited_until=limited["until"], output_tail=output[-1500:])
        return {"waiting": limited["reason"]}
    error = {"closed": f"{client_name} closed the session in the middle of the turn",
             "coming": f"the session didn't start on it in {client_name}"}.get(stands) or (
             output if act.get("error") else None)
    turns.tell(sid, {"id": w["id"], "prompt": w["prompt"], "log": log, "output": output, "window": window["pid"]})
    report("failed" if error else "finished", output_tail=output[-1500:],
           **({"error": error} if error else {}), **({"waiting": act["waiting"]} if act.get("waiting") else {}))
    print(f"[resumer] {w['id']}: its turn in {client_name} {f'failed: {error}' if error else 'is over'}", flush=True)
    return {}


def _tell_run(client: Client, w: dict, wake: dict, run: dict, wait, runs: _Runs) -> dict | None:
    """Tell a run of ours that goes on in the session, in the background, another wake-up, and see it through: the
    run's end is this one's too. None if it ended, or was about to, without hearing it: the session isn't told yet."""
    if not runs.start_run():
        return {}
    try:
        if not (said := run["feed"].say(wake["prompt"] + turns.MEANWHILE)):
            return None
        wait(f"{_run_name(run)} has been told, and hears it at its next step (pid {run['pid']})",
             told={k: run[k] for k in ("id", "pid", "since", "start") if k in run})
        said.known.wait()
        if not said.heard:
            return None
        detail = {"pid": run["pid"], "log": run["log"], "with": run["id"]}
        _report_told(client, w, {"status": "started", **detail}, ("pending", "waiting"))
        with runs.mutex:
            run["ids"].append(w["id"])
        print(f"[resumer] {w['id']}: told to {_run_name(run)} (pid {run['pid']}, log {run['log']})", flush=True)
        run["feed"].ended.wait()
        how = run["feed"].done or {"status": "failed", "error": "the run broke off"}
        _report_told(client, w, detail | how, ("started",))
        return {"waiting": how["reason"]} if how["status"] == "waiting" else {}
    finally:
        with runs.mutex:
            runs.idle.add(threading.current_thread())


def _limited(runs: _Runs, agent: str, output: str) -> dict | None:
    """The usage limit a run of `agent` that ended with `output` hit, if it did: noted, so that no other run of it
    starts here until it resets."""
    if not (resets := agents.usage_limit(output)):
        return None
    until_ts = max(resets, time.time()) + LIMIT_GRACE
    until = datetime.fromtimestamp(until_ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    limited = {"reason": f"the {agent} usage limit is reached; it's resumed when the limit resets, at "
                         f"{_clock(until_ts)}", "until": until, "until_ts": until_ts}
    with runs.mutex:
        runs.limits[agent] = limited
    return limited


def _run_resume(client: Client, w: dict, command: str | None, log_dir: str, runs: _Runs) -> dict | None:
    """Resume (or start) the session in the background with the agent's command, and see the run through. Logs
    `resume.started` and then `resume.finished` / `resume.failed` against the event that triggered it, or
    `resume.waiting` on a usage limit or a Codex writer conflict. What the run did is left for the session's windows,
    to hear with the next prompt there, unless the turn could not start. The caller holds the session's lock."""
    seq, sid = w["state"]["trigger_seq"], w["resume"]["session_id"]
    cwd = w["resume"].get("cwd") or os.path.expanduser("~")
    agent = w["resume"]["agent"]
    report = lambda status, **detail: client.call("POST", f"{w['path']}/resume-events",
                                                  {"status": status, "trigger_seq": seq, **detail})
    error = (f"cwd does not exist: {cwd}" if not os.path.isdir(cwd) else
             f"no resume command for agent {agent!r}; give the resumer --agent-command {agent}=..."
             if not command else None)
    if error:
        report("failed", error=error)
        print(f"[resumer] {w['id']}: {error}", flush=True)
        return None
    log = os.path.join(log_dir, f"{w['id']}-{seq}.log")
    env = agents.RUN_ENV | os.environ | w["env"] | {turns.RUN_ENV: "1",
        "RESUME_SESSION_ID": sid, "RESUME_CWD": cwd, "RESUME_AGENT": agent,
        "RESUME_PROMPT": w["prompt"], "RESUME_ADD_DIRS": os.pathsep.join(w.get("dirs", [])),
        "RESUME_PERMISSIONS": w["resume"].get("permissions", ""),
        "RESUME_ALLOW": "\n".join(w["resume"].get("allow", []))}

    def started(run: dict):
        report("started", pid=run["pid"], log=log)
        print(f"[resumer] {w['id']}: {'starting' if w.get('new') else 'resuming'} {agent} session {sid} "
              f"(pid {run['pid']}, log {log})", flush=True)

    with _run(command, cwd, env, log, sid, {"id": w["id"], "ids": [w["id"]], "agent": agent, "may": _may(w["resume"])}, w["prompt"], w.get("fed"),
              runs, started) as run:
        code, output = run["code"], run["output"]
        tail = output[-1500:]
        waiting = None
        # Codex may acquire the writer lock between our probe and exec. Only retry a startup refusal.
        conflict = f"thread {sid} already has an active writer"
        if code and agent == "codex" and tail.rstrip().rpartition("\n")[2].startswith(
                f"Error: thread/resume: thread/resume failed: {conflict}"):
            how = {"status": "waiting", "reason": CODEX_OPEN, "live": CODEX_LIVE, "prompt": w["prompt"]}
            waiting = {"waiting": CODEX_OPEN, "live": CODEX_LIVE}
        elif code and (limited := _limited(runs, agent, output)):
            how = {"status": "waiting", "reason": limited["reason"], "limited_until": limited["until"]}
            waiting = {"waiting": limited["reason"]}
            print(f"[resumer] {w['id']}: exited {code} on the {agent} usage limit; runs again at "
                  f"{_clock(limited['until_ts'])}", flush=True)
        else:
            how = {"status": "finished" if code == 0 else "failed"}
            print(f"[resumer] {w['id']}: exited {code}", flush=True)
        how |= {"exit_code": code, "log": log, "output_tail": tail}
        run["done"] = how  # what those told to the same run report too
        if not waiting or run["missed"]:
            turns.tell(sid, {"id": w["id"], "prompt": "\n\n".join([w["prompt"], *run["heard"]]), "log": log,
                             "output": output[-3000:], "missed": run["missed"]})
        report(**how)
    return waiting


@contextlib.contextmanager
def _run(command: str, cwd: str, env: dict, log: str, sid: str | None, run: dict, prompt: str, fed: bool | None,
         runs: _Runs, started):
    """Run an agent's command in the background until it's over, giving `run` with its `code`, its `output`, and what
    it `heard` and `missed` of what it was told besides its prompt. `fed`: the command reads what the session is told
    from its standard input, so it can be told more while it runs (`feed`). `run` is listed in `runs` as session
    `sid`'s, whose lock the caller holds, until the caller has said how it went (`run["done"]`)."""
    pipes = ({"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "text": True, "errors": "replace"} if fed else
             {"stdin": subprocess.DEVNULL})
    feed = None
    with open(log, "w") as fh:
        proc = subprocess.Popen(command, shell=True, cwd=cwd, env=env, stderr=subprocess.STDOUT,
                                **({"stdout": fh} | pipes))
        awake = agents.keep_awake(proc.pid)
        if fed:
            feed = Feed(proc, fh, sid and (lambda f: turns.typed(sid, f.say)))
            feed.say(prompt)
        if sid:
            turns.started(sid, proc.pid, log, {"fed": True} if fed else None)
        run |= {"pid": proc.pid, "since": now_iso(), "log": log, "feed": feed}
        try:
            started(run)
            if sid:
                runs.running[sid] = run
            try:
                code = feed.follow() if fed else proc.wait()
            finally:
                _stop(awake)
            if fed:
                run |= {"code": code or int(feed.failed), "output": feed.output, "heard": feed.heard[1:],
                        "missed": feed.missed}
            else:
                with open(log, errors="replace") as out:
                    run |= {"code": code, "output": out.read(), "heard": [], "missed": []}
            yield run
        finally:
            if sid:
                runs.running.pop(sid, None)
            if feed:
                feed.done = run.get("done")
                feed.ended.set()


def _run_reports(runs: _Runs) -> list[dict]:
    """The runs going on here, with what each session's transcript says it's doing, for the heartbeat: the pages
    show it while the run lasts, for each thing the session was told in it."""
    out = []
    for sid, r in list(runs.running.items()):
        act = agents.activity(r["agent"], sid, r["since"]) or {}
        out += [{"id": i, "pid": r["pid"], "since": r["since"], "session_id": sid, "asks_you": r.get("asks_you", False)}
                | act for i in list(r["ids"])]
    return out


def _clock(ts: float) -> str:
    """A moment soon, in this machine's time: 16:50, or Dec 12 16:50 when it isn't today."""
    at = datetime.fromtimestamp(ts).astimezone()
    return at.strftime("%H:%M" if at.date() == datetime.now().astimezone().date() else "%b %-d %H:%M")


def _stop(proc: subprocess.Popen | None):
    """End a helper process (`agents.keep_awake`), if there is one."""
    if proc and proc.poll() is None:
        proc.terminate()
    if proc:
        proc.wait()


def _resume_dirs(resume: dict) -> list[str]:
    """The directories besides its cwd that a resumed session may reach: the ones recorded with --add-dir, and the
    other git worktrees of the cwd's repository, since agents work in worktrees next to the main checkout. Only
    those that exist on this machine."""
    cwd = resume.get("cwd") or ""
    dirs = list(resume.get("add_dirs") or [])
    try:
        out = subprocess.run(["git", "-C", cwd, "worktree", "list", "--porcelain"], capture_output=True, text=True,
                             timeout=10).stdout if cwd else ""
    except (OSError, subprocess.SubprocessError):
        out = ""
    dirs += [line[len("worktree "):] for line in out.splitlines() if line.startswith("worktree ")]
    here = os.path.realpath(cwd) if cwd else None
    seen, keep = {here}, []
    for d in dirs:
        real = os.path.realpath(d)
        if real not in seen and os.path.isdir(real):
            seen.add(real)
            keep.append(d)
    return keep[:20]


def _unrunnable(g: dict, cwd: str) -> str | None:
    """Why the goal's proof can't run here: its cwd is gone, or a script isn't what was agreed on."""
    if not os.path.isdir(cwd):
        return f"cwd does not exist: {cwd}"
    for s in g["proof"]["scripts"]:
        try:
            with open(os.path.join(cwd, s["path"]), "rb") as fh:
                actual = script_hash(fh.read())
        except OSError as exc:
            return f"can't read {s['path']}: {exc.strerror}"
        if actual != s["sha256"]:
            return (f"{s['path']} changed since it was agreed on (sha256 {actual[:12]}, agreed {s['sha256'][:12]}). "
                    f"Record the change with `decide goal proof {g['id']}` and agree on it again.")
    return None


def _prove_one(client: Client, g: dict, seq: int, log_dir: str):
    """Run a goal's proof and report whether it passed. Scripts must still be what was agreed on. It's claimed before
    it runs (`started`): the server refuses when the request was taken back meanwhile, and then nothing runs."""
    p = g["proof"]
    def report(status, **detail):
        while True:
            try:
                return client.request("POST", f"/api/goals/{g['id']}/proof/events",
                                      {"status": status, "request_seq": seq, **detail}, timeout=180)
            except Unreachable:  # restarting, say. The result is worth keeping: nobody else knows it.
                time.sleep(RESUME_WAIT_POLL)

    cwd = p["cwd"] or os.path.expanduser("~")
    if error := _unrunnable(g, cwd):
        report("failed", error=error)
        print(f"[resumer] {g['id']}: proof not run: {error}", flush=True)
        return
    log = os.path.join(log_dir, f"{g['id']}-proof-{seq}.log")
    # What the command saves here (screenshots of the result) is shown to the user with how it went.
    shots = os.path.join(log_dir, f"{g['id']}-proof-{seq}-visuals")
    os.makedirs(shots, exist_ok=True)
    env = os.environ | {"GOAL_ID": g["id"], "GOAL_TITLE": g["title"], "GOAL_URL": g["url"], "PROOF_HASH": p["hash"],
                        "PROOF_VISUALS": shots}
    began = time.monotonic()
    with open(log, "w") as fh:
        report("started", log=log)
        proc = subprocess.Popen(p["command"], shell=True, cwd=cwd, env=env, stdout=fh, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
        awake = agents.keep_awake(proc.pid)
        print(f"[resumer] {g['id']}: proving with `{p['command']}` (pid {proc.pid}, log {log})", flush=True)
        try:
            code = proc.wait(timeout=p["timeout"])
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)  # the whole group: the command may have started others
            proc.wait()
            code, error = None, f"timed out after {p['timeout']:g}s"
        finally:
            _stop(awake)
    with open(log, errors="replace") as fh:
        tail = fh.read()[-4000:]
    if code != 0:  # a "command not found" explains itself
        tail += (f"\n[resumer] the command ran with PATH={env.get('PATH', '')}; to change it: "
                 f"decide resumer install --path …")
    shown, skipped = _result_visuals(shots)
    if skipped:
        tail += f"\n[resumer] not shown from $PROOF_VISUALS: {'; '.join(skipped)}"
    # A judged proof that passed has a result for the user to judge.
    status = "failed" if code != 0 else "ran" if p.get("judged") else "passed"
    report(status, exit_code=code, log=log, output_tail=tail, duration_s=round(time.monotonic() - began, 1),
           **({"visuals": shown} if shown else {}), **({"error": error} if error else {}))
    print(f"[resumer] {g['id']}: proof {status} ({error or f'exit {code}'})", flush=True)


def _result_visuals(folder: str) -> tuple[list[dict], list[str]]:
    """The images and HTML pages a proof's command saved in $PROOF_VISUALS, as the API takes them, and what was
    left out and why. Captions come from the file names."""
    out, skipped, total = [], [], 0
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            continue
        if os.path.splitext(name)[1].lower() not in VISUAL_TYPES:
            skipped.append(f"{name} (not an image or HTML page)")
            continue
        size = os.path.getsize(path)
        if size > MAX_VISUAL or total + size > MAX_VISUALS:
            skipped.append(f"{name} (too large)")
            continue
        total += size
        with open(path, "rb") as fh:
            out.append({"path": name, "caption": os.path.splitext(name)[0].replace("-", " ").replace("_", " "),
                        "content_base64": base64.b64encode(fh.read()).decode()})
    return out, skipped


class _Standards:
    """The standards this machine checks: when each was last checked, what it found, and how many checks its
    condition has lasted. Kept in the state dir, so a restart neither checks everything again at once nor loses
    the count. Only a change of condition goes to the server's log; the rest goes in the heartbeat."""

    def __init__(self, path: str):
        self.path, self.mutex, self.running = path, threading.Lock(), set()
        try:
            with open(path) as fh:
                self.state: dict[str, dict] = json.load(fh)
        except (OSError, ValueError):
            self.state = {}

    def due(self, g: dict, me: str, now: float | None = None) -> bool:
        """Whether a standard (as `GET /api/goals` lists it) is to be checked here now: an agreed check that lives
        on this machine, never checked in this version, or not in the last `every`. One that's paused isn't
        checked; one that's `unchecked` is checked at once, as when its pause just ended."""
        p, s = g.get("proof") or {}, g.get("standard") or {}
        if g.get("kind") != "standard" or g["status"] != "active" or not p.get("agreed") or not p.get("every") \
                or p.get("machine") != me or g["id"] in self.running or s.get("paused"):
            return False
        last = self.state.get(g["id"])
        return not last or last["hash"] != p["hash"] or s.get("condition") == "unchecked" \
            or (now or time.time()) >= last["ts"] + p["every"]

    def record(self, gid: str, entry: dict):
        with self.mutex:
            self.state[gid] = entry
            tmp = self.path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(self.state, fh)
            os.replace(tmp, self.path)

    def reports(self) -> list[dict]:
        """The latest check of each, for the heartbeat."""
        with self.mutex:
            return [{"goal": gid, **{k: e.get(k) for k in ("hash", "condition", "at", "checks", "exit_code", "error")},
                     "output_tail": (e.get("output_tail") or "")[-2000:]} for gid, e in self.state.items()]


def _check_condition(code: int | None, error: str | None) -> str:
    """A check's exit code as a standard's condition. One that couldn't run is a breach: only a check that ran says
    the standard holds."""
    if error:
        return "breached"
    return "holding" if code == 0 else "notice" if code == NOTICE_EXIT else "breached"


def _check_one(client: Client, gid: str, standards: _Standards, log_dir: str):
    """Check a standard: run its agreed command (only while its scripts are what was agreed on), and tell the
    server when its condition changed, with how many checks the condition before lasted."""
    try:
        g = client.call("GET", f"/api/goals/{gid}")
        p = g["proof"]
        cwd = p["cwd"] or os.path.expanduser("~")
        code, tail, began = None, "", time.monotonic()
        error = _unrunnable(g, cwd)
        if not error:
            log = os.path.join(log_dir, f"{gid}-check.log")
            # What the command keeps here is there the next time it runs, on this machine only.
            keep = os.path.join(STATE_DIR, "standards", gid)
            os.makedirs(keep, exist_ok=True)
            env = os.environ | {"GOAL_ID": gid, "GOAL_TITLE": g["title"], "GOAL_URL": g["url"],
                                "PROOF_HASH": p["hash"], "PROOF_STATE": keep}
            with open(log, "w") as fh:
                proc = subprocess.Popen(p["command"], shell=True, cwd=cwd, env=env, stdout=fh,
                                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
                try:
                    code = proc.wait(timeout=p["timeout"])
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                    error = f"timed out after {p['timeout']:g}s"
            with open(log, errors="replace") as fh:
                tail = fh.read()[-4000:]
            if code in (126, 127):
                error = f"exit {code}: a command wasn't found or can't be run, with PATH={env.get('PATH', '')}"
        cond, was = _check_condition(code, error), g["standard"]["condition"]
        last = standards.state.get(gid)
        last = last if last and last["hash"] == p["hash"] else None
        at = now_iso()
        if cond == was:
            checks = (last["checks"] if last and last["condition"] == cond else 0) + 1
        else:
            lasted = last["checks"] if last and last["condition"] == was else 0
            client.call("POST", f"/api/goals/{gid}/standard/condition", {
                "hash": p["hash"], "condition": cond, "checks": lasted, "exit_code": code, "output_tail": tail,
                "error": error, "checked_at": at, "duration_s": round(time.monotonic() - began, 1)})
            print(f"[resumer] {gid}: {was} -> {cond} after {lasted} check(s) "
                  f"({error or f'exit {code}'})", flush=True)
            checks = 1
        standards.record(gid, {"hash": p["hash"], "condition": cond, "at": at, "ts": time.time(), "checks": checks,
                               "exit_code": code, "error": error, "output_tail": tail[-2000:]})
    except SystemExit as exc:  # the server is down, or the proof changed under us: checked again next time
        print(f"[resumer] {gid}: check not recorded: {exc}", flush=True)
    finally:
        standards.running.discard(gid)


def _standard_prompt(g: dict) -> str:
    """What a fresh session started for a standard's change of condition is told."""
    s, p = g["standard"], g["proof"]
    told = (p["start"] or {}).get("instructions")
    # The latest check, when the resumer reported one since the change: a check that was overdue has run by now.
    data, check = (s["changed"] or {}).get("data") or {}, s["check"]
    if check and check["condition"] == s["condition"] and parse_ts(check["at"]) >= parse_ts(s["since"]):
        data = check
    broken = data.get("error")
    what = {"breached": "counts as breached because its check couldn't run" if broken else "is breached", "notice": "still holds, but its check says something should happen before "
                                                  "it's breached"}[s["condition"]]
    lines = [f"Decisions started this session because standard {g['id']}, \"{g['title']}\" ({g['url']}), {what} "
             f"(since {s['since']}). Nobody is watching this session live: the user answers through Decisions. An answer reaches a "
             f"`decide wait` at once; otherwise it reaches this session at its next step while this run goes on, or resumes it once it's over, never in a second process while it's "
             f"still working.", ""]
    if g["description"]:
        lines += ["What the standard is:", g["description"].strip(), ""]
    lines += [f"What holding means, as agreed with the user: {p['success'].strip()}",
              f"Its check: `{p['command']}` in {p['cwd'] or '~'} on {p['machine']}, every {_every_words(p['every'])}. "
              f"Exit 0: it holds; {NOTICE_EXIT}: a notice; anything else: breached."]
    if (nth := s["start"].get("attempt", 1)) > 1:
        lines += ["", f"This is session {nth} for this {s['condition'] if s['condition'] == 'notice' else 'breach'}: "
                      f"the one before is over and the standard is still {s['condition']}. Carry on from what it left: "
                      "the outcomes below, the state of the directory, and what `decide goal get` shows. Don't redo "
                      f"what's done. After {START_AGAIN_LIMIT} sessions in a row with no outcome toward the standard "
                      "achieved, no more are started" + (
                          " for it." if told else ", so achieve one for each part you finish."), ""]
    if (p["start"] or {}).get("between"):
        a, b = p["start"]["between"]
        lines += [f"The standard's sessions start only between {a} and {b}, this machine's time (it's "
                  f"{datetime.now().strftime('%H:%M')} now): the user keeps the other hours free of sessions nobody "
                  f"watches. If you're still working at {b}, stop where the next session can carry on, and say on the "
                  "goal (`decide goal comment`) or in its outcomes what's left.", ""]
    if p["start"]:
        lines.append(f"This session runs with {agents.leash(p['start'])}. That is what the user agreed to, and nobody is there "
                     f"to allow it more while it runs. {ASK_FOR_MORE} They're asked on the page of the outcome or decision you "
                     "made for this work, so make that first. If every session this standard starts will need it, ask "
                     f"for them instead: `decide goal proof {g['id']} --start-allow … --why \"…\"` (or --start-permissions). "
                     "The check and its sessions go on as agreed until the user allows it. Giving them less takes no agreement." + (
                         " Other instructions for them (--start-instructions FILE) are asked for the same way."
                         if told else ""))
    if data.get("output_tail") or data.get("error"):
        lines += ["", f"What the check said ({data.get('error') or 'exit %s' % data.get('exit_code')}):",
                  (data.get("output_tail") or "").rstrip()[-2000:]]
    if g["subgoals"]:
        lines += ["", "Outcomes toward it so far, the latest last (`decide goal get` shows what each did):",
                  *(f"- {x['goal']} [{x['status']}] {x['title']}" for x in g["subgoals"][-5:])]
    if broken:
        lines += ["", "So whether the standard itself holds isn't known. Find out why the check couldn't run and get it "
                      "running again: fix what it depends on, or if the check has to change, propose it anew with "
                      f"`decide goal proof {g['id']}` for the user to agree to. Then see whether the standard holds."]
    wrong = (f"If the standard itself is wrong (its check, or what it asks for), don't bend it: ask the user with "
             f"a decision toward {g['id']} (`decide create … --goal {g['id']}`).")
    if told:
        # The standard's own steps, which the user agreed to with the check, in place of an outcome and its proof.
        return "\n".join(lines + [
            "", "What to do:",
            f"1. Look at it: `decide goal get {g['id']}`.",
            "2. Follow this standard's own instructions, below. The user agreed to them with the check. They are in "
            "place of what Decisions otherwise asks of a session like this one: create no outcome for this incident "
            "and propose no proof, unless they say to.",
            f"3. {wrong}",
            "", "The standard's instructions:", told])
    lines += ["", "What to do:",
              f"1. Look at it: `decide goal get {g['id']}`.",
              f"2. Create an outcome for this incident: `decide goal create \"<what restores it>\" --serves {g['id']}`, "
              "and propose how it's proved with `decide goal proof` in this session, so you hear when the user "
              "agrees and how the proof went.",
              "3. Do the work. Whether you work in a git worktree is up to you: make one if the work shouldn't "
              "touch the checkout you're in.",
              f"4. {wrong}"]
    return "\n".join(lines)


def _start_one(client: Client, g: dict, log_dir: str, runs: _Runs | None = None):
    """Start a fresh agent session for a standard's change of condition, where its `start` target says. The server
    is told first, so only one session is started for each change. The session holds its lock (`turns`) while it
    runs, like a resume does: what the user answers it meanwhile is told to it (`_tell_run`), never to a second process
    beside it (`live_session` doesn't see it, being the resumer's own)."""
    runs = runs or _Runs()
    target, st = g["proof"]["start"], g["standard"]["start"]
    agent, cwd = target["agent"], target.get("cwd") or os.path.expanduser("~")
    session = str(uuid.uuid4()) if agents.takes_session_id(agent) else None
    dirs = _resume_dirs(target)
    command = agents.start_command(agent, None, dirs, target.get("permissions"), target.get("allow"))
    error = (None if command else f"no command starts a new {agent} session") or \
        (None if os.path.isdir(cwd) else f"cwd does not exist: {cwd}")
    attempt = st.get("attempt", 1)
    log = os.path.join(log_dir, f"{g['id']}-start-{st['trigger_seq']}{f'-{attempt}' if attempt > 1 else ''}.log")
    claim = {"trigger_seq": st["trigger_seq"], "attempt": attempt, "agent": agent, "cwd": cwd}
    try:
        if error:
            client.call("POST", f"/api/goals/{g['id']}/standard/start", claim | {"status": "failed", "error": error})
            print(f"[resumer] {g['id']}: no session started: {error}", flush=True)
            return
        client.call("POST", f"/api/goals/{g['id']}/standard/start",
                    claim | {"status": "started", "log": log} | ({"session_id": session} if session else {}))
    except SystemExit as exc:  # another resumer got there first, or it's no longer due
        print(f"[resumer] {g['id']}: no session started: {exc}", flush=True)
        return
    env = agents.RUN_ENV | os.environ | {turns.RUN_ENV: "1", "RESUME_SESSION_ID": session or "", "RESUME_CWD": cwd,
                                         "RESUME_AGENT": agent, "RESUME_PROMPT": _standard_prompt(g),
                                         "RESUME_ADD_DIRS": os.pathsep.join(dirs),
                                         "RESUME_PERMISSIONS": target.get("permissions", ""),
                                         "RESUME_ALLOW": "\n".join(target.get("allow", [])),
                                         **({} if session else {STARTED_AS: start_name(g["id"], claim)})}
    print(f"[resumer] {g['id']}: {g['standard']['condition']}: starting a {agent} session"
          f"{' ' + session if session else ''} in {cwd} (log {log})", flush=True)
    with runs.mutex:
        lock = runs.locks.setdefault(session, threading.Lock()) if session else threading.Lock()
    with lock:
        locked = bool(session) and turns.claim(session, g["id"], now_iso(), start=True)
        try:
            with _run(command, cwd, env, log, session if locked else None,
                      {"id": g["id"], "ids": [], "agent": agent, "start": True, "may": _may(target)}, env["RESUME_PROMPT"],
                      agents.AGENTS[agent].fed, runs, lambda run: None) as run:
                code = run["code"]
                run["done"] = {"status": "failed" if code else "finished", "exit_code": code, "log": log,
                               "output_tail": run["output"][-1500:]}
        finally:
            if locked:
                turns.release(session)
    print(f"[resumer] {g['id']}: the session started for it exited {code}", flush=True)
    _start_ended(client, g["id"], st["trigger_seq"], attempt, {"exit_code": code})


def _start_ended(client: Client, gid: str, trigger_seq: int, attempt: int, how: dict):
    """Tell the server that the session started for a standard is over, so that its page says so and, where the
    standard asks for it, another can start."""
    try:
        client.call("POST", f"/api/goals/{gid}/standard/start",
                    {"status": "ended", "trigger_seq": trigger_seq, "attempt": attempt} | how)
    except SystemExit as exc:  # the condition changed meanwhile, or the server is down: found again as lost
        print(f"[resumer] {gid}: the session's end isn't recorded: {exc}", flush=True)


def _tend_standards(client: Client, me: str, standards: _Standards, started: set, log_dir: str, start,
                    runs: _Runs | None = None):
    """Check the standards that are due here, and start the sessions due here for their changes of condition. However
    long ago that was: it's still in that condition. A check that's due or running goes first, as it may say otherwise.
    `started` has what this resumer started: the sessions it runs, or ran and reported the end of."""
    for g in client.call("GET", "/api/goals?kind=standard&status=active")["goals"]:
        if standards.due(g, me):
            standards.running.add(g["id"])
            start(_check_one, client, g["id"], standards, log_dir)
        if g["id"] in standards.running:
            continue
        st = (g["standard"] or {}).get("start") or {}
        key = (g["id"], st.get("trigger_seq"), st.get("attempt", 1))
        if st.get("machine") != me or key in started:
            continue
        # A session an earlier resumer here started, whose end it didn't live to report: over once nothing has
        # it open. One without an id can't be looked for.
        if st.get("status") == "started" and not agents.live_session(st.get("session_id"), os.getpid()):
            _start_ended(client, g["id"], st["trigger_seq"], key[2], {"lost": True})
        if st.get("status") != "due":
            continue
        # Outside the hours its sessions start in: it waits for them, and the goal's page says until when.
        if st.get("between") and (opens := start_opens(st, datetime.now())):
            until = iso(opens.astimezone())
            if (st.get("waits") or {}).get("until") != until:
                try:
                    client.call("POST", f"/api/goals/{g['id']}/standard/start",
                                {"status": "waiting", "trigger_seq": st["trigger_seq"], "attempt": key[2], "until": until})
                    print(f"[resumer] {g['id']}: the session for it starts {until}: its sessions start only between "
                          f"{' and '.join(st['between'])}", flush=True)
                except SystemExit as exc:  # no longer due, or the server is down: seen again at the next look
                    print(f"[resumer] {g['id']}: that its session waits isn't recorded: {exc}", flush=True)
            continue
        started.add(key)
        start(_start_one, client, client.call("GET", f"/api/goals/{g['id']}"), log_dir, runs)


def _ask_one(client: Client, s: dict, command: str, log_dir: str):
    """Ask a session that's done about the `decide` commands that failed in it (`s["bumps"]`): claim it (each
    session is asked once, whichever resumer gets there), then run the agent's feedback command in a fork of it. What the fork sends with
    `decide feedback send` is recorded as coming from the session itself."""
    sid = s["session_id"]
    report = lambda status, **detail: client.call("POST", "/api/feedback/asks",
                                                  {"status": status, "session_id": sid, **detail})
    cwd = s.get("cwd") or os.path.expanduser("~")
    log = os.path.join(log_dir, f"feedback-{_file_name(sid)}.log")
    try:
        report("started", agent=s["agent"], machine=s["machine"], space=s["space"], about=s["about"],
               bumps=s["bumps"], log=log)
    except SystemExit:  # asked already
        return
    if not os.path.isdir(cwd):
        report("failed", error=f"cwd does not exist: {cwd}")
        print(f"[resumer] feedback from {sid}: cwd does not exist: {cwd}", flush=True)
        return
    env = os.environ | {
        "RESUME_SESSION_ID": sid, "RESUME_CWD": cwd, "RESUME_AGENT": s["agent"], "RESUME_PROMPT": _feedback_prompt(s),
        "DECISIONS_SESSION_ID": sid, "DECISIONS_AGENT": s["agent"], "DECISIONS_SPACE": s["space"]}
    print(f"[resumer] asking {s['agent']} session {sid} for feedback, now that {', '.join(s['about'])} "
          f"{'are' if len(s['about']) > 1 else 'is'} done (log {log})", flush=True)
    with open(log, "w") as fh:
        code = subprocess.run(command, shell=True, cwd=cwd, env=env, stdout=fh, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL).returncode
    with open(log, errors="replace") as fh:
        tail = fh.read()[-1500:]
    report("finished" if code == 0 else "failed", exit_code=code, log=log, output_tail=tail)
    print(f"[resumer] feedback from {sid}: exited {code}", flush=True)


def _skip_fill(client: Client, d: dict) -> str | None:
    """Why not to resume a session to fill values in: a session still waiting on the decision is alive, and
    resuming it as well would run it twice. Long-pollers stay listed for a while after they wake up."""
    if not d["pending_attribute_requests"] and not d["pending_descriptions"]:
        return "nothing is left to fill in"
    polling = [x["actor"] for x in client.call("GET", f"/api/decisions/{d['id']}/listeners")["listeners"]
               if x["kind"] == "long-poll"]
    return f"{', '.join(polling)} is waiting on it live" if polling else None


def _skip_live(client: Client, path: str, ev: dict) -> str | None:
    """Why not to wake a session with what happened to its decision or its goal's proof, or a comment the user
    sent it: it's still alive, in a `decide wait` or `decide goal wait` for that event. That wait wakes on the same event we're
    acting on, so one that just disconnected counts too; one that heard an earlier event and ended its turn
    doesn't, however recently, and nor does one the event was kept from (`decide resolve --silence poll:…`)."""
    silenced = (ev.get("data") or {}).get("silenced") or ()
    polling = [x["actor"] for x in client.call("GET", f"{path}/listeners")["listeners"]
               if x["kind"] == "long-poll" and (x["connected"] or x["idle"] < LIVE_WAIT_GRACE)
               and event_matches(x["events"], ev["type"]) and f"poll:{x['actor']}" not in silenced]
    return f"{', '.join(polling)} is waiting on it live" if polling else None


def _update(client: Client, server_build: str | None = None) -> str | None:
    """Make this machine's `decide` and skill the server's: rerun the server's installer when it serves other code
    than what's installed here. The resumer is left to restart itself (`_SelfUpdate`). Returns the build installed,
    or None when this machine already had it."""
    from . import dist
    server_build = server_build or client.call("GET", "/api/config")["build"]
    mine = dist.fingerprint()
    if mine == server_build:
        return None
    if dist.installed_build() != mine:
        sys.exit(f"error: {client.url} serves build {server_build} and this decide is {mine}, but it wasn't installed "
                 f"from a server (it runs from a checkout): update it where it came from, or switch to the server's "
                 f"with `curl -fsSL {client.url}/install.sh | sh`")
    has_skill = any(os.path.lexists(os.path.join(os.path.expanduser(d), "SKILL.md"))
                    for d in _skill_dirs(argparse.Namespace(dir=None, agent=None)))
    # The token goes in the environment, never on a command line.
    done = subprocess.run(["sh", "-s", "--", "--no-resumer", *([] if has_skill else ["--no-skill"])],
                          input=client.call("GET", "/install.sh", raw=True), text=True,
                          env=os.environ | ({"DECISIONS_TOKEN": client.token} if client.token else {}))
    if done.returncode:
        sys.exit(f"error: the installer from {client.url} failed (exit {done.returncode})")
    if dist.fingerprint() != server_build:
        sys.exit(f"error: the installer from {client.url} ran, but this decide is still {dist.fingerprint()}, "
                 f"not {server_build}: is it installed somewhere the installer doesn't reach?")
    return server_build


def cmd_update(args):
    """Update this machine's decide and skill to the code its server runs. A resumer does this by itself."""
    from . import dist
    client = Client()
    server_build = client.call("GET", "/api/config")["build"]
    if args.check:
        mine = dist.fingerprint()
        print(f"{'up to date' if mine == server_build else 'out of date'}: this decide is {mine}, "
              f"{client.url} serves {server_build}")
        sys.exit(0 if mine == server_build else 1)
    if _update(client, server_build):
        print(f"updated to {server_build}, the code {client.url} runs. A running resumer restarts with it "
              f"when it has nothing in flight.")
    else:
        print(f"up to date: this decide is {server_build}, the code {client.url} runs")


class _SelfUpdate:
    """Keeps a resumer on its server's code. The server names its build in every heartbeat answer; when that's not
    what is installed here, the resumer reruns the server's installer (`_update`), and once the code on disk isn't
    the code it's running (it updated, or `decide update` or a deploy did), it restarts when nothing is in flight.
    Only for a `decide` installed from a server: a checkout is its developer's to update."""
    RETRY = 600  # seconds before trying an installer that failed again

    def __init__(self, enabled: bool = True):
        from . import dist
        self.dist = dist
        self.running = dist.fingerprint()
        self.commit = dist.commit()  # of the code this process runs, for Settings → Machines
        self.enabled = enabled and dist.installed_build() == self.running
        self.failed = (None, 0.0)  # (build, when)

    def restart_due(self, client: Client, server_build: str | None) -> bool:
        """Install the server's build if it's another one. True when the code on disk has changed under us."""
        if not self.enabled:
            return False
        if server_build and server_build != self.dist.fingerprint() and not (
                self.failed[0] == server_build and time.monotonic() - self.failed[1] < self.RETRY):
            print(f"[resumer] {client.url} runs build {server_build}; updating decide and the skill", flush=True)
            try:
                _update(client, server_build)
            except SystemExit as exc:
                self.failed = (server_build, time.monotonic())
                print(f"[resumer] {exc}; trying again in {self.RETRY // 60} min", flush=True)
        return self.dist.fingerprint() != self.running

    def restart(self):
        print(f"[resumer] restarting with build {self.dist.fingerprint()} (was {self.running})", flush=True)
        os.execv(sys.executable, [sys.executable, "-m", "decisions", *sys.argv[1:]])


def cmd_resumer_run(args):
    """Long-running: resume the requesting agent session whenever a decision with a resume target
    is resolved, or expires undecided (unless --no-expired), or is cancelled because a decision it depended on, asked
    by another session, went the other way, and while it's open, when the user asks it to fill
    values in (unless --no-fill). Also runs a goal's proof once it's agreed to and flagged ready (unless --no-proofs), and
    resumes a goal's steward when the user agrees to its proof, when it has passed or failed and when they comment (or
    starts it, when they appointed a new one), and a session that waited for several decisions and goals (`decide after`) once they're all settled. Pulls the event feed with a
    persisted cursor, so nothing is missed while it (or the machine) is down; heartbeats so the GUI can warn
    you when it isn't running. Keeps itself, `decide` and the skill on the server's code (unless --no-update).
    On a machine that's opted in (Settings → Machines, or --feedback), once everything a session waited on has
    happened, asks a fork of it about the `decide` commands that failed in it: which were Decisions' doing."""
    client = Client(actor=os.environ.get("DECISIONS_ACTOR") or "resumer")
    update = _SelfUpdate(not args.no_update)
    work: list[threading.Thread] = []  # resumes and proofs in flight: a restart waits for them, but not for waiting
    runs = _Runs()

    def start(target, *a):
        work.append(threading.Thread(target=target, args=a, daemon=True))
        work[-1].start()

    proving: set[int] = set()  # the requests being run, so that the feed and the heartbeat don't both start one

    def prove(gid: str, seq: int):
        """Run a goal's proof if it's still asked for: the latest request, not started, its scripts on this machine."""
        g = client.call("GET", f"/api/goals/{gid}")
        p = g["proof"] or {}
        if p.get("machine") != me or not p["busy"] or p["run"]["status"] != "requested" or p["run"]["seq"] != seq \
                or seq in proving:
            return

        def run():
            try:
                _prove_one(client, g, seq, log_dir)
            except SystemExit as exc:  # the server refused: the request was taken back, or the run was given up on
                print(f"[resumer] {gid}: proof: {exc}", flush=True)
            finally:
                proving.discard(seq)
        proving.add(seq)
        start(run)

    me = machine_name()
    os.makedirs(STATE_DIR, exist_ok=True)
    # A session that's open is woken where it's open, and a prompt typed into one of its other windows meanwhile waits.
    if error := turns.ensure_hook():
        print(f"[resumer] couldn't install the hooks in Claude Code's settings ({error}): a session open there is "
              f"resumed here instead of there, can take a turn meanwhile, and won't hear what the resume did", flush=True)
    log_dir = os.path.join(STATE_DIR, "resume-logs")
    os.makedirs(log_dir, exist_ok=True)
    standards, started = _Standards(os.path.join(STATE_DIR, "standards.json")), set()
    cursor_file = os.path.join(STATE_DIR, "resumer.cursor")
    max_age = args.max_age_days * 86400
    cfg = client.call("GET", "/api/config")
    try:
        cursor, log = _read_cursor(cursor_file)
    except (OSError, ValueError):
        cursor, log = cfg["cursor"], cfg["log"]  # first run: only new decisions
    cursor, log = _check_cursor(cursor, log, cfg)
    _save_cursor(cursor_file, cursor, log)  # so decisions resolved while we're down are caught up later
    overrides = _agent_commands(args.agent_command)
    feedback_overrides = _agent_commands(args.feedback_command, "--feedback-command")
    unaskable: set[str] = set()  # agents without a feedback command, said once
    described = args.command or "; ".join(f"{a}: {agents.resume_command(a, overrides)}"
                                          for a in dict.fromkeys([*agents.AGENTS, *overrides]))
    types = ",".join(["decision.resolved", *([] if args.no_expired else ["decision.expired"]),
                      "decision.cancelled", *([] if args.no_fill else FILL_TRIGGERS), *([] if args.no_proofs else ["proof.requested"]),
                      *PROOF_RESUME_TRIGGERS, *TOLD_EVENTS, *PERMISSION_ANSWERS, APPOINTED, "wait.done", "dependency.edited"])

    def wake_up(wake: dict):
        dirs = _resume_dirs(wake["resume"])
        command = args.command or agents.resume_command(wake["resume"]["agent"], overrides, dirs,
                                                          wake["resume"].get("permissions"), wake["resume"].get("allow"))
        start_command = wake.get("new") and (args.command or agents.start_command(
            wake["resume"]["agent"], overrides, dirs, wake["resume"].get("permissions"), wake["resume"].get("allow")))
        # With the agent's own command, a session that's open is told where it's open; yours always runs.
        agent = wake["resume"]["agent"]
        native = agent if not args.command and agent not in overrides else None
        start(_resume_when_free, client, wake | {"dirs": dirs, "codex_queue": native == "codex",
                                                 "reuse": native == "claude-code", "start_command": start_command},
              command, log_dir, runs)

    for s in client.call("GET", "/api/sessions")["sessions"]:  # those that may be woken: their windows wait for it
        if s["now"] and s["session"].get("machine") == me and s["session"].get("agent") == "claude-code":
            turns.know(s["session_id"])
    print(f"[resumer] {me}: watching {client.url} from event {cursor} for {types}; commands: {described}", flush=True)
    last_beat, restart = 0.0, False
    while True:
        work[:] = [t for t in work if t.is_alive()]
        if restart and runs.restart_now(work):
            update.restart()
        if time.monotonic() - last_beat > RESUMER_BEAT:
            try:
                beat = client.call("POST", "/api/resumer/heartbeat",
                                   {"pid": os.getpid(), "machine": me, "command": described, "build": update.running,
                                    "commit": update.commit, "runs": _run_reports(runs),
                                    "checks": standards.reports()})
                last_beat = time.monotonic()
                if (checked := _check_cursor(cursor, log, beat)) != (cursor, log):
                    cursor, log = checked
                    _save_cursor(cursor_file, cursor, log)
                restart = update.restart_due(client, beat.get("server_build"))
                if restart:
                    continue
                # What's still to be woken and isn't being: held off before a restart (its thread didn't last),
                # asked for again by hand, or news the feed didn't bring (a newer outcome while the last was
                # still being told, an event while the connection was down).
                due = client.call("GET", f"/api/resumer/due?machine={urllib.parse.quote(me)}"
                                         f"&max_age_days={args.max_age_days:g}")
                for x in due["due"]:
                    path = _subject_path(x["id"])
                    if (path, x["trigger_seq"]) in runs.queued or not _sweep_due(x, args):
                        continue
                    if x["status"] == "pending" and not x["requested"]:
                        print(f"[resumer] {x['id']}: picking up {x['trigger']} (event {x['trigger_seq']}), which "
                              f"wasn't resumed", flush=True)
                    if _wake_state(found := client.call("GET", path)).get("status") in ("pending", "waiting"):
                        wake_up(_wakeup(found))
                if not args.no_proofs:
                    # Asked for while this resumer was down, however long ago.
                    for x in due["proofs"]:
                        prove(x["id"], x["request_seq"])
                    _tend_standards(client, me, standards, started, log_dir, start, runs)
                if args.feedback or beat.get("feedback"):
                    due = client.call("GET", f"/api/feedback/due?machine={urllib.parse.quote(me)}")["sessions"]
                    for s in due:
                        # Nothing failed in it: nothing to ask about. (It can still fail something and be asked.)
                        if not (bumps := _read_bumps(s["session_id"])):
                            continue
                        if command := agents.feedback_command(s["agent"], feedback_overrides):
                            start(_ask_one, client, s | {"bumps": bumps}, command, log_dir)
                        elif s["agent"] not in unaskable:
                            unaskable.add(s["agent"])
                            print(f"[resumer] no feedback command for agent {s['agent']!r}; give the resumer "
                                  f"--feedback-command {s['agent']}=...", flush=True)
            except SystemExit as exc:  # server down: keep trying
                print(f"[resumer] {exc}", flush=True)
                time.sleep(10)
                continue
        try:
            res = client.call("GET", f"/api/events?after={cursor}&wait={min(25.0, RESUMER_BEAT):g}&types={types}",
                              timeout=60)
        except SystemExit as exc:
            print(f"[resumer] {exc}", flush=True)
            last_beat = 0.0  # say we're here as soon as the server is back: it forgets resumers when it restarts
            time.sleep(5)
            continue
        for ev in res["events"]:
            age = time.time() - datetime.fromisoformat(ev["ts"].replace("Z", "+00:00")).timestamp()
            wake = skip = None
            if ev["type"] == "proof.requested":
                prove(ev["goal_id"], ev["seq"])
            elif ev["type"] in (*PROOF_RESUME_TRIGGERS, "goal.told", APPOINTED) or (
                    ev["type"] in PERMISSION_ANSWERS and ev["goal_id"]):
                # The proof ran wherever its scripts live; the session is woken where it lives, by that
                # machine's resumer. The state is `capped` after too many failures in a row: leave it be. It's
                # `armed` again, with nothing to tell, when the proof has changed or moved on since the event.
                g = client.call("GET", f"/api/goals/{ev['goal_id']}")
                if (g["steward_state"] or {}).get("trigger"):
                    wake = _goal_wakeup(g)
                    # A new steward has nobody live to leave it to: whoever waits on the goal isn't it.
                    skip = None if wake["new"] else _skip_live(client, wake["path"], ev)
            elif ev["type"] == "wait.done":
                # Everything a session waited for is settled. A `decide wait` on the one that settled last is
                # that session hearing it live.
                w = client.call("GET", f"/api/waits/{ev['data']['wait']}")
                if w["resume_state"].get("trigger"):
                    wake = _wait_wakeup(w)
                    skip = _skip_live(client, _subject_path(ev["data"]["by"]), {"type": ev["data"]["by_event"]})
            else:
                d = client.call("GET", f"/api/decisions/{ev['decision_id']}")
                # Nothing to tell (`armed`): e.g. an edit upstream that this session made itself.
                if (d.get("resume_state") or {}).get("trigger"):
                    wake = _decision_wakeup(d)
                    skip = (_skip_fill(client, d) if ev["type"] in FILL_TRIGGERS else
                            _skip_live(client, wake["path"], ev))
            state = wake and wake["state"] or {}
            # Sessions live on one machine; leave other machines' sessions to their own resumer.
            mine = wake and wake["resume"].get("machine") == me
            # Only the latest outcome, only if nobody (e.g. you, manually) already resumed it.
            if mine and state.get("status") == "pending" and state.get("trigger_seq") == ev["seq"]:
                if age > max_age:
                    print(f"[resumer] {wake['id']}: skipping, {ev['type']} {age / 86400:.1f} days ago", flush=True)
                elif skip:
                    client.call("POST", f"{wake['path']}/resume-events",
                                {"status": "skipped", "trigger_seq": ev["seq"], "reason": skip})
                    print(f"[resumer] {wake['id']}: not resuming, {skip}", flush=True)
                else:
                    wake_up(wake)
            cursor = ev["seq"]
            _save_cursor(cursor_file, cursor, log)
        if not res["events"] and res["cursor"] > cursor:
            cursor = res["cursor"]


def _read_cursor(path: str) -> tuple[int, str | None]:
    """The resumer's saved place in the event feed: the last event it handled, and the log that event is in
    (none in a file written before logs were named)."""
    seq, *log = open(path).read().split()
    return int(seq), (log or [None])[0]


def _save_cursor(path: str, cursor: int, log: str | None):
    with open(path, "w") as fh:
        fh.write(f"{cursor} {log}" if log else str(cursor))


def _check_cursor(cursor: int, log: str | None, server: dict) -> tuple[int, str | None]:
    """The cursor to read the server's feed from, given its event log and latest event (from /api/config or a
    heartbeat). A cursor from another log (the database was reset or replaced) would skip that log's events up
    to its own number, silently: start that log from its beginning instead, and say so. What's caught up on
    is limited as always: decisions to --max-age-days, proofs to the request still waiting."""
    why = None
    if log and server.get("log") and server["log"] != log:
        why = "is a different one (a new or reset database)"
    elif cursor > server.get("cursor", cursor):
        why = f"ends at event {server['cursor']}, before it (the database was reset or replaced)"
    if why:
        print(f"[resumer] warning: saved cursor {cursor} doesn't belong to the server's event log, which {why}; "
              f"reading it from the start", flush=True)
        return 0, server.get("log")
    return cursor, log or server.get("log")


# ---------------------------------------------------------------------------- background services
# launchd (macOS) or systemd --user (Linux): start at login / boot, restart if it dies.

def _plist_path(label):
    return os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")


def _unit_name(label):
    return label.removeprefix("com.").replace(".", "-") + ".service"


def _unit_path(label):
    return os.path.expanduser(f"~/.config/systemd/user/{_unit_name(label)}")


def _service_path(label):
    return _plist_path(label) if sys.platform == "darwin" else _unit_path(label)


def _bootout(label: str):
    """Unload a launchd job and wait until it's gone: bootout returns while the job is still being
    torn down, and bootstrapping it again before then fails with "Input/output error"."""
    target = f"gui/{os.getuid()}/{label}"
    subprocess.run(["launchctl", "bootout", target], capture_output=True)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and subprocess.run(["launchctl", "print", target],
                                                         capture_output=True).returncode == 0:
        time.sleep(0.2)


def _timer_path(label):
    return _unit_path(label).removesuffix(".service") + ".timer"


def _install_service(label: str, argv: list[str], env: dict, log: str, every: int | None = None):
    """Keep `argv` running in the background. With `every`, run it every that many seconds instead."""
    import plistlib
    import shlex
    if sys.platform == "darwin":
        plist = {"Label": label, "ProgramArguments": argv, "EnvironmentVariables": env, "RunAtLoad": True,
                 "StandardOutPath": log, "StandardErrorPath": log} | (
                     {"StartInterval": every} if every else {"KeepAlive": True})
        os.makedirs(os.path.dirname(_plist_path(label)), exist_ok=True)
        _bootout(label)
        with open(_plist_path(label), "wb") as fh:
            plistlib.dump(plist, fh)
        subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", _plist_path(label)], check=True)
    elif sys.platform.startswith("linux"):
        unit = "\n".join([
            "[Unit]", f"Description=decisions ({label})", "After=network-online.target", "",
            "[Service]", f"ExecStart={shlex.join(argv)}",
            *(f"Environment={shlex.quote(f'{k}={v}')}" for k, v in env.items()),
            *(["Type=oneshot"] if every else ["Restart=always", "RestartSec=5"]),
            f"StandardOutput=append:{log}", f"StandardError=append:{log}", "",
            *([] if every else ["[Install]", "WantedBy=default.target", ""])])
        os.makedirs(os.path.dirname(_unit_path(label)), exist_ok=True)
        with open(_unit_path(label), "w") as fh:
            fh.write(unit)
        if every:
            with open(_timer_path(label), "w") as fh:
                fh.write("\n".join(["[Unit]", f"Description=decisions ({label})", "",
                                    "[Timer]", "OnActiveSec=10", f"OnUnitActiveSec={every}", "",
                                    "[Install]", "WantedBy=timers.target", ""]))
        started = os.path.basename(_timer_path(label)) if every else _unit_name(label)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", started], check=True)
        subprocess.run(["systemctl", "--user", "restart", started], check=True)
        print("note: to keep it running while you're logged out: sudo loginctl enable-linger $USER")
    else:
        sys.exit(f"error: don't know how to install a background service on {sys.platform}; "
                 f"run `{shlex.join(argv)}` yourself")
    print(f"installed {_service_path(label)}; logs: {log}")


def _uninstall_service(label: str):
    if sys.platform == "darwin":
        _bootout(label)
    elif sys.platform.startswith("linux"):
        for unit in (os.path.basename(_timer_path(label)), _unit_name(label)):
            subprocess.run(["systemctl", "--user", "disable", "--now", unit], capture_output=True)
    for path in (_service_path(label), _timer_path(label)):
        if os.path.exists(path):
            os.remove(path)
    print(f"uninstalled {label}")


def _service_argv(label: str) -> list[str] | None:
    """The command an installed service runs. None when it isn't installed."""
    import plistlib
    import shlex
    try:
        with open(_service_path(label), "rb") as fh:
            if sys.platform == "darwin":
                return plistlib.load(fh).get("ProgramArguments") or []
            return next((shlex.split(line[len("ExecStart="):]) for line in fh.read().decode().splitlines()
                         if line.startswith("ExecStart=")), [])
    except FileNotFoundError:
        return None


def _restart_service(label: str):
    cmd = (["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"] if sys.platform == "darwin"
           else ["systemctl", "--user", "restart", _unit_name(label)])
    done = subprocess.run(cmd, capture_output=True, text=True)
    if done.returncode:
        from .update import Failed
        raise Failed(f"`{' '.join(cmd)}` failed: {(done.stderr or done.stdout).strip() or done.returncode}.")


def _lasting_dir(d: str) -> str | None:
    """A PATH directory that outlives the shell it's from. fnm puts each shell's node on PATH through a
    per-shell symlink (…/fnm_multishells/<pid>_<time>/bin) that's removed later: use what the link points to
    (fnm's alias, e.g. …/fnm/aliases/default, which follows `fnm default`), or nothing if it's gone already."""
    link = os.path.dirname(d)
    if os.path.basename(os.path.dirname(link)) != "fnm_multishells":
        return d
    try:
        target = os.readlink(link)
    except OSError:
        return None
    return os.path.join(os.path.dirname(link), target, os.path.basename(d))


def _service_env(*tools: str | None, path: str = "") -> dict:
    """PATH for the service, plus explicitly set DECISIONS_* env (the client config file covers the rest). The
    PATH has the tools' directories, then `path`'s absolute ones, then the system's."""
    dirs = [os.path.dirname(t) for t in tools if t]
    dirs += [d for d in map(_lasting_dir, path.split(os.pathsep)) if d and os.path.isabs(d)]
    dirs += ["/usr/local/bin", "/opt/homebrew/bin", "/usr/bin", "/bin"]
    env = {"PATH": ":".join(dict.fromkeys(dirs))}
    for k in ("DECISIONS_URL", "DECISIONS_TOKEN", "DECISIONS_MACHINE", "DECISIONS_CONFIG", "DECISIONS_CLIENT_CONFIG"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def _which_decide() -> str:
    import shutil
    decide = shutil.which("decide")
    if not decide:
        sys.exit("error: `decide` is not on PATH (install it first, e.g. `uv tool install --editable .`)")
    return decide


def cmd_resumer_install(args):
    import shutil
    decide = _which_decide()
    found = {a.name: shutil.which(a.binary) for a in agents.AGENTS.values()}
    if not args.command and not any(found.values()) and not args.agent_command:
        print(f"warning: no known agent ({', '.join(a.binary for a in agents.AGENTS.values())}) found on PATH; "
              "resuming will fail until one is installed (or pass --agent-command)", file=sys.stderr)
    Client().call("GET", "/api/config")  # fail now, not in the background, if the server is unreachable
    os.makedirs(STATE_DIR, exist_ok=True)
    argv = [decide, "resumer", "run", *(["--command", args.command] if args.command else []),
            *(["--no-expired"] if args.no_expired else []), *(["--no-fill"] if args.no_fill else []),
            *(["--no-proofs"] if args.no_proofs else []), *(["--no-update"] if args.no_update else []),
            *(["--feedback"] if args.feedback else [])]
    for item in args.agent_command or []:
        argv += ["--agent-command", item]
    for item in args.feedback_command or []:
        argv += ["--feedback-command", item]
    # Proofs run with the resumer's PATH: the one it's installed from, so a proof finds what it finds there.
    env = _service_env(decide, *found.values(), path=os.environ.get("PATH", "") if args.path is None else args.path)
    _install_service(RESUMER_SERVICE, argv, env, os.path.join(STATE_DIR, "resumer.log"))
    print(f"PATH for resumes and proofs: {env['PATH']}")


def cmd_resumer_uninstall(args):
    _uninstall_service(RESUMER_SERVICE)
    if error := turns.remove_hook():
        print(f"warning: couldn't remove the hooks from Claude Code's settings: {error}", file=sys.stderr)


def cmd_hook_wake(args):
    sys.exit(turns.run_wake_hook())


def cmd_hook_prompt(args):
    turns.run_hook(Client().url)


def cmd_resumer_status(args):
    me = machine_name()
    st = Client().call("GET", f"/api/resumer?machine={urllib.parse.quote(me)}")
    # The server only remembers heartbeats since it started; a running resumer's next one comes within a minute
    # (sooner when it notices the server is back). Until then, it's unknown, not down.
    reconnecting = not st["online"] and not st["last_seen"] and st["server_uptime"] < RESUMER_GRACE
    if st["online"]:
        print(f"online on this machine ({me}): pid {st['pid']}, last seen {st['last_seen']}")
    elif reconnecting:
        print(f"not reconnected yet on this machine ({me}): the server restarted {st['server_uptime']}s ago, and a "
              f"running resumer checks in within a minute of that. Run this again in "
              f"{RESUMER_GRACE - st['server_uptime']}s; until then, it isn't known to be down.")
    elif st["last_seen"]:
        print(f"OFFLINE on this machine ({me}): last seen {st['last_seen']} ({_until(st['last_seen'])})")
    else:
        print(f"OFFLINE on this machine ({me}): not seen since the server started {_until(st['server_started'])}")
    for r in st["resumers"]:
        if r["machine"] != me:
            print(f"  other machine {r['machine']}: {'online' if r['online'] else 'offline'}, last seen {r['last_seen']}")
    path = _service_path(RESUMER_SERVICE)
    print(f"service: {'installed' if os.path.exists(path) else 'not installed'} ({path})")
    sys.exit(0 if st["online"] else 2 if reconnecting else 1)


def cmd_server_install(args):
    """Run the server as a background service on this machine. With --host 0.0.0.0, it's reachable
    from other machines, and a token is generated if the config doesn't have one."""
    from .config import is_loopback
    decide = _which_decide()
    if args.auto_update:
        _refuse_checkout()
    path = os.path.expanduser(args.config or os.environ.get("DECISIONS_CONFIG") or "~/.config/decisions/config.toml")
    cfg = load_config(path if os.path.exists(path) else None, {"host": args.host, "port": args.port, "db": args.db,
                                                               "follow": args.follow, "upstream": args.upstream})
    if not os.path.exists(path):
        token = cfg.token or (secrets.token_urlsafe(24) if not is_loopback(cfg.host) else "")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(f"# written by `decide server install`\nhost = {json.dumps(cfg.host)}\nport = {cfg.port}\n"
                     f"db = {json.dumps(cfg.db)}\ntoken = {json.dumps(token)}\n"
                     f"base_url = {json.dumps(args.base_url or '')}\n"
                     + "".join(f"{key} = {json.dumps(value)}\n" for key, value in
                               (("follow", args.follow), ("upstream", args.upstream)) if value))
        cfg.token, cfg.base_url = token, args.base_url or ""
        print(f"wrote {path}")
    elif args.host or args.port or args.db or args.base_url or args.follow or args.upstream:
        sys.exit(f"error: {path} exists; edit host/port/db/base_url/follow/upstream there instead of passing flags")
    if not is_loopback(cfg.host) and not cfg.token:
        sys.exit(f"error: {path} has host = {cfg.host!r} but no token; add `token = \"...\"` "
                 f"(e.g. {secrets.token_urlsafe(24)})")
    os.makedirs(STATE_DIR, exist_ok=True)
    _install_service(SERVER_SERVICE, [decide, "serve", "--config", path], _service_env(decide),
                     os.path.join(STATE_DIR, "server.log"))
    if args.wait:
        from . import dist, update
        if not update.comes_up(update.local_url(cfg), dist.fingerprint(), args.wait):
            sys.exit(f"error: the service is installed, but the server doesn't answer at {update.local_url(cfg)} "
                     f"with this code after {args.wait:g} s. Its log says why (e.g. the port is taken): "
                     f"{os.path.join(STATE_DIR, 'server.log')}")
    if args.auto_update:
        _install_updater(decide, cfg, ["--config", path], args.every)
    url = cfg.public_url
    print(f"\nGUI: {url}" + (f"/#token={cfg.token}  (this link holds the admin token)" if cfg.token else ""))
    if not is_loopback(cfg.host):
        print("set up another machine: in the GUI, Settings → Machines → Connect a machine. It creates a token for "
              "one space and the command that installs decide, the skill and the resumer with it.")


def cmd_server_uninstall(args):
    if os.path.exists(_service_path(UPDATE_SERVICE)):
        _uninstall_service(UPDATE_SERVICE)
    _uninstall_service(SERVER_SERVICE)


def _refuse_checkout():
    from . import update
    if root := update.checkout():
        sys.exit(f"error: this decide runs from a checkout ({root}), which is its developer's to update: pull "
                 "there and restart the server. `decide server update` is for a decide installed from upstream, "
                 "e.g. `uv tool install git+https://github.com/ArvidSU/decide`.")


def _install_updater(decide: str, cfg, flags: list[str], every: int):
    """The background job that runs `decide server update` every `every` seconds."""
    import shutil
    _install_service(UPDATE_SERVICE, [decide, "server", "update", *flags],
                     _service_env(decide, *(shutil.which(tool) for tool in ("uv", "pipx", "git"))),
                     os.path.join(STATE_DIR, "server-update.log"), every=every)
    print(f"every {every} s, this machine updates its server to "
          f"{'the newest release' if cfg.follow == 'tags' else 'the head of main'} of {cfg.upstream}")


def cmd_server_update(args):
    """Upgrade this machine's server to upstream's code, keeping its data (decisions/update.py)."""
    from . import update
    if args.uninstall:
        return _uninstall_service(UPDATE_SERVICE)
    service = _service_argv(SERVER_SERVICE)
    path = args.config or (service[service.index("--config") + 1] if service and "--config" in service[:-1]
                           else os.environ.get("DECISIONS_CONFIG") or "~/.config/decisions/config.toml")
    path = os.path.expanduser(path)
    cfg = load_config(path if os.path.exists(path) else None, {"follow": args.follow, "upstream": args.upstream})
    if cfg.follow not in update.FOLLOW:
        sys.exit(f"error: follow = {cfg.follow!r}; it's one of: {', '.join(update.FOLLOW)}")
    if args.check:
        try:
            state, detail, _ = update.look(cfg)
        except update.Failed as exc:
            sys.exit(f"error: can't look at {cfg.upstream}: {exc}")
        print({"behind": "update available", "current": "up to date", "waiting": "nothing to update to"}[state]
              + ": " + detail)
        sys.exit(1 if state == "behind" else 0)
    _refuse_checkout()
    if service is None:
        sys.exit(f"error: no server is installed as a service on this machine ({_service_path(SERVER_SERVICE)}): "
                 "`decide server install` first. A Docker server is upgraded by rebuilding its image.")
    if args.install:
        flags = [x for flag, value in (("--follow", args.follow), ("--upstream", args.upstream),
                                       ("--config", args.config)) if value for x in (flag, value)]
        return _install_updater(service[0], cfg, flags, args.every)
    status = update.update(cfg, lambda: _restart_service(SERVER_SERVICE), retry=args.retry)
    stamp = "" if sys.stdout.isatty() else time.strftime("%Y-%m-%dT%H:%M:%S%z ")
    print(f"{stamp}{status['state']}: {status['detail']}", flush=True)
    if status["state"] in ("stuck", "error"):
        sys.exit(1)


def cmd_ack(args):
    _print(Client().call("POST", f"/api/decisions/{args.id}/ack"))


def cmd_verify(args):
    res = Client().call("GET", "/api/events/verify")
    _print(res)
    sys.exit(0 if res["ok"] else 1)


def cmd_space_list(args):
    for sp in Client().call("GET", "/api/spaces")["spaces"]:
        days = f"{sp['effective_deadline_days']:g}d" + ("" if sp["deadline_days"] is not None else " (server default)")
        print(f"{sp['name']:<16} {sp['color']:<7} {sp['open']:>3} open / {sp['decisions']:<4} deadline {days:<22} "
              f"{sp['tokens']} token{'' if sp['tokens'] == 1 else 's'}")


def cmd_space_create(args):
    body = {"name": args.name} | ({"deadline_days": args.deadline_days} if args.deadline_days is not None else {}) \
        | ({"color": args.color} if args.color else {})
    _print(Client().call("POST", "/api/spaces", body))


def _days_or_default(value: str):
    try:
        return value if value == "default" else float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r}: give a number of days (0 = no default deadline), or `default`")


def cmd_space_set(args):
    body = {"color": args.color} if args.color else {}
    if args.deadline_days is not None:
        body["deadline_days"] = None if args.deadline_days == "default" else args.deadline_days
    if not body:
        sys.exit("error: give --deadline-days and/or --color")
    _print(Client().call("PATCH", f"/api/spaces/{args.name}", body))


def cmd_space_delete(args):
    _print(Client().call("DELETE", f"/api/spaces/{args.name}"))


def cmd_token_list(args):
    for t in Client().call("GET", "/api/tokens")["tokens"]:
        used = f"used {_until(t['last_used_at'])}" if t["last_used_at"] else "never used"
        resumer = f", resumer {'online' if t['resumer']['online'] else 'offline'}" if t["resumer"] else ""
        print(f"{t['id']}  {t['space']:<12} {t['name']:<24} {used}{resumer}"
              f"{', asks sessions for feedback' if t['feedback'] else ''}")


def _print_new_token(c: Client, t: dict):
    install = c.call("GET", "/api/config")["install_url"]
    print(f"{t['id']} for {t['name']!r} in space {t['space']}. The token is shown only now:\n  {t['token']}\n"
          f"set up the machine (installs decide, the skill and the resumer):\n"
          f"  curl -fsSL {install} | sh -s -- --token {t['token']}\n"
          f"or, where decide is installed: decide connect {c.url} --token {t['token']}")


def cmd_token_create(args):
    c = Client()
    _print_new_token(c, c.call("POST", "/api/tokens", {"name": args.name} | ({"space": args.space} if args.space else {})))


def cmd_token_roll(args):
    c = Client()
    _print_new_token(c, c.call("POST", f"/api/tokens/{args.id}/roll"))


def cmd_token_set(args):
    body = {k: v for k, v in (("name", args.name), ("space", args.space),
                              ("feedback", args.feedback and args.feedback == "on")) if v is not None}
    if not body:
        sys.exit("error: give --space, --name and/or --feedback")
    t = Client().call("PATCH", f"/api/tokens/{args.id}", body)
    print(f"{t['id']} is {t['name']!r} in space {t['space']}"
          f"{'; its sessions are asked for feedback' if t['feedback'] else ''}")


def cmd_token_revoke(args):
    _print(Client().call("DELETE", f"/api/tokens/{args.id}"))


def _resume_flags(parser, when: str, agent_help: str = ""):
    """--no-resume / --session / --agent: which agent session the resumer wakes `when`."""
    parser.add_argument("--no-resume", action="store_true",
                        help="don't record this agent session for automatic resumption")
    parser.add_argument("--session", help=f"agent session to resume {when} (default: detected, or DECISIONS_SESSION_ID)")
    parser.add_argument("--agent", help=f"which agent --session belongs to ({', '.join(agents.AGENTS)}, or any name "
                                        "the resumer has an --agent-command for)" + agent_help)
    parser.add_argument("--add-dir", action="append", metavar="DIR",
                        help="a directory besides the cwd that the resumed session may reach (repeatable). The cwd's "
                             "git worktrees are added by themselves")
    _permission_flags(parser, "", "the resumed session", "this session's own now",
                      "It runs headless unless the session is still open (then it has the permissions it has there)")


def _permission_flags(parser, prefix: str, who: str, default: str, runs: str = "It runs headless"):
    parser.add_argument(f"--{prefix}permissions", metavar="MODE",
                        help=f"what {who} may do: a permission mode (Claude Code: acceptEdits, auto, bypassPermissions, "
                             f"…) or sandbox mode (Codex: workspace-write, danger-full-access, …). {runs}, so "
                             f"what this doesn't allow is refused. Default: {default}")
    if not prefix:
        parser.add_argument("--why", metavar="TEXT",
                            help="why the work needs more than the user agreed to, when this session runs unattended (they "
                                 "appointed it a goal's steward, or a standard started it): what goes beyond that is asked of "
                                 "them with this, and the session goes on with what it has until they allow it")
    parser.add_argument(f"--{prefix}allow", action="append", metavar="RULE",
                        help=f"a tool {who} may use besides, as Claude Code's --allowedTools takes it, like "
                             f"'Bash(gh:*)' or 'mcp__linear__*' (repeatable; replaces the rules recorded, '' forgets "
                             f"them). `decide` is always allowed")


class _Parser(argparse.ArgumentParser):
    """Remembers what was wrong with the command line, for `_record_bump`."""
    usage_error = None

    def error(self, message):
        _Parser.usage_error = f"usage error: {message}"
        super().error(message)


def main(argv=None):
    """Run a command. One that fails inside an agent session is noted (`_record_bump`): those are what the
    session is asked about when it's done."""
    argv = sys.argv[1:] if argv is None else list(argv)
    try:
        _main(argv)
    except SystemExit as exc:
        # A message, or a usage error. A bare exit code is an answer (`resumer status`: offline), not a failure.
        if error := exc.code if isinstance(exc.code, str) else _Parser.usage_error:
            _record_bump(argv, error)
        raise


def _main(argv):
    from . import __version__
    p = _Parser(prog="decide", description="General-purpose decision log.")
    p.add_argument("--version", action="version", version=f"decide {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the GUI + API server")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.add_argument("--db")
    s.add_argument("--token")
    s.add_argument("--config")
    s.add_argument("--insecure", action="store_true", help="allow listening on the network without a token")
    s.set_defaults(fn=cmd_serve)

    s = sub.add_parser("migrate", help="upgrade the database to this version's schema, keeping its data "
                                       "(the server does this when it starts)")
    s.add_argument("--db")
    s.add_argument("--config")
    s.set_defaults(fn=cmd_migrate)

    s = sub.add_parser("server", help="run the server as a background service (launchd / systemd --user)")
    ssub = s.add_subparsers(dest="server_cmd", required=True)
    r = ssub.add_parser("install", help="install and start; prints how to set up other machines")
    r.add_argument("--host", help="e.g. 0.0.0.0 to accept other machines (a token is generated)")
    r.add_argument("--port", type=int)
    r.add_argument("--db")
    r.add_argument("--base-url", help="URL other machines use, if not http://<hostname>:<port>")
    r.add_argument("--config", help="config file (default ~/.config/decisions/config.toml; created if missing)")
    r.add_argument("--auto-update", action="store_true",
                   help="also keep it on upstream's code: run `decide server update` regularly")
    r.add_argument("--every", type=int, default=3600, metavar="SECONDS",
                   help="with --auto-update: how often (default 3600)")
    r.add_argument("--follow", choices=["tags", "main"],
                   help="what `decide server update` runs, written to a new config: upstream's newest release tag "
                        "(the default), or the head of its main branch")
    r.add_argument("--upstream", metavar="URL", help="the git repository it follows, written to a new config "
                                                     "(default: https://github.com/ArvidSU/decide)")
    r.add_argument("--wait", type=float, default=0, metavar="SECONDS",
                   help="wait this long for the server to answer with this code, and fail if it doesn't")
    r.set_defaults(fn=cmd_server_install)
    r = ssub.add_parser("uninstall", help="stop and remove the service, and its updater")
    r.set_defaults(fn=cmd_server_uninstall)
    r = ssub.add_parser("update", help="upgrade the server installed here to upstream's code, keeping its data: "
                                       "back the database up, upgrade a copy of the backup with the new code, and "
                                       "only then install it and restart")
    r.add_argument("--check", action="store_true", help="only say whether there's an update (exit 1 if so)")
    r.add_argument("--follow", choices=["tags", "main"],
                   help="what to run: upstream's newest release tag, or the head of its main branch "
                        "(default: `follow` in the server's config, normally tags)")
    r.add_argument("--upstream", metavar="URL", help="the git repository to follow (default: `upstream` in the "
                                                     "server's config)")
    r.add_argument("--config", help="the server's config file (default: the one its service uses)")
    r.add_argument("--retry", action="store_true", help="try now, also a version that failed before")
    r.add_argument("--install", action="store_true", help="do this regularly: install a background job "
                                                          "(launchd / systemd --user timer)")
    r.add_argument("--every", type=int, default=3600, metavar="SECONDS", help="with --install: how often (default 3600)")
    r.add_argument("--uninstall", action="store_true", help="remove that job")
    r.set_defaults(fn=cmd_server_update)

    s = sub.add_parser("connect", help="point this machine's decide (and resumer) at a server")
    s.add_argument("url", help="e.g. http://homeserver:8787")
    s.add_argument("--token")
    s.set_defaults(fn=cmd_connect)

    s = sub.add_parser("update", help="update this machine's decide and skill to the code its server runs "
                                      "(a resumer does this by itself)")
    s.add_argument("--check", action="store_true", help="only say whether it's up to date (exit 1 if not)")
    s.set_defaults(fn=cmd_update)

    s = sub.add_parser("skill", help="install the agent skill (SKILL.md) that teaches agents to use decisions")
    ksub = s.add_subparsers(dest="skill_cmd", required=True)
    r = ksub.add_parser("install", help="write <skills dir>/decisions/SKILL.md for each agent on this machine "
                                        f"and {agents.SHARED_SKILLS_DIR}")
    r.add_argument("--agent", action="append", help=f"only this agent ({', '.join(agents.AGENTS)}); repeatable")
    r.add_argument("--dir", help="install into exactly this directory instead")
    r.add_argument("--force", action="store_true", help="replace a symlinked skill")
    r.set_defaults(fn=cmd_skill_install)
    r = ksub.add_parser("show", help="print the skill, e.g. to paste into an agent's instructions")
    r.set_defaults(fn=cmd_skill_show)

    s = sub.add_parser("create", help="create a decision (flags, a full JSON body via --json FILE|-, or both: "
                                      "flags add to the body or replace what it says)")
    s.add_argument("--title")
    s.add_argument("--context")
    s.add_argument("--visual", action="append", metavar="PATH[=CAPTION]",
                   help="an image (png, jpg, gif, webp, svg) or self-contained HTML page the decision shows: a mockup, "
                        "diagram, chart or screenshot (repeatable). Shown under the context, or where the context says "
                        "![CAPTION](PATH)")
    _option_flags(s, "label")
    s.add_argument("--unit", dest="attr_unit", action=_KeyValue, metavar="KEY=UNIT",
                   help="the unit of an attribute, e.g. price=SEK (repeatable)")
    s.add_argument("--better", dest="attr_better", action=_KeyValue, values=("lower", "higher"),
                   metavar="KEY=lower|higher", help="which way an attribute is better, to highlight the best (repeatable)")
    s.add_argument("--attr-label", dest="attr_label", action=_KeyValue, metavar="KEY=LABEL",
                   help="an attribute's column heading (repeatable)")
    s.add_argument("--multi", action="store_true", help="allow selecting any number of options")
    s.add_argument("--source")
    s.add_argument("--space", help="space to create it in (default: the token's space, or DECISIONS_SPACE)")
    s.add_argument("--webhook", help="webhook URL to notify")
    s.add_argument("--require-ack", action="store_true", help="re-fire webhook until acked")
    s.add_argument("--meta", action=_KeyValue, metavar="KEY=VALUE", help="metadata key=value (repeatable)")
    _importance_flags(s, "best-before: when an answer stops being useful, and the undecided decision expires: 36h, 2d, "
                         "1w, or an ISO timestamp. Needs --due-reason. Not for urgency: that's --priority high (default: "
                         "the space's deadline_days, normally 4 days; none for high priority)")
    s.add_argument("--goal", action="append", metavar="G-N", help="a goal this decision is a step toward (repeatable)")
    s.add_argument("--issue", action="append", metavar="URL",
                   help="an issue (Linear, Jira, GitHub, …) where it's being acted on (repeatable)")
    s.add_argument("--tag", action="append", metavar="TAG",
                   help="a tag of its own, e.g. security (repeatable), to find it by with `decide list --tag`. It "
                        "has the tags of its goals too, on the map")
    s.add_argument("--depends-on", action="append", metavar="D-N[=OPT,...]",
                   help="locked until decision D-N is decided; with =OPT,... it only applies if D-N picks one "
                        "of those options, and is cancelled otherwise (repeatable)")
    s.add_argument("--json", metavar="FILE|-",
                   help="read the request body from a file, or - for stdin. It can say everything the flags do, and "
                        "what has no flag (links, min_select, max_select, idempotency_key, an option's "
                        "attribute_meta): the README's API table lists the fields. Flags given with it add to the "
                        "body's lists (options, goals, issues, tags) and replace its other fields")
    s.add_argument("--quiet", "-q", action="store_true", help="print only the decision id")
    _resume_flags(s, "when decided")
    s.add_argument("--cwd", metavar="DIR", help="directory to resume the session in (default: the current one)")
    s.set_defaults(fn=cmd_create)

    s = sub.add_parser("edit", help="change what a decision asks while it's open (title, context, options, what it "
                                    "depends on, visuals), its priority, deadline, fallback or resume target, and "
                                    "at any time, decided or not, the goals it's a step toward (--goal, "
                                    "--drop-goal) and its tags (--tag, --drop-tag). Decisions that depend on it are told what changed")
    s.add_argument("id")
    s.add_argument("--title")
    s.add_argument("--context")
    _option_flags(s, "label")
    s.add_argument("--drop-option", action="append", metavar="ID", help="remove an option (repeatable)")
    s.add_argument("--depends-on", action="append", metavar="D-N[=OPT,...]",
                   help="lock it until decision D-N is decided; with =OPT,... it only applies if D-N picks one of those "
                        "options, and is cancelled otherwise (repeatable; replaces what it said about D-N before)")
    s.add_argument("--drop-depends-on", action="append", metavar="D-N", help="stop depending on D-N (repeatable)")
    s.add_argument("--visual", action="append", metavar="PATH[=CAPTION]",
                   help="add an image or HTML page, or replace the one at the same path (repeatable)")
    s.add_argument("--drop-visual", action="append", metavar="PATH", help="remove a visual (repeatable)")
    s.add_argument("--goal", action="append", metavar="G-N",
                   help="link it to a goal it is or was a step toward, besides the ones it has (repeatable). Works on "
                        "a decided or closed decision too, for a goal created after it")
    s.add_argument("--drop-goal", action="append", metavar="G-N", help="unlink it from a goal (repeatable)")
    s.add_argument("--tag", action="append", metavar="TAG",
                   help="add a tag, besides the ones it has (repeatable). Works on a decided or closed decision too")
    s.add_argument("--drop-tag", action="append", metavar="TAG", help="remove a tag (repeatable)")
    _importance_flags(s, "new deadline: 36h, 2d, 1w from now, or an ISO timestamp. A sooner one needs --due-reason")
    s.add_argument("--cwd", metavar="DIR", help="directory to resume the session in")
    s.add_argument("--add-dir", action="append", metavar="DIR",
                   help="directories besides the cwd that the resumed session may reach (repeatable): replaces the "
                        "ones recorded. The cwd's git worktrees are added by themselves")
    s.add_argument("--no-add-dirs", action="store_true", help="forget the directories recorded with --add-dir")
    _permission_flags(s, "", "the resumed session", "what's recorded")
    s.add_argument("--no-resume", action="store_true", help="resume no session when it's decided")
    s.add_argument("--session", help="agent session to resume when decided, instead of the one recorded")
    s.add_argument("--agent", help=f"which agent --session belongs to ({', '.join(agents.AGENTS)}, or any name "
                                   "the resumer has an --agent-command for)")
    s.set_defaults(fn=cmd_edit)

    s = sub.add_parser("get", help="show a decision")
    s.add_argument("id")
    s.add_argument("--json", action="store_true")
    s.add_argument("--markdown", action="store_true", help="a markdown summary, to paste or send")
    s.add_argument("--include", metavar="FIELDS",
                   help="the markdown summary with only these parts, e.g. title,context,options. "
                        f"Parts: {', '.join(FIELDS)}")
    s.set_defaults(fn=cmd_get)

    s = sub.add_parser("issue", help="link a decision to the issue where it's being acted on (Linear, Jira, GitHub, …)")
    s.add_argument("id")
    s.add_argument("url", help="the issue's URL (with --remove: its URL or key)")
    s.add_argument("--key", help="what to call it, e.g. LIN-42 (default: read off the URL)")
    s.add_argument("--remove", action="store_true", help="unlink it instead")
    s.set_defaults(fn=cmd_issue, kind="decisions")

    s = sub.add_parser("list", help="list the open decisions, or with --status the closed ones too")
    s.add_argument("--status", default="open", choices=[*STATUSES, "all"],
                   help="only those with this status, or `all` for every decision (default: open, so closed ones "
                        "aren't listed)")
    s.add_argument("--limit", type=int, default=50, help="at most this many, the newest first (default: 50)")
    s.add_argument("--space", help="only this space")
    s.add_argument("--source", help="only those filed by this source (the tool or agent that created them)")
    s.add_argument("--tag", help="only those with this tag")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--resumes", nargs="?", const="any", metavar="AGENT",
                   help="only those with a session to resume when they're decided (of this agent, if named)")
    g.add_argument("--no-resume", action="store_true", help="only those with no session to resume")
    s.add_argument("--json", action="store_true",
                   help="the full list as JSON, each with its source, tags and resume target")
    s.set_defaults(fn=cmd_list)

    s = sub.add_parser("goal", help="goals: why decisions are made, and the larger goals each one serves")
    gsub = s.add_subparsers(dest="goal_cmd", required=True)
    r = gsub.add_parser("list", help="goals as a tree, under the goals they serve")
    r.add_argument("--status", default="active", help="active, achieved, abandoned, retired or all")
    r.add_argument("--kind", choices=["outcome", "standard"], help="only outcomes, or only standards")
    r.add_argument("--space", help="only this space")
    r.add_argument("--tag", help="only goals with this tag")
    r.set_defaults(fn=cmd_goal_list)
    r = gsub.add_parser("create", help="create a goal")
    r.add_argument("title")
    r.add_argument("--serves", action="append", metavar="G-N", help="a larger goal this one is a step toward (repeatable)")
    r.add_argument("--description")
    r.add_argument("--tag", action="append", help="e.g. business, product, tech (repeatable); its decisions share them")
    r.add_argument("--issue", action="append", metavar="URL",
                   help="an issue (Linear, Jira, GitHub, …) where it's being worked on (repeatable)")
    r.add_argument("--space", help="space to create it in (default: the token's space, or DECISIONS_SPACE)")
    r.add_argument("--kind", choices=["outcome", "standard"], default="outcome",
                   help="outcome (default): achieved once, then closed. standard: a condition to keep holding, "
                        "checked on a schedule until it's retired")
    r.add_argument("--quiet", "-q", action="store_true", help="print only the goal id")
    r.add_argument("--cwd", help="the project directory this session is resumed in as its steward (default: this one)")
    _resume_flags(r, "with what happens to the goal, as its steward")
    r.set_defaults(fn=cmd_goal_create)
    r = gsub.add_parser("steward", help="make this session the goal's steward: the one resumed with the user's comments on "
                                        "it, when they agree to its proof, and with how that went. Creating a goal, "
                                        "proposing its proof and flagging it ready do so too")
    r.add_argument("id")
    r.add_argument("--none", action="store_true", help="step down: the goal has no steward")
    r.add_argument("--cwd", help="the project directory this session is resumed in (default: this one)")
    _resume_flags(r, "with what happens to the goal")
    r.set_defaults(fn=cmd_goal_steward)
    r = gsub.add_parser("get", help="show a goal with what it serves, its subgoals and decisions")
    r.add_argument("id")
    r.add_argument("--json", action="store_true")
    r.set_defaults(fn=cmd_goal_get)
    r = gsub.add_parser("set", help="edit a goal, or mark it achieved / abandoned / retired / active")
    r.add_argument("id")
    r.add_argument("--title")
    r.add_argument("--description")
    r.add_argument("--status", choices=["active", "achieved", "abandoned", "retired"],
                   help="an outcome is achieved or abandoned; a standard is retired")
    r.add_argument("--note", help="why its status changed")
    r.add_argument("--kind", choices=["outcome", "standard"],
                   help="make it an outcome (achieved once) or a standard (kept holding). Only while it's active and has "
                        "no proof: a proof belongs to its kind (`decide goal proof G-N --remove`)")
    r.add_argument("--serves", nargs="*", metavar="G-N", help="replace the goals it serves (none: a top-level goal)")
    r.add_argument("--tags", nargs="*", help="replace its tags")
    r.set_defaults(fn=cmd_goal_set)
    r = gsub.add_parser("pause", help="ask the user to pause a standard for a limited time: it isn't checked, and "
                                      "starts no sessions, until then",
                        description="Ask for a standard to be paused until a time, for maintenance or a known cause: "
                                    "the system it checks is being moved, or a planned change breaks it until it's done. "
                                    "It takes effect only when the user agrees, on the goal's page, since a pause hides "
                                    "breaches. While paused, the check doesn't run, a missed check isn't a breach and "
                                    "no session starts; the standard says it's paused, with what its last check found, "
                                    "never that it holds. What was agreed on (the check, what it starts) stays. It ends "
                                    "by itself at --until, or earlier with `decide goal unpause`, which takes no "
                                    "agreement; the check then runs at once, and a breach it finds is a new one. Asking "
                                    "again while it's paused asks for another end. Don't pause to quiet a standard "
                                    "whose check is wrong: propose the check anew.")
    r.add_argument("id")
    r.add_argument("--until", required=True, metavar="WHEN",
                   help="when the pause ends by itself: how long from now (6h, 2d, 1w) or a time (2026-01-05T08:00, "
                        "this machine's). At most 30 days")
    r.add_argument("--reason", required=True, help="why it isn't worth checking until then: the user reads it when "
                                                   "agreeing, and it's shown while the pause lasts")
    r.set_defaults(fn=cmd_goal_pause)
    r = gsub.add_parser("unpause", help="end a standard's pause now, or take back the one you asked for. Needs no "
                                        "agreement")
    r.add_argument("id")
    r.set_defaults(fn=cmd_goal_unpause)
    r = gsub.add_parser("issue", help="link a goal to the issue where it's being worked on (Linear, Jira, GitHub, …)")
    r.add_argument("id")
    r.add_argument("url", help="the issue's URL (with --remove: its URL or key)")
    r.add_argument("--key", help="what to call it, e.g. LIN-42 (default: read off the URL)")
    r.add_argument("--remove", action="store_true", help="unlink it instead")
    r.set_defaults(fn=cmd_issue, kind="goals")
    r = gsub.add_parser("proof", help="propose (or change) how a goal is proved achieved: a command the resumer "
                                      "runs here, in this directory, by itself, once the user agreed to it and the goal is "
                                      "flagged ready (a standard's: on a schedule, once agreed to)")
    r.add_argument("id")
    r.add_argument("--command", help="shell command: exit 0 = the goal is achieved (with --judged: the result is "
                                     "ready for the user to judge). With --judged it may be left out")
    r.add_argument("--success", help="what success looks like, in words the user agrees to (markdown)")
    r.add_argument("--visual", action="append", metavar="PATH[=CAPTION]",
                   help="an image (png, jpg, gif, webp, svg) or self-contained HTML page that shows what success looks "
                        "like: a mockup, wireframe, diagram or chart. Agreed on with the rest (repeatable; given, "
                        "they replace the ones before; left out, those are read again)")
    r.add_argument("--no-visuals", action="store_true", help="drop the visuals")
    r.add_argument("--judged", action=argparse.BooleanOptionalAction, default=None,
                   help="the user gives the verdict by looking at the result, after the command (if any) passes. "
                        "The command saves screenshots of the result in $PROOF_VISUALS")
    r.add_argument("--script", action="append", metavar="PATH",
                   help="a file the command runs: shown to the user, and the proof only runs while it's unchanged "
                        "(repeatable)")
    r.add_argument("--timeout", type=float, help="seconds before the run counts as failed (default 3600)")
    r.add_argument("--every", metavar="DURATION",
                   help="a standard's: how often the resumer checks it, like 1h, 6h, 1d (default 1d, at least 1h). "
                        "The command exits 0 while it holds, 3 for a notice (it holds, but something should happen), "
                        "anything else when it's breached")
    r.add_argument("--start-on", metavar="CONDITIONS",
                   help="a standard's: the conditions that start a fresh session of this agent, in this directory, "
                        "comma-separated: breached (default), notice. Outside an agent session (over ssh on the "
                        "machine the check belongs on, say), --agent NAME says which agent to start; no session "
                        "is needed for that")
    r.add_argument("--no-start", action="store_true", help="a standard's: start no sessions; its changes only get logged. That stays when the check is "
                        "proposed again, until a --start-… flag asks for sessions")
    r.add_argument("--start-again", metavar="DURATION",
                   help="a standard's: while it stays in a condition that starts a session, start another this long "
                        "after the last one ended, like 6h (at least 10m), unless a decision or an outcome's proof "
                        f"waits for the user; at most {START_AGAIN_LIMIT} in a row that achieve no outcome. `never` "
                        "(the default): a condition that lasts gets one session")
    r.add_argument("--start-between", metavar="HH:MM-HH:MM",
                   help="a standard's: the hours its sessions start in, on this machine's clock, like 10:00-02:45 "
                        "(past midnight when the second time is the earlier one). It's checked at every hour all the "
                        "same, and a session that's due outside them starts when they open; the session is told the "
                        "hours. For hours in which sessions nobody watches shouldn't run, at night say: don't make "
                        "the check exit by the clock. Fewer hours take no agreement, more have to be agreed on "
                        "again. `any` (the default): at any hour")
    _permission_flags(r, "start-", "a session a standard starts", "what was set before, else this session's own now")
    r.add_argument("--start-instructions", metavar="FILE",
                   help="a standard's: what the sessions it starts are told to do (the text in FILE, - for stdin), in "
                        "place of the usual steps: an outcome for the incident, and its proof. For a standard whose "
                        "incidents aren't that, like many small items settled with a decision each. They are still "
                        "told about the standard, what its check said and what they may do. The user reads the text "
                        "and agrees to it with the check, and another text has to be agreed on again. Kept until "
                        "given anew")
    r.add_argument("--no-start-instructions", action="store_true",
                   help="a standard's: go back to the usual steps (which has to be agreed on again too)")
    r.add_argument("--remove", action="store_true", help="remove the proof")
    r.add_argument("--json", action="store_true")
    _resume_flags(r, "with the proof's result",
                  ". Alone, outside an agent session: the agent a standard starts sessions of")
    r.set_defaults(fn=cmd_goal_proof)
    r = gsub.add_parser("ready", help="flag a goal as achieved: its proof runs by itself, once the user agreed to it")
    r.add_argument("id")
    r.add_argument("--note", help="what was done, for the user")
    r.add_argument("--visual", action="append", metavar="PATH[=CAPTION]",
                   help="an image or HTML page of the result, for the user to look at (repeatable). For a judged proof "
                        "without a command, these are what they judge")
    r.add_argument("--no", action="store_true", help="take it back: not ready after all")
    _resume_flags(r, "with the proof's result")
    r.set_defaults(fn=cmd_goal_ready)
    r = gsub.add_parser("wait", help="block until something happens to a goal's proof, or the goal is closed")
    r.add_argument("id")
    r.add_argument("--on", default="proof.agreed,proof.passed,proof.failed,proof.removed,goal.told,goal.achieved,"
                                     "goal.abandoned,goal.retired," + ",".join(PERMISSION_ANSWERS),
                   help="comma-separated event types to wake on (default: the proof is agreed to, passes, fails or is "
                        "removed, the user comments, answers what the session asked to be allowed, or the goal is closed)")
    r.add_argument("--after", type=int, help="only events after this sequence number (default: from now)")
    r.add_argument("--timeout", type=float, default=0, help="seconds (default: no limit)")
    r.add_argument("--reconnect", type=float, default=600, metavar="SECONDS",
                   help="keep reconnecting this long when the server restarts or can't be reached (default 600)")
    r.set_defaults(fn=cmd_goal_wait)
    r = gsub.add_parser("comment", help="comment on a goal, on its page: an agent's answer to the user. Nobody is "
                                        "told (the user's comments from the GUI are what wake agents)")
    r.add_argument("id")
    r.add_argument("text")
    r.set_defaults(fn=cmd_goal_comment)

    s = sub.add_parser("map", help="goals and decisions as a graph: what serves what")
    s.add_argument("--focus", metavar="G-N|D-N", help="only what leads to it and what it leads to")
    s.add_argument("--all", action="store_true", help="include decisions that aren't linked to a goal")
    s.add_argument("--tag", action="append", help="only goals and decisions with this tag, and what they lead up to "
                                                   "(repeatable: any of them). Decisions have their goals' tags too.")
    s.add_argument("--space", help="only this space")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_map)

    s = sub.add_parser("insights", help="dead-end options, reversed decisions and abandoned goals")
    s.add_argument("--space", help="only this space")
    s.add_argument("--tag", action="append", help="only goals and decisions with this tag (repeatable: any of them)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_insights)

    s = sub.add_parser("wait", help="block until a decision is resolved, or until several decisions and goals are "
                                    "all settled (long-poll; no inbound port needed)")
    s.add_argument("id", nargs="+", metavar="ID",
                   help="a decision; or several decisions and goals (or a wait, W-3), to wait until every decision is "
                        "closed and every goal achieved or abandoned (a standard: retired)")
    s.add_argument("--on", help="comma-separated event types to wake on. One decision: default "
                                "decision.resolved,decision.cancelled,decision.expired,decision.told,dependency.edited; add "
                                "attributes.requested,options.suggested. Several: what ends the wait early, default "
                                f"{WAIT_ACT_ON}")
    s.add_argument("--after", type=int, help="only events after this cursor (from a previous wait)")
    s.add_argument("--timeout", type=float, default=0, help="seconds; 0 = wait forever")
    s.add_argument("--reconnect", type=float, default=600, metavar="SECONDS",
                   help="keep reconnecting this long when the server restarts or can't be reached (default 600)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--ack", action="store_true", help="ack the pending webhook deliveries of the decisions waited for")
    s.add_argument("--quiet", "-q", action="store_true")
    s.set_defaults(fn=cmd_wait)

    s = sub.add_parser("after", help="resume this session once, when every decision named is closed and every goal "
                                     "achieved or abandoned, with all their outcomes; their outcomes don't wake it "
                                     "one by one meanwhile")
    s.add_argument("ids", nargs="*", metavar="ID", help="decisions (D-12) and goals (G-7)")
    s.add_argument("--prompt", help="what the resumed session should do, after their outcomes "
                                    "(default: continue the task that was waiting on them)")
    s.add_argument("--quiet", "-q", action="store_true", help="print only the wait's id")
    s.add_argument("--cancel", metavar="W-N", help="call this wait off instead; it prints what it held back")
    s.add_argument("--note", help="with --cancel: why")
    _resume_flags(s, "once they're all settled")
    s.add_argument("--cwd", metavar="DIR", help="directory to resume the session in (default: the current one)")
    s.set_defaults(fn=cmd_after)

    s = sub.add_parser("listen", help="receive webhooks and run a command for each (e.g. resume an agent)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8790)
    s.add_argument("--secret", help="verify signatures (or DECISIONS_WEBHOOK_SECRET)")
    s.add_argument("--events", default="", help="comma-separated event types to act on (default: all received)")
    s.add_argument("--exec", help="shell command to run per event; decision data is in DECISION_* env vars")
    s.add_argument("--once", action="store_true", help="exit after the first successfully handled event")
    s.set_defaults(fn=cmd_listen)

    s = sub.add_parser("watch", help="wait for a decision via its own throwaway webhook; optionally run a command")
    s.add_argument("id")
    s.add_argument("--on", default="decision.resolved,decision.cancelled,decision.expired,decision.told,dependency.edited",
                   help="comma-separated event types, e.g. add attributes.requested,options.suggested")
    s.add_argument("--exec", help="shell command to run on the event; decision data is in DECISION_* env vars")
    s.add_argument("--forever", action="store_true", help="keep handling events instead of exiting after one")
    s.add_argument("--keep", action="store_true", help="leave the webhook registered on exit")
    s.add_argument("--host", help="interface to listen on (default 127.0.0.1, or all if the server is remote)")
    s.add_argument("--port", type=int, default=0, help="0 = pick a free port")
    s.add_argument("--callback-url", help="URL the server should call, if not http://host:port/")
    s.add_argument("--json", action="store_true", help="print the full payload")
    s.set_defaults(fn=cmd_watch)

    s = sub.add_parser("cancel", help="close open decisions without a choice, when the user asks you to or the "
                                      "question no longer stands (a false alarm, a duplicate). --note says why")
    s.add_argument("id", nargs="+", metavar="D-N")
    s.add_argument("--note", required=True, help="why, and at whose request: shown on the page and by `decide get`")
    s.set_defaults(fn=cmd_cancel)

    s = sub.add_parser("resume", help="resume the agent sessions behind decisions, goals or waits again, with the "
                                      "latest news each has for its session: after a resume failed or was skipped, "
                                      "or one wasn't picked up. The resumer on the session's machine runs it")
    s.add_argument("id", nargs="+", metavar="ID", help="D-N, G-N or W-N")
    s.add_argument("--note", help="why: shown in the history")
    s.set_defaults(fn=cmd_resume)

    s = sub.add_parser("reopen", help="open closed decisions again (cancelled, expired or decided), to be decided "
                                      "anew; an expired one gets a new deadline")
    s.add_argument("id", nargs="+", metavar="D-N")
    s.add_argument("--note", help="why")
    s.set_defaults(fn=cmd_reopen)

    s = sub.add_parser("comment", help="comment on a decision, on its page: an agent's answer to the user. Nobody "
                                       "is told (the user's comments from the GUI are what wake agents)")
    s.add_argument("id")
    s.add_argument("text")
    s.set_defaults(fn=cmd_comment)

    s = sub.add_parser("fill", help="change the options there are: their attributes (e.g. answering an attribute "
                                    "request), label, description, link or picture")
    s.add_argument("id")
    _option_flags(s, "id")
    s.add_argument("--json", help='instead of the flags: a file, or - for stdin, with [{"id": ..., "attributes": {...}}] '
                                  "(the default without flags)")
    s.set_defaults(fn=cmd_fill)

    s = sub.add_parser("session", help="what an agent session is doing now, and what happened to everything it "
                                       "asked: its decisions, goals, waits and resumes")
    s.add_argument("id", nargs="?", help="session id (default: the session this runs in)")
    s.add_argument("--history", type=int, default=20, metavar="N", help="show its latest N events (default 20)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_session)
    s = sub.add_parser("permissions", help="what unattended sessions ask the user to allow besides what they agreed to",
                       description="A session that runs with nobody watching (a steward the user appointed, one a standard "
                                   "started) does only what the user agreed to. When the work needs more, it asks, and the "
                                   "user answers on the goal's or decision's page. Without a command: what's asked for now.")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_permissions)
    psub = s.add_subparsers(dest="permissions_cmd")
    r = psub.add_parser("ask", help="ask the user to allow this session more",
                        description="Ask the user to allow this session more than they agreed to. They see what it has, what it "
                                    "wants and why. Nothing waits for them: the session goes on with what it has, and is "
                                    "resumed with the answer. What they allow, it keeps, wherever it's resumed. Asking again "
                                    "in the same place replaces what it asked there.")
    r.add_argument("--permissions", metavar="MODE", help="a wider mode: Claude Code's (acceptEdits, auto, …) or Codex's sandbox "
                                                         "(workspace-write, …). Ask for a rule instead when one will do")
    r.add_argument("--allow", action="append", metavar="RULE", help="a tool besides, like 'Bash(gh:*)' or 'mcp__linear__*' (repeatable; "
                                                                    "added to what it has)")
    r.add_argument("--add-dir", action="append", metavar="DIR", help="a directory besides (repeatable)")
    r.add_argument("--why", required=True, metavar="TEXT", help="why the work needs it: what the user decides by")
    r.add_argument("--on", metavar="ID", help="the goal this session tends or the decision it asked, where the user is asked "
                                              "(default: the goal, or else the latest decision)")
    r.add_argument("--session", help="the session that asks (default: this one)")
    r.add_argument("--agent", help="which agent --session belongs to")
    r.add_argument("--json", action="store_true")
    r.set_defaults(fn=cmd_permissions_ask)
    r = psub.add_parser("drop", help="take back what was asked for")
    r.add_argument("id", metavar="PA-ID")
    r.set_defaults(fn=cmd_permissions_drop)

    s = sub.add_parser("sessions", help="the agent sessions that asked something here, busy ones first")
    s.add_argument("--limit", type=int, default=50)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_sessions)

    s = sub.add_parser("listeners", help="which sessions (and webhooks) hear which events about goals and decisions")
    s.add_argument("id", nargs="*", help="decisions (D-12) and goals (G-7); default: every active goal and open decision, "
                                         "without the webhooks that hear them all")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_listeners)

    s = sub.add_parser("feedback", help="feedback on Decisions itself: bugs, improvements and feature requests")
    fsub = s.add_subparsers(dest="feedback_cmd", required=True)
    r = fsub.add_parser("send", help="send one bug, improvement or feature request")
    r.add_argument("title", help="the point in one line")
    r.add_argument("--kind", required=True, choices=["bug", "improvement", "feature"])
    r.add_argument("--body", help="what happened, what you expected, a concrete suggestion (markdown)")
    r.add_argument("--body-file", metavar="FILE", help="read the body from a file, or - for stdin")
    r.add_argument("--space", help="space to send it in (default: the token's space, or DECISIONS_SPACE)")
    r.set_defaults(fn=cmd_feedback_send)
    r = fsub.add_parser("list", help="feedback sent so far, newest first")
    r.add_argument("--status", default="open", choices=["open", "reported", "done", "dismissed", "all"])
    r.add_argument("--space", help="only this space")
    r.add_argument("--json", action="store_true")
    r.set_defaults(fn=cmd_feedback_list)
    r = fsub.add_parser("get", help="show one piece of feedback")
    r.add_argument("id", help="F-12, or its unique id (fb-…)")
    r.add_argument("--json", action="store_true")
    r.set_defaults(fn=cmd_feedback_get)
    r = fsub.add_parser("set", help="mark feedback reported upstream, done or dismissed, or open again")
    r.add_argument("id", help="F-12, or its unique id (fb-…)")
    r.add_argument("--status", required=True, choices=["open", "reported", "done", "dismissed"])
    r.add_argument("--note", help="what was done about it, or why not")
    r.set_defaults(fn=cmd_feedback_set)

    s = sub.add_parser("resumer", help="resume agent sessions automatically when their decisions are made")
    rsub = s.add_subparsers(dest="resumer_cmd", required=True)
    r = rsub.add_parser("run", help="run in the foreground")
    resume_help = ("shell command run in the session's cwd for every agent; gets RESUME_SESSION_ID, "
                   "RESUME_PROMPT, RESUME_CWD, RESUME_AGENT, RESUME_ADD_DIRS, RESUME_PERMISSIONS, RESUME_ALLOW, "
                   "DECISION_* (default: each agent's own resume command)")
    agent_help = "NAME=COMMAND: resume command for one agent, adding or replacing a built-in one (repeatable)"
    r.add_argument("--command", help=resume_help)
    r.add_argument("--agent-command", action="append", help=agent_help)
    expired_help = "don't resume sessions whose decision expired undecided (default: resume them, saying so)"
    fill_help = ("don't resume sessions to fill in an option the user added or an attribute they asked for "
                 "(default: resume them unless they're waiting on it live)")
    proofs_help = ("don't run goals' proofs on this machine (default: run a goal's agreed command once an "
                   "agent flags it ready, check the standards whose check lives here every interval, and start the "
                   "sessions their changes of condition call for)")
    update_help = ("don't update decide, the skill and this resumer when the server runs newer code (default: "
                   "follow the server, if decide was installed from it)")
    feedback_help = ("once everything a session waited on has happened, ask a fork of it about the decide "
                     "commands that failed in it "
                     "(default: only if this machine is opted in on the server: Settings → Machines, or "
                     "`decide token set ID --feedback on`)")
    feedback_command_help = ("NAME=COMMAND: how to ask one agent's session for feedback, adding or replacing a "
                             "built-in one; gets what a resume command gets (repeatable)")
    r.add_argument("--max-age-days", type=float, default=14, help="don't resume decisions resolved longer ago")
    r.add_argument("--no-expired", action="store_true", help=expired_help)
    r.add_argument("--no-fill", action="store_true", help=fill_help)
    r.add_argument("--no-proofs", action="store_true", help=proofs_help)
    r.add_argument("--no-update", action="store_true", help=update_help)
    r.add_argument("--feedback", action="store_true", help=feedback_help)
    r.add_argument("--feedback-command", action="append", help=feedback_command_help)
    r.set_defaults(fn=cmd_resumer_run)
    r = rsub.add_parser("install", help="install as a background service (launchd / systemd --user)")
    r.add_argument("--command", help=resume_help)
    r.add_argument("--agent-command", action="append", help=agent_help)
    r.add_argument("--no-expired", action="store_true", help=expired_help)
    r.add_argument("--no-fill", action="store_true", help=fill_help)
    r.add_argument("--no-proofs", action="store_true", help=proofs_help)
    r.add_argument("--no-update", action="store_true", help=update_help)
    r.add_argument("--feedback", action="store_true", help=feedback_help)
    r.add_argument("--feedback-command", action="append", help=feedback_command_help)
    r.add_argument("--path", help="the PATH resumed sessions and proofs run with (default: this shell's PATH, so "
                                  "a proof finds the tools you find here). decide's, the agents' and the system's "
                                  "directories are always on it")
    r.set_defaults(fn=cmd_resumer_install)
    r = rsub.add_parser("uninstall", help="remove the background service")
    r.set_defaults(fn=cmd_resumer_uninstall)
    r = rsub.add_parser("status", help="is this machine's resumer online?")
    r.set_defaults(fn=cmd_resumer_status)

    s = sub.add_parser("hook", help="Claude Code hooks the resumer installs")
    hsub = s.add_subparsers(dest="hook_cmd", required=True)
    h = hsub.add_parser("prompt", help="UserPromptSubmit: hold a prompt while the resumer runs the same session, "
                                       "and tell an open session what a resume did")
    h.set_defaults(fn=cmd_hook_prompt)
    h = hsub.add_parser("wake", help="SessionStart, UserPromptSubmit and Stop, in the background: wait for the resumer to "
                                     "wake the session where it's open")
    h.set_defaults(fn=cmd_hook_wake)

    s = sub.add_parser("ack", help="acknowledge all pending webhook deliveries for a decision")
    s.add_argument("id")
    s.set_defaults(fn=cmd_ack)

    s = sub.add_parser("verify", help="verify the integrity of the hash-chained event log")
    s.set_defaults(fn=cmd_verify)

    s = sub.add_parser("space", help="spaces: hard boundaries between contexts like work and private (admin token)")
    psub = s.add_subparsers(dest="space_cmd", required=True)
    r = psub.add_parser("list", help="spaces with their open decisions, deadline and tokens")
    r.set_defaults(fn=cmd_space_list)
    r = psub.add_parser("create", help="create a space")
    r.add_argument("name", help="lowercase letters, digits, - and _")
    r.add_argument("--deadline-days", type=float, help="default deadline for its decisions (default: the server's)")
    r.add_argument("--color", choices=SPACE_COLORS, help="its accent in the GUI (default: one no space has yet)")
    r.set_defaults(fn=cmd_space_create)
    r = psub.add_parser("set", help="change a space's default deadline or its color")
    r.add_argument("name")
    r.add_argument("--deadline-days", type=_days_or_default, help="days, or `default` for the server's deadline_days")
    r.add_argument("--color", choices=SPACE_COLORS, help="its accent in the GUI")
    r.set_defaults(fn=cmd_space_set)
    r = psub.add_parser("delete", help="delete an empty space; revokes its tokens")
    r.add_argument("name")
    r.set_defaults(fn=cmd_space_delete)

    s = sub.add_parser("token", help="machine tokens: each sees one space (admin token)")
    tsub = s.add_subparsers(dest="token_cmd", required=True)
    r = tsub.add_parser("list", help="tokens with when they were last used and their machine's resumer")
    r.set_defaults(fn=cmd_token_list)
    r = tsub.add_parser("create", help="create a token for a machine and print the command that sets it up")
    r.add_argument("name", help="which machine, e.g. laptop")
    r.add_argument("--space", help="the space it sees (needed once there are several)")
    r.set_defaults(fn=cmd_token_create)
    r = tsub.add_parser("roll", help="replace a token's secret; the old one stops working at once")
    r.add_argument("id")
    r.set_defaults(fn=cmd_token_roll)
    r = tsub.add_parser("set", help="move a token to another space (same secret, no reinstall), or rename it")
    r.add_argument("id")
    r.add_argument("--space", help="the space it sees from now on")
    r.add_argument("--name")
    r.add_argument("--feedback", choices=["on", "off"],
                   help="whether its resumer asks sessions for feedback on Decisions once they're done")
    r.set_defaults(fn=cmd_token_set)
    r = tsub.add_parser("revoke", help="delete a token")
    r.add_argument("id")
    r.set_defaults(fn=cmd_token_revoke)

    args, unknown = p.parse_known_args(argv)
    if unknown:
        # With the usage of the command it was given to, which is where its flags are.
        at = p
        for word in argv:
            subs = next((a for a in at._actions if isinstance(a, argparse._SubParsersAction)), None)
            if subs and word in subs.choices:
                at = subs.choices[word]
        at.error(f"unrecognized arguments: {' '.join(unknown)}")
    for key in ("id", "ids", "focus", "goal", "drop_goal", "depends_on", "drop_depends_on", "serves",
                "cancel"):
        if isinstance(val := getattr(args, key, None), (str, list)):
            setattr(args, key, [_from_link(v) for v in val] if isinstance(val, list) else _from_link(val))
    args.fn(args)


def _from_link(ref: str) -> str:
    """A link names what it shows (`https://…/g/G-7` → `G-7`, `…/feedback#F-3` → `F-3`), so it works wherever
    the ID does."""
    if "://" not in ref:
        return ref
    path, _, fragment = ref.partition("#")
    return fragment or path.split("?")[0].rstrip("/").rsplit("/", 1)[-1]


if __name__ == "__main__":
    main()

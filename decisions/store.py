"""SQLite storage: decisions, options, the append-only event log, and webhook deliveries.

Decisions and options are freely mutable. Every mutation appends an event to a
hash-chained log that SQLite triggers make immutable (no UPDATE / DELETE), so the
log is the provenance record of what changed, when, and by whom.
"""
from __future__ import annotations

import base64
import difflib
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .agents import AGENTS, PERMISSIONS, manual_command, more_words, takes_session_id
from .agents import leash as leash_words
from .config import Config

SCHEMA = """
-- Hard boundaries between contexts (work, private, ...). `default` always exists.
CREATE TABLE IF NOT EXISTS spaces (
  name TEXT PRIMARY KEY,
  deadline_days REAL,
  created_at TEXT NOT NULL,
  -- One of SPACE_COLORS: the accent the GUI wears for this space, to tell spaces apart.
  color TEXT NOT NULL DEFAULT 'indigo'
);

-- A machine's API token: it sees only its space. Only a hash is stored; the token is shown once.
CREATE TABLE IF NOT EXISTS tokens (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  space TEXT NOT NULL REFERENCES spaces(name),
  hash TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL,
  rolled_at TEXT,
  last_used_at TEXT,
  -- 1 = this machine's resumer asks its sessions for feedback once everything they waited on has happened.
  feedback INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS decisions (
  id TEXT PRIMARY KEY,
  num INTEGER NOT NULL UNIQUE,
  space TEXT NOT NULL REFERENCES spaces(name),
  title TEXT NOT NULL,
  context TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'open',
  min_select INTEGER NOT NULL DEFAULT 1,
  max_select INTEGER,
  attribute_defs TEXT NOT NULL DEFAULT '{}',
  links TEXT NOT NULL DEFAULT '[]',
  issues TEXT NOT NULL DEFAULT '[]',
  tags TEXT NOT NULL DEFAULT '[]',
  metadata TEXT NOT NULL DEFAULT '{}',
  resolution TEXT,
  due_at TEXT,
  idempotency_key TEXT,
  resume TEXT,
  next_option INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  resolved_at TEXT,
  -- What the decision shows, rather than says: [{path, caption, content_type, sha256, size}], their bytes in `files`.
  visuals TEXT NOT NULL DEFAULT '[]',
  -- How much it matters (PRIORITIES), which is not how soon: `high` has no deadline of its own accord, and reminds.
  priority TEXT NOT NULL DEFAULT 'normal',
  -- Why an answer after due_at is useless: due_at is a best-before. Empty = due_at only clears away the unanswered.
  due_reason TEXT NOT NULL DEFAULT '',
  -- What the requester does if nobody decides: {option: id or null, note}.
  fallback TEXT,
  -- When the user is next reminded of it, while it's open.
  remind_at TEXT,
  UNIQUE (space, idempotency_key)
);
CREATE INDEX IF NOT EXISTS decisions_by_space ON decisions(space, status);

CREATE TABLE IF NOT EXISTS options (
  decision_id TEXT NOT NULL REFERENCES decisions(id),
  id TEXT NOT NULL,
  label TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  url TEXT,
  image TEXT,
  attributes TEXT NOT NULL DEFAULT '{}',
  attribute_meta TEXT NOT NULL DEFAULT '{}',
  excluded INTEGER NOT NULL DEFAULT 0,
  exclude_reason TEXT,
  suggested_by TEXT,
  suggested_at TEXT,
  position INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (decision_id, id)
);

-- decision_id can't be decided before depends_on is settled. With when_selected (option ids), it only
-- applies if depends_on picks one of them; any other outcome cancels it. Both are in the same space.
CREATE TABLE IF NOT EXISTS dependencies (
  decision_id TEXT NOT NULL REFERENCES decisions(id),
  depends_on TEXT NOT NULL REFERENCES decisions(id),
  when_selected TEXT,
  note TEXT NOT NULL DEFAULT '',
  position INTEGER NOT NULL,
  PRIMARY KEY (decision_id, depends_on)
);
CREATE INDEX IF NOT EXISTS dependencies_by_upstream ON dependencies(depends_on);

-- Why decisions are made. A goal serves larger goals (goal_links), from a vision down to technical
-- goals, and decisions are steps toward goals (decision_goals). Everything linked is in one space.
CREATE TABLE IF NOT EXISTS goals (
  id TEXT PRIMARY KEY,
  num INTEGER NOT NULL UNIQUE,
  space TEXT NOT NULL REFERENCES spaces(name),
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',
  status_note TEXT NOT NULL DEFAULT '',
  issues TEXT NOT NULL DEFAULT '[]',
  tags TEXT NOT NULL DEFAULT '[]',
  proof TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  closed_at TEXT,
  -- outcome: achieved once, then closed. standard: a condition kept holding, checked on a schedule.
  kind TEXT NOT NULL DEFAULT 'outcome',
  -- A standard's: unchecked, holding, notice or breached. NULL for an outcome.
  condition TEXT,
  -- When a standard was last checked, as its resumer reported it: how the server knows a check is overdue.
  checked_at TEXT,
  -- The agent session that tends the goal, as a decision's `resume`: it's woken when the user agrees to the proof,
  -- with how the proof went, and with their comments. `appointed`: the user asked for a new session to be it.
  steward TEXT,
  -- A standard's pause, {now?, asked?}: `now` {until, reason, by, at, asked_by?} is the one in effect, which the user
  -- agreed to: until then it isn't checked. `asked` {until, reason, by, at} is one an agent asks for. NULL: neither.
  pause TEXT
);
CREATE INDEX IF NOT EXISTS goals_by_space ON goals(space, status);

-- The sessions that run with nobody watching, so that they may do only what the user agreed to: the steward the user
-- appointed (kind `steward`) and those a standard starts (`start`), for the goal `goal_id`. `given` {agent, machine, cwd,
-- permissions?, allow?, add_dirs?} is what that is, with what the user allowed since. It holds wherever the session is
-- recorded. An agent that names its own sessions (Codex) has a row for that name too: `started_as` is the one it had.
CREATE TABLE IF NOT EXISTS leashes (
  session_id TEXT PRIMARY KEY,
  goal_id TEXT NOT NULL REFERENCES goals(id),
  kind TEXT NOT NULL,
  given TEXT NOT NULL,
  started_as TEXT
);

-- What an agent asks the user to allow besides, until it's answered: for the session `session_id`, or for those the
-- standard `subject` starts (session_id NULL). `subject`: the decision or goal on whose page the user answers. `wants`
-- {permissions?, allow?, add_dirs?}, only what it doesn't have; for a standard {start}, all of what it would start.
CREATE TABLE IF NOT EXISTS permission_asks (
  id TEXT PRIMARY KEY,
  subject TEXT NOT NULL,
  session_id TEXT,
  wants TEXT NOT NULL,
  why TEXT NOT NULL,
  asked_by TEXT NOT NULL,
  asked_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS permission_asks_by_subject ON permission_asks(subject);

CREATE TABLE IF NOT EXISTS goal_links (
  goal_id TEXT NOT NULL REFERENCES goals(id),
  serves TEXT NOT NULL REFERENCES goals(id),
  position INTEGER NOT NULL,
  PRIMARY KEY (goal_id, serves)
);
CREATE INDEX IF NOT EXISTS goal_links_by_parent ON goal_links(serves);

CREATE TABLE IF NOT EXISTS decision_goals (
  decision_id TEXT NOT NULL REFERENCES decisions(id),
  goal_id TEXT NOT NULL REFERENCES goals(id),
  position INTEGER NOT NULL,
  PRIMARY KEY (decision_id, goal_id)
);
CREATE INDEX IF NOT EXISTS decision_goals_by_goal ON decision_goals(goal_id);

-- Each space has its own hash chain; space NULL is the server's own (webhooks across all spaces).
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  space TEXT,
  ts TEXT NOT NULL,
  decision_id TEXT,
  goal_id TEXT,
  type TEXT NOT NULL,
  actor TEXT NOT NULL,
  data TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_by_decision ON events(decision_id, seq);
CREATE INDEX IF NOT EXISTS events_by_goal ON events(goal_id, seq);
CREATE INDEX IF NOT EXISTS events_by_space ON events(space, seq);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
  BEGIN SELECT RAISE(ABORT, 'events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
  BEGIN SELECT RAISE(ABORT, 'events are immutable'); END;

-- space NULL = hears every space (only the admin token can create one).
CREATE TABLE IF NOT EXISTS subscriptions (
  id TEXT PRIMARY KEY,
  space TEXT REFERENCES spaces(name),
  decision_id TEXT,
  url TEXT NOT NULL,
  secret TEXT NOT NULL,
  events TEXT NOT NULL,
  require_ack INTEGER,
  max_attempts INTEGER,
  refire_interval REAL,
  active INTEGER NOT NULL DEFAULT 1,
  description TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
  id TEXT PRIMARY KEY,
  subscription_id TEXT NOT NULL,
  space TEXT,
  event_seq INTEGER NOT NULL,
  decision_id TEXT,
  event_type TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT NOT NULL,
  require_ack INTEGER NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  total_attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at REAL,
  last_status INTEGER,
  last_error TEXT,
  delivered_at TEXT,
  acked_at TEXT,
  acked_by TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS deliveries_due ON deliveries(next_attempt_at);
CREATE INDEX IF NOT EXISTS deliveries_by_decision ON deliveries(decision_id);

CREATE TABLE IF NOT EXISTS delivery_attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  delivery_id TEXT NOT NULL,
  ts TEXT NOT NULL,
  url TEXT NOT NULL,
  status INTEGER,
  error TEXT,
  duration_ms INTEGER
);
CREATE INDEX IF NOT EXISTS attempts_by_delivery ON delivery_attempts(delivery_id);
CREATE TRIGGER IF NOT EXISTS attempts_no_update BEFORE UPDATE ON delivery_attempts
  BEGIN SELECT RAISE(ABORT, 'delivery attempts are immutable'); END;
CREATE TRIGGER IF NOT EXISTS attempts_no_delete BEFORE DELETE ON delivery_attempts
  BEGIN SELECT RAISE(ABORT, 'delivery attempts are immutable'); END;

-- What agents tell the user about Decisions itself: bugs, improvements, feature requests.
-- `session` is the agent session it came from (as a decision's `resume`), if it came from one.
-- `id` (F-4) counts on this server; `uid` (fb-…) names it everywhere, so the code that addresses it can say so.
CREATE TABLE IF NOT EXISTS feedback (
  id TEXT PRIMARY KEY,
  num INTEGER NOT NULL UNIQUE,
  space TEXT NOT NULL REFERENCES spaces(name),
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL,
  session TEXT,
  status TEXT NOT NULL DEFAULT 'open',
  status_note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  uid TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS feedback_by_space ON feedback(space, status);
CREATE UNIQUE INDEX IF NOT EXISTS feedback_by_uid ON feedback(uid);

-- Sessions a resumer asked for feedback, once everything they waited on had happened. Each is asked once.
CREATE TABLE IF NOT EXISTS feedback_asks (
  session_id TEXT PRIMARY KEY,
  space TEXT NOT NULL REFERENCES spaces(name),
  agent TEXT NOT NULL,
  machine TEXT NOT NULL,
  about TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL,
  asked_at TEXT NOT NULL,
  finished_at TEXT,
  -- The `decide` commands that failed in the session, which it was asked about: [{ts, command, error}].
  bumps TEXT NOT NULL DEFAULT '[]'
);

-- What a proof or a decision shows, rather than says: mockups, diagrams, screenshots (images and HTML).
-- Addressed by their content, so a proof's hash names exactly what was looked at. Never changed or removed.
CREATE TABLE IF NOT EXISTS files (
  sha256 TEXT PRIMARY KEY,
  content_type TEXT NOT NULL,
  size INTEGER NOT NULL,
  content BLOB NOT NULL,
  created_at TEXT NOT NULL
);

-- A session waiting for several decisions and goals at once (`decide after`): the resumer wakes it once, when
-- every decision in `subjects` (a JSON list of ids) is closed and every goal achieved or abandoned, and tells it
-- all of their outcomes. Meanwhile their outcomes don't wake that session one by one (`Store._holding_wait`).
-- `status`: waiting -> done (`wait.done`, seq `closed_seq`) or cancelled (`wait.cancelled`).
CREATE TABLE IF NOT EXISTS waits (
  id TEXT PRIMARY KEY,
  num INTEGER NOT NULL UNIQUE,
  space TEXT NOT NULL REFERENCES spaces(name),
  subjects TEXT NOT NULL,
  resume TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'waiting',
  created_by TEXT NOT NULL,
  created_seq INTEGER NOT NULL,
  closed_seq INTEGER,
  created_at TEXT NOT NULL,
  closed_at TEXT
);
CREATE INDEX IF NOT EXISTS waits_by_status ON waits(status);
"""

# The version of SCHEMA. Each database records the version it's at in `PRAGMA user_version`.
# Changing SCHEMA means adding one to this and a migration below.
SCHEMA_VERSION = 14

# The accents a space can have. The GUI has the shades of each (app.css, `[data-accent]`).
SPACE_COLORS = ("indigo", "teal", "orange", "pink", "green", "purple", "blue", "slate")

# version -> a function taking the connection, that brings a database at the version before to it.
# `Store` runs the ones a database hasn't had, in order, in one transaction with foreign keys off, and
# rolls all of it back unless the result is exactly what SCHEMA creates. Use conn.execute (executescript
# would commit), carry the data over, and leave the rows of `events` as they are: rewriting them breaks
# the hash chain. A migration that has been committed is never edited.
MIGRATIONS: dict = {}


def _space_colors(conn):
    """2: spaces get a color. `default` keeps the indigo everything had; the others each get their own."""
    conn.execute("ALTER TABLE spaces ADD COLUMN color TEXT NOT NULL DEFAULT 'indigo'")
    colors = ("teal", "orange", "pink", "green", "purple", "blue", "slate")
    others = conn.execute("SELECT name FROM spaces WHERE name != 'default' ORDER BY created_at, name").fetchall()
    for i, (name,) in enumerate(others):
        conn.execute("UPDATE spaces SET color=? WHERE name=?", (colors[i % len(colors)], name))


MIGRATIONS[2] = _space_colors


def _feedback(conn):
    """3: agents' feedback on Decisions, the sessions asked for it, and each machine's opt-in to being asked
    (off for the machines there are)."""
    conn.execute("ALTER TABLE tokens ADD COLUMN feedback INTEGER NOT NULL DEFAULT 0")
    conn.execute("""CREATE TABLE feedback (
        id TEXT PRIMARY KEY, num INTEGER NOT NULL UNIQUE, space TEXT NOT NULL REFERENCES spaces(name),
        kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '', actor TEXT NOT NULL, session TEXT,
        status TEXT NOT NULL DEFAULT 'open', status_note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX feedback_by_space ON feedback(space, status)")
    conn.execute("""CREATE TABLE feedback_asks (
        session_id TEXT PRIMARY KEY, space TEXT NOT NULL REFERENCES spaces(name), agent TEXT NOT NULL,
        machine TEXT NOT NULL, about TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL, asked_at TEXT NOT NULL,
        finished_at TEXT)""")


MIGRATIONS[3] = _feedback


def _bumps(conn):
    """4: a session asked for feedback has the commands that failed in it. None are known for those asked before."""
    conn.execute("ALTER TABLE feedback_asks ADD COLUMN bumps TEXT NOT NULL DEFAULT '[]'")


MIGRATIONS[4] = _bumps


def _feedback_uids(conn):
    """5: feedback gets an id that's unique across servers. The feedback there is gets one each."""
    conn.execute("ALTER TABLE feedback ADD COLUMN uid TEXT NOT NULL DEFAULT ''")
    for (fid,) in conn.execute("SELECT id FROM feedback").fetchall():
        conn.execute("UPDATE feedback SET uid=? WHERE id=?", (new_feedback_uid(), fid))
    conn.execute("CREATE UNIQUE INDEX feedback_by_uid ON feedback(uid)")


MIGRATIONS[5] = _feedback_uids


def _files(conn):
    """6: proofs can show what success looks like (and the result): their files. Proofs there are have none."""
    conn.execute("""CREATE TABLE files (
        sha256 TEXT PRIMARY KEY, content_type TEXT NOT NULL, size INTEGER NOT NULL, content BLOB NOT NULL,
        created_at TEXT NOT NULL)""")


MIGRATIONS[6] = _files


def _decision_visuals(conn):
    """7: decisions can show images and HTML pages too. The decisions there are have none."""
    conn.execute("ALTER TABLE decisions ADD COLUMN visuals TEXT NOT NULL DEFAULT '[]'")


MIGRATIONS[7] = _decision_visuals


def _waits(conn):
    """8: a session can wait for several decisions and goals at once, and be resumed once they're all settled.
    There are no waits yet."""
    conn.execute("""CREATE TABLE waits (
        id TEXT PRIMARY KEY, num INTEGER NOT NULL UNIQUE, space TEXT NOT NULL REFERENCES spaces(name),
        subjects TEXT NOT NULL, resume TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'waiting',
        created_by TEXT NOT NULL, created_seq INTEGER NOT NULL, closed_seq INTEGER, created_at TEXT NOT NULL,
        closed_at TEXT)""")
    conn.execute("CREATE INDEX waits_by_status ON waits(status)")


MIGRATIONS[8] = _waits


def _priorities(conn):
    """9: how much a decision matters, why it has a deadline, and what happens without an answer are said apart.
    The decisions there are have normal priority, and deadlines nobody gave a reason for."""
    conn.execute("ALTER TABLE decisions ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'")
    conn.execute("ALTER TABLE decisions ADD COLUMN due_reason TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE decisions ADD COLUMN fallback TEXT")
    conn.execute("ALTER TABLE decisions ADD COLUMN remind_at TEXT")


MIGRATIONS[9] = _priorities


def _standards(conn):
    """10: a goal is an outcome (achieved once) or a standard (kept holding). The goals there are, are outcomes."""
    conn.execute("ALTER TABLE goals ADD COLUMN kind TEXT NOT NULL DEFAULT 'outcome'")
    conn.execute("ALTER TABLE goals ADD COLUMN condition TEXT")


MIGRATIONS[10] = _standards


def _checked_at(conn):
    """11: when a standard was last checked outlives a restart of the server. For the standards there are, that's when
    a check last changed their condition; a later one comes with the resumer's next heartbeat."""
    conn.execute("ALTER TABLE goals ADD COLUMN checked_at TEXT")
    conn.execute("UPDATE goals SET checked_at = (SELECT MAX(ts) FROM events WHERE goal_id = goals.id AND type IN "
                 "('standard.holding', 'standard.notice', 'standard.breached')) WHERE kind = 'standard'")


MIGRATIONS[11] = _checked_at


def _stewards(conn):
    """12: a goal has a steward, the session woken with what happens to it, with or without a proof. It was part of
    the proof (`resume`) before; the goals there are without one there have no steward."""
    conn.execute("ALTER TABLE goals ADD COLUMN steward TEXT")
    for gid, raw in conn.execute("SELECT id, proof FROM goals WHERE proof IS NOT NULL").fetchall():
        proof = json.loads(raw)
        steward = proof.pop("resume", None)
        conn.execute("UPDATE goals SET proof=?, steward=? WHERE id=?",
                     (canonical(proof), canonical(steward) if steward else None, gid))


MIGRATIONS[12] = _stewards


def _pauses(conn):
    """13: a standard can be paused for a limited time. The standards there are, aren't."""
    conn.execute("ALTER TABLE goals ADD COLUMN pause TEXT")


MIGRATIONS[13] = _pauses


def _leashes(conn):
    """14: what the user agreed that an unattended session may do is kept by session, and more can be asked for. The
    log says it for the stewards they appointed. A session a standard started had what the standard's sessions get;
    what that was then isn't in the log, so it's taken to be what was last agreed to. Nothing is asked for yet."""
    conn.execute("""CREATE TABLE leashes (
        session_id TEXT PRIMARY KEY, goal_id TEXT NOT NULL REFERENCES goals(id), kind TEXT NOT NULL,
        given TEXT NOT NULL, started_as TEXT)""")
    conn.execute("""CREATE TABLE permission_asks (
        id TEXT PRIMARY KEY, subject TEXT NOT NULL, session_id TEXT, wants TEXT NOT NULL, why TEXT NOT NULL,
        asked_by TEXT NOT NULL, asked_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX permission_asks_by_subject ON permission_asks(subject)")
    given = lambda t: canonical({k: t[k] for k in ("agent", "machine", "cwd", "permissions", "allow", "add_dirs") if t.get(k)})
    put = lambda *row: conn.execute("INSERT OR IGNORE INTO leashes VALUES (?,?,?,?,?)", row)
    for gid, raw in conn.execute("SELECT goal_id, data FROM events WHERE type IN ('steward.appointed', 'steward.set') "
                                 "AND json_extract(data, '$.steward.appointed') ORDER BY seq").fetchall():
        data = json.loads(raw)
        put(data["steward"]["session_id"], gid, "steward", given(data["steward"]), data.get("previous")
            if conn.execute("SELECT 1 FROM leashes WHERE session_id=?", (data.get("previous"),)).fetchone() else None)
    for gid, raw, proof in conn.execute(
            "SELECT e.goal_id, e.data, g.proof FROM events e JOIN goals g ON g.id = e.goal_id WHERE e.type='standard.started' "
            "AND json_extract(e.data, '$.session_id') IS NOT NULL ORDER BY e.seq").fetchall():
        data, proof = json.loads(raw), json.loads(proof or "{}")
        start = proof.get("start_agreed") or proof.get("start") or {}
        if start.get("agent") == data.get("agent"):
            put(data["session_id"], gid, "start", given(start | {"machine": data.get("machine") or start["machine"],
                                                                 "cwd": data.get("cwd")}), None)


MIGRATIONS[14] = _leashes

DEFAULT_WEBHOOK_EVENTS = [
    "decision.resolved",
    "decision.reopened",
    "decision.cancelled",
    "decision.expired",
    "attributes.requested",
    "options.suggested",
    "decision.told",
    "goal.told",
    "dependency.edited",
]
STATUSES = ("open", "resolved", "cancelled", "expired")
# The event that put a decision in each closed status. `expired` = nobody decided before due_at;
# `cancelled` = somebody closed it on purpose.
TERMINAL_EVENTS = {"resolved": "decision.resolved", "cancelled": "decision.cancelled", "expired": "decision.expired"}
PRIORITIES = ("normal", "high")
# A high-priority decision with no best-before reminds the user this often (seconds) until it's decided. One with a
# best-before reminds halfway there, then after most of what's left each time, until there's less than an hour.
REMIND_EVERY = 86400
REMIND_LAST = 3600
# Events that wake the requesting agent's session (via the resumer): the outcome, and while it's open,
# the user asking it to fill values in.
# A decision cancelled on purpose wakes nobody; one that a decision it depended on cancelled does (`_told_cancelled`).
RESUME_TRIGGERS = {"resolved": "decision.resolved", "expired": "decision.expired", "cancelled": "decision.cancelled"}
FILL_TRIGGERS = ("options.suggested", "attributes.requested")
# A comment on a decision or goal as a whole. `told`: sent to the agent, which hears it like any outcome: the
# resumer wakes its session, and waits and webhooks hear it. `commented`: kept on the page, and nobody is told:
# only a listener that names it exactly hears it (`*` and `decision.*` don't). Comments from before this
# distinction are all `decision.commented`, and nobody was told about them either.
TOLD_EVENTS = ("decision.told", "goal.told")
# A decision this one depends on was edited while both are open: its question, context or options changed. Logged
# on the dependent with what changed (`diff`), it wakes the dependent's session to check it still fits, the way a
# comment does, unless that session made the edit (`session`).
UPSTREAM_EDITED = "dependency.edited"
# The fields of a decision whose change is news for the decisions that depend on it.
CONTENT_FIELDS = ("title", "context", "attributes", "min_select", "max_select", "visuals")
QUIET_EVENTS = ("decision.commented", "goal.commented")
# An unattended session does only what the user agreed to, and can ask for more: `permissions.asked` {ask, session_id?,
# wants, why}, on the decision or goal where the user answers. Nothing waits for the answer: the session, or the
# standard, goes on with what it has. `allowed` gives it, `declined` {note?} doesn't, and the session asking is told of
# either. `lapsed` {because}: nobody answered before it was settled some other way.
PERMISSION_ANSWERS = ("permissions.allowed", "permissions.declined")
MAX_WHY = 500
# Why something lapsed that the session hears about with the rest: it goes on without an answer.
UNANSWERED = ("decided without an answer to it", "the decision expired")
DEADLINE_ACTOR = "deadline"
# Actor for what a decision's dependencies do to it: cancel it when it no longer applies, unlock it.
DEPENDENCY_ACTOR = "dependency"
# Events after which a decision that depends on this one may need another look.
SETTLING_EVENTS = ("decision.resolved", "decision.reopened", "decision.cancelled", "decision.expired")
GOAL_STATUSES = ("active", "achieved", "abandoned", "retired")
# An outcome is achieved once and then closed; a standard is a condition kept holding until it's retired.
GOAL_KINDS = ("outcome", "standard")
KIND_STATUSES = {"outcome": ("active", "achieved", "abandoned"), "standard": ("active", "retired")}
# The event a goal's status change is logged as.
GOAL_EVENTS = {"active": "goal.reactivated", "achieved": "goal.achieved", "abandoned": "goal.abandoned",
               "retired": "goal.retired"}
# Where a standard stands, from its latest check: `unchecked` until one ran on the version agreed on, then `holding`
# (exit 0), `notice` (exit NOTICE_EXIT: it holds, but something should happen) or `breached` (any other exit, a check
# that couldn't run, or one that's overdue: only a check that ran says it holds). Older `standard.unchecked` events
# with an `error` are checks that couldn't run, from when those weren't a breach. Only a change of condition is logged, as `standard.<condition>`, with how many checks
# the condition before it lasted. The checks in between are counted by the resumer that runs them.
CONDITIONS = ("unchecked", "holding", "notice", "breached")
# What a check can find. `unchecked` is only where no check was agreed on yet, or none has run.
CHECKED = CONDITIONS[1:]
CONDITION_EVENTS = tuple(f"standard.{c}" for c in CONDITIONS)
NOTICE_EXIT = 3
# A standard can be paused, for maintenance or a known cause: until a time the user agreed to, it isn't checked, a
# missed check isn't a breach, and no session starts for it. It never counts as holding meanwhile: it keeps the
# condition its last check found, and says that it's paused. A pause always ends, at most this long (seconds) after
# it was agreed to, and can be agreed on again. When it ends the standard is `unchecked`, so its check runs at
# once and what it finds is a change of condition: a breach then starts a session like any other.
# `standard.pause_asked`: an agent asks for one {until, reason}. `standard.paused`: one takes effect, because
# somebody else agreed {until, reason, asked_by?, was_until?}. `standard.pause_declined`: what was asked for is
# dropped (`expired`: nobody agreed before its end). `standard.unpaused`: the pause ended {until, early | expired |
# because}.
MAX_PAUSE = 30 * 86400
MAX_PAUSE_REASON = 500
PAUSE_EVENTS = ("standard.pause_asked", "standard.paused", "standard.pause_declined", "standard.unpaused")
# A standard's check runs at most this often (seconds), and once a day unless it says otherwise.
MIN_CHECK_EVERY = 3600
CHECK_EVERY = 86400
# The conditions that start a fresh agent session (the standard's `start` target), unless it says which.
START_ON = ("breached",)
# A condition that lasts gets one session, unless the `start` target says to start another (`again`: seconds after
# the last one ended, at least this many) while nothing explains the wait. Loop guard: after this many starts in a
# row for one change, with no outcome toward the standard achieved meanwhile, no more are started, until one is
# achieved, the condition changes, or what it starts is set anew (`proof.retargeted`).
MIN_START_AGAIN = 600
START_AGAIN_LIMIT = 3
# How a goal is proved achieved: a command the resumer runs on the proof's machine, once the user agreed to it and the
# agent flagged the goal ready.
# These events report on a run, and put it in that state.
# `ran`: a judged proof's command passed, and its result waits for the user's verdict (`proof.passed` / `proof.failed`).
PROOF_RUN_EVENTS = ("started", "ran", "passed", "failed")
# What takes back a request that no resumer has started yet: it was for the proof, the claim and the goal as they were.
PROOF_REQUEST_DROPS = ("proof.proposed", "proof.changed", "proof.removed", "proof.not_ready", "goal.achieved",
                       "goal.abandoned")
# The user agreeing to a proof, and then its result, wake the goal's steward, the way a resolution wakes the
# session that asked a decision.
PROOF_RESUME_TRIGGERS = ("proof.agreed", "proof.passed", "proof.failed")
# The user appointed a steward: the resumer on its machine starts a new session, told where the goal stands.
APPOINTED = "steward.appointed"
# Loop guard: after this many `proof.failed` in a row the agent isn't resumed again, until the proof passes or
# is proposed anew (`proof.proposed` / `proof.changed`), which reset the count.
PROOF_RESUME_FAILURES = 3
# A session still to be woken with the latest news: `pending` until the resumer reports, or `waiting` while it holds
# off because something else runs the session (the desktop app, a terminal, its own run for another wake-up).
WAKE_DUE = ("pending", "waiting")
# The events that settle what a wait (`decide after`) waits for: a decision closing, a goal achieved or abandoned.
WAIT_SETTLING = ("decision.resolved", "decision.cancelled", "decision.expired", "goal.achieved", "goal.abandoned",
                 "goal.retired")
# The news a wait of the same session holds back, to tell it with the rest: how a decision closed, a proof that
# passed. What asks the agent to act meanwhile (fill values in, a comment, a failed proof) still wakes it.
WAIT_HELD = ("decision.resolved", "decision.expired", "decision.cancelled", "proof.passed")
WAIT_ACTOR = "wait"
# What wakes the session that asked a decision, while it's open and once it's closed (`_resume_state`), and a goal's
# steward (`_steward_state`): what `listeners` says they hear. A standard's proof is a check, which never passes or
# fails: a breach starts a session of its own.
REQUESTER_HEARS = {True: ("decision.resolved", "decision.expired", *FILL_TRIGGERS, "decision.told", UPSTREAM_EDITED),
                   False: ("decision.resolved", "decision.told", *PERMISSION_ANSWERS)}
STEWARD_HEARS = {"outcome": (*PROOF_RESUME_TRIGGERS, "goal.told", *PERMISSION_ANSWERS),
                 "standard": ("proof.agreed", "goal.told", *PERMISSION_ANSWERS)}
# The events of a decision and of a goal, by how their types start: which of a webhook's are about which.
SUBJECT_EVENTS = {"D": ("decision.", "option", "attributes.", "dependency.", "permissions.", "resume."),
                  "G": ("goal.", "proof.", "standard.", "steward.", "permissions.", "resume.")}
# Every type of event there is, by what it's about: what a wait, a webhook or the feed can be asked for. A type is
# never taken out: the log keeps the events of old ones, and they can still be asked for.
EVENT_TYPES = tuple(f"{family}.{name}" for family, names in {
    "decision": "created updated resolved expired cancelled reopened unblocked reminded told commented",
    "option": "removed",
    "options": "added suggested updated excluded included",
    "attributes": "requested request_cancelled",
    "dependency": "changed edited",
    "goal": "created updated achieved abandoned retired reactivated told commented",
    "proof": "proposed changed retargeted removed agreed ready not_ready requested started ran passed failed",
    "standard": "unchecked holding notice breached started start_failed start_waits session_ended pause_asked paused "
                "pause_declined unpaused",
    "steward": "set updated appointed removed",
    "wait": "created done cancelled",
    "permissions": "asked allowed declined lapsed",
    "resume": "requested started queued waiting skipped finished failed manual",
    "webhook": "created updated deleted acked redelivered",
    "feedback": "sent updated asked ask_finished ask_failed",
    "space": "created updated deleted",
    "token": "created updated rolled revoked",
}.items() for name in names.split())
WAIT_STATUSES = ("waiting", "done", "cancelled")
PROOF_TIMEOUT = 3600
# A run that hasn't reported back this long (seconds) after its timeout is given up on, so it can be asked for again.
PROOF_GRACE = 300
# Seconds a run's progress from a resumer's heartbeat is shown: a few heartbeats, then it's old news.
RUN_PROGRESS_TTL = 120
FEEDBACK_KINDS = ("bug", "improvement", "feature")
# `reported`: passed on to the app's developers, and waiting on them.
FEEDBACK_STATUSES = ("open", "reported", "done", "dismissed")
# Who closes feedback that the code a server starts with says it addresses (decisions/fixed.txt).
FIXED_ACTOR = "update"
# A resumer's report on asking a session for feedback, and the event each is logged as.
FEEDBACK_ASK_EVENTS = {"started": "feedback.asked", "finished": "feedback.ask_finished",
                       "failed": "feedback.ask_failed"}
# A session is asked for feedback once everything it waited on has been quiet this long (seconds): it may still
# be acting on the last thing it heard. And only if that was within FEEDBACK_WINDOW, so a machine that opts in
# doesn't ask every session there ever was.
# What something a session left here means for it now, most pressing first: its session is `working` on it
# (resumed, not reported back), `to_wake` with news, or waking it `failed`; it `asks_you` (an open decision, a proof
# to agree to or judge); a wait is `waiting`; or it's `open` (a goal the agent works toward). A session's `state` is
# the first of these anything of it has, or `idle`.
SESSION_ACTIVITY = ("working", "to_wake", "failed", "asks_you", "waiting", "open")
FEEDBACK_QUIET = 600
FEEDBACK_WINDOW = 86400
MAX_PROOF_SCRIPT = 256 * 1024
# Visuals: what a proof shows (a mockup to agree to, a screenshot of the result). Each, and all of one set.
VISUAL_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
                ".webp": "image/webp", ".svg": "image/svg+xml", ".html": "text/html", ".htm": "text/html"}
MAX_VISUAL = 5 * 1024 * 1024
MAX_VISUALS = 20 * 1024 * 1024
GENESIS = "0" * 64
# The space a new database starts with. After that it's a space like any other.
FIRST_SPACE = "default"
SPACE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
TOKEN_PREFIX = "dk_"
# A token's last_used_at is written at most this often (seconds), not on every request.
LAST_USED_EVERY = 60


@dataclass(frozen=True)
class Scope:
    """What a caller may see: one space (a machine token), or (spaces=None) all of them (the admin)."""
    spaces: frozenset[str] | None = None
    # Where the caller's new decisions and webhooks go. None (the admin): the only space, or the one they name.
    default: str | None = None
    # The machine token used, if any.
    token: str | None = None

    @property
    def everything(self) -> bool:
        return self.spaces is None

    def allows(self, space: str | None) -> bool:
        return self.spaces is None or space in self.spaces

    def where(self, column: str) -> tuple[str, list]:
        """SQL condition (with a leading AND) limiting `column` to this scope."""
        if self.spaces is None:
            return "", []
        return f" AND {column} IN ({','.join('?' * len(self.spaces))})", sorted(self.spaces)


ALL = Scope()


class SchemaError(Exception):
    """The database can't be brought to this code's schema. It is left as it was."""


def schema_structure(conn) -> dict:
    """{(kind, name): shape} for every table, index and trigger: what a schema amounts to, whether
    CREATE or ALTER made it."""
    def rows(pragma, name):
        return [tuple(r) for r in conn.execute('PRAGMA %s("%s")' % (pragma, name.replace('"', '""')))]

    shapes: dict = {}
    for kind, name, sql in conn.execute("SELECT type, name, sql FROM sqlite_master "
                                        "WHERE name NOT LIKE 'sqlite_%'").fetchall():
        if kind == "table":
            constraints = []
            for _, index, unique, origin, partial in rows("index_list", name):
                columns = tuple(r[2] for r in rows("index_info", index))
                if origin == "c":
                    shapes[("index", index)] = (name, unique, partial, columns)
                else:  # from a PRIMARY KEY or UNIQUE constraint; its name is generated
                    constraints.append((origin, columns))
            shapes[(kind, name)] = (sorted(r[1:] for r in rows("table_xinfo", name)),
                                    sorted(r[2:] for r in rows("foreign_key_list", name)), sorted(constraints))
        elif kind != "index":
            shapes[(kind, name)] = " ".join(sql.replace("IF NOT EXISTS ", "").split())
    return shapes


def schema_differences(have: dict, want: dict) -> list[str]:
    """How the schema `have` differs from `want`, in words ([] = they're the same)."""
    diffs = [f"no {kind} {name}" for kind, name in sorted(want.keys() - have.keys())]
    diffs += [f"unknown {kind} {name}" for kind, name in sorted(have.keys() - want.keys())]
    for kind, name in sorted(k for k in want.keys() & have.keys() if want[k] != have[k]):
        if kind != "table":
            diffs.append(f"{kind} {name} is defined differently")
            continue
        wanted, found = ({c[0] for c in shape[0]} for shape in (want[kind, name], have[kind, name]))
        diffs.append(f"{name}: " + (", ".join([f"no {c} column" for c in sorted(wanted - found)]
                                              + [f"unknown {c} column" for c in sorted(found - wanted)])
                                    or "columns or constraints are defined differently"))
    return diffs


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def now_iso() -> str:
    return iso(datetime.now(timezone.utc))


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_ts(value) -> datetime | None:
    """ISO 8601 timestamp as an aware datetime (naive = UTC), or None if it isn't one."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _due_at(value) -> str:
    dt = parse_ts(value)
    if dt is None:
        raise ApiError(400, "due_at must be an ISO 8601 timestamp, e.g. 2026-11-09T17:00:00Z")
    return iso(dt)


def _priority(value) -> str:
    if value not in PRIORITIES:
        raise ApiError(400, f"priority must be {' or '.join(PRIORITIES)}")
    return value


def _fallback(value) -> dict | None:
    """What happens if nobody decides: an option's id, or {option?, note?} with at least one of them."""
    if value is None:
        return None
    if isinstance(value, str):
        value = {"option": value}
    if not isinstance(value, dict):
        raise ApiError(400, "fallback must be an option id, or {option, note}")
    option, note = _opt_type(value, "option", str), _opt_type(value, "note", str, "").strip()
    if not option and not note:
        raise ApiError(400, "fallback needs the option you'll go with if nobody decides, or a note saying what happens")
    return {"option": option or None, "note": note}


NEEDS_REASON = ("a deadline needs a due_reason (--due-reason): what makes an answer after it useless? If nothing does, "
                "leave the deadline out. To say the decision matters, give it priority high (--priority high) instead")


def next_reminder(priority: str, due_at: str | None, share: float = 0.5) -> str | None:
    """When to remind the user next, counted from now: `share` of the way to the best-before, if there is one."""
    if priority != "high":
        return None
    now = datetime.now(timezone.utc)
    due = parse_ts(due_at)
    if due is None:
        return iso(now + timedelta(seconds=REMIND_EVERY))
    at = now + (due - now) * share
    return iso(at) if (due - at).total_seconds() >= REMIND_LAST else None


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def norm_id(raw: str) -> str:
    m = re.fullmatch(r"(?i)\s*(?:d-?)?(\d+)\s*", str(raw))
    if not m:
        raise ApiError(404, f"no decision {raw!r}")
    return f"D-{int(m.group(1))}"


def norm_wait_id(raw: str) -> str:
    m = re.fullmatch(r"(?i)\s*(?:w-?)?(\d+)\s*", str(raw))
    if not m:
        raise ApiError(404, f"no wait {raw!r}")
    return f"W-{int(m.group(1))}"


def norm_subject(raw) -> str:
    """A decision's or goal's id, as given to a wait."""
    if isinstance(raw, str) and re.fullmatch(r"(?i)\s*g-?\d+\s*", raw):
        return norm_goal_id(raw)
    if isinstance(raw, str) and re.fullmatch(r"(?i)\s*d-?\d+\s*", raw):
        return norm_id(raw)
    raise ApiError(400, f"{raw!r} is neither a decision (D-12) nor a goal (G-7)")


def norm_goal_id(raw: str) -> str:
    m = re.fullmatch(r"(?i)\s*(?:g-?)?(\d+)\s*", str(raw))
    if not m:
        raise ApiError(404, f"no goal {raw!r}")
    return f"G-{int(m.group(1))}"


def new_feedback_uid() -> str:
    """An id for one piece of feedback that no other server gives out: fb- and 10 hex digits."""
    return "fb-" + secrets.token_hex(5)


def norm_feedback_id(raw: str) -> str:
    m = re.fullmatch(r"(?i)\s*(?:f-?)?(\d+)\s*", str(raw))
    if not m:
        raise ApiError(404, f"no feedback {raw!r}")
    return f"F-{int(m.group(1))}"


def _goal_ids(value, key: str) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ApiError(400, f"{key} must be a list of goal ids, e.g. [\"G-3\"]")
    return list(dict.fromkeys(norm_goal_id(v) for v in value))


def _label_key(label: str) -> str:
    """Options from different decisions count as the same option when their labels match like this."""
    return " ".join(label.lower().split())


def event_types(types: list) -> list[str]:
    """The event types somebody asks to hear, checked: each is one there is, or a pattern (`decision.*`, `*`) that
    matches some. Any other never happens, so whoever waited for it would wait forever."""
    known = lambda t: t == "*" or t in EVENT_TYPES or (t.endswith(".*") and any(k.startswith(t[:-1]) for k in EVENT_TYPES))
    for t in types:
        if not isinstance(t, str) or not known(t):
            near = difflib.get_close_matches(str(t), EVENT_TYPES, 3, 0.5) or [
                k for k in EVENT_TYPES if k.split(".")[0] == str(t).split(".")[0]]
            raise ApiError(400, f"no event is called {t!r}, so it would never be heard" + (
                f": did you mean {' or '.join(near)}?" if near else
                f". There are {', '.join(dict.fromkeys(k.split('.')[0] + '.*' for k in EVENT_TYPES))}"))
    return types


def event_matches(patterns: list[str], event_type: str) -> bool:
    if event_type in QUIET_EVENTS:
        return event_type in patterns
    for p in patterns:
        if p == "*" or p == event_type or (p.endswith(".*") and event_type.startswith(p[:-1])):
            return True
    return False


def _req_str(body: dict, key: str) -> str:
    v = body.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ApiError(400, f"'{key}' is required and must be a non-empty string")
    return v.strip()


def _opt_type(body: dict, key: str, kinds, default=None):
    if key not in body or body[key] is None:
        return default
    if not isinstance(body[key], kinds):
        names = kinds.__name__ if isinstance(kinds, type) else "/".join(k.__name__ for k in kinds)
        raise ApiError(400, f"'{key}' must be {names}")
    return body[key]


def _is_url(text: str) -> bool:
    """Whether an option's image is a link, rather than the path of one of its decision's visuals."""
    return bool(re.match(r"(?i)(https?://|data:image/)", text))


def _links(value) -> list:
    if isinstance(value, (str, dict)):  # one link: iterating it would make one out of each character or key
        value = [value]
    if value and not isinstance(value, list):
        raise ApiError(400, "links must be URLs or {url, title?, kind?} objects")
    out = []
    for item in value or []:
        if isinstance(item, str):
            out.append({"url": item})
        elif isinstance(item, dict) and isinstance(item.get("url"), str):
            out.append({k: item[k] for k in ("url", "title", "kind") if k in item})
        else:
            raise ApiError(400, "links must be URLs or {url, title?, kind?} objects")
    return out


def _issue_key(url: str) -> str:
    """What to call an issue by its URL: ABC-123 (Linear, Jira, …), repo#42 (GitHub, GitLab), else the host."""
    parts = urllib.parse.urlsplit(url)
    # A numbered path goes first: a repo may be named like a ticket (UTF-8).
    if m := re.search(r"/([^/]+)/(?:-/)?(issues|work_items|pull|merge_requests)/(\d+)", parts.path):
        return f"{m.group(1)}{'!' if m.group(2) == 'merge_requests' else '#'}{m.group(3)}"
    if m := re.search(r"\b([A-Z][A-Z0-9]*-\d+)\b", parts.path + "?" + parts.query):
        return m.group(1)
    return parts.hostname or url


def _issues(value) -> list:
    """`issues`: where a decision or goal is being acted on. URLs or {url, key?}; key defaults to one read off the URL."""
    if not isinstance(value, list):
        raise ApiError(400, "issues must be a list of URLs or {url, key?} objects")
    out = {}
    for item in value:
        if isinstance(item, str):
            item = {"url": item}
        if not isinstance(item, dict) or not isinstance(item.get("url"), str) \
                or not re.match(r"https?://[^\s/]+", item["url"].strip()):
            raise ApiError(400, "issues must be a list of http(s) URLs or {url, key?} objects")
        url = item["url"].strip()
        key = item.get("key")
        out[url] = {"url": url, "key": key.strip() if isinstance(key, str) and key.strip() else _issue_key(url)}
    return list(out.values())


def _dependencies(value) -> list[dict]:
    """`depends_on`: ["D-12", {"decision": "D-12", "when": ["redis"], "note": "…"}, …]."""
    if not isinstance(value, list):
        raise ApiError(400, "depends_on must be a list of decision ids or {decision, when?, note?} objects")
    out = {}
    for item in value:
        if isinstance(item, str):
            item = {"decision": item}
        if not isinstance(item, dict) or not isinstance(item.get("decision"), str):
            raise ApiError(400, "depends_on must be a list of decision ids or {decision, when?, note?} objects")
        when = item.get("when")
        if isinstance(when, str):
            when = [when]
        if when is not None and (not isinstance(when, list) or not when):
            raise ApiError(400, "depends_on[].when must be a non-empty list of option ids (or left out)")
        did = norm_id(item["decision"])
        out[did] = {"decision": did, "when": [str(w) for w in dict.fromkeys(when)] if when else None,
                    "note": _opt_type(item, "note", str, "")}
    return list(out.values())


def _confirms(resolved: dict) -> bool:
    """Whether a `decision.resolved` only confirmed what was already decided (the same choice and reason, as "Still
    holds" does): nothing changed for the decisions that depend on it."""
    old, new = resolved.get("previous_resolution"), resolved["resolution"]
    return (resolved.get("previous_status") == "resolved" and bool(old)
            and set(old["selected"]) == set(new["selected"]) and old.get("note", "") == new.get("note", ""))


def script_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def proof_hash(proof: dict) -> str:
    """Identifies what was agreed on: what success looks like (in words, and in its visuals), whether the user
    judges the result, the command, its scripts and where it runs. Visuals and `judged` only count once a proof
    has them, so the proofs from before them keep their hashes."""
    agreed = ({k: proof[k] for k in ("success", "command", "cwd", "machine", "timeout")}
              | {"scripts": [{"path": s["path"], "sha256": s["sha256"]} for s in proof["scripts"]]})
    if proof.get("visuals"):
        agreed["visuals"] = [{k: v[k] for k in ("path", "caption", "sha256")} for v in proof["visuals"]]
    if proof.get("judged"):
        agreed["judged"] = True
    # A standard's: how often it's checked. Outcomes' proofs have none, and keep their hashes.
    if proof.get("every"):
        agreed["every"] = proof["every"]
    return hashlib.sha256(canonical(agreed).encode()).hexdigest()


def visuals(items, what: str = "visuals") -> tuple[list[dict], dict[str, tuple[str, bytes]]]:
    """`[{path, caption?, content_type?, content_base64}]` as what's kept of each (`{path, caption, content_type,
    sha256, size}`), and the files to store (sha256 -> (content_type, bytes)). The type comes from the path's
    extension unless it's given."""
    if items is None:
        return [], {}
    if not isinstance(items, list):
        raise ApiError(400, f"{what} must be a list of {{path, caption?, content_base64}} objects")
    out, files, total = {}, {}, 0
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"].strip() \
                or not isinstance(item.get("content_base64"), str) \
                or not isinstance(item.get("caption", ""), str) or not isinstance(item.get("content_type", ""), str):
            raise ApiError(400, f"{what} must be a list of {{path, caption?, content_type?, content_base64}} objects")
        path = item["path"]
        ctype = item.get("content_type") or VISUAL_TYPES.get(os.path.splitext(path)[1].lower(), "")
        if ctype not in VISUAL_TYPES.values():
            raise ApiError(400, f"{path}: a visual is an image (png, jpeg, gif, webp, svg) or an HTML page")
        try:
            content = base64.b64decode(item["content_base64"], validate=True)
        except ValueError:
            raise ApiError(400, f"{path}: content_base64 isn't base64") from None
        if len(content) > MAX_VISUAL:
            raise ApiError(400, f"{path} is larger than {MAX_VISUAL // 2 ** 20} MB")
        total += len(content)
        sha = hashlib.sha256(content).hexdigest()
        out[path] = {"path": path, "caption": item.get("caption", "").strip(), "content_type": ctype, "sha256": sha,
                     "size": len(content)}
        files[sha] = (ctype, content)
    if total > MAX_VISUALS:
        raise ApiError(400, f"{what} add up to more than {MAX_VISUALS // 2 ** 20} MB")
    return list(out.values()), files


def _line_diff(was: str, now: str) -> str:
    """What changed from `was` to `now` as a unified diff, without the file names."""
    return "\n".join(list(difflib.unified_diff(was.split("\n"), now.split("\n"), lineterm=""))[2:])


def proof_changes(was: dict, now: dict) -> list[dict]:
    """What a proof's version `now` changed in `was`, part by part: [{what, change: changed / added / removed,
    diff?}], with `what` named as in `proof.changed` events."""
    parts = [{"what": k, "change": "changed", "diff": _line_diff(str(was[k]), str(now[k]))}
             for k in ("success", "command", "cwd", "machine", "timeout") if was[k] != now[k]]
    yes = lambda p: "yes" if p.get("judged") else "no"
    if yes(was) != yes(now):
        parts.append({"what": "judged", "change": "changed", "diff": _line_diff(yes(was), yes(now))})
    if was.get("every") != now.get("every"):
        parts.append({"what": "every", "change": "changed",
                      "diff": _line_diff(duration_words(was.get("every")), duration_words(now.get("every")))})
    old, new = ({v["path"]: v for v in p.get("visuals") or []} for p in (was, now))
    for path in dict.fromkeys([*old, *new]):
        if path not in old or path not in new:
            parts.append({"what": f"visual {path}", "change": "added" if path in new else "removed",
                          "visual": new.get(path) or old[path]})
        elif (old[path]["sha256"], old[path]["caption"]) != (new[path]["sha256"], new[path]["caption"]):
            parts.append({"what": f"visual {path}", "change": "changed", "was": old[path], "now": new[path]})
    old, new = ({s["path"]: s for s in p["scripts"]} for p in (was, now))
    for path in dict.fromkeys([*old, *new]):
        if path not in old or path not in new:
            parts.append({"what": f"script {path}", "change": "added" if path in new else "removed"})
        elif old[path]["sha256"] != new[path]["sha256"]:
            parts.append({"what": f"script {path}", "change": "changed",
                          "diff": _line_diff(old[path]["content"], new[path]["content"])})
    return parts


def duration_words(seconds) -> str:
    """3600 -> '1h', 86400 -> '1d', 90 -> '90s'; '' for none."""
    if not seconds:
        return ""
    for unit, n in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60)):
        if seconds % n == 0:
            return f"{int(seconds // n)}{unit}"
    return f"{seconds:g}s"


def _proof(body: dict, standard: bool = False) -> tuple[dict, dict]:
    """`proof`: {success, command, machine, cwd?, timeout?, scripts?: [{path, content}], visuals?, judged?}, and the
    visuals' files to store. A judged proof ends with the user's verdict on the result, so it needn't have a
    command: then the agent's own visuals, when it flags the goal ready, are what's judged. A standard's proof is
    its check: it has a command, isn't judged (nobody gives a verdict on every check), and says how often it runs
    (`every`, seconds)."""
    timeout = _opt_type(body, "timeout", (int, float), PROOF_TIMEOUT)
    if isinstance(timeout, bool) or timeout <= 0:
        raise ApiError(400, "timeout must be a positive number of seconds")
    scripts = {}
    for item in _opt_type(body, "scripts", list, []):
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("path", "content")) \
                or not item["path"].strip():
            raise ApiError(400, "scripts must be a list of {path, content} objects")
        if len(item["content"].encode()) > MAX_PROOF_SCRIPT:
            raise ApiError(400, f"{item['path']} is larger than {MAX_PROOF_SCRIPT // 1024} KB")
        scripts[item["path"]] = {"path": item["path"], "sha256": script_hash(item["content"].encode()),
                                 "content": item["content"]}
    judged = _opt_type(body, "judged", bool, False)
    command = (_opt_type(body, "command", str, "") or "").strip()
    if not command.strip() and not judged:
        raise ApiError(400, "command is required: only a judged proof can do without one")
    shown, files = visuals(body.get("visuals"))
    proof = {"success": _req_str(body, "success"), "command": command,
             "machine": _req_str(body, "machine"), "cwd": _opt_type(body, "cwd", str, ""), "timeout": timeout,
             "scripts": list(scripts.values()), "visuals": shown, "judged": judged}
    if standard:
        if judged or not command:
            raise ApiError(400, "a standard's proof is a check the resumer runs on its own: it needs a command, "
                                "and can't be judged")
        every = _opt_type(body, "every", (int, float), CHECK_EVERY)
        if isinstance(every, bool) or every < MIN_CHECK_EVERY:
            raise ApiError(400, f"every must be at least {MIN_CHECK_EVERY} seconds ({duration_words(MIN_CHECK_EVERY)})")
        proof["every"] = int(every)
    elif "every" in body:
        raise ApiError(400, "only a standard's proof runs on a schedule (every); an outcome's runs once it's agreed "
                            "on and the goal is flagged ready")
    return proof | {"hash": proof_hash(proof)}, files


def _start(value) -> dict | None:
    """Where a standard starts a fresh agent session when its condition turns to one of `on`: like a resume target
    without a session, since each start is a new one. With `again` (seconds), another is started that long after
    the last one ended, while the condition lasts. With `between` (["10:00", "02:45"], its machine's time), a session
    starts only in those hours: one that's due outside them waits, while the checks go on. `instructions` is what those sessions are told to do in place of
    the usual steps (an outcome for the incident, and its proof): for a standard whose incidents aren't that.
    `prompt` isn't taken: the rest of what a session is told is the standard itself."""
    if value is None:
        return None
    if not isinstance(value, dict) or not all(isinstance(value.get(k), str) and value[k].strip()
                                              for k in ("agent", "machine")):
        raise ApiError(400, "start must be an object with 'agent' and 'machine' (and usually 'cwd')")
    on = value.get("on", list(START_ON))
    if not isinstance(on, list) or not on or not all(c in ("notice", "breached") for c in on):
        raise ApiError(400, "start.on must be a list of the conditions that start a session: notice, breached")
    out = _resume(value | {"session_id": "-"})
    del out["session_id"]
    for k in ("started_as", "why"):
        out.pop(k, None)
    if "prompt" in out:
        raise ApiError(400, "start.prompt isn't taken: the session is told about the standard. start.instructions "
                            "replaces the steps it's given (create an outcome, propose its proof)")
    told = value.get("instructions")
    if told is not None and (not isinstance(told, str) or len(told) > MAX_START_INSTRUCTIONS):
        raise ApiError(400, f"start.instructions must be text of up to {MAX_START_INSTRUCTIONS} characters")
    if told and told.strip():
        out["instructions"] = told.strip()
    again = value.get("again")
    if again is not None and (isinstance(again, bool) or not isinstance(again, (int, float)) or again < MIN_START_AGAIN):
        raise ApiError(400, f"start.again must be at least {MIN_START_AGAIN} seconds ({duration_words(MIN_START_AGAIN)}): "
                            "how long after a session ended another is started, while the condition lasts")
    between = value.get("between")
    if between is not None:
        if not isinstance(between, list) or len(between) != 2 or None in (ends := [clock_minutes(t) for t in between]) \
                or ends[0] == ends[1]:
            raise ApiError(400, 'start.between must be the two times of day sessions start between, on its machine\'s '
                                'clock, like ["10:00", "02:45"] (leave it out for any hour)')
        out["between"] = [f"{m // 60:02d}:{m % 60:02d}" for m in ends]
    return out | {"on": [c for c in ("notice", "breached") if c in on]} | ({"again": int(again)} if again else {})


def clock_minutes(value) -> int | None:
    """"02:45" as minutes into the day, or None if it isn't a time of day."""
    m = re.fullmatch(r"\s*([01]?\d|2[0-3]):([0-5]\d)\s*", value) if isinstance(value, str) else None
    return m and int(m.group(1)) * 60 + int(m.group(2))


def start_minutes(start: dict) -> set[int]:
    """The minutes of the day in which a standard's `start` target lets a session start: all of them, or those
    from `between`'s first time up to its second, past midnight when the second is the earlier one."""
    if not start.get("between"):
        return set(range(1440))
    a, b = (clock_minutes(t) for t in start["between"])
    return set(range(a, b)) if a < b else set(range(a, 1440)) | set(range(b))


def start_opens(start: dict, now: datetime) -> datetime | None:
    """When a session that's due at `now` (its machine's time) may start, if not now: the next time `between` opens."""
    minute = now.hour * 60 + now.minute
    if minute in start_minutes(start):
        return None
    opens = clock_minutes(start["between"][0])
    day = now if opens > minute else now + timedelta(days=1)
    return day.replace(hour=opens // 60, minute=opens % 60, second=0, microsecond=0)


MAX_START_INSTRUCTIONS = 8000  # characters of a standard's own instructions to the sessions it starts


# Permission modes (Claude Code's) and sandbox modes (Codex's), each from the one that lets a session do least.
MODE_ORDER = (("plan", "default", "acceptEdits", "auto", "bypassPermissions"),
              ("read-only", "workspace-write", "danger-full-access"))


def start_widened(agreed: dict | None, now: dict | None) -> list[str]:
    """What a standard's `start` target `now` gives the sessions it starts beyond the one the user `agreed` to: any
    of `sessions` (it started none), `agent`, `machine`, `cwd`, `add_dirs`, `permissions`, `allow`, `instructions`,
    `between` (hours they didn't start in).
    Nobody watches those sessions, so the user agrees to this as to the command. Less (a mode earlier in MODE_ORDER,
    fewer rules or directories, fewer hours, no sessions) is not wider, and neither is what starts them or how
    often (`on`, `again`). A mode this doesn't know is wider than any other. What the sessions are told to do (`instructions`)
    has no less or more: any other text than the one agreed to counts, and so does dropping it."""
    if not now:
        return []
    if not agreed:
        return ["sessions"]
    wider = [k for k in ("agent", "machine", "cwd") if (agreed.get(k) or "") != (now.get(k) or "")]
    wider += [k for k in ("add_dirs", "allow") if set(now.get(k) or []) - set(agreed.get(k) or [])]
    was, to = _mode(agreed), _mode(now)
    if "agent" not in wider and was != to and not any(was in order and to in order and order.index(to) < order.index(was)
                             for order in MODE_ORDER):
        wider.append("permissions")
    if (agreed.get("instructions") or "") != (now.get("instructions") or ""):
        wider.append("instructions")
    if start_minutes(now) - start_minutes(agreed):
        wider.append("between")
    return wider


def start_words(start: dict | None) -> str:
    """What a standard's `start` target lets the sessions it starts do, a line for each part, for a diff."""
    if not start:
        return "no sessions"
    return "\n".join([f"{start['agent']} sessions on {start['machine']}", f"in {start.get('cwd') or '~'}",
                      *(f"also reaching {d}" for d in start.get("add_dirs", [])), *leash_words(start).split(", also allowed: ", 1)[:1], *(
                          f"also allowed: {x}" for x in leash_words(start).split(", also allowed: ", 1)[1:]),
                      *([f"starting only between {' and '.join(start['between'])}, {start['machine']}'s time"]
                        if start.get("between") else []),
                      *(["told what to do by Decisions: an outcome for each incident, and its proof"]
                        if not start.get("instructions") else
                        ["told what to do by the standard's own instructions:",
                         *(f"  {line}" for line in start["instructions"].splitlines())])])


def _appointment(body: dict) -> dict:
    """The new session the user wants as a goal's steward: `{agent, machine, cwd, permissions?, allow?, add_dirs?}`.
    Its id is made here, for an agent that takes one; another records the session it got itself."""
    if not all(isinstance(body.get(k), str) and body[k].strip() for k in ("agent", "machine", "cwd")):
        raise ApiError(400, "a steward needs an 'agent', a 'machine' and a 'cwd' (the directory it works in)")
    if not body["cwd"].strip().startswith("/"):
        raise ApiError(400, "cwd must be a full path on that machine, like /Users/me/project")
    target = {k: v.strip() if isinstance(v, str) else v for k, v in body.items()
              if k in ("agent", "machine", "cwd", "permissions", "allow", "add_dirs") and v}
    if target["agent"] in AGENTS and not AGENTS[target["agent"]].start_command:
        raise ApiError(400, f"no command starts a new {target['agent']} session")
    return _resume(target | {"session_id": str(uuid.uuid4())}) | {"appointed": True}


def _proved(proof: dict) -> bool:
    """Whether the proof as it stands passed: a run of an earlier version says nothing about this one."""
    run = proof["run"]
    return bool(run and run["status"] == "passed" and run["hash"] == proof["hash"])


def _given(target: dict) -> dict:
    """The part of a session's or a standard's target that the user agrees to: where it works and what it may do."""
    return {k: target[k] for k in ("agent", "machine", "cwd", "permissions", "allow", "add_dirs") if target.get(k)}


def _mode(target: dict) -> str:
    return target.get("permissions") or (AGENTS[target["agent"]].permissions if target["agent"] in AGENTS else "")


def _within(given: dict, target: dict) -> tuple[dict, dict]:
    """What `target` asks for, apart: what it's recorded with, no more than `given` to it, and what it wants besides.
    Where it works stays as it was given. Only what was set on purpose counts: the permissions a session has now
    (without `permissions_set`) ask for nothing."""
    out, wants = dict(given), {}
    for k in ("allow", "add_dirs"):
        if k in target:
            if more := [x for x in target[k] if x not in given.get(k, [])]:
                wants[k] = more
            else:
                out[k] = target[k]
    if target.get("permissions_set") and target.get("permissions"):
        if "permissions" in start_widened(given, given | {"permissions": target["permissions"]}):
            wants["permissions"] = target["permissions"]
        else:
            out |= {"permissions": target["permissions"], "permissions_set": True}
    return out, wants


def _with_more(target: dict, wants: dict, had: str | None = None) -> dict:
    """`target` with what was allowed besides. `had`: the mode that was given before: one that recorded itself with
    less than that asked for less, and keeps it."""
    out = target | {k: list(dict.fromkeys([*target.get(k, []), *wants[k]])) for k in ("allow", "add_dirs") if k in wants}
    if "permissions" in wants and (had is None or _mode(target) == had):
        out = {k: v for k, v in out.items() if k != "permissions_set"} | {"permissions": wants["permissions"]}
    return out


def start_name(gid: str, start: dict) -> str:
    """What a session a standard starts goes by until it has an id: an agent that names its own is told this, and says
    it (`started_as`) when it records itself."""
    return f"{gid}/{start['trigger_seq']}/{start.get('attempt', 1)}"


def _why(value) -> str:
    if value is not None and (not isinstance(value, str) or len(value) > MAX_WHY):
        raise ApiError(400, f"why must be text of at most {MAX_WHY} characters")
    return (value or "").strip()


def _resume(value) -> dict | None:
    """How to pick the requesting agent back up once the decision is made."""
    if value is None:
        return None
    required = ("session_id", "agent", "machine")
    if not isinstance(value, dict) or not all(isinstance(value.get(k), str) and value[k].strip() for k in required):
        raise ApiError(400, "resume must be an object with 'session_id', 'agent' and 'machine' (and usually 'cwd')")
    for k in ("cwd", "prompt", "started_as", "why"):
        if k in value and not isinstance(value[k], str):
            raise ApiError(400, f"resume.{k} must be a string")
    dirs = value.get("add_dirs")
    if dirs is not None and (not isinstance(dirs, list) or len(dirs) > 20
                             or not all(isinstance(d, str) and d.strip() for d in dirs)):
        raise ApiError(400, "resume.add_dirs must be a list of up to 20 directories")
    # permissions: what the session may do (its permission or sandbox mode): the one it had when it was recorded, or
    # with permissions_set, the one the agent asked for. allow: what it may do besides, as the agent's own rules.
    if "permissions" in value and not (isinstance(value["permissions"], str)
                                       and PERMISSIONS.fullmatch(value["permissions"])):
        raise ApiError(400, "resume.permissions must be a permission mode, like acceptEdits or workspace-write")
    allow = value.get("allow")
    if allow is not None and (not isinstance(allow, list) or len(allow) > 40 or not all(
            isinstance(r, str) and r.strip() and r.isprintable() and len(r) <= 300 and not r.startswith("-")
            for r in allow)):
        raise ApiError(400, "resume.allow must be a list of up to 40 rules, like \"Bash(gh:*)\" or \"mcp__linear__*\"")
    if allow and value["agent"] in AGENTS and not AGENTS[value["agent"]].allow_option:
        raise ApiError(400, f"{value['agent']} has no rules for single tools: set its permissions instead")
    if not isinstance(value.get("permissions_set", False), bool):
        raise ApiError(400, "resume.permissions_set must be true or false")
    # add_dirs: directories besides cwd that the resumed session may reach (e.g. a git worktree of the project).
    out = {k: value[k] for k in ("session_id", "cwd", "agent", "prompt", "machine", "permissions", "started_as", "why") if k in value}
    if value.get("permissions_set") and "permissions" in out:
        out["permissions_set"] = True
    if allow:
        out["allow"] = list(dict.fromkeys(allow))
    return out | ({"add_dirs": list(dict.fromkeys(dirs))} if dirs else {})


def _short(value, limit: int = 120) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _text_diff(old: str | None, new: str | None, limit: int = 40) -> list[str]:
    """A unified diff of two texts, without its file header, cut at `limit` lines."""
    lines = list(difflib.unified_diff((old or "").splitlines(), (new or "").splitlines(), lineterm="", n=1))[2:]
    return lines[:limit] + ([f"… {len(lines) - limit} more lines"] if len(lines) > limit else [])


def _pick_rule(mn, mx) -> str:
    return "any number" if mx is None and not mn else f"exactly {mn}" if mn == mx else (
        f"at least {mn}" if mx is None else f"{mn} to {mx}")


def _option_line(sign: str, o: dict, whose: str = "") -> str:
    line = f'{sign} option "{o["id"]}": {o["label"]}{whose}'
    if o.get("description"):
        line += f" — {_short(o['description'], 160)}"
    if o.get("attributes"):
        line += "  (" + ", ".join(f"{k}={_short(v, 40)}" for k, v in o["attributes"].items()) + ")"
    return line


def attribute_keys(defs: dict, options: list[dict]) -> list[str]:
    """The attributes a decision compares its options on: the defined ones, then those an option has a value for
    or says it couldn't find one for."""
    return list(dict.fromkeys([*defs, *(k for o in options for k in o["attributes"]),
                               *(k for o in options for k, m in o["attribute_meta"].items() if m.get("unknown"))]))


def decision_edit_diff(changes: dict) -> list[str]:
    """What an edit (`decision.updated` changes) changed in what's being decided, as lines for an agent to read.
    Changes elsewhere (the deadline, tags, the resume target) aren't news for the decisions that depend on it."""
    out = []
    if "title" in changes:
        out.append(f'title: "{changes["title"][0]}" → "{changes["title"][1]}"')
    if "context" in changes:
        out += ["context:", *("  " + line for line in _text_diff(*changes["context"]))]
    if "attributes" in changes:
        old, new = changes["attributes"]
        for k in sorted(set(old) | set(new)):
            if old.get(k) != new.get(k):
                out.append(f"attribute {k}: " + ("removed" if k not in new else "added" if k not in old else
                                                  f"{_short(old[k])} → {_short(new[k])}"))
    if "min_select" in changes or "max_select" in changes:
        mn, mx = changes.get("min_select"), changes.get("max_select")
        out.append(f"pick: {_pick_rule(mn[0], mx[0])} → {_pick_rule(mn[1], mx[1])}")
    if "visuals" in changes:
        old, new = ({v["path"]: (v["sha256"], v["caption"]) for v in side} for side in changes["visuals"])
        out += [f"+ visual {p}" for p in new if p not in old] + [f"- visual {p}" for p in old if p not in new] + [
            f"~ visual {p} changed" for p in new if p in old and old[p] != new[p]]
    return out


def options_edit_diff(changes: dict, labels: dict) -> list[str]:
    """What patches to options ({id: changes}) changed, as lines for an agent to read."""
    out = []
    for oid, ch in changes.items():
        name = f'option "{oid}" ({labels.get(oid, oid)})'
        if "label" in ch:
            out.append(f'option "{oid}": label "{ch["label"][0]}" → "{ch["label"][1]}"')
        if "description" in ch:
            out += [f"{name}: description", *("  " + line for line in _text_diff(*ch["description"], limit=20))]
        for f in ("url", "image"):
            if f in ch:
                out.append(f"{name}: {f} {_short(ch[f][0])} → {_short(ch[f][1])}")
        for k, (a, b) in sorted((ch.get("attributes") or {}).items()):
            out.append(f"{name}: {k} {_short(a, 60)} → {_short(b, 60)}")
    return out


class Store:
    def __init__(self, cfg: Config, path: str | None = None):
        self.cfg = cfg
        path = path or cfg.db_path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        # The schema version the database was at: None = it's new, 0 = from before versions were recorded.
        self.schema_was = self._upgrade()
        self.conn.execute("PRAGMA foreign_keys=ON")
        if self.schema_was is None:
            self.conn.execute("INSERT INTO spaces (name, created_at) VALUES (?, ?)", (FIRST_SPACE, now_iso()))
        # Last heartbeat per machine from resumer daemons (`decide resumer run`). In memory only, so they're
        # all unseen for a moment after the server starts, until each one's next heartbeat.
        # By the space of its token (None: the admin's, which serves every space) and its machine: the machine's name is
        # what a session's address has, and two spaces can each have a machine of the same name.
        self.resumers: dict[tuple[str | None, str], dict] = {}
        # What each run the resumers have going says it's doing, by the subject it was woken for, as their last
        # heartbeats told. In memory only: it's news, not history.
        self.run_progress: dict[tuple[str, str], dict] = {}  # (machine, subject) -> what its run says
        # Each standard's latest check, as the resumer that runs it last told in its heartbeat: when, how it went,
        # how many checks its condition has lasted. In memory only: a change of condition is what's logged.
        self.standard_checks: dict[str, dict] = {}  # goal id -> its latest check
        self.started = time.time()
        # Who is long-polling which decision right now: (decision, actor, types) -> info. In memory only.
        self.waiters: dict[tuple, dict] = {}

    # ------------------------------------------------------------------ schema

    def _upgrade(self) -> int | None:
        """Bring the database to SCHEMA_VERSION, keeping its data, or raise SchemaError and leave it
        untouched. Returns the version it was at (None = it's new)."""
        conn = self.conn
        was = conn.execute("PRAGMA user_version").fetchone()[0]
        if not conn.execute("SELECT 1 FROM sqlite_master").fetchone():
            conn.executescript(f"BEGIN; {SCHEMA} PRAGMA user_version={SCHEMA_VERSION}; COMMIT;")
            return None
        if was > SCHEMA_VERSION:
            raise SchemaError(f"the database is at schema version {was}, and this code only knows up to "
                              f"{SCHEMA_VERSION}: it was written by a newer version. Upgrade the code.")
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(SCHEMA)
        want = schema_structure(fresh)
        fresh.close()
        conn.execute("PRAGMA foreign_keys=OFF")  # so a migration can rebuild a table; checked below instead
        conn.execute("BEGIN IMMEDIATE")
        try:
            # A database from before versions were recorded has the first versioned schema.
            for version in range((was or 1) + 1, SCHEMA_VERSION + 1):
                MIGRATIONS[version](conn)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            diffs = schema_differences(schema_structure(conn), want)
            if diffs:
                raise SchemaError(
                    f"the database (schema version {was or 'unrecorded'}) doesn't have the schema of version "
                    f"{SCHEMA_VERSION}{' after migrating' if (was or 1) < SCHEMA_VERSION else ''}: "
                    f"{'; '.join(diffs)}. It was left as it was. A change to SCHEMA needs a migration that "
                    "ends up with exactly what SCHEMA creates.")
            migrated = (was or 1) < SCHEMA_VERSION
            broken = conn.execute("PRAGMA foreign_key_check").fetchall() if migrated else []
            if broken:
                raise SchemaError(f"migrating to schema version {SCHEMA_VERSION} left {len(broken)} rows pointing "
                                  f"at rows that don't exist (in {', '.join(sorted({r[0] for r in broken}))}). "
                                  "The database was left as it was.")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return was

    # ------------------------------------------------------------------ plumbing

    def deadline_days_for(self, space: str) -> float:
        with self.lock:
            row = self.conn.execute("SELECT deadline_days FROM spaces WHERE name=?", (space,)).fetchone()
        return self.cfg.deadline_days if not row or row["deadline_days"] is None else row["deadline_days"]

    def default_due_at(self, space: str) -> str | None:
        days = self.deadline_days_for(space)
        return iso(datetime.now(timezone.utc) + timedelta(days=days)) if days > 0 else None

    @contextmanager
    def tx(self):
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.cond.notify_all()

    def q(self, sql, *args):
        with self.lock:
            return self.conn.execute(sql, args).fetchall()

    def q1(self, sql, *args):
        with self.lock:
            return self.conn.execute(sql, args).fetchone()

    def _decision_row(self, did: str, scope: Scope = ALL):
        row = self.conn.execute("SELECT * FROM decisions WHERE id=?", (did,)).fetchone()
        # Out of scope looks exactly like missing: other spaces' decisions aren't even confirmed to exist.
        if not row or not scope.allows(row["space"]):
            raise ApiError(404, f"no decision {did}")
        return row

    def _space_for(self, scope: Scope, requested) -> str:
        """The space a caller's new decision, goal, webhook or token goes to: the one asked for, else their
        token's, else the only one there is. With several, the admin has to say which."""
        space = _opt_type({"space": requested}, "space", str) or scope.default
        if not space:
            names = [r[0] for r in self.conn.execute("SELECT name FROM spaces ORDER BY name").fetchall()]
            if len(names) != 1:
                raise ApiError(400, f"say which space: {', '.join(names)}")
            space = names[0]
        if not scope.allows(space) or not self.q1("SELECT 1 FROM spaces WHERE name=?", space):
            raise ApiError(404, f"no space {space!r}")
        return space

    @staticmethod
    def _record(space, ts, decision_id, goal_id, etype, actor, data, prev_hash) -> str:
        record = {"space": space, "ts": ts, "decision_id": decision_id, "goal_id": goal_id, "type": etype,
                  "actor": actor, "data": data, "prev_hash": prev_hash}
        return hashlib.sha256(canonical(record).encode()).hexdigest()

    def _event(self, decision_id, etype, actor, data, space=None, goal_id=None, ts=None) -> int:
        """Append to the space's hash chain and fan out webhook deliveries. Call inside tx().
        An event about a decision or a goal goes to its space; others to `space`. `ts` is the reading already
        stamped on what the event records, so the two don't differ."""
        if decision_id:
            space = self._decision_row(decision_id)["space"]
        elif goal_id:
            space = self._goal_row(goal_id)["space"]
        last = self.conn.execute("SELECT hash FROM events WHERE space IS ? ORDER BY seq DESC LIMIT 1",
                                 (space,)).fetchone()
        prev_hash = last["hash"] if last else GENESIS
        ts = ts or now_iso()
        digest = self._record(space, ts, decision_id, goal_id, etype, actor, data, prev_hash)
        seq = self.conn.execute(
            "INSERT INTO events (space, ts, decision_id, goal_id, type, actor, data, prev_hash, hash) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (space, ts, decision_id, goal_id, etype, actor, canonical(data), prev_hash, digest),
        ).lastrowid
        if not etype.startswith("webhook."):
            self._fanout(seq, ts, decision_id, space, etype, actor, data, goal_id)
        if etype in WAIT_SETTLING:
            self._settle_waits(decision_id or goal_id, etype, seq)
        return seq

    def _fanout(self, seq, ts, decision_id, space, etype, actor, data, goal_id=None):
        subs = self.conn.execute(
            "SELECT * FROM subscriptions WHERE active=1 AND (decision_id=? OR "
            "(decision_id IS NULL AND (space IS NULL OR space=?)))",
            (decision_id, space),
        ).fetchall()
        snapshot = goal = None
        for sub in subs:
            if sub["id"] in data.get("silenced", ()) or not event_matches(json.loads(sub["events"]), etype):
                continue
            if snapshot is None and decision_id:
                snapshot = self._decision_dict(decision_id)
            if goal is None and goal_id:
                goal = self._goal_dict(goal_id)
            # What the snapshot doesn't have: a comment's words, what was edited upstream.
            said = data if etype == UPSTREAM_EDITED or etype.startswith("permissions.") else \
                {"text": data["text"]} if etype in TOLD_EVENTS + QUIET_EVENTS and data.get("text") else None
            self._enqueue(sub, seq, ts, decision_id, etype, actor, snapshot, goal=goal, said=said)

    def _enqueue(self, sub, seq, ts, decision_id, etype, actor, snapshot, replayed=False, goal=None, said=None):
        require_ack = self.cfg.webhook_require_ack if sub["require_ack"] is None else bool(sub["require_ack"])
        delivery_id = "dlv_" + secrets.token_hex(8)
        payload = {
            "event": {"seq": seq, "type": etype, "ts": ts, "actor": actor} | ({"data": said} if said else {}),
            "delivery": {
                "id": delivery_id,
                "subscription_id": sub["id"],
                "require_ack": require_ack,
                "ack_url": f"{self.cfg.public_url}/api/deliveries/{delivery_id}/ack",
                "replayed": replayed,
            },
            "decision": snapshot,
        }
        if goal:
            payload["goal"] = goal
        self.conn.execute(
            """INSERT INTO deliveries (id, subscription_id, space, event_seq, decision_id, event_type, payload,
               status, require_ack, next_attempt_at, created_at) VALUES (?,?,?,?,?,?,?,'pending',?,?,?)""",
            (delivery_id, sub["id"], sub["space"], seq, decision_id, etype, canonical(payload),
             int(require_ack), time.time(), now_iso()),
        )

    def _replay_terminal(self, sub_id: str, decision_id: str):
        """A webhook registered after the decision was already made still hears about it."""
        row = self._decision_row(decision_id)
        terminal = TERMINAL_EVENTS.get(row["status"])
        sub = self.conn.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        if not terminal or not event_matches(json.loads(sub["events"]), terminal):
            return
        ev = self.conn.execute(
            "SELECT * FROM events WHERE decision_id=? AND type=? ORDER BY seq DESC LIMIT 1",
            (decision_id, terminal)).fetchone()
        if ev:
            self._enqueue(sub, ev["seq"], ev["ts"], decision_id, terminal, ev["actor"],
                          self._decision_dict(decision_id), replayed=True)

    def _touch(self, did):
        self.conn.execute("UPDATE decisions SET updated_at=? WHERE id=?", (now_iso(), did))

    # ------------------------------------------------------------------ serialization

    @staticmethod
    def _option_dict(row) -> dict:
        return {
            "id": row["id"],
            "label": row["label"],
            "description": row["description"],
            "url": row["url"],
            "image": row["image"],
            "attributes": json.loads(row["attributes"]),
            # A mark that isn't an object says nothing, and readers would trip on it.
            "attribute_meta": {k: v for k, v in json.loads(row["attribute_meta"]).items() if isinstance(v, dict)},
            "excluded": bool(row["excluded"]),
            "exclude_reason": row["exclude_reason"],
            "suggested_by": row["suggested_by"],
            "suggested_at": row["suggested_at"],
            "position": row["position"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _decision_dict(self, did: str, row=None) -> dict:
        row = row or self._decision_row(did)
        options = [self._option_dict(r) for r in self.conn.execute(
            "SELECT * FROM options WHERE decision_id=? ORDER BY position, rowid", (did,))]
        defs = json.loads(row["attribute_defs"])
        resolution = json.loads(row["resolution"]) if row["resolution"] else None
        # Values the requester was asked for: a requested attribute on every option, and every attribute on an
        # option the user suggested. A value counts as answered once it's filled in or marked unknown.
        keys = attribute_keys(defs, options)
        pending = {}
        for key in keys:
            missing = [o["id"] for o in options
                       if not o["excluded"] and (defs.get(key, {}).get("requested") or o["suggested_by"])
                       and o["attributes"].get(key) is None and not o["attribute_meta"].get(key, {}).get("unknown")]
            if missing:
                pending[key] = {"description": defs.get(key, {}).get("description", ""), "missing": missing}
        # And what one is, when the user left that out.
        undescribed = [o["id"] for o in options if o["suggested_by"] and not o["excluded"] and not o["description"].strip()]
        subs = self.conn.execute(
            "SELECT * FROM subscriptions WHERE decision_id=? ORDER BY created_at", (did,)).fetchall()
        out = {
            "id": row["id"],
            "space": row["space"],
            "url": f"{self.cfg.public_url}/d/{row['id']}",
            "title": row["title"],
            "context": row["context"],
            "visuals": json.loads(row["visuals"]),
            "source": row["source"],
            "status": row["status"],
            "min_select": row["min_select"],
            "max_select": row["max_select"],
            "attribute_defs": defs,
            "links": json.loads(row["links"]),
            "issues": json.loads(row["issues"]),
            "tags": json.loads(row["tags"]),
            "metadata": json.loads(row["metadata"]),
            "priority": row["priority"],
            "due_at": row["due_at"],
            "due_reason": row["due_reason"],
            "fallback": self._fallback_view(row),
            "remind_at": row["remind_at"] if row["status"] == "open" else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "resolved_at": row["resolved_at"],
            "resolution": resolution,
            "closed": self._closed(did, row),
            "resume": (resume := json.loads(row["resume"]) if row["resume"] else None),
            "resume_command": manual_command(resume),
            "resume_state": self._resume_state(did, row),
            "leash": self._leash_ref(resume),
            "permission_asks": self._asks(did),
            "selected_options": [o for o in options if resolution and o["id"] in resolution["selected"]],
            "pending_attribute_requests": pending,
            "pending_descriptions": undescribed,
            "options": options,
            "webhooks": [self._sub_dict(s) for s in subs],
            "goals": [self._goal_ref(g) for g in self._decision_goal_ids(did)],
            "waits": self._waits_for(did),
        }
        return out | self._dependency_view(did, row)

    def _fallback_view(self, row) -> dict | None:
        """What happens if nobody decides, with the option's label, and whether the user has ruled it out."""
        if not row["fallback"]:
            return None
        f = json.loads(row["fallback"])
        o = f["option"] and self.conn.execute(
            "SELECT label, excluded FROM options WHERE decision_id=? AND id=?", (row["id"], f["option"])).fetchone()
        return f | {"label": o["label"] if o else None, "excluded": bool(o and o["excluded"])}

    def _picked(self, row) -> list[str]:
        """The options a settled decision came out as: what was decided or, when it expired, the fallback."""
        if row["status"] == "resolved":
            return json.loads(row["resolution"])["selected"]
        f = self._fallback_view(row) if row["status"] == "expired" else None
        return [f["option"]] if f and f["option"] and not f["excluded"] else []

    def _closed(self, did: str, row) -> dict | None:
        """How a decision that isn't open was closed, from the event that closed it: who, when and their note
        (a resolution's reason, why it was cancelled). None while it's open."""
        ev = row["status"] != "open" and self.conn.execute(
            "SELECT * FROM events WHERE decision_id=? AND type=? ORDER BY seq DESC LIMIT 1",
            (did, TERMINAL_EVENTS[row["status"]])).fetchone()
        if not ev:
            return None
        data = json.loads(ev["data"])
        return {"status": row["status"], "by": ev["actor"], "at": ev["ts"],
                "note": (data.get("resolution") or data).get("note") or ""}

    # ------------------------------------------------------------------ dependencies

    def _dep_state(self, up, when) -> str:
        """`waiting` while the upstream is open; `met` once it's settled in a way this decision applies to (an
        expired one comes out as its fallback); `unmet` when it settled any other way (a conditional dependency
        on something cancelled, expired or decided otherwise)."""
        if up["status"] == "open":
            return "waiting"
        if when is None:
            return "met"
        return "met" if set(self._picked(up)) & set(when) else "unmet"

    def _dep_specs(self, did: str) -> list[dict]:
        return [{"decision": r["depends_on"], "when": json.loads(r["when_selected"]) if r["when_selected"] else None,
                 "note": r["note"]} for r in self.conn.execute(
            "SELECT * FROM dependencies WHERE decision_id=? ORDER BY position", (did,))]

    def _open_upstreams(self, did: str) -> list[str]:
        return [r["id"] for r in self.conn.execute(
            "SELECT d.id FROM dependencies x JOIN decisions d ON d.id = x.depends_on "
            "WHERE x.decision_id=? AND d.status='open' ORDER BY x.position", (did,))]

    def _dependency_view(self, did: str, row) -> dict:
        """What this decision waits on, what it affects, and which upstream changed after it was decided."""
        depends_on, outdated = [], []
        last_resolved = self.conn.execute(
            "SELECT MAX(seq) FROM events WHERE decision_id=? AND type='decision.resolved'", (did,)).fetchone()[0]
        for spec in self._dep_specs(did):
            up = self.conn.execute("SELECT * FROM decisions WHERE id=?", (spec["decision"],)).fetchone()
            labels = dict(self.conn.execute("SELECT id, label FROM options WHERE decision_id=?", (up["id"],)).fetchall())
            depends_on.append(spec | {
                "title": up["title"], "status": up["status"], "state": self._dep_state(up, spec["when"]),
                "when_labels": [labels.get(w, w) for w in spec["when"] or []],
                "selected": json.loads(up["resolution"])["selected"] if up["resolution"] else [],
            })
            if row["status"] == "resolved" and (up["status"] == "open" or any(
                    e["type"] != "decision.resolved" or not _confirms(json.loads(e["data"])) for e in self.conn.execute(
                        f"SELECT type, data FROM events WHERE decision_id=? AND seq>? "
                        f"AND type IN ({','.join('?' * len(SETTLING_EVENTS))})",
                        (up["id"], last_resolved or 0, *SETTLING_EVENTS)))):
                outdated.append(up["id"])
        affects = [{"decision": r["decision_id"], "title": r["title"], "status": r["status"],
                    "when": json.loads(r["when_selected"]) if r["when_selected"] else None, "note": r["note"],
                    "waiting_on": self._open_upstreams(r["decision_id"]) if r["status"] == "open" else []}
                   for r in self.conn.execute(
                       "SELECT x.*, d.title, d.status FROM dependencies x JOIN decisions d ON d.id = x.decision_id "
                       "WHERE x.depends_on=? ORDER BY d.num", (did,))]
        return {"depends_on": depends_on, "affects": affects, "outdated_by": outdated,
                "cancelled_with": self._cancelled_with(did) if row["status"] != "open" else [],
                "waiting_on": [x["decision"] for x in depends_on if x["state"] == "waiting"]
                if row["status"] == "open" else []}

    def _check_dependencies(self, did: str, space: str, specs: list[dict], applies: bool,
                            had: list[dict] = ()) -> list[dict]:
        """Validate a decision's `depends_on`. `applies`: refuse dependencies it already couldn't meet. `had`: what
        it depended on before the edit; a `when` kept as it was may name an option removed since."""
        kept = {x["decision"]: x["when"] for x in had}
        for spec in specs:
            up = spec["decision"]
            if up == did:
                raise ApiError(400, "a decision can't depend on itself")
            row = self.conn.execute("SELECT * FROM decisions WHERE id=?", (up,)).fetchone()
            if not row or row["space"] != space:
                raise ApiError(404, f"no decision {up}")
            if spec["when"] and spec["when"] != kept.get(up):
                ids = {r["id"] for r in self.conn.execute("SELECT id FROM options WHERE decision_id=?", (up,))}
                unknown = [w for w in spec["when"] if w not in ids]
                if unknown:
                    raise ApiError(400, f"{up} has no option {', '.join(map(repr, unknown))}")
            if applies and self._dep_state(row, spec["when"]) == "unmet":
                raise ApiError(409, f"{up} is already {row['status']} without picking "
                                    f"{' or '.join(spec['when'])}, so this wouldn't apply")
            # Following the chain upstream must never lead back here.
            seen, todo = set(), [up]
            while todo:
                cur = todo.pop()
                if cur == did:
                    raise ApiError(400, f"depending on {up} would make a cycle")
                if cur not in seen:
                    seen.add(cur)
                    todo += [r["depends_on"] for r in self.conn.execute(
                        "SELECT depends_on FROM dependencies WHERE decision_id=?", (cur,))]
        return specs

    def _write_dependencies(self, did: str, specs: list[dict]):
        self.conn.execute("DELETE FROM dependencies WHERE decision_id=?", (did,))
        for i, spec in enumerate(specs):
            self.conn.execute(
                "INSERT INTO dependencies (decision_id, depends_on, when_selected, note, position) VALUES (?,?,?,?,?)",
                (did, spec["decision"], canonical(spec["when"]) if spec["when"] else None, spec["note"], i))

    def _restart_deadline(self, row) -> dict:
        """The due_at, due_reason and remind_at a decision gets when it becomes decidable again. It keeps its own
        deadline unless that has passed (and its reason with it) or is missing: then it gets the default one, or
        none when it's high priority."""
        due_at, reason = row["due_at"], row["due_reason"]
        if (due := parse_ts(due_at)) and due <= datetime.now(timezone.utc):
            due_at, reason = None, ""
        if due_at is None and row["priority"] != "high":
            due_at = self.default_due_at(row["space"])
        return {"due_at": due_at, "due_reason": reason, "remind_at": next_reminder(row["priority"], due_at)}

    def _unlock(self, did: str, after: str):
        """Every upstream is settled: the decision can be decided now, and its deadline starts."""
        new = self._restart_deadline(self._decision_row(did))
        self.conn.execute("UPDATE decisions SET due_at=?, due_reason=?, remind_at=?, updated_at=? WHERE id=?",
                          (*new.values(), now_iso(), did))
        self._event(did, "decision.unblocked", DEPENDENCY_ACTOR,
                    {"after": after, "due_at": new["due_at"], "due_reason": new["due_reason"]})

    def _settle_dependents(self, upstream: str, was_open: bool):
        """Bring the decisions that depend on `upstream` in line with its new status. Call inside tx().
        Open ones that no longer apply are cancelled (and so on down the chain); open ones it was holding
        back are unlocked; anything already decided is left as is and shows up as outdated."""
        up = self._decision_row(upstream)
        selected = self._picked(up)
        for dep in self.conn.execute("SELECT * FROM dependencies WHERE depends_on=?", (upstream,)).fetchall():
            did = dep["decision_id"]
            row = self._decision_row(did)
            when = json.loads(dep["when_selected"]) if dep["when_selected"] else None
            state = self._dep_state(up, when)
            change = {"decision": upstream, "status": up["status"], "selected": selected}
            if row["status"] == "resolved" or (row["status"] == "open" and state == "waiting"):
                self._event(did, "dependency.changed", DEPENDENCY_ACTOR, change)
            elif row["status"] != "open":
                continue
            elif state == "unmet":
                picked = ", ".join(selected) if selected else "nothing"
                note = (f"No longer applies: {upstream} was {up['status']}" +
                        (f" with {picked}" if up["status"] == "resolved" else
                         f", falling back on {picked}" if selected else "") +
                        f", and this only applied if it picked {' or '.join(when)}.")
                self.conn.execute("UPDATE decisions SET status='cancelled', updated_at=? WHERE id=?", (now_iso(), did))
                self._lapse(did, DEPENDENCY_ACTOR, "the decision was cancelled")
                self._event(did, "decision.cancelled", DEPENDENCY_ACTOR,
                            {"note": note, "previous_status": "open", "previous_resolution": None, "dependency": change})
                self._settle_dependents(did, was_open=True)
            elif not was_open:
                self._event(did, "dependency.changed", DEPENDENCY_ACTOR, change)
            elif not self._open_upstreams(did):
                self._unlock(did, upstream)

    def _resume_state(self, did: str, row) -> dict | None:
        """Where the requester's resumption stands for the latest thing to tell it: the resolution (or expiry) or,
        while the decision is open, the latest request to fill values in since it was (re)opened; or a comment
        sent to it after that (see `_with_comments`)."""
        if not row["resume"]:
            return None
        if row["status"] == "open":
            start = self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events WHERE decision_id=? AND "
                                      "type='decision.reopened'", (did,)).fetchone()[0]
            res = self.conn.execute(
                f"SELECT * FROM events WHERE decision_id=? AND type IN ({','.join('?' * len(FILL_TRIGGERS))}) "
                "AND seq>? ORDER BY seq DESC LIMIT 1", (did, *FILL_TRIGGERS, start)).fetchone()
        else:
            closed = self.conn.execute("SELECT MAX(seq) FROM events WHERE decision_id=? AND type=?",
                                       (did, TERMINAL_EVENTS.get(row["status"]))).fetchone()[0]
            start = closed or 0
            trigger = RESUME_TRIGGERS[row["status"]]
            if row["status"] == "cancelled" and not self._told_cancelled(did, row):
                trigger = None
            # A resolution that silenced the resumer doesn't count: the state is that of the one before.
            res = trigger and next((ev for ev in self.conn.execute(
                "SELECT * FROM events WHERE decision_id=? AND type=? ORDER BY seq DESC", (did, trigger))
                if "resumer" not in json.loads(ev["data"]).get("silenced", ())), None)
        state = self._wake_state("decision_id", did, res["type"], res["seq"], res["ts"]) if res else {"status": "armed"}
        resume = json.loads(row["resume"])
        if res and (w := self._holding_wait(did, resume, res["type"], res["seq"])):
            state = self._held_state(state, w)
        return self._with_comments("decision_id", did, state, start,
                                   resume["session_id"] if row["status"] == "open" else None,
                                   answered=resume["session_id"], wakes=row["status"] != "open")

    def _told_cancelled(self, did: str, row) -> bool:
        """Whether a cancelled decision wakes the session that asked it: when a decision it depended on cancelled it,
        and another session asked that one. If it asked both, how that one went tells it this too (`cancelled_with`)."""
        ev = self._cancelled_by(did)
        return bool(ev) and self._others(ev["decision"], row)

    def _cancelled_by(self, did: str) -> dict | None:
        """What a dependency did to cancel a decision, {decision, status, selected}, if that's what did it last."""
        ev = self.conn.execute("SELECT actor, data FROM events WHERE decision_id=? AND type='decision.cancelled' "
                               "ORDER BY seq DESC LIMIT 1", (did,)).fetchone()
        return json.loads(ev["data"]).get("dependency") if ev and ev["actor"] == DEPENDENCY_ACTOR else None

    def _others(self, upstream: str, row) -> bool:
        """Whether another session than the one that asked `row` asked the decision it depends on, or none did."""
        session = lambda r: (json.loads(r["resume"] or "null") or {}).get("session_id")
        return session(self._decision_row(upstream)) != session(row)

    def _cancelled_with(self, did: str) -> list[dict]:
        """The decisions that depended on this one and that how it went cancelled, and those they cancelled in turn."""
        out, up = [], self._decision_row(did)
        for r in self.conn.execute("SELECT d.id, d.title, x.when_selected FROM dependencies x JOIN decisions d ON d.id = "
                                   "x.decision_id WHERE x.depends_on=? AND d.status='cancelled' AND x.when_selected IS NOT "
                                   "NULL ORDER BY d.num", (did,)).fetchall():
            if self._dep_state(up, json.loads(r["when_selected"])) == "unmet" and \
                    (self._cancelled_by(r["id"]) or {}).get("decision") == did:
                out += [{"decision": r["id"], "title": r["title"]}, *self._cancelled_with(r["id"])]
        return list({x["decision"]: x for x in out}.values())

    def _resumed(self, col: str, subject: str, trigger_seq: int):
        """The latest report on waking the session for event `trigger_seq`: a `resume.*` after it that names it
        (or names none: reports from before they did, and a person's)."""
        # A wait's reports name it in their data: events have no column for waits.
        where = ("decision_id IS NULL AND goal_id IS NULL AND json_extract(data, '$.wait')=?" if col == "wait"
                 else f"{col}=?")
        for ev in self.conn.execute(f"SELECT * FROM events WHERE {where} AND type LIKE 'resume.%' AND seq>? "
                                    "ORDER BY seq DESC", (subject, trigger_seq)).fetchall():
            if json.loads(ev["data"]).get("trigger_seq", trigger_seq) == trigger_seq:
                return ev
        return None

    def _wake_state(self, col: str, subject: str, trigger: str, seq: int, since: str) -> dict:
        """`pending` until a `resume.*` reports on waking the session for the trigger event, then that report;
        `pending` again, with `requested`, after someone asked for it to be woken again (`resume.requested`)."""
        state = {"status": "pending", "trigger": trigger, "trigger_seq": seq, "since": since}
        if ev := self._resumed(col, subject, seq):
            if ev["type"] == "resume.requested":
                # Someone asked for it to be woken again with this news: due again, from then.
                note = json.loads(ev["data"]).get("note")
                state |= {"since": ev["ts"], "requested": {"actor": ev["actor"], "ts": ev["ts"]}
                          | ({"note": note} if note else {})}
            else:
                state |= {"status": ev["type"].split(".", 1)[1], "since": ev["ts"], "actor": ev["actor"],
                          "detail": json.loads(ev["data"])}
                if state["status"] == "started" and (p := self._run_progress(subject, state["detail"].get("pid"))):
                    state["progress"] = p
        return state

    def _run_progress(self, subject: str, pid) -> dict | None:
        """What the run that's waking the session for `subject` (process `pid`) says it's doing, as its resumer's
        last heartbeat told: {"at", "said", "doing", "waiting", "reported"}. None if no heartbeat told lately."""
        p = next((p for (_, s), p in self.run_progress.items() if s == subject and p["pid"] == pid), None)
        if not p or time.time() - p["ts"] > RUN_PROGRESS_TTL:
            return None
        return {k: v for k, v in p.items() if k not in ("pid", "ts")}

    def _with_comments(self, col: str, subject: str, state: dict, after: int, upstream_for: str | None = None,
                       answered: str | None = None, wakes: bool = True) -> dict:
        """A comment sent to the agent (`*.told`) since `after`, and after what `state` is about, is the latest
        thing to wake its session with; so is an edit to a decision it depends on (`dependency.edited`), with
        `upstream_for` the session to tell (None: not while it's closed), except an edit that session made itself.
        What it hadn't been woken with yet comes along (`also`), so one wake-up tells it everything. `comments`
        and `updates`: what was sent to it, and the edits upstream, that it hasn't heard since it was last woken
        (or a live wait was left to hear it), while it's still to be woken.
        The user's answer to what it asked to be allowed (`answered`: the session) wakes it too, or while its decision
        is open (`wakes` False), waits for that; `permissions`: the answers it hasn't heard, and what lapsed."""
        types = ("decision.told", "goal.told", *((UPSTREAM_EDITED,) if upstream_for else ()),
                 *PERMISSION_ANSWERS, "permissions.lapsed")
        def own(r):  # not news for this session
            data = json.loads(r["data"])
            return (r["type"] == UPSTREAM_EDITED and data.get("session") == upstream_for) or (
                r["type"].startswith("permissions.") and data.get("session_id") not in (None, answered)) or (
                r["type"] == "permissions.lapsed" and data["because"] not in UNANSWERED)
        quiet = lambda r: r["type"] == "permissions.lapsed" or (r["type"] in PERMISSION_ANSWERS and not wakes)
        rows = lambda lo, hi=None: [r for r in self.conn.execute(
            f"SELECT * FROM events WHERE {col}=? AND type IN ({','.join('?' * len(types))}) AND seq>?"
            + (" AND seq<=?" if hi is not None else "") + " ORDER BY seq",
            (subject, *types, lo, *((hi,) if hi is not None else ()))) if not own(r)]
        told = ([r for r in rows(max(after, state.get("trigger_seq") or 0)) if not quiet(r)] or [None])[-1]
        if told:
            earlier = state
            state = self._wake_state(col, subject, told["type"], told["seq"], told["ts"])
            if earlier["status"] in WAKE_DUE:
                state["also"] = {k: earlier[k] for k in ("trigger", "trigger_seq", "failures", "max_failures")
                                 if k in earlier}
            elif earlier["status"] == "held":  # a wait tells it that news with the rest, not this wake-up
                state["held"] = earlier["wait"]["id"]
        if state["status"] in WAKE_DUE:
            heard = self.conn.execute(
                f"SELECT COALESCE(MAX(seq), 0) FROM events WHERE {col}=? AND seq<? AND type IN "
                "('resume.started', 'resume.queued', 'resume.manual', 'resume.skipped')", (subject, state["trigger_seq"])).fetchone()[0]
            unheard = rows(heard, state["trigger_seq"])
            if comments := [{"seq": r["seq"], "ts": r["ts"], "actor": r["actor"], "text": json.loads(r["data"])["text"]}
                            for r in unheard if r["type"] in TOLD_EVENTS]:
                state["comments"] = comments
            if answers := [{"type": r["type"], "seq": r["seq"], "ts": r["ts"], "actor": r["actor"]} | json.loads(r["data"])
                           for r in unheard if r["type"].startswith("permissions.")]:
                state["permissions"] = answers
            if updates := [{"seq": r["seq"], "ts": r["ts"]} | json.loads(r["data"])
                           for r in unheard if r["type"] == UPSTREAM_EDITED]:
                state["updates"] = [{k: v for k, v in u.items() if k != "session"} for u in updates]
        return state

    @staticmethod
    def _sub_dict(row, reveal_secret=False) -> dict:
        out = {
            "id": row["id"],
            "space": row["space"],
            "decision_id": row["decision_id"],
            "url": row["url"],
            "events": json.loads(row["events"]),
            "require_ack": None if row["require_ack"] is None else bool(row["require_ack"]),
            "max_attempts": row["max_attempts"],
            "refire_interval": row["refire_interval"],
            "active": bool(row["active"]),
            "description": row["description"],
            "created_at": row["created_at"],
        }
        if reveal_secret:
            out["secret"] = row["secret"]
        return out

    # ------------------------------------------------------------------ decisions

    def create_decision(self, body: dict, actor: str, scope: Scope = ALL) -> tuple[dict, bool]:
        title = _req_str(body, "title")
        key = _opt_type(body, "idempotency_key", str)
        space = self._space_for(scope, body.get("space"))
        with self.tx():
            if key:
                existing = self.conn.execute(
                    "SELECT id FROM decisions WHERE space=? AND idempotency_key=?", (space, key)).fetchone()
                if existing:
                    return self._decision_dict(existing["id"]), False
            num = (self.conn.execute("SELECT COALESCE(MAX(num), 0) + 1 FROM decisions").fetchone()[0])
            did = f"D-{num}"
            ts = now_iso()
            min_select = _opt_type(body, "min_select", int, 1)
            # Absent max_select means "pick one"; explicit null means unlimited.
            max_select = _opt_type(body, "max_select", int, None) if "max_select" in body else 1
            self._check_select_bounds(min_select, max_select)
            defs = self._clean_defs(_opt_type(body, "attributes", dict, {}))
            shown, files = visuals(body.get("visuals"))
            deps = self._check_dependencies(did, space, _dependencies(body.get("depends_on", [])), applies=True)
            goals = self._check_goals(_goal_ids(body.get("goals", []), "goals"), space)
            resume, more = self._leashed(_resume(body.get("resume")))
            priority = _priority(_opt_type(body, "priority", str, "normal"))
            due_reason = _opt_type(body, "due_reason", str, "").strip()
            # The clock starts once it can be decided, not while it waits on another decision.
            waiting = any(self.conn.execute("SELECT status FROM decisions WHERE id=?", (x["decision"],))
                          .fetchone()["status"] == "open" for x in deps)
            if body.get("due_at") is not None:
                due_at = _due_at(body["due_at"])
                if not due_reason:
                    raise ApiError(400, NEEDS_REASON)
            elif due_reason:
                raise ApiError(400, "due_reason says why there's a due_at: give that too")
            else:
                due_at = None if waiting or priority == "high" else self.default_due_at(space)
            fallback = _fallback(body.get("fallback"))
            self.conn.execute(
                """INSERT INTO decisions (id, num, space, title, context, source, min_select, max_select,
                   attribute_defs, links, issues, tags, metadata, due_at, idempotency_key, created_at, updated_at,
                   resume, visuals, priority, due_reason, fallback, remind_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (did, num, space, title, _opt_type(body, "context", str, ""),
                 _opt_type(body, "source", str, actor), min_select, max_select, canonical(defs),
                 canonical(_links(body.get("links"))), canonical(_issues(body.get("issues") or [])),
                 canonical(_opt_type(body, "tags", list, [])),
                 canonical(_opt_type(body, "metadata", dict, {})), due_at,
                 key, ts, ts, canonical(resume) if resume else None, canonical(shown),
                 priority, due_reason, canonical(fallback) if fallback else None,
                 None if waiting else next_reminder(priority, due_at)),
            )
            self._store_files(files)
            self._write_dependencies(did, deps)
            self._write_decision_goals(did, goals)
            self._insert_options(did, _opt_type(body, "options", list, []), actor)
            self._check_fallback(did, fallback)
            hooks = body.get("webhooks") or ([body["webhook"]] if body.get("webhook") else [])
            created_subs = [self._create_sub(h, did, space) for h in hooks]
            self._event(did, "decision.created", actor, {"decision": self._decision_dict(did)})
            self._ask_more(did, resume, more, actor)
            out = self._decision_dict(did)
            # Secrets are only ever revealed in the response that created them.
            out["webhooks"] = created_subs
            return out, True

    def _check_fallback(self, did: str, fallback: dict | None, adding=()):
        """The option to fall back on has to be one of the decision's, or of those being added to it."""
        ids = {*self._option_labels(did), *(str(o["id"]) for o in adding if isinstance(o, dict) and o.get("id") is not None)}
        if fallback and fallback["option"] and fallback["option"] not in ids:
            raise ApiError(400, f"the fallback {fallback['option']!r} isn't one of the options ({', '.join(sorted(ids)) or 'none'})")

    @staticmethod
    def _check_select_bounds(min_select, max_select):
        if min_select < 0:
            raise ApiError(400, "min_select must be >= 0")
        if max_select is not None and max_select < max(min_select, 1):
            raise ApiError(400, "max_select must be >= min_select and >= 1 (or null for unlimited)")

    @staticmethod
    def _clean_defs(defs: dict) -> dict:
        out = {}
        for k, v in defs.items():
            if isinstance(v, str):
                v = {"description": v}
            if not isinstance(v, dict):
                raise ApiError(400, f"attribute definition for {k!r} must be an object or a string")
            out[str(k)] = v
        return out

    def get_decision(self, raw_id: str, scope: Scope = ALL) -> dict:
        did = norm_id(raw_id)
        with self.lock:
            return self._decision_dict(did, self._decision_row(did, scope))

    def list_decisions(self, status=None, q=None, tag=None, source=None, space=None, limit=100, offset=0,
                       scope: Scope = ALL, resume=None) -> list[dict]:
        """`resume`: `none` for those with no session to resume, `any` for those with one, or an agent's name
        for those that resume a session of that agent."""
        if status and status not in (*STATUSES, "all"):
            raise ApiError(400, f"unknown status {status!r}: it's one of {', '.join(STATUSES)}, or all")
        cond, args = scope.where("space")
        sql = "SELECT * FROM decisions WHERE 1=1" + cond
        if space:
            sql += " AND space=?"
            args.append(space)
        if status and status != "all":
            sql += " AND status=?"
            args.append(status)
        if source:
            sql += " AND source=?"
            args.append(source)
        if q:
            sql += " AND (title LIKE ? OR context LIKE ? OR id LIKE ?)"
            args += [f"%{q}%"] * 3
        if tag:
            sql += " AND EXISTS (SELECT 1 FROM json_each(decisions.tags) WHERE value=?)"
            args.append(tag)
        if resume == "none":
            sql += " AND resume IS NULL"
        elif resume == "any":
            sql += " AND resume IS NOT NULL"
        elif resume:
            sql += " AND json_extract(resume, '$.agent')=?"
            args.append(resume)
        sql += " ORDER BY num DESC LIMIT ? OFFSET ?"
        args += [limit, offset]
        out = []
        with self.lock:
            for row in self.conn.execute(sql, args).fetchall():
                counts = self.conn.execute(
                    "SELECT COUNT(*), SUM(excluded) FROM options WHERE decision_id=?", (row["id"],)).fetchone()
                d = self._decision_dict(row["id"], row)
                out.append({
                    k: d[k] for k in ("id", "space", "url", "title", "source", "status", "tags", "created_at",
                                      "updated_at", "resolved_at", "priority", "due_at", "due_reason", "resolution", "closed",
                                      "pending_attribute_requests", "min_select", "max_select", "resume",
                                      "resume_state", "permission_asks", "waiting_on", "outdated_by", "issues")
                } | {"option_count": counts[0], "excluded_count": counts[1] or 0,
                     "goals": [g["goal"] for g in d["goals"]]})
        return out

    def update_decision(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL, session: str | None = None) -> dict:
        """Edit fields; also `add_options` (as POST /options) and `remove_options` (ids), so one edit of what's
        being decided is one piece of news for the decisions that depend on it."""
        did = norm_id(raw_id)
        with self.tx():
            row = self._decision_row(did, scope)
            news = []
            # Options go before the visuals they show are removed, and are added after the visuals they show.
            for oid in _opt_type(body, "remove_options", list, []):
                news += self._remove_option(did, str(oid), actor)
            changes = {}
            sets = {}
            for field, kinds in (("title", str), ("context", str), ("source", str)):
                if field in body:
                    val = _opt_type(body, field, kinds)
                    if field == "title" and not (val or "").strip():
                        raise ApiError(400, "title cannot be empty")
                    if val != row[field]:
                        changes[field] = [row[field], val]
                        sets[field] = val
            for field, val in self._changed_deadline(did, row, body).items():
                if val != row[field]:
                    sets[field] = val
                    if field != "remind_at":  # it follows from the others
                        changes[field] = [row[field], val]
            if "fallback" in body:
                val = _fallback(body["fallback"])
                # Read again: an option removed just now takes a fallback on it along.
                old = json.loads(f) if (f := self._decision_row(did)["fallback"]) else None
                self._check_fallback(did, val, body.get("add_options") or [])
                if val != old:
                    changes["fallback"] = [old, val]
                    sets["fallback"] = canonical(val) if val else None
            for field, kinds in (("tags", list), ("metadata", dict)):
                if field in body:
                    val = _opt_type(body, field, kinds, [] if kinds is list else {})
                    old = json.loads(row[field])
                    if field == "metadata" and body.get("merge_metadata", True):
                        val = {k: v for k, v in (old | val).items() if v is not None}
                    if val != old:
                        changes[field] = [old, val]
                        sets[field] = canonical(val)
            asks_more = None
            if "resume" in body:
                val, more = self._leashed(_resume(body["resume"]))
                old = json.loads(row["resume"]) if row["resume"] else None
                asks_more = val and more and (val, more)
                if old and (not val or val["session_id"] != old["session_id"]):
                    self._lapse(did, actor, "another session is resumed for it", old["session_id"])
                if val != old:
                    changes["resume"] = [old, val]
                    sets["resume"] = canonical(val) if val else None
            if "depends_on" in body:
                old = self._dep_specs(did)
                val = self._check_dependencies(did, row["space"], _dependencies(body["depends_on"]),
                                               applies=row["status"] == "open", had=old)
                if val != old:
                    changes["depends_on"] = [old, val]
                    was_waiting = bool(self._open_upstreams(did))
                    self._write_dependencies(did, val)
            if "goals" in body:
                old = self._decision_goal_ids(did)
                val = self._check_goals(_goal_ids(body["goals"], "goals"), row["space"])
                if val != old:
                    changes["goals"] = [old, val]
                    self._write_decision_goals(did, val)
            if "links" in body:
                val, old = _links(body["links"]), json.loads(row["links"])
                if val != old:
                    changes["links"] = [old, val]
                    sets["links"] = canonical(val)
            if "issues" in body:
                val, old = _issues(body["issues"] or []), json.loads(row["issues"])
                if val != old:
                    changes["issues"] = [old, val]
                    sets["issues"] = canonical(val)
            if "visuals" in body or "remove_visuals" in body:
                old = json.loads(row["visuals"])
                new, files = self._changed_visuals(did, old, body)
                if new != old:
                    changes["visuals"] = [old, new]
                    sets["visuals"] = canonical(new)
                    self._store_files(files)
            if "attributes" in body:
                old = json.loads(row["attribute_defs"])
                new = dict(old)
                for k, v in self._clean_defs(_opt_type(body, "attributes", dict, {})).items():
                    new[k] = (old.get(k, {}) | v) if v else None
                new = {k: v for k, v in new.items() if v is not None}
                if new != old:
                    changes["attributes"] = [old, new]
                    sets["attribute_defs"] = canonical(new)
            mn = _opt_type(body, "min_select", int, row["min_select"])
            mx = (_opt_type(body, "max_select", int) if "max_select" in body else row["max_select"])
            if (mn, mx) != (row["min_select"], row["max_select"]):
                self._check_select_bounds(mn, mx)
                changes["min_select"] = [row["min_select"], mn]
                changes["max_select"] = [row["max_select"], mx]
                sets["min_select"], sets["max_select"] = mn, mx
            if changes:
                sets["updated_at"] = now_iso()
                self.conn.execute(
                    f"UPDATE decisions SET {', '.join(f'{k}=?' for k in sets)} WHERE id=?",
                    (*sets.values(), did))
                self._event(did, "decision.updated", actor, {"changes": changes})
                # Dropping the last dependency it was waiting on lets it be decided now.
                if "depends_on" in changes and row["status"] == "open" and was_waiting and not self._open_upstreams(did):
                    self._unlock(did, None)
            if asks_more:
                self._ask_more(did, *asks_more, actor)
            if body.get("add_options"):
                news += self._add_options(did, _opt_type(body, "add_options", list), actor)
            self._tell_dependents(did, actor, session, decision_edit_diff(changes) + news)
            return self._decision_dict(did)

    def _changed_deadline(self, did: str, row, body: dict) -> dict:
        """The priority, due_at, due_reason and remind_at after an edit. What holds afterwards: a high-priority
        decision has a deadline only with a reason for it (a best-before), and a normal one always has one, unless
        the space has no default. Moving a deadline later needs no reason; a sooner one does."""
        if not {"priority", "due_at", "due_reason"} & set(body):
            return {}
        priority = _priority(_opt_type(body, "priority", str, row["priority"]))
        due_at = row["due_at"]
        reason = _opt_type(body, "due_reason", str, "").strip() if "due_reason" in body else row["due_reason"]
        default = None if self._open_upstreams(did) else self.default_due_at(row["space"])
        if body.get("due_at") is not None:
            due_at = _due_at(body["due_at"])
            if not reason and (priority == "high" or row["due_at"] is None or due_at < row["due_at"]):
                raise ApiError(400, NEEDS_REASON)
        elif "due_at" in body:
            if priority != "high" and self.deadline_days_for(row["space"]) > 0:
                raise ApiError(400, "decisions can't go without a deadline; set a later due_at instead, or priority high")
            due_at, reason = None, ""
        if reason and not due_at:
            raise ApiError(400, "due_reason says why there's a due_at: give that too")
        if priority == "high" and not reason:
            due_at = None
        elif priority != row["priority"] and due_at is None:
            due_at = default
        out = {"priority": priority, "due_at": due_at, "due_reason": reason}
        if (priority, due_at) != (row["priority"], row["due_at"]):
            out["remind_at"] = next_reminder(priority, due_at)
        return out

    def _tell_dependents(self, did: str, actor: str, session: str | None, diff: list[str]):
        """`did` was just edited (`diff`): while it's open, each open decision that depends on it logs
        `dependency.edited` with what changed, which wakes that decision's session to check it still fits."""
        row = self._decision_row(did)
        if not diff or row["status"] != "open":
            return
        for (dep,) in self.conn.execute("SELECT decision_id FROM dependencies WHERE depends_on=? ORDER BY decision_id",
                                        (did,)).fetchall():
            if self._decision_row(dep)["status"] == "open":
                self._event(dep, UPSTREAM_EDITED, DEPENDENCY_ACTOR, {"decision": did, "title": row["title"], "by": actor,
                                                                     "diff": diff} | ({"session": session} if session else {}))

    def resolve(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        did = norm_id(raw_id)
        selected = body.get("selected", body.get("option_ids"))
        if isinstance(selected, str):
            selected = [selected]
        if not isinstance(selected, list):
            raise ApiError(400, "'selected' must be a list of option ids")
        selected = list(dict.fromkeys(str(s) for s in selected))
        silence = _opt_type(body, "silence", list, [])
        with self.tx():
            row = self._decision_row(did, scope)
            waiting = self._open_upstreams(did)
            if waiting:
                raise ApiError(409, f"{did} waits on {', '.join(waiting)}: decide that first, "
                                    f"or remove the dependency")
            silence = self._check_silence(did, silence)
            ids = {r["id"] for r in self.conn.execute("SELECT id FROM options WHERE decision_id=?", (did,))}
            unknown = [s for s in selected if s not in ids]
            if unknown:
                raise ApiError(400, f"unknown option ids: {', '.join(unknown)}")
            mn, mx = row["min_select"], row["max_select"]
            if len(selected) < mn or (mx is not None and len(selected) > mx):
                want = f"exactly {mn}" if mn == mx else f"between {mn} and {mx if mx is not None else 'any number of'}"
                raise ApiError(400, f"select {want} options (got {len(selected)})")
            ts = now_iso()
            previous = json.loads(row["resolution"]) if row["resolution"] else None
            resolution = {
                "selected": selected,
                "note": _opt_type(body, "note", str, ""),
                "filters": body.get("filters"),
                "resolved_by": actor,
                "resolved_at": ts,
            }
            self.conn.execute(
                "UPDATE decisions SET status='resolved', resolution=?, resolved_at=?, updated_at=? WHERE id=?",
                (canonical(resolution), ts, ts, did))
            data = {"resolution": resolution, "previous_status": row["status"], "previous_resolution": previous}
            if silence:
                data["silenced"] = silence
            if row["status"] == "open":
                self._lapse(did, actor, UNANSWERED[0])
            self._event(did, "decision.resolved", actor, data, ts=ts)
            if not _confirms(data):
                self._settle_dependents(did, was_open=row["status"] == "open")
            return self._decision_dict(did)

    def _check_silence(self, did: str, silence: list) -> list[str]:
        """Listeners a resolution won't notify (e.g. when fixing a typo): `resumer`, `poll:<actor>`, or the id of a
        webhook on this decision. Webhooks that hear every decision always hear it."""
        out = []
        for key in dict.fromkeys(silence):
            if not isinstance(key, str):
                raise ApiError(400, "'silence' must be a list of listener ids")
            if key != "resumer" and not (key.startswith("poll:") and len(key) > 5):
                sub = self.conn.execute("SELECT decision_id FROM subscriptions WHERE id=?", (key,)).fetchone()
                if not sub:
                    raise ApiError(400, f"no listener {key!r}")
                if sub["decision_id"] != did:
                    raise ApiError(400, f"{key} is a global webhook; it can't be silenced")
            out.append(key)
        return out

    def set_status(self, raw_id: str, status: str, note: str, actor: str, scope: Scope = ALL) -> dict:
        did = norm_id(raw_id)
        etype = {"open": "decision.reopened", "cancelled": "decision.cancelled"}[status]
        with self.tx():
            row = self._decision_row(did, scope)
            previous = json.loads(row["resolution"]) if row["resolution"] else None
            data = {"note": note, "previous_status": row["status"], "previous_resolution": previous}
            clock = {k: row[k] for k in ("due_at", "due_reason", "remind_at")}
            if status == "open":
                unmet = [x for x in self._dependency_view(did, row)["depends_on"] if x["state"] == "unmet"]
                if unmet:
                    x = unmet[0]
                    raise ApiError(409, f"{did} only applies if {x['decision']} picks {' or '.join(x['when'])}, "
                                        f"and it's {x['status']}: change {x['decision']} or remove the dependency first")
                # Reopening restarts a passed (or missing) deadline; otherwise it would expire again at once.
                new = self._restart_deadline(row)
                data |= {k: new[k] for k in ("due_at", "due_reason") if new[k] != clock[k]}
                clock = new
            self.conn.execute(
                "UPDATE decisions SET status=?, resolution=NULL, resolved_at=NULL, due_at=?, due_reason=?, remind_at=?, "
                "updated_at=? WHERE id=?", (status, *clock.values(), now_iso(), did))
            if status == "cancelled":
                self._lapse(did, actor, "the decision was cancelled")
            self._event(did, etype, actor, data)
            if status != row["status"]:
                self._settle_dependents(did, was_open=row["status"] == "open")
            return self._decision_dict(did)

    def expire_due(self) -> list[str]:
        """Close every open decision whose deadline has passed as `expired` (not `cancelled`): nobody decided in
        time. Its listeners and resumer are notified. Without a due_reason that means it didn't matter enough to
        answer; with one, only that an answer is no use any more. High priority without one has no deadline."""
        now = datetime.now(timezone.utc)
        expired = []
        with self.tx():
            for (did,) in self.conn.execute(
                    "SELECT id FROM decisions WHERE status='open' AND due_at IS NOT NULL").fetchall():
                # Re-read: expiring one can cancel or unlock others further down the list.
                row = self._decision_row(did)
                if row["status"] != "open":
                    continue
                due = parse_ts(row["due_at"])
                # A decision waiting on another can't be decided yet, so it can't run out of time either.
                if due is None or due > now or self._open_upstreams(row["id"]):
                    continue
                self.conn.execute("UPDATE decisions SET status='expired', updated_at=? WHERE id=?",
                                  (now_iso(), row["id"]))
                self._lapse(row["id"], DEADLINE_ACTOR, UNANSWERED[1])
                self._event(row["id"], "decision.expired", DEADLINE_ACTOR,
                            {"due_at": row["due_at"], "due_reason": row["due_reason"], "priority": row["priority"],
                             "fallback": self._fallback_view(row), "previous_status": "open"})
                self._settle_dependents(row["id"], was_open=True)
                expired.append(row["id"])
        return expired

    def remind_due(self) -> list[str]:
        """Log `decision.reminded` for each open decision whose next reminder is due (high priority ones), and set the
        one after. It's for the user: the GUI shows it and webhooks that ask for it hear it, but no agent is woken."""
        reminded = []
        with self.tx():
            for row in self.conn.execute("SELECT * FROM decisions WHERE status='open' AND remind_at<=? ORDER BY num",
                                         (now_iso(),)).fetchall():
                if self._open_upstreams(row["id"]):  # not the user's concern yet; unlocking sets it anew
                    continue
                self.conn.execute("UPDATE decisions SET remind_at=? WHERE id=?",
                                  (next_reminder(row["priority"], row["due_at"], 0.8), row["id"]))
                self._event(row["id"], "decision.reminded", DEADLINE_ACTOR,
                            {"due_at": row["due_at"], "due_reason": row["due_reason"]})
                reminded.append(row["id"])
        return reminded

    def comment(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """A comment on the decision as a whole: sent to the agent (`decision.told`), or with `quiet`, kept here
        and nobody told (`decision.commented`)."""
        did = norm_id(raw_id)
        text, quiet = _req_str(body, "text"), _opt_type(body, "quiet", bool, False)
        etype = "decision.commented" if quiet else "decision.told"
        with self.tx():
            self._decision_row(did, scope)
            self._touch(did)
            seq = self._event(did, etype, actor, {"text": text})
        return {"seq": seq, "type": etype, "text": text, "actor": actor}

    def comment_goal(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """A comment on the goal as a whole, like `comment`: sent to its steward, and to
        whoever waits on the goal (`goal.told`), or kept quiet (`goal.commented`)."""
        gid = norm_goal_id(raw_id)
        text, quiet = _req_str(body, "text"), _opt_type(body, "quiet", bool, False)
        etype = "goal.commented" if quiet else "goal.told"
        with self.tx():
            self._goal_row(gid, scope)
            self.conn.execute("UPDATE goals SET updated_at=? WHERE id=?", (now_iso(), gid))
            seq = self._event(None, etype, actor, {"text": text}, goal_id=gid)
        return {"seq": seq, "type": etype, "text": text, "actor": actor}

    # ------------------------------------------------------------------ goals

    def _goal_row(self, gid: str, scope: Scope = ALL):
        row = self.conn.execute("SELECT * FROM goals WHERE id=?", (gid,)).fetchone()
        if not row or not scope.allows(row["space"]):
            raise ApiError(404, f"no goal {gid}")
        return row

    def _goal_ref(self, gid: str) -> dict:
        row = self.conn.execute("SELECT title, status FROM goals WHERE id=?", (gid,)).fetchone()
        return {"goal": gid, "title": row["title"], "status": row["status"]}

    def _decision_goal_ids(self, did: str) -> list[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT goal_id FROM decision_goals WHERE decision_id=? ORDER BY position", (did,))]

    def _serves_ids(self, gid: str) -> list[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT serves FROM goal_links WHERE goal_id=? ORDER BY position", (gid,))]

    def _check_goals(self, ids: list[str], space: str) -> list[str]:
        """Goals a decision works toward, or a goal serves: they exist, in the same space."""
        for gid in ids:
            row = self.conn.execute("SELECT space FROM goals WHERE id=?", (gid,)).fetchone()
            if not row or row["space"] != space:
                raise ApiError(404, f"no goal {gid}")
        return ids

    def _check_serves(self, gid: str, space: str, ids: list[str]) -> list[str]:
        self._check_goals(ids, space)
        for up in ids:
            if up == gid:
                raise ApiError(400, "a goal can't serve itself")
            # Following what it serves upward must never lead back here.
            seen, todo = set(), [up]
            while todo:
                cur = todo.pop()
                if cur == gid:
                    raise ApiError(400, f"serving {up} would make a cycle: {up} already serves {gid}")
                if cur not in seen:
                    seen.add(cur)
                    todo += self._serves_ids(cur)
        return ids

    def _write_decision_goals(self, did: str, ids: list[str]):
        self.conn.execute("DELETE FROM decision_goals WHERE decision_id=?", (did,))
        self.conn.executemany("INSERT INTO decision_goals (decision_id, goal_id, position) VALUES (?,?,?)",
                              [(did, gid, i) for i, gid in enumerate(ids)])

    def _write_serves(self, gid: str, ids: list[str]):
        self.conn.execute("DELETE FROM goal_links WHERE goal_id=?", (gid,))
        self.conn.executemany("INSERT INTO goal_links (goal_id, serves, position) VALUES (?,?,?)",
                              [(gid, up, i) for i, up in enumerate(ids)])

    def _outcome(self, row) -> list[str]:
        """Labels of what a decision came out as: what was picked or, when it expired, the fallback."""
        labels = dict(self.conn.execute("SELECT id, label FROM options WHERE decision_id=?", (row["id"],)).fetchall())
        return [labels.get(s, s) for s in self._picked(row)]

    def _goal_dict(self, gid: str, row=None) -> dict:
        row = row or self._goal_row(gid)
        subgoals = [{"goal": r["id"], "title": r["title"], "status": r["status"]} for r in self.conn.execute(
            "SELECT g.* FROM goal_links l JOIN goals g ON g.id = l.goal_id WHERE l.serves=? ORDER BY g.num", (gid,))]
        decisions = [{"decision": r["id"], "title": r["title"], "status": r["status"], "outcome": self._outcome(r),
                      "waiting_on": self._open_upstreams(r["id"]) if r["status"] == "open" else []}
                     for r in self.conn.execute(
                         "SELECT d.* FROM decision_goals x JOIN decisions d ON d.id = x.decision_id "
                         "WHERE x.goal_id=? ORDER BY d.num", (gid,))]
        proof = self._proof_view(gid, row)
        return {
            "id": row["id"],
            "space": row["space"],
            "url": f"{self.cfg.public_url}/g/{row['id']}",
            "kind": row["kind"],
            "title": row["title"],
            "description": row["description"],
            "status": row["status"],
            "status_note": row["status_note"],
            "issues": json.loads(row["issues"]),
            "tags": json.loads(row["tags"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "closed_at": row["closed_at"],
            "steward": (steward := json.loads(row["steward"]) if row["steward"] else None),
            "steward_command": manual_command(steward),
            "steward_state": self._steward_state(gid, row, proof),
            "leash": self._leash_ref(steward),
            "permission_asks": self._asks(gid, proof),
            "proof": proof,
            "standard": self._standard_view(gid, row, proof),
            "serves": [self._goal_ref(up) for up in self._serves_ids(gid)],
            "subgoals": subgoals,
            "decisions": decisions,
            "waits": self._waits_for(gid),
        }

    def create_goal(self, body: dict, actor: str, scope: Scope = ALL) -> dict:
        title = _req_str(body, "title")
        space = self._space_for(scope, body.get("space"))
        kind = _opt_type(body, "kind", str, "outcome")
        if kind not in GOAL_KINDS:
            raise ApiError(400, f"kind must be one of {', '.join(GOAL_KINDS)}")
        status = _opt_type(body, "status", str, "active")
        if status not in KIND_STATUSES[kind]:
            raise ApiError(400, f"{'an' if kind == 'outcome' else 'a'} {kind}'s status is one of {', '.join(KIND_STATUSES[kind])}")
        steward = _resume(body.get("steward"))
        with self.tx():
            steward, more = self._leashed(steward)
            num = self.conn.execute("SELECT COALESCE(MAX(num), 0) + 1 FROM goals").fetchone()[0]
            gid, ts = f"G-{num}", now_iso()
            serves = self._check_serves(gid, space, _goal_ids(body.get("serves", []), "serves"))
            self.conn.execute(
                """INSERT INTO goals (id, num, space, title, description, status, status_note, issues, tags,
                   created_at, updated_at, closed_at, kind, condition, steward) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (gid, num, space, title, _opt_type(body, "description", str, ""), status,
                 _opt_type(body, "note", str, ""), canonical(_issues(body.get("issues") or [])),
                 canonical(_opt_type(body, "tags", list, [])), ts, ts,
                 None if status == "active" else ts, kind, "unchecked" if kind == "standard" else None,
                 canonical(steward) if steward else None))
            self._write_serves(gid, serves)
            self._event(None, "goal.created", actor, {"goal": self._goal_dict(gid)}, goal_id=gid)
            self._ask_more(gid, steward, more, actor)
            return self._goal_dict(gid)

    def get_goal(self, raw_id: str, scope: Scope = ALL) -> dict:
        gid = norm_goal_id(raw_id)
        with self.lock:
            return self._goal_dict(gid, self._goal_row(gid, scope))

    def list_goals(self, status=None, space=None, tag=None, kind=None, scope: Scope = ALL) -> list[dict]:
        cond, args = scope.where("space")
        sql = "SELECT * FROM goals WHERE 1=1" + cond
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        if space:
            sql += " AND space=?"
            args.append(space)
        if tag:
            sql += " AND EXISTS (SELECT 1 FROM json_each(goals.tags) WHERE value=?)"
            args.append(tag)
        if status and status != "all":
            sql += " AND status=?"
            args.append(status)
        out = []
        with self.lock:
            for row in self.conn.execute(sql + " ORDER BY num", args).fetchall():
                n = self.conn.execute(
                    "SELECT COUNT(*) AS total, COALESCE(SUM(d.status='open'), 0) AS open, "
                    "COALESCE(SUM(d.status='resolved'), 0) AS resolved "
                    "FROM decision_goals x JOIN decisions d ON d.id = x.decision_id WHERE x.goal_id=?",
                    (row["id"],)).fetchone()
                p = self._proof_view(row["id"], row)
                steward = json.loads(row["steward"]) if row["steward"] else None
                out.append({k: row[k] for k in ("id", "space", "kind", "condition", "title", "status", "status_note",
                                                "created_at", "updated_at", "closed_at")} | {
                    "url": f"{self.cfg.public_url}/g/{row['id']}", "tags": json.loads(row["tags"]),
                    "issues": json.loads(row["issues"]),
                    "serves": self._serves_ids(row["id"]),
                    "proof": p and {
                        "hash": p["hash"], "machine": p["machine"], "every": p.get("every"),
                        "agreed": bool(p["agreed"]), "ready": bool(p["ready"]), "proposed_at": p["proposed_at"],
                        "ready_at": p["ready"] and p["ready"]["at"], "busy": p["busy"],
                        "judged": p["judged"], "awaiting_verdict": p["awaiting_verdict"], "wrong_proof": p["wrong_proof"],
                        # Since when it's been waiting for the user's verdict.
                        "verdict_since": (p["run"]["since"] if p["run"] and p["run"]["status"] == "ran"
                                          else p["ready"]["at"]) if p["awaiting_verdict"] else None,
                        # A run of an earlier version says nothing about this one.
                        "proved": _proved(p),
                        "run": p["run"] and p["run"]["status"]},
                    # Who hears what happens to it, and where waking them stands. None: nobody.
                    "steward": steward and {"agent": steward["agent"], "machine": steward["machine"],
                                            "session_id": steward["session_id"],
                                            "status": self._steward_state(row["id"], row, p)["status"]},
                    "standard": self._standard_view(row["id"], row, p),
                    "permission_asks": self._asks(row["id"], p),
                    "decisions": {"total": n["total"], "open": n["open"], "resolved": n["resolved"]}})
        return out

    def update_goal(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """Edit fields (one `goal.updated`) and/or change `status` with an optional `note` (`goal.achieved`,
        `goal.abandoned`, `goal.reactivated`)."""
        gid = norm_goal_id(raw_id)
        with self.tx():
            row = self._goal_row(gid, scope)
            changes, sets = {}, {}
            for field in ("title", "description"):
                if field in body:
                    val = _opt_type(body, field, str) or ""
                    if field == "title" and not val.strip():
                        raise ApiError(400, "title cannot be empty")
                    if val != row[field]:
                        changes[field], sets[field] = [row[field], val], val
            if "tags" in body:
                val, old = _opt_type(body, "tags", list, []), json.loads(row["tags"])
                if val != old:
                    changes["tags"], sets["tags"] = [old, val], canonical(val)
            if "issues" in body:
                val, old = _issues(body["issues"] or []), json.loads(row["issues"])
                if val != old:
                    changes["issues"], sets["issues"] = [old, val], canonical(val)
            if "serves" in body:
                old = self._serves_ids(gid)
                val = self._check_serves(gid, row["space"], _goal_ids(body["serves"], "serves"))
                if val != old:
                    changes["serves"] = [old, val]
                    self._write_serves(gid, val)
            kind = _opt_type(body, "kind", str, row["kind"])
            if kind not in GOAL_KINDS:
                raise ApiError(400, f"kind must be one of {', '.join(GOAL_KINDS)}")
            if kind != row["kind"]:
                # An outcome's proof and a standard's check are agreed on for different things.
                if row["proof"] or row["status"] != "active":
                    raise ApiError(409, f"{gid} can only become a{'' if kind == 'standard' else 'n'} {kind} while it's "
                                        "active and has no proof: remove the proof first")
                changes["kind"] = [row["kind"], kind]
                sets |= {"kind": kind, "condition": "unchecked" if kind == "standard" else None}
            status = _opt_type(body, "status", str, row["status"])
            if status not in KIND_STATUSES[kind]:
                raise ApiError(400, f"{'an' if kind == 'outcome' else 'a'} {kind}'s status is one of {', '.join(KIND_STATUSES[kind])}")
            note = _opt_type(body, "note", str, "")
            ts = now_iso()
            if status != row["status"]:
                sets |= {"status": status, "status_note": note, "closed_at": None if status == "active" else ts}
            if sets or changes:
                sets["updated_at"] = ts
                self.conn.execute(f"UPDATE goals SET {', '.join(f'{k}=?' for k in sets)} WHERE id=?",
                                  (*sets.values(), gid))
            if changes:
                self._event(None, "goal.updated", actor, {"changes": changes}, goal_id=gid)
            if status != row["status"]:
                self._lapse(gid, actor, f"the goal is {status}")
                self._event(None, GOAL_EVENTS[status], actor, {"note": note, "previous_status": row["status"]},
                            goal_id=gid)
                # Abandoning it took back the run that was asked for. One that was achieved isn't proved again
                # by itself: that would achieve it again at once, and whoever reopened it says it wasn't.
                if status == "active" and row["status"] == "abandoned" and row["proof"] and kind == "outcome":
                    if not _proved(self._proof_view(gid, self._goal_row(gid))):
                        self._run_when_due(gid, actor)
            return self._goal_dict(gid)

    # ------------------------------------------------------------------ proof: showing a goal was achieved

    def _proof_run(self, gid: str) -> dict | None:
        """The latest time the proof was asked for, and how far it got. None when that was taken back before a resumer
        started it (`PROOF_REQUEST_DROPS`)."""
        req = self.conn.execute(
            "SELECT * FROM events WHERE goal_id=? AND type='proof.requested' ORDER BY seq DESC LIMIT 1", (gid,)).fetchone()
        if not req:
            return None
        run = {"status": "requested", "seq": req["seq"], "hash": json.loads(req["data"])["hash"],
               "requested_by": req["actor"], "requested_at": req["ts"], "since": req["ts"], "detail": {}}
        for ev in self.conn.execute(
                f"SELECT * FROM events WHERE goal_id=? AND seq>? AND type IN ({','.join('?' * len(PROOF_RUN_EVENTS))}) "
                "ORDER BY seq", (gid, req["seq"], *(f"proof.{k}" for k in PROOF_RUN_EVENTS))).fetchall():
            run |= {"status": ev["type"].split(".", 1)[1], "since": ev["ts"], "detail": json.loads(ev["data"]),
                    "event_seq": ev["seq"]}
            # A judged proof's result (output, and the visuals it made), kept through the verdict that follows.
            if run["status"] == "ran":
                run["ran"] = {"seq": ev["seq"], "at": ev["ts"], "by": ev["actor"], "detail": run["detail"]}
        if run["status"] == "requested" and self.conn.execute(
                f"SELECT 1 FROM events WHERE goal_id=? AND seq>? AND type IN ({','.join('?' * len(PROOF_REQUEST_DROPS))}) "
                "LIMIT 1", (gid, req["seq"], *PROOF_REQUEST_DROPS)).fetchone():
            return None
        return run

    def _proof_failures(self, gid: str) -> int:
        """`proof.failed` in a row: since the proof last passed or was proposed anew."""
        return self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE goal_id=? AND type='proof.failed' AND seq > COALESCE((SELECT MAX(seq) "
            "FROM events WHERE goal_id=? AND type IN ('proof.passed', 'proof.proposed', 'proof.changed')), 0)",
            (gid, gid)).fetchone()[0]

    # ------------------------------------------------------------------ the steward: who hears what happens to a goal

    def _steward_state(self, gid: str, row, proof: dict | None) -> dict | None:
        """Where waking the goal's steward stands for the latest thing to tell it: that the user agreed to the proof,
        or how its latest run went; that they appointed it; or a comment sent to it after that (see
        `_with_comments`). Mirrors `_resume_state`: `pending` until a `resume.*` event reports on the trigger;
        `capped` when the proof has failed too many times in a row for the agent to be woken again."""
        if not row["steward"]:
            return None
        steward = json.loads(row["steward"])
        state = self._proof_news_state(gid, proof, steward) if proof else {"status": "armed"}
        since = self._latest(gid, ("steward.set", APPOINTED))
        if since and since["seq"] > (state.get("trigger_seq") or 0):
            # It came after that news, and knows it: a session that takes a goal on reads where it stands, and one
            # the user appoints is told when it starts.
            state = (self._wake_state("goal_id", gid, APPOINTED, since["seq"], since["ts"])
                     if since["type"] == APPOINTED and steward.get("appointed") else {"status": "armed"})
        # A comment nobody heard yet is for whoever is the steward now. Until there were stewards, one from before a
        # session came to own the goal's proof (events that name it as `resume`) was for nobody.
        owned = self.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM events WHERE goal_id=? AND type IN ('proof.proposed', 'proof.retargeted') "
            "AND COALESCE(json_extract(data, '$.resume'), json_extract(data, '$.proof.resume')) IS NOT NULL",
            (gid,)).fetchone()[0]
        return self._with_comments("goal_id", gid, state, owned, answered=steward["session_id"])

    def _write_steward(self, gid: str, row, steward: dict | None, actor: str):
        """Make a session the goal's steward (`steward.set`), or record it anew with other directories or permissions
        (`steward.updated`). Nothing when it's all as it was."""
        old = json.loads(row["steward"]) if row["steward"] else None
        same = old and steward and old["session_id"] == steward["session_id"]
        if old and steward and old.get("appointed") and not same and self._is_appointed(gid, old, steward):
            steward = steward | {"started_as": old["session_id"]}
        steward, more = self._leashed(steward, gid)
        if steward and steward != old:
            if old and not same:
                self._lapse(gid, actor, "another session took the goal on", old["session_id"])
            self.conn.execute("UPDATE goals SET steward=?, updated_at=? WHERE id=?", (canonical(steward), now_iso(), gid))
            self._event(None, "steward.updated" if same else "steward.set", actor, {"steward": steward} | (
                {"previous": old["session_id"]} if old and not same else {}), goal_id=gid)
        self._ask_more(gid, steward, more, actor)

    # ------------------------------------------------------------------ what an unattended session may do

    def _leash(self, session_id: str | None) -> dict | None:
        row = session_id and self.conn.execute("SELECT * FROM leashes WHERE session_id=?", (session_id,)).fetchone()
        return dict(row) | {"given": json.loads(row["given"])} if row else None

    def _leash_ref(self, target: dict | None) -> dict | None:
        """Why the session `target` may do only what the user agreed to: {goal, kind}. None when nobody has to."""
        x = target and self._leash(target["session_id"])
        return {"goal": x["goal_id"], "kind": x["kind"]} if x else None

    def _put_leash(self, session_id: str, gid: str, kind: str, given: dict, started_as: str | None = None):
        self.conn.execute("INSERT OR REPLACE INTO leashes (session_id, goal_id, kind, given, started_as) VALUES (?,?,?,?,?)",
                          (session_id, gid, kind, canonical(_given(given)), started_as))

    def _leashed(self, target: dict | None, gid: str | None = None) -> tuple[dict | None, dict | None]:
        """`target`, the session to resume, with no more than the user agreed to if it runs unattended by their leave
        (`leashes`): that holds whatever it's recorded for (another goal, a decision, a wait), and after it stepped
        down. And what it asks for besides, {wants, why}, for `_ask_more`. `appointed` is only kept for the goal it was
        appointed to (`gid`). A session that isn't in `leashes` has what it says."""
        if not target:
            return None, None
        started_as, why = target.get("started_as"), _why(target.get("why"))
        target = {k: v for k, v in target.items() if k not in ("started_as", "why")}
        leash = self._leash(target["session_id"])
        if not leash and (leash := self._leash(started_as)):  # it names itself: from now on it's known by that
            self._put_leash(target["session_id"], leash["goal_id"], leash["kind"], leash["given"], started_as)
            leash["started_as"] = started_as
        if not leash:
            return target, None
        out, wants = _within(leash["given"], target)
        if wants and not why:
            raise ApiError(400, f"this session runs with nobody watching, with what the user agreed to "
                                f"({leash_words(leash['given'])}): " + (
                                    f"they appointed it {leash['goal_id']}'s steward" if leash["kind"] == "steward" else
                                    f"{leash['goal_id']} started it") + f". It can ask for more ({more_words(wants)}): say why the work "
                                "needs it, with --why \"…\", and the user answers that. Until they allow it, it goes on with "
                                "what it has")
        out |= {"session_id": target["session_id"]} | {k: target[k] for k in ("prompt",) if k in target}
        if leash["started_as"]:
            out["started_as"] = leash["started_as"]
        if leash["kind"] == "steward" and leash["goal_id"] == gid:
            out["appointed"] = True
        return out, {"wants": wants, "why": why} if wants else None

    def _place_to_ask(self, session_id: str, space: str | None = None) -> str:
        """Where the user is asked what a session wants, when it doesn't say: the goal it tends, the one it runs for
        first, or else the decision it asked last. The answer wakes the session there."""
        leash = self._leash(session_id)
        inside, args = (" AND space=?", (space,)) if space else ("", ())
        for sql, extra in (("SELECT id FROM goals WHERE status='active' AND json_extract(steward, '$.session_id')=?" + inside
                            + " ORDER BY id=? DESC, updated_at DESC", (leash["goal_id"],)),
                           ("SELECT id FROM decisions WHERE status IN ('open', 'resolved') AND json_extract(resume, "
                            "'$.session_id')=?" + inside + " ORDER BY num DESC", ())):
            if found := self.conn.execute(sql + " LIMIT 1", (session_id, *args, *extra)).fetchone():
                return found["id"]
        raise ApiError(409, "the user is asked on the page of a goal this session tends or a decision it asked, and it has "
                            "none yet. For an incident or a piece of work, create its outcome first (`decide goal create "
                            "\"…\" --serves " + leash["goal_id"] + "`): this session is then its steward, and can ask there")

    def _ask_more(self, subject: str | None, target: dict | None, more: dict | None, actor: str, space: str | None = None):
        """Ask the user to allow a session what it wants besides (`_leashed`), on `subject`, or where they'd be asked for
        it. Asking again there replaces what it asked before; the same again changes nothing."""
        if more:
            sid = target["session_id"]
            self._write_ask(subject or self._place_to_ask(sid, space), sid, more["wants"], more["why"], actor)

    def _write_ask(self, subject: str, session_id: str | None, wants: dict, why: str, actor: str):
        old = self.conn.execute("SELECT * FROM permission_asks WHERE subject=? AND session_id IS ?", (subject, session_id)).fetchone()
        if old and (json.loads(old["wants"]), old["why"]) == (wants, why):
            return
        if old:
            self.conn.execute("DELETE FROM permission_asks WHERE id=?", (old["id"],))
        aid = f"pa-{uuid.uuid4().hex[:12]}"
        self.conn.execute("INSERT INTO permission_asks VALUES (?,?,?,?,?,?,?)",
                          (aid, subject, session_id, canonical(wants), why, actor, now_iso()))
        self._on(subject, "permissions.asked", actor, {"ask": aid, "session_id": session_id, "wants": wants, "why": why}
                 | ({"replaces": old["id"]} if old else {}))

    def _on(self, subject: str, etype: str, actor: str, data: dict) -> int:
        return self._event(None, etype, actor, data, goal_id=subject) if subject.startswith("G-") else \
            self._event(subject, etype, actor, data)

    def _asks(self, subject: str, proof: dict | None = None) -> list[dict]:
        """What the user is asked to allow on a decision's or goal's page, oldest first."""
        return [self._ask_view(r, proof) for r in self.conn.execute(
            "SELECT * FROM permission_asks WHERE subject=? ORDER BY asked_at, id", (subject,)).fetchall()]

    def _ask_view(self, row, proof: dict | None = None) -> dict:
        """`has`: what the session (or, `for: start`, the sessions the standard starts) may do now. `declined`: when the
        user last said no to the same."""
        wants, sid, subject = json.loads(row["wants"]), row["session_id"], row["subject"]
        out = {"id": row["id"], "subject": subject, "subject_status": self._subject_row(subject)["status"], "for": "session" if sid else "start", "session_id": sid, "wants": wants,
               "why": row["why"], "asked_by": row["asked_by"], "asked_at": row["asked_at"]}
        if sid:
            leash = self._leash(sid)
            out |= {"has": leash["given"], "goal": leash["goal_id"]}
        else:
            proof = proof or json.loads(self._goal_row(subject)["proof"])
            out |= {"has": proof.get("start"), "goal": subject, "widened": start_widened(proof.get("start"), wants["start"]),
                    "diff": _line_diff(start_words(proof.get("start")), start_words(wants["start"]))}
        no = self.conn.execute(
            "SELECT ts, data FROM events WHERE type='permissions.declined' AND json_extract(data, '$.session_id') IS ? AND "
            "json_extract(data, '$.wants')=? AND (? IS NOT NULL OR goal_id=?) ORDER BY seq DESC LIMIT 1",
            (sid, row["wants"], sid, subject)).fetchone()
        return out | {"declined": {"at": no["ts"], "note": json.loads(no["data"]).get("note", "")} if no else None}

    def _lapse(self, subject: str, actor: str, because: str, session_id: str | None = None, start: bool = False):
        """What was asked for there and nobody answered is off (`permissions.lapsed`): all of it, what `session_id` asked
        for, or with `start`, what was asked for the sessions the standard starts."""
        cond, args = (" AND session_id IS NULL", ()) if start else (" AND session_id=?", (session_id,)) if session_id else ("", ())
        for r in self.conn.execute("SELECT * FROM permission_asks WHERE subject=?" + cond, (subject, *args)).fetchall():
            self.conn.execute("DELETE FROM permission_asks WHERE id=?", (r["id"],))
            self._on(subject, "permissions.lapsed", actor, {
                "ask": r["id"], "session_id": r["session_id"], "wants": json.loads(r["wants"]), "because": because})

    def permission_asks(self, scope: Scope = ALL) -> list[dict]:
        """Everything the user is asked to allow, oldest first."""
        with self.lock:
            rows = self.conn.execute("SELECT * FROM permission_asks ORDER BY asked_at, id").fetchall()
            return [self._ask_view(r) | {"title": subject["title"]} for r in rows
                    if scope.allows((subject := self._subject_row(r["subject"]))["space"])]

    def _subject_row(self, subject: str, scope: Scope = ALL):
        return self._goal_row(subject, scope) if subject.startswith("G-") else self._decision_row(subject, scope)

    def ask_permissions(self, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """An unattended session asks for more than the user agreed to: `{session: {session_id, agent, machine,
        permissions? (with permissions_set), allow?, add_dirs?, why}, on?}`. `on`: the goal it tends or the decision it
        asked where the user is asked; left out, `_place_to_ask`. They're told there what it has, what it wants and
        why, and the session goes on with what it has until they allow it."""
        target = _resume(body.get("session"))
        if not target:
            raise ApiError(400, "session: the one that asks ({session_id, agent, machine}); `decide permissions ask` says it")
        on = norm_subject(body["on"]) if body.get("on") else None
        with self.tx():
            if on:
                row = self._subject_row(on, scope)
                own = json.loads(row["steward" if on.startswith("G-") else "resume"] or "{}").get("session_id")
                if own != target["session_id"]:
                    raise ApiError(409, f"{on} isn't this session's, so it wouldn't be told the answer there. Leave --on out, and "
                                        "it's asked on the goal this session tends or the decision it asked")
                if row["status"] not in ("active", "open", "resolved"):
                    raise ApiError(409, f"{on} is {row['status']}: nothing is asked there any more")
            clean, more = self._leashed(target)
            if not self._leash(target["session_id"]):
                raise ApiError(409, "nobody has to allow this session more: it isn't one the user appointed or a standard started. "
                                    "Set what it's resumed with where it's recorded, with --permissions and --allow (`decide "
                                    "edit D-12 …`, `decide goal steward G-3 …`)")
            if not more:
                raise ApiError(409, f"this session has that already: {leash_words(self._leash(target['session_id'])['given'])}")
            on = on or self._place_to_ask(target["session_id"])
            self._subject_row(on, scope)
            self._ask_more(on, clean, more, actor)
            return self._ask_view(self.conn.execute("SELECT * FROM permission_asks WHERE subject=? AND session_id=?",
                                                    (on, target["session_id"])).fetchone())

    def _ask_row(self, aid: str, scope: Scope):
        row = self.conn.execute("SELECT * FROM permission_asks WHERE id=?", (aid,)).fetchone()
        if not row or not scope.allows(self._subject_row(row["subject"])["space"]):
            raise ApiError(404, f"nobody asks for {aid} any more: it was answered, asked anew, or the work moved on")
        return row

    def answer_permissions(self, aid: str, allow: bool, body: dict, actor: str, scope: Scope = ALL,
                           session: str | None = None) -> dict:
        """The user allows what an agent asked for (`permissions.allowed`), exactly that and for good, or declines it
        (`permissions.declined`), with a `note` for the agent. A session has it from its next turn, wherever it's
        recorded; a standard's sessions from the next one it starts. Returns the decision or goal it was asked on."""
        note = _opt_type(body, "note", str, "").strip()
        with self.tx():
            row = self._ask_row(aid, scope)
            subject, sid, wants = row["subject"], row["session_id"], json.loads(row["wants"])
            if session or actor == row["asked_by"]:
                raise ApiError(403, "an agent asked for this, so the user answers it, on "
                                    f"{self.cfg.public_url}/{'g' if subject.startswith('G-') else 'd'}/{subject}")
            self.conn.execute("DELETE FROM permission_asks WHERE id=?", (aid,))
            data = {"ask": aid, "session_id": sid, "wants": wants, "why": row["why"], "asked_by": row["asked_by"]} | (
                {"note": note} if note else {})
            if allow and sid:
                data["given"] = self._give(sid, wants)
            self._on(subject, "permissions.allowed" if allow else "permissions.declined", actor, data)
            if allow and not sid:
                proof = self._proof_view(subject, self._goal_row(subject))
                self._write_proof(subject, proof | {"start": wants["start"], "start_agreed": wants["start"]})
                self._event(None, "proof.retargeted", actor, {"hash": proof["hash"], "start": wants["start"], "ask": aid},
                            goal_id=subject)
            return self._goal_dict(subject) if subject.startswith("G-") else self._decision_dict(subject)

    def _give(self, sid: str, wants: dict) -> dict:
        """Give a session more, for good, everywhere it's to be resumed. Returns what it may do now."""
        leash = self._leash(sid)
        had, given = _mode(leash["given"]), _with_more(leash["given"], wants)
        self._put_leash(sid, leash["goal_id"], leash["kind"], given, leash["started_as"])
        for table, col in (("decisions", "resume"), ("goals", "steward"), ("waits", "resume")):
            for r in self.conn.execute(f"SELECT id, {col} FROM {table} WHERE json_extract({col}, '$.session_id')=?", (sid,)).fetchall():
                self.conn.execute(f"UPDATE {table} SET {col}=? WHERE id=?",
                                  (canonical(_with_more(json.loads(r[col]), wants, had)), r["id"]))
        # What it asked for elsewhere, and has now.
        for r in self.conn.execute("SELECT * FROM permission_asks WHERE session_id=?", (sid,)).fetchall():
            _, left = _within(given, json.loads(r["wants"]) | {"permissions_set": True})
            if not left:
                self._lapse(r["subject"], "permissions", "it was allowed elsewhere", sid)
        return given

    def withdraw_permissions(self, aid: str, actor: str, scope: Scope = ALL) -> dict:
        """The agent takes back what it asked for (`permissions.lapsed`)."""
        with self.tx():
            row = self._ask_row(aid, scope)
            view = self._ask_view(row)
            self._lapse(row["subject"], actor, "taken back", row["session_id"], start=not row["session_id"])
            return view

    def _is_appointed(self, gid: str, old: dict, steward: dict) -> bool:
        """Whether the session is the one the user appointed, saying who it is: an agent that names its own sessions
        (Codex) is started without the id the appointment was made with. Only the first to say so on that machine."""
        return (not takes_session_id(old["agent"]) and (old["agent"], old["machine"]) == (steward["agent"], steward["machine"])
                and self._latest(gid, ("steward.set", APPOINTED))["type"] == APPOINTED)

    def set_steward(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """An agent session takes the goal on (`{steward: {session_id, agent, machine, cwd, …}}`)."""
        gid, steward = norm_goal_id(raw_id), _resume(body.get("steward"))
        if not steward:
            raise ApiError(400, "steward: the session that takes the goal on ({session_id, agent, machine, cwd}); `decide "
                                "goal steward` records the one it runs in")
        with self.tx():
            self._write_steward(gid, self._goal_row(gid, scope), steward, actor)
            return self._goal_dict(gid)

    def appoint_steward(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL, session: str | None = None) -> dict:
        """The user asks for a new session to tend the goal, saying where it works and what it may do. The resumer on
        that machine starts it, told where the goal stands and what the user said that nobody heard. It runs
        unattended, so appointing one is the user's: an agent session can only take a goal on itself."""
        gid = norm_goal_id(raw_id)
        if session:
            raise ApiError(403, "only the user appoints a new session, on the goal's page: it would run unattended. To tend "
                                f"the goal in this session, run `decide goal steward {gid}`")
        steward = _appointment(body)
        with self.tx():
            row = self._goal_row(gid, scope)
            if row["status"] != "active":
                raise ApiError(409, f"{gid} is {row['status']}: make it active again to appoint a steward")
            old = json.loads(row["steward"]) if row["steward"] else None
            self.conn.execute("UPDATE goals SET steward=?, updated_at=? WHERE id=?", (canonical(steward), now_iso(), gid))
            if old:
                self._lapse(gid, actor, "the user appointed another steward", old["session_id"])
            self._put_leash(steward["session_id"], gid, "steward", steward)
            self._event(None, APPOINTED, actor, {"steward": steward} | ({"previous": old["session_id"]} if old else {}),
                        goal_id=gid)
            return self._goal_dict(gid)

    def remove_steward(self, raw_id: str, actor: str, scope: Scope = ALL) -> dict:
        """Nobody tends the goal any more (`steward.removed`)."""
        gid = norm_goal_id(raw_id)
        with self.tx():
            row = self._goal_row(gid, scope)
            if not row["steward"]:
                raise ApiError(409, f"{gid} has no steward")
            self.conn.execute("UPDATE goals SET steward=NULL, updated_at=? WHERE id=?", (now_iso(), gid))
            self._lapse(gid, actor, "it stepped down", json.loads(row["steward"])["session_id"])
            self._event(None, "steward.removed", actor, {"previous": json.loads(row["steward"])["session_id"]}, goal_id=gid)
            return self._goal_dict(gid)

    def steward_places(self, raw_id: str, scope: Scope = ALL) -> list[dict]:
        """Where a new steward could work, the likeliest first, for the user to pick from: where the steward it has
        works, where its proof runs, where the sessions that asked decisions toward it work, and the stewards of the
        goals it serves and those that serve it. Each {agent, machine, cwd, permissions?, why}."""
        gid = norm_goal_id(raw_id)
        with self.lock:
            row = self._goal_row(gid, scope)
            found = [(json.loads(row["steward"]), "the steward it has")] if row["steward"] else []
            if row["proof"]:
                proof = json.loads(row["proof"])
                if proof.get("start"):
                    found.append((proof["start"], "where its sessions start"))
                found.append(({"agent": (proof.get("start") or {}).get("agent") or next(iter(AGENTS)),
                               "machine": proof["machine"], "cwd": proof["cwd"]}, "where its proof runs"))
            found += [(json.loads(d["resume"]), f"{d['id']} was asked from there") for d in self.conn.execute(
                "SELECT d.* FROM decision_goals x JOIN decisions d ON d.id = x.decision_id WHERE x.goal_id=? AND "
                "d.resume IS NOT NULL ORDER BY d.num DESC LIMIT 20", (gid,))]
            found += [(json.loads(g["steward"]), f"{g['id']}'s steward works there") for g in self.conn.execute(
                "SELECT g.* FROM goals g WHERE g.steward IS NOT NULL AND g.id IN (SELECT serves FROM goal_links WHERE "
                "goal_id=? UNION SELECT goal_id FROM goal_links WHERE serves=?) ORDER BY g.num DESC", (gid, gid))]
        out = {}
        for target, why in found:
            if target.get("cwd") and target["agent"] in AGENTS:
                out.setdefault((target["agent"], target["machine"], target["cwd"]),
                               {k: target[k] for k in ("agent", "machine", "cwd", "permissions") if k in target} | {"why": why})
        return list(out.values())[:8]

    def _proof_news_state(self, gid: str, proof: dict, steward: dict) -> dict:
        run = proof["run"]
        agreed = proof.get("agreed") and self.conn.execute(
            "SELECT * FROM events WHERE goal_id=? AND type='proof.agreed' ORDER BY seq DESC LIMIT 1", (gid,)).fetchone()
        if agreed and json.loads(agreed["data"])["hash"] != proof["hash"]:
            agreed = None
        if run and run["hash"] == proof["hash"] and not (agreed and agreed["seq"] > run["seq"]):
            trigger, seq, since = f"proof.{run['status']}", run.get("event_seq"), run["since"]
        elif agreed:
            trigger, seq, since = "proof.agreed", agreed["seq"], agreed["ts"]
        else:
            trigger = None
        if trigger not in PROOF_RESUME_TRIGGERS:
            return {"status": "armed"}
        failures = self._proof_failures(gid) if trigger == "proof.failed" else 0
        state = self._wake_state("goal_id", gid, trigger, seq, since) | {
            "failures": failures, "max_failures": PROOF_RESUME_FAILURES}
        if w := self._holding_wait(gid, steward, trigger, seq):
            return self._held_state(state, w)
        if state["status"] in WAKE_DUE and failures > PROOF_RESUME_FAILURES and not state.get("requested"):
            state["status"] = "capped"
        elif state["status"] in WAKE_DUE and trigger == "proof.agreed" and proof.get("ready") \
                and not state.get("requested"):
            # It flagged the goal ready, so it knows: there's nothing left to tell it until the result.
            return {"status": "armed"}
        return state

    def _proof_changes(self, gid: str, proof: dict) -> dict | None:
        """What a proof that isn't agreed on changed, for reading before agreeing: against the version last
        agreed on, or else the one proposed before it. None when it's the first since the goal last had none."""
        if proof["agreed"]:
            return None
        versions, agreed = [], None
        for ev in self.conn.execute(
                "SELECT * FROM events WHERE goal_id=? AND type IN ('proof.proposed', 'proof.changed', 'proof.agreed') "
                "AND seq > COALESCE((SELECT MAX(seq) FROM events WHERE goal_id=? AND type='proof.removed'), 0) "
                "ORDER BY seq", (gid, gid)).fetchall():
            if ev["type"] == "proof.agreed":
                agreed = ev
            else:
                versions.append(ev)
        was = agreed and next((v for v in reversed(versions) if v["seq"] < agreed["seq"]
                               and json.loads(v["data"])["hash"] == json.loads(agreed["data"])["hash"]), None)
        was = was or (versions[-2] if len(versions) > 1 else None)
        if not was:
            return None
        then = json.loads(was["data"])["proof"]
        parts = proof_changes(then, proof)
        # What its sessions may do isn't in the events' proofs as agreed to: the proof keeps it (`start_agreed`).
        if agreed and "start_agreed" in proof and start_words(proof["start_agreed"]) != start_words(proof.get("start")):
            parts.append({"what": "start", "change": "changed",
                          "diff": _line_diff(start_words(proof["start_agreed"]), start_words(proof.get("start")))})
        return {"since": {"hash": then["hash"], "proposed_by": was["actor"], "proposed_at": was["ts"],
                          "agreed": agreed and {"by": agreed["actor"], "at": agreed["ts"]}},
                "parts": parts}

    def _proof_view(self, gid: str, row) -> dict | None:
        if not row["proof"]:
            return None
        # Proofs from before visuals have neither.
        proof = {"visuals": [], "judged": False} | json.loads(row["proof"])
        run = self._proof_run(gid)
        waited = run and (datetime.now(timezone.utc) - parse_ts(run["since"])).total_seconds()
        # Asked for, it waits for its machine however long that's offline. Started, and past its timeout without a
        # report, it's given up on: the resumer died.
        busy = bool(run and (run["status"] == "requested" or (
            run["status"] == "started" and waited <= proof["timeout"] + PROOF_GRACE)))
        # The user's to judge: a judged proof's command passed, or, without a command, the agent flagged it ready.
        verdict = bool(proof["judged"] and row["status"] == "active" and (
            (run and run["status"] == "ran" and run["hash"] == proof["hash"])
            or (not proof["command"] and proof["agreed"] and proof["ready"] and not busy)))
        # The user failed its result because what was agreed on is wrong: the agent's to propose it anew.
        wrong = bool(not proof["agreed"] and run and run["status"] == "failed" and run["hash"] == proof["hash"]
                     and run["detail"].get("wrong_proof"))
        # What the sessions a standard starts would get beyond what was agreed to: why it has to be agreed on again.
        widened = [] if proof["agreed"] or "start_agreed" not in proof else \
            start_widened(proof["start_agreed"], proof.get("start"))
        return proof | {"run": run, "busy": busy, "awaiting_verdict": verdict, "wrong_proof": wrong,
                        "start_widened": widened,
                        "changes": self._proof_changes(gid, proof)}

    def _proof_row(self, gid: str, scope: Scope) -> tuple:
        row = self._goal_row(gid, scope)
        view = self._proof_view(gid, row)
        if not view:
            raise ApiError(404, f"{gid} has no proof; propose one with `decide goal proof {gid} --command … --success …`")
        return row, view

    def _write_proof(self, gid: str, proof: dict | None):
        stored = proof and {k: v for k, v in proof.items()
                            if k not in ("run", "busy", "awaiting_verdict", "wrong_proof",
                                         "changes", "start_widened")}
        self.conn.execute("UPDATE goals SET proof=?, updated_at=? WHERE id=?",
                          (canonical(stored) if stored else None, now_iso(), gid))

    def set_proof(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """Propose how the goal is proved achieved, or change it. A change is logged with both hashes and
        has to be agreed on again. `steward` (as a decision's `resume`): the session that proposes it, which takes
        the goal on. A standard's `start` is kept when left out, and isn't part of the hash, but what it lets the sessions it starts do is agreed to: giving them more than
        that (`start_widened`) is asked for (`permission_asks`, with a `why`), and the check goes on as agreed until the user allows
        it. In a new proposal it's agreed to with the check. Less takes no agreement."""
        gid, steward = norm_goal_id(raw_id), _resume(body.get("steward"))
        with self.tx():
            row = self._goal_row(gid, scope)
            standard = row["kind"] == "standard"
            proof, files = _proof(body, standard)
            if "start" in body and not standard:
                raise ApiError(400, f"{gid} is an outcome: only a standard starts sessions of its own (start)")
            self._store_files(files)
            old = self._proof_view(gid, row)
            self._write_steward(gid, row, steward, actor)
            targets = {"start": _start(body["start"]) if "start" in body else old and old.get("start")} if standard else {}
            # What the user agreed that its sessions may do. Proofs agreed on before that was kept: what they had.
            leashed = (old["start_agreed"] if "start_agreed" in old else old.get("start")) if old and standard else None
            if old and old["hash"] == proof["hash"]:
                if any(v != old.get(k) for k, v in targets.items()):
                    if old["agreed"] and (widened := start_widened(leashed, targets["start"])):
                        # More than was agreed to is asked for. The check goes on meanwhile, with what it starts as it is.
                        if not (why := _why(body.get("why"))):
                            raise ApiError(400, f"that gives the sessions {gid} starts more than the user agreed to "
                                                f"({', '.join(widened)}), and nobody watches those: say why they need it, with --why "
                                                "\"…\", and the user answers that. Until they allow it, the check and its sessions "
                                                "go on as agreed")
                        self._write_ask(gid, None, {"start": targets["start"]}, why, actor)
                        return self._goal_dict(gid)
                    self._lapse(gid, actor, "what it starts was changed", start=True)
                    self._write_proof(gid, old | targets | ({"start_agreed": leashed} if old["agreed"] else {}))
                    self._event(None, "proof.retargeted", actor, {"hash": proof["hash"]} | targets, goal_id=gid)
                return self._goal_dict(gid)
            if old and old["busy"] and old["run"]["status"] == "started":
                raise ApiError(409, f"{gid}'s proof is running; change it when it has finished")
            # What was asked for the sessions it starts goes along in the new proposal, and is agreed to with it.
            asked = old and self.conn.execute("SELECT wants FROM permission_asks WHERE subject=? AND session_id IS NULL", (gid,)).fetchone()
            if asked:
                if targets.get("start") == old.get("start"):
                    targets["start"] = json.loads(asked["wants"])["start"]
                self._lapse(gid, actor, "it's part of the check proposed since", start=True)
            # Whether the goal is ready to be proved is the agent's claim about the work, not about the script.
            proof |= targets | ({"start_agreed": old["start_agreed"]} if old and "start_agreed" in old else
                                {"start_agreed": leashed} if old and standard and old["agreed"] else {})
            self._write_proof(gid, proof | {"proposed_by": actor, "proposed_at": now_iso(), "agreed": None,
                                            "ready": old["ready"] if old else None})
            if old:
                self._event(None, "proof.changed", actor, {
                    "previous_hash": old["hash"], "hash": proof["hash"],
                    "changed": [part["what"] for part in proof_changes(old, proof)],
                    "was_agreed": bool(old["agreed"]), "proof": proof}, goal_id=gid)
            else:
                self._event(None, "proof.proposed", actor, {"hash": proof["hash"], "proof": proof}, goal_id=gid)
            # How a check of another version went says nothing about this one.
            if standard:
                self._set_condition(gid, row, "unchecked", actor, {"hash": proof["hash"], "reason": "a new proof"})
            return self._goal_dict(gid)

    def remove_proof(self, raw_id: str, actor: str, scope: Scope = ALL) -> dict:
        gid = norm_goal_id(raw_id)
        with self.tx():
            _, proof = self._proof_row(gid, scope)
            if proof["busy"] and proof["run"]["status"] == "started":
                raise ApiError(409, f"{gid}'s proof is running; remove it when it has finished")
            row = self._goal_row(gid)
            self._write_proof(gid, None)
            self._lapse(gid, actor, "the check was removed", start=True)
            self._event(None, "proof.removed", actor, {"hash": proof["hash"]}, goal_id=gid)
            if row["kind"] == "standard":
                self._set_condition(gid, row, "unchecked", actor, {"reason": "no proof"})
            return self._goal_dict(gid)

    def _changed_visuals(self, did: str, old: list[dict], body: dict) -> tuple[list[dict], dict]:
        """A decision's visuals after `visuals` (added, or replacing the one at the same path) and `remove_visuals`
        (paths), and the files to store. An option still showing a visual keeps it."""
        shown, files = visuals(body.get("visuals"))
        gone = body.get("remove_visuals") or []
        if not isinstance(gone, list) or not all(isinstance(p, str) for p in gone):
            raise ApiError(400, "remove_visuals must be a list of paths")
        if unknown := [p for p in gone if p not in {v["path"] for v in old}]:
            raise ApiError(404, f"{did} has no visual {unknown[0]!r}")
        new = list(({v["path"]: v for v in old if v["path"] not in gone} | {v["path"]: v for v in shown}).values())
        images = {v["path"] for v in new if v["content_type"].startswith("image/")}
        for o in self.conn.execute("SELECT id, image FROM options WHERE decision_id=?", (did,)):
            if o["image"] and not _is_url(o["image"]) and o["image"] in {v["path"] for v in old} - images:
                raise ApiError(409, f"option {o['id']!r} of {did} shows {o['image']}: give it another image first")
        return new, files

    def _option_image(self, did: str, item: dict) -> str | None:
        """An option's image: a URL, or the path of an image among the decision's visuals."""
        image = _opt_type(item, "image", str)
        if not image or _is_url(image):
            return image
        shown = {v["path"]: v for v in json.loads(self._decision_row(did)["visuals"])}
        if not shown.get(image, {}).get("content_type", "").startswith("image/"):
            raise ApiError(400, f"option image {image!r} is neither a URL nor an image among {did}'s visuals: "
                                "attach it to the decision as a visual first")
        return image

    def decision_file(self, raw_id: str, sha: str, scope: Scope = ALL) -> tuple[str, bytes]:
        """A file the decision shows or showed: its type and bytes. Only through a decision that has it, so a
        space's files stay in it."""
        did = norm_id(raw_id)
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ApiError(404, "not found")
        with self.lock:
            row = self._decision_row(did, scope)
            known = sha in row["visuals"] or self.conn.execute(
                "SELECT 1 FROM events WHERE decision_id=? AND instr(data, ?) > 0 LIMIT 1", (did, sha)).fetchone()
            f = known and self.conn.execute("SELECT content_type, content FROM files WHERE sha256=?", (sha,)).fetchone()
        if not f:
            raise ApiError(404, f"{did} has no file {sha[:12]}")
        return f["content_type"], f["content"]

    def _store_files(self, files: dict[str, tuple[str, bytes]]):
        """Keep visuals' files (see `visuals`). One that's there already is the same file."""
        ts = now_iso()
        for sha, (ctype, content) in files.items():
            self.conn.execute("INSERT OR IGNORE INTO files (sha256, content_type, size, content, created_at) "
                              "VALUES (?,?,?,?,?)", (sha, ctype, len(content), content, ts))

    def goal_file(self, raw_id: str, sha: str, scope: Scope = ALL) -> tuple[str, bytes]:
        """A file the goal's proof shows or showed (a visual agreed on, or a result): its type and bytes. Only
        through a goal that has it, so a space's files stay in it."""
        gid = norm_goal_id(raw_id)
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ApiError(404, "not found")
        with self.lock:
            row = self._goal_row(gid, scope)
            known = sha in (row["proof"] or "") or self.conn.execute(
                "SELECT 1 FROM events WHERE goal_id=? AND instr(data, ?) > 0 LIMIT 1", (gid, sha)).fetchone()
            f = known and self.conn.execute("SELECT content_type, content FROM files WHERE sha256=?", (sha,)).fetchone()
        if not f:
            raise ApiError(404, f"{gid} has no file {sha[:12]}")
        return f["content_type"], f["content"]

    # ------------------------------------------------------------------ standards: conditions kept holding

    def _set_condition(self, gid: str, row, to: str, actor: str, data: dict):
        """Log a standard's change of condition (`standard.<to>`); nothing when it's already there."""
        if row["condition"] == to:
            return
        self.conn.execute("UPDATE goals SET condition=?, updated_at=? WHERE id=?", (to, now_iso(), gid))
        self._event(None, f"standard.{to}", actor, {"from": row["condition"]} | data, goal_id=gid)

    def _latest(self, gid: str, types) -> sqlite3.Row | None:
        return self.conn.execute(
            f"SELECT * FROM events WHERE goal_id=? AND type IN ({','.join('?' * len(types))}) ORDER BY seq DESC LIMIT 1",
            (gid, *types)).fetchone()

    def _standard_view(self, gid: str, row, proof: dict | None) -> dict | None:
        """A standard's condition and since when, the change that put it there, its latest check as its resumer
        reported it, whether a check is overdue, and where starting a session for it stands."""
        if row["kind"] != "standard":
            return None
        last = self._latest(gid, CONDITION_EVENTS)
        check = self.standard_checks.get(gid)
        check = check if check and proof and check.get("hash") == proof["hash"] else None
        every = proof and proof.get("every")
        overdue = False
        pause = self._pause(row) if row["status"] == "active" else {}
        paused = pause.get("now")
        if row["status"] == "active" and proof and proof["agreed"] and every and not paused:
            # Half an interval late, and as long as the check itself may take.
            grace = every * 0.5 + 600 + proof["timeout"]
            since = self._watched_since(gid, row, proof)
            # Right after the server starts it hasn't heard from the resumers yet.
            heard = check or time.time() - self.started > 300
            overdue = bool(heard and (datetime.now(timezone.utc) - since).total_seconds() > every + grace)
        start = self._start_state(gid, row, proof, last)
        if paused and start["status"] == "due":  # no session starts for a paused standard
            start = {"status": "none"}
        # While `paused`, `condition` is what the last check before the pause found, not what holds now.
        return {"condition": row["condition"], "since": last and last["ts"],
                "changed": last and {"seq": last["seq"], "at": last["ts"], "by": last["actor"],
                                     "data": json.loads(last["data"])},
                "check": check, "overdue": overdue, "start": start,
                "paused": paused, "pause_asked": pause.get("asked")}

    def _watched_since(self, gid: str, row, proof: dict) -> datetime:
        """When a standard's next check is counted from: the latest one, or when it was agreed on, made active
        again or last unpaused, if that's later."""
        back = self._latest(gid, ("goal.reactivated", "standard.unpaused"))
        return max(parse_ts(t) for t in (proof["agreed"]["at"], row["checked_at"], back and back["ts"]) if t)

    def breach_overdue(self) -> list[str]:
        """Log each standard whose check is overdue as breached: that nothing says it holds isn't a reason to believe
        it does. The next check, once there is one, says what it is."""
        if time.time() - self.started <= 300:  # the resumers haven't all been heard since the server started
            return []
        breached = []
        with self.tx():
            for row in self.conn.execute("SELECT * FROM goals WHERE kind='standard' AND status='active' AND "
                                         "condition!='breached' AND proof IS NOT NULL ORDER BY num").fetchall():
                gid, proof = row["id"], self._proof_view(row["id"], row)
                view = self._standard_view(gid, row, proof)
                if not view["overdue"]:
                    continue
                since = self._watched_since(gid, row, proof).isoformat(timespec="seconds").replace("+00:00", "Z")
                self._set_condition(gid, row, "breached", DEADLINE_ACTOR, {
                    "hash": proof["hash"], "checks": (view["check"] or {}).get("checks") or 0, "overdue": True,
                    "error": f"no check since {since}, though it's to be checked every {duration_words(proof['every'])}: "
                             f"the resumer on {proof['machine']} isn't running it"})
                breached.append(gid)
        return breached

    def _start_state(self, gid: str, row, proof: dict | None, last) -> dict:
        """Whether a fresh session is to be started for the standard's latest change of condition: `due` when it
        turned to a condition its `start` target names and no session was started for that yet; `started` or
        `failed` once the resumer reported, and `ended` once it said the session is over; `busy` while the outcome
        a session started for an earlier change is still active (one incident, one session); `none` otherwise.
        One that's `due` has the hours its target starts sessions in (`between`), if any, and outside them `waits`:
        {until, between}, as the resumer on its machine reported it, whose clock those hours are on.

        A condition that lasts gets that one session, unless the target says `again`: then, that long after the
        session ended (or couldn't start), the next is `due` (`attempt` counts them), unless something explains
        the wait (`held`: a decision that's open, an outcome whose proof waits for the user or wakes its session,
        or `limit`: START_AGAIN_LIMIT starts in a row that achieved no outcome). Starts logged before sessions
        reported their end stay `started`."""
        start = proof and proof.get("start")
        cond = last and last["type"].split(".", 1)[1]
        if not start or row["status"] != "active" or cond not in start["on"]:
            return {"status": "none"}
        state = {"trigger_seq": last["seq"], "condition": cond, "since": last["ts"], "machine": start["machine"]}
        events = [(ev, data) for ev in self.conn.execute(
            "SELECT * FROM events WHERE goal_id=? AND seq>? AND type IN ('standard.started', 'standard.start_failed', "
            "'standard.session_ended') ORDER BY seq", (gid, last["seq"])).fetchall()
            if (data := json.loads(ev["data"])).get("trigger_seq") == last["seq"]]
        starts = [(ev, data) for ev, data in events if ev["type"] != "standard.session_ended"]
        if not starts:
            prev = self._latest(gid, ("standard.started",))
            if prev:
                busy = self.conn.execute(
                    "SELECT g.id FROM goal_links l JOIN goals g ON g.id = l.goal_id WHERE l.serves=? AND g.kind='outcome' "
                    "AND g.status='active' AND g.created_at >= ? ORDER BY g.num LIMIT 1", (gid, prev["ts"])).fetchone()
                if busy:
                    return state | {"status": "busy", "outcome": busy["id"]}
            return self._start_due(gid, start, state | {"status": "due", "attempt": 1})
        ev, data = starts[-1]
        out = state | {"status": "started" if ev["type"] == "standard.started" else "failed", "at": ev["ts"],
                       "attempt": len(starts)} | {k: data[k] for k in ("session_id", "agent", "cwd", "error") if k in data}
        over = ev["ts"]
        if out["status"] == "started":
            ended = next(((e, d) for e, d in events if e["type"] == "standard.session_ended" and e["seq"] > ev["seq"]), None)
            if not ended:
                return out
            over = ended[0]["ts"]
            out |= {"status": "ended", "ended": {"at": over} | {k: ended[1][k] for k in ("exit_code", "lost") if k in ended[1]}}
        if not start.get("again"):
            return out
        if held := self._start_held(gid, [e["seq"] for e, _ in starts]):
            return out | {"held": held}
        next_at = parse_ts(over) + timedelta(seconds=start["again"])
        if datetime.now(timezone.utc) < next_at:
            return out | {"next_at": iso(next_at)}
        return self._start_due(gid, start, state | {"status": "due", "attempt": len(starts) + 1})

    def _start_due(self, gid: str, start: dict, due: dict) -> dict:
        """A start that's due, with what it `waits` for when its resumer said it's outside the hours sessions
        start in, and that time hasn't come. `between` has those hours, for the resumer to go by."""
        if not start.get("between"):
            return due
        due = due | {"between": start["between"]}
        for ev in self.conn.execute("SELECT * FROM events WHERE goal_id=? AND seq>? AND type='standard.start_waits' "
                                    "ORDER BY seq DESC", (gid, due["trigger_seq"])).fetchall():
            data = json.loads(ev["data"])
            if (data.get("trigger_seq"), data.get("attempt")) == (due["trigger_seq"], due["attempt"]):
                if data.get("between") == start["between"] and parse_ts(data["until"]) > datetime.now(timezone.utc):
                    return due | {"waits": {"until": data["until"], "between": data["between"]}}
                break
        return due

    def _start_held(self, gid: str, starts: list[int]) -> dict | None:
        """What explains that a standard stays in its condition with no session on it, so that no other is started:
        an open decision toward it or toward an active outcome that serves it (the user's to make), such an
        outcome whose proof waits for the user or is waking its session, or the cap on starts in a row."""
        serving = self.conn.execute(
            "SELECT g.* FROM goal_links l JOIN goals g ON g.id = l.goal_id WHERE l.serves=? AND g.kind='outcome' "
            "AND g.status='active' ORDER BY g.num", (gid,)).fetchall()
        ids = [gid] + [g["id"] for g in serving]
        decision = self.conn.execute(
            f"SELECT d.id FROM decision_goals x JOIN decisions d ON d.id = x.decision_id WHERE d.status='open' AND "
            f"x.goal_id IN ({','.join('?' * len(ids))}) ORDER BY d.num LIMIT 1", ids).fetchone()
        if decision:
            return {"by": "decision", "id": decision["id"]}
        for g in serving:
            p = self._proof_view(g["id"], g)
            if p and (not p["agreed"] or p["ready"] or p["busy"] or p["awaiting_verdict"]
                      or (self._steward_state(g["id"], g, p) or {}).get("status") in (*WAKE_DUE, "started")):
                return {"by": "outcome", "id": g["id"]}
        # Progress: an outcome toward it achieved. Setting what it starts anew lets it try again too.
        reset = self.conn.execute(
            "SELECT MAX(seq) FROM events WHERE (goal_id=? AND type='proof.retargeted') OR (type='goal.achieved' AND "
            "goal_id IN (SELECT goal_id FROM goal_links WHERE serves=?))", (gid, gid)).fetchone()[0] or 0
        row = sum(1 for seq in starts if seq > reset)
        return {"by": "limit", "starts": row, "max": START_AGAIN_LIMIT} if row >= START_AGAIN_LIMIT else None

    def report_condition(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """The resumer's report of a check that changed a standard's condition: `{hash, condition, checks,
        exit_code?, output_tail?, error?, checked_at?, duration_s?}`, `checks` being how many checks the condition
        before it lasted. A report of the condition it's in already changes nothing. A check that couldn't run is a
        breach too, with the `error`: nothing but a check says that the standard holds."""
        gid = norm_goal_id(raw_id)
        cond = body.get("condition")
        if cond not in CHECKED:
            raise ApiError(400, f"condition must be one of {', '.join(CHECKED)}")
        checks = body.get("checks", 0)
        if not isinstance(checks, int) or isinstance(checks, bool) or checks < 0:
            raise ApiError(400, "checks must be a count")
        with self.tx():
            row, proof = self._proof_row(gid, scope)
            if row["kind"] != "standard":
                raise ApiError(409, f"{gid} is an outcome: its proof runs once it's agreed on and "
                                    "flagged ready, not as a check")
            if row["status"] != "active":
                raise ApiError(409, f"{gid} is {row['status']}: it isn't checked any more")
            if not proof["agreed"] or body.get("hash") != proof["hash"]:
                raise ApiError(409, f"{gid}'s check that ran isn't the one agreed on now ({proof['hash'][:12]})")
            if paused := self._pause(row).get("now"):
                raise ApiError(409, f"{gid} is paused until {paused['until']}: it isn't checked meanwhile, and what a "
                                    "check found isn't recorded")
            clip = {"output_tail": 4000, "error": 1000}
            data = {"hash": proof["hash"], "checks": checks} | {
                k: (body[k][-clip[k]:] if k in clip and isinstance(body[k], str) else body[k])
                for k in ("exit_code", "output_tail", "error", "checked_at", "duration_s") if body.get(k) is not None}
            self.conn.execute("UPDATE goals SET checked_at=? WHERE id=?", (now_iso(), gid))
            self._set_condition(gid, row, cond, actor, data)
            return self._goal_dict(gid)

    def record_start(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """The resumer started a fresh session for the standard's latest change of condition (`standard.started`:
        {trigger_seq, attempt, session_id?, agent, cwd, log?}), or couldn't (`status: failed`, with an `error`).
        Only once per change and attempt, so two resumers can't both start one. `status: ended`, with the
        `exit_code` (or `lost`: the resumer that ran it is gone, and nothing has the session open), says that
        session is over (`standard.session_ended`). `status: waiting`, with `until`, says that the session that's
        due starts then, when the hours its target starts sessions in (`between`) open on that machine's clock
        (`standard.start_waits`, once for each wait)."""
        gid = norm_goal_id(raw_id)
        status = body.get("status", "started")
        if status not in ("started", "failed", "ended", "waiting"):
            raise ApiError(400, "status must be started, failed, ended or waiting")
        with self.tx():
            row = self._goal_row(gid, scope)
            proof = self._proof_view(gid, row)
            view = self._standard_view(gid, row, proof)
            state = view and view["start"]
            want = "started" if status == "ended" else "due"
            if (not state or state["status"] != want or state["trigger_seq"] != body.get("trigger_seq")
                    or body.get("attempt", state["attempt"]) != state["attempt"]):
                raise ApiError(409, f"{gid} has no session {'running' if status == 'ended' else 'to start'} for event "
                                    f"{body.get('trigger_seq')} ({state['status'] if state else 'not a standard'})")
            data = {"trigger_seq": state["trigger_seq"], "condition": state["condition"], "machine": state["machine"],
                    "attempt": state["attempt"]}
            if status == "waiting":
                between, until = (proof.get("start") or {}).get("between"), parse_ts(body.get("until"))
                if not between:
                    raise ApiError(409, f"{gid}'s sessions start at any hour: there's nothing to wait for")
                if not until or not until > datetime.now(timezone.utc):
                    raise ApiError(400, "until must be the time, still to come, at which the session starts")
                if (state.get("waits") or {}).get("until") != iso(until):
                    self._event(None, "standard.start_waits", actor, data | {"until": iso(until), "between": between},
                                goal_id=gid)
                return self._goal_dict(gid)
            if status == "ended":
                code = body.get("exit_code")
                data |= ({"session_id": state["session_id"]} if state.get("session_id") else {}) | (
                    {"exit_code": code} if isinstance(code, int) and not isinstance(code, bool) else {}) | (
                    {"lost": True} if body.get("lost") else {})
                self._event(None, "standard.session_ended", actor, data, goal_id=gid)
                return self._goal_dict(gid)
            data |= {k: str(body[k])[:1000] for k in ("session_id", "agent", "cwd", "log", "error") if body.get(k)}
            if status == "started":
                # An agent that names its own sessions says which one it is with `started_as`.
                self._put_leash(data.get("session_id") or start_name(gid, data), gid, "start", proof["start"])
            self._event(None, "standard.started" if status == "started" else "standard.start_failed", actor, data,
                        goal_id=gid)
            return self._goal_dict(gid)

    # ------------------------------------------------------------------ pausing a standard

    @staticmethod
    def _pause(row) -> dict:
        return json.loads(row["pause"]) if row["pause"] else {}

    def _write_pause(self, gid: str, pause: dict):
        self.conn.execute("UPDATE goals SET pause=?, updated_at=? WHERE id=?",
                          (canonical(pause) if pause else None, now_iso(), gid))

    def _pause_terms(self, gid: str, scope: Scope, body: dict) -> tuple:
        """The standard's row and the `until` and `reason` of a pause for it. Both are required: a pause that
        nothing ends is a standard nobody checks, which looks like one that's fine."""
        until, reason = parse_ts(body.get("until")), (_opt_type(body, "reason", str) or "").strip()
        left = until and (until - datetime.now(timezone.utc)).total_seconds()
        if not until or left <= 0:
            raise ApiError(400, "until is required: the time, still to come, at which the pause ends by itself")
        if left > MAX_PAUSE + 60:
            raise ApiError(400, f"a pause lasts at most {duration_words(MAX_PAUSE)}, and can be agreed on again then: "
                                "a standard that isn't to be kept any longer is retired instead")
        if not reason:
            raise ApiError(400, "reason is required: why it isn't worth checking until then")
        if len(reason) > MAX_PAUSE_REASON:
            raise ApiError(400, f"reason is at most {MAX_PAUSE_REASON} characters")
        row = self._goal_row(gid, scope)
        if row["kind"] != "standard":
            raise ApiError(409, f"{gid} is an outcome: only a standard is checked on a schedule, and can be paused")
        if row["status"] != "active":
            raise ApiError(409, f"{gid} is {row['status']}: it isn't checked any more")
        proof = self._proof_view(gid, row)
        if not self._pause(row).get("now") and not (proof and proof["agreed"]):
            raise ApiError(409, f"{gid} has no check that's agreed on, so it isn't checked and starts no sessions: "
                                "there's nothing to pause")
        return row, iso(until), reason

    def ask_pause(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """Ask for the standard to be paused `until` a time, for a `reason` (`standard.pause_asked`). Nothing
        changes until somebody else agrees: a pause hides breaches, so it's the user's to decide. While it's paused
        already, this asks for another end. Asking again replaces what was asked for."""
        gid = norm_goal_id(raw_id)
        with self.tx():
            row, until, reason = self._pause_terms(gid, scope, body)
            pause = self._pause(row)
            asked = pause.get("asked") or {}
            if (asked.get("until"), asked.get("reason"), asked.get("by")) != (until, reason, actor):
                self._write_pause(gid, pause | {"asked": {"until": until, "reason": reason, "by": actor, "at": now_iso()}})
                self._event(None, "standard.pause_asked", actor, {"until": until, "reason": reason}, goal_id=gid)
            return self._goal_dict(gid)

    def agree_pause(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """Pause the standard `until` a time, for a `reason` (`standard.paused`): the terms the caller looked at,
        whether an agent asked for them or they're the caller's own. Whoever asked for a pause can't be the one to
        agree to it. Agreeing while it's paused gives the pause another end. What was asked for is settled by it."""
        gid = norm_goal_id(raw_id)
        with self.tx():
            row, until, reason = self._pause_terms(gid, scope, body)
            pause = self._pause(row)
            asked, was = pause.get("asked"), pause.get("now")
            if asked and asked["by"] == actor:
                raise ApiError(403, f"{actor} asked for this pause, so someone else has to agree to it: it takes "
                                    f"effect when the user agrees on {self.cfg.public_url}/g/{gid}")
            now = {"until": until, "reason": reason, "by": actor, "at": now_iso()} | (
                {"asked_by": asked["by"]} if asked and (asked["until"], asked["reason"]) == (until, reason) else {})
            self._write_pause(gid, {"now": now})
            self._event(None, "standard.paused", actor, {k: now[k] for k in ("until", "reason", "asked_by") if k in now}
                        | ({"was_until": was["until"]} if was else {}), goal_id=gid)
            return self._goal_dict(gid)

    def decline_pause(self, raw_id: str, actor: str, scope: Scope = ALL) -> dict:
        """Drop the pause that was asked for (`standard.pause_declined`): the user declines it, or the agent that
        asked takes it back. A pause in effect stays."""
        gid = norm_goal_id(raw_id)
        with self.tx():
            row = self._goal_row(gid, scope)
            if not self._pause(row).get("asked"):
                raise ApiError(409, f"nobody is asking for {gid} to be paused")
            self._decline(gid, row, actor, {})
            return self._goal_dict(gid)

    def _decline(self, gid: str, row, actor: str, why: dict):
        pause = self._pause(row)
        asked = pause.pop("asked")
        self._write_pause(gid, pause)
        self._event(None, "standard.pause_declined", actor, {k: asked[k] for k in ("until", "reason", "by")} | why,
                    goal_id=gid)

    def end_pause(self, raw_id: str, actor: str, scope: Scope = ALL) -> dict:
        """End the standard's pause before its time (`standard.unpaused`, `early`), which anybody may: it's checked
        again. With it goes a pause that was asked for; when that's all there is, this drops it."""
        gid = norm_goal_id(raw_id)
        with self.tx():
            row = self._goal_row(gid, scope)
            pause = self._pause(row)
            if not pause:
                raise ApiError(409, f"{gid} isn't paused, and nobody is asking for it to be")
            if pause.get("now"):
                self._unpause(gid, row, actor, {"early": True})
            else:
                self._decline(gid, row, actor, {})
            return self._goal_dict(gid)

    def _unpause(self, gid: str, row, actor: str, why: dict):
        """End the pause in effect, and what was asked for with it. The standard is `unchecked` from here: what
        its last check found is from before the pause, so its resumer checks it at once, and a breach it finds is a
        new one, which starts a session by the usual rules."""
        pause = self._pause(row)
        self._write_pause(gid, {})
        self._event(None, "standard.unpaused", actor, {"until": pause["now"]["until"]} | why, goal_id=gid)
        if row["kind"] == "standard" and row["status"] == "active":
            self._set_condition(gid, row, "unchecked", actor, {"unpaused": True})

    def end_pauses(self) -> list[str]:
        """End the pauses whose time has come, and those of standards that were retired meanwhile; drop the pauses
        asked for that nobody agreed to before their end: without an answer there's no pause. Returns the standards
        that are checked again."""
        ended, now = [], datetime.now(timezone.utc)
        with self.tx():
            for row in self.conn.execute("SELECT * FROM goals WHERE pause IS NOT NULL ORDER BY num").fetchall():
                gid, pause = row["id"], self._pause(row)
                kept = row["kind"] == "standard" and row["status"] == "active"
                gone = row["status"] if row["kind"] == "standard" else "an outcome now"
                if (asked := pause.get("asked")) and (not kept or parse_ts(asked["until"]) <= now):
                    self._decline(gid, row, DEADLINE_ACTOR, {"expired": True} if kept else {"because": gone})
                    del pause["asked"]
                if pause.get("now") and (not kept or parse_ts(pause["now"]["until"]) <= now):
                    row = self._goal_row(gid)
                    self._unpause(gid, row, DEADLINE_ACTOR, {"expired": True} if kept else {"because": gone})
                    if kept:
                        ended.append(gid)
        return ended

    @staticmethod
    def _outcome_only(row):
        if row["kind"] == "standard":
            raise ApiError(409, f"{row['id']} is a standard: its proof is a check the resumer runs every interval, "
                                "not one anybody flags ready or asks for")

    @staticmethod
    def _not_proposer(proof: dict, actor: str, what: str):
        if actor == proof["proposed_by"]:
            raise ApiError(403, f"{actor} proposed this proof, so someone else has to {what}")

    def agree_proof(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """Commit to the proof as it stands, which runs it at once if the goal is already flagged ready. `hash` is
        the one the caller looked at, so nobody agrees to a version that changed underneath them; `start`, when given, is the standard's `start` target they looked at,
        which the hash doesn't cover. What that target lets its sessions do is agreed to with it (`start_agreed`)."""
        gid = norm_goal_id(raw_id)
        with self.tx():
            row, proof = self._proof_row(gid, scope)
            if body.get("hash") != proof["hash"]:
                raise ApiError(409, f"{gid}'s proof changed (now {proof['hash'][:12]}); look at it again before agreeing")
            if "start" in body and body["start"] != proof.get("start"):
                raise ApiError(409, f"what the sessions {gid} starts may do changed; look at it again before agreeing")
            self._not_proposer(proof, actor, "agree to it")
            if not proof["agreed"]:
                self._write_proof(gid, proof | {"agreed": {"by": actor, "at": now_iso()}} | (
                    {"start_agreed": proof["start"]} if "start" in proof else {}))
                self._event(None, "proof.agreed", actor, {"hash": proof["hash"]}, goal_id=gid)
                if row["kind"] == "outcome":
                    self._run_when_due(gid, actor)
            return self._goal_dict(gid)

    def ready_proof(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """The agent's claim that the goal is achieved (or, `ready: false`, that it isn't after all). It's what
        runs the proof, once the user agreed to it. A `steward` given here takes the goal on: the session that claims
        the work done is the one that hears how it went."""
        gid, steward = norm_goal_id(raw_id), _resume(body.get("steward"))
        ready = _opt_type(body, "ready", bool, True)
        note = _opt_type(body, "note", str, "")
        # What the agent shows of the result: what's judged when a judged proof has no command.
        shown, files = visuals(body.get("visuals")) if ready else ([], {})
        with self.tx():
            row, proof = self._proof_row(gid, scope)
            self._outcome_only(row)
            self._store_files(files)
            if ready:
                self._write_steward(gid, row, steward, actor)
            if ready or proof["ready"]:
                self._write_proof(gid, proof | {
                    "ready": {"by": actor, "at": now_iso(), "note": note} | ({"visuals": shown} if shown else {})
                    if ready else None})
                self._event(None, "proof.ready" if ready else "proof.not_ready", actor,
                            {"note": note} | ({"visuals": shown} if shown else {}), goal_id=gid)
            if ready:
                self._run_when_due(gid, actor)
            return self._goal_dict(gid)

    def request_proof(self, raw_id: str, actor: str, scope: Scope = ALL) -> dict:
        """The user asks for the proof again: a run started and never reported back, say. Otherwise it's asked for by
        itself (`_run_when_due`)."""
        gid = norm_goal_id(raw_id)
        with self.tx():
            row, proof = self._proof_row(gid, scope)
            self._outcome_only(row)
            if row["status"] != "active":
                raise ApiError(409, f"{gid} is {row['status']}: there's nothing left to prove")
            if not proof["agreed"]:
                raise ApiError(409, f"{gid}'s proof hasn't been agreed on")
            if not proof["ready"]:
                raise ApiError(409, f"{gid} hasn't been flagged as ready to prove")
            if proof["busy"]:
                raise ApiError(409, f"{gid}'s proof is already " + (
                    "running" if proof["run"]["status"] == "started" else f"asked for: it runs when {proof['machine']} is online"))
            self._request(gid, proof, actor)
            return self._goal_dict(gid)

    def _run_when_due(self, gid: str, actor: str):
        """Ask for the proof as soon as it's both agreed to and flagged ready, whichever came last. The user agreed to
        this command and these scripts, so there's nothing left to ask them. The resumer on the proof's machine runs
        it, never the agent: the result isn't the agent's word. Without a command there's nothing to run."""
        row = self._goal_row(gid)
        proof = self._proof_view(gid, row)
        if row["status"] == "active" and proof["command"] and proof["agreed"] and proof["ready"] and not proof["busy"]:
            self._request(gid, proof, actor)

    def _request(self, gid: str, proof: dict, actor: str):
        """Log `proof.requested`. A judged proof without a command has nothing to run: what the agent showed when it
        flagged the goal ready is the result to judge, at once (`proof.ran`)."""
        seq = self._event(None, "proof.requested", actor, {"hash": proof["hash"], "machine": proof["machine"]},
                          goal_id=gid)
        if proof["judged"] and not proof["command"]:
            ready = proof["ready"] or {}
            self._event(None, "proof.ran", actor, {"request_seq": seq, "note": ready.get("note", ""),
                                                   "visuals": ready.get("visuals", [])}, goal_id=gid)

    def proof_event(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """The resumer reports on a run: `started`, then `passed` or `failed`. Passing achieves the goal;
        failing takes back the claim that it's ready."""
        gid = norm_goal_id(raw_id)
        kind = body.get("status")
        if kind not in PROOF_RUN_EVENTS:
            raise ApiError(400, f"status must be one of {', '.join(PROOF_RUN_EVENTS)}")
        # What the command made for the user to look at (screenshots of the result), in $PROOF_VISUALS.
        shown, files = visuals(body.get("visuals"))
        with self.tx():
            row, proof = self._proof_row(gid, scope)
            run = proof["run"]
            if not run or run["seq"] != body.get("request_seq") or run["status"] not in ("requested", "started"):
                raise ApiError(409, f"{gid} has no run in progress for request {body.get('request_seq')!r}")
            # Whether it's judged is part of the version that was asked for.
            if kind == "passed" and proof["judged"]:
                raise ApiError(409, f"{gid}'s proof is judged by the user: report `ran`, and they give the verdict")
            if kind == "ran" and not proof["judged"]:
                raise ApiError(409, f"{gid}'s proof isn't judged: report `passed` or `failed`")
            self._store_files(files)
            data = {k: v for k, v in body.items() if k not in ("status", "visuals")} | ({"visuals": shown} if shown else {})
            self._settle(gid, row, proof, run, kind, actor, data)
            return self._goal_dict(gid)

    def _settle(self, gid: str, row, proof: dict, run: dict, kind: str, actor: str, data: dict):
        """Log how a run went. Failing takes back the claim that the goal is ready (and, when the user says the
        proof itself was wrong, the agreement too); passing achieves the goal."""
        self._event(None, f"proof.{kind}", actor, data, goal_id=gid)
        if kind == "failed":
            self._write_proof(gid, proof | {"ready": None} | ({"agreed": None} if data.get("wrong_proof") else {}))
        # A run of a version that was since replaced proves nothing about what's agreed on now.
        elif kind == "passed" and row["status"] == "active" and run["hash"] == proof["hash"]:
            ts, note = now_iso(), f"Proved: {proof['success'].splitlines()[0]}"
            self.conn.execute("UPDATE goals SET status='achieved', status_note=?, closed_at=?, updated_at=? "
                              "WHERE id=?", (note, ts, ts, gid))
            self._lapse(gid, actor, "the goal is achieved")
            self._event(None, GOAL_EVENTS["achieved"], actor,
                        {"note": note, "previous_status": row["status"], "proof": proof["hash"]}, goal_id=gid)

    def judge_proof(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """The user's verdict on a judged proof's result: `{hash, passed, reason?, wrong_proof?}`. Failing needs a
        reason, which the agent is told. `wrong_proof`: the result may be what was agreed on, but that wasn't what
        the user wants, so the agreement is taken back and the agent proposes a proof anew."""
        gid = norm_goal_id(raw_id)
        passed = body.get("passed")
        if not isinstance(passed, bool):
            raise ApiError(400, "passed must be true or false")
        reason = (_opt_type(body, "reason", str, "") or "").strip()
        wrong = _opt_type(body, "wrong_proof", bool, False)
        if not passed and not reason:
            raise ApiError(400, "say why it fails: the agent works from your reason")
        if passed and wrong:
            raise ApiError(400, "a proof that was wrong can't pass")
        with self.tx():
            row, proof = self._proof_row(gid, scope)
            if body.get("hash") != proof["hash"]:
                raise ApiError(409, f"{gid}'s proof changed (now {proof['hash'][:12]}); look at it again before judging")
            self._not_proposer(proof, actor, "judge it")
            if not proof["awaiting_verdict"]:
                raise ApiError(409, f"{gid} has no result waiting for a verdict" + (
                    "" if proof["judged"] else ": its proof isn't judged by the user"))
            if not (proof["run"] and proof["run"]["status"] == "ran"):
                self._request(gid, proof, actor)
            run = self._proof_run(gid)
            data = {"request_seq": run["seq"], "ran_seq": run["ran"]["seq"], "judged": True, "reason": reason} \
                | ({"wrong_proof": True} if wrong else {})
            self._settle(gid, row, proof, run, "passed" if passed else "failed", actor, data)
            return self._goal_dict(gid)

    # ------------------------------------------------------------------ the map: goals and decisions as a graph

    def _history(self, dids: set[str]) -> dict[str, dict]:
        """Per decision: every pick it has made (`picks`, oldest first) and every `turn`: a pick it later dropped,
        by changing to something else or by being withdrawn (cancelled, or expired with no fallback, after a reopen).
        Expiring with a fallback picks it, since that's what the agent goes with."""
        out = {did: {"picks": [], "turns": []} for did in dids}
        for ev in self.conn.execute(
                "SELECT * FROM events WHERE type IN ('decision.resolved', 'decision.cancelled', 'decision.expired') "
                "AND decision_id IS NOT NULL ORDER BY seq"):
            h = out.get(ev["decision_id"])
            if h is None:
                continue
            data = json.loads(ev["data"])
            last = h["picks"][-1] if h["picks"] and not h.get("withdrawn") else None
            fallback = ev["type"] == "decision.expired" and data.get("fallback")
            if fallback and (not fallback["option"] or fallback["excluded"]):
                fallback = None
            if ev["type"] == "decision.resolved" or fallback:
                res = {"selected": [fallback["option"]]} if fallback else data["resolution"]
                pick = {"selected": res["selected"], "seq": ev["seq"], "at": ev["ts"], "by": ev["actor"],
                        "note": res.get("note", "")}
                if last and set(last["selected"]) != set(pick["selected"]):
                    h["turns"].append({"from": last["selected"], "to": pick["selected"], "seq": ev["seq"],
                                       "at": ev["ts"], "by": ev["actor"], "note": pick["note"], "withdrawn": False})
                h["picks"].append(pick)
                h["withdrawn"] = False
            elif last:
                h["turns"].append({"from": last["selected"], "to": [], "seq": ev["seq"], "at": ev["ts"],
                                   "by": ev["actor"], "note": data.get("note", ""), "withdrawn": True})
                h["withdrawn"] = True
        return out

    @staticmethod
    def _tagged(goals: dict, decisions: dict, toward: list, tags: list[str]) -> set[str]:
        """Goals and decisions with any of `tags`. A decision also has the tags of the goals it's toward,
        so tagging goals is enough; a goal doesn't inherit from the goals it serves."""
        want = set(tags)
        # Tags are whatever list was given; one that isn't a string mustn't take the map down.
        has = lambda row: bool(want & {str(t) for t in json.loads(row["tags"])})
        out = {g for g, r in goals.items() if has(r)} | {d for d, r in decisions.items() if has(r)}
        return out | {d for d, g in toward if g in out and g in goals}

    def _map_rows(self, scope: Scope, space: str | None, tags=None):
        """Goals, decisions and the links between them in view. With `tags`, only what has one of them
        (see _tagged), and only the links between those."""
        cond, args = scope.where("space")
        if space:
            cond += " AND space=?"
            args.append(space)
        goals = {r["id"]: r for r in self.conn.execute("SELECT * FROM goals WHERE 1=1" + cond + " ORDER BY num", args)}
        decisions = {r["id"]: r for r in
                     self.conn.execute("SELECT * FROM decisions WHERE 1=1" + cond + " ORDER BY num", args)}
        # Links never cross spaces, so the step's side decides whether a link is in view.
        serves = [(r[0], r[1]) for r in self.conn.execute("SELECT goal_id, serves FROM goal_links ORDER BY goal_id, position")
                  if r[0] in goals]
        toward = [(r[0], r[1]) for r in self.conn.execute(
            "SELECT decision_id, goal_id FROM decision_goals ORDER BY decision_id, position") if r[0] in decisions]
        deps = [r for r in self.conn.execute("SELECT * FROM dependencies ORDER BY decision_id, position")
                if r["decision_id"] in decisions]
        if tags:
            keep = self._tagged(goals, decisions, toward, tags)
            goals = {k: v for k, v in goals.items() if k in keep}
            decisions = {k: v for k, v in decisions.items() if k in keep}
            serves = [(a, b) for a, b in serves if a in keep and b in keep]
            toward = [(a, b) for a, b in toward if a in keep and b in keep]
            deps = [r for r in deps if r["decision_id"] in keep and r["depends_on"] in keep]
        return goals, decisions, serves, toward, deps

    @staticmethod
    def _reach(start: str, adjacent: dict[str, list[str]]) -> set[str]:
        seen, todo = set(), list(adjacent.get(start, []))
        while todo:
            cur = todo.pop()
            if cur not in seen:
                seen.add(cur)
                todo += adjacent.get(cur, [])
        return seen

    def graph(self, scope: Scope = ALL, space=None, focus=None, everything=False, tags=None) -> dict:
        """Goals and decisions as one graph. Each edge goes from a step to what it's for: a goal to the goals it
        `serves`, a decision `toward` its goals, and a decision to the ones it `depends_on`. Decisions show up when
        they're linked to a goal, directly or through dependencies (`everything`: all of them). With `focus`
        (G-n or D-n), only what leads to it and what it leads to. With `tags`, only what has one of them (see
        _tagged), plus what those lead up to as `context`, so the chain up to the vision stays whole."""
        with self.lock:
            goals, decisions, serves, toward, deps = self._map_rows(scope, space)
            edges = ([{"from": a, "to": b, "kind": "serves"} for a, b in serves] +
                     [{"from": a, "to": b, "kind": "toward"} for a, b in toward] +
                     [{"from": r["decision_id"], "to": r["depends_on"], "kind": "depends_on",
                       "when": json.loads(r["when_selected"]) if r["when_selected"] else None} for r in deps])
            up, down = {}, {}
            for e in edges:
                up.setdefault(e["from"], []).append(e["to"])
                down.setdefault(e["to"], []).append(e["from"])
            if focus:
                fid = norm_goal_id(focus) if str(focus).strip().upper().startswith("G") else norm_id(focus)
                if fid not in goals and fid not in decisions:
                    raise ApiError(404, f"no {'goal' if fid.startswith('G') else 'decision'} {fid}")
                keep = {fid} | self._reach(fid, up) | self._reach(fid, down)
            elif everything:
                keep = set(goals) | set(decisions)
            else:
                linked = {a for a, _ in toward}
                related = {}
                for r in deps:
                    related.setdefault(r["decision_id"], []).append(r["depends_on"])
                    related.setdefault(r["depends_on"], []).append(r["decision_id"])
                for did in list(linked):
                    linked |= self._reach(did, related)
                keep = set(goals) | linked
            tagged = None
            if tags:
                tagged = self._tagged(goals, decisions, toward, tags)
                keep &= tagged | {a for t in tagged for a in self._reach(t, up)}
            history = self._history({d for d in decisions if d in keep})
            nodes = [{"id": g, "kind": "goal", "space": r["space"], "title": r["title"], "status": r["status"]}
                     | ({"condition": r["condition"]} if r["kind"] == "standard" else {})
                     | ({"paused": True} if r["status"] == "active" and self._pause(r).get("now") else {})
                     for g, r in goals.items() if g in keep]
            nodes += [{"id": d, "kind": "decision", "space": r["space"], "title": r["title"], "status": r["status"],
                       "outcome": self._outcome(r), "changed": len(history[d]["turns"]),
                       "waiting_on": self._open_upstreams(d) if r["status"] == "open" else []}
                      for d, r in decisions.items() if d in keep]
            if tagged is not None:
                for n in nodes:
                    n["context"] = n["id"] not in tagged
            return {"nodes": nodes, "edges": [e for e in edges if e["from"] in keep and e["to"] in keep],
                    "focus": fid if focus else None, "tags": tags or []}

    def insights(self, scope: Scope = ALL, space=None, tags=None) -> dict:
        """What the history says. `dead_ends`: options, matched by label across decisions, that were picked and
        later dropped, or picked for a goal that was abandoned, or keep being ruled out. `reversals`: each time a
        decision changed its mind, with what led to it and the decided ones it pulled the rug from.
        `abandoned_goals`: with how many decisions went into them. With `tags`, only what has one of them."""
        with self.lock:
            goals, decisions, serves, toward, deps = self._map_rows(scope, space, tags)
            history = self._history(set(decisions))
            goals_of, decisions_of = {}, {}
            for did, gid in toward:
                goals_of.setdefault(did, []).append(gid)
                decisions_of.setdefault(gid, []).append(did)
            upstream, downstream, subgoals = {}, {}, {}
            for r in deps:
                upstream.setdefault(r["decision_id"], []).append(r["depends_on"])
                downstream.setdefault(r["depends_on"], []).append(r["decision_id"])
            for gid, parent in serves:
                subgoals.setdefault(parent, []).append(gid)
            options = {}
            for r in self.conn.execute("SELECT * FROM options ORDER BY decision_id, position"):
                if r["decision_id"] in decisions:
                    options.setdefault(r["decision_id"], []).append(r)
            label = lambda did, oid: next((o["label"] for o in options.get(did, []) if o["id"] == oid), oid)

            stats = {}
            for did, row in decisions.items():
                picked = {s for p in history[did]["picks"] for s in p["selected"]}
                current = set(self._picked(row))
                goal_status = {goals[g]["status"] for g in goals_of.get(did, []) if g in goals}
                for o in options.get(did, []):
                    s = stats.setdefault(_label_key(o["label"]), {
                        "label": o["label"], "offered": 0, "ruled_out": 0, "picked": 0, "reversed": 0,
                        "abandoned": 0, "achieved": 0, "decisions": []})
                    s["offered"] += 1
                    outcome = None
                    if o["id"] in picked:
                        s["picked"] += 1
                        outcome = ("reopened" if row["status"] == "open" else "reversed" if o["id"] not in current
                                   else "abandoned" if "abandoned" in goal_status
                                   else "achieved" if "achieved" in goal_status else "held")
                        if outcome in s:
                            s[outcome] += 1
                    elif o["excluded"]:
                        s["ruled_out"] += 1
                        outcome = "ruled_out"
                    if outcome:
                        s["decisions"].append({"decision": did, "title": row["title"], "outcome": outcome,
                                               "reason": o["exclude_reason"] if outcome == "ruled_out" else None})
            dead_ends = []
            for s in stats.values():
                s["dead_ends"] = s["reversed"] + s["abandoned"]
                if s["dead_ends"] or s["ruled_out"] > 1:
                    dead_ends.append(s | {"dead_end_rate": round(s["dead_ends"] / s["picked"], 2) if s["picked"] else None})
            dead_ends.sort(key=lambda s: (-s["dead_ends"], -(s["dead_end_rate"] or 0), -s["ruled_out"], s["label"]))

            reversals = []
            for did, h in history.items():
                ancestors = self._reach(did, upstream)
                for t in h["turns"]:
                    # Decisions that depended on this one and were already decided: the turn pulled the rug out.
                    hit = sorted((d for d in self._reach(did, downstream)
                                  if any(p["seq"] < t["seq"] for p in history[d]["picks"])),
                                 key=lambda d: decisions[d]["num"])
                    reversals.append({
                        "decision": did, "title": decisions[did]["title"], "status": decisions[did]["status"],
                        "from": [label(did, s) for s in t["from"]], "to": [label(did, s) for s in t["to"]],
                        "withdrawn": t["withdrawn"], "at": t["at"], "by": t["by"], "note": t["note"],
                        "upstream": sorted(ancestors, key=lambda d: decisions[d]["num"]),
                        "goals": goals_of.get(did, []), "invalidated": hit})
            reversals.sort(key=lambda x: x["at"], reverse=True)

            abandoned = []
            for gid, g in goals.items():
                if g["status"] != "abandoned":
                    continue
                under = {gid} | self._reach(gid, subgoals)
                spent = {d for u in under for d in decisions_of.get(u, [])}
                abandoned.append({"goal": gid, "title": g["title"], "note": g["status_note"], "closed_at": g["closed_at"],
                                  "decisions": len(spent),
                                  "resolved": sum(1 for d in spent if decisions[d]["status"] == "resolved")})
            abandoned.sort(key=lambda x: x["closed_at"] or "", reverse=True)
            return {"dead_ends": dead_ends[:50], "reversals": reversals, "abandoned_goals": abandoned}

    # ------------------------------------------------------------------ resumption

    # `skipped`: what the resumer left alone because the agent is still waiting on it live (`decide wait`).
    # `waiting`: what it hasn't run yet because something else runs the session (see `WAKE_DUE`).
    RESUME_EVENTS = ("started", "queued", "finished", "failed", "manual", "skipped", "waiting", "requested")

    @staticmethod
    def _resume_request(subject: str, state: dict | None, body: dict) -> dict:
        """What a request to wake a session again (`requested`, a person's "Resume again") records: the news it's
        about, the latest there is to tell. Refused when there's nothing to tell, when it's being told right now,
        and when the request was about older news."""
        state = state or {}
        if not state.get("trigger") or state.get("status") in ("armed", "held", "cancelled"):
            why = f"it waits for {state['wait']['id']}" if state.get("status") == "held" else "there's nothing to tell it"
            raise ApiError(409, f"{subject}'s session can't be resumed now: {why}")
        if state["status"] == "started":
            raise ApiError(409, f"{subject}'s session is being resumed right now")
        if body.get("trigger_seq") not in (None, state["trigger_seq"]):
            raise ApiError(409, f"{subject} has newer news for its session than you asked about: look again")
        note = _opt_type(body, "note", str, "").strip()
        return {"trigger_seq": state["trigger_seq"]} | ({"note": note} if note else {})

    def resume_event(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        did = norm_id(raw_id)
        kind = body.get("status")
        if kind not in self.RESUME_EVENTS:
            raise ApiError(400, f"status must be one of {', '.join(self.RESUME_EVENTS)}")
        with self.tx():
            row = self._decision_row(did, scope)
            if not row["resume"]:
                raise ApiError(400, f"{did} has no resume target")
            data = (self._resume_request(did, self._resume_state(did, row), body) if kind == "requested" else
                    {k: v for k, v in body.items() if k != "status"})
            self._touch(did)
            self._event(did, f"resume.{kind}", actor, data)
            return self._decision_dict(did)

    def goal_resume_event(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """The resumer's (or a person's) report on waking a goal's steward."""
        gid = norm_goal_id(raw_id)
        kind = body.get("status")
        if kind not in self.RESUME_EVENTS:
            raise ApiError(400, f"status must be one of {', '.join(self.RESUME_EVENTS)}")
        with self.tx():
            row = self._goal_row(gid, scope)
            if not row["steward"]:
                raise ApiError(400, f"{gid} has no steward to resume")
            data = (self._resume_request(gid, self._steward_state(gid, row, self._proof_view(gid, row)), body)
                    if kind == "requested" else {k: v for k, v in body.items() if k != "status"})
            self._event(None, f"resume.{kind}", actor, data, goal_id=gid)
            return self._goal_dict(gid)

    # ------------------------------------------------------------------ waits: resumed once several things settle

    def _settled(self, subject: str) -> bool:
        """Whether a decision is closed, or a goal achieved or abandoned."""
        if subject.startswith("G-"):
            return self.conn.execute("SELECT status FROM goals WHERE id=?", (subject,)).fetchone()["status"] != "active"
        return self.conn.execute("SELECT status FROM decisions WHERE id=?", (subject,)).fetchone()["status"] != "open"

    def _waits_naming(self, subject: str, cond: str = "", args=()) -> list:
        return [w for w in self.conn.execute(f"SELECT * FROM waits WHERE subjects LIKE ?{cond} ORDER BY num",
                                             (f'%"{subject}"%', *args)).fetchall()
                if subject in json.loads(w["subjects"])]

    def _settle_waits(self, subject: str, etype: str, seq: int):
        """`subject` was just settled by event `seq`: each wait for it whose decisions and goals are now all
        settled is done (`wait.done`), which is what wakes its session."""
        for w in self._waits_naming(subject, " AND status='waiting'"):
            if all(self._settled(x) for x in json.loads(w["subjects"])):
                done = self._event(None, "wait.done", WAIT_ACTOR,
                                   {"wait": w["id"], "by": subject, "by_event": etype, "by_seq": seq}, space=w["space"])
                self.conn.execute("UPDATE waits SET status='done', closed_seq=?, closed_at=? WHERE id=?",
                                  (done, now_iso(), w["id"]))

    def _holding_wait(self, subject: str, resume: dict | None, trigger: str, seq: int):
        """The wait that tells the session this news (event `seq`) along with the rest, instead of it waking the
        session on its own: one of the same session's, for `subject`, made before the news and not done before it.
        A cancelled wait holds nothing: cancelling marks what it held as heard."""
        if not resume or trigger not in WAIT_HELD:
            return None
        for w in self._waits_naming(subject, " AND status != 'cancelled' AND created_seq < ? AND "
                                             "(closed_seq IS NULL OR closed_seq > ?)", (seq, seq)):
            if json.loads(w["resume"])["session_id"] == resume.get("session_id"):
                return w
        return None

    def _held_state(self, state: dict, w) -> dict:
        """A decision's or proof's news that wait `w` holds: `held` (it doesn't wake the session itself), with
        where the wait stands. Once the wait is done, the wait's wake-up is the one that tells it."""
        return {k: state[k] for k in ("trigger", "trigger_seq", "since")} | {
            "status": "held", "wait": self._wait_brief(w)}

    def _wait_subject(self, subject: str) -> dict:
        """One thing a wait waits for, and how it went: enough to tell the agent without another lookup."""
        if subject.startswith("G-"):
            row = self._goal_row(subject)
            out = {"id": subject, "kind": "goal", "title": row["title"], "status": row["status"],
                   "url": f"{self.cfg.public_url}/g/{subject}", "settled": row["status"] != "active"}
            ev = out["settled"] and self.conn.execute(
                "SELECT * FROM events WHERE goal_id=? AND type=? ORDER BY seq DESC LIMIT 1",
                (subject, GOAL_EVENTS[row["status"]])).fetchone()
            note = row["status_note"]
        else:
            row = self._decision_row(subject)
            out = {"id": subject, "kind": "decision", "title": row["title"], "status": row["status"],
                   "url": f"{self.cfg.public_url}/d/{subject}", "settled": row["status"] != "open"}
            ev = out["settled"] and self.conn.execute(
                "SELECT * FROM events WHERE decision_id=? AND type=? ORDER BY seq DESC LIMIT 1",
                (subject, TERMINAL_EVENTS[row["status"]])).fetchone()
            res = json.loads(row["resolution"]) if row["resolution"] else {}
            note = res.get("note") or (json.loads(ev["data"]).get("note") if ev else "") or ""
            out |= {"outcome": self._outcome(row), "priority": row["priority"], "due_at": row["due_at"],
                    "due_reason": row["due_reason"], "fallback": self._fallback_view(row)}
        if ev:
            out |= {"by": ev["actor"], "at": ev["ts"], "note": note}
        return out

    def _wait_resume_state(self, row) -> dict:
        """`armed` while it waits; once done, where waking its session stands (as a decision's `resume_state`);
        `cancelled` when it was called off."""
        if row["status"] == "waiting":
            return {"status": "armed"}
        if row["status"] == "cancelled":
            return {"status": "cancelled"}
        return self._wake_state("wait", row["id"], "wait.done", row["closed_seq"], row["closed_at"])

    def _wait_brief(self, w) -> dict:
        subjects = json.loads(w["subjects"])
        return {"id": w["id"], "status": w["status"], "agent": json.loads(w["resume"])["agent"],
                "created_by": w["created_by"], "subjects": subjects,
                "settled": [x for x in subjects if self._settled(x)], "resume_state": self._wait_resume_state(w)}

    def _wait_dict(self, row) -> dict:
        resume = json.loads(row["resume"])
        subjects = [self._wait_subject(x) for x in json.loads(row["subjects"])]
        return {"id": row["id"], "space": row["space"], "status": row["status"], "created_by": row["created_by"],
                "created_at": row["created_at"], "closed_at": row["closed_at"], "subjects": subjects,
                "settled": sum(x["settled"] for x in subjects), "resume": resume,
                "resume_command": manual_command(resume), "resume_state": self._wait_resume_state(row)}

    def _wait_row(self, wid: str, scope: Scope = ALL):
        row = self.conn.execute("SELECT * FROM waits WHERE id=?", (wid,)).fetchone()
        if not row or not scope.allows(row["space"]):
            raise ApiError(404, f"no wait {wid}")
        return row

    def _waits_for(self, subject: str) -> list[dict]:
        """The waits still waiting for a decision or goal, for its page."""
        return [self._wait_brief(w) for w in self._waits_naming(subject, " AND status='waiting'")]

    def create_wait(self, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """`{on: [decision and goal ids], resume}`: wake the session `resume` once, when every decision in `on` is
        closed and every goal achieved or abandoned. Until then, their outcomes don't wake it one by one. The same
        session waiting for the same things again gets the wait it has."""
        raw = _opt_type(body, "on", list)
        if not raw:
            raise ApiError(400, "on: the decisions (D-12) and goals (G-7) to wait for")
        ids = list(dict.fromkeys(norm_subject(x) for x in raw))
        resume = _resume(body.get("resume"))
        if not resume:
            raise ApiError(400, "resume: the session to wake once they're settled ({session_id, agent, machine, "
                                "cwd}); `decide after` records the one it runs in. Without a session, wait live with "
                                "`decide wait " + " ".join(ids) + "`")
        with self.tx():
            resume, more = self._leashed(resume)
            spaces = {(self._goal_row(x, scope) if x.startswith("G-") else self._decision_row(x, scope))["space"]
                      for x in ids}
            if len(spaces) > 1:
                raise ApiError(400, f"{', '.join(ids)} are in different spaces; a wait is for one space")
            space = spaces.pop()
            for w in self.conn.execute("SELECT * FROM waits WHERE status='waiting' AND space=?", (space,)).fetchall():
                if set(json.loads(w["subjects"])) == set(ids) and \
                        json.loads(w["resume"])["session_id"] == resume["session_id"]:
                    self._ask_more(None, resume, more, actor, space)
                    return self._wait_dict(w)
            if all(self._settled(x) for x in ids):
                raise ApiError(409, f"{', '.join(ids)} {'are all' if len(ids) > 1 else 'is'} settled already: there's "
                                    "nothing to wait for. `decide get` and `decide goal get` say how each went.")
            num = self.conn.execute("SELECT COALESCE(MAX(num), 0) + 1 FROM waits").fetchone()[0]
            wid, ts = f"W-{num}", now_iso()
            seq = self._event(None, "wait.created", actor, {"wait": wid, "on": ids, "resume": resume}, space=space)
            self.conn.execute("INSERT INTO waits (id, num, space, subjects, resume, created_by, created_seq, created_at) "
                              "VALUES (?,?,?,?,?,?,?,?)", (wid, num, space, canonical(ids), canonical(resume), actor,
                                                           seq, ts))
            self._ask_more(None, resume, more, actor, space)
            return self._wait_dict(self._wait_row(wid))

    def get_wait(self, raw_id: str, scope: Scope = ALL) -> dict:
        wid = norm_wait_id(raw_id)
        with self.lock:
            return self._wait_dict(self._wait_row(wid, scope))

    def list_waits(self, status: str | None = "waiting", subject: str | None = None, scope: Scope = ALL) -> list[dict]:
        if status not in (None, "all", *WAIT_STATUSES):
            raise ApiError(400, f"status must be one of {', '.join(WAIT_STATUSES)} or all")
        cond, args = scope.where("space")
        if status and status != "all":
            cond, args = cond + " AND status=?", [*args, status]
        with self.lock:
            rows = self.conn.execute(f"SELECT * FROM waits WHERE 1=1{cond} ORDER BY num DESC", args).fetchall()
            if subject:
                subject = norm_subject(subject)
                rows = [w for w in rows if subject in json.loads(w["subjects"])]
            return [self._wait_dict(w) for w in rows]

    def cancel_wait(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """Call a wait off. What it held back (outcomes that would have woken the session) counts as heard now, so
        nothing wakes the session with it later: the answer lists it under `unheard`, for whoever cancelled to read."""
        wid = norm_wait_id(raw_id)
        with self.tx():
            row = self._wait_row(wid, scope)
            if row["status"] != "waiting":
                raise ApiError(409, f"{wid} is {row['status']}: there's nothing to call off")
            held = []
            for x in json.loads(row["subjects"]):
                if x.startswith("G-"):
                    goal = self._goal_row(x)
                    state = self._steward_state(x, goal, self._proof_view(x, goal)) or {}
                else:
                    state = self._resume_state(x, self._decision_row(x)) or {}
                if state.get("status") == "held" and state["wait"]["id"] == wid:
                    held.append((x, state["trigger_seq"]))
            seq = self._event(None, "wait.cancelled", actor, {"wait": wid, "note": _opt_type(body, "note", str, "")},
                              space=row["space"])
            self.conn.execute("UPDATE waits SET status='cancelled', closed_seq=?, closed_at=? WHERE id=?",
                              (seq, now_iso(), wid))
            for x, trigger_seq in held:
                data = {"trigger_seq": trigger_seq, "note": f"heard when {wid} was cancelled"}
                if x.startswith("G-"):
                    self._event(None, "resume.manual", actor, data, goal_id=x)
                else:
                    self._event(x, "resume.manual", actor, data)
            out = self._wait_dict(self._wait_row(wid))
            return out | {"unheard": [s for s in out["subjects"] if s["id"] in {x for x, _ in held}]}

    def wait_resume_event(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """The resumer's (or a person's) report on waking a wait's session once it's done."""
        wid = norm_wait_id(raw_id)
        kind = body.get("status")
        if kind not in self.RESUME_EVENTS:
            raise ApiError(400, f"status must be one of {', '.join(self.RESUME_EVENTS)}")
        with self.tx():
            row = self._wait_row(wid, scope)
            if row["status"] != "done":
                raise ApiError(409, f"{wid} is {row['status']}: its session is woken once it's done")
            data = (self._resume_request(wid, self._wait_resume_state(row), body) if kind == "requested" else
                    {k: v for k, v in body.items() if k != "status"})
            self._event(None, f"resume.{kind}", actor, data | {"wait": wid}, space=row["space"])
            return self._wait_dict(self._wait_row(wid))

    def watch(self, raw_ids: list[str], types: list[str], after: int, timeout: float, actor: str = "api",
              scope: Scope = ALL, session: str | None = None) -> dict:
        """Long-poll several decisions and goals at once (`decide wait D-12 G-7`): their events after `after` that
        match `types`, but for those this waiter was silenced for. Counts as a live wait on each of them, which the
        resumer leaves to hear for itself."""
        ids = list(dict.fromkeys(norm_subject(x) for x in raw_ids))
        if not ids:
            raise ApiError(400, "on: the decisions and goals to watch")
        cond, args = scope.where("space")
        with self.lock:
            for x in ids:
                self._goal_row(x, scope) if x.startswith("G-") else self._decision_row(x, scope)
        dids, gids = [x for x in ids if x.startswith("D-")], [x for x in ids if x.startswith("G-")]
        marks = lambda xs: ",".join("?" * len(xs))
        sql = (f"SELECT * FROM events WHERE seq > ? AND (decision_id IN ({marks(dids)}) OR goal_id IN ({marks(gids)}))"
               f"{cond} ORDER BY seq")
        with ExitStack() as stack:
            if timeout > 0:
                for x in ids:
                    stack.enter_context(self._waiting((x, actor, tuple(types), session)))
            deadline = time.monotonic() + timeout
            with self.cond:
                while True:
                    evs = [e for e in (self._event_dict(r) for r in self.conn.execute(sql, (after, *dids, *gids, *args)))
                           if event_matches(types, e["type"])
                           and f"poll:{actor}" not in e["data"].get("silenced", ())][:200]
                    remaining = deadline - time.monotonic()
                    if evs or remaining <= 0:
                        return {"events": evs, "cursor": evs[-1]["seq"] if evs else self.cursor()}
                    self.cond.wait(remaining)

    def resumes_due(self, machine: str, max_age: float | None = None, scope: Scope = ALL) -> list[dict]:
        """The decisions, goals and waits whose session on `machine` is still to be woken: `waiting` (held off
        because something else runs it, or for the agent's usage limit) and `pending` (not picked up yet, or asked
        to be resumed again: `requested`). A pending one is only listed if its news came within `max_age` seconds
        (when given) or it was asked for again. The resumer picks these up when it starts, and any its event feed
        missed: one woken while a run of it was still going on, one whose event came while the connection was
        down. `since`: when it became due, for the resumer to leave a fresh one to its feed."""
        cond, args = scope.where("space")
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max_age)).isoformat(timespec="milliseconds") \
            .replace("+00:00", "Z") if max_age else ""
        out = []
        with self.lock:
            for col, table in (("decision_id", "decisions"), ("goal_id", "goals")):
                # Held off once, or with something recent: the rest have nothing left to wake their session with.
                for row in self.conn.execute(
                        f"SELECT * FROM {table} WHERE id IN (SELECT DISTINCT {col} FROM events WHERE "
                        f"type IN ('resume.waiting', 'resume.requested') OR ts>=?){cond} ORDER BY id",
                        (cutoff, *args)).fetchall():
                    if table == "goals":
                        resume = json.loads(row["steward"] or "null")
                        state = resume and self._steward_state(row["id"], row, self._proof_view(row["id"], row))
                    else:
                        resume, state = json.loads(row["resume"] or "null"), self._resume_state(row["id"], row)
                    if resume and resume.get("machine") == machine:
                        out += self._due(row["id"], state, cutoff)
            for row in self.conn.execute(f"SELECT * FROM waits WHERE status='done'{cond} ORDER BY num", args).fetchall():
                if json.loads(row["resume"]).get("machine") == machine:
                    out += self._due(row["id"], self._wait_resume_state(row), cutoff)
        return out

    def proofs_due(self, machine: str, scope: Scope = ALL) -> list[dict]:
        """The proofs asked for on `machine` that no resumer has started, however long ago: it was offline, or its
        event feed missed the request. A proof looks at how things are when it runs, so a late one is as good."""
        cond, args = scope.where("space")
        with self.lock:
            rows = self.conn.execute("SELECT * FROM goals WHERE kind='outcome' AND status='active' AND proof IS NOT NULL"
                                     f"{cond} ORDER BY num", args).fetchall()
            views = [(row["id"], self._proof_view(row["id"], row)) for row in rows
                     if json.loads(row["proof"])["machine"] == machine]
        return [{"id": gid, "request_seq": p["run"]["seq"]} for gid, p in views
                if p["busy"] and p["run"]["status"] == "requested"]

    @staticmethod
    def _due(subject: str, state: dict | None, cutoff: str) -> list[dict]:
        state = state or {}
        if state.get("status") not in WAKE_DUE or (
                state["status"] == "pending" and not state.get("requested") and state["since"] < cutoff):
            return []
        return [{"id": subject, "status": state["status"], "trigger": state["trigger"],
                 "trigger_seq": state["trigger_seq"], "since": state["since"],
                 "reason": (state.get("detail") or {}).get("reason"), "requested": bool(state.get("requested"))}]

    def resumer_heartbeat(self, body: dict, actor: str, scope: Scope = ALL) -> dict:
        machine = str(body.get("machine") or body.get("host") or "default")
        clip = lambda x, n: str(x)[:n] if x else None
        runs = {(machine, r["id"]): {"pid": r.get("pid"), "ts": time.time(), "reported": now_iso(),
                          "at": clip(r.get("at"), 40), "said": clip(r.get("said"), 1000),
                          "doing": clip(r.get("doing"), 400), "asks_you": r.get("asks_you") is True,
                          "waiting": [clip(x, 300) for x in r.get("waiting") or [] if x][:3]
                          if isinstance(r.get("waiting"), list) else []}
                for r in body.get("runs") or [] if isinstance(r, dict) and isinstance(r.get("id"), str)}
        # The latest check of each standard it runs: when, what it found, how long its condition has lasted.
        checks = {}
        for c in body.get("checks") or [] if isinstance(body.get("checks"), list) else []:
            if isinstance(c, dict) and isinstance(c.get("goal"), str) and c.get("condition") in CHECKED \
                    and isinstance(c.get("at"), str):
                checks[c["goal"]] = {"machine": machine, "hash": clip(c.get("hash"), 64), "at": clip(c["at"], 40),
                                     "condition": c["condition"], "checks": c.get("checks") if isinstance(
                                         c.get("checks"), int) else None, "next_at": clip(c.get("next_at"), 40),
                                     "exit_code": c.get("exit_code") if isinstance(c.get("exit_code"), int) else None,
                                     "output_tail": clip(c.get("output_tail"), 2000), "error": clip(c.get("error"), 500)}
        with self.lock:
            # A token's resumer says nothing about other spaces' runs and checks, nor drops what's known of them.
            runs = {k: v for k, v in runs.items() if self._sees(scope, k[1])}
            checks = {gid: c for gid, c in checks.items() if self._sees(scope, gid)}
            self.run_progress = {k: v for k, v in self.run_progress.items()
                                 if k[0] != machine or not self._sees(scope, k[1])} | runs
            news = {gid: c for gid, c in checks.items() if (self.standard_checks.get(gid) or {}).get("at") != c["at"]}
            self.standard_checks |= checks
            self.resumers[self._space_of(scope.token), machine] = {"name": actor, "pid": body.get("pid"), "machine": machine,
                                      "command": body.get("command"), "build": body.get("build"),
                                      "commit": body.get("commit") if isinstance(body.get("commit"), dict) else None,
                                      "last_seen": time.time(),
                                      "token": scope.token}
            asks = bool(scope.token and self.conn.execute(
                "SELECT feedback FROM tokens WHERE id=?", (scope.token,)).fetchone()["feedback"])
        if news:
            with self.tx():
                for gid, c in news.items():
                    try:
                        row = self._goal_row(gid, scope)
                    except ApiError:  # not a goal of this server
                        continue
                    at, proof = parse_ts(c["at"]), self._proof_view(gid, row)
                    if at and row["kind"] == "standard" and proof and proof["hash"] == c["hash"]:
                        at = min(at, datetime.now(timezone.utc)).astimezone(timezone.utc)
                        self.conn.execute("UPDATE goals SET checked_at=? WHERE id=?",
                                          (at.isoformat(timespec="seconds").replace("+00:00", "Z"), gid))
        # `feedback`: whether this machine is opted in to its sessions being asked for feedback.
        return self.resumer_status(machine, scope, self._space_of(scope.token)) | {"feedback": asks}

    def _space_of(self, token: str | None) -> str | None:
        row = token and self.conn.execute("SELECT space FROM tokens WHERE id=?", (token,)).fetchone()
        return row["space"] if row else None

    def _resumer_on(self, machine: str, space: str | None) -> dict | None:
        """The resumer that serves a space's sessions on a machine: that space's own, or the admin's. The one heard
        last, if both are there."""
        return max((r for (s, m), r in self.resumers.items() if m == machine and s in (None, space)),
                   key=lambda r: r["last_seen"], default=None)

    def _resumer_dict(self, r: dict) -> dict:
        return {"online": time.time() - r["last_seen"] < 90, "name": r["name"], "pid": r["pid"],
                "machine": r["machine"], "command": r["command"], "build": r["build"], "commit": r["commit"],
                "token": r["token"],
                "last_seen": datetime.fromtimestamp(r["last_seen"], timezone.utc).isoformat(timespec="seconds")
                .replace("+00:00", "Z")}

    def _sees(self, scope: Scope, subject: str) -> bool:
        """Whether a decision, goal or wait is one the caller may see."""
        if scope.everything:
            return True
        table = {"D": "decisions", "G": "goals", "W": "waits"}.get(subject[:1])
        row = table and self.conn.execute(f"SELECT space FROM {table} WHERE id=?", (subject,)).fetchone()
        return bool(row) and scope.allows(row["space"])

    def resumer_status(self, machine: str | None = None, scope: Scope = ALL, space: str | None = None) -> dict:
        """Status of the resumer on one machine, or (no machine) of the most recently seen one,
        plus all of them under `resumers`. A token sees those of its space's machines, and those
        without a token of their own (the admin's), which serve every space. `space`: only those that serve that one,
        since a machine of the same name can be another space's."""
        with self.lock:
            seen = sorted((r for (at, _), r in self.resumers.items() if at is None or (
                scope.allows(at) and at == (space or at))),
                          key=lambda r: r["last_seen"], reverse=True)
        everyone = [self._resumer_dict(r) for r in seen]
        if machine:
            main = next((r for r in everyone if r["machine"] == machine),
                        {"online": False, "last_seen": None, "machine": machine})
        else:
            main = next((r for r in everyone if r["online"]), everyone[0] if everyone else
                        {"online": False, "last_seen": None})
        started = datetime.fromtimestamp(self.started, timezone.utc).isoformat(timespec="seconds")
        return main | {"resumers": everyone, "server_started": started.replace("+00:00", "Z"),
                       "server_uptime": round(time.time() - self.started)}

    def forget_resumer(self, machine: str, scope: Scope = ALL) -> dict:
        """Drop a machine from the resumers seen, every space's. One that's still running is back at its next heartbeat."""
        self._admin(scope)
        with self.lock:
            keys = [k for k in self.resumers if k[1] == machine]
            if not keys:
                raise ApiError(404, f"no resumer seen on {machine!r}")
            for k in keys:
                del self.resumers[k]
        return {"forgotten": machine}

    # ------------------------------------------------------------------ feedback

    def _feedback_row(self, fid: str, scope: Scope = ALL):
        row = self.conn.execute("SELECT * FROM feedback WHERE id=?", (fid,)).fetchone()
        if not row or not scope.allows(row["space"]):
            raise ApiError(404, f"no feedback {fid}")
        return row

    def _feedback_id(self, raw: str, scope: Scope = ALL) -> str:
        """The id (F-4) of the feedback named by its id or by its uid (fb-…)."""
        if re.fullmatch(r"(?i)\s*fb-[0-9a-f]+\s*", str(raw)):
            row = self.conn.execute("SELECT id, space FROM feedback WHERE uid=?", (str(raw).strip().lower(),)).fetchone()
            if not row or not scope.allows(row["space"]):
                raise ApiError(404, f"no feedback {raw!r}")
            return row["id"]
        return norm_feedback_id(raw)

    def _feedback_dict(self, row) -> dict:
        return {"id": row["id"], "uid": row["uid"], "space": row["space"], "kind": row["kind"], "title": row["title"],
                "body": row["body"], "actor": row["actor"],
                "session": json.loads(row["session"]) if row["session"] else None, "status": row["status"],
                "status_note": row["status_note"], "created_at": row["created_at"], "updated_at": row["updated_at"],
                "url": f"{self.cfg.public_url}/feedback#{row['id']}"}

    @staticmethod
    def _ask_dict(row) -> dict:
        return {"session_id": row["session_id"], "space": row["space"], "agent": row["agent"],
                "machine": row["machine"], "about": json.loads(row["about"]), "status": row["status"],
                "asked_at": row["asked_at"], "finished_at": row["finished_at"], "bumps": json.loads(row["bumps"])}

    def send_feedback(self, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """Feedback on Decisions itself, from an agent (or anyone): `kind` is one of FEEDBACK_KINDS, `session`
        the agent session it comes from."""
        kind = body.get("kind")
        if kind not in FEEDBACK_KINDS:
            raise ApiError(400, f"kind must be one of {', '.join(FEEDBACK_KINDS)}")
        title, text = _req_str(body, "title"), _opt_type(body, "body", str, "")
        session = _resume(body.get("session"))
        session = session and {k: v for k, v in session.items() if k not in ("prompt", "started_as", "why")}
        with self.tx():
            space = self._space_for(scope, body.get("space"))
            num = self.conn.execute("SELECT COALESCE(MAX(num), 0) + 1 FROM feedback").fetchone()[0]
            ts = now_iso()
            self.conn.execute(
                "INSERT INTO feedback (id, uid, num, space, kind, title, body, actor, session, created_at, "
                "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (f"F-{num}", new_feedback_uid(), num, space, kind, title, text, actor,
                 canonical(session) if session else None, ts, ts))
            out = self._feedback_dict(self._feedback_row(f"F-{num}"))
            self._event(None, "feedback.sent", actor, {"feedback": out}, space)
            return out

    def list_feedback(self, status=None, space=None, scope: Scope = ALL) -> dict:
        """Feedback, newest first, and the sessions most recently asked for it."""
        cond, args = scope.where("space")
        if space:
            cond, args = cond + " AND space=?", [*args, space]
        with self.lock:
            asks = self.conn.execute(
                "SELECT * FROM feedback_asks WHERE 1=1" + cond + " ORDER BY asked_at DESC LIMIT 20", args).fetchall()
            if status and status != "all":
                cond, args = cond + " AND status=?", [*args, status]
            rows = self.conn.execute("SELECT * FROM feedback WHERE 1=1" + cond + " ORDER BY num DESC", args).fetchall()
            return {"feedback": [self._feedback_dict(r) for r in rows], "asks": [self._ask_dict(r) for r in asks]}

    def get_feedback(self, raw_id: str, scope: Scope = ALL) -> dict:
        with self.lock:
            return self._feedback_dict(self._feedback_row(self._feedback_id(raw_id, scope), scope))

    def update_feedback(self, raw_id: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """Mark feedback reported upstream, done or dismissed (or open again), with a note on why."""
        status = body.get("status")
        if status not in FEEDBACK_STATUSES:
            raise ApiError(400, f"status must be one of {', '.join(FEEDBACK_STATUSES)}")
        note = _opt_type(body, "note", str, "")
        with self.tx():
            fid = self._feedback_id(raw_id, scope)
            row = self._feedback_row(fid, scope)
            if status != row["status"] or note != row["status_note"]:
                self.conn.execute("UPDATE feedback SET status=?, status_note=?, updated_at=? WHERE id=?",
                                  (status, note, now_iso(), fid))
                self._event(None, "feedback.updated", actor,
                            {"id": fid, "status": [row["status"], status], "note": note}, row["space"])
            return self._feedback_dict(self._feedback_row(fid))

    def close_fixed_feedback(self, fixed: dict[str, str], commit: dict | None = None) -> list[dict]:
        """Mark done the feedback here that the code this server runs says it addresses: `fixed` is
        {uid: what was done} (decisions/fixed.txt), `commit` the commit that code is. Only feedback that's open
        or reported, and each piece once: one that was opened again afterwards stays open. Returns what it closed."""
        closed = []
        with self.tx():
            before = {json.loads(r["data"])["id"] for r in self.conn.execute(
                "SELECT data FROM events WHERE type='feedback.updated' AND actor=?", (FIXED_ACTOR,))}
            for row in self.conn.execute("SELECT * FROM feedback WHERE status IN ('open', 'reported') ORDER BY num").fetchall():
                if row["uid"] not in fixed or row["id"] in before:
                    continue
                note = "Addressed by the update" + (f" to {commit['hash'][:7]}" if commit else "") + (
                    f": {fixed[row['uid']]}" if fixed[row["uid"]] else ".")
                self.conn.execute("UPDATE feedback SET status='done', status_note=?, updated_at=? WHERE id=?",
                                  (note, now_iso(), row["id"]))
                self._event(None, "feedback.updated", FIXED_ACTOR,
                            {"id": row["id"], "status": [row["status"], "done"], "note": note}, row["space"])
                closed.append(self._feedback_dict(self._feedback_row(row["id"])))
        return closed

    def feedback_due(self, machine: str, scope: Scope = ALL) -> list[dict]:
        """Sessions on `machine` to ask for feedback now: everything they waited on has happened (each decision
        is closed and each goal achieved or abandoned, and they've been resumed with the news), nothing has
        happened to any of it for FEEDBACK_QUIET, and the last of it was within FEEDBACK_WINDOW. A session
        isn't asked twice, nor when it already sent feedback by itself."""
        cond, args = scope.where("space")
        with self.lock:
            sessions: dict[str, dict] = {}

            def add(resume, row):
                if resume and resume.get("machine") == machine:
                    s = sessions.setdefault(resume["session_id"], {"resume": resume, "space": row["space"], "on": []})
                    s["on"].append(row)

            for row in self.conn.execute("SELECT * FROM decisions WHERE resume IS NOT NULL" + cond, args).fetchall():
                add(json.loads(row["resume"]), row)
            for row in self.conn.execute("SELECT * FROM goals WHERE steward IS NOT NULL" + cond, args).fetchall():
                add(json.loads(row["steward"]), row)
            # A session with a wait still waiting, or still to be woken when it's done, isn't done.
            busy = {json.loads(w["resume"])["session_id"] for w in self.conn.execute(
                "SELECT * FROM waits WHERE status != 'cancelled'" + cond, args).fetchall()
                if w["status"] == "waiting" or self._wait_resume_state(w)["status"] in (*WAKE_DUE, "started")}
            done = {r[0] for r in self.conn.execute("SELECT session_id FROM feedback_asks")} | busy
            done |= {json.loads(r[0])["session_id"] for r in self.conn.execute(
                "SELECT session FROM feedback WHERE session IS NOT NULL")}
            now, due = datetime.now(timezone.utc), []
            for sid, s in sessions.items():
                is_goal = lambda row: row["id"].startswith("G-")
                if sid in done or any(row["status"] == ("active" if is_goal(row) else "open") for row in s["on"]):
                    continue
                ids = {goal: [row["id"] for row in s["on"] if is_goal(row) == goal] for goal in (False, True)}
                marks = lambda xs: ",".join("?" * len(xs))
                last = parse_ts(self.conn.execute(
                    f"SELECT MAX(ts) FROM events WHERE decision_id IN ({marks(ids[False])}) "
                    f"OR goal_id IN ({marks(ids[True])})", (*ids[False], *ids[True])).fetchone()[0])
                if not last or not FEEDBACK_QUIET <= (now - last).total_seconds() <= FEEDBACK_WINDOW:
                    continue
                states = [self._steward_state(row["id"], row, self._proof_view(row["id"], row)) if is_goal(row)
                          else self._resume_state(row["id"], row) for row in s["on"]]
                if any(state["status"] in (*WAKE_DUE, "started") for state in states):
                    continue  # still to be resumed with the news, or being resumed right now
                due.append({k: s["resume"].get(k) for k in ("session_id", "agent", "machine", "cwd")}
                           | {"space": s["space"], "about": sorted(ids[False] + ids[True], key=lambda i: (i[0], int(i[2:])))})
            return due

    def feedback_ask(self, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """A resumer's report on asking a session for feedback. `started` claims the session (409 if it has
        been asked before), with `agent`, `machine`, what it waited on (`about`) and the commands that failed in
        it (`bumps`); then `finished` or `failed`."""
        status, sid = body.get("status"), _req_str(body, "session_id")
        if status not in FEEDBACK_ASK_EVENTS:
            raise ApiError(400, f"status must be one of {', '.join(FEEDBACK_ASK_EVENTS)}")
        detail = {k: v for k, v in body.items() if k not in ("status", "space")}
        with self.tx():
            row = self.conn.execute("SELECT * FROM feedback_asks WHERE session_id=?", (sid,)).fetchone()
            if status == "started":
                if row:
                    raise ApiError(409, f"session {sid} has been asked for feedback")
                about, bumps = _opt_type(body, "about", list, []), _opt_type(body, "bumps", list, [])
                self.conn.execute(
                    "INSERT INTO feedback_asks (session_id, space, agent, machine, about, status, asked_at, bumps) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (sid, self._space_for(scope, body.get("space")), _req_str(body, "agent"),
                     _req_str(body, "machine"), canonical(about), status, now_iso(), canonical(bumps)))
            elif not row or not scope.allows(row["space"]):
                raise ApiError(404, f"session {sid} hasn't been asked for feedback")
            else:
                self.conn.execute("UPDATE feedback_asks SET status=?, finished_at=? WHERE session_id=?",
                                  (status, now_iso(), sid))
            row = self.conn.execute("SELECT * FROM feedback_asks WHERE session_id=?", (sid,)).fetchone()
            self._event(None, FEEDBACK_ASK_EVENTS[status], actor, detail, row["space"])
            return self._ask_dict(row)

    # ------------------------------------------------------------------ sessions

    def _session_rows(self, sid: str | None, scope: Scope) -> dict[str, dict[str, list]]:
        """Everything an agent session left here, by session id (or only `sid`'s): the decisions it asked
        (`resume`), the goals it's the steward of, its waits, the feedback it sent, and its asking for feedback."""
        cond, args = scope.where("space")
        out: dict[str, dict[str, list]] = {}
        for part, sql, key in (
                ("decisions", "SELECT * FROM decisions WHERE resume IS NOT NULL", "$.session_id"),
                ("goals", "SELECT * FROM goals WHERE steward IS NOT NULL", "$.session_id"),
                ("waits", "SELECT * FROM waits WHERE 1=1", "$.session_id"),
                ("feedback", "SELECT * FROM feedback WHERE session IS NOT NULL", "$.session_id")):
            col = {"decisions": "resume", "goals": "steward", "waits": "resume", "feedback": "session"}[part]
            match = f" AND json_extract({col}, '{key}')=?" if sid else f" AND json_extract({col}, '{key}') IS NOT NULL"
            for row in self.conn.execute(sql + match + cond + " ORDER BY created_at", ((sid,) if sid else ()) + tuple(args)):
                out.setdefault(json.loads(row[col]).get("session_id"), {}).setdefault(part, []).append(row)
        for row in self.conn.execute("SELECT * FROM feedback_asks WHERE 1=1" + (" AND session_id=?" if sid else "")
                                     + cond, ((sid,) if sid else ()) + tuple(args)):
            out.setdefault(row["session_id"], {}).setdefault("asks", []).append(row)
        return out

    def _session_identity(self, sid: str, rows: dict[str, list]) -> dict:
        """Who the session is, as the latest thing it left here says: agent, machine, cwd, permissions."""
        seen = [(r["created_at"], json.loads(r["resume"])) for r in rows.get("decisions", [])]
        seen += [(r["updated_at"], json.loads(r["steward"])) for r in rows.get("goals", [])]
        seen += [(r["created_at"], json.loads(r["resume"])) for r in rows.get("waits", [])]
        seen += [(r["created_at"], json.loads(r["session"])) for r in rows.get("feedback", [])]
        seen += [(r["asked_at"], {"session_id": sid, "agent": r["agent"], "machine": r["machine"]})
                 for r in rows.get("asks", [])]
        resume = max(seen, key=lambda x: x[0])[1]
        resume = {k: v for k, v in resume.items() if k != "prompt"}
        return resume | {"resume_command": manual_command(resume)}

    @staticmethod
    def _activity(kind: str, open_: bool, wake: dict | None, asks_you: str | None) -> str | None:
        """What a thing a session left here means for it now (SESSION_ACTIVITY), or None once it's all over."""
        status = (wake or {}).get("status")
        if status == "started":
            return "working"
        if status in WAKE_DUE:
            return "to_wake"
        if status in ("failed", "capped"):
            return "failed"
        if not open_:
            return None
        if asks_you:
            return "asks_you"
        return "waiting" if kind == "wait" else "open"

    def _session_dict(self, sid: str, rows: dict[str, list], history: int = 0, scope: Scope = ALL) -> dict:
        """A session's summary: who it is, what it's doing now (`state`, `now`), everything it left here, and with
        `history`, the latest that many events about any of it, newest first."""
        decisions, goals, waits = [], [], []
        for row in rows.get("decisions", []):
            wake = self._resume_state(row["id"], row)
            open_ = row["status"] == "open"
            decisions.append({"id": row["id"], "space": row["space"], "title": row["title"], "status": row["status"],
                              "priority": row["priority"], "due_at": row["due_at"], "created_at": row["created_at"],
                              "updated_at": row["updated_at"], "outcome": self._outcome(row),
                              "options": self._option_labels(row["id"]), "resume_state": wake,
                              "waiting_on": (locked := self._open_upstreams(row["id"]) if open_ else []),
                              # A locked decision isn't for the user yet: it waits for the ones it depends on.
                              "asks": (more := "permissions" if self._asks(row["id"]) else None),
                              "activity": "waiting" if locked and not more and self._activity("wait", True, wake, None) == "waiting"
                              else self._activity("decision", open_ or bool(more), wake, "decide" if open_ else more)})
        for row in rows.get("goals", []):
            p = self._proof_view(row["id"], row)
            wake = self._steward_state(row["id"], row, p)
            active = row["status"] == "active"
            # What the goal waits on the user for, as the GUI's inbox has it (`proofWaiting`). A wrong proof is the
            # agent's to propose anew; a run that never reported back is the user's to run again.
            ask, paused = None, active and row["kind"] == "standard" and self._pause(row) or {}
            if active and not p:  # only a pause in effect can be given another end
                ask = "pause" if paused.get("now") and paused.get("asked") else None
            elif active:
                ask = ("judge" if p["awaiting_verdict"] else (None if p["wrong_proof"] else "agree") if not p["agreed"]
                       else "rerun" if p["ready"] and not p["busy"] and not _proved(p)
                       else "pause" if paused.get("asked") else None)
            if not ask and active and self._asks(row["id"], p):
                ask = "permissions"
            goals.append({"id": row["id"], "space": row["space"], "title": row["title"], "status": row["status"],
                          "created_at": row["created_at"], "updated_at": row["updated_at"],
                          "proof": p and {"agreed": p["agreed"], "awaiting_verdict": p["awaiting_verdict"],
                                          "busy": p["busy"], "run": p["run"] and p["run"]["status"]},
                          "asks": ask, "resume_state": wake, "activity": self._activity("goal", active, wake, ask)})
        for row in rows.get("waits", []):
            wake = self._wait_resume_state(row)
            waits.append(self._wait_brief(row) | {"space": row["space"], "created_at": row["created_at"],
                                                  "closed_at": row["closed_at"],
                                                  "activity": self._activity("wait", row["status"] == "waiting",
                                                                             wake, None)})
        now = [dict(x, kind=kind) for kind, xs in (("decision", decisions), ("goal", goals), ("wait", waits))
               for x in xs if x["activity"]]
        now.sort(key=lambda x: SESSION_ACTIVITY.index(x["activity"]))
        identity = self._session_identity(sid, rows)
        spaces = sorted({r["space"] for part in rows.values() for r in part})
        dids, gids = [d["id"] for d in decisions], [g["id"] for g in goals]
        wids = [w["id"] for w in waits]
        fids = [r["id"] for r in rows.get("feedback", [])]
        marks = lambda xs: ",".join("?" * len(xs)) or "NULL"
        # Waits and feedback have no column in `events`: their events name them in their data.
        where = (f"(decision_id IN ({marks(dids)}) OR goal_id IN ({marks(gids)}) OR (decision_id IS NULL AND "
                 f"goal_id IS NULL AND (json_extract(data, '$.wait') IN ({marks(wids)}) OR (type='feedback.sent' AND "
                 "json_extract(data, '$.feedback.session.session_id')=?) OR (type='feedback.updated' AND "
                 f"json_extract(data, '$.id') IN ({marks(fids)})) OR (type LIKE 'feedback.ask%' AND "
                 "json_extract(data, '$.session_id')=?))))")
        # The feedback events are found by session id alone, and a session may have left some in other spaces.
        cond, scoped = scope.where("space")
        where, args = where + cond, (*dids, *gids, *wids, sid, *fids, sid, *scoped)
        first, last, count = self.conn.execute(f"SELECT MIN(ts), MAX(ts), COUNT(*) FROM events WHERE {where}",
                                               args).fetchone()
        resumes = self.conn.execute(f"SELECT COUNT(*) FROM events WHERE {where} AND type IN "
                                    "('resume.started', 'resume.queued', 'resume.manual')", args).fetchone()[0]
        out = {"session_id": sid, "session": identity, "spaces": spaces,
               "state": now[0]["activity"] if now else "idle", "now": now,
               "first_at": first, "last_at": last, "events": count, "resumes": resumes,
               "decisions": decisions, "goals": goals, "waits": waits,
               "feedback": [self._feedback_dict(r) for r in rows.get("feedback", [])],
               "feedback_ask": self._ask_dict(rows["asks"][-1]) if rows.get("asks") else None,
               "url": f"{self.cfg.public_url}/s/{urllib.parse.quote(sid, safe='')}"}
        if history:
            out["history"] = [self._event_dict(r) for r in self.conn.execute(
                f"SELECT * FROM events WHERE {where} ORDER BY seq DESC LIMIT ?", (*args, history))]
        return out

    def session(self, sid: str, scope: Scope = ALL, history: int = 500) -> dict:
        """One agent session: who it is, what it's doing now, and its history here."""
        sid = str(sid).strip()
        with self.lock:
            rows = self._session_rows(sid, scope).get(sid)
            if not rows:
                raise ApiError(404, f"no session {sid} here: it asked no decision, tends no goal, made no wait and "
                                    "sent no feedback. `decide sessions` lists those that did, with their full ids")
            return self._session_dict(sid, rows, history, scope)

    def sessions(self, scope: Scope = ALL, limit: int = 100) -> list[dict]:
        """The agent sessions that left something here, most recently active first, each as `session` gives it
        without its history and lists. Those with something going on now come first."""
        with self.lock:
            out = [self._session_dict(sid, rows, scope=scope) for sid, rows in self._session_rows(None, scope).items() if sid]
        out.sort(key=lambda s: s["last_at"] or "", reverse=True)
        out.sort(key=lambda s: s["state"] == "idle")
        return [{k: v for k, v in s.items() if k not in ("decisions", "goals", "waits", "feedback")}
                for s in out[:limit]]

    # ------------------------------------------------------------------ spaces and machine tokens

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def scope_for(self, token: str) -> Scope | None:
        """A machine token sees only its space; the admin token (config `token`) sees every space.
        Without an admin token auth is off: anyone sees everything, though a machine token still
        routes to its space. None = not authorized."""
        if token:
            with self.lock:
                row = self.conn.execute("SELECT id, space, last_used_at FROM tokens WHERE hash=?",
                                        (self._hash_token(token),)).fetchone()
                if row:
                    last = parse_ts(row["last_used_at"])
                    if not last or (datetime.now(timezone.utc) - last).total_seconds() > LAST_USED_EVERY:
                        self.conn.execute("UPDATE tokens SET last_used_at=? WHERE id=?", (now_iso(), row["id"]))
                    return Scope(frozenset({row["space"]}), row["space"], row["id"])
        if not self.cfg.token or hmac.compare_digest(token, self.cfg.token):
            return ALL
        return None

    @staticmethod
    def _admin(scope: Scope):
        if not scope.everything:
            raise ApiError(403, "only the admin token can manage spaces and tokens")

    def _space_row(self, name: str):
        row = self.conn.execute("SELECT * FROM spaces WHERE name=?", (name,)).fetchone()
        if not row:
            raise ApiError(404, f"no space {name!r}")
        return row

    def _space_dict(self, row) -> dict:
        n = self.conn.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(status='open'), 0) AS open FROM decisions WHERE space=?",
            (row["name"],)).fetchone()
        return {"name": row["name"], "color": row["color"], "deadline_days": row["deadline_days"],
                "effective_deadline_days": self.cfg.deadline_days if row["deadline_days"] is None
                else row["deadline_days"],
                "created_at": row["created_at"], "decisions": n["total"], "open": n["open"],
                "tokens": self.conn.execute("SELECT COUNT(*) FROM tokens WHERE space=?", (row["name"],)).fetchone()[0]}

    def list_spaces(self, scope: Scope = ALL) -> list[dict]:
        cond, args = scope.where("name")
        with self.lock:
            return [self._space_dict(r) for r in
                    self.conn.execute("SELECT * FROM spaces WHERE 1=1" + cond + " ORDER BY name", args).fetchall()]

    @staticmethod
    def _deadline_days(body: dict):
        days = _opt_type(body, "deadline_days", (int, float))
        if days is not None and days < 0:
            raise ApiError(400, "deadline_days must be >= 0 (0 = no default deadline)")
        return days

    @staticmethod
    def _color(body: dict):
        color = body.get("color")
        if color is not None and color not in SPACE_COLORS:
            raise ApiError(400, f"color must be one of {', '.join(SPACE_COLORS)}")
        return color

    def _free_color(self) -> str:
        """The first color no space has yet, or once they all have one, the one the fewest have."""
        used = [r[0] for r in self.conn.execute("SELECT color FROM spaces").fetchall()]
        return min(SPACE_COLORS, key=used.count)

    def create_space(self, body: dict, actor: str, scope: Scope = ALL) -> dict:
        self._admin(scope)
        name = _req_str(body, "name")
        if not SPACE_NAME.fullmatch(name):
            raise ApiError(400, "space names are 1-40 lowercase letters, digits, - and _")
        days, color = self._deadline_days(body), self._color(body)
        with self.tx():
            if self.conn.execute("SELECT 1 FROM spaces WHERE name=?", (name,)).fetchone():
                raise ApiError(409, f"space {name!r} already exists")
            self.conn.execute("INSERT INTO spaces (name, deadline_days, created_at, color) VALUES (?,?,?,?)",
                              (name, days, now_iso(), color or self._free_color()))
            out = self._space_dict(self._space_row(name))
            self._event(None, "space.created", actor, {"space": out}, name)
            return out

    def update_space(self, name: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        self._admin(scope)
        with self.tx():
            row = self._space_row(name)
            changes = {}
            if "deadline_days" in body:
                days = self._deadline_days(body)
                if days != row["deadline_days"]:
                    self.conn.execute("UPDATE spaces SET deadline_days=? WHERE name=?", (days, name))
                    changes["deadline_days"] = [row["deadline_days"], days]
            color = self._color(body)
            if color and color != row["color"]:
                self.conn.execute("UPDATE spaces SET color=? WHERE name=?", (color, name))
                changes["color"] = [row["color"], color]
            if changes:
                self._event(None, "space.updated", actor, {"changes": changes}, name)
            return self._space_dict(self._space_row(name))

    def delete_space(self, name: str, actor: str, scope: Scope = ALL) -> dict:
        """Only an empty space can go, and not the last one. Its machine tokens are revoked; its event
        chain stays."""
        self._admin(scope)
        with self.tx():
            self._space_row(name)
            if self.conn.execute("SELECT COUNT(*) FROM spaces").fetchone()[0] == 1:
                raise ApiError(409, "the only space can't be deleted")
            if self.conn.execute("SELECT 1 FROM decisions WHERE space=?", (name,)).fetchone():
                raise ApiError(409, f"space {name!r} still has decisions")
            if self.conn.execute("SELECT 1 FROM goals WHERE space=?", (name,)).fetchone():
                raise ApiError(409, f"space {name!r} still has goals")
            if self.conn.execute("SELECT 1 FROM subscriptions WHERE space=?", (name,)).fetchone():
                raise ApiError(409, f"space {name!r} still has webhooks")
            if self.conn.execute("SELECT 1 FROM feedback WHERE space=?", (name,)).fetchone():
                raise ApiError(409, f"space {name!r} still has feedback")
            self.conn.execute("DELETE FROM feedback_asks WHERE space=?", (name,))
            revoked = [self._token_dict(r) for r in
                       self.conn.execute("SELECT * FROM tokens WHERE space=?", (name,)).fetchall()]
            self.conn.execute("DELETE FROM tokens WHERE space=?", (name,))
            self.conn.execute("DELETE FROM spaces WHERE name=?", (name,))
            self._event(None, "space.deleted", actor, {"revoked_tokens": revoked}, name)
            self._forget_resumers_of([t["id"] for t in revoked])
            return {"deleted": name, "revoked_tokens": [t["id"] for t in revoked]}

    def _token_dict(self, row) -> dict:
        seen = sorted((r for r in self.resumers.values() if r.get("token") == row["id"]),
                      key=lambda r: r["last_seen"], reverse=True)
        return {"id": row["id"], "name": row["name"], "space": row["space"], "created_at": row["created_at"],
                "rolled_at": row["rolled_at"], "last_used_at": row["last_used_at"],
                "feedback": bool(row["feedback"]), "resumer": self._resumer_dict(seen[0]) if seen else None}

    def _token_row(self, tid: str):
        row = self.conn.execute("SELECT * FROM tokens WHERE id=?", (tid,)).fetchone()
        if not row:
            raise ApiError(404, f"no token {tid}")
        return row

    def list_tokens(self, scope: Scope = ALL) -> list[dict]:
        self._admin(scope)
        with self.lock:
            return [self._token_dict(r) for r in
                    self.conn.execute("SELECT * FROM tokens ORDER BY space, created_at").fetchall()]

    def create_token(self, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """A token for one machine in one space. The secret is in this response only."""
        self._admin(scope)
        name = _req_str(body, "name")[:60]
        secret = TOKEN_PREFIX + secrets.token_urlsafe(24)
        tid = "tok_" + secrets.token_hex(6)
        with self.tx():
            space = self._space_for(scope, body.get("space"))
            self.conn.execute("INSERT INTO tokens (id, name, space, hash, created_at) VALUES (?,?,?,?,?)",
                              (tid, name, space, self._hash_token(secret), now_iso()))
            out = self._token_dict(self._token_row(tid))
            self._event(None, "token.created", actor, {"token": out}, space)
            return out | {"token": secret}

    def roll_token(self, tid: str, actor: str, scope: Scope = ALL) -> dict:
        """Replace a token's secret: the old one stops working at once."""
        self._admin(scope)
        secret = TOKEN_PREFIX + secrets.token_urlsafe(24)
        with self.tx():
            row = self._token_row(tid)
            self.conn.execute("UPDATE tokens SET hash=?, rolled_at=?, last_used_at=NULL WHERE id=?",
                              (self._hash_token(secret), now_iso(), tid))
            self._event(None, "token.rolled", actor, {"token_id": tid, "name": row["name"]}, row["space"])
            return self._token_dict(self._token_row(tid)) | {"token": secret}

    def update_token(self, tid: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        """Rename a machine, move it to another space (the same secret then sees that space instead), or opt it
        in to (or out of) its sessions being asked for feedback. A move is logged in both spaces' chains."""
        self._admin(scope)
        with self.tx():
            row = self._token_row(tid)
            new = {"name": (_req_str(body, "name")[:60] if "name" in body else row["name"]),
                   "space": _opt_type(body, "space", str) or row["space"],
                   "feedback": _opt_type(body, "feedback", bool, bool(row["feedback"]))}
            self._space_row(new["space"])
            changes = {k: [bool(row[k]) if k == "feedback" else row[k], v] for k, v in new.items() if v != row[k]}
            if changes:
                self.conn.execute("UPDATE tokens SET name=?, space=?, feedback=? WHERE id=?",
                                  (new["name"], new["space"], int(new["feedback"]), tid))
                for space in dict.fromkeys((row["space"], new["space"])):
                    self._event(None, "token.updated", actor,
                                {"token_id": tid, "name": new["name"], "changes": changes}, space)
            return self._token_dict(self._token_row(tid))

    def revoke_token(self, tid: str, actor: str, scope: Scope = ALL) -> dict:
        self._admin(scope)
        with self.tx():
            row = self._token_row(tid)
            self.conn.execute("DELETE FROM tokens WHERE id=?", (tid,))
            self._event(None, "token.revoked", actor, {"token": self._token_dict(row)}, row["space"])
            self._forget_resumers_of([tid])
            return {"revoked": tid}

    def _forget_resumers_of(self, token_ids):
        """A deleted token's machines can't heartbeat any more: don't keep listing them as offline."""
        for key in [k for k, r in self.resumers.items() if r.get("token") in token_ids]:
            del self.resumers[key]

    # ------------------------------------------------------------------ options

    def _insert_options(self, did: str, items: list, actor: str) -> list[str]:
        row = self._decision_row(did)
        nxt = row["next_option"]
        pos = self.conn.execute(
            "SELECT COALESCE(MAX(position), 0) FROM options WHERE decision_id=?", (did,)).fetchone()[0]
        existing = {r["id"] for r in self.conn.execute("SELECT id FROM options WHERE decision_id=?", (did,))}
        added = []
        ts = now_iso()
        for item in items:
            if isinstance(item, str):
                item = {"label": item}
            if not isinstance(item, dict):
                raise ApiError(400, "each option must be an object with at least a 'label'")
            label = _req_str(item, "label")
            oid = item.get("id")
            if oid is None:
                while str(nxt) in existing:
                    nxt += 1
                oid = str(nxt)
                nxt += 1
            oid = str(oid)
            if oid in existing:
                raise ApiError(409, f"option id {oid!r} already exists in {did}")
            existing.add(oid)
            pos += 1
            suggested = bool(item.get("suggested"))
            self.conn.execute(
                """INSERT INTO options (decision_id, id, label, description, url, image, attributes,
                   attribute_meta, suggested_by, suggested_at, position, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (did, oid, label, _opt_type(item, "description", str, ""), _opt_type(item, "url", str),
                 self._option_image(did, item), canonical(_opt_type(item, "attributes", dict, {})),
                 canonical(_opt_type(item, "attribute_meta", dict, {})),
                 actor if suggested else None, ts if suggested else None, pos, ts, ts))
            added.append(oid)
        self.conn.execute("UPDATE decisions SET next_option=? WHERE id=?", (nxt, did))
        return added

    def add_options(self, raw_id: str, body, actor: str, scope: Scope = ALL, session: str | None = None) -> dict:
        did = norm_id(raw_id)
        items = body if isinstance(body, list) else body.get("options", [body])
        with self.tx():
            self._decision_row(did, scope)
            self._tell_dependents(did, actor, session, self._add_options(did, items, actor))
            return self._decision_dict(did)

    def _add_options(self, did: str, items: list, actor: str) -> list[str]:
        """Add options and log them; returns what changed, for the decisions that depend on it."""
        added = self._insert_options(did, items, actor)
        self._touch(did)
        opts = [self._option_dict(r) for r in self.conn.execute(
            f"SELECT * FROM options WHERE decision_id=? AND id IN ({','.join('?' * len(added))})",
            (did, *added))] if added else []
        # Options the user suggested ask the requester to fill them in, so they get their own event.
        suggested = [o for o in opts if o["suggested_by"]]
        if len(suggested) < len(opts) or not opts:
            self._event(did, "options.added", actor, {"options": [o for o in opts if not o["suggested_by"]]})
        if suggested:
            self._event(did, "options.suggested", actor, {"options": suggested})
        return [_option_line("+", o, " (the user's own)" if o["suggested_by"] else "") for o in opts]

    def _apply_option_patch(self, did: str, oid: str, patch: dict) -> dict | None:
        row = self.conn.execute("SELECT * FROM options WHERE decision_id=? AND id=?", (did, oid)).fetchone()
        if not row:
            raise ApiError(404, f"no option {oid!r} in {did}")
        changes, sets = {}, {}
        for field in ("label", "description", "url", "image"):
            if field in patch:
                val = self._option_image(did, patch) if field == "image" else _opt_type(patch, field, str)
                if field == "label" and not (val or "").strip():
                    raise ApiError(400, "label cannot be empty")
                if field == "description":
                    val = val or ""
                if val != row[field]:
                    changes[field] = [row[field], val]
                    sets[field] = val
        replaced = {}  # the values this patch changes, as {key: [old, new]}
        for field in ("attributes", "attribute_meta"):
            if field not in patch and not (field == "attribute_meta" and replaced):
                continue
            old = json.loads(row[field])
            incoming = _opt_type(patch, field, dict, {})
            new = incoming if patch.get("replace_attributes") and field in patch else old | incoming
            new = {k: v for k, v in new.items() if v is not None}
            if field == "attribute_meta":
                # A mark is about the value it came with: another value doesn't inherit "estimate", a source
                # or "unknown".
                new = {k: v for k, v in new.items() if k in incoming or k not in replaced or
                       (replaced[k][0] is None and not (isinstance(v, dict) and v.get("unknown")))}
            field_changes = {k: [old.get(k), new.get(k)] for k in set(old) | set(new) if old.get(k) != new.get(k)}
            if field_changes:
                changes[field] = field_changes
                sets[field] = canonical(new)
            if field == "attributes":
                replaced = field_changes
        if "position" in patch:
            sets["position"] = _opt_type(patch, "position", int)
            changes["position"] = [row["position"], sets["position"]]
        if not changes:
            return None
        sets["updated_at"] = now_iso()
        self.conn.execute(
            f"UPDATE options SET {', '.join(f'{k}=?' for k in sets)} WHERE decision_id=? AND id=?",
            (*sets.values(), did, oid))
        return changes

    def _option_labels(self, did: str) -> dict:
        return dict(self.conn.execute("SELECT id, label FROM options WHERE decision_id=?", (did,)).fetchall())

    def update_option(self, raw_id: str, oid: str, patch: dict, actor: str, scope: Scope = ALL,
                      session: str | None = None) -> dict:
        did = norm_id(raw_id)
        with self.tx():
            self._decision_row(did, scope)
            changes = self._apply_option_patch(did, oid, patch)
            if changes:
                self._touch(did)
                self._event(did, "options.updated", actor, {"options": {oid: changes}})
                self._tell_dependents(did, actor, session, options_edit_diff({oid: changes}, self._option_labels(did)))
            return self._decision_dict(did)

    def update_options(self, raw_id: str, body, actor: str, scope: Scope = ALL, session: str | None = None) -> dict:
        """Bulk patch: [{id, attributes?, label?, ...}]. Handy for filling requested attributes."""
        did = norm_id(raw_id)
        items = body if isinstance(body, list) else body.get("options")
        if not isinstance(items, list):
            raise ApiError(400, "expected a list of option patches, each with an 'id'")
        with self.tx():
            self._decision_row(did, scope)
            all_changes = {}
            for item in items:
                if not isinstance(item, dict) or "id" not in item:
                    raise ApiError(400, "each option patch needs an 'id'")
                ch = self._apply_option_patch(did, str(item["id"]), item)
                if ch:
                    all_changes[str(item["id"])] = ch
            if all_changes:
                self._touch(did)
                self._event(did, "options.updated", actor, {"options": all_changes})
                self._tell_dependents(did, actor, session, options_edit_diff(all_changes, self._option_labels(did)))
            return self._decision_dict(did)

    def remove_option(self, raw_id: str, oid: str, actor: str, scope: Scope = ALL, session: str | None = None) -> dict:
        did = norm_id(raw_id)
        with self.tx():
            self._decision_row(did, scope)
            self._tell_dependents(did, actor, session, self._remove_option(did, oid, actor))
            return self._decision_dict(did)

    def _remove_option(self, did: str, oid: str, actor: str) -> list[str]:
        row = self.conn.execute("SELECT * FROM options WHERE decision_id=? AND id=?", (did, oid)).fetchone()
        if not row:
            raise ApiError(404, f"no option {oid!r} in {did}")
        self.conn.execute("DELETE FROM options WHERE decision_id=? AND id=?", (did, oid))
        self._touch(did)
        option = self._option_dict(row)
        data = {"option": option}
        f = self._decision_row(did)["fallback"]
        if f and json.loads(f)["option"] == oid:
            self.conn.execute("UPDATE decisions SET fallback=NULL WHERE id=?", (did,))
            data["fallback"] = json.loads(f)  # it went with the option
        self._event(did, "option.removed", actor, data)
        return [_option_line("-", option)]

    def set_excluded(self, raw_id: str, body: dict, excluded: bool, actor: str, scope: Scope = ALL) -> dict:
        did = norm_id(raw_id)
        oids = body.get("option_ids", body.get("options"))
        if isinstance(oids, str):
            oids = [oids]
        if not isinstance(oids, list) or not oids:
            raise ApiError(400, "'option_ids' must be a non-empty list")
        oids = [str(o) for o in oids]
        reason = _opt_type(body, "reason", str) if excluded else None
        with self.tx():
            self._decision_row(did, scope)
            existing = {r["id"] for r in self.conn.execute("SELECT id FROM options WHERE decision_id=?", (did,))}
            unknown = [o for o in oids if o not in existing]
            if unknown:
                raise ApiError(400, f"unknown option ids: {', '.join(unknown)}")
            ts = now_iso()
            self.conn.executemany(
                "UPDATE options SET excluded=?, exclude_reason=?, updated_at=? WHERE decision_id=? AND id=?",
                [(int(excluded), reason, ts, did, o) for o in oids])
            self._touch(did)
            self._event(did, "options.excluded" if excluded else "options.included", actor,
                        {"option_ids": oids, "reason": reason, "filters": body.get("filters")})
            return self._decision_dict(did)

    # ------------------------------------------------------------------ attribute requests

    def request_attributes(self, raw_id: str, body, actor: str, scope: Scope = ALL) -> dict:
        did = norm_id(raw_id)
        items = body if isinstance(body, list) else body.get("attributes", [body])
        with self.tx():
            row = self._decision_row(did, scope)
            defs = json.loads(row["attribute_defs"])
            requested = {}
            ts = now_iso()
            for item in items:
                if isinstance(item, str):
                    item = {"key": item}
                key = _req_str(item, "key")
                d = defs.get(key, {}) | {k: v for k, v in item.items() if k != "key" and v not in (None, "")}
                d |= {"requested": True, "requested_by": actor, "requested_at": ts}
                defs[key] = requested[key] = d
            self.conn.execute("UPDATE decisions SET attribute_defs=?, updated_at=? WHERE id=?",
                              (canonical(defs), ts, did))
            self._event(did, "attributes.requested", actor, {"attributes": requested})
            return self._decision_dict(did)

    def cancel_attribute_request(self, raw_id: str, key: str, actor: str, scope: Scope = ALL) -> dict:
        did = norm_id(raw_id)
        with self.tx():
            row = self._decision_row(did, scope)
            defs = json.loads(row["attribute_defs"])
            if key not in defs:
                raise ApiError(404, f"no attribute {key!r} on {did}")
            defs[key] = {k: v for k, v in defs[key].items()
                         if k not in ("requested", "requested_by", "requested_at")}
            self.conn.execute("UPDATE decisions SET attribute_defs=?, updated_at=? WHERE id=?",
                              (canonical(defs), now_iso(), did))
            self._event(did, "attributes.request_cancelled", actor, {"key": key})
            return self._decision_dict(did)

    # ------------------------------------------------------------------ events

    @staticmethod
    def _event_dict(row) -> dict:
        return {"seq": row["seq"], "space": row["space"], "ts": row["ts"], "decision_id": row["decision_id"],
                "goal_id": row["goal_id"], "type": row["type"], "actor": row["actor"], "data": json.loads(row["data"]),
                "hash": row["hash"]}

    def events(self, after=0, decision_id=None, types=None, limit=200, scope: Scope = ALL, goal_id=None) -> list[dict]:
        cond, args = scope.where("space")
        sql, args = "SELECT * FROM events WHERE seq > ?" + cond, [after, *args]
        if decision_id:
            did = norm_id(decision_id)
            with self.lock:
                self._decision_row(did, scope)
            sql += " AND decision_id=?"
            args.append(did)
        if goal_id:
            gid = norm_goal_id(goal_id)
            with self.lock:
                self._goal_row(gid, scope)
            sql += " AND goal_id=?"
            args.append(gid)
        sql += " ORDER BY seq LIMIT ?"
        # Type filtering is done in Python so wildcard patterns work.
        args.append(limit if not types else 100000)
        with self.lock:
            rows = [self._event_dict(r) for r in self.conn.execute(sql, args)]
        if types:
            rows = [e for e in rows if event_matches(types, e["type"])][:limit]
        return rows

    def cursor(self) -> int:
        return self.q1("SELECT COALESCE(MAX(seq), 0) FROM events")[0]

    def log_id(self) -> str | None:
        """Names this event log: the hash of its first event. A new or reset database has another one, so a
        cursor saved against the old log isn't read against it. None while there are no events."""
        row = self.q1("SELECT hash FROM events ORDER BY seq LIMIT 1")
        return row[0] if row else None

    def wait_events(self, after=0, decision_id=None, types=None, timeout=0.0, limit=200,
                    scope: Scope = ALL, goal_id=None, actor: str = "api", session: str | None = None) -> list[dict]:
        # A long-poll on one goal (`decide goal wait`) is a live session the resumer shouldn't also wake.
        if goal_id:  # before it's counted: another space's goal must not get a listener
            with self.lock:
                self._goal_row(norm_goal_id(goal_id), scope)
        tracked = goal_id and timeout > 0 and (norm_goal_id(goal_id), actor, tuple(types or ("*",)), session)
        with self._waiting(tracked) if tracked else nullcontext():
            deadline = time.monotonic() + timeout
            with self.cond:
                while True:
                    evs = self.events(after, decision_id, types, limit, scope, goal_id)
                    remaining = deadline - time.monotonic()
                    if evs or remaining <= 0:
                        return evs
                    self.cond.wait(remaining)

    @contextmanager
    def _waiting(self, key: tuple):
        """Count a long-poller on a decision or goal while it's connected."""
        with self.lock:
            w = self.waiters.get(key)
            # Clients re-poll in chunks; treat a quick reconnect as the same continuous wait.
            if not w or (not w["connections"] and time.time() - w["last_seen"] > 90):
                w = self.waiters[key] = {"since": now_iso(), "connections": 0, "last_seen": time.time()}
            w["connections"] += 1
        try:
            yield
        finally:
            with self.lock:
                w["connections"] -= 1
                w["last_seen"] = time.time()

    def wait_decision(self, raw_id: str, types: list[str], after: int | None, timeout: float,
                      actor: str = "api", scope: Scope = ALL, session: str | None = None) -> dict:
        did = norm_id(raw_id)
        with self.lock:
            self._decision_row(did, scope)
        with self._waiting((did, actor, tuple(types), session)):
            return self._wait_decision(did, types, after, timeout, actor)

    def _long_pollers(self, subject: str) -> list[dict]:
        """Who is long-polling a decision or goal right now. Call under the lock."""
        out = []
        for key, w in list(self.waiters.items()):
            wid, actor, types, session = key
            idle = time.time() - w["last_seen"]
            if not w["connections"] and idle > 90:
                del self.waiters[key]
                continue
            if wid == subject:
                out.append({"kind": "long-poll", "id": f"poll:{actor}", "actor": actor, "session_id": session,
                            "events": list(types), "since": w["since"], "connected": w["connections"] > 0,
                            "idle": round(idle, 1)})
        return out

    def _sessions_hearing(self, subject: str, row) -> list[dict]:
        """The agent sessions the resumer wakes (or starts) with what happens to a decision or goal, and the events
        each hears: the one that asked it or its steward, the waits for it, and what a standard starts."""
        goal = subject.startswith("G-")
        out, waits = [], self._waits_naming(subject, " AND status='waiting'")

        def add(kind: str, target: dict, events, **more):
            r = self._resumer_on(target["machine"], row["space"])
            out.append({"kind": kind, "agent": target["agent"], "machine": target["machine"],
                        "session_id": target.get("session_id"), "events": list(events),
                        "online": bool(r and self._resumer_dict(r)["online"])} | more)

        if target := json.loads(row["steward" if goal else "resume"] or "null"):
            hears = (STEWARD_HEARS[row["kind"]] if row["status"] == "active" else ("goal.told",)) if goal else \
                REQUESTER_HEARS[row["status"] == "open"]
            if not goal and row["status"] == "open" and any(
                    x["when"] and self._others(x["decision"], row) for x in self._dep_specs(subject)):
                hears = (*hears, "decision.cancelled")
            # Its own wait tells it these with the rest, so they don't wake it by themselves (`_holding_wait`).
            wait = next((w for w in waits if json.loads(w["resume"])["session_id"] == target["session_id"]), None)
            held = [e for e in hears if wait and e in WAIT_HELD]
            add("steward" if goal else "requester", target, [e for e in hears if e not in held],
                **({} if goal else {"id": "resumer"}), **({"held": {"wait": wait["id"], "events": held}} if held else {}))
        for w in waits:
            ids = json.loads(w["subjects"])
            kinds = [GOAL_EVENTS[x] for x in KIND_STATUSES[row["kind"]] if x != "active"] if goal else \
                TERMINAL_EVENTS.values()
            add("wait", json.loads(w["resume"]), kinds, id=w["id"], subjects=ids,
                left=[x for x in ids if not self._settled(x)])
        proof = goal and row["status"] == "active" and self._proof_view(subject, row)
        if proof and proof["agreed"] and proof.get("start") and not self._pause(row).get("now"):
            add("start", proof["start"], [f"standard.{c}" for c in proof["start"]["on"]])
        return out

    def _listeners(self, subject: str, row, scope: Scope) -> list[dict]:
        """Everyone who hears about a decision or goal, each with its `events`: sessions the resumer wakes, live
        waits and webhooks. Those with an `id` that `silence` takes can be kept from a resolution (`silenceable`)."""
        about = lambda events: [e for e in events if e == "*" or e.startswith(SUBJECT_EVENTS[subject[0]])]
        # One live wait can be for goals and decisions at once, and names the events of both.
        out = self._sessions_hearing(subject, row) + [x | {"events": about(x["events"])} for x in self._long_pollers(subject)]
        for sub in self.conn.execute(
                "SELECT * FROM subscriptions WHERE active=1 AND (decision_id=? OR "
                "(decision_id IS NULL AND (space IS NULL OR space=?)))", (subject, row["space"])).fetchall():
            if not scope.allows(sub["space"]):
                continue  # an all-spaces webhook is the admin's business
            hook = self._sub_dict(sub)
            if events := about(hook["events"]):
                out.append({"kind": "webhook", "scope": "decision" if sub["decision_id"] else "global",
                            **hook, "events": events})
        return [x | {"silenceable": subject[0] == "D" and event_matches(x["events"], "decision.resolved") and
                     (x["kind"] in ("requester", "long-poll") or x.get("scope") == "decision")} for x in out]

    def goal_listeners(self, raw_id: str, scope: Scope = ALL) -> list[dict]:
        gid = norm_goal_id(raw_id)
        with self.lock:
            return self._listeners(gid, self._goal_row(gid, scope), scope)

    def listeners(self, raw_id: str, scope: Scope = ALL) -> list[dict]:
        did = norm_id(raw_id)
        with self.lock:
            return self._listeners(did, self._decision_row(did, scope), scope)

    def all_listeners(self, raw_ids: list[str] | None = None, scope: Scope = ALL) -> list[dict]:
        """Who hears what, across every active goal and open decision, or the ones named, whatever their status. The
        global webhooks, which hear about all of them alike, are left out unless some are named."""
        cond, args = scope.where("space")
        with self.lock:
            if raw_ids:
                rows = [self._goal_row(x, scope) if x.startswith("G-") else self._decision_row(x, scope)
                        for x in dict.fromkeys(norm_subject(x) for x in raw_ids)]
            else:
                rows = [r for table, status in (("goals", "active"), ("decisions", "open")) for r in self.conn.execute(
                    f"SELECT * FROM {table} WHERE status=?{cond} ORDER BY num DESC", (status, *args)).fetchall()]
            return [{"id": r["id"], "space": r["space"], "title": r["title"], "status": r["status"],
                     "listeners": [x for x in self._listeners(r["id"], r, scope)
                                   if raw_ids or x.get("scope") != "global"]} for r in rows]

    def _wait_decision(self, did: str, types: list[str], after: int | None, timeout: float, actor: str) -> dict:
        with self.cond:
            d = self._decision_dict(did)
            if after is None:
                # Already in a terminal state the caller cares about? Return immediately.
                terminal = TERMINAL_EVENTS.get(d["status"])
                if terminal and event_matches(types, terminal):
                    ev = self.q1("SELECT * FROM events WHERE decision_id=? AND type=? ORDER BY seq DESC LIMIT 1",
                                 did, terminal)
                    return {"timed_out": False, "event": self._event_dict(ev) if ev else None,
                            "decision": d, "cursor": self.cursor()}
                after = self.cursor()
            deadline = time.monotonic() + timeout
            while True:
                evs = self.wait_events(after, did, types, max(0.0, deadline - time.monotonic()), limit=1)
                # Skip events this poller was silenced for; keep waiting for the next one.
                if not evs or f"poll:{actor}" not in evs[0]["data"].get("silenced", ()):
                    break
                after = evs[0]["seq"]
            return {"timed_out": not evs, "event": evs[0] if evs else None,
                    "decision": self._decision_dict(did),
                    "cursor": evs[0]["seq"] if evs else max(after, self.cursor())}

    def verify_chain(self, scope: Scope = ALL) -> dict:
        """Verify each space's chain on its own (space None = the server's chain)."""
        cond, args = scope.where("space")
        chains: dict = {}
        with self.lock:
            for row in self.conn.execute("SELECT * FROM events WHERE 1=1" + cond + " ORDER BY seq", args):
                c = chains.setdefault(row["space"], {"ok": True, "events": 0, "head": GENESIS})
                if not c["ok"]:
                    continue
                digest = self._record(row["space"], row["ts"], row["decision_id"], row["goal_id"], row["type"],
                                      row["actor"], json.loads(row["data"]), row["prev_hash"])
                if row["prev_hash"] != c["head"] or digest != row["hash"]:
                    c |= {"ok": False, "broken_at": row["seq"]}
                    continue
                c["head"] = row["hash"]
                c["events"] += 1
        return {"ok": all(c["ok"] for c in chains.values()), "events": sum(c["events"] for c in chains.values()),
                "chains": {("*" if k is None else k): v for k, v in sorted(chains.items(), key=lambda kv: kv[0] or "")}}

    # ------------------------------------------------------------------ webhooks

    def _create_sub(self, spec: dict, decision_id: str | None, space: str | None) -> dict:
        if not isinstance(spec, dict):
            raise ApiError(400, "webhook must be an object with a 'url'")
        url = _req_str(spec, "url")
        if not re.match(r"https?://", url):
            raise ApiError(400, "webhook url must be http(s)")
        events = event_types(_opt_type(spec, "events", list, DEFAULT_WEBHOOK_EVENTS))
        sid = "wh_" + secrets.token_hex(6)
        secret = _opt_type(spec, "secret", str) or secrets.token_urlsafe(24)
        req_ack = _opt_type(spec, "require_ack", bool)
        self.conn.execute(
            """INSERT INTO subscriptions (id, space, decision_id, url, secret, events, require_ack, max_attempts,
               refire_interval, description, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (sid, space, decision_id, url, secret, canonical(events), None if req_ack is None else int(req_ack),
             _opt_type(spec, "max_attempts", int), _opt_type(spec, "refire_interval", (int, float)),
             _opt_type(spec, "description", str, ""), now_iso()))
        row = self.conn.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()
        return self._sub_dict(row, reveal_secret=True)

    def create_subscription(self, body: dict, actor: str, decision_id: str | None = None,
                            scope: Scope = ALL) -> dict:
        did = norm_id(decision_id or body["decision_id"]) if (decision_id or body.get("decision_id")) else None
        with self.tx():
            if did:
                space = self._decision_row(did, scope)["space"]
            elif scope.everything and not body.get("space"):
                space = None  # hears every space
            else:
                space = self._space_for(scope, body.get("space"))
            sub = self._create_sub(body, did, space)
            if did and body.get("replay", True):
                self._replay_terminal(sub["id"], did)
            self._event(did, "webhook.created", actor, {"webhook": {k: v for k, v in sub.items() if k != "secret"}},
                        space)
            return sub

    def list_subscriptions(self, decision_id=None, scope: Scope = ALL) -> list[dict]:
        cond, args = scope.where("space")
        if decision_id:
            did = norm_id(decision_id)
            with self.lock:
                self._decision_row(did, scope)
            rows = self.q("SELECT * FROM subscriptions WHERE decision_id=?" + cond + " ORDER BY created_at",
                          did, *args)
        else:
            rows = self.q("SELECT * FROM subscriptions WHERE 1=1" + cond +
                          " ORDER BY decision_id IS NOT NULL, created_at", *args)
        return [self._sub_dict(r) for r in rows]

    def _sub_row(self, sid: str, scope: Scope):
        row = self.conn.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()
        if not row or not scope.allows(row["space"]):
            raise ApiError(404, f"no webhook {sid}")
        return row

    def update_subscription(self, sid: str, body: dict, actor: str, scope: Scope = ALL) -> dict:
        with self.tx():
            row = self._sub_row(sid, scope)
            sets = {}
            for field, kinds in (("url", str), ("secret", str), ("description", str), ("max_attempts", int),
                                 ("refire_interval", (int, float))):
                if field in body:
                    sets[field] = _opt_type(body, field, kinds)
            if "events" in body:
                sets["events"] = canonical(event_types(_opt_type(body, "events", list, DEFAULT_WEBHOOK_EVENTS)))
            for field in ("require_ack", "active"):
                if field in body:
                    v = _opt_type(body, field, bool)
                    sets[field] = None if v is None else int(v)
            if sets:
                self.conn.execute(f"UPDATE subscriptions SET {', '.join(f'{k}=?' for k in sets)} WHERE id=?",
                                  (*sets.values(), sid))
                if sets.get("active") == 0:
                    self.conn.execute(
                        "UPDATE deliveries SET status='cancelled', next_attempt_at=NULL "
                        "WHERE subscription_id=? AND next_attempt_at IS NOT NULL", (sid,))
                logged = {k: ("***" if k == "secret" else v) for k, v in sets.items()}
                self._event(row["decision_id"], "webhook.updated", actor, {"webhook_id": sid, "changes": logged},
                            row["space"])
            return self._sub_dict(self.conn.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone())

    def delete_subscription(self, sid: str, actor: str, scope: Scope = ALL) -> dict:
        with self.tx():
            row = self._sub_row(sid, scope)
            self.conn.execute("DELETE FROM subscriptions WHERE id=?", (sid,))
            self.conn.execute(
                "UPDATE deliveries SET status='cancelled', next_attempt_at=NULL "
                "WHERE subscription_id=? AND next_attempt_at IS NOT NULL", (sid,))
            self._event(row["decision_id"], "webhook.deleted", actor, {"webhook": self._sub_dict(row)}, row["space"])
            return {"deleted": sid}

    @staticmethod
    def _delivery_dict(row) -> dict:
        return {k: row[k] for k in ("id", "subscription_id", "space", "event_seq", "decision_id", "event_type", "status",
                                    "attempts", "total_attempts", "last_status", "last_error",
                                    "delivered_at", "acked_at", "acked_by", "created_at")} | {
            "require_ack": bool(row["require_ack"]),
            "next_attempt_at": (datetime.fromtimestamp(row["next_attempt_at"], timezone.utc)
                                .isoformat(timespec="seconds").replace("+00:00", "Z")
                                if row["next_attempt_at"] else None),
        }

    def list_deliveries(self, decision_id=None, status=None, limit=100, scope: Scope = ALL) -> list[dict]:
        cond, args = scope.where("space")
        sql = "SELECT * FROM deliveries WHERE 1=1" + cond
        if decision_id:
            sql += " AND decision_id=?"
            args.append(norm_id(decision_id))
        if status:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        args.append(limit)
        return [self._delivery_dict(r) for r in self.q(sql, *args)]

    def _delivery_row(self, delivery_id: str, scope: Scope):
        row = self.conn.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()
        if not row or not scope.allows(row["space"]):
            raise ApiError(404, f"no delivery {delivery_id}")
        return row

    def delivery_attempts(self, delivery_id: str, scope: Scope = ALL) -> list[dict]:
        with self.lock:
            self._delivery_row(delivery_id, scope)
        return [dict(r) for r in self.q("SELECT * FROM delivery_attempts WHERE delivery_id=? ORDER BY id",
                                        delivery_id)]

    def ack_delivery(self, delivery_id: str, actor: str, scope: Scope = ALL) -> dict:
        with self.tx():
            row = self._delivery_row(delivery_id, scope)
            if row["status"] != "acked":
                self.conn.execute(
                    "UPDATE deliveries SET status='acked', acked_at=?, acked_by=?, next_attempt_at=NULL WHERE id=?",
                    (now_iso(), actor, delivery_id))
                self._event(row["decision_id"], "webhook.acked", actor,
                            {"delivery_id": delivery_id, "event_seq": row["event_seq"]}, row["space"])
            return self._delivery_dict(self.conn.execute("SELECT * FROM deliveries WHERE id=?",
                                                         (delivery_id,)).fetchone())

    def ack_decision(self, raw_id: str, actor: str, scope: Scope = ALL) -> dict:
        did = norm_id(raw_id)
        cond, args = scope.where("space")
        with self.lock:
            self._decision_row(did, scope)
            ids = [r["id"] for r in self.conn.execute(
                "SELECT id FROM deliveries WHERE decision_id=? AND status IN ('pending','delivered')" + cond,
                (did, *args))]
        return {"acked": [self.ack_delivery(i, actor, scope)["id"] for i in ids]}

    def redeliver(self, delivery_id: str, actor: str, scope: Scope = ALL) -> dict:
        with self.tx():
            row = self._delivery_row(delivery_id, scope)
            self.conn.execute(
                "UPDATE deliveries SET status='pending', attempts=0, acked_at=NULL, acked_by=NULL, "
                "next_attempt_at=? WHERE id=?", (time.time(), delivery_id))
            self._event(row["decision_id"], "webhook.redelivered", actor, {"delivery_id": delivery_id}, row["space"])
            return self._delivery_dict(self.conn.execute("SELECT * FROM deliveries WHERE id=?",
                                                         (delivery_id,)).fetchone())

    def due_deliveries(self, limit=20) -> list[dict]:
        rows = self.q(
            """SELECT d.*, s.url AS sub_url, s.secret AS sub_secret, s.max_attempts AS sub_max_attempts,
               s.refire_interval AS sub_refire_interval
               FROM deliveries d JOIN subscriptions s ON s.id = d.subscription_id
               WHERE d.next_attempt_at IS NOT NULL AND d.next_attempt_at <= ?
               AND d.status IN ('pending','delivered') AND s.active=1
               ORDER BY d.next_attempt_at LIMIT ?""", time.time(), limit)
        return [dict(r) for r in rows]

    def record_attempt(self, delivery: dict, status: int | None, error: str | None, duration_ms: int):
        cfg = self.cfg
        ok = status is not None and 200 <= status < 300
        attempts = delivery["attempts"] + 1
        max_attempts = delivery["sub_max_attempts"] if delivery["sub_max_attempts"] is not None \
            else cfg.webhook_max_attempts
        refire = delivery["sub_refire_interval"] or cfg.webhook_refire_interval
        exhausted = max_attempts and attempts >= max_attempts
        ts = now_iso()
        with self.tx():
            current = self.conn.execute("SELECT status FROM deliveries WHERE id=?", (delivery["id"],)).fetchone()
            self.conn.execute(
                "INSERT INTO delivery_attempts (delivery_id, ts, url, status, error, duration_ms) VALUES (?,?,?,?,?,?)",
                (delivery["id"], ts, delivery["sub_url"], status, error, duration_ms))
            if current["status"] in ("acked", "cancelled"):
                # Acked or cancelled while the request was in flight: keep that outcome.
                self.conn.execute("UPDATE deliveries SET attempts=?, total_attempts=total_attempts+1, "
                                  "last_status=?, last_error=? WHERE id=?",
                                  (attempts, status, error, delivery["id"]))
                return
            if ok:
                status_txt = "delivered"
                nxt = None if not delivery["require_ack"] or exhausted else time.time() + refire
            else:
                status_txt = "failed" if exhausted else ("delivered" if delivery["delivered_at"] else "pending")
                backoff = min(cfg.webhook_backoff_base * 2 ** (attempts - 1), cfg.webhook_backoff_max)
                nxt = None if exhausted else time.time() + backoff
            self.conn.execute(
                """UPDATE deliveries SET status=?, attempts=?, total_attempts=total_attempts+1, next_attempt_at=?,
                   last_status=?, last_error=?, delivered_at=COALESCE(delivered_at, ?) WHERE id=?""",
                (status_txt, attempts, nxt, status, error, ts if ok else None, delivery["id"]))

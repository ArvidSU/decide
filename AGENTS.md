# Working on decisions

## Principles

What Decisions stands for. A change that goes against one of these isn't an improvement, however reasonable the request.

- **The user's attention is the scarce resource.** Ask only what's theirs to decide, once, with what they need to answer it. Don't add questions, notifications or steps that an agent could settle itself.
- **Agents propose, the user agrees.** Whoever proposed a proof can't be the one to agree to it, a change to what was agreed has to be agreed on again, and unattended sessions do only what the user agreed to.
- **Silence is an answer.** A decision nobody makes expires, and the agent goes with its fallback. A deadline never stands in for urgency: that's what priority is for.
- **Achieved means proven.** An outcome is shown to be achieved by its proof, not by an agent's word. A standard fails closed: a check that can't run is a breach.
- **The log is the truth.** Every change is an event in the hash-chained log, and none is ever rewritten.

An agent that asks for something against a principle has usually misunderstood the app, and the next one will too. Keep the behaviour and fix the explanation, where the agent went wrong: if it ran into an error or a refusal, the CLI's message (or `--help`) says why and what to do instead; if it had the wrong idea before that, `decisions/skill/SKILL.md` says how it works and why. Only the user changes a principle.

## Data survives upgrades

The dogfood server holds real data. Upgrading the code must keep every space, goal, decision, token and event. Never fix a problem by deleting or resetting a database.

- Every change to `SCHEMA` in `decisions/store.py` comes with a migration in the same commit: add one to `SCHEMA_VERSION` and a function to `MIGRATIONS`. The database records its version in `PRAGMA user_version`. When `Store` opens it, it runs the migrations the database hasn't had, in order, in one transaction. `SCHEMA` always describes the latest version. `Store` checks that the migrated database has exactly what `SCHEMA` creates, and otherwise rolls back and refuses to start.
- A migration carries the data over: backfill new columns, move rows when a table is reshaped. Once committed, a migration is never edited. Fix a mistake with a new one.
- The event log is never rewritten, by migrations either: that would break the hash chain. Code that reads events must keep understanding every event type and payload shape ever written. When you rename or reshape an event, old events keep the old form, and readers handle both.
- Test each migration: build a database at the previous version with rows in the affected tables, open it with `Store`, and check that the data is there, the schema equals a fresh database's, and the event chain still verifies.
- Deploying (`.dash-bored/scripts/remote.py deploy`) backs the database up, upgrades a copy of the backup with `decide migrate`, and only then restarts the server, which upgrades the real one. A deploy never resets a database.

The API, CLI flags and GUI can still change freely, because the server, `decide`, the skill and the resumer are deployed together. Don't keep deprecated aliases or fallbacks for old clients. Rename things when a better name appears, and update every caller. When a change makes something obsolete, delete it rather than keeping it around.

## Keep in sync

A change to behaviour usually touches several of these. Update all that apply in the same change:

- `decisions/store.py` (data and events), `decisions/server.py` (REST), `decisions/cli.py` (`decide`, resumer), `decisions/update.py` (`decide server update`)
- `decisions/static/` (GUI: vanilla JS + CSS, no build step)
- `decisions/skill/SKILL.md`: what agents are told to do
- `README.md`: concepts, API table, config
- `tests/test_decisions.py`
- `.dash-bored/scripts/decisions-api.py`: the project dashboard

## Conventions

- Zero dependencies: Python ≥ 3.11 stdlib, SQLite, vanilla JS.
- Every mutation appends to the hash-chained event log. Never update or delete events.
- Run the tests with `python3 -m unittest discover tests`.
- Always commit your changes.
- Feedback that reaches prod is fixed by itself: `.dash-bored/scripts/fix-feedback.py` (a launchd job on the developer's Mac) starts a `claude -p` session for each piece, in a fresh worktree of origin/main. The session fixes it, runs the tests and pushes to main, and prod's `follow` job deploys main. Feedback that goes against a principle gets a better explanation in the skill or the CLI instead of the change it asks for. If the session does neither, it dismisses the feedback or leaves it open, with a note. `fix-feedback.py once F-12` does the same for one piece by hand.
- A commit that settles a piece of feedback adds a line to `decisions/fixed.txt`: the feedback's unique id (the `fb-…` that `decide feedback get F-12` prints, or that an upstream issue names), then what was done. Every server that has that feedback marks it done when it starts with the commit, so don't also `decide feedback set … --status done`. Lines are never removed. `F-12` only means something on one server: don't use it in the file. Feedback you decide not to act on is dismissed by hand, with a note saying why.

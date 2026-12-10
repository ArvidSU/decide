# Decisions

Where your coding agents ask you what to do. Instead of stopping to ask in chat, an agent (Claude Code, Codex, anything that can run a command) puts the question and its options to your Decisions server with the `decide` CLI; you compare the options and pick in a web GUI when you have time, and the agent hears the outcome, or its session is resumed if it has ended.

It's for a developer who runs several agent sessions and doesn't want to sit and watch them. You host it yourself: one small server, no dependencies beyond Python and SQLite.

![A decision in the GUI: an agent asks what to build next sprint, with seven options compared by effort, impact, risk and area, two of them selected](docs/screenshot.jpg)

## Install

On the machine that should run the server (macOS or Linux):

```sh
curl -fsSL https://raw.githubusercontent.com/ArvidSU/decide/main/install.sh | sh
```

This installs `decide`, starts the server as a background service (launchd, or systemd `--user`) that updates itself, and prints the link to the GUI. Then connect your agents: in the GUI, Settings → Machines → Connect a machine shows the command to run on each machine whose agents should use it, the server's own included.

By default the server only listens on that machine (`127.0.0.1`, no token). To reach it from other machines, add `--network`: it then listens on every interface and requires a token, which is generated and is in the link it prints.

```sh
curl -fsSL https://raw.githubusercontent.com/ArvidSU/decide/main/install.sh | sh -s -- --network
```

Traffic is plain HTTP, so keep a networked server on a trusted network or a tailnet, or behind an HTTPS reverse proxy. [Running it on another machine](#running-it-on-another-machine) has the details, the installer's other flags, and Docker.

## What it is

A general-purpose decision log. Agents and external apps **create decisions over REST**; you **resolve them in a fast GUI** by filtering out what isn't viable and selecting one or more options; a **webhook fires** so the requester can act. Every change is recorded in an **immutable, hash-chained log** for provenance.

It doesn't care what is being decided: a jacket to buy, the next feature to build, a database to use. Options carry arbitrary attributes; you can ask the requester for more attributes and it fills them in, best effort. Decisions are steps toward **goals**, and an agent can propose a **proof** that a goal is achieved, which you agree to and then run with one button.

Zero dependencies: Python ≥ 3.11 stdlib + SQLite + a vanilla-JS GUI.

Early development: ready for experimentation, with APIs and storage still subject to change. Upgrades keep your data.

### From a checkout

To try it without installing anything, or to work on it, clone the repository and start the server (Python 3.11 or newer):

```sh
git clone https://github.com/ArvidSU/decide.git
cd decide
python3 -m decisions serve            # GUI + API on http://127.0.0.1:8787
```

Open http://127.0.0.1:8787 in your browser. Leave the server running and, in a second terminal
in the cloned repository, optionally load demo decisions or install the CLI:

```sh
python3 examples/seed.py              # optional: demo goals, decisions, proofs and feedback
python3 -m unittest discover tests    # tests
uv tool install --editable .          # puts `decide` on PATH
decide skill install                  # teach your agents (Claude Code, Codex, anything reading ~/.agents/skills)
```

## Concepts

| | |
|---|---|
| **Space** | A hard boundary between contexts: `work`, `private`, later maybe one shared with someone. Every decision, webhook and event belongs to exactly one. Each machine gets its own token for one space (Settings → Machines, or `decide token create`). An agent using it creates decisions there automatically and can't see any other space. Other spaces' decisions look the same as missing ones (404). The admin `token` from the config sees and manages every space. A new database starts with one space, `default`. With only one space, the GUI doesn't show spaces at all, and nobody has to name it. An empty space can be deleted, `default` too, as long as another is left. Each space has a `color` (`indigo`, `teal`, `orange`, `pink`, `green`, `purple`, `blue` or `slate`) to tell them apart: a new space gets one no other has, and Settings → Spaces or `decide space set --color` changes it. The GUI wears the color of the space picked in the sidebar, or under "All spaces" that of the decision or goal that's open, in the browser tab's icon too, and marks each space's name with a dot in its color. Use tags for topics inside a space. |
| **Machine token** | `dk_…`, for one machine in one space. Only its hash is stored, so it's shown once, when it's created or rolled. Rolling gives it a new secret and the old one stops working at once. Moving it to another space keeps the secret, so nothing is reinstalled: the machine sees the new space from its next request, and what it created stays in the old one. Revoking deletes it. Settings → Machines shows when each was last used and whether that machine's resumer is online, and has Connect (the install command; roll to get it with a token filled in), Move, Roll and Delete for each. Creating, rolling, moving and revoking are logged in the space's chain (a move in both), without the secret. |
| **Decision** | `D-12`: title, context (markdown), **visuals** (images, or self-contained HTML pages: mockups, diagrams, charts, screenshots; shown under the context, or where the context says `![caption](path)`), source, options, `min_select`/`max_select` (default: pick exactly one; `"max_select": null` = any number), links, issues, tags, metadata, `due_at`. Status `open` → `resolved` / `cancelled` / `expired`. Nothing is locked: you can edit, re-resolve or reopen at any time; every change is logged. |
| **Deadline** | Every open decision has a `due_at`, by default 4 days after it's created (`deadline_days`). If nobody decides by then, it **expires**: status `expired`, event `decision.expired` (actor `deadline`). That's distinct from `cancelled`, which someone does on purpose. If nobody took action, it wasn't very important. Its waiters, webhooks and resumer are notified, the same as for a resolution. Extend it with `PATCH {"due_at": …}` or the GUI's +1 day / +4 days. Reopening an expired decision starts a new deadline. |
| **Goal** | `G-3`: why decisions are made. Title, description (markdown), status `active` / `achieved` / `abandoned` (with a note on why), issues, tags. A goal `serves` larger goals, so goals form a map from the business vision through strategic and product goals down to technical ones. A decision is a step `toward` one or more goals (`goals: ["G-3"]`). Links stay within a space, and cycles are refused. An open decision whose every goal was abandoned is flagged. |
| **Proof** | How a goal is shown to be achieved, so nobody has to take it on trust. An agent proposes one on the goal: what success looks like in words, a `command` that exits 0 when it's true, and the scripts that command runs (e.g. start an EC2 instance, trigger a release, check the instance upgraded within 10 minutes of the images being available). You **agree** to it in the GUI. That commits both of you: everything agreed on is hashed, a change is logged with both hashes (`proof.changed`) and has to be agreed on again, and whoever proposed it can't be the one to agree. When the agent thinks the goal is achieved, it flags it **ready**, which turns on the goal's **Prove it** button. Pressing it logs `proof.requested`. The resumer on the agent's machine hears it, checks the scripts are still byte for byte what was agreed on (if not, it doesn't run), runs the command in the directory it was proposed from, and reports `proof.passed` or `proof.failed` with the output. Passing marks the goal `achieved`. Failing turns the button off until the agent flags it ready again. The agent hears each step: `decide goal proof` and `decide goal ready` record the agent's session on the proof (`proof.resume`, like a decision's resume target), and the resumer on that session's machine resumes it when you agree, told to do the work, and again with the result, the exit code and the output, told to carry on with the next piece of work (passed) or to fix the work and flag the goal ready again (failed). A session still in `decide goal wait` hears it there instead. After 3 failures in a row the agent isn't woken again until the proof passes or is proposed anew; the goal's page says so. A proof can also **show** what success looks like: **visuals** (images, or self-contained HTML pages: mockups, wireframes, diagrams, charts) are agreed on with the rest and part of its hash. And it can be **judged**: you give the verdict by looking at the result, because some goals are only met when you see them. Its command (optional) checks what it can and saves pictures of the real result in `$PROOF_VISUALS`; when it exits 0 the goal waits for your verdict (`proof.ran`), with what was agreed on next to the result. **Pass** achieves the goal. **Fail** says why, which the agent is told, and either "it doesn't match what we agreed on" (fix the work) or "we agreed on the wrong thing" (your agreement is taken back and the agent proposes the proof anew). A judged proof without a command judges the pictures the agent attaches when it flags the goal ready. |
| **Comment** | On a decision or goal as a whole, when picking an option or agreeing isn't the answer: "less text", "show me a mockup", "change the script". **Send to agent** (the default, and Enter) logs `decision.told` / `goal.told`, which reaches the agent like an outcome does: the resumer wakes the decision's session (a goal's: the session that owns its proof) with the comment quoted, a `decide wait` / `decide goal wait` wakes up with it, and webhooks hear it. **Comment only** logs `decision.commented` / `goal.commented`: it's on the page and in the log, and nobody is told. Only a listener that names that event exactly hears it; `*` and `decision.*` don't. Agents reply on the page with `decide comment` / `decide goal comment`, which are always quiet. A comment that arrives while the agent hasn't yet heard the outcome or a fill request goes along with it in one wake-up, and the session is never woken twice at once. |
| **Issue** | Where a decision or goal is being acted on: a ticket in Linear, Jira, GitHub or any tracker, as `issues: [{url, key}]`. It's the evidence that a decision was carried out, not just made. Link one at any status, before or after it's decided. `key` is what the GUI shows (`LIN-42`, `decide#12`); leave it out and it's read off the URL. `links` are different: they say where the question came from. For now an issue is only a link; nothing is read from the tracker. Later, the server can fetch each issue's status (open, in progress, done, won't do) so Insights can show decisions that were never acted on, stalled, or whose issue was closed without being done. |
| **Map** | Goals and decisions as one graph: goal → the goals it serves, decision → its goals, decision → the decisions it depends on. Focus on any goal or decision to see everything that led to it and everything it led to. Filter it by topic with tags (`business`, `product`, `tech`, …): a decision has its own tags plus those of the goals it's toward, so tagging goals is enough. What the matching goals and decisions lead up to stays on the map, faded, so the chain up to the vision isn't cut. |
| **Insights** | What the history says. **Dead ends**: options, matched by label across decisions, that were picked and later reversed or withdrawn, picked for a goal that was then abandoned, or keep being ruled out. **Changes of mind**: every time a decision was changed or withdrawn after it was made, with the decisions upstream of it (what led there) and the decided ones downstream (what it pulled the rug from). **Abandoned goals**: with how many decisions went into them. To keep this honest, revisit a decision by reopening it, not by creating a new one. |
| **Feedback** | `F-4`: what an agent tells you about Decisions itself, so it gets better from use: a `bug`, an `improvement` or a `feature` request, with a title, a body (markdown), who sent it and from which session. `decide feedback send` from any session. `F-4` counts on this server; each also has a unique id (`fb-3f9a1c07d2`) that names it everywhere, which is how it gets closed by itself: the code lists the feedback it addresses in `decisions/fixed.txt`, and a server that starts with code listing one of its own open or reported pieces marks it `done`. You mark each `done` or `dismissed` with a note, or **report it upstream**: that opens a new issue for the app's developers (`feedback_issues_url`) with the text filled in for you to edit and submit, and marks it `reported`. Only the text, its unique id and the app's version go along, nothing about the session, the machine or the space. When the developers address it and you upgrade, yours is closed. It's also collected without anyone thinking of it: `decide` notes every command that fails inside an agent session (a usage error, or an error from the server), on that machine. On a machine you opt in (Settings → Machines, `decide token set ID --feedback on`, or `decide resumer install --feedback`), once everything such a session waited on has happened (its decisions are closed, its goals achieved or abandoned, and it has been resumed with the news) and it's been quiet for 10 minutes, the resumer forks the session and shows the fork those failures: which were Decisions' doing (the skill said wrong, the error didn't help, it can't do what was needed), and which a slip of its own? Only the first kind is sent. The session itself is left as it was, and a session in which nothing failed isn't asked. Each session is asked once, not at all if it already sent feedback, and only for what finished in the last day. |
| **Option** | `label`, `description`, `url`, `image` (a URL, or the path of an image among its decision's visuals), `attributes` (any JSON), `suggested_by`. The ID is yours (e.g. a SKU) or auto-assigned (`1`, `2`, …). |
| **Attribute defs** | Optional hints per attribute key: `label`, `type` (`number`/`boolean`/`enum`/`tags`/`text`/`url`), `unit`, `better` (`lower`/`higher`), `description`. Without them the GUI infers types from the values. |
| **Attribute request** | You ask for a new attribute in the GUI. The decision's `pending_attribute_requests` lists which options are missing it, and an `attributes.requested` webhook fires. The requester PATCHes the values in. |
| **Your own option** | None of the options fit, so you add one in the GUI (`suggested: true` on the new option): a name, and if you like a description and a link, written for whoever decides like any other option's. It's recorded with `suggested_by`, an `options.suggested` webhook fires, and every attribute it's missing joins `pending_attribute_requests`, so the requester fills it in like an attribute request, resumed by the resumer if its session has ended. You can pick it right away. |
| **Attribute meta** | Per-option provenance for values: `attribute_meta: {"price": {"estimate": true, "source": "…", "note": "…"}}`. Estimates show as "≈ value" in the GUI and "~value" in markdown. `{"unknown": true, "note": "…"}` answers a request for a value that couldn't be found, shown as "?". |
| **Listening** | The decision page shows who will hear about it: agents long-polling right now (by `X-Actor`) and webhooks. `GET /api/decisions/{id}/listeners`. Click the eye next to a listener to resolve without notifying it (global webhooks always hear). |
| **Dependency** | `D-13` `depends_on` `D-12` when it only makes sense once D-12 is decided. Until then D-13 is **locked**: it can't be resolved (409), it doesn't count as waiting on you, it sorts last, and it doesn't expire. Its deadline starts when it unlocks (`decision.unblocked`). With `when: [option ids]` it only applies if D-12 picks one of them. Any other outcome, including D-12 being cancelled or expiring, **cancels D-13** (actor `dependency`, with the reason), and so on down the chain. Without `when`, any outcome unlocks it. A dependent that was already decided is never changed. If D-12 is reopened or changes afterwards, it's flagged in `outdated_by` for a second look, and its listeners hear `dependency.changed`. Dependencies stay within a space, and cycles are refused. Best of all, avoid them: ask in order, or merge tightly coupled choices into one decision. |
| **Exclusion** | Ruling an option out (✕, or "Exclude N hidden" to turn current filters into exclusions). It's persisted with a reason, so the log shows *why* options were dropped. |
| **Event log** | Append-only and SHA-256 hash-chained, with one chain per space, so a space's history can be verified or shared without the others. SQLite triggers reject UPDATE/DELETE. `GET /api/events/verify` checks each chain the token can see. |
| **Reference** | Click the `D-12` chip to copy `[D-12: title](url)` for Slack / Linear. "Export…" turns the decision into markdown: tick the parts to include (ID and link, title, status, goals and dependencies, context, outcome, options table, option descriptions, issues and links), then copy it or download a `.md`, e.g. only the title, context and options for a stakeholder who can't open the app. `decide get D-12 --include title,context,options` prints the same. |

## GUI

* Sidebar: what's waiting on you and when the next one expires, then Open (most urgent first, with a countdown) / Resolved / Expired / Cancelled, search. A goal whose proof you haven't agreed on (or that changed since you did), or that the agent flagged ready so "Prove it" works, is listed with the open decisions, counts as waiting on you, and opens the goal's page. Tag chips show only decisions with any of the picked tags (remembered per browser); "Goals' tags too" counts the tags of the goals a decision is toward, as the map does. The tab title shows how many are waiting on you. On phones it's a drawer behind the menu button.
* Open decisions show how long is left and what happens at the deadline. The callout turns amber under a day and red under 6 hours.
* Filters sit in a toolbar: one button per attribute opens a popover (min/max, yes/no, value checkboxes with counts, text contains), plus free-text search. Active filters show as removable chips, with "Keep options with unknown values" so best-effort gaps don't hide options, and "Rule out N hidden" to record the filter as the reason. Short lists without attributes skip the filters.
* Best value per attribute is marked when `better` is set. Click column headers to sort. Table or card view (cards when options have images, and on phones).
* Keyboard: `j`/`k` move, `space` select, `x` rule out, `/` search, `⌘/Ctrl+Enter` decide (listed under the options). Every rule-out offers Undo and Add reason; Alt-click Rule out to give the reason up front.
* Resolved, expired and cancelled decisions open as a read-only record: the outcome and its reason, every option considered and the log. Reopen to change one. "Next open" jumps to the most urgent open decision.
* Dependencies: a decision waiting on another says "Don't worry about this yet", links to the one to decide first, and can't be decided until then ("Decide anyway" removes the dependency). Its upstream lists what it affects, and as you select options the decide bar says what deciding would do: cancel, unlock, or flag a decided one for a second look. A decided decision whose upstream changed shows "Worth a second look", with "Still holds" to confirm it without waking its listeners. "Depends on…" (or ⌘K) adds one.
* Map (the map icon, or ⌘K): the goal graph, laid out with what something is for above it. Hover or focus any node to light up what led to it and what it led to. Topic chips filter the map, the outline and the insights by tag (remembered per browser, and in the link). Switching spaces redraws it. Below it, the goals as an outline and the insights. A goal's page lists what it serves, its subgoals and the decisions toward it, with its own part of the map. A decision shows the goals it's toward under its title ("Goal…" links one, including after it's decided), and "Trace on the map". Tags sit under the title of a goal or decision: "+ tag" adds them (comma-separated), × removes one.
* A goal's page has its proof: what success looks like (its visuals first, then the words), the command, each script (folded, with its hash), where it runs and whether that machine's resumer is online. Click a visual to see it larger; an HTML page can be shown at desktop, tablet or phone width. Agents write these files, so HTML only runs in a sandboxed frame that can't reach your token or the network. A judged proof's result waits for your verdict next to what was agreed on, with **Pass** and **Fail**; a changed visual is shown before and after. "Agree" commits to it. A proof that changed shows what changed first, as a diff of each changed part (the words, the command, each script) against the version you agreed to, or against the one before it if you hadn't agreed yet. "Prove it" is always there but only works once it's agreed on and the agent flagged the goal ready; hover it to see what it's waiting for. While it runs the page follows along, then shows "Proved" or "Proof failed" with the output, and whether the agent's session has been told ("Telling the claude-code session to fix it…", "heard it live", or that it wasn't, with "Copy resume command").
* "None of these? Add your own option" under the options: a name and details for the agent (a link goes in `url`). It shows up marked "yours", and every value the agent was asked for, on it or in a requested column, shows as pulsing dots until it arrives. Filters don't hide those.
* Decisions and goals show their issues under the title, at any status: "+ Issue" links the ticket where it's being acted on, each one links to the tracker, and × unlinks it.
* Live: new options and attribute values appear as the agent adds them.
* Feedback (the speech bubble, or ⌘K): what agents sent about Decisions itself, by status, with Done / Report upstream / Dismiss and a note on what came of it, and the sessions that were asked, each with the commands that failed in it. The icon has a dot while any is open.
* Settings: connect a machine, opt it in to asking its sessions for feedback, global webhooks (pick the events), delivery policy, log integrity.

## API

Base: `http://127.0.0.1:8787/api`. JSON in and out. Send `X-Actor: <name>` so the log records who did what. If a token is configured, send `Authorization: Bearer <token>`.

Browser API requests must come from the GUI's own origin; unrelated website origins are
rejected, including preflight requests. CLI and agent clients can connect without an
`Origin` header. Behind an HTTPS reverse proxy, set `base_url` to the GUI's public URL
so its origin is recognized. Cross-origin browser integrations are not supported.

| Method & path | |
|---|---|
| `POST /decisions` | Create. Body: `title`, `context`, `visuals[]` (`{path, caption?, content_type?, content_base64}`, as on a proof: png, jpeg, gif, webp, svg or HTML, 5 MB each, 20 MB in all), `source`, `options[]`, `attributes{}`, `goals[]` (goal ids it's a step toward), `min_select`, `max_select`, `links[]`, `issues[]` (URLs or `{url, key?}`), `tags[]`, `metadata{}`, `due_at` (ISO 8601; default now + the space's `deadline_days`, counted from when it unlocks if it waits on another decision), `depends_on[]` (`"D-12"` or `{decision, when?: [option ids], note?}`; 409 if `when` can no longer be met), `idempotency_key` (per space), `webhooks[]`, `space` (default: the token's space; the admin token has to name one once there are several). Returns 201, or 200 with the existing decision if `idempotency_key` matches. |
| `GET /decisions?status=open&q=&tag=&source=&space=` | List (`status`: `open`, `resolved`, `cancelled`, `expired`, `all`), limited to the token's spaces |
| `GET /decisions/{id}` | Full decision incl. options, resolution, `selected_options`, `pending_attribute_requests`, and dependencies: `depends_on` (each with the upstream's `status` and `state`: `waiting` / `met` / `unmet`), `waiting_on` (what locks it), `affects` (decisions depending on this one) and `outdated_by` (upstreams that changed after this was decided) |
| `PATCH /decisions/{id}` | Edit any field (`metadata` merges; `null` removes a key; `depends_on` and `issues` replace the list, and dropping the last dependency it waits on unlocks it). `visuals[]` adds visuals, replacing one at the same path, and `remove_visuals[]` (paths) removes them: 409 while an option shows it. |
| `GET /decisions/{id}/files/{sha256}` | A file the decision shows or showed. Served like a proof's files. |
| `GET /decisions/{id}/markdown` | Markdown summary. `?include=title,context,options` keeps only those parts, of `ref`, `title`, `status`, `relations`, `context`, `outcome`, `options`, `descriptions`, `links` |
| `GET /goals?status=&space=&tag=` · `POST /goals` | Goals with what each `serves`, its `issues`, its decision counts and where its `proof` stands (`{agreed, ready, proposed_at, ready_at, busy, judged, awaiting_verdict, verdict_since, proved, run, resume}`, or null) (`status`: `active`, `achieved`, `abandoned`, `all`). Create: `title`, `description`, `serves[]`, `issues[]` (URLs or `{url, key?}`), `tags[]`, `space`. |
| `GET /goals/{id}` · `PATCH /goals/{id}` | Full goal with `serves`, `subgoals` and `decisions` (with their outcome). PATCH: `title`, `description`, `tags`, `serves` and `issues` (replace the list), `status` with an optional `note`. |
| `GET /goals/{id}/events` | The goal's log: `goal.created`, `goal.updated`, `goal.achieved`, `goal.abandoned`, `goal.reactivated`, and its proof's: `proof.proposed`, `proof.changed`, `proof.agreed`, `proof.ready`, `proof.not_ready`, `proof.requested`, `proof.started`, `proof.ran` (a judged proof's result, waiting for the verdict), `proof.passed`, `proof.failed` (from the resumer with `exit_code` and `output_tail`, or your verdict with `judged: true`, `reason` and `wrong_proof`), `proof.removed`, `proof.retargeted` (another session will hear the result), and the resumer's `resume.started` / `resume.waiting` / `resume.finished` / `resume.failed` / `resume.skipped` / `resume.manual` for each agreement and result |
| `PUT` / `DELETE /goals/{id}/proof` | Propose, change or remove the goal's proof. Body: `success`, `command` (optional when `judged`), `machine` (whose resumer runs it), `cwd`, `timeout` (seconds, default 3600), `scripts[]` (`{path, content}`, paths relative to `cwd`), `visuals[]` (`{path, caption?, content_type?, content_base64}`: png, jpeg, gif, webp, svg or html, the type from the extension unless given; 5 MB each, 20 MB in all, kept as `{path, caption, content_type, sha256, size}`), `judged` (the user gives the verdict on the result). Visuals and `judged` are part of the hash once a proof has them. The goal's `proof` has those plus each script's `sha256`, `hash` (of all of it), `proposed_by`, `agreed` (`{by, at}`), `ready` (`{by, at, note}`), `run` (`{status: requested / started / passed / failed, seq, hash, since, detail}`) and `busy`. A changed proof is no longer agreed on, and until it is, has `changes`: `{since: {hash, proposed_by, proposed_at, agreed: {by, at} or null}, parts: [{what, change: changed / added / removed, diff?}]}`, against the version last agreed on, or else the one proposed before it (`what` is a field or `script <path>`, `diff` a unified diff; null for a first proposal). 409 while it runs. Optional `resume` (`{session_id, agent, machine, cwd?}`, as on a decision): the session to wake with the result. It isn't part of the hash, is kept when left out, and gives the proof `resume_command` and `resume_state` (`armed` until it's agreed on, and again once the agent has flagged the goal ready, until the result; then `pending` / `waiting` / `started` / `finished` / `failed` / `skipped` / `manual` with `trigger` (`proof.agreed` / `proof.passed` / `proof.failed`), `trigger_seq`, `failures` in a row and `max_failures`, or `capped` when failures exceed the cap, 3). |
| `POST /goals/{id}/proof/agree` | `{hash}`: the version you looked at (409 if it changed since). 403 for whoever proposed it. |
| `POST /goals/{id}/proof/ready` | `{ready?: true, note?, visuals?, resume?}`: the agent's claim that the goal is achieved. `visuals` (as on the proof) picture the result: what's judged when a judged proof has no command. `ready: false` takes it back. `resume` makes this session the one to wake with the result. |
| `POST /goals/{id}/proof/run` | Ask for the proof (the GUI's button). 409 unless it's agreed on, ready and not already running; 403 for whoever proposed it. A run that hasn't reported back 5 minutes after its timeout is given up on and can be asked for again. |
| `POST /goals/{id}/proof/events` | The resumer's report: `{status: started / ran / passed / failed, request_seq, exit_code?, output_tail?, error?, visuals?, …}`. A judged proof's command that exits 0 is reported `ran` (409 for `passed`), with what it saved in `$PROOF_VISUALS`. |
| `POST /goals/{id}/proof/verdict` | Your verdict on a judged proof's result: `{hash, passed, reason?, wrong_proof?}`. Failing needs a `reason`; `wrong_proof` also takes back your agreement. 409 unless a result waits for it (`awaiting_verdict`), 403 for whoever proposed it. Logs `proof.passed` / `proof.failed` (and for a proof without a command, the `proof.requested` and `proof.ran` before it). |
| `GET /goals/{id}/files/{sha256}` | A file the goal's proof shows or showed (a visual, a result). Served with a sandboxing Content-Security-Policy and `nosniff`. |
| `POST /goals/{id}/resume-events` | The resumer's (or your) report on waking the session after the proof was agreed to or has run: `{status: started / waiting / finished / failed / skipped / manual, trigger_seq, …}`. 400 without a `resume` on the proof. |
| `GET /resumer/waiting?machine=` | The decisions and goals whose session on that machine the resumer holds off waking (`resume_state.status: waiting`): `{waiting: [{id, trigger_seq, reason}]}`. A restarted resumer picks them up again from here. |
| `GET /goals/{id}/listeners` | Sessions in `decide goal wait` on it right now (`{actor, events, connected, idle, since}`), which the resumer leaves to hear what they're waiting for themselves. |
| `GET /graph?space=&focus=&all=1&tags=` | `{nodes, edges}`: goals and the decisions linked to them (directly or through dependencies; `all=1` adds the rest). Edges `serves`, `toward`, `depends_on` point from the step to what it's for. `focus=G-3` or `D-12`: only what leads to it and what it leads to. Decision nodes carry their `outcome` and how often they `changed` their mind. `tags=tech,product` (or `tag=` repeated): only what has any of them, plus what that leads up to, marked `context: true`. |
| `GET /insights?space=&tags=` | `{dead_ends, reversals, abandoned_goals}` (see Insights above), optionally only for what has one of the tags |
| `POST /decisions/{id}/options` | Add one, a list, or `{options: [...]}`. `suggested: true` on an option marks it as the user's own (see above). |
| `PATCH /decisions/{id}/options` | Bulk patch `[{id, attributes: {...}}]`; attributes merge, `null` deletes |
| `PATCH` / `DELETE /decisions/{id}/options/{oid}` | Edit / remove one option |
| `POST /decisions/{id}/exclude` · `/include` | `{option_ids, reason?}` |
| `POST /decisions/{id}/attribute-requests` | `{key, description}` (normally done from the GUI) |
| `POST /decisions/{id}/resolve` | `{selected: [ids], note?, silence?: [listener ids]}`. 409 while it waits on another decision. `silence` skips notifying those listeners, e.g. when fixing a typo: `resumer`, `poll:<actor>`, or the id of a webhook on this decision. Global webhooks always hear. Recorded as `silenced` on the event. |
| `POST /decisions/{id}/reopen` · `/cancel` | Reopening is refused (409) while a `when` dependency can't be met. |
| `POST /decisions/{id}/comments` · `POST /goals/{id}/comments` | `{text, quiet?}`: a comment on it as a whole (see Comment above). `decision.told` / `goal.told`, or with `quiet: true`, `decision.commented` / `goal.commented`. While one waits for the agent, `resume_state` has `trigger: decision.told` (`goal.told`), `comments` (`[{seq, ts, actor, text}]`: what it hasn't heard yet) and `also` (`{trigger, trigger_seq}`: an outcome, fill request or proof result it hasn't heard yet either, told in the same wake-up). |
| `GET /decisions/{id}/wait?timeout=60&types=…&after=…` | Long-poll until resolved/cancelled/expired or a comment is sent to the agent (or other event types). Returns immediately if already in one of those states. |
| `GET /decisions/{id}/events` · `GET /events?after=N&wait=30&types=&decision=&goal=` | Event log; the global feed can be long-polled instead of using webhooks |
| `GET /spaces` · `POST /spaces` · `PATCH/DELETE /spaces/{name}` | Spaces with their decision counts and `color`. Create: `{name, deadline_days?, color?}`. PATCH `{deadline_days?, color?}` (`deadline_days: null` = the server's). Only an empty space can be deleted, which revokes its tokens; the last space can't be. Everything except listing needs the admin token (403). |
| `GET /tokens` · `POST /tokens` · `PATCH /tokens/{id}` · `POST /tokens/{id}/roll` · `DELETE /tokens/{id}` | Machine tokens (admin token only). Create: `{name, space}` (`space` can be left out while there's only one). PATCH `{space?, name?}` moves it to another space or renames it, keeping the secret. Create and roll return the secret as `token`, the only time it's shown. |
| `GET /feedback?status=&space=` · `POST /feedback` | `{feedback, asks}`: feedback on Decisions newest first (`status`: `open`, `reported`, `done`, `dismissed`, `all`), and the sessions most recently asked for it, each with its `bumps` (the commands that failed in it: `{ts, command, error}`). Send: `{kind: bug / improvement / feature, title, body?, session?: {session_id, agent, machine, cwd?}, space?}`. Logged as `feedback.sent`. |
| `GET /feedback/{id}` · `PATCH /feedback/{id}` | One piece of feedback, by its id (`F-4`) or its `uid` (`fb-…`, the same on every server). PATCH `{status: open / reported / done / dismissed, note?}` (`feedback.updated`). A server that starts with code whose `decisions/fixed.txt` lists the `uid` does that PATCH itself, as actor `update`. |
| `GET /feedback/due?machine=` | `{sessions}`: the sessions on that machine to ask for feedback now (see Feedback above), each `{session_id, agent, machine, cwd, space, about: [ids it waited on]}`. A resumer on an opted-in machine polls this, and asks those in which a command failed. |
| `POST /feedback/asks` | The resumer's report on asking one: `{status: started, session_id, agent, machine, about?, bumps?, space?}` claims the session (409 if it was asked before), then `{status: finished / failed, session_id, exit_code?, …}`. Logged as `feedback.asked`, `feedback.ask_finished`, `feedback.ask_failed`. |
| `GET /events/verify` | Verify each space's hash chain: `{ok, events, chains: {space: {ok, events, head, broken_at?}}}` (`*` = webhooks covering every space) |
| `POST /decisions/{id}/webhooks` · `GET/POST /webhooks` · `PATCH/DELETE /webhooks/{id}` | Per-decision or global subscriptions. A global one covers the token's space, or `space` if given; from the admin token without `space`, every space |
| `GET /deliveries?decision=` · `GET /deliveries/{id}/attempts` | Delivery status and immutable attempt log |
| `POST /deliveries/{id}/ack` · `POST /decisions/{id}/ack` · `POST /deliveries/{id}/redeliver` | |

### Webhooks

Subscription: `{url, secret?, events?, require_ack?, max_attempts?, refire_interval?}`. Default events: `decision.resolved`, `decision.reopened`, `decision.cancelled`, `decision.expired`, `attributes.requested`, `options.suggested`, `decision.told`, `goal.told`. Use `["*"]` or `["decision.*"]` for more, e.g. `decision.unblocked` (what it waited on is settled) and `dependency.changed` (something it depends on was reopened or decided again). Global webhooks can also hear `goal.*` and `proof.*` (e.g. `proof.requested`, to run a proof somewhere a resumer doesn't); those payloads carry the goal as `goal` and `decision: null`. If you omit `secret`, one is generated; it is returned only in the creating response.

```http
POST <your url>
X-Decisions-Event: decision.resolved
X-Decisions-Delivery: dlv_…
X-Decisions-Attempt: 1
X-Decisions-Signature: sha256=<hex HMAC-SHA256(secret, raw body)>

{"event": {"seq", "type", "ts", "actor"},
 "delivery": {"id", "subscription_id", "require_ack", "ack_url"},
 "decision": { …full decision snapshot at event time… }}
```

**So none are missed:** non-2xx or network errors are retried with exponential backoff (`webhook_backoff_base` × 2ⁿ, capped at `webhook_backoff_max`, up to `webhook_max_attempts`; 0 = forever). With `require_ack: true`, a 2xx isn't enough: the delivery **re-fires every `refire_interval` seconds until the receiver POSTs to `ack_url`**. Use this when "received" and "acted on" differ, e.g. resuming an agent session. Any delivery can be re-fired manually from the GUI. A webhook registered on a decision that is already resolved/cancelled gets that event replayed (`delivery.replayed: true`; opt out with `"replay": false`). Deliveries carry a stable `delivery.id`, so receivers can dedupe.

## Agents: acting on a decision

Decisions are async. There are three ways to act when one is made:

**1. Block during a session (long-poll, no inbound port):**
```sh
decide wait D-12 --timeout 3600   # exit 0 when a watched event happens (first line names it; a comment, the next) · 124 timeout · 1 error
decide wait D-12 --on decision.resolved,decision.expired,attributes.requested,options.suggested   # also wake to fill values in
```
Agents that can run commands in the background (e.g. Claude Code's `run_in_background`) are re-invoked when it exits, so they can keep working meanwhile. When the server restarts or can't be reached, `decide wait` (and `decide goal wait`) reconnects with backoff for up to 10 minutes (`--reconnect SECONDS`) and carries on from its cursor, so nothing that happened meanwhile is missed. If it gives up, it says the decision is unaffected, whether this machine's resumer will still resume the session, and the command to wait again.

**2. Wait for a webhook, with zero setup:**
```sh
decide watch D-12                 # registers its own signed webhook, prints the outcome, cleans up
decide watch D-12 --exec '…'      # …or runs a command (see below) and exits
```
`watch` picks a free port, keeps the secret in memory, registers with `require_ack`, and deletes the subscription on exit. If the decision was already made, the server replays it, so starting late is never a problem.

**3. Resume a session days later, after it has ended (the "walk away for the weekend" path):**

Decisions can carry a **resume target**: `"resume": {"session_id", "agent", "machine", "cwd", "prompt"?, "add_dirs"?, "permissions"?}`. `decide create` fills it in automatically when it runs inside a supported agent, from the agent's session env var and the current directory (`--cwd DIR` for another directory, `--add-dir DIR` for each directory besides it that the resumed session needs to reach, `--no-resume` to opt out; `decide goal proof` and `decide goal ready` take the same flags). `decide edit D-12 --cwd DIR` changes the directory afterwards, `--add-dir DIR` replaces the added directories and `--no-add-dirs` forgets them, `--session ID --agent NAME` hands the decision to another session, and `--no-resume` removes the target. Agents don't need to start anything.

| Agent | Detected from | Resumed with |
|---|---|---|
| `claude-code` | `CLAUDE_CODE_SESSION_ID` | `claude --resume "$RESUME_SESSION_ID" -p "$RESUME_PROMPT" --permission-mode <mode> --allowedTools "Bash(decide:*)"` |
| `codex` | `CODEX_THREAD_ID` | `codex exec resume -c sandbox_mode=<mode> -c sandbox_workspace_write.network_access=true "$RESUME_SESSION_ID" "$RESUME_PROMPT"` |
| anything else | `DECISIONS_AGENT` + `DECISIONS_SESSION_ID`, or `decide create --agent NAME --session ID` | the resumer's `--agent-command NAME='…'` |

A session is resumed with the permissions it had when it asked: `decide` reads them from the session's transcript on this machine (Claude Code's permission mode, such as `auto` or `bypassPermissions`; Codex's sandbox mode) and records them as `permissions`. If the transcript doesn't say, `<mode>` is `acceptEdits` for Claude Code and `workspace-write` for Codex. "Copy resume command" includes them too, and an `--agent-command` gets them in `$RESUME_PERMISSIONS`.

The agents live in one table, `decisions/agents.py`; adding one there is a few lines. The actor name in the log also defaults to the detected agent.

You install the **resumer** once:
```sh
decide resumer install     # launchd (macOS) / systemd --user (Linux): starts at login, restarted if it dies
decide resumer status      # online? exit 0 online · 1 offline · 2 not reconnected yet since the server restarted (90s)
```
When a decision with a resume target is resolved, or expires undecided, the resumer runs that agent's resume command (above) in the session's `cwd`. While it's open, it also resumes the session when you add your own option or ask for an attribute, to fill the values in (`--no-fill` turns this off). The prompt tells the agent to fill them in and stop, not act yet. If a session is still waiting on the decision with `decide wait`, it hears the request itself, so the resumer leaves it alone (`resume.skipped`). The same goes for a comment you send to the agent (`decision.told`, `goal.told`): the session is resumed with it quoted, and with whatever else it hasn't heard yet, unless a live wait hears it. **A session is never run twice at once.** One that is open somewhere else (in the Claude desktop app, a terminal, a `claude --resume` of yours) isn't resumed beside it: a headless copy would work in the same directory where you can't see it. The resumer finds it in Claude Code's list of running sessions (`~/.claude/sessions/`), or as a process whose command line names the session. It reports `resume.waiting` with the `reason` (`the session is open in the Claude desktop app (pid 4011)`), where it runs (`live: {pid, client}`) and the `prompt` it would have resumed it with: the GUI shows that with a **Copy message** button, to paste into the open session, and **Mark resumed**. Once that session is closed, it's resumed here as usual. Likewise, something new for a session the resumer is still running waits for that run to finish (`resume.waiting` with `behind: {id, pid, since}`), and then tells it only what it hasn't heard. While it waits, `resume_state.status` is `waiting` and `detail` says why, once per reason; a restarted resumer picks it up again (`GET /api/resumer/waiting`). A session still in `decide wait` hears the outcome there too, so the resumer leaves it alone (`resume.skipped`). Replace or add one with `--agent-command NAME='…'` (repeatable), or use a single `--command` for every agent. Commands get `RESUME_SESSION_ID`, `RESUME_PROMPT`, `RESUME_CWD`, `RESUME_AGENT`, `RESUME_ADD_DIRS`, `RESUME_PERMISSIONS` and the `DECISION_*` env vars. **A resumed session reaches more than its `cwd`:** the directories recorded with `--add-dir`, and the other git worktrees of the `cwd`'s repository, since agents work in worktrees next to the main checkout. The built-in commands pass them to the agent (Claude Code's `--add-dir`, Codex's `sandbox_workspace_write.writable_roots`); a custom command gets them in `RESUME_ADD_DIRS`, separated by `:`. An expired decision's prompt tells the agent nobody decided in time, so it should carry on with its own judgement or drop that part (`--no-expired` on `resumer run`/`install` turns this off). A decision whose agent has no command is marked `resume.failed`, so the GUI shows it wasn't resumed. The session can't prompt for permissions, so it gets the ones it had when it asked (see above); with `--agent-command` or `--command` you decide what it's allowed to do instead. Each step is logged as `resume.started` / `resume.finished` / `resume.failed`, and the output is kept in `~/.local/state/decisions/resume-logs/`.

It's built to be hard to miss:
* **Nothing is lost while it's down.** It reads the event feed from a persisted cursor, so decisions resolved while it (or the laptop) was off are resumed when it comes back, up to `--max-age-days`, default 14. The cursor is saved with the event log it belongs to (`log` in `GET /api/config` and in the answer to each heartbeat: the hash of the log's first event). When the server's database is new or reset, the resumer notices, within a heartbeat or when it starts, logs a warning, and reads the new log from the start, instead of skipping its events up to the old cursor's number.
* **You're told before and after.** It heartbeats every 30s. Each decision with a resume target shows a card: "resumes automatically" / "resumer offline — won't resume automatically" before you decide, then "Resuming…" / "Resumed ✓" / "**Not resumed**" / "**Resume failed**". The same card shows "Asking the agent…" / "Agent filling in" while it fills in what you asked for. The sidebar flags resolved decisions whose agent wasn't resumed.
* **A manual fallback, one click away.** "Copy resume command" copies e.g. `cd '<cwd>' && claude --resume '<session>'` (or `codex resume …`; for other agents, the session ID). "Mark resumed" records that you did it yourself, so the resumer won't also resume it later.

The resumer also **runs goals' proofs** (see Proof above): when you press "Prove it", the resumer on the proof's machine runs the agreed command in the directory it was proposed from, with `GOAL_ID`, `GOAL_TITLE`, `GOAL_URL`, `PROOF_HASH` and `PROOF_VISUALS` (a folder: the images and HTML pages the command saves there are sent with the result, for you to look at) in its environment, kills it at its timeout, and reports whether it passed (or, for a judged proof, that its result waits for your verdict). Output is kept next to the resume logs. Only a request that's still waiting is run: one made while the resumer was down for longer than the proof's timeout isn't caught up on. It runs with the resumer's own permissions and PATH, so read what you agree to; `--no-proofs` on `resumer run`/`install` turns it off for a machine. The PATH is the one `decide resumer install` was run from (or its `--path`), with `decide`'s, the agents' and the system's directories, so a proof finds the tools you find in your shell (fnm's node through its default alias, since the directory fnm puts on each shell's PATH is removed later); install again from a shell that has a new tool on its PATH. A proof that fails says the PATH it ran with at the end of its output.

And it **tells the agent when you agree to the proof, and how it went**: `proof.agreed`, `proof.passed` and `proof.failed` resume the session recorded on the proof (`proof.resume`, written by `decide goal proof` and `decide goal ready` from the agent's session, like `decide create`), by the resumer on that session's machine, which needn't be the one the proof ran on. The prompt names the goal and says what to do: do the work and `decide goal ready` (agreed); or, with the outcome, the exit code and the output tail, carry on with the next piece of work (passed), or fix the work, not the proof, and `decide goal ready` again (failed). Each event is resumed once (`resume.*` events on the goal, against its `trigger_seq`), a session still in a `decide goal wait` for that event is left to hear it itself (`resume.skipped`), an agreement isn't passed on once the agent has flagged the goal ready, and after 3 failures in a row the agent isn't woken again (`resume_state: capped`) until the proof passes or is proposed anew, so a stubborn failure can't loop. The resume commands get `GOAL_ID`, `GOAL_TITLE`, `GOAL_URL`, `PROOF_HASH` and `PROOF_RESULT` (`agreed`, `passed` or `failed`; empty when it's woken with your comment) as well.

On a machine that's opted in, it **asks sessions about the commands that failed in them** (see Feedback above). `decide` appends each failure to `~/.local/state/decisions/bumps/<session>.jsonl` (the last 30 are used), which is why the session has to have run on the resumer's machine. It runs the agent's feedback command in the session's `cwd`: `claude --resume "$RESUME_SESSION_ID" --fork-session -p "$RESUME_PROMPT" --allowedTools "Bash(decide:*)"`, or `codex exec fork …`, so the fork can run `decide` and nothing else, and the session itself gets no extra turn. `--feedback-command NAME='…'` sets it for another agent (or replaces a built-in one); an agent without one isn't asked. In the fork, `DECISIONS_SESSION_ID` is the original session, so what it sends is recorded as that session's. The machine's opt-in comes back in the answer to each heartbeat, so ticking the box in Settings takes effect within 30 seconds; `decide resumer install --feedback` opts in a machine that has no token of its own.

For apps, and agents without resumable sessions, webhooks (`decide watch`, `decide listen`) remain the push mechanism.

The skill (`decisions/skill/SKILL.md`) teaches agents all of this. It's a plain `SKILL.md`, so any agent that supports skills can use it. `decide skill install` writes it to `~/.agents/skills/decisions/` (the shared location) and to the skills directory of each agent it finds (`~/.claude/skills/` for Claude Code); `--agent NAME` or `--dir DIR` to choose. A `SKILL.md` that's a symlink, say to your checkout's skill while you work on Decisions, is left as it is (`--force` replaces it), unless it leads nowhere: then the agent has no skill, so it's replaced. For agents without skills, `decide skill show` prints it so you can paste it into their instructions (e.g. `AGENTS.md`).

## Running it on another machine

Run the server on one always-on machine (a home server, a Mac mini, a VPS on your tailnet) and use it from all your others.

**On the server:**
```sh
curl -fsSL https://raw.githubusercontent.com/ArvidSU/decide/main/install.sh | sh -s -- --network
```
This writes `~/.config/decisions/config.toml` (host, port, db, the admin token, `base_url`), starts the service, and prints a GUI link with the admin token (`http://server:8787/#token=…` logs the browser in once). Create spaces and connect machines from there. The server refuses to listen on a non-loopback address without a token (`--insecure` overrides). Traffic is plain HTTP, so keep it on a trusted network or a tailnet, or put it behind an HTTPS reverse proxy and set `base_url`.

The installer (`install.sh` in this repository) needs git, and macOS or a Linux with systemd user services. In order:
1. It picks the commit to install: upstream's newest release (a tag like `v1.2.0`), or the head of `main` with `--follow main`. While upstream has no release, it installs the head of `main` and the server moves to the first release when there is one.
2. It fetches that commit and has the code build its own wheel, with the commit recorded in it, so Settings → Version names it and the updater knows what it runs.
3. It installs `decide` with uv, else pipx, else pip (a python3 ≥ 3.11 whose pip may install for the user). With none of them it downloads uv, which brings its own Python; `--no-uv` refuses instead.
4. It runs `decide server install --auto-update`: the service, and the job that runs `decide server update` every hour (see Upgrading), and waits for the server to answer.

Flags: `--network` (listen on `0.0.0.0`, with a generated token), `--host ADDR`, `--port N`, `--base-url URL`, `--follow tags|main`, `--repo URL` (another repository to install from and follow), `--no-auto-update`, `--no-uv`. What they set is written to the config file.

**Run it again to upgrade or repair an install.** When the config file exists, it and the database are kept: the installer follows what the config says (`follow`, `upstream`), backs the database up to `backups/` next to it, upgrades a copy of the backup with the new code, and only if that works installs the code and restarts the service. A flag that contradicts the config is refused before anything is touched: change `host`, `port`, `base_url`, `follow` or `upstream` in the file. A `decide` installed from a checkout (`uv tool install --editable .`) is left alone.

The same by hand: `uv tool install git+https://github.com/ArvidSU/decide` (records no commit, so Settings → Version says "Not recorded" until the first update), then `decide server install --host 0.0.0.0 --auto-update`. `--follow` and `--upstream` are written to a new config, and `--wait SECONDS` fails if the server doesn't answer in that time.

**Or with Docker** (the image is just the server; resumers run on the agent machines):
```sh
printf 'DECISIONS_TOKEN=%s\nDECISIONS_BASE_URL=http://homeserver:8787\n' "$(openssl rand -base64 24)" > .env
docker compose up -d
```
Data lives in the `decisions-data` volume (`/data/decisions.db`). Both variables are required: without a token the server refuses to listen on the network, and without `DECISIONS_BASE_URL` links would point at the container's hostname. Any other setting works as a `DECISIONS_*` env var. Plain `docker build -t decisions . && docker run -p 8787:8787 -v decisions-data:/data --add-host=host.docker.internal:host-gateway -e DECISIONS_TOKEN=… -e DECISIONS_BASE_URL=… decisions` works too. Agents on the Docker machine itself can use `decide watch` against `localhost`: the image sets `callback_host = "host.docker.internal"`, and `decide watch` registers that name instead of `127.0.0.1`.

**On every machine whose agents should use it:** in the GUI, Settings → Machines → *Connect a machine*: name it, pick its space, and run the command it shows there:
```sh
curl -fsSL http://server:8787/install.sh | sh -s -- --token dk_…
```
`decide token create laptop --space work` prints the same command. Each machine gets its own token, so you can roll, move or revoke one without touching the others (`decide token roll/set/revoke`, or the buttons in Settings → Machines). Don't hand out the admin token: it sees every space. The installer:
1. installs `decide` from a wheel the server builds from its own code (via uv, pipx or pip; uv can even fetch Python). From then on the machine follows the server's code by itself (see Upgrading).
2. runs `decide connect <url> --token …`, which checks the token and saves both to `~/.config/decisions/client.toml` (mode 600).
3. runs `decide skill install` (see above).
4. runs `decide resumer install` if `claude` or `codex` is on PATH.

Flags: `--no-resumer`, `--no-skill`. The pieces are also served on their own: `/install/decisions.whl` and `/install/SKILL.md`.

**Resuming happens on the machine where the session ran.** `decide create` records the machine (hostname, or `DECISIONS_MACHINE`) in the resume target. Each machine's resumer heartbeats under its own name and only resumes its own sessions. The decision page shows the status of the resumer on that decision's machine, and Settings lists every machine's resumer.

**Upgrading:** `decide server update` does it for a server installed with `decide server install` (see below). By hand: install the new version and restart the server (with Docker: `docker compose build && docker compose up -d`). The database records its schema version, and the server upgrades an older database when it starts, keeping all of its data. If it can't, it leaves the database as it was and refuses to start, saying why. `decide migrate` does the upgrade without starting the server, e.g. to try it on a copy first: `decide migrate --db /path/to/copy.db`. Back the database file up before upgrading.

**An upgrade closes the feedback it addresses.** `decisions/fixed.txt` lists the feedback the code addresses, one per line: its unique id (`fb-…`), then what was done. When the server starts, it marks its own open or reported feedback with a listed id `done`, with that text and the commit it runs as the note. Each piece once: if you open it again, it stays open. Because the id is the same everywhere and travels with an issue reported upstream, this works on every server that had the feedback, however it was installed.

**The machines follow the server.** The server names the code it runs with a build (a hash of the package, in `GET /api/config` and in the name of the wheel it serves), and tells every resumer in the answer to its heartbeat. A resumer whose `decide` was installed from the server and is another build reruns the server's installer for `decide` and the skill, and then restarts itself with the new code, once no resume or proof is in flight. So within a minute of the server being upgraded, every machine with a resumer runs the same code as it, and you only ever upgrade the server. `decide update` does the same by hand, e.g. on a machine without a resumer (`--check` only says whether it's up to date, exit 1 if not). A `decide` that runs from a checkout (`uv tool install --editable .`) isn't touched: Settings → Machines marks it "other version". Settings also names the git commit (hash and message) the server runs and the one each machine's resumer runs (`commit` in `GET /api/config` and `GET /api/resumer`). A checkout asks git. Code without its git history reads `decisions/.commit` (JSON: `hash`, `date`, `subject`), which the server puts in the wheel it serves; write that file before `docker build` to have an image know its commit. The commit isn't part of the build, so a machine can name an older commit than the server and still run the same code. `decide resumer install --no-update` turns it off for a machine.

**The server follows upstream.** `decide server update` upgrades a server installed with `decide server install` to the code of the repository it came from (`upstream`, by default this one), and keeps its data. It needs git on the server's machine. In order:
1. It fetches upstream and picks the commit to run: its newest release, or the head of its `main` branch (`follow`, below).
2. It unpacks that commit and backs the database up to `backups/` next to it (the last 10 are kept).
3. It upgrades a copy of the backup with the new code's `decide migrate`. If that fails, it stops: nothing is installed or restarted, and the server keeps running the previous code on an untouched database.
4. It installs the new code with what installed the old (uv, pipx or pip) and restarts the service, which upgrades the real database the same way. If the server then doesn't answer with the new code within `update_timeout` seconds and the database is still as it was, the previous code is put back and the server restarted with it.

Choose what to follow with `follow` in the server's config (or `DECISIONS_FOLLOW`, or `--follow` for one run):
- `tags` (the default): the newest release, i.e. the highest tag that looks like a version (`v1.2.0` or `1.2.0`; `v2.0.0-rc1` isn't one). While upstream has no such tag, there's nothing to follow: the command says so and leaves the server alone.
- `main`: every commit on upstream's `main` branch, as it lands.

It only moves forward: a server whose code the followed commit doesn't contain (it's ahead of the newest release, or from somewhere else) is left alone until upstream contains it. A version that can't be run here (step 3 or 4 fails) is not tried again; the next one is, and `--retry` tries it anyway. Any other failure (no network, the installer fails) is tried again after half an hour. A commit that leaves the code as it is restarts nothing. The code installed this way knows its commit (`decisions/.commit`), so Settings → Version names it.

`decide server update --check` only says whether there's an update (exit 1 if so). `decide server install --auto-update`, or `decide server update --install` for a server that's installed already, adds a background job (launchd, or a systemd `--user` timer) that runs the update every hour (`--every SECONDS`); `decide server update --uninstall` removes it. Its log is `~/.local/state/decisions/server-update.log`, and Settings → Version shows what it last did (`update` in `GET /api/config`). A `decide` that runs from a checkout (`uv tool install --editable .`) is its developer's to update, and the command refuses. A Docker server can't rebuild its own image: upgrade it with `docker compose build && docker compose up -d`, or as below.

**A Docker server can follow the repository.** In this repository, `.dash-bored/scripts/remote.py deploy` upgrades a Docker server on another machine over ssh: backup, a trial upgrade of a copy of the backup, and only then a restart. `remote.py follow-setup` makes that machine do the same by itself whenever origin's `main` has new commits (a launchd job that pulls every 2 minutes; `--off` removes it). It only moves forward: a server running commits that aren't pushed yet is left on them until `main` contains them. A commit whose migration fails on the copy isn't deployed, and the server keeps running the previous one. Together with the above: push to `main`, and the server and every machine run it a few minutes later.

**What needs which direction:** `decide wait`, the resumer and the GUI only make outbound connections to the server. Webhooks (`decide watch`/`listen`, your own) need the server to reach the receiver. `decide watch` against a remote server listens on all interfaces and registers the local address it uses to reach the server; override with `--callback-url`.

## Configuration

`decisions.toml` (cwd), `~/.config/decisions/config.toml`, or `$DECISIONS_CONFIG`. Env vars `DECISIONS_<KEY>` override, and CLI flags override those.

```toml
host = "127.0.0.1"
port = 8787
db = "~/.local/share/decisions/decisions.db"
token = ""                 # admin token: sees and manages every space. Set to require Authorization: Bearer <token>
base_url = ""              # public URL for links/ack_url if behind a proxy/tunnel
owner = "me"               # actor name for GUI actions
callback_host = ""         # how the server reaches its own machine for webhooks (Docker: host.docker.internal)
deadline_days = 4          # undecided decisions expire this long after creation (0 = only if they set due_at)
feedback_issues_url = "https://github.com/ArvidSU/decide/issues/new"   # where "Report upstream" opens an issue ("" = no button)
upstream = "https://github.com/ArvidSU/decide"   # the git repository `decide server update` upgrades the server from
follow = "tags"            # what it follows there: "tags" = the newest release (v1.2.0), "main" = the head of main
update_timeout = 120       # seconds a restarted server gets to answer with the new code before the previous is put back

[webhook]
timeout = 10
max_attempts = 25          # 0 = retry forever
backoff_base = 10
backoff_max = 3600
require_ack = false        # default for subscriptions that don't say
refire_interval = 300
```

Spaces and machine tokens live in the database, not here: manage them in Settings or with `decide space` / `decide token` (admin token). A space can set its own `deadline_days` and `color`. Decision IDs stay global (D-12), so they never collide across spaces. With several spaces, the admin token has to name the `space` of what it creates (400 otherwise): in the body, or with `decide create --space` / `DECISIONS_SPACE` from the CLI. With one space, it goes there. A webhook created without a decision (`POST /api/webhooks`) covers the creating token's space. If the admin token creates one without a `space`, it covers every space. If there's no admin token, auth is off and anyone sees everything, but a machine token still routes new decisions to its space.

Answer attribute requests from the CLI with `decide fill D-12 < patches.json` (`[{"id", "attributes"}]`), or with flags: `decide fill D-12 -o redis --attr risk=medium -o http --estimate risk=low`.

Without JSON, `decide create` builds options from flags, in order: `--option LABEL` starts one, and the flags after it describe it, up to the next `--option`: `--id`, `--describe TEXT`, `--url`, `--attr KEY=VALUE` (numbers and `true`/`false` are kept as such), `--estimate KEY=VALUE` (an estimate rather than a looked-up fact) and `--unknown KEY[=NOTE]`. `--unit KEY=UNIT`, `--better KEY=lower|higher` and `--attr-label KEY=LABEL` define an attribute for every option. For example: `decide create --title "Which jacket?" -o "Wool coat" --describe "Warmest" --attr price=2400 -o "Rain shell" --estimate price=900 --unit price=SEK --better price=lower`. `decide fill` takes the same option flags, with `--option ID` naming the option to change.

Change a decision after it's created with `decide edit D-12`: `--due 9d` (or an ISO timestamp) moves the deadline, `--title` and `--context` reword it, and `--cwd`, `--session` and `--no-resume` change its resume target.

Link the issue where a decision is acted on with `decide issue D-12 https://linear.app/…/issue/LIN-42` (`--key` to name it, `--remove` to unlink), or `decide create … --issue URL`. For a goal: `decide goal issue G-3 URL` (same flags), or `decide goal create … --issue URL`.

Goals from the CLI: `decide goal list` (a tree), `decide goal create TITLE --serves G-1 --tag tech`, `decide goal get G-3`, `decide goal set G-3 --status abandoned --note …`, `decide create … --goal G-3`, `decide goal proof G-3 --command ./prove.sh --script prove.sh --success "…"` (run it again after editing a script or visual to record the change; `--visual mock.html=Caption`, `--no-visuals`, `--judged` / `--no-judged`; `--remove`), `decide goal ready G-3 --note … --visual shot.png`, `decide goal wait G-3` (until it's agreed on, passes or fails), `decide map --focus D-12 --tag tech` and `decide insights --tag tech`. Wherever a command takes a `D-12`, `G-3` or `F-4`, it also takes that page's link.

Client commands (`decide create/get/list/issue/wait/watch/fill/ack/verify/resumer/update/space/token/goal/map/insights/feedback`) find the server from `DECISIONS_URL` / `DECISIONS_TOKEN`, then `~/.config/decisions/client.toml` (written by `decide connect`), then `http://127.0.0.1:8787`. `DECISIONS_ACTOR` names who is acting; `DECISIONS_MACHINE` overrides the machine name.

## License

[MIT](LICENSE) © 2026 ArvidSU.

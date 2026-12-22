---
name: decisions
description: Ask the user to make a decision through their Decisions app (REST API + GUI) instead of asking in chat, then act on the outcome. Use when you need the user to choose between options — what to build, which approach, which product to buy — especially when the choice can be made asynchronously, benefits from comparing attributes, or should be logged for provenance. Also use when the user mentions a decision or goal like D-12 or G-7 or links to one, or hands you a goal to achieve or break into subgoals.
---

# Decisions

The user runs a decision log, possibly on another machine; `decide` already knows where (set up by `decide connect`, or `DECISIONS_URL`/`DECISIONS_TOKEN`). You create a decision with options. The user filters and picks in a GUI. You get woken up and act on the choice. Decisions are referenced as `D-<n>`, with a page at `<base>/d/D-<n>`, and goals as `G-<n>` at `<base>/g/G-<n>`. `decide` takes a page's link wherever it takes the ID.

Use the `decide` CLI. The log records who did what: inside Claude Code or Codex, `decide` names you automatically (`claude-code`, `codex`). In any other agent, prefix commands with `DECISIONS_ACTOR=<your name>`, e.g. `DECISIONS_ACTOR=gemini decide …`. If `decide` isn't on PATH, the raw API equivalents are in the project README.

The API accepts browser requests only from the GUI's own origin. Use the CLI or a server-side HTTP client for integrations; behind an HTTPS proxy, configure the server's `base_url` to match the GUI URL.

## 1. Create the decision

Write the body to a JSON file with your file-writing tool, then pass the path. Heredocs and inline JSON in shell commands are often blocked by permission checks. `-q` prints just the ID.

```sh
decide create -q --json decision.json
```

where `decision.json` contains:

```json
{
  "title": "Which caching strategy for /search?",
  "source": "<your agent name>",
  "context": "p95 is 1.8s and data changes about hourly. Trade-offs: …",
  "attributes": {
    "effort_days": {"type": "number", "unit": "days", "better": "lower"},
    "p95_ms": {"label": "Est. p95", "type": "number", "unit": "ms", "better": "lower"}
  },
  "options": [
    {"id": "redis", "label": "Redis read-through", "attributes": {"effort_days": 2, "p95_ms": 120, "new_infra": true}},
    {"id": "http", "label": "HTTP cache headers + CDN", "attributes": {"effort_days": 0.5, "p95_ms": 300, "new_infra": false}}
  ],
  "links": [{"title": "LIN-88", "url": "https://linear.app/…"}]
}
```

Make it easy to decide:
- **Mark estimates.** If a value is your estimate rather than a looked-up fact (prices from memory, guessed specs), set `"attribute_meta": {"<key>": {"estimate": true, "source": "…"}}` on that option.
- **Attributes are what make the GUI useful.** Give every option the same keys. Use plain JSON numbers (`1299`, not `"1 299 kr"`) and booleans (`true`, not `"yes"`). Put units in `attributes.<key>.unit`.
- **Use `better: "lower"|"higher"`** on numeric attributes, so the best value is highlighted.
- **Put the trade-offs in `context`** (markdown), not in chat. Link where the question came from (issue, thread, PR) in `links`.
- **Selection rules:** the default is to pick exactly one. Use `"max_select": null` for any number, or set `min_select`/`max_select`.
- **Retries:** set `"idempotency_key"` if you might retry the request.
- **Importance and time are different things.** Say each where it belongs:
  - **It matters, and silence would be costly** (a security hole, data loss, customers affected, something you can't go ahead with on your own): `"priority": "high"` (`--priority high`). It goes first in the user's list, reminds them, and stays open until they decide. Keep it for those: if everything is high, nothing is.
  - **An answer is useless after a certain time** (the release is cut, the offer ends): `"due_at"` (ISO 8601) with `"due_reason"`, or `--due 36h --due-reason "rc8 is cut Friday morning"`. The reason is required and the user sees it. At that time the decision expires, high priority or not.
  - **Neither:** leave both out. It expires after 4 days (the space's `deadline_days`), which means the user didn't find it important enough to answer.
  - **Never shorten a deadline to say something is urgent.** It does the opposite: the decision closes sooner, unanswered.
- **Fallback:** say what happens if nobody decides, so that not answering is a choice the user can see: `"fallback": {"option": "<option id>", "note": "what it means for them"}`, or `--fallback rc8-only --fallback-note "Existing installs stay exposed"`. Either part can be left out. Always give one with a high priority or a `due_at`. Make it the option that does least and can be undone, never one that needs the user's approval.
- **Tags:** when you're told to tag a decision, or the user's other decisions on the topic are tagged, give it the tag: `"tags": ["security"]`, or `--tag security` (repeatable). `decide list --tag security` finds it by that. A decision also has its goals' tags on the map, so one linked to a tagged goal needs none of its own for that. `decide edit D-12 --tag security` adds one later, `--drop-tag security` removes one, on a decided decision too.
- **JSON and flags go together:** `decide create --json decision.json --goal G-7 --tag security` adds the flags' goals, issues, tags and options to the body's and replaces its other fields. The body can say everything; `links`, `min_select`/`max_select`, `idempotency_key` and `attribute_meta` have no flag.
- **Changing it later:** `decide edit D-12` takes the same flags. Moving a deadline later (`--due 9d`, because the user has a meeting next week, say) needs no reason, a sooner one does. It also changes `--title` and `--context`.
- **Show, don't only tell.** When the choice is about how something looks or fits together, attach **visuals** to the decision: `decide create --visual PATH[=CAPTION]` (repeatable; png, jpg, gif, webp, svg, or a self-contained HTML page): a mockup of each layout, a diagram of each architecture, a screenshot of the bug, a chart of the numbers. Render diagrams and charts to SVG or HTML yourself; HTML runs sandboxed and can't load anything from the network, so inline its CSS, scripts, fonts and images. They're shown under the context; write `![caption](PATH)` in the context to show one at that spot instead. `decide edit D-12 --visual PATH` adds one or replaces the one at that path, `--drop-visual PATH` removes one.
- **Images and links:** options can have `url` and `image`. An option's `--image` is a URL or an image file here, which `decide` attaches to the decision as a visual (in JSON, `"image": "PATH"` names one of the decision's visuals, and `decide create --json` attaches a file there too). With images, the GUI shows a card view.

**If you can't pass JSON** (no file you may write, and a heredoc or `--json -` is refused, as it often is in a resumed or sandboxed session), use flags, which can say everything the options need. `--option` starts an option, and the flags after it describe it, up to the next `--option`:

```sh
decide create -q --title "Which caching strategy for /search?" --context "p95 is 1.8s …" --goal G-7 \
  -o "Redis read-through" --id redis --describe "…" --attr effort_days=2 --estimate p95_ms=120 --attr new_infra=true \
  -o "HTTP cache headers + CDN" --id http --describe "…" --attr effort_days=0.5 --estimate p95_ms=300 --attr new_infra=false \
  --unit effort_days=days --better effort_days=lower --unit p95_ms=ms --better p95_ms=lower --attr-label p95_ms="Est. p95"
```

`--estimate` marks a value as estimated, `--unknown KEY=why` one you can't determine, `--url` gives an option its link and `--image` its picture. Don't squeeze trade-offs into labels ("… (recommended)") or the context because flags seemed too limited: each option's description and attributes are what the user compares.

Then tell the user the ID and link in one line, and don't also ask the question in chat.

### Goals: why you're asking

Every decision is a step toward a goal, and goals serve larger goals, from the business vision down to technical goals. Linking them builds a map the user analyzes later: which options tend to be dead ends, and which decisions led to a pivot. So before creating a decision:

1. **Link it to its goal.** Run `decide goal list` (a tree of the active goals, `G-<n>`) and pass the goal the decision serves: `"goals": ["G-7"]` in the body, or `decide create … --goal G-7`. Pick the most specific goal that fits. A decision may serve more than one. A decision that already exists, decided or not, is linked with `decide edit D-12 --goal G-7` (and unlinked with `--drop-goal G-7`): use it when the goal is created after its decisions.
2. **Create a goal only when none fits** and the goal is clear from the task: `decide goal create "Self-serve data import" --serves G-2 -q`. Always say which larger goal it `--serves`, and tag it with its topic the way the existing goals are tagged (e.g. `--tag tech`, `--tag product`, `--tag business`), so people can filter the map to what concerns them. Don't invent visions or strategy; if you don't know why the work matters, leave the decision unlinked and say so in `context`.
3. **Learn from the history.** Run `decide insights` and check whether any option you're about to propose was a dead end before (picked and later reversed, picked for a goal that was then abandoned, or ruled out repeatedly). Still include it if it's genuinely right this time, but say in `context` what happened last time and why this time is different. `decide map --focus D-12` shows what led to a decision and what it led to; add `--tag tech` to either command to stay within a topic.

To revisit an earlier decision, **reopen and re-decide it** rather than creating a new one, so the change of mind is recorded where the analysis can see it. When you finish the work a goal describes, don't mark it achieved yourself: prove it (below), or tell the user it may be done.

### A goal's steward: the session that listens

Every goal has at most one **steward**: the agent session that's resumed when the user agrees to its proof, when the proof has run, and with the comments they send. A goal without one has nobody listening: the user can agree and comment, and nothing happens. (A standard's steward hears the agreement and the comments, not what the check finds: that's for the sessions it starts.) So:

- **You're the steward of the goals you create** (`decide goal create` records your session), and of those whose proof you propose or flag ready.
- **When the user hands you a goal** that exists (`G-7`, or its link), run `decide goal steward G-7` before anything else. It prints where the goal stands, and the comments nobody answered come to you.
- **When you hand a subgoal to another session**, tell that session to run `decide goal steward G-8`. Until it does, you're the one who's resumed for it.
- **If you won't carry on with a goal**, `decide goal steward G-7 --none`: the goal's page then says nobody is listening, and the user can appoint another session. Better that than a user who thinks somebody is there.
- **If your prompt says the user appointed this session its steward**, you're new, and everything you know comes from the prompt and `decide goal get G-7`. Find out where it stands, take the next step the prompt names, and end your turn. The user set where you work and what you may do, and nobody watches: you can give yourself less, not more. That goes for this session wherever you record it (another goal, a decision, a wait), and stays so if you step down and take the goal on again. If the work needs more, say what and why with `decide goal comment G-7`.

A steward doesn't stay running: end your turn when it's the user's turn, and you're resumed with what happens.

### Proving a goal is achieved

When you take on a goal whose outcome can be checked, agree with the user up front on what success looks like, so that whether it's achieved is shown rather than claimed (by a command, or by looking at the result: see "Show it, and let the user judge it" below):

1. **Propose the proof early**, before doing the work, from the project directory on the machine where it should run:
   ```sh
   decide goal proof G-7 --command "./scripts/prove-upgrade.sh" --script scripts/prove-upgrade.sh \
     --success "A fresh EC2 instance runs the new version within 10 minutes of the release images being available" --timeout 1800
   ```
   The command must exit 0 only if the goal is really achieved, and test the outcome end to end (start the instance, trigger the release, watch it upgrade), not that your code ran. It runs unattended, whenever you flag the goal ready, and passing closes the goal without the user looking: if they'd want to see the result first, make it `--judged` (below). Make it safe to run more than once, clean up after itself, and print what it checked: the user sees the output. Pass every file it runs as `--script`, so the user can read it. `--success` says in plain words what passing means.
2. **Tell the user to agree** on the goal's page (the link is printed). You can't agree yourself. Then end your turn: `decide goal proof` made your session the goal's steward, so the user's resumer resumes you when they agree, with a prompt that starts `[decisions] G-7 "…": … agreed to its proof`. (If the user is still around and you have more to do meanwhile, `decide goal wait G-7 --on proof.agreed,proof.removed,goal.told` in the background, like `decide wait`, hears it instead.) Don't start the work before they agree.
3. **Do the work.** If you have to change the command or a script, run `decide goal proof G-7` again (it rereads the scripts; give only what changes) and say why. The change is logged, and the user has to agree again, reading a diff against what they agreed to: a script that differs from what was agreed on is not run.
4. **When you believe the goal is achieved**, run the command yourself first. If it passes: `decide goal ready G-7 --note "what you did"`. That runs the proof by itself: the user agreed to it, so nobody asks them again, and their resumer runs it rather than you, so the result isn't your word. It's a claim that the work is done, not a way to try the proof out. If the user hasn't agreed yet, it runs as soon as they do; if the proof's machine is offline, when that's back. (`decide goal ready G-7 --no` takes it back, unless the run has started.) Then end your turn (or, if the user is still around and you have more to do meanwhile, run the `decide goal wait G-7 … --after N` it prints in the background: with that `--after`, it also hears a proof that was over before the wait began).
5. **You hear the result either way.** You're the goal's steward, so when the proof has run (usually right after you flagged it), the user's resumer resumes you with the result, the same way it does for a decision; a session in `decide goal wait` hears it there instead (and that the user closed the goal by hand: `goal.achieved` or `goal.abandoned`, which doesn't resume you). `proof.passed` → the goal is marked achieved; continue with the next piece of work the user asked for, or end your turn. `proof.failed` → the output is printed: fix the work (not the proof, unless it was wrong, and then say so), run the command yourself, and `decide goal ready G-7` again. Then end your turn: you'll be resumed with the next result. You're resumed for at most 3 failures in a row (the prompt counts them); after that, until the proof passes or is proposed anew, the user has to come to you.

The proof runs on this machine through the user's resumer, so check `decide resumer status`. It runs with the PATH the resumer was installed from, not yours: if a proof fails with "command not found", the output ends with that PATH; ask the user to run `decide resumer install` again from a shell that has the tool (or with `--path`), rather than hard-coding the tool's path. Don't weaken a proof to make it pass.

#### Show it, and let the user judge it

Words that sound right can describe something the user doesn't want, and they only find out when they see it. **Whenever the user will judge the result by looking at it** (a UI, a layout, a report, a chart, an architecture, a flow), show what you mean before they agree, and let them give the verdict:

- **Attach visuals to the proof:** `--visual PATH[=CAPTION]` (repeatable) with an image (png, jpg, gif, webp, svg) or a self-contained HTML page. A wireframe when the layout is what's being decided, a realistic mockup when the look is, a diagram for an architecture or flow, a chart of the expected shape of the numbers. Render diagrams and charts to SVG or HTML yourself. HTML runs sandboxed and can't load anything from the network, so inline its CSS, scripts, fonts and images. Visuals are part of what's agreed on: changing one means agreeing again, with the old and new shown side by side. Left out, `decide goal proof` reads them again; `--no-visuals` drops them.
- **`--judged`**: the proof ends with the user's verdict, not the exit code. The command (if any) checks what can be checked and saves pictures of the real result (screenshots, a rendered page) in `$PROOF_VISUALS`. It runs when you flag the goal ready. When it exits 0, the goal's page shows what was agreed on next to that result, and the user passes or fails it. Without `--command`, there's nothing to run: attach pictures of the result with `decide goal ready G-7 --visual shot.png`, and they're what's judged.
- **When the user fails it**, you're resumed with their reason. Either the result doesn't match what was agreed on: fix the work and `decide goal ready` again. Or they say **the proof itself was wrong** (what you agreed on isn't what they want): their agreement is taken back. Don't carry on toward the old proof: work out what they want from their reason, make new visuals that show it, propose the proof anew with `decide goal proof G-7 --visual …`, say what changed, and end your turn until they agree.

### Standards: goals you keep, not achieve

Some goals are never done: "users are never more than 2 weeks behind main", "prod backups restore cleanly". Make those **standards** (`decide goal create "…" --kind standard --serves G-2 -q`), not outcomes with a schedule bolted on. A standard says what condition to keep, not how often to act: the cadence comes from how often it's checked and how often it breaks. "Cut a release every 2 weeks" is a means; "users are never more than 2 weeks behind" is the standard, and each release is an outcome toward it.

1. **Propose its check** like a proof, from the directory and machine where it should run: `decide goal proof G-7 --command "sh checks/release-age.sh" --script checks/release-age.sh --success "The latest release is less than 14 days old" --every 1d`. The command **exits 0 while it holds, 3 for a notice** (it holds, but something should happen before it breaks: the release is 10 days old) and anything else when it's breached. **A check that can't run is a breach too**: it crashed, timed out, a script isn't what was agreed on, or its machine hasn't run it for an interval and a half. So retry what's only transient (a network blip, a rate limit) inside the check, and let the rest fail. Print what it measured, or why it couldn't: that output is what the next session reads. It runs unattended, so keep it fast and side-effect free. What it should remember from run to run goes in `$PROOF_STATE`, a directory kept on its machine. You're resumed once when the user agrees to it: there's nothing to do then, since the resumer runs it (don't `decide goal ready` a standard).
2. **Say what starts a session.** Proposed from your session, the check records your agent and directory as where a **fresh** session starts when the standard is breached (`--start-on breached,notice` to act on notices too, `--no-start` to only log: that stays when you propose the check again, until a `--start-…` flag asks for sessions). A check is proposed on the machine and in the directory where it runs; if you get there over ssh, outside any agent session, add `--agent claude-code` (or `codex`): a start target is an agent, a machine and a directory, with no session, so it needs neither `--session` nor a `resume`, and `--no-resume` leaves it alone. **A breach that lasts gets one session, not one per check**: when that session ends, crashes or hits a usage limit and the standard is still breached, nothing else starts until the condition changes, and the goal's page says nobody is on it. So if restoring it can take more than one session (a backlog to work through, work that can be cut off), add `--start-again 6h`: another fresh session starts that long after the last one ended, while it stays breached. It holds off while a decision toward the standard or its outcomes is open, or an outcome's proof waits for the user, and stops after 3 sessions in a row that achieved no outcome toward the standard. Don't make the check flip its exit code to get a new session. Tell the user which of the two they get. **If there are hours in which no session should start** (at night, so that sessions nobody watches don't use up the usage limit the user needs in the morning), add `--start-between 10:00-02:45`: the hours sessions start in, on that machine's clock. The check keeps running at every hour and the condition says what it found; a session that's due outside those hours starts when they open, and the goal's page says when. Don't make the check exit 0 or 3 by the clock instead: the condition would then say something about the time, not about the standard. A session that's started is told the hours: if it's still working when they end, it stops where the next one can carry on. Fewer hours take no agreement, more are asked for (`--why`, below); `--start-between any` lifts them. Set what that session may do for what restoring the standard takes, with `--start-permissions MODE` and `--start-allow RULE` (as `--permissions` and `--allow`, see "Set the permissions the work needs"); the command prints what it will get. The user agrees, as for a proof, and that covers what those sessions may do: more later (a wider mode, another rule, agent, directory or machine) is asked for with `--why "…"` on the same command, and until the user allows it the check and its sessions go on as agreed. Changing the check itself in the same command is a new proposal, and that one isn't checked until it's agreed on. Less takes no agreement. If only one of its sessions needs more, that session asks for itself (`decide permissions ask`). **If its incidents aren't an outcome each** (many small items, each settled with a decision, say), don't argue with the brief in the standard's description: write what its sessions should do instead in a file and give it with `--start-instructions FILE`. It takes the place of the steps a started session otherwise gets (create an outcome for the incident, propose its proof, do the work); the session is still told about the standard, what the check said and what it may do. The user reads the text when agreeing, and another text (or `--no-start-instructions`) is asked for with `--why` too. Sessions that achieve no outcomes still count toward the 3 in a row of `--start-again`. You aren't resumed for each check: the resumer runs it every interval, and only changes of condition are logged.
3. **When a session is started for a standard** (its prompt starts `Decisions started this session because standard G-7 …`), you're new: everything you know comes from the prompt and from `decide goal get G-7`, which shows the outcomes earlier sessions created for it. If the prompt ends with the standard's own instructions, follow those: they replace the rest of this step, and you create no outcome and propose no proof unless they say to. Otherwise, create an outcome for this incident that serves the standard (`decide goal create "Cut release 27.1" --serves G-7 -q`), propose its proof, and do the work. Whether you work in a git worktree is up to you. While that outcome is active, the next breach starts no new session. If your prompt says you're session 2 or later for this breach, an earlier one ended with the standard still breached: carry on from the outcomes it left rather than starting over, and cut the work into outcomes you can achieve one at a time (`--serves G-7`), since an achieved outcome is what counts as progress. If the standard itself is wrong (its check, or what it asks for), don't bend the check: ask the user with a decision toward it. An answer to a decision you ask reaches you in a `decide wait`; if you carry on with other work instead, it resumes you when your run is over, never beside it, since two turns at once would share one conversation and directory. So ask when you're about to stop or wait, or put what can wait for the answer last.
4. **To make an outcome a standard**, keeping its history: `decide goal proof G-7 --remove` if it has a proof, then `decide goal set G-7 --kind standard`, then propose its check.
5. **A standard is retired, never achieved or abandoned**: `decide goal set G-7 --status retired --note "why"`, when it no longer needs keeping.
6. **When a standard is known to be unreliable for a while** (the system it checks is being moved, a planned change breaks it until it's finished), ask for a pause: `decide goal pause G-7 --until 2d --reason "moving to a new host"`. It takes effect only when the user agrees, on the goal's page, since a pause hides breaches; without an answer by its end there's no pause. Until it ends, the check doesn't run, a missed check isn't a breach and no session starts, and the standard says it's paused, with what its last check found: never that it holds. What was agreed on stays, so nothing has to be agreed on again after. It ends by itself at `--until` (30 days at most; ask again for another end), or now with `decide goal unpause G-7`, which takes no agreement. The check then runs at once, and a breach it finds is a new one, which starts a session by the usual rules. Use this rather than removing the check, `--no-start`, retiring it, or making the check exit 0 for a while. Don't pause a standard to quiet a check that's wrong: propose the check anew. A session already working on the standard isn't stopped by a pause.

### Breaking a goal down

When you're handed a goal to achieve (`G-7`, or its link) that is more than one piece of work and one proof can cover, break it into subgoals before doing any of it:

1. **Find out where things stand.** Take the goal on (`decide goal steward G-7`), then read the goal, what it serves, its subgoals and decisions (`decide goal get G-7`, `decide map --focus G-7`). Then measure the gap between now and achieved, from the code, the data or the system itself. A breakdown built on guesses about the gap splits the wrong things.
2. **Write the parent's proof first.** It says what achieved means, end to end, and is the contract. The subgoals are your plan for meeting it, and all of them passing doesn't make the parent pass. Anything the proof compares against (a starting value, a count, a date) goes into the script or `--success`, so it's agreed with the proof and can't drift.
3. **Split by how the parts add up to the goal**, and say which way in the parent's description. Different levels can split different ways.
   - **Parts:** the goal is achieved when all of them are (a feature made of pieces, a migration of several services). Together they cover the goal, without overlapping.
   - **Levers:** the goal is an outcome several things move, none of them enough alone (a metric, adoption, cost). Each subgoal is a bet: its description says how much you expect it to contribute and the evidence for that. Propose more than strictly needed, because some won't pay off.
   - **Stages:** each builds on the one before (a pilot, then the rollout; the same result holding period after period). Goals have no order of their own, so say "after G-9" in the description. When a stage's proof depends on an earlier one's result, write that result (the value it measured, when it passed) into the stage's script, taken from the earlier proof's output, so the chain itself is agreed and checked.
4. **Make each subgoal an outcome, not a task.** "Answers to the 5 most common questions are in the help center and linked from the ticket form" can be proved; "write help articles" can only be done. A good subgoal can be proved on its own, is small enough for one session to take on and prove, and says in its description why it serves the parent. Stop splitting there: the steps inside it are your work, not goals. What a command can't judge (how something looks, reads or feels to use) goes into `--success` as a demo for the user.
5. **Let the user choose what's theirs.** When there's a real choice of split (which levers to pull, what's in scope, which stage comes first), make it a decision toward the parent goal: one option per candidate subgoal, `"max_select": null` to pick several, with attributes like expected contribution, effort and confidence. Create the subgoals they pick. When there's no real choice, just create them.
6. **Create them and propose every proof together:** `decide goal create "…" --serves G-7 --tag … -q` for each, then `decide goal proof` on each and on the parent, each from the directory and machine where it should run. Then tell the user in one message: each subgoal, what its proof checks and why it serves the parent, with the links to agree. Research is fine meanwhile; work toward a subgoal waits for its proof to be agreed. When other sessions take the subgoals on and you only carry on once they're all done, `decide after G-8 G-9 G-10` and end your turn (see "Waiting for several decisions or goals at once").
7. **Find out before you split what you can't yet tell how to split.** When the breakdown hinges on something unknown, research, measure or prototype first. If the answer is the user's to give, it's a decision.
8. **Revise the breakdown as you learn.** When a result shows the split was wrong (a bet didn't move the outcome, a part turned out unnecessary, a stage failed), say so: `decide goal set G-9 --status abandoned --note "why"`, and create what replaces it, with its own proof. Don't quietly drop or repurpose a goal: that record is what `decide insights` learns from.

### Decisions that depend on each other

The user's attention is the scarce resource. Never make them decide something that another open decision could make moot or change. Before creating a decision, run `decide list` and check whether it hangs on one that's still open (yours or another agent's). If it does, in order of preference:

1. **Ask in order.** Wait for the other one to be decided, then create yours with that outcome in its context. This is the default.
2. **Merge.** If two choices only make sense together, make them one decision whose options are the combinations ("Redis + redis-py", "Redis + valkey-py", "HTTP cache").
3. **Declare the dependency**, when asking now saves real time (e.g. you'll be gone when the first is decided):
   ```json
   "depends_on": [{"decision": "D-12", "when": ["redis"], "note": "Only matters if we run Redis"}]
   ```
   or `decide create … --depends-on D-12=redis`. Your decision stays locked, out of the user's way, until D-12 is decided, and its deadline starts then. With `when`, it only applies if D-12 picks one of those options. Otherwise it's **cancelled for you** (`decision.cancelled` by actor `dependency`; the note says why), so you stop that branch. If another session asked D-12, you're resumed and told so. If you asked both, what you hear about D-12 names the ones it cancelled, so that's one wake-up, not two. A cancellation somebody makes on purpose (`decide cancel`, or the user on the page) doesn't resume you. Leave out `when` if any outcome of D-12 just changes the trade-offs. If you need to revise your options once it unlocks, also wait for `decision.unblocked`.

Say in `context` how the decisions relate, so the user sees it while deciding the upstream one.

**Declare dependencies you find later too.** Whenever you have two or more of your decisions open at once (and `decide after` asks you this when you wait for them together), think it through: could one's answer change the other's options, or make it moot? Then say so, `decide edit D-13 --depends-on D-12` (or `=redis` for the option it hangs on; `--drop-depends-on D-12` takes it back). A dependency you only describe in prose or a comment does nothing: the user may answer the downstream one first.

While both are open, an edit to D-12 (its title, context, options, visuals or pick rule) **reaches you as D-13's session**: you're resumed with what changed, as a diff (`[decisions] D-13 … depends on a decision that was edited`), or a live `decide wait D-13` exits with `event: dependency.edited` and the diff. Check that D-13 still fits: its context, its options, and the options its `when` names. Fix D-13 itself if it doesn't, then end your turn (or keep waiting). Edits made from your own session don't wake you: you know about them.

### Keep an open decision accurate

Until it's decided, the decision page is what the user decides from. When what you know changes (an option turns out impossible, a new one appears, a price moves, the question itself shifts), **change the decision, don't comment on it**:

```sh
decide edit D-12 --title "…" --context "…"           # the question and its context
decide edit D-12 -o "Valkey" --describe "…" --attr price=0 --drop-option memcached
decide fill D-12 -o redis --label "Redis 7" --describe "…" --attr risk=low
```

`decide edit` adds options with the same flags as `decide create` (`-o LABEL --id --describe --url --image --attr --estimate --unknown`). Comments are only for answering the user in words; a comment that says "ignore option 2" or "the real question is…" leaves the page wrong. `decide comment` on an open decision reminds you of this.

### Close a decision that shouldn't be answered

When the user tells you a decision is wrong (a false alarm, a duplicate, a question that no longer stands), **cancel it** rather than picking an option for them: resolving it with "Accept the risk" would record a choice nobody made.

```sh
decide cancel D-12 D-13 --note "Closed at the user's request: a false alarm, the certificate was renewed on Monday"
decide reopen D-12 --note "…"                        # undo it, or open a decided or expired one again
```

To pick decisions out in one call, filter the list: `decide list --source vuln-watch`, `--tag security`, `--resumes [AGENT]` (a session is resumed when it's decided) or `--no-resume` (nobody is), with `--space`. It lists open decisions only, the newest 50: `--status all` includes the closed ones (or `resolved`, `cancelled`, `expired` for those), `--limit` more. Each line shows the decision's source, tags and who it resumes; `--json` gives the same list with `source`, `tags` and `resume` for a script. Don't loop `decide get` over the IDs for that.

Cancel only when the user asks for it in their own words, and say so in the note with the reason. Never cancel to tidy up, or because you'd rather not wait: an open decision expires by itself. `decide cancel` only closes open decisions, and `decide get D-12` shows who cancelled it, when and the note. A session waiting for it hears `decision.cancelled`.

## 2. Wait — without blocking yourself

Run this **in the background** if your agent can (e.g. Claude Code's `run_in_background: true`), so you are re-invoked when it exits and can keep working meanwhile. Otherwise run it in the foreground; it has no time limit:

```sh
decide wait D-12 --on decision.resolved,decision.cancelled,decision.expired,decision.told,dependency.edited,attributes.requested,options.suggested
```

An event name that doesn't exist is refused, with the ones it may have meant. It exits `0` whenever something you're waiting for happens. Read the first output line to see what happened:
- `event: decision.resolved` → go to step 4.
- `event: decision.cancelled` → the user closed it on purpose, or (actor `dependency`) a decision it depended on went the other way: stop that part, and tell the user.
- `event: decision.expired` → nobody decided before the deadline. Go with the `fallback` you gave, unless the user excluded that option; without one, use your own best judgement where the task needs an answer, or drop that part. With no `due_reason`, treat it as not important enough to block on. With one, only the time ran out: that says nothing about how much it matters. If it was high priority, do nothing that can't be undone or needs the user's say-so, and put what's still undecided first in your final message. Say what you did and why. Don't create the same decision again unless the user asks.
- `event: attributes.requested` or `event: options.suggested` → go to step 3.
- `event: decision.told` → the user commented on the decision as a whole, for you; the next line is the comment. See "Comments from the user" below.
- `event: dependency.edited` → a decision yours depends on was edited: the diff follows. Check that yours still fits (see "Decisions that depend on each other").

Any non-zero exit is a real error (`124` = the timeout you set). A server restart isn't: `decide wait` reconnects by itself for up to 10 minutes and picks up where it left off. If it gives up anyway, its output says the decision is unaffected, whether this machine's resumer will still resume you, and the exact command to wait again; run that once, in the background, rather than telling the user you may not be resumed. While the decision is still open, the output ends with a `to keep waiting: decide wait …` line. Run exactly that line next, again in the background. While you wait, the user sees your actor name in the decision's Listening panel. For the full JSON, use `decide get D-12 --json`.

**If the user says they're leaving or closing the session, don't start `decide wait`.** Just confirm the decision exists and that the resumer is online, then end your turn.

**If the session ends before the user decides, nothing extra is needed.** Inside Claude Code (`CLAUDE_CODE_SESSION_ID`) or Codex (`CODEX_THREAD_ID`), `decide create` records this session and the current directory as the decision's resume target. You're resumed in that directory, so run `decide create` from the project directory, or pass `--cwd <project>` if you run it from somewhere else (a temporary folder holding the `--json` file, say). The resumed session can also reach the project's git worktrees (they're found when you're resumed, so a worktree you create later counts too). For any other directory you'll need when resumed, pass `--add-dir <dir>` (repeatable) to `decide create`, `decide goal proof` or `decide goal ready`, or add it later with `decide edit D-12 --add-dir <dir>`. If the wrong directory was recorded, correct it with `decide edit D-12 --cwd <project>`; `decide get D-12` shows the target. If the session isn't open anywhere by then, the user's resumer service resumes it headlessly (`claude --resume …` / `codex exec resume …`), with the permissions recorded for it (below), with the outcome as soon as they decide, even days later. If Codex still holds the thread open, the built-in resumer queues the message in that thread once it is idle and the directory and recorded permissions match. The turn uses the open thread's permissions and tools. **Queued in Codex** means Codex accepted the message. Check the thread for the result, reopening it if needed. If queueing is unavailable, the resumer waits for the thread to close or the user can copy the message into it and mark it resumed. If a Claude Code session is still open (in the desktop app or a terminal), it's told right there: that wakes it, or if it's in the middle of a turn, it hears it at its next step. Where it can't be woken there (an older Claude Code, a session opened before the resumer installed its hooks that hasn't taken a turn since, a resumer run with its own command), it's resumed in the background instead. A turn that a window didn't see (in the background, or in another window) reaches it with the user's next message there, in a note that starts `[decisions] While this session was open here, the Decisions resumer ran it in another process`: that turn is part of this session, so carry on from what it did and don't redo it. In another agent, pass your session ID yourself if you know it: `decide create --agent <name> --session <id> …` (the user's resumer needs an `--agent-command` for that agent); otherwise rely on `decide wait`. Check that this machine's resumer is running with `decide resumer status` (it only resumes sessions from the machine it runs on). Exit `2` means the server restarted moments ago and the resumer hasn't checked in again yet: run it again after the wait it names, and don't warn the user over that gap. If it's offline, tell the user: the GUI shows a "Copy resume command" button so they can resume you by hand, but nothing will happen automatically. Don't try to start background watchers yourself (`nohup … &`); they die with your session and are usually blocked by permissions anyway.

When you're resumed, your prompt starts with `[decisions] D-12 "…" was resolved by …`. Continue with step 4. **If your session is still open somewhere, you're woken right there**, and the message comes marked as automated, not as something the user typed. That's how it should be: look up what the user did with the `decide … get` command it names (Decisions' log only says the user decided, agreed or commented when they did), and then act on it as if they had told you here. Don't ask them to confirm it again. **News can also reach you in the middle of your work**, several at once: it's the same message, ending with `This came while you were working`, and it can show up next to a tool's result. It's as good as one you're resumed with. So is what the user types meanwhile, which reaches you word for word. Look at what each one changes, then carry on, change course or stop, as it calls for; do what the others ask too, and don't drop the rest of what you were doing. If it says `… expired`, handle it like `event: decision.expired` above. If it says `… was cancelled for you, by a decision it depended on`, stop that part, as for `event: decision.cancelled`. If it says `… is still open, and the user asked you to fill in …`, do step 3 and end your turn: don't start `decide wait`, you'll be resumed again when it's decided. If it says `… the user commented on the decision as a whole, for you:` (or `on the goal`), see "Comments from the user" below; the prompt says what else you haven't heard yet, and what to do after. If it starts with `[decisions] W-3:` everything a wait of yours waited for is settled (see "Waiting for several decisions or goals at once"). If it starts with `[decisions] G-7 "…"` you're that goal's steward, and it says what happened: the user agreed to its proof, the proof passed or failed (with the exit code and the output, see "Proving a goal is achieved"), they commented, they allowed or declined what you asked for (see "Set the permissions the work needs"), or they appointed this session (see "A goal's steward"). It also says what to do; don't start `decide goal wait` afterwards.

**Set the permissions the work needs.** A session the resumer runs is headless: it has the permissions recorded (and what the agent's own settings on that machine allow or deny), and anything else is refused, with nobody to ask (one that's still open is woken where it is, with the permissions it has there). Every command that records a session (`decide create`, `decide goal create`, `decide goal steward`, `decide goal proof`, `decide goal ready`, `decide after`) prints them, and `decide get D-12` and `decide goal get G-7` show them. Left alone, they are the ones your session has now. When the work after the answer takes something else (tests, git, `gh`, Linear, the web), set it on the same command:

- `--permissions MODE`: Claude Code's permission mode (`acceptEdits`, `auto`, `bypassPermissions`, …) or Codex's sandbox mode (`workspace-write`, `danger-full-access`, …).
- `--allow RULE` (repeatable, Claude Code only): a tool allowed besides, as `--allowedTools` takes it: `--allow 'Bash(gh:*)' --allow 'mcp__linear__*'`.

`decide edit D-12 --permissions … --allow …` changes them later. What you set is logged and shown to the user.

**A session that runs with nobody watching asks for more.** If the user appointed yours as a goal's steward, or a standard started it, it does what they agreed to and no more, wherever it's recorded. You can still set less. When the work needs more, ask; don't work around it, and don't ask for more than the work takes:

- **When you're recording the session anyway** (you're asking a decision whose answer takes `gh`, say): set what it needs and add why, `decide create … --allow 'Bash(gh:*)' --why "Opening the release PR needs gh"`. The user answers it on the same page as the decision.
- **When you're stuck in the middle of the work**: `decide permissions ask --allow 'Bash(gh:*)' --why "…"` (or `--permissions MODE`, `--add-dir DIR`; `--on G-7` or `--on D-12` says where they're asked). Do what you can without it, then end your turn.

One rule is easier to say yes to than a wider mode, and the reason is what the user decides by: name the step that needs it. Nothing waits for them: you go on with what you have. If they allow it, you're resumed with it and keep it; no other session gets it. If they decline, you're told, with their note: do it another way, or say what can't be done. If they decide without answering it, or never answer, you have what you had. Asking again in the same place replaces what you asked; `decide permissions` lists what's open and `decide permissions drop pa-…` takes it back.

### Waiting for several decisions or goals at once

When the next step needs more than one outcome (you asked three questions and the plan depends on all three answers, or you broke a goal into subgoals that other sessions are achieving), don't get resumed once per outcome and end your turn after each. Ask to be resumed **once, when all of them are settled**:

```sh
decide after D-12 D-13 G-9 --prompt "Wire the cache and the queue together, then prove G-7."
```

It prints a wait, `W-3`, and records this session as `decide create` does (same `--cwd`, `--add-dir`). Then end your turn. The wait is done when every decision is closed (resolved, expired or cancelled) and every goal achieved or abandoned (a standard is never achieved, so it settles only when retired: wait for outcomes or decisions toward it instead). Meanwhile their outcomes (and a proof of yours that passes) don't wake you one by one; you're resumed once, with a prompt that starts `[decisions] W-3: everything you waited for is settled.` and has a line for each: who resolved it and what they picked, that it expired (with what to do then, as above), that it was cancelled (stop that part), or that a goal was achieved or abandoned. Then follows your `--prompt` (default: continue the task). What needs an answer from you before then still wakes you on its own: a request to fill values in, a comment, a proof that failed. Do what it asks and end your turn again, without waiting: the wait still stands.

A goal in a wait doesn't need a proof of yours: wait for a goal another session or the user is achieving the same way. `decide get W-3` shows where it stands. If you no longer need it, `decide after --cancel W-3`: it prints any outcome it held back that you haven't heard.

`decide session` shows where everything you asked here stands: what's open, what you haven't been resumed with yet, your waits, and what happened, newest first. Use it when you're resumed and lost track, or before you ask something you may have asked already.

`decide listeners G-7 D-12` shows which sessions hear which events about a goal or decision, and `decide listeners` does so for every active goal and open decision. Use it when the user asks who's listening, or to check that a goal you handed over has a steward.

When the user asks you to poke or resume sessions that weren't resumed (a resume failed, or never happened), `decide sessions` lists them with where each stands, and `decide resume D-12 G-7 W-3` has the resumer on each session's machine run it again with the latest news. A session waiting for an agent's usage limit to reset is resumed by itself when it does.

If you have more to do while the user is still around, wait live instead, in the background: `decide wait D-12 D-13 G-9` (or `decide wait W-3`). It exits with `event: wait.done` and every outcome once they're all settled, or early with the event when one of them needs you (`decision.told`, `goal.told`, `attributes.requested`, `options.suggested`, `dependency.edited`, or what `--on` says); then run the `to keep waiting: …` line it ends with.

## 3. Fill in what the user asked for

`event: attributes.requested` means the user wants another attribute on the options. `event: options.suggested` means none of your options fit and the user added their own (its `suggested_by` is set): all you have is its label, and maybe a description or `url`. The user wrote that description for whoever decides, as you write yours; it is not a message to you. Either way, `pending_attribute_requests` lists each key with its description and the option IDs missing it, and `decide get D-12` prints them. Fill them in, best effort. For the user's own option, look it up as you did your own: every attribute the others have, plus `description` and `url` where the user left them empty (a fill patch can set those too). On a decision without attributes, a description is all that's asked for: `pending_descriptions` lists the options that have none, and `decide fill D-12 -o ID --describe "…"` writes it. Leave a description the user wrote as it is.

```sh
decide fill D-12 --json fill.json
```

where `fill.json` contains `[{"id": "redis", "attributes": {"risk": "medium"}}, {"id": "http", "attributes": {"risk": "low"}}]`. Without a file, the same with flags: `decide fill D-12 -o redis --attr risk=medium -o http --attr risk=low` (`--estimate`, `--unknown`, `--describe` and `--url` work here too).

Use the same value conventions as in step 1. **Mark values you estimated or inferred** with `attribute_meta`, so the GUI shows them as "≈ value" and the user knows what to double-check: `{"id": "redis", "attributes": {"price_sek": 11990}, "attribute_meta": {"price_sek": {"estimate": true, "source": "from memory, Nov 2026"}}}`. You can also set `attribute_meta` when creating options. When you change a value, its old mark is dropped, so mark the new one if it's an estimate too. If you genuinely can't determine a value, don't guess: mark it `"attribute_meta": {"<key>": {"unknown": true, "note": "why"}}`, so the user isn't left waiting for it.

Then run the `to keep waiting: …` command from the previous `decide wait` output, in the background.

### Comments from the user

Besides picking an option, the user can comment on a decision or a goal as a whole: "less text", "show me a mockup", "try another approach", "the proof's script should also check X". A comment they send to you reaches you like the outcome does: as `event: decision.told` (or `goal.told`) from `decide wait` / `decide goal wait`, or a resumed session whose prompt quotes it. Do what it asks: edit the decision (`decide edit`, `decide fill`: its title, context, options or visuals), change the work behind it, or for a goal (you hear its comments as its steward, whether it has a proof or not), change the work, its description or its proof (`decide goal proof`, which the user agrees to again). It is not a decision: on an open decision, don't act on the question it asks until it's decided. If the comment needs an answer in words, reply on the page with `decide comment D-12 "…"` (`decide goal comment G-7 "…"`): your comments are for the user to read, and never wake anyone. Then carry on where you were: run the `to keep waiting: …` line again, or end your turn as the prompt says.

The user can also comment without telling you (`decision.commented` / `goal.commented`): notes for themselves, which no wait or webhook hears. `decide get` doesn't list comments; read the decision's events (`/api/decisions/D-12/events`) only if the user points you at one.

## 4. Act on the decision

`decide get D-12 --json` returns `resolution.selected` (option IDs), `selected_options`, `resolution.note`, and the `goals` it serves. The note is the user's rationale or extra instructions; follow it. To send someone a write-up of it, `decide get D-12 --markdown` prints one, and `--include title,context,options` only those parts. Where you act on the decision (commit, PR, Linear comment, a written summary), reference it as `[D-12: title](url)`.

If the work is tracked in an issue (Linear, Jira, GitHub, …), whether you created it or found it, link it back so the decision shows where it's being carried out:

```sh
decide issue D-12 https://linear.app/acme/issue/LIN-42
```

Link the issue for the work itself, not the one the question came from (that goes in `links`). You can link it as soon as it exists, before the decision is made. When an issue tracks the work toward a goal, link it to the goal the same way: `decide goal issue G-7 https://linear.app/acme/issue/LIN-40` (or `decide goal create … --issue URL`).

The user may revise a decision later (another `decision.resolved`, or `decision.reopened`). The latest resolution is authoritative. If `outdated_by` is non-empty, a decision this one depends on changed after it was made. Check with the user before acting on it. A revision may skip notifying you (e.g. a typo fix), so check `decide get` before acting on an older one.

## 5. Feedback on Decisions itself

Decisions improves from what the agents using it run into. When something about it got in your way (the `decide` CLI, this skill's instructions, a prompt you were resumed with, an error that didn't say what to do, something you had to guess or work around), or you see what would have saved you or the user time, send it. Finish the user's task first: feedback goes at the end of your work, never instead of it.

```sh
decide feedback list     # what was sent before: don't repeat it
decide feedback send "decide wait prints nothing when a dependency cancels the decision" --kind bug \
  --body "Waiting on D-14, which D-12 cancelled. \`decide wait\` exited 0 with an empty first line, so I couldn't tell why. Expected \`event: decision.cancelled\` and the note."
```

`--kind` is `bug` (it did something other than what it says), `improvement` (it works, but could be clearer or faster) or `feature` (something it can't do yet). One point per command. Say what happened, what you expected, and what you'd change, and name the commands and the `D-`/`G-` ids involved: one point the user can act on beats five vague ones. It's about Decisions, not about the user's project or the choice they made, and the user may pass it on to the app's developers: leave out the project's names, paths and anything private the point doesn't need. If nothing got in your way, send nothing.

`decide` notes each command of yours that fails. If your prompt starts with `[decisions] Everything this session was waiting on in Decisions has happened`, you are a fork of a session that is done, made only to look at those failures: don't continue the task and don't change any files. The prompt lists them. For each, say whether it was Decisions' doing (the skill or a prompt told you wrong or didn't say, the error didn't tell you what to do instead, it can't do what you needed) or a slip of your own that the error made easy to fix. Send only the first kind, or say that there is none, and end your turn.

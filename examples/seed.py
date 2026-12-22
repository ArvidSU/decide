"""Fill a running server with demo data: python3 examples/seed.py

Goals from a vision down to technical ones, decisions toward them in every state (waiting on you, waiting
on another decision, decided, changed, expired, cancelled), goals with a proof to agree on, being run or to judge, a
standard with a notice, and feedback from agents on Decisions itself, some of it asked for once a session was done.
"""
import json
import os
import socket
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = os.environ.get("DECISIONS_URL", "http://127.0.0.1:8787").rstrip("/")
TOKEN = os.environ.get("DECISIONS_TOKEN", "")
HERE = os.path.dirname(os.path.abspath(__file__))
# The resumer on this machine runs the demo proofs.
MACHINE = os.environ.get("DECISIONS_MACHINE") or socket.gethostname()
AGENT, ME = "claude-code", "me"


def call(method, path, body=None, actor=AGENT):
    headers = {"Content-Type": "application/json", "X-Actor": actor}
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None,
                                 method=method, headers=headers)
    return json.load(urllib.request.urlopen(req))


def goal(title, serves=(), actor=ME, **extra):
    return call("POST", "/api/goals", {"title": title, "serves": list(serves)} | extra, actor)["id"]


def decision(body, actor=AGENT):
    return call("POST", "/api/decisions", {"source": actor} | body, actor)["id"]


def resolve(did, selected, note=""):
    call("POST", f"/api/decisions/{did}/resolve", {"selected": selected, "note": note}, ME)


def visual(path, content, caption=""):
    import base64
    return {"path": path, "caption": caption, "content_base64": base64.b64encode(content.encode()).decode()}


# ---------------------------------------------------------------------------- goals: why decisions are made

vision = goal("Be the tool EU utilities run their field work on", tags=["business"],
              description="Every crew plans, does and reports its work in one place.")
enterprise = goal("Win the first 10 enterprise customers", [vision], tags=["business"])
onboarding = goal("A new customer is live within a day", [enterprise], tags=["product"],
                  description="Self-serve import of their assets and crews, without a call with us.")
fast = goal("Search answers in under 200 ms", [onboarding], AGENT, tags=["tech"],
            description="p95 for `/search`, measured from outside. Today it's 1.8 s.")
upgrades = goal("The fleet upgrades itself after a release", [enterprise], AGENT, tags=["tech"],
                description="No customer runs a version more than a day old, and nobody deploys by hand.")
platform = goal("Run every customer on one shared platform", [enterprise], tags=["tech"])

# ---------------------------------------------------------------------------- decisions toward them

# Decided, then changed: the first choice shows up under Insights as a change of mind and a dead end.
cache = decision({
    "title": "Which caching strategy for /search?",
    "context": "p95 is 1.8 s and the data changes about hourly.\n\n- **Redis** is fastest but is new infrastructure\n"
               "- **HTTP caching** is nearly free, and misses on the first request per region",
    "goals": [fast], "tags": ["performance"],
    "links": [{"title": "LIN-88", "url": "https://linear.app/acme/issue/LIN-88"}],
    "attributes": {"effort_days": {"label": "Effort", "type": "number", "unit": "days", "better": "lower"},
                   "p95_ms": {"label": "Est. p95", "type": "number", "unit": "ms", "better": "lower"},
                   "new_infra": {"label": "New infrastructure", "type": "boolean"}},
    "options": [
        {"id": "redis", "label": "Redis read-through", "attributes": {"effort_days": 2, "p95_ms": 120, "new_infra": True},
         "attribute_meta": {"p95_ms": {"estimate": True, "source": "load test on staging"}}},
        {"id": "http", "label": "HTTP cache headers + CDN", "attributes": {"effort_days": 0.5, "p95_ms": 300, "new_infra": False},
         "attribute_meta": {"p95_ms": {"estimate": True, "source": "CDN docs, not measured"}}},
        {"id": "matview", "label": "Materialized view", "attributes": {"effort_days": 3, "p95_ms": 200, "new_infra": False}},
    ],
})
call("POST", f"/api/decisions/{cache}/exclude", {"option_ids": ["matview"], "reason": "Refresh locks the table"}, ME)
resolve(cache, ["http"], "Cheapest thing first")
call("POST", f"/api/decisions/{cache}/reopen", {"note": "300 ms isn't under 200 ms"}, ME)
resolve(cache, ["redis"], "HTTP caching alone missed the target")
call("PATCH", f"/api/decisions/{cache}", {"issues": ["https://linear.app/acme/issue/LIN-93/redis-read-through"]})

# Only matters because Redis was picked: unlocked by the decision above, and waiting on you.
decision({
    "title": "Which Redis client?",
    "context": "Follows from picking Redis for `/search`.\n\n![Where the client sits](search.svg)",
    "visuals": [visual("search.svg", '<svg xmlns="http://www.w3.org/2000/svg" width="420" height="60" font-family="system-ui" '
                       'font-size="14" text-anchor="middle"><g fill="#eef" stroke="#3b4bd8"><rect x="1" y="10" width="110" '
                       'height="40" rx="8"/><rect x="155" y="10" width="110" height="40" rx="8"/><rect x="309" y="10" width="110" '
                       'height="40" rx="8"/></g><g fill="#222"><text x="56" y="35">/search</text><text x="210" y="35">Client</text>'
                       '<text x="364" y="35">Redis</text></g></svg>', "Where the client sits")],
    "goals": [fast], "tags": ["performance"],
    "depends_on": [{"decision": cache, "when": ["redis"], "note": "Only matters if we run Redis"}],
    "attributes": {"async": {"label": "Async API", "type": "boolean"}, "stars_k": {"label": "GitHub stars", "type": "number", "unit": "k", "better": "higher"}},
    "options": [{"label": "redis-py", "attributes": {"async": True, "stars_k": 13}},
                {"label": "valkey-py", "attributes": {"async": True, "stars_k": 1}}],
    "fallback": {"option": "1", "note": "Swapping later is a day's work"},
})

# Waiting on you, with an attribute you asked for, your own option, and a session to resume when you decide.
sprint = decision({
    "title": "What should we build next sprint?",
    "context": "Backlog triage from LIN-412. Capacity is about 8 engineer-days.\n\n- Effort is in engineer-days\n"
               "- Impact is a 1–5 estimate from support tickets",
    "max_select": None, "goals": [enterprise], "tags": ["planning"],
    "priority": "high", "fallback": {"note": "The team stays on bug fixes until you pick"},
    "links": [{"title": "LIN-412", "url": "https://linear.app/acme/issue/LIN-412"},
              {"title": "#product thread", "url": "https://acme.slack.com/archives/C1/p1"}],
    "attributes": {"effort": {"type": "number", "unit": "days", "better": "lower"},
                   "impact": {"type": "number", "better": "higher"}},
    "options": [
        {"label": "SSO via Okta", "description": "Top enterprise ask", "attributes": {"effort": 5, "impact": 5, "area": "auth"}},
        {"label": "CSV export", "attributes": {"effort": 1, "impact": 3, "area": "reporting"}},
        {"label": "Dark mode", "attributes": {"effort": 3, "impact": 2, "area": "ui"}},
        {"label": "Webhook retries", "attributes": {"effort": 2, "impact": 4, "area": "platform"}},
        {"label": "Audit log export", "attributes": {"effort": 2, "impact": 3, "area": "reporting"}},
        {"label": "Mobile push", "attributes": {"effort": 8, "impact": 3, "area": "ui"}},
    ],
    "resume": {"session_id": "demo-session-1", "agent": AGENT, "machine": MACHINE, "cwd": HERE},
})
call("POST", f"/api/decisions/{sprint}/attribute-requests",
     {"key": "risk", "description": "Delivery risk: low / medium / high"}, ME)
call("POST", f"/api/decisions/{sprint}/options",
     {"label": "Bulk asset import", "description": "What the last two trials asked for", "suggested": True}, ME)

# Waits on the sprint: locked, out of your way, until that's decided.
decision({
    "title": "Which identity providers at launch?",
    "context": "Only comes up if SSO makes the sprint.",
    "max_select": None, "goals": [enterprise], "tags": ["planning"],
    "depends_on": [{"decision": sprint, "when": ["1"], "note": "Only if SSO is picked"}],
    "options": [{"label": "Okta"}, {"label": "Entra ID"}, {"label": "Google Workspace"}],
})

# Decided for a goal that was then abandoned: a dead end.
tenancy = decision({
    "title": "How do we isolate customers on the shared platform?",
    "goals": [platform], "tags": ["architecture"],
    "attributes": {"cost_month": {"label": "Cost", "type": "number", "unit": "€/month", "better": "lower"}},
    "options": [{"label": "Schema per customer", "attributes": {"cost_month": 400, "isolation": "medium"}},
                {"label": "Row-level security", "attributes": {"cost_month": 250, "isolation": "low"}}],
})
resolve(tenancy, ["2"], "Cheapest, and Postgres does the work")
call("PATCH", f"/api/goals/{platform}", {"status": "abandoned", "note": "Two customers require data residency in their own country"}, ME)

# Withdrawn before anybody decided.
pager = decision({
    "title": "Which on-call pager do we buy?", "goals": [enterprise], "tags": ["operations"],
    "options": [{"label": "PagerDuty"}, {"label": "Opsgenie"}],
})
call("POST", f"/api/decisions/{pager}/cancel", {"note": "The hosting contract turned out to include one"}, ME)

# Nobody answered in time: the server's next sweep, within seconds, closes it.
call("PATCH", f"/api/decisions/{decision({'title': 'Squash or merge commits on main?', 'fallback': {'option': '1', 'note': 'As it is today'}, 'tags': ['housekeeping'], 'options': [{'label': 'Squash'}, {'label': 'Merge'}]})}",
     {"due_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), "due_reason": "The repository's merge settings are locked for the release then"})

# Not about work at all, with images: the card view.
img = "https://images.unsplash.com/photo-{}?w=600&q=70".format
decision({
    "title": "Which autumn jacket should I buy?",
    "context": "Found 6 candidates in your size (M). You asked for something that works for **cycling to work**.",
    "attributes": {
        "price": {"type": "number", "unit": "SEK", "better": "lower"},
        "weight_g": {"label": "Weight", "type": "number", "unit": "g", "better": "lower"},
        "waterproof": {"type": "boolean"},
        "color": {"type": "enum"},
    },
    "options": [
        {"label": "Arc'teryx Beta LT", "image": img("1551028719-00167b16eac5"), "url": "https://example.com/1",
         "attributes": {"price": 4800, "weight_g": 395, "waterproof": True, "color": "black", "store": "Addnature"}},
        {"label": "Fjällräven Greenland", "image": img("1591047139829-d91aecb6caea"), "url": "https://example.com/2",
         "attributes": {"price": 2100, "weight_g": 640, "waterproof": False, "color": "green", "store": "Fjällräven"}},
        {"label": "Rains Long Jacket", "image": img("1544923246-77307dd654cb"), "url": "https://example.com/3",
         "attributes": {"price": 1195, "weight_g": 520, "waterproof": True, "color": "black", "store": "Rains"}},
        {"label": "Patagonia Torrentshell", "image": img("1548126032-079a0fb0099d"), "url": "https://example.com/4",
         "attributes": {"price": 1900, "weight_g": 400, "waterproof": True, "color": "navy", "store": "Patagonia"}},
        {"label": "Uniqlo Blocktech Parka", "image": img("1539533018447-63fcce2678e3"), "url": "https://example.com/5",
         "attributes": {"price": 799, "weight_g": 450, "waterproof": True, "color": "navy", "store": "Uniqlo"},
         "attribute_meta": {"price": {"estimate": True, "source": "last season's price"}}},
        {"label": "Barbour Bedale", "image": img("1520975954732-35dd22299614"), "url": "https://example.com/6",
         "attributes": {"price": 4200, "weight_g": 1300, "waterproof": False, "color": "olive", "store": "NK"}},
    ],
}, "shopping-agent")

# ---------------------------------------------------------------------------- proofs: showing a goal is achieved


def proof(gid, success, command, script):
    with open(os.path.join(HERE, script)) as fh:
        body = {"success": success, "command": command, "machine": MACHINE, "cwd": HERE, "timeout": 120,
                "scripts": [{"path": script, "content": fh.read()}]}
    return call("PUT", f"/api/goals/{gid}/proof", body)["proof"]["hash"]


# Agreed on and flagged ready: it runs by itself, once `decide resumer run` runs on this machine.
agreed = proof(fast, "20 requests from outside answer with a **p95 under 200 ms**.",
               f"python3 prove_latency.py {BASE}/api/health", "prove_latency.py")
call("POST", f"/api/goals/{fast}/proof/agree", {"hash": agreed}, ME)
call("POST", f"/api/goals/{fast}/proof/ready", {"note": "Redis read-through is live"})

# Proposed, for you to read and agree on.
proof(upgrades, "A fresh instance runs the new version **within 10 minutes** of the release images being available.",
      "python3 prove_upgrade.py", "prove_upgrade.py")

# Judged by looking: a mockup agreed on, and the agent's screenshot of the result waiting for your verdict.
def page(title, body):
    return ("<!doctype html><html><head><style>body{font:15px system-ui;margin:0;color:#222}header{background:#3b4bd8;"
            "color:#fff;padding:14px 24px;font-weight:600}nav{display:flex;gap:4px;padding:0 24px;border-bottom:1px solid #ddd}"
            "nav b,nav span{padding:12px 14px}nav b{border-bottom:2px solid #3b4bd8}main{padding:24px;max-width:560px}"
            "label{display:block;margin:14px 0 4px;color:#555;font-size:13px}input{width:100%;padding:8px;border:1px solid #ccc;"
            "border-radius:6px}button{margin-top:20px;background:#3b4bd8;color:#fff;border:0;padding:9px 16px;border-radius:6px}"
            f"</style></head><body><header>{title}</header>{body}</body></html>")


tabs = "<nav><b>Profile</b><span>Crews</span><span>Notifications</span><span>Billing</span></nav>"
form = "<label>Company name</label><input value='Nordvatten AB'><label>Region</label><input value='Uppsala'>"
settings = goal("Admins find every setting in one place", [onboarding], AGENT, tags=["product"],
                description="Settings are spread over four menus today; new admins file tickets to find them.")
mock = call("PUT", f"/api/goals/{settings}/proof", {
    "success": "Settings is **one page with tabs** (Profile, Crews, Notifications, Billing), each saving on its own.",
    "machine": MACHINE, "judged": True, "visuals": [
        visual("mockups/settings.html", page("Settings", tabs + f"<main>{form}<button>Save profile</button></main>"),
               "Settings, Profile tab"),
        visual("mockups/flow.svg", '<svg xmlns="http://www.w3.org/2000/svg" width="520" height="120" font-family="system-ui" '
               'font-size="14"><g fill="#eef" stroke="#3b4bd8"><rect x="10" y="40" width="120" height="40" rx="8"/>'
               '<rect x="200" y="40" width="120" height="40" rx="8"/><rect x="390" y="40" width="120" height="40" rx="8"/></g>'
               '<g fill="#222" text-anchor="middle"><text x="70" y="65">Avatar menu</text><text x="260" y="65">Settings</text>'
               '<text x="450" y="65">Tab</text></g><path d="M130 60h70M320 60h70" stroke="#3b4bd8" stroke-width="2"/></svg>',
               "Two clicks to any setting")]})["proof"]
call("POST", f"/api/goals/{settings}/proof/agree", {"hash": mock["hash"]}, ME)
call("POST", f"/api/goals/{settings}/proof/ready", {"note": "Built on staging", "visuals": [
    visual("shots/settings.html", page("Settings", tabs + f"<main>{form}</main>"), "Staging, Profile tab")]})

# A comment on a decision as a whole, sent to the agent, and its answer on the page.
call("POST", f"/api/decisions/{tenancy}/comments", {"text": "Less text, please: can you show this as a table?"}, ME)
call("POST", f"/api/decisions/{tenancy}/comments", {"text": "The options table compares cost and isolation "
                                                             "side by side.", "quiet": True}, AGENT)

# ---------------------------------------------------------------------------- standards: goals kept, not achieved

# Its check is agreed on and found a notice. It starts no sessions, so a resumer on this machine only checks it.
current = goal("Customers are never more than 2 weeks behind main", [upgrades], AGENT, kind="standard", tags=["tech"])
with open(os.path.join(HERE, "check_release_age.py")) as fh:
    check = call("PUT", f"/api/goals/{current}/proof", {
        "success": "The latest release is **less than 14 days** old.", "command": "python3 check_release_age.py",
        "machine": MACHINE, "cwd": HERE, "every": 86400,
        "scripts": [{"path": "check_release_age.py", "content": fh.read()}]})["proof"]["hash"]
call("POST", f"/api/goals/{current}/proof/agree", {"hash": check}, ME)
call("POST", f"/api/goals/{current}/standard/condition", {
    "hash": check, "condition": "notice", "checks": 0, "exit_code": 3,
    "output_tail": "the latest release is 10 days old (a breach at 14)\n"}, "resumer")

# ---------------------------------------------------------------------------- feedback: what agents say about Decisions


def seed_feedback(cache, sprint, tenancy):
    """Feedback in every status, from sessions that were asked once they were done and from ones that weren't."""
    def session(sid, agent=AGENT):
        return {"session_id": sid, "agent": agent, "machine": MACHINE, "cwd": HERE}

    def feedback(kind, title, body, actor=AGENT, sid=None, status=None, note=""):
        fid = call("POST", "/api/feedback", {"kind": kind, "title": title, "body": body}
                   | ({"session": session(sid, actor)} if sid else {}), actor)["id"]
        if status:
            call("PATCH", f"/api/feedback/{fid}", {"status": status, "note": note}, ME)

    def asked(sid, about, bumps, agent=AGENT):
        """A session whose `decide` commands failed (`bumps`: command, error) was asked about them."""
        for status in ("started", "finished"):
            call("POST", "/api/feedback/asks", {
                "status": status, "session_id": sid, "agent": agent, "machine": MACHINE, "about": about,
                "bumps": [{"ts": "2026-11-10T09:00:00Z", "command": c, "error": e} for c, e in bumps]}, "resumer")

    # A session that was asked once its decision was settled, and had two things to say.
    asked("demo-session-2", [cache], [
        (f"decide wait {cache} --on decision.resolved --json --follow", "usage error: unrecognized arguments: --follow"),
        (f"decide get {cache} --reasons", "usage error: unrecognized arguments: --reasons")])
    feedback("bug", "decide wait says nothing when the decision is reopened",
             f"I was waiting on {cache} with `decide wait --on decision.resolved,decision.cancelled,decision.expired`. "
             f"It was decided, I started on HTTP caching, and then it was **reopened and decided again** while I "
             f"worked. Nothing told me until I ran `decide get`.\n\n"
             f"- Expected: the `to keep waiting:` line to include `decision.reopened`, or the skill to say so\n"
             f"- Workaround: I check `decide get {cache} --json` before every commit", sid="demo-session-2")
    feedback("improvement", "Put the reasons for ruled-out options in the resume prompt",
             f"The prompt I was resumed with for {cache} named the pick and the note. Why *Materialized view* was "
             f"ruled out (\"Refresh locks the table\") was only in `decide get --json`, under the option's "
             f"`exclude_reason`. One line per ruled-out option in the prompt would have saved the lookup.",
             sid="demo-session-2")
    # One that was asked and put it down to a slip of its own.
    asked("demo-session-3", [tenancy], [
        ("decide create --json tenancy.json -q", "error: 400 'title' is required and must be a non-empty string")])
    # Sent unprompted, while the session was still waiting.
    feedback("feature", "Let me mark one option as my recommendation",
             f"For {sprint} I had a clear favourite and could only say so in `context`, where it's easy to miss. An "
             f"option-level `recommended: true` with a reason, shown as a badge, would make it one click to agree.",
             sid="demo-session-1")
    feedback("improvement", "decide fill should take one object, not only a list",
             "`decide fill D-3 --json fill.json` with `{\"id\": \"1\", \"attributes\": {…}}` fails with "
             "`expected a list of option patches, each with an 'id'`. Wrapping it in `[…]` works. Accept both.",
             actor="codex", status="done", note="`decide fill` wraps a single object in a list.")
    feedback("bug", "The resume prompt for an expired decision doesn't say what it was about",
             "Resumed after an expiry, the prompt gave the id, the title and the deadline, and told me to carry on "
             "with my own judgement. The options I'd proposed weren't in it, so I had to `decide get` to recall what "
             "the choice even was. List the option labels in that prompt.",
             actor="codex", status="reported")
    feedback("feature", "Decide for the user when a decision expires",
             "When a decision expires I have to guess anyway. Let me name a default option that's picked at the "
             "deadline, so the log shows a resolution instead of an expiry.",
             actor="codex", status="dismissed",
             note="Expiry means it wasn't important enough to answer: an agent's guess shouldn't be logged as the "
                  "user's choice.")


seed_feedback(cache, sprint, tenancy)

print(f"seeded: {BASE}/map and {BASE}/feedback")

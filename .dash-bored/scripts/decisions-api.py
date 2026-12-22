"""Dashboard sources for the Decisions server.

Usage: python3 .dash-bored/scripts/decisions-api.py <view>

Views: server, resumer, chain, deliveries (status JSON); open, recent,
delivery-list, goals, sessions, feedback (list JSON); activity (chart JSON).

Reads the server from DECISIONS_URL (default http://127.0.0.1:8787) and sends
DECISIONS_TOKEN as a bearer token when set. Read-only; stdlib only and
compatible with the macOS system python3.
"""
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = os.environ.get("DECISIONS_URL", "http://127.0.0.1:8787").rstrip("/")
TOKEN = os.environ.get("DECISIONS_TOKEN", "")


def get(path, timeout=4):
    req = urllib.request.Request(BASE + "/api" + path, headers={"X-Actor": "dash-bored"})
    if TOKEN:
        req.add_header("Authorization", "Bearer " + TOKEN)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def parse_ts(value):
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def ago(value):
    ts = parse_ts(value)
    if not ts:
        return "never"
    secs = int((datetime.now(timezone.utc) - ts).total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return "%d%s ago" % (secs // size, unit)
    return "just now"


def out(value):
    print(json.dumps(value))


def server():
    try:
        get("/health", timeout=3)
        cfg = get("/config", timeout=3)
    except Exception as exc:  # unreachable is a state to show, not a crash
        out({"state": "error", "detail": "Not reachable at %s (%s). Start it from Develop → Serve." % (BASE, reason(exc))})
        return
    ds = get("/decisions?status=open")["decisions"]
    waiting = sum(1 for d in ds if d.get("waiting_on"))
    auth = "token required" if cfg.get("auth") else "no token"
    out({"state": "healthy",
         "detail": "Up at %s · v%s · %s · %d open%s" % (BASE, cfg.get("version", "?"), auth, len(ds) - waiting,
                                                        " (+%d waiting on others)" % waiting if waiting else "")})


def resumer():
    r = get("/resumer")
    everyone = r.get("resumers") or ([r] if r.get("last_seen") else [])
    if not everyone and r.get("server_uptime", 999) < 90:
        out({"state": "unknown", "detail": "The server restarted %ss ago; resumers haven't checked in again yet." % r["server_uptime"]})
        return
    if not everyone:
        out({"state": "warning", "detail": "No resumer has checked in since the server started. Resolved decisions won't resume sessions automatically."})
        return
    online = [x for x in everyone if x.get("online")]
    parts = ["%s %s (seen %s)" % (x.get("machine") or x.get("name"), "online" if x.get("online") else "offline",
                                   ago(x.get("last_seen"))) for x in everyone]
    out({"state": "healthy" if online else "error",
         "detail": "; ".join(parts),
         "segments": [seg for seg in ({"label": "online", "value": len(online), "state": "healthy"},
                                      {"label": "offline", "value": len(everyone) - len(online), "state": "error"})
                      if seg["value"]]})


def chain():
    v = get("/events/verify", timeout=8)
    if v.get("ok"):
        chains = v.get("chains", {})
        out({"state": "healthy", "detail": "%d events in %d hash chain%s (%s), all intact" % (
            v.get("events", 0), len(chains), "" if len(chains) == 1 else "s", ", ".join(chains) or "none yet")})
    else:
        out({"state": "error", "detail": "Chain broken: %s" % json.dumps({k: x for k, x in v.items() if k != "ok"})[:300]})


def deliveries():
    ds = get("/deliveries")["deliveries"]
    counts = {}
    for d in ds:
        counts[d["status"]] = counts.get(d["status"], 0) + 1
    failed, pending = counts.get("failed", 0), counts.get("pending", 0)
    # A delivery that doesn't require an ack is done once it's `delivered`.
    waiting = sum(1 for d in ds if d["status"] == "delivered" and d["require_ack"])
    if failed:
        state, detail = "error", "%d failed delivery(ies): redeliver from the list below or the GUI." % failed
    elif pending or waiting:
        state, detail = "warning", "%d retrying, %d delivered but awaiting ack." % (pending, waiting)
    else:
        state, detail = "healthy", "All %d deliveries done." % len(ds) if ds else "No webhook deliveries yet."
    seg_states = {"acked": "healthy", "delivered": "warning" if waiting else "healthy", "pending": "warning", "failed": "error"}
    segments = [{"label": k, "value": counts[k], "state": seg_states.get(k, "unknown")}
                for k in ("acked", "delivered", "pending", "failed") if counts.get(k)]
    res = {"state": state, "detail": detail}
    if segments:
        res["segments"] = segments
    out(res)


def option_summary(d):
    bits = ["%d options" % d.get("option_count", 0)]
    if d.get("excluded_count"):
        bits.append("%d ruled out" % d["excluded_count"])
    return bits


def decisions(status):
    return get("/decisions?limit=500&status=" + status)["decisions"]  # as many as the GUI lists


PROOF_WAITING = {"agree": "proof to agree on", "rerun": "proof never reported back", "judge": "waiting for your verdict",
                 "pause": "pause to agree to", "permissions": "asks to be allowed more"}


def goal_waiting(g):
    """What a goal waits on you for, as a decision does: the GUI's proofWaiting."""
    p, st = g.get("proof"), g.get("standard") or {}
    if g["status"] != "active":
        return ""
    more = "permissions" if g.get("permission_asks") else ""
    if not p:
        return "pause" if st.get("paused") and st.get("pause_asked") else more
    if p.get("awaiting_verdict"):
        return "judge"
    if not p["agreed"]:
        return more if p["wrong_proof"] else "agree"
    if p["ready"] and not p["busy"] and not p["proved"]:
        return "rerun"
    return "pause" if st.get("pause_asked") else more


def open_list():
    # Goals that wait on you lead, as in the GUI's sidebar.
    items = [{"id": g["id"], "title": "%s · %s" % (g["id"], g["title"]), "detail": PROOF_WAITING[goal_waiting(g)],
              "state": "pending", "tags": g.get("tags") or [], "url": g["url"], "decision": g["id"],
              "prompt": ("Goal %s (\"%s\") in the Decisions app at %s is waiting on the user: %s. Read it with "
                         "`decide goal get %s` and summarize what they'd be answering. Don't agree to or judge "
                         "anything." % (g["id"], g["title"], g["url"], PROOF_WAITING[goal_waiting(g)], g["id"]))}
             for g in get("/goals?status=active")["goals"] if goal_waiting(g)]
    ds = decisions("open")
    for d in sorted(ds, key=lambda d: d["priority"] != "high"):  # what matters most first, then the newest
        bits = ["high priority"] * (d["priority"] == "high") + option_summary(d)
        pending = d.get("pending_attribute_requests") or {}
        if pending:
            bits.append("waiting on requester for: " + ", ".join(sorted(pending)))
        if d.get("waiting_on"):
            bits.append("locked until %s is decided" % ", ".join(d["waiting_on"]))
        if d.get("goals"):
            bits.append("toward " + ", ".join(d["goals"]))
        bits += ["from " + (d.get("source") or "unknown"), "opened " + ago(d.get("created_at"))]
        if d.get("due_at") and not d.get("waiting_on"):
            bits.append("expires " + d["due_at"][:16].replace("T", " ") + " UTC"
                        + (" (%s)" % d["due_reason"] if d["due_reason"] else ""))
        items.append({
            "id": d["id"],
            "title": "%s · %s" % (d["id"], d["title"]),
            "detail": " · ".join(bits),
            "state": "warning" if pending else "unknown" if d.get("waiting_on") else "pending",
            "tags": d.get("tags") or [],
            "url": d["url"],
            "decision": d["id"],
            "prompt": ("Decision %s (\"%s\") is still open in the Decisions app at %s. Fetch it with `decide get %s`, "
                       "summarize the options and trade-offs, fill in any requested attributes you can source, "
                       "and recommend a choice. Do not resolve it." % (d["id"], d["title"], d["url"], d["id"])),
        })
    out(items)


def recent_list():
    ds = [d for status in ("resolved", "cancelled", "expired") for d in decisions(status)]
    ds.sort(key=lambda d: d.get("updated_at") or "", reverse=True)
    items = []
    for d in ds[:20]:
        rs = d.get("resume_state") or {}
        res = d.get("resolution") or {}
        if d["status"] in ("cancelled", "expired"):
            closed = d.get("closed") or {}
            state, what = "closed", d["status"] + (
                " (nobody decided in time)" if d["status"] == "expired" else
                f" by {closed['by']}" + (f": {closed['note']}" if closed.get("note") else "") if closed else "")
        else:
            picked = res.get("selected") or []
            if picked:  # the list has only ids; the decision itself says what they're called
                labels = {o["id"]: o["label"] for o in get("/decisions/" + d["id"])["options"]}
                picked = [labels.get(i, i) for i in picked]
            picked = ", ".join(picked) or "nothing"
            what = "picked " + picked
            # held: a wait (W-3) tells the agent this along with the rest, once all it waits for is settled.
            state = {"finished": "success", "failed": "failed", "started": "running", "queued": "pending", "held": "pending",
                     "pending": "pending", "waiting": "warning", "manual": "success"}.get(rs.get("status"), "done")
        bits = [what, ago(d.get("resolved_at") or d.get("updated_at"))]
        if res.get("note"):
            bits.append("“%s”" % res["note"][:80])
        if rs.get("status") == "held":
            w = rs["wait"]
            bits.append("agent resume: held for %s (%d of %d settled)" % (w["id"], len(w["settled"]), len(w["subjects"])))
        elif rs.get("status"):
            bits.append("agent resume: " + rs["status"])
        if d.get("issues"):
            bits.append("acted on in " + ", ".join(i["key"] for i in d["issues"]))
        if d.get("outdated_by"):
            bits.append("outdated: %s changed since" % ", ".join(d["outdated_by"]))
            state = "warning"
        items.append({"id": d["id"], "title": "%s · %s" % (d["id"], d["title"]), "detail": " · ".join(bits),
                      "state": state, "tags": d.get("tags") or [], "url": d["url"], "decision": d["id"]})
    out(items)


def delivery_list():
    items = []
    for d in get("/deliveries")["deliveries"][:30]:
        st = d["status"]
        bits = [st, "attempt %s" % d.get("total_attempts", d.get("attempts", 0))]
        if d.get("last_status"):
            bits.append("HTTP %s" % d["last_status"])
        if d.get("last_error"):
            bits.append(str(d["last_error"])[:80])
        if d.get("acked_by"):
            bits.append("acked by %s" % d["acked_by"])
        bits.append(ago(d.get("created_at")))
        state = {"acked": "success", "delivered": "pending" if d["require_ack"] else "success",
                 "pending": "warning", "failed": "failed"}.get(st, st)
        # A delivery about a goal (or the server) has no decision.
        items.append({"id": d["id"], "title": " · ".join(filter(None, (d.get("decision_id"), d.get("event_type")))),
                      "detail": " · ".join(bits),
                      "state": state,
                      "tags": [st], "delivery": d["id"], "decision": d.get("decision_id") or ""})
    out(items)


def goals_list():
    items = []
    for g in get("/goals?status=all")["goals"]:
        n = g["decisions"]
        bits = ["%d decision%s" % (n["total"], "" if n["total"] == 1 else "s")]
        if n["open"]:
            bits.append("%d open" % n["open"])
        if g["serves"]:
            bits.append("serves " + ", ".join(g["serves"]))
        if g["status"] != "active":
            bits.append("%s %s" % (g["status"], ago(g.get("closed_at"))))
        st = g.get("standard")
        if st and g["status"] == "active":
            if st.get("paused"):
                bits.append("standard paused until %s, not checked (%s before)" % (st["paused"]["until"][:16], st["condition"]))
            else:
                bits.append("standard %s%s" % (st["condition"], " (check overdue)" if st.get("overdue") else ""))
            if st.get("pause_asked"):
                bits.append("a pause is asked for")
            if st["start"]["status"] in ("due", "started", "ended", "busy", "failed"):
                bits.append("session " + st["start"]["status"])
        if g.get("proof") and not st:
            p = g["proof"]
            # `run` can be of an earlier version of the proof: only `proved` says it passed as it is now.
            bits.append("proof " + ("waiting for your verdict" if p.get("awaiting_verdict")
                                    else "passed" if p["proved"] else "has to change" if p["wrong_proof"]
                                    else "to agree on" if not p["agreed"] else "running" if p["busy"]
                                    else "ready" if p["ready"] else "failed" if p["run"] == "failed" else "agreed"))
        if g["status"] == "active" and not g["steward"]:
            bits.append("no steward")
        elif g["steward"] and g["steward"]["status"] != "armed":
            bits.append("steward: " + g["steward"]["status"])
        if g.get("issues"):
            bits.append("worked on in " + ", ".join(i["key"] for i in g["issues"]))
        if g.get("status_note"):
            bits.append("“%s”" % g["status_note"][:80])
        items.append({"id": g["id"], "title": "%s · %s" % (g["id"], g["title"]), "detail": " · ".join(bits),
                      "state": {"holding": "success", "notice": "warning", "breached": "failed"}.get(
                          "paused" if st.get("paused") else st["condition"], "unknown")
                      if st and g["status"] == "active" else {
                          "active": "pending" if n["open"] else "unknown", "achieved": "success",
                          "abandoned": "closed", "retired": "closed"}[g["status"]],
                      "tags": [g["status"]] + (g.get("tags") or []), "url": g["url"]})
    # Active first, so what's being worked toward leads.
    items.sort(key=lambda x: x["tags"][0] != "active")
    out(items)


def feedback_list():
    res = get("/feedback?status=all")
    asked = {a["session_id"] for a in res["asks"]}
    items = []
    for f in res["feedback"]:
        s = f.get("session") or {}
        bits = [f["kind"], "from " + ("%s on %s" % (s["agent"], s["machine"]) if s else f["actor"]), ago(f["created_at"])]
        if s.get("session_id") in asked:
            bits.append("asked for")
        if f["status"] != "open":
            bits.append("%s %s" % (f["status"], ago(f["updated_at"])))
        if f.get("status_note"):
            bits.append("“%s”" % f["status_note"][:80])
        items.append({"id": f["id"], "title": "%s · %s" % (f["id"], f["title"]), "detail": " · ".join(bits),
                      "state": {"open": "pending", "reported": "running", "done": "success", "dismissed": "closed"}[f["status"]],
                      "tags": [f["status"], f["kind"]], "url": f["url"],
                      "prompt": ("Feedback %s on the Decisions app (\"%s\", a %s) is open. Read it with `decide feedback "
                                 "get %s`, find what it's about in this repo, and fix it or say why not. If you fix it, add "
                                 "a line for %s to decisions/fixed.txt in the same commit: the server marks it done "
                                 "when it runs that commit. If not, `decide feedback set %s --status dismissed --note "
                                 "\"why\"`." % (f["id"], f["title"], f["kind"], f["id"], f["uid"], f["id"]))})
    # Open first, so what's left to look at leads.
    items.sort(key=lambda x: x["tags"][0] != "open")
    out(items)


def sessions_list():
    names = {"working": "working", "to_wake": "to be resumed", "failed": "resume failed", "asks_you": "waiting on you",
             "waiting": "waiting", "open": "working toward a goal", "idle": "idle"}
    states = {"working": "running", "to_wake": "pending", "failed": "error", "asks_you": "pending", "waiting": "pending",
              "open": "running", "idle": "closed"}
    items = []
    for s in get("/sessions")["sessions"]:
        r = s["session"]
        bits = [names[s["state"]], "last activity " + ago(s["last_at"]), "resumed %d×" % s["resumes"]]
        if s["now"]:
            bits.append("now: " + " ".join(x["id"] for x in s["now"]))
        items.append({"id": s["session_id"], "title": "%s on %s · %s" % (r.get("agent", "agent"), r.get("machine", "?"),
                                                                        s["session_id"][:8]),
                      "detail": " · ".join(bits), "state": states[s["state"]], "tags": [names[s["state"]]],
                      "url": s["url"]})
    out(items)


def activity():
    days = 14
    today = datetime.now(timezone.utc).date()
    labels = [(today - timedelta(days=i)) for i in range(days - 1, -1, -1)]
    created = dict.fromkeys(labels, 0)
    resolved = dict.fromkeys(labels, 0)
    ds = []
    for status in ("open", "resolved", "cancelled", "expired"):
        ds += decisions(status)
    for d in ds:
        c, r = parse_ts(d.get("created_at")), parse_ts(d.get("resolved_at"))
        if c and c.date() in created:
            created[c.date()] += 1
        if r and r.date() in resolved:
            resolved[r.date()] += 1
    out({"labels": [x.strftime("%b %d") for x in labels],
         "series": [{"label": "Created", "values": [created[x] for x in labels]},
                    {"label": "Resolved", "values": [resolved[x] for x in labels]}]})


def reason(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return "HTTP %d" % exc.code
    if isinstance(exc, urllib.error.URLError):
        return str(exc.reason)
    return exc.__class__.__name__


VIEWS = {"server": server, "resumer": resumer, "chain": chain, "deliveries": deliveries,
         "open": open_list, "recent": recent_list, "delivery-list": delivery_list, "goals": goals_list,
         "sessions": sessions_list, "feedback": feedback_list, "activity": activity}

if __name__ == "__main__":
    view = sys.argv[1] if len(sys.argv) > 1 else ""
    if view not in VIEWS:
        sys.exit("usage: decisions-api.py {%s}" % "|".join(VIEWS))
    try:
        VIEWS[view]()
    except urllib.error.HTTPError as exc:
        hint = " (set DECISIONS_TOKEN in .dash-bored/.env)" if exc.code == 401 else ""
        sys.exit("Decisions API %s: HTTP %d%s" % (BASE, exc.code, hint))
    except (urllib.error.URLError, OSError) as exc:
        sys.exit("Decisions server not reachable at %s: %s" % (BASE, reason(exc)))

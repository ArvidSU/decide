import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock
from datetime import datetime, timedelta, timezone
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
# Don't let a real `decide connect` on this machine leak into tests.
os.environ["DECISIONS_CLIENT_CONFIG"] = os.path.join(tempfile.gettempdir(), "decisions-test-no-client.toml")
os.environ.pop("DECISIONS_TOKEN", None)
# Nor let `decide` commands that fail in tests be noted as this machine's sessions' (see cli._record_bump).
os.environ["DECISIONS_STATE_DIR"] = tempfile.mkdtemp()
# Nor the transcripts of this machine's agent sessions, which `decide` reads a session's permissions from.
os.environ["CLAUDE_CONFIG_DIR"] = tempfile.mkdtemp()
os.environ["CODEX_HOME"] = tempfile.mkdtemp()

from decisions import cli  # noqa: E402
from decisions.config import Config  # noqa: E402
from decisions.server import make_server  # noqa: E402
from decisions.webhooks import verify  # noqa: E402


class Receiver:
    """A webhook endpoint that records requests and can be told to fail the first N."""

    def __init__(self, fail_first=0):
        self.received = []
        self.fail_first = fail_first
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.received.append((dict(self.headers), body))
                code = 500 if len(outer.received) <= outer.fail_first else 200
                self.send_response(code)
                self.end_headers()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/"

    def wait_for(self, n, timeout=10):
        deadline = time.time() + timeout
        while len(self.received) < n and time.time() < deadline:
            time.sleep(0.05)
        return len(self.received) >= n


class DecisionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = Config(port=0, db=os.path.join(self.tmp, "t.db"),
                          webhook_backoff_base=0.1, webhook_backoff_max=0.5, webhook_refire_interval=0.3)
        self.httpd, self.store, self.dispatcher = make_server(self.cfg)
        self.cfg.port = self.httpd.server_port
        self.dispatcher.poll_interval = 0.05
        self.dispatcher.start()
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.cfg.port}"

    def tearDown(self):
        self.dispatcher.stop()
        self.httpd.shutdown()
        self.httpd.server_close()

    def call(self, method, path, body=None, actor="agent", expect=None, session=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", "X-Actor": actor,
                                              **({"X-Session": session} if session else {})})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                status, text = r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            status, text = e.code, e.read().decode()
        if expect is not None:
            self.assertEqual(status, expect, text)
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text

    def create(self, **extra):
        body = {
            "title": "Which jacket?",
            "context": "For **autumn**.",
            "attributes": {"price": {"type": "number", "unit": "SEK", "better": "lower"}},
            "options": [
                {"label": "Wool coat", "attributes": {"price": 2400, "color": "navy"}},
                {"label": "Rain shell", "attributes": {"price": 900, "color": "green"}},
                {"id": "sku-3", "label": "Parka", "attributes": {"price": 3100}},
            ],
        } | extra
        return self.call("POST", "/api/decisions", body, expect=201)

    # ---------------------------------------------------------------- core

    def test_browser_origins(self):
        def request(method, origin=None, fetch_site=None):
            headers = {"Content-Type": "application/json"}
            if origin is not None:
                headers["Origin"] = origin
            if fetch_site:
                headers["Sec-Fetch-Site"] = fetch_site
            req = urllib.request.Request(
                self.base + "/api/decisions", method=method, headers=headers,
                data=b'{"title":"Browser test"}' if method == "POST" else None)
            try:
                response = urllib.request.urlopen(req, timeout=5)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                response.read()
                self.assertIsNone(response.headers.get("Access-Control-Allow-Origin"))
                return response.status

        for origin in ("https://unrelated.example", "null", self.base + ".evil.example",
                       "http://[invalid", self.base + "/path", "http://localhost:1"):
            for method in ("GET", "POST", "OPTIONS"):
                with self.subTest(origin=origin, method=method):
                    self.assertEqual(request(method, origin), 403)
        self.assertEqual(self.call("GET", "/api/decisions"), {"decisions": []})
        self.assertEqual(request("POST", fetch_site="cross-site"), 403)
        self.assertEqual(request("POST", self.base, "same-origin"), 201)
        self.assertEqual(request("OPTIONS", self.base), 204)
        self.assertEqual(request("POST"), 201)  # CLI/agent clients

        self.cfg.base_url = "https://decisions.example"
        self.assertEqual(request("POST", "https://decisions.example:443"), 201)
        self.assertEqual(request("POST", self.base), 403)
        self.assertEqual(request("POST", "http://decisions.example"), 403)
        self.cfg.token = "test-admin-token"
        self.assertEqual(request("GET", "https://unrelated.example"), 403)
        self.assertEqual(request("GET", "https://decisions.example"), 401)

    def test_create_get_and_ids(self):
        d = self.create(links=["https://linear.app/x/issue/ABC-1"], metadata={"session_id": "s1"})
        self.assertEqual(d["id"], "D-1")
        self.assertEqual([o["id"] for o in d["options"]], ["1", "2", "sku-3"])
        self.assertEqual(d["max_select"], 1)
        self.assertEqual(self.call("GET", "/api/decisions/d1")["id"], "D-1")
        self.assertEqual(self.call("GET", "/api/decisions/1")["title"], "Which jacket?")
        self.assertEqual(self.create()["id"], "D-2")
        md = self.call("GET", "/api/decisions/D-1/markdown")
        self.assertIn("[D-1]", md)
        self.assertIn("Rain shell", md)

    def test_markdown_includes_only_the_chosen_fields(self):
        d = self.create(source="agent-7", links=["https://linear.app/x/issue/ABC-1"], options=[
            {"label": "Wool coat", "description": "Warm,\nbut heavy.", "attributes": {"price": 2400}},
            {"label": "Rain shell", "attributes": {"price": 900}}])
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["1"], "note": "Warmest"}, actor="arvid")
        path = f"/api/decisions/{d['id']}/markdown"
        full = self.call("GET", path)
        for part in ("### [D-1](", "**Status:** resolved", "For **autumn**.", "**Decided:** **Wool coat**",
                     "| ✅ | Wool coat | 2400 |", "- **Wool coat**: Warm, but heavy.", "**Links:**"):
            self.assertIn(part, full)
        self.assertEqual(self.call("GET", path + "?include=title,context,options"), "\n".join([
            "# Which jacket?", "", "For **autumn**.", "",
            "|  | Option | price |", "|---|---|---|", "|  | Wool coat | 2400 |", "|  | Rain shell | 900 |", ""]))
        # Written in the summary's order, whatever order they were asked for in.
        self.assertEqual(self.call("GET", path + "?include=descriptions,%20ref"),
                         f"### [D-1]({d['url']})\n\n- **Wool coat**: Warm, but heavy.\n")
        self.assertIn("unknown field colour", self.call("GET", path + "?include=title,colour", expect=400)["error"])
        from decisions.markdown import FIELDS
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            self.assertEqual(tuple(re.findall(r'^  \["(\w+)", ', f.read(), re.M)), FIELDS)

    def test_markdown_says_why_a_decision_was_cancelled_and_names_the_visuals_it_places(self):
        context = "![](a.svg)\n\nThen ![The flow](a.svg), not ![x](https://example.com/x.png) or `![y](a.svg)`.\n```\n![z](a.svg)\n```"
        d = self.create(context=context, visuals=[self.visual("a.svg", b"<svg/>", "Layout A")])
        self.call("POST", f"/api/decisions/{d['id']}/cancel", {"note": "We kept the old one"}, actor="arvid")
        path = f"/api/decisions/{d['id']}/markdown"
        self.assertEqual(self.call("GET", path + "?include=context"),
                         "_(visual: Layout A)_\n\nThen _(visual: The flow)_, not ![x](https://example.com/x.png) or "
                         "`![y](a.svg)`.\n```\n![z](a.svg)\n```\n")
        out = self.call("GET", path + "?include=outcome")
        self.assertRegex(out, r"^\*\*Cancelled:\*\* by arvid at [\d-]+ [\d:]+ UTC\n\n> We kept the old one\n$")

    def test_the_demo_seed_runs(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("DECISIONS_")}
        res = subprocess.run([sys.executable, os.path.join(ROOT, "examples/seed.py")], capture_output=True, text=True,
                             env=env | {"DECISIONS_URL": self.base, "DECISIONS_MACHINE": "demo"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.store.expire_due()
        statuses = {d["status"] for d in self.call("GET", "/api/decisions?status=all")["decisions"]}
        self.assertEqual(statuses, {"open", "resolved", "expired", "cancelled"})

    def test_idempotency_key(self):
        a = self.create(idempotency_key="k1")
        b = self.call("POST", "/api/decisions", {"title": "x", "idempotency_key": "k1"}, expect=200)
        self.assertEqual(a["id"], b["id"])

    def test_resolution_rules_and_changes(self):
        d = self.create()
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["1", "2"]}, expect=400)
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["nope"]}, expect=400)
        r = self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["2"], "note": "cheap"}, actor="me", expect=200)
        self.assertEqual(r["status"], "resolved")
        self.assertEqual(r["selected_options"][0]["label"], "Rain shell")
        # Changes are never prevented: edit, re-resolve, reopen.
        self.call("PATCH", f"/api/decisions/{d['id']}/options/2", {"attributes": {"price": 950}}, expect=200)
        r = self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["sku-3"]}, actor="me", expect=200)
        self.assertEqual(r["resolution"]["selected"], ["sku-3"])
        self.assertEqual(self.call("POST", f"/api/decisions/{d['id']}/reopen", {})["status"], "open")
        multi = self.create(max_select=None, min_select=2)
        self.call("POST", f"/api/decisions/{multi['id']}/resolve", {"selected": ["1"]}, expect=400)
        self.call("POST", f"/api/decisions/{multi['id']}/resolve", {"selected": ["1", "2", "sku-3"]}, expect=200)

    def test_exclusion_and_attribute_requests(self):
        d = self.create()
        did = d["id"]
        d = self.call("POST", f"/api/decisions/{did}/exclude", {"option_ids": ["sku-3"], "reason": "too warm"}, actor="me")
        self.assertTrue(d["options"][2]["excluded"])
        d = self.call("POST", f"/api/decisions/{did}/attribute-requests",
                      {"key": "waterproof", "description": "Is it waterproof?"}, actor="me", expect=201)
        # Excluded options aren't asked for.
        self.assertEqual(d["pending_attribute_requests"]["waterproof"]["missing"], ["1", "2"])
        d = self.call("PATCH", f"/api/decisions/{did}/options",
                      [{"id": "1", "attributes": {"waterproof": False}}, {"id": "2", "attributes": {"waterproof": True}}])
        self.assertEqual(d["pending_attribute_requests"], {})
        types = [e["type"] for e in self.call("GET", f"/api/decisions/{did}/events")["events"]]
        self.assertEqual(types, ["decision.created", "options.excluded", "attributes.requested", "options.updated"])

    def test_suggested_option_asks_for_its_attributes(self):
        did = self.create()["id"]
        d = self.call("POST", f"/api/decisions/{did}/options",
                      {"label": "Down jacket", "description": "The one from Fjällräven", "suggested": True},
                      actor="me", expect=201)
        o = d["options"][-1]
        self.assertEqual((o["id"], o["suggested_by"]), ("3", "me"))
        self.assertIsNone(d["options"][0]["suggested_by"])
        # Every attribute the others have is asked for, alongside requested ones.
        self.assertEqual({k: p["missing"] for k, p in d["pending_attribute_requests"].items()},
                         {"price": ["3"], "color": ["3"]})
        # Filled in, or marked unknown, counts as answered.
        d = self.call("PATCH", f"/api/decisions/{did}/options",
                      [{"id": "3", "attributes": {"price": 2900},
                        "attribute_meta": {"color": {"unknown": True, "note": "comes in several"}}}])
        self.assertEqual(d["pending_attribute_requests"], {})
        events = self.call("GET", f"/api/decisions/{did}/events")["events"]
        self.assertEqual([e["type"] for e in events], ["decision.created", "options.suggested", "options.updated"])
        self.assertEqual(events[1]["data"]["options"][0]["label"], "Down jacket")
        # An agent adding options plainly isn't suggesting them.
        d = self.call("POST", f"/api/decisions/{did}/options", [{"label": "Fleece"}], actor="agent", expect=201)
        self.assertIsNone(d["options"][-1]["suggested_by"])
        self.assertEqual(self.call("GET", f"/api/decisions/{did}/events")["events"][-1]["type"], "options.added")

    # ---------------------------------------------------------------- log

    def test_event_log_is_immutable_and_chained(self):
        d = self.create()
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["1"]})
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])
        conn = sqlite3.connect(self.cfg.db_path)
        with self.assertRaises(sqlite3.DatabaseError):
            conn.execute("UPDATE events SET actor='mallory'")
        with self.assertRaises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM events")
        # Bypass the triggers to simulate tampering: verification must notice.
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("UPDATE events SET actor='mallory' WHERE seq=1")
        conn.commit()
        self.assertFalse(self.call("GET", "/api/events/verify")["ok"])

    def test_the_log_names_an_actor_whose_name_is_not_latin_1(self):
        d = self.create()
        for name in ("Łukasz 🤖", "Åsa"):
            env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_ACTOR": name}
            subprocess.run([sys.executable, "-m", "decisions", "comment", d["id"], "hi"], env=env, check=True,
                           capture_output=True)
            self.assertEqual(self.call("GET", f"/api/decisions/{d['id']}/events")["events"][-1]["actor"], name)
        # A client that sends latin-1 is still read as it was.
        self.call("POST", f"/api/decisions/{d['id']}/comments", {"text": "hi"}, actor="Åsa")
        self.assertEqual(self.call("GET", f"/api/decisions/{d['id']}/events")["events"][-1]["actor"], "Åsa")

    def test_the_event_feed_says_which_number_it_cannot_read(self):
        d = self.create()
        for path in ("/api/events?after=x", "/api/events?wait=x", "/api/events?limit=x",
                     f"/api/decisions/{d['id']}/events?after=x", "/api/goals/G-1/events?limit=x"):
            key = path.split("?")[1].split("=")[0]
            self.assertEqual(self.call("GET", path, expect=400)["error"], f"{key} must be a number, not 'x'")

    # ---------------------------------------------------------------- webhooks

    def test_webhook_fires_signed_and_retries(self):
        rx = Receiver(fail_first=2)
        d = self.create(webhooks=[{"url": rx.url, "secret": "s3cret"}])
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["2"]}, actor="me")
        self.assertTrue(rx.wait_for(3))
        headers, body = rx.received[-1]
        self.assertTrue(verify("s3cret", body, headers["X-Decisions-Signature"]))
        payload = json.loads(body)
        self.assertEqual(payload["event"]["type"], "decision.resolved")
        self.assertEqual(payload["decision"]["resolution"]["selected"], ["2"])
        time.sleep(0.3)
        [dl] = self.call("GET", f"/api/deliveries?decision={d['id']}")["deliveries"]
        self.assertEqual((dl["status"], dl["total_attempts"]), ("delivered", 3))
        self.assertEqual(len(self.call("GET", f"/api/deliveries/{dl['id']}/attempts")["attempts"]), 3)

    def test_refire_until_acked(self):
        rx = Receiver()
        d = self.create(webhooks=[{"url": rx.url, "require_ack": True}])
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["1"]})
        self.assertTrue(rx.wait_for(2, timeout=5), "should re-fire while unacked")
        payload = json.loads(rx.received[0][1])
        ack = urllib.request.urlopen(urllib.request.Request(payload["delivery"]["ack_url"], method="POST", data=b""))
        self.assertEqual(json.loads(ack.read())["status"], "acked")
        n = len(rx.received)
        time.sleep(0.8)
        self.assertLessEqual(len(rx.received), n + 1)  # at most one already in flight

    def test_a_webhook_and_watch_get_what_changed_upstream(self):
        rx = Receiver()
        up = self.create()
        d = self.create(depends_on=[up["id"]], webhooks=[{"url": rx.url}])
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        p = subprocess.Popen([sys.executable, "-m", "decisions", "watch", d["id"]], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            p.stderr.readline()  # "[watch] ... waiting"
            self.call("PATCH", f"/api/decisions/{up['id']}", {"title": "Which coat?"}, actor="me")
            out = p.communicate(timeout=15)[0]
        finally:
            p.kill()
        self.assertIn("Which coat?", out.split(d["id"])[0])
        self.assertTrue(rx.wait_for(1))
        self.assertIn("diff", json.loads(rx.received[0][1])["event"]["data"])

    def test_the_gui_offers_every_decision_and_goal_event_and_words_webhook_history(self):
        from decisions import store
        with open(os.path.join(ROOT, "decisions/store.py"), encoding="utf-8") as f:
            source = f.read()
        # Every event about a decision or goal: a delivery about anything else wouldn't say what it's about.
        families = "decision|attributes|options?|dependency|goal|steward|proof|resume|standard"
        emitted = set(re.findall(rf'"((?:{families})\.[a-z_]+)"', source))
        emitted |= set(store.CONDITION_EVENTS) | {f"proof.{k}" for k in store.PROOF_RUN_EVENTS}
        emitted |= {f"resume.{k}" for k in store.Store.RESUME_EVENTS}
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            app = f.read()
        picker = app[app.index("const HOOK_EVENTS"):app.index("async function renderSettings")]
        self.assertEqual(emitted - set(re.findall(r'"([a-z]+\.[a-z_]+)":', picker)), set())
        for kind in ("created", "updated", "deleted", "acked", "redelivered"):
            self.assertIn(f'case "webhook.{kind}":', app)

    def test_the_dashboard_waits_for_an_ack_only_where_one_is_asked_for(self):
        def view(name):
            res = subprocess.run([sys.executable, os.path.join(ROOT, ".dash-bored/scripts/decisions-api.py"), name],
                                 capture_output=True, text=True, env=os.environ | {"DECISIONS_URL": self.base})
            self.assertEqual(res.returncode, 0, res.stderr)
            return json.loads(res.stdout)

        rx = Receiver()
        self.call("POST", "/api/webhooks", {"url": rx.url, "events": ["decision.resolved", "goal.created"]})
        d = self.create()
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["1"]}, actor="me")
        self.call("POST", "/api/goals", {"title": "Stay dry"})
        self.assertTrue(rx.wait_for(2))
        time.sleep(0.3)
        self.assertEqual(view("deliveries")["state"], "healthy")
        items = view("delivery-list")
        self.assertEqual({x["state"] for x in items}, {"success"})
        self.assertEqual({x["title"] for x in items}, {f"{d['id']} · decision.resolved", "goal.created"})

    def test_cli_listen_on_a_taken_port_says_to_pick_another(self):
        rx = Receiver()
        port = rx.url.rstrip("/").rsplit(":", 1)[1]
        res = subprocess.run([sys.executable, "-m", "decisions", "listen", "--port", port], capture_output=True,
                             text=True, env=os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}, timeout=15)
        self.assertEqual(res.returncode, 1)
        self.assertIn("pick another port with --port", res.stderr)
        self.assertNotIn("Traceback", res.stderr)

    def test_global_webhook_and_event_filter(self):
        rx = Receiver()
        self.call("POST", "/api/webhooks", {"url": rx.url, "events": ["decision.*"]}, expect=201)
        d = self.create()
        self.call("POST", f"/api/decisions/{d['id']}/exclude", {"option_ids": ["1"]})
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["2"]})
        self.assertTrue(rx.wait_for(2))
        time.sleep(0.3)
        types = [json.loads(b)["event"]["type"] for _, b in rx.received]
        self.assertEqual(sorted(types), ["decision.created", "decision.resolved"])

    # ---------------------------------------------------------------- waiting

    def test_long_poll_wait(self):
        d = self.create()
        threading.Timer(0.3, lambda: self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["1"]})).start()
        t = time.time()
        res = self.call("GET", f"/api/decisions/{d['id']}/wait?timeout=10")
        self.assertLess(time.time() - t, 5)
        self.assertFalse(res["timed_out"])
        self.assertEqual(res["event"]["type"], "decision.resolved")
        # Already resolved: returns immediately.
        self.assertFalse(self.call("GET", f"/api/decisions/{d['id']}/wait?timeout=10")["timed_out"])
        self.assertTrue(self.call("GET", f"/api/decisions/{self.create()['id']}/wait?timeout=0.2")["timed_out"])

    def test_cli_wait_and_listen(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        d = self.create()
        out = os.path.join(self.tmp, "out.txt")
        listener = subprocess.Popen(
            [sys.executable, "-m", "decisions", "listen", "--port", "0", "--once", "--secret", "k",
             "--exec", f'echo "$DECISION_ID $DECISION_SELECTED_LABELS $DECISION_META_SESSION_ID" > {out}'],
            env=env, stderr=subprocess.PIPE, text=True)
        line = listener.stderr.readline()
        port = int(line.rsplit(":", 1)[1].strip(" /\n"))
        self.call("POST", f"/api/decisions/{d['id']}/webhooks",
                  {"url": f"http://127.0.0.1:{port}/", "secret": "k", "require_ack": True}, expect=201)
        self.call("PATCH", f"/api/decisions/{d['id']}", {"metadata": {"session_id": "abc"}})
        waiter = subprocess.Popen([sys.executable, "-m", "decisions", "wait", d["id"], "--timeout", "20", "-q"], env=env)
        time.sleep(0.5)
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["2"]}, actor="me")
        self.assertEqual(waiter.wait(15), 0)
        self.assertEqual(listener.wait(15), 0)
        with open(out) as fh:
            self.assertEqual(fh.read().strip(), f"{d['id']} Rain shell abc")
        time.sleep(0.3)
        [dl] = self.call("GET", f"/api/deliveries?decision={d['id']}")["deliveries"]
        self.assertEqual(dl["status"], "acked")

    def test_cli_wait_reconnects_when_the_server_restarts(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        d = self.create()
        cursor = self.call("GET", "/api/config")["cursor"]
        # The server goes away while the session waits...
        self.dispatcher.stop()
        self.httpd.shutdown()
        self.httpd.server_close()
        waiter = subprocess.Popen([sys.executable, "-m", "decisions", "wait", d["id"], "--after", str(cursor),
                                   "--reconnect", "30"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True)
        time.sleep(1.5)
        # ...and comes back on the same port with the same database, where the decision is resolved.
        self.httpd, self.store, self.dispatcher = make_server(self.cfg)
        self.dispatcher.start()
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["2"]}, actor="me")
        out, err = waiter.communicate(timeout=30)
        self.assertEqual(waiter.returncode, 0, err)
        self.assertIn("reconnecting", err)
        self.assertIn("reconnected", err)
        self.assertEqual(out.splitlines()[0], "event: decision.resolved")

    def test_cli_wait_that_gives_up_says_how_to_carry_on(self):
        import socket
        with socket.socket() as s:  # a port nobody listens on
            s.bind(("127.0.0.1", 0))
            dead = f"http://127.0.0.1:{s.getsockname()[1]}"
        env = os.environ | {"DECISIONS_URL": dead, "PYTHONPATH": ROOT}
        p = subprocess.run([sys.executable, "-m", "decisions", "wait", "D-4", "--on", "decision.resolved",
                            "--after", "17", "--reconnect", "1"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 1)
        self.assertIn("Stopped waiting", p.stderr)
        self.assertIn("D-4 is unaffected", p.stderr)
        self.assertIn("to wait again: decide wait D-4 --on decision.resolved --after 17", p.stderr)
        p = subprocess.run([sys.executable, "-m", "decisions", "goal", "wait", "G-1", "--after", "3",
                            "--reconnect", "1"], env=env, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(p.returncode, 0)  # can't even look the goal up: that fails at once

    def test_resumer_status_tells_a_restart_from_being_down(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "laptop"}
        status = lambda: subprocess.run([sys.executable, "-m", "decisions", "resumer", "status"], env=env,
                                        capture_output=True, text=True, timeout=30)
        self.assertLess(self.call("GET", "/api/resumer")["server_uptime"], 60)
        p = status()  # the server just started: not known to be down
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("not reconnected yet", p.stdout)
        self.store.started -= 1000
        p = status()
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("not seen since the server started", p.stdout)
        self.call("POST", "/api/resumer/heartbeat", {"machine": "laptop", "pid": 1}, actor="resumer")
        self.assertEqual(status().returncode, 0)

    def test_cli_create_and_fill_options_from_flags(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        env.pop("CLAUDE_CODE_SESSION_ID", None)
        env.pop("CODEX_THREAD_ID", None)
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, capture_output=True,
                                        text=True, timeout=30)
        p = run("create", "-q", "--title", "Which jacket?",
                "-o", "Wool coat", "--describe", "Warmest", "--attr", "price=2400", "--attr", "color=navy",
                "-o", "Rain shell", "--id", "rain", "--url", "https://example.com/rain", "--estimate", "price=900",
                "--attr", "hood=true", "--unknown", "weight=no spec sheet",
                "--unit", "price=SEK", "--better", "price=lower", "--attr-label", "price=Price")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.call("GET", f"/api/decisions/{p.stdout.strip()}")
        wool, rain = d["options"]
        self.assertEqual((wool["id"], wool["label"], wool["description"]), ("1", "Wool coat", "Warmest"))
        self.assertEqual(wool["attributes"], {"price": 2400, "color": "navy"})
        self.assertEqual((rain["id"], rain["url"]), ("rain", "https://example.com/rain"))
        self.assertEqual(rain["attributes"], {"price": 900, "hood": True})
        self.assertEqual(rain["attribute_meta"], {"price": {"estimate": True},
                                                  "weight": {"unknown": True, "note": "no spec sheet"}})
        self.assertEqual(d["attribute_defs"]["price"], {"unit": "SEK", "better": "lower", "label": "Price"})
        # The same flags answer an attribute request.
        p = run("fill", d["id"], "-o", "1", "--attr", "weight=1.4", "-o", "rain", "--attr", "weight=0.3")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.call("GET", f"/api/decisions/{d['id']}")
        self.assertEqual([o["attributes"]["weight"] for o in d["options"]], [1.4, 0.3])
        # A flag that describes an option needs one to describe.
        p = run("create", "--title", "T", "--attr", "price=1")
        self.assertEqual(p.returncode, 2)
        self.assertIn("put it after the --option", p.stderr)

    def test_a_decision_shows_visuals_and_options_show_them_as_images(self):
        import hashlib
        png, page = b"\x89PNG\r\n\x1a\nmock", b"<!doctype html><h1>Flow</h1>"
        d = self.create(context="Compare the two.\n\n![The flow](flow.html)", visuals=[
            self.visual("mock/a.png", png, "Layout A"), self.visual("flow.html", page)], options=[
            {"label": "A", "image": "mock/a.png"}, {"label": "B", "image": "https://example.com/b.png"}])
        self.assertEqual(d["visuals"], [
            {"path": "mock/a.png", "caption": "Layout A", "content_type": "image/png",
             "sha256": hashlib.sha256(png).hexdigest(), "size": len(png)},
            {"path": "flow.html", "caption": "", "content_type": "text/html",
             "sha256": hashlib.sha256(page).hexdigest(), "size": len(page)}])
        self.assertEqual([o["image"] for o in d["options"]], ["mock/a.png", "https://example.com/b.png"])
        created = self.call("GET", f"/api/decisions/{d['id']}/events")["events"][0]
        self.assertNotIn("content_base64", json.dumps(created["data"]))  # the log has the hashes, not the bytes

        # Served only through a decision that has it, sandboxed like a proof's.
        status, headers, body = self.fetch_file(d["id"], d["visuals"][1]["sha256"])
        self.assertEqual((status, body, headers["Content-Type"]), (200, page, "text/html; charset=utf-8"))
        self.assertTrue(headers["Content-Security-Policy"].startswith("sandbox allow-scripts; default-src 'none'"))
        other = self.create()["id"]
        self.assertEqual(self.fetch_file(other, d["visuals"][0]["sha256"])[0], 404)
        self.assertEqual(self.fetch_file(d["id"], "../etc")[0], 404)

        # An option's image is a URL or an image among the visuals: not a page, not a file it doesn't have.
        for image in ("flow.html", "missing.png"):
            err = self.call("POST", f"/api/decisions/{d['id']}/options", {"label": "C", "image": image}, expect=400)
            self.assertIn("attach it to the decision as a visual first", err["error"])
        self.call("PATCH", f"/api/decisions/{d['id']}/options", [{"id": "2", "image": "mock/a.png"}], expect=200)
        self.assertIn("neither a URL", self.call("POST", "/api/decisions", {"title": "T", "options": [
            {"label": "A", "image": "a.png"}]}, expect=400)["error"])

        # Changing them adds, replaces by path and removes; the replaced file stays reachable through the log.
        newer = b"\x89PNG\r\n\x1a\nnewer"
        d = self.call("PATCH", f"/api/decisions/{d['id']}", {"visuals": [self.visual("mock/a.png", newer), self.visual(
            "c.svg", b"<svg/>")], "remove_visuals": ["flow.html"]}, expect=200)
        self.assertEqual([(v["path"], v["content_type"], v["caption"]) for v in d["visuals"]],
                         [("mock/a.png", "image/png", ""), ("c.svg", "image/svg+xml", "")])
        ev = self.call("GET", f"/api/decisions/{d['id']}/events")["events"][-1]
        self.assertEqual((ev["type"], [v["path"] for v in ev["data"]["changes"]["visuals"][1]]),
                         ("decision.updated", ["mock/a.png", "c.svg"]))
        self.assertEqual(self.fetch_file(d["id"], hashlib.sha256(png).hexdigest())[2], png)
        # A new caption alone is a change too, for the decisions that depend on this one.
        waiting = self.create(depends_on=[d["id"]])["id"]
        self.call("PATCH", f"/api/decisions/{d['id']}", {"visuals": [self.visual("c.svg", b"<svg/>", "Layout C")]})
        self.assertEqual(self.call("GET", f"/api/decisions/{waiting}/events")["events"][-1]["data"]["diff"],
                         ["~ visual c.svg changed"])
        self.call("PATCH", f"/api/decisions/{d['id']}", {"visuals": [self.visual("c.svg", b"<svg/>")]})
        self.assertIn("has no visual", self.call("PATCH", f"/api/decisions/{d['id']}", {"remove_visuals": ["nope.png"]}, expect=404)["error"])
        # A visual an option shows stays until the option shows something else.
        err = self.call("PATCH", f"/api/decisions/{d['id']}", {"remove_visuals": ["mock/a.png"]}, expect=409)["error"]
        self.assertIn("give it another image first", err)
        self.call("PATCH", f"/api/decisions/{d['id']}/options", [{"id": "1", "image": "c.svg"}, {"id": "2", "image": None}], expect=200)
        d = self.call("PATCH", f"/api/decisions/{d['id']}", {"remove_visuals": ["mock/a.png"]}, expect=200)
        self.assertEqual([v["path"] for v in d["visuals"]], ["c.svg"])
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_cli_attaches_visuals_and_option_images(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        env.pop("CLAUDE_CODE_SESSION_ID", None)
        env.pop("CODEX_THREAD_ID", None)
        work = tempfile.mkdtemp()
        for name in ("a.png", "b.png", "flow.svg"):
            with open(os.path.join(work, name), "wb") as fh:
                fh.write(name.encode())
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, capture_output=True,
                                        text=True, timeout=30, cwd=work)
        p = run("create", "-q", "--title", "Which layout?", "--visual", "flow.svg=The flow",
                "-o", "A", "--image", "a.png", "-o", "B", "--image", "https://example.com/b.png")
        self.assertEqual(p.returncode, 0, p.stderr)
        did = p.stdout.strip()
        d = self.call("GET", f"/api/decisions/{did}")
        self.assertEqual([(v["path"], v["caption"]) for v in d["visuals"]], [("flow.svg", "The flow"), ("a.png", "")])
        self.assertEqual([o["image"] for o in d["options"]], ["a.png", "https://example.com/b.png"])
        # fill attaches an option's new image first; an image the decision has already isn't sent again.
        p = run("fill", did, "-o", "2", "--image", "b.png", "-o", "1", "--image", "a.png")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("shows flow.svg, a.png, b.png", p.stdout)
        d = self.call("GET", f"/api/decisions/{did}")
        self.assertEqual([o["image"] for o in d["options"]], ["a.png", "b.png"])
        p = run("edit", did, "--drop-visual", "flow.svg", "--visual", "a.png=Layout A")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.call("GET", f"/api/decisions/{did}")
        self.assertEqual([(v["path"], v["caption"]) for v in d["visuals"]], [("a.png", "Layout A"), ("b.png", "")])
        # A file the context places is attached by itself; a URL isn't.
        p = run("edit", did, "--context", "See ![The flow](flow.svg), ![x](https://example.com/x.png) and ![y](./a.png).")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.call("GET", f"/api/decisions/{did}")
        self.assertEqual([v["path"] for v in d["visuals"]], ["a.png", "b.png", "flow.svg"])
        # An attached one is found however the context writes its path: it's kept by the path from here.
        self.assertEqual(d["context"], "See ![The flow](flow.svg), ![x](https://example.com/x.png) and ![y](a.png).")
        flow = os.path.join(work, "flow.svg")
        p = run("create", "-q", "--title", "T", "-o", "a", "--context", f"![f]({flow}) ![no](/etc/x.png)", "--visual", flow)
        d = self.call("GET", f"/api/decisions/{p.stdout.strip()}")
        self.assertEqual(d["context"], f"![f]({d['visuals'][0]['path']}) ![no](/etc/x.png)")
        p = run("create", "--title", "T", "--visual", "notes.txt")
        self.assertIn("a visual is an image", p.stderr)

    def test_late_webhook_is_replayed(self):
        rx = Receiver()
        d = self.create()
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["1"]})
        self.call("POST", f"/api/decisions/{d['id']}/webhooks", {"url": rx.url}, expect=201)
        self.assertTrue(rx.wait_for(1))
        payload = json.loads(rx.received[0][1])
        self.assertEqual(payload["event"]["type"], "decision.resolved")
        self.assertTrue(payload["delivery"]["replayed"])

    def test_cli_watch(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        watch = lambda id_, *extra: subprocess.Popen(
            [sys.executable, "-m", "decisions", "watch", id_, *extra],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        # Decided before the watch started: replayed, exits at once.
        done = self.create()
        self.call("POST", f"/api/decisions/{done['id']}/resolve", {"selected": ["2"]})
        p = watch(done["id"])
        out, _ = p.communicate(timeout=15)
        self.assertEqual(p.returncode, 0)
        self.assertIn("already decided", out)
        self.assertIn("Rain shell", out)
        # Decided while watching, with --exec; webhook cleaned up afterwards.
        d = self.create()
        flag = os.path.join(self.tmp, "flag")
        p = watch(d["id"], "--exec", f'echo "$DECISION_SELECTED" > {flag}')
        p.stderr.readline()  # "[watch] ... waiting"
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["sku-3"]})
        p.communicate(timeout=15)
        self.assertEqual(p.returncode, 0)
        with open(flag) as fh:
            self.assertEqual(fh.read().strip(), "sku-3")
        self.assertEqual(self.call("GET", f"/api/webhooks?decision={d['id']}")["webhooks"], [])
        [dl] = self.call("GET", f"/api/deliveries?decision={d['id']}")["deliveries"]
        self.assertEqual(dl["status"], "acked")

    def test_cli_watch_uses_servers_callback_host(self):
        """A server in a container says how it reaches its own machine; watch registers that, not 127.0.0.1."""
        self.cfg.callback_host = "localhost"  # stands in for host.docker.internal
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        d = self.create()
        p = subprocess.Popen([sys.executable, "-m", "decisions", "watch", d["id"]],
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertIn("-> http://localhost:", p.stderr.readline())
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["2"]})
        out, _ = p.communicate(timeout=15)
        self.assertEqual(p.returncode, 0)
        self.assertIn("event: decision.resolved", out)

    def test_attribute_meta_marks_estimates(self):
        d = self.create()
        d = self.call("PATCH", f"/api/decisions/{d['id']}/options", [
            {"id": "1", "attributes": {"price": 2300}, "attribute_meta": {"price": {"estimate": True, "source": "memory"}}}])
        self.assertEqual(d["options"][0]["attribute_meta"], {"price": {"estimate": True, "source": "memory"}})
        md = self.call("GET", f"/api/decisions/{d['id']}/markdown")
        self.assertIn("~2300", md)
        self.assertIn("~ = estimate", md)

    def test_option_ids_and_attribute_keys_in_a_path_are_url_decoded(self):
        did = self.create(options=[{"id": "my coat", "label": "A"}])["id"]
        self.call("POST", f"/api/decisions/{did}/attribute-requests", {"key": "delivery days"}, actor="me", expect=201)
        d = self.call("DELETE", f"/api/decisions/{did}/attribute-requests/delivery%20days", actor="me")
        self.assertEqual(d["pending_attribute_requests"], {})
        d = self.call("PATCH", f"/api/decisions/{did}/options/my%20coat", {"label": "B"})
        self.assertEqual(d["options"][0]["label"], "B")
        self.assertEqual(self.call("DELETE", f"/api/decisions/{did}/options/my%20coat")["options"], [])

    def test_a_mark_that_isnt_an_object_doesnt_break_the_decision(self):
        did = self.create(options=[{"label": "A", "attributes": {"size": 1},
                                    "attribute_meta": {"price": None, "size": "estimate"}}])["id"]
        d = self.call("POST", f"/api/decisions/{did}/attribute-requests", {"key": "price"}, actor="me", expect=201)
        self.assertEqual(d["options"][0]["attribute_meta"], {})
        self.assertIn("Which jacket?", self.call("GET", f"/api/decisions/{did}/markdown"))

    def test_a_new_value_doesnt_inherit_the_mark_of_the_old_one(self):
        did = self.create(options=[{"label": "A", "attributes": {"price": 2000, "warmth": 3}, "attribute_meta": {
            "price": {"estimate": True}, "warmth": {"estimate": True}, "rating": {"unknown": True}}}])["id"]
        patch = lambda **p: self.call("PATCH", f"/api/decisions/{did}/options", [{"id": "1", **p}])["options"][0]
        o = patch(attributes={"price": 2300, "warmth": 3, "rating": 5})
        self.assertEqual(o["attribute_meta"], {"warmth": {"estimate": True}})  # unchanged values keep theirs
        o = patch(attributes={"price": 2400}, attribute_meta={"price": {"estimate": True}})
        self.assertEqual(o["attribute_meta"]["price"], {"estimate": True})

    def test_an_attribute_nobody_has_a_value_for_is_still_compared(self):
        did = self.create(options=[{"label": "A", "attribute_meta": {"rating": {"unknown": True}}}])["id"]
        self.assertIn("| rating |", self.call("GET", f"/api/decisions/{did}/markdown"))
        d = self.call("POST", f"/api/decisions/{did}/options", {"label": "B", "suggested": True}, actor="me", expect=201)
        self.assertEqual(d["pending_attribute_requests"]["rating"]["missing"], ["2"])

    def test_listeners_show_long_pollers_and_webhooks(self):
        d = self.create(webhooks=[{"url": "http://127.0.0.1:9/"}])
        t = threading.Thread(target=lambda: self.call("GET", f"/api/decisions/{d['id']}/wait?timeout=3", actor="haiku"))
        t.start()
        time.sleep(0.3)
        ls = self.call("GET", f"/api/decisions/{d['id']}/listeners")["listeners"]
        kinds = {(l["kind"], l.get("actor")) for l in ls}
        self.assertIn(("long-poll", "haiku"), kinds)
        self.assertIn(("webhook", None), kinds)
        self.assertTrue(next(l for l in ls if l["kind"] == "long-poll")["connected"])
        t.join()
        # Between re-polls the waiter is still shown, just not connected.
        poller = next(l for l in self.call("GET", f"/api/decisions/{d['id']}/listeners")["listeners"] if l["kind"] == "long-poll")
        self.assertFalse(poller["connected"])

    def test_listeners_say_which_sessions_hear_what(self):
        session = lambda sid, machine="mb": {"session_id": sid, "agent": "claude-code", "machine": machine, "cwd": "/w"}
        hears = lambda sid: [(x["kind"], x.get("session_id"), x["events"]) for x in self.call(
            "GET", f"/api/{'goals' if sid[0] == 'G' else 'decisions'}/{sid}/listeners")["listeners"]]
        one = lambda sid, kind: next(x for x in self.call(
            "GET", f"/api/listeners?on={sid}")["subjects"][0]["listeners"] if x["kind"] == kind)
        gid = self.call("POST", "/api/goals", {"title": "Ship it", "steward": session("s1")}, expect=201)["id"]
        did, alone = self.create(resume=session("s1"))["id"], self.create()["id"]
        # The events are those that wake the session, so each of them does.
        opened = ["decision.resolved", "decision.expired", "options.suggested", "attributes.requested", "decision.told",
                  "dependency.edited"]
        self.assertEqual(hears(did), [("requester", "s1", opened)])
        self.assertEqual(hears(gid), [("steward", "s1", ["proof.agreed", "proof.passed", "proof.failed", "goal.told",
                                                       "permissions.allowed", "permissions.declined"])])
        self.assertEqual(hears(alone), [])
        self.assertFalse(one(did, "requester")["online"])
        self.call("POST", "/api/resumer/heartbeat", {"machine": "mb", "pid": 1})
        self.assertTrue(one(did, "requester")["online"])
        # A wait of the same session's tells it the outcome instead; one of another session's changes nothing for it.
        wait = self.call("POST", "/api/waits", {"on": [did, gid], "resume": session("s1")}, expect=201)["id"]
        self.assertEqual(hears(did), [("requester", "s1", opened[2:]),
                                      ("wait", "s1", ["decision.resolved", "decision.cancelled", "decision.expired"])])
        self.assertEqual(one(did, "requester")["held"], {"wait": wait, "events": opened[:2]})
        self.assertEqual(one(gid, "steward")["held"], {"wait": wait, "events": ["proof.passed"]})
        self.assertEqual((one(gid, "wait")["events"], one(gid, "wait")["left"]),
                         (["goal.achieved", "goal.abandoned"], [did, gid]))
        self.call("POST", f"/api/waits/{wait}/cancel", {})
        # A live wait is named by its session, and on each thing it waits for by the events that are about it.
        req = urllib.request.Request(f"{self.base}/api/watch?on={did},{gid}&types=decision.told,goal.told&after=999999&timeout=2",
                                     headers={"X-Actor": "codex", "X-Session": "s2"})
        t = threading.Thread(target=lambda: urllib.request.urlopen(req).read(), daemon=True)
        t.start(); time.sleep(0.3)
        self.assertIn(("long-poll", "s2", ["decision.told"]), hears(did))
        self.assertIn(("long-poll", "s2", ["goal.told"]), hears(gid))
        t.join()
        # Only what a resolution would tell can be kept from it.
        self.assertTrue(one(did, "requester")["silenceable"])
        self.assertFalse(one(did, "long-poll")["silenceable"])
        # A webhook is listed where its events can happen; the overview leaves out the ones that hear everything.
        self.call("POST", "/api/webhooks", {"url": "http://127.0.0.1:9/", "events": ["goal.*"]}, expect=201)
        self.assertEqual(one(gid, "webhook")["events"], ["goal.*"])
        self.assertNotIn("webhook", [k for k, *_ in hears(did)])
        listed = {x["id"]: [y["kind"] for y in x["listeners"] if y["kind"] != "long-poll"]
                  for x in self.call("GET", "/api/listeners")["subjects"]}
        self.assertEqual(listed, {gid: ["steward"], did: ["requester"], alone: []})
        # Once it's decided, a comment still wakes the session, and so does another choice. The overview has moved on.
        self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["1"]}, actor="me")
        self.assertEqual(hears(did)[0], ("requester", "s1", ["decision.resolved", "decision.told", "permissions.allowed", "permissions.declined"]))
        self.assertNotIn(did, [x["id"] for x in self.call("GET", "/api/listeners")["subjects"]])
        out = subprocess.run([sys.executable, "-m", "decisions", "listeners", gid, alone], capture_output=True, text=True,
                             env=os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("claude-code session s1 on mb (its steward)\n      hears proof.agreed, ", out.stdout)
        self.assertTrue(out.stdout.rstrip().endswith("nobody is listening"), out.stdout)
        # Without ids the webhooks that hear everything are left out, so "nobody" says that.
        out = subprocess.run([sys.executable, "-m", "decisions", "listeners"], capture_output=True, text=True,
                             env=os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT})
        self.assertIn("webhooks that hear every goal and decision aren't listed", out.stdout)

    def test_a_standard_says_which_session_a_breach_starts(self):
        gid = self.call("POST", "/api/goals", {"title": "Never behind", "kind": "standard", "steward": {
            "session_id": "s1", "agent": "claude-code", "machine": "mb", "cwd": "/w"}}, expect=201)["id"]
        listeners = lambda: [(x["kind"], x["events"]) for x in self.call("GET", f"/api/goals/{gid}/listeners")["listeners"]]
        proof = self.call("PUT", f"/api/goals/{gid}/proof", {
            "command": "./check.sh", "success": "It holds", "machine": "mb", "cwd": "/w",
            "start": {"agent": "claude-code", "machine": "mb", "cwd": "/w", "on": ["breached", "notice"]}}, expect=200)["proof"]
        # Nothing runs, so nothing starts, until the user has agreed to it. The steward isn't told of a breach.
        steward = ("steward", ["proof.agreed", "goal.told", "permissions.allowed", "permissions.declined"])
        self.assertEqual(listeners(), [steward])
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": proof["hash"], "start": proof["start"]}, actor="me")
        self.assertEqual(listeners(), [steward, ("start", ["standard.notice", "standard.breached"])])
        # While it's paused, nothing starts.
        until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec="seconds").replace("+00:00", "Z")
        self.call("POST", f"/api/goals/{gid}/pause/agree", {"until": until, "reason": "Maintenance"}, actor="me")
        self.assertEqual(listeners(), [steward])

    def test_a_resolution_is_stamped_from_one_clock_reading(self):
        did = self.create()["id"]
        ticks = (f"2030-01-01T00:00:00.{n:03}Z" for n in range(999))
        with mock.patch("decisions.store.now_iso", lambda: next(ticks)):
            d = self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["sku-3"]}, expect=200)
        self.assertEqual(d["closed"]["at"], d["resolved_at"])
        self.assertEqual(d["resolution"]["resolved_at"], d["resolved_at"])

    def test_a_single_link_is_one_link_not_a_link_per_character(self):
        for given in ("https://example.com/a", {"url": "https://example.com/a"}):
            self.assertEqual(self.create(links=given)["links"], [{"url": "https://example.com/a"}])
        d = self.create()
        d = self.call("PATCH", f"/api/decisions/{d['id']}", {"links": "https://example.com/b"}, expect=200)
        self.assertEqual(d["links"], [{"url": "https://example.com/b"}])
        self.call("PATCH", f"/api/decisions/{d['id']}", {"links": 7}, expect=400)
        self.call("GET", "/api/decisions?limit=abc", expect=400)

    def test_deciding_on_nothing_says_so(self):
        did = self.create(min_select=0)["id"]
        self.call("POST", f"/api/decisions/{did}/resolve", {"selected": []}, expect=200)
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", "get", did, *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True).stdout
        self.assertIn("decided: nothing", run())
        self.assertIn("**Decided:** nothing — by", run("--markdown"))

    def test_a_tag_that_is_not_a_string_does_not_break_the_tag_filters(self):
        self.create(tags=[1, {"a": 1}, None])
        for path in ("/api/graph?tag=tech", "/api/insights?tag=tech", "/api/decisions?tag=tech"):
            self.call("GET", path, expect=200)

    def test_resolve_can_silence_listeners(self):
        mine, everyone = Receiver(), Receiver()
        self.call("POST", "/api/webhooks", {"url": everyone.url}, expect=201)
        d = self.create(webhooks=[{"url": mine.url}],
                        resume={"session_id": "s1", "agent": "claude", "machine": "m", "cwd": "/"})
        hook = d["webhooks"][0]["id"]
        glob = next(l["id"] for l in self.call("GET", f"/api/decisions/{d['id']}/listeners")["listeners"]
                    if l.get("scope") == "global")
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["1"]}, actor="me")
        self.assertTrue(mine.wait_for(1) and everyone.wait_for(1))
        self.call("POST", f"/api/decisions/{d['id']}/resume-events", {"status": "manual"}, actor="me")
        # Global webhooks always hear; unknown listeners are an error.
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["2"], "silence": [glob]}, expect=400)
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["2"], "silence": ["wh_nope"]}, expect=400)

        cursor = self.call("GET", "/api/events?limit=1000")["cursor"]
        got = {}
        t = threading.Thread(target=lambda: got.update(self.call(
            "GET", f"/api/decisions/{d['id']}/wait?timeout=5&after={cursor}", actor="haiku")))
        t.start()
        other, many = self.create()["id"], {}
        watcher = threading.Thread(target=lambda: many.update(self.call(
            "GET", f"/api/watch?on={d['id']},{other}&types=decision.resolved&timeout=5&after={cursor}", actor="haiku")))
        watcher.start()
        time.sleep(0.3)
        # Fixing a typo: only the global webhook hears; the resumer's state stays as it was.
        silenced = self.call("POST", f"/api/decisions/{d['id']}/resolve",
                             {"selected": ["1"], "note": "fixed typo", "silence": [hook, "resumer", "poll:haiku"]})
        self.assertTrue(everyone.wait_for(2))
        time.sleep(0.3)
        self.assertEqual(len(mine.received), 1)
        self.assertEqual(silenced["resume_state"]["status"], "manual")
        self.assertTrue(t.is_alive(), "a silenced long-poller keeps waiting")
        ev = self.call("GET", f"/api/decisions/{d['id']}/events?types=decision.resolved")["events"][-1]
        self.assertEqual(ev["data"]["silenced"], [hook, "resumer", "poll:haiku"])
        # The next resolution reaches everyone again.
        again = self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["2"]}, actor="me")
        t.join()
        watcher.join()
        self.assertEqual(got["event"]["seq"], ev["seq"] + 1)
        self.assertEqual([e["seq"] for e in many["events"]], [ev["seq"] + 1], "nor does a wait on several")
        self.assertTrue(mine.wait_for(2))
        self.assertEqual(again["resume_state"]["status"], "pending")

    def test_resumer_resumes_catches_up_and_respects_manual(self):
        state = os.path.join(self.tmp, "state")
        out = os.path.join(self.tmp, "resumed.txt")
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_STATE_DIR": state,
                            "CLAUDE_CODE_SESSION_ID": "sess-123"}
        decide = lambda *a, **kw: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=work,
                                                  capture_output=True, text=True, **kw)
        # `decide create` inside Claude Code records the session automatically.
        did = decide("create", "--title", "Pick one", "-o", "A", "-o", "B", "-q").stdout.strip()
        d = self.call("GET", f"/api/decisions/{did}")
        self.assertEqual(d["resume"]["session_id"], "sess-123")
        self.assertEqual(os.path.realpath(d["resume"]["cwd"]), os.path.realpath(work))
        self.assertEqual(d["resume_state"]["status"], "armed")

        start = lambda: subprocess.Popen(
            [sys.executable, "-m", "decisions", "resumer", "run", "--command",
             f'echo "$RESUME_SESSION_ID|$PWD|$RESUME_PROMPT" >> {out}'],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        wait_status = lambda i, want: next((True for _ in range(100) if self.call(
            "GET", f"/api/decisions/{i}")["resume_state"]["status"] == want or time.sleep(0.1)), False)

        resumer = start()
        self.assertEqual(resumer.stdout.readline()[:10], "[resumer] ")
        time.sleep(0.3)
        self.assertTrue(self.call("GET", "/api/resumer")["online"])
        self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["2"], "note": "go"}, actor="me")
        self.assertTrue(wait_status(did, "finished"))
        line = open(out).read().strip()
        self.assertTrue(line.startswith("sess-123|"))
        self.assertIn("B. Note: go.", line)
        resumer.terminate(); resumer.wait()

        # Resolved while the resumer was down: picked up when it comes back.
        d2 = decide("create", "--title", "Second", "-o", "X", "-q").stdout.strip()
        d3 = decide("create", "--title", "Third", "-o", "Y", "-q").stdout.strip()
        self.call("POST", f"/api/decisions/{d2}/resolve", {"selected": ["1"]}, actor="me")
        self.call("POST", f"/api/decisions/{d3}/resolve", {"selected": ["1"]}, actor="me")
        self.assertEqual(self.call("GET", f"/api/decisions/{d2}")["resume_state"]["status"], "pending")
        # ...unless you already resumed it yourself.
        self.call("POST", f"/api/decisions/{d3}/resume-events", {"status": "manual"}, actor="me")
        resumer = start()
        self.assertTrue(wait_status(d2, "finished"))
        time.sleep(0.5)
        resumer.terminate(); resumer.wait()
        self.assertEqual(len(open(out).read().strip().splitlines()), 2)
        self.assertEqual(self.call("GET", f"/api/decisions/{d3}")["resume_state"]["status"], "manual")

    def test_a_live_session_is_found_by_its_registry_entry_or_command_line(self):
        from decisions import agents
        run = os.urandom(4).hex()  # processes are looked for on the whole machine, where another run of the tests may be
        home = os.path.join(self.tmp, "claude")
        os.makedirs(os.path.join(home, "sessions"))
        old = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = home
        procs = []
        try:
            self.assertIsNone(agents.live_session("sess-none"))
            # The desktop app's sessions are in Claude Code's list of running ones, which says whether they're
            # in the middle of a turn.
            procs.append(subprocess.Popen(["sleep", "30"]))
            entry = os.path.join(home, "sessions", f"{procs[-1].pid}.json")
            for status, busy in (("busy", True), ("idle", False), (None, None)):
                with open(entry, "w") as fh:
                    json.dump({"pid": procs[-1].pid, "sessionId": "sess-app", "entrypoint": "claude-desktop"}
                              | ({"status": status} if status else {}), fh)
                self.assertEqual(agents.live_session("sess-app"),
                                 {"pid": procs[-1].pid, "client": "the Claude desktop app", "busy": busy})
            # A process that names the session on its command line, and has an entry, goes by the entry.
            procs.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", f"--resume=sess-both-{run}"]))
            with open(os.path.join(home, "sessions", f"{procs[-1].pid}.json"), "w") as fh:
                json.dump({"pid": procs[-1].pid, "sessionId": f"sess-both-{run}", "entrypoint": "cli", "status": "idle"}, fh)
            for _ in range(50):
                if (found := agents.live_session(f"sess-both-{run}")) and found["busy"] is False:
                    break
                time.sleep(0.1)
            self.assertEqual(found, {"pid": procs[-1].pid, "client": "a terminal", "busy": False})
            # A command that a listed session runs itself may name the session, and isn't another copy of it.
            procs.append(subprocess.Popen(["/bin/sh", "-c", f"sleep 30 & sh -c 'sleep 30; :' x SID=sess-tool-{run}; :"],
                                          start_new_session=True))
            tool = procs[-1]
            self.addCleanup(lambda: subprocess.run(["pkill", "-g", str(tool.pid)]))
            for _ in range(50):
                if found := agents.live_session(f"sess-tool-{run}"):
                    break
                time.sleep(0.1)
            self.assertIsNone(found["busy"])
            with open(os.path.join(home, "sessions", f"{tool.pid}.json"), "w") as fh:
                json.dump({"pid": tool.pid, "sessionId": f"sess-tool-{run}", "entrypoint": "claude-desktop", "status": "idle"}, fh)
            self.assertEqual(agents.live_session(f"sess-tool-{run}"),
                             {"pid": tool.pid, "client": "the Claude desktop app", "busy": False})
            # An entry whose process has gone, or is another that got its pid, isn't a live session.
            with open(os.path.join(home, "sessions", "999999.json"), "w") as fh:
                json.dump({"pid": 999999, "sessionId": "sess-gone", "entrypoint": "cli"}, fh)
            with open(os.path.join(home, "sessions", "other.json"), "w") as fh:
                json.dump({"pid": procs[-1].pid, "sessionId": "sess-reused", "procStart": "Mon Jan  1 00:00:00 2001"}, fh)
            self.assertIsNone(agents.live_session("sess-gone"))
            self.assertIsNone(agents.live_session("sess-reused"))
            # Any process whose command line names the session, like `claude --resume=<id>`...
            procs.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", f"--resume=sess-term-{run}"]))
            for _ in range(50):
                if found := agents.live_session(f"sess-term-{run}"):
                    break
                time.sleep(0.1)
            self.assertEqual((found["pid"], found["busy"]), (procs[-1].pid, None))  # nothing says if it's mid-turn
            # ...but not one of the resumer's own: its runs and feedback forks name the session too.
            self.assertIsNone(agents.live_session(f"sess-term-{run}", besides=os.getpid()))
        finally:
            for p in procs:
                p.kill(); p.wait()
            if old is None:
                os.environ.pop("CLAUDE_CONFIG_DIR")
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = old

    def test_a_sessions_transcript_says_what_it_is_doing(self):
        from decisions import agents
        claude, codex = os.path.join(self.tmp, "claude-act"), os.path.join(self.tmp, "codex-act")
        os.makedirs(os.path.join(claude, "projects", "p"))
        os.makedirs(os.path.join(codex, "sessions", "2026", "12", "14"))
        a = lambda *blocks: {"type": "assistant", "timestamp": "2026-12-12T07:14:15.123Z", "message": {"content": list(blocks)}}
        u = lambda *blocks: {"type": "user", "message": {"content": list(blocks)}}
        bash = lambda i, cmd, **x: {"type": "tool_use", "id": i, "name": "Bash", "input": {"command": cmd} | x}
        result = lambda i, text="ok": {"type": "tool_result", "tool_use_id": i, "content": text}
        bg = lambda i, task, desc: [a(bash(i, "gh run watch", description=desc, run_in_background=True)),
                                    u(result(i, f"Command running in background with ID: {task}. Output is ..."))]
        lines = [a({"type": "text", "text": "Tagging beta1."}), *bg("b1", "k1", "Watch rc1"), *bg("b2", "k2", "Poll"),
                 *bg("b3", "k3", "Watch beta1"),
                 {"type": "queue-operation", "content": "<task-notification>\n<task-id>k1</task-id>\n"
                                                        "<tool-use-id>b1</tool-use-id>\n<status>completed</status>"},
                 a({"type": "tool_use", "id": "s1", "name": "TaskStop", "input": {"task_id": "k2"}}), u(result("s1")),
                 a(bash("f1", "ls")), u(result("f1")),
                 a({"type": "text", "text": "Waiting for beta1.\n\n\nThen stable."}),
                 a(bash("f2", "make release", description="Publish stable"))]
        with open(os.path.join(claude, "projects", "p", "sess-a.jsonl"), "w") as fh:
            fh.write("".join(json.dumps(x) + "\n" for x in lines) + "not json\n"
                     + json.dumps({"type": "cost-state", "timestamp": "2026-12-14T13:19:00Z"}) + "\n")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": claude, "CODEX_HOME": codex}):
            act = agents.activity("claude-code", "sess-a")
            self.assertEqual((act["said"], act["doing"], act["waiting"]),
                             ("Waiting for beta1.\nThen stable.", "Publish stable", ["Watch beta1"]))
            # When it last did something, not when the agent last wrote its bookkeeping to the file.
            self.assertEqual(act["at"], "2026-12-12T07:14:15Z")
            self.assertFalse(act["error"])
            # Another copy of the session, opened while this one runs, says it doesn't have its tasks: they still run.
            # The process that took the session up says so in its first seconds, and then they're gone.
            with open(os.path.join(claude, "projects", "p", "sess-a.jsonl"), "a") as fh:
                fh.write(json.dumps({"type": "queue-operation", "timestamp": "2026-12-12T08:00:00Z", "content":
                                     "<task-notification>\n<tool-use-id>b3</tool-use-id>\n<status>stopped</status>\n<summary>"
                                     "Background shell command didn't finish before the previous session ended</summary>"}) + "\n")
            waits = lambda since: agents.activity("claude-code", "sess-a", since)["waiting"]
            self.assertEqual(waits("2026-12-12T07:00:00Z"), ["Watch beta1"])
            self.assertEqual(waits("2026-12-12T07:59:58Z"), [])
            self.assertIsNone(agents.activity("claude-code", "elsewhere"))
            self.assertIsNone(agents.activity("claude-code", "../sess-a"))
            with open(os.path.join(codex, "sessions", "2026", "12", "14", "rollout-x-thr-a.jsonl"), "w") as fh:
                for x in [{"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                                "content": [{"type": "output_text", "text": "Running the tests."}]}},
                          {"type": "response_item", "payload": {"type": "function_call", "name": "shell", "call_id": "c1",
                                                                "arguments": json.dumps({"command": ["pytest", "-q"]})}}]:
                    fh.write(json.dumps(x) + "\n")
            act = agents.activity("codex", "thr-a")
            self.assertEqual((act["said"], act["doing"], act["waiting"]), ("Running the tests.", "pytest -q", []))

    def test_the_prompt_hook_holds_a_prompt_while_a_resume_runs_and_then_tells_what_it_did(self):
        from decisions import config, turns
        state, home = os.path.join(self.tmp, "state"), os.path.join(self.tmp, "claude-hook")
        with mock.patch.object(config, "STATE_DIR", state), mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
            os.environ.pop(turns.RUN_ENV, None)
            self.assertIsNone(turns.prompt_hook({"session_id": "s1", "prompt": "hi"}))
            # The resumer takes the session's lock; nobody else gets it while its run lives.
            self.assertTrue(turns.claim("s1", "D-1", "2026-12-11T10:00:00Z"))
            self.assertFalse(turns.claim("s1", "D-2", "2026-12-11T10:00:01Z"))
            run = subprocess.Popen(["sleep", "30"])
            try:
                turns.started("s1", run.pid, "/logs/D-1-5.log")
                held = turns.prompt_hook({"session_id": "s1", "prompt": "hi"})
                self.assertEqual(held["decision"], "block")
                self.assertIn(f"for D-1 (pid {run.pid}, since 2026-12-11T10:00:00Z, ", held["reason"])
                self.assertTrue(held["reason"].endswith("Follow the run in /logs/D-1-5.log."), held["reason"])
                # It says what the run is doing, from the session's transcript, and where to follow it.
                os.makedirs(os.path.join(home, "projects", "p"))
                with open(os.path.join(home, "projects", "p", "s1.jsonl"), "w") as fh:
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [
                        {"type": "text", "text": "Tagged beta1. Waiting for its runs."},
                        {"type": "tool_use", "id": "t1", "name": "Bash",
                         "input": {"command": "gh run watch 7", "description": "Wait for beta1's runs",
                                   "run_in_background": True}}]}}) + "\n")
                held = turns.prompt_hook({"session_id": "s1", "prompt": "hi"}, "http://decide:8787/")
                self.assertIn("ago: \u201cTagged beta1. Waiting for its runs.\u201d It waits on: Wait for beta1's runs.",
                              held["reason"])
                self.assertIn("Follow the run at http://decide:8787/s/s1 or in /logs/D-1-5.log.", held["reason"])
                # The run's own prompt goes through.
                with mock.patch.dict(os.environ, {turns.RUN_ENV: "1"}):
                    self.assertIsNone(turns.prompt_hook({"session_id": "s1"}))
                # Other sessions aren't held.
                self.assertIsNone(turns.prompt_hook({"session_id": "s2"}))
            finally:
                run.kill(); run.wait()
            # A lock whose run died is nobody's.
            self.assertIsNone(turns.holding("s1"))
            self.assertTrue(turns.claim("s1", "D-1", "2026-12-11T10:00:00Z"))
            turns.release("s1", {"id": "D-1", "prompt": "[decisions] D-1 was resolved", "log": "/logs/D-1-5.log",
                                 "output": "Renamed it."})
            self.assertIsNone(turns.holding("s1"))
            # A window open since before the run hears about it with its next prompt, once.
            with mock.patch.object(turns, "_window", return_value=(os.getpid(), time.time() - 60)):
                told = turns.prompt_hook({"session_id": "s1", "prompt": "next"})
                self.assertIn("[decisions] D-1 was resolved", told["hookSpecificOutput"]["additionalContext"])
                self.assertIn("Renamed it.", told["hookSpecificOutput"]["additionalContext"])
                self.assertIn("D-1", told["systemMessage"])
                self.assertIsNone(turns.prompt_hook({"session_id": "s1", "prompt": "again"}))
            # One opened after it read it from the transcript.
            with mock.patch.object(turns, "_window", return_value=(os.getpid(), time.time() + 1)):
                self.assertIsNone(turns.prompt_hook({"session_id": "s1", "prompt": "later"}))
            # Installing the hook keeps the user's own hooks and settings, and doesn't add it twice.
            os.makedirs(home, exist_ok=True)
            mine = {"hooks": [{"type": "command", "command": "my-hook"}]}
            with open(os.path.join(home, "settings.json"), "w") as fh:
                json.dump({"model": "opus", "hooks": {"UserPromptSubmit": [mine], "Stop": [mine]}}, fh)
            self.assertIsNone(turns.ensure_hook())
            self.assertIsNone(turns.ensure_hook())
            with open(os.path.join(home, "settings.json")) as fh:
                settings = json.load(fh)
            ups = settings["hooks"]["UserPromptSubmit"]
            self.assertEqual((settings["model"], settings["hooks"]["Stop"][0], len(ups), ups[0]), ("opus", mine, 3, mine))
            self.assertIn(turns.HOOK_MARK + "prompt", ups[1]["hooks"][0]["command"])
            # The one that waits to wake the session runs in the background: once per event that starts it.
            for wait in (ups[2], *settings["hooks"]["Stop"][1:], *settings["hooks"]["SessionStart"]):
                self.assertIn(turns.HOOK_MARK + "wake", wait["hooks"][0]["command"])
                self.assertTrue(wait["hooks"][0]["asyncRewake"])
            self.assertEqual((len(settings["hooks"]["Stop"]), len(settings["hooks"]["SessionStart"])), (2, 1))
            # `decide hook prompt` is what the hook runs.
            p = subprocess.run(["/bin/sh", "-c", ups[1]["hooks"][0]["command"]], input='{"session_id": "s9"}',
                               capture_output=True, text=True, cwd=ROOT, env=os.environ | {"PYTHONPATH": ROOT})
            self.assertEqual((p.returncode, p.stdout), (0, ""))
            self.assertIsNone(turns.remove_hook())
            with open(os.path.join(home, "settings.json")) as fh:
                self.assertEqual(json.load(fh), {"model": "opus", "hooks": {"UserPromptSubmit": [mine], "Stop": [mine]}})

    def _window(self, home, sid, args=(), **entry):
        """A process that Claude Code's list says has session `sid` open, running the hook that waits to be woken:
        (the process, a function that sets its entry). It writes what woke it to `<sid>-<pid>.woken`."""
        code = ("import os, subprocess, sys, time\n"
                "time.sleep(0.3)\n"
                "while True:\n"
                "    p = subprocess.run([sys.executable, '-m', 'decisions', 'hook', 'wake'], text=True, stderr=subprocess.PIPE,\n"
                "                       input='{\"session_id\": \"%s\"}')\n"
                "    if p.returncode != 2: time.sleep(60)\n"
                "    open('%s/%s-' + str(os.getpid()) + '.woken', 'a').write(p.stderr)\n") % (sid, self.tmp, sid)
        p = subprocess.Popen([sys.executable, "-c", code, *args], cwd=self.tmp,
                             env=os.environ | {"PYTHONPATH": ROOT, "CLAUDE_CONFIG_DIR": home,
                                               "DECISIONS_STATE_DIR": os.path.join(self.tmp, "state")})
        self.addCleanup(lambda: (p.kill(), p.wait()))
        def say(**change):
            entry.update(change)
            tmp = os.path.join(home, "sessions", f"{p.pid}.tmp")
            with open(tmp, "w") as fh:
                json.dump({"pid": p.pid, "sessionId": sid, "entrypoint": "claude-desktop", "version": "2.1.352",
                           "status": "idle", "startedAt": 1000, "statusUpdatedAt": time.time() * 1000} | entry, fh)
            os.replace(tmp, os.path.join(home, "sessions", f"{p.pid}.json"))
        say()
        return p, say

    def test_a_window_waits_for_the_resumer_only_where_the_user_can_see_a_turn(self):
        from decisions import config, turns
        home, state = os.path.join(self.tmp, "claude"), os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(home, "sessions"))
        def waits(sid):
            for _ in range(40):
                if found := turns.window(sid):
                    return found
                time.sleep(0.1)
        with mock.patch.object(config, "STATE_DIR", state), mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
            for sid in ("s-app", "s-print", "s-sdk", "s-old"):
                turns.know(sid)
            app, say = self._window(home, "s-app")
            self._window(home, "s-print", ["-p", "do it"])  # run in the app's shell: it goes by the app's name
            self._window(home, "s-sdk", entrypoint="sdk-ts")
            self._window(home, "s-old", version="2.1.200")
            self._window(home, "s-stranger")  # nothing of its in Decisions
            self.assertEqual(waits("s-app"), {"pid": app.pid, "client": "the Claude desktop app"})
            time.sleep(1)
            for sid in ("s-print", "s-sdk", "s-old", "s-stranger"):
                self.assertIsNone(turns.window(sid), sid)
            # Of two windows, the one used last.
            term, _ = self._window(home, "s-app", entrypoint="cli")
            for _ in range(40):
                if (found := turns.window("s-app"))["pid"] == term.pid:
                    break
                time.sleep(0.1)
            self.assertEqual(found, {"pid": term.pid, "client": "a terminal"})
            os.utime(turns._waiter("s-app", app.pid), (time.time() + 5,) * 2)
            self.assertEqual(turns.window("s-app")["pid"], app.pid)
            # It's handed the message, once, and waits again after.
            self.assertTrue(turns.wake("s-app", app.pid, "news"))
            woken = os.path.join(self.tmp, f"s-app-{app.pid}.woken")
            for _ in range(40):
                if os.path.exists(woken) and open(woken).read():
                    break
                time.sleep(0.1)
            self.assertEqual(open(woken).read().strip(), "news")
            # A window that didn't take its turn has no say in the run that takes over.
            turns.claim("s-app", "D-1", "2026-12-22T12:00:00Z")
            turns.in_window("s-app", {"pid": app.pid, "client": "the Claude desktop app"}, "/logs/a")
            self.assertEqual(turns.holding("s-app")["window"]["pid"], app.pid)
            turns.in_window("s-app", None, "/logs/a")
            with mock.patch.object(turns, "_window", return_value=(app.pid, 1.0)):
                self.assertIn("in the background", turns.prompt_hook({"session_id": "s-app"})["reason"])
            turns.release("s-app")
            # Nobody there to take it: it's taken back.
            self.assertFalse(turns.wake("s-old", 999999, "news", timeout=0.3))
            self.assertEqual([f for f in os.listdir(turns._dir("s-old")) if "message" in f], [])
            # What the turn's window says, and when it's over.
            now = time.time()
            for status, at, stands in (("idle", now - 5, "coming"), ("busy", now, "going"), ("waiting", now, "asks"),
                                       ("idle", now + 5, "over")):
                say(status=status, statusUpdatedAt=at * 1000)
                self.assertEqual(turns.turn("s-app", app.pid, now), stands)
            say(sessionId="another")
            self.assertEqual(turns.turn("s-app", app.pid, now), "closed")
            # A message too long for Claude Code to pass on says where the rest is.
            long = turns.wake_message("x" * 20000, "/logs/G-1-2.log")
            self.assertLess(len(long), 8000)
            self.assertIn("/logs/G-1-2.log", long)

    def test_resumer_wakes_a_session_in_the_window_it_is_open_in(self):
        sid = f"s-w-{uuid.uuid4()}"  # its own: a command naming it in another run of the tests would hold it up
        from decisions import config, turns
        home, state = os.path.join(self.tmp, "claude"), os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(home, "sessions")); os.makedirs(os.path.join(home, "projects", "p"))
        bin_ = os.path.join(self.tmp, "bin"); os.makedirs(bin_)
        with open(os.path.join(bin_, "claude"), "w") as fh:
            fh.write(f'#!/bin/sh\necho "$DECISION_ID" >> {self.tmp}/headless\n')
        os.chmod(os.path.join(bin_, "claude"), 0o755)
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_STATE_DIR": state, "CLAUDE_CONFIG_DIR": home, "DECISIONS_RESUME_WAIT_POLL": "0.3",
                            "DECISIONS_WINDOW_POLL": "0.1", "DECISIONS_RESUMER_BEAT": "0.3",
                            "PATH": bin_ + os.pathsep + os.environ["PATH"]}
        target = {"session_id": sid, "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        ids = [self.create(resume=target)["id"] for _ in range(4)]
        state_of = lambda i: self.call("GET", f"/api/decisions/{i}")["resume_state"]
        resolve = lambda i: self.call("POST", f"/api/decisions/{i}/resolve", {"selected": ["1"]}, actor="me")
        def until(what, timeout=15):
            end = time.time() + timeout
            while time.time() < end:
                if x := what():
                    return x
                time.sleep(0.05)
            self.fail([state_of(i) for i in ids])
        def wrote(text, **x):
            with open(os.path.join(home, "projects", "p", f"{sid}.jsonl"), "a") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}} | x) + "\n")
        resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run"], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: (resumer.terminate(), resumer.communicate(timeout=10)))
        with mock.patch.object(config, "STATE_DIR", state), mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
            resumer.stdout.readline()  # it has told the sessions here that may be woken to wait for it
            win, say = self._window(home, sid)
            until(lambda: turns.window(sid))
            resolve(ids[0])
            woken = os.path.join(self.tmp, f"{sid}-{win.pid}.woken")
            until(lambda: os.path.exists(woken) and f"[decisions] {ids[0]}" in open(woken).read())
            say(status="busy")
            st = until(lambda: state_of(ids[0])["status"] == "started" and state_of(ids[0]))
            self.assertEqual(st["detail"]["window"], {"pid": win.pid, "client": "the Claude desktop app"})
            # Its own prompts pass, the woken one among them; another window's wait, and say where the turn is.
            with mock.patch.object(turns, "_window", return_value=(win.pid, 1.0)):
                self.assertIsNone(turns.prompt_hook({"session_id": sid}))
            with mock.patch.object(turns, "_window", return_value=(1, 1.0)):
                self.assertIn("in the Claude desktop app, resumed for", turns.prompt_hook({"session_id": sid})["reason"])
            # It stops to ask the user something there: the page says so.
            say(status="waiting")
            until(lambda: (state_of(ids[0]).get("progress") or {}).get("asks_you"))
            say(status="busy"); wrote("Did it."); say(status="idle")
            st = until(lambda: state_of(ids[0])["status"] == "finished" and state_of(ids[0]))
            self.assertEqual(st["detail"]["output_tail"], "Did it.")
            until(lambda: turns.holding(sid) is None)
            # The window saw its own turn; another one hears of it.
            with mock.patch.object(turns, "_window", return_value=(win.pid, 1.0)):
                self.assertIsNone(turns.prompt_hook({"session_id": sid}))
            with mock.patch.object(turns, "_window", return_value=(1, 1.0)):
                self.assertIn("Did it.", turns.prompt_hook({"session_id": sid})["hookSpecificOutput"]["additionalContext"])
            # A turn that breaks off on the usage limit waits it out.
            until(lambda: turns.window(sid))
            resolve(ids[1])
            until(lambda: state_of(ids[1])["status"] == "started")
            wrote("You've hit your 5-hour limit · resets 4:50pm (Europe/Stockholm)", isApiErrorMessage=True); say(status="idle")
            until(lambda: (state_of(ids[1]).get("detail") or {}).get("limited_until"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "headless")))

    def _fake_claude(self):
        """A stand-in for `claude -p --input-format stream-json` in a directory for the PATH: it takes up what it's
        told each time its work comes to a next step (`step()`), saying so as the real one does, ends its turn once
        `<tmp>/end` exists, and runs until its input is closed. It notes each run and what it heard in it."""
        bin_ = os.path.join(self.tmp, "bin"); os.makedirs(bin_)
        with open(os.path.join(bin_, "claude"), "w") as fh:
            fh.write(f"""#!{sys.executable}
import json, os, sys, threading, time
a, tmp, inbox, eof = sys.argv[1:], {self.tmp!r}, [], threading.Event()
def read():
    for line in sys.stdin: inbox.append(json.loads(line))
    eof.set()
threading.Thread(target=read, daemon=True).start()
def out(**e): print(json.dumps(e), flush=True)
def hear():
    while inbox:
        m = inbox.pop(0)
        with open(tmp + "/heard", "a") as f: f.write(json.dumps([os.getpid(), m["message"]["content"]]) + "\\n")
        out(**m, isReplay=True)
with open(tmp + "/ran", "a") as f: f.write(str(os.getpid()) + "\\n")
while not inbox: time.sleep(0.02)
hear()
steps = 0
while True:
    out(type="assistant", message={{"content": [{{"type": "tool_use", "name": "Bash", "input": {{"description": "Run the tests"}}}}]}})
    while not os.path.exists(tmp + "/end"):
        if os.path.exists(f"{{tmp}}/step{{steps}}"):
            steps += 1; hear()
        time.sleep(0.02)
    out(type="assistant", message={{"content": [{{"type": "text", "text": "All done."}}]}})
    out(type="result", is_error=False, result="All done.")
    while not inbox and not eof.is_set(): time.sleep(0.02)
    if not inbox: break
    hear()
""")
        os.chmod(os.path.join(bin_, "claude"), 0o755)
        steps = iter(range(100))
        def step():
            open(os.path.join(self.tmp, f"step{next(steps)}"), "w").close()
        def lines(name):
            path = os.path.join(self.tmp, name)
            return [json.loads(x) for x in open(path)] if os.path.exists(path) else []
        return bin_, step, lines

    def _resumer(self, bin_, **more):
        """A resumer with its own state and Claude Code home, and what a test of it needs: (environment, a function
        that waits for something to be true)."""
        home, state = os.path.join(self.tmp, "claude"), os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(home, "sessions")); os.makedirs(os.path.join(home, "projects", "p"))
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")} | {
            "DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb", "DECISIONS_STATE_DIR": state,
            "CLAUDE_CONFIG_DIR": home, "DECISIONS_RESUME_WAIT_POLL": "0.2", "DECISIONS_WINDOW_POLL": "0.1",
            "DECISIONS_WINDOW_IDLE": "0.5", "DECISIONS_RESUMER_BEAT": "0.3",
            "PATH": bin_ + os.pathsep + os.environ["PATH"]} | more
        resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run"], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: (resumer.terminate(), resumer.communicate(timeout=10)))
        resumer.stdout.readline()
        def until(what, timeout=15):
            end = time.time() + timeout
            while time.time() < end:
                if x := what():
                    return x
                time.sleep(0.03)
            self.fail("it didn't happen")
        return home, state, until

    def test_what_comes_while_a_session_runs_in_the_background_reaches_that_run(self):
        sid = f"s-bg-{uuid.uuid4()}"  # its own: a command naming it in another run of the tests would hold it up
        from decisions import config, turns
        bin_, step, lines = self._fake_claude()
        target = {"session_id": sid, "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        a, b, c = (self.create(resume=target)["id"] for _ in range(3))
        home, state, until = self._resumer(bin_)
        get = lambda i: self.call("GET", f"/api/decisions/{i}")["resume_state"]
        resolve = lambda i: self.call("POST", f"/api/decisions/{i}/resolve", {"selected": ["1"]}, actor="me")
        heard = lambda: [text for _, text in lines("heard")]
        with mock.patch.object(config, "STATE_DIR", state), mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
            resolve(a)
            run = until(lambda: get(a)["status"] == "started" and get(a))["detail"]
            until(heard)
            # Two more, and what the user types in a window that has the session open, while it's in one step.
            resolve(b); resolve(c)
            for i in (b, c):
                st = until(lambda: get(i)["status"] == "waiting" and get(i))
                self.assertEqual((st["detail"]["told"]["id"], st["detail"]["told"]["pid"]), (a, run["pid"]))
                self.assertIn("hears it at its next step", st["detail"]["reason"])
            from decisions.cli import _summary
            self.assertIn("told the agent: ", _summary(self.call("GET", f"/api/decisions/{b}")))
            until(lambda: (turns.holding(sid) or {}).get("fed"))
            passed = turns.prompt_hook({"session_id": sid, "prompt": "Skip the docs"}, "http://decide:8787")
            self.assertEqual(passed["decision"], "block")
            self.assertTrue(passed["reason"].startswith("Passed on: your message went to this session's run in the background"))
            self.assertIn(f"http://decide:8787/s/{sid}", passed["reason"])
            # A command is the window's own, not something to tell the session.
            self.assertIn("wasn't sent", turns.prompt_hook({"session_id": sid, "prompt": "/compact"})["reason"])
            self.assertEqual(len(heard()), 1)
            step()
            until(lambda: len(heard()) == 4)
            for i in (b, c):  # all of it in the one step, by the one run
                st = until(lambda: get(i)["status"] == "started" and get(i))
                self.assertEqual((st["detail"]["with"], st["detail"]["pid"]), (a, run["pid"]))
                news = next(t for t in heard() if f"[decisions] {i} " in t)
                self.assertIn("This came while you were working", news)
                self.assertIn(f"decide get {i}", news)
            self.assertEqual(heard()[-1], "Skip the docs")
            # The pages show what the run is doing for each of them.
            with open(os.path.join(home, "projects", "p", f"{sid}.jsonl"), "w") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "On it."}]}}) + "\n")
            for i in (a, b, c):
                until(lambda: (get(i).get("progress") or {}).get("said") == "On it.")
            open(os.path.join(self.tmp, "end"), "w").close()
            for i in (a, b, c):
                st = until(lambda: get(i)["status"] == "finished" and get(i))
                self.assertEqual((st["detail"]["output_tail"], st["detail"]["exit_code"]), ("All done.", 0))
            self.assertEqual(len(lines("ran")), 1)
            until(lambda: turns.holding(sid) is None)
            # The log says in words what went on.
            with open(run["log"]) as fh:
                log = fh.read()
            self.assertIn("[Run the tests]\n", log)
            self.assertIn("> Skip the docs\n", log)
            self.assertIn("All done.\n", log)
            # The window hears of all of it with the next prompt there.
            with mock.patch.object(turns, "_window", return_value=(1, 1.0)):
                told = turns.prompt_hook({"session_id": sid, "prompt": "And?"})["hookSpecificOutput"]["additionalContext"]
            self.assertIn("Skip the docs", told)
            self.assertIn("All done.", told)

    def test_what_needs_more_than_a_run_may_do_waits_and_resumes_the_session_with_it(self):
        sid = f"s-perm-{uuid.uuid4()}"  # its own: a command naming it in another run of the tests would hold it up
        bin_, step, lines = self._fake_claude()
        target = {"session_id": sid, "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        a = self.create(resume=target | {"permissions": "acceptEdits"})["id"]
        b = self.create(resume=target | {"permissions": "acceptEdits", "allow": ["Bash(gh:*)"]})["id"]
        home, state, until = self._resumer(bin_)
        get = lambda i: self.call("GET", f"/api/decisions/{i}")["resume_state"]
        resolve = lambda i: self.call("POST", f"/api/decisions/{i}/resolve", {"selected": ["1"]}, actor="me")
        resolve(a)
        until(lambda: lines("heard"))
        resolve(b)
        st = until(lambda: get(b)["status"] == "waiting" and get(b))
        self.assertEqual(st["detail"]["behind"]["id"], a)
        self.assertIn("resumed after that, with the permissions set for this", st["detail"]["reason"])
        step(); time.sleep(0.5)
        self.assertEqual(len(lines("heard")), 1)
        open(os.path.join(self.tmp, "end"), "w").close()
        until(lambda: get(b)["status"] == "finished")
        self.assertEqual((get(a)["status"], len(lines("ran"))), ("finished", 2))
        from decisions import cli
        run = {"may": cli._may(target | {"allow": ["Bash(gh:*)"]})}
        for needs, state, ok in ((target, {"trigger": "decision.resolved"}, True),
                                 (target | {"allow": ["Bash(gh:*)"]}, {"trigger": "decision.told"}, True),
                                 (target | {"permissions": "auto"}, {"trigger": "decision.resolved"}, False),
                                 (target | {"add_dirs": ["/x"]}, {"trigger": "decision.resolved"}, False),
                                 (target, {"trigger": "permissions.allowed"}, False),
                                 (target, {"trigger": "goal.told", "permissions": [{"type": "permissions.allowed"}]}, False),
                                 (target, {"trigger": "permissions.declined"}, True)):
            self.assertEqual(cli._has_what_it_needs(run, needs, state), ok, (needs, state))

    def test_a_run_that_ends_without_hearing_something_leaves_it_to_the_next_one(self):
        from decisions import config, turns
        from decisions.feed import Feed
        state = os.path.join(self.tmp, "state")
        # A run that breaks off on what it's doing: it never takes up what it's told meanwhile.
        code = ("import json, sys, time; m = json.loads(sys.stdin.readline()); print(json.dumps(m), flush=True); "
                "sys.stdin.readline(); time.sleep(0.3); print('Killed'); sys.exit(3)")
        with mock.patch.object(config, "STATE_DIR", state):
            turns.claim("s1", "D-1", "2026-12-22T21:00:00Z")
            proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            with open(os.path.join(self.tmp, "log"), "w") as log:
                feed = Feed(proc, log, lambda f: turns.typed("s1", f.say))
                turns.started("s1", proc.pid, log.name, {"fed": True})
                first = feed.say("Go on.")
                ends = []
                follow = threading.Thread(target=lambda: ends.append(feed.follow()))
                follow.start()
                self.assertTrue(first.known.wait(10) and first.heard)
                self.assertIn("Passed on", turns.prompt_hook({"session_id": "s1", "prompt": "Wait"})["reason"])
                follow.join(10)
            self.assertEqual((ends, feed.output, len(feed.missed), feed.heard), ([3], "Killed\n", 1, ["Go on."]))
            self.assertIsNone(feed.say("Too late"))
            # Nor is it told what's typed once it takes no more: that stays in the window, which says so.
            with mock.patch.object(turns, "PASS_ON", 0.2), mock.patch.object(turns, "holding", return_value={
                    "id": "D-1", "since": "2026-12-22T21:00:00Z", "pid": os.getpid(), "fed": True}):
                self.assertIn("wasn't sent", turns.prompt_hook({"session_id": "s1", "prompt": "Late"})["reason"])
            self.assertEqual([f for f in os.listdir(turns._dir("s1")) if f.startswith("typed")], [])
            turns.release("s1", {"id": "D-1", "prompt": "Go on.", "log": "/l", "output": "Killed", "missed": feed.missed})
            with mock.patch.object(turns, "_window", return_value=(1, 1.0)):
                told = turns.prompt_hook({"session_id": "s1", "prompt": "Hi"})["hookSpecificOutput"]["additionalContext"]
            self.assertIn("the run ended before it heard it", told)
            self.assertTrue(told.endswith("Wait"))

    def test_a_run_takes_more_for_as_long_as_it_has_something_going(self):
        from decisions import feed as feeds
        proc = mock.Mock(stdin=mock.Mock())
        said = lambda **e: f._hear(e)
        f = feeds.Feed(proc, open(os.devnull, "w"))
        said(type="system", subtype="background_tasks_changed", tasks=[{"task_id": "a"}])
        said(type="result", result="Started it.")
        self.assertTrue(f.open)  # a subagent of its is still at work
        said(type="system", subtype="background_tasks_changed", tasks=[])
        self.assertTrue(f.open)  # a turn that hears of its end is about to start
        said(type="assistant", message={"content": [{"type": "text", "text": "It says pong."}]})
        said(type="result", result="It says pong.")
        self.assertFalse(f.open)
        proc.stdin.close.assert_called()
        self.assertEqual(f.output, "It says pong.")
        # One whose task ended without a turn following isn't kept open for good.
        f = feeds.Feed(proc, open(os.devnull, "w"))
        said(type="result", result="x") if f.tasks else None
        f.tasks = True
        said(type="result", result="x")
        with mock.patch.object(feeds, "SETTLE", 0):
            said(type="system", subtype="background_tasks_changed", tasks=[])
        self.assertFalse(f.open)
        # What it was told and hasn't taken up yet starts its next turn: it stays open for that.
        f = feeds.Feed(proc, open(os.devnull, "w"))
        f.say("More")
        said(type="result", result="x")
        self.assertTrue(f.open)
        # Unless it broke off: a usage limit, say.
        said(type="result", result="You've hit your limit", is_error=True)
        self.assertFalse(f.open)

    def test_news_reaches_an_open_session_in_the_middle_of_a_turn(self):
        sid = f"s-mid-{uuid.uuid4()}"  # its own: a command naming it in another run of the tests would hold it up
        from decisions import config, turns
        bin_, step, lines = self._fake_claude()
        target = {"session_id": sid, "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        a, b, c = (self.create(resume=target)["id"] for _ in range(3))
        home, state, until = self._resumer(bin_)
        get = lambda i: self.call("GET", f"/api/decisions/{i}")["resume_state"]
        resolve = lambda i: self.call("POST", f"/api/decisions/{i}/resolve", {"selected": ["1"]}, actor="me")
        with mock.patch.object(config, "STATE_DIR", state), mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
            win, say = self._window(home, sid, status="busy")
            woken = os.path.join(self.tmp, f"{sid}-{win.pid}.woken")
            read = lambda: open(woken).read() if os.path.exists(woken) else ""
            until(lambda: turns.window(sid))
            for i in (a, b, c):
                resolve(i)
            for i in (a, b, c):  # the user's own turn goes on, and hears of all three
                st = until(lambda: get(i)["status"] == "started" and get(i))
                self.assertEqual((st["detail"]["window"]["pid"], st["detail"]["during"]), (win.pid, True))
                until(lambda: f"[decisions] {i} " in read())
            self.assertIn("This came while you were working", read())
            # Its window can be typed in as usual, and it's all one turn, over for each when it ends.
            with mock.patch.object(turns, "_window", return_value=(win.pid, 1.0)):
                self.assertIsNone(turns.prompt_hook({"session_id": sid, "prompt": "x"}))
            say(status="idle"); time.sleep(0.2); say(status="busy")  # a message too late for it started the next
            time.sleep(0.6)
            self.assertEqual({get(i)["status"] for i in (a, b, c)}, {"started"})
            self.assertEqual(turns.holding(sid)["window"]["pid"], win.pid)
            say(status="idle")
            for i in (a, b, c):
                until(lambda: get(i)["status"] == "finished")
            until(lambda: turns.holding(sid) is None)
        self.assertEqual(lines("ran"), [])  # never beside it

    def test_an_answer_reaches_a_session_started_for_a_standard_while_it_runs(self):
        from decisions import cli, config, turns
        bin_, step, lines = self._fake_claude()
        gid, h = self.standard()
        self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": h, "condition": "breached", "checks": 1},
                  actor="resumer", expect=201)
        client, logs, runs = cli.Client(url=self.base, token="", actor="resumer"), tempfile.mkdtemp(dir=self.tmp), cli._Runs()
        get = lambda i: self.call("GET", f"/api/decisions/{i}")
        def until(what):
            deadline = time.time() + 15
            while not (found := what()) and time.time() < deadline:
                time.sleep(0.03)
            return found
        with mock.patch.object(config, "STATE_DIR", os.path.join(self.tmp, "state")), \
                mock.patch.object(cli, "RESUME_WAIT_POLL", 0.1), \
                mock.patch.object(cli.agents, "keep_awake", return_value=None), \
                mock.patch.object(cli.agents, "start_command", return_value="claude -p"), \
                mock.patch.dict(os.environ, {"PATH": bin_ + os.pathsep + os.environ["PATH"]}):
            session = threading.Thread(target=cli._start_one, daemon=True,
                                       args=(client, self.call("GET", f"/api/goals/{gid}"), logs, runs))
            session.start()
            self.assertTrue(until(lambda: lines("heard")))
            self.assertIn(f"standard {gid}", lines("heard")[0][1])
            sid = self.call("GET", f"/api/goals/{gid}")["standard"]["start"]["session_id"]
            d = self.call("POST", "/api/decisions", {"title": "Merge it?", "options": ["Yes"], "resume": {
                "session_id": sid, "cwd": self.tmp, "agent": "claude-code", "machine": "mb"}}, expect=201)["id"]
            self.call("POST", f"/api/decisions/{d}/resolve", {"selected": ["1"]}, actor="me")
            answer = threading.Thread(target=cli._resume_when_free, daemon=True, args=(
                client, cli._decision_wakeup(get(d)) | {"dirs": [], "reuse": True}, "false", logs, runs))
            answer.start()
            self.assertTrue(until(lambda: get(d)["resume_state"]["status"] == "waiting"))
            step()
            self.assertTrue(until(lambda: get(d)["resume_state"]["status"] == "started"))
            self.assertEqual(get(d)["resume_state"]["detail"]["with"], gid)
            open(os.path.join(self.tmp, "end"), "w").close()
            session.join(15); answer.join(15)
            self.assertFalse(session.is_alive() or answer.is_alive())
            self.assertEqual(get(d)["resume_state"]["status"], "finished")
            self.assertIsNone(turns.holding(sid))
        self.assertEqual(len(lines("ran")), 1)
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["standard"]["start"]["status"], "ended")

    def test_a_session_whose_window_closed_is_resumed_in_a_process_of_its_own(self):
        sid = f"s-w-{uuid.uuid4()}"  # its own: a command naming it in another run of the tests would hold it up
        from decisions import config, turns
        home, state = os.path.join(self.tmp, "claude"), os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(home, "sessions"))
        bin_ = os.path.join(self.tmp, "bin"); os.makedirs(bin_)
        with open(os.path.join(bin_, "claude"), "w") as fh:
            fh.write(f'#!/bin/sh\necho "$DECISION_ID" >> {self.tmp}/headless\n')
        os.chmod(os.path.join(bin_, "claude"), 0o755)
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_STATE_DIR": state, "CLAUDE_CONFIG_DIR": home, "DECISIONS_RESUME_WAIT_POLL": "0.3",
                            "DECISIONS_WINDOW_POLL": "0.1", "PATH": bin_ + os.pathsep + os.environ["PATH"]}
        target = {"session_id": sid, "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        a, b = (self.create(resume=target)["id"] for _ in range(2))
        state_of = lambda i: self.call("GET", f"/api/decisions/{i}")["resume_state"]
        def until(i, status):
            for _ in range(150):
                if (st := state_of(i))["status"] == status:
                    return st
                time.sleep(0.1)
            self.fail(st)
        resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run"], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: (resumer.terminate(), resumer.communicate(timeout=10)))
        with mock.patch.object(config, "STATE_DIR", state), mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
            resumer.stdout.readline()
            win, say = self._window(home, sid)
            for _ in range(50):
                if turns.window(sid):
                    break
                time.sleep(0.1)
            self.call("POST", f"/api/decisions/{a}/resolve", {"selected": ["1"]}, actor="me")
            until(a, "started")
            say(status="busy"); time.sleep(0.3)
            win.kill(); win.wait()
            self.assertEqual(until(a, "failed")["detail"]["error"],
                             "the Claude desktop app closed the session in the middle of the turn")
            self.call("POST", f"/api/decisions/{b}/resolve", {"selected": ["1"]}, actor="me")
            self.assertNotIn("window", until(b, "finished")["detail"])
        with open(os.path.join(self.tmp, "headless")) as fh:
            self.assertEqual(fh.read().split(), [b])

    def test_resumer_runs_one_turn_at_a_time_in_a_session_that_is_open_elsewhere(self):
        sid = f"sess-w-{uuid.uuid4()}"  # its own: a command naming it in another run of the tests would hold it up
        from decisions import config, turns
        home = os.path.join(self.tmp, "claude")
        os.makedirs(os.path.join(home, "sessions"))
        out = os.path.join(self.tmp, "resumed.txt")
        state = os.path.join(self.tmp, "state")
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_STATE_DIR": state, "CLAUDE_CONFIG_DIR": home,
                            "CLAUDE_CODE_SESSION_ID": sid, "DECISIONS_RESUME_WAIT_POLL": "0.3"}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                           capture_output=True, text=True)
        get = lambda i: self.call("GET", f"/api/decisions/{i}")
        def until(i, status, timeout=15):
            for _ in range(int(timeout * 10)):
                if get(i)["resume_state"]["status"] == status:
                    break
                time.sleep(0.1)
            return get(i)["resume_state"]
        def records():
            if not os.path.exists(out):
                return []
            with open(out) as fh:
                return [line.split("|", 1)[0] for line in fh.read().splitlines()]
        start = lambda cmd: subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run", "--command", cmd],
                                             env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        def app_entry(pid, status, entrypoint="claude-desktop"):
            with open(os.path.join(home, "sessions", f"{pid}.json"), "w") as fh:
                json.dump({"pid": pid, "sessionId": sid, "entrypoint": entrypoint, "status": status,
                           "startedAt": 1000}, fh)
        # The session is open in the desktop app, idle.
        app = subprocess.Popen(["sleep", "60"])
        app_entry(app.pid, "idle")
        resumer = start(f'echo "$DECISION_ID|$DECISIONS_RESUME_RUN" >> {out}; echo "did the thing"')
        try:
            resumer.stdout.readline()
            time.sleep(0.3)
            # Starting, the resumer put its prompt hook in Claude Code's settings.
            with open(os.path.join(home, "settings.json")) as fh:
                hook = json.load(fh)["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
            self.assertIn("-m decisions hook prompt", hook)
            d1 = decide("create", "--title", "Pick one", "-o", "A", "-o", "B", "-q").stdout.strip()
            self.call("POST", f"/api/decisions/{d1}/resolve", {"selected": ["2"], "note": "go"}, actor="me")
            # Open there but idle: resumed here all the same, and the run knows it's one of the resumer's.
            self.assertEqual(until(d1, "finished")["status"], "finished")
            with open(out) as fh:
                self.assertEqual(fh.read().splitlines(), [f"{d1}|1"])
            # What it did is kept for the open session, to hear with the next prompt there.
            with mock.patch.object(config, "STATE_DIR", state):
                self.assertIsNone(turns.holding(sid))
                with mock.patch.object(turns, "_window", return_value=(app.pid, 1.0)):
                    for _ in range(50):  # the resumer writes it down just after it reports the run finished
                        if told := turns.prompt_hook({"session_id": sid, "prompt": "hi"}):
                            break
                        time.sleep(0.1)
            context = told["hookSpecificOutput"]["additionalContext"]
            self.assertIn(f'[decisions] {d1} "Pick one" was resolved', context)
            self.assertIn("did the thing", context)

            # In the middle of a turn there: it waits, and says so.
            app_entry(app.pid, "busy")
            d2 = decide("create", "--title", "Second", "-o", "X", "-q").stdout.strip()
            self.call("POST", f"/api/decisions/{d2}/resolve", {"selected": ["1"]}, actor="me")
            st = until(d2, "waiting")
            self.assertEqual(st["detail"]["live"], {"pid": app.pid, "client": "the Claude desktop app", "busy": True})
            self.assertEqual(st["detail"]["reason"],
                             f"the session is in the middle of a turn in the Claude desktop app (pid {app.pid})")
            self.assertNotIn("prompt", st["detail"])
            self.assertIn(f"resume waits: the session is in the middle of a turn in the Claude desktop app",
                          decide("get", d2).stdout)
            self.assertEqual(self.call("GET", "/api/resumer/due?machine=mb")["due"],
                             [{"id": d2, "status": "waiting", "trigger": "decision.resolved",
                               "trigger_seq": st["trigger_seq"], "since": st["since"], "reason": st["detail"]["reason"],
                               "requested": False}])
            self.assertEqual(self.call("GET", "/api/resumer/due?machine=other")["due"], [])
            time.sleep(1)
            self.assertEqual(records(), [d1])
            # A restarted resumer picks it up again, without saying it twice.
            resumer.terminate(); resumer.wait()
            resumer = start(f'sleep 2; echo "$DECISION_ID|$DECISIONS_RESUME_RUN" >> {out}')
            resumer.stdout.readline()
            time.sleep(1.5)
            # The turn there ends: now it's resumed here, holding the session's lock while it runs, so a prompt
            # typed there is held until it's done.
            app_entry(app.pid, "idle")
            self.assertEqual(until(d2, "started")["status"], "started")
            with mock.patch.object(config, "STATE_DIR", state):
                self.assertEqual(turns.holding(sid)["id"], d2)
                self.assertEqual(turns.prompt_hook({"session_id": sid})["decision"], "block")
            # Another outcome for the same session while that run goes on waits for it, and says so.
            d3 = decide("create", "--title", "Third", "-o", "Y", "-q").stdout.strip()
            d5 = decide("create", "--title", "Fifth", "-o", "Y", "-q").stdout.strip()
            self.call("POST", f"/api/decisions/{d3}/resolve", {"selected": ["1"]}, actor="me")
            self.call("POST", f"/api/decisions/{d5}/resolve", {"selected": ["1"]}, actor="me")
            st = until(d3, "waiting")
            self.assertEqual(st["detail"]["behind"], {k: st["detail"]["behind"][k] for k in ("id", "pid", "since")})
            self.assertEqual(st["detail"]["behind"]["id"], d2)
            self.assertIn(f"{d2}'s resume of the same session is still running", st["detail"]["reason"])
            self.assertEqual(until(d5, "waiting")["detail"]["behind"]["id"], d2)
            self.assertEqual(until(d2, "finished", 10)["status"], "finished")
            # One of them goes next, and the other says it now waits for that one, not for the one that ended.
            deadline = time.time() + 5
            while "started" not in (get(d3)["resume_state"]["status"], get(d5)["resume_state"]["status"]):
                self.assertLess(time.time(), deadline)
                time.sleep(0.1)
            first, second = (d3, d5) if get(d3)["resume_state"]["status"] == "started" else (d5, d3)
            while get(second)["resume_state"]["detail"]["behind"]["id"] != first and time.time() < deadline:
                time.sleep(0.1)
            self.assertIn(f"{first}'s resume of the same session is still running",
                          get(second)["resume_state"]["detail"]["reason"])
            self.assertEqual(until(first, "finished", 10)["status"], "finished")
            self.assertEqual(until(second, "finished", 10)["status"], "finished")
            self.assertEqual(records(), [d1, d2, first, second])
            waits = [e for e in self.call("GET", f"/api/decisions/{d2}/events")["events"] if e["type"] == "resume.waiting"]
            self.assertEqual(len(waits), 1)
            self.assertEqual(self.call("GET", "/api/resumer/due?machine=mb")["due"], [])
            with mock.patch.object(config, "STATE_DIR", state):
                self.assertIsNone(turns.holding(sid))
            # Open somewhere that doesn't say whether it's mid-turn (a Codex session, say): not run beside it.
            # The state carries the message, for the user to paste there; marked resumed, it isn't run here.
            app.kill(); app.wait()
            app = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", f"--resume={sid}"])
            d4 = decide("create", "--title", "Fourth", "-o", "Y", "-q").stdout.strip()
            self.call("POST", f"/api/decisions/{d4}/resolve", {"selected": ["1"]}, actor="me")
            st = until(d4, "waiting")
            self.assertIsNone(st["detail"]["live"]["busy"])
            self.assertTrue(st["detail"]["prompt"].startswith(f'[decisions] {d4} "Fourth" was resolved'))
            self.call("POST", f"/api/decisions/{d4}/resume-events",
                      {"status": "manual", "trigger_seq": st["trigger_seq"]}, actor="me")
            app.kill(); app.wait()
            time.sleep(1.5)
            self.assertEqual((records(), get(d4)["resume_state"]["status"]), ([d1, d2, first, second], "manual"))
            # A session in `decide wait` hears the outcome there, so the resumer leaves it alone.
            d5 = decide("create", "--title", "Fifth", "-o", "Z", "-q").stdout.strip()
            waiter = subprocess.Popen([sys.executable, "-m", "decisions", "wait", d5], env=env,
                                      stdout=subprocess.PIPE, text=True)
            for _ in range(50):
                if any(x["kind"] == "long-poll" for x in self.call("GET", f"/api/decisions/{d5}/listeners")["listeners"]):
                    break
                time.sleep(0.1)
            self.call("POST", f"/api/decisions/{d5}/resolve", {"selected": ["1"]}, actor="me")
            self.assertEqual(waiter.communicate(timeout=15)[0].splitlines()[0], "event: decision.resolved")
            self.assertEqual(until(d5, "skipped")["status"], "skipped")
        finally:
            app.kill(); app.wait()
            resumer.terminate(); resumer.wait()

    def test_resumer_waits_for_codex_writer_and_retries_a_startup_conflict(self):
        import fcntl
        sid = str(uuid.uuid4())  # its own: a command naming it in another run of the tests would hold it up
        locks = os.path.join(self.tmp, "thread-writer-locks")
        os.mkdir(locks)
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_STATE_DIR": os.path.join(self.tmp, "state"), "CODEX_HOME": self.tmp,
                            "DECISIONS_RESUME_WAIT_POLL": "0.2"}
        cmd = ('if mkdir first; then echo "Error: thread/resume: thread/resume failed: thread '
               '$RESUME_SESSION_ID already has an active writer (code -32600)"; exit 1; fi; echo resumed')
        resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run", "--command", cmd],
                                   env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            resumer.stdout.readline()
            did = subprocess.run([sys.executable, "-m", "decisions", "create", "--title", "Pick", "-o", "A",
                                  "--agent", "codex", "--session", sid, "-q"], env=env, cwd=self.tmp,
                                 capture_output=True, text=True, check=True).stdout.strip()
            path = f"/api/decisions/{did}"
            def until(status):
                for _ in range(150):
                    state = self.call("GET", path)["resume_state"]
                    if state["status"] == status:
                        return state["detail"]
                    time.sleep(0.1)
                self.fail(state)
            with open(os.path.join(locks, sid + ".lock"), "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.call("POST", path + "/resolve", {"selected": ["1"]}, actor="me")
                detail = until("waiting")
                self.assertEqual(detail["live"]["client"], "Codex")
                self.assertIn(did, detail["prompt"])
                self.assertFalse(os.path.exists(os.path.join(self.tmp, "first")))
            until("finished")
            types = [e["type"] for e in self.call("GET", path + "/events")["events"]
                     if e["type"].startswith("resume.")]
            self.assertEqual(types, ["resume.waiting", "resume.started", "resume.waiting",
                                     "resume.started", "resume.finished"])
        finally:
            resumer.terminate()
            resumer.communicate(timeout=10)

    def test_resumer_queues_once_when_an_open_codex_thread_becomes_idle(self):
        import fcntl
        from decisions import agents
        sid = "01a29902-19dc-7261-8e4c-3ee1a145fcd1"
        target = {"agent": "codex", "session_id": sid, "machine": "mb", "cwd": self.tmp}
        locks = os.path.join(self.tmp, "thread-writer-locks")
        sessions = os.path.join(self.tmp, "sessions", "2026", "12", "21")
        os.makedirs(sessions)
        os.mkdir(locks)
        transcript = os.path.join(sessions, f"rollout-{sid}.jsonl")
        def record(kind, **payload):
            with open(transcript, "a") as fh:
                print(json.dumps({"type": kind, "payload": payload}), file=fh)
        record("turn_context", cwd=self.tmp)
        record("event_msg", type="task_started")
        cmd = os.path.join(self.tmp, "codex")
        with open(cmd, "w") as fh:
            print(f"#!{sys.executable}\nimport sys, json\n"
                  "with open('calls', 'a') as f: print(json.dumps(sys.argv[1:]), file=f)", file=fh)
        os.chmod(cmd, 0o755)
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_STATE_DIR": os.path.join(self.tmp, "state"), "CODEX_HOME": self.tmp,
                            "PATH": self.tmp + os.pathsep + os.environ["PATH"], "DECISIONS_RESUME_WAIT_POLL": "0.2"}
        resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run"], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            resumer.stdout.readline()
            did = self.create(resume=target)["id"]
            path = f"/api/decisions/{did}"
            def until(status):
                for _ in range(100):
                    st = self.call("GET", path)["resume_state"]
                    if st["status"] == status:
                        return st
                    time.sleep(0.1)
                self.fail(st)
            with open(os.path.join(locks, sid + ".lock"), "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.call("POST", path + "/resolve", {"selected": ["1"]}, actor="me")
                self.assertTrue(until("waiting")["detail"]["awaiting_idle"])
                self.assertFalse(os.path.exists(os.path.join(self.tmp, "calls")))
                record("event_msg", type="task_complete")
                until("queued")
                self.assertEqual(self.call("GET", "/api/resumer/due?machine=mb")["due"], [])
                with open(os.path.join(self.tmp, "calls")) as fh:
                    args, = map(json.loads, fh)
                self.assertEqual(args[:4], ["queue", "--thread", sid, "--message"])
                self.assertIn(did, args[4])
                with mock.patch.dict(os.environ, CODEX_HOME=self.tmp):
                    self.assertTrue(agents.codex_idle(target))
                    self.assertIsNone(agents.codex_idle(target | {"cwd": sessions}))
                    self.assertIsNone(agents.codex_idle(target | {"permissions": "read-only"}))
                    record("event_msg", type="task_started")
                    self.assertFalse(agents.codex_idle(target))
        finally:
            resumer.terminate()
            resumer.communicate(timeout=10)

    def test_codex_queue_retries_only_the_report_and_falls_back_on_rejection(self):
        from decisions import cli
        wake = {"resume": {"session_id": "thread", "cwd": self.tmp}, "prompt": "hello", "id": "G-1",
                "state": {"trigger_seq": 8}, "path": "/api/goals/G-1"}
        client = mock.Mock()
        with mock.patch.object(cli.subprocess, "run") as run, mock.patch.object(cli, "RESUME_WAIT_POLL", 0):
            run.return_value.returncode = 1
            self.assertFalse(cli._queue_codex(client, wake))
            client.request.assert_not_called()
            run.reset_mock()
            run.return_value.returncode = 0
            state = {"id": "G-1", "steward_state": {"trigger_seq": 8, "status": "waiting"}}
            client.request.side_effect = [cli.Unreachable("offline"), state, {}]
            self.assertTrue(cli._queue_codex(client, wake))
            run.assert_called_once()
            client.request.assert_called_with("POST", "/api/goals/G-1/resume-events",
                                              {"trigger_seq": 8, "status": "queued"})
            client.request.side_effect = None
            run.side_effect = subprocess.TimeoutExpired("codex", 30)
            self.assertTrue(cli._queue_codex(client, wake))
            self.assertEqual(client.request.call_args.args[2]["status"], "failed")

    def test_an_agents_usage_limit_says_when_it_resets(self):
        from zoneinfo import ZoneInfo
        from decisions import agents
        sthlm = ZoneInfo("Europe/Stockholm")
        now = datetime(2026, 12, 11, 14, 53, tzinfo=sthlm).timestamp()
        at = lambda out: (lambda t: t and datetime.fromtimestamp(t, sthlm).strftime("%m-%d %H:%M"))(
            agents.usage_limit(out, now))
        # Claude Code says when, in a time zone.
        self.assertEqual(at("Merged FIB-1752.\n\nYou've hit your 5-hour limit · resets 4:50pm (Europe/Stockholm)"),
                         "12-11 16:50")
        self.assertEqual(at("You've hit your 5-hour limit · resets 2pm (Europe/Stockholm)"), "12-12 14:00")
        self.assertEqual(at("You've hit your limit · resets 3am (America/New_York)"), "12-12 09:00")
        self.assertEqual(at("You've hit your weekly limit · resets Dec 15, 9am (Europe/Stockholm)"), "12-15 09:00")
        self.assertEqual(agents.usage_limit("Claude AI usage limit reached|1797000000", now), 1797000000)
        # Codex says how long, or until when.
        self.assertEqual(at("You've hit your usage limit. Upgrade to Pro or try again in 2 hours 5 minutes."),
                         "12-11 16:58")
        self.assertEqual(at("You've hit your usage limit. Try again at 4:05 PM."), "12-11 16:05")
        # Not saying when: half an hour.
        self.assertEqual(at("You've hit your limit"), "12-11 15:23")
        # Only the end of the output counts: an agent talking about limits earlier didn't stop on one.
        self.assertIsNone(agents.usage_limit("You've hit your limit · resets 4pm" + "\nmore work" * 100, now))
        self.assertIsNone(agents.usage_limit("all done", now))
        # A resumed run lets the subagents it started finish; the resumer's own environment can say otherwise.
        self.assertEqual(agents.RUN_ENV, {"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0"})
        # On a Mac, the machine stays awake while a run lives; elsewhere nothing is started.
        with mock.patch.object(agents.sys, "platform", "darwin"), \
                mock.patch.object(agents.shutil, "which", return_value="/usr/bin/caffeinate"), \
                mock.patch.object(agents.subprocess, "Popen") as popen:
            agents.keep_awake(4242)
        self.assertEqual(popen.call_args[0][0], ["/usr/bin/caffeinate", "-i", "-s", "-w", "4242"])
        with mock.patch.object(agents.sys, "platform", "linux"):
            self.assertIsNone(agents.keep_awake(4242))

    def test_resumer_waits_out_an_agents_usage_limit_and_then_runs_it_again(self):
        out, state = os.path.join(self.tmp, "resumed.txt"), os.path.join(self.tmp, "state")
        tripped = os.path.join(self.tmp, "tripped")
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_STATE_DIR": state,
                            "DECISIONS_MACHINE": "mb", "DECISIONS_RESUME_WAIT_POLL": "0.3",
                            "DECISIONS_LIMIT_GRACE": "0"}
        env.pop("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", None)
        def create(session, title):
            return subprocess.run([sys.executable, "-m", "decisions", "create", "--title", title, "-o", "A", "-q"],
                                  env=env | {"CLAUDE_CODE_SESSION_ID": session}, cwd=self.tmp, capture_output=True,
                                  text=True).stdout.strip()
        get = lambda i: self.call("GET", f"/api/decisions/{i}")["resume_state"]
        def until(i, ok, timeout=20):
            for _ in range(int(timeout * 10)):
                if ok(st := get(i)):
                    return st
                time.sleep(0.1)
            self.fail(f"{i}: {get(i)}")
        # The first run stops on the usage limit, which resets in 3 seconds; after that runs go through.
        cmd = (f'if mkdir {tripped} 2>/dev/null; then echo "Working on it."; '
               f'echo "You\'ve hit your usage limit. Try again in 3 seconds."; exit 1; fi; '
               f'echo "$DECISION_ID|$CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS" >> {out}')
        resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run", "--command", cmd], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            resumer.stdout.readline()
            d1, d2 = create("sess-a", "First"), create("sess-b", "Second")
            self.call("POST", f"/api/decisions/{d1}/resolve", {"selected": ["1"]}, actor="me")
            # Not failed: it waits for the limit to reset, and says when.
            st = until(d1, lambda s: s["status"] == "waiting")
            self.assertIn("the claude-code usage limit is reached; it's resumed when the limit resets, at",
                          st["detail"]["reason"])
            self.assertEqual(st["detail"]["exit_code"], 1)
            self.assertIn("You've hit your usage limit", st["detail"]["output_tail"])
            self.assertTrue(st["detail"]["limited_until"].endswith("Z"))
            # Another session of the same agent doesn't try meanwhile: it would only hit the limit too.
            self.call("POST", f"/api/decisions/{d2}/resolve", {"selected": ["1"]}, actor="me")
            st2 = until(d2, lambda s: s["status"] == "waiting")
            self.assertEqual(st2["detail"]["reason"], st["detail"]["reason"])
            self.assertIn(f"resume waits: {st['detail']['reason']}",
                          subprocess.run([sys.executable, "-m", "decisions", "get", d2], env=env, capture_output=True,
                                         text=True).stdout)
            # Once it resets, both run, and their subagents may finish.
            until(d1, lambda s: s["status"] == "finished")
            until(d2, lambda s: s["status"] == "finished")
            with open(out) as fh:
                self.assertEqual(sorted(fh.read().splitlines()), sorted([f"{d1}|0", f"{d2}|0"]))
            types = [e["type"] for e in self.call("GET", f"/api/decisions/{d1}/events")["events"]
                     if e["type"].startswith("resume.")]
            self.assertEqual(types, ["resume.started", "resume.waiting", "resume.started", "resume.finished"])
            self.assertNotIn("resume.failed", [e["type"] for e in self.call("GET", f"/api/decisions/{d2}/events")["events"]])
        finally:
            resumer.terminate(); resumer.wait()

    def test_resumer_picks_up_news_it_missed_and_resumes_again_when_asked(self):
        out, state = os.path.join(self.tmp, "resumed.txt"), os.path.join(self.tmp, "state")
        failing = os.path.join(self.tmp, "failing")
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_STATE_DIR": state,
                            "DECISIONS_MACHINE": "mb", "CLAUDE_CODE_SESSION_ID": "sess-m",
                            "DECISIONS_RESUME_WAIT_POLL": "0.3", "DECISIONS_RESUMER_BEAT": "0.5",
                            "DECISIONS_SWEEP_GRACE": "1"}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                           capture_output=True, text=True)
        get = lambda i: self.call("GET", f"/api/decisions/{i}")["resume_state"]
        def until(i, ok, timeout=20):
            for _ in range(int(timeout * 10)):
                if ok(st := get(i)):
                    return st
                time.sleep(0.1)
            self.fail(f"{i}: {get(i)}")
        def lines():
            with open(out) as fh:
                return fh.read().splitlines()
        cmd = f'sleep 1; [ -e {failing} ] && exit 3; echo "$DECISION_ID|$DECISION_EVENT" >> {out}'
        start = lambda: subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run", "--command", cmd],
                                         env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        # News the feed never brought: the resumer's cursor is already past it (the connection dropped, say).
        d1 = decide("create", "--title", "Missed", "-o", "A", "-q").stdout.strip()
        self.call("POST", f"/api/decisions/{d1}/resolve", {"selected": ["1"]}, actor="me")
        os.makedirs(state, exist_ok=True)
        cfg = self.call("GET", "/api/config")
        with open(os.path.join(state, "resumer.cursor"), "w") as fh:
            fh.write(f"{cfg['cursor']} {cfg['log']}")
        self.assertEqual(self.call("GET", "/api/resumer/due?machine=mb")["due"][0]["id"], d1)
        self.assertEqual(self.call("GET", "/api/resumer/due?machine=other")["due"], [])
        resumer = start()
        try:
            resumer.stdout.readline()
            until(d1, lambda s: s["status"] == "finished")
            self.assertEqual(lines(), [f"{d1}|decision.resolved"])
            # News for a decision whose last news is still being told isn't dropped: it's told right after.
            d2 = decide("create", "--title", "Twice", "-o", "A", "-q").stdout.strip()
            self.call("POST", f"/api/decisions/{d2}/resolve", {"selected": ["1"]}, actor="me")
            until(d2, lambda s: s["status"] == "started")
            self.call("POST", f"/api/decisions/{d2}/comments", {"text": "Also do the docs."}, actor="me", expect=201)
            until(d2, lambda s: s["trigger"] == "decision.told" and s["status"] == "finished")
            self.assertEqual(lines()[1:], [f"{d2}|decision.resolved", f"{d2}|decision.told"])

            # A resume that failed runs again when you ask for it, with the same news.
            open(failing, "w").close()
            d3 = decide("create", "--title", "Flaky", "-o", "A", "-q").stdout.strip()
            self.assertIn("nothing to tell it", self.call("POST", f"/api/decisions/{d3}/resume-events",
                                                          {"status": "requested"}, expect=409)["error"])
            self.call("POST", f"/api/decisions/{d3}/resolve", {"selected": ["1"]}, actor="me")
            st = until(d3, lambda s: s["status"] == "failed")
            self.assertIn(f"`decide resume {d3}` runs it again", decide("get", d3).stdout)
            self.assertIn("newer news", self.call("POST", f"/api/decisions/{d3}/resume-events",
                                                  {"status": "requested", "trigger_seq": st["trigger_seq"] - 1},
                                                  expect=409)["error"])
            os.remove(failing)
            said = decide("resume", d3.lower(), "--note", "the limit reset")
            self.assertEqual(said.returncode, 0, said.stderr)
            self.assertIn(f"{d3}: the claude-code session sess-m is resumed again with decision.resolved, by the "
                          f"resumer on mb within 0.5s", said.stdout)
            st = until(d3, lambda s: s["status"] == "finished")
            self.assertEqual(st["trigger_seq"], until(d3, bool)["trigger_seq"])
            self.assertEqual(lines()[-1], f"{d3}|decision.resolved")
            asked = [e for e in self.call("GET", f"/api/decisions/{d3}/events")["events"]
                     if e["type"] == "resume.requested"]
            self.assertEqual([(e["actor"], e["data"]) for e in asked],
                             [("claude-code", {"trigger_seq": st["trigger_seq"], "note": "the limit reset"})])
            # One that finished can be told again too; one being told right now can't.
            self.call("POST", f"/api/decisions/{d3}/resume-events", {"status": "requested"}, actor="me")
            self.assertTrue(get(d3)["requested"])
            until(d3, lambda s: s["status"] == "started")
            self.assertIn("right now", self.call("POST", f"/api/decisions/{d3}/resume-events",
                                                 {"status": "requested"}, expect=409)["error"])
            until(d3, lambda s: s["status"] == "finished")
            self.assertEqual(lines()[-2:], [f"{d3}|decision.resolved"] * 2)
        finally:
            resumer.terminate(); resumer.wait()

    def test_resumer_reads_a_new_event_log_from_the_start(self):
        state = os.path.join(self.tmp, "state")
        os.makedirs(state)
        out = os.path.join(self.tmp, "resumed.txt")
        cursor_file = os.path.join(state, "resumer.cursor")
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_STATE_DIR": state,
                            "CLAUDE_CODE_SESSION_ID": "sess-1"}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                           capture_output=True, text=True).stdout.strip()
        cfg = self.call("GET", "/api/config")
        first = self.call("GET", "/api/events?after=0&limit=1")["events"]
        self.assertEqual(cfg["log"], first[0]["hash"] if first else None)

        def resumed_from(saved: str, did: str):
            """Resolve `did` while the resumer is down, with `saved` as its cursor file: is it resumed?"""
            self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["1"]}, actor="me")
            with open(cursor_file, "w") as fh:
                fh.write(saved)
            resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run", "--command",
                                        f'echo "$DECISION_ID" >> {out}'],
                                       env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                head = resumer.stdout.readline() + resumer.stdout.readline()
                for _ in range(100):
                    if self.call("GET", f"/api/decisions/{did}")["resume_state"]["status"] == "finished":
                        break
                    time.sleep(0.1)
            finally:
                resumer.terminate(); resumer.wait(); resumer.stdout.close()
            return head, did in (open(out).read().split() if os.path.exists(out) else [])

        # A cursor past the server's latest event, from a file that doesn't name its log (an older resumer's).
        a, b, c = (decide("create", "--title", t, "-o", "X", "-q") for t in "ABC")
        head, resumed = resumed_from("164000", a)
        self.assertIn("warning: saved cursor 164000 doesn't belong", head)
        self.assertTrue(resumed)
        seq, log = open(cursor_file).read().split()
        self.assertEqual(log, self.call("GET", "/api/config")["log"])
        # A cursor saved against another log, even one that's behind this one's latest event.
        head, resumed = resumed_from(f"{int(seq)} 0000feed", b)
        self.assertIn("is a different one", head)
        self.assertTrue(resumed)
        # The same log: nothing to warn about, and what it handled already isn't handled again.
        seq, log = open(cursor_file).read().split()
        head, resumed = resumed_from(f"{seq} {log}", c)
        self.assertNotIn("warning", head)
        self.assertTrue(resumed)
        self.assertEqual(open(out).read().split(), [a, b, c])

    def test_the_resumer_service_runs_with_the_path_it_was_installed_from(self):
        from decisions.cli import _service_env
        env = _service_env("/x/bin/decide", None, path="/home/u/.docker/bin:relative::/usr/bin")
        self.assertEqual(env["PATH"], "/x/bin:/home/u/.docker/bin:/usr/bin:/usr/local/bin:/opt/homebrew/bin:/bin")
        # fnm's per-shell directory is swapped for the alias it links to, and dropped once it's gone.
        shells = os.path.join(self.tmp, "fnm_multishells")
        alias = os.path.join(self.tmp, "fnm", "aliases", "default")
        os.makedirs(os.path.join(alias, "bin"))
        os.makedirs(shells)
        os.symlink(alias, os.path.join(shells, "123_456"))
        env = _service_env(path=f"{shells}/123_456/bin:{shells}/999_1/bin:/usr/bin")
        self.assertEqual(env["PATH"].split(":")[:2], [os.path.join(alias, "bin"), "/usr/bin"])

    def test_a_resumed_session_reaches_its_worktrees_and_added_directories(self):
        from decisions import agents
        from decisions.cli import _resume_dirs
        proj, tree, notes = (os.path.join(os.path.realpath(self.tmp), n) for n in ("proj", "proj-wt", "notes"))
        os.makedirs(proj)
        os.makedirs(notes)
        git = lambda *a: subprocess.run(["git", "-C", proj, *a], check=True, capture_output=True)
        git("init", "-q")
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "first")
        git("worktree", "add", "-q", tree)
        state, out = os.path.join(self.tmp, "state"), os.path.join(self.tmp, "dirs.txt")
        env = {k: v for k, v in os.environ.items() if k not in ("CODEX_THREAD_ID", "DECISIONS_SESSION_ID")}
        env |= {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_STATE_DIR": state,
                "CLAUDE_CODE_SESSION_ID": "sess-w"}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=proj,
                                        capture_output=True, text=True)
        p = run("create", "--title", "Which?", "-o", "A", "-o", "B", "-q", "--add-dir", "../notes")
        self.assertEqual(p.returncode, 0, p.stderr)
        did = p.stdout.strip()
        d = self.call("GET", f"/api/decisions/{did}")
        self.assertEqual(d["resume"]["add_dirs"], [notes])
        self.assertIn(f"--add-dir {notes}", d["resume_command"])  # the GUI's "Copy resume command"
        # The resumer adds the project's other worktrees to what was recorded, and leaves out the cwd itself.
        real = os.path.realpath
        self.assertEqual([real(x) for x in _resume_dirs(d["resume"])], [real(notes), real(tree)])
        cmd = agents.resume_command("claude-code", None, [notes, "/a b"])
        self.assertTrue(cmd.endswith(f"--allowedTools \"Bash(decide:*)\" --add-dir {notes} --add-dir '/a b'"), cmd)
        codex = agents.resume_command("codex", None, ["/x"])
        self.assertIn("""-c 'sandbox_workspace_write.writable_roots=["/x"]' "$RESUME_SESSION_ID\"""", codex)
        self.assertNotIn("{dirs}", agents.resume_command("claude-code"))
        # A custom command gets them in $RESUME_ADD_DIRS.
        resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run", "--command",
                                    f'echo "$RESUME_ADD_DIRS" > {out}'], env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True)
        try:
            resumer.stdout.readline()
            time.sleep(0.3)
            self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["1"]}, actor="me")
            for _ in range(100):
                if self.call("GET", f"/api/decisions/{did}")["resume_state"]["status"] == "finished":
                    break
                time.sleep(0.1)
            with open(out) as fh:
                self.assertEqual([real(x) for x in fh.read().strip().split(os.pathsep)], [real(notes), real(tree)])
        finally:
            resumer.terminate()
            resumer.wait(10)
        # decide edit replaces or forgets them; a bad list is refused.
        other = run("create", "--title", "Next?", "-o", "A", "-q").stdout.strip()
        self.assertNotIn("add_dirs", self.call("GET", f"/api/decisions/{other}")["resume"])
        self.assertEqual(run("edit", other, "--add-dir", tree).returncode, 0)
        self.assertEqual(self.call("GET", f"/api/decisions/{other}")["resume"]["add_dirs"], [tree])
        self.assertEqual(run("edit", other, "--no-add-dirs").returncode, 0)
        self.assertNotIn("add_dirs", self.call("GET", f"/api/decisions/{other}")["resume"])
        self.call("PATCH", f"/api/decisions/{other}", {"resume": {"session_id": "s", "agent": "claude-code",
                                                                   "machine": "m", "add_dirs": "/x"}}, expect=400)
        # A goal's proof: flagging it ready from the same session keeps the directories given with the proof.
        gid = self.call("POST", "/api/goals", {"title": "Ship it"}, expect=201)["id"]
        p = run("goal", "proof", gid, "--command", "true", "--success", "it ships", "--add-dir", notes)
        self.assertEqual(p.returncode, 0, p.stderr)
        proof = self.call("GET", f"/api/goals/{gid}")["proof"]
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": proof["hash"]}, actor="me", expect=200)
        p = run("goal", "ready", gid, "--note", "done")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["steward"]["add_dirs"], [notes])

    def test_a_resumed_session_has_the_permissions_it_had(self):
        from decisions import agents
        claude, codex = os.path.join(self.tmp, "claude"), os.path.join(self.tmp, "codex")
        os.makedirs(os.path.join(claude, "projects", "-proj"))
        with open(os.path.join(claude, "projects", "-proj", "sess-p.jsonl"), "w") as fh:
            fh.write('{"type":"user","permissionMode":"default"}\n{"type":"assistant"}\n'
                     '{"type":"user","permissionMode":"bypassPermissions"}\n{"type":"assistant"}\n')
        os.makedirs(os.path.join(codex, "sessions", "2026", "12", "01"))
        with open(os.path.join(codex, "sessions", "2026", "12", "01", "rollout-2026-12-01T08-00-00-thr-p.jsonl"),
                  "w") as fh:
            fh.write('{"type":"turn_context","payload":{"sandbox_policy":{"type":"danger-full-access"}}}\n')
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "DECISIONS_SESSION_ID", "DECISIONS_AGENT")}
        env |= {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_STATE_DIR": os.path.join(self.tmp, "s"),
                "CLAUDE_CONFIG_DIR": claude, "CODEX_HOME": codex}
        decide = lambda extra, *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env | extra,
                                                  cwd=self.tmp, capture_output=True, text=True).stdout.strip()
        get = lambda i: self.call("GET", f"/api/decisions/{i}")
        # Claude Code: the latest permission mode in the session's transcript.
        d = get(decide({"CLAUDE_CODE_SESSION_ID": "sess-p"}, "create", "--title", "P", "-o", "A", "-q"))
        self.assertEqual(d["resume"]["permissions"], "bypassPermissions")
        self.assertIn("claude --resume sess-p --permission-mode bypassPermissions", d["resume_command"])
        # What it says the session may do is for a run of the resumer's: one still open keeps its window's.
        said = subprocess.run([sys.executable, "-m", "decisions", "create", "--title", "P", "-o", "A"], cwd=self.tmp,
                              env=env | {"CLAUDE_CODE_SESSION_ID": "sess-p"}, capture_output=True, text=True).stderr
        self.assertIn("unless it's still open: then it hears it there", said)
        cmd = agents.resume_command("claude-code", None, None, d["resume"]["permissions"])
        self.assertIn('--replay-user-messages --permission-mode bypassPermissions --allowedTools', cmd)
        # Codex: the session's sandbox.
        d = get(decide({"CODEX_THREAD_ID": "thr-p"}, "create", "--title", "P", "-o", "A", "-q"))
        self.assertEqual(d["resume"]["permissions"], "danger-full-access")
        self.assertIn("-c sandbox_mode=danger-full-access", agents.resume_command("codex", None, None, "danger-full-access"))
        # A session whose transcript isn't here gets what it used to: acceptEdits / workspace-write.
        d = get(decide({"CLAUDE_CODE_SESSION_ID": "elsewhere"}, "create", "--title", "P", "-o", "A", "-q"))
        self.assertNotIn("permissions", d["resume"])
        self.assertNotIn("--permission-mode", d["resume_command"])
        self.assertIn("--permission-mode acceptEdits", agents.resume_command("claude-code"))
        self.assertIn("-c sandbox_mode=workspace-write", agents.resume_command("codex"))
        # A custom command gets them in $RESUME_PERMISSIONS; anything that isn't a mode is refused.
        self.assertIsNone(agents.detect_permissions("claude-code", "../sess-p"))
        self.call("PATCH", f"/api/decisions/{d['id']}", {"resume": d["resume"] | {"permissions": "x; rm -rf ~"}},
                  expect=400)

    def test_resume_targets_for_any_agent(self):
        state = os.path.join(self.tmp, "state")
        out = os.path.join(self.tmp, "resumed.txt")
        base = {k: v for k, v in os.environ.items()
                if k not in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "DECISIONS_SESSION_ID",
                             "DECISIONS_AGENT", "DECISIONS_ACTOR")}
        base |= {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_STATE_DIR": state}
        decide = lambda env, *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=base | env,
                                                cwd=self.tmp, capture_output=True, text=True).stdout.strip()
        get = lambda i: self.call("GET", f"/api/decisions/{i}")
        aider = str(uuid.uuid4())  # its own: a command naming it in another run of the tests would hold it up
        # Codex is detected from its env var, and names the actor.
        codex = decide({"CODEX_THREAD_ID": "thr-1"}, "create", "--title", "C", "-o", "A", "-q")
        self.assertEqual((get(codex)["resume"]["agent"], get(codex)["resume"]["session_id"]), ("codex", "thr-1"))
        self.assertEqual(self.call("GET", f"/api/decisions/{codex}/events")["events"][0]["actor"], "codex")
        self.assertIn("codex resume thr-1", get(codex)["resume_command"])
        # Any other agent: generic env vars or flags.
        other = decide({"DECISIONS_AGENT": "gemini", "DECISIONS_SESSION_ID": "g-1"}, "create", "--title", "G",
                       "-o", "A", "-q")
        self.assertEqual(get(other)["resume"]["agent"], "gemini")
        self.assertIsNone(get(other)["resume_command"])
        flagged = decide({}, "create", "--title", "F", "-o", "A", "-q", "--agent", "aider", "--session", aider)
        self.assertEqual((get(flagged)["resume"]["agent"], get(flagged)["resume"]["session_id"]), ("aider", aider))
        self.assertIsNone(get(decide({}, "create", "--title", "N", "-o", "A", "-q"))["resume"])

        # Each agent gets its own command; agents without one are marked failed, not silently skipped.
        resumer = subprocess.Popen(
            [sys.executable, "-m", "decisions", "resumer", "run",
             "--agent-command", f'codex=echo "codex $RESUME_SESSION_ID $RESUME_AGENT" >> {out}',
             "--agent-command", f'gemini=echo "gemini $RESUME_SESSION_ID" >> {out}'],
            env=base, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            resumer.stdout.readline()
            time.sleep(0.3)
            for did in (codex, other, flagged):
                self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["1"]}, actor="me")
            for _ in range(100):
                if all(get(i)["resume_state"]["status"] in ("finished", "failed") for i in (codex, other, flagged)):
                    break
                time.sleep(0.1)
        finally:
            resumer.terminate(); resumer.wait()
        self.assertEqual(sorted(open(out).read().strip().splitlines()), ["codex thr-1 codex", "gemini g-1"])
        self.assertEqual(get(flagged)["resume_state"]["status"], "failed")

    def test_resumer_only_resumes_its_own_machine(self):
        out = os.path.join(self.tmp, "resumed.txt")
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "laptop",
                            "DECISIONS_STATE_DIR": os.path.join(self.tmp, "state")}
        mk = lambda machine: self.call("POST", "/api/decisions", {"title": machine, "options": ["A"], "resume": {
            "session_id": f"s-{machine}", "cwd": self.tmp, "agent": "claude-code", "machine": machine}}, expect=201)["id"]
        mine, theirs = mk("laptop"), mk("desktop")
        resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run", "--command",
                                    f'echo "$RESUME_SESSION_ID" >> {out}'],
                                   env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            resumer.stdout.readline()
            time.sleep(0.3)
            self.assertTrue(self.call("GET", "/api/resumer?machine=laptop")["online"])
            self.assertFalse(self.call("GET", "/api/resumer?machine=desktop")["online"])
            for did in (theirs, mine):
                self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["1"]}, actor="me")
            for _ in range(100):
                if self.call("GET", f"/api/decisions/{mine}")["resume_state"]["status"] == "finished":
                    break
                time.sleep(0.1)
            time.sleep(0.3)
        finally:
            resumer.terminate(); resumer.wait()
        self.assertEqual(open(out).read().split(), ["s-laptop"])
        self.assertEqual(self.call("GET", f"/api/decisions/{theirs}")["resume_state"]["status"], "pending")
        self.assertEqual([r["machine"] for r in self.call("GET", "/api/resumer")["resumers"]], ["laptop"])

    # ---------------------------------------------------------------- deadlines

    def past(self, seconds=1):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds))

    def test_decisions_get_a_default_deadline(self):
        d = self.create()
        due = time.mktime(time.strptime(d["due_at"][:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
        self.assertAlmostEqual(due - time.time(), 4 * 86400, delta=60)
        own = self.create(due_at="2030-01-02T03:04:05+02:00", due_reason="the offer ends")
        self.assertEqual(own["due_at"], "2030-01-02T01:04:05.000Z")
        self.call("POST", "/api/decisions", {"title": "x", "due_at": "friday", "due_reason": "r"}, expect=400)
        self.call("PATCH", f"/api/decisions/{d['id']}", {"due_at": None}, expect=400)
        self.assertIn("Expires:", self.call("GET", f"/api/decisions/{d['id']}/markdown"))

    def test_expiry_is_distinct_from_cancelling_and_notifies(self):
        rx = Receiver()
        self.call("POST", "/api/webhooks", {"url": rx.url}, expect=201)  # default events
        overdue, cancelled, later = self.create(), self.create(), self.create()
        self.call("POST", f"/api/decisions/{cancelled['id']}/cancel", {"note": "moot"}, actor="me")
        res = {}
        waiter = threading.Thread(target=lambda: res.update(
            self.call("GET", f"/api/decisions/{overdue['id']}/wait?timeout=10")))
        waiter.start()
        time.sleep(0.2)
        self.call("PATCH", f"/api/decisions/{overdue['id']}", {"due_at": self.past(), "due_reason": "r"})
        self.assertEqual(self.store.expire_due(), [overdue["id"]])
        waiter.join(10)
        self.assertEqual(res["event"]["type"], "decision.expired")
        self.assertEqual(res["event"]["actor"], "deadline")
        statuses = {d["id"]: d["status"] for d in self.call("GET", "/api/decisions?status=all")["decisions"]}
        self.assertEqual([statuses[x["id"]] for x in (overdue, cancelled, later)], ["expired", "cancelled", "open"])
        self.assertEqual([d["id"] for d in self.call("GET", "/api/decisions?status=expired")["decisions"]],
                         [overdue["id"]])
        self.assertTrue(rx.wait_for(2))
        types = sorted(json.loads(b)["event"]["type"] for _, b in rx.received)
        self.assertEqual(types, ["decision.cancelled", "decision.expired"])
        # Only open decisions expire, and only once.
        self.assertEqual(self.store.expire_due(), [])
        # A webhook registered later still hears about it.
        rx2 = Receiver()
        self.call("POST", f"/api/decisions/{overdue['id']}/webhooks", {"url": rx2.url}, expect=201)
        self.assertTrue(rx2.wait_for(1))
        self.assertEqual(json.loads(rx2.received[0][1])["event"]["type"], "decision.expired")

    def hours_left(self, ts):
        from datetime import datetime
        return (datetime.fromisoformat(ts).timestamp() - time.time()) / 3600

    def overdue(self, did, column="due_at"):
        self.store.conn.execute(f"UPDATE decisions SET {column}=? WHERE id=?", (self.past(), did))

    def test_a_deadline_needs_a_reason_so_it_cannot_stand_in_for_urgency(self):
        soon = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 36 * 3600))
        later = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 9 * 86400))
        self.assertIn("priority high", self.call("POST", "/api/decisions", {"title": "x", "due_at": soon}, expect=400)["error"])
        self.call("POST", "/api/decisions", {"title": "x", "due_at": soon, "due_reason": " "}, expect=400)
        self.call("POST", "/api/decisions", {"title": "x", "due_reason": "why"}, expect=400)
        path = f"/api/decisions/{self.create()['id']}"
        self.call("PATCH", path, {"due_at": soon}, expect=400)
        d = self.call("PATCH", path, {"due_at": later})  # giving the user longer needs no reason
        self.assertEqual((d["due_reason"], d["priority"]), ("", "normal"))
        d = self.call("PATCH", path, {"due_at": soon, "due_reason": "rc8 is cut then"})
        self.assertEqual(d["due_reason"], "rc8 is cut then")
        self.assertIn("(rc8 is cut then)", self.call("GET", path + "/markdown"))

    def test_high_priority_never_expires_for_lack_of_an_answer_and_reminds(self):
        d = self.create(priority="high", fallback={"note": "Existing installs stay exposed"})
        self.assertIsNone(d["due_at"])
        self.assertAlmostEqual(self.hours_left(d["remind_at"]), 24, delta=0.1)
        self.assertEqual(self.store.remind_due(), [])
        self.overdue(d["id"], "remind_at")
        self.assertEqual((self.store.expire_due(), self.store.remind_due(), self.store.remind_due()), ([], [d["id"]], []))
        path = f"/api/decisions/{d['id']}"
        got = self.call("GET", path)
        self.assertEqual(got["status"], "open")
        self.assertAlmostEqual(self.hours_left(got["remind_at"]), 24, delta=0.1)
        self.assertEqual(self.call("GET", path + "/events")["events"][-1]["type"], "decision.reminded")
        # A deadline on it has to be a best-before, and lowering its priority starts the default one.
        self.call("PATCH", path, {"due_at": "2099-01-01T00:00:00Z"}, expect=400)
        normal = self.call("PATCH", path, {"priority": "normal"}, actor="me")
        self.assertAlmostEqual(self.hours_left(normal["due_at"]), 96, delta=0.1)
        self.assertIsNone(normal["remind_at"])
        high = self.call("PATCH", path, {"priority": "high"}, actor="me")
        self.assertEqual((high["due_at"], high["status"]), (None, "open"))
        self.call("PATCH", path, {"priority": "urgent"}, expect=400)
        self.call("POST", path + "/cancel", {})
        reopened = self.call("POST", path + "/reopen", {}, actor="me")
        self.assertEqual((reopened["due_at"], reopened["priority"]), (None, "high"))
        self.assertTrue(self.store.verify_chain()["ok"])

    def test_high_priority_with_a_best_before_reminds_on_the_way_and_expires(self):
        due = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 40 * 3600))
        d = self.create(priority="high", due_at=due, due_reason="the release is cut", fallback="sku-3")
        self.assertAlmostEqual(self.hours_left(d["remind_at"]), 20, delta=0.1)
        self.overdue(d["id"], "remind_at")
        self.assertEqual(self.store.remind_due(), [d["id"]])
        path = f"/api/decisions/{d['id']}"
        self.assertAlmostEqual(self.hours_left(self.call("GET", path)["remind_at"]), 32, delta=0.1)
        self.overdue(d["id"])
        self.assertEqual(self.store.expire_due(), [d["id"]])
        data = self.call("GET", path + "/events")["events"][-1]["data"]
        self.assertEqual((data["due_reason"], data["priority"], data["fallback"]["label"]),
                         ("the release is cut", "high", "Parka"))
        # The best-before has passed, so reopening it forgets that: it then waits for an answer.
        r = self.call("POST", path + "/reopen", {}, actor="me")
        self.assertEqual((r["due_at"], r["due_reason"]), (None, ""))
        self.assertEqual(self.store.expire_due(), [])

    def test_a_locked_high_priority_decision_reminds_only_once_it_can_be_decided(self):
        up = self.caching()
        d = self.create(priority="high", depends_on=[up["id"]])
        self.assertIsNone(d["remind_at"])
        self.call("POST", f"/api/decisions/{up['id']}/resolve", {"selected": ["redis"]}, actor="me")
        d = self.call("GET", f"/api/decisions/{d['id']}")
        self.assertIsNone(d["due_at"])
        self.assertAlmostEqual(self.hours_left(d["remind_at"]), 24, delta=0.1)

    def test_a_fallback_is_one_of_the_options_and_goes_when_it_does(self):
        self.call("POST", "/api/decisions", {"title": "x", "options": ["a"], "fallback": "nope"}, expect=400)
        self.call("POST", "/api/decisions", {"title": "x", "options": ["a"], "fallback": {}}, expect=400)
        d = self.create(fallback="sku-3")
        path = f"/api/decisions/{d['id']}"
        self.assertEqual(d["fallback"], {"option": "sku-3", "note": "", "label": "Parka", "excluded": False})
        self.call("POST", path + "/exclude", {"option_ids": ["sku-3"]}, actor="me")
        self.assertTrue(self.call("GET", path)["fallback"]["excluded"])
        self.assertEqual(self.call("PATCH", path, {"add_options": [{"id": "new", "label": "New"}], "fallback": "new"})
                         ["fallback"]["label"], "New")
        self.call("DELETE", path + "/options/new")
        self.assertIsNone(self.call("GET", path)["fallback"])
        self.assertEqual(self.call("GET", path + "/events")["events"][-1]["data"]["fallback"]["option"], "new")

    def test_what_depends_on_the_fallback_applies_when_it_expires(self):
        up = self.create(title="Which cache?", options=[{"id": "redis", "label": "Redis"}, {"id": "http", "label": "HTTP"}],
                         fallback="http")
        yes = self.create(depends_on=[{"decision": up["id"], "when": ["http"]}])
        no = self.create(depends_on=[{"decision": up["id"], "when": ["redis"]}])
        self.overdue(up["id"])
        self.assertEqual(self.store.expire_due(), [up["id"]])
        yes, no = (self.call("GET", f"/api/decisions/{x['id']}") for x in (yes, no))
        self.assertEqual((yes["status"], yes["waiting_on"]), ("open", []))
        self.assertEqual(no["status"], "cancelled")
        self.assertIn("falling back on http", no["closed"]["note"])

    def test_what_an_agent_is_told_when_its_decision_expires(self):
        from decisions.cli import _expired_advice
        x = {"due_at": "2030-01-01T00:00:00Z", "due_reason": "", "fallback": None, "priority": "normal"}
        self.assertIn("not important enough", _expired_advice(x))
        fallback = {"option": "a", "label": "Plan A", "note": "", "excluded": False}
        told = _expired_advice(x | {"due_reason": "rc8 is cut", "fallback": fallback, "priority": "high"})
        self.assertNotIn("not important enough", told)
        for part in ("rc8 is cut", "a (Plan A)", "can't be undone"):
            self.assertIn(part, told)
        told = _expired_advice(x | {"fallback": fallback | {"excluded": True}})
        self.assertIn("don't take it", told)

    def test_priority_and_fallback_from_the_cli(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True)
        self.assertIn("--priority high", run("create", "--title", "x", "-o", "A", "--due", "36h").stderr)
        did = run("create", "--title", "Patch now?", "-o", "Only rc8", "--id", "rc8", "--priority", "high",
                  "--fallback", "rc8", "--fallback-note", "Installs stay exposed", "-q").stdout.strip()
        got = run("get", did).stdout
        for part in ("[high priority]", "never expires", "until it's decided: rc8: Only rc8. Installs stay exposed"):
            self.assertIn(part, got)
        self.assertIn("[high] Patch now?", run("list").stdout)
        got = run("edit", did, "--due", "36h", "--due-reason", "rc8 is cut").stdout
        self.assertIn("unless decided: rc8 is cut", got)
        self.assertIn("if nobody decides: rc8", got)
        got = run("edit", did, "--fallback-note", "Nobody is told").stdout  # the option stays
        self.assertIn("if nobody decides: rc8: Only rc8. Nobody is told", got)

    def test_the_cli_says_a_passed_deadline_is_expiring_now(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True).stdout
        d = self.create()
        self.overdue(d["id"])  # the sweep hasn't run yet
        got, listed = run("get", d["id"]), run("list")
        self.assertIn("expiring now (", got)
        self.assertIn("[expiring now]", listed)
        self.assertNotIn(" ago", got + listed)

    def test_an_excluded_fallback_is_not_said_to_be_taken(self):
        d = self.create(fallback="sku-3")
        path = f"/api/decisions/{d['id']}"
        self.call("POST", path + "/exclude", {"option_ids": ["sku-3"]}, actor="me")
        self.assertIn("If nobody decides:** Parka (which the user has excluded)", self.call("GET", path + "/markdown"))
        self.overdue(d["id"])
        self.store.expire_due()
        self.assertIn("Fallback, not taken:** Parka (which the user has excluded)", self.call("GET", path + "/markdown"))
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        got = subprocess.run([sys.executable, "-m", "decisions", "get", d["id"]], env=env, cwd=self.tmp,
                             capture_output=True, text=True).stdout
        self.assertIn("fallback, not taken: sku-3: Parka (which the user has excluded)", got)
        self.assertNotIn("fell back on", got)

    def test_dispatcher_expires_in_the_background_and_reopen_restarts_the_deadline(self):
        self.dispatcher.expire_interval = 0.05
        d = self.create(due_at=self.past(), due_reason="r")
        deadline = time.time() + 5
        while self.call("GET", f"/api/decisions/{d['id']}")["status"] != "expired" and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.call("GET", f"/api/decisions/{d['id']}")["status"], "expired")
        r = self.call("POST", f"/api/decisions/{d['id']}/reopen", {}, actor="me")
        self.assertEqual(r["status"], "open")
        self.assertGreater(r["due_at"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * 86400)))
        time.sleep(0.3)
        self.assertEqual(self.call("GET", f"/api/decisions/{d['id']}")["status"], "open")

    def test_resumer_resumes_expired_decisions(self):
        state = os.path.join(self.tmp, "state")
        out = os.path.join(self.tmp, "resumed.txt")
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_STATE_DIR": state,
                            "CLAUDE_CODE_SESSION_ID": "sess-x"}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True)
        did = run("create", "--title", "Nobody cares", "-o", "A", "--due", "2h", "--due-reason", "the offer ends", "-q").stdout.strip()
        self.assertIn("expires in 1h 5", run("get", did).stdout)
        resumer = subprocess.Popen(
            [sys.executable, "-m", "decisions", "resumer", "run", "--command",
             f'echo "$DECISION_EVENT|$RESUME_PROMPT" >> {out}'],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            resumer.stdout.readline()
            self.call("PATCH", f"/api/decisions/{did}", {"due_at": self.past(), "due_reason": "r"})
            self.store.expire_due()
            deadline = time.time() + 10
            while self.call("GET", f"/api/decisions/{did}")["resume_state"]["status"] != "finished" \
                    and time.time() < deadline:
                time.sleep(0.1)
            st = self.call("GET", f"/api/decisions/{did}")["resume_state"]
            self.assertEqual((st["status"], st["trigger"]), ("finished", "decision.expired"))
        finally:
            resumer.terminate(); resumer.wait()
        line = open(out).read()
        self.assertTrue(line.startswith("decision.expired|[decisions] "))
        self.assertNotIn("not important enough", line)  # its best-before passed, which says nothing about that
        self.assertIn("expired", line)

    def test_resumer_resumes_to_fill_in_unless_the_session_is_waiting_live(self):
        state = os.path.join(self.tmp, "state")
        out = os.path.join(self.tmp, "resumed.txt")
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_STATE_DIR": state,
                            "CLAUDE_CODE_SESSION_ID": "sess-x"}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True)
        did = run("create", "--title", "Which jacket?", "-o", "Wool coat", "-q").stdout.strip()
        self.call("PATCH", f"/api/decisions/{did}/options/1", {"attributes": {"price": 2400}})
        settled = lambda: self.call("GET", f"/api/decisions/{did}")["resume_state"]
        def until(status):
            deadline = time.time() + 10
            while settled()["status"] != status and time.time() < deadline:
                time.sleep(0.1)
            return settled()
        resumer = subprocess.Popen(
            [sys.executable, "-m", "decisions", "resumer", "run", "--command",
             f'echo "$DECISION_EVENT|$RESUME_PROMPT" >> {out}'],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            resumer.stdout.readline()
            self.call("POST", f"/api/decisions/{did}/options", {"label": "Down jacket", "suggested": True},
                      actor="me", expect=201)
            st = until("finished")
            self.assertEqual((st["status"], st["trigger"]), ("finished", "options.suggested"))
            # A session still waiting on it hears the request itself, so it isn't resumed a second time.
            waiter = subprocess.Popen([sys.executable, "-m", "decisions", "wait", did, "--on", "attributes.requested"],
                                      env=env, stdout=subprocess.DEVNULL)
            for _ in range(50):
                if any(x["kind"] == "long-poll" for x in self.call("GET", f"/api/decisions/{did}/listeners")["listeners"]):
                    break
                time.sleep(0.1)
            self.call("POST", f"/api/decisions/{did}/attribute-requests", {"key": "warmth"}, actor="me", expect=201)
            waiter.wait(10)
            st = until("skipped")
            self.assertEqual((st["status"], st["trigger"]), ("skipped", "attributes.requested"))
            self.assertIn("waiting on it live", st["detail"]["reason"])
        finally:
            resumer.terminate(); resumer.wait()
        lines = open(out).read().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("options.suggested|[decisions] "))
        self.assertIn('their own option "Down jacket"', lines[0])
        # Reopening starts over: it's armed for the outcome again.
        self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["1"], "silence": ["resumer"]}, actor="me")
        self.call("POST", f"/api/decisions/{did}/reopen", {})
        self.assertEqual(settled(), {"status": "armed"})

    # ---------------------------------------------------------------- sessions

    def test_a_running_resume_shows_what_its_resumers_heartbeat_says_it_is_doing(self):
        resume = {"session_id": "sess-p", "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        did = self.create(resume=resume)["id"]
        self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["1"]}, actor="me")
        seq = self.call("GET", f"/api/decisions/{did}")["resume_state"]["trigger_seq"]
        self.call("POST", f"/api/decisions/{did}/resume-events", {"status": "started", "trigger_seq": seq, "pid": 41},
                  actor="resumer", expect=201)
        beat = lambda runs, machine="mb": self.call("POST", "/api/resumer/heartbeat",
                                                    {"pid": 1, "machine": machine, "runs": runs}, actor="resumer")
        state = lambda: self.call("GET", f"/api/decisions/{did}")["resume_state"]
        self.assertNotIn("progress", state())
        run = {"id": did, "pid": 41, "since": "2026-12-14T11:48:26Z", "session_id": "sess-p",
               "at": "2026-12-14T12:57:47Z", "said": "Waiting for beta1's runs.", "doing": None,
               "waiting": ["Wait for beta1 integration and e2e runs"]}
        beat([run])
        p = state()["progress"]
        self.assertEqual((p["said"], p["doing"], p["waiting"], p["at"]),
                         ("Waiting for beta1's runs.", None, ["Wait for beta1 integration and e2e runs"],
                          "2026-12-14T12:57:47Z"))
        self.assertIn("reported", p)
        # The session page has it too, and it isn't an event: the log isn't a heartbeat.
        s = self.call("GET", "/api/sessions/sess-p")
        self.assertEqual(s["now"][0]["resume_state"]["progress"]["said"], "Waiting for beta1's runs.")
        self.assertFalse([e for e in s["history"] if "progress" in json.dumps(e["data"])])
        # Another run's report (another pid) isn't this one's; another machine's heartbeat leaves it alone.
        beat([run | {"pid": 42}], "other")
        self.assertEqual(state()["progress"]["said"], "Waiting for beta1's runs.")
        beat([run | {"pid": 42}])
        self.assertNotIn("progress", state())
        beat([run])
        # A heartbeat without it: the run is over, or the resumer lost it.
        beat([])
        self.assertNotIn("progress", state())
        beat([run])
        with mock.patch("decisions.store.RUN_PROGRESS_TTL", -1):
            self.assertNotIn("progress", state())
        # Once it's finished, it says so instead.
        self.call("POST", f"/api/decisions/{did}/resume-events", {"status": "finished", "trigger_seq": seq},
                  actor="resumer", expect=201)
        self.assertNotIn("progress", state())

    def test_a_session_summary_shows_what_it_is_doing_now_and_its_history(self):
        resume = {"session_id": "sess-s", "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        other = {"session_id": "sess-o", "agent": "codex", "machine": "mb", "cwd": "/"}
        d1, d2 = self.create(resume=resume)["id"], self.create(resume=resume, title="Which hat?")["id"]
        self.create(resume=other)
        self.create()  # no session
        gid = self.goal("Ship it")["id"]
        self.call("PUT", f"/api/goals/{gid}/proof", {"success": "x", "command": "true", "machine": "mb",
                                                     "steward": resume}, expect=200)
        self.call("GET", "/api/sessions/nope", expect=404)

        s = self.call("GET", "/api/sessions/sess-s")
        self.assertEqual((s["session"]["agent"], s["session"]["cwd"], s["spaces"], s["state"]),
                         ("claude-code", self.tmp, ["default"], "asks_you"))
        self.assertIn("claude --resume sess-s", s["session"]["resume_command"])
        self.assertTrue(s["url"].endswith("/s/sess-s"))
        self.assertEqual([(x["id"], x["activity"]) for x in s["now"]],
                         [(d1, "asks_you"), (d2, "asks_you"), (gid, "asks_you")])  # a proof to agree to
        self.assertEqual([d["id"] for d in s["decisions"]], [d1, d2])

        # Deciding wakes it: it's to be woken, then working, then it heard and the decision is no longer news.
        self.call("POST", f"/api/decisions/{d1}/resolve", {"selected": ["1"]}, actor="me")
        s = self.call("GET", "/api/sessions/sess-s")
        self.assertEqual((s["state"], s["now"][0]["id"], s["now"][0]["activity"]), ("to_wake", d1, "to_wake"))
        seq = s["now"][0]["resume_state"]["trigger_seq"]
        self.call("POST", f"/api/decisions/{d1}/resume-events", {"status": "started", "trigger_seq": seq},
                  actor="resumer", expect=201)
        self.assertEqual(self.call("GET", "/api/sessions/sess-s")["state"], "working")
        self.call("POST", f"/api/decisions/{d1}/resume-events", {"status": "finished", "trigger_seq": seq},
                  actor="resumer", expect=201)
        s = self.call("GET", "/api/sessions/sess-s")
        self.assertEqual(([x["id"] for x in s["now"]], s["resumes"]), ([d2, gid], 1))
        self.assertEqual(s["decisions"][0]["outcome"], ["Wool coat"])

        # A wait and feedback are part of it, and their events are in its history; the other session's aren't.
        w = self.call("POST", "/api/waits", {"on": [d2], "resume": resume}, expect=201)["id"]
        self.call("POST", "/api/feedback", {"kind": "bug", "title": "x", "session": resume}, expect=201)
        s = self.call("GET", "/api/sessions/sess-s")
        self.assertIn((w, "waiting"), [(x["id"], x["activity"]) for x in s["now"]])
        self.assertEqual([f["id"] for f in s["feedback"]], ["F-1"])
        types = [e["type"] for e in s["history"]]
        self.assertEqual(types[:2], ["feedback.sent", "wait.created"])
        self.assertIn("resume.finished", types)
        self.assertIn("proof.proposed", types)
        self.assertEqual({e["decision_id"] for e in s["history"]} - {None}, {d1, d2})
        self.assertEqual(len(self.call("GET", "/api/sessions/sess-s?history=2")["history"]), 2)

        # The list: every session that left something here, the busy ones first, without their lists.
        listed = self.call("GET", "/api/sessions")["sessions"]
        self.assertEqual([(x["session_id"], x["state"]) for x in listed],
                         [("sess-s", "asks_you"), ("sess-o", "asks_you")])
        self.assertNotIn("decisions", listed[0])
        self.call("POST", f"/api/decisions/{d2}/cancel", {"note": "n/a"}, actor="me")
        self.call("POST", f"/api/waits/{w}/resume-events", {"status": "manual"}, actor="me", expect=201)
        self.call("PATCH", f"/api/goals/{gid}", {"status": "abandoned"}, actor="me", expect=200)
        s = self.call("GET", "/api/sessions/sess-s")
        self.assertEqual((s["state"], s["now"]), ("idle", []))
        self.assertEqual([x["session_id"] for x in self.call("GET", "/api/sessions")["sessions"]], ["sess-o", "sess-s"])

        # `decide session` shows the session it runs in, or the one named; `decide sessions` lists them.
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "CLAUDE_CODE_SESSION_ID": "sess-s"}
        env.pop("CODEX_THREAD_ID", None)
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, capture_output=True,
                                        text=True, timeout=30)
        out = run("session").stdout
        self.assertIn("claude-code session sess-s on mb  [idle]", out)
        self.assertIn("feedback.sent", out)
        self.assertIn("[asks_you]", run("session", "sess-o").stdout)
        self.assertEqual([x["session_id"] for x in json.loads(run("sessions", "--json").stdout)], ["sess-o", "sess-s"])
        self.assertNotEqual(run("session", "nope").returncode, 0)

    def test_a_session_waits_on_the_user_for_what_the_inbox_does(self):
        resume = {"session_id": "sess-w", "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        up = self.create()["id"]
        down = self.create(resume=resume, depends_on=[up])["id"]
        s = self.call("GET", "/api/sessions/sess-w")
        # Locked: not the user's yet, until what it depends on is decided.
        self.assertEqual((s["state"], s["now"][0]["activity"], s["now"][0]["waiting_on"]), ("waiting", "waiting", [up]))
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        shown = lambda: subprocess.run([sys.executable, "-m", "decisions", "session", "sess-w"], env=env,
                                       capture_output=True, text=True, timeout=30).stdout
        self.assertIn(f"locked until {up} is decided", shown())
        self.call("POST", f"/api/decisions/{up}/resolve", {"selected": ["1"]}, actor="me")
        s = self.call("GET", "/api/sessions/sess-w")
        self.assertEqual((s["state"], s["now"][0]["id"]), ("asks_you", down))

        gid = self.goal("Keep it up", kind="standard")["id"]
        proof = self.call("PUT", f"/api/goals/{gid}/proof", {"success": "x", "command": "true", "machine": "mb",
                                                             "steward": resume}, expect=200)["proof"]
        asks = lambda: (lambda g: (g["asks"], g["activity"]))(self.call("GET", "/api/sessions/sess-w")["goals"][0])
        self.assertEqual(asks(), ("agree", "asks_you"))
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": proof["hash"]}, actor="me")
        self.assertEqual(asks(), (None, "to_wake"))
        seq = self.call("GET", "/api/sessions/sess-w")["goals"][0]["resume_state"]["trigger_seq"]
        self.call("POST", f"/api/goals/{gid}/resume-events", {"status": "manual", "trigger_seq": seq}, actor="me",
                  expect=201)
        self.assertEqual(asks(), (None, "open"))
        self.call("POST", f"/api/goals/{gid}/pause",
                  {"until": (datetime.now(timezone.utc) + timedelta(days=3)).isoformat(), "reason": "moving"}, expect=201)
        self.assertEqual(asks(), ("pause", "asks_you"))
        self.assertIn("waits for the user to agree to a pause", shown())
        # The check removed, there's nothing left to pause; but a pause in effect can be given another end.
        self.call("DELETE", f"/api/goals/{gid}/proof")
        self.assertEqual(asks()[0], None)
        until = lambda days: {"until": (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(), "reason": "moving"}
        proof = self.call("PUT", f"/api/goals/{gid}/proof", {"success": "x", "command": "true", "machine": "mb"}, expect=200)["proof"]
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": proof["hash"]}, actor="me")
        self.call("POST", f"/api/goals/{gid}/pause/agree", until(1), actor="me", expect=200)
        self.call("POST", f"/api/goals/{gid}/pause", until(3), expect=201)
        self.call("DELETE", f"/api/goals/{gid}/proof")
        self.assertEqual(asks(), ("pause", "asks_you"))

    def test_a_session_appointed_as_steward_is_to_be_started_not_resumed(self):
        gid = self.goal("Ship it")["id"]
        sid = self.call("POST", f"/api/goals/{gid}/steward/appoint",
                        {"agent": "claude-code", "machine": "mb", "cwd": self.tmp}, actor="me",
                        expect=201)["steward"]["session_id"]
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, capture_output=True,
                                        text=True, timeout=30)
        self.assertIn("to be started: the user appointed it", run("session", sid).stdout)
        self.assertIn("`decide sessions` lists those", run("session", sid[:8]).stderr)

    # ---------------------------------------------------------------- waits

    def test_a_wait_holds_each_outcome_and_wakes_the_session_once(self):
        resume = {"session_id": "sess-w", "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        d1, d2 = self.create(resume=resume)["id"], self.create(resume=resume)["id"]
        gid = self.goal("Ship it")["id"]
        state = lambda did: self.call("GET", f"/api/decisions/{did}")["resume_state"]
        self.call("POST", "/api/waits", {"on": [d1, d2]}, expect=400)  # no session to wake
        self.call("POST", "/api/waits", {"on": ["X-1"], "resume": resume}, expect=400)
        self.call("POST", "/api/waits", {"on": ["D-99"], "resume": resume}, expect=404)
        w = self.call("POST", "/api/waits", {"on": [d1, d2.lower(), gid], "resume": resume}, expect=201)
        self.assertEqual((w["id"], w["status"], w["settled"], w["resume_state"]), ("W-1", "waiting", 0, {"status": "armed"}))
        self.assertEqual([x["id"] for x in w["subjects"]], [d1, d2, gid])
        # Asking again for the same things from the same session gets the same wait.
        self.assertEqual(self.call("POST", "/api/waits", {"on": [gid, d2, d1], "resume": resume}, expect=201)["id"], "W-1")
        self.assertEqual(self.call("GET", f"/api/decisions/{d1}")["waits"][0]["id"], "W-1")
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["waits"][0]["subjects"], [d1, d2, gid])

        # An outcome is held: it doesn't wake the session by itself.
        self.call("POST", f"/api/decisions/{d1}/resolve", {"selected": ["1"], "note": "warm"}, actor="me")
        st = state(d1)
        self.assertEqual((st["status"], st["trigger"], st["wait"]["id"], st["wait"]["settled"]),
                         ("held", "decision.resolved", "W-1", [d1]))
        # What asks the agent to act meanwhile still wakes it.
        self.call("POST", f"/api/decisions/{d2}/attribute-requests", {"key": "warmth"}, actor="me", expect=201)
        self.assertEqual((state(d2)["status"], state(d2)["trigger"]), ("pending", "attributes.requested"))
        self.call("POST", f"/api/decisions/{d2}/resolve", {"selected": ["2"]}, actor="me")
        self.assertEqual(state(d2)["status"], "held")
        # A comment on a held decision wakes it, without the outcome, which the wait tells.
        self.call("POST", f"/api/decisions/{d1}/comments", {"text": "and cheap"}, actor="me", expect=201)
        st = state(d1)
        self.assertEqual((st["status"], st["trigger"], st["held"]), ("pending", "decision.told", "W-1"))
        self.assertNotIn("also", st)
        self.call("POST", f"/api/decisions/{d1}/resume-events", {"status": "finished", "trigger_seq": st["trigger_seq"]},
                  actor="resumer", expect=201)
        self.call("POST", "/api/waits/W-1/resume-events", {"status": "started"}, actor="resumer", expect=409)

        # The last one settles it: the wait is done, and that's what wakes the session.
        self.call("PATCH", f"/api/goals/{gid}", {"status": "achieved", "note": "shipped"}, actor="me", expect=200)
        w = self.call("GET", "/api/waits/W-1")
        done = self.call("GET", "/api/events?types=wait.done")["events"][-1]
        self.assertEqual(done["data"], {"wait": "W-1", "by": gid, "by_event": "goal.achieved",
                                        "by_seq": done["seq"] - 1})
        self.assertEqual((w["status"], w["settled"], w["resume_state"]["status"], w["resume_state"]["trigger_seq"]),
                         ("done", 3, "pending", done["seq"]))
        self.assertEqual([(x["status"], x.get("outcome"), x.get("by"), x.get("note")) for x in w["subjects"]],
                         [("resolved", ["Wool coat"], "me", "warm"), ("resolved", ["Rain shell"], "me", ""),
                          ("achieved", None, "me", "shipped")])
        self.assertIn("claude --resume sess-w", w["resume_command"])
        self.assertEqual(self.call("GET", f"/api/decisions/{d1}")["waits"], [])
        self.call("POST", "/api/waits/W-1/resume-events", {"status": "finished", "trigger_seq": done["seq"]},
                  actor="resumer", expect=201)
        self.assertEqual(self.call("GET", "/api/waits/W-1")["resume_state"]["status"], "finished")
        self.assertEqual(state(d2)["wait"]["resume_state"]["status"], "finished")
        self.assertEqual([x["id"] for x in self.call("GET", "/api/waits?status=all")["waits"]], ["W-1"])
        self.assertEqual(self.call("GET", "/api/waits")["waits"], [])
        # Revising an outcome afterwards is news of its own again.
        self.call("POST", f"/api/decisions/{d2}/resolve", {"selected": ["1"]}, actor="me")
        self.assertEqual(state(d2)["status"], "pending")
        # Nothing left to wait for: refused.
        self.call("POST", "/api/waits", {"on": [d1, gid], "resume": resume}, expect=409)
        # Another session's wait doesn't hold this session's news.
        d3 = self.create(resume=resume)["id"]
        self.call("POST", "/api/waits", {"on": [d3], "resume": resume | {"session_id": "sess-other"}}, expect=201)
        self.call("POST", f"/api/decisions/{d3}/resolve", {"selected": ["1"]}, actor="me")
        self.assertEqual(state(d3)["status"], "pending")
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_cancelling_a_wait_marks_what_it_held_as_heard(self):
        resume = {"session_id": "sess-w", "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        d1, d2 = self.create(resume=resume)["id"], self.create(resume=resume)["id"]
        self.call("POST", "/api/waits", {"on": [d1, d2], "resume": resume}, expect=201)
        self.call("POST", f"/api/decisions/{d1}/resolve", {"selected": ["1"]}, actor="me")
        w = self.call("POST", "/api/waits/W-1/cancel", {"note": "not needed"}, expect=200)
        self.assertEqual((w["status"], w["resume_state"], [x["id"] for x in w["unheard"]]),
                         ("cancelled", {"status": "cancelled"}, [d1]))
        st = self.call("GET", f"/api/decisions/{d1}")["resume_state"]
        self.assertEqual((st["status"], st["detail"]["note"]), ("manual", "heard when W-1 was cancelled"))
        self.call("POST", "/api/waits/W-1/cancel", {}, expect=409)
        self.call("POST", f"/api/decisions/{d2}/resolve", {"selected": ["1"]}, actor="me")
        self.assertEqual(self.call("GET", f"/api/decisions/{d2}")["resume_state"]["status"], "pending")
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_a_wait_holds_a_passed_proof_of_the_same_session(self):
        session = {"session_id": "sess-w", "cwd": "/work", "agent": "claude-code", "machine": "mb"}
        gid, other = self.goal("Ship it")["id"], self.goal("Document it")["id"]
        p = self.call("PUT", f"/api/goals/{gid}/proof", {"success": "released", "command": "./prove.sh",
                                                         "machine": "mb", "steward": session}, expect=200)["proof"]
        self.call("POST", "/api/waits", {"on": [gid, other], "resume": session}, expect=201)
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["steward_state"]["status"], "pending")
        self.call("POST", f"/api/goals/{gid}/resume-events", {"status": "finished"}, actor="resumer", expect=201)
        self.call("POST", f"/api/goals/{gid}/proof/ready", {}, expect=200)
        seq = self.call("GET", f"/api/goals/{gid}")["proof"]["run"]["seq"]
        self.call("POST", f"/api/goals/{gid}/proof/events", {"status": "passed", "request_seq": seq, "exit_code": 0},
                  actor="resumer", expect=201)
        g = self.call("GET", f"/api/goals/{gid}")
        self.assertEqual((g["status"], g["steward_state"]["status"], g["steward_state"]["trigger"]),
                         ("achieved", "held", "proof.passed"))
        self.assertEqual(self.call("GET", "/api/waits/W-1")["status"], "waiting")
        self.call("PATCH", f"/api/goals/{other}", {"status": "abandoned", "note": "nobody reads it"}, actor="me")
        self.assertEqual(self.call("GET", "/api/waits/W-1")["resume_state"]["status"], "pending")

    def test_resumer_wakes_a_wait_once_with_every_outcome(self):
        state = os.path.join(self.tmp, "state")
        out = os.path.join(self.tmp, "resumed.txt")
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_STATE_DIR": state,
                            "CLAUDE_CODE_SESSION_ID": "sess-w"}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True)
        d1 = run("create", "--title", "Which cache?", "-o", "Redis", "-o", "CDN", "-q").stdout.strip()
        d2 = run("create", "--title", "Which queue?", "-o", "SQS", "--due", "2h", "--due-reason", "the offer ends", "-q").stdout.strip()
        gid = self.goal("Subgoal done elsewhere")["id"]
        self.assertIn("no agent session", run("after", d1, "--session", "", "--no-resume").stderr)
        made = run("after", d1, d2, f"{self.base}/g/{gid}", "--prompt", "Wire them together.")
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertIn("W-1  [waiting]  0 of 3 settled", made.stdout)
        self.assertIn("resumes claude-code session sess-w", made.stdout)
        resumer = subprocess.Popen(
            [sys.executable, "-m", "decisions", "resumer", "run", "--command",
             f'echo "$DECISION_EVENT|$WAIT_ID|$RESUME_PROMPT" | tr "\\n" " " >> {out}; echo >> {out}'],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            resumer.stdout.readline()
            self.call("POST", f"/api/decisions/{d1}/resolve", {"selected": ["1"], "note": "we run it"}, actor="me")
            self.call("PATCH", f"/api/decisions/{d2}", {"due_at": self.past(), "due_reason": "r"})
            self.store.expire_due()
            time.sleep(0.5)
            self.assertFalse(os.path.exists(out))  # held, not woken one by one
            self.call("PATCH", f"/api/goals/{gid}", {"status": "achieved"}, actor="me", expect=200)
            deadline = time.time() + 10
            while self.call("GET", "/api/waits/W-1")["resume_state"]["status"] != "finished" and time.time() < deadline:
                time.sleep(0.1)
            self.assertEqual(self.call("GET", "/api/waits/W-1")["resume_state"]["status"], "finished")
            time.sleep(0.3)
        finally:
            resumer.terminate(); resumer.wait()
        lines = open(out).read().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("wait.done|W-1|[decisions] W-1: everything you waited for is settled."))
        self.assertIn(f'{d1} "Which cache?" was resolved by me: Redis. Note: we run it.', lines[0])
        self.assertIn(f'{d2} "Which queue?" expired', lines[0])
        self.assertIn(f'{gid} "Subgoal done elsewhere" was achieved by me.', lines[0])
        self.assertIn("Wire them together.", lines[0])
        got = run("get", "W-1").stdout
        self.assertIn("W-1  [done]  3 of 3 settled", got)
        self.assertIn("Redis  (by me: we run it)", got)
        cancel = run("after", "--cancel", "W-1")
        self.assertIn("is done: there's nothing to call off", cancel.stderr)

    def test_decide_wait_on_several_waits_until_they_are_all_settled(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_ACTOR": "agent"}
        d1, d2 = self.create()["id"], self.create()["id"]
        gid = self.goal("Ship it")["id"]
        wait = lambda *a: subprocess.Popen([sys.executable, "-m", "decisions", "wait", *a], env=env,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        waiter = wait(d1, d2, gid)
        for _ in range(50):
            if any(x["kind"] == "long-poll" for x in self.call("GET", f"/api/decisions/{d1}/listeners")["listeners"]):
                break
            time.sleep(0.1)
        # It's a live wait on each of them, which the resumer leaves to hear for itself.
        live = self.call("GET", f"/api/goals/{gid}/listeners")["listeners"]
        self.assertEqual(live[0]["actor"], "agent")
        self.assertIn("goal.achieved", live[0]["events"])
        self.call("POST", f"/api/decisions/{d1}/resolve", {"selected": ["1"]}, actor="me")
        time.sleep(0.5)
        self.assertIsNone(waiter.poll())
        # A comment for the agent ends it early, with the way to keep waiting.
        self.call("POST", f"/api/decisions/{d2}/comments", {"text": "cheaper ones?"}, actor="me", expect=201)
        out, err = waiter.communicate(timeout=10)
        self.assertEqual(waiter.returncode, 0, err)
        self.assertTrue(out.startswith(f"event: decision.told on {d2}\nme commented, for you: cheaper ones?"))
        self.assertIn(f"{d1}  [resolved]  Which jacket? -> Wool coat", out)
        again = out.strip().splitlines()[-1]
        self.assertRegex(again, rf"^to keep waiting: decide wait {d1} {d2} {gid} --after \d+$")
        waiter = wait(*again.split("decide wait ", 1)[1].split())
        time.sleep(0.5)
        self.call("POST", f"/api/decisions/{d2}/resolve", {"selected": ["2"]}, actor="me")
        self.call("PATCH", f"/api/goals/{gid}", {"status": "abandoned"}, actor="me", expect=200)
        out, err = waiter.communicate(timeout=10)
        self.assertEqual(waiter.returncode, 0, err)
        self.assertTrue(out.startswith("event: wait.done: all of them are settled\n"))
        self.assertIn(f"{gid}  [abandoned]  Ship it", out)
        # Already settled: it says so at once.
        done = subprocess.run([sys.executable, "-m", "decisions", "wait", d1, gid], env=env, capture_output=True,
                              text=True, timeout=10)
        self.assertTrue(done.stdout.startswith("event: wait.done"))

    def test_a_wait_tells_of_what_was_reopened_before_its_session_heard_it(self):
        resume = {"session_id": "sess-w", "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        d1, gid = self.create(resume=resume)["id"], self.goal("Ship it")["id"]
        self.call("POST", "/api/waits", {"on": [d1, gid], "resume": resume}, expect=201)
        self.call("PATCH", f"/api/goals/{gid}", {"status": "achieved"}, actor="me", expect=200)
        self.call("POST", f"/api/decisions/{d1}/resolve", {"selected": ["1"]}, actor="me")
        self.call("POST", f"/api/decisions/{d1}/reopen", {}, actor="me", expect=200)
        self.call("PATCH", f"/api/goals/{gid}", {"status": "active"}, actor="me", expect=200)
        prompt = cli._wait_resume_prompt(self.call("GET", "/api/waits/W-1"))
        self.assertIn(f'{d1} "Which jacket?" was reopened and is open', prompt)
        self.assertIn(f'{gid} "Ship it" was taken up again and is active', prompt)
        self.assertNotIn("was cancelled", prompt)

    def test_decide_wait_on_several_acks_each_decision(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_ACTOR": "agent",
                            "DECISIONS_STATE_DIR": os.path.join(self.tmp, "state"),
                            "CLAUDE_CODE_SESSION_ID": "sess-w"}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True, timeout=30)
        hook = {"url": "http://127.0.0.1:9/x", "require_ack": True}
        d1, d2 = self.create(webhooks=[hook])["id"], self.create(webhooks=[hook])["id"]
        for d in (d1, d2):
            self.call("POST", f"/api/decisions/{d}/resolve", {"selected": ["1"]}, actor="me")
        acked = lambda: [bool(x["acked_at"]) for d in (d1, d2)
                         for x in self.call("GET", f"/api/deliveries?decision={d}")["deliveries"]]
        self.assertEqual(acked(), [False, False])
        out = run("wait", d1, d2, "--ack")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(acked(), [True, True])

    def test_decide_after_says_a_standard_only_settles_when_retired(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_ACTOR": "agent",
                            "DECISIONS_STATE_DIR": os.path.join(self.tmp, "state"),
                            "CLAUDE_CODE_SESSION_ID": "sess-w"}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True, timeout=30)
        std = self.goal("Stay current", kind="standard")["id"]
        out = run("after", std)
        self.assertIn(f"{std} is a standard: it's never achieved", out.stderr)
        self.assertIn(f"resumes once {std} is settled", run("session").stdout)

    # ---------------------------------------------------------------- keeping open decisions accurate

    def test_editing_an_open_decision_tells_those_that_depend_on_it(self):
        mine = {"session_id": "sess-a", "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        b = self.create(title="Which fabric?")["id"]
        a = self.create(title="Which jacket?", resume=mine, depends_on=[{"decision": b}])["id"]
        state = lambda: self.call("GET", f"/api/decisions/{a}")["resume_state"]
        edits = lambda: [e for e in self.call("GET", f"/api/decisions/{a}/events")["events"] if e["type"] == "dependency.edited"]
        # One edit of what's being decided, options and all, is one piece of news, with what changed.
        self.call("PATCH", f"/api/decisions/{b}", {
            "title": "Which fabric for autumn?", "context": "For **autumn**.\nIt rains a lot.",
            "add_options": [{"label": "Fleece", "description": "Warm when wet", "attributes": {"price": 500}}],
            "remove_options": ["sku-3"]}, actor="me", expect=200)
        (ev,) = edits()
        self.assertEqual((ev["actor"], ev["data"]["decision"], ev["data"]["title"], ev["data"]["by"]),
                         ("dependency", b, "Which fabric for autumn?", "me"))
        self.assertEqual(ev["data"]["diff"], [
            'title: "Which fabric?" → "Which fabric for autumn?"', "context:", "  @@ -1 +1,2 @@", "   For **autumn**.",
            "  +It rains a lot.", '- option "sku-3": Parka  (price=3100)',
            '+ option "3": Fleece — Warm when wet  (price=500)'])
        st = state()
        self.assertEqual((st["status"], st["trigger"], st["trigger_seq"], [u["decision"] for u in st["updates"]]),
                         ("pending", "dependency.edited", ev["seq"], [b]))
        # What isn't about the question (its deadline, its tags) isn't news.
        self.call("PATCH", f"/api/decisions/{b}", {"due_at": "2099-01-01T00:00:00Z", "tags": ["x"]}, actor="me")
        self.assertEqual(len(edits()), 1)
        # An edit by the dependent's own session is logged, but isn't news for it: it made it.
        self.call("PATCH", f"/api/decisions/{b}/options/1", {"label": "Merino wool"}, session="sess-a", expect=200)
        self.assertEqual(len(edits()), 2)
        self.assertEqual(edits()[-1]["data"]["session"], "sess-a")
        self.assertEqual(state()["trigger_seq"], ev["seq"])
        # Everything it hasn't heard comes along in one wake-up.
        self.call("PATCH", f"/api/decisions/{b}/options", [{"id": "2", "attributes": {"price": 950}}], actor="me")
        st = state()
        self.assertEqual([u["diff"] for u in st["updates"]], [ev["data"]["diff"], ['option "2" (Rain shell): price 900 → 950']])
        self.assertNotIn("session", st["updates"][0])
        self.call("DELETE", f"/api/decisions/{b}/options/2", actor="me", expect=200)
        self.assertEqual(edits()[-1]["data"]["diff"], ['- option "2": Rain shell  (color=green, price=950)'])
        # Once it's decided, it isn't being tended any more: its dependents follow its outcome instead.
        self.call("POST", f"/api/decisions/{b}/resolve", {"selected": ["1"]}, actor="me", expect=200)
        n = len(edits())
        self.call("PATCH", f"/api/decisions/{b}", {"title": "Typo fixed"}, actor="me", expect=200)
        self.assertEqual(len(edits()), n)
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_decide_edit_tends_options_and_dependencies(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_ACTOR": "agent"}
        env.pop("CLAUDE_CODE_SESSION_ID", None)
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True, timeout=30)
        b, a = self.create(title="Which fabric?")["id"], self.create()["id"]
        out = run("edit", a, "--depends-on", f"{b}=1,2")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual([(x["decision"], x["when"]) for x in self.call("GET", f"/api/decisions/{a}")["depends_on"]],
                         [(b, ["1", "2"])])
        # A live wait hears an edit to what it depends on, with what changed.
        waiter = subprocess.Popen([sys.executable, "-m", "decisions", "wait", a], env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        for _ in range(50):
            if any(x["kind"] == "long-poll" for x in self.call("GET", f"/api/decisions/{a}/listeners")["listeners"]):
                break
            time.sleep(0.1)
        out = run("edit", b, "-o", "Fleece", "--describe", "Warm when wet", "--attr", "price=500", "--drop-option", "sku-3")
        self.assertEqual(out.returncode, 0, out.stderr)
        heard, err = waiter.communicate(timeout=10)
        self.assertTrue(heard.startswith(f'event: dependency.edited\n{b} "Which fabric?", edited by agent:\n'), heard + err)
        self.assertIn('  + option "3": Fleece — Warm when wet  (price=500)', heard)
        self.assertIn(f"Check that {a} still asks the right question", heard)
        self.assertEqual([o["label"] for o in self.call("GET", f"/api/decisions/{b}")["options"]],
                         ["Wool coat", "Rain shell", "Fleece"])
        out = run("fill", b, "-o", "1", "--label", "Merino wool", "--describe", "Itchy")
        self.assertEqual(out.returncode, 0, out.stderr)
        o = self.call("GET", f"/api/decisions/{b}")["options"][0]
        self.assertEqual((o["label"], o["description"]), ("Merino wool", "Itchy"))
        self.assertEqual(run("edit", a, "--drop-depends-on", b).returncode, 0)
        self.assertEqual(self.call("GET", f"/api/decisions/{a}")["depends_on"], [])
        self.assertIn(f"doesn't depend on {b}", run("edit", a, "--drop-depends-on", b).stderr)
        # A comment on an open decision is no place to change it: decide comment says where.
        out = run("comment", a, "Actually, also consider fleece.")
        self.assertIn(f"{a} is still open", out.stderr)
        self.assertIn(f"decide edit {a}", out.stderr)
        self.call("POST", f"/api/decisions/{a}/resolve", {"selected": ["1"]}, actor="me", expect=200)
        self.assertEqual(run("comment", a, "Done.").stderr, "")

    def test_decide_after_asks_whether_the_decisions_depend_on_each_other(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "CLAUDE_CODE_SESSION_ID": "sess-n"}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True, timeout=30)
        d1 = run("create", "-q", "--title", "Which cache?", "-o", "Redis", "--id", "redis", "-o", "CDN").stdout.strip()
        d2 = run("create", "-q", "--title", "Which client library?", "-o", "redis-py").stdout.strip()
        gid = self.goal("Fast search")["id"]
        out = run("after", d1, d2, gid, "-q")
        self.assertEqual(out.stdout.strip(), "W-1")
        self.assertIn(f'think through whether these depend on each other: {d1} "Which cache?", {d2} "Which client '
                      f'library?" are open side by side', out.stderr)
        self.assertIn(f"decide edit {d2} --depends-on {d1}=redis  {d2} only applies if {d1} picks redis", out.stderr)
        self.assertEqual(run("edit", d2, "--depends-on", f"{d1}=redis").returncode, 0)
        out = run("after", d1, d2, gid, "-q")
        self.assertEqual((out.stdout.strip(), out.stderr), ("W-1", ""))

    def test_resumer_tells_the_dependent_session_what_changed_upstream(self):
        state = os.path.join(self.tmp, "state")
        out = os.path.join(self.tmp, "resumed.txt")
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_STATE_DIR": state,
                            "CLAUDE_CODE_SESSION_ID": "sess-a"}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True, timeout=30)
        b = self.create(title="Which fabric?")["id"]
        a = run("create", "-q", "--title", "Which jacket?", "-o", "Coat", "--depends-on", b).stdout.strip()
        resumer = subprocess.Popen(
            [sys.executable, "-m", "decisions", "resumer", "run", "--command",
             f'echo "$DECISION_EVENT|$RESUME_PROMPT" | tr "\\n" " " >> {out}; echo >> {out}'],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            resumer.stdout.readline()
            # This session's own edit to what it depends on: it knows, so it isn't woken.
            self.assertEqual(run("edit", b, "--title", "Which fabric, really?").returncode, 0)
            # The user's edit is news.
            self.call("PATCH", f"/api/decisions/{b}/options/1", {"label": "Merino wool"}, actor="me", expect=200)
            deadline = time.time() + 10
            while self.call("GET", f"/api/decisions/{a}")["resume_state"]["status"] != "finished" and time.time() < deadline:
                time.sleep(0.1)
            self.assertEqual(self.call("GET", f"/api/decisions/{a}")["resume_state"]["trigger"], "dependency.edited")
            time.sleep(0.3)
        finally:
            resumer.terminate(); resumer.wait()
        self.assertTrue(os.path.exists(out), resumer.stdout.read())
        lines = open(out).read().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith(f'dependency.edited|[decisions] {a} "Which jacket?" depends on a decision '
                                            f'that was edited while both are still open: {b} "Which fabric, really?", '
                                            f'edited by me:   option "1": label "Wool coat" → "Merino wool"'), lines[0])
        self.assertIn("not in a comment", lines[0])
        self.assertIn("you'll be resumed when it's decided", lines[0])

    # ---------------------------------------------------------------- comments

    def test_a_comment_reaches_the_agent_unless_it_is_kept_quiet(self):
        resume = {"session_id": "sess-c", "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        did = self.create(resume=resume)["id"]
        everything = Receiver()
        self.call("POST", "/api/webhooks", {"url": everything.url, "events": ["*"]}, expect=201)
        start = self.call("GET", "/api/config")["cursor"]
        state = lambda: self.call("GET", f"/api/decisions/{did}")["resume_state"]
        self.assertEqual(state(), {"status": "armed"})

        # Sent to the agent (the default): its session is to be woken with it.
        told = self.call("POST", f"/api/decisions/{did}/comments", {"text": "Less text, please"}, actor="me", expect=201)
        self.assertEqual(told["type"], "decision.told")
        st = state()
        self.assertEqual((st["status"], st["trigger"], st["trigger_seq"]), ("pending", "decision.told", told["seq"]))
        self.assertEqual([(c["actor"], c["text"]) for c in st["comments"]], [("me", "Less text, please")])
        self.assertNotIn("also", st)

        # Kept quiet: it's logged and on the page, and nobody is told.
        quiet = self.call("POST", f"/api/decisions/{did}/comments", {"text": "note to self", "quiet": True},
                          actor="me", expect=201)
        self.assertEqual(quiet["type"], "decision.commented")
        self.assertEqual(state()["trigger_seq"], told["seq"])
        feed = lambda types: [e["type"] for e in self.call("GET", f"/api/events?after={start}&types={types}")["events"]]
        self.assertEqual(feed("*"), ["decision.told"])
        self.assertEqual(feed("decision.*"), ["decision.told"])
        self.assertEqual(feed("decision.commented"), ["decision.commented"])  # unless asked for by name
        self.assertIn("decision.commented", [e["type"] for e in self.call("GET", f"/api/decisions/{did}/events")["events"]])
        self.assertTrue(everything.wait_for(1))
        time.sleep(0.5)
        self.assertEqual([json.loads(b)["event"]["type"] for _, b in everything.received], ["decision.told"])
        self.assertEqual(json.loads(everything.received[0][1])["event"]["data"], {"text": "Less text, please"})
        # A live wait wakes on a comment for the agent by default, not on a quiet one.
        cursor = told["seq"]
        res = self.call("GET", f"/api/decisions/{did}/wait?timeout=0.5&after={cursor}")
        self.assertTrue(res["timed_out"])
        again = self.call("POST", f"/api/decisions/{did}/comments", {"text": "And a diagram"}, actor="me", expect=201)
        res = self.call("GET", f"/api/decisions/{did}/wait?timeout=2&after={cursor}")
        self.assertEqual((res["event"]["type"], res["event"]["data"]["text"]), ("decision.told", "And a diagram"))

        # Once the session was woken with the first, the next wake-up tells it only what came after.
        self.call("POST", f"/api/decisions/{did}/resume-events", {"status": "started", "trigger_seq": again["seq"]},
                  actor="resumer", expect=201)
        self.call("POST", f"/api/decisions/{did}/resume-events", {"status": "finished", "trigger_seq": again["seq"]},
                  actor="resumer", expect=201)
        self.assertNotIn("comments", state())  # what it was woken with is no longer news
        self.assertEqual(state()["status"], "finished")
        last = self.call("POST", f"/api/decisions/{did}/comments", {"text": "Bigger font"}, actor="me", expect=201)
        self.assertEqual([c["text"] for c in state()["comments"]], ["Bigger font"])

        # Decided before the session heard that comment: one wake-up, with the comment and the outcome.
        self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["1"]}, actor="me")
        st = state()
        self.assertEqual((st["status"], st["trigger"]), ("pending", "decision.resolved"))
        self.assertEqual([c["text"] for c in st["comments"]], ["Bigger font"])
        after = self.call("POST", f"/api/decisions/{did}/comments", {"text": "Ship it today"}, actor="me", expect=201)
        st = state()
        self.assertEqual((st["trigger"], st["trigger_seq"]), ("decision.told", after["seq"]))
        self.assertEqual(st["also"]["trigger"], "decision.resolved")
        self.assertEqual([c["text"] for c in st["comments"]], ["Bigger font", "Ship it today"])
        # A report on an earlier wake-up doesn't count for this one.
        self.call("POST", f"/api/decisions/{did}/resume-events", {"status": "finished", "trigger_seq": last["seq"]},
                  actor="resumer", expect=201)
        self.assertEqual(state()["status"], "pending")
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])
        self.call("POST", f"/api/decisions/{did}/comments", {"text": " "}, expect=400)
        self.call("POST", f"/api/decisions/{did}/comments", {"text": "x", "quiet": "yes"}, expect=400)

    def test_resumer_tells_the_agent_your_comment_unless_it_hears_it_live(self):
        out = os.path.join(self.tmp, "resumed.txt")
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_STATE_DIR": os.path.join(self.tmp, "state"), "CLAUDE_CODE_SESSION_ID": "sess-t"}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                           capture_output=True, text=True)
        did = decide("create", "--title", "Which layout?", "-o", "Cards", "-o", "Table", "-q").stdout.strip()
        state = lambda: self.call("GET", f"/api/decisions/{did}")["resume_state"]
        def until(*statuses):
            for _ in range(150):
                if state()["status"] in statuses:
                    break
                time.sleep(0.1)
            return state()
        def records():
            if not os.path.exists(out):
                return []
            with open(out) as fh:
                return fh.read().split("<<END>>\n")[:-1]
        resumer = subprocess.Popen(
            [sys.executable, "-m", "decisions", "resumer", "run", "--command",
             f'echo "$DECISION_EVENT|$RESUME_PROMPT" >> {out}; echo "<<END>>" >> {out}'],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            resumer.stdout.readline()
            time.sleep(0.3)
            # Kept quiet: nobody is woken. An agent's own comment is always quiet.
            self.call("POST", f"/api/decisions/{did}/comments", {"text": "hmm", "quiet": True}, actor="me", expect=201)
            self.assertEqual(decide("comment", did, "Added a table option").returncode, 0)
            time.sleep(1)
            self.assertEqual((records(), state()), ([], {"status": "armed"}))
            # Sent to the agent: its session is resumed with the comment, told it's still open.
            self.call("POST", f"/api/decisions/{did}/comments", {"text": "Less text, more pictures"}, actor="me",
                      expect=201)
            self.assertEqual(until("finished", "failed")["status"], "finished")
            self.assertEqual(len(records()), 1)
            prompt = records()[0]
            self.assertTrue(prompt.startswith(f'decision.told|[decisions] {did} "Which layout?": the user commented'))
            for part in ("- me: Less text, more pictures", "still open", "end your turn without waiting",
                         f"decide comment {did}"):
                self.assertIn(part, prompt)
            self.assertNotIn("hmm", prompt)
            # A session still in `decide wait` hears it there, and the resumer leaves it alone.
            waiter = subprocess.Popen([sys.executable, "-m", "decisions", "wait", did], env=env,
                                      stdout=subprocess.PIPE, text=True)
            for _ in range(50):
                if any(x["kind"] == "long-poll" for x in self.call("GET", f"/api/decisions/{did}/listeners")["listeners"]):
                    break
                time.sleep(0.1)
            self.call("POST", f"/api/decisions/{did}/comments", {"text": "Bigger font"}, actor="me", expect=201)
            heard = waiter.communicate(timeout=15)[0].splitlines()
            self.assertEqual(heard[:2], ["event: decision.told", "me commented, for you: Bigger font"])
            self.assertEqual(until("skipped")["status"], "skipped")
            # Its wait long over, the session is woken again; then decided, it hears only the outcome.
            time.sleep(5.5)
            self.call("POST", f"/api/decisions/{did}/comments", {"text": "Prefer cards"}, actor="me", expect=201)
            self.assertEqual(until("finished")["trigger"], "decision.told")
            self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["1"], "note": "go"}, actor="me")
            for _ in range(150):
                if len(records()) == 3:
                    break
                time.sleep(0.1)
            self.assertIn("- me: Prefer cards", records()[1])
            self.assertNotIn("Bigger font", records()[1])  # heard live
            self.assertTrue(records()[2].startswith("decision.resolved|"), records())
            self.assertNotIn("Prefer cards", records()[2])  # heard already
        finally:
            resumer.terminate(); resumer.wait()

    def test_a_comment_on_a_goal_reaches_the_session_that_owns_its_proof(self):
        gid = self.goal("Ship the beta")["id"]
        # Nobody owns it yet: the comment is logged, and there's nobody to wake.
        early = self.call("POST", f"/api/goals/{gid}/comments", {"text": "Keep it small"}, actor="me", expect=201)
        self.assertEqual(early["type"], "goal.told")
        quiet = self.call("POST", f"/api/goals/{gid}/comments", {"text": "for me", "quiet": True}, actor="me", expect=201)
        self.assertEqual(quiet["type"], "goal.commented")
        types = [e["type"] for e in self.call("GET", f"/api/goals/{gid}/events")["events"]]
        self.assertEqual(types[-2:], ["goal.told", "goal.commented"])
        self.assertEqual([e["type"] for e in self.call("GET", f"/api/events?goal={gid}&types=goal.*")["events"]],
                         ["goal.created", "goal.told"])
        # Once it has a steward, what you send the agent wakes it, with what nobody had heard before that.
        self.call("PUT", f"/api/goals/{gid}/proof", {
            "success": "x", "command": "true", "machine": "mb", "cwd": self.tmp,
            "steward": {"session_id": "sess-g", "cwd": self.tmp, "agent": "claude-code", "machine": "mb"}}, expect=200)
        proof_state = lambda: self.call("GET", f"/api/goals/{gid}")["steward_state"]
        self.assertEqual((proof_state()["status"], [c["text"] for c in proof_state()["comments"]]), ("pending", ["Keep it small"]))
        told = self.call("POST", f"/api/goals/{gid}/comments", {"text": "Also check the logs"}, actor="me", expect=201)
        st = proof_state()
        self.assertEqual((st["status"], st["trigger"], st["trigger_seq"]), ("pending", "goal.told", told["seq"]))
        self.assertEqual([c["text"] for c in st["comments"]], ["Keep it small", "Also check the logs"])
        # Agreeing after it: the agreement is the news, with the comments it hasn't heard.
        hash_ = self.call("GET", f"/api/goals/{gid}")["proof"]["hash"]
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": hash_}, actor="me", expect=200)
        st = proof_state()
        self.assertEqual(st["trigger"], "proof.agreed")
        self.assertEqual(len(st["comments"]), 2)
        # A comment after the agreement it hasn't heard: told together.
        self.call("POST", f"/api/goals/{gid}/comments", {"text": "Use staging"}, actor="me", expect=201)
        st = proof_state()
        self.assertEqual((st["trigger"], st["also"]["trigger"]), ("goal.told", "proof.agreed"))
        self.call("POST", f"/api/goals/{gid}/resume-events", {"status": "finished", "trigger_seq": st["trigger_seq"]},
                  actor="resumer", expect=201)
        self.assertEqual(proof_state()["status"], "finished")
        self.call("POST", "/api/goals/G-99/comments", {"text": "x"}, expect=404)

    def test_a_comment_on_a_closed_decision_or_goal_says_where_it_stands(self):
        resume = {"session_id": "sess-c", "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        def prompt(did):
            self.call("POST", f"/api/decisions/{did}/comments", {"text": "Now do X"}, actor="me", expect=201)
            return cli._resume_prompt(self.call("GET", f"/api/decisions/{did}"))
        # Nothing wakes a session with a cancellation, so it may well not know.
        cancelled = self.create(resume=resume)["id"]
        self.call("POST", f"/api/decisions/{cancelled}/cancel", {"note": "not needed"}, actor="me")
        said = prompt(cancelled)
        self.assertIn("It was cancelled by me: not needed.", said)
        self.assertNotIn("heard that already", said)
        # Nor with a resolution that was kept from the resumer.
        silenced = self.create(resume=resume)["id"]
        self.call("POST", f"/api/decisions/{silenced}/resolve", {"selected": ["1"], "note": "go",
                                                                  "silence": ["resumer"]}, actor="me")
        said = prompt(silenced)
        self.assertIn("It was resolved by me: ", said)
        self.assertIn("Note: go.", said)
        self.assertNotIn("heard that already", said)
        # A goal that's no longer active has nothing left to prove.
        gid = self.goal("Ship the beta")["id"]
        self.call("PUT", f"/api/goals/{gid}/proof", {
            "success": "x", "command": "true", "machine": "mb", "cwd": self.tmp, "steward": resume}, expect=200)
        self.call("PATCH", f"/api/goals/{gid}", {"status": "abandoned"}, actor="me")
        self.call("POST", f"/api/goals/{gid}/comments", {"text": "Clean up after it"}, actor="me", expect=201)
        said = cli._goal_resume_prompt(self.call("GET", f"/api/goals/{gid}"))
        self.assertIn("The goal is abandoned", said)
        self.assertNotIn("decide goal ready", said)

    def test_decide_watch_prints_the_comment_it_was_sent(self):
        did = self.create()["id"]
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        watch = subprocess.Popen([sys.executable, "-m", "decisions", "watch", did], env=env, cwd=self.tmp,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            watch.stderr.readline()  # the webhook is registered
            self.call("POST", f"/api/decisions/{did}/comments", {"text": "Less text"}, actor="me", expect=201)
            out = watch.communicate(timeout=15)[0]
        finally:
            watch.kill()
        self.assertIn("event: decision.told\nme commented, for you: Less text\n", out)
        self.assertEqual(cli._payload_env({"event": {"type": "decision.told", "data": {"text": "hi"}},
                                           "delivery": {"id": "d"}}, "f")["DECISION_COMMENT"], "hi")

    # ---------------------------------------------------------------- dependencies

    def caching(self, **extra):
        return self.create(title="Which cache?", options=[{"id": "redis", "label": "Redis"},
                                                          {"id": "http", "label": "HTTP cache"}], **extra)

    def types(self, did):
        return [(e["type"], e["actor"]) for e in self.call("GET", f"/api/decisions/{did}/events")["events"]]

    def test_a_dependent_decision_is_locked_until_its_upstream_is_decided(self):
        up = self.caching()
        client = self.create(title="Which Redis client?",
                             depends_on=[{"decision": up["id"], "when": ["redis"], "note": "only with Redis"}])
        later = self.create(title="Cache TTL?", depends_on=[up["id"]], due_at=self.past(), due_reason="r")
        self.assertEqual(client["waiting_on"], [up["id"]])
        self.assertIsNone(client["due_at"])  # the clock starts once it can be decided
        dep = client["depends_on"][0]
        self.assertEqual((dep["state"], dep["when"], dep["when_labels"], dep["note"]),
                         ("waiting", ["redis"], ["Redis"], "only with Redis"))
        affects = self.call("GET", f"/api/decisions/{up['id']}")["affects"]
        self.assertEqual([(a["decision"], a["when"]) for a in affects], [(client["id"], ["redis"]), (later["id"], None)])
        listed = {d["id"]: d for d in self.call("GET", "/api/decisions")["decisions"]}
        self.assertEqual(listed[client["id"]]["waiting_on"], [up["id"]])
        self.assertIn("waits on", self.call("POST", f"/api/decisions/{client['id']}/resolve", {"selected": ["1"]},
                                            expect=409)["error"])
        # Waiting decisions don't expire, even past their own due_at.
        self.assertEqual(self.store.expire_due(), [])
        self.assertIn(f"Depends on:** {up['id']}", self.call("GET", f"/api/decisions/{client['id']}/markdown"))

        self.call("POST", f"/api/decisions/{up['id']}/resolve", {"selected": ["redis"]}, actor="me", expect=200)
        for d in (client, later):
            d = self.call("GET", f"/api/decisions/{d['id']}")
            self.assertEqual((d["status"], d["waiting_on"]), ("open", []))
            self.assertGreater(d["due_at"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * 86400)))
            self.assertEqual(self.types(d["id"])[-1], ("decision.unblocked", "dependency"))
        self.call("POST", f"/api/decisions/{client['id']}/resolve", {"selected": ["1"]}, expect=200)

    def test_a_conditional_dependency_cancels_down_the_chain(self):
        rx = Receiver()
        self.call("POST", "/api/webhooks", {"url": rx.url, "events": ["decision.cancelled"]}, expect=201)
        up = self.caching()
        client = self.create(title="Which Redis client?", depends_on=[{"decision": up["id"], "when": "redis"}])
        pool = self.create(title="Pool size?", depends_on=[{"decision": client["id"], "when": ["1"]}])
        docs = self.create(title="Document it?", depends_on=[client["id"]])
        self.assertEqual(pool["waiting_on"], [client["id"]])
        self.call("POST", f"/api/decisions/{up['id']}/resolve", {"selected": ["http"]}, actor="me", expect=200)
        status = lambda d: self.call("GET", f"/api/decisions/{d['id']}")["status"]
        self.assertEqual([status(d) for d in (client, pool, docs)], ["cancelled", "cancelled", "open"])
        ev = self.call("GET", f"/api/decisions/{client['id']}/events")["events"][-1]
        self.assertEqual((ev["type"], ev["actor"]), ("decision.cancelled", "dependency"))
        self.assertIn(f"{up['id']} was resolved with http", ev["data"]["note"])
        # Depending on something cancelled is settled for a plain dependency: it can be decided now.
        self.assertEqual(self.types(docs["id"])[-1], ("decision.unblocked", "dependency"))
        self.assertTrue(rx.wait_for(2))
        # It can't come back while the premise is false, nor can a new one be built on it.
        self.assertIn("only applies if", self.call("POST", f"/api/decisions/{client['id']}/reopen", {},
                                                   expect=409)["error"])
        self.call("POST", "/api/decisions", {"title": "x", "depends_on": [{"decision": up["id"], "when": ["redis"]}]},
                  expect=409)
        # Change the upstream, and it can.
        self.call("POST", f"/api/decisions/{up['id']}/resolve", {"selected": ["redis"]}, actor="me", expect=200)
        self.assertEqual(self.call("POST", f"/api/decisions/{client['id']}/reopen", {}, expect=200)["waiting_on"], [])

    def test_a_decision_another_sessions_decision_cancelled_wakes_the_one_that_asked_it(self):
        from decisions import cli
        session = lambda sid: {"session_id": sid, "agent": "claude-code", "machine": "mb", "cwd": "/tmp"}
        on = lambda up, when: [{"decision": up["id"], "when": when}]
        get = lambda d: self.call("GET", f"/api/decisions/{d['id']}")
        hears = lambda d: self.call("GET", f"/api/decisions/{d['id']}/listeners")["listeners"][0]["events"]
        up = self.caching(resume=session("a"))
        theirs = self.create(title="Which client?", depends_on=on(up, "redis"), resume=session("b"))
        mine = self.create(title="Which region?", depends_on=on(up, "redis"), resume=session("a"))
        after = self.create(title="Pool size?", depends_on=on(theirs, "1"), resume=session("b"))
        by_hand = self.create(title="Which logo?", resume=session("b"))
        held = self.create(title="Which port?", depends_on=on(up, "redis"), resume=session("c"))
        wait = self.call("POST", "/api/waits", {"on": [held["id"], by_hand["id"]], "resume": session("c")}, expect=201)["id"]
        self.assertEqual([("decision.cancelled" in hears(d)) for d in (up, theirs, mine, by_hand)], [False, True, False, False])
        self.call("POST", f"/api/decisions/{up['id']}/resolve", {"selected": ["http"]}, actor="me", expect=200)
        # Another session's is told, once: with it goes what it cancelled in turn.
        st = get(theirs)["resume_state"]
        self.assertEqual((st["status"], st["trigger"]), ("pending", "decision.cancelled"))
        self.assertEqual(get(after)["resume_state"]["status"], "armed")
        prompt = cli._decision_wakeup(get(theirs))["prompt"]
        for part in (f'{theirs["id"]} "Which client?" was cancelled for you', f"{up['id']} was resolved with http",
                     f'That cancelled {after["id"]} "Pool size?", which no longer applies', "Stop that part"):
            self.assertIn(part, prompt)
        self.assertEqual([x["id"] for x in self.call("GET", "/api/resumer/due?machine=mb")["due"]], [up["id"], theirs["id"]])
        # The session that asked both hears it with the answer to the first.
        self.assertEqual(get(mine)["resume_state"]["status"], "armed")
        self.assertIn(f'{mine["id"]} "Which region?"', cli._decision_wakeup(get(up))["prompt"])
        # One whose wait covers it hears it with the rest.
        st = get(held)["resume_state"]
        self.assertEqual((st["status"], st["wait"]["id"]), ("held", wait))
        # What somebody cancels on purpose wakes nobody.
        self.call("POST", f"/api/decisions/{by_hand['id']}/cancel", {"note": "No logo"}, actor="me", expect=200)
        self.assertEqual(get(by_hand)["resume_state"]["status"], "armed")
        # Once it could apply again, it isn't said to be cancelled by it.
        self.call("POST", f"/api/decisions/{up['id']}/resolve", {"selected": ["redis"]}, actor="me", expect=200)
        self.assertEqual(get(up)["cancelled_with"], [])

    def test_resumer_tells_of_a_cancelled_branch_and_asks_for_a_description(self):
        out = os.path.join(self.tmp, "resumed.txt")
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_STATE_DIR": os.path.join(self.tmp, "state")}
        mine = uuid.uuid4()  # its own: any command on this machine with a "b" in it would hold it up
        session = lambda sid: {"session_id": f"{sid}-{mine}", "agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        up = self.caching()
        gone = self.create(title="Which client?", depends_on=[{"decision": up["id"], "when": "redis"}], resume=session("b"))["id"]
        bare, told = (self.call("POST", "/api/decisions", {"title": t, "options": [{"label": "A"}], "resume": session(t)},
                                expect=201)["id"] for t in ("bare", "told"))
        state = lambda d: self.call("GET", f"/api/decisions/{d}")["resume_state"]["status"]
        resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run", "--command",
                                    f'echo "$DECISION_EVENT|$RESUME_SESSION_ID|$RESUME_PROMPT" >> {out}'],
                                   env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            resumer.stdout.readline()
            self.call("POST", f"/api/decisions/{up['id']}/resolve", {"selected": ["http"]}, actor="me", expect=200)
            option = lambda d, **x: self.call("POST", f"/api/decisions/{d}/options", {"label": "Mine", "suggested": True} | x,
                                              actor="me", expect=201)
            option(bare)
            option(told, description="The one we had before")
            for _ in range(150):
                if [state(d) for d in (gone, bare, told)] == ["finished", "finished", "skipped"]:
                    break
                time.sleep(0.1)
            self.assertEqual([state(d) for d in (gone, bare, told)], ["finished", "finished", "skipped"])
        finally:
            resumer.terminate()
            resumer.communicate(timeout=10)
        with open(out) as fh:
            runs = sorted(x for x in fh if "|" in x)
        self.assertEqual(len(runs), 2, runs)
        self.assertTrue(runs[0].startswith(f'decision.cancelled|b-{mine}|[decisions] {gone} "Which client?" was cancelled for you'), runs)
        self.assertIn('asked you to fill in a description of their own option "Mine"', runs[1])

    def test_your_own_option_without_a_description_asks_for_one(self):
        from decisions import cli
        did = self.call("POST", "/api/decisions", {"title": "Which?", "options": [{"label": "A"}]}, expect=201)["id"]
        get = lambda: self.call("GET", f"/api/decisions/{did}")
        self.assertEqual(get()["pending_descriptions"], [])  # the agent's own options are its business
        self.call("POST", f"/api/decisions/{did}/options", {"label": "Mine", "suggested": True}, actor="me", expect=201)
        d = get()
        self.assertEqual((d["pending_descriptions"], d["pending_attribute_requests"]), (["2"], {}))
        self.assertIn(f"decide fill {did} -o 2 --describe", cli._summary(d))
        self.call("PATCH", f"/api/decisions/{did}/options/2", {"description": "What it is"}, expect=200)
        self.assertEqual(get()["pending_descriptions"], [])

    def test_an_event_name_there_is_none_of_is_refused(self):
        did, gid = self.create()["id"], self.goal("g")["id"]
        hook = self.call("POST", "/api/webhooks", {"url": "http://127.0.0.1:9/", "events": ["decision.*", "*", "proof.passed"]},
                         expect=201)["id"]
        typo = "decision.resolve"
        for method, path, body in (
                ("POST", "/api/webhooks", {"url": "http://127.0.0.1:9/", "events": [typo]}),
                ("PATCH", f"/api/webhooks/{hook}", {"events": ["decision.resolved", typo]}),
                ("POST", f"/api/decisions/{did}/webhooks", {"url": "http://127.0.0.1:9/", "events": [typo]}),
                ("POST", "/api/decisions", {"title": "x", "webhooks": [{"url": "http://127.0.0.1:9/", "events": [typo]}]}),
                ("GET", f"/api/decisions/{did}/wait?types={typo}&timeout=5", None),
                ("GET", f"/api/watch?on={did},{gid}&types={typo}&timeout=5", None),
                ("GET", f"/api/events?types={typo}&wait=5", None)):
            with self.subTest(path):
                self.assertIn("did you mean decision.resolved", self.call(method, path, body, expect=400)["error"])
        self.assertIn("There are decision.*, ", self.call("GET", "/api/events?types=xyzzy.*", expect=400)["error"])
        self.assertEqual(self.call("GET", f"/api/webhooks")["webhooks"][0]["events"], ["decision.*", "*", "proof.passed"])
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        for args in (["wait", did, "--on", typo], ["goal", "wait", gid, "--on", typo], ["watch", did, "--on", typo],
                     ["wait", did, gid, "--on", typo], ["listen", "--port", "0", "--events", typo]):
            with self.subTest(args=args):
                res = subprocess.run([sys.executable, "-m", "decisions", *args], env=env, capture_output=True, text=True, timeout=20)
                self.assertEqual(res.returncode, 1)
                self.assertIn("did you mean decision.resolved", res.stderr)

    def test_a_goal_made_active_again_runs_its_proof_unless_it_was_achieved(self):
        gid = self.goal("Ship it")["id"]
        spec = {"success": "ok", "command": "true", "machine": "mac", "cwd": "/tmp"}
        p = self.call("PUT", f"/api/goals/{gid}/proof", spec, expect=200)["proof"]
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)
        status = lambda to: self.call("PATCH", f"/api/goals/{gid}", {"status": to}, actor="me", expect=200)["proof"]["run"]
        # Not flagged ready: nobody says it's done.
        status("abandoned")
        self.assertIsNone(status("active"))
        run = self.call("POST", f"/api/goals/{gid}/proof/ready", {}, expect=200)["proof"]["run"]
        self.assertIsNone(status("abandoned"))
        again = status("active")
        self.assertEqual((again["status"], again["requested_by"]), ("requested", "me"))
        self.assertGreater(again["seq"], run["seq"])
        for kind in ("started", "passed"):
            self.call("POST", f"/api/goals/{gid}/proof/events", {"status": kind, "request_seq": again["seq"]}, actor="resumer",
                      expect=201)
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["status"], "achieved")
        # Whoever reopens an achieved goal says it wasn't: running the same proof would only achieve it again.
        self.assertEqual(status("active")["status"], "passed")
        status("abandoned")
        self.assertEqual(status("active")["status"], "passed")

    def test_cli_goal_wait_hears_that_the_goal_was_closed_by_hand(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        gid = self.goal("Ship it")["id"]
        cmd = [sys.executable, "-m", "decisions", "goal", "wait", gid, "--timeout", "20"]
        waiter = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, text=True)
        for _ in range(100):
            if self.call("GET", f"/api/goals/{gid}/listeners")["listeners"]:
                break
            time.sleep(0.1)
        self.call("PATCH", f"/api/goals/{gid}", {"status": "abandoned", "note": "Not worth it"}, actor="me", expect=200)
        heard = waiter.communicate(timeout=20)[0]
        self.assertEqual(heard.splitlines()[:3], ["event: goal.abandoned by me", f"{gid}  [abandoned]  Ship it", "  Not worth it"])
        self.assertNotIn("to keep waiting", heard)
        # Closed before anybody waited, it says so at once.
        late = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual((late.returncode, late.stdout.splitlines()[0]), (0, "event: goal.abandoned"))

    def test_cli_a_check_that_starts_no_sessions_stays_that_way_until_asked(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "CLAUDE_CODE_SESSION_ID": "s1"}
        gid = self.goal("Backups restore", kind="standard")["id"]
        def propose(*args):
            res = subprocess.run([sys.executable, "-m", "decisions", "goal", "proof", gid, *args], env=env, cwd=self.tmp,
                                 capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            return self.call("GET", f"/api/goals/{gid}")["proof"].get("start"), res.stdout
        self.assertIsNone(propose("--command", "true", "--success", "ok", "--no-start")[0])
        start, said = propose("--success", "restores in an hour")
        self.assertIsNone(start)
        self.assertIn("starts no sessions", said)
        self.assertEqual(propose("--start-on", "breached")[0]["on"], ["breached"])
        self.assertEqual(propose("--success", "restores in a minute")[0]["on"], ["breached"])

    def test_changing_an_upstream_flags_what_was_decided_on_it(self):
        up = self.caching()
        down = self.create(title="Cache TTL?", depends_on=[up["id"]])
        self.call("POST", f"/api/decisions/{up['id']}/resolve", {"selected": ["redis"]}, actor="me", expect=200)
        down = self.call("POST", f"/api/decisions/{down['id']}/resolve", {"selected": ["1"]}, actor="me", expect=200)
        self.assertEqual(down["outdated_by"], [])
        self.call("POST", f"/api/decisions/{up['id']}/reopen", {}, actor="me", expect=200)
        down = self.call("GET", f"/api/decisions/{down['id']}")
        # Left as decided, but flagged, and its listeners hear why.
        self.assertEqual((down["status"], down["outdated_by"]), ("resolved", [up["id"]]))
        self.assertEqual(self.types(down["id"])[-1], ("dependency.changed", "dependency"))
        self.assertEqual(self.call("GET", "/api/decisions?status=resolved")["decisions"][0]["outdated_by"], [up["id"]])
        self.call("POST", f"/api/decisions/{down['id']}/resolve", {"selected": ["1"]}, expect=409)
        self.call("POST", f"/api/decisions/{up['id']}/resolve", {"selected": ["http"]}, actor="me", expect=200)
        self.assertEqual(self.call("GET", f"/api/decisions/{down['id']}")["outdated_by"], [up["id"]])
        # Deciding it again (even the same way) confirms it against the new outcome.
        down = self.call("POST", f"/api/decisions/{down['id']}/resolve", {"selected": ["1"]}, actor="me", expect=200)
        self.assertEqual(down["outdated_by"], [])

    def test_confirming_the_same_choice_flags_nothing_further_down(self):
        a = self.caching()
        b = self.create(title="Cache TTL?", depends_on=[a["id"]])
        c = self.create(title="Eviction?", depends_on=[b["id"]])
        resolve = lambda d, pick, **kw: self.call("POST", f"/api/decisions/{d['id']}/resolve",
                                                  {"selected": [pick], **kw}, actor="me", expect=200)
        outdated = lambda d: self.call("GET", f"/api/decisions/{d['id']}")["outdated_by"]
        resolve(a, "redis")
        resolve(b, "1")
        resolve(c, "1")
        self.call("POST", f"/api/decisions/{a['id']}/reopen", {}, actor="me", expect=200)
        resolve(a, "http")
        self.assertEqual((outdated(b), outdated(c)), ([a["id"]], []))
        events = len(self.types(c["id"]))
        resolve(b, "1")  # "Still holds": B comes out as before, so C has nothing to look at again
        self.assertEqual((outdated(b), outdated(c), len(self.types(c["id"]))), ([], [], events))
        resolve(b, "1", note="Shorter, without Redis")  # a new reason is news
        self.assertEqual(outdated(c), [b["id"]])
        self.assertEqual(self.types(c["id"])[-1], ("dependency.changed", "dependency"))

    def test_a_when_naming_a_removed_option_doesnt_block_other_dependency_edits(self):
        up, other = self.caching(), self.create()
        down = self.create(depends_on=[{"decision": up["id"], "when": ["redis"]}])
        self.call("DELETE", f"/api/decisions/{up['id']}/options/redis", actor="me", expect=200)
        deps = [{"decision": up["id"], "when": ["redis"]}, {"decision": other["id"]}]
        d = self.call("PATCH", f"/api/decisions/{down['id']}", {"depends_on": deps}, expect=200)
        self.assertEqual(d["waiting_on"], [up["id"], other["id"]])
        # A `when` that's new or changed still has to name options that exist.
        self.call("PATCH", f"/api/decisions/{down['id']}",
                  {"depends_on": [{"decision": up["id"], "when": ["redis", "http"]}]}, expect=400)

    def test_dependencies_are_validated_and_can_be_dropped(self):
        up, other = self.caching(), self.create()
        self.call("POST", "/api/decisions", {"title": "x", "depends_on": ["D-999"]}, expect=404)
        self.call("POST", "/api/decisions", {"title": "x", "depends_on": [{"decision": up["id"], "when": ["nope"]}]},
                  expect=400)
        self.call("POST", "/api/decisions", {"title": "x", "depends_on": "D-1"}, expect=400)
        down = self.create(depends_on=[up["id"]])
        self.call("PATCH", f"/api/decisions/{down['id']}", {"depends_on": [down["id"]]}, expect=400)
        self.assertIn("cycle", self.call("PATCH", f"/api/decisions/{up['id']}", {"depends_on": [down["id"]]},
                                         expect=400)["error"])
        # Adding one locks it; dropping the last one it waits on unlocks it and starts its deadline.
        d = self.call("PATCH", f"/api/decisions/{down['id']}", {"depends_on": [up["id"], other["id"]]}, expect=200)
        self.assertEqual(d["waiting_on"], [up["id"], other["id"]])
        d = self.call("PATCH", f"/api/decisions/{down['id']}", {"depends_on": [other["id"]]}, expect=200)
        self.assertEqual(self.types(d["id"])[-1][0], "decision.updated")
        d = self.call("PATCH", f"/api/decisions/{down['id']}", {"depends_on": []}, actor="me", expect=200)
        self.assertEqual((d["waiting_on"], self.types(d["id"])[-1]), ([], ("decision.unblocked", "dependency")))
        self.assertIsNotNone(d["due_at"])

    def test_cli_depends_on(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True)
        up = self.caching()
        did = run("create", "--title", "Client?", "-o", "a", "--depends-on", f"{up['id']}=redis", "-q",
                  "--no-resume").stdout.strip()
        self.assertEqual(self.call("GET", f"/api/decisions/{did}")["depends_on"][0]["when"], ["redis"])
        shown = run("get", did).stdout
        self.assertIn(f"depends on {up['id']} [open] Which cache?, only applies if it picks redis", shown)
        self.call("PATCH", f"/api/decisions/{did}",
                  {"depends_on": [{"decision": up["id"], "when": ["redis"], "note": "only with Redis"}]}, expect=200)
        self.assertIn("locked until it's decided (only with Redis)", run("get", did).stdout)
        self.assertIn("only if it picks Redis: only with Redis",
                      self.call("GET", f"/api/decisions/{did}/markdown"))
        self.assertIn(f"waiting on {up['id']}", shown)
        self.assertIn(f"[waiting on {up['id']}]", run("list").stdout)
        self.assertIn(f"affects {did}", run("get", up["id"]).stdout)

    def test_list_filters_by_source_tag_and_resume_target(self):
        resume = lambda agent: {"session_id": "s-" + agent, "agent": agent, "machine": "mb", "cwd": self.tmp}
        new = lambda title, **kw: self.call("POST", "/api/decisions", {"title": title, "options": [{"label": "a"}],
                                                                       **kw}, actor="agent")["id"]
        watched = new("Patch openssl?", source="vuln-watch", tags=["security"])
        heard = new("Patch zlib?", source="vuln-watch", tags=["security", "low"], resume=resume("claude-code"))
        other = new("Which cache?", resume=resume("codex"))
        ids = lambda query: [d["id"] for d in self.call("GET", "/api/decisions?" + query)["decisions"]]
        self.assertEqual(ids("source=vuln-watch"), [heard, watched])
        self.assertEqual(ids("tag=low"), [heard])
        self.assertEqual(ids("resume=none"), [watched])
        self.assertEqual(ids("resume=any"), [other, heard])
        self.assertEqual(ids("resume=codex"), [other])
        self.assertEqual(ids("source=vuln-watch&resume=none"), [watched])
        listed = {d["id"]: d for d in self.call("GET", "/api/decisions")["decisions"]}
        self.assertEqual((listed[watched]["resume"], listed[heard]["resume"]["agent"]), (None, "claude-code"))

        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", "list", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True)
        lines = run().stdout.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertRegex(lines[1], r"Patch zlib\?  \[expires in .*\]  \(from vuln-watch, #security, #low, resumes claude-code on mb\)$")
        self.assertRegex(lines[2], r"Patch openssl\?  \[expires in .*\]  \(from vuln-watch, #security, resumes nobody\)$")
        shown = lambda *a: [line.split()[0] for line in run(*a).stdout.splitlines()]
        self.assertEqual(shown("--source", "vuln-watch"), [heard, watched])
        self.assertEqual(shown("--tag", "low"), [heard])
        self.assertEqual(shown("--source", "vuln-watch", "--no-resume"), [watched])
        self.assertEqual(shown("--resumes"), [other, heard])
        self.assertEqual(shown("--resumes", "codex"), [other])
        self.assertEqual(run("--resumes", "--no-resume").returncode, 2)
        as_json = json.loads(run("--source", "vuln-watch", "--json").stdout)
        self.assertEqual([(d["id"], d["source"], d["tags"], (d["resume"] or {}).get("session_id")) for d in as_json],
                         [(heard, "vuln-watch", ["security", "low"], "s-claude-code"),
                          (watched, "vuln-watch", ["security"], None)])
        # Closed ones are listed when asked for, and a listing says what it leaves out, beside the list.
        self.call("POST", f"/api/decisions/{watched}/cancel", {}, expect=200)
        self.assertEqual((shown(), shown("--status", "cancelled")), ([other, heard], [watched]))
        self.assertEqual(shown("--status", "all"), [other, heard, watched])
        self.assertEqual(run().stderr.strip(),
                         "2 open decisions; resolved, cancelled and expired ones aren't listed: --status all")
        self.assertEqual(run("--status", "all").stderr, "")
        self.assertEqual(run("--status", "all", "--limit", "2").stderr.strip(),
                         "2 decisions; older ones aren't listed: --limit 4")
        self.assertEqual(len(json.loads(run("--json").stdout)), 2)
        self.assertIn("--status all", run("--json").stderr)
        # A status there isn't is refused, not an empty list, and a flag there isn't gets this command's usage.
        bogus = run("--status", "bogus")
        self.assertEqual(bogus.returncode, 2)
        self.assertIn("invalid choice: 'bogus'", bogus.stderr)
        guessed = run("--all")
        self.assertEqual(guessed.returncode, 2)
        self.assertIn("usage: decide list", guessed.stderr)
        self.assertIn("{open,resolved,cancelled,expired,all}", guessed.stderr)
        self.assertIn("unrecognized arguments: --all", guessed.stderr)
        self.assertIn("default: open", run("--help").stdout)
        self.assertIn("one of open, resolved, cancelled, expired, or all",
                      self.call("GET", "/api/decisions?status=bogus", expect=400)["error"])


    # ---------------------------------------------------------------- goals and the map

    def goal(self, title, serves=(), **extra):
        return self.call("POST", "/api/goals", {"title": title, "serves": list(serves)} | extra, expect=201)

    def test_goals_form_a_hierarchy_that_decisions_work_toward(self):
        vision = self.goal("Be the default tool for EU utilities")
        onboard = self.goal("Onboard a customer in a day", [vision["id"]], description="Days, not months.")
        self.assertEqual((vision["id"], onboard["id"]), ("G-1", "G-2"))
        self.assertEqual(onboard["serves"], [{"goal": "G-1", "title": vision["title"], "status": "active"}])
        d = self.create(goals=["g2"])
        self.assertEqual([g["goal"] for g in d["goals"]], ["G-2"])
        self.assertEqual(self.call("GET", "/api/decisions")["decisions"][0]["goals"], ["G-2"])
        self.assertIn("**Toward:** G-2: Onboard a customer in a day", self.call("GET", f"/api/decisions/{d['id']}/markdown"))
        g = self.call("GET", "/api/goals/G-1")
        self.assertEqual([x["goal"] for x in g["subgoals"]], ["G-2"])
        g = self.call("GET", "/api/goals/G-2")
        self.assertEqual([(x["decision"], x["status"]) for x in g["decisions"]], [(d["id"], "open")])
        listed = {x["id"]: x for x in self.call("GET", "/api/goals")["goals"]}
        self.assertEqual((listed["G-2"]["serves"], listed["G-2"]["decisions"]["open"]), (["G-1"], 1))
        # Unlinking is an edit of the decision, and logged as one.
        d = self.call("PATCH", f"/api/decisions/{d['id']}", {"goals": []}, expect=200)
        self.assertEqual(d["goals"], [])
        self.assertEqual(self.types(d["id"])[-1], ("decision.updated", "agent"))

    def test_goals_are_validated(self):
        a = self.goal("A")
        b = self.goal("B", [a["id"]])
        c = self.goal("C", [b["id"]])
        self.call("POST", "/api/goals", {"title": ""}, expect=400)
        self.call("POST", "/api/goals", {"title": "x", "serves": ["G-99"]}, expect=404)
        self.call("POST", "/api/goals", {"title": "x", "status": "done"}, expect=400)
        self.call("PATCH", f"/api/goals/{a['id']}", {"serves": [a["id"]]}, expect=400)
        self.assertIn("cycle", self.call("PATCH", f"/api/goals/{a['id']}", {"serves": [c["id"]]}, expect=400)["error"])
        self.call("POST", "/api/decisions", {"title": "x", "goals": ["G-99"]}, expect=404)
        self.call("POST", "/api/decisions", {"title": "x", "goals": "nope"}, expect=404)
        self.call("GET", "/api/goals/G-99", expect=404)

    def test_goal_status_and_events(self):
        rx = Receiver()
        self.call("POST", "/api/webhooks", {"url": rx.url, "events": ["goal.*"]}, expect=201)
        g = self.goal("One shared platform")
        g = self.call("PATCH", f"/api/goals/{g['id']}", {"title": "Run everyone on one platform", "status": "abandoned",
                                                          "note": "Data residency"}, actor="me", expect=200)
        self.assertEqual((g["status"], g["status_note"]), ("abandoned", "Data residency"))
        self.assertIsNotNone(g["closed_at"])
        evs = self.call("GET", f"/api/goals/{g['id']}/events")["events"]
        self.assertEqual([(e["type"], e["goal_id"]) for e in evs],
                         [("goal.created", g["id"]), ("goal.updated", g["id"]), ("goal.abandoned", g["id"])])
        self.assertEqual(evs[-1]["data"], {"note": "Data residency", "previous_status": "active"})
        g = self.call("PATCH", f"/api/goals/{g['id']}", {"status": "active"}, expect=200)
        self.assertIsNone(g["closed_at"])
        self.assertTrue(rx.wait_for(4))
        payloads = {p["event"]["type"]: p for p in (json.loads(b) for _, b in rx.received)}
        self.assertEqual(set(payloads), {"goal.created", "goal.updated", "goal.abandoned", "goal.reactivated"})
        self.assertEqual((payloads["goal.abandoned"]["goal"]["id"], payloads["goal.abandoned"]["decision"]), (g["id"], None))
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def tenancy(self):
        """A pivot: multi-tenant, decided on top of, then changed to per-customer, and its goal abandoned."""
        vision = self.goal("Grid planning for every utility")
        shared = self.goal("One shared platform", [vision["id"]])
        tenancy = self.create(title="Tenancy model?", goals=[shared["id"]],
                              options=[{"id": "mt", "label": "Multi-tenant"}, {"id": "pc", "label": "Per-customer"}])
        isolation = self.create(title="Data isolation?", depends_on=[tenancy["id"]],
                                options=[{"id": "rls", "label": "Row-level security"}, {"id": "db", "label": "DB per tenant"}])
        loose = self.create(title="Unrelated?", options=["a", "b"])
        resolve = lambda d, pick, note="": self.call("POST", f"/api/decisions/{d['id']}/resolve",
                                                     {"selected": [pick], "note": note}, actor="me", expect=200)
        resolve(tenancy, "mt")
        resolve(isolation, "rls")
        self.call("POST", f"/api/decisions/{tenancy['id']}/reopen", {}, actor="me", expect=200)
        resolve(tenancy, "pc", "Data residency")
        return vision, shared, tenancy, isolation, loose

    def test_the_map_traces_what_led_where(self):
        vision, shared, tenancy, isolation, loose = self.tenancy()
        g = self.call("GET", "/api/graph")
        nodes = {n["id"]: n for n in g["nodes"]}
        # Decisions linked to a goal show up, and so does what they depend on; unrelated ones don't.
        self.assertEqual(set(nodes), {vision["id"], shared["id"], tenancy["id"], isolation["id"]})
        self.assertEqual((nodes[tenancy["id"]]["outcome"], nodes[tenancy["id"]]["changed"]), (["Per-customer"], 1))
        self.assertIn({"from": shared["id"], "to": vision["id"], "kind": "serves"}, g["edges"])
        self.assertIn({"from": tenancy["id"], "to": shared["id"], "kind": "toward"}, g["edges"])
        self.assertIn({"from": isolation["id"], "to": tenancy["id"], "kind": "depends_on", "when": None}, g["edges"])
        self.assertIn(loose["id"], {n["id"] for n in self.call("GET", "/api/graph?all=1")["nodes"]})
        # Focused on a decision: everything that led to it, and what it led to.
        focus = self.call("GET", f"/api/graph?focus={isolation['id']}")
        self.assertEqual({n["id"] for n in focus["nodes"]}, {vision["id"], shared["id"], tenancy["id"], isolation["id"]})
        focus = self.call("GET", f"/api/graph?focus={shared['id']}")
        self.assertEqual({n["id"] for n in focus["nodes"]}, {vision["id"], shared["id"], tenancy["id"], isolation["id"]})
        self.call("GET", "/api/graph?focus=D-99", expect=404)

    def test_insights_find_dead_ends_and_reversals(self):
        vision, shared, tenancy, isolation, loose = self.tenancy()
        self.call("PATCH", f"/api/goals/{shared['id']}", {"status": "abandoned", "note": "Residency"}, expect=200)
        for _ in range(2):
            d = self.create(title="Where to run it?", options=[{"id": "k8s", "label": "Kubernetes"}, {"id": "fly", "label": "Fly"}])
            self.call("POST", f"/api/decisions/{d['id']}/exclude", {"option_ids": ["k8s"], "reason": "Ops"}, expect=200)
        i = self.call("GET", "/api/insights")
        dead = {x["label"]: x for x in i["dead_ends"]}
        self.assertEqual((dead["Multi-tenant"]["picked"], dead["Multi-tenant"]["reversed"]), (1, 1))
        # Still picked, but for a goal that was abandoned.
        self.assertEqual(dead["Per-customer"]["abandoned"], 1)
        self.assertEqual((dead["Kubernetes"]["ruled_out"], dead["Kubernetes"]["dead_ends"]), (2, 0))
        self.assertNotIn("Fly", dead)
        [turn] = i["reversals"]
        self.assertEqual((turn["decision"], turn["from"], turn["to"], turn["note"], turn["invalidated"], turn["goals"]),
                         (tenancy["id"], ["Multi-tenant"], ["Per-customer"], "Data residency", [isolation["id"]],
                          [shared["id"]]))
        [gone] = i["abandoned_goals"]
        self.assertEqual((gone["goal"], gone["decisions"], gone["note"]), (shared["id"], 1, "Residency"))
        # Withdrawing a decision that was made counts as a reversal too.
        self.call("POST", f"/api/decisions/{isolation['id']}/reopen", {}, expect=200)
        self.call("POST", f"/api/decisions/{isolation['id']}/cancel", {"note": "moot"}, expect=200)
        withdrawn = [x for x in self.call("GET", "/api/insights")["reversals"] if x["decision"] == isolation["id"]]
        self.assertEqual((withdrawn[0]["withdrawn"], withdrawn[0]["upstream"]), (True, [tenancy["id"]]))

    def test_insights_count_an_expired_decisions_fallback_as_its_pick(self):
        keep = self.goal("Stay up", kind="standard")
        ids = {}
        for name, fallback in (("same", "a"), ("other", "b"), ("none", None)):
            d = self.create(title=name, goals=[keep["id"]], options=[{"id": "a", "label": f"A {name}"}, {"id": "b", "label": f"B {name}"}],
                            **({"fallback": {"option": fallback}} if fallback else {}))
            ids[d["id"]] = name
            self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["a"]}, expect=200)
            self.call("POST", f"/api/decisions/{d['id']}/reopen", {}, expect=200)
        for did in ids:
            self.overdue(did)
        self.assertEqual(self.store.expire_due(), list(ids))
        self.call("PATCH", f"/api/goals/{keep['id']}", {"status": "retired"}, expect=200)
        nodes = self.call("GET", "/api/graph")["nodes"]  # the map says so too
        self.assertEqual({ids[n["id"]]: n["outcome"] for n in nodes if n["id"] in ids},
                         {"same": ["A same"], "other": ["B other"], "none": []})
        i = self.call("GET", "/api/insights")
        self.assertEqual({ids[x["decision"]]: (x["to"], x["withdrawn"]) for x in i["reversals"]},
                         {"other": (["B other"], False), "none": ([], True)})
        self.assertEqual(sorted(x["label"] for x in i["dead_ends"]), ["A none", "A other"])
        self.assertEqual(i["abandoned_goals"], [])

    def test_the_map_filters_on_tags(self):
        vision = self.goal("Grid planning for every utility", tags=["business"])
        sales = self.goal("Win three utilities this year", [vision["id"]], tags=["business"])
        tech = self.goal("Deploy in a day", [vision["id"]], tags=["tech"])
        infra = self.create(title="Where to run it?", goals=[tech["id"]], options=["Fly", "ECS"])
        tagged = self.create(title="Logging?", tags=["tech"], goals=[sales["id"]], options=["a", "b"])
        pricing = self.create(title="Pricing model?", goals=[sales["id"]], options=["Seats", "Usage"])
        g = self.call("GET", "/api/graph?tags=tech")
        nodes = {n["id"]: n["context"] for n in g["nodes"]}
        # Decisions have their goals' tags; what the matches lead up to stays, as context.
        self.assertEqual(nodes, {tech["id"]: False, infra["id"]: False, tagged["id"]: False,
                                 vision["id"]: True, sales["id"]: True})
        self.assertNotIn(pricing["id"], nodes)
        self.assertEqual(g["tags"], ["tech"])
        both = {n["id"] for n in self.call("GET", "/api/graph?tag=tech&tag=business")["nodes"]}
        self.assertIn(pricing["id"], both)
        self.assertNotIn("context", self.call("GET", "/api/graph")["nodes"][0])
        self.assertEqual([x["id"] for x in self.call("GET", "/api/goals?tag=business")["goals"]], [vision["id"], sales["id"]])
        # Insights only count what has the tag.
        self.call("POST", f"/api/decisions/{pricing['id']}/resolve", {"selected": ["1"]}, expect=200)
        self.call("POST", f"/api/decisions/{pricing['id']}/resolve", {"selected": ["2"]}, expect=200)
        self.assertEqual(self.call("GET", "/api/insights?tags=tech")["reversals"], [])
        self.assertEqual(len(self.call("GET", "/api/insights?tags=business")["reversals"]), 1)

    def test_proof_runs_once_agreed_on_and_flagged_ready(self):
        rx = Receiver()
        self.call("POST", "/api/webhooks", {"url": rx.url, "events": ["proof.requested"]}, expect=201)
        gid = self.goal("Fleet upgrades itself")["id"]
        spec = {"success": "An EC2 upgrades within 10 minutes of a release", "command": "./prove.sh", "machine": "mb",
                "cwd": "/work", "scripts": [{"path": "prove.sh", "content": "exit 0\n"}]}
        self.call("PUT", f"/api/goals/{gid}/proof", {"command": "x", "machine": "mb"}, expect=400)
        self.call("POST", f"/api/goals/{gid}/proof/ready", {}, expect=404)
        p = self.call("PUT", f"/api/goals/{gid}/proof", spec, expect=200)["proof"]
        self.assertEqual((p["proposed_by"], p["agreed"], p["ready"], p["run"], p["timeout"]), ("agent", None, None, None, 3600))
        first = p["hash"]
        # The same again changes nothing, and logs nothing.
        self.assertEqual(self.call("PUT", f"/api/goals/{gid}/proof", spec)["proof"]["hash"], first)
        run = lambda actor="me", expect=None: self.call("POST", f"/api/goals/{gid}/proof/run", actor=actor, expect=expect)
        run(expect=409)  # not agreed on
        # Whoever proposed it can't agree to it, and you agree to the version you looked at.
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": first}, expect=403)
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": "0" * 64}, actor="me", expect=409)
        p = self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": first}, actor="me", expect=200)["proof"]
        self.assertEqual(p["agreed"]["by"], "me")
        run(expect=409)  # the agent hasn't flagged it ready

        # A changed script is logged with both hashes, and has to be agreed on again.
        changed = spec | {"scripts": [{"path": "prove.sh", "content": "exit 1\n"}]}
        p = self.call("PUT", f"/api/goals/{gid}/proof", changed, expect=200)["proof"]
        self.assertIsNone(p["agreed"])
        ev = self.call("GET", f"/api/goals/{gid}/events")["events"][-1]
        self.assertEqual((ev["type"], ev["data"]["previous_hash"], ev["data"]["hash"], ev["data"]["changed"],
                          ev["data"]["was_agreed"]), ("proof.changed", first, p["hash"], ["script prove.sh"], True))
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": first}, actor="me", expect=409)
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)
        p = self.call("POST", f"/api/goals/{gid}/proof/ready", {"note": "released 1.4"}, expect=200)["proof"]
        self.assertEqual((p["ready"]["by"], p["ready"]["note"]), ("agent", "released 1.4"))
        self.assertEqual(self.call("GET", "/api/goals?status=all")["goals"][0]["proof"],
                         {"hash": p["hash"], "machine": "mb", "every": None,
                          "agreed": True, "ready": True, "proposed_at": p["proposed_at"], "ready_at": p["ready"]["at"],
                          "busy": True, "judged": False, "awaiting_verdict": False, "wrong_proof": False, "verdict_since": None,
                          "proved": False, "run": "requested"})

        # Agreed on and flagged ready, it's asked for by itself: nobody presses anything.
        self.assertEqual((p["run"]["status"], p["run"]["requested_by"], p["busy"]), ("requested", "agent", True))
        seq = p["run"]["seq"]
        run(expect=409)  # already asked for
        self.assertTrue(rx.wait_for(1))
        payload = json.loads(rx.received[0][1])
        self.assertEqual((payload["event"]["type"], payload["goal"]["id"], payload["goal"]["proof"]["command"]),
                         ("proof.requested", gid, "./prove.sh"))

        report = lambda body, expect: self.call("POST", f"/api/goals/{gid}/proof/events", body, actor="resumer", expect=expect)
        report({"status": "passed", "request_seq": seq - 1}, 409)
        report({"status": "started", "request_seq": seq}, 201)
        self.call("PUT", f"/api/goals/{gid}/proof", spec, expect=409)  # it's running
        self.call("DELETE", f"/api/goals/{gid}/proof", expect=409)
        # Failing takes back the claim that it's ready: it runs again when the agent flags it again.
        g = report({"status": "failed", "request_seq": seq, "exit_code": 1, "output_tail": "still on 1.3"}, 201)
        self.assertEqual((g["status"], g["proof"]["ready"], g["proof"]["busy"], g["proof"]["run"]["status"]),
                         ("active", None, False, "failed"))
        report({"status": "passed", "request_seq": seq}, 409)
        run(expect=409)
        seq = self.call("POST", f"/api/goals/{gid}/proof/ready", {}, expect=200)["proof"]["run"]["seq"]
        g = report({"status": "passed", "request_seq": seq, "exit_code": 0}, 201)
        self.assertEqual((g["status"], g["status_note"]), ("achieved", "Proved: An EC2 upgrades within 10 minutes of a release"))
        types = [e["type"] for e in self.call("GET", f"/api/goals/{gid}/events")["events"]]
        self.assertEqual(types[-4:], ["proof.ready", "proof.requested", "proof.passed", "goal.achieved"])
        run(expect=409)  # nothing left to prove
        g = self.call("DELETE", f"/api/goals/{gid}/proof", actor="me", expect=200)
        self.assertIsNone(g["proof"])
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_a_request_waits_for_its_machine_until_it_is_taken_back(self):
        gid = self.goal("Ship it")["id"]
        spec = {"success": "released", "command": "./prove.sh", "machine": "mb"}
        post = lambda what, body=None, actor="agent", expect=200: self.call(
            "POST", f"/api/goals/{gid}/proof/{what}", body or {}, actor=actor, expect=expect)["proof"]
        proof = lambda: self.call("GET", f"/api/goals/{gid}")["proof"]
        agree = lambda: post("agree", {"hash": proof()["hash"]}, actor="me")
        due = lambda machine="mb": self.call("GET", f"/api/resumer/due?machine={machine}")["proofs"]
        put = lambda body: self.call("PUT", f"/api/goals/{gid}/proof", body, expect=200)["proof"]
        months_later = lambda: mock.patch("decisions.store.PROOF_GRACE", -10 ** 7)
        put(spec)
        # Flagged ready before the user agreed: it's asked for when they do, by them.
        self.assertIsNone(post("ready")["run"])
        self.assertEqual(due(), [])
        p = agree()
        self.assertEqual((p["run"]["status"], p["run"]["requested_by"]), ("requested", "me"))
        self.assertEqual((due(), due("desktop")), ([{"id": gid, "request_seq": p["run"]["seq"]}], []))
        # Flagged again meanwhile, it's still that request.
        self.assertEqual(post("ready", {"note": "really"})["run"]["seq"], p["run"]["seq"])
        # Nobody started it for months: it still waits for its machine.
        with months_later():
            self.assertTrue(proof()["busy"])
            self.assertEqual(len(due()), 1)
        # Not ready after all: a request nobody started is taken back, and the resumer can't claim it any more.
        self.assertEqual((post("ready", {"ready": False})["run"], due()), (None, []))
        self.call("POST", f"/api/goals/{gid}/proof/events", {"status": "started", "request_seq": p["run"]["seq"]},
                  actor="resumer", expect=409)
        # So it is by a change, and changing it back doesn't revive it: it has to be agreed on again, and then it runs.
        post("ready")
        self.assertEqual(len(due()), 1)
        put(spec | {"command": "./other.sh"})
        self.assertEqual(due(), [])
        p = put(spec)
        self.assertEqual((p["agreed"], p["run"], p["busy"], due()), (None, None, False, []))
        self.assertEqual(agree()["run"]["status"], "requested")
        # By closing the goal; opening it again asks for it anew, since it's still agreed to and flagged ready.
        self.call("PATCH", f"/api/goals/{gid}", {"status": "abandoned"}, actor="me", expect=200)
        self.assertEqual((proof()["run"], due()), (None, []))
        self.call("POST", f"/api/goals/{gid}/proof/run", actor="me", expect=409)
        self.call("PATCH", f"/api/goals/{gid}", {"status": "active"}, actor="me", expect=200)
        self.assertEqual(due(), [{"id": gid, "request_seq": proof()["run"]["seq"]}])
        # By removing the proof.
        self.call("DELETE", f"/api/goals/{gid}/proof", expect=200)
        self.assertEqual((put(spec)["run"], due()), (None, []))
        agree()
        # Started, and never reported back: past its timeout it can be run again, by the user or by flagging it ready.
        for again in (lambda: self.call("POST", f"/api/goals/{gid}/proof/run", actor="me", expect=201)["proof"],
                      lambda: post("ready")):
            p = post("ready") if not proof()["busy"] else proof()
            started = self.call("POST", f"/api/goals/{gid}/proof/events",
                                {"status": "started", "request_seq": p["run"]["seq"]}, actor="resumer", expect=201)
            self.assertEqual((started["proof"]["busy"], due()), (True, []))
            with months_later():
                self.assertFalse(proof()["busy"])
                self.assertEqual(again()["run"]["status"], "requested")

    def test_a_proofs_result_survives_a_server_that_is_restarting(self):
        from decisions import cli
        gid = self.goal("Ship it")["id"]
        p = self.call("PUT", f"/api/goals/{gid}/proof", {"success": "released", "command": "echo ran >> runs", "machine": "mb",
                                                         "cwd": self.tmp}, expect=200)["proof"]
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)
        g = self.call("POST", f"/api/goals/{gid}/proof/ready", {}, expect=200)
        seq, client, tried = g["proof"]["run"]["seq"], cli.Client(self.base, "", "resumer"), []
        request = client.request

        def restarting(method, path, body=None, timeout=30, raw=False):
            tried.append(body["status"])
            if tried.count("passed") == 1 and body["status"] == "passed":
                raise cli.Unreachable("restarting")
            return request(method, path, body, timeout, raw)
        with mock.patch.object(client, "request", restarting), mock.patch.object(cli, "RESUME_WAIT_POLL", 0.01):
            cli._prove_one(client, g, seq, self.tmp)
            self.assertEqual(tried, ["started", "passed", "passed"])
            self.assertEqual(self.call("GET", f"/api/goals/{gid}")["status"], "achieved")
            # A request that's no longer there is refused before anything runs.
            with self.assertRaises(SystemExit):
                cli._prove_one(client, g, seq, self.tmp)
        with open(os.path.join(self.tmp, "runs")) as fh:
            self.assertEqual(fh.read(), "ran\n")

    def test_changed_proof_shows_what_differs_from_the_version_agreed_on(self):
        gid = self.goal("Fleet upgrades itself")["id"]
        put = lambda spec: self.call("PUT", f"/api/goals/{gid}/proof", spec, expect=200)["proof"]
        agree = lambda p: self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)["proof"]
        spec = {"success": "Upgrades within 10 minutes\nof a release", "command": "./prove.sh", "machine": "mb",
                "scripts": [{"path": "prove.sh", "content": "set -e\nrelease\nsleep 600\ncheck\n"},
                            {"path": "old.sh", "content": "true\n"}]}
        first = put(spec)
        self.assertIsNone(first["changes"])  # nothing to compare the first version with
        self.assertIsNone(agree(first)["changes"])

        # Changed twice after it was agreed on: the diff is against what was agreed on, not the version between.
        put(spec | {"command": "./prove.sh --fast"})
        second = put(spec | {"timeout": 900, "scripts": [
            {"path": "prove.sh", "content": "set -e\nrelease\nsleep 60\ncheck\n"}, {"path": "new.sh", "content": "true\n"}]})
        c = second["changes"]
        self.assertEqual((c["since"]["hash"], c["since"]["agreed"]["by"], c["since"]["proposed_by"]), (first["hash"], "me", "agent"))
        self.assertEqual([(part["what"], part["change"]) for part in c["parts"]], [
            ("timeout", "changed"), ("script prove.sh", "changed"), ("script old.sh", "removed"), ("script new.sh", "added")])
        self.assertEqual(c["parts"][0]["diff"], "@@ -1 +1 @@\n-3600\n+900")
        self.assertEqual(c["parts"][1]["diff"], "@@ -1,5 +1,5 @@\n set -e\n release\n-sleep 600\n+sleep 60\n check\n ")
        self.assertNotIn("diff", c["parts"][2])
        self.assertNotIn("changes", self.call("GET", "/api/goals?status=all")["goals"][0]["proof"])
        # Back to what was agreed on: it still has to be agreed on again, and nothing differs.
        self.assertEqual(put(spec)["changes"]["parts"], [])
        # Agreed on, there's nothing left to compare; and the diff isn't stored with the proof.
        self.assertIsNone(agree(put(spec | {"success": "Upgrades within 5 minutes\nof a release"}))["changes"])
        with self.store.lock:
            stored = json.loads(self.store.conn.execute("SELECT proof FROM goals WHERE id=?", (gid,)).fetchone()["proof"])
        self.assertNotIn("changes", stored)

        # Never agreed on: against the version proposed before it. A removed proof starts over.
        self.call("DELETE", f"/api/goals/{gid}/proof", actor="me", expect=200)
        again = put(spec)
        self.assertIsNone(again["changes"])
        c = put(spec | {"success": "Upgrades within 5 minutes\nof a release"})["changes"]
        self.assertEqual((c["since"]["hash"], c["since"]["agreed"]), (again["hash"], None))
        self.assertEqual(c["parts"], [{"what": "success", "change": "changed", "diff":
                                       "@@ -1,2 +1,2 @@\n-Upgrades within 10 minutes\n+Upgrades within 5 minutes\n of a release"}])
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_resumer_runs_a_goals_proof_only_while_its_script_is_what_was_agreed_on(self):
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_STATE_DIR": os.path.join(self.tmp, "state"), "DECISIONS_ACTOR": "claude-code"}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=work,
                                           capture_output=True, text=True)
        script = os.path.join(work, "prove.sh")
        def write(body):
            with open(script, "w") as fh:
                fh.write(body)
        write('echo "checking $GOAL_ID"; test -f released\n')
        gid = decide("goal", "create", "Ship it", "-q").stdout.strip()
        out = decide("goal", "proof", gid, "--command", "sh prove.sh", "--success", "`released` exists", "--script", "prove.sh")
        self.assertIn("waiting for the user to agree", out.stdout, out.stderr)
        proof = lambda: self.call("GET", f"/api/goals/{gid}")["proof"]
        self.assertEqual((proof()["machine"], os.path.realpath(proof()["cwd"]), proof()["scripts"][0]["path"]),
                         ("mb", os.path.realpath(work), "prove.sh"))
        agree = lambda: self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": proof()["hash"]}, actor="me", expect=200)
        agree()
        # Flagged ready while the resumer is down, before its first run (so before the cursor it starts reading from).
        self.assertIn("asked for: the resumer on mb runs it", decide("goal", "ready", gid, "--note", "done").stdout)
        asked = proof()["run"]["seq"]

        resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run"], env=env | {"DECISIONS_ACTOR": "resumer"},
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: (resumer.terminate(), resumer.wait(), resumer.stdout.close()))
        self.assertEqual(resumer.stdout.readline()[:10], "[resumer] ")
        runs = lambda: sum(e["type"] == "proof.started" for e in self.call("GET", f"/api/goals/{gid}/events")["events"])
        for _ in range(100):
            if (proof()["run"] or {}).get("status") == "failed":
                break
            time.sleep(0.1)
        self.assertEqual((proof()["run"]["status"], runs()), ("failed", 1))  # caught up on, once
        # A wait that begins when it's already over hears it all the same, from the request on.
        self.assertIn("event: proof.failed", decide("goal", "wait", gid, "--after", str(asked), "--timeout", "5").stdout)

        def prove(want):
            waiter = subprocess.Popen([sys.executable, "-m", "decisions", "goal", "wait", gid, "--timeout", "20"],
                                      env=env, cwd=work, stdout=subprocess.PIPE, text=True)
            time.sleep(0.5)
            self.assertEqual(decide("goal", "ready", gid).returncode, 0)
            heard = waiter.communicate(timeout=30)[0]
            self.assertTrue(heard.startswith(f"event: proof.{want} by resumer"), heard)
            return heard, self.call("GET", f"/api/goals/{gid}")

        # Not achieved yet: the command fails, the agent hears why, and the goal stays active.
        heard, g = prove("failed")
        self.assertIn(f"checking {gid}", heard)
        self.assertEqual((g["status"], g["proof"]["run"]["detail"]["exit_code"], g["proof"]["ready"]), ("active", 1, None))
        self.assertIn("[resumer] the command ran with PATH=", g["proof"]["run"]["detail"]["output_tail"])

        # The script was edited after it was agreed on: it isn't run at all.
        write("exit 0\n")
        heard, g = prove("failed")
        self.assertIn("changed since it was agreed on", g["proof"]["run"]["detail"]["error"])
        self.assertNotIn("exit_code", g["proof"]["run"]["detail"])

        # Recording the change (nothing else to repeat) means agreeing again; then it runs and achieves the goal.
        write('echo "checking $GOAL_ID"; test -f released\n# v2\n')
        self.assertIn("waiting for the user to agree", decide("goal", "proof", gid).stdout)
        agree()
        open(os.path.join(work, "released"), "w").close()
        heard, g = prove("passed")
        self.assertEqual((g["status"], g["proof"]["run"]["status"]), ("achieved", "passed"))
        self.assertEqual(runs(), 3)  # each asked for once and run once; the edited script never started
        self.assertIn("passed", decide("goal", "get", gid).stdout)

    # ---------------------------------------------------------------- standards

    def standard(self, **proof):
        """A standard with an agreed check on machine mb, which starts a session on mb when it's breached."""
        gid = self.call("POST", "/api/goals", {"title": "Users never more than 2 weeks behind", "kind": "standard"},
                        expect=201)["id"]
        body = {"success": "The latest release is less than 14 days old", "command": "sh check.sh", "machine": "mb",
                "every": 3600, "start": {"agent": "claude-code", "machine": "mb", "cwd": self.tmp}} | proof
        p = self.call("PUT", f"/api/goals/{gid}/proof", body, expect=200)["proof"]
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)
        return gid, p["hash"]

    def test_more_for_a_standards_sessions_is_asked_for_while_the_check_goes_on_as_agreed(self):
        gid, h = self.standard()
        start = {"agent": "claude-code", "machine": "mb", "cwd": self.tmp, "permissions": "acceptEdits",
                 "allow": ["WebFetch", "Bash(gh:*)"], "add_dirs": ["/a"]}
        body = {"success": "The latest release is less than 14 days old", "command": "sh check.sh", "machine": "mb",
                "every": 3600}
        put = lambda s, expect=200, **kw: self.call("PUT", f"/api/goals/{gid}/proof", body | {"start": s} | kw, expect=expect)
        events = lambda: [e["type"] for e in self.call("GET", f"/api/goals/{gid}/events")["events"]]
        answer = lambda x, how, expect=200, note="", **kw: self.call("POST", f"/api/permissions/{x['id']}/{how}", {"note": note},
                                                            expect=expect, **{"actor": "me"} | kw)
        self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": h, "condition": "breached", "checks": 1}, expect=201)
        was = self.call("GET", f"/api/goals/{gid}")
        # More takes a reason, and then it's asked for: the check stays agreed on, and starts what it did.
        self.assertIn("with --why", put(start, expect=400)["error"])
        g = put(start, why="It opens the release PR")
        self.assertEqual((g["proof"]["agreed"], g["proof"]["start"], g["standard"]["condition"], g["standard"]["start"]["status"]),
                         (was["proof"]["agreed"], was["proof"]["start"], "breached", "due"))
        x, = g["permission_asks"]
        self.assertEqual((x["for"], sorted(x["widened"]), x["why"], x["has"]), ("start", ["add_dirs", "allow"], "It opens the release PR", was["proof"]["start"]))
        self.assertIn("+also allowed: Bash(decide:*), WebFetch, Bash(gh:*)", x["diff"])
        n = len(events())
        put(start, why="It opens the release PR")  # the same again asks nothing new
        self.assertEqual(len(events()), n)
        # Whoever asked can't allow it, nor any agent session; the user can.
        answer(x, "allow", actor="agent", expect=403)
        answer(x, "allow", session="s9", expect=403)
        g = answer(x, "allow")
        self.assertEqual((g["proof"]["start"]["allow"], g["proof"]["start_agreed"], g["permission_asks"], bool(g["proof"]["agreed"])),
                         (start["allow"], g["proof"]["start"], [], True))
        self.assertEqual((events()[-2:], g["standard"]["condition"]), (["permissions.allowed", "proof.retargeted"], "breached"))
        answer(x, "allow", expect=404)
        # Less takes no agreement, and back up to what was agreed to is no more than that.
        for less in (start | {"permissions": "default"}, start | {"allow": ["WebFetch"], "add_dirs": []},
                     start | {"on": ["notice", "breached"], "again": 3600}, None, start):
            p = put(less)["proof"]
            self.assertTrue(p["agreed"], less)
            self.assertEqual(p["start"] and p["start"].get("permissions"), less and less["permissions"])
        for more, what in ((start | {"permissions": "bypassPermissions"}, ["permissions"]),
                           (start | {"permissions": "someNewMode"}, ["permissions"]),
                           (start | {"cwd": "/elsewhere"}, ["cwd"]), (start | {"machine": "other"}, ["machine"]),
                           ({k: v for k, v in start.items() if k != "allow"} | {"agent": "codex",
                                                                               "permissions": "read-only"}, ["agent"])):
            g = put(more, why="Needed")
            self.assertEqual((g["permission_asks"][0]["widened"], g["proof"]["start"]["permissions"]), (what, "acceptEdits"), more)
        # Declined: they go on as before, and asked again, the page says so. Setting less drops what was asked.
        g = answer(g["permission_asks"][0], "decline", note="Not on Codex")
        self.assertEqual((g["permission_asks"], bool(g["proof"]["agreed"])), ([], True))
        self.assertEqual(put(more, why="Still needed")["permission_asks"][0]["declined"]["note"], "Not on Codex")
        self.assertEqual(put(start | {"permissions": "plan"})["permission_asks"], [])
        self.assertEqual(events()[-2:], ["permissions.lapsed", "proof.retargeted"])
        # No sessions was agreed to: starting any is more.
        gid2, _ = self.standard(start=None)
        g = self.call("PUT", f"/api/goals/{gid2}/proof", body | {"start": start, "why": "Fix it"}, expect=200)
        self.assertEqual((bool(g["proof"]["agreed"]), g["proof"]["start"], g["permission_asks"][0]["widened"]), (True, None, ["sessions"]))
        # A change to the check is agreed on with what its sessions may do, and takes along what was asked for them.
        put(start | {"permissions": "auto"}, why="Quicker")
        g = put(start | {"permissions": "plan"}, command="sh other.sh")
        p = g["proof"]
        self.assertEqual((p["agreed"], p["start_widened"], p["start"]["permissions"], g["permission_asks"]), (None, ["permissions"], "auto", []))
        self.assertIn("+permissions auto", [x for x in p["changes"]["parts"] if x["what"] == "start"][0]["diff"])
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_a_check_agreed_on_before_its_sessions_were_keeps_them_as_agreed_to(self):
        gid, h = self.standard(start={"agent": "claude-code", "machine": "mb", "cwd": self.tmp, "allow": ["WebFetch"]})
        # As the proofs written before `start_agreed` are: agreed on, with a start, and nothing saying what was agreed.
        with self.store.tx():
            proof = json.loads(self.store.conn.execute("SELECT proof FROM goals WHERE id=?", (gid,)).fetchone()[0])
            del proof["start_agreed"]
            self.store.conn.execute("UPDATE goals SET proof=? WHERE id=?", (json.dumps(proof), gid))
        body = {"success": "The latest release is less than 14 days old", "command": "sh check.sh", "machine": "mb",
                "every": 3600}
        start = {"agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        p = self.call("PUT", f"/api/goals/{gid}/proof", body | {"start": start}, expect=200)["proof"]
        self.assertEqual((bool(p["agreed"]), p["start_agreed"]["allow"]), (True, ["WebFetch"]))
        p = self.call("PUT", f"/api/goals/{gid}/proof", body | {"start": start | {"allow": ["WebFetch"]}}, expect=200)
        self.assertTrue(p["proof"]["agreed"])
        p = self.call("PUT", f"/api/goals/{gid}/proof", body | {"start": start | {"allow": ["Bash"]}, "why": "It builds"}, expect=200)
        self.assertEqual((bool(p["proof"]["agreed"]), p["permission_asks"][0]["widened"]), (True, ["allow"]))

    def test_a_standard_gives_its_sessions_its_own_instructions_in_place_of_an_outcome_and_proof(self):
        from decisions import cli
        told = "Go through `sh items.sh`. For each item, ask with a decision toward the standard.\nCreate no outcome."
        start = {"agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        body = {"success": "The latest release is less than 14 days old", "command": "sh check.sh", "machine": "mb",
                "every": 3600}
        gid, h = self.standard()
        put = lambda s, **kw: self.call("PUT", f"/api/goals/{gid}/proof", body | {"start": s}, **kw)
        breach = lambda: self.call("POST", f"/api/goals/{gid}/standard/condition",
                                   {"hash": h, "condition": "breached", "checks": 1, "output_tail": "3 items"}, expect=201)
        # Without them, a started session is told to create an outcome and propose its proof.
        prompt = cli._standard_prompt(breach())
        self.assertIn("2. Create an outcome for this incident", prompt)
        self.assertIn("4. If the standard itself is wrong", prompt)
        self.assertNotIn("instructions", prompt)
        # They're what its unwatched sessions do, so giving them is asked for, like more permissions.
        for bad in (7, "x" * 8001):
            put(start | {"instructions": bad}, expect=400)
        put(start | {"prompt": "do this"}, expect=400)
        ask = lambda s: self.call("PUT", f"/api/goals/{gid}/proof", body | {"start": s, "why": "It asks, item by item"}, expect=200)
        g = ask(start | {"instructions": f"\n{told}\n"})
        self.assertEqual((g["proof"]["hash"], bool(g["proof"]["agreed"]), "instructions" in g["proof"]["start"]), (h, True, False))
        self.assertEqual((g["standard"]["condition"], g["permission_asks"][0]["widened"]), ("breached", ["instructions"]))
        diff = g["permission_asks"][0]["diff"]
        self.assertIn("-told what to do by Decisions: an outcome for each incident, and its proof", diff)
        self.assertIn("+  Create no outcome.", diff)
        allow = lambda g: self.call("POST", f"/api/permissions/{g['permission_asks'][0]['id']}/allow", {}, actor="me", expect=200)["proof"]
        self.assertEqual(allow(g)["start_agreed"]["instructions"], told)
        # The brief keeps the standard, what the check said and the leash, and gives them for steps 2 and 3.
        prompt = cli._standard_prompt(breach())
        for kept in ("is breached", "What holding means, as agreed with the user", "This session runs with permissions",
                     "3 items", f"1. Look at it: `decide goal get {gid}`", "3. If the standard itself is wrong"):
            self.assertIn(kept, prompt)
        self.assertIn("create no outcome for this incident and propose no proof", prompt)
        self.assertTrue(prompt.endswith("The standard's instructions:\n" + told), prompt)
        for gone in ("Create an outcome for this incident", "Do the work. Whether you work in a git worktree", "4. "):
            self.assertNotIn(gone, prompt)
        # The same text again, or another schedule, is no change. Another text, or none, is asked for again.
        self.assertTrue(put(start | {"instructions": told, "again": 3600}, expect=200)["proof"]["agreed"])
        for other in (start | {"instructions": told + " And tidy up."}, start):
            g = ask(other)
            self.assertEqual((g["permission_asks"][0]["widened"], g["proof"]["start"]["instructions"]), (["instructions"], told), other)
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

        # decide goal proof reads them from a file, keeps them when left out, and drops them when told to.
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_AGENT": "claude-code", "DECISIONS_SESSION_ID": "s1"}
        decide = lambda *a, **kw: subprocess.run([sys.executable, "-m", "decisions", *a], env=env | kw, cwd=self.tmp,
                                                 capture_output=True, text=True)
        path = os.path.join(self.tmp, "incident.md")
        with open(path, "w") as fh:
            fh.write(told + "\n")
        gid = decide("goal", "create", "Nothing waits unanswered", "--kind", "standard", "-q").stdout.strip()
        out = decide("goal", "proof", gid, "--command", "true", "--success", "none wait", "--start-instructions", path)
        self.assertIn("told what to do by the standard's own instructions", out.stdout, out.stderr)
        self.assertIn("    Create no outcome.", out.stdout)
        self.assertNotIn("agreed on again", out.stdout)
        start = lambda: self.call("GET", f"/api/goals/{gid}")["proof"]["start"]
        self.assertEqual(start()["instructions"], told)
        decide("goal", "proof", gid, "--start-again", "6h", DECISIONS_SESSION_ID="s2")
        self.assertEqual((start()["instructions"], start()["again"]), (told, 21600))
        self.assertIn("    Create no outcome.", decide("goal", "get", gid).stdout)
        p = self.call("GET", f"/api/goals/{gid}")["proof"]
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"], "start": p["start"]}, actor="me", expect=200)
        out = decide("goal", "proof", gid, "--no-start-instructions", "--why", "The usual steps will do")
        self.assertIn("asks the user to allow the sessions it starts more", out.stdout, out.stderr)
        self.assertEqual(start()["instructions"], told)
        open(path, "w").close()
        self.assertIn("is empty", decide("goal", "proof", gid, "--start-instructions", path).stderr)
        self.assertIn("can't read", decide("goal", "proof", gid, "--start-instructions", path + ".none").stderr)
        outcome = decide("goal", "create", "Once", "-q").stdout.strip()
        self.assertIn("is an outcome", decide("goal", "proof", outcome, "--command", "true", "--success", "ok",
                                              "--start-instructions", path).stderr)

    def test_a_standard_is_kept_holding_and_logs_only_its_changes_of_condition(self):
        gid = self.call("POST", "/api/goals", {"title": "Keep it up", "kind": "standard"}, expect=201)["id"]
        g = self.call("GET", f"/api/goals/{gid}")
        self.assertEqual((g["kind"], g["standard"]["condition"], g["standard"]["start"]), ("standard", "unchecked", {"status": "none"}))
        self.call("POST", "/api/goals", {"title": "Nope", "kind": "standard", "status": "achieved"}, expect=400)
        self.call("PATCH", f"/api/goals/{gid}", {"status": "achieved"}, expect=400)
        once = self.goal("Once")["id"]
        self.assertIn("an outcome's status is one of", self.call("PATCH", f"/api/goals/{once}", {"status": "retired"},
                                                                expect=400)["error"])
        # Its proof is a check that runs on its own: a command, not judged, at most hourly.
        check = {"success": "holds", "machine": "mb", "command": "true"}
        self.call("PUT", f"/api/goals/{gid}/proof", check | {"command": "", "judged": True}, expect=400)
        self.call("PUT", f"/api/goals/{gid}/proof", check | {"every": 60}, expect=400)
        self.call("PUT", f"/api/goals/{gid}/proof", check | {"start": {"agent": "claude-code", "machine": "mb", "on": ["holding"]}},
                  expect=400)
        p = self.call("PUT", f"/api/goals/{gid}/proof", check, expect=200)["proof"]
        self.assertEqual((p["every"], p["start"]), (86400, None))
        # An outcome's proof has no schedule.
        outcome = self.call("POST", "/api/goals", {"title": "Ship it"}, expect=201)["id"]
        self.call("PUT", f"/api/goals/{outcome}/proof", check | {"every": 3600}, expect=400)
        self.call("PUT", f"/api/goals/{outcome}/proof", check, expect=200)

        gid, h = self.standard()
        self.call("POST", f"/api/goals/{gid}/proof/ready", {}, expect=409)
        self.call("POST", f"/api/goals/{gid}/proof/run", actor="me", expect=409)
        report = lambda cond, checks, **kw: self.call("POST", f"/api/goals/{gid}/standard/condition",
                                                      {"hash": h, "condition": cond, "checks": checks} | kw,
                                                      actor="resumer", expect=201)
        self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": "old", "condition": "holding"}, expect=409)
        report("holding", 0, exit_code=0)
        report("holding", 7)  # no change: nothing logged
        g = report("notice", 18, exit_code=3, output_tail="latest release 10 days old")
        self.assertEqual((g["standard"]["condition"], g["standard"]["start"]["status"]), ("notice", "none"))
        g = report("breached", 2, exit_code=1)
        st = g["standard"]["start"]
        self.assertEqual((st["status"], st["condition"], st["machine"]), ("due", "breached", "mb"))
        changes = [e for e in self.call("GET", f"/api/goals/{gid}/events")["events"] if e["type"].startswith("standard.")]
        self.assertEqual([(e["type"], e["data"]["from"], e["data"]["checks"]) for e in changes],
                         [("standard.holding", "unchecked", 0), ("standard.notice", "holding", 18),
                          ("standard.breached", "notice", 2)])
        self.assertEqual(changes[1]["data"]["output_tail"], "latest release 10 days old")

        # One session per change: the first claim wins.
        claim = {"trigger_seq": st["trigger_seq"], "session_id": "s1", "agent": "claude-code", "cwd": self.tmp}
        g = self.call("POST", f"/api/goals/{gid}/standard/start", claim, actor="resumer", expect=201)
        self.assertEqual((g["standard"]["start"]["status"], g["standard"]["start"]["session_id"]), ("started", "s1"))
        self.call("POST", f"/api/goals/{gid}/standard/start", claim, actor="resumer", expect=409)
        # While the outcome that session made is active, the next breach doesn't start another.
        incident = self.call("POST", "/api/goals", {"title": "Cut release 27.1", "serves": [gid]}, expect=201)["id"]
        report("holding", 3)
        g = report("breached", 1)
        self.assertEqual((g["standard"]["start"]["status"], g["standard"]["start"]["outcome"]), ("busy", incident))
        self.call("PATCH", f"/api/goals/{incident}", {"status": "achieved"}, expect=200)
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["standard"]["start"]["status"], "due")

        # A new version of the check starts unchecked; the heartbeat carries the latest check of this one.
        self.call("POST", "/api/resumer/heartbeat", {"machine": "mb", "checks": [
            {"goal": gid, "hash": h, "condition": "breached", "at": "2026-12-21T10:00:00Z", "checks": 4}]},
            actor="resumer", expect=200)
        g = self.call("GET", f"/api/goals/{gid}")
        self.assertEqual((g["standard"]["check"]["checks"], g["standard"]["overdue"]), (4, False))  # agreed on just now
        g = self.call("PUT", f"/api/goals/{gid}/proof", g["proof"] | {"every": 7200}, expect=200)
        self.assertEqual((g["standard"]["condition"], g["standard"]["check"]), ("unchecked", None))
        self.assertEqual(g["standard"]["changed"]["data"]["reason"], "a new proof")
        self.assertEqual([x["kind"] for x in self.call("GET", "/api/goals?kind=standard&status=all")["goals"]],
                         ["standard", "standard"])

        g = self.call("PATCH", f"/api/goals/{gid}", {"status": "retired", "note": "nobody uses releases"}, expect=200)
        self.assertEqual((g["status"], g["standard"]["start"]["status"]), ("retired", "none"))
        self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": g["proof"]["hash"], "condition": "holding"},
                  expect=409)
        # A goal changes kind only without a proof.
        self.call("PATCH", f"/api/goals/{outcome}", {"kind": "standard"}, expect=409)
        self.call("DELETE", f"/api/goals/{outcome}/proof", expect=200)
        g = self.call("PATCH", f"/api/goals/{outcome}", {"kind": "standard"}, expect=200)
        self.assertEqual((g["kind"], g["standard"]["condition"]), ("standard", "unchecked"))
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_a_standard_whose_check_is_overdue_is_breached(self):
        gid, h = self.standard()
        store = self.store
        def rewind(hours):
            """Agreed and last checked `hours` ago."""
            at = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds").replace("+00:00", "Z")
            with store.tx() as conn:
                proof = json.loads(conn.execute("SELECT proof FROM goals WHERE id=?", (gid,)).fetchone()[0])
                proof["agreed"]["at"] = at
                conn.execute("UPDATE goals SET proof=?, checked_at=? WHERE id=?", (json.dumps(proof), at, gid))
        self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": h, "condition": "unchecked"}, expect=400)
        self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": h, "condition": "holding"}, expect=201)
        rewind(24)
        self.assertEqual(store.breach_overdue(), [])  # the server just started: the resumers may not have been heard
        store.started -= 600
        rewind(1)
        self.assertEqual(store.breach_overdue(), [])
        rewind(24)
        # What the resumer reports lasts beyond this server process.
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        self.call("POST", "/api/resumer/heartbeat", {"machine": "mb", "checks": [
            {"goal": gid, "hash": h, "condition": "holding", "at": now, "checks": 9}]}, actor="resumer", expect=200)
        store.standard_checks.clear()
        self.assertEqual(store.breach_overdue(), [])
        rewind(24)
        self.assertEqual(store.breach_overdue(), [gid])
        self.assertEqual(store.breach_overdue(), [])  # logged once
        s = self.call("GET", f"/api/goals/{gid}")["standard"]
        self.assertEqual((s["condition"], s["changed"]["by"], s["changed"]["data"]["overdue"], s["start"]["status"]),
                         ("breached", "deadline", True, "due"))
        self.assertIn("no check since", s["changed"]["data"]["error"])
        # The next check says what it is; making a retired one active again starts the count over.
        self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": h, "condition": "holding"}, expect=201)
        self.call("PATCH", f"/api/goals/{gid}", {"status": "retired"}, expect=200)
        rewind(24)
        self.assertEqual(store.breach_overdue(), [])
        self.call("PATCH", f"/api/goals/{gid}", {"status": "active"}, expect=200)
        self.assertEqual(store.breach_overdue(), [])
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_a_standard_is_paused_for_a_time_the_user_agrees_to_and_is_checked_anew_after(self):
        from unittest import mock
        from decisions import cli
        gid, h = self.standard()
        store = self.store
        at = lambda **delta: (datetime.now(timezone.utc) + timedelta(**delta)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        report = lambda cond, expect=201: self.call("POST", f"/api/goals/{gid}/standard/condition",
                                                    {"hash": h, "condition": cond, "checks": 1}, actor="resumer", expect=expect)
        events = lambda: [e for e in self.call("GET", f"/api/goals/{gid}/events")["events"] if e["type"].startswith("standard.")]
        first = report("breached")["standard"]["start"]
        self.assertEqual(first["status"], "due")

        # A pause always ends and says why, and only something that's checked can be paused.
        terms = {"until": at(days=2), "reason": "moving to a new host"}
        for bad in ({"reason": "why"}, {"until": at(days=2)}, {"until": at(days=2), "reason": " "},
                    {"until": at(hours=-1), "reason": "why"}, {"until": at(days=31), "reason": "why"}):
            self.call("POST", f"/api/goals/{gid}/pause", bad, expect=400)
            self.call("POST", f"/api/goals/{gid}/pause/agree", bad, actor="me", expect=400)
        outcome = self.call("POST", "/api/goals", {"title": "Ship it"}, expect=201)["id"]
        self.call("POST", f"/api/goals/{outcome}/pause", terms, expect=409)
        bare = self.call("POST", "/api/goals", {"title": "No check yet", "kind": "standard"}, expect=201)["id"]
        self.assertIn("nothing to pause", self.call("POST", f"/api/goals/{bare}/pause/agree", terms, actor="me", expect=409)["error"])
        self.call("DELETE", f"/api/goals/{gid}/pause", expect=409)
        self.call("DELETE", f"/api/goals/{gid}/pause/asked", expect=409)

        # An agent asks; nothing changes until somebody else agrees.
        s = self.call("POST", f"/api/goals/{gid}/pause", terms, expect=201)["standard"]
        self.assertEqual((s["paused"], s["pause_asked"]["by"], s["pause_asked"]["reason"], s["start"]["status"]),
                         (None, "agent", "moving to a new host", "due"))
        self.assertIn("someone else", self.call("POST", f"/api/goals/{gid}/pause/agree", terms, expect=403)["error"])
        s = self.call("POST", f"/api/goals/{gid}/pause/agree", terms, actor="me", expect=200)["standard"]
        self.assertEqual((s["paused"]["by"], s["paused"]["asked_by"], s["paused"]["until"], s["pause_asked"]),
                         ("me", "agent", terms["until"], None))
        # It isn't checked, nothing starts, and a missed check isn't a breach. It keeps what its last check found.
        self.assertEqual((s["condition"], s["start"], s["overdue"]), ("breached", {"status": "none"}, False))
        self.assertIn("paused until", report("holding", expect=409)["error"])
        self.call("POST", f"/api/goals/{gid}/standard/start",
                  {"trigger_seq": first["trigger_seq"], "session_id": "s1", "agent": "claude-code", "cwd": self.tmp},
                  actor="resumer", expect=409)
        store.started -= 600
        with store.tx() as conn:
            proof = json.loads(conn.execute("SELECT proof FROM goals WHERE id=?", (gid,)).fetchone()[0])
            proof["agreed"]["at"] = at(days=-3)
            conn.execute("UPDATE goals SET proof=?, checked_at=?, condition='holding' WHERE id=?",
                         (json.dumps(proof), at(days=-3), gid))
        self.assertEqual((store.breach_overdue(), store.end_pauses()), ([], []))
        with store.tx() as conn:
            conn.execute("UPDATE goals SET condition='breached' WHERE id=?", (gid,))
        listed = next(g for g in self.call("GET", "/api/goals?kind=standard")["goals"] if g["id"] == gid)
        self.assertEqual(listed["standard"]["paused"]["reason"], "moving to a new host")
        self.assertIn("paused until", cli._goal_line(listed))
        self.assertNotIn("holding", cli._goal_line(listed))
        self.assertTrue(next(n for n in self.call("GET", "/api/graph")["nodes"] if n["id"] == gid)["paused"])
        standards = cli._Standards(os.path.join(self.tmp, "standards.json"))
        self.assertFalse(standards.due(listed, "mb"))
        # The agreement stays, and a check agreed on anew during the pause doesn't end it.
        g = self.call("GET", f"/api/goals/{gid}")
        self.assertTrue(g["proof"]["agreed"])
        p = self.call("PUT", f"/api/goals/{gid}/proof", g["proof"] | {"every": 7200}, expect=200)["proof"]
        h = p["hash"]
        g = self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": h}, actor="me", expect=200)
        self.assertEqual(g["standard"]["paused"]["until"], terms["until"])

        # Another end: asked for, and agreed to.
        longer = {"until": at(days=5), "reason": "the move takes longer"}
        s = self.call("POST", f"/api/goals/{gid}/pause", longer, expect=201)["standard"]
        self.assertEqual((s["paused"]["until"], s["pause_asked"]["until"]), (terms["until"], longer["until"]))
        s = self.call("DELETE", f"/api/goals/{gid}/pause/asked", actor="me", expect=200)["standard"]
        self.assertEqual((s["paused"]["until"], s["pause_asked"]), (terms["until"], None))
        s = self.call("POST", f"/api/goals/{gid}/pause/agree", longer, actor="me", expect=200)["standard"]
        self.assertEqual((s["paused"]["until"], "asked_by" in s["paused"]), (longer["until"], False))

        # Ending it early takes no agreement. It's unchecked then: checked at once, and a breach is a new one.
        s = self.call("DELETE", f"/api/goals/{gid}/pause", expect=200)["standard"]
        self.assertEqual((s["paused"], s["condition"], s["start"], s["overdue"]), (None, "unchecked", {"status": "none"}, False))
        standards.record(gid, {"hash": h, "condition": "breached", "at": at(), "ts": time.time(), "checks": 1})
        listed = next(g for g in self.call("GET", "/api/goals?kind=standard")["goals"] if g["id"] == gid)
        self.assertTrue(standards.due(listed, "mb"))
        again = report("breached")["standard"]["start"]
        self.assertEqual(again["status"], "due")
        self.assertGreater(again["trigger_seq"], first["trigger_seq"])

        # It ends by itself when its time has come; one asked for that nobody answered is no pause.
        self.call("POST", f"/api/goals/{gid}/pause/agree", terms, actor="me", expect=200)
        self.call("POST", f"/api/goals/{gid}/pause", longer, expect=201)
        self.assertEqual(store.end_pauses(), [])
        with store.tx() as conn:
            conn.execute("UPDATE goals SET pause=? WHERE id=?", (json.dumps({
                "now": terms | {"until": at(minutes=-1), "by": "me", "at": at(days=-2)},
                "asked": longer | {"until": at(minutes=-1), "by": "agent", "at": at(days=-1)}}), gid))
        self.assertEqual((store.end_pauses(), store.end_pauses()), ([gid], []))
        s = self.call("GET", f"/api/goals/{gid}")["standard"]
        self.assertEqual((s["paused"], s["pause_asked"], s["condition"], s["changed"]["by"]), (None, None, "unchecked", "deadline"))
        self.assertEqual(store.breach_overdue(), [])  # the count starts over when the pause ends
        # (Ending it early logged no `standard.unchecked`: the check agreed on anew had made it that already.)
        self.assertEqual([(e["type"], e["actor"]) for e in events()][-7:], [
            ("standard.unpaused", "agent"), ("standard.breached", "resumer"),
            ("standard.paused", "me"), ("standard.pause_asked", "agent"), ("standard.pause_declined", "deadline"),
            ("standard.unpaused", "deadline"), ("standard.unchecked", "deadline")])
        self.assertEqual([e["data"] for e in events() if e["type"] in ("standard.pause_declined", "standard.unpaused")][-2:],
                         [{"until": mock.ANY, "reason": longer["reason"], "by": "agent", "expired": True},
                          {"until": mock.ANY, "expired": True}])

        # A standard retired while it's paused has no pause left when it's kept again.
        self.call("POST", f"/api/goals/{gid}/pause/agree", terms, actor="me", expect=200)
        self.call("PATCH", f"/api/goals/{gid}", {"status": "retired", "note": "host is gone"}, expect=200)
        self.call("POST", f"/api/goals/{gid}/pause/agree", terms, actor="me", expect=409)
        self.assertEqual(store.end_pauses(), [])
        s = self.call("PATCH", f"/api/goals/{gid}", {"status": "active"}, expect=200)["standard"]
        self.assertEqual((s["paused"], events()[-1]["data"]["because"]), (None, "retired"))
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_decide_goal_pause_asks_and_unpause_ends_it(self):
        gid, h = self.standard()
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_AGENT": "claude-code", "DECISIONS_SESSION_ID": "s1"}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                           capture_output=True, text=True)
        self.assertNotEqual(decide("goal", "pause", gid, "--until", "2d").returncode, 0)
        self.assertIn("give how long", decide("goal", "pause", gid, "--until", "soon", "--reason", "x").stderr)
        self.assertIn("at most 30d", decide("goal", "pause", gid, "--until", "9w", "--reason", "x").stderr)
        out = decide("goal", "pause", gid, "--until", "2d", "--reason", "moving to a new host")
        self.assertIn("once the user agrees", out.stdout, out.stderr)
        self.assertIn("checked as before", out.stdout)
        asked = self.call("GET", f"/api/goals/{gid}")["standard"]["pause_asked"]
        left = (datetime.fromisoformat(asked["until"].replace("Z", "+00:00")) - datetime.now(timezone.utc)).total_seconds()
        self.assertTrue(172700 < left <= 172800, left)
        self.assertIn("asks to pause it until", decide("goal", "get", gid).stdout)
        self.assertIn("is dropped", decide("goal", "unpause", gid).stdout)
        self.call("POST", f"/api/goals/{gid}/pause/agree", {"until": asked["until"], "reason": "moving"}, actor="me", expect=200)
        got = decide("goal", "get", gid).stdout
        self.assertIn("standard [paused], before that [unchecked", got)
        self.assertIn("It isn't checked and starts no sessions until then", got)
        self.assertIn(f"paused until {asked['until']} (moving), not checked", decide("goal", "list").stdout)
        # Asking for another end while it's paused: it shows as waiting, and nothing says to take it back with
        # `unpause` as if that left the pause in place. Nothing has checked it, so no earlier finding is told.
        self.call("POST", f"/api/goals/{gid}/pause/agree", {"until": asked["until"], "reason": "moving"}, actor="me", expect=200)
        out = decide("goal", "pause", gid, "--until", "3d", "--reason", "longer").stdout
        self.assertIn("ends the pause it's in now, and takes back what you asked with it", out)
        self.assertNotIn("to take it back", out)
        listing = decide("goal", "list").stdout
        self.assertIn("(moving), not checked, a pause is asked for", listing)
        self.assertNotIn("when last checked", listing)
        self.assertNotIn("its last check", decide("goal", "get", gid).stdout)
        self.assertIn("checked again", decide("goal", "unpause", gid).stdout)
        self.assertIn("isn't paused", decide("goal", "unpause", gid).stderr)
        self.assertIsNone(self.call("GET", f"/api/goals/{gid}")["standard"]["paused"])

    def test_a_paused_standard_that_becomes_an_outcome_has_its_pause_dropped_as_such(self):
        gid, _ = self.standard()
        terms = {"until": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(), "reason": "moving"}
        self.call("POST", f"/api/goals/{gid}/pause/agree", terms, actor="me", expect=200)
        self.call("DELETE", f"/api/goals/{gid}/proof", expect=200)
        self.call("PATCH", f"/api/goals/{gid}", {"kind": "outcome"}, expect=200)
        self.store.end_pauses()
        events = self.call("GET", f"/api/goals/{gid}/events")["events"]
        self.assertEqual([e["data"]["because"] for e in events if e["type"] == "standard.unpaused"], ["an outcome now"])

    def test_a_standard_starts_sessions_of_an_agent_without_a_session_to_resume(self):
        from decisions import agents
        # Over ssh on the machine the check belongs on: no agent session there, and none to resume.
        gone = {"DECISIONS_AGENT", "DECISIONS_SESSION_ID"} | {a.session_env for a in agents.AGENTS.values()}
        env = {k: v for k, v in os.environ.items() if k not in gone} | {
            "DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "always-on"}
        decide = lambda *a, **kw: subprocess.run([sys.executable, "-m", "decisions", *a], env=env | kw, cwd=self.tmp,
                                                 capture_output=True, text=True)
        gid = decide("goal", "create", "Keep it up", "--kind", "standard", "-q").stdout.strip()
        proof = ("goal", "proof", gid, "--command", "true", "--success", "up")
        out = decide(*proof, "--start-on", "notice")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("add --agent (claude-code or codex)", out.stderr)
        out = decide(*proof, "--agent", "claude-code", "--start-on", "notice", "--start-permissions", "auto")
        self.assertIn("starts a new claude-code session on always-on", out.stdout, out.stderr)
        p = self.call("GET", f"/api/goals/{gid}")["proof"]
        self.assertEqual(p["start"], {"agent": "claude-code", "machine": "always-on", "cwd": os.path.realpath(self.tmp),
                                      "on": ["notice"], "permissions": "auto", "permissions_set": True})
        self.assertIsNone(p.get("resume"))
        # Without an agent it stays as it was, and --agent alone changes which agent starts.
        decide("goal", "proof", gid)
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["proof"]["start"], p["start"])
        decide("goal", "proof", gid, "--agent", "codex")
        q = self.call("GET", f"/api/goals/{gid}")["proof"]["start"]
        self.assertEqual((q["agent"], q["on"], q.get("permissions")), ("codex", ["notice"], None))
        # Inside a session, --no-resume records no session to resume and still says what starts.
        gid = decide("goal", "create", "Keep it tidy", "--kind", "standard", "-q").stdout.strip()
        out = decide("goal", "proof", gid, "--command", "true", "--success", "tidy", "--no-resume",
                     DECISIONS_AGENT="claude-code", DECISIONS_SESSION_ID="s1")
        self.assertIn("starts a new claude-code session on always-on", out.stdout, out.stderr)
        p = self.call("GET", f"/api/goals/{gid}")["proof"]
        self.assertEqual((p["start"]["agent"], p["start"]["on"], p.get("resume")), ("claude-code", ["breached"], None))
        # --no-start takes away the one there is, rather than leaving the start target out, which keeps it.
        out = decide("goal", "proof", gid, "--no-start", DECISIONS_AGENT="claude-code", DECISIONS_SESSION_ID="s1")
        self.assertNotIn("starts a new", out.stdout, out.stderr)
        self.assertIsNone(self.call("GET", f"/api/goals/{gid}")["proof"]["start"])
        # The steward that's woken when the check is agreed on has nothing to do, and nothing to flag ready.
        from decisions import cli
        q = self.call("GET", f"/api/goals/{gid}")["proof"]
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": q["hash"], "start": q["start"]}, actor="me",
                  expect=200)
        news = cli._proof_news(self.call("GET", f"/api/goals/{gid}"), {"trigger": "proof.agreed"})
        self.assertIn("me agreed to its check `true`", news)
        self.assertNotIn("goal ready", news)
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_the_agent_sets_what_its_sessions_may_do(self):
        from decisions import agents
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_AGENT": "claude-code", "DECISIONS_SESSION_ID": "s1"}
        decide = lambda *a, **kw: subprocess.run([sys.executable, "-m", "decisions", *a], env=env | kw, cwd=self.tmp,
                                                 capture_output=True, text=True)
        out = decide("create", "--title", "P", "-o", "A", "-q", "--permissions", "auto", "--allow", "Bash(gh:*)",
                     "--allow", "mcp__linear__*")
        did = out.stdout.strip()  # still only the id
        self.assertIn("with permissions auto, also allowed: Bash(decide:*), Bash(gh:*), mcp__linear__*", out.stderr)
        r = self.call("GET", f"/api/decisions/{did}")["resume"]
        self.assertEqual((r["permissions"], r["permissions_set"], r["allow"]), ("auto", True, ["Bash(gh:*)", "mcp__linear__*"]))
        cmd = agents.resume_command("claude-code", None, ["/a"], r["permissions"], r["allow"])
        self.assertTrue(cmd.endswith("--permission-mode auto --allowedTools \"Bash(decide:*)\" 'Bash(gh:*)' "
                                     "'mcp__linear__*' --add-dir /a"), cmd)
        self.assertIn("also allowed", decide("get", did).stdout)
        self.assertIn("permissions bypassPermissions", decide("edit", did, "--permissions", "bypassPermissions").stdout)
        r = self.call("GET", f"/api/decisions/{did}")["resume"]
        self.assertEqual((r["permissions"], r["allow"]), ("bypassPermissions", ["Bash(gh:*)", "mcp__linear__*"]))
        decide("edit", did, "--allow", "")
        self.assertNotIn("allow", self.call("GET", f"/api/decisions/{did}")["resume"])
        for bad in (["--dangerously"], ["a\nb"], "Bash", [1]):
            self.call("PATCH", f"/api/decisions/{did}", {"resume": r | {"allow": bad}}, expect=400)
        self.call("PATCH", f"/api/decisions/{did}", {"resume": r | {"agent": "codex"}}, expect=400)

        # An outcome becomes a standard once it has no proof, and its sessions get permissions of their own.
        gid = decide("goal", "create", "Keep it up", "-q").stdout.strip()
        proof = ("goal", "proof", gid, "--command", "true", "--success", "up")
        out = decide(*proof, "--permissions", "auto")
        self.assertIn("with permissions auto", out.stdout)
        decide("goal", "ready", gid)  # the same session, recorded again, keeps what it was given
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["steward"]["permissions"], "auto")
        self.assertIn("--kind standard", decide(*proof, "--start-permissions", "auto").stderr)
        self.assertNotEqual(decide("goal", "set", gid, "--kind", "standard").returncode, 0)
        decide("goal", "proof", gid, "--remove")
        self.assertEqual(decide("goal", "set", gid, "--kind", "standard").returncode, 0)
        out = decide(*proof, "--start-permissions", "bypassPermissions", "--start-allow", "WebFetch")
        self.assertIn("starts a new claude-code session on mb", out.stdout, out.stderr)
        p = self.call("GET", f"/api/goals/{gid}")["proof"]
        self.assertEqual((p["start"]["permissions"], p["start"]["allow"]), ("bypassPermissions", ["WebFetch"]))
        self.assertNotIn("allow", self.call("GET", f"/api/goals/{gid}")["steward"])
        # Another session that changes the check, or only where sessions start, keeps them.
        decide("goal", "proof", gid, "--start-on", "notice", DECISIONS_SESSION_ID="s2")
        q = self.call("GET", f"/api/goals/{gid}")["proof"]
        self.assertEqual((q["start"]["permissions"], q["start"]["allow"], q["start"]["on"], q["hash"]),
                         ("bypassPermissions", ["WebFetch"], ["notice"], p["hash"]))
        # A condition that lasts gets one session, unless it's told to start again; that's kept too, until `never`.
        self.assertIn("once for each change", out.stdout)
        self.assertNotIn("again", q["start"])
        self.assertIn("and another 6h after one ended, while it stays notice", decide("goal", "proof", gid, "--start-again", "6h").stdout)
        decide("goal", "proof", gid, "--start-on", "breached")
        q = self.call("GET", f"/api/goals/{gid}")["proof"]["start"]
        self.assertEqual((q["again"], q["on"], q["allow"]), (21600, ["breached"], ["WebFetch"]))
        self.assertNotEqual(decide("goal", "proof", gid, "--start-again", "5m").returncode, 0)
        decide("goal", "proof", gid, "--start-again", "never")
        self.assertNotIn("again", self.call("GET", f"/api/goals/{gid}")["proof"]["start"])
        # Once the user has agreed, less for its sessions is free, and more is asked for, with a reason.
        q = self.call("GET", f"/api/goals/{gid}")["proof"]
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": q["hash"], "start": q["start"]}, actor="me", expect=200)
        self.assertNotIn("agreed on again", decide("goal", "proof", gid, "--start-permissions", "acceptEdits").stdout)
        self.assertTrue(self.call("GET", f"/api/goals/{gid}")["proof"]["agreed"])
        out = decide("goal", "proof", gid, "--start-allow", "WebFetch", "--start-allow", "Bash")
        self.assertIn("more than the user agreed to (allow), and nobody watches those: say why they need it, with --why", out.stderr)
        out = decide("goal", "proof", gid, "--start-allow", "WebFetch", "--start-allow", "Bash", "--why", "It runs the build")
        self.assertIn("asks the user to allow the sessions it starts more", out.stdout, out.stderr)
        self.assertIn("+also allowed: Bash(decide:*), WebFetch, Bash (pa-", out.stdout)
        self.assertIn("why: It runs the build", out.stdout)
        g = self.call("GET", f"/api/goals/{gid}")
        self.assertEqual((bool(g["proof"]["agreed"]), g["proof"]["start"]["allow"]), (True, ["WebFetch"]))

    def test_resumer_checks_a_standard_and_starts_a_fresh_session_when_it_breaks(self):
        from unittest import mock
        from decisions import cli
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        with open(os.path.join(work, "check.sh"), "w") as fh:
            fh.write('n=$(cat "$PROOF_STATE/n" 2>/dev/null || echo 0); echo $((n+1)) > "$PROOF_STATE/n"\n'
                     'echo "release age: $(cat age)"; exit $(cat code)\n')
        code = lambda c: open(os.path.join(work, "code"), "w").write(str(c))
        open(os.path.join(work, "age"), "w").write("3d")
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_AGENT": "claude-code", "DECISIONS_SESSION_ID": "proposer"}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=work,
                                           capture_output=True, text=True)
        gid = decide("goal", "create", "Users never more than 2 weeks behind", "--kind", "standard", "-q").stdout.strip()
        out = decide("goal", "proof", gid, "--command", "sh check.sh", "--script", "check.sh", "--every", "6h",
                     "--success", "The latest release is less than 14 days old", "--start-on", "notice,breached")
        self.assertIn("waiting for the user to agree", out.stdout, out.stderr)
        g = self.call("GET", f"/api/goals/{gid}")
        p = g["proof"]
        self.assertEqual((p["every"], p["start"]["on"], p["start"]["agent"], g["steward"]["session_id"]),
                         (21600, ["notice", "breached"], "claude-code", "proposer"))
        self.assertNotIn("session_id", p["start"])
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)

        client = cli.Client(url=self.base, token="", actor="resumer")
        state = os.path.join(self.tmp, "state")
        os.makedirs(state)
        standards = cli._Standards(os.path.join(state, "standards.json"))
        listed = lambda: next(g for g in self.call("GET", "/api/goals?kind=standard")["goals"] if g["id"] == gid)
        self.assertTrue(standards.due(listed(), "mb"))
        self.assertFalse(standards.due(listed(), "elsewhere"))
        check = lambda: cli._check_one(client, gid, standards, state)
        code(0)
        for _ in range(3):
            check()
        self.assertFalse(standards.due(listed(), "mb"))
        self.assertTrue(standards.due(listed(), "mb", now=time.time() + 21600))
        self.assertEqual(standards.state[gid]["checks"], 3)
        with open(os.path.join(cli.STATE_DIR, "standards", gid, "n")) as fh:
            self.assertEqual(fh.read().strip(), "3")  # what the check keeps lasts from run to run
        code(3)
        check()
        g = self.call("GET", f"/api/goals/{gid}")
        self.assertEqual(g["standard"]["condition"], "notice")
        self.assertEqual((g["standard"]["changed"]["data"]["checks"], g["standard"]["changed"]["data"]["exit_code"]), (3, 3))
        self.assertIn("release age: 3d", g["standard"]["changed"]["data"]["output_tail"])

        # The resumer starts a fresh session for it, told what the standard is and what to do.
        started = os.path.join(self.tmp, "started.txt")
        fake = f'printf "%s\\n---\\n%s" "$RESUME_SESSION_ID" "$RESUME_PROMPT" > {started}'
        threads = []
        run = lambda target, *a: threads.append(threading.Thread(target=target, args=a)) or threads[-1].start()
        with mock.patch.object(cli.agents, "start_command", return_value=fake):
            cli._tend_standards(client, "mb", standards, set(), state, run)
            for t in threads:
                t.join(30)
        with open(started) as fh:
            session, _, prompt = fh.read().partition("\n---\n")
        g = self.call("GET", f"/api/goals/{gid}")
        # The fake session is over at once, and the resumer says so.
        self.assertEqual((g["standard"]["start"]["status"], g["standard"]["start"]["session_id"]), ("ended", session))
        self.assertEqual(g["standard"]["start"]["ended"]["exit_code"], 0)
        self.assertNotEqual(session, "proposer")
        self.assertIn(f"standard {gid}", prompt)
        self.assertIn("something should happen", prompt)
        self.assertIn(f"--serves {gid}", prompt)
        self.assertIn("git worktree is up to you", prompt)
        self.assertIn("release age: 3d", prompt)

        # It fails closed: a check that can't run (its script changed) is a breach, with why.
        code(0)
        check()
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["standard"]["condition"], "holding")
        with open(os.path.join(work, "check.sh"), "a") as fh:
            fh.write("# edited\n")
        check()
        g = self.call("GET", f"/api/goals/{gid}")
        self.assertEqual(g["standard"]["condition"], "breached")
        self.assertIn("changed since it was agreed on", g["standard"]["changed"]["data"]["error"])
        self.assertIn("breached since", decide("goal", "get", gid).stdout)
        prompt = cli._standard_prompt(g)
        self.assertIn("its check couldn't run", prompt)
        self.assertIn("get it running again", prompt)
        self.assertEqual([cli._check_condition(c, e) for c, e in ((0, None), (3, None), (1, None), (127, "not found"),
                                                                  (None, "timed out"))],
                         ["holding", "notice", "breached", "breached", "breached"])
        # While a check is due or running, no session starts on what the last one said.
        standards.running.add(gid)
        ran = []
        cli._tend_standards(client, "mb", standards, set(), state, lambda *a: ran.append(a))
        self.assertEqual(ran, [])
        standards.running.discard(gid)
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["standard"]["start"]["status"], "due")
        cli._tend_standards(client, "mb", standards, set(), state, lambda *a: ran.append(a[0]))
        self.assertEqual(ran, [cli._start_one])
        self.assertEqual([r["goal"] for r in standards.reports()], [gid])

    def later(self):
        """Moves the server's clock ahead by the seconds it's called with."""
        from decisions import store as store_mod
        ahead = [0]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(seconds=ahead[0])
        patch = mock.patch.object(store_mod, "datetime", Clock)
        patch.start()
        self.addCleanup(patch.stop)
        return lambda seconds: ahead.__setitem__(0, ahead[0] + seconds)

    def test_a_standard_that_stays_breached_starts_another_session_when_asked_to(self):
        from decisions import cli
        gid, h = self.standard()
        later = self.later()
        start = lambda expect=201, **kw: (self.call("POST", f"/api/goals/{gid}/standard/start", kw, actor="resumer",
                                                    expect=expect).get("standard") or {}).get("start")
        state = lambda: self.call("GET", f"/api/goals/{gid}")["standard"]["start"]
        st = self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": h, "condition": "breached", "checks": 1},
                       actor="resumer", expect=201)["standard"]["start"]
        seq = st["trigger_seq"]
        self.assertEqual((st["status"], st["attempt"]), ("due", 1))
        # Its session ends while it's still breached: the page says so, and by default no other starts.
        start(status="ended", trigger_seq=seq, expect=409)  # none is running
        start(trigger_seq=seq, session_id="s1", agent="claude-code", cwd=self.tmp)
        st = start(status="ended", trigger_seq=seq, attempt=1, exit_code=1)
        self.assertEqual((st["status"], st["ended"]["exit_code"], st["session_id"]), ("ended", 1, "s1"))
        self.assertNotIn("next_at", st)
        start(status="ended", trigger_seq=seq, expect=409)
        later(86400)
        self.assertEqual(state()["status"], "ended")
        ended = self.call("GET", f"/api/goals/{gid}/events")["events"][-1]
        self.assertEqual((ended["type"], ended["data"]["session_id"]), ("standard.session_ended", "s1"))

        # Asked to start again: the next is due that long after the last one ended.
        check = self.call("GET", f"/api/goals/{gid}")["proof"]
        self.call("PUT", f"/api/goals/{gid}/proof", check | {"start": check["start"] | {"again": 60}}, expect=400)
        g = self.call("PUT", f"/api/goals/{gid}/proof", check | {"start": check["start"] | {"again": 172800}}, expect=200)
        self.assertEqual((g["proof"]["hash"], g["proof"]["start"]["again"], g["standard"]["condition"]), (h, 172800, "breached"))
        st = state()
        self.assertEqual((st["status"], st["next_at"][:13]), ("ended", (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()[:13]))
        later(86400)
        self.assertEqual((state()["status"], state()["attempt"]), ("due", 2))
        start(trigger_seq=seq, attempt=1, session_id="s2", expect=409)  # a claim for the session before
        st = start(trigger_seq=seq, attempt=2, session_id="s2", agent="claude-code", cwd=self.tmp)
        self.assertEqual((st["status"], st["attempt"]), ("started", 2))
        later(400000)
        self.assertEqual(state()["status"], "started")  # however long it runs

        # What explains the wait holds the next one back: a decision that's open, an outcome's proof with the user.
        start(status="ended", trigger_seq=seq, exit_code=0)
        self.assertEqual(state()["status"], "ended")
        later(172800)
        self.assertEqual(state()["status"], "due")
        did = self.call("POST", "/api/decisions", {"title": "Loosen it?", "options": [{"label": "Yes"}, {"label": "No"}],
                                                   "goals": [gid]}, expect=201)["id"]
        self.assertEqual((state()["status"], state()["held"]), ("ended", {"by": "decision", "id": did}))
        self.call("POST", f"/api/decisions/{did}/cancel", {"note": "not now"}, actor="me", expect=200)
        part = self.call("POST", "/api/goals", {"title": "Clear the first 20", "serves": [gid]}, expect=201)["id"]
        self.assertEqual(state()["status"], "due")  # an outcome nobody waits on is work to do
        self.call("PUT", f"/api/goals/{part}/proof", {"success": "cleared", "machine": "mb", "command": "true"}, expect=200)
        self.assertEqual(state()["held"], {"by": "outcome", "id": part})
        ph = self.call("GET", f"/api/goals/{part}")["proof"]["hash"]
        self.call("POST", f"/api/goals/{part}/proof/agree", {"hash": ph}, actor="me", expect=200)
        self.assertEqual(state()["status"], "due")

        # Three in a row that achieve nothing, and no more are started. (Setting what it starts anew, as above
        # after the first, counts from there.) One that couldn't start counts too.
        self.assertIn("next_at", start(status="failed", trigger_seq=seq, attempt=3, error="no command"))
        later(172800)
        start(trigger_seq=seq, attempt=4, session_id="s4", agent="claude-code", cwd=self.tmp)
        st = start(status="ended", trigger_seq=seq, exit_code=1)
        self.assertEqual((st["status"], st["held"]), ("ended", {"by": "limit", "starts": 3, "max": 3}))
        later(400000)
        self.assertEqual(state()["status"], "ended")
        self.assertIn("3 in a row achieved no outcome", cli._standard_line(self.call("GET", f"/api/goals/{gid}")))
        # Until an outcome toward it is achieved: that's progress.
        self.call("PATCH", f"/api/goals/{part}", {"status": "achieved"}, expect=200)
        self.assertEqual((state()["status"], state()["attempt"]), ("due", 5))
        self.assertIn("a session is to be started on mb (session 5 for this change)",
                      cli._standard_line(self.call("GET", f"/api/goals/{gid}")))
        self.assertIn("This is session 5 for this breach", cli._standard_prompt(self.call("GET", f"/api/goals/{gid}")))
        # A change of condition starts over.
        self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": h, "condition": "holding", "checks": 9},
                  actor="resumer", expect=201)
        st = self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": h, "condition": "breached", "checks": 1},
                       actor="resumer", expect=201)["standard"]["start"]
        self.assertEqual((st["status"], st["attempt"]), ("due", 1))
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_the_resumer_reports_the_end_of_the_session_it_started_for_a_standard(self):
        from decisions import cli
        gid, h = self.standard(start={"agent": "claude-code", "machine": "mb", "cwd": self.tmp, "again": 600})
        later = self.later()
        self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": h, "condition": "breached", "checks": 1},
                  actor="resumer", expect=201)
        client, logs = cli.Client(url=self.base, token="", actor="resumer"), tempfile.mkdtemp(dir=self.tmp)
        standards = mock.Mock(running=set(), due=lambda g, me: False)
        tend = lambda started: cli._tend_standards(client, "mb", standards, started, logs, lambda target, *a: target(*a))
        state = lambda: self.call("GET", f"/api/goals/{gid}")["standard"]["start"]
        started = set()
        with mock.patch.object(cli.agents, "start_command", return_value="exit 7"):
            tend(started)
        st = state()
        self.assertEqual((st["status"], st["ended"]["exit_code"], st["attempt"]), ("ended", 7, 1))
        tend(started)  # not yet again
        self.assertEqual(state()["status"], "ended")
        later(601)
        self.assertEqual(state()["status"], "due")
        # A resumer that dies leaves its session `started`: the next one finds that nothing has it open.
        with mock.patch.object(cli.agents, "start_command", return_value="true"), \
                mock.patch.object(cli, "_start_ended"):
            tend(started)
        self.assertEqual((state()["status"], state()["attempt"]), ("started", 2))
        with mock.patch.object(cli.agents, "live_session", return_value={"pid": 1, "client": "cli", "busy": None}):
            tend(set())
        self.assertEqual(state()["status"], "started")
        with mock.patch.object(cli.agents, "live_session", return_value=None):
            tend(set())
        self.assertEqual((state()["status"], state()["ended"]["lost"]), ("ended", True))
        self.assertIn("ended", cli._standard_line(self.call("GET", f"/api/goals/{gid}")))

    def test_an_answer_for_a_session_started_for_a_standard_waits_until_that_session_is_over(self):
        from decisions import cli, config, turns
        gid, h = self.standard()
        self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": h, "condition": "breached", "checks": 1},
                  actor="resumer", expect=201)
        client, logs = cli.Client(url=self.base, token="", actor="resumer"), tempfile.mkdtemp(dir=self.tmp)
        state, go, out = os.path.join(self.tmp, "state"), os.path.join(self.tmp, "go"), os.path.join(self.tmp, "out")
        get = lambda i: self.call("GET", f"/api/decisions/{i}")

        def until(what, timeout=15):
            deadline = time.time() + timeout
            while not (found := what()) and time.time() < deadline:
                time.sleep(0.05)
            return found
        with mock.patch.object(config, "STATE_DIR", state), mock.patch.object(cli, "RESUME_WAIT_POLL", 0.1), \
                mock.patch.object(cli.agents, "keep_awake", return_value=None), \
                mock.patch.object(cli.agents, "start_command",
                                  return_value=f'echo started >> {out}; while [ ! -e {go} ]; do sleep 0.1; done'):
            session = threading.Thread(target=cli._start_one,
                                       args=(client, self.call("GET", f"/api/goals/{gid}"), logs), daemon=True)
            session.start()
            sid = until(lambda: self.call("GET", f"/api/goals/{gid}")["standard"]["start"].get("session_id"))
            # While it runs it holds its lock, as a resume would: a prompt typed into it where it's open is held.
            held = until(lambda: (turns.holding(sid) or {}).get("log") and turns.holding(sid))
            self.assertEqual((held["id"], held["start"]), (gid, True))
            self.assertNotEqual(held["pid"], os.getpid())
            self.assertIn(f"started for {gid}", turns.prompt_hook({"session_id": sid})["reason"])
            # It asked something on the way and carried on; the user answers while it's still working.
            d = self.call("POST", "/api/decisions", {"title": "Merge it?", "options": ["Yes"], "resume": {
                "session_id": sid, "cwd": self.tmp, "agent": "claude-code", "machine": "mb"}}, expect=201)["id"]
            self.call("POST", f"/api/decisions/{d}/resolve", {"selected": ["1"]}, actor="me")
            wake = cli._decision_wakeup(get(d)) | {"dirs": []}
            resume = threading.Thread(target=cli._resume_when_free, daemon=True,
                                      args=(client, wake, f"echo resumed >> {out}", logs, cli._Runs()))
            resume.start()
            # It isn't resumed beside itself: the answer waits, and says for what.
            st = until(lambda: get(d)["resume_state"]["status"] == "waiting" and get(d)["resume_state"])
            self.assertEqual(st["detail"]["behind"], {"id": gid, "pid": held["pid"], "since": held["since"],
                                                      "start": True})
            self.assertEqual(st["detail"]["reason"], f"the session started for {gid} is still running (pid "
                                                     f"{held['pid']}, since {held['since']})")
            time.sleep(0.5)
            with open(out) as fh:
                self.assertEqual(fh.read().split(), ["started"])
            # The session ends: now the answer resumes it.
            with open(go, "w"):
                pass
            session.join(15)
            resume.join(15)
            self.assertFalse(session.is_alive() or resume.is_alive())
            self.assertEqual(get(d)["resume_state"]["status"], "finished")
            with open(out) as fh:
                self.assertEqual(fh.read().split(), ["started", "resumed"])
            self.assertIsNone(turns.holding(sid))
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["standard"]["start"]["status"], "ended")
        # The session is told so, since it decides when to ask.
        self.assertIn("at its next step while this run goes on, or resumes it once it's over", cli._standard_prompt(
            self.call("GET", f"/api/goals/{gid}")))

    def test_a_standards_sessions_start_only_in_their_hours_and_one_due_outside_them_waits(self):
        from decisions import cli
        from decisions.store import start_minutes, start_opens
        # From the first time up to the second, past midnight when the second is the earlier one.
        night = {"between": ["10:00", "02:45"]}
        self.assertEqual(len(start_minutes(night)), 1440 - (10 * 60 - 165))
        self.assertEqual(len(start_minutes({})), 1440)
        at = lambda h, m: datetime(2026, 12, 21, h, m, 30)
        self.assertIsNone(start_opens(night, at(23, 10)))
        self.assertIsNone(start_opens(night, at(2, 44)))
        self.assertIsNone(start_opens(night, at(10, 0)))
        self.assertEqual(start_opens(night, at(2, 45)), datetime(2026, 12, 21, 10, 0))
        self.assertEqual(start_opens(night, at(9, 59)), datetime(2026, 12, 21, 10, 0))
        self.assertEqual(start_opens({"between": ["08:00", "17:00"]}, at(17, 0)), datetime(2026, 12, 22, 8, 0))

        # Hours that open two hours from now, on this machine's clock.
        now = datetime.now()
        hhmm = lambda hours: (now + timedelta(hours=hours)).strftime("%H:%M")
        target = {"agent": "claude-code", "machine": "mb", "cwd": self.tmp}
        gid, h = self.standard(start=target | {"between": [hhmm(2), hhmm(4)]})
        check = self.call("GET", f"/api/goals/{gid}")["proof"]
        self.assertEqual(check["start"]["between"], [hhmm(2), hhmm(4)])
        for bad in (["10:00"], ["10:00", "10:00"], ["25:00", "02:00"], "10:00-02:45", ["10", "11"]):
            self.call("PUT", f"/api/goals/{gid}/proof", check | {"start": target | {"between": bad}}, expect=400)
        st = self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": h, "condition": "breached", "checks": 1},
                       actor="resumer", expect=201)["standard"]
        # The check says what it found, whatever the hour, and the session for it is due.
        self.assertEqual((st["condition"], st["start"]["status"]), ("breached", "due"))
        self.assertEqual((st["start"]["between"], st["start"].get("waits")), ([hhmm(2), hhmm(4)], None))
        client, logs = cli.Client(url=self.base, token="", actor="resumer"), tempfile.mkdtemp(dir=self.tmp)
        standards = mock.Mock(running=set(), due=lambda g, me: False)
        started = set()
        tend = lambda: cli._tend_standards(client, "mb", standards, started, logs, lambda target, *a: target(*a))
        state = lambda: self.call("GET", f"/api/goals/{gid}")["standard"]["start"]
        events = lambda: [e for e in self.call("GET", f"/api/goals/{gid}/events")["events"] if e["type"].startswith("standard.")]
        with mock.patch.object(cli.agents, "start_command", return_value="exit 7") as command:
            tend()
            tend()
        command.assert_not_called()
        st = state()
        opens = datetime.fromisoformat(st["waits"]["until"].replace("Z", "+00:00"))
        self.assertEqual((st["status"], st["waits"]["between"], started), ("due", [hhmm(2), hhmm(4)], set()))
        self.assertTrue(timedelta(minutes=118) < opens - datetime.now(timezone.utc) <= timedelta(hours=2), opens)
        # Logged once, however often the resumer looks.
        self.assertEqual([e["type"] for e in events()][-2:], ["standard.breached", "standard.start_waits"])
        self.assertEqual(events()[-1]["data"]["until"], st["waits"]["until"])
        self.assertIn(f"at {st['waits']['until']}: its sessions start only between {hhmm(2)} and {hhmm(4)} there",
                      cli._standard_line(self.call("GET", f"/api/goals/{gid}")))
        # Nothing to wait for without hours, or with a time that has passed.
        self.call("POST", f"/api/goals/{gid}/standard/start",
                  {"status": "waiting", "trigger_seq": st["trigger_seq"], "until": "2020-01-01T00:00:00Z"}, expect=400)

        # Fewer hours take no agreement. More hours than the user agreed to do, like anything else its sessions get.
        put = lambda between: self.call("PUT", f"/api/goals/{gid}/proof", check | {"why": "It takes all day",
            "start": target | ({"between": between} if between else {})}, expect=200)["proof"]
        asked = lambda: self.call("GET", f"/api/goals/{gid}")["permission_asks"][0]
        p = put([hhmm(2), hhmm(3)])
        self.assertEqual((bool(p["agreed"]), p["start_widened"]), (True, []))
        put(None)
        self.assertEqual(asked()["widened"], ["between"])
        p = put([hhmm(-1), hhmm(3)])
        self.assertEqual((p["start"]["between"], asked()["widened"]), ([hhmm(2), hhmm(3)], ["between"]))
        self.assertIn(f"-starting only between {hhmm(2)} and {hhmm(3)}, mb's time", asked()["diff"])
        self.call("POST", f"/api/permissions/{asked()['id']}/allow", {}, actor="me", expect=200)

        # Inside its hours the session starts, and is told them.
        self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": h, "condition": "breached", "checks": 1},
                  actor="resumer", expect=201)
        self.assertNotIn("waits", state())
        self.assertIn(f"start only between {hhmm(-1)} and {hhmm(3)}, this machine's time",
                      cli._standard_prompt(self.call("GET", f"/api/goals/{gid}")))
        with mock.patch.object(cli.agents, "start_command", return_value="exit 7"):
            tend()
        self.assertEqual((state()["status"], state()["ended"]["exit_code"]), ("ended", 7))
        self.call("POST", f"/api/goals/{gid}/standard/start", {"status": "waiting", "trigger_seq": state()["trigger_seq"],
                                                                "until": "2099-01-01T00:00:00Z"}, expect=409)
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_decide_goal_proof_sets_the_hours_a_standards_sessions_start_in(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_AGENT": "claude-code", "DECISIONS_SESSION_ID": "s1"}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                           capture_output=True, text=True)
        between = lambda: self.call("GET", f"/api/goals/{gid}")["proof"]["start"].get("between")
        gid = decide("goal", "create", "Keep it up", "--kind", "standard", "-q").stdout.strip()
        out = decide("goal", "proof", gid, "--command", "true", "--success", "up", "--start-between", "10:00-2:45")
        self.assertIn("only between 10:00 and 02:45, mb's time: one that's due outside those hours waits", out.stdout, out.stderr)
        self.assertEqual(between(), ["10:00", "02:45"])
        decide("goal", "proof", gid, "--start-on", "notice")  # kept until given anew
        self.assertEqual(between(), ["10:00", "02:45"])
        self.assertIn("only between 10:00", decide("goal", "get", gid).stdout)
        out = decide("goal", "proof", gid, "--start-between", "night")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("like 10:00-02:45", out.stderr)
        decide("goal", "proof", gid, "--start-between", "any")
        self.assertIsNone(between())
        gid = decide("goal", "create", "Ship it", "-q").stdout.strip()
        self.assertIn("--kind standard", decide("goal", "proof", gid, "--command", "true", "--success", "up",
                                                "--start-between", "10:00-02:45").stderr)

    def visual(self, path, content: bytes, caption=""):
        import base64
        return {"path": path, "caption": caption, "content_base64": base64.b64encode(content).decode()}

    def fetch_file(self, gid, sha):
        try:
            kind = "decisions" if gid.startswith("D-") else "goals"
            with urllib.request.urlopen(f"{self.base}/api/{kind}/{gid}/files/{sha}", timeout=15) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_a_proof_shows_visuals_agreed_on_with_the_rest(self):
        import hashlib
        from decisions.store import proof_hash
        gid = self.goal("Settings page")["id"]
        png, page = b"\x89PNG\r\n\x1a\nfake", b"<!doctype html><h1>Settings</h1><script>steal()</script>"
        spec = {"success": "A settings page like the mockup", "command": "./prove.sh", "machine": "mb", "cwd": "/w"}
        # A proof without visuals hashes as it did before visuals existed: agreed proofs stay agreed.
        p = self.call("PUT", f"/api/goals/{gid}/proof", spec, expect=200)["proof"]
        self.assertEqual((p["visuals"], p["judged"]), ([], False))
        before = hashlib.sha256(json.dumps({k: p[k] for k in ("success", "command", "cwd", "machine", "timeout")}
                                           | {"scripts": []}, sort_keys=True, separators=(",", ":"),
                                           ensure_ascii=False).encode()).hexdigest()
        self.assertEqual((p["hash"], proof_hash(p)), (before, before))
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)

        bad = lambda visuals, msg: self.assertIn(msg, self.call("PUT", f"/api/goals/{gid}/proof", spec | {"visuals": visuals}, expect=400)["error"])
        bad([self.visual("notes.txt", b"x")], "an image")
        bad([{"path": "a.png", "content_base64": "not base64!"}], "isn't base64")
        bad("a.png", "must be a list")
        self.assertIn("only a judged proof", self.call("PUT", f"/api/goals/{gid}/proof", spec | {"command": ""}, expect=400)["error"])

        shown = [self.visual("mock/settings.png", png, "The page"), self.visual("mock/flow.html", page)]
        p = self.call("PUT", f"/api/goals/{gid}/proof", spec | {"visuals": shown}, expect=200)["proof"]
        self.assertIsNone(p["agreed"])  # visuals are part of what's agreed on
        self.assertEqual(p["visuals"], [
            {"path": "mock/settings.png", "caption": "The page", "content_type": "image/png",
             "sha256": hashlib.sha256(png).hexdigest(), "size": len(png)},
            {"path": "mock/flow.html", "caption": "", "content_type": "text/html",
             "sha256": hashlib.sha256(page).hexdigest(), "size": len(page)}])
        self.assertEqual([(c["what"], c["change"]) for c in p["changes"]["parts"]],
                         [("visual mock/settings.png", "added"), ("visual mock/flow.html", "added")])
        ev = self.call("GET", f"/api/goals/{gid}/events")["events"][-1]
        self.assertNotIn("content_base64", json.dumps(ev["data"]))  # the log has the hashes, not the bytes

        # Each file is served only through a goal that has it, sandboxed, with nothing to load from elsewhere.
        status, headers, body = self.fetch_file(gid, p["visuals"][1]["sha256"])
        self.assertEqual((status, body, headers["Content-Type"]), (200, page, "text/html; charset=utf-8"))
        self.assertTrue(headers["Content-Security-Policy"].startswith("sandbox allow-scripts; default-src 'none'"))
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        other = self.goal("Elsewhere")["id"]
        self.assertEqual(self.fetch_file(other, p["visuals"][1]["sha256"])[0], 404)
        self.assertEqual(self.fetch_file(gid, "0" * 64)[0], 404)
        self.assertEqual(self.fetch_file(gid, "../etc")[0], 404)

        # A changed mockup is shown next to the one before it; a new caption is a change too.
        newer = b"\x89PNG\r\n\x1a\nnewer"
        p = self.call("PUT", f"/api/goals/{gid}/proof", spec | {"visuals": [
            self.visual("mock/settings.png", newer, "The page"), self.visual("mock/flow.html", page, "The flow")]}, expect=200)["proof"]
        parts = self.call("GET", f"/api/goals/{gid}")["proof"]["changes"]["parts"]
        self.assertEqual([(c["what"], c["change"]) for c in parts],
                         [("visual mock/settings.png", "added"), ("visual mock/flow.html", "added")])  # against what was agreed
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)
        p = self.call("PUT", f"/api/goals/{gid}/proof", spec | {"visuals": [self.visual("mock/settings.png", png, "The page")]}, expect=200)["proof"]
        parts = p["changes"]["parts"]
        self.assertEqual([(c["what"], c["change"]) for c in parts],
                         [("visual mock/settings.png", "changed"), ("visual mock/flow.html", "removed")])
        self.assertEqual((parts[0]["was"]["sha256"], parts[0]["now"]["sha256"]),
                         (hashlib.sha256(newer).hexdigest(), hashlib.sha256(png).hexdigest()))
        # Both versions stay reachable, for that comparison.
        self.assertEqual(self.fetch_file(gid, hashlib.sha256(newer).hexdigest())[2], newer)

        # Too much in one body is refused before it's read.
        from unittest import mock
        with mock.patch("decisions.server.MAX_BODY", 1000):
            self.assertIn("larger than", self.call("PUT", f"/api/goals/{gid}/proof", spec | {"visuals": [
                self.visual("big.png", b"x" * 2000)]}, expect=413)["error"])
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_a_judged_proof_waits_for_the_users_verdict(self):
        import hashlib
        gid = self.goal("Settings page")["id"]
        mock_png, shot = b"\x89PNG\r\n\x1a\nmockup", b"<svg xmlns='http://www.w3.org/2000/svg'/>"
        spec = {"success": "Looks like the mockup", "command": "./prove.sh", "machine": "mb", "cwd": "/w",
                "judged": True, "visuals": [self.visual("mock.png", mock_png)]}
        p = self.call("PUT", f"/api/goals/{gid}/proof", spec, expect=200)["proof"]
        unjudged = self.call("PUT", f"/api/goals/{self.goal('x')['id']}/proof", spec | {"judged": False}, expect=200)["proof"]
        self.assertNotEqual(p["hash"], unjudged["hash"])
        agree = lambda: self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": self.call("GET", f"/api/goals/{gid}")["proof"]["hash"]}, actor="me", expect=200)
        agree()
        verdict = lambda body, expect, actor="me": self.call("POST", f"/api/goals/{gid}/proof/verdict",
                                                             {"hash": p["hash"]} | body, actor=actor, expect=expect)
        verdict({"passed": True}, 409)  # nothing to judge yet

        def ran():
            seq = self.call("POST", f"/api/goals/{gid}/proof/ready", {}, expect=200)["proof"]["run"]["seq"]
            report = lambda body, expect: self.call("POST", f"/api/goals/{gid}/proof/events", {"request_seq": seq} | body,
                                                    actor="resumer", expect=expect)
            report({"status": "passed", "exit_code": 0}, 409)  # the user gives the verdict, not the exit code
            return report({"status": "ran", "exit_code": 0, "output_tail": "ok",
                           "visuals": [self.visual("result.svg", shot, "result")]}, 201)

        g = ran()
        p = g["proof"]
        self.assertEqual((g["status"], p["awaiting_verdict"], p["busy"], p["run"]["status"]), ("active", True, False, "ran"))
        self.assertEqual(p["run"]["ran"]["detail"]["visuals"][0]["sha256"], hashlib.sha256(shot).hexdigest())
        self.assertEqual(self.fetch_file(gid, hashlib.sha256(shot).hexdigest())[2], shot)
        listed = next(x for x in self.call("GET", "/api/goals")["goals"] if x["id"] == gid)["proof"]
        self.assertEqual((listed["awaiting_verdict"], listed["judged"], listed["verdict_since"], listed["run"]),
                         (True, True, p["run"]["since"], "ran"))
        self.call("POST", f"/api/goals/{gid}/proof/ready", {}, expect=200)  # flagged ready again meanwhile, it runs again
        g = self.call("GET", f"/api/goals/{gid}")
        self.assertFalse(g["proof"]["awaiting_verdict"])
        seq = g["proof"]["run"]["seq"]
        self.call("POST", f"/api/goals/{gid}/proof/events", {"request_seq": seq, "status": "ran", "exit_code": 0},
                  actor="resumer", expect=201)

        # The verdict is the user's: not the proposer's, on the version they looked at, and a fail says why.
        verdict({"passed": True}, 403, actor="agent")
        verdict({"passed": True, "hash": "0" * 64}, 409)
        verdict({"passed": False}, 400)
        verdict({"passed": True, "wrong_proof": True}, 400)
        g = verdict({"passed": False, "reason": "The save button is missing"}, 201)
        p = g["proof"]
        self.assertEqual((g["status"], p["ready"], bool(p["agreed"]), p["awaiting_verdict"], p["run"]["status"]),
                         ("active", None, True, False, "failed"))
        self.assertEqual({k: p["run"]["detail"][k] for k in ("judged", "reason", "request_seq")},
                         {"judged": True, "reason": "The save button is missing", "request_seq": seq})
        self.assertEqual(p["run"]["ran"]["seq"], p["run"]["detail"]["ran_seq"])  # the result it judged stays with it

        # "We agreed on the wrong thing": the agreement is taken back, so the agent proposes anew.
        ran()
        g = verdict({"passed": False, "reason": "I want tabs, not one long page", "wrong_proof": True}, 201)
        self.assertEqual((g["proof"]["agreed"], g["proof"]["ready"], g["proof"]["run"]["detail"]["wrong_proof"]), (None, None, True))
        self.assertTrue(g["proof"]["wrong_proof"])  # the agent's turn: it isn't waiting on the user to agree
        self.assertTrue(next(x for x in self.call("GET", "/api/goals")["goals"] if x["id"] == gid)["proof"]["wrong_proof"])
        self.call("POST", f"/api/goals/{gid}/proof/run", actor="me", expect=409)

        agree()
        self.assertFalse(self.call("GET", f"/api/goals/{gid}")["proof"]["wrong_proof"])
        ran()
        g = verdict({"passed": True, "reason": "Spot on"}, 201)
        self.assertEqual((g["status"], g["proof"]["run"]["status"], g["proof"]["awaiting_verdict"]), ("achieved", "passed", False))
        types = [e["type"] for e in self.call("GET", f"/api/goals/{gid}/events")["events"]]
        self.assertEqual(types[-4:], ["proof.requested", "proof.ran", "proof.passed", "goal.achieved"])
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_a_judged_proof_without_a_command_judges_what_the_agent_shows(self):
        import hashlib
        gid = self.goal("Logo")["id"]
        p = self.call("PUT", f"/api/goals/{gid}/proof", {"success": "A logo I like", "machine": "mb", "judged": True,
                                                        "visuals": [self.visual("sketch.svg", b"<svg/>")]}, expect=200)["proof"]
        self.assertEqual(p["command"], "")
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)
        final = b"<svg><circle/></svg>"
        p = self.call("POST", f"/api/goals/{gid}/proof/ready", {"note": "drawn", "visuals": [self.visual("logo.svg", final, "Final")]},
                      expect=200)["proof"]
        self.assertEqual((p["awaiting_verdict"], p["ready"]["visuals"][0]["sha256"]), (True, hashlib.sha256(final).hexdigest()))
        self.assertEqual(self.fetch_file(gid, hashlib.sha256(final).hexdigest())[2], final)
        g = self.call("POST", f"/api/goals/{gid}/proof/verdict", {"hash": p["hash"], "passed": True}, actor="me", expect=201)
        self.assertEqual(g["status"], "achieved")
        ev = self.call("GET", f"/api/goals/{gid}/events")["events"]
        self.assertEqual([e["type"] for e in ev[-4:]], ["proof.requested", "proof.ran", "proof.passed", "goal.achieved"])
        self.assertEqual((ev[-3]["data"]["note"], ev[-3]["data"]["visuals"][0]["path"]), ("drawn", "logo.svg"))
        self.assertEqual(g["proof"]["run"]["ran"]["detail"]["visuals"][0]["caption"], "Final")
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_a_proof_without_a_command_never_tells_the_agent_to_run_one(self):
        from decisions.cli import _goal_resume_prompt, _next_step
        gid = self.goal("Logo")["id"]
        session = {"session_id": "sess-1", "cwd": "/w", "agent": "claude-code", "machine": "mb"}
        p = self.call("PUT", f"/api/goals/{gid}/proof", {"success": "A logo I like", "machine": "mb", "judged": True,
                                                        "steward": session}, expect=200)["proof"]
        g = self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)
        show = f"decide goal ready {gid} --visual shot.png"
        for text in (_goal_resume_prompt(g), _next_step(g)):
            self.assertIn(show, text)
            self.assertNotIn("run the command", text)
            self.assertNotIn("``", text)
        self.call("POST", f"/api/goals/{gid}/proof/ready", {}, expect=200)
        g = self.call("POST", f"/api/goals/{gid}/proof/verdict", {"hash": p["hash"], "passed": False, "reason": "Too busy"},
                      actor="me", expect=201)
        self.assertIn(show, _goal_resume_prompt(g))

    def test_the_dashboard_lists_what_waits_on_you_and_names_what_was_picked(self):
        def view(name):
            res = subprocess.run([sys.executable, os.path.join(ROOT, ".dash-bored/scripts/decisions-api.py"), name],
                                 capture_output=True, text=True, env=os.environ | {"DECISIONS_URL": self.base})
            self.assertEqual(res.returncode, 0, res.stderr)
            return json.loads(res.stdout)

        gid = self.goal("Fleet upgrades itself")["id"]
        self.assertEqual(view("open"), [])
        self.call("PUT", f"/api/goals/{gid}/proof", {"success": "Upgrades", "command": "./prove.sh", "machine": "mb"}, expect=200)
        item = view("open")[0]
        self.assertEqual((item["decision"], item["detail"]), (gid, "proof to agree on"))
        d = self.create()
        self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["1"]}, actor="me")
        self.assertIn("picked " + d["options"][0]["label"], view("recent")[0]["detail"])

    def test_the_dashboard_says_where_a_proof_stands_as_it_is_now(self):
        import contextlib
        import importlib.util
        import io
        spec = importlib.util.spec_from_file_location("dash", os.path.join(ROOT, ".dash-bored/scripts/decisions-api.py"))
        dash = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dash)
        dash.get = lambda path, timeout=4: self.call("GET", "/api" + path)
        gid = self.goal("Fleet upgrades itself")["id"]

        def says():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                dash.goals_list()
            return next(i["detail"] for i in json.loads(out.getvalue()) if i["id"] == gid)

        proof = {"success": "Upgrades", "command": "./prove.sh", "machine": "mb"}
        p = self.call("PUT", f"/api/goals/{gid}/proof", proof, expect=200)["proof"]
        self.assertIn("proof to agree on", says())
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)
        seq = self.call("POST", f"/api/goals/{gid}/proof/ready", {}, expect=200)["proof"]["run"]["seq"]
        self.assertIn("proof running", says())
        self.call("POST", f"/api/goals/{gid}/proof/events", {"request_seq": seq, "status": "failed", "exit_code": 1},
                  actor="resumer", expect=201)
        self.assertIn("proof failed", says())
        self.call("PUT", f"/api/goals/{gid}/proof", proof | {"command": "./better.sh"}, expect=200)
        self.assertIn("proof to agree on", says())  # the failed run was of the version before

    def test_the_agent_hears_the_users_verdict_and_reason(self):
        from decisions.cli import _goal_resume_prompt
        gid = self.goal("Settings page")["id"]
        session = {"session_id": "sess-1", "cwd": "/w", "agent": "claude-code", "machine": "mb"}
        p = self.call("PUT", f"/api/goals/{gid}/proof", {"success": "Like the mockup", "command": "./prove.sh", "machine": "mb",
                                                        "judged": True, "steward": session}, expect=200)["proof"]
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)

        def judged(body):
            seq = self.call("POST", f"/api/goals/{gid}/proof/ready", {}, expect=200)["proof"]["run"]["seq"]
            g = self.call("POST", f"/api/goals/{gid}/proof/events", {"request_seq": seq, "status": "ran", "exit_code": 0},
                          actor="resumer", expect=201)
            self.assertEqual(g["steward_state"], {"status": "armed"})  # nothing to tell until the verdict
            g = self.call("POST", f"/api/goals/{gid}/proof/verdict", {"hash": p["hash"]} | body, actor="me", expect=201)
            self.assertEqual((g["steward_state"]["status"], g["steward_state"]["trigger"]),
                             ("pending", f"proof.{'passed' if body['passed'] else 'failed'}"))
            return _goal_resume_prompt(g)

        text = judged({"passed": False, "reason": "The save button is missing"})
        for s in ("failed it: it doesn't match what was agreed on", '"The save button is missing"', "failure 1 of 3",
                  "fix the work, not the proof", f"decide goal ready {gid}"):
            self.assertIn(s, text)
        text = judged({"passed": False, "reason": "Tabs, not one page", "wrong_proof": True})
        for s in ("the proof itself was wrong", '"Tabs, not one page"', "agreement is taken back",
                  f"decide goal proof {gid} --visual"):
            self.assertIn(s, text)
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)
        text = judged({"passed": True, "reason": "Spot on"})
        self.assertIn("is achieved: the user looked at the result", text)
        self.assertIn('"Spot on"', text)

    def test_resumer_sends_what_a_judged_proof_saved_as_its_result(self):
        import hashlib
        work = os.path.join(self.tmp, "work")
        os.makedirs(os.path.join(work, "mock"))
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_STATE_DIR": os.path.join(self.tmp, "state"), "DECISIONS_ACTOR": "claude-code"}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=work,
                                           capture_output=True, text=True)
        with open(os.path.join(work, "mock", "page.html"), "w") as fh:
            fh.write("<h1>Mock</h1>")
        with open(os.path.join(work, "prove.sh"), "w") as fh:
            fh.write('printf "<svg/>" > "$PROOF_VISUALS/the-result.svg"; echo log > "$PROOF_VISUALS/notes.txt"\n')
        gid = decide("goal", "create", "Ship it", "-q").stdout.strip()
        out = decide("goal", "proof", gid, "--command", "sh prove.sh", "--success", "Like the mock", "--script", "prove.sh",
                     "--visual", "mock/page.html=The page", "--judged")
        self.assertIn("1 visual, judged by the user", out.stdout, out.stderr)
        self.assertIn("error", decide("goal", "proof", gid, "--visual", "prove.sh").stderr)
        # Left out, visuals are read again, captions and all; `--no-judged` takes the verdict back.
        p = self.call("GET", f"/api/goals/{gid}")["proof"]
        self.assertEqual(decide("goal", "proof", gid).returncode, 0)
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["proof"]["hash"], p["hash"])
        self.assertEqual((p["visuals"][0]["path"], p["visuals"][0]["caption"]), ("mock/page.html", "The page"))
        self.assertIn("shows mock/page.html: The page", decide("goal", "get", gid).stdout)
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["hash"]}, actor="me", expect=200)
        decide("goal", "ready", gid)

        resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run"], env=env | {"DECISIONS_ACTOR": "resumer"},
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: (resumer.terminate(), resumer.wait(), resumer.stdout.close()))
        self.assertEqual(resumer.stdout.readline()[:10], "[resumer] ")
        for _ in range(100):
            g = self.call("GET", f"/api/goals/{gid}")
            if g["proof"]["run"]["status"] == "ran":
                break
            time.sleep(0.1)
        p = g["proof"]
        self.assertTrue(p["awaiting_verdict"], p["run"])
        shown = p["run"]["ran"]["detail"]["visuals"]
        self.assertEqual([(v["path"], v["caption"], v["sha256"]) for v in shown],
                         [("the-result.svg", "the result", hashlib.sha256(b"<svg/>").hexdigest())])
        self.assertIn("notes.txt (not an image or HTML page)", p["run"]["detail"]["output_tail"])
        self.assertIn("waiting for the user's verdict", decide("goal", "get", gid).stdout)

    def test_proof_result_arms_the_goals_session_for_resumption(self):
        gid = self.goal("Ship it")["id"]
        spec = {"success": "released", "command": "./prove.sh", "machine": "mb", "cwd": "/work"}
        session = {"session_id": "sess-1", "cwd": "/work", "agent": "claude-code", "machine": "mb"}
        proof = lambda: self.call("GET", f"/api/goals/{gid}")["proof"]
        steward = lambda: self.call("GET", f"/api/goals/{gid}")["steward"]
        state = lambda: self.call("GET", f"/api/goals/{gid}")["steward_state"]
        # No session recorded: nothing to resume. The session that proposes the proof is armed, outside what's agreed on.
        self.assertIsNone(self.call("PUT", f"/api/goals/{gid}/proof", spec, expect=200)["steward_state"])
        self.call("POST", f"/api/goals/{gid}/resume-events", {"status": "manual"}, actor="me", expect=400)
        first = proof()["hash"]
        g = self.call("PUT", f"/api/goals/{gid}/proof", spec | {"steward": session}, expect=200)
        self.assertEqual((g["proof"]["hash"], g["steward"], g["steward_state"]), (first, session, {"status": "armed"}))
        self.assertIn("claude --resume sess-1", g["steward_command"])
        self.assertEqual(self.call("GET", f"/api/goals/{gid}/events")["events"][-1]["type"], "steward.set")
        # Agreeing is news for the session: pending against that event, until the resumer reports in.
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": first}, actor="me", expect=200)
        agreed = self.call("GET", f"/api/goals/{gid}/events")["events"][-1]
        self.assertEqual(state(), {"status": "pending", "trigger": "proof.agreed", "trigger_seq": agreed["seq"],
                                   "since": agreed["ts"], "failures": 0, "max_failures": 3})
        # Flagging ready from another session makes that one the steward; leaving `steward` out keeps it. A session
        # that takes the goal on knows it was agreed on: nothing is left to tell it.
        self.call("POST", f"/api/goals/{gid}/proof/ready", {"steward": session | {"session_id": "sess-2"}}, expect=200)
        self.assertEqual(state(), {"status": "armed"})
        self.call("POST", f"/api/goals/{gid}/proof/ready", {"ready": False}, expect=200)
        self.call("POST", f"/api/goals/{gid}/resume-events", {"status": "finished", "trigger_seq": agreed["seq"]},
                  actor="resumer", expect=201)
        self.assertEqual(state(), {"status": "armed"})
        self.assertEqual(steward()["session_id"], "sess-2")
        self.call("PUT", f"/api/goals/{gid}/proof", spec, expect=200)
        self.assertEqual(steward()["session_id"], "sess-2")

        report = lambda status, **x: self.call("POST", f"/api/goals/{gid}/proof/events",
                                               {"status": status, "request_seq": proof()["run"]["seq"]} | x,
                                               actor="resumer", expect=201)
        resumed = lambda status, **x: self.call("POST", f"/api/goals/{gid}/resume-events",
                                                {"status": status, "trigger_seq": state()["trigger_seq"]} | x,
                                                actor="resumer", expect=201)
        fail = lambda: (self.call("POST", f"/api/goals/{gid}/proof/ready", {}, expect=200),
                        report("failed", exit_code=1, output_tail="still on 1.3"))
        # A failed run: pending against that very event, until the resumer reports in.
        fail()
        events = self.call("GET", f"/api/goals/{gid}/events")["events"]
        self.assertEqual(state(), {"status": "pending", "trigger": "proof.failed", "trigger_seq": events[-1]["seq"],
                                   "since": events[-1]["ts"], "failures": 1, "max_failures": 3})
        resumed("started", pid=1)
        self.assertEqual(state()["status"], "started")
        g = resumed("finished", exit_code=0)
        self.assertEqual((g["steward_state"]["status"], g["steward_state"]["actor"]), ("finished", "resumer"))
        # The loop guard: the fourth failure in a row isn't offered for resumption.
        fail()
        self.assertEqual((state()["status"], state()["failures"]), ("pending", 2))
        resumed("finished")
        fail()
        self.assertEqual((state()["status"], state()["failures"]), ("pending", 3))
        resumed("finished")
        fail()
        self.assertEqual((state()["status"], state()["failures"]), ("capped", 4))
        sid = self.call("GET", f"/api/goals/{gid}")["steward"]["session_id"]
        shown = subprocess.run([sys.executable, "-m", "decisions", "session", sid], capture_output=True, text=True,
                               env=os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}, timeout=30).stdout
        self.assertIn(f"not resumed: the proof failed 4 times in a row (`decide resume {gid}`", shown)
        # You can have it resumed anyway: then it's due, capped or not, until the resumer reports in.
        self.call("POST", f"/api/goals/{gid}/resume-events", {"status": "requested", "note": "look at it"}, actor="me",
                  expect=201)
        self.assertEqual((state()["status"], state()["requested"]["actor"], state()["requested"]["note"]),
                         ("pending", "me", "look at it"))
        resumed("started", pid=2)
        self.assertIn("right now", self.call("POST", f"/api/goals/{gid}/resume-events", {"status": "requested"},
                                             actor="me", expect=409)["error"])
        resumed("finished")
        self.assertEqual(state()["status"], "finished")
        # Proposing the proof anew resets it, and agreeing to that is news again; passing arms nothing further
        # and achieves the goal.
        self.call("PUT", f"/api/goals/{gid}/proof", spec | {"command": "./prove2.sh"}, expect=200)
        self.assertEqual(state(), {"status": "armed"})
        self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": proof()["hash"]}, actor="me", expect=200)
        self.assertEqual((state()["status"], state()["trigger"]), ("pending", "proof.agreed"))
        fail()
        self.assertEqual((state()["status"], state()["failures"]), ("pending", 1))
        resumed("finished")
        self.call("POST", f"/api/goals/{gid}/proof/ready", {}, expect=200)
        g = report("passed", exit_code=0)
        self.assertEqual((g["status"], g["steward_state"]["trigger"], g["steward_state"]["failures"]),
                         ("achieved", "proof.passed", 0))
        # A session in `decide goal wait` is listed, so the resumer can leave it to hear the result itself.
        polls = lambda: [x for x in self.call("GET", f"/api/goals/{gid}/listeners")["listeners"] if x["kind"] == "long-poll"]
        self.assertEqual(polls(), [])
        t = threading.Thread(target=self.call, args=("GET", f"/api/events?goal={gid}&types=proof.passed&after=999999&wait=2"),
                             kwargs={"actor": "claude-code"}, daemon=True)
        t.start(); time.sleep(0.3)
        live = polls()
        self.assertEqual((live[0]["actor"], live[0]["connected"], live[0]["events"]), ("claude-code", True, ["proof.passed"]))
        t.join()
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_a_goal_has_a_steward_with_or_without_a_proof(self):
        session = lambda sid, **x: {"session_id": sid, "agent": "claude-code", "machine": "mb", "cwd": "/w"} | x
        goal = lambda: self.call("GET", f"/api/goals/{gid}")
        tell = lambda text: self.call("POST", f"/api/goals/{gid}/comments", {"text": text}, actor="me", expect=201)["seq"]
        types = lambda: [e["type"] for e in self.call("GET", f"/api/goals/{gid}/events")["events"]]
        # The session that creates it is its steward, and hears comments on it: no proof needed.
        g = self.call("POST", "/api/goals", {"title": "Ship it", "steward": session("s1")}, expect=201)
        gid = g["id"]
        self.assertEqual((g["steward"], g["steward_state"], g["proof"]), (session("s1"), {"status": "armed"}, None))
        listed = lambda: next(x for x in self.call("GET", "/api/goals")["goals"] if x["id"] == gid)["steward"]
        self.assertEqual(listed(), {"agent": "claude-code", "machine": "mb", "session_id": "s1", "status": "armed"})
        seq = tell("Is this still on track?")
        self.assertEqual((goal()["steward_state"]["trigger"], goal()["steward_state"]["trigger_seq"]), ("goal.told", seq))
        self.assertEqual([d["id"] for d in self.call("GET", "/api/resumer/due?machine=mb")["due"]], [gid])
        s = self.call("GET", "/api/sessions/s1")
        self.assertEqual((s["state"], s["goals"][0]["proof"]), ("to_wake", None))
        # A comment nobody heard goes to the session that takes the goal on. One that was heard doesn't.
        self.call("POST", f"/api/goals/{gid}/steward", {"steward": session("s2")}, expect=200)
        self.assertEqual((goal()["steward"]["session_id"], goal()["steward_state"]["trigger_seq"]), ("s2", seq))
        self.call("POST", f"/api/goals/{gid}/resume-events", {"status": "finished", "trigger_seq": seq}, actor="resumer", expect=201)
        self.call("PUT", f"/api/goals/{gid}/proof", {"success": "x", "command": "true", "machine": "mb",
                                                     "steward": session("s3")}, expect=200)
        self.assertEqual((goal()["steward"]["session_id"], goal()["steward_state"]["status"]), ("s3", "finished"))
        # The same session again changes nothing, or only what it may do.
        n = len(types())
        self.call("POST", f"/api/goals/{gid}/steward", {"steward": session("s3")}, expect=200)
        self.assertEqual(len(types()), n)
        self.call("POST", f"/api/goals/{gid}/steward", {"steward": session("s3", permissions="auto")}, expect=200)
        self.assertEqual(types()[-5:], ["steward.set", "resume.finished", "steward.set", "proof.proposed", "steward.updated"])
        # It stays when the proof goes, until it steps down: then nobody hears.
        self.call("DELETE", f"/api/goals/{gid}/proof", expect=200)
        tell("Try another approach")
        self.assertEqual((goal()["steward"]["session_id"], goal()["steward_state"]["status"]), ("s3", "pending"))
        g = self.call("DELETE", f"/api/goals/{gid}/steward", expect=200)
        self.assertEqual((g["steward"], g["steward_state"], listed()), (None, None, None))
        self.call("DELETE", f"/api/goals/{gid}/steward", expect=409)
        self.call("POST", f"/api/goals/{gid}/steward", {}, expect=400)
        self.assertEqual(self.call("GET", "/api/resumer/due?machine=mb")["due"], [])
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_the_user_appoints_a_steward(self):
        from decisions import cli
        up = self.call("POST", "/api/goals", {"title": "Vision", "steward": {
            "session_id": "s-up", "agent": "claude-code", "machine": "mb", "cwd": "/up", "permissions": "auto"}}, expect=201)["id"]
        gid = self.call("POST", "/api/goals", {"title": "Close the tickets", "description": "All of them.", "serves": [up]},
                        actor="me", expect=201)["id"]
        self.create(goals=[gid], resume={"session_id": "s-d", "agent": "claude-code", "machine": "ci", "cwd": "/tickets"})
        # Where it could work is known from what's around the goal.
        places = self.call("GET", f"/api/goals/{gid}/steward/places")["places"]
        self.assertEqual([(p["machine"], p["cwd"], p.get("permissions"), p["why"]) for p in places],
                         [("ci", "/tickets", None, "D-1 was asked from there"), ("mb", "/up", "auto", f"{up}'s steward works there")])
        self.call("POST", f"/api/goals/{gid}/comments", {"text": "Start with the oldest"}, actor="me", expect=201)
        where = {"agent": "claude-code", "machine": "mb", "cwd": "/tickets", "permissions": "auto"}
        appoint = lambda body, **x: self.call("POST", f"/api/goals/{gid}/steward/appoint", body, **{"actor": "me"} | x)
        # It runs unattended, so it's the user's to ask for: an agent session is told what it can do instead.
        self.assertIn(f"decide goal steward {gid}", appoint(where, actor="claude-code", session="s9", expect=403)["error"])
        appoint(where | {"cwd": "tickets"}, expect=400)
        appoint({"agent": "claude-code", "machine": "mb"}, expect=400)
        appoint(where | {"permissions": "x; rm -rf ~"}, expect=400)
        g = appoint(where, expect=201)
        sid, st = g["steward"]["session_id"], g["steward_state"]
        self.assertEqual(g["steward"], where | {"session_id": sid, "appointed": True})
        self.assertEqual((st["status"], st["trigger"], [c["text"] for c in st["comments"]]),
                         ("pending", "steward.appointed", ["Start with the oldest"]))
        # It's told everything it needs to start from.
        prompt = cli._goal_wakeup(g)["prompt"]
        for text in (f'{gid} "Close the tickets"', "appointed this session its steward", "All of them.", f"- {up} [active] Vision",
                     "- D-1 [open] Which jacket?", "Start with the oldest", "permissions auto", f"decide goal proof {gid} --command",
                     f"decide goal comment {gid}", "Don't run `decide goal wait`"):
            self.assertIn(text, prompt)
        self.assertNotIn(f"Run `decide goal steward {gid}`", prompt)
        # Codex names its own sessions, so that one is asked to say which it is.
        codex = appoint(where | {"agent": "codex", "permissions": "workspace-write"}, expect=201)
        self.assertIn(f"1. Run `decide goal steward {gid}`", cli._goal_wakeup(codex)["prompt"])
        g = self.call("POST", f"/api/goals/{gid}/steward", {"steward": {"session_id": "thread", "agent": "codex", "machine": "mb",
                                                                         "cwd": "/tickets"}}, expect=200)
        # Where it works and what it may do stay as the user set them. It can give itself less, and ask for more.
        self.assertEqual({k: v for k, v in g["steward"].items() if k != "started_as"}, where | {
            "agent": "codex", "permissions": "workspace-write", "session_id": "thread", "appointed": True})
        tend = lambda expect=200, **x: self.call("POST", f"/api/goals/{gid}/steward", {"steward": {
            "session_id": sid, "agent": "claude-code", "machine": "mb", "cwd": "/tickets/sub"} | x}, expect=expect)
        g = appoint(where | {"permissions": "acceptEdits"}, expect=201)
        sid = g["steward"]["session_id"]
        self.assertEqual(tend(permissions="auto")["steward"], g["steward"])
        for more in ({"permissions": "bypassPermissions", "permissions_set": True}, {"allow": ["Bash(gh:*)"]}, {"add_dirs": ["/"]}):
            self.assertIn("say why the work needs it, with --why", tend(400, **more)["error"])
            asked = tend(**more, why="The work needs it")
            self.assertEqual((asked["steward"], len(asked["permission_asks"])), (g["steward"], 1))
        self.assertEqual(tend(permissions="plan", permissions_set=True)["steward"]["permissions"], "plan")
        # Another session that takes the goal on is an ordinary steward, with its own.
        self.assertNotIn("appointed", tend(session_id="other", permissions="auto")["steward"])
        self.call("PATCH", f"/api/goals/{gid}", {"status": "abandoned"}, actor="me", expect=200)
        appoint(where, expect=409)
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_what_the_user_gave_a_session_holds_wherever_it_is_recorded(self):
        gid, other = self.goal("Close the tickets")["id"], self.goal("Something else")["id"]
        where = {"agent": "claude-code", "machine": "mb", "cwd": "/tickets", "permissions": "acceptEdits"}
        appoint = lambda **x: self.call("POST", f"/api/goals/{gid}/steward/appoint", where | x, actor="me", expect=201)["steward"]
        given = appoint()
        # As `decide` records it: where it runs, with the permissions it has now.
        me = {"session_id": given["session_id"], "agent": "claude-code", "machine": "mb", "cwd": "/tickets/sub", "permissions": "auto"}
        more = me | {"permissions": "bypassPermissions", "permissions_set": True}
        d = self.create()["id"]
        places = {"its goal": ("POST", f"/api/goals/{gid}/steward", "steward", {}),
                  "another goal": ("POST", f"/api/goals/{other}/steward", "steward", {}),
                  "a new goal": ("POST", "/api/goals", "steward", {"title": "Mine"}),
                  "a new decision": ("POST", "/api/decisions", "resume", {"title": "Which?", "options": [{"label": "A"}]}),
                  "a decision": ("PATCH", f"/api/decisions/{d}", "resume", {}),
                  "a wait": ("POST", "/api/waits", "resume", {"on": [d, other]})}
        def check():
            for name, (method, path, key, body) in places.items():
                with self.subTest(name):
                    for wider in (more, me | {"allow": ["Bash(gh:*)"]}, me | {"add_dirs": ["/"]}):
                        res = self.call(method, path, body | {key: wider}, expect=400)
                        self.assertIn("say why the work needs it", res["error"])
                    kept = self.call(method, path, body | {key: me | ({"prompt": "Go on"} if key == "resume" else {})})[key]
                    self.assertEqual({k: kept[k] for k in where}, where)
                    self.assertEqual((kept.get("appointed"), kept.get("prompt")),
                                     (True if name == "its goal" else None, "Go on" if key == "resume" else None))
        check()
        # Stepping down doesn't undo it, and neither does another session having had the goal since.
        self.call("DELETE", f"/api/goals/{gid}/steward", expect=200)
        check()
        self.call("POST", f"/api/goals/{gid}/steward", {"steward": me | {"session_id": "other"}}, expect=200)
        check()
        # The user gives more by appointing a new session, which says nothing about the old one.
        wide = appoint(permissions="bypassPermissions")
        self.assertEqual(self.call("POST", f"/api/goals/{gid}/steward", {"steward": more | {"session_id": wide["session_id"]}},
                                   expect=200)["steward"]["permissions"], "bypassPermissions")
        check()
        # Sessions the user didn't appoint have what they have, or ask for.
        free = self.call("POST", "/api/goals", {"title": "Free", "steward": more | {"session_id": "free"}}, expect=201)
        self.assertEqual(free["steward"]["permissions"], "bypassPermissions")
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def appointed(self, title="Close the tickets", **x):
        """A goal whose steward the user appointed: its id, and the session as `decide` names it."""
        gid = self.goal(title)["id"]
        s = self.call("POST", f"/api/goals/{gid}/steward/appoint", {"agent": "claude-code", "machine": "mb", "cwd": self.tmp,
                                                                   "permissions": "acceptEdits"} | x, actor="me", expect=201)["steward"]
        # It has read up on the goal.
        self.told(gid)
        return gid, {k: s[k] for k in ("session_id", "agent", "machine")}

    def told(self, subject):
        kind, key = ("goals", "steward_state") if subject.startswith("G") else ("decisions", "resume_state")
        seq = self.call("GET", f"/api/{kind}/{subject}")[key]["trigger_seq"]
        self.call("POST", f"/api/{kind}/{subject}/resume-events", {"status": "finished", "trigger_seq": seq}, actor="resumer", expect=201)

    def asks(self, me, on=None, expect=201, **x):
        return self.call("POST", "/api/permissions", {"session": me | {"why": "Opening the release PR needs gh"} | x} | (
            {"on": on} if on else {}), expect=expect)

    def answers(self, x, how, note="", expect=200, **kw):
        return self.call("POST", f"/api/permissions/{x['id']}/{how}", {"note": note}, expect=expect, **{"actor": "me"} | kw)

    def test_an_unattended_session_asks_for_more_and_has_it_everywhere_once_the_user_allows_it(self):
        from unittest import mock
        from decisions import cli
        gid, me = self.appointed()
        other = self.goal("Another", steward=me)["id"]
        less = self.goal("Read only", steward=me | {"permissions": "plan", "permissions_set": True})["id"]
        did = self.create(resume=me)["id"]
        wait = self.call("POST", "/api/waits", {"on": [did, other], "resume": me}, expect=201)["id"]
        x = self.asks(me, allow=["Bash(gh:*)"], permissions="auto", permissions_set=True)
        self.assertEqual((x["subject"], x["wants"], x["has"]["permissions"], x["goal"]),
                         (gid, {"allow": ["Bash(gh:*)"], "permissions": "auto"}, "acceptEdits", gid))
        g = self.call("GET", f"/api/goals/{gid}")
        # It goes on with what it has, and asking wakes nobody.
        self.assertEqual((g["steward"]["permissions"], g["steward_state"]["status"], g["leash"]), ("acceptEdits", "finished", {"goal": gid, "kind": "steward"}))
        self.assertEqual([a["id"] for a in self.call("GET", "/api/permissions")["asks"]], [x["id"]])
        self.assertEqual(self.call("GET", f"/api/sessions/{me['session_id']}")["state"], "asks_you")
        self.answers(x, "allow", actor="agent", expect=403)
        self.answers(x, "allow", session=me["session_id"], expect=403)
        g = self.answers(x, "allow", note="PRs only")
        self.assertEqual((g["steward_state"]["status"], g["steward_state"]["trigger"]), ("pending", "permissions.allowed"))
        self.assertEqual([(d["id"], d["trigger"]) for d in self.call("GET", "/api/resumer/due?machine=mb")["due"]], [(gid, "permissions.allowed")])
        with mock.patch.object(cli.agents, "has_transcript", return_value=True):
            prompt = cli._goal_wakeup(g)["prompt"]
        # Answered before it ever ran, the answer is in what it starts with.
        self.assertIn("me allowed what you asked for", cli._goal_wakeup(g)["prompt"])
        for text in ("me allowed what you asked for: permissions auto, allowed Bash(gh:*)", '"PRs only"', "keeps it", "Carry on where you were"):
            self.assertIn(text, prompt)
        # Wherever it's recorded, now and later. Where it asked for less, it keeps the narrower mode.
        subject = lambda path, key: {k: v for k, v in self.call("GET", path)[key].items() if k in ("permissions", "allow")}
        wide = {"permissions": "auto", "allow": ["Bash(gh:*)"]}
        for path, key in ((f"/api/goals/{gid}", "steward"), (f"/api/goals/{other}", "steward"), (f"/api/decisions/{did}", "resume"),
                          (f"/api/waits/{wait}", "resume")):
            self.assertEqual(subject(path, key), wide, path)
        self.assertEqual(subject(f"/api/goals/{less}", "steward"), wide | {"permissions": "plan"})
        later = self.create(resume=me | {"allow": ["Bash(gh:*)"], "permissions": "auto", "permissions_set": True})
        self.assertEqual((later["resume"]["permissions"], later["permission_asks"]), ("auto", []))
        self.assertIn("has that already", self.asks(me, allow=["Bash(gh:*)"], expect=409)["error"])
        # No other session gets it.
        _, them = self.appointed("Something else")
        self.assertIn("say why", self.call("POST", "/api/goals", {"title": "Theirs", "steward": them | {"allow": ["Bash(gh:*)"]}}, expect=400)["error"])
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_what_a_session_asks_for_on_a_decision_is_answered_with_it_or_lapses(self):
        from decisions import cli
        gid, me = self.appointed()
        more = me | {"allow": ["Bash(gh:*)"], "why": "The PR"}
        types = lambda did: [e["type"] for e in self.call("GET", f"/api/decisions/{did}/events")["events"]]
        resolve = lambda did: self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["1"]}, actor="me", expect=200)
        # Allowed with the choice: that wakes nobody by itself, and the outcome says it.
        d = self.create(resume=more)
        self.assertEqual((d["permission_asks"][0]["why"], "allow" in d["resume"]), ("The PR", False))
        d = self.answers(d["permission_asks"][0], "allow")
        self.assertEqual((d["status"], d["resume_state"]["status"]), ("open", "armed"))
        d = resolve(d["id"])
        self.assertEqual((d["resume_state"]["trigger"], d["resume"]["allow"]), ("decision.resolved", ["Bash(gh:*)"]))
        self.assertIn("me allowed what you asked for: allowed Bash(gh:*)", cli._resume_prompt(d))
        self.told(d["id"])
        # Not answered: it lapses with the choice, and the session is told so with it.
        d = self.create(resume=me | {"allow": ["WebFetch"], "why": "To read the docs"})
        d = resolve(d["id"])
        self.assertEqual((types(d["id"])[-2:], d["permission_asks"], d["resume"]["allow"]),
                         (["permissions.lapsed", "decision.resolved"], [], ["Bash(gh:*)"]))
        self.assertIn("You asked for allowed WebFetch, and got no answer", cli._resume_prompt(d))
        self.told(d["id"])
        # Asked while doing what was decided, it stays there to answer, and the answer wakes the session.
        x = self.asks(me, on=d["id"], allow=["WebFetch"])
        self.assertEqual((x["subject"], x["subject_status"]), (d["id"], "resolved"))
        listed = next(y for y in self.call("GET", "/api/decisions?status=resolved")["decisions"] if y["id"] == d["id"])
        self.assertEqual(listed["permission_asks"][0]["id"], x["id"])
        d = self.answers(x, "decline", note="Read the copy in docs/")
        self.assertEqual((d["resume_state"]["status"], d["resume_state"]["trigger"], d["resume"]["allow"]), ("pending", "permissions.declined", ["Bash(gh:*)"]))
        self.assertIn('declined what you asked for: allowed WebFetch. They said: "Read the copy in docs/".', cli._resume_prompt(d))
        self.told(d["id"])
        # The page says that the same was declined before.
        self.assertEqual(self.asks(me, on=d["id"], allow=["WebFetch"])["declined"]["note"], "Read the copy in docs/")
        # Asking anew replaces it, and the agent can take it back; neither tells anyone.
        x = self.asks(me, on=d["id"], allow=["WebSearch"])
        self.assertEqual([y["id"] for y in self.call("GET", "/api/permissions")["asks"]], [x["id"]])
        self.call("DELETE", f"/api/permissions/{x['id']}", expect=200)
        d = self.call("GET", f"/api/decisions/{d['id']}")
        self.assertEqual((d["permission_asks"], d["resume_state"]["status"], types(d["id"])[-1]), ([], "finished", "permissions.lapsed"))
        # One cancelled or expired takes its request along.
        d = self.create(resume=me | {"allow": ["WebFetch"], "why": "Docs"})
        self.call("POST", f"/api/decisions/{d['id']}/cancel", {}, actor="me", expect=200)
        self.assertEqual(types(d["id"])[-2:], ["permissions.lapsed", "decision.cancelled"])
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_where_a_session_can_ask_for_more(self):
        gid, me = self.appointed()
        # Not a session that sets its own, not where it wouldn't hear the answer, and not without a place.
        free = {"session_id": "free", "agent": "claude-code", "machine": "mb"}
        self.goal("Mine", steward=free)
        self.assertIn("nobody has to allow this session more", self.asks(free, allow=["WebFetch"], expect=409)["error"])
        d = self.create()["id"]
        self.assertIn("isn't this session's", self.asks(me, on=d, allow=["WebFetch"], expect=409)["error"])
        self.assertIn("say why", self.asks(me, allow=["WebFetch"], why=" ", expect=400)["error"])
        self.asks(me, on=gid, allow=["WebFetch"])
        # Another session that takes the goal on ends what the one before asked there.
        self.call("POST", f"/api/goals/{gid}/steward", {"steward": free}, expect=200)
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["permission_asks"], [])
        self.assertIn("create its outcome first", self.asks(me, allow=["WebFetch"], expect=409)["error"])
        self.assertIn("create its outcome first", self.call("POST", "/api/waits", {
            "on": [d], "resume": me | {"allow": ["WebFetch"], "why": "Docs"}}, expect=409)["error"])
        mine = self.create(resume=me)["id"]
        self.assertEqual(self.asks(me, allow=["WebFetch"])["subject"], mine)
        # A goal that's closed takes its request along.
        own = self.goal("Its own", steward=me)["id"]
        self.assertEqual(self.asks(me, allow=["WebSearch"])["subject"], own)
        self.call("PATCH", f"/api/goals/{own}", {"status": "abandoned"}, actor="me", expect=200)
        self.assertEqual([x["subject"] for x in self.call("GET", "/api/permissions")["asks"]], [mine])

    def test_the_sessions_a_standard_starts_are_held_to_what_was_agreed_and_can_ask(self):
        from decisions import cli
        for agent, sid in (("claude-code", "s-std"), ("codex", None)):
            with self.subTest(agent):
                gid, h = self.standard(start={"agent": agent, "machine": "mb", "cwd": self.tmp})
                g = self.call("POST", f"/api/goals/{gid}/standard/condition", {"hash": h, "condition": "breached", "checks": 1}, expect=201)
                self.assertIn("decide permissions ask", cli._standard_prompt(g))
                claim = {"trigger_seq": g["standard"]["start"]["trigger_seq"], "attempt": 1, "agent": agent, "cwd": self.tmp}
                self.call("POST", f"/api/goals/{gid}/standard/start", claim | ({"session_id": sid} if sid else {}), actor="resumer", expect=201)
                me = {"session_id": sid, "agent": agent, "machine": "mb"} if sid else {
                    "session_id": "thread-2", "agent": agent, "machine": "mb", "started_as": cli.start_name(gid, claim)}
                more = {"permissions": "bypassPermissions" if sid else "danger-full-access", "permissions_set": True}
                self.assertIn(f"{gid} started it", self.call("POST", "/api/goals", {"title": "Fix", "steward": me | more}, expect=400)["error"])
                fix = self.goal("Fix it", steward=me)["id"]
                me.pop("started_as", None)
                x = self.asks(me, **more)
                self.assertEqual((x["subject"], x["goal"]), (fix, gid))
                self.assertEqual(self.answers(x, "allow")["steward"]["permissions"], more["permissions"])
                # The standard's next sessions have what was agreed to for them.
                self.assertNotIn("permissions", self.call("GET", f"/api/goals/{gid}")["proof"]["start"])

    def test_cli_a_session_asks_for_more_and_hears_the_answer(self):
        gid, me = self.appointed()
        env = {k: v for k, v in os.environ.items() if k not in ("CODEX_THREAD_ID", "RESUME_SESSION_ID")} | {
            "DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb", "CLAUDE_CODE_SESSION_ID": me["session_id"]}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], cwd=self.tmp, capture_output=True, text=True, env=env)
        self.assertIn("nobody asks", decide("permissions").stdout)
        self.assertIn("say what it needs", decide("permissions", "ask", "--why", "Because").stderr)
        out = decide("permissions", "ask", "--allow", "Bash(gh:*)", "--why", "Opening the PR needs gh")
        self.assertIn(f"asked on {gid}", out.stdout, out.stderr)
        self.assertIn("end your turn", out.stdout)
        for cmd in (("permissions",), ("goal", "get", gid)):
            self.assertIn("why: Opening the PR needs gh", decide(*cmd).stdout)
        x, = json.loads(decide("permissions", "--json").stdout)
        self.assertIn("taken back", decide("permissions", "drop", x["id"]).stdout)
        d = decide("create", "--title", "Which?", "-o", "A", "-q", "--allow", "Bash(gh:*)", "--why", "The PR")
        self.assertIn("allowed Bash(gh:*)", d.stderr)
        self.assertIn("asks the user to allow", decide("get", d.stdout.strip()).stdout)
        after = self.call("GET", "/api/config")["cursor"]
        self.answers(self.asks(me, on=gid, allow=["WebFetch"]), "decline", note="No web")
        out = decide("goal", "wait", gid, "--after", str(after), "--timeout", "5")
        self.assertIn('They said: "No web"', out.stdout, out.stderr)

    def test_cli_a_codex_session_the_user_appointed_is_held_to_it_before_it_said_which_it_is(self):
        gid = self.goal("Close the tickets")["id"]
        given = self.call("POST", f"/api/goals/{gid}/steward/appoint", {
            "agent": "codex", "machine": "mb", "cwd": self.tmp, "permissions": "read-only"}, actor="me", expect=201)["steward"]
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_SESSION_ID"} | {
            "DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb", "CODEX_THREAD_ID": "thread",
            "RESUME_SESSION_ID": given["session_id"], "RESUME_AGENT": "codex"}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], cwd=self.tmp, capture_output=True, text=True, env=env)
        res = decide("create", "--title", "Which?", "-o", "A", "--permissions", "danger-full-access")
        self.assertIn("It can ask for more (permissions danger-full-access)", res.stderr)
        did = decide("create", "--title", "Which?", "-o", "A", "-q").stdout.strip()
        kept = self.call("GET", f"/api/decisions/{did}")["resume"]
        self.assertEqual((kept["session_id"], kept["permissions"], kept["started_as"]), ("thread", "read-only", given["session_id"]))
        self.assertEqual(decide("goal", "steward", gid, "--none").returncode, 0)
        self.assertEqual(decide("goal", "steward", gid).returncode, 0)
        self.assertEqual(self.call("GET", f"/api/goals/{gid}")["steward"], given | {
            "session_id": "thread", "started_as": given["session_id"]})
        # From then on it's known by its own id.
        del env["RESUME_SESSION_ID"]
        self.assertIn("It can ask for more", decide("goal", "create", "Mine", "--permissions", "workspace-write").stderr)
        res = decide("goal", "create", "Mine", "-q", "--permissions", "workspace-write", "--why", "It writes the fix")
        self.assertIn("asks the user to allow session thread more: permissions workspace-write", res.stderr)
        self.assertEqual(self.call("GET", f"/api/goals/{res.stdout.strip()}")["steward"]["permissions"], "read-only")

    def test_a_steward_is_told_only_what_it_will_hear_of_a_standard_or_a_closed_goal(self):
        from decisions.cli import _steward_line, _steward_prompt
        session = {"session_id": "sess-std", "agent": "claude-code", "machine": "mac", "cwd": "/tmp"}
        gid = self.call("POST", "/api/goals", {"title": "Backups restore", "kind": "standard", "steward": session},
                        actor="claude-code")["id"]
        p = self.call("PUT", f"/api/goals/{gid}/proof", {"success": "restores", "command": "true", "machine": "mac",
                                                         "cwd": "/tmp", "every": 86400}, actor="claude-code", expect=200)
        g = self.call("POST", f"/api/goals/{gid}/proof/agree", {"hash": p["proof"]["hash"]}, expect=200)
        # A standard's check never passes or fails, so nothing says its steward hears how it went.
        for text in (_steward_line(g), _steward_prompt(g)):
            self.assertNotIn("how that went", text)
            self.assertNotIn("how the proof went", text)
            self.assertIn("agree to its check", text)
        done = self.call("PATCH", f"/api/goals/{self.goal('Ship it', steward=session)['id']}", {"status": "abandoned"},
                         expect=200)
        self.assertIn("with the user's comments on it\n", _steward_line(done))

    def test_resumer_starts_an_appointed_steward_once_and_resumes_it_after(self):
        work, home, fakes = (os.path.join(self.tmp, d) for d in ("work", "claude-home", "bin"))
        for d in (work, os.path.join(home, "projects", "p"), fakes):
            os.makedirs(d)
        out = os.path.join(self.tmp, "runs.jsonl")
        # A stand-in for Claude Code: notes how it was run, and leaves a transcript as the real one does.
        with open(os.path.join(fakes, "claude"), "w") as fh:
            fh.write(f"""#!{sys.executable}
import json, os, sys, time
a = sys.argv[1:]
flag = "--session-id" if "--session-id" in a else "--resume"
sid = a[a.index(flag) + 1]
path = os.path.join({home!r}, "projects", "p", sid + ".jsonl")
if (flag == "--session-id") == os.path.exists(path): sys.exit("wrong way to run " + sid)
with open({out!r}, "a") as f: f.write(json.dumps([flag, sid, os.getcwd(), json.loads(sys.stdin.readline())["message"]["content"], a[a.index("--permission-mode") + 1]]) + "\\n")
open(path, "a").close()
time.sleep(1.5)
""")
        os.chmod(os.path.join(fakes, "claude"), 0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")} | {
            "DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb", "CLAUDE_CONFIG_DIR": home,
            "DECISIONS_STATE_DIR": os.path.join(self.tmp, "state"), "PATH": fakes + os.pathsep + os.environ["PATH"],
            "DECISIONS_ACTOR": "resumer", "DECISIONS_RESUME_WAIT_POLL": "0.2"}
        ran = lambda: [json.loads(x) for x in open(out)] if os.path.exists(out) else []
        gid = self.goal("Close the tickets")["id"]
        goal = lambda: self.call("GET", f"/api/goals/{gid}")
        until = lambda ok: next((True for _ in range(150) if ok() or time.sleep(0.1)), False)
        resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run", "--no-update"], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            self.assertEqual(resumer.stdout.readline()[:10], "[resumer] ")
            time.sleep(0.3)
            sid = self.call("POST", f"/api/goals/{gid}/steward/appoint", {
                "agent": "claude-code", "machine": "mb", "cwd": work, "permissions": "plan"}, actor="me", expect=201)["steward"]["session_id"]
            self.assertTrue(until(lambda: goal()["steward_state"]["status"] == "started"), goal()["steward_state"])
            # A comment while it runs that it doesn't get to hear waits for it to end, and then resumes that same session.
            self.call("POST", f"/api/goals/{gid}/comments", {"text": "And the newest"}, actor="me", expect=201)
            self.assertTrue(until(lambda: goal()["steward_state"]["status"] == "waiting"), goal()["steward_state"])
            self.assertTrue(until(lambda: len(ran()) == 1))
            self.assertEqual(goal()["steward_state"]["status"], "waiting")
            self.assertTrue(until(lambda: goal()["steward_state"]["status"] == "finished"), goal()["steward_state"])
        finally:
            resumer.terminate()
            log = resumer.communicate(timeout=10)[0]
        runs = ran()
        self.assertEqual([(r[0], r[1], os.path.realpath(r[2]), r[4]) for r in runs],
                         [(flag, sid, os.path.realpath(work), "plan") for flag in ("--session-id", "--resume")], log)
        self.assertIn("appointed this session its steward", runs[0][3])
        self.assertIn("And the newest", runs[1][3])
        self.assertNotIn("appointed", runs[1][3])
        self.assertIn("has no proof yet", runs[1][3])

    def test_cli_a_session_tends_the_goals_it_creates_and_takes_on(self):
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")} | {
            "DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb"}
        decide = lambda *a, sid=None: subprocess.run([sys.executable, "-m", "decisions", *a], cwd=self.tmp, capture_output=True,
                                                     text=True, env=env | ({"CLAUDE_CODE_SESSION_ID": sid} if sid else {}))
        made = decide("goal", "create", "Ship it", "-q", "--permissions", "auto", sid="s1")
        gid = made.stdout.strip()
        self.assertRegex(gid, r"^G-\d+$")
        self.assertIn("steward: resumes claude-code session s1 on mb", made.stderr)
        goal = lambda: self.call("GET", f"/api/goals/{gid}")
        self.assertEqual((goal()["steward"]["session_id"], goal()["steward"]["permissions"]), ("s1", "auto"))
        decide("goal", "steward", gid, sid="s1")  # recorded again, it keeps what it was given
        self.assertEqual(goal()["steward"]["permissions"], "auto")
        self.call("POST", f"/api/goals/{gid}/comments", {"text": "Smaller"}, actor="me", expect=201)
        took = decide("goal", "steward", gid, sid="s2")
        self.assertIn("steward: resumes claude-code session s2", took.stdout, took.stderr)
        self.assertIn("Smaller", took.stdout)
        self.assertIn("steward: resumes claude-code session s2", decide("goal", "get", gid).stdout)
        self.assertIn("isn't one", decide("goal", "steward", gid).stderr)
        self.assertIn("no steward", decide("goal", "steward", gid, "--none").stdout)
        self.assertIn("no steward: nobody hears", decide("goal", "get", gid).stdout)
        self.assertIsNone(self.call("GET", f"/api/goals/{decide('goal', 'create', 'x', '-q').stdout.strip()}")["steward"])
        there = decide("goal", "create", "y", "-q", "--cwd", ROOT, sid="s3").stdout.strip()
        self.assertEqual(self.call("GET", f"/api/goals/{there}")["steward"]["cwd"], ROOT)

    def test_resumer_wakes_the_goals_session_with_the_proofs_result(self):
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        out = os.path.join(self.tmp, "resumed.txt")
        state_dir = os.path.join(self.tmp, "state")
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb",
                            "DECISIONS_STATE_DIR": state_dir, "CLAUDE_CODE_SESSION_ID": "sess-g"}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=work,
                                           capture_output=True, text=True)
        with open(os.path.join(work, "prove.sh"), "w") as fh:
            fh.write('echo "checking $GOAL_ID"; test -f released\n')
        gid = decide("goal", "create", "Ship it", "-q").stdout.strip()
        decide("goal", "proof", gid, "--command", "sh prove.sh", "--success", "`released` exists", "--script", "prove.sh")
        goal = lambda i=gid: self.call("GET", f"/api/goals/{i}")
        self.assertEqual((goal()["steward"]["session_id"], goal()["steward"]["machine"],
                          goal()["steward_state"]), ("sess-g", "mb", {"status": "armed"}))
        agree = lambda i=gid: self.call("POST", f"/api/goals/{i}/proof/agree", {"hash": goal(i)["proof"]["hash"]},
                                        actor="me", expect=200)
        agree()
        # One record per wake-up: the prompt spans lines (it ends with the proof's output).
        lines = lambda: open(out).read().split("<<END>>\n")[:-1] if os.path.exists(out) else []
        settled = lambda i=gid: next((True for _ in range(150) if goal(i)["steward_state"]["status"]
                                      in ("finished", "failed", "skipped", "capped") or time.sleep(0.1)), False)
        start = lambda: subprocess.Popen(
            [sys.executable, "-m", "decisions", "resumer", "run", "--command",
             f'echo "$RESUME_SESSION_ID|$PROOF_RESULT|$GOAL_ID|$RESUME_PROMPT" >> {out}; echo "<<END>>" >> {out}'],
            env=env | {"DECISIONS_ACTOR": "resumer"}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        resumer = start()
        self.assertEqual(resumer.stdout.readline()[:10], "[resumer] ")
        time.sleep(0.3)

        # The proof fails: the session that flagged the goal ready is woken, told why, and what to do.
        decide("goal", "ready", gid, "--note", "done")
        self.assertTrue(settled())
        self.assertEqual(len(lines()), 1)
        self.assertTrue(lines()[0].startswith(f"sess-g|failed|{gid}|[decisions] {gid}"), lines())
        for s in ("failed (exit 1", "failure 1 of 3 in a row", "Fix the work, not the proof", f"decide goal ready {gid}",
                  "Don't run `decide goal wait`", f"checking {gid}"):
            self.assertIn(s, lines()[0])
        self.assertEqual(goal()["steward_state"]["status"], "finished")

        # Replaying the whole feed resumes nothing twice: the result was already acted on.
        resumer.terminate(); resumer.wait()
        with open(os.path.join(state_dir, "resumer.cursor"), "w") as fh:
            fh.write("0")
        resumer = start()
        resumer.stdout.readline()
        time.sleep(1)
        self.assertEqual(len(lines()), 1)

        # A session still in `decide goal wait` hears it itself; the resumer leaves it alone.
        waiter = subprocess.Popen([sys.executable, "-m", "decisions", "goal", "wait", gid, "--timeout", "20"],
                                  env=env | {"DECISIONS_ACTOR": "claude-code"}, cwd=work, stdout=subprocess.PIPE, text=True)
        time.sleep(0.5)
        decide("goal", "ready", gid)
        self.assertTrue(waiter.communicate(timeout=30)[0].startswith("event: proof.failed"))
        self.assertTrue(settled())
        self.assertEqual((goal()["steward_state"]["status"], len(lines())), ("skipped", 1))

        # Passing: the goal is achieved and the session (its wait long over) is told to carry on.
        time.sleep(5.5)
        open(os.path.join(work, "released"), "w").close()
        decide("goal", "ready", gid)
        self.assertTrue(settled())
        self.assertEqual((goal()["status"], len(lines())), ("achieved", 2))
        self.assertTrue(lines()[1].startswith(f"sess-g|passed|{gid}|[decisions] {gid}"), lines())
        self.assertIn("is achieved", lines()[1])
        self.assertIn("Continue with the next piece of work", lines()[1])

        # The proof runs elsewhere, but the session lives here: this resumer wakes it. Until the cap.
        other = self.goal("Elsewhere")["id"]
        self.call("PUT", f"/api/goals/{other}/proof", {
            "success": "x", "command": "x", "machine": "ci", "cwd": "/w",
            "steward": {"session_id": "sess-e", "cwd": work, "agent": "claude-code", "machine": "mb"}}, expect=200)
        # It's first woken when the user agrees to the proof, and told to do the work.
        agree(other)
        self.assertTrue(settled(other))
        self.assertEqual((goal(other)["steward_state"]["status"], len(lines())), ("finished", 3))
        self.assertTrue(lines()[2].startswith(f'sess-e|agreed|{other}|[decisions] {other} "Elsewhere": me agreed to '
                                              f'its proof `x`. Do the work now.'), lines())
        self.assertIn(f"decide goal ready {other}", lines()[2])
        # Unless it's in `decide goal wait` for that: one waiting for something else is still woken.
        for n, (on, status) in enumerate((("proof.agreed,proof.removed", "skipped"), ("proof.passed", "finished"))):
            waited = self.goal(f"Waited for {n}")["id"]
            self.call("PUT", f"/api/goals/{waited}/proof", {
                "success": "x", "command": "x", "machine": "ci", "cwd": "/w",
                "steward": {"session_id": "sess-w", "cwd": work, "agent": "claude-code", "machine": "mb"}}, expect=200)
            waiter = subprocess.Popen([sys.executable, "-m", "decisions", "goal", "wait", waited, "--on", on,
                                       "--timeout", "5"], env=env | {"DECISIONS_ACTOR": "claude-code"}, cwd=work,
                                      stdout=subprocess.PIPE, text=True)
            time.sleep(0.5)
            agree(waited)
            self.assertTrue(settled(waited))
            self.assertEqual((goal(waited)["steward_state"]["status"], len(lines())), (status, 3 + n))
            waiter.kill(); waiter.wait(); waiter.stdout.close()
        self.assertTrue(lines()[3].startswith("sess-w|agreed|"))
        for n in range(1, 5):
            seq = self.call("POST", f"/api/goals/{other}/proof/ready", {}, expect=200)["proof"]["run"]["seq"]
            self.call("POST", f"/api/goals/{other}/proof/events", {"status": "failed", "request_seq": seq, "exit_code": 2},
                      actor="ci-resumer", expect=201)
            self.assertTrue(settled(other))
            self.assertEqual((goal(other)["steward_state"]["status"], len(lines())),
                             ("finished" if n <= 3 else "capped", 4 + min(n, 3)), n)
        self.assertIn("failure 3 of 3 in a row. After this one you won't be resumed again", lines()[-1])
        self.assertTrue(lines()[-1].startswith("sess-e|failed|"))

        # And a session on another machine is that machine's business.
        theirs = self.goal("Theirs")["id"]
        self.call("PUT", f"/api/goals/{theirs}/proof", {
            "success": "x", "command": "x", "machine": "mb", "cwd": work,
            "steward": {"session_id": "sess-t", "cwd": work, "agent": "claude-code", "machine": "desktop"}}, expect=200)
        agree(theirs)
        self.call("POST", f"/api/goals/{theirs}/proof/ready", {}, expect=200)
        for _ in range(100):
            if goal(theirs)["proof"]["run"]["status"] == "failed":
                break
            time.sleep(0.1)
        time.sleep(0.5)
        resumer.terminate(); resumer.wait()
        self.assertEqual((goal(theirs)["proof"]["run"]["status"], goal(theirs)["steward_state"]["status"]),
                         ("failed", "pending"))
        self.assertEqual(len(lines()), 7)

    def test_cli_goals_map_and_insights(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True)
        vision = run("goal", "create", "Vision", "-q").stdout.strip()
        # A page's link works wherever its ID does.
        sub = run("goal", "create", "Subgoal", "--serves", f"{self.base}/g/{vision}", "-q").stdout.strip()
        self.assertEqual(self.call("GET", f"/api/goals/{sub}")["serves"][0]["goal"], vision)
        self.assertIn("Subgoal", run("goal", "get", f"{self.base}/g/{sub}/").stdout)
        did = run("create", "--title", "Which?", "-o", "a", "-o", "b", "--goal", f"{self.base}/g/{sub}", "-q",
                  "--no-resume").stdout.strip()
        self.assertIn("Which?", run("get", f"{self.base}/d/{did}?x=1").stdout)
        self.assertEqual(self.call("GET", f"/api/decisions/{did}")["goals"][0]["goal"], sub)
        link, deps = f"{self.base}/d/{did}", lambda x: self.call("GET", f"/api/decisions/{x}")["depends_on"]
        on = run("create", "--title", "Then?", "-o", "a", "--depends-on", f"{link}=1", "-q", "--no-resume").stdout.strip()
        self.assertEqual([(x["decision"], x["when"]) for x in deps(on)], [(did, ["1"])])
        run("edit", on, "--drop-depends-on", link)
        self.assertEqual(deps(on), [])
        run("edit", on, "--depends-on", link)
        self.assertEqual([(x["decision"], x["when"]) for x in deps(on)], [(did, None)])
        self.assertIn(f"toward {sub} [active] Subgoal", run("get", did).stdout)
        tree = run("goal", "list").stdout.splitlines()
        self.assertTrue(tree[0].strip().startswith(f"{vision}  active"), tree)
        self.assertTrue(tree[1].startswith("    ") and "Subgoal  (1 decision, 1 open)" in tree[1], tree)
        self.assertIn(f"decision {did} [open] Which?", run("goal", "get", sub).stdout)
        self.assertIn(f"toward {sub}", run("map", "--focus", did).stdout)
        run("goal", "set", sub, "--tags", "tech")
        self.assertIn(did, run("map", "--tag", "tech").stdout)
        self.assertNotIn(did, run("map", "--tag", "business").stdout)
        out = run("goal", "set", sub, "--status", "abandoned", "--note", "nope")
        self.assertEqual(json.loads(out.stdout)["status"], "abandoned", out.stderr)
        self.assertIn("1 decision went into it  — nope", run("insights").stdout)
        std = run("goal", "create", "Keep it up", "--kind", "standard", "-q").stdout.strip()
        self.assertIn(f"{std}  active    Keep it up  (unchecked)", run("map").stdout)

    def test_issues_record_where_a_decision_is_acted_on(self):
        d = self.create(issues=["https://linear.app/acme/issue/LIN-42/cache-search"])
        self.assertEqual(d["issues"], [{"url": "https://linear.app/acme/issue/LIN-42/cache-search", "key": "LIN-42"}])
        did = d["id"]
        self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["1"]}, expect=200)
        keys = lambda urls: [i["key"] for i in self.call("PATCH", f"/api/decisions/{did}", {"issues": urls})["issues"]]
        self.assertEqual(keys([
            "https://acme.atlassian.net/browse/OPS-7",
            "https://acme.atlassian.net/jira/software/projects/OPS/boards/1?selectedIssue=OPS-8",
            "https://github.com/ArvidSU/decide/issues/12",
            "https://github.com/ArvidSU/decide/pull/13",
            "https://gitlab.com/acme/api/-/merge_requests/5",
            "https://gitlab.com/acme/api/-/work_items/6",
            "https://github.com/acme/UTF-8/issues/3",
            {"url": "https://tracker.example/t/991", "key": "Ticket 991"},
            "https://tracker.example/t/992",
            "https://github.com/ArvidSU/decide/issues/12",  # the same issue twice counts once
        ]), ["OPS-7", "OPS-8", "decide#12", "decide#13", "api!5", "api#6", "UTF-8#3", "Ticket 991",
              "tracker.example"])
        for bad in (["javascript:alert(1)"], [{"key": "LIN-1"}], "https://linear.app/x"):
            self.call("PATCH", f"/api/decisions/{did}", {"issues": bad}, expect=400)
        # Linking one is a logged change, and doesn't reopen or otherwise touch the decision.
        d = self.call("GET", f"/api/decisions/{did}")
        self.assertEqual(d["status"], "resolved")
        changes = [e for e in self.call("GET", f"/api/decisions/{did}/events")["events"] if e["type"] == "decision.updated"]
        self.assertEqual(changes[-1]["data"]["changes"]["issues"][1], d["issues"])
        self.assertIn("**Acted on in:** [OPS-7](https://acme.atlassian.net/browse/OPS-7)",
                      self.call("GET", f"/api/decisions/{did}/markdown"))
        self.assertEqual(self.call("GET", "/api/decisions?status=resolved")["decisions"][0]["issues"], d["issues"])

    def test_cli_issue(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True)
        did = run("create", "--title", "Which?", "-o", "a", "--issue", "https://linear.app/a/issue/LIN-1",
                  "-q", "--no-resume").stdout.strip()
        out = run("issue", did, "https://github.com/o/r/issues/4", "--key", "GH-4")
        self.assertEqual(out.stdout.split("\n")[:2], ["LIN-1  https://linear.app/a/issue/LIN-1",
                                                      "GH-4  https://github.com/o/r/issues/4"], out.stderr)
        self.assertIn("acted on in GH-4: https://github.com/o/r/issues/4", run("get", did).stdout)
        run("issue", did, "LIN-1", "--remove")
        self.assertEqual([i["key"] for i in self.call("GET", f"/api/decisions/{did}")["issues"]], ["GH-4"])
        self.assertNotEqual(run("issue", did, "LIN-1", "--remove").returncode, 0)
        # A goal's id (or a decision's, for a goal) says which command takes it.
        self.assertIn("use `decide goal issue`", run("issue", "G-1", "https://x.example/1").stderr)
        self.assertIn("use `decide issue`", run("goal", "issue", did, "https://x.example/1").stderr)

    def test_decide_create_and_edit_set_a_decisions_tags(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_ACTOR": "agent"}
        env.pop("CLAUDE_CODE_SESSION_ID", None)
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True, timeout=30)
        tags = lambda: self.call("GET", f"/api/decisions/{did}")["tags"]
        out = run("create", "--title", "Patch it?", "-o", "yes", "--tag", "vuln", "--tag", "security", "-q", "--no-resume")
        self.assertEqual(out.returncode, 0, out.stderr)
        did = out.stdout.strip()
        self.assertEqual(tags(), ["vuln", "security"])
        self.assertIn(did, run("list", "--tag", "vuln").stdout)
        self.assertIn("--tag TAG", run("create", "--help").stdout)
        # With --json, the flag's tags are added to the body's.
        with open(os.path.join(self.tmp, "body.json"), "w") as f:
            json.dump({"title": "Other?", "options": [{"label": "a"}], "tags": ["vuln", "infra"]}, f)
        other = run("create", "--json", "body.json", "--tag", "security", "--tag", "vuln", "-q", "--no-resume").stdout.strip()
        self.assertEqual(self.call("GET", f"/api/decisions/{other}")["tags"], ["vuln", "infra", "security"])
        # Afterwards, on a closed one too: one is added besides those it has, or removed.
        self.call("POST", f"/api/decisions/{did}/cancel", {"note": "moot"})
        out = run("edit", did, "--tag", "urgent", "--tag", "vuln", "--drop-tag", "security")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(tags(), ["vuln", "urgent"])
        changed = [e for e in self.call("GET", f"/api/decisions/{did}/events")["events"] if e["type"] == "decision.updated"]
        self.assertEqual(changed[-1]["data"]["changes"], {"tags": [["vuln", "security"], ["vuln", "urgent"]]})
        out = run("edit", did, "--drop-tag", "nope")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn(f"{did} has no tag nope; it has vuln, urgent", out.stderr)
        self.assertEqual(tags(), ["vuln", "urgent"])

    def test_decide_edit_links_a_decision_to_goals(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_ACTOR": "agent"}
        env.pop("CLAUDE_CODE_SESSION_ID", None)
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True, timeout=30)
        goals = lambda: [g["goal"] for g in self.call("GET", f"/api/decisions/{did}")["goals"]]
        g1, g2, g3 = (self.call("POST", "/api/goals", {"title": t})["id"] for t in ("Old", "Release", "Other"))
        did = self.create(goals=[g1])["id"]
        # A goal is often created after its decisions: a decided one is linked too, besides the goals it has.
        self.call("POST", f"/api/decisions/{did}/cancel", {"note": "moot"})
        out = run("edit", did, "--goal", g2, "--goal", g3.lower().replace("-", ""), "--goal", g1)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(f"toward {g2}", out.stdout)
        self.assertEqual(goals(), [g1, g2, g3])
        self.assertIn(did, [d["decision"] for d in self.call("GET", f"/api/goals/{g2}")["decisions"]])
        changed = [e for e in self.call("GET", f"/api/decisions/{did}/events")["events"] if e["type"] == "decision.updated"]
        self.assertEqual(changed[-1]["data"]["changes"], {"goals": [[g1], [g1, g2, g3]]})
        self.assertEqual(run("edit", did, "--drop-goal", g1, "--goal", g1).returncode, 0)
        self.assertEqual(goals(), [g2, g3, g1])
        self.assertEqual(run("edit", did, "--drop-goal", g3).returncode, 0)
        self.assertEqual(goals(), [g2, g1])
        # A goal's page link names it too, to link and to unlink.
        link = f"{self.base}/g/{g3}"
        self.assertEqual(run("edit", did, "--goal", link).returncode, 0)
        self.assertEqual(goals(), [g2, g1, g3])
        out = run("edit", did, "--drop-goal", link)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(goals(), [g2, g1])
        # Nothing changes when a goal to drop isn't linked, or one to link doesn't exist.
        out = run("edit", did, "--drop-goal", g3, "--goal", g3)
        self.assertIn(f"{did} isn't linked to {g3}", out.stderr)
        out = run("edit", did, "--goal", "G-999")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("no goal G-999", out.stderr)
        self.assertEqual(goals(), [g2, g1])

    def test_cli_edit(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_SESSION_ID": "sess-1",
                            "DECISIONS_AGENT": "claude", "DECISIONS_MACHINE": "mb"}
        run = lambda *a, cwd=self.tmp: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=cwd,
                                                      capture_output=True, text=True)
        project, scratch = (os.path.realpath(tempfile.mkdtemp(dir=self.tmp)) for _ in range(2))
        # Created from a scratch folder: --cwd says where the session's project is.
        did = run("create", "--title", "Which?", "-o", "a", "-q", "--cwd", project, cwd=scratch).stdout.strip()
        get = lambda: self.call("GET", f"/api/decisions/{did}")
        self.assertEqual(get()["resume"]["cwd"], project)
        # Without it, the folder the command ran in is recorded, and `decide edit --cwd` corrects that.
        did = run("create", "--title", "Which?", "-o", "a", "-q", cwd=scratch).stdout.strip()
        self.assertEqual(get()["resume"]["cwd"], scratch)
        out = run("edit", did, "--cwd", project, "--due", "9d", "--title", "Which one?")
        self.assertIn(f"resumes claude session sess-1 on mb in {project}", out.stdout, out.stderr)
        d = get()
        self.assertEqual((d["title"], d["resume"]["cwd"], d["resume"]["session_id"]), ("Which one?", project, "sess-1"))
        self.assertGreater(d["due_at"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 8 * 86400)))
        changed = [e for e in self.call("GET", f"/api/decisions/{did}/events")["events"] if e["type"] == "decision.updated"]
        self.assertEqual(set(changed[-1]["data"]["changes"]), {"title", "due_at", "resume"})
        # Another session takes it over, or nobody does.
        run("edit", did, "--session", "sess-2", "--agent", "codex", cwd=project)
        self.assertEqual(get()["resume"], {"session_id": "sess-2", "cwd": project, "agent": "codex", "machine": "mb"})
        run("edit", did, "--no-resume")
        self.assertIsNone(get()["resume"])
        for bad in (["edit", did], ["edit", did, "--cwd", os.path.join(self.tmp, "missing")]):
            out = run(*bad)
            self.assertNotEqual(out.returncode, 0)
            self.assertIn("error:", out.stderr)

    def test_issues_link_at_any_status(self):
        d = self.create()
        d = self.call("PATCH", f"/api/decisions/{d['id']}", {"issues": ["https://linear.app/a/issue/LIN-5"]})
        self.assertEqual((d["status"], [i["key"] for i in d["issues"]]), ("open", ["LIN-5"]))

    def test_issues_record_where_a_goal_is_worked_on(self):
        g = self.goal("Ship search", issues=["https://linear.app/acme/issue/LIN-40/search"])
        self.assertEqual(g["issues"], [{"url": "https://linear.app/acme/issue/LIN-40/search", "key": "LIN-40"}])
        gid = g["id"]
        for status in ("achieved", "active", "abandoned"):
            self.call("PATCH", f"/api/goals/{gid}", {"status": status})
            urls = [*[i["url"] for i in g["issues"]], f"https://github.com/o/r/issues/{len(g['issues'])}"]
            g = self.call("PATCH", f"/api/goals/{gid}", {"issues": urls})
            self.assertEqual(g["status"], status)
        self.assertEqual([i["key"] for i in g["issues"]], ["LIN-40", "r#1", "r#2", "r#3"])
        g = self.call("PATCH", f"/api/goals/{gid}", {"issues": [{"url": "https://tracker.example/t/1", "key": "T1"}]})
        self.assertEqual(g["issues"], [{"url": "https://tracker.example/t/1", "key": "T1"}])
        for bad in (["javascript:alert(1)"], [{"key": "LIN-1"}], "https://linear.app/x"):
            self.call("PATCH", f"/api/goals/{gid}", {"issues": bad}, expect=400)
        self.call("POST", "/api/goals", {"title": "x", "issues": ["nope"]}, expect=400)
        # Each change is a logged `goal.updated`; setting the same list again is not.
        self.call("PATCH", f"/api/goals/{gid}", {"issues": g["issues"]})
        changes = [e["data"]["changes"] for e in self.call("GET", f"/api/goals/{gid}/events")["events"]
                   if e["type"] == "goal.updated"]
        self.assertEqual(len(changes), 4)
        self.assertEqual(changes[-1]["issues"][1], g["issues"])
        listed = {x["id"]: x for x in self.call("GET", "/api/goals?status=all")["goals"]}
        self.assertEqual(listed[gid]["issues"], g["issues"])

    def test_cli_cancel_and_reopen(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True)
        a, b, c = (run("create", "--title", t, "-o", "x", "-q", "--no-resume").stdout.strip() for t in "abc")
        get = lambda did: self.call("GET", f"/api/decisions/{did}")
        self.assertIsNone(get(a)["closed"])
        # A note is required, and a decided one isn't cancelled: that would throw the choice away. Nothing is.
        self.assertNotEqual(run("cancel", a).returncode, 0)
        self.call("POST", f"/api/decisions/{c}/resolve",
                  {"selected": [get(c)["options"][0]["id"]], "note": "fine"}, expect=200)
        out = run("cancel", a, c, "--note", "false alarm")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn(f"{c} is resolved", out.stderr)
        self.assertEqual(get(a)["status"], "open")
        closed = get(c)["closed"]
        self.assertEqual((closed["status"], closed["note"], closed["at"]), ("resolved", "fine", get(c)["resolved_at"]))
        # Several at once, each with the note; `decide get` reads it back with who and when.
        out = run("cancel", a, f"{self.base}/d/{b}", "--note", "Closed at the user's request: false alarm")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.count("[cancelled]"), 2)
        for did in (a, b):
            d = get(did)
            self.assertEqual((d["status"], d["closed"]["status"], d["closed"]["note"]),
                             ("cancelled", "cancelled", "Closed at the user's request: false alarm"))
            ev = [e for e in self.call("GET", f"/api/decisions/{did}/events")["events"] if e["type"] == "decision.cancelled"]
            self.assertEqual((d["closed"]["by"], d["closed"]["at"]), (ev[-1]["actor"], ev[-1]["ts"]))
        shown = run("get", a).stdout
        self.assertIn(f"cancelled by {get(a)['closed']['by']} ", shown)
        self.assertIn("— Closed at the user's request: false alarm", shown)
        # Reopening undoes it; an open one can't be reopened.
        out = run("reopen", a, "--note", "it was real after all")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("[open]", out.stdout)
        self.assertEqual((get(a)["status"], get(a)["closed"]), ("open", None))
        ev = self.call("GET", f"/api/decisions/{a}/events")["events"][-1]
        self.assertEqual((ev["type"], ev["data"]["note"]), ("decision.reopened", "it was real after all"))
        out = run("reopen", a, b)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn(f"{a} is open already", out.stderr)
        self.assertEqual(get(b)["status"], "cancelled")
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_cli_create_says_what_is_wrong_with_its_input(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", "create", "--no-resume", *a], env=env,
                                        cwd=self.tmp, capture_output=True, text=True)
        with open(os.path.join(self.tmp, "bad.json"), "w") as f:
            f.write('{"title":')
        with open(os.path.join(self.tmp, "list.json"), "w") as f:
            f.write("[1]")
        for args, says in ((("--json", "missing.json"), "No such file"), (("--json", "bad.json"), "request body as JSON"),
                           (("--json", "list.json"), "JSON object"), (("--title", "t", "--meta", "x"), "takes KEY=VALUE")):
            out = run(*args)
            self.assertNotEqual(out.returncode, 0)
            self.assertIn(says, out.stderr)
            self.assertNotIn("Traceback", out.stderr)
            if args[0] == "--json" and says != "JSON object":
                fill = subprocess.run([sys.executable, "-m", "decisions", "fill", "D-1", *args], env=env, cwd=self.tmp,
                                      capture_output=True, text=True)
                self.assertIn(f"error: --json {args[1]}", fill.stderr)
                self.assertNotIn("Traceback", fill.stderr)
        out = run("--title", "t", "--meta", "a=1=2", "-q")
        self.assertEqual(self.call("GET", f"/api/decisions/{out.stdout.strip()}")["metadata"], {"a": "1=2"})

    def test_cli_goal_issue(self):
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT}
        run = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                        capture_output=True, text=True)
        gid = run("goal", "create", "Ship it", "--issue", "https://linear.app/a/issue/LIN-1", "-q").stdout.strip()
        out = run("goal", "issue", gid, "https://github.com/o/r/issues/4", "--key", "GH-4")
        self.assertEqual(out.stdout.split("\n")[:2], ["LIN-1  https://linear.app/a/issue/LIN-1",
                                                      "GH-4  https://github.com/o/r/issues/4"], out.stderr)
        self.assertIn("acted on in GH-4: https://github.com/o/r/issues/4", run("goal", "get", gid).stdout)
        run("goal", "issue", gid, "LIN-1", "--remove")
        self.assertEqual([i["key"] for i in self.call("GET", f"/api/goals/{gid}")["issues"]], ["GH-4"])
        self.assertNotEqual(run("goal", "issue", gid, "LIN-1", "--remove").returncode, 0)

    # ---------------------------------------------------------------- feedback

    def test_feedback_is_sent_listed_and_closed(self):
        session = {"session_id": "sess-9", "agent": "claude-code", "machine": "mb", "cwd": "/work"}
        self.call("POST", "/api/feedback", {"kind": "rant", "title": "x"}, expect=400)
        self.call("POST", "/api/feedback", {"kind": "bug"}, expect=400)
        self.call("POST", "/api/feedback", {"kind": "bug", "title": "x", "session": {"agent": "a"}}, expect=400)
        f = self.call("POST", "/api/feedback", {"kind": "bug", "title": "wait exits 0 on a timeout",
                                                "body": "Expected **124**.", "session": session | {"prompt": "p"}},
                      expect=201)
        self.assertEqual((f["id"], f["kind"], f["status"], f["actor"], f["session"], f["space"]),
                         ("F-1", "bug", "open", "agent", session, "default"))
        self.assertTrue(f["url"].endswith("/feedback#F-1"))
        self.call("POST", "/api/feedback", {"kind": "feature", "title": "Compare two options"}, expect=201)
        listed = lambda q="": [x["id"] for x in self.call("GET", f"/api/feedback{q}")["feedback"]]
        self.assertEqual(listed(), ["F-2", "F-1"])
        self.assertEqual(self.call("GET", "/api/feedback/f-1")["body"], "Expected **124**.")
        self.call("GET", "/api/feedback/F-7", expect=404)
        self.call("PATCH", "/api/feedback/F-1", {"status": "fixed"}, expect=400)
        self.assertEqual(self.call("PATCH", "/api/feedback/F-2", {"status": "reported"}, actor="me")["status"], "reported")
        self.assertEqual(listed("?status=reported"), ["F-2"])
        self.call("PATCH", "/api/feedback/F-2", {"status": "open"}, actor="me", expect=200)
        self.assertIn("/issues/new", self.call("GET", "/api/config")["feedback_issues_url"])
        done = self.call("PATCH", "/api/feedback/F-1", {"status": "done", "note": "Fixed in abc123"}, actor="me",
                         expect=200)
        self.assertEqual((done["status"], done["status_note"]), ("done", "Fixed in abc123"))
        self.call("PATCH", "/api/feedback/F-1", {"status": "done", "note": "Fixed in abc123"}, actor="me")  # no change
        self.assertEqual((listed("?status=open"), listed("?status=done")), (["F-2"], ["F-1"]))
        events = [e for e in self.call("GET", "/api/events?limit=500")["events"] if e["type"].startswith("feedback.")]
        self.assertEqual([(e["type"], e["actor"]) for e in events],
                         [("feedback.sent", "agent"), ("feedback.sent", "agent"), *[("feedback.updated", "me")] * 3])
        self.assertEqual(events[0]["data"]["feedback"]["title"], "wait exits 0 on a timeout")
        self.assertEqual(events[4]["data"], {"id": "F-1", "status": ["open", "done"], "note": "Fixed in abc123"})
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

        # The CLI records the agent session it runs in.
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        env = os.environ | {"DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "CLAUDE_CODE_SESSION_ID": "sess-cli",
                            "DECISIONS_MACHINE": "mb"}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", "feedback", *a], env=env, cwd=work,
                                           capture_output=True, text=True)
        sent = decide("send", "Say which space", "--kind", "improvement", "--body", "The error lists them.")
        self.assertIn("F-3 sent", sent.stdout, sent.stderr)
        got = self.call("GET", "/api/feedback/F-3")
        self.assertEqual((got["actor"], got["session"]["session_id"], got["session"]["agent"], got["session"]["machine"]),
                         ("claude-code", "sess-cli", "claude-code", "mb"))
        self.assertEqual(decide("send", "x", "--kind", "rant").returncode, 2)
        out = decide("list").stdout
        self.assertIn("F-3", out)
        self.assertIn("Say which space", out)
        self.assertNotIn("F-1", out)
        self.assertIn("The error lists them.", decide("get", "F-3").stdout)
        self.assertIn("dismissed", decide("set", "F-3", "--status", "dismissed", "--note", "by design").stdout)
        self.assertEqual(self.call("GET", "/api/feedback/F-3")["status_note"], "by design")
        # A body that can't be read is an error that says what to do, noted like any failed command.
        unread = decide("send", "x", "--kind", "bug", "--body-file", "missing.md")
        self.assertEqual(unread.returncode, 1)
        self.assertIn("--body", unread.stderr)
        self.assertNotIn("Traceback", unread.stderr)
        # The session's history has what became of its feedback, and `decide session` says which piece.
        self.call("POST", "/api/feedback", {"kind": "bug", "title": "someone else's"}, expect=201)
        self.call("PATCH", "/api/feedback/F-4", {"status": "done"}, actor="me")
        history = self.call("GET", "/api/sessions/sess-cli")["history"]
        self.assertEqual([(e["type"], e["actor"]) for e in history],
                         [("feedback.updated", "claude-code"), ("feedback.sent", "claude-code")])
        shown = subprocess.run([sys.executable, "-m", "decisions", "session"], env=env, cwd=work,
                               capture_output=True, text=True)
        self.assertEqual([ln.split()[2:4] for ln in shown.stdout.split("newest first:\n")[1].splitlines()],
                         [["F-3", "feedback.updated"], ["F-3", "feedback.sent"]], shown.stderr)

    def test_a_session_is_due_for_feedback_once_everything_it_waited_on_has_happened(self):
        from unittest import mock
        from decisions import store as st
        session = lambda sid, machine="mb": {"session_id": sid, "agent": "claude-code", "machine": machine, "cwd": "/w"}
        due = lambda machine="mb": self.call("GET", f"/api/feedback/due?machine={machine}")["sessions"]
        d1 = self.create(resume=session("s1"))["id"]
        d2 = self.create(resume=session("s1"))["id"]
        d3 = self.create(resume=session("s2"))["id"]
        d4 = self.create(resume=session("s3", "other"))["id"]
        gid = self.goal("Ship it")["id"]
        self.call("PUT", f"/api/goals/{gid}/proof", {"success": "released", "command": "./prove.sh", "machine": "mb",
                                                     "steward": session("s1")}, expect=200)
        with mock.patch.object(st, "FEEDBACK_QUIET", 0):
            self.assertEqual(due(), [])
            # Decided, but the session hasn't heard yet.
            for did in (d1, d3, d4):
                self.call("POST", f"/api/decisions/{did}/resolve", {"selected": ["1"]}, actor="me", expect=200)
            self.assertEqual(due(), [])
            for did in (d1, d3, d4):
                self.call("POST", f"/api/decisions/{did}/resume-events", {"status": "started"}, expect=201)
            self.assertEqual(due(), [])
            for did in (d1, d3, d4):
                self.call("POST", f"/api/decisions/{did}/resume-events", {"status": "finished"}, expect=201)
            # s2 has nothing left; s1 still waits on a decision and a goal; s3 lives on another machine.
            self.assertEqual(due(), [session("s2") | {"space": "default", "about": [d3]}])
            self.assertEqual([s["session_id"] for s in due("other")], ["s3"])
            self.call("POST", f"/api/decisions/{d2}/cancel", {}, actor="me", expect=200)
            self.assertEqual([s["session_id"] for s in due()], ["s2"])
            self.call("PATCH", f"/api/goals/{gid}", {"status": "abandoned"}, actor="me", expect=200)
            self.assertEqual({s["session_id"]: s["about"] for s in due()}, {"s2": [d3], "s1": [d1, d2, gid]})
            # Reopening a decision makes its session wait again.
            self.call("POST", f"/api/decisions/{d2}/reopen", {}, actor="me", expect=200)
            self.assertEqual([s["session_id"] for s in due()], ["s2"])
            self.call("POST", f"/api/decisions/{d2}/cancel", {}, actor="me", expect=200)
            # A session that sent feedback by itself isn't asked.
            self.call("POST", "/api/feedback", {"kind": "bug", "title": "x", "session": session("s1")}, expect=201)
            self.assertEqual([s["session_id"] for s in due()], ["s2"])
            # Only what just finished, and not before it has been quiet for a while.
            with mock.patch.object(st, "FEEDBACK_WINDOW", 0):
                self.assertEqual(due(), [])
            with mock.patch.object(st, "FEEDBACK_QUIET", 600):
                self.assertEqual(due(), [])

            # Each session is asked once: the first resumer to report claims it.
            ask = lambda status, expect, **kw: self.call("POST", "/api/feedback/asks",
                                                         {"status": status, "session_id": "s2"} | kw, actor="resumer", expect=expect)
            ask("finished", 404)
            ask("started", 400)
            ask("asked", 400)
            bumps = [{"ts": "2026-11-12T10:00:00Z", "command": "decide get D-99", "error": "error: 404 no decision D-99"}]
            asked = ask("started", 201, agent="claude-code", machine="mb", about=[d3], bumps=bumps, log="/tmp/x.log")
            self.assertEqual((asked["status"], asked["about"], asked["finished_at"], asked["bumps"]),
                             ("started", [d3], None, bumps))
            ask("started", 409, agent="claude-code", machine="mb")
            self.assertEqual(due(), [])
            self.assertEqual(ask("finished", 201, exit_code=0)["status"], "finished")
        self.assertEqual([a["session_id"] for a in self.call("GET", "/api/feedback")["asks"]], ["s2"])
        events = [e for e in self.call("GET", "/api/events?limit=500")["events"] if e["type"].startswith("feedback.ask")]
        self.assertEqual([e["type"] for e in events], ["feedback.asked", "feedback.ask_finished"])
        self.assertEqual(events[0]["data"], {"session_id": "s2", "agent": "claude-code", "machine": "mb",
                                             "about": [d3], "bumps": bumps, "log": "/tmp/x.log"})
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])

    def test_resumer_asks_a_finished_session_about_the_commands_that_failed_in_it(self):
        from unittest import mock
        from decisions import agents, store as st
        self.assertIn("--fork-session", agents.feedback_command("claude-code"))
        self.assertIn("exec fork", agents.feedback_command("codex"))
        self.assertIsNone(agents.feedback_command("gemini"))
        work, state = os.path.join(self.tmp, "work"), os.path.join(self.tmp, "state")
        os.makedirs(work)
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "DECISIONS_SESSION_ID")} | {
            "DECISIONS_URL": self.base, "PYTHONPATH": ROOT, "DECISIONS_MACHINE": "mb", "DECISIONS_STATE_DIR": state}
        session = {"session_id": "sess/fb", "agent": "claude-code", "machine": "mb", "cwd": work}
        did = self.create(resume=session)["id"]
        self.call("POST", f"/api/decisions/{did}/cancel", {}, actor="me", expect=200)
        asks = lambda: self.call("GET", "/api/feedback")["asks"]
        # What the fork sends counts as the session's: the command is run as if inside it.
        command = (f'claude-code={sys.executable} -m decisions feedback send "from $RESUME_SESSION_ID in $PWD" '
                   f'--kind improvement --body "$RESUME_PROMPT"')
        start = lambda *flags: subprocess.Popen(
            [sys.executable, "-m", "decisions", "resumer", "run", "--feedback-command", command, *flags],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

        def nobody_is_asked(*flags):
            resumer = start(*flags)
            self.assertEqual(resumer.stdout.readline()[:10], "[resumer] ")
            time.sleep(1)
            resumer.terminate(); resumer.wait()
            self.assertEqual(asks(), [])

        decide = lambda *a, **e: subprocess.run([sys.executable, "-m", "decisions", *a], env=env | e, cwd=work,
                                                capture_output=True, text=True).returncode
        inside = {"CLAUDE_CODE_SESSION_ID": "sess/fb"}
        with mock.patch.object(st, "FEEDBACK_QUIET", 0):
            nobody_is_asked()  # the machine isn't opted in
            # Commands that work, answer with an exit code, or fail outside the session leave no trace.
            self.assertEqual(decide("get", did, **inside), 0)
            self.assertEqual(decide("wait", did, "--on", "decision.reopened", "--timeout", "0.2", **inside), 124)
            self.assertEqual(decide("get", "D-999"), 1)
            self.assertFalse(os.path.exists(os.path.join(state, "bumps")))
            nobody_is_asked("--feedback")  # nothing failed in the session
            self.assertEqual(decide("get", "D-999", **inside), 1)
            self.assertEqual(decide("fill", did, "--jsn", "x y.json", **inside), 2)
            self.assertEqual(os.listdir(os.path.join(state, "bumps")), ["sess_fb.jsonl"])
            resumer = start("--feedback")
            done = next((True for _ in range(100) if [a["status"] for a in asks()] == ["finished"] or time.sleep(0.1)),
                        False)
            resumer.terminate(); resumer.wait()
        self.assertTrue(done, resumer.stdout.read())
        bumps = asks()[0]["bumps"]
        self.assertEqual([(b["command"], b["error"]) for b in bumps],
                         [("decide get D-999", "error: 404 no decision D-999"),
                          (f"decide fill {did} --jsn 'x y.json'", "usage error: unrecognized arguments: --jsn x y.json")])
        sent = self.call("GET", "/api/feedback")["feedback"]
        self.assertEqual(len(sent), 1)
        self.assertEqual((sent[0]["session"]["session_id"], sent[0]["actor"]), ("sess/fb", "claude-code"))
        self.assertIn("from sess/fb in ", sent[0]["title"])
        self.assertIn(os.path.basename(work), sent[0]["title"])
        self.assertIn(f"has happened ({did}), and 2 `decide` commands failed", sent[0]["body"])
        self.assertIn("1. `decide get D-999`\n   error: 404 no decision D-999", sent[0]["body"])
        self.assertIn("decide feedback send", sent[0]["body"])


class RemoteTest(unittest.TestCase):
    """The server on one machine, agents on others: token auth, installing from the server, connect."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = Config(port=0, db=os.path.join(self.tmp, "t.db"), token="s3cret")
        self.httpd, self.store, self.dispatcher = make_server(self.cfg)
        self.cfg.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.cfg.port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as r:
            return r.read()

    def test_refuses_network_without_token(self):
        from decisions.server import serve
        with self.assertRaises(SystemExit) as ctx:
            serve(Config(host="0.0.0.0", port=0, db=os.path.join(self.tmp, "x.db")))
        self.assertIn("without a token", str(ctx.exception))

    def test_install_assets_are_public_and_the_wheel_installs(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/decisions")
        self.assertEqual(ctx.exception.code, 401)
        script = self.get("/install.sh").decode()
        self.assertIn(f'SERVER="{self.base}"', script)
        name = script.split('WHEEL="$SERVER/install/', 1)[1].split('"', 1)[0]
        self.assertRegex(name, r"^decisions-0\.1\.0\+[0-9a-f]{10}-py3-none-any\.whl$")
        whl = os.path.join(self.tmp, name)
        with open(whl, "wb") as fh:
            fh.write(self.get(f"/install/{name}"))
        with zipfile.ZipFile(whl) as archive:
            license_path = next(p for p in archive.namelist() if p.endswith("/licenses/LICENSE"))
            self.assertIn(b"MIT License", archive.read(license_path))
        self.assertIn(b"name: decisions", self.get("/install/SKILL.md"))
        target = os.path.join(self.tmp, "site")
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-deps", "--no-index",
                        "--target", target, whl], check=True)
        self.assertTrue(os.path.exists(os.path.join(target, "decisions", "skill", "SKILL.md")))
        self.assertTrue(os.path.exists(os.path.join(target, "decisions", "static", "app.js")))
        ver = subprocess.run([sys.executable, "-m", "decisions", "--version"], capture_output=True, text=True,
                             cwd=self.tmp, env=os.environ | {"PYTHONPATH": target}, check=True)
        self.assertEqual(ver.stdout.strip(), "decide 0.1.0")

    def test_a_server_closes_the_feedback_its_code_addresses(self):
        """Feedback has an id that's the same everywhere (uid). Code lists the ones it addresses in
        decisions/fixed.txt, and a server that starts with that code marks its own done, once."""
        import io
        from pathlib import Path
        from unittest import mock
        from decisions import dist
        store = self.store
        sent = [store.send_feedback({"kind": "bug", "title": f"bug {n}"}, "agent") for n in range(1, 6)]
        uid = {f["id"]: f["uid"] for f in sent}
        self.assertEqual(len(set(uid.values())), 5)
        self.assertRegex(uid["F-1"], r"^fb-[0-9a-f]{10}$")
        req = urllib.request.Request(f"{self.base}/api/feedback/{uid['F-2']}", headers={"Authorization": "Bearer s3cret"})
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(json.loads(r.read())["id"], "F-2")
        store.update_feedback(uid["F-3"].upper(), {"status": "dismissed", "note": "not ours"}, "me")
        store.update_feedback("F-4", {"status": "reported"}, "me")
        for listed in dist.fixed():  # the comments in the file aren't ids
            self.assertRegex(listed, r"^fb-[0-9a-f]{10}$")
        self.assertIn("decisions/fixed.txt", zipfile.ZipFile(io.BytesIO(dist.wheel()[1])).namelist())
        listed = os.path.join(self.tmp, "fixed.txt")
        with open(listed, "w") as fh:
            fh.write(f"# what this code addresses\n\n{uid['F-1']}  errors say what to do #1\n{uid['F-3']} x\n"
                     f"{uid['F-4'].upper()}\nfb-0000000000 someone else's\n")
        with mock.patch.object(dist, "FIXED", Path(listed)):
            fixed = dist.fixed()
        self.assertEqual(fixed, {uid["F-1"]: "errors say what to do #1", uid["F-3"]: "x", uid["F-4"]: "",
                                 "fb-0000000000": "someone else's"})
        commit = {"hash": "abc1234" + "0" * 33, "date": "2026-01-02T03:04:05+00:00", "subject": "s", "dirty": False}
        self.assertEqual([f["id"] for f in store.close_fixed_feedback(fixed, commit)], ["F-1", "F-4"])
        got = {f["id"]: (f["status"], f["status_note"]) for f in store.list_feedback("all")["feedback"]}
        self.assertEqual(got, {"F-1": ("done", "Addressed by the update to abc1234: errors say what to do #1"),
                               "F-2": ("open", ""), "F-3": ("dismissed", "not ours"),
                               "F-4": ("done", "Addressed by the update to abc1234."), "F-5": ("open", "")})
        events = [e for e in store.events(types=["feedback.updated"]) if e["actor"] == "update"]
        self.assertEqual([(e["data"]["id"], e["data"]["status"]) for e in events],
                         [("F-1", ["open", "done"]), ("F-4", ["reported", "done"])])
        # Opened again by a person: the next start leaves it open.
        store.update_feedback("F-1", {"status": "open", "note": "still happens"}, "me")
        self.assertEqual(store.close_fixed_feedback(fixed, None), [])
        self.assertEqual(store.get_feedback("F-1")["status"], "open")
        self.assertTrue(store.verify_chain()["ok"])

    def test_a_machine_follows_the_servers_build(self):
        """The server names its build; a resumer installed from it reruns the installer when that changes, and
        restarts once the code on disk isn't what it runs. `sh` is a stand-in: nothing is really installed."""
        from unittest import mock
        from decisions import dist
        def api(method, path, body=None):
            req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body else None,
                                         headers={"Authorization": "Bearer s3cret", "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())
        name = self.get("/install.sh").decode().split('WHEEL="$SERVER/install/', 1)[1].split('"', 1)[0]
        build = name.split("+")[1].split("-")[0]
        self.assertEqual(api("GET", "/api/config")["build"], build)
        self.assertEqual(dist.fingerprint(), build)
        # People get the commit as well: HEAD in a checkout, and whatever a machine's resumer says it is.
        commit = api("GET", "/api/config")["commit"]
        self.assertEqual(commit, dist.commit())
        if os.path.exists(os.path.join(ROOT, ".git")):
            head = subprocess.run(["git", "-C", ROOT, "log", "-1", "--format=%H%n%s"], capture_output=True, text=True,
                                  check=True).stdout.splitlines()
            self.assertEqual([commit["hash"], commit["subject"]], head)
        old = {"hash": "0" * 40, "date": "2026-01-02T03:04:05+00:00", "subject": "An older one", "dirty": False}
        beat = api("POST", "/api/resumer/heartbeat", {"machine": "old-mb", "build": "0123456789", "commit": old})
        self.assertEqual((beat["build"], beat["server_build"], beat["commit"]), ("0123456789", build, old))
        seen = api("GET", "/api/resumer?machine=old-mb")
        self.assertEqual((seen["build"], seen["commit"]), ("0123456789", old))
        api("POST", "/api/resumer/heartbeat", {"machine": "older-mb", "build": "0123456789"})  # a decide from before
        self.assertIsNone(api("GET", "/api/resumer?machine=older-mb")["commit"])

        # A machine set up from the server: its decide is the wheel, which records the build it is.
        site, bin_dir, out = (os.path.join(self.tmp, d) for d in ("site", "bin", "out"))
        whl = os.path.join(self.tmp, name)
        with open(whl, "wb") as fh:
            fh.write(self.get(f"/install/{name}"))
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-deps", "--no-index", "--target", site, whl],
                       check=True)
        os.makedirs(bin_dir), os.makedirs(out)
        with open(os.path.join(bin_dir, "sh"), "w") as fh:  # the "installer": records the call, changes the code
            fh.write('#!/bin/sh\n/bin/cat > "$OUT/installer.sh"\necho "$*" > "$OUT/args"\n'
                     'echo "$DECISIONS_TOKEN" > "$OUT/token"\necho "# newer" >> "$SITE/decisions/markdown.py"\n')
        os.chmod(os.path.join(bin_dir, "sh"), 0o755)
        env = {k: v for k, v in os.environ.items() if k != "DECISIONS_TOKEN"} | {
            "PYTHONPATH": site, "DECISIONS_URL": self.base, "DECISIONS_CLIENT_CONFIG": os.path.join(self.tmp, "c.toml"),
            "DECISIONS_STATE_DIR": os.path.join(self.tmp, "state"), "DECISIONS_MACHINE": "mb", "OUT": out, "SITE": site,
            "HOME": os.path.join(self.tmp, "home"), "PATH": bin_dir + os.pathsep + os.environ["PATH"]}
        decide = lambda *a, **kw: subprocess.run([sys.executable, "-m", "decisions", *a], cwd=self.tmp,
                                                 capture_output=True, text=True, env=env | {"DECISIONS_TOKEN": "s3cret"} | kw)
        # The wheel carries the server's commit, which isn't part of the build: there's no git history there.
        said = subprocess.run([sys.executable, "-c", "import json; from decisions import dist; "
                               "print(json.dumps([dist.commit(), dist.fingerprint()]))"],
                              cwd=self.tmp, capture_output=True, text=True, env=env, check=True)
        self.assertEqual(json.loads(said.stdout), [commit, build])
        same = decide("update")
        self.assertEqual(same.returncode, 0, same.stderr)
        self.assertIn(f"up to date: this decide is {build}", same.stdout)
        self.assertFalse(os.listdir(out))

        log = os.path.join(self.tmp, "resumer.log")
        with mock.patch.object(dist, "fingerprint", return_value="feedfeed00"):  # the server was upgraded
            check = decide("update", "--check")
            self.assertEqual(check.returncode, 1)
            self.assertIn(f"out of date: this decide is {build}, {self.base} serves feedfeed00", check.stdout)
            # A checkout isn't the server's to replace.
            dev = decide("update", PYTHONPATH=ROOT)
            self.assertNotEqual(dev.returncode, 0)
            self.assertIn("wasn't installed from a server", dev.stderr)
            self.assertFalse(os.listdir(out))
            # Opted out: it keeps running what it has.
            with open(log, "w") as fh:
                quiet = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run", "--no-update"],
                                         cwd=self.tmp, stdout=fh, stderr=subprocess.STDOUT,
                                         env=env | {"DECISIONS_TOKEN": "s3cret", "DECISIONS_MACHINE": "quiet-mb"})
            try:
                deadline = time.time() + 20
                while time.time() < deadline and not api("GET", "/api/resumer?machine=quiet-mb")["online"]:
                    time.sleep(0.1)
                self.assertEqual(api("GET", "/api/resumer?machine=quiet-mb")["build"], build)
                self.assertEqual(api("GET", "/api/resumer?machine=quiet-mb")["commit"], commit)
                self.assertFalse(os.listdir(out))
            finally:
                quiet.terminate()
                quiet.wait()
            with open(log, "w") as fh:
                resumer = subprocess.Popen([sys.executable, "-m", "decisions", "resumer", "run"], cwd=self.tmp,
                                           stdout=fh, stderr=subprocess.STDOUT, env=env | {"DECISIONS_TOKEN": "s3cret"})
            try:
                deadline = time.time() + 30
                while time.time() < deadline and open(log).read().count("watching") < 2:
                    time.sleep(0.1)
                said = open(log).read()
                self.assertIn(f"{self.base} runs build feedfeed00; updating decide and the skill", said)
                self.assertIn(f"restarting with build", said)
                self.assertEqual(said.count("watching"), 2, said)  # it came back, with the new code
                self.assertEqual(said.count("updating decide"), 1, said)
                self.assertNotEqual(api("GET", "/api/resumer?machine=mb")["build"], build)
            finally:
                resumer.terminate()
                resumer.wait()
        # The installer got the token in its environment, not on its command line, and left the resumer alone.
        self.assertEqual(open(os.path.join(out, "args")).read().strip(), "-s -- --no-resumer --no-skill")
        self.assertEqual(open(os.path.join(out, "token")).read().strip(), "s3cret")
        self.assertIn(f'SERVER="{self.base}"', open(os.path.join(out, "installer.sh")).read())

    def test_connect_remembers_server_and_token(self):
        client_cfg = os.path.join(self.tmp, "client.toml")
        env = {k: v for k, v in os.environ.items() if k != "DECISIONS_URL"} | {
            "PYTHONPATH": ROOT, "DECISIONS_CLIENT_CONFIG": client_cfg}
        decide = lambda *a: subprocess.run([sys.executable, "-m", "decisions", *a], env=env, cwd=self.tmp,
                                           capture_output=True, text=True)
        bad = decide("connect", self.base, "--token", "wrong")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("401", bad.stderr)
        self.assertFalse(os.path.exists(client_cfg))
        self.assertEqual(decide("connect", self.base, "--token", "s3cret").returncode, 0)
        self.assertEqual(os.stat(client_cfg).st_mode & 0o777, 0o600)
        created = decide("create", "--title", "Remote?", "-o", "yes", "-q")
        self.assertEqual(created.stdout.strip(), "D-1", created.stderr)
        skill_dir = os.path.join(self.tmp, "skills", "decisions")
        self.assertEqual(decide("skill", "install", "--dir", skill_dir).returncode, 0)
        self.assertIn("name: decisions", open(os.path.join(skill_dir, "SKILL.md")).read())
        home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(home, ".claude"))
        r = subprocess.run([sys.executable, "-m", "decisions", "skill", "install"], capture_output=True, text=True,
                           env=os.environ | {"PYTHONPATH": ROOT, "HOME": home, "PATH": "/usr/bin:/bin"}, cwd=self.tmp)
        self.assertEqual(r.returncode, 0, r.stderr)
        for d in (".claude/skills", ".agents/skills"):
            self.assertTrue(os.path.exists(os.path.join(home, d, "decisions", "SKILL.md")), d)
        self.assertFalse(os.path.exists(os.path.join(home, ".codex")))

    def test_serve_migrate_and_connect_say_what_to_do_instead_of_a_traceback(self):
        env = {k: v for k, v in os.environ.items() if k != "DECISIONS_URL"} | {
            "PYTHONPATH": ROOT, "DECISIONS_CLIENT_CONFIG": os.path.join(self.tmp, "client.toml")}
        def fails(*args, says):
            r = subprocess.run([sys.executable, "-m", "decisions", *args], env=env, cwd=self.tmp,
                               capture_output=True, text=True, timeout=30)
            self.assertNotEqual(r.returncode, 0, args)
            self.assertNotIn("Traceback", r.stderr)
            for part in says:
                self.assertIn(part, r.stderr)
        # A link to a page of the GUI, token and all, isn't the server's address: it's not saved or echoed.
        fails("connect", self.base + "/map#token=s3cret", says=["doesn't answer like a Decisions server", "--token"])
        self.assertFalse(os.path.exists(env["DECISIONS_CLIENT_CONFIG"]))
        junk, bad = os.path.join(self.tmp, "junk.db"), os.path.join(self.tmp, "bad.toml")
        with open(junk, "w") as fh:
            fh.write("not a database, but someone's file" * 10)
        with open(bad, "w") as fh:
            fh.write('token = "unclosed\n')
        fails("migrate", "--db", junk, says=["not a database", "left as it is"])
        fails("serve", "--db", junk, "--port", "0", says=["not a database", "left as it is"])
        self.assertTrue(open(junk).read().startswith("not a database"))
        fails("serve", "--port", str(self.cfg.port), "--db", os.path.join(self.tmp, "o.db"),
              says=["is taken", "--port"])
        fails("serve", "--config", bad, says=["isn't valid TOML", "bad.toml"])

    def test_skill_install_keeps_a_symlink_to_a_checkout_and_replaces_a_broken_one(self):
        env = os.environ | {"PYTHONPATH": ROOT}
        install = lambda *a: subprocess.run([sys.executable, "-m", "decisions", "skill", "install", *a],
                                            capture_output=True, text=True, env=env, cwd=self.tmp)
        checkout = os.path.join(self.tmp, "checkout-SKILL.md")
        with open(checkout, "w") as fh:
            fh.write("my working copy")
        skill_dir = os.path.join(self.tmp, "skills", "decisions")
        os.makedirs(skill_dir)
        target = os.path.join(skill_dir, "SKILL.md")
        os.symlink(checkout, target)
        r = install("--dir", skill_dir)
        self.assertIn("leaving it", r.stdout)
        self.assertTrue(os.path.islink(target))
        self.assertEqual(open(target).read(), "my working copy")
        # The checkout moved: the link leads nowhere, so the agent has no skill. It's replaced with the real one.
        os.remove(checkout)
        r = install("--dir", skill_dir)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("doesn't exist; replacing it", r.stdout)
        self.assertFalse(os.path.islink(target))
        self.assertIn("name: decisions", open(target).read())

    def test_server_install_writes_config_with_token_and_service(self):
        """Service managers are mocked: this checks what would be installed, without installing it."""
        import plistlib
        import tomllib
        from unittest import mock
        from decisions import cli
        home, conf = os.path.join(self.tmp, "home"), os.path.join(self.tmp, "srv.toml")
        with mock.patch.dict(os.environ, {"HOME": home}), mock.patch.object(cli.sys, "platform", "darwin"), \
                mock.patch.object(cli.subprocess, "run") as run, mock.patch.object(cli, "_which_decide",
                                                                                 return_value="/x/bin/decide"):
            cli.main(["server", "install", "--host", "0.0.0.0", "--port", "9999", "--config", conf])
        written = tomllib.load(open(conf, "rb"))
        self.assertEqual((written["host"], written["port"]), ("0.0.0.0", 9999))
        self.assertGreater(len(written["token"]), 20)
        self.assertEqual(os.stat(conf).st_mode & 0o777, 0o600)
        plist = plistlib.load(open(os.path.join(home, "Library/LaunchAgents/com.decisions.server.plist"), "rb"))
        self.assertEqual(plist["ProgramArguments"], ["/x/bin/decide", "serve", "--config", conf])
        self.assertTrue(plist["KeepAlive"])
        self.assertIn(["launchctl", "bootstrap", f"gui/{os.getuid()}",
                       os.path.join(home, "Library/LaunchAgents/com.decisions.server.plist")],
                      [c.args[0] for c in run.call_args_list])


def load_remote_script():
    import importlib.util
    spec = importlib.util.spec_from_file_location("remote", os.path.join(ROOT, ".dash-bored/scripts/remote.py"))
    remote = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(remote)
    return remote


class DockerDeployTest(unittest.TestCase):
    def test_silent_migration_failure_stops_before_restart(self):
        from unittest import mock
        deploy = load_remote_script()
        remote = mock.Mock(host=None, path="server")

        def run(script, *, capture=False, check=True):
            if "decisions decide migrate" in script:
                self.assertFalse(check)
                return 17
            return "" if capture else 0

        remote.run.side_effect = run
        with mock.patch.object(deploy, "ship"), mock.patch.object(deploy, "snapshot", return_value=True), \
                mock.patch.object(deploy, "wait_for"), self.assertRaisesRegex(deploy.CantUpgrade, "exited 17"):
            deploy.roll_out(remote, "abc123")
        self.assertNotIn(mock.call("docker compose up -d"), remote.run.call_args_list)


class FollowTest(unittest.TestCase):
    """.dash-bored/scripts/remote.py follow: the server's machine deploys origin's main when it moves, and only
    forward. Docker is mocked (roll_out); git and rsync are real."""

    def setUp(self):
        from unittest import mock
        self.remote = load_remote_script()
        self.tmp = tempfile.mkdtemp()
        self.origin, self.clone, self.dir = (os.path.join(self.tmp, d) for d in ("origin", "clone", "server"))
        os.makedirs(os.path.join(self.origin, "decisions"))
        os.makedirs(self.dir)
        self.git(self.origin, "init", "-q", "-b", "main")
        self.first = self.push("one")
        self.git(self.tmp, "clone", "-q", self.origin, self.clone)
        self.remote.ROOT = self.clone
        self.rolled = []
        self.fail = None
        def roll_out(target, head):
            self.rolled.append(head)
            if self.fail:
                raise self.fail
            with open(os.path.join(target.path, ".deployed"), "w") as fh:
                fh.write(head + " now\n")
        for patch in (mock.patch.object(self.remote, "roll_out", roll_out),
                      mock.patch.object(self.remote.os, "execve"), mock.patch("builtins.print")):
            patch.start()
            self.addCleanup(patch.stop)

    def git(self, cwd, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd,
                              check=True, capture_output=True, text=True).stdout.strip()

    def push(self, text, repo=None):
        """A commit on origin's main (or in `repo`). Returns its short hash."""
        repo = repo or self.origin
        for name in ("LICENSE", "decisions/code.py"):
            with open(os.path.join(repo, name), "w") as fh:
                fh.write(text)
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", text)
        return self.git(repo, "rev-parse", "--short", "HEAD")

    def follow(self):
        import argparse
        return self.remote.follow(argparse.Namespace(dir=self.dir, branch="main"))["state"]

    def test_deploys_new_commits_and_only_forward(self):
        self.assertEqual(self.follow(), "healthy")  # nothing ran yet: deploy what's there
        self.assertEqual(self.rolled, [self.first])
        self.assertEqual(self.follow(), "healthy")
        self.assertEqual(self.rolled, [self.first])
        second = self.push("two")
        self.assertEqual(self.follow(), "healthy")
        self.assertEqual(self.rolled, [self.first, second])
        self.remote.os.execve.assert_called_once()  # it pulled, so it started over with the script it pulled
        self.assertEqual(self.remote.os.execve.call_args.args[2]["FOLLOW_PULLED"], "1")
        self.assertEqual(json.load(open(os.path.join(self.dir, ".follow/status.json")))["state"], "healthy")

        # Someone deployed work that isn't pushed: leave the server on it, don't take it back to main.
        elsewhere = os.path.join(self.tmp, "laptop")
        self.git(self.tmp, "clone", "-q", self.origin, elsewhere)
        unpushed = self.push("three, on the laptop", elsewhere)
        with open(os.path.join(self.dir, ".deployed"), "w") as fh:
            fh.write(unpushed + " now\n")
        self.assertEqual(self.follow(), "waiting")
        with open(os.path.join(self.origin, "README.md"), "w") as fh:
            fh.write("unrelated")
        self.git(self.origin, "add", "-A")
        self.git(self.origin, "commit", "-q", "-m", "unrelated")
        self.assertEqual(self.follow(), "waiting")
        self.assertEqual(self.rolled, [self.first, second])
        # Once main contains it, the server moves on from there.
        self.git(self.origin, "pull", "-q", "--no-rebase", "--no-edit", elsewhere, "main")
        merged = self.git(self.origin, "rev-parse", "--short", "HEAD")
        self.assertEqual(self.follow(), "healthy")
        self.assertEqual(self.rolled, [self.first, second, merged])

    def test_a_commit_that_cant_upgrade_the_database_is_tried_once_and_other_failures_later(self):
        self.fail = self.remote.CantUpgrade("no")
        self.assertEqual(self.follow(), "stuck")
        self.assertEqual(self.follow(), "stuck")
        self.assertEqual(self.rolled, [self.first])
        self.fail = SystemExit("docker isn't running")
        fixed = self.push("fixed")
        self.assertEqual(self.follow(), "error")
        self.assertEqual(self.follow(), "error")
        self.assertEqual(self.rolled, [self.first, fixed])
        self.fail = None
        self.remote.RETRY_AFTER = 0
        self.assertEqual(self.follow(), "healthy")
        self.assertEqual(self.rolled, [self.first, fixed, fixed])

    def test_shipping_keeps_what_belongs_to_the_server(self):
        for name, text in ((".env", "DECISIONS_BASE_URL=http://x:1\n"), (".deployed", "abc now\n"), ("stale.py", "")):
            with open(os.path.join(self.dir, name), "w") as fh:
                fh.write(text)
        local = self.remote.Local(self.dir)
        self.assertEqual(self.remote.ship(local), self.remote.fingerprint(self.clone))
        self.assertEqual(sorted(os.listdir(self.dir)), [".deployed", ".env", "LICENSE", "decisions"])
        self.assertEqual(local.env("DECISIONS_BASE_URL"), "http://x:1")
        self.assertEqual(local.run("exit 3", check=False), 3)


class ServerUpdateTest(unittest.TestCase):
    """`decide server update`: a server installed as a service follows upstream. Upstream is a real git repository
    of this code, and the server a real one, installed from a wheel into its own environment. Two stand-ins: `uv`,
    which unpacks the wheel it's told to install, and launchctl / systemctl, which restarts the server."""

    def setUp(self):
        import shutil
        import socket
        from unittest import mock
        from decisions import cli
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        path = lambda *parts: os.path.join(self.tmp, *parts)
        self.upstream, self.out, self.db, self.conf = path("upstream"), path("out"), path("data", "decisions.db"), path("srv.toml")
        bin_dir, home, venv = path("bin"), path("home"), path("venv")
        for d in (self.out, bin_dir, home, os.path.dirname(self.db)):
            os.makedirs(d)
        # Upstream: this code, as its first commit.
        shutil.copytree(os.path.join(ROOT, "decisions"), os.path.join(self.upstream, "decisions"),
                        ignore=shutil.ignore_patterns("__pycache__", ".commit"))
        for name in ("LICENSE", "pyproject.toml"):
            shutil.copy(os.path.join(ROOT, name), self.upstream)
        self.git("init", "-q", "-b", "main")
        self.first = self.commit("one")
        # The server's environment, with that commit installed from a wheel, the way uv would have.
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", venv], check=True)
        self.python = os.path.join(venv, "bin", "python")
        self.site = subprocess.run([self.python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                                   capture_output=True, text=True, check=True).stdout.strip()
        open(os.path.join(venv, "uv-receipt.toml"), "w").close()
        wheel = subprocess.run([sys.executable, "-c", "from decisions import dist; name, data = dist.wheel(); "
                                "open(name, 'wb').write(data); print(name)"], cwd=self.upstream, capture_output=True,
                               text=True, check=True, env=os.environ | {"PYTHONPATH": self.upstream}).stdout.strip()
        zipfile.ZipFile(os.path.join(self.upstream, wheel)).extractall(self.site)
        os.remove(os.path.join(self.upstream, wheel))
        with open(os.path.join(bin_dir, "uv"), "w") as fh:
            fh.write(f"#!{sys.executable}\nimport glob, os, shutil, sys, zipfile\n"
                     "open(os.environ['OUT'] + '/uv', 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
                     "site = os.environ['SITE']\n"
                     "for old in [site + '/decisions'] + glob.glob(site + '/decisions-*.dist-info'):\n"
                     "    shutil.rmtree(old)\n"
                     "zipfile.ZipFile(sys.argv[-1]).extractall(site)\n")
        restart = ('#!/bin/sh\necho "$*" >> "$OUT/service"\ncase "$*" in *kickstart*|*restart*)\n'
                   '  if [ -f "$OUT/pid" ]; then kill "$(cat "$OUT/pid")" 2>/dev/null\n'
                   '    while kill -0 "$(cat "$OUT/pid")" 2>/dev/null; do sleep 0.1; done; fi\n'
                   '  "$PYTHON" -m decisions serve --config "$CONF" >> "$OUT/server.log" 2>&1 </dev/null &\n'
                   '  echo $! > "$OUT/pid" ;;\nesac\n')
        for name, text in (("launchctl", restart), ("systemctl", restart)):
            with open(os.path.join(bin_dir, name), "w") as fh:
                fh.write(text)
        for name in os.listdir(bin_dir):
            os.chmod(os.path.join(bin_dir, name), 0o755)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        with open(self.conf, "w") as fh:
            fh.write(f"port = {port}\ndb = {json.dumps(self.db)}\nupstream = {json.dumps(self.upstream)}\n"
                     "update_timeout = 20\n")
        self.env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH" and not k.startswith("DECISIONS_")} | {
            "HOME": home, "PATH": bin_dir + os.pathsep + os.environ["PATH"], "OUT": self.out, "SITE": self.site,
            "PYTHON": self.python, "CONF": self.conf, "DECISIONS_STATE_DIR": path("state"), "DECISIONS_URL": self.base,
            "DECISIONS_CLIENT_CONFIG": path("client.toml")}
        # The service `decide server install` would have installed. Nothing is loaded: the service manager is mocked.
        with mock.patch.dict(os.environ, {"HOME": home}), mock.patch.object(cli.subprocess, "run"), \
                mock.patch("builtins.print"):
            cli._install_service(cli.SERVER_SERVICE, [self.python, "-m", "decisions", "serve", "--config", self.conf],
                                 {}, path("server.log"))
            self.service = cli._service_path(cli.SERVER_SERVICE)
        subprocess.run(["launchctl", "kickstart"], env=self.env, cwd=self.tmp, check=True)
        self.addCleanup(self.stop)
        self.first_build = self.wait_for_server()
        self.assertEqual(self.decide("create", "--title", "Keep me", "-o", "yes", "-q").stdout.strip(), "D-1")

    def stop(self):
        import signal
        try:
            os.kill(int(open(os.path.join(self.out, "pid")).read()), signal.SIGTERM)
        except (OSError, ValueError):
            pass

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.upstream,
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message, **appended):
        """A commit on upstream's main that appends text to files (`markdown_py="# x"`: decisions/markdown.py).
        Returns its hash."""
        for name, text in appended.items():
            file = name.replace("_", ".") if name == "README_md" else os.path.join("decisions", name.replace("_", "."))
            with open(os.path.join(self.upstream, file), "a") as fh:
                fh.write("\n" + text + "\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def decide(self, *args, **env):
        return subprocess.run([self.python, "-m", "decisions", *args], cwd=self.tmp, env=self.env | env,
                              capture_output=True, text=True)

    def api(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as r:
            return json.loads(r.read())

    def wait_for_server(self):
        deadline = time.time() + 20
        while True:
            try:
                return self.api("/api/config")["build"]
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.1)

    def said(self, name):
        try:
            return open(os.path.join(self.out, name)).read().splitlines()
        except FileNotFoundError:
            return []

    def backups(self):
        try:
            return sorted(os.listdir(os.path.join(os.path.dirname(self.db), "backups")))
        except FileNotFoundError:
            return []

    def status(self):
        return json.load(open(os.path.join(self.env["DECISIONS_STATE_DIR"], "server-update.json")))

    def test_follows_upstreams_releases_and_keeps_the_data(self):
        self.assertIsNone(self.api("/api/config")["update"])  # no updater has run here
        # No releases upstream: say so, and leave the server alone.
        check = self.decide("server", "update", "--check")
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertIn("nothing to update to", check.stdout)
        self.assertIn("has no releases yet", check.stdout)
        none = self.decide("server", "update")
        self.assertEqual(none.returncode, 0, none.stderr)
        self.assertIn("waiting: ", none.stdout)
        self.assertIn("--follow main", none.stdout)
        # The release the server runs.
        self.git("tag", "v0.1.0")
        same = self.decide("server", "update")
        self.assertEqual(same.returncode, 0, same.stderr)
        self.assertIn(f"healthy: The server's code is v0.1.0 ({self.first[:7]})", same.stdout)
        # A commit on main isn't a release, and neither is a tag that doesn't look like a version.
        second = self.commit("two", markdown_py="# two", fixed_txt="fb-0000000001 two")
        self.git("tag", "v0.2.0-rc1")
        self.assertEqual(self.decide("server", "update", "--check").returncode, 0)
        ahead = self.decide("server", "update", "--check", DECISIONS_FOLLOW="main")
        self.assertEqual(ahead.returncode, 1)
        self.assertIn(f"update available: main ({second[:7]}) is the head of main of {self.upstream}: two", ahead.stdout)
        self.assertEqual(self.decide("server", "update", "--follow", "branches").returncode, 2)
        self.assertEqual((self.said("uv"), self.said("service"), self.backups()), ([], ["kickstart"], []))

        # A release: backup, trial upgrade of a copy, install, restart.
        self.git("tag", "v0.2.0")
        self.assertEqual(self.decide("server", "update", "--check").returncode, 1)
        done = self.decide("server", "update")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("upgrading a copy of it with the new code", done.stdout)
        self.assertIn(f"healthy: The server runs v0.2.0 ({second[:7]})", done.stdout)
        cfg = self.api("/api/config")
        self.assertNotEqual(cfg["build"], self.first_build)
        self.assertEqual((cfg["commit"]["hash"], cfg["commit"]["subject"], cfg["commit"]["dirty"]), (second, "two", False))
        self.assertEqual((cfg["update"]["state"], cfg["update"]["follow"]), ("healthy", "tags"))
        self.assertEqual(self.api("/api/decisions/D-1")["title"], "Keep me")
        self.assertTrue(self.api("/api/events/verify")["ok"])
        self.assertRegex(self.said("uv")[0], rf"^tool install --force --python >=3\.11 \S+/decisions-0\.1\.0\+{cfg['build']}-py3-none-any\.whl$")
        self.assertEqual(len(self.said("uv")), 1)
        self.assertEqual(len(self.said("service")), 2)
        (saved,) = self.backups()
        self.assertRegex(saved, rf"^\d{{8}}-\d{{6}}-before-{second[:7]}\.db$")
        conn = sqlite3.connect(os.path.join(os.path.dirname(self.db), "backups", saved))
        self.assertEqual(conn.execute("SELECT title FROM decisions").fetchall(), [("Keep me",)])
        conn.close()
        again = self.decide("server", "update")
        self.assertEqual(again.returncode, 0)
        self.assertEqual((len(self.said("uv")), len(self.backups())), (1, 1))

        # A release that leaves the code as it is: the server is that commit now, and isn't restarted.
        third = self.commit("three", README_md="words")
        self.git("tag", "v0.2.1")
        quiet = self.decide("server", "update")
        self.assertEqual(quiet.returncode, 0, quiet.stdout + quiet.stderr)
        self.assertIn("same code as before", quiet.stdout)
        self.assertEqual(self.api("/api/config")["commit"]["hash"], third)
        self.assertEqual((len(self.said("uv")), len(self.said("service")), len(self.backups())), (1, 2, 1))

    def test_a_release_that_cant_upgrade_the_database_is_not_installed_or_tried_again(self):
        self.git("tag", "v1")
        bad = self.commit("a table without its migration", store_py='SCHEMA += "CREATE TABLE extra (id TEXT);"')
        self.git("tag", "v2")
        stuck = self.decide("server", "update")
        self.assertEqual(stuck.returncode, 1)
        self.assertIn(f"stuck: The server's database can't be upgraded to the schema of v2 ({bad[:7]})", stuck.stdout)
        self.assertIn("extra", stuck.stdout)
        self.assertIn("Nothing was installed or restarted", stuck.stdout)
        # The server runs what it ran, on its database, and there's a backup anyway.
        cfg = self.api("/api/config")
        self.assertEqual((cfg["build"], cfg["commit"]["hash"], cfg["update"]["state"]), (self.first_build, self.first, "stuck"))
        self.assertEqual(self.api("/api/decisions/D-1")["title"], "Keep me")
        self.assertEqual((self.said("uv"), self.said("service"), len(self.backups())), ([], ["kickstart"], 1))
        self.assertEqual(os.listdir(os.path.dirname(self.db) + "/backups"), self.backups())  # no trial copy left
        # Not again by itself: every try is a backup.
        again = self.decide("server", "update")
        self.assertEqual(again.returncode, 1)
        self.assertIn("Not trying v2", again.stdout)
        self.assertEqual(len(self.backups()), 1)
        time.sleep(1.1)  # backups are named by the second
        self.assertEqual(self.decide("server", "update", "--retry").returncode, 1)
        self.assertEqual(len(self.backups()), 2)
        # The next release is tried.
        fixed = self.commit("with its migration", markdown_py="# fixed", store_py=(
            "SCHEMA_VERSION += 1\nMIGRATIONS[SCHEMA_VERSION] = lambda conn: conn.execute('CREATE TABLE extra (id TEXT)')"))
        self.git("tag", "v3")
        done = self.decide("server", "update")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.api("/api/config")["commit"]["hash"], fixed)
        self.assertEqual(self.api("/api/decisions/D-1")["title"], "Keep me")
        self.assertEqual(self.status()["state"], "healthy")

    def test_a_release_the_server_doesnt_start_with_is_taken_back(self):
        self.git("tag", "v1")
        broken = self.commit("a server that doesn't start", server_py=(
            "def serve(cfg, insecure=False):\n    raise SystemExit('error: broken')"))
        self.git("tag", "v2")
        stuck = self.decide("server", "update", DECISIONS_UPDATE_TIMEOUT="3")
        self.assertEqual(stuck.returncode, 1)
        self.assertIn(f"stuck: The server didn't come up with v2 ({broken[:7]})", stuck.stdout)
        self.assertIn(f"The previous code (build {self.first_build}) was put back. The database wasn't changed", stuck.stdout)
        cfg = self.api("/api/config")
        self.assertEqual((cfg["build"], cfg["commit"]["hash"]), (self.first_build, self.first))
        self.assertEqual(self.api("/api/decisions/D-1")["title"], "Keep me")
        self.assertEqual((len(self.said("uv")), len(self.said("service"))), (2, 3))
        self.assertEqual(self.decide("server", "update").returncode, 1)
        self.assertEqual(len(self.said("uv")), 2)

    def test_it_only_moves_forward_and_only_an_installed_server(self):
        self.git("tag", "v1")
        second = self.commit("two", markdown_py="# two")
        # The server runs a commit the newest release doesn't contain: main's, or one from somewhere else.
        for commit in (second, "f" * 40):
            with open(os.path.join(self.site, "decisions", ".commit"), "w") as fh:
                json.dump({"hash": commit, "date": "2026-01-02T03:04:05+00:00", "subject": "two"}, fh)
            ahead = self.decide("server", "update")
            self.assertEqual(ahead.returncode, 0, ahead.stderr)
            self.assertIn(f"waiting: The server's code is {commit[:7]}, which v1 ({self.first[:7]})", ahead.stdout)
            self.assertEqual(self.decide("server", "update", "--check").returncode, 0)
        self.assertEqual((self.said("uv"), self.backups()), ([], []))
        # A checkout is its developer's to update.
        dev = subprocess.run([sys.executable, "-m", "decisions", "server", "update"], cwd=ROOT, env=self.env,
                             capture_output=True, text=True)
        self.assertNotEqual(dev.returncode, 0)
        self.assertIn("runs from a checkout", dev.stderr)
        # And a server that isn't a service here isn't this command's to restart.
        os.remove(self.service)
        none = self.decide("server", "update", "--config", self.conf)
        self.assertNotEqual(none.returncode, 0)
        self.assertIn("no server is installed as a service", none.stderr)

    def test_the_job_that_updates_by_itself(self):
        """Service managers are mocked: this checks what would be installed, without installing it."""
        import plistlib
        from unittest import mock
        from decisions import cli, update
        home = self.env["HOME"]
        job = os.path.join(home, "Library/LaunchAgents/com.decisions.server-update.plist")
        with mock.patch.dict(os.environ, {"HOME": home}), mock.patch.object(cli.sys, "platform", "darwin"), \
                mock.patch.object(cli.subprocess, "run") as run, mock.patch("builtins.print"), \
                mock.patch.object(cli, "_which_decide", return_value="/x/bin/decide"):
            with self.assertRaises(SystemExit) as ctx:  # the tests run from a checkout
                cli.main(["server", "install", "--config", self.conf, "--auto-update"])
            self.assertIn("runs from a checkout", str(ctx.exception))
            with mock.patch.object(update, "checkout", return_value=None):
                cli.main(["server", "install", "--config", self.conf, "--auto-update", "--every", "600"])
                plist = plistlib.load(open(job, "rb"))
                self.assertEqual(plist["ProgramArguments"], ["/x/bin/decide", "server", "update", "--config", self.conf])
                self.assertEqual((plist["StartInterval"], plist["RunAtLoad"], "KeepAlive" in plist), (600, True, False))
                self.assertIn(os.path.dirname(update.shutil.which("git")), plist["EnvironmentVariables"]["PATH"].split(":"))
                self.assertIn(["launchctl", "bootstrap", f"gui/{os.getuid()}", job], [c.args[0] for c in run.call_args_list])
                # By hand, for a server that's installed already: what to follow is the job's.
                cli.main(["server", "update", "--install", "--follow", "main"])
                plist = plistlib.load(open(job, "rb"))
                self.assertEqual(plist["ProgramArguments"], ["/x/bin/decide", "server", "update", "--follow", "main"])
                self.assertEqual(plist["StartInterval"], 3600)
                cli.main(["server", "update", "--uninstall"])
                self.assertFalse(os.path.exists(job))
                cli.main(["server", "install", "--config", self.conf, "--auto-update"])
                cli.main(["server", "uninstall"])
                self.assertEqual(os.listdir(os.path.dirname(job)), [])
        # systemd: a oneshot service and the timer that starts it.
        with mock.patch.dict(os.environ, {"HOME": home}), mock.patch.object(cli.sys, "platform", "linux"), \
                mock.patch.object(cli.subprocess, "run") as run, mock.patch("builtins.print"):
            cli._install_service(cli.UPDATE_SERVICE, ["/x/bin/decide", "server", "update"], {}, "/x/log", every=600)
            units = os.path.join(home, ".config/systemd/user")
            self.assertIn("Type=oneshot", open(os.path.join(units, "decisions-server-update.service")).read())
            self.assertIn("OnUnitActiveSec=600", open(os.path.join(units, "decisions-server-update.timer")).read())
            self.assertIn(["systemctl", "--user", "enable", "--now", "decisions-server-update.timer"],
                          [c.args[0] for c in run.call_args_list])
            self.assertEqual(cli._service_argv(cli.UPDATE_SERVICE), ["/x/bin/decide", "server", "update"])
            cli._uninstall_service(cli.UPDATE_SERVICE)
            self.assertEqual(os.listdir(units), [])

    def test_the_code_is_replaced_by_what_installed_it(self):
        from unittest import mock
        from decisions import update
        which = lambda name: {"uv": "/x/uv", "pipx": "/x/pipx"}.get(name)
        with mock.patch.object(update.shutil, "which", which), mock.patch.object(update.sys, "prefix", self.tmp):
            for marker, command in (("uv-receipt.toml", ["/x/uv", "tool", "install", "--force", "--python", ">=3.11", "a.whl"]),
                                    ("pipx_metadata.json", ["/x/pipx", "install", "--force", "a.whl"])):
                open(os.path.join(self.tmp, marker), "w").close()
                self.assertEqual(update.installer("a.whl"), command)
                os.remove(os.path.join(self.tmp, marker))
            with mock.patch.object(update.importlib.util, "find_spec", return_value=object()):
                self.assertEqual(update.installer("a.whl")[:4], [sys.executable, "-m", "pip", "install"])
            with mock.patch.object(update.importlib.util, "find_spec", return_value=None):
                self.assertEqual(update.installer("a.whl")[:5], ["/x/uv", "pip", "install", "--python", sys.executable])


# Stand-in for `uv` in InstallScriptTest: a tool is a venv in $TOOLS that the wheel is unpacked into, with its
# `decide` in $BIN_DIR.
FAKE_UV = r'''import glob, os, shutil, subprocess, sys, zipfile
args = sys.argv[1:]
open(os.environ["OUT"] + "/uv", "a").write(" ".join(args) + "\n")
tools, bin_dir = os.environ["TOOLS"], os.environ["BIN_DIR"]
if args[:2] == ["tool", "dir"]:
    print(bin_dir if "--bin" in args else tools)
elif args[:2] == ["tool", "install"]:
    venv = tools + "/decisions"
    if not os.path.isdir(venv):
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", venv], check=True)
        open(venv + "/uv-receipt.toml", "w").write("[tool]\n")
    python = venv + "/bin/python"
    site = subprocess.run([python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                          capture_output=True, text=True, check=True).stdout.strip()
    for old in [site + "/decisions"] + glob.glob(site + "/decisions-*.dist-info"):
        shutil.rmtree(old, ignore_errors=True)
    zipfile.ZipFile(args[-1]).extractall(site)
    os.makedirs(bin_dir, exist_ok=True)
    with open(bin_dir + "/decide", "w") as fh:
        fh.write(f"#!{python}\nimport sys\nfrom decisions.cli import main\nsys.exit(main())\n")
    os.chmod(bin_dir + "/decide", 0o755)
else:
    sys.exit(f"fake uv: {args}")
'''

# Stand-in for launchctl and systemctl in InstallScriptTest: it runs what a service that's kept running would
# run (not the jobs on a timer), with its pid in $OUT.
FAKE_SERVICES = r'''import glob, os, plistlib, shlex, signal, subprocess, sys, time
args = sys.argv[1:]
out, home = os.environ["OUT"], os.environ["HOME"]
open(out + "/service", "a").write(" ".join(args) + "\n")

def stop(name):
    try:
        pid = int(open(f"{out}/{name}.pid").read())
        os.kill(pid, signal.SIGTERM)
        while True:
            os.kill(pid, 0)
            time.sleep(0.05)
    except (OSError, ValueError):
        pass

def start(name, argv, env, log):
    stop(name)
    proc = subprocess.Popen(argv, env=os.environ | env, stdin=subprocess.DEVNULL, stdout=open(log, "a"),
                            stderr=subprocess.STDOUT, start_new_session=True)
    open(f"{out}/{name}.pid", "w").write(str(proc.pid))

def launchd(label):
    plist = plistlib.load(open(f"{home}/Library/LaunchAgents/{label}.plist", "rb"))
    if plist.get("KeepAlive"):
        start(label, plist["ProgramArguments"], plist["EnvironmentVariables"], plist["StandardOutPath"])

def systemd(unit):
    if unit.endswith(".timer") or "Type=oneshot" in open(f"{home}/.config/systemd/user/{unit}").read():
        return
    lines = open(f"{home}/.config/systemd/user/{unit}").read().splitlines()
    value = lambda key: [line[len(key) + 1:] for line in lines if line.startswith(key + "=")]
    start(unit, shlex.split(value("ExecStart")[0]),
          dict(shlex.split(e)[0].split("=", 1) for e in value("Environment")), value("StandardOutput")[0][len("append:"):])

if os.path.basename(sys.argv[0]) == "launchctl":
    label = args[-1].rsplit("/", 1)[-1].removesuffix(".plist")
    if args[0] == "print":
        sys.exit(113)  # not loaded
    if args[0] == "bootout":
        stop(label)
    if args[0] in ("bootstrap", "kickstart"):
        launchd(label)
elif args[:2] == ["--user", "restart"]:
    systemd(args[2])
elif args[:2] == ["--user", "disable"]:
    stop(args[-1])
'''


class InstallScriptTest(unittest.TestCase):
    """install.sh, the one command that sets a server up. Upstream is a real git repository of this code, the
    script is the real one, and so is the server it starts, in a home directory of its own. Two stand-ins: `uv`
    (FAKE_UV) and launchctl / systemctl (FAKE_SERVICES)."""

    def setUp(self):
        import shutil
        import socket
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        path = lambda *parts: os.path.join(self.tmp, *parts)
        self.upstream, self.out, self.home, bin_dir = path("upstream"), path("out"), path("home"), path("bin")
        for d in (self.out, self.home, bin_dir):
            os.makedirs(d)
        shutil.copytree(os.path.join(ROOT, "decisions"), os.path.join(self.upstream, "decisions"),
                        ignore=shutil.ignore_patterns("__pycache__", ".commit"))
        for name in ("LICENSE", "pyproject.toml"):
            shutil.copy(os.path.join(ROOT, name), self.upstream)
        self.git("init", "-q", "-b", "main")
        self.first = self.commit("one")
        for name, text in (("uv", FAKE_UV), ("launchctl", FAKE_SERVICES), ("systemctl", FAKE_SERVICES)):
            with open(os.path.join(bin_dir, name), "w") as fh:
                fh.write(f"#!{sys.executable}\n{text}")
        with open(os.path.join(bin_dir, "python3"), "w") as fh:  # the script looks for a python3 >= 3.11: this one
            fh.write(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        for name in os.listdir(bin_dir):
            os.chmod(os.path.join(bin_dir, name), 0o755)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.conf = os.path.join(self.home, ".config/decisions/config.toml")
        self.db = os.path.join(self.home, ".local/share/decisions/decisions.db")
        self.decide_bin = path("tool-bin", "decide")
        self.env = {k: v for k, v in os.environ.items()
                    if k != "PYTHONPATH" and not k.startswith(("DECISIONS_", "XDG_", "UV_"))} | {
            "HOME": self.home, "PATH": bin_dir + os.pathsep + os.environ["PATH"], "OUT": self.out, "TMPDIR": self.tmp,
            "TOOLS": path("tools"), "BIN_DIR": path("tool-bin"), "DECISIONS_STATE_DIR": path("state")}
        self.addCleanup(self.stop)

    def stop(self):
        import glob
        import signal
        for pidfile in glob.glob(os.path.join(self.out, "*.pid")):
            try:
                with open(pidfile) as fh:
                    os.kill(int(fh.read()), signal.SIGTERM)
            except (OSError, ValueError):
                pass

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.upstream,
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message, **appended):
        """A commit on upstream's main that appends text to files of the package. Returns its hash."""
        for name, text in appended.items():
            with open(os.path.join(self.upstream, "decisions", name.replace("_", ".")), "a") as fh:
                fh.write("\n" + text + "\n")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def install(self, *flags):
        return subprocess.run(["sh", os.path.join(ROOT, "install.sh"), "--repo", self.upstream, *flags], cwd=self.tmp,
                              env=self.env, capture_output=True, text=True, stdin=subprocess.DEVNULL)

    def decide(self, *args):
        return subprocess.run([self.decide_bin, *args], cwd=self.tmp, env=self.env | {"DECISIONS_URL": self.base},
                              capture_output=True, text=True)

    def api(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as r:
            return json.loads(r.read())

    def said(self, name):
        try:
            return open(os.path.join(self.out, name)).read().splitlines()
        except FileNotFoundError:
            return []

    def installs(self):
        return [line for line in self.said("uv") if line.startswith("tool install")]

    def service(self, label):
        import plistlib
        import shlex
        if sys.platform == "darwin":
            return plistlib.load(open(f"{self.home}/Library/LaunchAgents/com.decisions.{label}.plist", "rb"))["ProgramArguments"]
        unit = open(f"{self.home}/.config/systemd/user/decisions-{label}.service").read()
        return shlex.split(next(line for line in unit.splitlines() if line.startswith("ExecStart="))[len("ExecStart="):])

    def test_installs_a_server_and_upgrades_it_keeping_its_data(self):
        import tomllib
        # A machine without a server. Upstream has no releases yet: the head of main it is.
        new = self.install("--port", str(self.port), "--follow", "tags")
        self.assertEqual(new.returncode, 0, new.stdout + new.stderr)
        self.assertIn("has no releases yet", new.stdout)
        self.assertIn(f"\nGUI: {self.base}\n", new.stdout)
        self.assertNotIn("admin token", new.stdout)
        self.assertIn("Settings → Machines → Connect a machine", new.stdout)
        self.assertIn("It only listens on this machine", new.stdout)
        self.assertIn(os.path.dirname(self.decide_bin), new.stdout.split("Next:")[1])  # it's not on PATH: say where
        # The server answers, and knows which commit it is.
        cfg = self.api("/api/config")
        self.assertEqual((cfg["commit"]["hash"], cfg["commit"]["subject"]), (self.first, "one"))
        written = tomllib.load(open(self.conf, "rb"))
        self.assertEqual(written, {"host": "127.0.0.1", "port": self.port, "db": "~/.local/share/decisions/decisions.db",
                                   "token": "", "base_url": "", "follow": "tags", "upstream": self.upstream})
        self.assertEqual(os.stat(self.conf).st_mode & 0o777, 0o600)
        self.assertEqual(self.service("server"), [self.decide_bin, "serve", "--config", self.conf])
        self.assertEqual(self.service("server-update"), [self.decide_bin, "server", "update", "--config", self.conf])
        # What it installed is what its updater would have: there's nothing to update to.
        check = self.decide("server", "update", "--check")
        self.assertEqual((check.returncode, check.stdout[:21]), (0, "nothing to update to:"), check.stdout + check.stderr)
        self.assertEqual(self.decide("create", "--title", "Keep me", "-o", "yes", "-q").stdout.strip(), "D-1")
        config_was = open(self.conf).read()

        # Run again, with the same flags or none: now there's a release, and main is ahead of it. The server moves to
        # the release, with its config and data, and a backup from before.
        second = self.commit("two", markdown_py="# two")
        self.git("tag", "v0.2.0")
        self.commit("three", markdown_py="# three")
        again = self.install("--port", str(self.port))
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn(f"a server is already set up here: keeping {self.conf}", again.stdout)
        self.assertIn("backed up the database to ", again.stdout)
        self.assertIn(f"preparing v0.2.0 ({second[:7]}): two", again.stdout)
        self.assertEqual(self.api("/api/config")["commit"]["hash"], second)
        self.assertEqual(self.api("/api/decisions/D-1")["title"], "Keep me")
        self.assertTrue(self.api("/api/events/verify")["ok"])
        self.assertEqual(open(self.conf).read(), config_was)
        backups = os.listdir(os.path.dirname(self.db) + "/backups")
        self.assertEqual(len(backups), 1)
        self.assertEqual(sqlite3.connect(os.path.join(os.path.dirname(self.db), "backups", backups[0])).execute(
            "SELECT title FROM decisions").fetchall(), [("Keep me",)])
        installs = len(self.installs())

        # What the config says can't be changed with a flag: nothing is touched.
        other = self.install("--network")
        self.assertEqual(other.returncode, 1)
        self.assertIn(f"a server is already set up here, with host = 127.0.0.1 in {self.conf}", other.stderr)
        other = self.install("--follow", "main")
        self.assertEqual(other.returncode, 1)
        self.assertIn("with follow = tags", other.stderr)

        # A release that can't upgrade the database isn't installed: the server runs what it ran.
        self.commit("a table without its migration", store_py='SCHEMA += "CREATE TABLE extra (id TEXT);"')
        self.git("tag", "v0.3.0")
        bad = self.install()
        self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
        self.assertIn("can't be upgraded to the schema of this code", bad.stderr)
        self.assertIn("Nothing was installed or restarted", bad.stderr)
        self.assertEqual(self.api("/api/config")["commit"]["hash"], second)
        self.assertEqual(self.api("/api/decisions/D-1")["title"], "Keep me")
        self.assertEqual(len(self.installs()), installs)

    def test_refuses_before_changing_anything(self):
        unknown = self.install("--frobnicate")
        self.assertEqual((unknown.returncode, unknown.stdout), (2, ""))
        self.assertIn("unknown option: --frobnicate", unknown.stderr)
        gone = subprocess.run(["sh", os.path.join(ROOT, "install.sh"), "--repo", self.upstream + "-gone"],
                              cwd=self.tmp, env=self.env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(gone.returncode, 1)
        self.assertIn("can't reach", gone.stderr)
        self.assertEqual((self.installs(), self.said("service")[1:], os.listdir(self.home)), ([], [], []))
        self.assertEqual(subprocess.run(["sh", os.path.join(ROOT, "install.sh"), "--help"], capture_output=True,
                                        text=True).stdout[:31], "Install the Decisions server on")


class SpacesTest(unittest.TestCase):
    """Spaces are hard boundaries: a space's token sees only that space; the admin token sees all."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = Config(port=0, db=os.path.join(self.tmp, "t.db"), token="admin", webhook_backoff_base=0.1)
        self.httpd, self.store, self.dispatcher = make_server(self.cfg)
        self.cfg.port = self.httpd.server_port
        self.dispatcher.poll_interval = 0.05
        self.dispatcher.start()
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.cfg.port}"
        # Tests name tokens by alias (tok-work); call() swaps in the real secret.
        self.tokens = {}
        self.call("POST", "/api/spaces", {"name": "work", "deadline_days": 1}, expect=201)
        self.call("POST", "/api/spaces", {"name": "private"}, expect=201)
        for space in ("work", "private"):
            t = self.call("POST", "/api/tokens", {"name": "laptop", "space": space}, expect=201)
            self.tokens[f"tok-{space}"] = t["token"]
            self.tokens[f"id-{space}"] = t["id"]

    def tearDown(self):
        self.dispatcher.stop()
        self.httpd.shutdown()
        self.httpd.server_close()

    def call(self, method, path, body=None, token="admin", expect=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json",
                                              "Authorization": f"Bearer {self.tokens.get(token, token)}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                status, text = r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            status, text = e.code, e.read().decode()
        if expect is not None:
            self.assertEqual(status, expect, f"{method} {path}: {text}")
        return json.loads(text) if text.startswith(("{", "[")) else text

    def create(self, token, **extra):
        return self.call("POST", "/api/decisions", {"title": "Which?", "options": ["a", "b"]} | extra,
                         token=token, expect=201)

    def test_space_token_routes_and_isolates(self):
        w = self.create("tok-work")
        p = self.create("tok-private")
        self.assertEqual((w["space"], p["space"]), ("work", "private"))
        ids = lambda token, q="": [d["id"] for d in self.call("GET", "/api/decisions" + q, token=token)["decisions"]]
        self.assertEqual(ids("tok-work"), [w["id"]])
        self.assertEqual(ids("tok-private"), [p["id"]])
        self.assertEqual(ids("admin"), [p["id"], w["id"]])
        self.assertEqual(ids("admin", "?space=work"), [w["id"]])
        # A space token can't create elsewhere; the admin can create anywhere.
        self.call("POST", "/api/decisions", {"title": "x", "space": "private"}, token="tok-work", expect=404)
        self.call("POST", "/api/decisions", {"title": "x", "space": "nope"}, token="admin", expect=404)
        self.assertEqual(self.create("admin", space="private")["space"], "private")
        # With several spaces the admin has to say which.
        err = self.call("POST", "/api/decisions", {"title": "x", "options": ["a", "b"]}, token="admin", expect=400)
        self.assertIn("default, private, work", err["error"])
        self.call("POST", "/api/goals", {"title": "x"}, token="admin", expect=400)
        self.call("POST", "/api/tokens", {"name": "laptop"}, token="admin", expect=400)
        self.assertIsNone(self.call("GET", "/api/config")["space"])
        cfg = self.call("GET", "/api/config", token="tok-work")
        self.assertEqual((cfg["space"], [s["name"] for s in cfg["spaces"]]), ("work", ["work"]))
        self.assertEqual([s["name"] for s in self.call("GET", "/api/config")["spaces"]],
                         ["default", "private", "work"])
        self.call("GET", "/api/decisions", token="wrong", expect=401)

    def test_every_decision_route_hides_other_spaces(self):
        from decisions.server import ROUTES
        p = self.create("tok-private")
        checked = 0
        for method, pattern, name in ROUTES:
            if "/api/decisions/" not in pattern.pattern:
                continue
            path = pattern.pattern.strip("^$").replace("([^/]+)", p["id"], 1).replace("([^/]+)", "1")
            body = {"title": "x", "selected": ["1"], "text": "hi", "status": "manual", "option_ids": ["1"],
                    "url": "http://127.0.0.1:9/", "label": "c", "key": "k", "options": [{"id": "1", "label": "c"}]} if method != "GET" else None
            self.call(method, path + ("?timeout=0" if path.endswith("/wait") else ""), body, token="tok-work",
                      expect=404)
            checked += 1
        self.assertGreater(checked, 15)
        self.call("GET", f"/api/events?decision={p['id']}", token="tok-work", expect=404)
        self.call("GET", f"/api/webhooks?decision={p['id']}", token="tok-work", expect=404)
        self.call("POST", "/api/webhooks", {"url": "http://127.0.0.1:9/", "decision_id": p["id"]},
                  token="tok-work", expect=404)
        # Dependencies stay inside a space too, even for the admin token.
        self.call("POST", "/api/decisions", {"title": "x", "depends_on": [p["id"]]}, token="tok-work", expect=404)
        self.call("POST", "/api/decisions", {"title": "x", "space": "work", "depends_on": [p["id"]]}, expect=404)
        # So do goals: a token can't see another space's goals, or link to them.
        g = self.call("POST", "/api/goals", {"title": "Private goal"}, token="tok-private", expect=201)
        self.assertEqual(g["space"], "private")
        self.call("GET", f"/api/goals/{g['id']}", token="tok-work", expect=404)
        self.assertEqual(self.call("GET", "/api/goals", token="tok-work")["goals"], [])
        self.assertEqual(self.call("GET", "/api/graph", token="tok-work")["nodes"], [])
        self.call("POST", "/api/goals", {"title": "x", "serves": [g["id"]]}, token="tok-work", expect=404)
        self.call("POST", "/api/decisions", {"title": "x", "goals": [g["id"]]}, token="tok-work", expect=404)
        self.call("PATCH", f"/api/decisions/{p['id']}", {"goals": [g["id"]]}, token="tok-private", expect=200)
        # ...and none of it changed anything.
        self.assertEqual(self.call("GET", f"/api/decisions/{p['id']}", token="tok-private")["status"], "open")

    def test_another_spaces_goal_gets_no_listener(self):
        session = {"session_id": "s1", "agent": "claude-code", "machine": "mac", "cwd": "/tmp"}
        d = self.create("tok-private", resume=session)
        goal = self.call("POST", "/api/goals", {"title": "g"}, token="tok-private", expect=201)
        # Waiting on another space's goal leaves no listener on it.
        self.call("GET", f"/api/events?goal={goal['id']}&wait=1", token="tok-work", expect=404)
        self.assertEqual(self.call("GET", f"/api/goals/{goal['id']}/listeners", token="tok-private")["listeners"], [])
    def test_another_space_cant_report_on_or_look_at_machines(self):
        session = {"session_id": "s1", "agent": "claude-code", "machine": "mac", "cwd": "/tmp"}
        d = self.create("tok-private", resume=session)
        goal = self.call("POST", "/api/goals", {"title": "g"}, token="tok-private", expect=201)
        # A heartbeat says nothing about another space's runs and checks, and drops nothing known of them.
        beat = {"machine": "mac", "runs": [{"id": d["id"], "pid": 1, "said": "private"}]}
        self.call("POST", "/api/resumer/heartbeat", beat, token="tok-private", expect=200)
        self.call("POST", "/api/resumer/heartbeat", {
            "machine": "mac", "runs": [{"id": d["id"], "pid": 1, "said": "spoof"}],
            "checks": [{"goal": goal["id"], "condition": "holding", "at": "2030-01-01T00:00:00Z"}]},
            token="tok-work", expect=200)
        self.assertEqual(self.store.run_progress[("mac", d["id"])]["said"], "private")
        self.assertNotIn(goal["id"], self.store.standard_checks)
        # A token sees its own space's machines and the admin's, not another space's.
        for machine, token in (("home-mac", "tok-private"), ("server", "admin")):
            self.call("POST", "/api/resumer/heartbeat", {"machine": machine}, token=token, expect=200)
        seen = lambda token: sorted(r["machine"] for r in self.call("GET", "/api/resumer", token=token)["resumers"])
        self.assertEqual(seen("tok-work"), ["mac", "server"])
        # Each space has a machine called mac: neither stands in for the other.
        self.assertEqual(seen("tok-private"), ["home-mac", "mac", "server"])
        self.assertEqual(seen("admin"), ["home-mac", "mac", "mac", "server"])
        self.assertIsNone(self.call("GET", "/api/resumer?machine=home-mac", token="tok-work")["last_seen"])
        beat = self.call("POST", "/api/resumer/heartbeat", {"machine": "mac"}, token="tok-work", expect=200)
        self.assertNotIn("home-mac", json.dumps(beat))

    def test_machines_of_the_same_name_in_two_spaces_are_told_apart(self):
        session = {"session_id": "s1", "agent": "claude-code", "machine": "mac", "cwd": "/tmp"}
        d = self.create("tok-private", resume=session)
        beat = lambda token, **x: self.call("POST", "/api/resumer/heartbeat", {"machine": "mac"} | x, token=token, expect=200)
        beat("tok-private", pid=1)
        beat("tok-work", pid=2)
        pid = lambda token, q="": self.call("GET", f"/api/resumer?machine=mac{q}", token=token).get("pid")
        self.assertEqual((pid("tok-private"), pid("tok-work")), (1, 2))
        self.assertEqual((pid("admin", "&space=private"), pid("admin", "&space=work")), (1, 2))
        self.assertIsNone(pid("tok-work", "&space=private"))
        online = lambda: self.call("GET", f"/api/decisions/{d['id']}/listeners", token="tok-private")["listeners"][0]["online"]
        self.assertTrue(online())
        # The other space's resumer doesn't wake this one's sessions, so it doesn't make them look reachable.
        self.store.resumers["private", "mac"]["last_seen"] -= 1000
        beat("tok-work", pid=2)
        self.assertFalse(online())
        # The admin's serves every space.
        beat("admin", pid=3)
        self.assertTrue(online())
        self.assertEqual(sorted(t["resumer"]["pid"] for t in self.call("GET", "/api/tokens")["tokens"] if t["resumer"]), [1, 2])
        self.call("DELETE", "/api/resumer?machine=mac", expect=200)
        self.assertEqual(self.call("GET", "/api/resumer")["resumers"], [])

    def test_a_sessions_history_leaves_out_other_spaces(self):
        session = {"session_id": "shared", "agent": "claude-code", "machine": "m", "cwd": "/tmp"}
        self.create("tok-work", resume=session)
        self.call("POST", "/api/feedback", {"kind": "bug", "title": "Private secret", "session": session},
                  token="tok-private", expect=201)
        self.assertNotIn("Private secret", json.dumps(self.call("GET", "/api/sessions/shared", token="tok-work")))
        mine = self.call("GET", "/api/sessions", token="tok-work")["sessions"][0]
        self.assertEqual((mine["spaces"], mine["events"]), (["work"], 1))
        self.assertIn("Private secret", json.dumps(self.call("GET", "/api/sessions/shared")))

    def test_every_route_answers_for_another_space_as_for_nothing(self):
        from decisions.server import ROUTES
        session = {"session_id": "s-private", "agent": "claude-code", "machine": "m", "cwd": "/tmp"}
        d = self.create("tok-private", resume=session)
        post = lambda path, body: self.call("POST", path, body, token="tok-private", expect=201)
        goal = post("/api/goals", {"title": "Private goal"})
        wait = post("/api/waits", {"on": [d["id"]], "resume": session})
        fb = post("/api/feedback", {"kind": "bug", "title": "Private bug"})
        hook = post("/api/webhooks", {"url": "http://127.0.0.1:9/", "decision_id": d["id"]})
        delivery = self.call("GET", "/api/deliveries", token="tok-private")["deliveries"]
        appointed = post(f"/api/goals/{goal['id']}/steward/appoint", {"agent": "claude-code", "machine": "m", "cwd": "/tmp"})["steward"]
        asked = post("/api/permissions", {"session": {k: appointed[k] for k in ("session_id", "agent", "machine")} | {
            "allow": ["Bash(gh:*)"], "why": "PRs"}})
        self.assertEqual(self.call("GET", "/api/permissions", token="tok-work")["asks"], [])
        ids = {"decisions": (d["id"], "D-999"), "permissions": (asked["id"], "pa-000000000000"), "goals": (goal["id"], "G-999"), "waits": (wait["id"], "W-999"),
               "feedback": (fb["id"], "F-999"), "webhooks": (hook["id"], "wh_000000000000"),
               "sessions": ("s-private", "s-nobody"),
               "deliveries": (delivery[0]["id"] if delivery else "dl_private", "dl_nothing")}
        before = self.call("GET", "/api/events?limit=1000")["cursor"]
        for method, pattern, name in ROUTES:
            path = pattern.pattern.strip("^$")
            kind = path.split("/")[2]
            if "([^/]+)" not in path or kind in ("spaces", "tokens"):  # those are the admin's: 403
                continue
            body = None if method == "GET" else {"title": "x", "selected": ["1"], "text": "hi", "status": "manual"}
            answers = []
            for i in ids[kind]:
                url = path.replace("([^/]+)", i, 1).replace("([^/]+)", "1")
                try:
                    answer = self.call(method, url + ("?timeout=0" if name == "wait" else ""), body, token="tok-work")
                except json.JSONDecodeError:
                    self.fail(f"{method} {url}")
                answers.append(json.dumps(answer).replace(i, "ID"))
            self.assertEqual(answers[0], answers[1], f"{method} {path}")
            self.assertIn('"error"', answers[0], f"{method} {path}")
        self.assertEqual(self.call("GET", "/api/events?limit=1000")["cursor"], before)
        # Feedback's unique id doesn't give away its number here either.
        err = self.call("GET", f"/api/feedback/{fb['uid']}", token="tok-work", expect=404)["error"]
        self.assertNotIn(fb["id"], err)

    def test_event_feed_is_scoped(self):
        w = self.create("tok-work")
        p = self.create("tok-private")
        feed = lambda token: {e["decision_id"] or e["space"]
                              for e in self.call("GET", "/api/events", token=token)["events"]}
        self.assertEqual(feed("tok-work"), {w["id"], "work"})  # "work": its space.created and token.created
        self.assertEqual(feed("admin"), {w["id"], p["id"], "work", "private"})

    def test_webhooks_only_hear_their_space(self):
        rx_work, rx_all = Receiver(), Receiver()
        hook = self.call("POST", "/api/webhooks", {"url": rx_work.url, "events": ["decision.created"]},
                         token="tok-work", expect=201)
        self.assertEqual(hook["space"], "work")
        everywhere = self.call("POST", "/api/webhooks", {"url": rx_all.url, "events": ["decision.created"]},
                               expect=201)
        self.assertIsNone(everywhere["space"])
        w = self.create("tok-work")
        p = self.create("tok-private")
        self.assertTrue(rx_all.wait_for(2))
        self.assertTrue(rx_work.wait_for(1))
        time.sleep(0.3)
        self.assertEqual([json.loads(b)["decision"]["id"] for _, b in rx_work.received], [w["id"]])
        self.assertEqual(sorted(json.loads(b)["decision"]["id"] for _, b in rx_all.received), sorted([w["id"], p["id"]]))
        # The work token can't see or touch the admin's all-spaces webhook or its deliveries.
        self.assertEqual([h["id"] for h in self.call("GET", "/api/webhooks", token="tok-work")["webhooks"]],
                         [hook["id"]])
        self.call("DELETE", f"/api/webhooks/{everywhere['id']}", token="tok-work", expect=404)
        self.assertTrue(all(d["space"] == "work" for d in
                            self.call("GET", "/api/deliveries", token="tok-work")["deliveries"]))
        self.assertEqual(len(self.call("GET", "/api/deliveries")["deliveries"]), 3)
        self.assertEqual([x["kind"] for x in
                          self.call("GET", f"/api/decisions/{w['id']}/listeners", token="tok-work")["listeners"]],
                         ["webhook"])

    def test_each_space_has_its_own_hash_chain(self):
        for token in ("tok-work", "tok-private", "tok-work", "tok-private"):
            d = self.create(token)
            self.call("POST", f"/api/decisions/{d['id']}/resolve", {"selected": ["1"]}, token=token, expect=200)
        v = self.call("GET", "/api/events/verify")
        self.assertTrue(v["ok"])
        # Each: space.created, token.created, then two decisions created and resolved.
        self.assertEqual({k: c["events"] for k, c in v["chains"].items()}, {"private": 6, "work": 6})
        self.assertEqual(list(self.call("GET", "/api/events/verify", token="tok-work")["chains"]), ["work"])
        conn = sqlite3.connect(self.cfg.db_path)
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("UPDATE events SET actor='mallory' WHERE seq=(SELECT MIN(seq) FROM events WHERE space='work')")
        conn.commit()
        conn.close()
        v = self.call("GET", "/api/events/verify")
        self.assertFalse(v["ok"])
        self.assertTrue(v["chains"]["private"]["ok"])
        self.assertTrue(self.call("GET", "/api/events/verify", token="tok-private")["ok"])

    def test_idempotency_keys_and_deadlines_are_per_space(self):
        w = self.create("tok-work", idempotency_key="k")
        p = self.create("tok-private", idempotency_key="k")
        self.assertNotEqual(w["id"], p["id"])
        self.assertEqual(self.call("POST", "/api/decisions", {"title": "again", "idempotency_key": "k"},
                                   token="tok-work", expect=200)["id"], w["id"])
        days = lambda d: (datetime.fromisoformat(d["due_at"]) - datetime.fromisoformat(d["created_at"])).days
        self.assertEqual((days(w), days(p)), (1, self.cfg.deadline_days))

    def test_only_the_admin_manages_spaces_and_tokens(self):
        for method, path in (("GET", "/api/tokens"), ("POST", "/api/tokens"), ("POST", "/api/spaces"),
                             ("PATCH", "/api/spaces/work"), ("DELETE", "/api/spaces/work"),
                             ("POST", f"/api/tokens/{self.tokens['id-work']}/roll"),
                             ("PATCH", f"/api/tokens/{self.tokens['id-work']}"),
                             ("DELETE", "/api/resumer?machine=laptop"),
                             ("DELETE", f"/api/tokens/{self.tokens['id-private']}")):
            self.call(method, path, {"name": "x", "space": "work"}, token="tok-work", expect=403)
        # A machine token still sees its own space, and nothing else.
        self.assertEqual([sp["name"] for sp in self.call("GET", "/api/spaces", token="tok-work")["spaces"]], ["work"])
        cfg = self.call("GET", "/api/config", token="tok-work")
        self.assertEqual((cfg["admin"], cfg["space"], [s["name"] for s in cfg["spaces"]]), (False, "work", ["work"]))
        self.assertTrue(self.call("GET", "/api/config")["admin"])

    def test_tokens_are_hashed_shown_once_rolled_and_revoked(self):
        secret, tid = self.tokens["tok-work"], self.tokens["id-work"]
        self.assertTrue(secret.startswith("dk_"))
        conn = sqlite3.connect(self.cfg.db_path)
        stored = conn.execute("SELECT hash FROM tokens WHERE id=?", (tid,)).fetchone()[0]
        conn.close()
        self.assertNotIn(secret, stored)
        listed = {t["id"]: t for t in self.call("GET", "/api/tokens")["tokens"]}
        self.assertNotIn("token", listed[tid])
        self.assertIsNone(listed[tid]["last_used_at"])
        self.call("POST", "/api/resumer/heartbeat", {"machine": "laptop"}, token="tok-work", expect=200)
        t = {t["id"]: t for t in self.call("GET", "/api/tokens")["tokens"]}[tid]
        self.assertIsNotNone(t["last_used_at"])
        self.assertEqual((t["resumer"]["machine"], t["resumer"]["online"]), ("laptop", True))
        rolled = self.call("POST", f"/api/tokens/{tid}/roll", expect=200)
        self.assertEqual((rolled["id"], rolled["space"]), (tid, "work"))
        self.call("GET", "/api/decisions", token="tok-work", expect=401)
        self.assertEqual(self.call("GET", "/api/config", token=rolled["token"])["space"], "work")
        self.call("DELETE", f"/api/tokens/{tid}", expect=200)
        self.call("GET", "/api/decisions", token=rolled["token"], expect=401)
        self.call("POST", "/api/tokens", {"name": "x", "space": "nope"}, expect=404)
        types = [e["type"] for e in self.call("GET", "/api/events?limit=500")["events"]]
        self.assertEqual([t for t in types if t.startswith("token.")],
                         ["token.created", "token.created", "token.rolled", "token.revoked"])
        self.assertNotIn(rolled["token"], json.dumps(self.call("GET", "/api/events?limit=500")))

    def test_moving_a_token_to_another_space(self):
        tid = self.tokens["id-work"]
        w = self.create("tok-work")
        self.call("PATCH", f"/api/tokens/{tid}", {"space": "nope"}, expect=404)
        self.call("PATCH", f"/api/tokens/{tid}", {"name": ""}, expect=400)
        self.call("PATCH", "/api/tokens/tok_nope", {"space": "private"}, expect=404)
        before = len(self.call("GET", "/api/events?limit=500")["events"])
        self.assertEqual(self.call("PATCH", f"/api/tokens/{tid}", {"space": "work"}, expect=200)["space"], "work")
        self.assertEqual(len(self.call("GET", "/api/events?limit=500")["events"]), before)  # nothing changed
        moved = self.call("PATCH", f"/api/tokens/{tid}", {"space": "private", "name": "desk"}, expect=200)
        self.assertEqual((moved["space"], moved["name"]), ("private", "desk"))
        self.assertNotIn("token", moved)
        # The same secret now sees private, and work no more.
        self.assertEqual(self.call("GET", "/api/config", token="tok-work")["space"], "private")
        self.call("GET", f"/api/decisions/{w['id']}", token="tok-work", expect=404)
        self.assertEqual(self.create("tok-work")["space"], "private")
        # Logged in both spaces' chains.
        events = [e for e in self.call("GET", "/api/events?limit=500")["events"] if e["type"] == "token.updated"]
        self.assertEqual([e["space"] for e in events], ["work", "private"])
        self.assertEqual(events[0]["data"], {"token_id": tid, "name": "desk",
                                             "changes": {"name": ["laptop", "desk"], "space": ["work", "private"]}})
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])
        counts = {sp["name"]: sp["tokens"] for sp in self.call("GET", "/api/spaces")["spaces"]}
        self.assertEqual((counts["work"], counts["private"]), (0, 2))

    def test_a_machine_opts_in_to_its_sessions_being_asked_for_feedback(self):
        tid = self.tokens["id-work"]
        beat = lambda token: self.call("POST", "/api/resumer/heartbeat", {"machine": "m"}, token=token, expect=200)
        self.assertFalse(self.call("GET", "/api/tokens")["tokens"][0]["feedback"])
        self.assertFalse(beat("tok-work")["feedback"])
        self.call("PATCH", f"/api/tokens/{tid}", {"feedback": "yes"}, expect=400)
        self.call("PATCH", f"/api/tokens/{tid}", {"feedback": True}, token="tok-work", expect=403)
        self.assertTrue(self.call("PATCH", f"/api/tokens/{tid}", {"feedback": True}, expect=200)["feedback"])
        self.assertEqual((beat("tok-work")["feedback"], beat("tok-private")["feedback"], beat("admin")["feedback"]),
                         (True, False, False))
        event = self.call("GET", "/api/events?limit=500")["events"][-1]
        self.assertEqual((event["type"], event["space"], event["data"]["changes"]),
                         ("token.updated", "work", {"feedback": [False, True]}))
        # Renaming it leaves it opted in.
        self.assertTrue(self.call("PATCH", f"/api/tokens/{tid}", {"name": "desk"}, expect=200)["feedback"])
        self.assertFalse(self.call("PATCH", f"/api/tokens/{tid}", {"feedback": False}, expect=200)["feedback"])

    def test_feedback_stays_in_its_space(self):
        session = {"session_id": "s1", "agent": "codex", "machine": "m"}
        f = self.call("POST", "/api/feedback", {"kind": "bug", "title": "x", "session": session}, token="tok-work",
                      expect=201)
        self.assertEqual(f["space"], "work")
        self.call("POST", "/api/feedback", {"kind": "bug", "title": "x"}, expect=400)  # the admin says which space
        self.call("POST", "/api/feedback", {"kind": "bug", "title": "x", "space": "work"}, token="tok-private", expect=404)
        ids = lambda token, q="": [x["id"] for x in self.call("GET", f"/api/feedback{q}", token=token)["feedback"]]
        self.assertEqual((ids("tok-work"), ids("tok-private"), ids("admin"), ids("admin", "?space=private")),
                         (["F-1"], [], ["F-1"], []))
        self.call("GET", "/api/feedback/F-1", token="tok-private", expect=404)
        self.call("PATCH", "/api/feedback/F-1", {"status": "done"}, token="tok-private", expect=404)
        # A machine only hears about its own space's sessions, and can't report on another's.
        d = self.create("tok-work", resume=session | {"session_id": "s2"})
        self.call("POST", f"/api/decisions/{d['id']}/cancel", {}, expect=200)
        from unittest import mock
        from decisions import store as st
        with mock.patch.object(st, "FEEDBACK_QUIET", 0):
            due = lambda token: [s["session_id"] for s in
                                 self.call("GET", "/api/feedback/due?machine=m", token=token)["sessions"]]
            self.assertEqual((due("tok-work"), due("tok-private")), (["s2"], []))
        ask = {"session_id": "s2", "agent": "codex", "machine": "m"}
        self.call("POST", "/api/feedback/asks", ask | {"status": "started"}, token="tok-work", expect=201)
        self.call("POST", "/api/feedback/asks", ask | {"status": "finished"}, token="tok-private", expect=404)
        self.assertEqual(self.call("GET", "/api/feedback", token="tok-private")["asks"], [])
        self.assertTrue(self.call("GET", "/api/events/verify")["ok"])
        # A space with feedback isn't empty.
        self.call("DELETE", "/api/spaces/work", expect=409)

    def test_forgetting_resumers(self):
        seen = lambda: [r["machine"] for r in self.call("GET", "/api/resumer")["resumers"]]
        self.call("POST", "/api/resumer/heartbeat", {"machine": "laptop"}, token="tok-work", expect=200)
        self.call("POST", "/api/resumer/heartbeat", {"machine": "server"}, expect=200)
        self.assertEqual(sorted(seen()), ["laptop", "server"])
        self.call("DELETE", "/api/resumer?machine=server", expect=200)
        self.call("DELETE", "/api/resumer?machine=server", expect=404)
        self.assertEqual(seen(), ["laptop"])
        # Deleting a machine's token takes its resumer off the list too.
        self.call("DELETE", f"/api/tokens/{self.tokens['id-work']}", expect=200)
        self.assertEqual(seen(), [])

    def test_space_lifecycle(self):
        self.call("POST", "/api/spaces", {"name": "work"}, expect=409)
        self.call("POST", "/api/spaces", {"name": "Not OK"}, expect=400)
        self.call("POST", "/api/spaces", {"name": "home", "deadline_days": -1}, expect=400)
        sp = self.call("PATCH", "/api/spaces/private", {"deadline_days": 30}, expect=200)
        self.assertEqual((sp["deadline_days"], sp["effective_deadline_days"]), (30, 30))
        sp = self.call("PATCH", "/api/spaces/private", {"deadline_days": None}, expect=200)
        self.assertEqual((sp["deadline_days"], sp["effective_deadline_days"]), (None, self.cfg.deadline_days))
        # Each space gets a color no other has, unless it's given one; the GUI reads them from the config.
        colors = lambda: {s["name"]: s["color"] for s in self.call("GET", "/api/config")["spaces"]}
        self.assertEqual(colors()["default"], "indigo")
        self.assertEqual(len(set(colors().values())), 3)
        self.call("POST", "/api/spaces", {"name": "home", "color": "mauve"}, expect=400)
        self.assertEqual(self.call("POST", "/api/spaces", {"name": "home", "color": "indigo"}, expect=201)["color"], "indigo")
        self.call("PATCH", "/api/spaces/home", {"color": "mauve"}, expect=400)
        self.call("PATCH", "/api/spaces/home", {"color": "slate"}, token="tok-work", expect=403)
        before = self.call("GET", "/api/events/verify")["chains"]["home"]["events"]
        sp = self.call("PATCH", "/api/spaces/home", {"color": "slate", "deadline_days": 2}, expect=200)
        self.assertEqual((sp["color"], sp["deadline_days"], colors()["home"]), ("slate", 2, "slate"))
        self.call("PATCH", "/api/spaces/home", {"color": "slate"}, expect=200)  # no change, no event
        self.assertEqual(self.call("GET", "/api/events/verify")["chains"]["home"]["events"], before + 1)
        self.call("DELETE", "/api/spaces/home", expect=200)
        self.create("tok-work")
        self.call("DELETE", "/api/spaces/work", expect=409)
        gone = self.call("DELETE", "/api/spaces/private", expect=200)
        self.assertEqual(gone["revoked_tokens"], [self.tokens["id-private"]])
        self.call("GET", "/api/decisions", token="tok-private", expect=401)
        self.assertEqual([s["name"] for s in self.call("GET", "/api/spaces")["spaces"]], ["default", "work"])
        # The space a database starts with goes like any other, once it's empty.
        goal = self.call("POST", "/api/goals", {"title": "x", "space": "default"}, expect=201)
        self.assertIn("goals", self.call("DELETE", "/api/spaces/default", expect=409)["error"])
        self.store.conn.execute("DELETE FROM goals WHERE id=?", (goal["id"],))
        self.call("DELETE", "/api/spaces/default", expect=200)
        # With one space left, the admin's new decisions and tokens go there, and it can't be deleted.
        self.assertEqual(self.call("GET", "/api/config")["space"], "work")
        self.assertEqual(self.create("admin")["space"], "work")
        self.assertEqual(self.call("POST", "/api/tokens", {"name": "laptop"}, expect=201)["space"], "work")
        self.assertIn("only space", self.call("DELETE", "/api/spaces/work", expect=409)["error"])
        self.assertTrue(self.call("GET", "/api/events/verify")["chains"]["default"]["ok"])
        # And it doesn't come back when the database is opened again.
        from decisions.store import Store
        again = Store(self.cfg)
        self.assertEqual([s["name"] for s in again.list_spaces()], ["work"])
        again.conn.close()
        # Its chain stays verifiable after it's gone.
        self.assertTrue(self.call("GET", "/api/events/verify")["chains"]["private"]["ok"])

    def test_space_set_says_what_deadline_days_takes(self):
        import contextlib
        import io
        from unittest import mock
        from decisions import cli
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"DECISIONS_URL": self.base, "DECISIONS_TOKEN": "admin"}), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(["space", "set", "work", "--deadline-days", "soon"])
            days = lambda: next(s for s in self.call("GET", "/api/spaces")["spaces"] if s["name"] == "work")["deadline_days"]
            self.assertIn("`default`", err.getvalue())
            self.assertEqual(days(), 1)
            cli.main(["space", "set", "work", "--deadline-days", "default"])
            self.assertIsNone(days())

    def test_without_an_admin_token_machine_tokens_still_route(self):
        from decisions.store import Store
        store = Store(Config(db=os.path.join(self.tmp, "open.db")))
        store.create_space({"name": "work"}, "me")
        t = store.create_token({"name": "laptop", "space": "work"}, "me")
        self.assertTrue(store.scope_for("").everything)
        self.assertTrue(store.scope_for("anything").everything)
        self.assertEqual((store.scope_for(t["token"]).default, store.scope_for(t["token"]).token), ("work", t["id"]))


class SchemaTest(unittest.TestCase):
    """Upgrading the code keeps the data: databases are versioned and migrated when they're opened."""

    def setUp(self):
        self.db = os.path.join(tempfile.mkdtemp(), "t.db")

    def open(self):
        from decisions.store import Store
        return Store(Config(db=self.db))

    def version(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()

    def upgraded(self, schema, migration):
        """Patch the store to a next version with `schema` appended to SCHEMA and reached by `migration`."""
        from unittest import mock
        from decisions import store
        return mock.patch.multiple(store, SCHEMA=store.SCHEMA + schema, SCHEMA_VERSION=store.SCHEMA_VERSION + 1,
                                   MIGRATIONS=store.MIGRATIONS | {store.SCHEMA_VERSION + 1: migration})

    def test_every_version_after_the_first_has_a_migration(self):
        from decisions.store import MIGRATIONS, SCHEMA_VERSION
        self.assertEqual(sorted(MIGRATIONS), list(range(2, SCHEMA_VERSION + 1)))

    def test_a_new_database_is_at_the_current_version(self):
        from decisions.store import SCHEMA_VERSION
        self.assertIsNone(self.open().schema_was)
        self.assertEqual(self.version(), SCHEMA_VERSION)
        self.assertEqual(self.open().schema_was, SCHEMA_VERSION)

    def test_a_database_from_before_versions_is_adopted_with_its_data(self):
        from unittest import mock
        from decisions import store as st
        # Such a database has the first versioned schema, so this is as if SCHEMA were still at version 1.
        with mock.patch.multiple(st, SCHEMA_VERSION=1, MIGRATIONS={}):
            store = self.open()
            goal = store.create_goal({"title": "Keep me"}, "me")
            store.conn.execute("PRAGMA user_version=0")
            store.conn.close()
            store = self.open()
            self.assertEqual((store.schema_was, self.version()), (0, 1))
            self.assertEqual(store.get_goal(goal["id"])["title"], "Keep me")

    def test_a_migration_carries_the_data_over(self):
        from decisions.store import SCHEMA_VERSION as was
        store = self.open()
        goal = store.create_goal({"title": "Keep me"}, "me")
        store.conn.close()

        def migrate(conn):
            conn.execute("ALTER TABLE goals ADD COLUMN shouted TEXT NOT NULL DEFAULT ''")
            conn.execute("UPDATE goals SET shouted = upper(title)")
            conn.execute("CREATE INDEX goals_by_shouted ON goals(shouted)")

        with self.upgraded("ALTER TABLE goals ADD COLUMN shouted TEXT NOT NULL DEFAULT '';"
                           "CREATE INDEX goals_by_shouted ON goals(shouted);", migrate):
            store = self.open()
            self.assertEqual((store.schema_was, self.version()), (was, was + 1))
            self.assertEqual(store.get_goal(goal["id"])["title"], "Keep me")
            self.assertEqual(store.conn.execute("SELECT shouted FROM goals").fetchone()[0], "KEEP ME")
            self.assertTrue(store.verify_chain()["ok"])
            store.create_goal({"title": "Still works"}, "me")
            store.conn.close()
            self.assertEqual(self.open().schema_was, was + 1)

    def test_version_2_gives_spaces_colors(self):
        from decisions import store as st
        store = self.open()
        for name in ("private", "work"):
            store.create_space({"name": name, "deadline_days": 3}, "me")
        goal = store.create_goal({"title": "Keep me", "space": "work"}, "me")
        # Back to version 1: spaces without the column, and nothing later versions added.
        store.conn.execute("ALTER TABLE spaces DROP COLUMN color")
        self.before_feedback(store.conn)
        store.conn.execute("PRAGMA user_version=1")
        store.conn.close()
        store = self.open()
        self.assertEqual((store.schema_was, self.version()), (1, st.SCHEMA_VERSION))
        spaces = {s["name"]: s for s in store.list_spaces()}
        self.assertEqual({n: s["color"] for n, s in spaces.items()}, {"default": "indigo", "private": "teal", "work": "orange"})
        self.assertEqual(spaces["work"]["deadline_days"], 3)
        self.assertEqual(store.get_goal(goal["id"])["title"], "Keep me")
        self.assertTrue(store.verify_chain()["ok"])
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(st.SCHEMA)
        self.assertEqual(st.schema_differences(st.schema_structure(store.conn), st.schema_structure(fresh)), [])

    @staticmethod
    def before_feedback(conn):
        """Take a database back to before version 3."""
        SchemaTest.before_files(conn)
        conn.execute("ALTER TABLE tokens DROP COLUMN feedback")
        conn.execute("DROP TABLE feedback")
        conn.execute("DROP TABLE feedback_asks")

    def test_version_3_adds_feedback_and_leaves_machines_opted_out(self):
        from decisions import store as st
        store = self.open()
        token = store.create_token({"name": "laptop"}, "me")
        goal = store.create_goal({"title": "Keep me"}, "me")
        self.before_feedback(store.conn)
        store.conn.execute("PRAGMA user_version=2")
        store.conn.close()
        store = self.open()
        self.assertEqual((store.schema_was, self.version()), (2, st.SCHEMA_VERSION))
        kept = store.list_tokens()[0]
        self.assertEqual((kept["id"], kept["name"], kept["feedback"]), (token["id"], "laptop", False))
        self.assertEqual(store.scope_for(token["token"]).token, token["id"])
        self.assertEqual(store.get_goal(goal["id"])["title"], "Keep me")
        self.assertTrue(store.verify_chain()["ok"])
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(st.SCHEMA)
        self.assertEqual(st.schema_differences(st.schema_structure(store.conn), st.schema_structure(fresh)), [])
        self.assertEqual(store.send_feedback({"kind": "bug", "title": "x"}, "agent")["id"], "F-1")
        self.assertTrue(store.update_token(token["id"], {"feedback": True}, "me")["feedback"])
        self.assertTrue(store.verify_chain()["ok"])

    def test_version_4_keeps_the_sessions_that_were_asked(self):
        from decisions import store as st
        store = self.open()
        store.feedback_ask({"status": "started", "session_id": "s1", "agent": "codex", "machine": "m",
                            "about": ["D-1"]}, "resumer")
        store.conn.execute("ALTER TABLE feedback_asks DROP COLUMN bumps")
        self.before_uids(store.conn)
        store.conn.execute("PRAGMA user_version=3")
        store.conn.close()
        store = self.open()
        self.assertEqual((store.schema_was, self.version()), (3, st.SCHEMA_VERSION))
        ask = store.list_feedback()["asks"][0]
        self.assertEqual((ask["session_id"], ask["about"], ask["status"], ask["bumps"]), ("s1", ["D-1"], "started", []))
        self.assertTrue(store.verify_chain()["ok"])
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(st.SCHEMA)
        self.assertEqual(st.schema_differences(st.schema_structure(store.conn), st.schema_structure(fresh)), [])

    @staticmethod
    def before_uids(conn):
        """Take a database back to before version 5."""
        SchemaTest.before_files(conn)
        conn.execute("DROP INDEX feedback_by_uid")
        conn.execute("ALTER TABLE feedback DROP COLUMN uid")

    def test_version_5_gives_the_feedback_there_is_unique_ids(self):
        from decisions import store as st
        store = self.open()
        sent = [store.send_feedback({"kind": "bug", "title": f"bug {n}", "body": "text"}, "agent") for n in (1, 2, 3)]
        store.update_feedback("F-2", {"status": "dismissed", "note": "not ours"}, "me")
        self.before_uids(store.conn)
        store.conn.execute("PRAGMA user_version=4")
        store.conn.close()
        store = self.open()
        self.assertEqual((store.schema_was, self.version()), (4, st.SCHEMA_VERSION))
        kept = store.list_feedback("all")["feedback"][::-1]
        self.assertEqual([(f["id"], f["title"], f["body"], f["status"], f["status_note"], f["created_at"]) for f in kept],
                         [(f["id"], f["title"], "text", "dismissed" if f["id"] == "F-2" else "open",
                           "not ours" if f["id"] == "F-2" else "", f["created_at"]) for f in sent])
        uids = [f["uid"] for f in kept]
        self.assertEqual(len(set(uids)), 3)
        for uid in uids:
            self.assertRegex(uid, r"^fb-[0-9a-f]{10}$")
        self.assertEqual(store.get_feedback(uids[2])["id"], "F-3")
        self.assertTrue(store.verify_chain()["ok"])
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(st.SCHEMA)
        self.assertEqual(st.schema_differences(st.schema_structure(store.conn), st.schema_structure(fresh)), [])
        self.assertEqual(store.send_feedback({"kind": "bug", "title": "x"}, "agent")["id"], "F-4")

    @staticmethod
    def before_files(conn):
        """Take a database back to before version 6."""
        SchemaTest.before_decision_visuals(conn)
        conn.execute("DROP TABLE files")

    def test_version_6_adds_files_and_keeps_proofs_agreed(self):
        from decisions import store as st
        store = self.open()
        gid = store.create_goal({"title": "Keep me"}, "me")["id"]
        p = store.set_proof(gid, {"success": "it works", "command": "./prove.sh", "machine": "mb"}, "agent")["proof"]
        store.agree_proof(gid, {"hash": p["hash"]}, "me")
        # A proof stored before visuals has neither visuals nor `judged`.
        with store.tx():
            old = {k: v for k, v in json.loads(store.conn.execute("SELECT proof FROM goals").fetchone()[0]).items()
                   if k not in ("visuals", "judged")}
            store.conn.execute("UPDATE goals SET proof=?", (json.dumps(old),))
        self.before_files(store.conn)
        store.conn.execute("PRAGMA user_version=5")
        store.conn.close()
        store = self.open()
        self.assertEqual((store.schema_was, self.version()), (5, st.SCHEMA_VERSION))
        kept = store.get_goal(gid)["proof"]
        self.assertEqual((kept["hash"], kept["agreed"]["by"], kept["visuals"], kept["judged"]), (p["hash"], "me", [], False))
        # Proposing it again unchanged keeps the agreement: the hash is the same.
        again = store.set_proof(gid, {"success": "it works", "command": "./prove.sh", "machine": "mb"}, "agent")["proof"]
        self.assertEqual((again["hash"], again["agreed"]["by"]), (p["hash"], "me"))
        self.assertTrue(store.verify_chain()["ok"])
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(st.SCHEMA)
        self.assertEqual(st.schema_differences(st.schema_structure(store.conn), st.schema_structure(fresh)), [])
        import base64
        shown = store.set_proof(gid, {"success": "it works", "command": "./prove.sh", "machine": "mb", "visuals": [
            {"path": "a.png", "content_base64": base64.b64encode(b"png").decode()}]}, "agent")["proof"]["visuals"]
        self.assertEqual(store.goal_file(gid, shown[0]["sha256"]), ("image/png", b"png"))

    @staticmethod
    def before_decision_visuals(conn):
        """Take a database back to before version 7."""
        SchemaTest.before_waits(conn)
        conn.execute("ALTER TABLE decisions DROP COLUMN visuals")

    @staticmethod
    def before_waits(conn):
        """Take a database back to before version 8."""
        SchemaTest.before_priorities(conn)
        conn.execute("DROP TABLE waits")

    @staticmethod
    def before_priorities(conn):
        """Take a database back to before version 9."""
        SchemaTest.before_standards(conn)
        for column in ("priority", "due_reason", "fallback", "remind_at"):
            conn.execute(f"ALTER TABLE decisions DROP COLUMN {column}")

    @staticmethod
    def before_stewards(conn):
        """Take a database back to before version 12: the session to wake is the proof's `resume`."""
        SchemaTest.before_leashes(conn)
        for gid, proof, steward in conn.execute("SELECT id, proof, steward FROM goals WHERE proof IS NOT NULL").fetchall():
            old = json.loads(proof) | {"resume": json.loads(steward) if steward else None}
            conn.execute("UPDATE goals SET proof=? WHERE id=?", (json.dumps(old), gid))
        conn.execute("ALTER TABLE goals DROP COLUMN steward")
        conn.execute("ALTER TABLE goals DROP COLUMN pause")

    @staticmethod
    def before_leashes(conn):
        """Take a database back to before version 14."""
        conn.execute("DROP TABLE leashes")
        conn.execute("DROP TABLE permission_asks")

    @staticmethod
    def before_checked_at(conn):
        """Take a database back to before version 11."""
        SchemaTest.before_stewards(conn)
        conn.execute("ALTER TABLE goals DROP COLUMN checked_at")

    @staticmethod
    def before_standards(conn):
        """Take a database back to before version 10."""
        SchemaTest.before_checked_at(conn)
        for column in ("kind", "condition"):
            conn.execute(f"ALTER TABLE goals DROP COLUMN {column}")

    def test_version_7_gives_decisions_visuals_and_keeps_their_options(self):
        from decisions import store as st
        store = self.open()
        d = store.create_decision({"title": "Keep me", "context": "why", "options": [
            {"label": "A", "image": "https://example.com/a.png"}]}, "agent")[0]
        self.before_decision_visuals(store.conn)
        store.conn.execute("PRAGMA user_version=6")
        store.conn.close()
        store = self.open()
        self.assertEqual((store.schema_was, self.version()), (6, st.SCHEMA_VERSION))
        kept = store.get_decision(d["id"])
        self.assertEqual((kept["title"], kept["context"], kept["visuals"], kept["options"][0]["image"]),
                         ("Keep me", "why", [], "https://example.com/a.png"))
        self.assertTrue(store.verify_chain()["ok"])
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(st.SCHEMA)
        self.assertEqual(st.schema_differences(st.schema_structure(store.conn), st.schema_structure(fresh)), [])
        import base64
        shown = store.update_decision(d["id"], {"visuals": [
            {"path": "a.png", "content_base64": base64.b64encode(b"png").decode()}]}, "agent")["visuals"]
        self.assertEqual(store.decision_file(d["id"], shown[0]["sha256"]), ("image/png", b"png"))
        self.assertTrue(store.verify_chain()["ok"])

    def test_version_8_adds_waits_and_keeps_everything_else(self):
        from decisions import store as st
        store = self.open()
        resume = {"session_id": "s", "agent": "claude-code", "machine": "mb"}
        d = store.create_decision({"title": "Keep me", "options": [{"label": "A"}], "resume": resume}, "agent")[0]
        gid = store.create_goal({"title": "Keep me too"}, "me")["id"]
        store.resolve(d["id"], {"selected": ["1"]}, "me")
        self.before_waits(store.conn)
        store.conn.execute("PRAGMA user_version=7")
        store.conn.close()
        store = self.open()
        self.assertEqual((store.schema_was, self.version()), (7, st.SCHEMA_VERSION))
        kept = store.get_decision(d["id"])
        self.assertEqual((kept["status"], kept["resume_state"]["status"], kept["waits"]), ("resolved", "pending", []))
        self.assertEqual(store.get_goal(gid)["title"], "Keep me too")
        self.assertTrue(store.verify_chain()["ok"])
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(st.SCHEMA)
        self.assertEqual(st.schema_differences(st.schema_structure(store.conn), st.schema_structure(fresh)), [])
        self.assertEqual(store.create_wait({"on": [gid], "resume": resume}, "agent")["id"], "W-1")
        self.assertTrue(store.verify_chain()["ok"])

    def test_version_9_gives_decisions_a_priority_and_keeps_their_deadlines(self):
        from decisions import store as st
        store = self.open()
        soon = store.create_decision({"title": "Keep me", "options": [{"label": "A"}]}, "agent")[0]
        done = store.create_decision({"title": "Decided", "options": [{"label": "A"}]}, "agent")[0]
        store.resolve(done["id"], {"selected": ["1"], "note": "why"}, "me")
        self.before_priorities(store.conn)
        store.conn.execute("PRAGMA user_version=8")
        store.conn.close()
        store = self.open()
        self.assertEqual((store.schema_was, self.version()), (8, st.SCHEMA_VERSION))
        kept = store.get_decision(soon["id"])
        self.assertEqual([kept[k] for k in ("title", "status", "due_at", "priority", "due_reason", "fallback", "remind_at")],
                         ["Keep me", "open", soon["due_at"], "normal", "", None, None])
        self.assertEqual(store.get_decision(done["id"])["resolution"]["note"], "why")
        self.assertTrue(store.verify_chain()["ok"])
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(st.SCHEMA)
        self.assertEqual(st.schema_differences(st.schema_structure(store.conn), st.schema_structure(fresh)), [])
        high = store.update_decision(soon["id"], {"priority": "high"}, "me")
        self.assertEqual((high["priority"], high["due_at"]), ("high", None))
        self.assertTrue(store.verify_chain()["ok"])

    def test_version_10_makes_the_goals_there_are_outcomes(self):
        from decisions import store as st
        store = self.open()
        gid = store.create_goal({"title": "Keep me"}, "me")["id"]
        p = store.set_proof(gid, {"success": "it works", "command": "true", "machine": "mb"}, "agent")["proof"]
        store.agree_proof(gid, {"hash": p["hash"]}, "me")
        self.before_standards(store.conn)
        store.conn.execute("PRAGMA user_version=9")
        store.conn.close()
        store = self.open()
        self.assertEqual((store.schema_was, self.version()), (9, st.SCHEMA_VERSION))
        kept = store.get_goal(gid)
        self.assertEqual((kept["title"], kept["kind"], kept["standard"], kept["proof"]["hash"], bool(kept["proof"]["agreed"])),
                         ("Keep me", "outcome", None, p["hash"], True))
        self.assertTrue(store.verify_chain()["ok"])
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(st.SCHEMA)
        self.assertEqual(st.schema_differences(st.schema_structure(store.conn), st.schema_structure(fresh)), [])
        standard = store.create_goal({"title": "Hold it", "kind": "standard"}, "me")
        self.assertEqual(standard["standard"]["condition"], "unchecked")
        self.assertTrue(store.verify_chain()["ok"])

    def test_version_11_keeps_when_a_standard_was_last_checked(self):
        from decisions import store as st
        store = self.open()
        outcome = store.create_goal({"title": "Ship it"}, "me")["id"]
        gids = [store.create_goal({"title": t, "kind": "standard"}, "me")["id"] for t in ("Checked", "Never checked")]
        for gid in gids:
            p = store.set_proof(gid, {"success": "it holds", "command": "true", "machine": "mb"}, "agent")["proof"]
            store.agree_proof(gid, {"hash": p["hash"]}, "me")
        store.report_condition(gids[0], {"hash": p["hash"], "condition": "holding"}, "resumer")
        before = [store.get_goal(g) for g in (outcome, *gids)]
        self.before_checked_at(store.conn)
        store.conn.execute("PRAGMA user_version=10")
        store.conn.close()
        store = self.open()
        self.assertEqual((store.schema_was, self.version()), (10, st.SCHEMA_VERSION))
        self.assertEqual([store.get_goal(g) for g in (outcome, *gids)], before)
        checked = dict(store.conn.execute("SELECT id, checked_at FROM goals").fetchall())
        self.assertEqual(checked, {outcome: None, gids[0]: before[1]["standard"]["since"], gids[1]: None})
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(st.SCHEMA)
        self.assertEqual(st.schema_differences(st.schema_structure(store.conn), st.schema_structure(fresh)), [])
        self.assertTrue(store.verify_chain()["ok"])

    def test_version_12_makes_the_session_of_a_proof_the_goals_steward(self):
        from decisions import store as st
        store = self.open()
        session = {"session_id": "s1", "agent": "claude-code", "machine": "mb", "cwd": "/w", "permissions": "auto"}
        owned, unowned, bare = (store.create_goal({"title": t}, "agent")["id"] for t in ("Owned", "Unowned", "No proof"))
        for gid in (owned, unowned):
            p = store.set_proof(gid, {"success": "it works", "command": "true", "machine": "mb"}, "agent")["proof"]
        # As the versions before logged it: the session is in the proof, and in its event.
        store.conn.execute("UPDATE goals SET steward=? WHERE id=?", (json.dumps(session), owned))
        with store.tx():
            store._event(None, "goal.told", "me", {"text": "nobody there"}, goal_id=owned)
            store._event(None, "proof.retargeted", "agent", {"hash": p["hash"], "resume": session}, goal_id=owned)
        store.agree_proof(owned, {"hash": p["hash"]}, "me")
        before = [store.get_goal(g) for g in (owned, unowned, bare)]
        self.before_stewards(store.conn)
        store.conn.execute("PRAGMA user_version=11")
        store.conn.close()
        store = self.open()
        self.assertEqual((store.schema_was, self.version()), (11, st.SCHEMA_VERSION))
        self.assertEqual([store.get_goal(g) for g in (owned, unowned, bare)], before)
        kept = store.get_goal(owned)
        self.assertEqual((kept["steward"], kept["steward_state"]["status"], kept["steward_state"]["trigger"], bool(kept["proof"]["agreed"])),
                         (session, "pending", "proof.agreed", True))
        self.assertNotIn("resume", kept["proof"])
        self.assertEqual([store.get_goal(g)["steward"] for g in (unowned, bare)], [None, None])
        # What was said before that session came to own it was for nobody then, and doesn't wake it by itself now.
        store.goal_resume_event(owned, {"status": "finished", "trigger_seq": kept["steward_state"]["trigger_seq"]}, "resumer")
        self.assertEqual(store.get_goal(owned)["steward_state"]["status"], "finished")
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(st.SCHEMA)
        self.assertEqual(st.schema_differences(st.schema_structure(store.conn), st.schema_structure(fresh)), [])
        self.assertTrue(store.verify_chain()["ok"])

    def test_version_13_leaves_the_standards_there_are_unpaused(self):
        from decisions import store as st
        store = self.open()
        outcome = store.create_goal({"title": "Ship it"}, "me")["id"]
        gid = store.create_goal({"title": "Kept", "kind": "standard"}, "me")["id"]
        p = store.set_proof(gid, {"success": "it holds", "command": "true", "machine": "mb"}, "agent")["proof"]
        store.agree_proof(gid, {"hash": p["hash"]}, "me")
        store.report_condition(gid, {"hash": p["hash"], "condition": "breached"}, "resumer")
        before = [store.get_goal(g) for g in (outcome, gid)]
        self.before_leashes(store.conn)
        store.conn.execute("ALTER TABLE goals DROP COLUMN pause")
        store.conn.execute("PRAGMA user_version=12")
        store.conn.close()
        store = self.open()
        self.assertEqual((store.schema_was, self.version()), (12, st.SCHEMA_VERSION))
        self.assertEqual([store.get_goal(g) for g in (outcome, gid)], before)
        kept = store.get_goal(gid)["standard"]
        self.assertEqual((kept["condition"], kept["paused"], kept["pause_asked"]), ("breached", None, None))
        until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.assertEqual(store.agree_pause(gid, {"until": until, "reason": "maintenance"}, "me")["standard"]["paused"]["by"], "me")
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(st.SCHEMA)
        self.assertEqual(st.schema_differences(st.schema_structure(store.conn), st.schema_structure(fresh)), [])
        self.assertTrue(store.verify_chain()["ok"])

    def test_version_14_keeps_what_the_user_gave_each_unattended_session(self):
        from decisions import store as st
        store = self.open()
        gid = store.create_goal({"title": "Close the tickets"}, "me")["id"]
        std = store.create_goal({"title": "Kept", "kind": "standard"}, "me")["id"]
        where = {"agent": "codex", "machine": "mb", "cwd": "/tickets", "permissions": "workspace-write"}
        first = store.appoint_steward(gid, where, "me")["steward"]["session_id"]
        store.set_steward(gid, {"steward": {"session_id": "thread", "agent": "codex", "machine": "mb", "started_as": first}}, "agent")
        start = {"agent": "claude-code", "machine": "mb", "cwd": "/std", "allow": ["WebFetch"]}
        p = store.set_proof(std, {"success": "it holds", "command": "true", "machine": "mb", "start": start}, "agent")["proof"]
        store.agree_proof(std, {"hash": p["hash"], "start": p["start"]}, "me")
        g = store.report_condition(std, {"hash": p["hash"], "condition": "breached", "checks": 1}, "resumer")
        store.record_start(std, {"trigger_seq": g["standard"]["start"]["trigger_seq"], "session_id": "s-std",
                                 "agent": "claude-code", "cwd": "/std"}, "resumer")
        leashes = lambda: {r["session_id"]: (r["goal_id"], r["kind"], json.loads(r["given"])) for r in
                           store.conn.execute("SELECT * FROM leashes")}
        before, goals = leashes(), [store.get_goal(g) for g in (gid, std)]
        self.assertEqual(set(before), {first, "thread", "s-std"})
        self.before_leashes(store.conn)
        store.conn.execute("PRAGMA user_version=13")
        store.conn.close()
        store = self.open()
        self.assertEqual((store.schema_was, self.version()), (13, st.SCHEMA_VERSION))
        self.assertEqual(leashes(), before)
        self.assertEqual([store.get_goal(g) for g in (gid, std)], goals)
        self.assertEqual(store.permission_asks(), [])
        # It's still held to it, and can ask.
        store.ask_permissions({"session": {"session_id": "s-std", "agent": "claude-code", "machine": "mb", "allow": ["Bash(gh:*)"],
                                           "why": "PRs"}, "on": store.create_goal({"title": "Fix", "steward": {
                                               "session_id": "s-std", "agent": "claude-code", "machine": "mb"}}, "agent")["id"]}, "agent")
        self.assertEqual(store.permission_asks()[0]["has"], start)
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(st.SCHEMA)
        self.assertEqual(st.schema_differences(st.schema_structure(store.conn), st.schema_structure(fresh)), [])
        self.assertTrue(store.verify_chain()["ok"])

    def test_a_migration_that_misses_the_schema_changes_nothing(self):
        from decisions.store import SCHEMA_VERSION, SchemaError
        store = self.open()
        goal = store.create_goal({"title": "Keep me"}, "me")
        store.conn.close()

        def migrate(conn):
            conn.execute("ALTER TABLE goals ADD COLUMN shouted TEXT")
            conn.execute("DELETE FROM goals")

        with self.upgraded("ALTER TABLE goals ADD COLUMN shouted TEXT NOT NULL DEFAULT '';", migrate):
            with self.assertRaisesRegex(SchemaError, "goals"):
                self.open()
        self.assertEqual(self.version(), SCHEMA_VERSION)
        store = self.open()
        self.assertEqual(store.get_goal(goal["id"])["title"], "Keep me")

    def test_a_schema_change_without_a_migration_is_refused(self):
        from unittest import mock
        from decisions import store
        self.open().conn.close()
        with mock.patch.object(store, "SCHEMA", store.SCHEMA + "CREATE TABLE extra (id TEXT);"):
            with self.assertRaisesRegex(store.SchemaError, "no table extra"):
                self.open()

    def test_a_database_from_newer_code_is_refused(self):
        from decisions.store import SCHEMA_VERSION, SchemaError
        store = self.open()
        store.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
        store.conn.close()
        with self.assertRaisesRegex(SchemaError, "newer version"):
            self.open()
        self.assertEqual(self.version(), SCHEMA_VERSION + 1)

    def test_decide_migrate_upgrades_without_serving(self):
        run = lambda: subprocess.run([sys.executable, "-m", "decisions.cli", "migrate", "--db", self.db],
                                     capture_output=True, text=True, cwd=ROOT)
        self.assertIn("created at schema version", run().stdout)
        self.assertIn("already at schema version", run().stdout)
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE extra (id TEXT)")
        conn.close()
        res = run()
        self.assertEqual(res.returncode, 1)
        self.assertIn("unknown table extra", res.stderr)


@unittest.skipUnless(__import__("shutil").which("node"), "needs node to run the GUI's tag filter")
class SidebarTagFilterTest(unittest.TestCase):
    """The sidebar's tag filter, run in node: its functions are cut out of app.js."""

    def js(self, expr):
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            js = f.read()
        fns = [re.search(rf"^function {name}\(.*?^\}}$", js, re.M | re.S).group(0) for name in ("passesTags", "cycleTag")]
        res = subprocess.run(["node", "-e", "\n".join(fns) + f"\nconsole.log(JSON.stringify({expr}))"],
                             capture_output=True, text=True, check=True)
        return json.loads(res.stdout)

    def test_a_tag_goes_from_only_to_excluded_to_off(self):
        self.assertEqual(self.js("cycleTag('b', ['a'], ['c'])"), [["a", "b"], ["c"]])
        self.assertEqual(self.js("cycleTag('b', ['a', 'b'], ['c'])"), [["a"], ["c", "b"]])
        self.assertEqual(self.js("cycleTag('b', ['a'], ['c', 'b'])"), [["a"], ["c"]])

    def test_shows_any_picked_tag_and_no_excluded_one(self):
        shown = lambda only, no: self.js(
            f"[[], ['a'], ['b'], ['a', 'b']].filter((t) => passesTags(t, {only}, {no}))")
        self.assertEqual(shown([], []), [[], ["a"], ["b"], ["a", "b"]])
        self.assertEqual(shown(["a"], []), [["a"], ["a", "b"]])
        self.assertEqual(shown([], ["a"]), [[], ["b"]])  # untagged ones stay
        self.assertEqual(shown(["a"], ["b"]), [["a"]])  # excluding wins


@unittest.skipUnless(__import__("shutil").which("node"), "needs node to run the GUI's goal links")
class GoalLinkTest(unittest.TestCase):
    """Linking and unlinking from a goal's page, run in node: cut out of app.js."""

    def test_keeps_the_other_goals_of_a_decision_the_sidebar_does_not_list(self):
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            js = f.read()
        fn = re.search(r"^async function relinkGoals\(.*?^\}$", js, re.M | re.S).group(0)
        script = f"""const S = {{ list: [] }}, sent = [];
const api = async (method, path, body) => method === "GET" ? {{ goals: [{{ goal: "G-3" }}, {{ goal: "G-4" }}] }} : sent.push([method, path, body]);
{fn}
relinkGoals("D-2", (goals) => goals.filter((g) => g !== "G-3")).then(() => console.log(JSON.stringify(sent)));"""
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(res.stdout), [["PATCH", "/api/decisions/D-2", {"goals": ["G-4"]}]])


@unittest.skipUnless(__import__("shutil").which("node"), "needs node to run the GUI's map")
class MapOutcomeTest(unittest.TestCase):
    """What the map and a goal's page say of a decision, run in node: cut out of app.js."""

    def test_a_decision_with_nothing_picked_and_an_expired_one_say_how_they_came_out(self):
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            js = f.read()
        fns = [re.search(rf"^const {name} = .*?;$", js, re.M | re.S).group(0) for name in ("isWaiting", "outcomeWords")]
        ds = [{"status": "resolved", "outcome": []}, {"status": "resolved", "outcome": ["a", "b"]},
              {"status": "expired", "outcome": ["a"]}, {"status": "expired", "outcome": []},
              {"status": "open", "outcome": [], "waiting_on": ["D-1"]}, {"status": "open", "outcome": []}]
        res = subprocess.run(["node", "-e", "\n".join(fns) + f"\nconsole.log(JSON.stringify({json.dumps(ds)}.map(outcomeWords)))"],
                             capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(res.stdout), ["→ nothing", "→ a, b", "Expired → a", "Expired", "after D-1", "Undecided"])


@unittest.skipUnless(__import__("shutil").which("node"), "needs node to run the GUI's map")
class FocusedMapTest(unittest.TestCase):
    """What the map page asks the server for, run in node: cut out of app.js."""

    def graph_query(self, search):
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            js = f.read()
        fn = re.search(r"^async function renderMap\(.*?^\}$", js, re.M | re.S).group(0)
        script = f"""const S = {{ space: "home" }}, asked = [], mapTags = () => [];
const location = {{ pathname: "/map", search: {json.dumps(search)} }};
const api = async (method, path) => {{ asked.push(path); location.pathname = "/left"; }};
{fn}
renderMap().then(() => console.log(JSON.stringify(asked)));"""
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        return json.loads(res.stdout)[0]

    def test_a_focused_map_is_not_narrowed_to_the_sidebars_space(self):
        self.assertEqual(self.graph_query(""), "/api/graph?space=home")
        self.assertEqual(self.graph_query("?focus=D-8"), "/api/graph?focus=D-8")


@unittest.skipUnless(__import__("shutil").which("node"), "needs node to run the GUI's standard page")
class PausedStandardGuiTest(unittest.TestCase):
    """A pause on a standard's page and in the sidebar, run in node: cut out of app.js."""

    def js(self, expr):
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            js = f.read()
        fns = [re.search(rf"^function {name}\(.*?^\}}$", js, re.M | re.S).group(0)
               for name in ("proofWaiting", "standardHtml")]
        consts = [re.search(rf"^const {name} = .*$", js, re.M).group(0) for name in ("proofSince", "CONDITION")]
        stubs = """const S = { goalEvents: [] }, esc = String, icon = () => "", ago = () => "1m ago", until = () => "1d",
whenWords = String, md = String, everyWords = String, resumerState = () => "", proofChangesHtml = () => "",
visualHtml = () => "", refChip = String;
const asked = { by: "agent", until: "T", reason: "longer", at: "A" };
const standard = (paused, pause_asked) => ({ condition: "unchecked", paused: paused && { by: "me", until: "U", reason: "moving" },
  pause_asked: pause_asked ? asked : null, start: { status: "none" }, check: null, changed: null });"""
        res = subprocess.run(["node", "-e", "\n".join([stubs] + consts + fns) + f"\nconsole.log(JSON.stringify({expr}))"],
                             capture_output=True, text=True, check=True)
        return json.loads(res.stdout)

    def test_a_pause_can_be_seen_and_ended_while_the_check_is_changed_or_removed(self):
        proof = '{ agreed: null, start_widened: [], proposed_by: "agent", hash: "h", visuals: [], scripts: [] }'
        for p in (proof, "null"):
            html = self.js(f'standardHtml({{ id: "G-1", status: "active", proof: {p}, standard: standard(true, false) }})')
            self.assertIn('data-action="unpause"', html)
            self.assertNotIn("found it", html)
            # With nothing agreed on and no pause in effect, there's nothing to agree to: only to decline.
            html = self.js(f'standardHtml({{ id: "G-1", status: "active", proof: {p}, standard: standard(false, true) }})')
            self.assertIn('data-action="pause-decline"', html)
            self.assertNotIn('data-action="pause-agree"', html)

    def test_another_end_asked_for_waits_for_you_even_with_the_check_removed(self):
        goal = '{ status: "active", proof: null, standard: standard(true, true) }'
        self.assertEqual(self.js(f"[proofWaiting({goal}), proofSince({goal})]"), ["pause", "A"])


class EventHistoryTextTest(unittest.TestCase):
    """Every event the log can hold reads as a sentence with an icon where the GUI shows it."""

    # No page's history shows these: they're about a space or a machine, not what a session asked or did.
    UNSHOWN = ("space.", "token.")

    def setUp(self):
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            self.js = f.read()

    def block(self, pattern):
        return re.search(pattern, self.js, re.M | re.S).group(0)

    def event_types(self):
        from decisions import store as S
        with open(os.path.join(ROOT, "decisions/store.py"), encoding="utf-8") as f:
            src = f.read()
        # Types built from a value: a new such family has to be listed here with its values.
        built = {"proof": S.PROOF_RUN_EVENTS, "resume": S.Store.RESUME_EVENTS, "standard": S.CONDITIONS}
        self.assertEqual(set(re.findall(r'f"([a-z]+)\.\{', src)), set(built))
        types = set(re.findall(r'"([a-z]+\.[a-z_]+)"', src))
        types |= {f"{family}.{value}" for family, values in built.items() for value in values}
        return sorted(t for t in types if not t.startswith(self.UNSHOWN))

    def test_the_list_of_event_types_has_every_one(self):
        from decisions.store import EVENT_TYPES
        self.UNSHOWN = ()
        # Written in full in the code, or built from values; the list itself is made of neither.
        self.assertEqual(sorted(EVENT_TYPES), self.event_types())

    def test_every_event_type_has_text_and_an_icon(self):
        decision, goal = (self.block(rf"^function {n}\(.*?^\}}$") for n in ("eventText", "goalEventText"))
        session = self.block(r"^function sessionEventText\(.*?^\}$")
        icons = self.block(r"^const EVENT_ICONS = \{.*?^\};$")
        goal_icons = icons + self.block(r"^const GOAL_EVENT_ICONS = \{.*?\};$")
        session_icons = icons + self.block(r"^function sessionEventHtml\(.*?^\}$")
        for t in self.event_types():
            family = t.split(".")[0]
            if family in ("wait", "feedback"):
                where = [(session, session_icons)]
            elif family in ("goal", "proof", "standard", "steward"):
                where = [(goal, goal_icons)]
            elif family == "resume":  # about a decision, a goal or a wait
                where = [(decision, icons), (goal, goal_icons)]
            else:
                where = [(decision, icons)]
            for text, icon in where:
                with self.subTest(type=t):
                    self.assertIn(f'case "{t}"', text)
                    if family != "proof":  # any other proof event has the shield
                        self.assertIn(f'"{t}":', icon)

    @unittest.skipUnless(__import__("shutil").which("node"), "needs node to run the GUI's history text")
    def test_waking_a_waits_session_is_not_about_a_steward(self):
        fns = [self.block(rf"^function {n}\(.*?^\}}$") for n in ("eventText", "sessionEventText")]
        script = ("const S = {}, esc = String;\n" + "\n".join(fns) +
                  '\nconsole.log(sessionEventText({type: "resume.finished", data: {wait: "W-1"}}))')
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        self.assertEqual(res.stdout.strip(), "<strong>W-1</strong>: resumed the agent session")

    @unittest.skipUnless(__import__("shutil").which("node"), "needs node to run the GUI's requests")
    def test_an_owner_outside_latin_1_is_sent_as_utf_8(self):
        script = ('const S = {config: {owner: "Łukasz"}}; let sent;\n'
                  'const fetch = async (path, o) => { sent = new Headers(o.headers).get("X-Actor"); '
                  'return {status: 200, ok: true, headers: new Headers(), text: async () => ""}; };\n'
                  + self.block(r"^async function api\(.*?^\}$") +
                  '\napi("GET", "/").then(() => console.log(Buffer.from(sent, "latin1").toString()))')
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        self.assertEqual(res.stdout.strip(), "Łukasz")


@unittest.skipUnless(__import__("shutil").which("node"), "needs node to run the GUI's history text")
class IssueHistoryTest(unittest.TestCase):
    """What an `issues` change reads as in the history, run in node: cut out of app.js."""

    def test_says_what_changed_even_when_only_a_key_did(self):
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            js = f.read()
        fn = re.search(r"^function issueChangeText\(.*?^\}$", js, re.M | re.S).group(0)
        a, b = {"url": "https://x.example/a", "key": "A"}, {"url": "https://x.example/b", "key": "B"}
        changes = [[[a], [a, b]], [[a, b], [b]], [[a], [a | {"key": "A2"}]], [[a, b], [b, a]]]
        script = f"const esc = (v) => String(v);\n{fn}\nconsole.log(JSON.stringify({json.dumps(changes)}.map(issueChangeText)))"
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(res.stdout), [
            "linked the issue <strong>B</strong>", "unlinked the issue <strong>A</strong>",
            "renamed the issue A to <strong>A2</strong>", "reordered the issues"])


@unittest.skipUnless(__import__("shutil").which("node"), "needs node to run the GUI's deadline default")
class SpaceDeadlineGuiTest(unittest.TestCase):
    """The deadline the decision page offers is the one its space has, not the server's."""

    def test_the_default_deadline_is_the_spaces_own(self):
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            fn = re.search(r"^const deadlineDays = .*$", f.read(), re.M).group(0)
        js = ('const S = {config: {deadline_days: 4, spaces: [{name: "work", deadline_days: 10},'
              ' {name: "home", deadline_days: 0}]}};\n' + fn +
              '\nconsole.log(JSON.stringify(["work", "home", "gone"].map((space) => deadlineDays({space}))))')
        res = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(res.stdout), [10, 0, 4])


@unittest.skipUnless(__import__("shutil").which("node"), "needs node to run the GUI's shell")
class ShellGuiTest(unittest.TestCase):
    """What frames every page, the tab's title, the phone's top bar and ⌘K, run in node: cut out of app.js."""

    def setUp(self):
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            self.app = f.read()

    def fn(self, name):
        return re.search(rf"^(?:async )?function {name}\(.*?^\}}$", self.app, re.M | re.S).group(0)

    def node(self, script):
        return json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

    def test_each_page_names_the_tab_and_the_phones_top_bar_after_itself(self):
        script = """const S = { status: "open", list: [], goals: [], feedback: [], config: {}, listTags: [], listNotTags: [], q: "",
  session: { session: { agent: "codex" } } };
const location = {}, document = {}, els = {};
const $ = (s) => (els[s] ||= { classList: { toggle() {} } });
const setHtml = (el, html) => { el.html = html; }, esc = String, icon = () => "";
const applyAccent = () => {}, multiSpace = () => false, inSpace = () => true, actionable = () => true, isWaiting = () => false, asksMore = () => false,
  proofWaiting = () => "", byImportance = () => 0, byProofSince = () => 0, decisionTags = () => () => [], passesTags = () => true;
const STATUS_NAMES = { open: "Open" };
""" + self.fn("renderSidebar") + """
console.log(JSON.stringify(["/s/abc", "/sessions", "/settings", "/map", "/feedback"].map((p) => {
  location.pathname = p; renderSidebar(); return [document.title, els["#mb-title"].html.match(/>(.*?)</)[1]]; })))"""
        self.assertEqual(self.node(script), [["codex session", "codex session"], ["Sessions", "Decisions"],
                                             ["Settings", "Decisions"], ["Map", "Decisions"], ["Feedback", "Decisions"]])
        # Nothing else writes them: a page that did would lose the count, or leave its name behind.
        for target in ('document.title =', '$("#mb-title")'):
            self.assertEqual(self.app.count(target), 1, target)

    def test_a_page_that_fails_to_load_lets_go_of_the_one_before(self):
        script = """const S = { d: { id: "D-1" }, goal: null }, location = { pathname: "/d/D-9" }, seen = [];
const drawer = () => {}, renderSkeleton = () => {}, renderSidebar = () => seen.push(S.d), renderError = () => seen.push("error");
const loadDecision = async () => { throw new Error("no decision D-9"); };
""" + self.fn("route") + """
route().then(() => console.log(JSON.stringify([S.d, S.goal, seen])))"""
        self.assertEqual(self.node(script), [None, None, [None, "error"]])

    def test_a_new_page_starts_at_its_top_and_going_back_returns_to_where_you_were(self):
        script = """let top = 700; const el = { get scrollTop() { return top; }, set scrollTop(v) { top = v; } }, out = [];
const scroller = () => el, location = { href: "/map", hash: "" };
const entries = [{ path: "/map", state: null }];
const history = { get state() { return entries.at(-1).state; },
  replaceState(s, _, p) { const e = entries.at(-1); e.state = s; if (p) location.href = e.path = p; },
  pushState(s, _, p) { entries.push({ path: p, state: s }); location.href = p; } };
const keepScroll = () => history.replaceState({ ...history.state, scroll: scroller().scrollTop }, "");
const route = async () => {};
""" + self.fn("navigate") + self.fn("showAt") + """
(async () => {
  await navigate("/d/D-1"); out.push(top, entries[0].state.scroll);
  top = 300; await navigate("/d/D-1?x", true); out.push(top);           // the same page, changed: stays
  location.hash = "#F-3"; await navigate("/feedback#F-3"); out.push(top);  // the piece it links to is scrolled to
  await showAt(entries[0].state.scroll); out.push(top);
  console.log(JSON.stringify(out));
})()"""
        self.assertEqual(self.node(script), [0, 700, 300, 300, 700])

    def test_live_updates_ask_again_at_once_when_a_suspended_page_is_back(self):
        script = """const S = { config: { cursor: 5 }, list: [] }, calls = [], conn = { hidden: true }, document = { hidden: false };
const $ = () => conn, loadList = async () => {}, location = { pathname: "/" }, isTyping = () => false, dialogOpen = () => false;
let pollAbort = 0, pollWait = null, timers = [];
const setTimeout = (f, ms) => { timers.push(ms); if (timers.length < 4) queueMicrotask(f); else done(); };
const api = (method, path, body, signal) => { calls.push(path);
  // The first never answers, as after the phone suspended it; the rest fail, as when the server is gone.
  return calls.length === 1 ? new Promise((_, no) => signal.addEventListener("abort", () => no(new Error("aborted")))) : (banner.push(conn.hidden), Promise.reject(new Error("net"))); };
const banner = [];
const done = () => { console.log(JSON.stringify([calls.length > 1, timers, banner])); process.exit(0); };
""" + self.fn("poll") + """
poll(); queueMicrotask(() => pollWait.abort());"""
        # Aborted, it asks again without waiting. One failure is retried quietly; the second one says so.
        self.assertEqual(self.node(script), [True, [1000, 3000, 3000, 3000], [True, True, False, False]])

    def test_narrow_means_the_same_to_the_styles_and_the_script(self):
        with open(os.path.join(ROOT, "decisions/static/app.css"), encoding="utf-8") as f:
            css = f.read()
        query = re.search(r'^const narrow = matchMedia\("(.*?)"\)', self.app, re.M).group(1)
        self.assertIn(f"@media {query} {{", css)
        self.assertNotIn("@media (max-width: 860px) {", css)

    def test_a_table_that_stacks_on_phones_names_every_value(self):
        # Each cell after the first says which column it is, except the row's own buttons.
        tables = re.findall(r'<div class="table-scroll stack"><table class="plain[^"]*">(.*?)</table>', self.app, re.S)
        headed = [t for t in tables if "<th" in t]
        self.assertGreaterEqual(len(headed), 6)
        for t in headed:
            heads = len(re.findall(r"<th[ >]", t)) - t.count('<span class="sr-only">Actions')
            if "<td" in t and "heard-table" not in t and "Listeners, and what" not in t:
                self.assertEqual(t.count("data-th="), heads - 1, t[:120])

    def test_the_command_palette_reaches_every_page_the_sidebar_links_to(self):
        with open(os.path.join(ROOT, "decisions/static/index.html"), encoding="utf-8") as f:
            pages = set(re.findall(r'<a href="(/[a-z]+)" data-nav', f.read()))
        self.assertIn("/sessions", pages)
        palette = self.fn("palette")
        self.assertEqual({p for p in pages if f'navigate("{p}")' not in palette}, set())
        self.assertIn("Copy link to ${S.goal.id}", palette)


@unittest.skipUnless(__import__("shutil").which("node"), "needs node to run the GUI's pick rule")
class PickRuleTest(unittest.TestCase):
    """What the GUI says about how many options to pick, run in node."""

    def test_nothing_is_asked_for_when_none_is_needed(self):
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            fn = re.search(r"^function pickWords\(.*?^\}$", f.read(), re.M | re.S).group(0)
        res = subprocess.run(["node", "-e", fn + "\nconsole.log(JSON.stringify([[1,1],[0,1],[2,null],[0,null],[0,3],[2,2]]"
                              ".map(([a, b]) => Object.values(pickWords(a, b)))))"], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(res.stdout), [
            ["Pick one", "Pick an option"], ["Pick one or none", "Nothing selected"], ["Pick 2 or more", "Pick at least 2"],
            ["Pick any number", "Nothing selected"], ["Pick 0–3", "Pick 0–3"], ["Pick 2", "Pick 2"]])


@unittest.skipUnless(__import__("shutil").which("node"), "needs node to run the GUI's map layout")
class MapTraysTest(unittest.TestCase):
    """The map's goal cards, which list the decisions toward them, run in node: cut out of app.js."""

    def js(self, expr):
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            js = f.read()
        fns = [re.search(rf"^function {name}\(.*?^\}}$", js, re.M | re.S).group(0)
               for name in ("mapTrays", "trayItems", "settledText", "layoutMap")]
        consts = [re.search(rf"^const {name} = .*$", js, re.M).group(0) for name in ("num", "MAP", "TRAY", "trayHeight")]
        res = subprocess.run(["node", "-e", "\n".join(consts + fns) + f"\nconsole.log(JSON.stringify({expr}))"],
                             capture_output=True, text=True, check=True)
        return json.loads(res.stdout)

    GRAPH = """{nodes: [
        {id: 'G-1', kind: 'goal', status: 'active'}, {id: 'G-2', kind: 'goal', status: 'active'},
        {id: 'D-1', kind: 'decision', status: 'resolved'}, {id: 'D-2', kind: 'decision', status: 'open'},
        {id: 'D-3', kind: 'decision', status: 'open'}, {id: 'D-4', kind: 'decision', status: 'open'},
        {id: 'D-5', kind: 'decision', status: 'open'}],
      edges: [{from: 'G-2', to: 'G-1', kind: 'serves'},
        {from: 'D-1', to: 'G-1', kind: 'toward'}, {from: 'D-2', to: 'G-1', kind: 'toward'}, {from: 'D-2', to: 'G-2', kind: 'toward'},
        {from: 'D-3', to: 'G-2', kind: 'toward'}, {from: 'D-4', to: 'G-2', kind: 'toward'}, {from: 'D-4', to: 'D-3', kind: 'depends_on'}]}"""

    def test_decisions_only_toward_goals_become_rows_in_them(self):
        t = self.js(f"(() => {{ const t = mapTrays({self.GRAPH}); return {{nodes: t.nodes.map((n) => n.id), "
                    "edges: t.edges.map((e) => e.from + '>' + e.to), trays: Object.fromEntries([...t.trays].map(([g, ds]) => [g, ds.map((d) => d.id)]))}; })()")
        # D-3 and D-4 depend on each other, so they keep their cards; D-5 has no goal on the map, so it does too.
        self.assertEqual(t["nodes"], ["G-1", "G-2", "D-3", "D-4", "D-5"])
        self.assertEqual(t["edges"], ["G-2>G-1", "D-3>G-2", "D-4>G-2", "D-4>D-3"])
        # A row in each of its goals, open ones first, then newest first.
        self.assertEqual(t["trays"], {"G-1": ["D-2", "D-1"], "G-2": ["D-2"]})

    def test_a_tray_folds_settled_and_extra_open_decisions(self):
        ds = ("[...Array(8).keys()].map((i) => ({id: 'D-' + (100 + i), status: 'open'}))"
              ".concat([...Array(60).keys()].map((i) => ({id: 'D-' + i, status: ['resolved', 'expired', 'cancelled'][i % 3]})))")
        shown = lambda focus="null", unfolded="[]": self.js(
            f"trayItems('G-1', {ds}, {focus}, new Set({unfolded})).map((t) => t.d ? t.d.id : t.text)")
        self.assertEqual(shown(), ["D-100", "D-101", "D-102", "D-103", "D-104", "+ 3 more open", "60 settled · 20 decided"])
        self.assertEqual(len(shown(unfolded="['G-1:open']")), 10)  # all 8, "Show fewer" and the settled line
        self.assertEqual(len(shown(unfolded="['G-1:settled']")), 67)
        # The decision the map is focused on is never folded away.
        self.assertIn("D-7", shown(focus="'D-7'"))
        self.assertIn("D-106", shown(focus="'D-106'"))
        # One more open decision than fits is shown rather than folded.
        self.assertEqual(self.js("trayItems('G-1', [...Array(6).keys()].map((i) => ({id: 'D-' + i, status: 'open'})), null, new Set()).length"), 6)
        self.assertEqual(self.js("settledText([{status: 'resolved'}, {status: 'expired'}, {status: 'expired'}])"),
                         "3 settled · 1 decided · 2 expired")

    def test_a_card_sits_just_below_the_lowest_card_it_hangs_from(self):
        at = self.js(f"(() => {{ const t = mapTrays({self.GRAPH}); const L = layoutMap(t, (n) => n.id === 'G-1' ? 300 : MAP.h);"
                     " return Object.fromEntries([...L.at].map(([id, p]) => [id, p.y])); })()")
        self.assertEqual(at["G-1"], 20)
        self.assertEqual(at["G-2"], 20 + 300 + 56)
        self.assertEqual(at["D-3"], at["G-2"] + 84 + 56)
        self.assertEqual(at["D-4"], at["D-3"] + 84 + 56)  # below D-3, which it depends on, not just below G-2
        self.assertEqual(at["D-5"], at["D-4"] + 84 + 56)  # hangs from nothing: in the rows below everything else

    def test_each_goal_keeps_what_serves_it_together_under_it(self):
        # G-1 <- G-2, G-3 <- (G-5, G-6); G-4 <- (G-7, G-8); G-9 alone; D-1..D-6 hang from nothing.
        serves = {"G-2": "G-1", "G-3": "G-1", "G-5": "G-3", "G-6": "G-3", "G-7": "G-4", "G-8": "G-4"}
        graph = json.dumps({"nodes": [{"id": f"G-{i}", "kind": "goal", "status": "active"} for i in range(1, 10)]
                            + [{"id": f"D-{i}", "kind": "decision", "status": "open"} for i in range(1, 7)],
                            "edges": [{"from": a, "to": b, "kind": "serves"} for a, b in serves.items()]})
        at = self.js(f"(() => {{ const L = layoutMap({graph}); return Object.fromEntries([...L.at].map(([id, p]) => [id, [p.x, p.y]])); }})()")
        x = {k: v[0] for k, v in at.items()}
        mid = lambda *ids: sum(x[i] for i in ids) / len(ids)
        # A goal is centred over what serves it.
        self.assertEqual(x["G-3"], mid("G-5", "G-6"))
        self.assertEqual(x["G-1"], mid("G-2", "G-3"))
        self.assertEqual(x["G-4"], mid("G-7", "G-8"))
        # One tree never reaches into another's columns, and a goal on its own comes after the trees.
        tree1 = [x[i] for i in ("G-1", "G-2", "G-3", "G-5", "G-6")]
        tree4 = [x[i] for i in ("G-4", "G-7", "G-8")]
        self.assertLess(max(tree1) + 260, min(tree4))
        self.assertLess(max(tree4) + 260, x["G-9"])
        # Decisions that hang from nothing are laid out in rows below the trees, not in one long line.
        lowest = max(at[i][1] for i in at if i.startswith("G-")) + 84 + 56
        rows = sorted({at[f"D-{i}"][1] for i in range(1, 7)})
        self.assertEqual(rows[0], lowest)
        self.assertEqual(len(rows), 1)  # six fit in the width of the trees above them
        self.assertEqual(sorted(x[f"D-{i}"] for i in range(1, 7)), [20 + i * 280 for i in range(6)])


@unittest.skipUnless(__import__("shutil").which("node"), "needs node to run the GUI's markdown renderer")
class MarkdownRenderTest(unittest.TestCase):
    """md() in the GUI, run in node: the functions it needs are cut out of app.js."""

    def md(self, src, visual="undefined"):
        with open(os.path.join(ROOT, "decisions/static/app.js"), encoding="utf-8") as f:
            js = f.read()
        esc = re.search(r"^const esc = .*$", js, re.M).group(0)
        md = re.search(r"^function md\(src, visual\) \{\n.*?^\}$", js, re.M | re.S).group(0)
        script = f"{esc}\n{md}\nprocess.stdout.write(md(require('fs').readFileSync(0, 'utf8'), {visual}));"
        res = subprocess.run(["node", "-e", script], input=src, capture_output=True, text=True, check=True)
        return res.stdout

    def test_images_are_what_the_page_makes_of_them(self):
        visual = "(path, alt) => path === 'a&b.png' ? `<img alt=\"${esc(alt)}\" data-path=\"${esc(path)}\">` : null"
        self.assertEqual(self.md("See ![The *flow* & more](a&b.png), ![x](other.png) and `![y](a&b.png)`", visual),
                         '<p>See <img alt="The *flow* &amp; more" data-path="a&amp;b.png">, ![x](other.png) and '
                         "<code>![y](a&amp;b.png)</code></p>")
        self.assertEqual(self.md("![x](a.png)"), "<p>![x](a.png)</p>")
        link = lambda text: f'<a href="https://e.com/a.png" target="_blank" rel="noopener">{text}</a>'
        self.assertEqual(self.md("![x](https://e.com/a.png) ![](https://e.com/a.png)", visual),
                         f"<p>{link('x')} {link('https://e.com/a.png')}</p>")

    def test_no_emphasis_inside_code_spans(self):
        self.assertEqual(self.md("`modules/*/build.gradle` and `modules/*/docker/x`"),
                         "<p><code>modules/*/build.gradle</code> and <code>modules/*/docker/x</code></p>")
        self.assertEqual(self.md("**bold `a*b` bold** and *it*"),
                         "<p><strong>bold <code>a*b</code> bold</strong> and <em>it</em></p>")
        self.assertEqual(self.md("`https://x.org/*` and ``a ` b``"),
                         "<p><code>https://x.org/*</code> and <code>a ` b</code></p>")
        self.assertEqual(self.md("see https://x.org/a and `<b>`"),
                         '<p>see <a href="https://x.org/a" target="_blank" rel="noopener">https://x.org/a</a>'
                         " and <code>&lt;b&gt;</code></p>")

    def test_fences_only_at_line_start(self):
        # Three backticks inside a line are a code span and don't swallow the sections after them.
        self.assertEqual(self.md("Run ```ls *``` first.\n\n## Next\n\nMore *text*."),
                         '<p>Run <code>ls *</code> first.</p><h4 class="md-h">Next</h4><p>More <em>text</em>.</p>')
        self.assertEqual(self.md("Strip ``` from it.\n\nLater."), "<p>Strip ``` from it.</p><p>Later.</p>")
        self.assertEqual(self.md("Before:\n```sh\na *b*\n\nc\n```\nAfter *x*."),
                         "<p>Before:</p><pre>a *b*\n\nc\n</pre><p>After <em>x</em>.</p>")

    def test_pipe_tables(self):
        self.assertEqual(self.md("| Where | What |\n|---|---|\n| API | With an **empty** `auth.secret` |\n| Auth | x \\| y |"),
                         '<div class="md-table"><table><thead><tr><th>Where</th><th>What</th></tr></thead><tbody>'
                         "<tr><td>API</td><td>With an <strong>empty</strong> <code>auth.secret</code></td></tr>"
                         "<tr><td>Auth</td><td>x | y</td></tr></tbody></table></div>")
        # Alignment from the delimiter row, outer pipes optional, short rows padded; a table may follow a line of text.
        self.assertEqual(self.md("Exposed:\na | b | c\n:-- | --: | :-:\n1 | 2"),
                         '<p>Exposed:</p><div class="md-table"><table><thead><tr><th style="text-align:left">a</th>'
                         '<th style="text-align:right">b</th><th style="text-align:center">c</th></tr></thead><tbody>'
                         '<tr><td style="text-align:left">1</td><td style="text-align:right">2</td>'
                         '<td style="text-align:center"></td></tr></tbody></table></div>')
        # Pipes without a delimiter row, or with a mismatched one, stay text.
        self.assertEqual(self.md("a | b\nc | d"), "<p>a | b<br>c | d</p>")
        self.assertEqual(self.md("a | b\n|---|---|---|"), "<p>a | b<br>|---|---|---|</p>")

    def test_blocks_need_no_blank_line_before_them(self):
        # A list, heading or quote right after a line of text, as agents write them.
        self.assertEqual(self.md("Things to know:\n- **A:** one\n- B two\n## T1: x\n**FS-24** / SUP-23\n> Hi, `a*b` here\n>\n> Best,\n> Arvid"),
                         "<p>Things to know:</p><ul><li><strong>A:</strong> one</li><li>B two</li></ul>"
                         '<h4 class="md-h">T1: x</h4><p><strong>FS-24</strong> / SUP-23</p>'
                         "<blockquote><p>Hi, <code>a*b</code> here</p><p>Best,<br>Arvid</p></blockquote>")
        # Only a list starting at 1 interrupts a paragraph.
        self.assertEqual(self.md("text\n2026. was fine\n1. one"), "<p>text<br>2026. was fine</p><ol><li>one</li></ol>")
        self.assertEqual(self.md("a\n---\nb"), "<p>a</p><hr><p>b</p>")

    def test_lists(self):
        # Nested by indent; a blank line between items keeps the list; a deeper paragraph stays in its item.
        self.assertEqual(self.md("1. one\n   - nested\n   - more\n2. two\n\n   para in two\n3. three\n\nAfter"),
                         "<ol><li>one<ul><li>nested</li><li>more</li></ul></li><li>two<p>para in two</p></li>"
                         "<li>three</li></ol><p>After</p>")
        self.assertEqual(self.md("5. five\n6. six\n\n* star\n+ plus\nlazy"),
                         '<ol start="5"><li>five</li><li>six</li></ol><ul><li>star</li><li>plus<br>lazy</li></ul>')

    def test_fences_inside_lists_and_quotes(self):
        self.assertEqual(self.md("- run\n  ```sh\n  ls *\n  ```\n- next\n\n> quote\n> ```\n> x *y*\n> ```"),
                         "<ul><li>run<pre>ls *\n</pre></li><li>next</li></ul>"
                         "<blockquote><p>quote</p><pre>x *y*\n</pre></blockquote>")


if __name__ == "__main__":
    unittest.main()

"""HTTP server: JSON REST API under /api, the single-page GUI everywhere else."""
from __future__ import annotations

import json
import mimetypes
import re
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__, dist, update
from .config import Config, is_loopback
from .markdown import decision_markdown, parse_include
from .store import ALL, DEFAULT_WEBHOOK_EVENTS, SCHEMA_VERSION, ApiError, Scope, Store, event_types
from .webhooks import Dispatcher

STATIC = Path(__file__).parent / "static"
MAX_WAIT = 300.0
# Proofs and decisions carry their visuals (base64) in the body: up to 20 MB of files.
MAX_BODY = 32 * 1024 * 1024
ROUTES: list[tuple[str, re.Pattern, str]] = []


def route(method: str, pattern: str):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn.__name__))
        return fn
    return deco


def _types(qs, default):
    raw = qs.get("types", [""])[0]
    return event_types([t.strip() for t in raw.split(",") if t.strip()]) or default


def _num(qs, key, default, kind=int):
    raw = qs.get(key, [default])[0]
    try:
        return kind(raw)
    except ValueError:
        raise ApiError(400, f"{key} must be a number, not {raw!r}") from None


class Handler(BaseHTTPRequestHandler):
    server_version = "decisions/0.1"
    store: Store
    cfg: Config
    scope: Scope = ALL

    # ------------------------------------------------------------------ plumbing

    def log_message(self, fmt, *args):
        path = self.path.split("?")[0]
        if not path.startswith(("/api/events", "/api/watch")) and not path.endswith("/wait"):
            super().log_message(fmt, *args)

    def _send(self, status: int, body, content_type="application/json; charset=utf-8", headers=None):
        data = body if isinstance(body, bytes) else (
            body.encode() if isinstance(body, str) else json.dumps(body, ensure_ascii=False, indent=1).encode())
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        if length > MAX_BODY:
            raise ApiError(413, f"the body is larger than {MAX_BODY // 2 ** 20} MB")
        try:
            return json.loads(self.rfile.read(length))
        except json.JSONDecodeError as exc:
            raise ApiError(400, f"invalid JSON: {exc}")

    @property
    def actor(self) -> str:
        name = self.headers.get("X-Actor") or ""
        # Headers are read as latin-1, and a name outside it is sent as UTF-8.
        try:
            name = name.encode("latin-1").decode()
        except UnicodeDecodeError:
            pass
        return name.strip()[:100] or "api"

    @property
    def session(self) -> str | None:
        """The agent session the request comes from (`decide` sends it), so an edit isn't news for that session."""
        return (self.headers.get("X-Session") or "").strip()[:200] or None

    def _scope(self) -> Scope | None:
        auth = self.headers.get("Authorization", "")
        supplied = auth[7:] if auth.startswith("Bearer ") else self.headers.get("X-Api-Key", "")
        return self.store.scope_for(supplied)

    def do_OPTIONS(self):
        try:
            self._check_browser_origin()
        except ApiError as exc:
            return self._send(exc.status, {"error": exc.message})
        self._send(204, b"")

    def _check_browser_origin(self):
        """Only our own GUI may use the API from a browser; CLI clients omit Origin.

        base_url is authoritative behind a proxy. Never trust forwarded headers
        to decide which browser origins may access an unauthenticated server.
        """
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise ApiError(403, "cross-origin browser requests are not allowed")
        origin = self.headers.get("Origin")
        if origin is None:
            return
        expected = self.cfg.base_url or f"http://{self.headers.get('Host', '')}"
        try:
            supplied, target = urlparse(origin), urlparse(expected)
            def authority(url):
                if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password:
                    raise ValueError("invalid origin")
                return url.scheme, url.hostname, url.port or (443 if url.scheme == "https" else 80)
            if (supplied.path or supplied.params or supplied.query or supplied.fragment
                    or authority(supplied) != authority(target)):
                raise ValueError("origin mismatch")
        except ValueError:
            raise ApiError(403, "cross-origin browser requests are not allowed") from None

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_PUT(self):
        self._dispatch("PATCH")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method: str):
        url = urlparse(self.path)
        self.qs = parse_qs(url.query)
        path = url.path.rstrip("/") or "/"
        try:
            if path.startswith("/api/"):
                self._check_browser_origin()
            if path == "/install.sh" or path.startswith("/install/"):
                return self._install(path)
            if not path.startswith("/api/"):
                return self._static(path)
            if path != "/api/health":
                scope = self._scope()
                if scope is None:
                    raise ApiError(401, "missing or invalid token")
                self.scope = scope
            for m, pattern, name in ROUTES:
                match = pattern.match(path)
                if match and m == method:
                    result = getattr(self, name)(*match.groups())
                    if result is None:  # handler wrote its own response
                        return
                    if isinstance(result, tuple):
                        return self._send(result[0], result[1])
                    return self._send(200, result)
            raise ApiError(404 if not any(p.match(path) for _, p, _ in ROUTES) else 405, f"{method} {path}")
        except ApiError as exc:
            self._send(exc.status, {"error": exc.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            traceback.print_exc()
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

    def _static(self, path: str):
        name = path.removeprefix("/static/") if path.startswith("/static/") else "index.html"
        file = (STATIC / name).resolve()
        if STATIC.resolve() not in file.parents or not file.is_file():
            raise ApiError(404, "not found")
        ctype = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        self._send(200, file.read_bytes(), ctype, {"Cache-Control": "no-cache"})

    def _server_url(self) -> str:
        """The URL this client reached us at (what other machines should use), unless base_url is set."""
        if self.cfg.base_url:
            return self.cfg.public_url
        host = self.headers.get("Host")
        proto = self.headers.get("X-Forwarded-Proto", "http")
        return f"{proto}://{host}" if host else self.cfg.public_url

    def _install(self, path: str):
        """Public (no token): the installer and the package. Neither contains secrets."""
        name, data = dist.wheel()
        if path == "/install.sh":
            return self._send(200, dist.install_script(self._server_url()), "text/x-shellscript; charset=utf-8")
        if path == f"/install/{name}" or path == "/install/decisions.whl":
            return self._send(200, data, "application/octet-stream",
                              {"Content-Disposition": f'attachment; filename="{name}"'})
        if path == "/install/SKILL.md":
            return self._send(200, dist.SKILL.read_bytes(), "text/markdown; charset=utf-8")
        raise ApiError(404, "not found")

    # ------------------------------------------------------------------ meta

    @route("GET", "/api/health")
    def health(self):
        return {"ok": True}

    @route("GET", "/api/config")
    def config(self):
        c = self.cfg
        spaces = self.store.list_spaces(self.scope)
        return {"base_url": c.public_url, "owner": c.owner, "auth": bool(c.token), "version": __version__,
                # Names the code this server runs. A machine whose decide has another build updates itself.
                "build": dist.fingerprint(),
                # The git commit that code is, for people: null when it came without one.
                "commit": dist.commit(),
                # What `decide server update` last did on this machine: null when it never ran here.
                "update": update.summary(),
                "callback_host": c.callback_host or None, "deadline_days": c.deadline_days,
                "install_url": self._server_url() + "/install.sh",
                "feedback_issues_url": c.feedback_issues_url or None,
                "default_webhook_events": DEFAULT_WEBHOOK_EVENTS, "cursor": self.store.cursor(), "log": self.store.log_id(),
                # Where this caller's new decisions go when they don't say: null = they have to say.
                "space": self.scope.default or (spaces[0]["name"] if len(spaces) == 1 else None),
                "admin": self.scope.everything,
                "spaces": [{"name": sp["name"], "color": sp["color"], "deadline_days": sp["effective_deadline_days"]}
                           for sp in spaces],
                "webhook": {"timeout": c.webhook_timeout, "max_attempts": c.webhook_max_attempts,
                            "backoff_base": c.webhook_backoff_base, "backoff_max": c.webhook_backoff_max,
                            "require_ack": c.webhook_require_ack, "refire_interval": c.webhook_refire_interval}}

    # ------------------------------------------------------------------ spaces and machine tokens

    @route("GET", "/api/spaces")
    def list_spaces(self):
        return {"spaces": self.store.list_spaces(self.scope)}

    @route("POST", "/api/spaces")
    def create_space(self):
        return 201, self.store.create_space(self._body(), self.actor, self.scope)

    @route("PATCH", "/api/spaces/([^/]+)")
    def update_space(self, name):
        return self.store.update_space(name, self._body(), self.actor, self.scope)

    @route("DELETE", "/api/spaces/([^/]+)")
    def delete_space(self, name):
        return self.store.delete_space(name, self.actor, self.scope)

    @route("GET", "/api/tokens")
    def list_tokens(self):
        return {"tokens": self.store.list_tokens(self.scope)}

    @route("POST", "/api/tokens")
    def create_token(self):
        return 201, self.store.create_token(self._body(), self.actor, self.scope)

    @route("POST", "/api/tokens/([^/]+)/roll")
    def roll_token(self, tid):
        return self.store.roll_token(tid, self.actor, self.scope)

    @route("PATCH", "/api/tokens/([^/]+)")
    def update_token(self, tid):
        return self.store.update_token(tid, self._body(), self.actor, self.scope)

    @route("DELETE", "/api/tokens/([^/]+)")
    def revoke_token(self, tid):
        return self.store.revoke_token(tid, self.actor, self.scope)

    # ------------------------------------------------------------------ decisions

    @route("GET", "/api/decisions")
    def list_decisions(self):
        g = lambda k, d=None: self.qs.get(k, [d])[0]
        try:
            limit, offset = int(g("limit", 100)), int(g("offset", 0))
        except ValueError:
            raise ApiError(400, "limit and offset must be whole numbers") from None
        return {"decisions": self.store.list_decisions(
            status=g("status"), q=g("q"), tag=g("tag"), source=g("source"), space=g("space"),
            resume=g("resume"), limit=limit, offset=offset, scope=self.scope)}

    @route("POST", "/api/decisions")
    def create_decision(self):
        decision, created = self.store.create_decision(self._body(), self.actor, self.scope)
        return (201 if created else 200), decision

    @route("GET", "/api/decisions/([^/]+)")
    def get_decision(self, did):
        return self.store.get_decision(did, self.scope)

    @route("PATCH", "/api/decisions/([^/]+)")
    def update_decision(self, did):
        return self.store.update_decision(did, self._body(), self.actor, self.scope, self.session)

    @route("GET", "/api/decisions/([^/]+)/markdown")
    def markdown(self, did):
        try:
            include = parse_include(self.qs.get("include", [None])[0])
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self._send(200, decision_markdown(self.store.get_decision(did, self.scope), include),
                   "text/markdown; charset=utf-8")

    @route("POST", "/api/decisions/([^/]+)/resolve")
    def resolve(self, did):
        return self.store.resolve(did, self._body(), self.actor, self.scope)

    @route("POST", "/api/decisions/([^/]+)/reopen")
    def reopen(self, did):
        return self.store.set_status(did, "open", self._body().get("note", ""), self.actor, self.scope)

    @route("POST", "/api/decisions/([^/]+)/cancel")
    def cancel(self, did):
        return self.store.set_status(did, "cancelled", self._body().get("note", ""), self.actor, self.scope)

    @route("POST", "/api/decisions/([^/]+)/comments")
    def comment(self, did):
        return 201, self.store.comment(did, self._body(), self.actor, self.scope)

    @route("GET", "/api/decisions/([^/]+)/wait")
    def wait(self, did):
        g = lambda k, d=None: self.qs.get(k, [d])[0]
        after = g("after")
        return self.store.wait_decision(
            did, _types(self.qs, ["decision.resolved", "decision.cancelled", "decision.expired", "decision.told",
                                  "dependency.edited"]),
            int(after) if after not in (None, "") else None,
            min(float(g("timeout", 60)), MAX_WAIT), self.actor, self.scope, self.session)

    @route("POST", "/api/decisions/([^/]+)/resume-events")
    def resume_event(self, did):
        return 201, self.store.resume_event(did, self._body(), self.actor, self.scope)

    @route("POST", "/api/resumer/heartbeat")
    def resumer_heartbeat(self):
        # The answer carries the server's build, so a resumer notices new code within one heartbeat, and its
        # event log and latest event, so it notices a new or reset database that its cursor doesn't belong to.
        return self.store.resumer_heartbeat(self._body(), self.actor, self.scope) | {
            "server_build": dist.fingerprint(), "log": self.store.log_id(), "cursor": self.store.cursor()}

    @route("GET", "/api/resumer/due")
    def resumes_due(self):
        days = self.qs.get("max_age_days", [""])[0]
        try:
            max_age = float(days) * 86400 if days else None
        except ValueError:
            raise ApiError(400, "max_age_days must be a number")
        machine = self.qs.get("machine", [""])[0]
        return {"due": self.store.resumes_due(machine, max_age, self.scope),
                "proofs": self.store.proofs_due(machine, self.scope)}

    @route("GET", "/api/resumer")
    def resumer(self):
        return self.store.resumer_status(self.qs.get("machine", [None])[0], self.scope, self.qs.get("space", [None])[0])

    @route("DELETE", "/api/resumer")
    def forget_resumer(self):
        return self.store.forget_resumer(self.qs.get("machine", [""])[0], self.scope)

    @route("GET", "/api/decisions/([^/]+)/listeners")
    def listeners(self, did):
        return {"listeners": self.store.listeners(did, self.scope)}

    @route("POST", "/api/decisions/([^/]+)/ack")
    def ack_decision(self, did):
        return self.store.ack_decision(did, self.actor, self.scope)

    # ------------------------------------------------------------------ feedback

    @route("GET", "/api/feedback")
    def list_feedback(self):
        g = lambda k, d=None: self.qs.get(k, [d])[0]
        return self.store.list_feedback(status=g("status"), space=g("space"), scope=self.scope)

    @route("POST", "/api/feedback")
    def send_feedback(self):
        return 201, self.store.send_feedback(self._body(), self.actor, self.scope)

    @route("GET", "/api/feedback/due")
    def feedback_due(self):
        return {"sessions": self.store.feedback_due(self.qs.get("machine", [""])[0], self.scope)}

    @route("POST", "/api/feedback/asks")
    def feedback_ask(self):
        return 201, self.store.feedback_ask(self._body(), self.actor, self.scope)

    @route("GET", "/api/feedback/([^/]+)")
    def get_feedback(self, fid):
        return self.store.get_feedback(fid, self.scope)

    @route("PATCH", "/api/feedback/([^/]+)")
    def update_feedback(self, fid):
        return self.store.update_feedback(fid, self._body(), self.actor, self.scope)

    # ------------------------------------------------------------------ goals and the map

    @route("GET", "/api/goals")
    def list_goals(self):
        g = lambda k, d=None: self.qs.get(k, [d])[0]
        return {"goals": self.store.list_goals(status=g("status"), space=g("space"), tag=g("tag"), kind=g("kind"),
                                               scope=self.scope)}

    @route("POST", "/api/goals")
    def create_goal(self):
        return 201, self.store.create_goal(self._body(), self.actor, self.scope)

    @route("GET", "/api/goals/([^/]+)")
    def get_goal(self, gid):
        return self.store.get_goal(gid, self.scope)

    @route("PATCH", "/api/goals/([^/]+)")
    def update_goal(self, gid):
        return self.store.update_goal(gid, self._body(), self.actor, self.scope)

    @route("GET", "/api/goals/([^/]+)/events")
    def goal_events(self, gid):
        return {"events": self.store.events(_num(self.qs, "after", 0), goal_id=gid,
                                            limit=_num(self.qs, "limit", 1000), scope=self.scope)}

    @route("POST", "/api/goals/([^/]+)/steward")
    def set_steward(self, gid):
        return self.store.set_steward(gid, self._body(), self.actor, self.scope)

    @route("POST", "/api/goals/([^/]+)/steward/appoint")
    def appoint_steward(self, gid):
        return 201, self.store.appoint_steward(gid, self._body(), self.actor, self.scope, self.session)

    @route("GET", "/api/goals/([^/]+)/steward/places")
    def steward_places(self, gid):
        return {"places": self.store.steward_places(gid, self.scope)}

    @route("DELETE", "/api/goals/([^/]+)/steward")
    def remove_steward(self, gid):
        return self.store.remove_steward(gid, self.actor, self.scope)

    @route("PATCH", "/api/goals/([^/]+)/proof")  # PUT is served as PATCH
    def set_proof(self, gid):
        return self.store.set_proof(gid, self._body(), self.actor, self.scope)

    @route("DELETE", "/api/goals/([^/]+)/proof")
    def remove_proof(self, gid):
        return self.store.remove_proof(gid, self.actor, self.scope)

    @route("POST", "/api/goals/([^/]+)/proof/agree")
    def agree_proof(self, gid):
        return self.store.agree_proof(gid, self._body(), self.actor, self.scope)

    @route("POST", "/api/goals/([^/]+)/proof/ready")
    def ready_proof(self, gid):
        return self.store.ready_proof(gid, self._body(), self.actor, self.scope)

    @route("POST", "/api/goals/([^/]+)/proof/run")
    def request_proof(self, gid):
        return 201, self.store.request_proof(gid, self.actor, self.scope)

    @route("POST", "/api/goals/([^/]+)/proof/verdict")
    def judge_proof(self, gid):
        return 201, self.store.judge_proof(gid, self._body(), self.actor, self.scope)

    @route("GET", "/api/goals/([^/]+)/files/([^/]+)")
    def goal_file(self, gid, sha):
        """A visual of the goal's proof."""
        self._send_visual(*self.store.goal_file(gid, sha, self.scope))

    @route("GET", "/api/decisions/([^/]+)/files/([^/]+)")
    def decision_file(self, did, sha):
        """A visual of the decision."""
        self._send_visual(*self.store.decision_file(did, sha, self.scope))

    def _send_visual(self, ctype: str, content: bytes):
        """Agents write visuals, so they never run as the GUI: served sandboxed, with nothing to load from
        elsewhere. The GUI shows HTML in a sandboxed frame."""
        self._send(200, content, ctype + ("; charset=utf-8" if ctype == "text/html" else ""), {
            "Content-Security-Policy": "sandbox allow-scripts; default-src 'none'; img-src data: blob:; "
                                       "style-src 'unsafe-inline'; script-src 'unsafe-inline'; font-src data:",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=31536000, immutable"})

    @route("POST", "/api/goals/([^/]+)/proof/events")
    def proof_event(self, gid):
        return 201, self.store.proof_event(gid, self._body(), self.actor, self.scope)

    @route("POST", "/api/goals/([^/]+)/standard/condition")
    def report_condition(self, gid):
        return 201, self.store.report_condition(gid, self._body(), self.actor, self.scope)

    @route("GET", "/api/permissions")
    def permission_asks(self):
        return {"asks": self.store.permission_asks(self.scope)}

    @route("POST", "/api/permissions")
    def ask_permissions(self):
        return 201, self.store.ask_permissions(self._body(), self.actor, self.scope)

    @route("POST", "/api/permissions/([^/]+)/allow")
    def allow_permissions(self, aid):
        return self.store.answer_permissions(aid, True, self._body(), self.actor, self.scope, self.session)

    @route("POST", "/api/permissions/([^/]+)/decline")
    def decline_permissions(self, aid):
        return self.store.answer_permissions(aid, False, self._body(), self.actor, self.scope, self.session)

    @route("DELETE", "/api/permissions/([^/]+)")
    def withdraw_permissions(self, aid):
        return self.store.withdraw_permissions(aid, self.actor, self.scope)

    @route("POST", "/api/goals/([^/]+)/pause")
    def ask_pause(self, gid):
        return 201, self.store.ask_pause(gid, self._body(), self.actor, self.scope)

    @route("POST", "/api/goals/([^/]+)/pause/agree")
    def agree_pause(self, gid):
        return self.store.agree_pause(gid, self._body(), self.actor, self.scope)

    @route("DELETE", "/api/goals/([^/]+)/pause/asked")
    def decline_pause(self, gid):
        return self.store.decline_pause(gid, self.actor, self.scope)

    @route("DELETE", "/api/goals/([^/]+)/pause")
    def end_pause(self, gid):
        return self.store.end_pause(gid, self.actor, self.scope)

    @route("POST", "/api/goals/([^/]+)/standard/start")
    def record_start(self, gid):
        return 201, self.store.record_start(gid, self._body(), self.actor, self.scope)

    @route("POST", "/api/goals/([^/]+)/resume-events")
    def goal_resume_event(self, gid):
        return 201, self.store.goal_resume_event(gid, self._body(), self.actor, self.scope)

    @route("POST", "/api/goals/([^/]+)/comments")
    def goal_comment(self, gid):
        return 201, self.store.comment_goal(gid, self._body(), self.actor, self.scope)

    @route("GET", "/api/goals/([^/]+)/listeners")
    def goal_listeners(self, gid):
        return {"listeners": self.store.goal_listeners(gid, self.scope)}

    @route("GET", "/api/listeners")
    def all_listeners(self):
        """Who hears what about each active goal and open decision, or those named (`?on=G-7,D-12`)."""
        return {"subjects": self.store.all_listeners(
            [x for x in self.qs.get("on", [""])[0].split(",") if x.strip()], self.scope)}

    # ------------------------------------------------------------------ sessions

    @route("GET", "/api/sessions")
    def list_sessions(self):
        return {"sessions": self.store.sessions(self.scope, int(self.qs.get("limit", [100])[0]))}

    @route("GET", "/api/sessions/([^/]+)")
    def get_session(self, sid):
        return self.store.session(unquote(sid), self.scope, int(self.qs.get("history", [500])[0]))

    # ------------------------------------------------------------------ waits

    @route("GET", "/api/waits")
    def list_waits(self):
        g = lambda k, d=None: self.qs.get(k, [d])[0]
        return {"waits": self.store.list_waits(g("status", "waiting"), g("on"), self.scope)}

    @route("POST", "/api/waits")
    def create_wait(self):
        return 201, self.store.create_wait(self._body(), self.actor, self.scope)

    @route("GET", "/api/waits/([^/]+)")
    def get_wait(self, wid):
        return self.store.get_wait(wid, self.scope)

    @route("POST", "/api/waits/([^/]+)/cancel")
    def cancel_wait(self, wid):
        return self.store.cancel_wait(wid, self._body(), self.actor, self.scope)

    @route("POST", "/api/waits/([^/]+)/resume-events")
    def wait_resume_event(self, wid):
        return 201, self.store.wait_resume_event(wid, self._body(), self.actor, self.scope)

    @route("GET", "/api/watch")
    def watch(self):
        g = lambda k, d=None: self.qs.get(k, [d])[0]
        return self.store.watch([x for x in g("on", "").split(",") if x.strip()], _types(self.qs, ["*"]),
                                int(g("after", 0) or 0), min(float(g("timeout", 60)), MAX_WAIT), self.actor,
                                self.scope, self.session)

    @route("GET", "/api/graph")
    def graph(self):
        g = lambda k, d=None: self.qs.get(k, [d])[0]
        return self.store.graph(self.scope, space=g("space"), focus=g("focus"),
                                everything=g("all", "") in ("1", "true"), tags=self._tags())

    @route("GET", "/api/insights")
    def insights(self):
        return self.store.insights(self.scope, space=self.qs.get("space", [None])[0], tags=self._tags())

    def _tags(self) -> list[str]:
        """`?tags=tech,product`, or `?tag=tech` repeated."""
        return [t.strip() for raw in self.qs.get("tags", []) + self.qs.get("tag", []) for t in raw.split(",") if t.strip()]

    # ------------------------------------------------------------------ options

    @route("POST", "/api/decisions/([^/]+)/options")
    def add_options(self, did):
        return 201, self.store.add_options(did, self._body(), self.actor, self.scope, self.session)

    @route("PATCH", "/api/decisions/([^/]+)/options")
    def update_options(self, did):
        return self.store.update_options(did, self._body(), self.actor, self.scope, self.session)

    @route("PATCH", "/api/decisions/([^/]+)/options/([^/]+)")
    def update_option(self, did, oid):
        return self.store.update_option(did, unquote(oid), self._body(), self.actor, self.scope, self.session)

    @route("DELETE", "/api/decisions/([^/]+)/options/([^/]+)")
    def remove_option(self, did, oid):
        return self.store.remove_option(did, unquote(oid), self.actor, self.scope, self.session)

    @route("POST", "/api/decisions/([^/]+)/exclude")
    def exclude(self, did):
        return self.store.set_excluded(did, self._body(), True, self.actor, self.scope)

    @route("POST", "/api/decisions/([^/]+)/include")
    def include(self, did):
        return self.store.set_excluded(did, self._body(), False, self.actor, self.scope)

    # ------------------------------------------------------------------ attribute requests

    @route("POST", "/api/decisions/([^/]+)/attribute-requests")
    def request_attributes(self, did):
        return 201, self.store.request_attributes(did, self._body(), self.actor, self.scope)

    @route("DELETE", "/api/decisions/([^/]+)/attribute-requests/([^/]+)")
    def cancel_attribute_request(self, did, key):
        return self.store.cancel_attribute_request(did, unquote(key), self.actor, self.scope)

    # ------------------------------------------------------------------ events

    @route("GET", "/api/decisions/([^/]+)/events")
    def decision_events(self, did):
        return {"events": self.store.events(_num(self.qs, "after", 0), did,
                                            limit=_num(self.qs, "limit", 1000), scope=self.scope)}

    @route("GET", "/api/events")
    def events(self):
        g = lambda k, d=None: self.qs.get(k, [d])[0]
        after = _num(self.qs, "after", 0)
        evs = self.store.wait_events(
            after, g("decision"), _types(self.qs, None), min(_num(self.qs, "wait", 0, float), MAX_WAIT),
            _num(self.qs, "limit", 200), self.scope, g("goal"), self.actor, self.session)
        return {"events": evs, "cursor": evs[-1]["seq"] if evs else max(after, 0)}

    @route("GET", "/api/events/verify")
    def verify(self):
        return self.store.verify_chain(self.scope)

    # ------------------------------------------------------------------ webhooks

    @route("GET", "/api/webhooks")
    def list_webhooks(self):
        return {"webhooks": self.store.list_subscriptions(self.qs.get("decision", [None])[0], self.scope)}

    @route("POST", "/api/webhooks")
    def create_webhook(self):
        return 201, self.store.create_subscription(self._body(), self.actor, scope=self.scope)

    @route("POST", "/api/decisions/([^/]+)/webhooks")
    def create_decision_webhook(self, did):
        return 201, self.store.create_subscription(self._body(), self.actor, did, self.scope)

    @route("PATCH", "/api/webhooks/([^/]+)")
    def update_webhook(self, sid):
        return self.store.update_subscription(sid, self._body(), self.actor, self.scope)

    @route("DELETE", "/api/webhooks/([^/]+)")
    def delete_webhook(self, sid):
        return self.store.delete_subscription(sid, self.actor, self.scope)

    @route("GET", "/api/deliveries")
    def deliveries(self):
        g = lambda k, d=None: self.qs.get(k, [d])[0]
        return {"deliveries": self.store.list_deliveries(g("decision"), g("status"), int(g("limit", 100)), self.scope)}

    @route("GET", "/api/deliveries/([^/]+)/attempts")
    def attempts(self, delivery_id):
        return {"attempts": self.store.delivery_attempts(delivery_id, self.scope)}

    @route("POST", "/api/deliveries/([^/]+)/ack")
    def ack_delivery(self, delivery_id):
        return self.store.ack_delivery(delivery_id, self.actor, self.scope)

    @route("POST", "/api/deliveries/([^/]+)/redeliver")
    def redeliver(self, delivery_id):
        return self.store.redeliver(delivery_id, self.actor, self.scope)


def make_server(cfg: Config, store: Store | None = None) -> tuple[ThreadingHTTPServer, Store, Dispatcher]:
    store = store or Store(cfg)
    handler = type("BoundHandler", (Handler,), {"store": store, "cfg": cfg})
    httpd = ThreadingHTTPServer((cfg.host, cfg.port), handler)
    httpd.daemon_threads = True
    dispatcher = Dispatcher(store)
    return httpd, store, dispatcher


def serve(cfg: Config, insecure: bool = False):
    if not is_loopback(cfg.host) and not cfg.token and not insecure:
        raise SystemExit(f"error: refusing to listen on {cfg.host} without a token: anyone on the network could "
                         "read and resolve decisions. Set `token` in the config (or --token / DECISIONS_TOKEN), "
                         "or pass --insecure.")
    httpd, store, dispatcher = make_server(cfg)
    dispatcher.start()
    print(f"decisions: GUI + API on {cfg.public_url}  (db: {cfg.db_path}, auth: {'on' if cfg.token else 'off'})")
    if store.schema_was not in (None, SCHEMA_VERSION):
        print(f"  upgraded the database from schema version {store.schema_was or 'unrecorded'} to {SCHEMA_VERSION}")
    for f in store.close_fixed_feedback(dist.fixed(), dist.commit()):
        print(f"  closed {f['id']} ({f['uid']}), which this code addresses: {f['title']}")
    if cfg.host in ("0.0.0.0", "::", "") and not cfg.base_url:
        print(f"  warning: base_url is not set, so decision links use {cfg.public_url}. "
              "Set base_url (DECISIONS_BASE_URL) to the URL other machines use.")
    if not is_loopback(cfg.host):
        print("  other machines: Settings → Machines in the GUI (or `decide token create`) makes each one a token "
              "for one space and the command that installs it")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        dispatcher.stop()
        httpd.server_close()

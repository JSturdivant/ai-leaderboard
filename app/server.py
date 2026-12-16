#!/usr/bin/env python3
"""LOM web server: marketing pages, the app, its JSON API and the public /v1 API.

  python3 server.py                  self-hosted: http://127.0.0.1:8787, no sign-in, data refreshed in the background
  python3 server.py --open           ...and open it in your browser
  LOM_MODE=cloud python3 server.py   the multi-tenant SaaS (accounts, plans, billing); see .env.example
  python3 server.py --no-schedule    serve whatever is in data/latest.json without refreshing

Standard library only. In production run it behind a TLS-terminating proxy (see docs/ARCHITECTURE.md).
"""

import argparse
import gzip
import hashlib
import inspect
import io
import ipaddress
import json
import logging
import math
import mimetypes
import os
import re
import socket
import tarfile
import threading
import time
import webbrowser
import zlib
from pathlib import Path
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from lom import DATA_DIR, LATEST, ROOT
from lom import aliasconfig, auth, billing, blog, build, calibration, db, league, mail, mcp, plans, providers, ranker, ratelimit, router, sessionstate, chooser, chooserlog, chooserreport, settings, showdown, tenants, tracking, triage, trust, workload
from lom.scheduler import Scheduler
from lom.store import load_config, load_status

WEB = ROOT / "web"
MAX_BODY = 64 * 1024
GATEWAY_BODY = 8 * 1024 * 1024   # ranking and Chooser requests can carry whole conversations
CSRF_HEADER = "lom"
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("image/svg+xml", ".svg")
log = logging.getLogger("server")

PAGES = {"/": "index.html", "/pricing": "pricing.html", "/login": "auth.html", "/signup": "auth.html",
         "/forgot": "auth.html", "/reset": "auth.html", "/verify": "auth.html", "/invite": "auth.html",
         "/app": "app.html", "/docs": "docs.html", "/developers": "developers.html"}
# pages that receive one-time secrets in their URL (?token=): no Referer leaves them, so the token cannot travel
# to the next page's analytics or to another site
NO_REFERRER_PAGES = ("/login", "/signup", "/forgot", "/reset", "/verify", "/invite")
# paths a read-only viewer may still POST/PUT/DELETE: their own account, sessions and workspace membership
VIEWER_WRITABLE = ("/api/auth/", "/api/me/", "/api/invites/accept", "/api/workspaces")
QUOTA_WARN = 0.8  # share of the daily API quota that triggers the warning email and banner
AUDIT_HIDDEN = ("rank", "choose", "webhook.sent", "webhook.failed")  # high-volume events with their own logs
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")


class ApiError(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status, self.extra = status, extra


class Ctx:
    """Who is calling: user (None for guests), workspace, role, and how they authenticated."""

    def __init__(self, user=None, ws=None, role=None, via=None, token=None, key=None):
        self.user, self.ws, self.role, self.via, self.token, self.key = user, ws, role, via, token, key

    @property
    def admin(self):
        return self.role in ("owner", "admin")

    @property
    def viewer(self):
        return self.role == "viewer"


ROUTES = []


def route(method, pattern, auth_=None):
    """auth_: None (public), "user" (signed-in browser session), "key" (API key or session), "rank" (ranking and
    Chooser API: key, beta key, session or self-hosted), "gone" (a retired endpoint that answers 410 to anyone)."""
    rx = re.compile("^" + re.sub(r"<(\w+)>", r"(?P<\1>[^/]+)", pattern) + "$")

    def deco(fn):
        ROUTES.append((method, rx, auth_, fn))
        return fn
    return deco


class _ExportSink:
    """A download body written in chunks, optionally gzip-compressed on the fly.

    The Chooser log export is streamed (tens of MB on a busy workspace), so there is no body bytes object to
    compress in one call: this wraps the socket with a gzip compressor and flushes on demand, which also keeps a
    proxy from timing out waiting for bytes.
    """

    def __init__(self, wfile, gzip_=False):
        self.f = wfile
        self.gz = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS) if gzip_ else None

    def write(self, data):
        if self.gz is not None:
            data = self.gz.compress(data)
            if not data:
                return
        self.f.write(data)

    def flush(self):
        if self.gz is not None:
            tail = self.gz.flush(zlib.Z_SYNC_FLUSH)
            if tail:
                self.f.write(tail)
        self.f.flush()

    def close(self):
        if self.gz is not None:
            tail = self.gz.flush()
            if tail:
                self.f.write(tail)
        self.f.flush()


class Handler(SimpleHTTPRequestHandler):
    scheduler = None
    allowed_hosts = set()
    server_version = "LOM"
    sys_version = ""

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(WEB), **kw)

    # ── plumbing ──────────────────────────────────────────────────────────────────────
    def log_message(self, fmt, *args):
        log.debug(fmt, *args)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        path = urlparse(self.path).path
        self.send_header("Referrer-Policy", "no-referrer" if path.rstrip("/") in NO_REFERRER_PAGES else "strict-origin-when-cross-origin")
        framed = getattr(self, "_framed_csp", None)  # a sandboxed Showdown app, framed by our own pages
        self.send_header("X-Frame-Options", "SAMEORIGIN" if framed else "DENY")
        self.send_header("Content-Security-Policy", framed or tracking.csp(CSP))
        if settings.get().secure_cookies:
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        static = path.startswith(("/assets/", "/vendor/", "/fonts/")) or path.endswith((".css", ".js", ".svg", ".woff2", ".png", ".ico"))
        self.send_header("Cache-Control", "public, max-age=300" if static else "no-store")
        super().end_headers()

    def _json(self, obj, status=HTTPStatus.OK, headers=None):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _bytes(self, body, ctype, status=HTTPStatus.OK):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, to, status=HTTPStatus.FOUND):
        self.send_response(status)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _host_ok(self):
        # blocks DNS rebinding: only our own host names may talk to us
        return (self.headers.get("Host") or "").lower() in self.allowed_hosts

    def _origin_ok(self):
        origin = self.headers.get("Origin")
        return origin is None or urlparse(origin).netloc.lower() in self.allowed_hosts

    def base_url(self):
        """Our public URL for links in email: LOM_BASE_URL, else the request's own host."""
        s = settings.get()
        if s.base_url:
            return s.base_url
        proto = "https" if (self.headers.get("X-Forwarded-Proto") == "https" and s.cloud) else "http"
        return f"{proto}://{self.headers.get('Host') or 'localhost'}"

    def client_ip(self):
        """The caller's address. In cloud mode we sit behind LOM_PROXY_HOPS trusted proxies (default 1) that append to
        X-Forwarded-For, so the address is the entry that many from the right: entries further left were written by the
        client and are not trusted (else anyone could dodge the per-IP sign-in limits and forge audit-log addresses)."""
        s = settings.get()
        xff = self.headers.get("X-Forwarded-For") if s.cloud and s.proxy_hops > 0 else None
        if xff:
            hops = [p.strip() for p in xff.split(",") if p.strip()]
            if hops:
                cand = hops[-min(s.proxy_hops, len(hops))]
                try:
                    return str(ipaddress.ip_address(cand))
                except ValueError:
                    pass
        return self.client_address[0]

    def body(self, max_bytes=MAX_BODY):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length > max_bytes:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"body must be at most {max_bytes // 1024} KB")
        if length <= 0:
            raise ApiError(HTTPStatus.BAD_REQUEST, "expected a JSON body")
        raw = self.rfile.read(length)
        self._raw_body = raw
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(HTTPStatus.BAD_REQUEST, "malformed JSON") from None

    def raw_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= MAX_BODY:
            raise ApiError(HTTPStatus.BAD_REQUEST, "bad body")
        return self.rfile.read(length)

    def cookie(self, name):
        c = SimpleCookie()
        try:
            c.load(self.headers.get("Cookie") or "")
        except Exception:  # noqa: BLE001 - a malformed cookie header is just "no cookie"
            return None
        return c[name].value if name in c else None

    # ── who is calling ────────────────────────────────────────────────────────────────
    def context(self):
        s = settings.get()
        if not s.cloud:
            return Ctx({"id": "local", "email": "", "name": "You"}, tenants.selfhost_workspace(), "owner", "selfhost")
        token = self.cookie(auth.COOKIE)
        found = auth.session(token)
        if found:
            user, ws, role = found
            return Ctx(user, ws, role, "session", token)
        return Ctx()

    def api_key(self, token, hint=""):
        """Ctx for a workspace API key, or a 401 that says why it was refused."""
        try:
            found = auth.find_key(token, self.client_ip())
        except auth.KeyRejected as e:
            raise ApiError(HTTPStatus.UNAUTHORIZED, str(e)) from None
        if not found:
            raise ApiError(HTTPStatus.UNAUTHORIZED, "invalid or revoked API key" + hint)
        return Ctx(None, found[0], "api", "key", key=found[1])

    def key_context(self):
        hdr = self.headers.get("Authorization") or ""
        if hdr.lower().startswith("bearer "):
            return self.api_key(hdr[7:].strip())
        ctx = self.context()
        if ctx.ws is None:
            raise ApiError(HTTPStatus.UNAUTHORIZED, "send your API key as 'Authorization: Bearer mf_live_...'")
        return ctx

    def rank_context(self):
        """The ranking API accepts a workspace key, the public beta key, a signed-in session, or (self-hosted) nothing."""
        s = settings.get()
        if not s.cloud:  # self-hosted: one implicit workspace, no keys; agents that always send one still get in
            return self.context()
        hdr = self.headers.get("Authorization") or ""
        if hdr.lower().startswith("bearer "):
            token = hdr[7:].strip()
            if s.beta_enabled and s.beta_key and token == s.beta_key:
                return Ctx(None, None, "beta", "beta")
            return self.api_key(token, f"; the public beta key is {s.beta_key}" if s.beta_enabled else "")
        ctx = self.context()
        if ctx.ws is None:
            hint = f" (free beta: 'Authorization: Bearer {s.beta_key}')" if s.beta_enabled else ""
            raise ApiError(HTTPStatus.UNAUTHORIZED, "send an API key as 'Authorization: Bearer <key>'" + hint)
        return ctx

    # ── dispatch ──────────────────────────────────────────────────────────────────────
    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method):
        try:
            self._route(method)
        finally:
            db.release()

    def _route(self, method):
        url = urlparse(self.path)
        path = url.path
        self.query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            if not self._host_ok() and path != "/healthz":  # health checks come from the platform, any Host
                raise ApiError(HTTPStatus.FORBIDDEN, "forbidden")
            for m, rx, auth_, fn in ROUTES:
                hit = rx.match(path)
                if not hit or m != method:
                    continue
                writes = method != "GET"
                is_webhook = path == "/api/billing/webhook"
                if auth_ == "gone":  # a retired API endpoint: answer every client with the same 410, whatever it sends
                    return fn(self, Ctx())
                # API calls (agents, SDKs) cannot send our CSRF header; a JSON body is preflight-protected instead
                api_json = auth_ in ("key", "rank", "code") and (self.headers.get("Content-Type") or "").split(";")[0].strip() == "application/json"
                if writes and not is_webhook and not api_json and (self.headers.get("X-Requested-With") != CSRF_HEADER or not self._origin_ok()):
                    raise ApiError(HTTPStatus.FORBIDDEN, "forbidden")
                if auth_ in ("key", "rank"):
                    ctx = self.key_context() if auth_ == "key" else self.rank_context()
                    need = "choose" if auth_ == "rank" else "read"
                    if ctx.key and need not in ctx.key["scopes"]:
                        raise ApiError(HTTPStatus.FORBIDDEN, f"this API key lacks the '{need}' scope", scope=need)
                elif is_webhook or auth_ == "code":  # code: the request carries its own single-use secret
                    ctx = Ctx()
                else:
                    ctx = self.context()
                    if auth_ == "user" and ctx.user is None:
                        raise ApiError(HTTPStatus.UNAUTHORIZED, "sign in first", signin="/login")
                    if writes and ctx.viewer and not path.startswith(VIEWER_WRITABLE):
                        raise ApiError(HTTPStatus.FORBIDDEN, "Viewers have read-only access to this workspace")
                if ctx.user and ctx.via == "session":
                    db.set_actor(ctx.user["id"], self.client_ip())
                out = fn(self, ctx, **{k: unquote(v) for k, v in hit.groupdict().items()})
                if out is None:  # the handler wrote the response itself
                    return
                status, payload, *rest = out if isinstance(out, tuple) else (HTTPStatus.OK, out)
                return self._json(payload, status, rest[0] if rest else None)
            if method != "GET":
                raise ApiError(HTTPStatus.NOT_FOUND, "not found")
            if path.startswith(("/api/", "/v1/")):
                raise ApiError(HTTPStatus.NOT_FOUND, "not found")
            return self._page(path)
        except ApiError as e:
            self._json({"error": str(e), **e.extra}, e.status)
        except plans.Upgrade as e:
            self._json({"error": str(e), "upgrade": e.plan, "feature": e.feature}, HTTPStatus.PAYMENT_REQUIRED)
        except auth.AuthError as e:
            self._json({"error": str(e)}, e.status)
        except billing.BillingError as e:
            self._json({"error": str(e)}, HTTPStatus.BAD_GATEWAY)
        except (ValueError, KeyError) as e:
            self._json({"error": str(e).strip("'\"")}, HTTPStatus.BAD_REQUEST if isinstance(e, ValueError) else HTTPStatus.NOT_FOUND)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001
            log.exception("unhandled error on %s %s", method, path)
            try:
                self._json({"error": "internal error"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            except OSError:
                pass

    def _not_found(self):
        return self._bytes((WEB / "404.html").read_bytes(), "text/html; charset=utf-8", HTTPStatus.NOT_FOUND)

    def _league(self, parts):
        """League of Models: overview, blog, showdown, and the Showdown's sandboxed apps and their source."""
        html_type = "text/html; charset=utf-8"
        parts = [p for p in parts if p]
        if not parts:
            return self._bytes(league.index_page(tenants.snapshot()).encode(), html_type)
        if parts[0] == "blog" and len(parts) <= 2:
            snap = tenants.snapshot()
            html = blog.index_page(snap) if len(parts) == 1 else blog.page(parts[1], snap)
            return self._bytes(html.encode(), html_type) if html else self._not_found()
        if parts[0] == "showdown":
            if len(parts) == 1:
                return self._bytes(showdown.index_page().encode(), html_type)
            if len(parts) == 4 and parts[1] == "image":
                res = showdown.find(parts[2], parts[3])
                img = showdown.image_bytes(res) if res and res["kind"] == "image" else None
                return self._bytes(*img) if img else self._not_found()
            if len(parts) == 4 and parts[1] in ("run", "source"):
                res = showdown.find(parts[2], parts[3])
                if not res or res["kind"] != "html":
                    return self._not_found()
                if parts[1] == "source":
                    return self._bytes(showdown.source_text(res), "text/plain; charset=utf-8")
                if not self.path.split("?")[0].endswith("/"):  # relative URLs inside the app resolve under its folder
                    return self._redirect(self.path.split("?")[0] + "/")
                self._framed_csp = showdown.APP_CSP
                try:
                    return self._bytes(showdown.app_html(res), html_type)
                finally:
                    self._framed_csp = None
        return self._not_found()

    def _page(self, path):
        s = settings.get()
        if path == "/" and not s.cloud:
            return self._redirect("/app")
        if path in ("/login", "/signup") and s.cloud and self.context().user:
            return self._redirect("/app")
        if path in ("/login", "/signup", "/pricing", "/forgot", "/reset", "/verify", "/invite") and not s.cloud:
            return self._redirect("/app")
        if path == "/blog" or path.startswith("/blog/"):  # the blog moved under League of Models
            return self._redirect(league.BLOG + path[len("/blog"):].rstrip("/"), HTTPStatus.MOVED_PERMANENTLY)
        if path == league.BASE or path.startswith(league.BASE + "/"):
            return self._league(path[len(league.BASE):].strip("/").split("/"))
        if path.rstrip("/") in trust.PAGES:
            return self._bytes(trust.PAGES[path.rstrip("/")]().encode(), "text/html; charset=utf-8")
        page = PAGES.get(path.rstrip("/") or "/")
        if page:
            return self._bytes((WEB / page).read_bytes(), "text/html; charset=utf-8")
        if path.endswith(".html") or "/." in path:
            return self._bytes((WEB / "404.html").read_bytes(), "text/html; charset=utf-8", HTTPStatus.NOT_FOUND)
        target = (WEB / path.lstrip("/")).resolve()
        if not str(target).startswith(str(WEB.resolve())) or not target.is_file():
            return self._bytes((WEB / "404.html").read_bytes(), "text/html; charset=utf-8", HTTPStatus.NOT_FOUND)
        return super().do_GET()


# ── helpers ─────────────────────────────────────────────────────────────────────────────
def ws_summary(ws):
    eff = plans.effective_plan(ws)
    return {"id": ws["id"], "name": ws["name"], "plan": ws["plan"], "effective_plan": eff, "plan_status": ws["plan_status"],
            "plan_interval": ws.get("plan_interval"), "current_period_end": ws.get("current_period_end"), "seats": ws.get("seats"),
            "entitlements": plans.get(eff), "billing_account": bool(ws.get("stripe_customer_id"))}


def usage(ws):
    data, _, _ = tenants.get_settings(ws["id"])
    return {"aliases": len(data["alias_defs"]), "api_requests_today": db.usage_today(ws["id"], "api"),
            "api_keys": len(auth.list_keys(ws["id"])),
            "members": db.one("SELECT COUNT(*) AS n FROM members WHERE workspace_id=?", ws["id"])["n"]}


def guest_workspace():
    """What a signed-out visitor sees in the app: the starter aliases, read-only."""
    cfg = load_config()
    names = (cfg.get("workspace_defaults") or {}).get("starter_aliases") or list(cfg["aliases"])
    defs = {n: {**cfg["aliases"][n], "preset": n} for n in names if n in cfg["aliases"]}
    return {"alias_defs": defs, "weights": {}, "caps": {}, "floors": {}, "current_models": {}, "version": 0, "webhook": {"url": ""}}


def needs_verification():
    """Unverified accounts may not create keys or invite people, once the deployment can actually send mail."""
    return settings.get().cloud and bool(settings.get().smtp_host)


def need_verified(ctx):
    if needs_verification() and ctx.user and not ctx.user.get("email_verified_at"):
        raise ApiError(HTTPStatus.FORBIDDEN, "Confirm your email address first: check your inbox, or resend the link from the banner.",
                       verify=True)


def need_owner(ctx):
    if ctx.role != "owner":
        raise ApiError(HTTPStatus.FORBIDDEN, "only the workspace owner can do that")


def audit_coalesced(ctx, type_, window=600, **data):
    """One audit entry per person per window for changes that autosave on every keystroke (weights, caps)."""
    uid = ctx.user["id"] if ctx.user else None
    last = db.one("SELECT at FROM events WHERE workspace_id=? AND type=? AND user_id IS ? ORDER BY id DESC LIMIT 1", ctx.ws["id"], type_, uid)
    if not last or time.time() - last["at"] > window:
        db.event(type_, ctx.ws["id"], **data)


def need_admin(ctx):
    if not ctx.admin:
        raise ApiError(HTTPStatus.FORBIDDEN, "only workspace owners and admins can do that")


def write_limit(ctx):
    if not ratelimit.WRITES.allow(ctx.ws["id"]):
        raise ApiError(HTTPStatus.TOO_MANY_REQUESTS, "slow down")


def workspace_payload(ctx):
    data, ver, _ = tenants.get_settings(ctx.ws["id"])
    out = tenants.public_settings(ctx.ws, data, ver)
    out["recommendations"] = tenants.recommendations(ctx.ws["id"])
    return out


# ── public ──────────────────────────────────────────────────────────────────────────────
@route("GET", "/healthz")
def healthz(h, ctx):
    db.one("SELECT 1 AS ok")
    return {"ok": True, "snapshot": LATEST.exists()}


@route("GET", "/assets/analytics.js")
def analytics_js(h, ctx):
    h._bytes(tracking.script().encode(), "application/javascript; charset=utf-8")


@route("GET", "/api/public/status")
def api_public_status(h, ctx):
    return trust.status_data()


@route("GET", "/api/config")
def api_config(h, ctx):
    s = settings.get()
    return {"mode": s.mode, "dev_billing": s.dev_billing, "billing_live": s.billing_live, "presets": list(load_config()["aliases"]),
            "beta_key": s.beta_key if s.beta_enabled else None, "beta_daily": s.beta_daily, "contact_email": s.contact_email}


@route("GET", "/api/plans")
def api_plans(h, ctx):
    return {"plans": plans.public(), "features": plans.FEATURE_LABELS}


@route("GET", "/data/latest.json")
@route("GET", "/api/snapshot")
def api_snapshot(h, ctx):
    body = tenants.snapshot_json_for(ctx.ws)
    if body is None:
        raise ApiError(HTTPStatus.NOT_FOUND, "no data yet")
    h._bytes(body, "application/json")


@route("GET", "/api/status")
def api_status(h, ctx):
    st = h.scheduler.state if h.scheduler else {}
    return {"generated_ts": LATEST.stat().st_mtime if LATEST.exists() else None, "now": time.time(),
            "running": st.get("running", False), "step": st.get("step"), "last_error": st.get("last_error"),
            "scheduler": h.scheduler is not None, "can_refresh": h.scheduler is not None and not settings.get().cloud,
            "sources": load_status()}


@route("POST", "/api/refresh")
def api_refresh(h, ctx):
    if settings.get().cloud:
        raise ApiError(HTTPStatus.FORBIDDEN, "data refreshes on a schedule in the cloud")
    if h.scheduler is None:
        raise ApiError(HTTPStatus.CONFLICT, "scheduler disabled (--no-schedule)")
    h.scheduler.trigger(force=True)
    return HTTPStatus.ACCEPTED, {"queued": True}


@route("GET", "/api/providers")
def api_providers(h, ctx):
    """This workspace's approved providers: the catalogue, what the deployment offers, what the workspace approves."""
    ids = tenants.get_settings(ctx.ws["id"])[0].get("approved_providers") if ctx.ws else None
    snap = tenants.snapshot_for(ctx.ws)
    return {**providers.state(load_config(), ids if isinstance(ids, list) else None), "editable": bool(ctx.ws and ctx.admin),
            "models": len(snap["models"]) if snap else None}


@route("PUT", "/api/providers", "user")
def api_providers_save(h, ctx):
    """Save the workspace's approved providers ({"approved": [...]}, or {"reset": true} for everything offered). Its
    picks, matrix, ranking API and gateway all follow at once."""
    need_admin(ctx)
    write_limit(ctx)
    b = h.body()
    if not isinstance(b, dict) or not (b.get("reset") or "approved" in b):
        raise ApiError(HTTPStatus.BAD_REQUEST, 'expected {"approved": ["openrouter", ...]} or {"reset": true}')
    before = tenants.snapshot_for(ctx.ws)
    data, _ = tenants.set_approved_providers(ctx.ws, None if b.get("reset") else b["approved"])
    after = tenants.snapshot_for(ctx.ws)
    return {**providers.state(load_config(), data["approved_providers"]), "editable": True,
            "models": len(after["models"]) if after else None, "models_before": len(before["models"]) if before else None}


@route("GET", "/api/public/highlights")
def api_highlights(h, ctx):
    """Landing-page numbers: models tracked, sources, and today's #1 for a few presets."""
    snap = tenants.snapshot()
    if not snap:
        return {"ready": False}
    by = {m["id"]: m for m in snap["models"]}
    picks = []
    for alias in ("Daily", "Coding", "Thinking", "Cheap"):
        p = snap["alias_picks"].get(alias)
        if p and p["shortlist"]:
            m = by[p["shortlist"][0]]
            picks.append({"alias": alias, "model": m["id"], "name": m["name"].split(": ", 1)[-1], "fit": m["fit"][alias],
                          "cost": m["cost"]["lowest"]["blended"], "provider": m["cost"]["lowest"]["provider"]})
    return {"ready": True, "models": len(snap["models"]), "benchmarks": sum(1 for m in snap["metrics"].values() if m.get("scale")),
            "sources": len(snap["sources"]), "generated_at": snap["generated_at"], "picks": picks}


@route("GET", "/api/deals")
def api_deals(h, ctx):
    """Deals on models this workspace can buy (its approved providers), and the alias picks they change."""
    out = tenants.deals_report(ctx.ws)
    if out is None:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "market data is still loading")
    return out


# ── accounts ────────────────────────────────────────────────────────────────────────────
def _auth_limit(h):
    if not ratelimit.AUTH.allow(h.client_ip()):
        raise ApiError(HTTPStatus.TOO_MANY_REQUESTS, "Too many attempts. Wait a minute and try again.")


@route("POST", "/api/auth/signup")
def api_signup(h, ctx):
    if not settings.get().cloud:
        raise ApiError(HTTPStatus.NOT_FOUND, "accounts are a cloud feature")
    _auth_limit(h)
    b = h.body()
    inv = auth.find_token("invite", b.get("invite")) if b.get("invite") else None
    if b.get("invite") and not inv:
        raise ApiError(HTTPStatus.BAD_REQUEST, "This invitation has expired, was revoked or was already used. Ask for a new one.")
    if inv and auth.normalise_email(b.get("email")) != inv["email"]:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"This invitation is for {inv['email']}. Sign up with that address.")
    uid, wsid = auth.signup(b.get("email"), b.get("password"), b.get("name"), own_workspace=not inv)
    user = db.one("SELECT id, email, name FROM users WHERE id=?", uid)
    if inv:
        t = auth.accept_invite(b.get("invite"), user)
        wsid = t["workspace_id"]
        db.event("member.joined", wsid, uid, role=t["role"], via="invite")
    else:
        db.run("UPDATE users SET email_verified_at=NULL WHERE id=?", uid)
        auth.send_verification(user, h.base_url())
    token = auth.create_session(uid, wsid, h.client_ip(), h.headers.get("User-Agent"))
    return HTTPStatus.CREATED, {"ok": True, "next": "/app?welcome=1"}, {"Set-Cookie": auth.cookie_header(token)}


@route("POST", "/api/auth/login")
def api_login(h, ctx):
    if not settings.get().cloud:
        raise ApiError(HTTPStatus.NOT_FOUND, "accounts are a cloud feature")
    _auth_limit(h)
    b = h.body()
    u = auth.login(b.get("email"), b.get("password"))
    wsid = auth.default_workspace(u["id"])
    if not wsid:
        raise ApiError(HTTPStatus.FORBIDDEN, "this account has no workspace")
    token = auth.create_session(u["id"], wsid, h.client_ip(), h.headers.get("User-Agent"))
    db.event("login", wsid, u["id"])
    return HTTPStatus.OK, {"ok": True, "next": "/app"}, {"Set-Cookie": auth.cookie_header(token)}


@route("POST", "/api/auth/forgot")
def api_forgot(h, ctx):
    if not settings.get().cloud:
        raise ApiError(HTTPStatus.NOT_FOUND, "accounts are a cloud feature")
    _auth_limit(h)
    auth.request_password_reset(h.body().get("email"), h.base_url())
    return {"ok": True}  # the same answer whether or not the account exists


@route("POST", "/api/auth/reset")
def api_reset(h, ctx):
    if not settings.get().cloud:
        raise ApiError(HTTPStatus.NOT_FOUND, "accounts are a cloud feature")
    _auth_limit(h)
    b = h.body()
    u = auth.reset_password(b.get("token"), b.get("password"))
    wsid = auth.default_workspace(u["id"])
    if not wsid:
        return {"ok": True, "next": "/login"}
    token = auth.create_session(u["id"], wsid, h.client_ip(), h.headers.get("User-Agent"))
    return HTTPStatus.OK, {"ok": True, "next": "/app"}, {"Set-Cookie": auth.cookie_header(token)}


@route("POST", "/api/auth/verify")
def api_verify(h, ctx):
    _auth_limit(h)
    uid = auth.verify_email(h.body().get("token"))
    db.event("email.verified", None, uid)
    return {"ok": True, "next": "/app" if ctx.user else "/login"}


@route("POST", "/api/auth/verify/resend", "user")
def api_verify_resend(h, ctx):
    _auth_limit(h)
    if auth.is_verified(ctx.user["id"]):
        return {"ok": True, "already": True}
    auth.send_verification(ctx.user, h.base_url())
    return {"ok": True}


@route("PUT", "/api/me/profile", "user")
def api_profile(h, ctx):
    name = str(h.body().get("name") or "").strip()[:80]
    db.run("UPDATE users SET name=? WHERE id=?", name, ctx.user["id"])
    db.event("profile.updated", ctx.ws["id"])
    return {"ok": True, "name": name}


@route("PUT", "/api/me/password", "user")
def api_password(h, ctx):
    if not settings.get().cloud:
        raise ApiError(HTTPStatus.NOT_FOUND, "accounts are a cloud feature")
    _auth_limit(h)
    b = h.body()
    auth.change_password(ctx.user["id"], b.get("current"), b.get("password"), keep_token=ctx.token)
    db.event("password.changed", ctx.ws["id"])
    return {"ok": True}


@route("GET", "/api/workspaces", "user")
def api_workspaces(h, ctx):
    return {"workspaces": auth.workspaces_of(ctx.user["id"]) if settings.get().cloud else [ws_summary(ctx.ws) | {"role": ctx.role}],
            "current": ctx.ws["id"]}


@route("POST", "/api/workspaces", "user")
def api_workspace_create(h, ctx):
    if not settings.get().cloud:
        raise ApiError(HTTPStatus.NOT_FOUND, "workspaces are a cloud feature")
    write_limit(ctx)
    wsid = auth.create_workspace(ctx.user["id"], h.body().get("name"))
    db.event("workspace.created", wsid)
    auth.switch_session_workspace(ctx.token, ctx.user["id"], wsid)
    return HTTPStatus.CREATED, {"ok": True, "id": wsid}


@route("POST", "/api/workspaces/switch", "user")
def api_workspace_switch(h, ctx):
    if not settings.get().cloud:
        raise ApiError(HTTPStatus.NOT_FOUND, "workspaces are a cloud feature")
    auth.switch_session_workspace(ctx.token, ctx.user["id"], str(h.body().get("id") or ""))
    return {"ok": True}


@route("GET", "/api/invites/lookup")
def api_invite_lookup(h, ctx):
    info = auth.invite_info(h.query.get("token"))
    if not info:
        raise ApiError(HTTPStatus.NOT_FOUND, "This invitation has expired, was revoked or was already used. Ask for a new one.")
    return {**info, "signed_in_as": ctx.user["email"] if ctx.user else None}


@route("POST", "/api/invites/accept", "user")
def api_invite_accept(h, ctx):
    t = auth.accept_invite(h.body().get("token"), ctx.user)
    auth.switch_session_workspace(ctx.token, ctx.user["id"], t["workspace_id"])
    db.event("member.joined", t["workspace_id"], role=t["role"], via="invite")
    return {"ok": True, "next": "/app"}


@route("POST", "/api/auth/logout")
def api_logout(h, ctx):
    auth.end_session(ctx.token)
    return HTTPStatus.OK, {"ok": True}, {"Set-Cookie": auth.cookie_header("", max_age=0)}


@route("GET", "/api/me")
def api_me(h, ctx):
    s = settings.get()
    if ctx.ws is None:
        return {"authenticated": False, "mode": s.mode, "dev_billing": s.dev_billing}
    return {"authenticated": True, "mode": s.mode, "dev_billing": s.dev_billing, "user": ctx.user, "role": ctx.role,
            "verified": (not s.cloud) or bool(ctx.user.get("email_verified_at")), "verification_required": needs_verification(),
            "workspaces": len(auth.workspaces_of(ctx.user["id"])) if s.cloud else 1,
            "workspace": ws_summary(ctx.ws), "usage": usage(ctx.ws), "onboarding": onboarding(ctx) if s.cloud else None}


def onboarding(ctx):
    """Setup steps a new workspace has done, for the getting-started checklist."""
    wsid = ctx.ws["id"]
    data, ver, _ = tenants.get_settings(wsid)
    has = lambda sql, *a: db.one(sql, *a) is not None  # noqa: E731
    return {"verified": bool(ctx.user.get("email_verified_at")) or not needs_verification(),
            "tuned": ver > 1 or bool(data.get("weights") or data.get("caps")),
            "key": has("SELECT 1 FROM api_keys WHERE workspace_id=? LIMIT 1", wsid),
            "call": has("SELECT 1 FROM usage WHERE workspace_id=? AND metric='api' AND count>0 LIMIT 1", wsid),
            "webhook": bool((data.get("webhook") or {}).get("url")),
            "invite": has("SELECT 1 FROM members WHERE workspace_id=? AND user_id<>? LIMIT 1", wsid, ctx.user["id"])
                      or has("SELECT 1 FROM auth_tokens WHERE workspace_id=? AND kind='invite' LIMIT 1", wsid)}


# ── workspace ───────────────────────────────────────────────────────────────────────────
@route("GET", "/api/workspace")
def api_workspace(h, ctx):
    if ctx.ws is None:
        return {**guest_workspace(), "guest": True, "recommendations": None}
    return workspace_payload(ctx)


@route("GET", "/api/workspace/version")
def api_workspace_version(h, ctx):
    """The settings version, and the cost basis the workspace prices on: a basis learned from its agents' usage can
    move without a settings change (re-scoring its best fit models and routes), so open pages reload prices on it."""
    if not ctx.ws:
        return {"version": 0}
    return {"version": tenants.version(ctx.ws["id"]), "blend": tenants.cost_basis(ctx.ws)[0]}


@route("PUT", "/api/workspace/tuning", "user")
def api_tuning(h, ctx):
    write_limit(ctx)
    b = h.body()
    if not isinstance(b, dict) or "weights" not in b:
        raise ApiError(HTTPStatus.BAD_REQUEST, 'expected {"weights": {...}, "caps": {...}, "floors": {...}}')
    _, ver = tenants.save_tuning(ctx.ws, b["weights"], b.get("caps"), b.get("floors"))
    audit_coalesced(ctx, "tuning.saved")
    return workspace_payload(ctx)


@route("POST", "/api/workspace/aliases", "user")
def api_add_alias(h, ctx):
    write_limit(ctx)
    b = h.body()
    tenants.add_alias(ctx.ws, b.get("name"), b.get("definition"), b.get("preset"))
    return HTTPStatus.CREATED, workspace_payload(ctx)


@route("DELETE", "/api/workspace/aliases/<name>", "user")
def api_remove_alias(h, ctx, name):
    write_limit(ctx)
    tenants.remove_alias(ctx.ws, name)
    db.event("alias.removed", ctx.ws["id"], alias=name)
    return workspace_payload(ctx)


@route("PUT", "/api/workspace/aliases/order", "user")
def api_alias_order(h, ctx):
    write_limit(ctx)
    tenants.reorder_aliases(ctx.ws, (h.body() or {}).get("order"))
    return workspace_payload(ctx)


@route("PUT", "/api/workspace/chooser", "user")
def api_workspace_chooser(h, ctx):
    """Save the workspace's Chooser settings: {"default_mode"?, "modes"?: {name: {tradeoff?, constraints?, options?}}}."""
    write_limit(ctx)
    tenants.set_chooser(ctx.ws, h.body())
    return modes_body(ctx)


@route("PUT", "/api/workspace/current", "user")
def api_current(h, ctx):
    write_limit(ctx)
    b = h.body()
    tenants.set_current(ctx.ws, b.get("alias"), b.get("model"))
    return workspace_payload(ctx)


@route("PUT", "/api/workspace/webhook", "user")
def api_webhook(h, ctx):
    need_admin(ctx)
    b = h.body()
    hook, _ = tenants.set_webhook(ctx.ws, b.get("url"), bool(b.get("rotate")))
    return {"url": hook["url"], "secret": hook["secret"]}


@route("POST", "/api/workspace/webhook/test", "user")
def api_webhook_test(h, ctx):
    need_admin(ctx)
    plans.require(ctx.ws, "webhooks")
    data, _, _ = tenants.get_settings(ctx.ws["id"])
    hook = data.get("webhook") or {}
    if not hook.get("url"):
        raise ApiError(HTTPStatus.BAD_REQUEST, "set a webhook URL first")
    ok, err = tenants.send_webhook(hook, ctx.ws["id"], {"Example": ("old/model", "new/model")}, None, event="test")
    db.event("webhook.tested", ctx.ws["id"], ok=ok)
    return {"ok": ok, "error": err}


@route("GET", "/api/workspace/webhook/deliveries", "user")
def api_webhook_deliveries(h, ctx):
    need_admin(ctx)
    return {"deliveries": tenants.deliveries(ctx.ws["id"])}


@route("POST", "/api/workspace/webhook/deliveries/<did>/redeliver", "user")
def api_webhook_redeliver(h, ctx, did):
    need_admin(ctx)
    try:
        out = tenants.redeliver(ctx.ws, int(did))
    except ValueError as e:
        raise ApiError(HTTPStatus.BAD_REQUEST, str(e)) from None
    if out is None:
        raise ApiError(HTTPStatus.NOT_FOUND, "no such delivery")
    db.event("webhook.redelivered", ctx.ws["id"], ctx.user["id"], delivery=int(did), ok=out[0])
    return {"ok": out[0], "error": out[1]}


@route("GET", "/api/workspace/history", "user")
def api_history(h, ctx):
    return {"history": tenants.history(ctx.ws), "days": plans.limit(ctx.ws, "history_days")}


@route("PUT", "/api/workspace/name", "user")
def api_ws_name(h, ctx):
    need_admin(ctx)
    name = str(h.body().get("name") or "").strip()[:60]
    if not name:
        raise ApiError(HTTPStatus.BAD_REQUEST, "name required")
    db.run("UPDATE workspaces SET name=? WHERE id=?", name, ctx.ws["id"])
    db.event("workspace.renamed", ctx.ws["id"], name=name, was=ctx.ws["name"])
    return {"ok": True, "name": name}


# ── API keys ────────────────────────────────────────────────────────────────────────────
@route("GET", "/api/keys", "user")
def api_keys(h, ctx):
    return {"keys": auth.list_keys(ctx.ws["id"]), "limit": plans.limit(ctx.ws, "api_keys"), "scopes": list(auth.SCOPES)}


@route("POST", "/api/keys", "user")
def api_key_create(h, ctx):
    need_verified(ctx)
    need_admin(ctx)
    plans.check_limit(ctx.ws, "api_keys", len(auth.list_keys(ctx.ws["id"])))
    b = h.body()
    k = auth.create_key(ctx.ws["id"], b.get("name"), b.get("scopes"), b.get("expires_days"), ctx.user["id"])
    db.event("key.created", ctx.ws["id"], ctx.user["id"], key=k["id"], name=k["name"], scopes=k["scopes"],
             expires_at=k["expires_at"])
    return HTTPStatus.CREATED, k


@route("DELETE", "/api/keys/<kid>", "user")
def api_key_revoke(h, ctx, kid):
    need_admin(ctx)
    if not auth.revoke_key(ctx.ws["id"], kid):
        raise ApiError(HTTPStatus.NOT_FOUND, "no such key")
    db.event("key.revoked", ctx.ws["id"], ctx.user["id"], key=kid)
    return {"ok": True}


# ── usage ───────────────────────────────────────────────────────────────────────────────
@route("GET", "/api/usage", "user")
def api_usage(h, ctx):
    """Daily API requests for the last N days (per workspace and per key), against the plan's quota."""
    try:
        days = max(7, min(90, int(h.query.get("days") or 30)))
    except ValueError:
        days = 30
    wsid = ctx.ws["id"]
    series = db.usage_series(wsid, "api", days)
    keys = auth.list_keys(wsid)
    per_key = []
    for k in keys:
        total = sum(c for _, c in db.usage_series(wsid, "api:" + k["id"], days))
        per_key.append({"id": k["id"], "name": k["name"], "prefix": k["prefix"], "requests": total, "last_used_at": k["last_used_at"]})
    per_key.sort(key=lambda r: -r["requests"])
    lim = plans.limit(ctx.ws, "api_requests_per_day")
    total = sum(c for _, c in series)
    return {"days": days, "series": [{"day": d, "requests": c} for d, c in series], "per_key": per_key,
            "limit": lim, "today": series[-1][1] if series else 0, "total": total,
            "peak": max((c for _, c in series), default=0), "warn_at": QUOTA_WARN}


# ── sessions ────────────────────────────────────────────────────────────────────────────
@route("GET", "/api/me/sessions", "user")
def api_sessions(h, ctx):
    if ctx.via != "session":
        return {"sessions": []}
    return {"sessions": auth.list_sessions(ctx.user["id"], ctx.token)}


@route("DELETE", "/api/me/sessions/<sid>", "user")
def api_session_end(h, ctx, sid):
    if ctx.via != "session" or not auth.end_sessions(ctx.user["id"], ctx.token, session_id=sid):
        raise ApiError(HTTPStatus.NOT_FOUND, "no such session (to end this one, sign out)")
    db.event("session.revoked", ctx.ws["id"], ctx.user["id"])
    return {"ok": True}


@route("POST", "/api/me/sessions/revoke-others", "user")
def api_sessions_end_others(h, ctx):
    n = auth.end_sessions(ctx.user["id"], ctx.token) if ctx.via == "session" else 0
    db.event("session.revoked", ctx.ws["id"], ctx.user["id"], count=n)
    return {"ok": True, "ended": n}


# ── team ────────────────────────────────────────────────────────────────────────────────
@route("GET", "/api/members", "user")
def api_members(h, ctx):
    rows = db.all_("SELECT u.id, u.email, u.name, m.role, m.created_at, u.last_login_at FROM members m JOIN users u ON u.id=m.user_id "
                   "WHERE m.workspace_id=? ORDER BY m.created_at", ctx.ws["id"])
    invites = auth.pending_invites(ctx.ws["id"]) if ctx.admin else []
    return {"members": rows, "invites": invites, "limit": plans.limit(ctx.ws, "members"), "roles": list(auth.ROLES)}


@route("POST", "/api/members", "user")
def api_member_add(h, ctx):
    """Invite someone by email (Team plan). They join when they accept the emailed link."""
    need_admin(ctx)
    plans.require(ctx.ws, "team")
    need_verified(ctx)
    write_limit(ctx)
    b = h.body()
    n = db.one("SELECT COUNT(*) AS n FROM members WHERE workspace_id=?", ctx.ws["id"])["n"] + len(auth.pending_invites(ctx.ws["id"]))
    plans.check_limit(ctx.ws, "members", n)
    role = b.get("role") if b.get("role") in auth.INVITE_ROLES else "member"
    if role == "admin" and ctx.role != "owner" and ctx.role != "admin":
        role = "member"
    tid = auth.invite(ctx.ws, ctx.user, b.get("email"), role, h.base_url())
    db.event("member.invited", ctx.ws["id"], email=auth.normalise_email(b.get("email")), role=role)
    return HTTPStatus.CREATED, {"ok": True, "invited": True, "id": tid}


@route("DELETE", "/api/invites/<tid>", "user")
def api_invite_revoke(h, ctx, tid):
    need_admin(ctx)
    t = db.one("SELECT email FROM auth_tokens WHERE id=? AND workspace_id=? AND kind='invite' AND used_at IS NULL", tid, ctx.ws["id"])
    if not t:
        raise ApiError(HTTPStatus.NOT_FOUND, "no such invitation")
    auth.use_token(tid)
    db.event("member.invite_revoked", ctx.ws["id"], email=t["email"])
    return {"ok": True}


@route("PUT", "/api/members/<uid>", "user")
def api_member_role(h, ctx, uid):
    need_admin(ctx)
    role = h.body().get("role")
    if role not in auth.INVITE_ROLES:
        raise ApiError(HTTPStatus.BAD_REQUEST, "role must be admin, member or viewer (use transfer ownership for owner)")
    m = db.one("SELECT role FROM members WHERE workspace_id=? AND user_id=?", ctx.ws["id"], uid)
    if not m:
        raise ApiError(HTTPStatus.NOT_FOUND, "not a member")
    if m["role"] == "owner":
        raise ApiError(HTTPStatus.BAD_REQUEST, "the owner's role changes only by transferring ownership")
    if uid == ctx.user["id"]:
        raise ApiError(HTTPStatus.BAD_REQUEST, "you can't change your own role")
    db.run("UPDATE members SET role=? WHERE workspace_id=? AND user_id=?", role, ctx.ws["id"], uid)
    db.event("member.role_changed", ctx.ws["id"], member=uid, role=role, was=m["role"])
    return {"ok": True}


@route("POST", "/api/members/<uid>/owner", "user")
def api_member_owner(h, ctx, uid):
    need_owner(ctx)
    if uid == ctx.user["id"] or not db.one("SELECT 1 AS ok FROM members WHERE workspace_id=? AND user_id=?", ctx.ws["id"], uid):
        raise ApiError(HTTPStatus.BAD_REQUEST, "choose another member of this workspace")
    with db.tx() as c:
        c.execute("UPDATE members SET role='admin' WHERE workspace_id=? AND user_id=?", (ctx.ws["id"], ctx.user["id"]))
        c.execute("UPDATE members SET role='owner' WHERE workspace_id=? AND user_id=?", (ctx.ws["id"], uid))
    db.event("workspace.ownership_transferred", ctx.ws["id"], member=uid)
    return {"ok": True}


@route("DELETE", "/api/members/<uid>", "user")
def api_member_remove(h, ctx, uid):
    leaving = uid == ctx.user["id"]
    if not leaving:
        need_admin(ctx)
    m = db.one("SELECT role FROM members WHERE workspace_id=? AND user_id=?", ctx.ws["id"], uid)
    if not m:
        raise ApiError(HTTPStatus.NOT_FOUND, "not a member")
    if m["role"] == "owner":
        raise ApiError(HTTPStatus.BAD_REQUEST, "the owner cannot leave or be removed; transfer ownership first")
    db.run("DELETE FROM members WHERE workspace_id=? AND user_id=?", ctx.ws["id"], uid)
    db.run("DELETE FROM sessions WHERE user_id=? AND workspace_id=?", uid, ctx.ws["id"]) if not leaving else None
    db.event("member.left" if leaving else "member.removed", ctx.ws["id"], member=uid)
    return {"ok": True}


# ── audit log ───────────────────────────────────────────────────────────────────────────
def audit_rows(ctx, q, limit=100):
    days = plans.limit(ctx.ws, "history_days")
    since = max(float(q.get("since") or 0), time.time() - days * 86400 if days else 0)
    sql = ["SELECT e.id, e.type, e.data, e.at, e.user_id, u.email AS actor_email, u.name AS actor_name FROM events e "
           "LEFT JOIN users u ON u.id=e.user_id WHERE e.workspace_id=? AND e.at>=?"]
    args = [ctx.ws["id"], since]
    sql.append("AND e.type NOT IN (%s)" % ",".join("?" * len(AUDIT_HIDDEN)))
    args += list(AUDIT_HIDDEN)
    if q.get("type"):
        sql.append("AND (e.type=? OR e.type LIKE ?)")
        args += [q["type"], q["type"].rstrip(".") + ".%"]
    if q.get("actor"):
        sql.append("AND (e.user_id=? OR u.email=?)")
        args += [q["actor"], q["actor"]]
    if q.get("until"):
        sql.append("AND e.at<=?")
        args.append(float(q["until"]))
    if q.get("before"):
        sql.append("AND e.id<?")
        args.append(int(q["before"]))
    sql.append("ORDER BY e.id DESC LIMIT ?")
    args.append(limit)
    rows = db.all_(" ".join(sql), *args)
    for r in rows:
        r["data"] = json.loads(r["data"]) if r["data"] else {}
    return rows, days


@route("GET", "/api/audit", "user")
def api_audit(h, ctx):
    need_admin(ctx)
    rows, days = audit_rows(ctx, h.query, min(int(h.query.get("limit") or 100), 500))
    return {"events": rows, "retention_days": days, "can_export": plans.allows(ctx.ws, "audit_export"),
            "next": rows[-1]["id"] if len(rows) >= min(int(h.query.get("limit") or 100), 500) else None}


@route("GET", "/api/audit/export", "user")
def api_audit_export(h, ctx):
    need_admin(ctx)
    plans.require(ctx.ws, "audit_export")
    rows, _ = audit_rows(ctx, h.query, 50_000)
    db.event("audit.exported", ctx.ws["id"], rows=len(rows), format=h.query.get("format") or "csv")
    stamp = time.strftime("%Y%m%d", time.gmtime())
    if h.query.get("format") == "json":
        body = json.dumps({"workspace": ctx.ws["id"], "events": rows}, indent=1).encode()
        ctype, ext = "application/json", "json"
    else:
        import csv, io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["id", "time_utc", "type", "actor_email", "ip", "details"])
        for r in rows:
            d = dict(r["data"])
            ip = d.pop("ip", "")
            w.writerow([r["id"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["at"])), r["type"], r["actor_email"] or "", ip, json.dumps(d)])
        body, ctype, ext = buf.getvalue().encode(), "text/csv; charset=utf-8", "csv"
    h.send_response(HTTPStatus.OK)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Disposition", f'attachment; filename="audit-{ctx.ws["id"]}-{stamp}.{ext}"')
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    h.wfile.write(body)


# ── billing ─────────────────────────────────────────────────────────────────────────────
@route("POST", "/api/billing/checkout", "user")
def api_checkout(h, ctx):
    need_admin(ctx)
    if not settings.get().cloud:
        raise ApiError(HTTPStatus.NOT_FOUND, "billing is a cloud feature")
    b = h.body()
    return billing.checkout(ctx.ws, ctx.user, b.get("plan"), b.get("interval") or "month")


@route("POST", "/api/billing/portal", "user")
def api_portal(h, ctx):
    need_admin(ctx)
    if not settings.get().cloud:
        raise ApiError(HTTPStatus.NOT_FOUND, "billing is a cloud feature")
    return billing.portal(ctx.ws)


@route("POST", "/api/billing/webhook")
def api_stripe_webhook(h, ctx):
    payload = h.raw_body()
    if not billing.verify(payload, h.headers.get("Stripe-Signature"), settings.get().stripe_webhook_secret):
        raise ApiError(HTTPStatus.BAD_REQUEST, "bad signature")
    result = billing.handle_event(json.loads(payload))
    return {"received": True, "result": result}


# ── public API (/v1) ────────────────────────────────────────────────────────────────────
def metered(h, ctx):
    """Daily quota per plan + burst smoothing; sets the X-RateLimit headers."""
    lim = plans.limit(ctx.ws, "api_requests_per_day")
    if not ratelimit.API.allow(ctx.ws["id"]):
        raise ApiError(HTTPStatus.TOO_MANY_REQUESTS, "too many requests per minute")
    used = db.bump_usage(ctx.ws["id"], "api")
    if ctx.key:
        db.bump_usage(ctx.ws["id"], "api:" + ctx.key["id"])
    if lim is not None:
        quota_alert(h, ctx.ws, used, lim)
    if lim is not None and used > lim:
        raise ApiError(HTTPStatus.TOO_MANY_REQUESTS, f"daily limit of {lim} requests reached", upgrade="pro")
    return {"X-RateLimit-Limit": str(lim) if lim is not None else "unlimited",
            "X-RateLimit-Remaining": str(max(0, lim - used)) if lim is not None else "unlimited"}


def quota_alert(h, ws, used, lim):
    """Email the workspace's owners and admins once a day when the API quota passes 80%, and again at 100%."""
    level = "reached" if used == lim + 1 else "warning" if used == math.ceil(lim * QUOTA_WARN) else None
    if not level or not settings.get().cloud:
        return
    db.event("quota." + level, ws["id"], used=used, limit=lim)
    pct = "100%" if level == "reached" else f"{int(QUOTA_WARN * 100)}%"
    what = (f"has used its daily limit of {lim:,} API requests. Further requests are refused with 429 until midnight UTC."
            if level == "reached" else f"has used {pct} of its daily limit of {lim:,} API requests ({used:,} so far today, UTC).")
    for r in db.all_("SELECT u.email FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=? AND m.role IN ('owner','admin')",
                     ws["id"]):
        mail.send(r["email"], f"{ws['name']}: API quota {pct} used",
                  f"Your workspace {ws['name']} {what}\n\nSee usage, or upgrade for a higher limit:\n"
                  f"{h.base_url()}/app#settings/usage" + mail.footer())


@route("GET", "/v1/recommendations", "key")
def v1_recs(h, ctx):
    hdrs = metered(h, ctx)
    recs = tenants.recommendations(ctx.ws["id"]) or tenants.recompute(ctx.ws)
    if not recs:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "market data is still loading")
    return HTTPStatus.OK, recs, hdrs


@route("GET", "/v1/recommendations/<alias>", "key")
def v1_rec(h, ctx, alias):
    hdrs = metered(h, ctx)
    recs = tenants.recommendations(ctx.ws["id"]) or tenants.recompute(ctx.ws) or {}
    entry = (recs.get("aliases") or {}).get(alias)
    if entry is None:
        raise ApiError(HTTPStatus.NOT_FOUND, f"no alias called {alias!r} in this workspace")
    return HTTPStatus.OK, {"alias": alias, "generated_at": recs["generated_at"], **entry}, hdrs


@route("GET", "/v1/market", "key")
def v1_market(h, ctx):
    """The market snapshot: every purchasable model with its lowest price and use-case scores."""
    hdrs = metered(h, ctx)
    snap = tenants.snapshot_for(ctx.ws)
    if not snap:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "market data is still loading")
    q = (h.query.get("q") or "").lower()
    try:
        limit = max(1, min(500, int(h.query.get("limit") or 100)))
    except ValueError:
        limit = 100
    rows = [m for m in snap["models"] if not q or q in (m["id"] + " " + m["name"]).lower()]
    out = [{"id": m["id"], "name": m["name"], "released": m["released"], "context": m["ctx"], "tools": m["tools"],
            "reasoning": m["reasoning"], "cost": m["cost"]["lowest"], "scores": {c: s["s"] for c, s in m["scores"].items()}}
           for m in rows[:limit]]
    return HTTPStatus.OK, {"generated_at": snap["generated_at"], "count": len(rows), "models": out}, hdrs


@route("GET", "/v1/deals", "key")
def v1_deals(h, ctx):
    """Promotions, discounts and price cuts on models sold through the workspace's approved providers, and the alias
    picks they change (picks are priced at the deal; `aliases` compares them with the picks at regular prices)."""
    hdrs = metered(h, ctx)
    out = tenants.deals_report(ctx.ws)
    if out is None:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "market data is still loading")
    return HTTPStatus.OK, out, hdrs


# ── routes (/v1/routes: which model each alias points at) ─────────────────────────────
def _snap_or_503(ws=None):
    snap = tenants.snapshot_for(ws)
    if not snap:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "market data is still loading")
    return snap


def _ensure_routes(ws, snap):
    routes, _ = router.load(ws["id"])
    if router.needs_update(routes):
        tenants.recompute(ws, snap)
    return snap


def _needs_from_query(q):
    needs = {}
    if q.get("tools") in ("1", "true", "yes"):
        needs["tools"] = True
    try:
        if q.get("context"):
            needs["context"] = max(0, int(q["context"]))
    except ValueError:
        raise ApiError(HTTPStatus.BAD_REQUEST, "context must be a token count") from None
    return needs


@route("GET", "/v1/models", "key")
def v1_models(h, ctx):
    """OpenAI-compatible model list: your aliases, each resolving to its live route (so SDKs can list them)."""
    hdrs = metered(h, ctx)
    snap = _ensure_routes(ctx.ws, _snap_or_503(ctx.ws))
    routes, _ = router.load(ctx.ws["id"])
    data = [{"id": alias, "object": "model", "created": int(r.get("since") or 0), "owned_by": "lom",
             "lom": {"routes_to": r.get("model"), "mode": r.get("mode"), "fallbacks": r.get("fallbacks")}}
            for alias, r in routes.items()]
    return HTTPStatus.OK, {"object": "list", "data": data}, hdrs


@route("GET", "/v1/routes", "key")
def v1_routes(h, ctx):
    hdrs = metered(h, ctx)
    snap = _ensure_routes(ctx.ws, _snap_or_503(ctx.ws))
    routes, ver = router.load(ctx.ws["id"])
    needs = _needs_from_query(h.query)
    return HTTPStatus.OK, {"version": ver, "generated_at": snap["generated_at"], "ttl_seconds": router.TTL,
                           "routes": {a: router.resolve(ctx.ws, a, snap, needs) for a in routes}}, hdrs


@route("GET", "/v1/routes/<alias>", "key")
def v1_route(h, ctx, alias):
    hdrs = metered(h, ctx)
    snap = _ensure_routes(ctx.ws, _snap_or_503(ctx.ws))
    out = router.resolve(ctx.ws, alias, snap, _needs_from_query(h.query))
    etag = f'"{ctx.ws["id"]}-{out["version"]}-{out["model"]}"'
    hdrs.update({"ETag": etag, "Cache-Control": f"private, max-age={min(router.TTL, 60)}"})
    return HTTPStatus.OK, out, hdrs


# ── alias config download (/v1/aliases/config) and the MCP server (/mcp) ─────────────────
def public_base(h):
    s = settings.get()
    return s.base_url or f"http://{h.headers.get('Host') or 'localhost'}"


@route("GET", "/v1/aliases/config", "key")
def v1_alias_config(h, ctx):
    """The latest alias config to download: every alias's current model and fallbacks (?format=json|env, ?aliases=a,b)."""
    fmt = (h.query.get("format") or "json").lower()
    if fmt not in aliasconfig.FORMATS:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"format must be one of {', '.join(aliasconfig.FORMATS)}")
    hdrs = metered(h, ctx)
    only = [a.strip() for a in (h.query.get("aliases") or "").split(",") if a.strip()] or None
    cfg = aliasconfig.build(ctx.ws, _snap_or_503(), public_base(h), only)
    etag = f'"{cfg["etag"]}-{fmt}"'
    hdrs.update({"ETag": etag, "Cache-Control": f"private, max-age={min(router.TTL, 60)}", "X-LOM-Config-Version": str(cfg["version"])})
    if h.query.get("download") in ("1", "true", "yes"):
        hdrs["Content-Disposition"] = f'attachment; filename="lom-aliases.{fmt}"'
    if etag in [t.strip() for t in (h.headers.get("If-None-Match") or "").split(",")]:
        h.send_response(HTTPStatus.NOT_MODIFIED)
        for k, v in hdrs.items():
            h.send_header(k, v)
        h.end_headers()
        return None
    body, ctype = aliasconfig.render(cfg, fmt)
    h.send_response(HTTPStatus.OK)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(body)))
    for k, v in hdrs.items():
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(body)
    return None


class McpBackend:
    """What the MCP tools read, for one authenticated workspace. Every data read counts as one API request."""

    def __init__(self, h, ctx):
        self.h, self.ctx = h, ctx

    def _snap(self):
        try:
            metered(self.h, self.ctx)
            return _snap_or_503(self.ctx.ws)
        except ApiError as e:
            raise RuntimeError(str(e)) from None

    def config(self, only=None):
        return aliasconfig.build(self.ctx.ws, self._snap(), public_base(self.h), only)

    def resolve(self, alias, needs):
        snap = self._snap()
        _ensure_routes(self.ctx.ws, snap)
        return router.resolve(self.ctx.ws, alias, snap, needs)


@route("POST", "/mcp", "key")
def mcp_post(h, ctx):
    """MCP over Streamable HTTP (stateless, JSON responses). Authenticate with 'Authorization: Bearer mf_live_...'."""
    if not h._origin_ok():  # the MCP spec requires Origin validation (DNS rebinding)
        raise ApiError(HTTPStatus.FORBIDDEN, "forbidden origin")
    try:
        length = int(h.headers.get("Content-Length") or 0)
    except ValueError:
        length = -1
    if not 0 < length <= MAX_BODY:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"expected a JSON-RPC body of at most {MAX_BODY // 1024} KB")
    out = mcp.handle(h.rfile.read(length), McpBackend(h, ctx))
    if out is None:  # notifications only
        h.send_response(HTTPStatus.ACCEPTED)
        h.send_header("Content-Length", "0")
        h.end_headers()
        return None
    return out


@route("GET", "/mcp")
def mcp_other(h, ctx):
    raise ApiError(HTTPStatus.METHOD_NOT_ALLOWED, "this MCP endpoint is stateless: POST JSON-RPC messages to /mcp")


def oai_error(h, status, message, code=None, headers=None, **extra):
    """OpenAI-style error body, so SDKs surface our message."""
    h._json({"error": {"message": message, "type": "invalid_request_error" if status < 500 else "upstream_error",
                       "code": code, **extra}}, status, headers)


GATEWAY_GONE = ("The League of Models gateway has been retired: League of Models no longer forwards model requests or "
                "stores provider keys. Call your provider directly and ask POST /v1/choose (or GET /v1/routes/<alias>) "
                "which model to use.")


@route("POST", "/v1/chat/completions", "gone")
def v1_chat(h, ctx):
    """Retired: the OpenAI-compatible gateway that forwarded requests with a stored OpenRouter key."""
    return oai_error(h, 410, GATEWAY_GONE, "gateway_retired", docs="/docs#choose")


# ── routing settings (the app) ──────────────────────────────────────────────────────────
@route("GET", "/api/routing")
def api_routing(h, ctx):
    if ctx.ws is None:
        raise ApiError(HTTPStatus.UNAUTHORIZED, "sign in first", signin="/login")
    snap = tenants.snapshot_for(ctx.ws)
    if snap:
        _ensure_routes(ctx.ws, snap)
    routes, ver = router.load(ctx.ws["id"])
    by = {m["id"]: m for m in (snap or {}).get("models", [])}
    fit = lambda r, m: (r.get("fit_of") or {}).get(m)  # noqa: E731
    view = {a: {**r, "details": router.model_brief(by[r["model"]], r.get("fit")) if r.get("model") in by else None,
                "fallback_details": [router.model_brief(by[m], fit(r, m)) for m in r.get("fallbacks") or [] if m in by]}
            for a, r in routes.items()}
    data, _, _ = tenants.get_settings(ctx.ws["id"])
    return {"routes": view, "version": ver, "config": tenants.clean(data)["routes"],
            "limits": {"fallbacks": plans.limit(ctx.ws, "fallbacks")}, "defaults": router.DEFAULTS}


@route("PUT", "/api/routing/routes/<alias>", "user")
def api_route_config(h, ctx, alias):
    write_limit(ctx)
    tenants.set_route(ctx.ws, alias, h.body())
    return api_routing(h, ctx)


@route("PUT", "/api/routing/providers/<provider>", "user")
def api_provider_key(h, ctx, provider):
    """Retired with the gateway: League of Models does not store model-provider keys."""
    raise ApiError(HTTPStatus.GONE, "provider keys are no longer stored: the gateway has been retired")


# ── model ranking API (/v1/rank, /v1/triage) ────────────────────────────────────────────
def rank_metered(h, ctx):
    """Beta key: per-IP burst + daily limits. Workspace key or session: the plan's API quota. Self-hosted: none."""
    s = settings.get()
    if ctx.via == "beta":
        ip = h.client_ip()
        if not ratelimit.BETA.allow(ip):
            raise ApiError(HTTPStatus.TOO_MANY_REQUESTS, "beta key: too many requests per minute from this address")
        used = db.bump_usage(f"beta:{ip}", "rank")
        if used > s.beta_daily:
            raise ApiError(HTTPStatus.TOO_MANY_REQUESTS, f"beta key: daily limit of {s.beta_daily} requests per address reached; "
                           "create a free account for your own key", signup="/signup")
        return {"X-RateLimit-Limit": str(s.beta_daily), "X-RateLimit-Remaining": str(max(0, s.beta_daily - used)), "X-LOM-Beta": "true"}
    if ctx.via == "selfhost":
        return {"X-RateLimit-Limit": "unlimited"}
    return metered(h, ctx)


def _rank_body(h):
    body = h.body(GATEWAY_BODY)
    try:
        return ranker.parse(body)
    except ranker.RankError as e:
        raise ApiError(HTTPStatus.BAD_REQUEST, str(e), field=e.field) from None


@route("POST", "/v1/rank", "rank")
def v1_rank(h, ctx):
    """Rank every purchasable model for one request (prompt / conversation / task + weights, limits, filters)."""
    hdrs = rank_metered(h, ctx)
    req = _rank_body(h)
    snap = tenants.snapshot_for(ctx.ws)  # a workspace key ranks within that workspace's approved providers
    if not snap:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "market data is still loading; try again in a minute")
    out = ranker.rank(snap, req)
    db.event("rank", ctx.ws["id"] if ctx.ws else None, None, via=ctx.via, category=out["triage"]["category"],
             candidates=out["candidates"])
    return HTTPStatus.OK, out, hdrs


@route("POST", "/v1/triage", "rank")
def v1_triage(h, ctx):
    """Just the classification: what a prompt / conversation / task needs from a model."""
    hdrs = rank_metered(h, ctx)
    req = _rank_body(h)
    out = triage.classify(req["prompt"], req["messages"], req["task"], req["tools"], req["response_format"])
    out.pop("empty", None)
    return HTTPStatus.OK, {"object": "triage", **out}, hdrs


def _choose_profiles(ctx):
    """The Picks aliases a /v1/choose `profile` can name: the workspace's own, or the presets for the beta key."""
    if ctx.ws is None:
        return tenants.presets()
    data, _, _ = tenants.get_settings(ctx.ws["id"])
    return tenants.effective_defs(data)


@route("POST", "/v1/choose", "rank")
@route("POST", "/v1/select", "rank")  # the original name, kept for clients already deployed
def v1_choose(h, ctx):
    """The Chooser: one model + provider (and reasoning level) for an agent's next LLM call, with expected cost and
    savings. It recommends only; the agent makes the call. Every call is written to the workspace's Chooser log, with
    the time it took (`server_ms`; the agent's own time arrives with its next request, see lom/timetax.py)."""
    t0 = time.perf_counter()
    hdrs = rank_metered(h, ctx)
    body = h.body(GATEWAY_BODY)
    wsid = ctx.ws["id"] if ctx.ws else None
    try:
        kw = {}
        if "modes" in inspect.signature(chooser.parse).parameters:  # the mode-aware Chooser
            default_mode, modes = tenants.chooser_modes(ctx.ws)
            kw = {"modes": {m["name"]: m for m in modes}, "default_mode": default_mode}
        req, sctx = chooser.parse(body, _choose_profiles(ctx), **kw)
    except chooser.ChooseError as e:
        if wsid:
            chooserlog.record(wsid, body=body, status=400, error=str(e) if str(e).startswith(str(e.field)) else f"{e.field}: {e}",
                              via=ctx.via, server_ms=round((time.perf_counter() - t0) * 1000, 2))
        raise ApiError(HTTPStatus.BAD_REQUEST, str(e), field=e.field) from None
    snap = tenants.snapshot_for(ctx.ws)  # a workspace key chooses within that workspace's approved providers
    if not snap:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "market data is still loading; try again in a minute")
    if wsid:  # usage the agent reported for its last call calibrates this workspace's token estimates (not the beta key's)
        try:
            if sctx.get("last_call"):
                calibration.observe(wsid, sctx["last_call"])
            # the session's own answers so far (and the workspace's answer-length factor, from the last one)
            sctx["answer_history"] = workload.session_before(wsid, sctx.get("session_id"), sctx.get("last_call"))
            sctx["calibration"] = calibration.load(wsid)
        except Exception:  # calibration is a refinement: never fail a decision over it
            log.exception("chooser calibration failed")
    fp = None
    if wsid and sctx.get("session_id"):  # the session's memory: the user's pin, and models whose last call failed
        try:
            fp = sessionstate.fingerprint(body)
            sctx["session_state"] = sessionstate.before(
                wsid, sctx["session_id"], default_model=sctx.get("default"), fp=fp,
                reported_usage=sctx.get("reported_usage", False), retry=sctx.get("retry", False),
                pin=sctx.get("pin_request"), mode_changed=bool(sctx.get("mode_changed")))
        except Exception:  # noqa: BLE001 - a refinement: never fail a decision over it
            fp = None
            log.exception("chooser session state failed")
    out = chooser.choose(snap, req, sctx)
    if fp is not None:
        try:
            sessionstate.after(wsid, sctx["session_id"], fp, out["model"])
        except Exception:  # noqa: BLE001
            log.exception("chooser session state failed")
    if wsid:
        learn_workload(ctx.ws, req, sctx, out, snap)
    sv = out["savings"]["vs_default"] or out["savings"]["vs_incumbent"] or {}
    agent = sctx["agent"]["name"] if isinstance(sctx["agent"], dict) else sctx["agent"]
    db.event("choose", wsid, None, via=ctx.via, agent=str(agent or "")[:40] or None,
             decision=out["decision"], model=out["model"], category=out["task"]["category"],
             expected_usd=(out.get("cost") or {}).get("expected_request_usd"), saved_usd=sv.get("request_usd"),
             mode=(out.get("mode") or {}).get("name") if isinstance(out.get("mode"), dict) else None)
    out["server_ms"] = round((time.perf_counter() - t0) * 1000, 2)   # also tells the agent it may report its own time
    if wsid:
        chooserlog.record(wsid, body=body, response=out, via=ctx.via, server_ms=out["server_ms"],
                          last_choice=sctx.get("last_choice"))
    return HTTPStatus.OK, out, hdrs


def learn_workload(ws, req, sctx, out, snap):
    """The call teaches the workspace its cost basis (workload.py): its input, the part a prompt cache would serve,
    and its answer (estimated now, billed when the agent reports it). A newly published basis re-scores the workspace,
    so its picks and Auto-Alias routes follow. Never fails the decision."""
    try:
        a = out.get("assumptions") or {}
        est = a.get("output_estimate") or {}
        workload.session_after(ws["id"], sctx.get("session_id"), est.get("triage_tokens"), est.get("complexity"))
        cache_cfg = snap["config"].get("cache") or {}
        if workload.needs_backfill(ws["id"]) and ws["id"] not in _backfilling:
            _backfilling.add(ws["id"])     # once per process; the row's flag makes it once per workspace
            threading.Thread(target=_backfill_quietly, args=(ws, tenants.standard_blend(snap), time.time()), daemon=True).start()
        new = workload.observe(ws["id"], tenants.standard_blend(snap), cache=req.get("cache"),
                               conversation=a.get("conversation"), current_model=req.get("current_model"),
                               answer_tokens=a.get("output_tokens"), last_call=sctx.get("last_call"),
                               min_cacheable=int(cache_cfg.get("min_cacheable_tokens") or workload.MIN_CACHEABLE))
        if new and tenants.cost_basis(ws)[1]["source"] == "usage":
            log.info("workspace %s: cost basis now %s", ws["id"], workload.describe(new)["label"])
            threading.Thread(target=_recompute_quietly, args=(ws,), daemon=True).start()
    except Exception:  # noqa: BLE001 - learning is a refinement: never fail a decision over it
        log.exception("workload learning failed")


_backfilling = set()


def _backfill_quietly(ws, standard, before):
    """Learn from the Chooser log a workspace had before learning went live (a deploy, or its first call)."""
    try:
        n = workload.backfill(ws["id"], standard, before=before)
        if n:
            log.info("workspace %s: cost basis learned from %d logged calls", ws["id"], n)
            if tenants.cost_basis(ws)[1]["source"] == "usage":
                tenants.recompute(ws)
    except Exception:  # noqa: BLE001
        log.exception("cost-basis backfill failed")


def _recompute_quietly(ws):
    try:
        tenants.recompute(ws)
    except Exception:  # noqa: BLE001
        log.exception("re-scoring after a cost-basis change failed")


def cost_basis_payload(ws, admin=False):
    """The workspace's cost basis: what it prices on now, its preference, and what its agents' calls have taught it."""
    snap = tenants.snapshot()
    standard = tenants.standard_blend(snap)
    blend, info = tenants.cost_basis(ws, snap)
    learned = workload.state(ws["id"], standard) if ws else None
    if learned:
        learned = {**learned, "published_label": (workload.describe(learned["published"]) or {}).get("label") if learned["published"] else None,
                   "live_label": workload.describe(learned["live"]["mix"])["label"]}
    return {"object": "cost_basis", "basis": info, "blend": blend, "standard": standard,
            "standard_label": (workload.describe(standard) or {}).get("label"),
            "preference": tenants.get_settings(ws["id"])[0].get("cost_basis") if ws else None,
            "learned": learned, "editable": bool(ws and admin),
            "method": {"half_life_days": workload.HALF_LIFE_DAYS, "prior_calls": workload.PRIOR_CALLS,
                       "min_calls": workload.MIN_CALLS, "republish_seconds": workload.REPUBLISH_SECONDS,
                       "move_cached_share": workload.MOVE_CACHED, "move_ratio": workload.MOVE_RATIO,
                       "estimate_weight": workload.EST_WEIGHT, "docs": "docs/COST_BASIS.md"}}


@route("GET", "/api/cost-basis")
def api_cost_basis(h, ctx):
    """The workspace's cost basis (how input, cached-input and output prices weigh into one $/M) and what it learned."""
    return cost_basis_payload(ctx.ws, ctx.admin)


@route("PUT", "/api/cost-basis", "user")
def api_cost_basis_save(h, ctx):
    """{"basis": "usage" | "standard" | "custom", "custom": {"input", "cached", "output"}}: what the workspace prices
    on. Its picks, routes, price limits and the League follow at once."""
    need_admin(ctx)
    write_limit(ctx)
    try:
        tenants.set_cost_basis(ctx.ws, h.body())
    except ValueError as e:
        raise ApiError(HTTPStatus.BAD_REQUEST, str(e)) from None
    return cost_basis_payload(ctx.ws, True)


@route("GET", "/v1/cost-basis", "key")
def v1_cost_basis(h, ctx):
    """The cost basis the workspace's picks, routes and blended prices use, and the token mix its agents' calls show."""
    hdrs = metered(h, ctx)
    out = cost_basis_payload(ctx.ws)
    out.pop("editable", None)
    return HTTPStatus.OK, out, hdrs


@route("GET", "/v1/choose/profiles", "rank")
def v1_choose_profiles(h, ctx):
    """Profiles a Chooser request can name: 'default' (the caller's own settings) and every Picks alias."""
    hdrs = rank_metered(h, ctx)
    items = [{"name": "default", "source": "default", "note": "Your agent's own settings, unchanged."}]
    for name, d in _choose_profiles(ctx).items():
        req = set(d.get("require") or [])
        items.append({"name": name, "source": "picks", "note": d.get("note"),
                      "max_blended_cost": d.get("max_cost"), "min_context": d.get("min_context"),
                      "free": "free" in req or None, "require_tools": "tools" in req or None,
                      "reasoning": "reasoning" in req or None,
                      "performance": {k: v for k, v in (d.get("weights") or {}).items() if k in ranker.DIMENSIONS}})
    return HTTPStatus.OK, {"object": "list", "data": items}, hdrs


# ── Chooser modes (/v1/choose/modes), the Hermes plugin download and installer ───────────
MODES_POLL_SECONDS = 900
PLUGIN_NAME = "lom-chooser"
PLUGIN_MIN_HERMES = "0.19"
_plugin_cache = {"sig": None, "tar": None, "files": None}
_plugin_lock = threading.Lock()


def plugin_candidates():
    """Every place the plugin source may live, in the order we try them.

    $LOM_PLUGIN_DIR is a *candidate*, not an override: a deploy that sets it to a path which no longer exists must
    not hide a plugin that is in fact deployed somewhere else, or every /v1/choose/client answers 404 while the files
    sit right there.
    """
    env = os.environ.get("LOM_PLUGIN_DIR")
    cands = [Path(env)] if env else []
    cands += [
        ROOT.parent / "integrations" / "hermes" / PLUGIN_NAME,   # whole repo deployed, app at <repo>/app
        ROOT / "integrations" / "hermes" / PLUGIN_NAME,          # integrations shipped inside the app tree
        ROOT / "plugin" / PLUGIN_NAME,
        Path("/var/www/lom-plugin") / PLUGIN_NAME,          # EC2 layout: app at /var/www/lom, plugin beside it
        Path("/srv/integrations/hermes") / PLUGIN_NAME,          # the Docker image's
    ]
    return cands


def plugin_dir():
    """The Hermes plugin source, or None. A stale $LOM_PLUGIN_DIR never counts as 'not deployed'."""
    d = next((c for c in plugin_candidates() if c.is_dir()), None)
    if d is None:
        log.warning("Hermes plugin source not found; tried: %s", ", ".join(str(c) for c in plugin_candidates()))
    return d


PLUGIN_MISSING = (f"the Hermes plugin is not available on this server: its source is not deployed here "
                  f"(deploy integrations/hermes/{PLUGIN_NAME} or set LOM_PLUGIN_DIR)")


def _plugin_files(d):
    out = []
    for root, dirs, files in os.walk(d):
        dirs[:] = sorted(x for x in dirs if x not in ("__pycache__", ".cache"))
        for f in sorted(files):
            if not f.endswith((".pyc", ".pyo")):
                out.append(Path(root) / f)
    return sorted(out, key=lambda p: p.relative_to(d).as_posix())


def plugin_bundle():
    """(tarball bytes, [{path, sha256}], version) of the plugin, or None. Deterministic (sorted, zeroed mtime/owner,
    gzip header without a timestamp) and cached until a file changes."""
    d = plugin_dir()
    if d is None:
        return None
    files = _plugin_files(d)
    if not files:
        return None
    sig = (str(d), tuple((f.relative_to(d).as_posix(), f.stat().st_mtime_ns, f.stat().st_size) for f in files))
    with _plugin_lock:
        if _plugin_cache["sig"] != sig:
            buf = io.BytesIO()
            with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, compresslevel=9) as gz:
                with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tar:
                    dirs = {PLUGIN_NAME}
                    for f in files:
                        rel = f.relative_to(d)
                        dirs.update(f"{PLUGIN_NAME}/{p.as_posix()}" for p in list(rel.parents)[:-1])
                    for name in sorted(dirs):
                        ti = tarfile.TarInfo(name)
                        ti.type, ti.mode, ti.mtime = tarfile.DIRTYPE, 0o755, 0
                        tar.addfile(ti)
                    for f in files:
                        data = f.read_bytes()
                        ti = tarfile.TarInfo(f"{PLUGIN_NAME}/{f.relative_to(d).as_posix()}")
                        ti.size, ti.mtime = len(data), 0
                        ti.mode = 0o755 if os.access(f, os.X_OK) else 0o644
                        tar.addfile(ti, io.BytesIO(data))
            listing = [{"path": f.relative_to(d).as_posix(), "sha256": hashlib.sha256(f.read_bytes()).hexdigest()} for f in files]
            _plugin_cache.update(sig=sig, tar=buf.getvalue(), files=listing)
        return _plugin_cache["tar"], _plugin_cache["files"], plugin_version(d)


def plugin_version(d=None):
    d = d or plugin_dir()
    try:
        m = re.search(r'^version:\s*["\']?([\w.+-]+)', (d / "plugin.yaml").read_text(encoding="utf-8"), re.M)
    except (OSError, AttributeError):
        return None
    return m.group(1) if m else None


def modes_body(ctx):
    default_mode, modes = tenants.chooser_modes(ctx.ws)
    return {"object": "list", "default_mode": default_mode, "data": modes, "poll_seconds": MODES_POLL_SECONDS,
            "client": {"latest_version": plugin_version(), "manifest_url": "/v1/choose/client"}}


@route("GET", "/v1/choose/modes", "rank")
def v1_choose_modes(h, ctx):
    """The Chooser Modes (aliases + Chooser settings) and the default mode, for agents and the Hermes plugin (ETag / 304)."""
    hdrs = rank_metered(h, ctx)
    body = modes_body(ctx)
    etag = '"' + hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:24] + '"'
    hdrs["ETag"] = etag
    if etag in [t.strip() for t in (h.headers.get("If-None-Match") or "").split(",")]:
        h.send_response(HTTPStatus.NOT_MODIFIED)
        for k, v in hdrs.items():
            h.send_header(k, v)
        h.end_headers()
        return None
    return HTTPStatus.OK, body, hdrs


@route("POST", "/v1/choose/modes", "rank")
def v1_choose_modes_save(h, ctx):
    """Save a mode from an agent (workspace keys only): {name, note?, base?, performance?, tradeoff?, constraints?, options?, overwrite?}."""
    if ctx.ws is None:
        raise ApiError(HTTPStatus.FORBIDDEN, "the public beta key cannot save modes; use your workspace API key", signup="/signup")
    if ctx.viewer:  # a viewer's browser session reaches this API route too: it stays read-only
        raise ApiError(HTTPStatus.FORBIDDEN, "Viewers have read-only access to this workspace")
    hdrs = rank_metered(h, ctx)
    write_limit(ctx)
    try:
        mode, _ = tenants.save_mode(ctx.ws, h.body())
    except tenants.ModeExists as e:
        raise ApiError(HTTPStatus.CONFLICT, str(e)) from None
    return HTTPStatus.CREATED, mode, hdrs


@route("GET", "/api/chooser/modes")
def api_chooser_modes(h, ctx):
    return modes_body(ctx)


@route("GET", "/v1/choose/client")
def v1_choose_client(h, ctx):
    """Manifest of the Hermes plugin: version, tarball and per-file sha256."""
    bundle = plugin_bundle()
    if bundle is None:
        raise ApiError(HTTPStatus.NOT_FOUND, PLUGIN_MISSING)
    tar, files, version = bundle
    return {"name": PLUGIN_NAME, "version": version, "min_hermes": PLUGIN_MIN_HERMES,
            "tarball": {"url": f"/downloads/{PLUGIN_NAME}.tar.gz", "sha256": hashlib.sha256(tar).hexdigest()}, "files": files}


@route("GET", "/downloads/lom-chooser.tar.gz")
def download_plugin(h, ctx):
    bundle = plugin_bundle()
    if bundle is None:
        raise ApiError(HTTPStatus.NOT_FOUND, PLUGIN_MISSING)
    h._bytes(bundle[0], "application/gzip")
    return None


# ── install codes: install the plugin from a Hermes chat without pasting an API key into it ──
INSTALL_CODE_PREFIX = "mfi_"


@route("POST", "/api/hermes/install-code", "user")
def api_hermes_install_code(h, ctx):
    """A single-use code, valid 15 minutes, that the installer (--code) trades for a new API key.

    It is what goes into a chat message (Telegram, Discord, Slack...), so the long-lived key never sits in chat history."""
    _need_ws(ctx)
    need_verified(ctx)
    need_admin(ctx)
    plans.check_limit(ctx.ws, "api_keys", len(auth.list_keys(ctx.ws["id"])))
    tid, raw = auth.create_token("install", workspace_id=ctx.ws["id"], created_by=ctx.user["id"] if ctx.user else None)
    code = INSTALL_CODE_PREFIX + raw
    db.event("hermes.install_code", ctx.ws["id"], token=tid)
    base = public_base(h)
    return HTTPStatus.CREATED, {"code": code, "expires_in": auth.TTL["install"], "expires_at": time.time() + auth.TTL["install"],
                                "command": f"curl -fsSL {base}/install/hermes | sh -s -- --code {code}"}


@route("POST", "/v1/choose/install", "code")
def v1_choose_install(h, ctx):
    """Redeem an install code (once) for a new API key, scoped read+choose, named after the Hermes profile and host."""
    _auth_limit(h)
    b = h.body()
    code = str(b.get("code") or "").strip()
    raw = code[len(INSTALL_CODE_PREFIX):] if code.startswith(INSTALL_CODE_PREFIX) else code
    t = auth.find_token("install", raw)
    if not t or not auth.claim_token(t["id"]):
        raise ApiError(HTTPStatus.BAD_REQUEST, "this install code is invalid, already used or expired: create a new one in the app")
    ws = db.one("SELECT * FROM workspaces WHERE id=?", t["workspace_id"])
    if not ws:
        raise ApiError(HTTPStatus.BAD_REQUEST, "this install code's workspace no longer exists")
    plans.check_limit(ws, "api_keys", len(auth.list_keys(ws["id"])))
    clean = lambda v: re.sub(r"[^A-Za-z0-9._-]", "", str(v or ""))[:40]
    profile, host = clean(b.get("profile")) or "default", clean(b.get("host"))
    name = f"Hermes · {profile}" + (f" · {host}" if host else "")
    k = auth.create_key(ws["id"], name, ["read", "choose"], None, t["created_by"])
    db.event("key.created", ws["id"], t["created_by"], key=k["id"], name=k["name"], scopes=k["scopes"], expires_at=None,
             via="install_code")
    return {"key": k["key"], "name": k["name"], "prefix": k["prefix"], "base_url": public_base(h)}


INSTALLER = WEB / "downloads" / "install-hermes.sh"


@route("GET", "/install/hermes")
def install_hermes(h, ctx):
    """The one-line installer (curl -fsSL <base>/install/hermes | sh -s -- --key ...), with this server's base URL filled in."""
    try:
        script = INSTALLER.read_text(encoding="utf-8")
    except OSError:
        msg = "echo 'The Hermes installer is not available on this server yet.' >&2\nexit 1\n"
        h._bytes(msg.encode(), "text/x-shellscript; charset=utf-8", HTTPStatus.NOT_FOUND)
        return None
    h._bytes(script.replace("__LOM_BASE_URL__", public_base(h)).encode(), "text/x-shellscript; charset=utf-8")
    return None


# ── the Chooser log (the app) ───────────────────────────────────────────────────────────
def _need_ws(ctx):
    if ctx.ws is None:
        raise ApiError(HTTPStatus.UNAUTHORIZED, "sign in first", signin="/login")


@route("GET", "/api/chooser/log")
def api_chooser_log(h, ctx):
    _need_ws(ctx)
    q = h.query
    try:
        out = chooserlog.list_(ctx.ws["id"], limit=q.get("limit") or 50, before=q.get("before") or None,
                               session=q.get("session") or None, decision=q.get("decision") or None)
    except ValueError:
        raise ApiError(HTTPStatus.BAD_REQUEST, "limit and before must be integers") from None
    out["stats"] = chooserlog.stats(ctx.ws["id"])
    return out


@route("GET", "/api/chooser/log/export")
def api_chooser_log_export(h, ctx):
    """Download the log (full requests and answers, optionally filtered) as one JSON file to share for analysis.

    Streamed, not built in memory: a busy workspace's log is tens of MB of full payloads, and serialising it in one
    go blew past the proxy's read timeout (nginx answered 504 while the worker chewed). The header goes out
    immediately and each entry is written and flushed as it is read.
    """
    _need_ws(ctx)
    q = h.query
    try:
        parts = chooserlog.export_stream(ctx.ws["id"], session=q.get("session") or None,
                                         decision=q.get("decision") or None,
                                         limit=q.get("limit") or chooserlog.EXPORT_MAX)
        kind, meta = next(parts)
        if kind != "meta":
            raise RuntimeError("export produced no header")
    except ValueError:
        raise ApiError(HTTPStatus.BAD_REQUEST, "limit must be an integer") from None
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    gz = "gzip" in (h.headers.get("Accept-Encoding") or "").lower()
    h.send_response(HTTPStatus.OK)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Disposition", f'attachment; filename="chooser-log-{stamp}.json"')
    h.send_header("Cache-Control", "no-store")
    if gz:
        h.send_header("Content-Encoding", "gzip")
        h.send_header("Vary", "Accept-Encoding")
    h.end_headers()   # HTTP/1.0: no Content-Length, the close after the last byte ends the body
    sink = _ExportSink(h.wfile, gz)
    try:
        sink.write(b'{\n "export": ')
        sink.write(json.dumps(meta, indent=1, default=str).encode())
        sink.write(b',\n "entries": [\n')
        n = 0
        for kind, entry in parts:
            if n:
                sink.write(b",\n")
            sink.write(b" " + json.dumps(entry, default=str, separators=(",", ":")).encode())
            n += 1
            sink.flush()
        sink.write(b'\n ]\n}\n')
        sink.close()
    except (BrokenPipeError, ConnectionResetError):
        return None   # download cancelled: nothing to report
    return None


@route("GET", "/api/chooser/log/<log_id>")
def api_chooser_log_entry(h, ctx, log_id):
    _need_ws(ctx)
    if not log_id.isdigit():
        raise ApiError(HTTPStatus.NOT_FOUND, "no such log entry")
    row = chooserlog.get(ctx.ws["id"], log_id)
    if row is None:
        raise ApiError(HTTPStatus.NOT_FOUND, "no such log entry")
    return row


def _report_args(h):
    q = h.query
    try:
        days = chooserreport.clamp_days(q.get("days"))
    except ValueError as e:
        raise ApiError(HTTPStatus.BAD_REQUEST, str(e), field="days") from None
    return {"days": days, "agent": q.get("agent") or None, "session": q.get("session") or None, "mode": q.get("mode") or None}


def _chooser_report(h, ctx):
    return chooserreport.build(ctx.ws["id"], snapshot=tenants.snapshot_for(ctx.ws), **_report_args(h))


@route("GET", "/api/chooser/report")
def api_chooser_report(h, ctx):
    """The Chooser performance report: savings against the agents' default models, upgrades and what they cost,
    benchmark performance against the baseline. ?days=1..30&mode=&agent=&session="""
    _need_ws(ctx)
    return _chooser_report(h, ctx)


@route("GET", "/api/chooser/report.csv")
def api_chooser_report_csv(h, ctx):
    """The report's decisions, one row each, for a spreadsheet."""
    _need_ws(ctx)
    plans.require(ctx.ws, "csv_export")
    import csv, io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(chooserreport.CSV_COLUMNS)
    for row in chooserreport.csv_rows(ctx.ws["id"], snapshot=tenants.snapshot_for(ctx.ws), **_report_args(h)):
        w.writerow(row)
    body = buf.getvalue().encode()
    h.send_response(HTTPStatus.OK)
    h.send_header("Content-Type", "text/csv; charset=utf-8")
    h.send_header("Content-Disposition", f'attachment; filename="chooser-report-{time.strftime("%Y%m%d", time.gmtime())}.csv"')
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    h.wfile.write(body)


@route("GET", "/v1/choose/report", "rank")
def v1_choose_report(h, ctx):
    """The Chooser performance report for the key's workspace (same body as the app's)."""
    if ctx.ws is None:
        raise ApiError(HTTPStatus.FORBIDDEN, "the public beta key has no Chooser log; use your workspace API key", signup="/signup")
    hdrs = rank_metered(h, ctx)
    return HTTPStatus.OK, _chooser_report(h, ctx), hdrs


@route("DELETE", "/api/chooser/log", "user")
def api_chooser_log_clear(h, ctx):
    need_admin(ctx)
    chooserlog.clear(ctx.ws["id"])
    db.event("chooser_log.clear", ctx.ws["id"], ctx.user["id"])
    return {"ok": True}


@route("GET", "/v1/rank/options", "rank")
def v1_rank_options(h, ctx):
    snap = tenants.snapshot_for(ctx.ws)
    if not snap:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "market data is still loading")
    return ranker.options(snap)


# ── entry point ─────────────────────────────────────────────────────────────────────────
def local_hosts(host, port):
    hosts = {"localhost", "127.0.0.1", "[::1]", host}
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        hosts.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return {f"{h}:{port}" for h in hosts}


def main():
    cfg = load_config()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=cfg["server"]["host"])
    ap.add_argument("--port", type=int, default=cfg["server"]["port"])
    ap.add_argument("--open", action="store_true", help="open the page in a browser")
    ap.add_argument("--no-schedule", action="store_true", help="do not refresh data in the background")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    s = settings.get()
    DATA_DIR.mkdir(exist_ok=True)
    db.conn()  # create / migrate the database before taking traffic
    if not s.cloud:
        tenants.selfhost_workspace()
    build.ON_SNAPSHOT.append(tenants.on_snapshot)

    hosts = set(s.allowed_hosts)
    if not s.cloud or not s.base_url:  # local development of either mode
        hosts |= local_hosts(args.host, args.port)
    Handler.allowed_hosts = {h.lower() for h in hosts}
    if not args.no_schedule:
        Handler.scheduler = Scheduler()
        Handler.scheduler.start()
    elif tenants.snapshot():
        threading.Thread(target=tenants.on_snapshot, args=(tenants.snapshot(),), daemon=True).start()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    shown = "localhost" if args.host in ("0.0.0.0", "127.0.0.1") else args.host
    url = f"http://{shown}:{args.port}/"
    log.info("LOM (%s mode%s) on %s", s.mode, ", dev billing" if s.dev_billing else "", url)
    if not LATEST.exists() and Handler.scheduler:
        log.info("First run: collecting market data (about 20 seconds); the page fills in when it is ready.")
    if args.open:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log.info("bye")


if __name__ == "__main__":
    main()

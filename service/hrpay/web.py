"""The two web faces of the payment service.

Public (for buyers, through the tunnel): orders, units for sale, visit counting and a health check, nothing else.
Admin (home network and Tor only): the owner's screen, behind a password.
"""
from __future__ import annotations

import calendar
import collections
import html
import ipaddress
import json
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .core import (DEFAULTS, EMAIL_RE, MAX_PHOTO_BYTES, MAX_PHOTOS, MODELS, Shop, ShopError, check_password, fmt_xbt,
                   load_password_hash, now)
from .visits import PERIODS, biggest_drop, page_name

MAX_BODY = 8 * 1024


class Limiter:
    """At most `count` hits per `seconds` for each key. Kept in memory only, never written to disk."""

    def __init__(self, count: int, seconds: int):
        self.count, self.seconds = count, seconds
        self.hits: dict[str, collections.deque] = {}
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        t = time.monotonic()
        with self.lock:
            if len(self.hits) > 5000:
                self.hits = {k: d for k, d in self.hits.items() if d and t - d[-1] < self.seconds}
            d = self.hits.setdefault(key, collections.deque())
            while d and t - d[0] > self.seconds:
                d.popleft()
            if len(d) >= self.count:
                return False
            d.append(t)
            return True


class Quiet(BaseHTTPRequestHandler):
    """Shared plumbing: no software name or version in any answer, no request log with addresses."""

    server_version = "shop"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    shop: Shop

    def log_message(self, *args):  # no access log: visitor addresses are never written anywhere
        pass

    def version_string(self):
        return "shop"

    def client_ip(self) -> str:
        peer = self.client_address[0]
        try:
            private = ipaddress.ip_address(peer).is_private or ipaddress.ip_address(peer).is_loopback
        except ValueError:
            private = False
        fwd = self.headers.get("X-Forwarded-For", "")
        if private and fwd:
            return fwd.split(",")[-1].strip()[:64] or peer
        return peer

    def send_body(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if "Cache-Control" not in (extra or {}):
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        try:
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # the browser went away before the answer was sent

    def send_photo(self, name: str, cache: str):
        path = self.shop.photo_path(name)
        if not path:
            return self.send_body(404, b"", "text/plain")
        with open(path, "rb") as f:
            self.send_body(200, f.read(), "image/jpeg", {"Cache-Control": cache})

    def read_body(self, limit: int = MAX_BODY) -> bytes:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > limit:
            raise ShopError("too_large", "The request is too large.", 413)
        return self.rfile.read(n) if n else b""


# ---------------------------------------------------------------------------------------------- public

class PublicHandler(Quiet):
    read_limit = Limiter(600, 60)
    photo_limit = Limiter(3000, 60)
    create_limit = Limiter(5, 600)
    shared_create_limit = Limiter(30, 600)
    visit_limit = Limiter(1500, 60)

    def may_order(self) -> bool:
        """Five tries in ten minutes for each buyer. When the tunnel hides buyers' addresses they all arrive with one
        private address, so they share a larger allowance and one buyer cannot use up everyone's."""
        ip = self.client_ip()
        try:
            hidden = not ipaddress.ip_address(ip).is_global
        except ValueError:
            hidden = True
        return self.shared_create_limit.allow("everyone") if hidden else self.create_limit.allow(ip)

    def cors(self) -> dict:
        return {"Access-Control-Allow-Origin": self.shop.get("allowed_origin"), "Vary": "Origin"}

    def json(self, status: int, obj: dict):
        self.send_body(status, json.dumps(obj).encode(), "application/json", self.cors())

    def fail(self, e: ShopError):
        self.json(e.status, {"error": e.code, "message": e.message})

    def origin_ok(self) -> bool:
        """A browser on another website is refused. Requests with no Origin (a plain link, a health check) pass."""
        origin = self.headers.get("Origin")
        return origin is None or origin == self.shop.get("allowed_origin")

    def do_OPTIONS(self):
        if not self.origin_ok():
            return self.send_body(403, b"", "text/plain")
        self.send_body(204, b"", "text/plain", {**self.cors(), "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                                                "Access-Control-Allow-Headers": "Content-Type", "Access-Control-Max-Age": "600"})

    def do_GET(self):
        try:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/v1/health":
                return self.send_body(200, b'{"ok":true}', "application/json")
            if path.startswith("/v1/photos/"):
                if not self.photo_limit.allow(self.client_ip()):
                    return self.send_body(429, b"", "text/plain")
                return self.send_photo(path[len("/v1/photos/"):], "public, max-age=86400")
            if not self.origin_ok():
                raise ShopError("forbidden", "Not allowed.", 403)
            if not self.read_limit.allow(self.client_ip()):
                raise ShopError("slow_down", "Too many requests. Try again in a minute.", 429)
            if path == "/v1/status":
                return self.json(200, self.shop.status())
            if path.startswith("/v1/orders/"):
                o = self.shop.order_by_token(path[len("/v1/orders/"):])
                if not o:
                    raise ShopError("not_found", "No such order.", 404)
                return self.json(200, self.shop.public_view(o))
            raise ShopError("not_found", "Not found.", 404)
        except ShopError as e:
            self.fail(e)
        except Exception:
            self.fail(ShopError("error", "Something went wrong.", 500))

    do_HEAD = do_GET

    def do_POST(self):
        try:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/v1/visit":
                return self.count_visit()
            if path != "/v1/orders":
                raise ShopError("not_found", "Not found.", 404)
            # A real checkout page always sends its Origin with a JSON post, so here it is required.
            if self.headers.get("Origin") != self.shop.get("allowed_origin"):
                raise ShopError("forbidden", "Not allowed.", 403)
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                raise ShopError("bad_request", "The order could not be read.", 415)
            if not self.may_order():
                raise ShopError("slow_down", "Too many orders from this connection. Try again later.", 429)
            try:
                data = json.loads(self.read_body() or b"{}")
            except ValueError:
                raise ShopError("bad_request", "The order could not be read.") from None
            self.json(201, self.shop.create_order(data))
        except ShopError as e:
            self.fail(e)
        except Exception:
            self.fail(ShopError("error", "Something went wrong.", 500))

    def count_visit(self):
        """One page view or click from the storefront. The answer is always empty and never says what was counted."""
        body = self.read_body(1024)
        if self.headers.get("Origin") != self.shop.get("allowed_origin"):
            raise ShopError("forbidden", "Not allowed.", 403)
        if not self.visit_limit.allow("everyone"):
            raise ShopError("slow_down", "Too many requests.", 429)
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            raise ShopError("bad_request", "That could not be read.") from None
        self.shop.visits.record(data, self.headers.get("User-Agent", ""))
        self.send_body(204, b"", "text/plain", self.cors())


# ----------------------------------------------------------------------------------------------- admin

CSS = """
body{font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,Arial,sans-serif;margin:0;background:#f6f5f3;color:#1c1b1a}
header{background:#1c1b1a;color:#fff;padding:.75rem 1.25rem;display:flex;gap:1.5rem;align-items:center;flex-wrap:wrap}
header a{color:#fff;text-decoration:none;font-weight:600}header b{margin-right:auto}
main{max-width:70rem;margin:0 auto;padding:1.25rem}
h1{font-size:1.5rem;margin:1rem 0 .5rem}h2{font-size:1.15rem;margin:1.5rem 0 .5rem}
table{border-collapse:collapse;width:100%;background:#fff}th,td{text-align:left;padding:.45rem .6rem;border-bottom:1px solid #d9d6d1;vertical-align:top}
th{font-size:.85rem;color:#55524e}
.card{background:#fff;border:1px solid #d9d6d1;border-radius:8px;padding:1rem;margin:.75rem 0}
.bad{background:#fbeeee;border-left:5px solid #9b091c;padding:.6rem .9rem;margin:.75rem 0}
.ok{background:#ecf4ee;border-left:5px solid #3f7a52;padding:.6rem .9rem;margin:.75rem 0}
input,select,textarea{font:inherit;padding:.4rem .5rem;border:1px solid #b3afa9;border-radius:5px;max-width:100%}
input[type=text],input[type=password],input[type=email],textarea{width:26rem}
button{font:inherit;font-weight:700;background:#9b091c;color:#fff;border:0;border-radius:6px;padding:.5rem .9rem;cursor:pointer}
button.quiet{background:#fff;color:#9b091c;border:2px solid #9b091c}
label{display:block;margin:.6rem 0 .2rem;font-weight:600}.fine{color:#55524e;font-size:.9rem}
code{background:#efedea;padding:.05em .3em;border-radius:4px;word-break:break-all}
.pill{display:inline-block;padding:.05rem .55rem;border-radius:999px;font-size:.85rem;font-weight:700;background:#efedea}
.pill.attention{background:#fbeeee;color:#9b091c}.pill.paid{background:#ecf4ee;color:#2c5e3d}
form.inline{display:inline}
.photos{display:grid;grid-template-columns:repeat(auto-fill,minmax(11rem,1fr));gap:1rem;margin:.75rem 0}
.ph img{display:block;width:100%;aspect-ratio:4/3;object-fit:cover;border:1px solid #d9d6d1;border-radius:6px;margin-bottom:.4rem}
.ph button{font-size:.85rem;padding:.25rem .55rem}button:disabled{opacity:.55;cursor:default}
"""

CHART_CSS = """
main{--series:#257de0;--ink:#1c1b1a;--ink-2:#55524e;--grid:#e4e1dc;--track:#e7f0fb}
.wide{overflow-x:auto}.wide td a,.nw{white-space:nowrap}.num{text-align:right;font-variant-numeric:tabular-nums}
.periods{display:flex;flex-wrap:wrap;gap:.4rem;margin:.75rem 0 1rem}
.periods a{padding:.3rem .8rem;border:1px solid #b3afa9;border-radius:999px;background:#fff;color:var(--ink);text-decoration:none;font-weight:600}
.periods a[aria-current]{background:#1c1b1a;border-color:#1c1b1a;color:#fff}
.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:.75rem;margin:.75rem 0}
.tile{background:#fff;border:1px solid #d9d6d1;border-radius:8px;padding:.75rem 1rem}
.tile p{margin:0;color:var(--ink-2);font-size:.95rem}.tile b{display:block;font-size:1.9rem;line-height:1.2;font-weight:650}
.chart{position:relative;padding:.75rem 0 0 2.4rem}
.plot{position:relative;height:180px;border-bottom:1px solid #b3afa9}
.grid{position:absolute;left:0;right:0;border-top:1px solid var(--grid)}
.grid span{position:absolute;right:100%;top:-.7em;margin-right:.5rem;font-size:.8rem;color:var(--ink-2);font-variant-numeric:tabular-nums}
.cols{position:absolute;inset:0;display:flex}
.col{flex:1;display:flex;align-items:flex-end;justify-content:center;padding:0 1px;min-width:0;outline:0}
.col i{display:block;width:100%;max-width:24px;background:var(--series);border-radius:4px 4px 0 0;min-height:2px}
.col.none i{display:none}.col:hover,.col:focus-visible{background:rgba(28,27,26,.06)}.col:hover i,.col:focus-visible i{filter:brightness(1.12)}
.xs{display:flex;height:1.5rem}.xs span{flex:1;min-width:0;position:relative}
.xs b{position:absolute;left:50%;transform:translateX(-50%);top:.25rem;white-space:nowrap;font-weight:400;font-size:.8rem;color:var(--ink-2)}
#tip{position:absolute;z-index:2;pointer-events:none;background:#1c1b1a;color:#fff;border-radius:6px;padding:.4rem .6rem;font-size:.85rem;line-height:1.35;white-space:nowrap}
#tip b{display:block;font-size:1rem}
.funnel{list-style:none;margin:.5rem 0 0;padding:0}
.funnel li{display:grid;grid-template-columns:18rem 1fr;gap:0 1rem;align-items:center;padding:.15rem 0}
.funnel .bar{display:flex;align-items:center;gap:.6rem}
.funnel .bar i{display:block;height:22px;background:var(--series);border-radius:0 4px 4px 0;min-width:2px;flex:none}
.funnel .bar b{font-variant-numeric:tabular-nums}
.funnel .lost{grid-column:2;color:var(--ink-2);font-size:.9rem;padding:.1rem 0 .35rem}
details summary{cursor:pointer;color:var(--ink-2);margin-top:.6rem}
@media (max-width:640px){.wide table{font-size:.88rem}.wide th,.wide td{padding:.4rem .35rem}.wide th{font-size:.8rem}.tiles{grid-template-columns:repeat(2,1fr)}.funnel li{grid-template-columns:1fr}.funnel .lost{grid-column:1}.funnel .bar{margin-top:.15rem}}
"""

ANALYTICS_JS = """// Tells the page which time zone this browser is in, and shows the numbers behind each column of the chart.
(function () {
  var want = String(-new Date().getTimezoneOffset());
  var have = (document.cookie.match(/(?:^|; )hrtz=(-?\\d+)/) || [])[1];
  if (have !== want) {
    document.cookie = 'hrtz=' + want + '; Path=/; Max-Age=31536000; SameSite=Strict';
    if (document.cookie.indexOf('hrtz=' + want) >= 0) return location.reload();
  }
  var chart = document.querySelector('.chart');
  if (!chart) return;
  var tip = document.getElementById('tip');
  function show(col) {
    if (!col) { tip.hidden = true; return; }
    tip.textContent = '';
    var b = document.createElement('b');
    b.textContent = col.dataset.visits + (col.dataset.visits === '1' ? ' visit' : ' visits');
    tip.appendChild(b);
    tip.appendChild(document.createTextNode(col.dataset.views + (col.dataset.views === '1' ? ' page view' : ' page views')));
    tip.appendChild(document.createElement('br'));
    tip.appendChild(document.createTextNode(col.dataset.name));
    tip.hidden = false;
    var box = chart.getBoundingClientRect(), c = col.getBoundingClientRect();
    var left = c.left - box.left + c.width / 2 - tip.offsetWidth / 2;
    tip.style.left = Math.max(0, Math.min(left, box.width - tip.offsetWidth)) + 'px';
    tip.style.top = '0px';
  }
  var near = function (e) { return e.target.closest && e.target.closest('.col'); };
  chart.addEventListener('pointermove', function (e) { show(near(e)); });
  chart.addEventListener('pointerdown', function (e) { show(near(e)); });
  chart.addEventListener('pointerleave', function (e) { if (e.pointerType === 'mouse') show(null); });
  chart.addEventListener('focusin', function (e) { show(near(e)); });
  chart.addEventListener('focusout', function () { show(null); });
})();
"""

ADMIN_JS = """// Shrinks each chosen photo in the browser, then uploads it. Redrawing the photo also drops its hidden camera data.
(function () {
  var input = document.getElementById('photo-input');
  if (!input) return;
  var status = document.getElementById('photo-status');

  function shrink(file) {
    return new Promise(function (resolve, reject) {
      var url = URL.createObjectURL(file);
      var img = new Image();
      img.onload = function () {
        var k = Math.min(1, 1600 / Math.max(img.naturalWidth, img.naturalHeight));
        var c = document.createElement('canvas');
        c.width = Math.round(img.naturalWidth * k);
        c.height = Math.round(img.naturalHeight * k);
        c.getContext('2d').drawImage(img, 0, 0, c.width, c.height);
        URL.revokeObjectURL(url);
        c.toBlob(function (b) { b ? resolve(b) : reject(new Error('This photo could not be read.')); }, 'image/jpeg', 0.85);
      };
      img.onerror = function () {
        URL.revokeObjectURL(url);
        reject(new Error('This photo could not be read. Use a JPEG or PNG.'));
      };
      img.src = url;
    });
  }

  input.addEventListener('change', async function () {
    var files = Array.prototype.slice.call(input.files || []);
    for (var i = 0; i < files.length; i++) {
      try {
        status.textContent = 'Preparing photo ' + (i + 1) + ' of ' + files.length;
        var blob = await shrink(files[i]);
        status.textContent = 'Uploading photo ' + (i + 1) + ' of ' + files.length;
        var r = await fetch(input.dataset.url, { method: 'POST', credentials: 'same-origin',
          headers: { 'Content-Type': 'image/jpeg', 'X-CSRF': input.dataset.csrf }, body: blob });
        var j = await r.json();
        if (!r.ok) throw new Error(j.message || 'The upload failed.');
      } catch (err) {
        status.textContent = 'Not done: ' + err.message;
        return;
      }
    }
    location.reload();
  });
})();
"""

STATE_LABEL = {"waiting": "Waiting for payment", "seen": "Payment seen", "paid": "Paid", "shipped": "Shipped",
               "expired": "Expired", "attention": "Needs attention", "cancelled": "Cancelled", "refunded": "Refunded"}


def e(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def when(t) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(t)) if t else ""


class AdminHandler(Quiet):
    sessions: dict[str, dict] = {}
    login_limit = Limiter(8, 600)
    data_dir = ""

    # ---- plumbing

    def session(self):
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "hrsession":
                s = self.sessions.get(v)
                # A new password signs every open session out.
                if s and s["until"] > now() and s["hash"] == load_password_hash(self.data_dir):
                    return s
        return None

    def page(self, title: str, body: str, status: int = 200, nav: bool = True, css: str = ""):
        head = ("<header><b>Hashrate Reserve admin</b><a href='/'>Orders</a><a href='/units'>Units</a><a href='/analytics'>Analytics</a><a href='/settings'>Settings</a>"
                "<a href='/test'>Test order</a><a href='/logout'>Sign out</a></header>") if nav else ""
        doc = (f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'>"
               f"<meta name='robots' content='noindex'><title>{e(title)}</title><style>{CSS}{css}</style></head><body>{head}<main>{body}</main></body></html>")
        self.send_body(status, doc.encode(), "text/html; charset=utf-8",
                       {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; img-src 'self' blob:; connect-src 'self'; form-action 'self'; frame-ancestors 'none'",
                        "X-Frame-Options": "DENY"})

    def redirect(self, to: str, cookie: str | None = None):
        self.send_response(303)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def form(self) -> dict:
        raw = self.read_body().decode("utf-8", "replace")
        return {k: v[-1] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}

    def is_loopback(self) -> bool:
        try:
            return ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            return False

    # ---- routes

    def do_GET(self):
        try:
            url = urllib.parse.urlsplit(self.path)
            path, q = url.path, urllib.parse.parse_qs(url.query)
            if path == "/api/health":
                return self.send_body(200, b'{"ok":true}', "application/json")
            if path == "/api/summary":  # for the StartOS health checks, from inside this container only
                if not self.is_loopback():
                    return self.send_body(404, b"", "text/plain")
                return self.send_body(200, json.dumps(self.shop.summary()).encode(), "application/json")
            if path == "/api/notices":  # alerts for the StartOS notifications panel, same rule
                if not self.is_loopback():
                    return self.send_body(404, b"", "text/plain")
                return self.send_body(200, json.dumps(self.shop.notices()).encode(), "application/json")
            if path == "/login":
                return self.login_page()
            s = self.session()
            if not s:
                return self.redirect("/login")
            if path == "/logout":
                self.sessions.pop(s["id"], None)
                return self.redirect("/login", "hrsession=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
            if path == "/":
                return self.orders_page(s, q.get("msg", [""])[0])
            if path == "/settings":
                return self.settings_page(s, q.get("msg", [""])[0])
            if path == "/test":
                return self.test_page(s, q.get("msg", [""])[0])
            if path == "/units":
                return self.units_page(s, q.get("msg", [""])[0])
            if path.startswith("/unit/"):
                return self.unit_page(s, path[len("/unit/"):], q.get("msg", [""])[0])
            if path.startswith("/photo/"):
                return self.send_photo(path[len("/photo/"):], "private, max-age=3600")
            if path == "/analytics":
                return self.analytics_page(q.get("period", ["7"])[0])
            if path == "/static/analytics.js":
                return self.send_body(200, ANALYTICS_JS.encode(), "text/javascript; charset=utf-8")
            if path == "/static/admin.js":
                return self.send_body(200, ADMIN_JS.encode(), "text/javascript; charset=utf-8")
            if path.startswith("/order/"):
                return self.order_page(s, path[len("/order/"):], q.get("msg", [""])[0])
            self.page("Not found", "<h1>Not found</h1>", 404)
        except Exception:
            self.page("Error", "<h1>Something went wrong</h1>", 500, nav=False)

    def do_POST(self):
        try:
            path = urllib.parse.urlsplit(self.path).path
            if path.startswith("/unit/") and path.endswith("/photo"):
                return self.upload_photo(path)
            if path.startswith("/api/notices/"):
                if not self.is_loopback() or not path[len("/api/notices/"):].isdigit():
                    self.close_connection = True
                    return self.send_body(404, b"", "text/plain")
                self.shop.notice_posted(int(path[len("/api/notices/"):]))
                return self.send_body(200, b'{"ok":true}', "application/json")
            f = self.form()
            if path == "/login":
                return self.login(f)
            s = self.session()
            if not s:
                return self.redirect("/login")
            if not secrets.compare_digest(f.get("csrf", ""), s["csrf"]):
                return self.page("Not allowed", "<h1>That form has expired. Go back and reload the page.</h1>", 403)
            back, msg = "/", "Saved."
            try:
                if path == "/units/add":
                    uid = self.shop.add_unit(f.get("model", ""), f.get("price_usd", ""))
                    back, msg = f"/unit/{uid}", "Unit added as a draft. Fill in its details, add photos, then set it to For sale."
                elif path.startswith("/unit/"):
                    uid_s, _, action = path[len("/unit/"):].partition("/")
                    uid = int(uid_s)
                    back = f"/unit/{uid}"
                    if action == "save":
                        self.shop.update_unit(uid, {k: f.get(k, "") for k in ("price_usd", "status", "hashrate", "hw_errors", "noise", "cosmetic", "extra")}
                                              | {"cleaned": "1" if f.get("cleaned") else "0"})
                    elif action == "delete":
                        self.shop.delete_unit(uid)
                        back, msg = "/units", "Unit deleted."
                    elif action in ("photo-delete", "photo-first"):
                        self.shop.change_photos(uid, f.get("name", ""), "first" if action == "photo-first" else "delete")
                    else:
                        return self.page("Not found", "<h1>Not found</h1>", 404)
                elif path == "/pause":
                    self.shop.set("paused", f.get("paused") == "1")
                elif path == "/settings":
                    back = "/settings"
                    msg = self.save_settings(f)
                elif path == "/offer":
                    back = "/settings"
                    off = self.clock_offset()
                    try:
                        starts, ends = (calendar.timegm(time.strptime(f.get(k, ""), "%Y-%m-%dT%H:%M")) - off for k in ("starts", "ends"))
                    except ValueError:
                        raise ShopError("bad", "Enter a start and an end for the offer.") from None
                    self.shop.set_offer(bool(f.get("on")), f.get("source", ""), f.get("percent"), starts, ends)
                    msg = "Offer saved. " + self.offer_words()
                elif path == "/test-alert":
                    back = "/settings"
                    self.shop.test_alert()
                    problem = self.shop.alert_problem()
                    msg = ("Test alert sent to StartOS only. " + problem if problem else
                           f"Test alert on its way to {', '.join(self.shop.alert_addresses())}, and to Notifications in StartOS within a minute.")
                elif path == "/test-email":
                    back = "/settings"
                    to = f.get("to", "").strip()
                    if not self.shop.mail_ready():
                        raise ShopError("no_mail", "No email method is set up yet. Save one first.")
                    if "@" not in to or len(to) > 254:
                        raise ShopError("bad", "Enter the address to send the test to.")
                    try:
                        self.shop.mailer(to, f"Test email from {self.shop.get('shop_name')}",
                                         "This is a test of your shop's order emails. If you can read it, they work.\n")
                        msg = f"Test email sent to {to}. Check the inbox and the spam folder."
                    except Exception as err:
                        hint = " The mail ports look blocked from your server. Use the Google Apps Script method instead." if isinstance(err, (TimeoutError, OSError)) and not self.shop.get("mail_hook").get("url") else ""
                        msg = f"Not done: the email could not be sent ({type(err).__name__}: {str(err)[:160]}).{hint}"
                elif path == "/check-outbound":
                    back = "/settings"
                    msg = "The outside world sees this service as " + self.outbound_address() + ". It should be your StartTunnel address, not your home address."
                elif path == "/test":
                    o = self.shop.create_order({"units": [u for u in (f.get("unit", ""), f.get("unit2", "")) if u], "email": f.get("email", "")} | {
                        "name": "Test order", "line1": "Test", "city": "Test", "postal": "00000",
                        "country": (self.shop.get("countries") or ["US"])[0]}, test=True, try_offer=bool(f.get("offer")))
                    oid = self.shop.order_by_token(o["token"])["id"]
                    back, msg = f"/order/{oid}", "Test order created. It does not hold the unit or mark it sold."
                elif path.startswith("/order/"):
                    oid_s, _, action = path[len("/order/"):].partition("/")
                    oid = int(oid_s)
                    back = f"/order/{oid}"
                    if action == "ship":
                        self.shop.mark_shipped(oid, f.get("tracking", ""))
                        msg = "Marked shipped. The buyer has been emailed."
                    elif action == "cancel":
                        self.shop.cancel(oid)
                        msg = "Order cancelled."
                    elif action == "refunded":
                        self.shop.mark_refunded(oid, f.get("note", ""))
                        msg = "Marked refunded."
                    elif action == "note":
                        self.shop.set_note(oid, f.get("note", ""))
                    elif action == "resend":
                        o = self.shop.order_by_id(oid)
                        kind = {"waiting": "created", "seen": "created", "paid": "paid", "shipped": "shipped"}.get(o["state"] if o else "")
                        if kind:
                            self.shop.send_order_email(o, kind)
                            msg = "Email sent again."
                        else:
                            msg = "There is no email for an order in this state."
                    else:
                        return self.page("Not found", "<h1>Not found</h1>", 404)
                else:
                    return self.page("Not found", "<h1>Not found</h1>", 404)
            except ShopError as err:
                msg = "Not done: " + err.message
            except ValueError:
                msg = "Not done: a number was expected."
            self.redirect(back + "?msg=" + urllib.parse.quote(msg))
        except ShopError as err:
            self.page("Error", f"<h1>{e(err.message)}</h1>", err.status, nav=False)
        except Exception:
            self.page("Error", "<h1>Something went wrong</h1>", 500, nav=False)

    # ---- sign in

    def login_page(self, error: str = ""):
        if not load_password_hash(self.data_dir):
            return self.page("Set a password", "<h1>No password yet</h1><p>In StartOS, open this service's Actions and run "
                             "<b>Set Password</b>. Then come back to this page.</p>", nav=False)
        err = f"<p class='bad'>{e(error)}</p>" if error else ""
        self.page("Sign in", f"<h1>Sign in</h1>{err}<form method='post' action='/login'><label for='p'>Password</label>"
                  "<input id='p' type='password' name='password' autofocus autocomplete='current-password'> <button>Sign in</button></form>", nav=False)

    def login(self, f: dict):
        if not self.login_limit.allow(self.client_ip()):
            return self.login_page("Too many tries. Wait ten minutes.")
        stored = load_password_hash(self.data_dir)
        if not stored or not check_password(f.get("password", ""), stored):
            return self.login_page("Wrong password.")
        sid = secrets.token_urlsafe(32)
        self.sessions[sid] = {"id": sid, "csrf": secrets.token_urlsafe(24), "until": now() + 12 * 3600, "hash": stored}
        self.redirect("/", f"hrsession={sid}; Path=/; Max-Age=43200; HttpOnly; SameSite=Strict")

    # ---- pages

    def banner(self, msg: str) -> str:
        return f"<p class='{'bad' if msg.startswith('Not done') else 'ok'}'>{e(msg)}</p>" if msg else ""

    def orders_page(self, s, msg):
        shop, c = self.shop, f"<input type='hidden' name='csrf' value='{s['csrf']}'>"
        sm = shop.summary()
        words = {"": "Open for orders", "paused": "Paused by you", "not_set_up": "Not set up: add the shop wallet key in Settings",
                 "node_unavailable": "Closed: the node is not answering", "price_unavailable": "Closed: the XBT price is unavailable"}
        state = words.get(sm["reason"], sm["reason"])
        out = [self.banner(msg), f"<h1>Orders</h1><p class='{'ok' if not sm['reason'] else 'bad'}'><b>{e(state)}</b>"]
        if sm["mail_retrying"] or sm["mail_failed"]:
            out.append(f"<br>Email: {sm['mail_retrying']} waiting to be tried again, {sm['mail_failed']} given up. Open the order to see which.")
        if sm["alert_problem"]:
            out.append(f"<br><b>{e(sm['alert_problem'])}</b> <a href='/settings#alerts'>Fix this in Settings</a>")
        if sm["node_error"]:
            out.append(f"<br>Node: {e(sm['node_error'])}")
        try:
            out.append(f"<br>XBT price in use: {shop.price.usd():,.2f} USD")
        except ShopError:
            pass
        out.append("</p>")
        paused = shop.get("paused")
        out.append(f"<form method='post' action='/pause' class='inline'>{c}<input type='hidden' name='paused' value='{'0' if paused else '1'}'>"
                   f"<button class='quiet'>{'Resume taking orders' if paused else 'Pause new orders'}</button></form>")
        n_sale = sm["for_sale"]
        out.append(f"<p>{n_sale} unit{'' if n_sale == 1 else 's'} for sale. <a href='/units'>Manage units</a></p>")
        rows = shop.db.execute(
            "SELECT * FROM orders ORDER BY CASE state WHEN 'attention' THEN 0 WHEN 'paid' THEN 1 WHEN 'seen' THEN 2 WHEN 'waiting' THEN 3 ELSE 4 END, "
            "id DESC LIMIT 300").fetchall()
        out.append("<h2>All orders</h2><table><tr><th>Order</th><th>State</th><th>Item</th><th>XBT</th><th>Created</th><th>Ship to</th></tr>")
        for o in rows:
            label = STATE_LABEL.get(o["state"], o["state"]) + (f" ({o['reason']})" if o["reason"] else "") + (" [test]" if o["test"] else "")
            out.append(f"<tr><td><a href='/order/{o['id']}'>#{o['id']}</a></td><td><span class='pill {e(o['state'])}'>{e(label)}</span></td>"
                       f"<td>{e(shop.item_text(o))}{' (' + str(o['discount_pct']) + '% off)' if o['discount_pct'] else ''}</td><td>{fmt_xbt(o['amount_sats'])}</td>"
                       f"<td>{when(o['created'])}</td><td>{e(o['name'])}{', ' + e(o['city']) if o['city'] else ''}</td></tr>")
        if not rows:
            out.append("<tr><td colspan='6'>No orders yet.</td></tr>")
        out.append("</table>")
        self.page("Orders", "".join(out))

    def order_page(self, s, oid_s, msg):
        try:
            o = self.shop.order_by_id(int(oid_s))
        except ValueError:
            o = None
        if not o:
            return self.page("Not found", "<h1>No such order</h1>", 404)
        c = f"<input type='hidden' name='csrf' value='{s['csrf']}'>"
        label = STATE_LABEL.get(o["state"], o["state"]) + (f" ({o['reason']})" if o["reason"] else "")
        addr = "<br>".join(e(x) for x in (o["name"], o["line1"], o["line2"], " ".join(filter(None, [o["city"], o["region"], o["postal"]])), o["country"]) if x)
        if o["purged"]:
            addr = "<i>Personal details deleted.</i>"
        units = self.shop.order_units(o)
        items = "".join(
            f"<tr><th>{'Item' if len(units) == 1 else 'Item ' + str(i + 1)}</th><td>{e(MODELS.get(u['model'], u['model']))}, unit {e(u['unit_code'])} <a href='/unit/{u['unit_id']}'>Open unit</a>"
            + (f"<br><span class='fine'>{fmt_xbt(u['sats'])} XBT of the amount due</span>" if len(units) > 1 else "") + "</td></tr>"
            for i, u in enumerate(units)) or f"<tr><th>Item</th><td>{e(self.shop.item_text(o))}</td></tr>"
        if o["discount_pct"]:
            items += (f"<tr><th>Discount</th><td>{o['discount_pct']}% off for the {e(o['offer'])} offer. "
                      f"Without it: {fmt_xbt(sum(u['full_sats'] for u in units))} XBT</td></tr>")
        out = [self.banner(msg), f"<h1>Order #{o['id']}{' [test]' if o['test'] else ''}</h1>",
               f"<p><span class='pill {e(o['state'])}'>{e(label)}</span></p><table>",
               items,
               f"<tr><th>Amount due</th><td>{fmt_xbt(o['amount_sats'])} XBT</td></tr>",
               f"<tr><th>Received</th><td>{fmt_xbt(o['seen_sats'])} XBT seen, {fmt_xbt(o['conf_sats'])} XBT confirmed, {o['confirmations']} confirmations</td></tr>",
               f"<tr><th>Pay to</th><td><code>{e(o['address'])}</code></td></tr>",
               f"<tr><th>Transactions</th><td>{'<br>'.join('<code>' + e(t) + '</code>' for t in o['txids'].split(',') if t) or 'None yet'}</td></tr>",
               f"<tr><th>Rate locked</th><td>{o['rate_usd']:,.2f} USD per XBT, for {o['peg_usd']:,.2f} USD</td></tr>",
               f"<tr><th>Created</th><td>{when(o['created'])}</td></tr><tr><th>Price lock ends</th><td>{when(o['expires'])}</td></tr>",
               f"<tr><th>Paid</th><td>{when(o['paid_at'])}</td></tr><tr><th>Shipped</th><td>{when(o['shipped_at'])} {e(o['tracking'])}</td></tr>",
               f"<tr><th>Ship to</th><td>{addr}</td></tr><tr><th>Email</th><td>{e(o['email'])}</td></tr>",
               f"<tr><th>Refund address</th><td><code>{e(o['refund_address'])}</code></td></tr>",
               f"<tr><th>Buyer's link</th><td><code>{e(self.shop.get('site_url'))}/order/?id={e(o['token'])}</code></td></tr></table>"]
        log = self.shop.mail_log(o["id"])
        if log:
            names = {"created": "Payment details", "paid": "Payment received", "shipped": "Shipped", "owner": "Notice to you",
                     "owner_new": "Alert to you: new order", "owner_paid": "Alert to you: ready to ship", "owner_attention": "Alert to you: needs attention"}
            out.append("<h2>Emails</h2><table><tr><th>Email</th><th>Status</th></tr>")
            for m in log:
                if m["sent_at"]:
                    status = f"Sent {when(m['sent_at'])}" + (f", on try {m['attempts']}" if m["attempts"] > 1 else "")
                elif m["next_try"] is None:
                    status = f"<b>Not sent.</b> Gave up after {m['attempts']} tries: {e(m['error'])}. Use Send the email again below."
                elif m["attempts"]:
                    status = f"<b>Not sent yet.</b> Try {m['attempts']} failed: {e(m['error'])}. Next try {when(m['next_try'])}."
                else:
                    status = "Sending now"
                out.append(f"<tr><td>{names.get(m['kind'], e(m['kind']))}</td><td>{status}</td></tr>")
            out.append("</table>")
        if o["state"] == "paid":
            out.append(f"<form method='post' action='/order/{o['id']}/ship' class='card'>{c}<label for='t'>Tracking number</label>"
                       + ("<p class='fine'>If the machines go out in two boxes, enter both tracking numbers with a comma between them.</p>" if len(units) > 1 else "") +
                       "<input id='t' type='text' name='tracking'> <button>Mark shipped and email the buyer</button></form>")
        out.append(f"<form method='post' action='/order/{o['id']}/note' class='card'>{c}<label for='n'>Your note</label>"
                   f"<textarea id='n' name='note' rows='3'>{e(o['note'])}</textarea><p><button class='quiet'>Save note</button></p></form>")
        out.append("<div class='card'>")
        if o["state"] in ("waiting", "seen", "paid", "shipped"):
            out.append(f"<form method='post' action='/order/{o['id']}/resend' class='inline'>{c}<button class='quiet'>Send the email again</button></form> ")
        if o["state"] not in ("shipped", "cancelled", "refunded"):
            out.append(f"<form method='post' action='/order/{o['id']}/cancel' class='inline'>{c}<button class='quiet'>Cancel order</button></form> ")
        if o["seen_sats"] and o["state"] != "refunded":
            out.append(f"<form method='post' action='/order/{o['id']}/refunded' class='inline'>{c}<input type='text' name='note' "
                       "placeholder='Refund transaction ID'> <button class='quiet'>Mark refunded</button></form>")
            out.append("<p class='fine'>Refunds are sent by hand from your own wallet. This button only records that you did it.</p>")
        out.append("</div>")
        self.page(f"Order {o['id']}", "".join(out))

    def test_page(self, s, msg):
        units = self.shop.units()
        if not units:
            return self.page("Test order", f"{self.banner(msg)}<h1>Test order</h1><p>Add a unit first. A draft unit is enough.</p><p><a href='/units'>Go to Units</a></p>")
        opts = "".join(f"<option value='{e(u['code'])}'>{e(u['code'])}, {e(MODELS[u['model']])}, {u['price_usd']:,.2f} USD</option>" for u in units)
        self.page("Test order", f"{self.banner(msg)}<h1>Test order</h1><p>Creates a real order with a real address and amount for the unit you pick, "
                  "at that unit's price. It does not hold the unit or mark it sold. For a cheap test, make a draft unit priced at 1 USD.</p>"
                  f"<form method='post' action='/test' class='card'><input type='hidden' name='csrf' value='{s['csrf']}'>"
                  f"<label for='u'>Unit</label><select id='u' name='unit'>{opts}</select>"
                  f"<label for='u2'>Second unit</label><select id='u2' name='unit2'><option value=''>None</option>{opts}</select>"
                  f"<label><input type='checkbox' name='offer' value='1'> With two units, take off the {self.shop.get('offer')['percent']}% offer now, whatever today's date is</label>"
                  "<label for='em'>Email for the order emails</label><input id='em' type='email' name='email' required>"
                  "<p><button>Create test order</button></p></form>")

    def offer_words(self) -> str:
        """One sentence on what the offer is doing right now."""
        f, off = self.shop.get("offer"), self.clock_offset()
        at = lambda t: time.strftime("%b %d, %I:%M %p", time.gmtime(t + off)).replace(" 0", " ") + ("" if off else " UTC")
        if not f["on"]:
            return "The offer is switched off."
        if now() >= f["ends"]:
            return f"The offer ended {at(f['ends'])}."
        if now() < f["starts"]:
            return f"{f['percent']}% off two machines starts {at(f['starts'])} and ends {at(f['ends'])}."
        return f"Running now: {f['percent']}% off two machines, until {at(f['ends'])}."

    # ---- analytics

    def clock_offset(self) -> int:
        """The owner's time zone in seconds ahead of UTC, as their browser reported it."""
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "hrtz" and v.lstrip("-").isdigit() and abs(int(v)) <= 14 * 60:
                return int(v) * 60
        return 0

    def analytics_page(self, period: str):
        offset = self.clock_offset()
        r = self.shop.visits.report(period, offset)
        local = lambda t: (time.strftime("%b %d, %I:%M %p", time.gmtime(t + offset)).replace(" 0", " ") + ("" if offset else " UTC")) if t else ""
        plural = lambda n, one, many=None: f"{n:,} {one if n == 1 else many or one + 's'}"
        share = lambda n, of: f"{round(100 * n / of)}%" if of else "0%"
        out = ["<h1>Analytics</h1><nav class='periods' aria-label='Period'>"]
        out += [f"<a href='/analytics?period={k}'{' aria-current=' + chr(39) + 'true' + chr(39) if k == r['period'] else ''}>{v}</a>" for k, v in PERIODS.items()]
        out.append("</nav>")
        if not r["since"]:
            out.append("<p class='card'>No visits counted yet. Counting starts once the website update that sends them is live.</p>")

        out.append("<div class='tiles'>" + "".join(f"<div class='tile'><p>{k}</p><b>{v:,}</b></div>" for k, v in (
            ("Visits", r["visits"]), ("Page views", r["views"]), ("Orders placed", r["orders"]), ("Orders paid", r["paid"]))) + "</div>")

        # Traffic over time: one column per hour, day, week or month.
        chart = r["chart"]
        top = max([c["visits"] for c in chart] + [4])
        unit = 10 ** (len(str(top)) - 1)
        step = next(s for s in (unit // 2, unit, 2 * unit, 5 * unit) if s >= 1 and top / s <= 5)
        peak = -(-top // step) * step
        every = max(1, -(-len(chart) // 6))
        per = {"today": "by the hour", "7": "by day", "30": "by day", "90": "by week", "365": "by month"}[r["period"]]
        out.append(f"<h2>Traffic</h2><div class='card'><p style='margin:0'>Visits {per}</p><div class='chart'><div class='plot'>")
        out += [f"<div class='grid' style='bottom:{100 * v / peak:.2f}%'><span>{v:,}</span></div>" for v in range(step, peak + 1, step)]
        out.append("<div class='cols'>")
        for c in chart:
            out.append(f"<div class='col{'' if c['visits'] else ' none'}'{'' if c['future'] else ' tabindex=' + chr(39) + '0' + chr(39)} data-visits='{c['visits']:,}' data-views='{c['views']:,}' "
                       f"data-name='{e(c['name'])}' aria-label='{e(c['name'])}: {plural(c['visits'], 'visit')}'><i style='height:{100 * c['visits'] / peak:.2f}%'></i></div>")
        out.append("</div></div><div class='xs' aria-hidden='true'>")
        out += [f"<span>{'<b>' + e(c['short']) + '</b>' if i % every == 0 else ''}</span>" for i, c in enumerate(chart)]
        out.append("</div><div id='tip' hidden></div></div><details><summary>Show as a table</summary><table><tr><th>When</th><th class='num'>Visits</th><th class='num'>Page views</th></tr>")
        out += [f"<tr><td>{e(c['name'])}</td><td class='num'>{c['visits']:,}</td><td class='num'>{c['views']:,}</td></tr>" for c in chart if not c["future"]]
        out.append("</table></details>")
        if r["visits"]:
            out.append(f"<p class='fine'>{share(r['phones'], r['visits'])} of visits were on a phone or tablet, {share(r['visits'] - r['phones'], r['visits'])} on a computer.</p>")
        out.append("</div>")

        # The purchase funnel.
        f = r["funnel"]
        out.append("<h2>From visit to sale</h2><div class='card'>")
        worst = biggest_drop(f)
        if worst:
            out.append(f"<p style='margin-top:0'><b>Biggest drop: after \u201c{e(worst['from']['name'])}\u201d.</b> {worst['lost']:,} of {plural(worst['from']['n'], 'visit')} "
                       f"({share(worst['lost'], worst['from']['n'])}) went no further.</p>")
        out.append("<ol class='funnel'>")
        for i, s_ in enumerate(f):
            width = 82 * s_["n"] / f[0]["n"] if f[0]["n"] else 0
            out.append(f"<li><span>{e(s_['name'])}</span><span class='bar'>{f"<i style='width:{width:.2f}%'></i>" if s_['n'] else ''}<b>{s_['n']:,}</b></span>")
            if i + 1 < len(f) and s_["n"]:
                gone = s_["n"] - f[i + 1]["n"]
                out.append(f"<span class='lost'>{share(f[i + 1]['n'], s_['n'])} went on, {gone:,} left here</span>")
            out.append("</li>")
        out.append("</ol><p class='fine'>Each visit is counted once, at the furthest step it reached. The shop has no cart: a buyer picks one unit and goes straight to checkout, "
                   "so opening checkout is the same as adding to a cart. Orders from people who turned counting off are in the order numbers at the top but not here.</p></div>")

        # Orders that got payment details and were never paid.
        out.append("<h2>Orders left unpaid</h2><div class='wide'><table><tr><th>Order</th><th>Unit</th><th>Amount</th><th>Price hold ended</th><th>That unit now</th><th>Same buyer</th></tr>")
        now_ = {"for_sale": "Still for sale", "sold": "Sold", "draft": "Draft"}
        for o in r["unpaid"]:
            out.append(f"<tr><td><a href='/order/{o['id']}'>#{o['id']}</a></td><td class='nw'>{'<br>'.join(e(u['code']) for u in o['units'])}</td><td class='nw'>{fmt_xbt(o['amount_sats'])} XBT</td><td class='nw'>{local(o['closed_at'])}</td>"
                       f"<td>{'<br>'.join(now_.get(u['status'], 'Deleted') for u in o['units'])}</td><td>{'Has a paid order' if o['bought'] else 'Details deleted' if o['purged'] else 'Has not bought'}</td></tr>")
        if not r["unpaid"]:
            out.append("<tr><td colspan='6'>None in this period.</td></tr>")
        out.append("</table></div><p class='fine'>These buyers gave their email and got payment details, then did not pay before the price hold ended. Their personal details are deleted 7 days after that.</p>")

        out.append("<h2>Interest in each unit</h2><div class='wide'><table><tr><th>Unit</th><th>Status</th><th class='num'>Visits to its page</th><th class='num'>Opened checkout</th>"
                   "<th class='num'>Orders</th><th class='num'>Paid</th></tr>")
        label = {"draft": "Draft", "for_sale": "For sale", "sold": "Sold"}
        out += [f"<tr><td><a href='/unit/{u['id']}'>{e(u['code'])}</a></td><td>{label[u['status']]}</td><td class='num'>{u['views']:,}</td><td class='num'>{u['checkout']:,}</td>"
                f"<td class='num'>{u['orders']:,}</td><td class='num'>{u['paid']:,}</td></tr>" for u in r["units"]]
        out.append("</table></div>" if r["units"] else "<tr><td colspan='6'>No units for sale.</td></tr></table></div>")

        out.append("<h2>Pages</h2><div class='wide'><table><tr><th>Page</th><th class='num'>Visits</th><th class='num'>Views</th><th class='num'>Clicks on it</th></tr>")
        out += [f"<tr><td>{e(page_name(p['page']))} <span class='fine'>{e(p['page']) if page_name(p['page']) != p['page'] else ''}</span></td><td class='num'>{p['visits']:,}</td>"
                f"<td class='num'>{p['views']:,}</td><td class='num'>{p['clicks']:,}</td></tr>" for p in r["pages"]]
        out.append("</table></div>" if r["pages"] else "<tr><td colspan='4'>Nothing yet.</td></tr></table></div>")

        out.append("<h2>Most clicked</h2><div class='wide'><table><tr><th>On page</th><th>What was clicked</th><th>Goes to</th><th class='num'>Clicks</th></tr>")
        out += [f"<tr><td>{e(page_name(c['page']))}</td><td>{e(c['label'])}</td><td>{e(page_name(c['dest']))}</td><td class='num'>{c['n']:,}</td></tr>" for c in r["clicks"]]
        out.append("</table></div>" if r["clicks"] else "<tr><td colspan='4'>Nothing yet.</td></tr></table></div>")

        out.append("<h2>Where visits come from</h2><div class='wide'><table><tr><th>Source</th><th class='num'>Visits</th><th class='num'>Opened a unit</th><th class='num'>Opened checkout</th><th class='num'>Paid</th></tr>")
        out += [f"<tr><td>{e(c['source']) or 'Direct, or an app that does not say'}</td><td class='num'>{c['visits']:,}</td><td class='num'>{c['unit']:,}</td>"
                f"<td class='num'>{c['checkout']:,}</td><td class='num'>{c['paid']:,}</td></tr>" for c in r["sources"]]
        out.append("</table></div>" if r["sources"] else "<tr><td colspan='5'>Nothing yet.</td></tr></table></div>")
        site = e(self.shop.get("site_url"))
        out.append(f"<p class='fine'>Apps such as Discord do not say where a visitor came from. To see them here by name, share a tagged link, for example <code>{site}/?utm_source=discord</code></p>")

        out.append("<h2>About these numbers</h2><div class='card'><p style='margin-top:0'>A visit is one browser tab until it is closed or left alone for 30 minutes, so one person can make several visits. "
                   "Counts hold no network address, no cookie and nothing a buyer types, and they are deleted after 13 months.</p>"
                   f"<p style='margin-bottom:0'><b>Leave your own visits out:</b> open <a href='{site}/privacy/#counting' target='_blank' rel='noopener'>the Privacy page</a> in each browser you use and click "
                   "Do not count my visits.</p></div><script src='/static/analytics.js' defer></script>")
        self.page("Analytics", "".join(out), css=CHART_CSS)

    # ---- units

    def units_page(self, s, msg):
        shop, c = self.shop, f"<input type='hidden' name='csrf' value='{s['csrf']}'>"
        label = {"draft": "Draft", "for_sale": "For sale", "sold": "Sold"}
        out = [self.banner(msg), "<h1>Units</h1><p>Each machine you sell is its own unit, with its own price, details and photos. "
               "Only units set to For sale appear on the website.</p>",
               "<table><tr><th>Unit</th><th>Model</th><th>Status</th><th>Price</th><th>Photos</th><th>Cleaned</th></tr>"]
        units = shop.units()
        for u in units:
            status = label[u["status"]] + (", being paid for" if shop.unit_held(u["id"]) else "")
            out.append(f"<tr><td><a href='/unit/{u['id']}'>{e(u['code'])}</a></td><td>{e(MODELS[u['model']])}</td>"
                       f"<td><span class='pill {'paid' if u['status'] == 'for_sale' else ''}'>{e(status)}</span></td>"
                       f"<td>{u['price_usd']:,.2f} USD</td><td>{len(json.loads(u['photos']))}</td><td>{'Yes' if u['cleaned'] else 'No'}</td></tr>")
        if not units:
            out.append("<tr><td colspan='6'>No units yet.</td></tr>")
        opts = "".join(f"<option value='{m}'>{e(t)}</option>" for m, t in MODELS.items())
        out.append(f"</table><h2>Add a unit</h2><form method='post' action='/units/add' class='card'>{c}"
                   f"<label for='m'>Model</label><select id='m' name='model'>{opts}</select>"
                   "<label for='p'>Price in USD (never shown to buyers)</label><input id='p' name='price_usd' type='number' min='0.01' step='0.01' value='400'>"
                   "<p><button>Add unit</button></p></form>")
        self.page("Units", "".join(out))

    def unit_page(self, s, uid_s, msg):
        try:
            u = self.shop.unit_by_id(int(uid_s))
        except ValueError:
            u = None
        if not u:
            return self.page("Not found", "<h1>No such unit</h1>", 404)
        c = f"<input type='hidden' name='csrf' value='{s['csrf']}'>"
        held = self.shop.unit_held(u["id"])
        sel = lambda v: " selected" if u["status"] == v else ""
        extra = "\n".join(f"{k}: {v}" for k, v in json.loads(u["extra"]))
        out = [self.banner(msg), f"<h1>Unit {e(u['code'])}</h1><p>{e(MODELS[u['model']])}{'. A buyer is paying for this unit right now.' if held else ''}</p>",
               f"<form method='post' action='/unit/{u['id']}/save' class='card'>{c}",
               f"<label for='st'>Status</label><select id='st' name='status'><option value='draft'{sel('draft')}>Draft (hidden from the website)</option>"
               f"<option value='for_sale'{sel('for_sale')}>For sale</option><option value='sold'{sel('sold')}>Sold</option></select>",
               f"<label for='pr'>Price in USD (never shown to buyers)</label><input id='pr' name='price_usd' type='number' min='0.01' step='0.01' value='{u['price_usd']:.2f}'>",
               f"<label for='hr'>Average hashrate</label><input id='hr' type='text' name='hashrate' value='{e(u['hashrate'])}' placeholder='for example 1.58 TH/s'>",
               f"<label for='hw'>Hardware error rate</label><input id='hw' type='text' name='hw_errors' value='{e(u['hw_errors'])}' placeholder='for example 0.02%'>",
               f"<label for='no'>Noise</label><input id='no' type='text' name='noise' value='{e(u['noise'])}' placeholder='for example 52 dB'>",
               f"<label for='co'>Cosmetic condition</label><input id='co' type='text' name='cosmetic' value='{e(u['cosmetic'])}' placeholder='for example light scratches on the lid'>",
               f"<label><input type='checkbox' name='cleaned' value='1'{' checked' if u['cleaned'] else ''}> Manually cleaned before shipping (fan blades and metal internal casing)</label>",
               f"<label for='ex'>Extra details, one per line as Label: value</label><textarea id='ex' name='extra' rows='5' placeholder='Fan replaced: Yes'>{e(extra)}</textarea>",
               "<p class='fine'>Every filled-in detail shows on this unit's page on the website. Empty ones are left off.</p><p><button>Save unit</button></p></form>"]
        names = json.loads(u["photos"])
        out.append(f"<h2>Photos</h2><div class='card'><p>The first photo is the one shown on the unit's card. Up to {MAX_PHOTOS} photos. "
                   "Photos are shrunk in your browser before upload, and any location data inside them is removed.</p><div class='photos'>")
        for i, n in enumerate(names):
            out.append(f"<div class='ph'><img src='/photo/{e(n)}' alt='Photo {i + 1} of unit {e(u['code'])}'>"
                       f"<form method='post' action='/unit/{u['id']}/photo-first' class='inline'>{c}<input type='hidden' name='name' value='{e(n)}'>"
                       f"<button class='quiet'{' disabled' if i == 0 else ''}>{'Card photo' if i == 0 else 'Make card photo'}</button></form> "
                       f"<form method='post' action='/unit/{u['id']}/photo-delete' class='inline'>{c}<input type='hidden' name='name' value='{e(n)}'>"
                       "<button class='quiet'>Delete</button></form></div>")
        out.append("</div>")
        if len(names) < MAX_PHOTOS:
            out.append(f"<label for='photo-input'>Add photos</label><input id='photo-input' type='file' accept='image/*' multiple "
                       f"data-url='/unit/{u['id']}/photo' data-csrf='{s['csrf']}'><p class='fine' id='photo-status' role='status'></p>")
        out.append("</div>")
        out.append(f"<form method='post' action='/unit/{u['id']}/delete' class='card'>{c}<button class='quiet'>Delete this unit</button>"
                   "<span class='fine'> Only possible when the unit has never had a real order.</span></form><script src='/static/admin.js' defer></script>")
        self.page(f"Unit {u['code']}", "".join(out))

    def upload_photo(self, path: str):
        """One JPEG, sent by the page's own script. Answers in JSON."""
        def answer(status, obj):
            self.send_body(status, json.dumps(obj).encode(), "application/json")
        s = self.session()
        if not s or not secrets.compare_digest(self.headers.get("X-CSRF", ""), s["csrf"]):
            self.close_connection = True
            return answer(403, {"message": "Your session has ended. Sign in again."})
        try:
            uid = int(path[len("/unit/"):-len("/photo")])
            self.shop.add_photo(uid, self.read_body(MAX_PHOTO_BYTES))
            answer(201, {"ok": True})
        except ShopError as err:
            self.close_connection = True
            answer(err.status, {"message": err.message})
        except ValueError:
            answer(404, {"message": "No such unit."})

    def settings_page(self, s, msg):
        g = self.shop.get
        smtp = g("smtp")
        desc = g("descriptor")
        out = [self.banner(msg), "<h1>Settings</h1>", f"<form method='post' action='/settings'><input type='hidden' name='csrf' value='{s['csrf']}'>",
               "<div class='card'><h2>Shop wallet key</h2>",
               f"<p>Current: <code>{e(desc) if desc else 'none yet'}</code></p>",
               "<label for='d'>New account public key (xpub) or receive descriptor</label><input id='d' type='text' name='descriptor' autocomplete='off'>",
               "<p class='fine'>Public keys only. Leave empty to keep the current one. Use a wallet account made only for the shop.</p></div>",
               "<div class='card'><h2>Order rules</h2><p class='fine'>Prices are set on each unit, under Units.</p>"]
        for key, label, lo, hi in (("lock_minutes", "Minutes a price is held", 5, 180), ("confirmations", "Confirmations before an order is paid", 1, 100),
                                   ("retention_days", "Days after shipping before personal details are deleted", 1, 3650),
                                   ("reuse_days", "Days before an unused address may be given out again", 1, 365)):
            out.append(f"<label for='{key}'>{label}</label><input id='{key}' name='{key}' type='number' min='{lo}' max='{hi}' value='{e(g(key))}'>")
        out.append(f"<label for='countries'>Countries shipped to, two-letter codes with commas</label><input id='countries' type='text' name='countries' value='{e(', '.join(g('countries')))}'></div>")
        out.append("<div class='card'><h2>Website</h2>"
                   f"<label for='site'>Storefront address</label><input id='site' type='text' name='site_url' value='{e(g('site_url'))}'>"
                   "<p class='fine'>Only this website may place orders, and order emails link to it.</p></div>")
        problem = self.shop.alert_problem()
        going = ", ".join(self.shop.alert_addresses())
        out.append("<div class='card' id='alerts'><h2>Order alerts to you</h2>"
                   "<p>You get an alert when an order is placed, when it is paid and ready to ship, and when it needs attention. "
                   "Each alert is emailed, and it also shows under Notifications in StartOS.</p>"
                   + (f"<p class='bad'>{e(problem)}</p>" if problem else f"<p class='ok'>Alerts are emailed to {e(going)}.</p>") +
                   f"<label for='al'>Send order alerts to</label><input id='al' type='text' name='alert_to' value='{e(', '.join(g('alert_to')))}' placeholder='you@example.com'>"
                   "<p class='fine'>Use an address you read on your phone, and not the shop address itself: Gmail can leave mail you send to yourself out of the inbox. "
                   "Up to 3 addresses, with commas. Alerts never hold the buyer's name or address.</p></div>")
        hook = g("mail_hook")
        out.append("<div class='card'><h2>Order emails to buyers</h2>"
                   f"<label for='sf'>Your shop email address</label><input id='sf' type='email' name='smtp_from' value='{e(smtp.get('from'))}'>"
                   "<p class='fine'>Buyers see this address as the sender.</p>"
                   "<h2>Method 1: Google Apps Script</h2>"
                   "<p>Sends through your Google Workspace account over an ordinary secure web request. Use this when your server's provider blocks the mail ports.</p>"
                   "<ol><li>Signed in to your Workspace account, open script.google.com and start a new project.</li>"
                   "<li>Delete what is there, paste the script below, and save.</li>"
                   "<li>Click Deploy, New deployment, type Web app. Set Execute as to Me and Who has access to Anyone. Deploy and approve the permission request.</li>"
                   "<li>Copy the Web app URL and paste it in the box below.</li></ol>"
                   f"<label for='ms'>Script to paste</label><textarea id='ms' rows='9' readonly style='width:100%;font-family:ui-monospace,monospace;font-size:.85rem'>{e(self.shop.mail_script())}</textarea>"
                   f"<label for='hu'>Web app URL</label><input id='hu' type='text' name='hook_url' value='{e(hook.get('url'))}' autocomplete='off' style='width:100%'>"
                   "<p class='fine'>When this box is filled in, it is used and Method 2 is ignored. The script holds a secret made for your shop, so keep it private.</p>"
                   "<h2>Method 2: mail server</h2>"
                   f"<label for='sh'>Mail server</label><input id='sh' type='text' name='smtp_host' value='{e(smtp.get('host'))}' placeholder='smtp-relay.gmail.com'>"
                   f"<label for='sp'>Port</label><input id='sp' type='number' name='smtp_port' value='{e(smtp.get('port'))}'>"
                   f"<label for='su'>User name (leave empty for a relay that needs none)</label><input id='su' type='text' name='smtp_user' value='{e(smtp.get('user'))}' autocomplete='off'>"
                   f"<label for='sw'>Password</label><input id='sw' type='password' name='smtp_password' autocomplete='new-password' placeholder='{'saved, leave empty to keep' if smtp.get('password') else ''}'>"
                   "<p class='fine'>Leave both methods empty to send no emails.</p></div><p><button>Save settings</button></p></form>")
        f, off = g("offer"), self.clock_offset()
        stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M", time.gmtime(t + off))
        out.append(f"<form method='post' action='/offer' class='card' id='offer'><input type='hidden' name='csrf' value='{s['csrf']}'>"
                   f"<h2>Offer on two machines</h2><p class='{'ok' if self.shop.offer() else 'bad'}'>{e(self.offer_words())}</p>"
                   "<p>Takes a percentage off the XBT total when a buyer who came through your tagged link puts two machines in one order. "
                   "Everyone else can also order two machines, at full price.</p>"
                   f"<label><input type='checkbox' name='on' value='1'{' checked' if f['on'] else ''}> Offer switched on</label>"
                   f"<label for='op'>Percent off</label><input id='op' type='number' name='percent' min='1' max='50' value='{e(f['percent'])}'>"
                   f"<label for='ol'>Link tag</label><input id='ol' type='text' name='source' value='{e(f['source'])}'>"
                   f"<p class='fine'>The link to share: <code>{e(g('site_url'))}/?utm_source={e(f['source'])}</code>. Anyone who has the link gets the offer.</p>"
                   f"<label for='o1'>Starts</label><input id='o1' type='datetime-local' name='starts' value='{stamp(f['starts'])}'>"
                   f"<label for='o2'>Ends</label><input id='o2' type='datetime-local' name='ends' value='{stamp(f['ends'])}'>"
                   f"<p class='fine'>{'In your own time zone.' if off else 'In UTC, because this browser has not told the page its time zone.'} An order counts if it is placed before the end.</p>"
                   "<p><button>Save offer</button></p></form>")
        out.append(f"<form method='post' action='/test-alert' class='card'><input type='hidden' name='csrf' value='{s['csrf']}'>"
                   "<h2>Send a test alert</h2><p>Save your settings first. Sends one alert to your alert address and to Notifications in StartOS.</p>"
                   "<p><button class='quiet'>Send test alert</button></p></form>")
        out.append(f"<form method='post' action='/test-email' class='card'><input type='hidden' name='csrf' value='{s['csrf']}'>"
                   "<h2>Send a test email</h2><p>Save your settings first. The result shows at the top of this page.</p>"
                   "<label for='te'>Send to</label><input id='te' type='email' name='to' required> <button class='quiet'>Send test email</button></form>")
        out.append(f"<form method='post' action='/check-outbound' class='card'><input type='hidden' name='csrf' value='{s['csrf']}'>"
                   "<h2>Privacy check</h2><p>Shows the address that xbt.live and your mail server see when this service contacts them. "
                   "Run it after setting Outbound Traffic to StartTunnel in StartOS. It asks api.ipify.org once, and only when you click.</p>"
                   "<p><button class='quiet'>Check my outbound address</button></p></form><script src='/static/analytics.js' defer></script>")
        self.page("Settings", "".join(out))

    def outbound_address(self) -> str:
        """Asks a public address-echo service what address this service's own requests come from."""
        import urllib.request
        try:
            req = urllib.request.Request("https://api.ipify.org", headers={"User-Agent": "hashrate-reserve-pay"})
            with urllib.request.urlopen(req, timeout=15) as r:
                ip = r.read(64).decode("ascii", "replace").strip()
            ipaddress.ip_address(ip)
            return ip
        except Exception:
            raise ShopError("check_failed", "The check could not reach the address service. Try again in a minute.") from None

    def save_settings(self, f: dict) -> str:
        shop = self.shop
        for key, lo, hi in (("lock_minutes", 5, 180), ("confirmations", 1, 100), ("retention_days", 1, 3650), ("reuse_days", 1, 365)):
            v = int(f.get(key) or shop.get(key))
            if not lo <= v <= hi:
                raise ShopError("bad", f"{key.replace('_', ' ')} must be from {lo} to {hi}.")
            shop.set(key, v)
        countries = [c.strip().upper() for c in f.get("countries", "").split(",") if c.strip()]
        if not countries or any(len(c) != 2 or not c.isalpha() for c in countries):
            raise ShopError("bad", "Countries must be two-letter codes such as US.")
        shop.set("countries", countries)
        site = f.get("site_url", "").strip().rstrip("/")
        if not site.startswith("https://") or "/" in site[8:]:
            raise ShopError("bad", "The storefront address must look like https://hashrate-reserve.shop")
        shop.set("site_url", site)
        shop.set("allowed_origin", site)
        smtp = dict(DEFAULTS["smtp"]) | dict(shop.get("smtp"))
        smtp.update(host=f.get("smtp_host", "").strip(), port=int(f.get("smtp_port") or 465), user=f.get("smtp_user", "").strip(), **{"from": f.get("smtp_from", "").strip()})
        if f.get("smtp_password"):
            smtp["password"] = f["smtp_password"]
        if not smtp["user"]:
            smtp["password"] = ""
        shop.set("smtp", smtp)
        alert_to = [a.strip() for a in f.get("alert_to", "").split(",") if a.strip()]
        if len(alert_to) > 3 or any(not EMAIL_RE.match(a) or len(a) > 254 for a in alert_to):
            raise ShopError("bad", "Order alerts can go to 1 to 3 email addresses, with commas between them.")
        shop.set("alert_to", alert_to)
        url = f.get("hook_url", "").strip()
        if url and not (url.startswith("https://script.google.com/macros/s/") and url.endswith("/exec")):
            raise ShopError("bad", "The Web app URL must start with https://script.google.com/macros/s/ and end with /exec.")
        hook = dict(shop.get("mail_hook"))
        hook["url"] = url
        shop.set("mail_hook", hook)
        if f.get("descriptor", "").strip():
            shop.set_descriptor(f["descriptor"])
            return "Saved, and the new wallet key was imported into the node."
        return "Saved."


# --------------------------------------------------------------------------------------------- running

def make_servers(shop: Shop, host: str, public_port: int, admin_port: int, data_dir: str):
    pub = type("Public", (PublicHandler,), {"shop": shop, "read_limit": Limiter(600, 60), "photo_limit": Limiter(3000, 60),
                                            "create_limit": Limiter(5, 600), "shared_create_limit": Limiter(30, 600), "visit_limit": Limiter(1500, 60)})
    adm = type("Admin", (AdminHandler,), {"shop": shop, "data_dir": data_dir, "sessions": {}, "login_limit": Limiter(8, 600)})
    return ThreadingHTTPServer((host, public_port), pub), ThreadingHTTPServer((host, admin_port), adm)


def watcher(shop: Shop, stop: threading.Event, every: float = 15):
    last_purge = 0.0
    while not stop.is_set():
        try:
            shop.flush_mail_async()
            shop.tick()
            if time.time() - last_purge > 3600:
                shop.purge_personal()
                last_purge = time.time()
        except Exception as err:  # never let the watcher die
            print(f"watcher: {type(err).__name__}: {err}", flush=True)
        stop.wait(every)

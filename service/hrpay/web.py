"""The two web faces of the payment service.

Public (for buyers, through the tunnel): three functions and a health check, nothing else.
Admin (home network and Tor only): the owner's screen, behind a password.
"""
from __future__ import annotations

import collections
import html
import ipaddress
import json
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .core import DEFAULTS, MODELS, Shop, ShopError, check_password, fmt_xbt, load_password_hash, now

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

    def read_body(self) -> bytes:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            raise ShopError("too_large", "The request is too large.", 413)
        return self.rfile.read(n) if n else b""


# ---------------------------------------------------------------------------------------------- public

class PublicHandler(Quiet):
    read_limit = Limiter(120, 60)
    create_limit = Limiter(5, 600)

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
            if path != "/v1/orders":
                raise ShopError("not_found", "Not found.", 404)
            # A real checkout page always sends its Origin with a JSON post, so here it is required.
            if self.headers.get("Origin") != self.shop.get("allowed_origin"):
                raise ShopError("forbidden", "Not allowed.", 403)
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                raise ShopError("bad_request", "The order could not be read.", 415)
            if not self.create_limit.allow(self.client_ip()):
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

    def page(self, title: str, body: str, status: int = 200, nav: bool = True):
        head = ("<header><b>Hashrate Reserve admin</b><a href='/'>Orders</a><a href='/settings'>Settings</a>"
                "<a href='/test'>Test order</a><a href='/logout'>Sign out</a></header>") if nav else ""
        doc = (f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'>"
               f"<meta name='robots' content='noindex'><title>{e(title)}</title><style>{CSS}</style></head><body>{head}<main>{body}</main></body></html>")
        self.send_body(status, doc.encode(), "text/html; charset=utf-8",
                       {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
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
            if path.startswith("/order/"):
                return self.order_page(s, path[len("/order/"):], q.get("msg", [""])[0])
            self.page("Not found", "<h1>Not found</h1>", 404)
        except Exception:
            self.page("Error", "<h1>Something went wrong</h1>", 500, nav=False)

    def do_POST(self):
        try:
            path = urllib.parse.urlsplit(self.path).path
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
                if path == "/stock":
                    for m in MODELS:
                        self.shop.set_stock(m, int(f.get(m, "0") or 0))
                elif path == "/pause":
                    self.shop.set("paused", f.get("paused") == "1")
                elif path == "/settings":
                    back = "/settings"
                    msg = self.save_settings(f)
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
                    o = self.shop.create_order({k: f.get(k, "") for k in ("model", "qty", "email")} | {
                        "name": "Test order", "line1": "Test", "city": "Test", "postal": "00000",
                        "country": (self.shop.get("countries") or ["US"])[0]}, test=True)
                    oid = self.shop.order_by_token(o["token"])["id"]
                    back, msg = f"/order/{oid}", "Test order created. It does not touch stock."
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
        st = shop.stock()
        out.append(f"<h2>Stock</h2><form method='post' action='/stock' class='card'>{c}")
        for m, title in MODELS.items():
            out.append(f"<label for='s-{m}'>{e(title)} on hand</label><input id='s-{m}' name='{m}' type='number' min='0' max='10000' "
                       f"value='{st[m]['on_hand']}'> <span class='fine'>{st[m]['available']} free to sell</span>")
        out.append("<p><button>Save stock</button></p></form>")
        rows = shop.db.execute(
            "SELECT * FROM orders ORDER BY CASE state WHEN 'attention' THEN 0 WHEN 'paid' THEN 1 WHEN 'seen' THEN 2 WHEN 'waiting' THEN 3 ELSE 4 END, "
            "id DESC LIMIT 300").fetchall()
        out.append("<h2>All orders</h2><table><tr><th>Order</th><th>State</th><th>Item</th><th>XBT</th><th>Created</th><th>Ship to</th></tr>")
        for o in rows:
            label = STATE_LABEL.get(o["state"], o["state"]) + (f" ({o['reason']})" if o["reason"] else "") + (" [test]" if o["test"] else "")
            out.append(f"<tr><td><a href='/order/{o['id']}'>#{o['id']}</a></td><td><span class='pill {e(o['state'])}'>{e(label)}</span></td>"
                       f"<td>{o['qty']} x {e(MODELS.get(o['model'], o['model']))}</td><td>{fmt_xbt(o['amount_sats'])}</td>"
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
        out = [self.banner(msg), f"<h1>Order #{o['id']}{' [test]' if o['test'] else ''}</h1>",
               f"<p><span class='pill {e(o['state'])}'>{e(label)}</span></p><table>",
               f"<tr><th>Item</th><td>{o['qty']} x {e(MODELS.get(o['model'], o['model']))}</td></tr>",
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
        if o["state"] == "paid":
            out.append(f"<form method='post' action='/order/{o['id']}/ship' class='card'>{c}<label for='t'>Tracking number</label>"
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
        opts = "".join(f"<option value='{m}'>{e(t)}</option>" for m, t in MODELS.items())
        self.page("Test order", f"{self.banner(msg)}<h1>Test order</h1><p>Creates a real order with a real address and amount, without touching stock. "
                  "For a cheap test, first lower the peg in Settings, for example to 1 USD.</p>"
                  f"<form method='post' action='/test' class='card'><input type='hidden' name='csrf' value='{s['csrf']}'>"
                  f"<label for='m'>Machine</label><select id='m' name='model'>{opts}</select>"
                  "<label for='q'>Quantity</label><input id='q' name='qty' type='number' min='1' value='1'>"
                  "<label for='em'>Email for the order emails</label><input id='em' type='email' name='email' required>"
                  "<p><button>Create test order</button></p></form>")

    def settings_page(self, s, msg):
        g = self.shop.get
        smtp, peg = g("smtp"), g("peg_usd")
        desc = g("descriptor")
        out = [self.banner(msg), "<h1>Settings</h1>", f"<form method='post' action='/settings'><input type='hidden' name='csrf' value='{s['csrf']}'>",
               "<div class='card'><h2>Shop wallet key</h2>",
               f"<p>Current: <code>{e(desc) if desc else 'none yet'}</code></p>",
               "<label for='d'>New account public key (xpub) or receive descriptor</label><input id='d' type='text' name='descriptor' autocomplete='off'>",
               "<p class='fine'>Public keys only. Leave empty to keep the current one. Use a wallet account made only for the shop.</p></div>",
               "<div class='card'><h2>Prices and rules</h2>"]
        for m, title in MODELS.items():
            out.append(f"<label for='p-{m}'>{e(title)} price in USD (never shown to buyers)</label><input id='p-{m}' name='peg-{m}' type='number' min='0.01' step='0.01' value='{e(peg[m])}'>")
        for key, label, lo, hi in (("lock_minutes", "Minutes a price is held", 5, 180), ("confirmations", "Confirmations before an order is paid", 1, 100),
                                   ("max_per_order", "Most machines per order", 1, 50), ("retention_days", "Days after shipping before personal details are deleted", 1, 3650),
                                   ("reuse_days", "Days before an unused address may be given out again", 1, 365)):
            out.append(f"<label for='{key}'>{label}</label><input id='{key}' name='{key}' type='number' min='{lo}' max='{hi}' value='{e(g(key))}'>")
        out.append(f"<label for='countries'>Countries shipped to, two-letter codes with commas</label><input id='countries' type='text' name='countries' value='{e(', '.join(g('countries')))}'></div>")
        out.append("<div class='card'><h2>Website</h2>"
                   f"<label for='site'>Storefront address</label><input id='site' type='text' name='site_url' value='{e(g('site_url'))}'>"
                   "<p class='fine'>Only this website may place orders, and order emails link to it.</p></div>")
        hook = g("mail_hook")
        out.append("<div class='card'><h2>Order emails</h2>"
                   f"<label for='sf'>Your shop email address</label><input id='sf' type='email' name='smtp_from' value='{e(smtp.get('from'))}'>"
                   "<p class='fine'>Alerts about paid orders are sent to this address.</p>"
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
        out.append(f"<form method='post' action='/test-email' class='card'><input type='hidden' name='csrf' value='{s['csrf']}'>"
                   "<h2>Send a test email</h2><p>Save your settings first. The result shows at the top of this page.</p>"
                   "<label for='te'>Send to</label><input id='te' type='email' name='to' required> <button class='quiet'>Send test email</button></form>")
        out.append(f"<form method='post' action='/check-outbound' class='card'><input type='hidden' name='csrf' value='{s['csrf']}'>"
                   "<h2>Privacy check</h2><p>Shows the address that xbt.live and your mail server see when this service contacts them. "
                   "Run it after setting Outbound Traffic to StartTunnel in StartOS. It asks api.ipify.org once, and only when you click.</p>"
                   "<p><button class='quiet'>Check my outbound address</button></p></form>")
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
        peg = dict(shop.get("peg_usd"))
        for m in MODELS:
            v = float(f.get(f"peg-{m}") or peg[m])
            if not 0 < v <= 1_000_000:
                raise ShopError("bad", "A price must be more than zero.")
            peg[m] = v
        shop.set("peg_usd", peg)
        for key, lo, hi in (("lock_minutes", 5, 180), ("confirmations", 1, 100), ("max_per_order", 1, 50), ("retention_days", 1, 3650), ("reuse_days", 1, 365)):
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
    pub = type("Public", (PublicHandler,), {"shop": shop, "read_limit": Limiter(120, 60), "create_limit": Limiter(5, 600)})
    adm = type("Admin", (AdminHandler,), {"shop": shop, "data_dir": data_dir, "sessions": {}, "login_limit": Limiter(8, 600)})
    return ThreadingHTTPServer((host, public_port), pub), ThreadingHTTPServer((host, admin_port), adm)


def watcher(shop: Shop, stop: threading.Event, every: float = 15):
    last_purge = 0.0
    while not stop.is_set():
        try:
            shop.tick()
            if time.time() - last_purge > 3600:
                shop.purge_personal()
                last_purge = time.time()
        except Exception as err:  # never let the watcher die
            print(f"watcher: {type(err).__name__}: {err}", flush=True)
        stop.wait(every)

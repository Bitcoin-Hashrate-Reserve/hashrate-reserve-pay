"""Counts visits to the storefront and how far each one gets toward buying a machine.

What is kept: the page, the hour, the site that linked here, phone or computer, and a random number the browser
makes up for one visit. What is never kept: network addresses, cookies, browser names, or anything a buyer types.
"""
from __future__ import annotations

import calendar
import re
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS visits (
  id TEXT PRIMARY KEY, hour INTEGER NOT NULL, step INTEGER NOT NULL DEFAULT 1,
  source TEXT NOT NULL DEFAULT '', phone INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS visits_hour ON visits (hour);
CREATE TABLE IF NOT EXISTS hits (
  visit TEXT NOT NULL, hour INTEGER NOT NULL, kind TEXT NOT NULL, page TEXT NOT NULL, unit TEXT NOT NULL DEFAULT '',
  label TEXT NOT NULL DEFAULT '', dest TEXT NOT NULL DEFAULT '', n INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (visit, hour, kind, page, unit, label, dest));
CREATE INDEX IF NOT EXISTS hits_hour ON hits (hour);
"""

# How far a visit got. Each one includes everybody who got further.
VISITED, UNIT, CHECKOUT, FORM, ORDERED, PAID = 1, 2, 3, 4, 5, 6
STEPS = ((VISITED, "Visited the site"), (UNIT, "Opened a unit's page"), (CHECKOUT, "Clicked Buy and opened checkout"),
         (FORM, "Started filling in the form"), (ORDERED, "Placed an order"), (PAID, "Paid"))

ID_RE = re.compile(r"^[0-9a-f]{32}$")
PAGE_RE = re.compile(r"^(?:/|/(?:[a-z0-9-]{1,40}/){1,3}|/404)$")
HOST_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,79}$")
BOT_RE = re.compile(r"bot|crawl|spider|slurp|preview|headless|lighthouse|facebookexternalhit|python|curl|wget|monitor", re.I)
PHONE_RE = re.compile(r"Mobi|Android|iPhone|iPad", re.I)

KEEP_DAYS = 395          # about 13 months, so a month can be compared with the same month a year before
ROWS_PER_VISIT = 300
EVENTS_PER_DAY = 100_000  # far above a busy day, and low enough that junk can never fill the disk

PERIODS = {"today": "Today", "7": "7 days", "30": "30 days", "90": "90 days", "365": "12 months"}
PAGE_NAMES = {"/": "Homepage", "/shop/": "Shop", "/shop/kd-box/": "KD-Box model page", "/shop/hs-box/": "HS-Box model page",
              "/shop/unit/": "Unit page", "/checkout/": "Checkout", "/start/": "Start here", "/guides/": "Guides",
              "/guides/setup/": "Setup guide", "/guides/power/": "Power guide", "/faq/": "FAQ", "/contact/": "Contact",
              "/terms/": "Terms", "/privacy/": "Privacy", "/shipping-returns/": "Shipping and returns", "/404": "Page not found"}


def page_name(page: str) -> str:
    return PAGE_NAMES.get(page, page)


def _text(v, limit: int) -> str:
    """Plain one-line text of a sane length. Anything else becomes nothing."""
    if not isinstance(v, str):
        return ""
    return "".join(c for c in " ".join(v.split()) if c.isprintable())[:limit]


class Visits:
    def __init__(self, shop):
        self.shop, self.db = shop, shop.db
        self._day, self._events = 0, 0

    # ---- counting

    def record(self, data, agent: str = "") -> bool:
        """Counts one page view, one click, or the first key pressed in the checkout form."""
        if not isinstance(data, dict) or not agent or BOT_RE.search(agent):
            return False
        visit, kind, page = data.get("v"), data.get("k"), data.get("p")
        if not (isinstance(visit, str) and ID_RE.match(visit) and kind in ("view", "click", "form")
                and isinstance(page, str) and PAGE_RE.match(page)) or page == "/order/":
            return False
        t = int(time.time())
        hour = t - t % 3600
        unit = data.get("u") if page in ("/shop/unit/", "/checkout/") else ""
        if not (isinstance(unit, str) and unit and self.shop.unit_by_code(unit)):
            unit = ""
        label, dest = (_text(data.get("l"), 60), _text(data.get("d"), 80)) if kind == "click" else ("", "")
        source = _text(data.get("r"), 80).lower()
        source = source[4:] if source.startswith("www.") else source
        source = source if HOST_RE.match(source) else ""
        step = VISITED
        if page == "/shop/unit/" and unit:
            step = UNIT
        elif page == "/checkout/" and unit:
            step = FORM if kind == "form" else CHECKOUT
        with self.shop.lock:
            if self._day != t // 86400:
                self._day, self._events = t // 86400, 0
            if self._events >= EVENTS_PER_DAY:
                return False
            self._events += 1
            if self.db.execute("SELECT COUNT(*) AS n FROM hits WHERE visit = ?", (visit,)).fetchone()["n"] >= ROWS_PER_VISIT:
                return False
            self.db.execute("INSERT OR IGNORE INTO visits (id, hour, source, phone) VALUES (?, ?, ?, ?)",
                            (visit, hour, source, 1 if PHONE_RE.search(agent) else 0))
            self.reach(visit, step)
            self.db.execute("INSERT INTO hits (visit, hour, kind, page, unit, label, dest) VALUES (?, ?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT DO UPDATE SET n = n + 1", (visit, hour, kind, page, unit, label, dest))
        return True

    def known(self, visit) -> str:
        """The visit's number if it is one being counted, otherwise nothing."""
        if isinstance(visit, str) and ID_RE.match(visit) and self.db.execute("SELECT 1 FROM visits WHERE id = ?", (visit,)).fetchone():
            return visit
        return ""

    def reach(self, visit: str, step: int) -> None:
        if visit:
            self.db.execute("UPDATE visits SET step = ? WHERE id = ? AND step < ?", (step, visit, step))

    def forget_old(self) -> None:
        cut = int(time.time()) - KEEP_DAYS * 86400
        self.db.execute("DELETE FROM hits WHERE hour < ?", (cut,))
        self.db.execute("DELETE FROM visits WHERE hour < ?", (cut,))

    # ---- reading

    def buckets(self, period: str, offset: int = 0, at: int | None = None) -> list:
        """The columns of the traffic chart as (start, end, short name, full name). `offset` is the owner's clock, in seconds
        ahead of UTC. Today is shown by the hour, a month by the day, a quarter by the week and a year by the month."""
        t = int(time.time() if at is None else at)
        f = lambda s, fmt: time.strftime(fmt, time.gmtime(s + offset)).replace(" 0", " ")
        day = (t + offset) // 86400 * 86400 - offset
        if period == "today":
            hr = lambda s: str((s + offset) % 86400 // 3600 % 12 or 12) + (" AM" if (s + offset) % 86400 < 43200 else " PM")
            return [(day + h * 3600, day + (h + 1) * 3600, hr(day + h * 3600), f"{hr(day + h * 3600)} to {hr(day + (h + 1) * 3600)}") for h in range(24)]
        if period in ("7", "30"):
            n = int(period)
            return [(s, s + 86400, f(s, "%b %d"), f(s, "%a, %b %d")) for s in (day - (n - 1 - i) * 86400 for i in range(n))]
        if period == "90":
            return [(s, s + 7 * 86400, f(s, "%b %d"), f"{f(s, '%b %d')} to {f(s + 6 * 86400, '%b %d')}") for s in (day + 86400 - (13 - i) * 7 * 86400 for i in range(13))]
        out, local = [], time.gmtime(t + offset)
        for back in range(11, -1, -1):
            m = local.tm_year * 12 + local.tm_mon - 1 - back
            start = calendar.timegm((m // 12, m % 12 + 1, 1, 0, 0, 0)) - offset
            end = calendar.timegm(((m + 1) // 12, (m + 1) % 12 + 1, 1, 0, 0, 0)) - offset
            out.append((start, end, f(start, "%b"), f(start, "%B %Y")))
        return out

    def report(self, period: str, offset: int = 0) -> dict:
        """Everything the Analytics screen shows for one period."""
        period = period if period in PERIODS else "7"
        with self.shop.lock:
            return self._report(period, offset)

    def _report(self, period: str, offset: int) -> dict:
        cols = self.buckets(period, offset)
        lo, hi = cols[0][0], cols[-1][1]
        rows = lambda sql, *a: [dict(r) for r in self.db.execute(sql, a)]
        one = lambda sql, *a: self.db.execute(sql, a).fetchone()["n"] or 0

        visits, views = {}, {}
        for r in rows("SELECT hour, COUNT(*) AS n FROM visits WHERE hour >= ? AND hour < ? GROUP BY hour", lo, hi):
            visits[r["hour"]] = r["n"]
        for r in rows("SELECT hour, SUM(n) AS n FROM hits WHERE kind = 'view' AND hour >= ? AND hour < ? GROUP BY hour", lo, hi):
            views[r["hour"]] = r["n"]
        total = lambda d, a, b: sum(n for h, n in d.items() if a <= h < b)
        chart = [{"short": s, "name": name, "visits": total(visits, a, b), "views": total(views, a, b), "future": a > time.time()}
                 for a, b, s, name in cols]

        at_step = {r["step"]: r["n"] for r in rows("SELECT step, COUNT(*) AS n FROM visits WHERE hour >= ? AND hour < ? GROUP BY step", lo, hi)}
        funnel = [{"step": s, "name": name, "n": sum(n for k, n in at_step.items() if k >= s)} for s, name in STEPS]

        real = "test = 0 AND created >= ? AND created < ?"
        orders = one(f"SELECT COUNT(*) AS n FROM orders WHERE {real}", lo, hi)
        paid = one(f"SELECT COUNT(*) AS n FROM orders WHERE {real} AND paid_at IS NOT NULL", lo, hi)

        pages = rows("SELECT page, COUNT(DISTINCT CASE WHEN kind = 'view' THEN visit END) AS visits, SUM(CASE WHEN kind = 'view' THEN n ELSE 0 END) AS views, "
                     "SUM(CASE WHEN kind = 'click' THEN n ELSE 0 END) AS clicks FROM hits WHERE hour >= ? AND hour < ? "
                     "GROUP BY page ORDER BY visits DESC, views DESC, page LIMIT 40", lo, hi)
        clicks = rows("SELECT page, label, dest, SUM(n) AS n, COUNT(DISTINCT visit) AS visits FROM hits WHERE kind = 'click' AND hour >= ? AND hour < ? "
                      "GROUP BY page, label, dest ORDER BY n DESC, page, label LIMIT 25", lo, hi)
        sources = rows("SELECT source, COUNT(*) AS visits, SUM(step >= 2) AS unit, SUM(step >= 3) AS checkout, SUM(step >= 6) AS paid "
                       "FROM visits WHERE hour >= ? AND hour < ? GROUP BY source ORDER BY visits DESC, source LIMIT 15", lo, hi)

        seen = {(r["page"], r["unit"]): r["n"] for r in rows(
            "SELECT page, unit, COUNT(DISTINCT visit) AS n FROM hits WHERE unit != '' AND kind != 'click' AND hour >= ? AND hour < ? GROUP BY page, unit", lo, hi)}
        ordered = {r["unit_code"]: r for r in rows(
            f"SELECT ou.unit_code, COUNT(*) AS n, SUM(o.paid_at IS NOT NULL) AS paid FROM orders o JOIN order_units ou ON ou.order_id = o.id WHERE {real} GROUP BY ou.unit_code", lo, hi)}
        units = []
        for u in self.shop.units():
            o = ordered.get(u["code"], {"n": 0, "paid": 0})
            row = {"id": u["id"], "code": u["code"], "status": u["status"], "views": seen.get(("/shop/unit/", u["code"]), 0),
                   "checkout": seen.get(("/checkout/", u["code"]), 0), "orders": o["n"], "paid": o["paid"]}
            if u["status"] == "for_sale" or row["views"] or row["checkout"] or row["orders"]:
                units.append(row)
        units.sort(key=lambda r: (-r["views"], -r["checkout"], r["code"]))

        unpaid = rows(
            "SELECT o.id, o.amount_sats, o.closed_at, o.purged, o.discount_pct, "
            "EXISTS (SELECT 1 FROM orders p WHERE p.id != o.id AND p.test = 0 AND p.paid_at IS NOT NULL AND p.email IS NOT NULL AND p.email = o.email) AS bought "
            f"FROM orders o WHERE o.state = 'expired' AND o.{real.replace('created', 'o.created')} ORDER BY o.id DESC LIMIT 50", lo, hi)
        for u in unpaid:
            u["units"] = rows("SELECT ou.unit_code AS code, u.status FROM order_units ou LEFT JOIN units u ON u.id = ou.unit_id WHERE ou.order_id = ? ORDER BY ou.rowid", u["id"])
        return {"period": period, "chart": chart, "visits": sum(visits.values()), "views": sum(views.values()),
                "phones": one("SELECT SUM(phone) AS n FROM visits WHERE hour >= ? AND hour < ?", lo, hi),
                "funnel": funnel, "orders": orders, "paid": paid, "pages": pages, "clicks": clicks, "sources": sources,
                "units": units, "unpaid": unpaid, "since": self.db.execute("SELECT MIN(hour) AS n FROM visits").fetchone()["n"]}


def biggest_drop(funnel: list) -> dict | None:
    """The step that loses the largest share of the visits that reached it. Says nothing until there is enough to go on."""
    worst = None
    for a, b in zip(funnel, funnel[1:]):
        if a["n"] >= 10:
            lost = (a["n"] - b["n"]) / a["n"]
            if worst is None or lost > worst["share"]:
                worst = {"from": a, "to": b, "lost": a["n"] - b["n"], "share": lost}
    return worst

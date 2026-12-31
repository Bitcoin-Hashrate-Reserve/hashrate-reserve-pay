"""Hashrate Reserve payment service: orders, price lock, address pool, payment watcher.

Python standard library only. The service holds a public descriptor and never a spending key.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html as _html
import json
import math
import os
import re
import secrets
import smtplib
import socket
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.request
from email.message import EmailMessage

from . import visits

MODELS = {"kd-box": "Goldshell KD-Box", "hs-box": "Goldshell HS-Box"}
WALLET = "hashrate-reserve"
IMPORT_RANGE = 999
SATS = 100_000_000
BLAKE2B_HEIGHT = 961640

# States an order can be in. "attention" carries a reason: underpaid or late.
OPEN_STATES = ("waiting", "seen")

DEFAULTS = {
    "descriptor": "",
    "peg_usd": {"kd-box": 400, "hs-box": 400},
    "lock_minutes": 20,
    "confirmations": 2,
    "countries": ["US"],
    "max_per_order": 2,
    "retention_days": 60,
    "reuse_days": 7,
    "paused": False,
    "allowed_origin": "https://hashrate-reserve.shop",
    "site_url": "https://hashrate-reserve.shop",
    "shop_name": "Bitcoin Hashrate Reserve",
    "price_url": "https://xbt.live/api/v1/prices",
    "price_max_age": 300,
    "hourly_order_cap": 30,
    "smtp": {"host": "", "port": 465, "user": "", "password": "", "from": ""},
    "mail_hook": {"url": "", "secret": ""},
    "alert_to": [],
    # Money off an order of two machines, for buyers who came through one link. Times are in seconds, UTC.
    # Opening day is January 4th, 2027, midnight to midnight in Indiana.
    "offer": {"on": True, "source": "discord", "percent": 20, "starts": 1799038800, "ends": 1799125200},
}

MAX_UNITS = 2  # machines in one order


class ShopError(Exception):
    """An error that is safe to show to a buyer. `code` is a short machine word."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def now() -> int:
    return int(time.time())


def fmt_xbt(sats: int) -> str:
    return f"{sats // SATS}.{sats % SATS:08d}"


def to_sats(amount) -> int:
    return int(round(float(amount) * SATS))


# ------------------------------------------------------------------------------------------ node RPC

class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class NodeRpc:
    """JSON-RPC to the owner's node. Only the calls listed here ever leave this service."""

    METHODS = frozenset({
        "getblockchaininfo", "getdeploymentinfo", "getdescriptorinfo", "deriveaddresses", "validateaddress",
        "listwallets", "loadwallet", "createwallet", "importdescriptors", "listsinceblock", "getwalletinfo",
    })

    def __init__(self, url: str, cookie_file: str = "", userpass: str = ""):
        self.url = url.rstrip("/")
        self.cookie_file = cookie_file
        self.userpass = userpass

    def _auth(self) -> str:
        up = self.userpass
        if self.cookie_file:
            with open(self.cookie_file, "r", encoding="utf-8") as f:
                up = f.read().strip()
        return "Basic " + base64.b64encode(up.encode()).decode()

    def call(self, method: str, params=None, wallet: bool = False, timeout: float = 30):
        if method not in self.METHODS:
            raise RpcError(-1, f"{method} is not a call this service makes")
        if method in ("createwallet", "loadwallet") and (params or [None])[0] != WALLET:
            raise RpcError(-1, "this service only opens its own wallet")
        url = self.url + (f"/wallet/{WALLET}" if wallet else "/")
        body = json.dumps({"jsonrpc": "1.0", "id": "hrpay", "method": method, "params": params or []}).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "Authorization": self._auth()})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                data = json.loads(e.read())
            except Exception:
                raise RpcError(e.code, f"node answered HTTP {e.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise RpcError(-2, f"node not reachable: {e}") from None
        if data.get("error"):
            raise RpcError(data["error"].get("code"), data["error"].get("message", "node error"))
        return data.get("result")


# --------------------------------------------------------------------------------------------- price

class PriceFeed:
    """USD per XBT from xbt.live, fetched by this service and never taken from a buyer's browser."""

    def __init__(self, shop: "Shop", fetch=None):
        self.shop = shop
        self._fetch = fetch or self._http_fetch
        self._lock = threading.Lock()
        self._usd = 0.0
        self._as_of = 0
        self._checked = 0

    def _http_fetch(self, url: str) -> dict:
        req = urllib.request.Request(url, headers={"User-Agent": "hashrate-reserve-pay", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())

    def usd(self) -> float:
        """The current rate, or ShopError when it cannot be trusted."""
        max_age = int(self.shop.get("price_max_age"))
        with self._lock:
            if now() - self._checked >= 20:
                self._checked = now()
                try:
                    d = self._fetch(self.shop.get("price_url"))
                    usd = float(d.get("USD"))
                    t = float(d.get("time") or 0)
                    if t > 1e12:
                        t /= 1000
                    if usd > 0:
                        self._usd = usd
                        self._as_of = int(t) if t > 0 else now()
                except Exception:
                    pass
            if self._usd <= 0 or now() - self._as_of > max_age:
                raise ShopError("price_unavailable", "Ordering is paused while the XBT price is unavailable.", 503)
            return self._usd


# ---------------------------------------------------------------------------------------------- shop

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS stock (model TEXT PRIMARY KEY, count INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS addresses (
  id INTEGER PRIMARY KEY, descriptor TEXT NOT NULL, idx INTEGER NOT NULL, address TEXT NOT NULL UNIQUE,
  order_id INTEGER, released_at INTEGER, ever_received INTEGER NOT NULL DEFAULT 0,
  UNIQUE (descriptor, idx));
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE, created INTEGER NOT NULL, expires INTEGER NOT NULL,
  state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', model TEXT NOT NULL, qty INTEGER NOT NULL,
  amount_sats INTEGER NOT NULL, rate_usd REAL NOT NULL, peg_usd REAL NOT NULL, address TEXT NOT NULL,
  name TEXT, line1 TEXT, line2 TEXT, city TEXT, region TEXT, postal TEXT, country TEXT, email TEXT,
  refund_address TEXT, seen_sats INTEGER NOT NULL DEFAULT 0, conf_sats INTEGER NOT NULL DEFAULT 0,
  confirmations INTEGER NOT NULL DEFAULT 0, txids TEXT NOT NULL DEFAULT '', first_seen INTEGER,
  paid_at INTEGER, shipped_at INTEGER, closed_at INTEGER, tracking TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '', purged INTEGER NOT NULL DEFAULT 0, test INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS orders_state ON orders (state);
CREATE TABLE IF NOT EXISTS order_units (
  order_id INTEGER NOT NULL, unit_id INTEGER NOT NULL, unit_code TEXT NOT NULL, model TEXT NOT NULL,
  price_usd REAL NOT NULL, full_sats INTEGER NOT NULL, PRIMARY KEY (order_id, unit_id));
CREATE INDEX IF NOT EXISTS order_units_unit ON order_units (unit_id);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY, order_id INTEGER, kind TEXT NOT NULL DEFAULT '', to_addr TEXT, subject TEXT, body TEXT, html TEXT,
    created INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_try INTEGER, sent_at INTEGER, error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS notices (
    id INTEGER PRIMARY KEY, order_id INTEGER, level TEXT NOT NULL, title TEXT NOT NULL, message TEXT NOT NULL,
    created INTEGER NOT NULL, posted_at INTEGER
);
CREATE TABLE IF NOT EXISTS units (
  id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, model TEXT NOT NULL, price_usd REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft', hashrate TEXT NOT NULL DEFAULT '', hw_errors TEXT NOT NULL DEFAULT '',
  noise TEXT NOT NULL DEFAULT '', cosmetic TEXT NOT NULL DEFAULT '', cleaned INTEGER NOT NULL DEFAULT 0,
  extra TEXT NOT NULL DEFAULT '[]', photos TEXT NOT NULL DEFAULT '[]', created INTEGER NOT NULL, sold_at INTEGER);
"""

UNIT_PREFIX = {"kd-box": "KD", "hs-box": "HS"}
UNIT_STATES = ("draft", "for_sale", "sold")
UNIT_TEXT = {"hashrate": 60, "hw_errors": 60, "noise": 60, "cosmetic": 200}
MAX_PHOTOS = 8
MAX_PHOTO_BYTES = 2 * 1024 * 1024
# Orders that keep a unit off the shelf while the buyer pays.
HOLDING = "(state IN ('waiting', 'seen') OR (state = 'attention' AND reason = 'underpaid'))"


def clean_jpeg(data: bytes) -> bytes:
    """Checks that the bytes are a JPEG and removes everything a camera adds about itself.

    Phone photos carry the place they were taken. Every block that can hold that (EXIF, XMP and other
    application blocks, and comments) is dropped here, so a photo can never give a location away.
    """
    bad = ShopError("bad_photo", "That file is not a JPEG photo the shop can use.")
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        raise bad
    out = bytearray(b"\xff\xd8")
    i = 2
    while True:
        if i + 4 > len(data) or data[i] != 0xFF:
            raise bad
        while i + 1 < len(data) and data[i + 1] == 0xFF:  # padding
            i += 1
        marker = data[i + 1]
        if marker == 0xDA:  # the picture itself starts here: keep the rest as it is
            out += data[i:]
            return bytes(out)
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            out += data[i:i + 2]
            i += 2
            continue
        size = int.from_bytes(data[i + 2:i + 4], "big")
        if size < 2 or i + 2 + size > len(data):
            raise bad
        if not (0xE1 <= marker <= 0xEF or marker == 0xFE):  # keep all but APP1 to APP15 and comments
            out += data[i:i + 2 + size]
        i += 2 + size

PERSONAL = ("name", "line1", "line2", "city", "region", "postal", "country", "email", "refund_address")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,24}$")
LIMITS = {"name": 100, "line1": 120, "line2": 120, "city": 80, "region": 80, "postal": 20, "email": 254, "refund_address": 100}


class _Rows:
    """The finished result of one statement, already read in full."""

    def __init__(self, rows, rowcount, lastrowid):
        self._rows, self._at, self.rowcount, self.lastrowid = rows, 0, rowcount, lastrowid

    def fetchone(self):
        if self._at >= len(self._rows):
            return None
        self._at += 1
        return self._rows[self._at - 1]

    def fetchall(self):
        rest, self._at = self._rows[self._at:], len(self._rows)
        return rest

    def __iter__(self):
        return iter(self.fetchall())


class Db:
    """One database connection shared by the web threads, the payment watcher and the email sender.
    Every statement runs and is read to the end under one lock, so two threads can never be inside it at once."""

    def __init__(self, path: str, lock):
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = lock

    def execute(self, sql: str, args=()):
        with self._lock:
            cur = self._conn.execute(sql, args)
            rows = cur.fetchall() if cur.description else []
            return _Rows(rows, cur.rowcount, cur.lastrowid)

    def executescript(self, sql: str) -> None:
        with self._lock:
            self._conn.executescript(sql)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class Shop:
    def __init__(self, data_dir: str, rpc: NodeRpc, price_fetch=None, mailer=None):
        os.makedirs(data_dir, exist_ok=True)
        self.data_dir = data_dir
        self.rpc = rpc
        self.lock = threading.RLock()
        self.db = Db(os.path.join(data_dir, "shop.db"), self.lock)
        self.db.executescript(SCHEMA)
        self.db.executescript(visits.SCHEMA)
        self._migrate()
        self.visits = visits.Visits(self)
        self.photo_dir = os.path.join(data_dir, "photos")
        os.makedirs(self.photo_dir, exist_ok=True)
        self.price = PriceFeed(self, price_fetch)
        self.mailer = mailer or self._send_mail
        self._mail_busy = threading.Lock()
        self.node_error = "not checked yet"
        self.node_ok_at = 0
        self._created = []  # times of recent order creations, for the hourly cap

    # ---- settings and stock

    def get(self, key: str):
        row = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else DEFAULTS[key]

    def set(self, key: str, value) -> None:
        if key not in DEFAULTS:
            raise KeyError(key)
        self.db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, json.dumps(value)))

    def _migrate(self) -> None:
        """Brings a database made by an earlier version up to date."""
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(orders)")}
        if "unit_id" not in have:
            self.db.execute("ALTER TABLE orders ADD COLUMN unit_id INTEGER")
            self.db.execute("ALTER TABLE orders ADD COLUMN unit_code TEXT NOT NULL DEFAULT ''")
        if "visit" not in have:  # set only while the order is open, so a finished visit can be counted as paid
            self.db.execute("ALTER TABLE orders ADD COLUMN visit TEXT NOT NULL DEFAULT ''")
        if "discount_pct" not in have:
            self.db.execute("ALTER TABLE orders ADD COLUMN discount_pct INTEGER NOT NULL DEFAULT 0")
            self.db.execute("ALTER TABLE orders ADD COLUMN offer TEXT NOT NULL DEFAULT ''")
        # Orders made before an order could hold two machines.
        self.db.execute("INSERT INTO order_units (order_id, unit_id, unit_code, model, price_usd, full_sats) "
                        "SELECT id, unit_id, unit_code, model, peg_usd, amount_sats FROM orders o WHERE unit_id IS NOT NULL "
                        "AND NOT EXISTS (SELECT 1 FROM order_units ou WHERE ou.order_id = o.id)")

    # ---- units: each machine for sale is its own listing

    def units(self, where: str = "1", args: tuple = ()) -> list:
        return self.db.execute(f"SELECT * FROM units WHERE {where} ORDER BY model DESC, id", args).fetchall()

    def unit_by_id(self, uid: int):
        return self.db.execute("SELECT * FROM units WHERE id = ?", (uid,)).fetchone()

    def unit_by_code(self, code):
        if not isinstance(code, str) or not re.fullmatch(r"[A-Z]{2}-\d{3,5}", code):
            return None
        return self.db.execute("SELECT * FROM units WHERE code = ?", (code,)).fetchone()

    def unit_held(self, uid: int) -> bool:
        """True while a buyer's open order is keeping this unit off the shelf."""
        return bool(self.db.execute(f"SELECT 1 FROM orders o JOIN order_units ou ON ou.order_id = o.id "
                                    f"WHERE ou.unit_id = ? AND o.test = 0 AND {HOLDING} LIMIT 1", (uid,)).fetchone())

    # ---- what is in an order

    def order_units(self, o) -> list:
        """The machines in an order, each with `sats`, its own share of the amount due after any discount.
        The shares always add up to the amount due, so a refund for one machine has a clear figure."""
        rows = [dict(r) for r in self.db.execute("SELECT * FROM order_units WHERE order_id = ? ORDER BY rowid", (o["id"],))]
        left = o["amount_sats"]
        for i, r in enumerate(rows):
            r["sats"] = left if i == len(rows) - 1 else r["full_sats"] * (100 - o["discount_pct"]) // 100
            left -= r["sats"]
        return rows

    def item_text(self, o) -> str:
        """How an order's machines are named to the buyer and the owner."""
        units = self.order_units(o)
        if not units:
            return f"{o['qty']} x {MODELS.get(o['model'], o['model'])}"
        return " and ".join(f"{MODELS.get(u['model'], u['model'])}, unit {u['unit_code']}" for u in units)

    # ---- the offer on two machines

    def offer(self) -> dict | None:
        """The offer while it is running or still to come, otherwise None."""
        f = self.get("offer")
        return f if f["on"] and now() < f["ends"] else None

    def offer_percent(self, count: int, source) -> int:
        """Percent off an order of `count` machines from a buyer who came through `source`."""
        f = self.offer()
        return f["percent"] if f and f["starts"] <= now() and count == MAX_UNITS and source == f["source"] else 0

    def set_offer(self, on: bool, source: str, percent, starts: int, ends: int) -> None:
        source = str(source).strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,39}", source):
            raise ShopError("bad", "The link tag can hold small letters, numbers, dots and dashes.")
        try:
            percent = int(percent)
        except (TypeError, ValueError):
            percent = 0
        if not 1 <= percent <= 50:
            raise ShopError("bad", "The discount must be from 1 to 50 percent.")
        if ends <= starts:
            raise ShopError("bad", "The offer must end after it starts.")
        self.set("offer", {"on": bool(on), "source": source, "percent": percent, "starts": int(starts), "ends": int(ends)})

    def add_unit(self, model: str, price_usd) -> int:
        if model not in MODELS:
            raise ShopError("bad_model", "Choose KD-Box or HS-Box.")
        price = self._price(price_usd)
        with self.lock:
            prefix = UNIT_PREFIX[model]
            n = self.db.execute("SELECT COUNT(*) AS n FROM units WHERE model = ?", (model,)).fetchone()["n"] + 1
            while self.db.execute("SELECT 1 FROM units WHERE code = ?", (f"{prefix}-{n:03d}",)).fetchone():
                n += 1
            cur = self.db.execute("INSERT INTO units (code, model, price_usd, created) VALUES (?, ?, ?, ?)",
                                  (f"{prefix}-{n:03d}", model, price, now()))
            return cur.lastrowid

    @staticmethod
    def _price(value) -> float:
        try:
            price = round(float(value), 2)
        except (TypeError, ValueError):
            price = 0
        if not 0 < price <= 1_000_000:
            raise ShopError("bad_price", "The price must be more than zero.")
        return price

    def update_unit(self, uid: int, data: dict) -> None:
        u = self.unit_by_id(uid)
        if not u:
            raise ShopError("no_unit", "No such unit.")
        cols = {"price_usd": self._price(data.get("price_usd", u["price_usd"]))}
        status = data.get("status", u["status"])
        if status not in UNIT_STATES:
            raise ShopError("bad_status", "Choose Draft, For sale or Sold.")
        cols["status"] = status
        cols["sold_at"] = u["sold_at"] or now() if status == "sold" else None
        for f, limit in UNIT_TEXT.items():
            v = " ".join(str(data.get(f, u[f]) or "").split())
            if len(v) > limit:
                raise ShopError("too_long", f"The {f.replace('_', ' ')} is too long.")
            cols[f] = v
        cols["cleaned"] = 1 if data.get("cleaned", u["cleaned"]) in (1, True, "1", "on", "yes") else 0
        if "extra" in data:
            extra = []
            for line in str(data["extra"]).splitlines():
                label, sep, value = line.partition(":")
                label, value = " ".join(label.split()), " ".join(value.split())
                if not line.strip():
                    continue
                if not sep or not label or not value:
                    raise ShopError("bad_extra", "Write each extra detail on its own line as Label: value.")
                if len(label) > 40 or len(value) > 200:
                    raise ShopError("too_long", "An extra detail is too long.")
                extra.append([label, value])
            if len(extra) > 20:
                raise ShopError("too_many", "A unit can have up to 20 extra details.")
            cols["extra"] = json.dumps(extra)
        sets = ", ".join(f"{k} = ?" for k in cols)
        self.db.execute(f"UPDATE units SET {sets} WHERE id = ?", (*cols.values(), uid))

    def delete_unit(self, uid: int) -> None:
        with self.lock:
            if self.db.execute("SELECT 1 FROM orders o JOIN order_units ou ON ou.order_id = o.id WHERE ou.unit_id = ? AND o.test = 0 LIMIT 1", (uid,)).fetchone():
                raise ShopError("has_orders", "This unit has an order, so it cannot be deleted. Set it to Draft instead.")
            u = self.unit_by_id(uid)
            if not u:
                return
            for name in json.loads(u["photos"]):
                self._remove_photo_file(name)
            self.db.execute("DELETE FROM units WHERE id = ?", (uid,))

    # ---- unit photos

    def add_photo(self, uid: int, data: bytes) -> str:
        if len(data) > MAX_PHOTO_BYTES:
            raise ShopError("photo_too_big", "That photo is too large.", 413)
        clean = clean_jpeg(data)
        with self.lock:
            u = self.unit_by_id(uid)
            if not u:
                raise ShopError("no_unit", "No such unit.")
            names = json.loads(u["photos"])
            if len(names) >= MAX_PHOTOS:
                raise ShopError("too_many", f"A unit can have up to {MAX_PHOTOS} photos.")
            name = secrets.token_hex(12) + ".jpg"
            with open(os.path.join(self.photo_dir, name), "wb") as f:
                f.write(clean)
            names.append(name)
            self.db.execute("UPDATE units SET photos = ? WHERE id = ?", (json.dumps(names), uid))
            return name

    def _remove_photo_file(self, name: str) -> None:
        try:
            os.remove(os.path.join(self.photo_dir, name))
        except OSError:
            pass

    def change_photos(self, uid: int, name: str, action: str) -> None:
        """action is "delete" or "first" (make this the photo shown on the card)."""
        with self.lock:
            u = self.unit_by_id(uid)
            names = json.loads(u["photos"]) if u else []
            if name not in names:
                raise ShopError("no_photo", "No such photo.")
            names.remove(name)
            if action == "first":
                names.insert(0, name)
            else:
                self._remove_photo_file(name)
            self.db.execute("UPDATE units SET photos = ? WHERE id = ?", (json.dumps(names), uid))

    def photo_path(self, name: str):
        """The file for a photo name, or None. Names are checked so nothing else on disk can be asked for."""
        if not isinstance(name, str) or not re.fullmatch(r"[0-9a-f]{24}\.jpg", name):
            return None
        path = os.path.join(self.photo_dir, name)
        return path if os.path.isfile(path) else None

    def unit_public(self, u, usd: float | None) -> dict:
        """What the storefront shows for one unit. No USD price."""
        out = {
            "code": u["code"], "model": u["model"], "model_name": MODELS[u["model"]],
            "state": "reserved" if self.unit_held(u["id"]) else "available",
            "hashrate": u["hashrate"], "hw_errors": u["hw_errors"], "noise": u["noise"], "cosmetic": u["cosmetic"],
            "cleaned": bool(u["cleaned"]), "extra": json.loads(u["extra"]),
            "photos": [f"/v1/photos/{n}" for n in json.loads(u["photos"])],
        }
        if usd:
            out["price_xbt"] = fmt_xbt(math.ceil(u["price_usd"] / usd * SATS))
        return out

    # ---- node and wallet

    def check_node(self) -> None:
        """Raises RpcError unless the node is on the BLAKE2b chain, synced, and the shop wallet is loaded."""
        info = self.rpc.call("getblockchaininfo")
        if info.get("chain") != "main":
            raise RpcError(-3, f"the node is on {info.get('chain')}, not mainnet")
        dep = self.rpc.call("getdeploymentinfo") or {}
        height = (dep.get("blake2b") or {}).get("height") or ((dep.get("deployments") or {}).get("blake2b") or {}).get("height")
        if height != BLAKE2B_HEIGHT:
            raise RpcError(-3, "the node does not follow the BLAKE2b chain")
        if info.get("initialblockdownload"):
            raise RpcError(-3, "the node is still syncing")
        if WALLET not in self.rpc.call("listwallets"):
            try:
                self.rpc.call("loadwallet", [WALLET, True])
            except RpcError as e:
                if e.code == -18:  # no such wallet yet
                    # name, disable_private_keys, blank, passphrase, avoid_reuse, descriptors, load_on_startup, external_signer
                    self.rpc.call("createwallet", [WALLET, True, True, "", True, True, True, False])
                elif "already load" not in str(e).lower():
                    raise

    def set_descriptor(self, text: str) -> str:
        """Takes an account public key (xpub) or a receive descriptor, checks it is watch-only, imports it."""
        text = text.strip()
        if re.fullmatch(r"[xt]pub[1-9A-HJ-NP-Za-km-z]{90,120}", text):
            text = f"wpkh({text}/0/*)"
        with self.lock:
            if self.db.execute("SELECT 1 FROM orders WHERE state IN ('waiting', 'seen') LIMIT 1").fetchone():
                raise ShopError("orders_open", "Wait until no order is waiting for payment before changing the wallet key.")
            try:
                self.check_node()
                info = self.rpc.call("getdescriptorinfo", [text])
            except RpcError as e:
                raise ShopError("bad_descriptor", f"The node did not accept that key: {e}") from None
            if info.get("hasprivatekeys"):
                raise ShopError("private_key", "That contains a private key. Paste the public key only. Nothing was saved.")
            if not info.get("isrange"):
                raise ShopError("bad_descriptor", "The key must be an account key that can make many addresses, ending in /0/*.")
            desc = info["descriptor"]
            res = self.rpc.call("importdescriptors", [[{"desc": desc, "active": False, "range": [0, IMPORT_RANGE],
                                                         "timestamp": "now", "internal": False}]], wallet=True, timeout=120)
            if not res or not res[0].get("success"):
                raise ShopError("bad_descriptor", "The node could not import that key.")
            self.set("descriptor", desc)
            return desc

    def _take_address(self, order_id: int) -> str:
        desc = self.get("descriptor")
        cooldown = now() - int(self.get("reuse_days")) * 86400
        row = self.db.execute(
            "SELECT id, address FROM addresses WHERE descriptor = ? AND ever_received = 0 AND released_at IS NOT NULL "
            "AND released_at < ? ORDER BY idx LIMIT 1", (desc, cooldown)).fetchone()
        if row:
            self.db.execute("UPDATE addresses SET order_id = ?, released_at = NULL WHERE id = ?", (order_id, row["id"]))
            return row["address"]
        nxt = self.db.execute("SELECT COALESCE(MAX(idx), -1) + 1 AS n FROM addresses WHERE descriptor = ?", (desc,)).fetchone()["n"]
        if nxt > IMPORT_RANGE:
            raise ShopError("addresses_used_up", "Ordering is paused. The shop needs attention from its owner.", 503)
        addr = self.rpc.call("deriveaddresses", [desc, [nxt, nxt]])[0]
        self.db.execute("INSERT INTO addresses (descriptor, idx, address, order_id) VALUES (?, ?, ?, ?)", (desc, nxt, addr, order_id))
        return addr

    # ---- public status

    def open_reason(self) -> str:
        """Empty when orders can be taken, otherwise a short machine word saying why not."""
        if self.get("paused"):
            return "paused"
        if not self.get("descriptor"):
            return "not_set_up"
        if now() - self.node_ok_at > 180:
            return "node_unavailable"
        try:
            self.price.usd()
        except ShopError:
            return "price_unavailable"
        return ""

    def status(self) -> dict:
        reason = self.open_reason()
        usd = None
        if not reason:
            try:
                usd = self.price.usd()
            except ShopError:
                pass
        units = [self.unit_public(u, usd) for u in self.units("status = 'for_sale'")]
        # Kept for the earlier storefront: a count and a lowest price for each model.
        models = {}
        for m, title in MODELS.items():
            mine = [u for u in units if u["model"] == m and u["state"] == "available"]
            entry = {"name": title, "available": len(mine)}
            prices = sorted(u["price_xbt"] for u in mine if u.get("price_xbt"))
            if prices:
                entry["price_xbt"] = prices[0]
            models[m] = entry
        out = {"open": not reason, "reason": reason, "units": units, "models": models, "max_per_order": MAX_UNITS,
               "countries": self.get("countries"), "lock_minutes": int(self.get("lock_minutes")), "now": now()}
        f = self.offer()
        if f:
            out["offer"] = {"source": f["source"], "percent": f["percent"], "units": MAX_UNITS, "starts": f["starts"], "ends": f["ends"]}
        return out

    # ---- orders

    def _wanted(self, data: dict, test: bool) -> list:
        """The one or two units a buyer asked for."""
        codes = data.get("units") if data.get("units") is not None else [data.get("unit")]
        if not isinstance(codes, list) or not 1 <= len(codes) <= MAX_UNITS:
            raise ShopError("bad_units", f"An order can hold one or {MAX_UNITS} machines.")
        found = []
        for code in codes:
            u = self.unit_by_code(code)
            if not u or (u["status"] != "for_sale" and not test):
                raise ShopError("no_unit", f"Unit {u['code']} is no longer for sale." if u and len(codes) > 1 else "That machine is no longer for sale.", 409)
            found.append(u)
        if len({u["id"] for u in found}) != len(found):
            raise ShopError("bad_units", "Pick two different machines.")
        return found

    def create_order(self, data: dict, test: bool = False, try_offer: bool = False) -> dict:
        """`try_offer` is for the owner's own test orders: it takes the offer off whatever the date or the link."""
        if not isinstance(data, dict):
            raise ShopError("bad_request", "The order could not be read.")
        if data.get("website"):  # a field real buyers never see or fill
            raise ShopError("bad_request", "The order could not be read.")
        units = self._wanted(data, test)
        clean = {}
        for f, limit in LIMITS.items():
            v = data.get(f) or ""
            if not isinstance(v, str):
                raise ShopError("bad_field", "One of the fields could not be read.")
            v = " ".join(v.split())
            if len(v) > limit or any(ord(c) < 32 for c in v):
                raise ShopError("bad_field", f"The {f.replace('_', ' ')} is too long.")
            clean[f] = v
        for f, label in (("name", "name"), ("line1", "street address"), ("city", "city"), ("postal", "postal code"), ("email", "email")):
            if not clean[f]:
                raise ShopError("missing_field", f"Enter your {label}.")
        if not EMAIL_RE.match(clean["email"]):
            raise ShopError("bad_email", "Enter a valid email address.")
        country = str(data.get("country") or "").upper()[:2]
        if country not in self.get("countries"):
            raise ShopError("bad_country", "We do not ship to that country yet.")
        clean["country"] = country
        if clean["refund_address"]:
            try:
                ok = self.rpc.call("validateaddress", [clean["refund_address"]]).get("isvalid")
            except RpcError:
                ok = False
            if not ok:
                raise ShopError("bad_refund_address", "The refund address is not a valid XBT address.")

        with self.lock:
            reason = self.open_reason()
            if reason and not (test and reason == "paused"):
                raise ShopError(reason, "Ordering is paused right now.", 503)
            cutoff = now() - 3600
            self._created = [t for t in self._created if t > cutoff]
            if not test and len(self._created) >= int(self.get("hourly_order_cap")):
                raise ShopError("busy", "The shop is busy. Try again in a little while.", 429)
            units = [self.unit_by_id(u["id"]) for u in units]  # read again now that nothing else can change them
            for u in units:
                if not test and (not u or u["status"] != "for_sale" or self.unit_held(u["id"])):
                    raise ShopError("sold_out", f"Someone else is buying unit {u['code']} right now." if u and len(units) > 1
                                    else "Someone else is buying that machine right now.", 409)
            pct = self.get("offer")["percent"] if try_offer and test and len(units) == MAX_UNITS else self.offer_percent(len(units), data.get("offer"))
            if data.get("discount") is not None and data["discount"] != pct:
                # The buyer was shown another total, for example because the offer ended while the form was open.
                raise ShopError("offer_changed", "The offer has changed since this page opened. Check the new total, then continue.", 409)
            usd = self.price.usd()
            # Each machine is rounded up exactly as its price is shown in the shop, then the discount comes off the sum.
            full = [math.ceil(float(u["price_usd"]) / usd * SATS) for u in units]
            sats = -(-sum(full) * (100 - pct) // 100)
            peg = round(sum(float(u["price_usd"]) for u in units) * (100 - pct) / 100, 2)
            token = secrets.token_urlsafe(24)
            t = now()
            self.db.execute("BEGIN IMMEDIATE")
            try:
                oid = self.db.execute(
                    "INSERT INTO orders (token, created, expires, state, model, qty, amount_sats, rate_usd, peg_usd, address, "
                    "name, line1, line2, city, region, postal, country, email, refund_address, test, unit_id, unit_code, discount_pct, offer) "
                    "VALUES (?, ?, ?, 'waiting', ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (token, t, t + int(self.get("lock_minutes")) * 60, units[0]["model"], len(units), sats, usd, peg,
                     clean["name"], clean["line1"], clean["line2"], clean["city"], clean["region"], clean["postal"],
                     clean["country"], clean["email"], clean["refund_address"], 1 if test else 0, units[0]["id"], units[0]["code"],
                     pct, self.get("offer")["source"] if pct else "")).lastrowid
                for u, f in zip(units, full):
                    self.db.execute("INSERT INTO order_units (order_id, unit_id, unit_code, model, price_usd, full_sats) VALUES (?, ?, ?, ?, ?, ?)",
                                    (oid, u["id"], u["code"], u["model"], float(u["price_usd"]), f))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            try:
                addr = self._take_address(oid)
            except (RpcError, ShopError):
                self.db.execute("DELETE FROM order_units WHERE order_id = ?", (oid,))
                self.db.execute("DELETE FROM orders WHERE id = ?", (oid,))
                raise ShopError("node_unavailable", "Ordering is paused right now.", 503) from None
            self.db.execute("UPDATE orders SET address = ? WHERE id = ?", (addr, oid))
            self._created.append(t)
            visit = "" if test else self.visits.known(data.get("visit"))
            if visit:
                self.db.execute("UPDATE orders SET visit = ? WHERE id = ?", (visit, oid))
                self.visits.reach(visit, visits.ORDERED)
            order = self.order_by_id(oid)
        self.send_order_email(order, "created")
        self.notify_owner(order, "new")
        return self.public_view(order)

    def order_by_id(self, oid: int):
        return self.db.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()

    def order_by_token(self, token: str):
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", token):
            return None
        return self.db.execute("SELECT * FROM orders WHERE token = ?", (token,)).fetchone()

    def public_view(self, o) -> dict:
        """What a buyer holding the private link may see. No name, address or email."""
        units = self.order_units(o)
        return {
            "units": [{"code": u["unit_code"], "model_name": MODELS.get(u["model"], u["model"])} for u in units],
            "discount_percent": o["discount_pct"], "full_xbt": fmt_xbt(sum(u["full_sats"] for u in units) or o["amount_sats"]),
            "token": o["token"], "state": o["state"], "reason": o["reason"] if o["state"] == "attention" else "",
            "model": o["model"], "model_name": MODELS.get(o["model"], o["model"]), "qty": o["qty"], "unit": o["unit_code"],
            "amount_xbt": fmt_xbt(o["amount_sats"]), "address": o["address"], "created": o["created"],
            "expires": o["expires"], "received_xbt": fmt_xbt(o["seen_sats"]), "confirmations": o["confirmations"],
            "confirmations_needed": int(self.get("confirmations")), "tracking": o["tracking"], "now": now(),
        }

    def _set_state(self, o, state: str, reason: str = "", **extra) -> None:
        cols = {"state": state, "reason": reason, **extra}
        if o["visit"] and state in ("paid", "expired", "cancelled", "refunded"):
            # The order is over for counting purposes: mark the visit if it was paid, then cut the tie between the two.
            if state == "paid":
                self.visits.reach(o["visit"], visits.PAID)
            cols["visit"] = ""
        sets = ", ".join(f"{k} = ?" for k in cols)
        self.db.execute(f"UPDATE orders SET {sets} WHERE id = ?", (*cols.values(), o["id"]))

    def tick(self) -> None:
        """One pass of the payment watcher. Safe to call as often as wanted."""
        try:
            self.check_node()
            if not self.get("descriptor"):
                self.node_ok_at, self.node_error = now(), ""
                return
            need = int(self.get("confirmations"))
            # Every payment the shop wallet has received, by address. listsinceblock is used because it reports
            # all of the wallet's addresses; listreceivedbyaddress leaves out any the node did not hand out itself.
            # blockhash, target_confirmations, include_watchonly, include_removed, include_change
            history = self.rpc.call("listsinceblock", [None, 1, True, True, True], wallet=True, timeout=120)
            received: dict[str, dict] = {}
            for e in history.get("transactions") or []:
                n = int(e.get("confirmations", 0))
                if e.get("category") != "receive" or not e.get("address") or n < 0:
                    continue  # n below zero: the transaction was replaced or dropped
                r = received.setdefault(e["address"], {"seen": 0, "conf": 0, "txids": [], "min": None})
                sats = to_sats(e["amount"])
                r["seen"] += sats
                if n >= need:
                    r["conf"] += sats
                if e["txid"] not in r["txids"]:
                    r["txids"].append(e["txid"])
                r["min"] = n if r["min"] is None else min(r["min"], n)
            self.node_ok_at, self.node_error = now(), ""
        except RpcError as e:
            self.node_error = str(e)
            return

        events = []
        with self.lock:
            rows = self.db.execute(
                "SELECT o.* FROM orders o WHERE o.state IN ('waiting', 'seen') OR (o.state = 'attention' AND o.reason = 'underpaid') "
                "OR (o.state = 'expired' AND EXISTS (SELECT 1 FROM addresses a WHERE a.order_id = o.id AND a.address = o.address))").fetchall()
            for o in rows:
                r = received.get(o["address"])
                seen_sats = r["seen"] if r else 0
                conf_sats = r["conf"] if r else 0
                txids = r["txids"][:20] if r else []
                confirmations = r["min"] if r else 0
                if seen_sats:
                    self.db.execute("UPDATE addresses SET ever_received = 1 WHERE address = ?", (o["address"],))
                self.db.execute("UPDATE orders SET seen_sats = ?, conf_sats = ?, confirmations = ?, txids = ? WHERE id = ?",
                                (seen_sats, conf_sats, confirmations, ",".join(txids), o["id"]))
                state, t = o["state"], now()

                if state == "expired":
                    if seen_sats:
                        self._set_state(o, "attention", "late", first_seen=t)
                        events.append((o["id"], "attention"))
                    continue
                if conf_sats >= o["amount_sats"]:
                    if not o["test"]:
                        self.db.execute("UPDATE units SET status = 'sold', sold_at = ? WHERE id IN (SELECT unit_id FROM order_units WHERE order_id = ?)", (t, o["id"]))
                    note = o["note"]
                    if conf_sats > o["amount_sats"]:
                        note = (note + " " if note else "") + f"Overpaid by {fmt_xbt(conf_sats - o['amount_sats'])} XBT."
                    self._set_state(o, "paid", "", paid_at=t, note=note, first_seen=o["first_seen"] or t)
                    events.append((o["id"], "paid"))
                elif state == "waiting":
                    if seen_sats:
                        self._set_state(o, "seen", "", first_seen=t)
                    elif t > o["expires"]:
                        self._set_state(o, "expired", "", closed_at=t)
                        self.db.execute("UPDATE addresses SET released_at = ? WHERE order_id = ? AND address = ?", (t, o["id"], o["address"]))
                elif state == "seen":
                    if not seen_sats:  # the transaction was dropped or replaced
                        if t > o["expires"]:
                            self._set_state(o, "expired", "", closed_at=t)
                            self.db.execute("UPDATE addresses SET released_at = ? WHERE order_id = ? AND address = ?", (t, o["id"], o["address"]))
                        else:
                            self._set_state(o, "waiting", "")
                    elif conf_sats and conf_sats == seen_sats:  # fully confirmed and still short
                        self._set_state(o, "attention", "underpaid")
                        events.append((o["id"], "attention"))
        for oid, kind in events:
            o = self.order_by_id(oid)
            if kind == "paid":
                self.send_order_email(o, "paid")
            self.notify_owner(o, kind)

    # ---- owner actions

    def mark_shipped(self, oid: int, tracking: str) -> None:
        o = self.order_by_id(oid)
        if not o or o["state"] != "paid":
            raise ShopError("bad_state", "Only a paid order can be marked shipped.")
        tracking = " ".join(str(tracking).split())[:120]
        self._set_state(o, "shipped", "", shipped_at=now(), tracking=tracking)
        self.send_order_email(self.order_by_id(oid), "shipped")

    def cancel(self, oid: int) -> None:
        o = self.order_by_id(oid)
        if not o or o["state"] in ("shipped", "cancelled", "refunded"):
            raise ShopError("bad_state", "That order cannot be cancelled.")
        with self.lock:
            if o["state"] == "paid" and not o["test"]:
                # Its machines come off Sold, as drafts, so the owner decides whether to list them again.
                self.db.execute("UPDATE units SET status = 'draft', sold_at = NULL WHERE id IN (SELECT unit_id FROM order_units WHERE order_id = ?)", (o["id"],))
            self._set_state(o, "cancelled", "", closed_at=now())
            if not o["seen_sats"]:
                self.db.execute("UPDATE addresses SET released_at = ? WHERE order_id = ? AND address = ?", (now(), oid, o["address"]))

    def mark_refunded(self, oid: int, note: str) -> None:
        o = self.order_by_id(oid)
        if not o:
            raise ShopError("bad_state", "No such order.")
        with self.lock:
            if o["state"] == "paid" and not o["test"]:
                # Its machines come off Sold, as drafts, so the owner decides whether to list them again.
                self.db.execute("UPDATE units SET status = 'draft', sold_at = NULL WHERE id IN (SELECT unit_id FROM order_units WHERE order_id = ?)", (o["id"],))
            self._set_state(o, "refunded", "", closed_at=now(), note=(o["note"] + " " if o["note"] else "") + "Refunded. " + str(note)[:300])

    def set_note(self, oid: int, note: str) -> None:
        self.db.execute("UPDATE orders SET note = ? WHERE id = ?", (str(note)[:1000], oid))

    def purge_personal(self) -> int:
        """Removes buyers' personal details once they are no longer needed. Returns how many orders were cleaned."""
        t = now()
        keep = int(self.get("retention_days")) * 86400
        sets = ", ".join(f"{f} = NULL" for f in PERSONAL)
        cur = self.db.execute(
            f"UPDATE orders SET {sets}, purged = 1 WHERE purged = 0 AND ("
            "(state = 'shipped' AND shipped_at < ?) OR (state IN ('expired', 'cancelled', 'refunded') AND closed_at < ?))",
            (t - keep, t - 7 * 86400))
        # Finished and abandoned emails are forgotten on the same schedule.
        self.db.execute("DELETE FROM outbox WHERE created < ? AND (sent_at IS NOT NULL OR next_try IS NULL)", (t - keep,))
        self.db.execute("DELETE FROM notices WHERE created < ?", (t - keep,))
        self.visits.forget_old()
        return cur.rowcount

    def summary(self) -> dict:
        count = lambda where: self.db.execute(f"SELECT COUNT(*) AS n FROM orders WHERE {where}").fetchone()["n"]
        return {"node_error": self.node_error if now() - self.node_ok_at > 180 else "", "reason": self.open_reason(),
                "to_ship": count("state = 'paid' AND test = 0"), "attention": count("state = 'attention'"),
                "waiting": count("state IN ('waiting', 'seen')"), "alert_problem": self.alert_problem(),
                "for_sale": self.db.execute("SELECT COUNT(*) AS n FROM units WHERE status = 'for_sale'").fetchone()["n"],
                "mail_retrying": self.db.execute("SELECT COUNT(*) AS n FROM outbox WHERE sent_at IS NULL AND next_try IS NOT NULL AND attempts > 0").fetchone()["n"],
                "mail_failed": self.db.execute("SELECT COUNT(*) AS n FROM outbox WHERE sent_at IS NULL AND next_try IS NULL").fetchone()["n"]}

    # ---- email

    def mail_ready(self) -> bool:
        cfg = self.get("smtp")
        return bool(self.get("mail_hook").get("url") or (cfg.get("host") and cfg.get("from")))

    def _send_mail(self, to: str, subject: str, body: str, html: str = "") -> None:
        """Sends through the Google Apps Script web address when one is set, otherwise through the mail server."""
        hook = self.get("mail_hook")
        if hook.get("url"):
            return self._hook_send(hook, to, subject, body, html)
        return self._smtp_send(to, subject, body, html)

    def _hook_send(self, hook: dict, to: str, subject: str, body: str, html: str = "") -> None:
        # An ordinary HTTPS request, for servers whose provider blocks the mail ports.
        data = json.dumps({"secret": hook.get("secret", ""), "to": to, "subject": subject, "body": body,
                           "html": html, "name": self.get("shop_name")}).encode()
        req = urllib.request.Request(hook["url"], data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read(4096)
        try:
            ok = json.loads(raw).get("ok")
        except ValueError:
            ok = False
        if not ok:
            raise RuntimeError("the mail script did not accept the message")

    def mail_script(self) -> str:
        """The Google Apps Script to paste, with this shop's own secret already in it."""
        hook = dict(self.get("mail_hook"))
        if not hook.get("secret"):
            hook["secret"] = secrets.token_urlsafe(32)
            self.set("mail_hook", hook)
        return MAIL_SCRIPT.replace("SECRET_GOES_HERE", hook["secret"])

    def _smtp_send(self, to: str, subject: str, body: str, html: str = "") -> None:
        cfg = self.get("smtp")
        if not cfg.get("host") or not cfg.get("from"):
            return
        msg = EmailMessage()
        msg["From"] = f"{self.get('shop_name')} <{cfg['from']}>"
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)
        if html:
            msg.add_alternative(html, subtype="html")
        ctx = ssl.create_default_context()
        port = int(cfg.get("port") or 465)
        # The name given to the mail server is the shop's public domain, never this server's own name.
        # Google's relay expects a real domain here.
        hello = self.get("site_url").split("://", 1)[-1].split("/", 1)[0] or "shop.invalid"
        if port == 465:
            server = smtplib.SMTP_SSL(cfg["host"], port, local_hostname=hello, timeout=30, context=ctx)
        else:
            server = smtplib.SMTP(cfg["host"], port, local_hostname=hello, timeout=30)
            server.starttls(context=ctx)
        with server:
            if cfg.get("user"):
                server.login(cfg["user"], cfg.get("password", ""))
            server.send_message(msg)

    def _send_async(self, to: str, subject: str, body: str, html: str = "", order_id=None, kind: str = "") -> None:
        """Puts an email in the outbox and starts sending. An email that fails is tried again later, so one bad
        moment at the mail service cannot lose it."""
        if self.mailer == self._send_mail and not self.mail_ready():
            return
        with self.lock:
            self.db.execute("INSERT INTO outbox (order_id, kind, to_addr, subject, body, html, created, next_try) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (order_id, kind, to, subject, body, html, now(), now()))
        self.flush_mail_async()

    def flush_mail_async(self) -> None:
        def run():
            try:
                self.flush_mail()
            except sqlite3.Error:  # the service is shutting down
                pass
        threading.Thread(target=run, daemon=True).start()

    def flush_mail(self) -> int:
        """Sends every email that is due. Only one sender runs at a time. Returns how many went out."""
        if not self._mail_busy.acquire(blocking=False):
            return 0
        sent = 0
        try:
            tried = set()
            while True:
                with self.lock:
                    rows = self.db.execute("SELECT * FROM outbox WHERE sent_at IS NULL AND next_try IS NOT NULL AND next_try <= ? ORDER BY id", (now(),)).fetchall()
                    m = next((r for r in rows if r["id"] not in tried), None)
                if not m:
                    return sent
                tried.add(m["id"])
                try:
                    self.mailer(m["to_addr"], m["subject"], m["body"], m["html"] or "")
                    error = ""
                except Exception as e:  # mail trouble must never stop an order
                    error = mail_error(e)
                with self.lock:
                    if not error:
                        sent += 1
                        # The text is dropped once it is on its way: only the fact that it was sent is kept.
                        self.db.execute("UPDATE outbox SET sent_at = ?, attempts = attempts + 1, error = '', to_addr = NULL, body = NULL, html = NULL WHERE id = ?",
                                        (now(), m["id"]))
                    else:
                        n = m["attempts"] + 1
                        again = now() + MAIL_RETRY[n - 1] if n <= len(MAIL_RETRY) else None
                        if again is None:
                            self.db.execute("UPDATE outbox SET attempts = ?, next_try = NULL, error = ?, to_addr = NULL, body = NULL, html = NULL WHERE id = ?",
                                            (n, error, m["id"]))
                        else:
                            self.db.execute("UPDATE outbox SET attempts = ?, next_try = ?, error = ? WHERE id = ?", (n, again, error, m["id"]))
                        print(f"email not sent (try {n}): {error}" + ("" if again else ", giving up"), flush=True)
        finally:
            self._mail_busy.release()

    def mail_log(self, order_id: int) -> list:
        return self.db.execute("SELECT id, kind, created, attempts, next_try, sent_at, error FROM outbox WHERE order_id = ? ORDER BY id", (order_id,)).fetchall()

    def send_order_email(self, o, kind: str) -> None:
        if not o or not o["email"]:
            return
        shop, link = self.get("shop_name"), f"{self.get('site_url')}/order/?id={o['token']}"
        item = self.item_text(o)
        off = f"Discount: {o['discount_pct']}% off, already taken off this amount\n" if o["discount_pct"] else ""
        if kind == "created":
            subject = f"Your order at {shop}: payment details"
            body = (f"Thanks for your order.\n\nItem: {item}\nAmount to pay: {fmt_xbt(o['amount_sats'])} XBT\n{off}"
                    f"Pay to this address: {o['address']}\n\nThis price is held for {self.get('lock_minutes')} minutes. "
                    f"Send the exact amount in one payment.\n\nFollow your order here:\n{link}\n\n"
                    "Keep that link private. Anyone who has it can see the status of this order.\n")
        elif kind == "paid":
            subject = f"Payment received at {shop}"
            body = f"Your payment is confirmed.\n\nItem: {item}\nWe will email you again when it ships.\n\nOrder status:\n{link}\n"
        elif kind == "shipped":
            subject = f"Your order from {shop} has shipped"
            body = f"Your order is on its way.\n\nItem: {item}\nTracking: {o['tracking'] or 'not provided'}\n\nOrder status:\n{link}\n"
        else:
            return
        self._send_async(o["email"], subject, body, self.order_email_html(o, kind, link), order_id=o["id"], kind=kind)

    def order_email_html(self, o, kind: str, link: str) -> str:
        """The same message, styled like the order page. Plain tables and inline styles, as email programs need."""
        x = _html.escape
        shop, site = x(self.get("shop_name")), self.get("site_url")
        red, ink, muted, line, soft = "#9B091C", "#1C1B1A", "#55524E", "#D9D6D1", "#F6F5F3"
        font = "font-family:Helvetica,Arial,sans-serif;"
        units = self.order_units(o)
        amount = fmt_xbt(o["amount_sats"])
        title, lede, at = {
            "created": ("Your order", "Send your payment to finish this order.", 0),
            "paid": ("Payment confirmed", "Thank you. We will email you again when your order ships.", 2),
            "shipped": ("Your order has shipped", "Your order is on its way.", 3),
        }[kind]

        foot = ("Your order page updates by itself and shows a QR code for the address." if kind == "created"
                else "Your order page always shows the latest status.")
        pay = ""
        if kind == "created":
            pay = f"""<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:2px solid {ink};border-radius:10px;margin:0 0 20px">
<tr><td style="padding:20px 22px;{font}">
<p style="margin:0;font-size:14px;color:{muted}">Send exactly</p>
<p style="margin:4px 0 14px;font-size:26px;line-height:1.2;font-weight:800;color:{ink}">{amount} XBT</p>
<p style="margin:0;font-size:14px;color:{muted}">To this address</p>
<p style="margin:4px 0 14px;font-family:Menlo,Consolas,monospace;font-size:14px;color:{ink};word-break:break-all">{x(o['address'])}</p>
<p style="margin:0;font-size:15px;font-weight:700;color:{red}">Price held for {int(self.get('lock_minutes'))} minutes from when you ordered</p>
</td></tr></table>
<ul style="margin:0 0 20px;padding:0 0 0 20px;{font}font-size:15px;line-height:1.6;color:{ink}">
<li>Send XBT only. That is Bitcoin on the BLAKE2b chain.</li>
<li>Send the full amount in one payment.</li>
<li>A very low network fee can delay your order. Your price stays locked once the payment is seen.</li>
</ul>"""

        steps = ""
        for i, name in enumerate(("Waiting for payment", "Payment seen", "Paid", "Shipped")):
            color = red if i == at else ink if i < at else line
            text = ink if i <= at else muted
            weight = "700" if i == at else "400"
            steps += (f'<td width="25%" valign="top" style="padding:0 3px"><div style="border-top:5px solid {color};padding-top:8px;'
                      f'{font}font-size:13px;line-height:1.3;color:{text};font-weight:{weight}">{name}</div></td>')

        rows = [("Item" if len(units) < 2 else f"Item {i + 1}", x(f"{MODELS.get(u['model'], u['model'])}, unit {u['unit_code']}")) for i, u in enumerate(units)] or [("Item", x(self.item_text(o)))]
        if o["discount_pct"]:
            rows += [("Price before discount", f"{fmt_xbt(sum(u['full_sats'] for u in units))} XBT"), ("Discount", f"{o['discount_pct']}% off")]
        rows.append(("Amount", f"{amount} XBT"))
        if kind == "shipped":
            rows.append(("Tracking", x(o["tracking"] or "Not provided")))
        facts = "".join(
            f'<tr><td style="padding:10px 0;border-bottom:1px solid {line};{font}font-size:15px;color:{muted}">{k}</td>'
            f'<td align="right" style="padding:10px 0;border-bottom:1px solid {line};{font}font-size:15px;font-weight:600;color:{ink}">{v}</td></tr>'
            for k, v in rows)

        return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{x(title)}</title></head>
<body style="margin:0;padding:0;background:{soft}">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{soft}"><tr><td align="center" style="padding:0 12px 24px">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="width:100%;max-width:600px;background:#FFFFFF">
<tr><td style="background:{red};padding:9px 16px;text-align:center;{font}font-size:14px;font-weight:600;color:#FFFFFF">Every order is paid in XBT.</td></tr>
<tr><td style="padding:14px 28px;border-bottom:1px solid {line}"><a href="{x(site)}" style="text-decoration:none"><img src="{x(site)}/assets/img/hashrate-reserve-2.jpeg" width="190" alt="{shop}" style="display:block;border:0;width:190px;height:auto;{font}font-size:18px;font-weight:700;color:{ink}"></a></td></tr>
<tr><td style="padding:28px 28px 8px;{font}">
<h1 style="margin:0 0 8px;font-size:32px;line-height:1.1;font-weight:800;color:{ink}">{x(title)}</h1>
<p style="margin:0 0 20px;font-size:17px;line-height:1.5;color:{muted}">{x(lede)}</p>
{pay}
<table role="presentation" cellpadding="0" cellspacing="0" style="margin:0 0 24px"><tr><td style="background:{red};border-radius:6px"><a href="{x(link)}" style="display:inline-block;padding:13px 22px;{font}font-size:16px;font-weight:700;color:#FFFFFF;text-decoration:none">Open your order page</a></td></tr></table>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 18px"><tr>{steps}</tr></table>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 18px">{facts}</table>
<p style="margin:0 0 24px;font-size:14px;line-height:1.5;color:{muted}">{foot} Keep its link private: anyone who has it can see the status of this order.</p>
</td></tr>
<tr><td style="background:{ink};padding:20px 28px;{font}font-size:14px;line-height:1.5;color:#ECEBE8"><strong style="color:#FFFFFF">{shop}</strong><br>Mining machines for Bitcoin on BLAKE2b, paid in XBT.</td></tr>
</table></td></tr></table></body></html>"""

    # ---- alerts to the owner

    def alert_addresses(self) -> list:
        """Where order alerts go: the alert addresses if any are set, or else the shop's own address."""
        own = (self.get("smtp") or {}).get("from")
        return list(self.get("alert_to") or []) or ([own] if own else [])

    def alert_problem(self) -> str:
        """Why no alert email would reach the owner right now, or an empty string when all is well."""
        if not self.mail_ready():
            return "No email method is set up, so no order alerts are emailed to you."
        if not self.alert_addresses():
            return "No alert address is set, so no order alerts are emailed to you."
        return ""

    def notify_owner(self, o, kind: str) -> None:
        """Tells the owner about an order in two ways: an email, and a notice for the StartOS notifications panel.
        Neither one holds the buyer's name, address or email."""
        if not o:
            return
        level, title, lede, todo = {
            "new": ("info", "New order placed", "A buyer has placed an order and has the payment details. It is not paid yet.",
                    f"Nothing to do yet. The price is held for {int(self.get('lock_minutes'))} minutes, and you get another alert when it is paid."),
            "paid": ("success", "Paid order ready to ship", "The payment is confirmed.",
                     "Pack it, ship it, then open the order in Admin and add the tracking number."),
            "attention": ("warning", "Order needs attention",
                          "The payment arrived after the order had expired." if o["reason"] == "late"
                          else "The confirmed payment is less than the amount due.",
                          "Open the order in Admin and decide what to do with it."),
        }[kind]
        if o["test"]:
            title = f"Test: {title[0].lower()}{title[1:]}"
        rows = [("Order", f"#{o['id']}"), ("Item", self.item_text(o)), ("Amount", f"{fmt_xbt(o['amount_sats'])} XBT")]
        if o["discount_pct"]:
            rows.append(("Discount", f"{o['discount_pct']}% off, already taken off"))
        if kind == "attention":
            rows.append(("Received", f"{fmt_xbt(o['seen_sats'])} XBT"))
        self._alert(level, title, lede, rows, todo, o["id"], f"owner_{kind}")

    def test_alert(self) -> None:
        self._alert("info", "Test alert", "This is how you will hear about orders.",
                    [("Email", "works, if you are reading this in your inbox"), ("StartOS", "shows the same alert under Notifications")],
                    "Nothing to do.", None, "owner_test")

    def _alert(self, level: str, title: str, lede: str, rows: list, todo: str, order_id, kind: str) -> None:
        facts = ", ".join(v for k, v in rows if k in ("Item", "Amount", "Received"))
        with self.lock:
            self.db.execute("INSERT INTO notices (order_id, level, title, message, created) VALUES (?, ?, ?, ?, ?)",
                            (order_id, level, f"{title} (#{order_id})" if order_id else title,
                             f"{facts}. {lede} {todo}" if facts else f"{lede} {todo}", now()))
        subject = f"{title}: {dict(rows)['Item']}" if order_id else f"{title} from {self.get('shop_name')}"
        body = f"{lede}\n\n" + "\n".join(f"{k}: {v}" for k, v in rows) + f"\n\n{todo}\n"
        page = self._alert_html(title, lede, rows, todo)
        for to in self.alert_addresses():
            self._send_async(to, subject, body, page, order_id=order_id, kind=kind)

    def _alert_html(self, title: str, lede: str, rows: list, todo: str) -> str:
        x = _html.escape
        font = "font-family:Helvetica,Arial,sans-serif;"
        facts = "".join(
            f'<tr><td style="padding:10px 0;border-bottom:1px solid #D9D6D1;{font}font-size:15px;color:#55524E">{x(k)}</td>'
            f'<td align="right" style="padding:10px 0;border-bottom:1px solid #D9D6D1;{font}font-size:15px;font-weight:600;color:#1C1B1A">{x(v)}</td></tr>'
            for k, v in rows)
        return (f'<!DOCTYPE html><html><body style="margin:0;padding:24px 12px;background:#F6F5F3">'
                f'<table role="presentation" align="center" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#FFFFFF;border-top:5px solid #9B091C">'
                f'<tr><td style="padding:24px 26px;{font}"><p style="margin:0 0 4px;font-size:14px;color:#55524E">{x(self.get("shop_name"))} order alert</p>'
                f'<h1 style="margin:0 0 8px;font-size:26px;line-height:1.2;color:#1C1B1A">{x(title)}</h1>'
                f'<p style="margin:0 0 16px;font-size:16px;line-height:1.5;color:#55524E">{x(lede)}</p>'
                f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{facts}</table>'
                f'<p style="margin:18px 0 0;font-size:16px;line-height:1.5;color:#1C1B1A"><b>What to do:</b> {x(todo)}</p>'
                f'</td></tr></table></body></html>')

    def notices(self) -> list:
        """Alerts StartOS has not shown yet, oldest first."""
        rows = self.db.execute("SELECT id, level, title, message FROM notices WHERE posted_at IS NULL ORDER BY id LIMIT 20").fetchall()
        return [dict(r) for r in rows]

    def notice_posted(self, notice_id: int) -> None:
        self.db.execute("UPDATE notices SET posted_at = ? WHERE id = ? AND posted_at IS NULL", (now(), notice_id))


# Seconds to wait before each further try of an email that failed: about a day in all, then it is given up.
MAIL_RETRY = [20, 60, 180, 600, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600]


def mail_error(e: Exception) -> str:
    """A short, safe description of why an email failed. Never includes the script address or its secret."""
    if isinstance(e, urllib.error.HTTPError):
        return f"the mail service answered HTTP {e.code}"
    if isinstance(e, (TimeoutError, socket.timeout)):
        return "the mail service did not answer in time"
    if isinstance(e, urllib.error.URLError):
        return f"the mail service could not be reached ({type(e.reason).__name__})"
    return f"{type(e).__name__}: {str(e)[:120]}"


MAIL_SCRIPT = """// Hashrate Reserve order emails. Paste this whole script into a new Google Apps Script project.
var SECRET = 'SECRET_GOES_HERE';

function doPost(e) {
  try {
    var d = JSON.parse(e.postData.contents);
    if (d.secret !== SECRET) return answer(false);
    var options = { name: d.name };
    if (d.html) options.htmlBody = d.html;
    GmailApp.sendEmail(d.to, d.subject, d.body, options);
    return answer(true);
  } catch (err) {
    return answer(false);
  }
}

function answer(ok) {
  return ContentService.createTextOutput(JSON.stringify({ ok: ok })).setMimeType(ContentService.MimeType.JSON);
}
"""


# ------------------------------------------------------------------------------------- admin password

def hash_password(password: str, salt: bytes | None = None, rounds: int = 300_000) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    return f"pbkdf2${rounds}${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, rounds, salt, digest = stored.split("$")
        got = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds)).hex()
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(got, digest)


def auth_path(data_dir: str) -> str:
    return os.path.join(data_dir, "auth.json")


def save_password(data_dir: str, password: str) -> None:
    os.makedirs(data_dir, exist_ok=True)
    tmp = auth_path(data_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"hash": hash_password(password), "changed": now()}, f)
    os.replace(tmp, auth_path(data_dir))


def load_password_hash(data_dir: str) -> str:
    try:
        with open(auth_path(data_dir), "r", encoding="utf-8") as f:
            return json.load(f).get("hash", "")
    except (OSError, ValueError):
        return ""

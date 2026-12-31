"""Tests for the payment service, run against a simulated node and price feed.

Run from the service folder:  python3 -m unittest discover -s tests -v
"""
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from hrpay import core
from hrpay.core import NodeRpc, RpcError, Shop, ShopError, check_password, clean_jpeg, hash_password
from hrpay.web import make_servers

ORIGIN = "https://hashrate-reserve.shop"
BROWSER = "Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) AppleWebKit/605.1.15 Version/19.0 Mobile/15E148 Safari/604.1"
XPUB = "xpub" + "6CUGRUonZSQ4TWtTMmzXdrXDtypWKiKrhko4egpiMZbpiaQL2jkwSB1icqYh2cfDfVxdx4df189oLKnC5fSwqPfgyP3hooxujYzAu3fDVmz"
BUYER = {"unit": "KD-001", "name": "Pat Buyer", "line1": "1 Main St", "city": "Springfield",
         "region": "IL", "postal": "62701", "country": "US", "email": "pat@example.com"}


def jpeg(with_location=True) -> bytes:
    """A tiny JPEG-shaped file: start, a JFIF block, an EXIF block with a GPS marker, a comment, a table, the picture."""
    def seg(marker, payload):
        return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload
    parts = [b"\xff\xd8", seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")]
    if with_location:
        parts += [seg(0xE1, b"Exif\x00\x00GPSLatitude 39.7684 N"), seg(0xE1, b"http://ns.adobe.com/xap/1.0/\x00<x>home</x>"),
                  seg(0xFE, b"taken at home")]
    parts += [seg(0xDB, bytes(65)), b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00", b"PICTUREDATA\xff\x00more", b"\xff\xd9"]
    return b"".join(parts)


class FakeNode:
    """Stands in for the XBT node. Payments are placed with pay() and confirmed with confirm()."""

    def __init__(self):
        self.wallets = []
        self.chain = "main"
        self.height = core.BLAKE2B_HEIGHT
        self.syncing = False
        self.down = False
        self.txs = {}        # txid -> {"address", "amount", "confirmations"}
        self.imported = []
        self.calls = []

    def pay(self, address, sats, confirmations=0):
        txid = f"{len(self.txs):064x}"
        self.txs[txid] = {"address": address, "amount": sats, "confirmations": confirmations}
        return txid

    def confirm(self, txid, n):
        self.txs[txid]["confirmations"] = n

    def call(self, method, params=None, wallet=False, timeout=30):
        params = params or []
        self.calls.append(method)
        if method not in NodeRpc.METHODS:
            raise AssertionError(f"service made a call outside its list: {method}")
        if self.down:
            raise RpcError(-2, "node not reachable")
        if method == "getblockchaininfo":
            return {"chain": self.chain, "initialblockdownload": self.syncing, "blocks": 990000}
        if method == "getdeploymentinfo":
            return {"deployments": {"blake2b": {"height": self.height}}}
        if method == "listwallets":
            return list(self.wallets)
        if method == "loadwallet":
            raise RpcError(-18, "wallet not found")
        if method == "createwallet":
            assert params[0] == core.WALLET and params[1] is True, "wallet must be made watch-only"
            self.wallets.append(params[0])
            return {"name": params[0]}
        if method == "getdescriptorinfo":
            d = params[0]
            if "prv" in d:
                return {"descriptor": d, "isrange": True, "hasprivatekeys": True}
            if not d.startswith("wpkh(xpub"):
                raise RpcError(-5, "invalid descriptor")
            return {"descriptor": d + "#chk", "isrange": "*" in d, "hasprivatekeys": False}
        if method == "importdescriptors":
            self.imported.append(params[0][0])
            return [{"success": True}]
        if method == "deriveaddresses":
            return [f"bc1qfake{params[1][0]:04d}"]
        if method == "validateaddress":
            return {"isvalid": str(params[0]).startswith("bc1q")}
        if method == "listsinceblock":
            # Like the real node: every payment to any address of the wallet, including addresses the node
            # never handed out itself, and replaced transactions with confirmations below zero.
            assert wallet, "listsinceblock must be asked of the shop wallet"
            txs = [{"address": t["address"], "category": "receive", "amount": t["amount"] / core.SATS,
                    "confirmations": t["confirmations"], "txid": txid, "vout": 0} for txid, t in self.txs.items()]
            txs.append({"address": "bc1qsomeoneelse", "category": "send", "amount": -1.0, "confirmations": 5, "txid": "ff" * 32})
            return {"transactions": txs, "removed": [], "lastblock": "00" * 32}
        raise AssertionError(method)


def wait_for(ready, seconds=5):
    end = time.time() + seconds
    while not ready() and time.time() < end:
        time.sleep(0.02)
    assert ready(), "waited too long"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.node = FakeNode()
        self.rate = {"USD": 100.0, "time": time.time()}
        self.mail = []
        self.shop = Shop(self.tmp.name, self.node, price_fetch=lambda url: dict(self.rate),
                         mailer=lambda to, subject, body, html="": self.mail.append((to, subject, body, html)))
        self.shop.set_descriptor(XPUB)
        # Three KD-Box units and one HS-Box unit for sale, at 400 USD each.
        for model in ("kd-box", "kd-box", "kd-box", "hs-box"):
            uid = self.shop.add_unit(model, 400)
            self.shop.update_unit(uid, {"status": "for_sale"})
        self.shop.tick()

    def tearDown(self):
        self.shop.db.close()
        self.tmp.cleanup()

    def order(self, **over):
        return self.shop.create_order({**BUYER, **over})

    def row(self, view):
        return self.shop.order_by_token(view["token"])

    def unit(self, code):
        return self.shop.unit_by_code(code)

    def listed(self):
        return {u["code"]: u for u in self.shop.status()["units"]}

    def wait_mail(self, n):
        for _ in range(100):
            if len(self.mail) >= n:
                return
            time.sleep(0.01)
        self.fail(f"expected {n} emails, got {len(self.mail)}")


class Units(Base):
    def test_codes_are_numbered_per_model(self):
        self.assertEqual([u["code"] for u in self.shop.units()], ["KD-001", "KD-002", "KD-003", "HS-001"])

    def test_each_unit_has_its_own_price(self):
        self.shop.update_unit(self.unit("KD-002")["id"], {"price_usd": "350"})
        self.shop.update_unit(self.unit("HS-001")["id"], {"price_usd": "425.50"})
        listed = self.listed()
        self.assertEqual(listed["KD-001"]["price_xbt"], "4.00000000")
        self.assertEqual(listed["KD-002"]["price_xbt"], "3.50000000")
        self.assertEqual(listed["HS-001"]["price_xbt"], "4.25500000")
        self.assertEqual(self.order(unit="KD-002")["amount_xbt"], "3.50000000")

    def test_details_cleaned_flag_and_custom_fields_reach_the_storefront(self):
        uid = self.unit("KD-001")["id"]
        self.shop.update_unit(uid, {"hashrate": "1.58 TH/s", "hw_errors": "0.02%", "noise": "52 dB", "cosmetic": "Light scratches",
                                    "cleaned": "1", "extra": "Fan replaced: Yes\n\nTest period: 9 days"})
        u = self.listed()["KD-001"]
        self.assertEqual((u["hashrate"], u["hw_errors"], u["noise"], u["cosmetic"], u["cleaned"]),
                         ("1.58 TH/s", "0.02%", "52 dB", "Light scratches", True))
        self.assertEqual([list(x) for x in u["extra"]], [["Fan replaced", "Yes"], ["Test period", "9 days"]])
        self.assertFalse(self.listed()["KD-002"]["cleaned"])
        with self.assertRaises(ShopError):
            self.shop.update_unit(uid, {"extra": "no colon here"})

    def test_no_usd_price_ever_reaches_the_storefront(self):
        self.shop.update_unit(self.unit("KD-001")["id"], {"price_usd": "377.77"})
        text = json.dumps(self.shop.status())
        for secret in ("377", "price_usd", "USD", "peg"):
            self.assertNotIn(secret, text)

    def test_drafts_and_sold_units_are_not_listed_or_orderable(self):
        self.shop.update_unit(self.unit("KD-002")["id"], {"status": "draft"})
        self.shop.update_unit(self.unit("KD-003")["id"], {"status": "sold"})
        self.assertEqual(sorted(self.listed()), ["HS-001", "KD-001"])
        for code in ("KD-002", "KD-003", "KD-999", "junk", None):
            with self.assertRaises(ShopError, msg=str(code)):
                self.order(unit=code)

    def test_a_unit_being_paid_for_is_reserved_then_sold(self):
        v = self.order()
        self.assertEqual(self.listed()["KD-001"]["state"], "reserved")
        with self.assertRaises(ShopError) as cm:
            self.order()
        self.assertEqual(cm.exception.code, "sold_out")
        self.order(unit="KD-002")                               # another unit is still free
        self.node.pay(v["address"], 4 * core.SATS, confirmations=2)
        self.shop.tick()
        self.assertEqual(self.unit("KD-001")["status"], "sold")
        self.assertNotIn("KD-001", self.listed())

    def test_unit_with_an_order_cannot_be_deleted(self):
        self.order()
        with self.assertRaises(ShopError):
            self.shop.delete_unit(self.unit("KD-001")["id"])
        self.shop.delete_unit(self.unit("KD-003")["id"])
        self.assertIsNone(self.unit("KD-003"))


class Photos(Base):
    def test_location_data_is_removed_from_photos(self):
        dirty = jpeg()
        self.assertIn(b"GPSLatitude", dirty)
        clean = clean_jpeg(dirty)
        for leak in (b"Exif", b"GPS", b"39.7684", b"adobe", b"taken at home"):
            self.assertNotIn(leak, clean)
        self.assertIn(b"JFIF", clean)
        self.assertTrue(clean.endswith(b"PICTUREDATA\xff\x00more\xff\xd9"))   # the picture itself is untouched
        self.assertEqual(clean, clean_jpeg(clean))
        self.assertEqual(clean, jpeg(with_location=False))

    def test_only_real_jpegs_are_accepted(self):
        uid = self.unit("KD-001")["id"]
        for bad in (b"", b"GIF89a....", b"\x89PNG\r\n\x1a\n", b"<svg onload=alert(1)>", b"\xff\xd8\xff\xe1\xff\xff", b"\xff\xd8 no markers"):
            with self.assertRaises(ShopError, msg=repr(bad[:8])):
                self.shop.add_photo(uid, bad)
        with self.assertRaises(ShopError):
            self.shop.add_photo(uid, jpeg() + b"0" * core.MAX_PHOTO_BYTES)

    def test_photos_are_stored_listed_reordered_and_deleted(self):
        uid = self.unit("KD-001")["id"]
        a = self.shop.add_photo(uid, jpeg())
        b = self.shop.add_photo(uid, jpeg())
        self.assertEqual(self.listed()["KD-001"]["photos"], [f"/v1/photos/{a}", f"/v1/photos/{b}"])
        with open(self.shop.photo_path(a), "rb") as f:
            self.assertNotIn(b"GPS", f.read())
        self.shop.change_photos(uid, b, "first")
        self.assertEqual(self.listed()["KD-001"]["photos"][0], f"/v1/photos/{b}")
        self.shop.change_photos(uid, a, "delete")
        self.assertIsNone(self.shop.photo_path(a))
        self.assertEqual(len(self.listed()["KD-001"]["photos"]), 1)
        for name in ("../shop.db", "..%2fshop.db", "auth.json", a.replace(".jpg", ".png"), ""):
            self.assertIsNone(self.shop.photo_path(name))
        for _ in range(core.MAX_PHOTOS - 1):
            self.shop.add_photo(uid, jpeg())
        with self.assertRaises(ShopError):
            self.shop.add_photo(uid, jpeg())


class Lifecycle(Base):
    def test_price_is_locked_and_rounded_up(self):
        v = self.order()
        self.assertEqual(v["amount_xbt"], "4.00000000")          # 400 USD at 100 USD per XBT
        self.rate["USD"] = 300.0
        self.shop.price._checked = 0
        self.assertEqual(self.shop.public_view(self.row(v))["amount_xbt"], "4.00000000")
        self.rate["USD"] = 133.33
        self.shop.price._checked = 0
        self.assertEqual(self.order(unit="KD-002")["amount_xbt"], "3.00007501")  # rounded up, never down
        self.shop.update_unit(self.unit("KD-001")["id"], {"price_usd": "999"})
        self.assertEqual(self.shop.public_view(self.row(v))["amount_xbt"], "4.00000000")  # a later price change cannot touch it

    def test_waiting_to_seen_to_paid_to_shipped(self):
        v = self.order()
        self.assertEqual((v["state"], v["unit"]), ("waiting", "KD-001"))
        txid = self.node.pay(v["address"], 4 * core.SATS)
        self.shop.tick()
        self.assertEqual(self.row(v)["state"], "seen")
        self.node.confirm(txid, 1)
        self.shop.tick()
        self.assertEqual(self.row(v)["state"], "seen")
        self.assertEqual(self.row(v)["confirmations"], 1)
        self.node.confirm(txid, 2)
        self.shop.tick()
        self.assertEqual(self.row(v)["state"], "paid")
        self.shop.mark_shipped(self.row(v)["id"], "1Z999")
        pv = self.shop.public_view(self.row(v))
        self.assertEqual((pv["state"], pv["tracking"]), ("shipped", "1Z999"))
        self.wait_mail(3)  # created, paid, shipped (the owner notice is skipped: no from address is set)
        subjects = " | ".join(m[1] for m in self.mail)
        for word in ("payment details", "Payment received", "has shipped"):
            self.assertIn(word, subjects)
        created = next(m for m in self.mail if "payment details" in m[1])
        self.assertIn("Goldshell KD-Box, unit KD-001", created[2])
        self.assertIn("4.00000000 XBT", created[3])          # the styled version carries the same facts
        self.assertIn("unit KD-001", created[3])
        self.assertIn(v["address"], created[3])
        self.assertIn("/order/?id=" + v["token"], created[3])
        self.assertNotIn("USD", created[3])
        self.assertIn("1Z999", next(m for m in self.mail if "has shipped" in m[1])[3])

    def test_unpaid_order_expires_and_frees_the_unit(self):
        v = self.order()
        self.shop.db.execute("UPDATE orders SET expires = ? WHERE token = ?", (core.now() - 1, v["token"]))
        self.shop.tick()
        self.assertEqual(self.row(v)["state"], "expired")
        self.assertEqual(self.listed()["KD-001"]["state"], "available")
        self.order()                                           # and it can be ordered again

    def test_payment_seen_stops_the_clock(self):
        v = self.order()
        self.node.pay(v["address"], 4 * core.SATS)
        self.shop.tick()
        self.shop.db.execute("UPDATE orders SET expires = ? WHERE token = ?", (core.now() - 1, v["token"]))
        self.shop.tick()
        self.assertEqual(self.row(v)["state"], "seen")

    def test_dropped_transaction_returns_to_waiting(self):
        v = self.order()
        txid = self.node.pay(v["address"], 4 * core.SATS)
        self.shop.tick()
        self.node.confirm(txid, -1)  # replaced or dropped
        self.shop.tick()
        self.assertEqual(self.row(v)["state"], "waiting")

    def test_underpaid_then_topped_up(self):
        v = self.order()
        self.node.pay(v["address"], 3 * core.SATS, confirmations=2)
        self.shop.tick()
        self.shop.tick()
        r = self.row(v)
        self.assertEqual((r["state"], r["reason"]), ("attention", "underpaid"))
        self.assertEqual(self.listed()["KD-001"]["state"], "reserved")  # still held for the buyer
        self.node.pay(v["address"], 1 * core.SATS, confirmations=2)
        self.shop.tick()
        self.assertEqual(self.row(v)["state"], "paid")
        self.assertEqual(self.unit("KD-001")["status"], "sold")

    def test_two_payments_add_up_and_confirmations_show_the_lowest(self):
        v = self.order()
        self.node.pay(v["address"], 3 * core.SATS, confirmations=5)
        late = self.node.pay(v["address"], 1 * core.SATS, confirmations=0)
        self.shop.tick()
        r = self.row(v)
        self.assertEqual((r["state"], r["seen_sats"], r["conf_sats"], r["confirmations"]), ("seen", 4 * core.SATS, 3 * core.SATS, 0))
        self.assertEqual(len(r["txids"].split(",")), 2)
        self.node.confirm(late, 2)
        self.shop.tick()
        self.assertEqual(self.row(v)["state"], "paid")

    def test_overpaid_is_paid_with_a_note(self):
        v = self.order()
        self.node.pay(v["address"], 5 * core.SATS, confirmations=3)
        self.shop.tick()
        r = self.row(v)
        self.assertEqual(r["state"], "paid")
        self.assertIn("Overpaid by 1.00000000 XBT", r["note"])

    def test_late_payment_is_flagged_and_does_not_take_the_unit(self):
        v = self.order()
        self.shop.db.execute("UPDATE orders SET expires = ? WHERE token = ?", (core.now() - 1, v["token"]))
        self.shop.tick()
        self.node.pay(v["address"], 4 * core.SATS, confirmations=2)
        self.shop.tick()
        r = self.row(v)
        self.assertEqual((r["state"], r["reason"]), ("attention", "late"))
        self.assertEqual(self.unit("KD-001")["status"], "for_sale")

    def test_refund_takes_the_unit_off_sold(self):
        v = self.order()
        self.node.pay(v["address"], 4 * core.SATS, confirmations=2)
        self.shop.tick()
        self.assertEqual(self.unit("KD-001")["status"], "sold")
        self.shop.mark_refunded(self.row(v)["id"], "txid abc")
        self.assertEqual(self.unit("KD-001")["status"], "draft")   # the owner decides whether to list it again
        self.assertEqual(self.row(v)["state"], "refunded")

    def test_test_orders_never_hold_or_sell_a_unit(self):
        draft = self.shop.add_unit("kd-box", 1)
        code = self.shop.unit_by_id(draft)["code"]
        v = self.shop.create_order({**BUYER, "unit": code}, test=True)
        self.assertEqual(v["amount_xbt"], "0.01000000")
        self.assertFalse(self.shop.unit_held(draft))
        self.node.pay(v["address"], core.to_sats("0.01"), confirmations=3)
        self.shop.tick()
        self.assertEqual(self.row(v)["state"], "paid")
        self.assertEqual(self.shop.unit_by_id(draft)["status"], "draft")


class Addresses(Base):
    def test_each_order_gets_its_own_address(self):
        a, b = self.order(), self.order(unit="KD-002")
        self.assertNotEqual(a["address"], b["address"])

    def test_unused_address_is_reused_only_after_the_cooldown(self):
        a = self.order()
        self.shop.db.execute("UPDATE orders SET expires = ? WHERE token = ?", (core.now() - 1, a["token"]))
        self.shop.tick()
        b = self.order()
        self.assertNotEqual(a["address"], b["address"])           # still cooling down
        self.shop.db.execute("UPDATE addresses SET released_at = ? WHERE address = ?", (core.now() - 8 * 86400, a["address"]))
        c = self.order(unit="KD-002")
        self.assertEqual(c["address"], a["address"])              # cooled down, never received anything

    def test_paid_address_is_never_reused(self):
        a = self.order()
        self.shop.db.execute("UPDATE orders SET expires = ? WHERE token = ?", (core.now() - 1, a["token"]))
        self.shop.tick()
        self.node.pay(a["address"], 1000)
        self.shop.tick()
        self.shop.db.execute("UPDATE addresses SET released_at = ? WHERE address = ?", (core.now() - 30 * 86400, a["address"]))
        self.assertNotEqual(self.order(unit="KD-002")["address"], a["address"])


class Safety(Base):
    def test_private_key_is_refused(self):
        with self.assertRaises(ShopError) as cm:
            self.shop.set_descriptor("wpkh(xprv9s21ZrQH/0/*)")
        self.assertEqual(cm.exception.code, "private_key")

    def test_only_listed_node_calls_are_made(self):
        rpc = NodeRpc("http://127.0.0.1:1")
        for method in ("sendtoaddress", "dumpprivkey", "walletpassphrase", "listunspent", "stop"):
            with self.assertRaises(RpcError):
                rpc.call(method)
        with self.assertRaises(RpcError):
            rpc.call("loadwallet", ["some-other-wallet"])
        self.assertNotIn("sendtoaddress", self.node.calls)

    def test_wrong_chain_closes_the_shop(self):
        self.node.height = None
        self.shop.node_ok_at = 0
        self.shop.tick()
        self.assertEqual(self.shop.open_reason(), "node_unavailable")
        with self.assertRaises(ShopError):
            self.order()

    def test_stale_price_closes_the_shop(self):
        self.rate["time"] = time.time() - 3600
        self.shop.price._checked = 0
        self.assertEqual(self.shop.open_reason(), "price_unavailable")
        self.assertFalse(self.listed()["KD-001"].get("price_xbt"))
        with self.assertRaises(ShopError):
            self.order()

    def test_order_details_are_checked(self):
        for bad in ({"country": "FR"}, {"email": "nope"}, {"name": ""}, {"name": "x" * 101},
                    {"refund_address": "notanaddress"}, {"website": "http://spam"}):
            with self.assertRaises(ShopError, msg=str(bad)):
                self.order(**bad)

    def test_hourly_cap(self):
        self.shop.set("hourly_order_cap", 2)
        self.order(), self.order(unit="KD-002")
        with self.assertRaises(ShopError) as cm:
            self.order(unit="KD-003")
        self.assertEqual(cm.exception.code, "busy")

    def test_buyer_view_has_no_personal_details(self):
        text = json.dumps(self.order())
        for secret in ("Pat Buyer", "1 Main St", "pat@example.com", "62701", "peg", "rate", "USD"):
            self.assertNotIn(secret, text)

    def test_personal_details_are_deleted_after_retention(self):
        v = self.order()
        self.node.pay(v["address"], 4 * core.SATS, confirmations=2)
        self.shop.tick()
        self.shop.mark_shipped(self.row(v)["id"], "T1")
        self.assertEqual(self.shop.purge_personal(), 0)
        self.shop.db.execute("UPDATE orders SET shipped_at = ? WHERE token = ?", (core.now() - 61 * 86400, v["token"]))
        self.assertEqual(self.shop.purge_personal(), 1)
        r = self.row(v)
        self.assertEqual([r[f] for f in core.PERSONAL], [None] * len(core.PERSONAL))
        self.assertEqual(r["amount_sats"], 4 * core.SATS)  # bookkeeping fields stay

    def test_email_goes_through_the_script_address_when_one_is_set(self):
        import http.server
        got = {}

        class Hook(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                got.update(d)
                body = json.dumps({"ok": d.get("secret") == got_secret}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.HTTPServer(("127.0.0.1", 0), Hook)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            script = self.shop.mail_script()
            got_secret = self.shop.get("mail_hook")["secret"]
            self.assertIn(got_secret, script)
            self.assertNotIn("SECRET_GOES_HERE", script)
            self.assertEqual(self.shop.mail_script(), script)      # the secret stays the same
            self.assertFalse(self.shop.mail_ready())
            self.shop.set("mail_hook", {"url": f"http://127.0.0.1:{srv.server_address[1]}/exec", "secret": got_secret})
            self.assertTrue(self.shop.mail_ready())
            self.shop._send_mail("pat@example.com", "Hello", "Body text", "<p>Styled</p>")
            self.assertEqual((got["to"], got["subject"], got["body"], got["name"], got["html"]),
                             ("pat@example.com", "Hello", "Body text", "Bitcoin Hashrate Reserve", "<p>Styled</p>"))
            self.shop.set("mail_hook", {"url": f"http://127.0.0.1:{srv.server_address[1]}/exec", "secret": "wrong"})
            with self.assertRaises(RuntimeError):
                self.shop._send_mail("pat@example.com", "Hello", "Body text")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_a_failed_email_is_kept_and_tried_again(self):
        fails = {"left": 2}
        sent = []

        def flaky(to, subject, body, html=""):
            if fails["left"]:
                fails["left"] -= 1
                raise TimeoutError("timed out")
            sent.append((to, subject))

        self.shop.mailer = flaky
        v = self.order()
        oid = self.row(v)["id"]
        for _ in range(200):
            if self.shop.mail_log(oid) and self.shop.mail_log(oid)[0]["attempts"]:
                break
            time.sleep(0.01)
        m = self.shop.mail_log(oid)[0]
        self.assertEqual((m["kind"], m["attempts"], m["sent_at"], m["error"]), ("created", 1, None, "the mail service did not answer in time"))
        self.assertEqual(self.shop.summary()["mail_retrying"], 1)
        self.assertEqual(self.shop.flush_mail(), 0)               # not due yet: no hammering
        self.assertEqual(self.shop.mail_log(oid)[0]["attempts"], 1)
        self.shop.db.execute("UPDATE outbox SET next_try = 0")
        self.assertEqual(self.shop.flush_mail(), 0)               # second try fails too
        self.shop.db.execute("UPDATE outbox SET next_try = 0")
        self.assertEqual(self.shop.flush_mail(), 1)               # third try goes out
        m = self.shop.mail_log(oid)[0]
        self.assertEqual((m["attempts"], m["error"], bool(m["sent_at"])), (3, "", True))
        self.assertEqual(sent, [("pat@example.com", sent[0][1])])
        self.assertEqual(self.shop.flush_mail(), 0)               # and is never sent twice
        self.assertEqual(len(sent), 1)
        row = self.shop.db.execute("SELECT to_addr, body, html FROM outbox").fetchone()
        self.assertEqual(tuple(row), (None, None, None))          # nothing personal is kept once it is sent
        self.assertEqual(self.shop.summary()["mail_retrying"], 0)

    def test_an_email_that_never_goes_out_is_given_up_and_shown(self):
        def dead(to, subject, body, html=""):
            raise RuntimeError("the mail script did not accept the message")
        self.shop.mailer = dead
        oid = self.row(self.order())["id"]
        for _ in range(len(core.MAIL_RETRY) + 3):
            time.sleep(0.02)
            self.shop.db.execute("UPDATE outbox SET next_try = 0 WHERE next_try IS NOT NULL")
            self.shop.flush_mail()
        m = self.shop.mail_log(oid)[0]
        self.assertEqual((m["attempts"], m["next_try"], m["sent_at"]), (len(core.MAIL_RETRY) + 1, None, None))
        self.assertIn("did not accept", m["error"])
        self.assertEqual(self.shop.summary()["mail_failed"], 1)

    def test_password_hashing(self):
        h = hash_password("correct horse battery")
        self.assertTrue(check_password("correct horse battery", h))
        self.assertFalse(check_password("wrong", h))
        self.assertFalse(check_password("x", "garbage"))


class Alerts(Base):
    def setUp(self):
        super().setUp()
        self.shop.set("alert_to", ["me@example.com"])

    def alerts(self):
        for _ in range(100):  # emails go out in the background
            if not self.shop.db.execute("SELECT 1 FROM outbox WHERE sent_at IS NULL").fetchone():
                break
            time.sleep(0.01)
        return [m for m in self.mail if m[0] == "me@example.com"]

    def test_owner_hears_about_a_new_order_and_again_when_it_is_paid(self):
        v = self.order()
        a = self.alerts()
        self.assertEqual([m[1] for m in a], ["New order placed: Goldshell KD-Box, unit KD-001"])
        self.assertEqual([(n["level"], n["title"]) for n in self.shop.notices()], [("info", "New order placed (#1)")])
        tx = self.node.pay(v["address"], 4 * core.SATS)
        self.shop.tick()
        self.assertEqual(len(self.alerts()), 1)                   # payment seen: no alert until it is confirmed
        self.node.confirm(tx, 2)
        self.shop.tick()
        self.shop.tick()                                          # a second look must not alert twice
        self.assertEqual([m[1] for m in self.alerts()][1:], ["Paid order ready to ship: Goldshell KD-Box, unit KD-001"])
        self.assertEqual([n["title"] for n in self.shop.notices()], ["New order placed (#1)", "Paid order ready to ship (#1)"])

    def test_owner_hears_about_late_and_short_payments(self):
        v = self.order()
        self.node.pay(v["address"], 3 * core.SATS, confirmations=2)
        self.shop.tick()
        self.shop.tick()
        w = self.order(unit="KD-002")
        self.shop.db.execute("UPDATE orders SET expires = ? WHERE token = ?", (core.now() - 1, w["token"]))
        self.shop.tick()
        self.node.pay(w["address"], 4 * core.SATS, confirmations=2)
        self.shop.tick()
        got = [m for m in self.alerts() if m[1].startswith("Order needs attention")]
        self.assertEqual(len(got), 2)
        self.assertIn("less than the amount due", got[0][2])
        self.assertIn("3.00000000 XBT", got[0][2])
        self.assertIn("after the order had expired", got[1][2])
        self.assertEqual([n["level"] for n in self.shop.notices()].count("warning"), 2)

    def test_alerts_never_hold_the_buyers_details(self):
        v = self.order()
        self.node.pay(v["address"], 4 * core.SATS, confirmations=2)
        self.shop.tick()
        text = json.dumps([m[1:] for m in self.alerts()]) + json.dumps(self.shop.notices())
        for secret in ("Pat Buyer", "1 Main St", "pat@example.com", "62701", v["token"], v["address"]):
            self.assertNotIn(secret, text)

    def test_test_orders_alert_too_and_say_so(self):
        self.shop.create_order({**BUYER, "unit": "KD-003"}, test=True)
        self.assertEqual([m[1] for m in self.alerts()], ["Test: new order placed: Goldshell KD-Box, unit KD-003"])

    def test_every_alert_address_gets_its_own_email(self):
        self.shop.set("alert_to", ["me@example.com", "other@example.com"])
        self.order()
        self.alerts()
        self.assertEqual(sorted(m[0] for m in self.mail), ["me@example.com", "other@example.com", "pat@example.com"])

    def test_missing_setup_is_reported(self):
        self.shop.set("alert_to", [])
        self.shop.mailer = self.shop._send_mail                   # the real sender, with nothing set up
        self.assertIn("No email method", self.shop.summary()["alert_problem"])
        self.shop.set("mail_hook", {"url": "https://script.google.com/macros/s/x/exec", "secret": "s"})
        self.assertIn("No alert address", self.shop.summary()["alert_problem"])
        self.shop.set("smtp", {"from": "shop@example.com"})
        self.assertEqual((self.shop.summary()["alert_problem"], self.shop.alert_addresses()), ("", ["shop@example.com"]))
        self.shop.set("alert_to", ["me@example.com"])
        self.assertEqual(self.shop.alert_addresses(), ["me@example.com"])

    def test_notices_wait_until_startos_has_shown_them(self):
        self.shop.test_alert()
        n = self.shop.notices()
        self.assertEqual([x["title"] for x in n], ["Test alert"])
        self.assertEqual(self.shop.notices(), n)                  # still there: StartOS may have been restarting
        self.shop.notice_posted(n[0]["id"])
        self.assertEqual(self.shop.notices(), [])


class TwoMachines(Base):
    PAIR = ["KD-001", "HS-001"]

    def setUp(self):
        super().setUp()
        self.shop.update_unit(self.unit("HS-001")["id"], {"price_usd": 333.33})
        self.running()

    def running(self, starts=-60, ends=3600, on=True, percent=20):
        self.shop.set_offer(on, "discord", percent, core.now() + starts, core.now() + ends)

    def pair(self, **over):
        return self.order(**{"unit": None, "units": list(self.PAIR), **over})

    def states(self):
        return [self.unit(c)["status"] for c in self.PAIR]

    def test_both_machines_are_held_then_sold_together(self):
        o = self.pair()
        self.assertEqual([u["code"] for u in o["units"]], self.PAIR)
        self.assertEqual((o["amount_xbt"], o["discount_percent"]), ("7.33330000", 0))      # no link, no discount
        st = {u["code"]: u["state"] for u in self.shop.status()["units"]}
        self.assertEqual((st["KD-001"], st["HS-001"], st["KD-002"]), ("reserved", "reserved", "available"))
        for code in self.PAIR:
            self.assertRaises(ShopError, self.order, unit=code)
        self.node.pay(o["address"], self.row(o)["amount_sats"], 2)
        self.shop.tick()
        self.assertEqual((self.row(o)["state"], self.states()), ("paid", ["sold", "sold"]))
        self.assertEqual(self.unit("KD-002")["status"], "for_sale")

    def test_both_come_back_when_the_order_ends(self):
        o = self.pair()
        self.shop.db.execute("UPDATE orders SET expires = 1")
        self.shop.tick()
        self.assertEqual({u["state"] for u in self.shop.status()["units"]}, {"available"})
        for finish in (self.shop.cancel, lambda i: self.shop.mark_refunded(i, "tx")):
            for c in self.PAIR:
                self.shop.update_unit(self.unit(c)["id"], {"status": "for_sale"})
            o = self.pair()
            self.node.pay(o["address"], self.row(o)["amount_sats"], 2)
            self.shop.tick()
            self.assertEqual(self.states(), ["sold", "sold"])
            finish(self.row(o)["id"])
            self.assertEqual(self.states(), ["draft", "draft"])
            self.assertEqual(self.unit("KD-002")["status"], "for_sale")

    def test_nothing_is_held_when_one_of_the_two_is_gone(self):
        self.order(unit="HS-001")
        with self.assertRaises(ShopError) as err:
            self.pair()
        self.assertEqual((err.exception.code, "HS-001" in err.exception.message), ("sold_out", True))
        self.assertFalse(self.shop.unit_held(self.unit("KD-001")["id"]))
        self.shop.update_unit(self.unit("KD-002")["id"], {"status": "draft"})
        with self.assertRaises(ShopError) as err:
            self.order(unit=None, units=["KD-001", "KD-002"])
        self.assertEqual((err.exception.code, "KD-002" in err.exception.message), ("no_unit", True))
        self.assertEqual(self.shop.db.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"], 1)

    def test_only_one_or_two_different_machines(self):
        for bad in ([], ["KD-001"] * 2, ["KD-001", "KD-002", "KD-003"], "KD-001", {"a": 1}, [None], ["KD-001", 7], [["KD-001"]]):
            self.assertRaises(ShopError, self.order, unit=None, units=bad)
        self.assertEqual(self.shop.db.execute("SELECT (SELECT COUNT(*) FROM orders) + (SELECT COUNT(*) FROM order_units) AS n").fetchone()["n"], 0)

    def test_the_discount_needs_the_link_two_machines_and_the_right_day(self):
        pct = lambda **o: self.shop.offer_percent(o.get("n", 2), o.get("src", "discord"))
        self.assertEqual((pct(), pct(n=1), pct(src="reddit"), pct(src=None), pct(src=["discord"])), (20, 0, 0, 0, 0))
        self.running(starts=60); self.assertEqual(pct(), 0)                       # not started
        self.running(starts=-7200, ends=-1); self.assertEqual(pct(), 0)           # over
        self.running(on=False); self.assertEqual(pct(), 0)                        # switched off
        self.running()
        one = self.order(unit="KD-002", offer="discord")
        self.assertEqual((one["amount_xbt"], one["discount_percent"]), ("4.00000000", 0))
        two = self.pair(offer="discord")
        self.assertEqual((two["full_xbt"], two["amount_xbt"], two["discount_percent"]), ("7.33330000", "5.86664000", 20))
        row = self.row(two)
        self.assertEqual((row["offer"], row["peg_usd"], row["qty"]), ("discord", 586.66, 2))
        shares = self.shop.order_units(row)
        self.assertEqual(sum(u["sats"] for u in shares), row["amount_sats"])
        self.assertEqual([u["sats"] for u in shares], [320000000, 266664000])

    def test_shares_always_add_up_and_never_undercharge(self):
        for usd in (133.74, 97.13, 211.017, 3.3333):
            for pct in (1, 7, 20, 33, 50):
                self.rate["USD"] = usd
                self.shop.price._checked = 0
                self.running(percent=pct)
                row = self.row(self.pair(offer="discord"))
                units = self.shop.order_units(row)
                full = sum(u["full_sats"] for u in units)
                self.assertEqual(sum(u["sats"] for u in units), row["amount_sats"])
                self.assertTrue(0 <= row["amount_sats"] * 100 - full * (100 - pct) < 100)
                self.shop.cancel(row["id"])

    def test_paying_the_discounted_amount_is_enough_and_less_is_not(self):
        o = self.pair(offer="discord")
        self.node.pay(o["address"], self.row(o)["amount_sats"] - 1, 2)
        self.shop.tick(); self.shop.tick()
        self.assertEqual((self.row(o)["state"], self.row(o)["reason"]), ("attention", "underpaid"))
        self.assertTrue(all(self.shop.unit_held(self.unit(c)["id"]) for c in self.PAIR))
        self.node.pay(o["address"], 1, 2)
        self.shop.tick()
        self.assertEqual((self.row(o)["state"], self.states()), ("paid", ["sold", "sold"]))

    def test_a_buyer_is_never_charged_more_than_the_page_showed(self):
        self.running(starts=-7200, ends=-1)
        with self.assertRaises(ShopError) as err:
            self.pair(offer="discord", discount=20)
        self.assertEqual((err.exception.code, err.exception.status), ("offer_changed", 409))
        self.assertFalse(self.shop.unit_held(self.unit("KD-001")["id"]))
        self.assertEqual(self.pair(offer="discord", discount=0)["discount_percent"], 0)

    def test_the_buyer_cannot_choose_the_discount(self):
        for trick in ({"discount": 50}, {"discount": 100, "offer": "discord"}, {"discount_pct": 90}, {"percent": 90}):
            if "discount" in trick:                                    # a total the shop never offered
                with self.assertRaises(ShopError) as err:
                    self.pair(**trick)
                self.assertEqual(err.exception.code, "offer_changed")
            else:                                                       # fields the shop does not know are ignored
                o = self.pair(**trick)
                self.assertEqual((o["discount_percent"], o["amount_xbt"]), (0, "7.33330000"))
                self.shop.cancel(self.row(o)["id"])

    def test_emails_and_alerts_name_both_machines_and_the_discount(self):
        self.shop.set("alert_to", ["owner@example.com"])
        self.pair(offer="discord")
        wait_for(lambda: len(self.mail) >= 2)
        for to, subject, body, page in self.mail:
            for text in (body, page):
                for part in ("KD-001", "HS-001", "20% off", "5.86664000"):
                    self.assertIn(part, text, (to, part))
                self.assertNotIn("USD", text)

    def test_status_shows_the_offer_only_while_it_matters(self):
        self.assertEqual((self.shop.status()["offer"]["percent"], self.shop.status()["max_per_order"]), (20, 2))
        self.running(starts=600); self.assertIn("offer", self.shop.status())       # still to come
        self.running(on=False); self.assertNotIn("offer", self.shop.status())
        self.running(starts=-7200, ends=-1); self.assertNotIn("offer", self.shop.status())

    def test_opening_day_is_the_default(self):
        f = core.DEFAULTS["offer"]
        local = lambda t: time.strftime("%Y-%m-%d %H:%M", time.gmtime(t - 5 * 3600))
        self.assertEqual((f["on"], f["percent"], f["source"], local(f["starts"]), local(f["ends"])), (True, 20, "discord", "2027-01-04 00:00", "2027-01-05 00:00"))

    def test_offer_settings_are_checked(self):
        t = core.now()
        for bad in ((True, "", 20, t, t + 9), (True, "a b", 20, t, t + 9), (True, "x", 0, t, t + 9), (True, "x", 51, t, t + 9), (True, "x", None, t, t + 9), (True, "x", 20, t, t)):
            self.assertRaises(ShopError, self.shop.set_offer, *bad)

    def test_reports_count_both_machines_once(self):
        o = self.pair(offer="discord")
        self.node.pay(o["address"], self.row(o)["amount_sats"], 2)
        self.shop.tick()
        self.order(unit=None, units=["KD-002", "KD-003"])
        self.shop.db.execute("UPDATE orders SET expires = 1 WHERE state = 'waiting'")
        self.shop.tick()
        r = self.shop.visits.report("7")
        self.assertEqual((r["orders"], r["paid"]), (2, 1))
        self.assertEqual({u["code"]: (u["orders"], u["paid"]) for u in r["units"]}, {"KD-001": (1, 1), "HS-001": (1, 1), "KD-002": (1, 0), "KD-003": (1, 0)})
        self.assertEqual([[u["code"] for u in o["units"]] for o in r["unpaid"]], [["KD-002", "KD-003"]])

    def test_orders_from_before_keep_working(self):
        o = self.order(unit="KD-002")
        self.shop.db.execute("DROP TABLE order_units")
        self.shop.db.execute("ALTER TABLE orders DROP COLUMN discount_pct"); self.shop.db.execute("ALTER TABLE orders DROP COLUMN offer")
        self.shop.db.close()
        self.shop = Shop(self.tmp.name, self.node, price_fetch=lambda url: dict(self.rate), mailer=lambda *a, **k: None)
        self.shop.tick()
        self.assertTrue(self.shop.unit_held(self.unit("KD-002")["id"]))
        self.assertRaises(ShopError, self.order, unit="KD-002")
        self.assertEqual(self.shop.item_text(self.row(o)), "Goldshell KD-Box, unit KD-002")
        self.node.pay(o["address"], self.row(o)["amount_sats"], 2)
        self.shop.tick()
        self.assertEqual((self.row(o)["state"], self.unit("KD-002")["status"]), ("paid", "sold"))

    def test_a_test_order_can_try_the_offer_early_without_touching_stock(self):
        self.running(starts=9999, ends=99999)
        o = self.shop.create_order({**BUYER, "unit": None, "units": self.PAIR}, test=True, try_offer=True)
        self.assertEqual(o["discount_percent"], 20)
        self.node.pay(o["address"], self.row(o)["amount_sats"], 2)
        self.shop.tick()
        self.assertEqual((self.row(o)["state"], self.states()), ("paid", ["for_sale", "for_sale"]))
        self.assertEqual(self.pair(offer="discord", try_offer=True)["discount_percent"], 0)     # a real buyer cannot do that


class VisitCounting(Base):
    V = "0123456789abcdef" * 2

    def hit(self, page="/", kind="view", v=None, agent=None, **more):
        return self.shop.visits.record({"v": v or self.V, "k": kind, "p": page, **more}, BROWSER if agent is None else agent)

    def funnel(self, period="7"):
        return [s["n"] for s in self.shop.visits.report(period)["funnel"]]

    def test_a_visit_moves_down_the_funnel_and_is_counted_once_per_step(self):
        self.hit(); self.hit(); self.hit("/shop/")
        self.assertEqual(self.funnel(), [1, 0, 0, 0, 0, 0])
        self.hit("/shop/unit/", u="KD-001"); self.hit("/shop/unit/", u="KD-002")
        self.assertEqual(self.funnel(), [1, 1, 0, 0, 0, 0])
        self.hit("/checkout/", u="KD-001"); self.hit("/checkout/", "form", u="KD-001")
        self.assertEqual(self.funnel(), [1, 1, 1, 1, 0, 0])
        o = self.order(visit=self.V)
        self.assertEqual(self.funnel(), [1, 1, 1, 1, 1, 0])
        self.hit()                                                      # going back to the homepage does not undo it
        self.node.pay(o["address"], self.row(o)["amount_sats"], 2)
        self.shop.tick()
        self.assertEqual(self.funnel(), [1, 1, 1, 1, 1, 1])
        r = self.shop.visits.report("7")
        self.assertEqual((r["visits"], r["views"], r["orders"], r["paid"]), (1, 7, 1, 1))
        units = {u["code"]: (u["views"], u["checkout"], u["orders"], u["paid"]) for u in r["units"]}
        self.assertEqual((units["KD-001"], units["KD-002"], units["KD-003"]), ((1, 1, 1, 1), (1, 0, 0, 0), (0, 0, 0, 0)))

    def test_an_order_is_only_tied_to_a_visit_while_it_is_open(self):
        self.hit()
        for finish in ("paid", "expired", "cancelled"):
            o = self.order(visit=self.V, unit={"paid": "KD-001", "expired": "KD-002", "cancelled": "KD-003"}[finish])
            self.assertEqual(self.row(o)["visit"], self.V)
            self.assertNotIn("visit", o)
            if finish == "paid":
                self.node.pay(o["address"], self.row(o)["amount_sats"], 2)
            elif finish == "expired":
                self.shop.db.execute("UPDATE orders SET expires = 1 WHERE token = ?", (o["token"],))
            else:
                self.shop.cancel(self.row(o)["id"])
            self.shop.tick()
            self.assertEqual((self.row(o)["state"], self.row(o)["visit"]), (finish, ""))

    def test_an_order_works_without_or_with_an_unknown_visit(self):
        for i, visit in enumerate((None, "", "f" * 32, "x", 7)):
            unit = ["KD-001", "KD-002", "KD-003", "HS-001", "HS-001"][i]
            if i == 4:
                self.shop.cancel(1 + 3)
            self.assertEqual(self.row(self.order(unit=unit, visit=visit))["visit"], "")
        self.assertEqual(self.funnel(), [0] * 6)
        self.assertEqual(self.shop.visits.report("7")["orders"], 5)     # still in the order numbers

    def test_unpaid_orders_are_listed_for_follow_up(self):
        a = self.order(); b = self.order(unit="KD-002", email="other@example.com")
        self.shop.create_order({**BUYER, "unit": "KD-003"}, test=True)
        self.shop.db.execute("UPDATE orders SET expires = 1")
        self.shop.tick()
        self.assertEqual([(u["units"][0]["code"], u["units"][0]["status"], u["bought"]) for u in self.shop.visits.report("7")["unpaid"]],
                         [("KD-002", "for_sale", 0), ("KD-001", "for_sale", 0)])
        again = self.order()
        self.node.pay(again["address"], self.row(again)["amount_sats"], 2)
        self.shop.tick()
        self.assertEqual([(u["units"][0]["code"], u["units"][0]["status"], u["bought"]) for u in self.shop.visits.report("7")["unpaid"]],
                         [("KD-002", "for_sale", 0), ("KD-001", "sold", 1)])

    def test_junk_bots_and_order_pages_are_not_counted(self):
        for bad in ({"v": "short"}, {"v": None}, {"k": "purchase"}, {"p": "/order/"}, {"p": "/order/?id=secret"}, {"p": "//evil/"},
                    {"p": "/<script>/"}, {"p": "/a/b/c/d/"}, {"p": 5}):
            self.assertFalse(self.shop.visits.record({"v": self.V, "k": "view", "p": "/", **bad}, BROWSER), bad)
        for agent in ("", "Googlebot/2.1", "Mozilla/5.0 HeadlessChrome/120", "Discordbot/2.0"):
            self.assertFalse(self.hit(agent=agent), agent)
        self.assertFalse(self.shop.visits.record(["x"], BROWSER))
        self.assertEqual(self.shop.db.execute("SELECT COUNT(*) AS n FROM visits").fetchone()["n"], 0)
        self.hit("/shop/unit/", u="ZZ-999")                             # a unit that does not exist is no step forward
        self.assertEqual(self.funnel(), [1, 0, 0, 0, 0, 0])

    def test_nothing_about_the_visitor_is_stored(self):
        self.hit("/shop/", "view", r="WWW.Discord.com", name="Pat", ip="203.0.114.9")
        self.hit("/shop/", "click", l="  Buy \n this\x00 unit ", d="KD-001", email="pat@example.com")
        with sqlite3.connect(os.path.join(self.tmp.name, "shop.db")) as db:
            dump = "\n".join(db.iterdump())
        for private in ("203.0.114.9", "Pat", "pat@example.com", "Mozilla", "Safari"):
            self.assertNotIn(private, dump)
        self.assertIn("Buy this unit", dump)
        v = self.shop.db.execute("SELECT * FROM visits").fetchone()
        self.assertEqual((v["source"], v["hour"] % 3600), ("discord.com", 0))

    def test_one_visit_and_one_day_cannot_fill_the_disk(self):
        from hrpay import visits
        for i in range(visits.ROWS_PER_VISIT + 20):
            self.hit(kind="click", l=f"link {i}")
        self.assertEqual(self.shop.db.execute("SELECT COUNT(*) AS n FROM hits").fetchone()["n"], visits.ROWS_PER_VISIT)
        self.shop.visits._events = visits.EVENTS_PER_DAY
        self.assertFalse(self.hit(v="c" * 32))

    def test_old_counts_are_deleted(self):
        from hrpay import visits
        self.hit(); self.hit(v="c" * 32)
        old = core.now() - (visits.KEEP_DAYS + 1) * 86400
        self.shop.db.execute("UPDATE visits SET hour = ? WHERE id = ?", (old, self.V))
        self.shop.db.execute("UPDATE hits SET hour = ? WHERE visit = ?", (old, self.V))
        self.shop.purge_personal()
        self.assertEqual([r["id"] for r in self.shop.db.execute("SELECT id FROM visits")], ["c" * 32])
        self.assertEqual(self.shop.db.execute("SELECT COUNT(*) AS n FROM hits").fetchone()["n"], 1)

    def test_chart_columns_follow_the_owners_clock(self):
        import calendar
        b = self.shop.visits.buckets
        at = calendar.timegm((2026, 12, 29, 2, 30, 0))                   # 9:30 PM on Dec 28 in Indiana
        for period, n in (("today", 24), ("7", 7), ("30", 30), ("90", 13), ("365", 12)):
            cols = b(period, -5 * 3600, at)
            self.assertEqual(len(cols), n)
            self.assertTrue(all(x[1] == y[0] for x, y in zip(cols, cols[1:])), period)   # no gaps and no overlaps
            self.assertTrue(cols[0][0] <= at < cols[-1][1], period)
        self.assertEqual(b("7", -5 * 3600, at)[-1][3], "Mon, Dec 28")
        self.assertEqual(b("7", 0, at)[-1][3], "Tue, Dec 29")
        self.assertEqual([b("today", -5 * 3600, at)[h][2] for h in (0, 9, 12, 21)], ["12 AM", "9 AM", "12 PM", "9 PM"])
        self.assertEqual([c[2] for c in b("365", -5 * 3600, at)][::11], ["Jan", "Dec"])

    def test_an_older_database_gains_the_new_parts(self):
        self.shop.db.execute("ALTER TABLE orders DROP COLUMN visit")
        self.shop.db.execute("DROP TABLE visits"); self.shop.db.execute("DROP TABLE hits")
        self.shop.db.close()
        self.shop = Shop(self.tmp.name, self.node, price_fetch=lambda url: dict(self.rate), mailer=lambda *a, **k: None)
        self.shop.tick()
        self.hit()
        self.assertEqual(self.row(self.order(visit=self.V))["visit"], self.V)

    def test_the_biggest_drop_needs_enough_visits(self):
        from hrpay.visits import biggest_drop
        f = lambda *n: [{"step": i + 1, "name": str(i), "n": v} for i, v in enumerate(n)]
        self.assertIsNone(biggest_drop(f(9, 1, 0, 0, 0, 0)))
        w = biggest_drop(f(100, 60, 12, 9, 1, 1))
        self.assertEqual((w["from"]["n"], w["lost"]), (60, 48))


class Http(Base):
    def setUp(self):
        super().setUp()
        self.pub, self.adm = make_servers(self.shop, "127.0.0.1", 0, 0, self.tmp.name)
        for s in (self.pub, self.adm):
            threading.Thread(target=s.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.pub.server_address[1]}"
        self.admin = f"http://127.0.0.1:{self.adm.server_address[1]}"

    def tearDown(self):
        for s in (self.pub, self.adm):
            s.shutdown()
            s.server_close()
        super().tearDown()

    def req(self, url, data=None, headers=None, method=None, raw=None):
        body = raw if raw is not None else (json.dumps(data).encode() if data is not None else None)
        r = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), err.read()

    def test_status_and_order_over_http(self):
        code, headers, body = self.req(self.base + "/v1/status", headers={"Origin": ORIGIN})
        st = json.loads(body)
        self.assertEqual((code, st["open"], len(st["units"]), st["units"][0]["price_xbt"]), (200, True, 4, "4.00000000"))
        self.assertEqual(headers["Access-Control-Allow-Origin"], ORIGIN)
        self.assertNotIn("Python", headers.get("Server", ""))
        self.assertNotIn("USD", body.decode())
        code, _, body = self.req(self.base + "/v1/orders", BUYER, {"Origin": ORIGIN, "Content-Type": "application/json"})
        self.assertEqual(code, 201)
        token = json.loads(body)["token"]
        code, _, body = self.req(self.base + "/v1/orders/" + token, headers={"Origin": ORIGIN})
        self.assertEqual((code, json.loads(body)["state"], json.loads(body)["unit"]), (200, "waiting", "KD-001"))
        self.assertEqual(self.req(self.base + "/v1/orders/" + "A" * 32)[0], 404)
        self.assertEqual(self.req(self.base + "/v1/orders", BUYER, {"Origin": ORIGIN, "Content-Type": "application/json"})[0], 409)

    def test_two_machines_over_http(self):
        self.shop.set_offer(True, "discord", 20, core.now() - 60, core.now() + 3600)
        hdr = {"Origin": ORIGIN, "Content-Type": "application/json"}
        order = {**{k: v for k, v in BUYER.items() if k != "unit"}, "units": ["KD-001", "HS-001"], "offer": "discord", "discount": 20}
        code, _, body = self.req(self.base + "/v1/orders", order, hdr)
        o = json.loads(body)
        self.assertEqual((code, o["amount_xbt"], o["full_xbt"], o["discount_percent"]), (201, "6.40000000", "8.00000000", 20))
        self.assertNotIn("USD", body.decode())
        self.assertEqual(self.req(self.base + "/v1/orders", {**order, "units": ["KD-001", "KD-002"]}, hdr)[0], 409)
        self.assertEqual(self.req(self.base + "/v1/orders", {**order, "units": ["KD-002", "KD-003"], "discount": 50}, hdr)[0], 409)

    def test_photos_are_served_to_everyone_and_nothing_else_is(self):
        name = self.shop.add_photo(self.unit("KD-001")["id"], jpeg())
        code, headers, body = self.req(self.base + "/v1/photos/" + name)
        self.assertEqual((code, headers["Content-Type"]), (200, "image/jpeg"))
        self.assertIn("max-age", headers["Cache-Control"])
        self.assertNotIn(b"GPS", body)
        for path in ("/v1/photos/../shop.db", "/v1/photos/auth.json", "/v1/photos/" + "0" * 24 + ".jpg", "/v1/photos/"):
            self.assertEqual(self.req(self.base + path)[0], 404, path)

    def test_startos_notices_are_for_this_container_only(self):
        self.shop.test_alert()
        n = json.loads(self.req(self.admin + "/api/notices")[2])
        self.assertEqual(n[0]["title"], "Test alert")
        for path in ("/api/notices", f"/api/notices/{n[0]['id']}"):
            self.assertEqual(self.req(self.base + path)[0], 404)                                    # never on the public address
        self.assertEqual(self.req(self.admin + "/api/notices/x", raw=b"", method="POST")[0], 404)
        from hrpay.web import AdminHandler
        real, AdminHandler.is_loopback = AdminHandler.is_loopback, lambda self: False                # as a browser on the network would be
        try:
            self.assertEqual(self.req(self.admin + "/api/notices")[0], 404)
            self.assertEqual(self.req(self.admin + f"/api/notices/{n[0]['id']}", raw=b"", method="POST")[0], 404)
        finally:
            AdminHandler.is_loopback = real
        self.assertEqual(len(self.shop.notices()), 1)
        self.assertEqual(self.req(self.admin + f"/api/notices/{n[0]['id']}", raw=b"", method="POST")[0], 200)
        self.assertEqual(self.shop.notices(), [])

    def test_other_websites_are_refused(self):
        self.assertEqual(self.req(self.base + "/v1/status", headers={"Origin": "https://evil.example"})[0], 403)
        hdr = {"Content-Type": "application/json"}
        self.assertEqual(self.req(self.base + "/v1/orders", BUYER, {**hdr, "Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.req(self.base + "/v1/orders", BUYER, hdr)[0], 403)            # no Origin at all
        self.assertEqual(self.req(self.base + "/v1/orders", BUYER, {"Origin": ORIGIN, "Content-Type": "text/plain"})[0], 415)

    def test_order_creation_is_rate_limited_per_visitor(self):
        hdr = {"Origin": ORIGIN, "Content-Type": "application/json", "X-Forwarded-For": "203.0.114.9"}
        codes = [self.req(self.base + "/v1/orders", {**BUYER, "unit": "KD-999"}, hdr)[0] for _ in range(7)]
        self.assertNotIn(201, codes)
        self.assertNotIn(429, codes[:5])
        self.assertEqual(codes[5:], [429, 429])
        self.assertEqual(self.req(self.base + "/v1/orders", {**BUYER, "unit": "KD-999"}, {**hdr, "X-Forwarded-For": "203.0.114.10"})[0], 409)

    def test_buyers_behind_the_tunnel_do_not_use_up_each_others_tries(self):
        # When the tunnel hides addresses every buyer arrives from the same private one.
        hdr = {"Origin": ORIGIN, "Content-Type": "application/json", "X-Forwarded-For": "10.59.0.1"}
        codes = [self.req(self.base + "/v1/orders", {**BUYER, "unit": "KD-999"}, hdr)[0] for _ in range(32)]
        self.assertEqual((codes[:30].count(409), codes[30:]), (30, [429, 429]))

    def test_visits_are_counted_only_from_the_storefront(self):
        hdr = {"Origin": ORIGIN, "Content-Type": "text/plain;charset=UTF-8", "User-Agent": BROWSER}
        v = {"v": "a" * 32, "k": "view", "p": "/shop/"}
        code, headers, body = self.req(self.base + "/v1/visit", v, hdr)
        self.assertEqual((code, body, headers["Access-Control-Allow-Origin"]), (204, b"", ORIGIN))
        self.assertEqual(self.req(self.base + "/v1/visit", v, {**hdr, "Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.req(self.base + "/v1/visit", v, {"User-Agent": BROWSER})[0], 403)
        self.assertEqual(self.req(self.base + "/v1/visit", {**v, "l": "x" * 2000}, hdr)[0], 413)
        self.assertEqual(self.req(self.base + "/v1/visit", raw=b"nonsense", headers=hdr)[0], 400)
        self.assertEqual(self.req(self.base + "/v1/visit", raw=b"[1]", headers=hdr)[0], 204)
        self.assertEqual(self.req(self.base + "/v1/visit")[0], 404)                               # nothing to read back
        self.assertEqual(self.req(self.base + "/analytics")[0], 404)
        r = self.shop.visits.report("7")
        self.assertEqual((r["visits"], r["views"]), (1, 1))

    def test_oversized_body_is_refused(self):
        hdr = {"Origin": ORIGIN, "Content-Type": "application/json"}
        self.assertEqual(self.req(self.base + "/v1/orders", {**BUYER, "name": "x" * 20000}, hdr)[0], 413)

    def test_public_port_has_no_admin_and_admin_needs_a_password(self):
        for path in ("/", "/login", "/settings", "/units", "/unit/1", "/api/summary", "/order/1", "/static/admin.js"):
            self.assertEqual(self.req(self.base + path)[0], 404, path)
        self.assertEqual(self.req(self.base + "/unit/1/photo", raw=jpeg(), headers={"Content-Type": "image/jpeg"})[0], 404)
        code, _, body = self.req(self.admin + "/")
        self.assertIn(b"No password yet", body)   # redirected to the sign-in page
        self.assertNotIn(b"Orders</h1>", body)
        core.save_password(self.tmp.name, "a-long-test-password")
        for path in ("/settings", "/units", "/unit/1", "/analytics"):
            code, _, body = self.req(self.admin + path)
            self.assertIn(b"Sign in", body)
            self.assertNotIn(b"Shop wallet key", body)
            self.assertNotIn(b"KD-001", body)
        self.assertEqual(self.req(self.admin + "/unit/1/photo", raw=jpeg(), headers={"Content-Type": "image/jpeg"})[0], 403)
        self.assertEqual(self.unit("KD-001")["photos"], "[]")

    def test_admin_sign_in_and_actions(self):
        import http.cookiejar, re, urllib.parse
        core.save_password(self.tmp.name, "a-long-test-password")
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        post = lambda path, **f: opener.open(self.admin + path, urllib.parse.urlencode(f).encode(), timeout=10).read().decode()
        get = lambda path: opener.open(self.admin + path, timeout=10).read().decode()
        self.assertIn("Wrong password", post("/login", password="nope"))
        page = post("/login", password="a-long-test-password")
        self.assertIn("Open for orders", page)
        self.assertIn("4 units for sale", page)
        csrf = re.search(r"name='csrf' value='([^']+)'", page).group(1)
        try:
            post("/units/add", model="kd-box", price_usd="1", csrf="wrong")
            self.fail("a form without the right token must be refused")
        except urllib.error.HTTPError as err:
            self.assertEqual(err.code, 403)
        self.assertEqual(len(self.shop.units()), 4)

        # Add a unit, fill it in, upload a photo, put it on sale.
        page = post("/units/add", model="hs-box", price_usd="385", csrf=csrf)
        self.assertIn("Unit HS-002", page)
        uid = self.unit("HS-002")["id"]
        page = post(f"/unit/{uid}/save", csrf=csrf, status="for_sale", price_usd="390", hashrate="232 GH/s", hw_errors="0.1%",
                    noise="36 dB", cosmetic="Clean", cleaned="1", extra="Fan replaced: No")
        self.assertIn("Saved.", page)
        u = self.unit("HS-002")
        self.assertEqual((u["status"], u["price_usd"], u["cleaned"], u["hashrate"]), ("for_sale", 390.0, 1, "232 GH/s"))
        page = post(f"/unit/{uid}/save", csrf=csrf, status="for_sale", price_usd="390", hashrate="232 GH/s", hw_errors="", noise="", cosmetic="", extra="")
        self.assertEqual(self.unit("HS-002")["cleaned"], 0)     # an unticked box means not cleaned
        up = urllib.request.Request(self.admin + f"/unit/{uid}/photo", data=jpeg(), headers={"Content-Type": "image/jpeg", "X-CSRF": csrf})
        self.assertEqual(opener.open(up, timeout=10).status, 201)
        name = json.loads(self.unit("HS-002")["photos"])[0]
        self.assertIn(f"/photo/{name}", get(f"/unit/{uid}"))
        self.assertNotIn(b"GPS", opener.open(self.admin + f"/photo/{name}", timeout=10).read())
        self.assertIn("HS-002", get("/units"))
        self.assertIn("No visits counted yet", get("/analytics"))
        self.shop.visits.record({"v": "b" * 32, "k": "view", "p": "/shop/unit/", "u": "HS-002", "r": "discord.com"}, BROWSER)
        self.shop.visits.record({"v": "b" * 32, "k": "click", "p": "/shop/unit/", "u": "HS-002", "l": "<script>alert(1)</script>", "d": "x"}, BROWSER)
        for period in ("today", "7", "30", "90", "365", "junk"):
            page = get("/analytics?period=" + period)
            self.assertIn("HS-002", page)
            self.assertIn("discord.com", page)
            self.assertIn("&lt;script&gt;", page)
            self.assertNotIn("<script>alert", page)
        self.assertIn("hrtz", get("/static/analytics.js"))

        # The offer: set in the owner's own time zone, then tried on a test order before it starts.
        self.assertIn("20% off two machines", get("/settings"))
        jar.set_cookie(http.cookiejar.Cookie(0, "hrtz", "-300", None, False, "127.0.0.1", True, False, "/", True, False, None, False, None, None, {}))
        page = post("/offer", csrf=csrf, on="1", percent="15", source="Discord", starts="2031-01-04T00:00", ends="2031-01-05T00:00")
        self.assertEqual({k: self.shop.get("offer")[k] for k in ("on", "percent", "source")}, {"on": True, "percent": 15, "source": "discord"})
        self.assertEqual(self.shop.get("offer")["starts"], 1925269200)          # midnight in Indiana, not in UTC
        self.assertIn("Offer saved", page)
        self.assertIn("ended" if core.now() > 1925269200 else "starts Jan 4", page)
        self.assertIn("Not done", post("/offer", csrf=csrf, on="1", percent="15", source="discord", starts="", ends=""))
        page = post("/test", csrf=csrf, unit="KD-001", unit2="HS-002", email="me@example.com", offer="1")
        for part in ("Item 1", "Item 2", "KD-001", "HS-002", "15% off for the discord offer", "of the amount due"):
            self.assertIn(part, page)
        self.assertIn("(15% off)", get("/"))
        self.assertIn("Not done", post("/test", csrf=csrf, unit="KD-001", unit2="KD-001", email="me@example.com"))
        post("/offer", csrf=csrf, percent="15", source="discord", starts="2031-01-04T00:00", ends="2031-01-05T00:00")
        self.assertIn("The offer is switched off", get("/settings"))
        self.assertIn("fetch(", get("/static/admin.js"))
        post(f"/unit/{uid}/photo-delete", csrf=csrf, name=name)
        self.assertEqual(self.unit("HS-002")["photos"], "[]")

        # A test order on a draft unit.
        post("/units/add", model="kd-box", price_usd="1", csrf=csrf)
        page = post("/test", unit="KD-004", email="me@example.com", csrf=csrf)
        self.assertIn("Test order created", page)
        self.assertIn("bc1qfake", page)
        self.assertIn("unit KD-004", page)
        self.assertFalse(self.shop.unit_held(self.unit("KD-004")["id"]))

        page = post("/settings", csrf=csrf, **{"lock_minutes": "20", "confirmations": "2", "retention_days": "60", "reuse_days": "7",
                    "countries": "US, CA", "site_url": "https://hashrate-reserve.shop", "smtp_host": "", "smtp_port": "465",
                    "smtp_from": "", "smtp_user": "", "hook_url": ""})
        self.assertIn("Saved.", page)
        self.assertNotIn("price in USD", page)                   # prices live on units now
        self.assertEqual(self.shop.get("countries"), ["US", "CA"])
        base = {"countries": "US", "site_url": "https://hashrate-reserve.shop", "smtp_from": "",
                "hook_url": "https://script.google.com/macros/s/x/exec"}
        self.assertIn("No email method is set up", get("/"))
        post("/settings", csrf=csrf, **base)
        self.assertIn("No alert address is set", get("/"))        # said on the Orders screen until it is fixed
        self.assertIn("No alert address is set", get("/settings"))
        self.assertIn("1 to 3 email addresses", post("/settings", csrf=csrf, alert_to="me@example.com, nope", **base))
        page = post("/settings", csrf=csrf, alert_to="me@example.com, two@example.com", **base)
        self.assertIn("Alerts are emailed to me@example.com, two@example.com", page)
        self.assertNotIn("No alert address is set", get("/"))
        self.assertIn("Test alert on its way to me@example.com", post("/test-alert", csrf=csrf))
        self.assertIn("Alert to you: new order", post("/test", unit="KD-004", email="me@example.com", csrf=csrf))
        post("/pause", paused="1", csrf=csrf)
        self.assertEqual(self.shop.status()["reason"], "paused")


if __name__ == "__main__":
    unittest.main()

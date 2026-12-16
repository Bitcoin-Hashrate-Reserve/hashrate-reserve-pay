# Hashrate Reserve Pay

The payment service behind [hashrate-reserve.shop](https://hashrate-reserve.shop), packaged for StartOS.

It takes an order from the storefront, locks the XBT price, gives the order its own receiving address from a
watch-only wallet in the owner's node, and marks the order paid once the payment confirms. It holds a public key
only. It cannot send coins.

This repository is private. Do not publish it or add it to a registry.

## What is in here

| Folder | What it is |
| --- | --- |
| `service/hrpay/` | The service itself. Python standard library only, no packages to install. |
| `service/tests/` | Tests that run against a simulated node and price feed. |
| `service/Dockerfile` | The image StartOS runs. |
| `startos/` | The StartOS package: interfaces, node dependency, health checks, Set Password action. |
| `icon.png` | A plain placeholder. Replace it with your own 256 by 256 PNG. |

## The two interfaces

| Interface | Port | Who reaches it | What it answers |
| --- | --- | --- | --- |
| Shop Checkout | 8080 | Buyers, through StartTunnel | `GET /v1/status`, `POST /v1/orders`, `GET /v1/orders/CODE`, `GET /v1/health` |
| Admin | 8081 | The owner, on the home network and Tor | Orders, units and their photos, shipping, settings, test orders |

The checkout refuses requests from any website other than the storefront address saved in Settings.

## Run the tests

From the `service` folder:

```
python3 -m unittest discover -s tests -v
```

## Build the package

Inside your StartOS packaging workspace, from this repository's folder:

```
npm ci
```

```
make x86
```

That produces `hashrate-reserve-pay_x86_64.s9pk` to sideload on the Start9.

## How it reaches the node

The same way Crossbill does: the node's RPC address on the StartOS bridge, and the node's cookie file from a
read-only mount. The cookie gives full access to the node, so the limit is enforced in this service: `NodeRpc`
in `service/hrpay/core.py` passes on only the calls in its `METHODS` list, none of which can spend, and it opens
only its own wallet, `hashrate-reserve`, which is created with private keys disabled.

## Settings that matter for privacy

- Give a public domain to **Shop Checkout** only, through the StartTunnel gateway. Leave **Admin** private.
- Route this service's outbound traffic through the StartTunnel gateway, so xbt.live and the mail server see
  the VPS address and not the home address.
- For order emails, a relay that accepts mail from the VPS address with no password (Google Workspace's SMTP
  relay can be set up this way) is safer than saving a mailbox password here.

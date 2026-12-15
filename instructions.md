# Hashrate Reserve Pay

The payment service behind hashrate-reserve.shop. It holds a public key only and can never send coins.

## What you get on StartOS

- **Shop Checkout:** what the storefront talks to. It answers three things only: create an order, read one order's status, and read stock. This is the interface to publish through StartTunnel.
- **Admin:** your private screen for orders, stock, shipping and settings, behind one password. Keep it on your home network and Tor. Never give it a public domain.
- **Health checks** on this page: whether the checkout answers, and whether the shop is open.

## Getting set up

1. **Run Set Password.** Copy the password into your password manager. It is shown only once.
2. **Start the service,** open **Admin** and sign in.
3. **Settings, Shop wallet key:** paste the account public key (xpub) of a wallet account made only for the shop. Private keys are refused.
4. **Orders, Stock:** set how many of each machine you have.
5. **Test order:** lower a price to 1 USD in Settings, create a test order, pay it from a phone wallet, and watch it reach Paid. Put the price back afterward.
6. **Go public:** on the **Shop Checkout** interface, add the public domain through your StartTunnel gateway with a Let's Encrypt certificate. Leave **Admin** private.

## Good to know

- The service reads the XBT price from xbt.live. If the price or the node is unavailable, the shop closes itself until they return.
- Refunds are sent by hand from your own wallet. The admin screen only records them.
- Buyers' names, addresses and emails are deleted a set number of days after an order ships.
- Everything is stored in this service's volume and is included in StartOS backups.

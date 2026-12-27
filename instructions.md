# Hashrate Reserve Pay

The payment service behind hashrate-reserve.shop. It holds a public key only and can never send coins.

## What you get on StartOS

- **Shop Checkout:** what the storefront talks to. It answers three things only: create an order, read one order's status, and read the units for sale with their photos. This is the interface to publish through StartTunnel.
- **Admin:** your private screen for orders, units, shipping and settings, behind one password. Keep it on your home network and Tor. Never give it a public domain.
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

## Units

Every machine is listed as its own unit, under **Units** in Admin.

- **Add a unit:** pick the model and a price in USD. The price is never shown to buyers. The website shows only the live XBT amount.
- **Details:** average hashrate, hardware error rate, noise, cosmetic condition, whether you manually cleaned it (fan blades and metal internal casing), and any extra details you type as `Label: value`, one per line.
- **Photos:** up to 8 per unit. They are shrunk in your browser before upload and any location data inside them is removed. The first photo is the one on the unit's card.
- **Status:** Draft is hidden from the website. For sale is listed. A unit turns to Sold by itself when its order is paid. If you cancel or refund a paid order, the unit goes back to Draft so you decide whether to list it again.
- One unit per order. While a buyer is paying for a unit, the website shows it as Reserved.

## Order emails

Every order email goes into an outbox first. If the mail service does not accept it, the service tries again by itself: after 20 seconds, 1 minute, 3 minutes, 10 minutes, and then at longer gaps for about a day. Open an order in Admin to see its **Emails** table: each email shows Sent, Not sent yet (with the reason and the next try), or Not sent (given up). The Orders screen shows a line when any email is waiting or has been given up. The text of an email is deleted from the outbox as soon as it is sent.

## Order alerts to you

You are told about an order three times at most: when it is placed, when it is paid and ready to ship, and when it needs attention (a late or short payment).

- **By email**, to the address under **Order alerts to you** in Settings. Use an address you read on your phone, and not the shop address itself: Gmail can leave mail you send to yourself out of the inbox. Alerts use the same outbox as order emails, so a failed one is tried again.
- **In StartOS**, under Notifications, within about a minute. The service's own page also has an **Orders** health check with how many orders are waiting, to ship, or need attention.

Alerts never hold the buyer's name, address or email. Use **Send test alert** in Settings to check both. Test orders alert you too, and say Test in the title.

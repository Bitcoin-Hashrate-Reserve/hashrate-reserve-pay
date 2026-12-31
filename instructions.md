# Hashrate Reserve Pay

The payment service behind hashrate-reserve.shop. It holds a public key only and can never send coins.

## What you get on StartOS

- **Shop Checkout:** what the storefront talks to. It does four things only: create an order, read one order's status, read the units for sale with their photos, and count visits to the storefront. This is the interface to publish through StartTunnel.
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

## Analytics

The **Analytics** screen in Admin shows, for today, 7 days, 30 days, 90 days or 12 months:

- **Traffic:** visits over time, in your browser's own time zone.
- **From visit to sale:** how many visits opened a unit's page, opened checkout, started the form, placed an order and paid, and where most of them stop.
- **Orders left unpaid:** buyers who got payment details and did not pay before the price hold ended.
- **Interest in each unit, Pages, Most clicked, and Where visits come from.**

The service counts visits itself. No outside company is involved. It keeps the page, the hour, the site that linked to yours, phone or computer, and a random number for each visit. It never keeps a network address or anything a buyer types. An order is tied to its visit only until the order is paid or ends. Counts are deleted after 13 months.

- **Leave yourself out:** open the storefront's Privacy page in each browser you use and click **Do not count my visits**.
- **See where a link was shared:** apps such as Discord do not say where a visitor came from. Add a tag to the link you post, for example `https://hashrate-reserve.shop/?utm_source=discord`.
- Visits are not counted while this service is off.

## Two machines in one order, and the offer

A buyer can put one or two machines in an order. Both are held while the buyer pays, both are marked sold when the payment is confirmed, and both come back as drafts if you cancel or refund a paid order. The order page in Admin shows each machine's share of the amount, which is the figure to use if you refund only one of them.

Under **Settings > Offer on two machines** you can take a percentage off orders of two machines from buyers who came through your tagged link. The first offer is already set: 20% off for the `discord` tag, on January 4th, 2027, midnight to midnight in Indiana.

- The discount is worked out by this service. A buyer's browser cannot set it.
- Anyone who has the link gets the offer. There is no way to tell who is really a member of your group.
- To try it before it starts, use **Test order**, pick two units, and tick the offer box. Test orders do not hold or sell anything.

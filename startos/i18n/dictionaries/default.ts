export const DEFAULT_LANG = 'en_US'

const dict = {
  // interfaces.ts
  'Shop Checkout': 0,
  'What the storefront talks to: order creation, order status and stock. Publish this one through StartTunnel.': 1,
  Admin: 2,
  'Your private admin screen, behind the password from the Set Password action. Keep it on your home network and Tor.': 3,

  // actions/setPassword.ts
  'Set Password': 4,
  'Make a new random password for signing in to the admin screen. Every open session is signed out.': 5,
  'This replaces the current password, and every open session is signed out.': 6,
  'Admin Password': 7,
  'Sign in to the admin screen with this password. It is shown only now: keep it in your password manager.': 8,

  // init/watchPassword.ts
  'Set the password for signing in to the admin screen': 9,

  // main.ts
  Checkout: 10,
  'The checkout is ready': 11,
  'The checkout is not ready': 12,
  Shop: 13,
  'The service did not answer': 14,
  'Paused: new orders are switched off in the admin screen': 15,
  'Add the shop wallet key in the admin screen under Settings': 16,
  'Closed: the node is not answering': 17,
  'Closed: the XBT price is unavailable': 18,

  // dependencies.ts
  'The payment service watches for payments through a watch-only wallet in your Bitcoin node, which must follow the BLAKE2b chain.': 19,
  'The payment service keeps its watch-only wallet in the node, so the node’s wallet must be on.': 20,

  // main.ts, order alerts
  'Open for orders': 21,
  Orders: 22,
} as const

/**
 * Plumbing. DO NOT EDIT.
 */
export type I18nKey = keyof typeof dict
export type LangDict = Record<(typeof dict)[I18nKey], string>
export default dict

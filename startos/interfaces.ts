import { i18n } from './i18n'
import { sdk } from './sdk'
import { adminPort, publicPort } from './utils'

export const publicHostId = 'checkout'
export const publicInterfaceId = 'checkout'
export const adminHostId = 'admin'
export const adminInterfaceId = 'admin'

export const setInterfaces = sdk.setupInterfaces(async ({ effects }) => {
  // What buyers' browsers reach. This is the one to give a public domain
  // through StartTunnel. It answers order creation, order status and stock.
  const checkoutHost = sdk.MultiHost.of(effects, publicHostId)
  const checkoutOrigin = await checkoutHost.bindPort(publicPort, {
    protocol: 'http',
    preferredExternalPort: 80,
  })
  const checkout = sdk.createInterface(effects, {
    name: i18n('Shop Checkout'),
    id: publicInterfaceId,
    description: i18n(
      'What the storefront talks to: order creation, order status and stock. Publish this one through StartTunnel.',
    ),
    type: 'api',
    masked: false,
    schemeOverride: null,
    username: null,
    path: '',
    query: {},
  })

  // The owner's screen. Never give this one a public domain.
  const adminHost = sdk.MultiHost.of(effects, adminHostId)
  const adminOrigin = await adminHost.bindPort(adminPort, {
    protocol: 'http',
    preferredExternalPort: 80,
  })
  const admin = sdk.createInterface(effects, {
    name: i18n('Admin'),
    id: adminInterfaceId,
    description: i18n(
      'Your private admin screen, behind the password from the Set Password action. Keep it on your home network and Tor.',
    ),
    type: 'ui',
    masked: false,
    schemeOverride: null,
    username: null,
    path: '',
    query: {},
  })

  return [
    await checkoutOrigin.export([checkout]),
    await adminOrigin.export([admin]),
  ]
})

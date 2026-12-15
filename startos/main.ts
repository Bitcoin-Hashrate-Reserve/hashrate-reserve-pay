import { manifest as bitcoinManifest } from 'bitcoin-core-startos/startos/manifest'
import {
  rpccookiefile,
  rpcHostId,
  rpcPort,
} from 'bitcoin-core-startos/startos/utils'
import { i18n } from './i18n'
import { sdk } from './sdk'
import {
  adminPort,
  appCommand,
  appEnv,
  bitcoindMount,
  dataMounts,
  imageId,
  publicPort,
} from './utils'

// What the service's /api/summary answers this container (from 127.0.0.1 only).
type Summary = {
  node_error: string
  reason: string
  to_ship: number
  attention: number
  waiting: number
}

const readSummary = async (): Promise<Summary | null> => {
  try {
    const res = await fetch(`http://127.0.0.1:${adminPort}/api/summary`)
    return res.ok ? ((await res.json()) as Summary) : null
  } catch {
    return null
  }
}

export const main = sdk.setupMain(async ({ effects }) => {
  // Null while the node isn't installed: the setting is then left out, and
  // the .const() restarts the service once it appears.
  const rpc = await sdk.host
    .getBridgeAddress(effects, {
      packageId: 'bitcoind',
      hostId: rpcHostId,
      internalPort: rpcPort,
      ssl: false,
    })
    .const()

  const env: Record<string, string> = {
    ...appEnv,
    HRPAY_HOST: '0.0.0.0',
    HRPAY_PUBLIC_PORT: String(publicPort),
    HRPAY_ADMIN_PORT: String(adminPort),
    HRPAY_RPC_COOKIE_FILE: `${bitcoindMount}/${rpccookiefile}`,
  }
  if (rpc) env.HRPAY_RPC_URL = `http://${rpc}`

  return sdk.Daemons.of(effects)
    .addDaemon('primary', {
      subcontainer: sdk.SubContainer.of(
        effects,
        { imageId },
        dataMounts.mountDependency<typeof bitcoinManifest>({
          dependencyId: 'bitcoind',
          volumeId: 'main',
          subpath: null,
          mountpoint: bitcoindMount,
          readonly: true,
        }),
        'hashrate-reserve-pay',
      ),
      // Root, as the node's cookie file is readable by its owner only.
      exec: { command: appCommand, user: 'root', env },
      ready: {
        display: i18n('Checkout'),
        fn: () =>
          sdk.healthCheck.checkWebUrl(
            effects,
            `http://127.0.0.1:${publicPort}/v1/health`,
            {
              successMessage: i18n('The checkout is ready'),
              errorMessage: i18n('The checkout is not ready'),
            },
          ),
      },
      requires: [],
    })
    .addHealthCheck('shop', {
      ready: {
        display: i18n('Shop'),
        fn: async () => {
          const s = await readSummary()
          if (!s)
            return {
              result: 'failure',
              message: i18n('The service did not answer'),
            }
          if (s.reason === 'paused')
            return {
              result: 'disabled',
              message: i18n(
                'Paused: new orders are switched off in the admin screen',
              ),
            }
          if (s.reason === 'not_set_up')
            return {
              result: 'disabled',
              message: i18n(
                'Add the shop wallet key in the admin screen under Settings',
              ),
            }
          if (s.reason === 'node_unavailable')
            return {
              result: 'failure',
              message: s.node_error
                ? `Closed: ${s.node_error}`
                : i18n('Closed: the node is not answering'),
            }
          if (s.reason === 'price_unavailable')
            return {
              result: 'failure',
              message: i18n('Closed: the XBT price is unavailable'),
            }
          const parts = [`${s.to_ship} to ship`, `${s.waiting} waiting`]
          if (s.attention) parts.push(`${s.attention} need attention`)
          return {
            result: 'success',
            message: `Open for orders. ${parts.join(', ')}`,
          }
        },
      },
      requires: ['primary'],
    })
})

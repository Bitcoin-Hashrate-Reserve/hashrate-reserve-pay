import { autoconfig } from 'bitcoin-core-startos/startos/actions/config/autoconfig'
import { i18n } from './i18n'
import { sdk } from './sdk'

// '*': a range cannot name a flavor, and the BLAKE2b chain is a flavor of
// bitcoind. The service itself refuses a node on another chain.
const bitcoin = sdk.Dependency.required('bitcoind', {
  description: i18n(
    'The payment service watches for payments through a watch-only wallet in your Bitcoin node, which must follow the BLAKE2b chain.',
  ),
  metadata: {
    title: 'Bitcoin',
    icon: 'https://raw.githubusercontent.com/Start9Labs/bitcoin-core-startos/feec0b1dae42961a257948fe39b40caf8672fce1/dep-icon.svg',
  },
  versionRange: '*',
  kind: 'running',
  healthChecks: ['bitcoind'],
}).withInit(async (effects) => {
  await sdk.action.createTask(effects, 'bitcoind', autoconfig, 'critical', {
    input: {
      kind: 'partial',
      accept: [{ wallet: { enable: true } }],
      set: { wallet: { enable: true } },
    },
    when: { condition: 'input-not-matches', once: false },
    reason: i18n(
      'The payment service keeps its watch-only wallet in the node, so the node’s wallet must be on.',
    ),
  })
})

export const dependencies = sdk.Dependencies.of().addDependency(bitcoin)

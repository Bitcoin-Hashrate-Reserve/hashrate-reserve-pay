import { setupManifest } from '@start9labs/start-sdk'
import { long, short } from './i18n'

export const manifest = setupManifest({
  id: 'hashrate-reserve-pay',
  title: 'Hashrate Reserve Pay',
  license: 'Proprietary',
  packageRepo:
    'https://github.com/Bitcoin-Hashrate-Reserve/hashrate-reserve-pay',
  upstreamRepo:
    'https://github.com/Bitcoin-Hashrate-Reserve/hashrate-reserve-pay',
  marketingUrl: 'https://hashrate-reserve.shop',
  donationUrl: null,
  description: { short, long },
  volumes: ['main'],
  images: {
    'hashrate-reserve-pay': {
      source: {
        dockerBuild: {
          workdir: './service',
          dockerfile: './service/Dockerfile',
        },
      },
      arch: ['x86_64'],
    },
  },
})

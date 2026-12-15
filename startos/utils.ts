import { T } from '@start9labs/start-sdk'
import { sdk } from './sdk'

export const publicPort = 8080
export const adminPort = 8081
export const dataDir = '/data'
export const bitcoindMount = '/mnt/bitcoin'
export const imageId = 'hashrate-reserve-pay'

// Passed explicitly on every run: the module lives in /app inside the image.
export const appCommand: [string, ...string[]] = ['python3', '-m', 'hrpay']
export const appEnv = {
  PYTHONPATH: '/app',
  PYTHONUNBUFFERED: '1',
  PYTHONDONTWRITEBYTECODE: '1',
  HRPAY_DATA_DIR: dataDir,
}

export const dataMounts = sdk.Mounts.of().mountVolume({
  volumeId: 'main',
  subpath: null,
  mountpoint: dataDir,
  readonly: false,
})

/**
 * Runs the service's own command line (`python3 -m hrpay …`) against the data
 * volume, in a throwaway container. As root, like the daemon.
 */
export const runAppCommand = (
  effects: T.Effects,
  name: string,
  args: string[],
) =>
  sdk.SubContainer.withTemp(effects, { imageId }, dataMounts, name, (sub) =>
    sub.execFail([...appCommand, ...args], {
      user: 'root',
      env: appEnv,
    }),
  )

import { FileHelper, z } from '@start9labs/start-sdk'
import { sdk } from '../sdk'

// Written only by the service (`set-password`): the admin password's PBKDF2
// hash. Read here to know whether a password has been set.
const shape = z.looseObject({
  hash: z.string().optional().catch(undefined),
})

export const authJson = FileHelper.json(
  { base: sdk.volumes.main, subpath: '/auth.json' },
  shape,
)

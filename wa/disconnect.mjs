// Which disconnects stop the bridge for good, and why.
//
// Baileys gives any WebSocket-level failure (TLS, DNS, reset) status 500, the same
// code as DisconnectReason.badSession. Such a 500 is a network drop, not a broken
// session: it is retried like other network errors instead of stopping the service.
import { DisconnectReason } from 'baileys'

export const FATAL = {
  [DisconnectReason.loggedOut]: 'device unlinked (logged out of WhatsApp on this device or removed it in "Linked devices")',
  [DisconnectReason.forbidden]: 'WhatsApp denied access (403) — possibly a ban or a restriction',
  [DisconnectReason.connectionReplaced]: 'the session was taken over by another connection with the same keys (440)',
  [DisconnectReason.multideviceMismatch]: 'multi-device mismatch (411)',
  [DisconnectReason.badSession]: 'session is corrupted (500)',
}

export function isNetworkError (error) {
  const msg = String(error?.message || '')
  return msg.startsWith('WebSocket Error') || /certificate|ECONN|ENOTFOUND|EAI_AGAIN|ETIMEDOUT|socket hang up/i.test(msg)
}

/** Text of the fatal reason, or null when the disconnect is not fatal. */
export function fatalReason (statusCode, error) {
  if (!FATAL[statusCode]) return null
  if (statusCode === DisconnectReason.badSession && isNetworkError(error)) return null
  return FATAL[statusCode]
}

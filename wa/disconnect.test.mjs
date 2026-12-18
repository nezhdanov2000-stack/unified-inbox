// node --test wa/  — which disconnects stop the bridge
import test from 'node:test'
import assert from 'node:assert/strict'
import { Boom } from '@hapi/boom'
import { DisconnectReason } from 'baileys'
import { fatalReason } from './disconnect.mjs'

test('a 500 from a WebSocket/TLS error is a network drop, not a broken session', () => {
  const tls = new Boom('WebSocket Error (unable to verify the first certificate)', { statusCode: 500 })
  assert.equal(fatalReason(500, tls), null)
  const dns = new Boom('WebSocket Error (getaddrinfo EAI_AGAIN web.whatsapp.com)', { statusCode: 500 })
  assert.equal(fatalReason(500, dns), null)
})

test('a real bad session and other fatal codes still stop', () => {
  assert.match(fatalReason(DisconnectReason.badSession, new Boom('Bad MAC', { statusCode: 500 })), /corrupted/)
  assert.match(fatalReason(DisconnectReason.loggedOut, new Boom('Connection Failure', { statusCode: 401 })), /unlinked/)
  assert.ok(fatalReason(DisconnectReason.forbidden, undefined))
})

test('ordinary network codes are not fatal', () => {
  for (const c of [408, 428, 503, undefined]) assert.equal(fatalReason(c, new Boom('x', { statusCode: c })), null)
})

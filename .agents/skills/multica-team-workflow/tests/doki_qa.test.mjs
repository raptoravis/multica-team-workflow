import test from 'node:test'
import assert from 'node:assert/strict'
import { acquireAccount, ensureStory, freeDialogue, freeReceipt, freeRequest, qaEmail, rtcHandshake, verifyDeployment } from '../scripts/doki_qa.mjs'

test('dialogue settlement requires a matching free receipt in this browser', () => {
  const body = {packId:'p1', feeSource:'launch', amountMax:0}
  const chargeId = 'ch_' + '1'.repeat(24)
  const receipt = {capability:'play.chat', amount:0, paidAmount:0, bonusAmount:0, chargeId,
    status:'reserved', feeSource:'launch', packId:'p1'}
  assert.ok(freeDialogue(receipt, body))
  for (const change of [{amount:1}, {paidAmount:1}, {feeSource:'paid'}, {packId:'p2'}, {capability:'other'}]) {
    assert.ok(!freeDialogue({...receipt, ...change}, body))
  }
  for (const verb of ['settle','release']) {
    const path = '/api/billing/charges/' + chargeId + '/' + verb
    assert.ok(!freeRequest(path, null, new Set([chargeId])))
    assert.ok(freeRequest(path, null, new Set(), new Set([chargeId])))
  }
})

test('only the dev RTC handshake can reach the four exact provider endpoints', () => {
  const headers = { origin: 'https://dev.aimeng.ai' }
  const url = 'https://webrtc2-2.ap.sd-rtn.com/api/v2/transpond/webrtc?v=2'
  for (const host of ['webrtc2-ap-web-1.agora.io', 'webrtc2-ap-web-3.agora.io',
    'webrtc2-2.ap.sd-rtn.com', 'webrtc2-4.ap.sd-rtn.com']) {
    assert.ok(rtcHandshake(new URL(url.replace('webrtc2-2.ap.sd-rtn.com', host)), 'POST', headers))
  }
  for (const other of [url + '&more=1', url.replace('https:', 'http:'), url.replace('.com', '.com.example'),
    url.replace('webrtc?', 'other?'), url.replace('.com', '.com:444')]) {
    assert.ok(!rtcHandshake(new URL(other), 'POST', headers))
  }
  assert.ok(!rtcHandshake(new URL(url), 'PUT', headers))
  const config = new URL('https://cds-ap-web-1.agora.io/api/v1?action=config')
  assert.ok(rtcHandshake(config, 'POST', headers))
  config.search = '?action=other'
  assert.ok(!rtcHandshake(config, 'POST', headers))
  assert.ok(!rtcHandshake(new URL(url), 'POST', {}))
  assert.ok(!rtcHandshake(new URL(url), 'POST', {...headers, authorization: 'unexpected'}))
})

test('a live trial requires a confirmed zero-cost reservation', () => {
  const receipt = {trial:true, hold:0, held:0, perMinute:0, charged:0, status:'reserved', chargeId:'ch_fef1'}
  assert.ok(freeReceipt(receipt))
  for (const change of [{trial:false}, {charged:1}, {held:1}, {status:'released'}, {perMinute:1}, {chargeId:''}]) {
    assert.ok(!freeReceipt({...receipt, ...change}))
  }
})

test('both languages reuse one private draft even after a lost fork response', async () => {
  const projects = []
  let posts = 0
  const api = async (path, opts) => {
    if (path === '/api/studio/projects') return { projects }
    if (path === '/api/plaza') return { market: [
      { title: 'Escape from Manhattan', language: 'en', packId: 'escape_manhattan_en', playable: true },
      { title: '奪回我的週末', language: 'zh-TW', packId: 'creator_6ff052c3fa29effcf2c215f7bf1cef3a', playable: true },
    ] }
    if (path === '/api/creator/packs/summary') {
      return projects.map(p => ({ ...p, published: false, versionKind: 'draft' }))
    }
    assert.equal(path, '/api/studio/projects/fork')
    assert.equal(opts.method, 'POST')
    projects.push({ packId: 'target-' + ++posts, title: opts.data.title, ownerUserId: '42',
      visibility: 'private', currentVersion: {status: 'draft'} })
    throw Error('lost response')
  }
  for (const locale of ['en', 'zh']) {
    const draft = await ensureStory(locale, 42, api)
    assert.deepEqual(await ensureStory(locale, 42, api), draft)
    await assert.rejects(ensureStory(locale, 99, api), /unsafe/)
  }
  projects[0].visibility = 'public'
  await assert.rejects(ensureStory('en', 42, api), /unsafe/)
  projects.push(projects[1])
  await assert.rejects(ensureStory('zh', 42, api), /Ambiguous/)
  await assert.rejects(ensureStory('ja', 42, api), /Unknown/)
  assert.equal(posts, 2)
})

test('fixed dev emails are reused after release and never shared concurrently', async () => {
  const pool = []
  try {
    for (let n = 0; n < 3; n++) pool.push(await acquireAccount())
    assert.equal(new Set(pool.map(a => a.email)).size, 3)
    await assert.rejects(acquireAccount, /busy/)
    const first = pool.shift()
    first.release()
    pool.push(await acquireAccount())
    assert.equal(pool.at(-1).email, first.email)
    assert.match(first.email, /^qa-mtw-dev-.*@e2e\.dokiworlds\.local$/)
    for (const invalid of [undefined, 'personal@example.org', 4]) assert.throws(() => qaEmail(invalid))
  } finally {
    for (const slot of pool) slot.release()
  }
})

test('only free gameplay requests and the verified live trial can proceed', () => {
  const trials = new Set(['ch_fef1'])
  const allows = (path, body) => freeRequest('/api/billing/' + path, body, trials)
  assert.ok(allows('play-chat/quote'))
  assert.ok(allows('play-chat/reserve', {amountMax:0, feeSource:'launch'}))
  assert.ok(allows('live-chat/reserve', {expectedFree:true}))
  assert.ok(allows('live-chat/ch_fef1/settle'))
  assert.ok(!allows('live-chat/ch_dead/tick'))
  assert.ok(!allows('live-chat/reserve', {expectedFree:false}))
  assert.ok(!allows('play-chat/reserve', {amountMax:2, feeSource:'free'}))
  assert.ok(!allows('play-chat/reserve', {amountMax:0, feeSource:'diamond'}))
  assert.ok(!allows('topup'))
  assert.ok(!allows('orders'))
  assert.ok(!freeRequest('/api/ops/config', null, trials))
})

test('refuse to sign in on the wrong branch or build', () => {
  const sha = 'a'.repeat(40)
  const dev = {branch: 'dev', commit: sha.slice(0, 12)}
  verifyDeployment(dev, sha)
  for (const change of [{branch: 'master'}, {commit: 'a'}, {commit: 'b'.repeat(12)}]) {
    assert.throws(() => verifyDeployment({...dev, ...change}, sha))
  }
  assert.throws(() => verifyDeployment(dev, dev.commit))
})

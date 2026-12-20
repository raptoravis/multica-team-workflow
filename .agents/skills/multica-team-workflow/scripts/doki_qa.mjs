// Only for the DokiWorlds dev deployment. Never reuse a personal browser profile.
import { readFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
import { createRequire } from 'node:module'
import { createServer } from 'node:net'
import { hostname } from 'node:os'
import { resolve } from 'node:path'

const origin = 'https://dev.aimeng.ai'
// Agora choose-server endpoints used during PixVerse warmup, before the trial dialog.
const rtcOrigins = new Set([
  'https://webrtc2-ap-web-1.agora.io', 'https://webrtc2-ap-web-3.agora.io',
  'https://webrtc2-2.ap.sd-rtn.com', 'https://webrtc2-4.ap.sd-rtn.com',
])
const rtcConfig = new Set([
  'https://cds-ap-web-1.agora.io', 'https://cds-ap-web-3.agora.io',
  'https://cds-web-2.ap.sd-rtn.com', 'https://cds-web-4.ap.sd-rtn.com',
])

export function rtcHandshake(url, method, headers) {
  return method === 'POST' && headers.origin === origin && !headers.authorization &&
    ((rtcOrigins.has(url.origin) && url.href === url.origin + '/api/v2/transpond/webrtc?v=2') ||
     (rtcConfig.has(url.origin) && url.href === url.origin + '/api/v1?action=config'))
}

export function freeReceipt(receipt) {
  return receipt?.trial === true && receipt.hold === 0 && receipt.perMinute === 0 &&
    receipt.held === 0 && receipt.charged === 0 && receipt.status === 'reserved' &&
    /^ch_[a-f0-9]+$/.test(receipt.chargeId)
}

// Stable per QA machine. Neither Run IDs nor exhausted benefits create identities.
const machine = createHash('sha256').update(hostname().toLowerCase()).digest('hex').slice(0, 12)
export function qaEmail(slot) {
  if (![1, 2, 3].includes(slot)) throw Error('Unknown QA account')
  return 'qa-mtw-dev-' + machine + '-' + slot + '@e2e.dokiworlds.local'
}

// Only one local browser can use a slot. OS releases the lock even on process exit.
export async function acquireAccount() {
  for (const slot of [1, 2, 3]) {
    const lock = createServer(socket => socket.destroy())
    try {
      await new Promise((ready, reject) => {
        lock.once('error', reject)
        lock.listen({ host: '127.0.0.1', port: 48660 + slot, exclusive: true }, ready)
      })
      lock.unref()
      return { slot, email: qaEmail(slot), release: () => lock.close() }
    } catch (error) {
      if (error.code !== 'EADDRINUSE') throw error
    }
  }
  throw Error('All three dedicated dev QA account slots are busy')
}

function fixture(repo) {
  // Same dev E2E fixtures as prepare-qa-identities.mjs. Never load the .env into process.env.
  const code = process.env.E2E_AUTH_CODE ??
    readFileSync(resolve(repo, 'backend/.env'), 'utf8').match(/^AUTH_E2E_FIXED_CODE=(\d{6})$/m)?.[1]
  const gate = process.env.E2E_GATE_PASSWORD ??
    readFileSync(resolve(repo, 'scripts/prepare-qa-identities.mjs'), 'utf8')
      .match(/E2E_GATE_PASSWORD \?\? '([^']+)'/)?.[1]
  if (!/^\d{6}$/.test(code) || !gate || /[;\s]/.test(gate)) throw Error('Missing dev E2E login configuration')
  return { code, gate }
}

async function json(client, path, options = {}) {
  const response = await client.fetch(origin + path, {
    ...options, maxRedirects: 0, timeout: 30000,
    headers: { Origin: origin, 'Cache-Control': 'no-cache', ...options.headers },
  }).catch(() => { throw Error('dev request failed at ' + path) })
  if (!response.ok()) throw Error(path + ' HTTP ' + response.status())
  return response.json().catch(() => { throw Error('Invalid dev response at ' + path) })
}

export function verifyDeployment(deploy, sha) {
  if (deploy.branch !== 'dev' || !/^[0-9a-f]{40}$/.test(sha) ||
      !/^[0-9a-f]{12,40}$/.test(deploy.commit) || !sha.startsWith(deploy.commit)) {
    throw Error('dev deployment does not match verified SHA')
  }
}

async function checkAccount(client, session, email) {
  const headers = { Authorization: 'DokiSession ' + session.session_id }
  const user = await json(client, '/api/auth/me', { headers })
  if (!user.id || user.id !== session.user.id || user.email !== email ||
      user.permissions?.some(p => ['admin', 'ops:write'].includes(p))) {
    throw Error('Unexpected dev QA identity')
  }
  const wallet = await json(client, '/api/billing/me?includeCatalog=false', { headers })
  return {
    freeStory: wallet.creatorFirstStory?.status === 'available',
    freeCall: wallet.liveChat?.trial?.remaining > 0,
  }
}

// Pin the public sources. A catalog entry cannot choose a new account or a write target.
const stories = new Map([
  ['en', ['escape_manhattan_en', 'Escape from Manhattan']],
  ['zh', ['creator_6ff052c3fa29effcf2c215f7bf1cef3a', '奪回我的週末']],
])

export async function ensureStory(language, owner, api) {
  if (!stories.has(language) || !owner) throw Error('Unknown QA story or owner')
  const [source, name] = stories.get(language)
  const title = 'QA · ' + name
  const lookup = async () => {
    const { projects } = await api('/api/studio/projects')
    const matches = projects.filter(p => p.title === title)
    if (!matches.length) return null
    const [p] = matches
    if (matches.length !== 1 || !p.packId || p.packId === source || p.visibility !== 'private' ||
        String(p.ownerUserId) !== String(owner) || p.currentVersion?.status !== 'draft') {
      throw Error('Ambiguous or unsafe QA draft')
    }
    return p.packId
  }
  let packId = await lookup()
  if (!packId) {
    const { market } = await api('/api/plaza', { headers: { 'X-Doki-Content-Language': language === 'en' ? 'en' : 'zh-TW' } })
    if (!market.some(p => p.packId === source && p.playable && p.title === name &&
        (language === 'en' ? p.language === 'en' : /^zh(-|$)/.test(p.language)))) {
      throw Error('QA source unavailable')
    }
    // A lost POST response may already have created a draft. Only read back, never replay.
    await api('/api/studio/projects/fork', { method: 'POST', data: { templatePackId: source, title } })
      .catch(() => null)
    packId = await lookup()
    if (!packId) throw Error('QA draft creation unconfirmed')
  }
  const summaries = await api('/api/creator/packs/summary')
  const rows = (summaries.packs ?? summaries).filter(p => p.packId === packId)
  if (rows.length !== 1 || rows[0].versionKind !== 'draft' || rows[0].published !== false ||
      rows[0].title !== title || rows[0].authoringOnly === true) throw Error('QA draft not ready')
  return { packId, title }
}

export function freeDialogue(receipt, body) {
  return receipt?.capability === 'play.chat' && receipt.amount === 0 && receipt.paidAmount === 0 &&
    receipt.bonusAmount === 0 && receipt.packId === body.packId && receipt.feeSource === body.feeSource &&
    ['reserved', 'settled'].includes(receipt.status) && /^ch_[a-f0-9]{24}$/.test(receipt.chargeId)
}

export function freeRequest(path, body, trials, dialogues = new Set()) {
  if (['/api/auth/onboarding/claim', '/api/billing/play-chat/quote',
       '/api/billing/subscriptions/free/claim'].includes(path)) return true
  if (path === '/api/billing/play-chat/reserve') {
    return body?.amountMax === 0 && !body.paidConfirmed && ['free', 'launch', 'video'].includes(body.feeSource)
  }
  if (path === '/api/billing/live-chat/reserve') return body?.expectedFree === true
  const chat = /^\/api\/billing\/charges\/(ch_[a-f0-9]{24})\/(?:settle|release)$/.exec(path)
  if (chat) return dialogues.has(chat[1])
  const match = /^\/api\/billing\/live-chat\/(ch_[a-f0-9]+)\/(?:connected|tick|settle)$/.exec(path)
  return !!match && trials.has(match[1])
}

export async function openQA(repo, runId, sha, { creator = false, locale = 'en' } = {}) {
  if (!/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(runId)) throw Error('Invalid QA Run UUID')
  const { chromium, request } = createRequire(resolve(repo, 'frontend/package.json'))('playwright')
  const { code, gate } = fixture(repo)
  const client = await request.newContext({ storageState: { origins: [], cookies: [
    { name: 'dokiworlds_pass', value: gate, domain: 'dev.aimeng.ai', path: '/', secure: true,
      httpOnly: false, sameSite: 'Lax', expires: -1 },
  ] } })
  let browser, account
  try {
    verifyDeployment(await json(client, '/api/deploy-info'), sha)
    account = await acquireAccount()
    const { email, slot } = account
    await json(client, '/api/auth/email/send-code', { method: 'POST', data: { email } })
    const session = await json(client, '/api/auth/email/verify', {
      method: 'POST', headers: { 'X-Doki-Session-Mode': 'cookie' }, data: { email, code },
    })
    if (!/^[0-9a-f]{32}$/.test(session.session_id) || session.user?.email !== email) {
      throw Error('Invalid dev browser login')
    }
    await checkAccount(client, session, email)
    const state = await client.storageState()
    state.origins = [{ origin, localStorage: [
      { name: 'dokiworlds:session-id', value: session.session_id },
      { name: 'dokiworlds:user', value: JSON.stringify(session.user) },
    ] }]
    browser = await chromium.launch()
    browser.once('disconnected', account.release)
    const context = await browser.newContext({ storageState: state, locale, serviceWorkers: 'block' })
    const check = async () => {
      verifyDeployment(await json(context.request, '/api/deploy-info'), sha)
      return checkAccount(context.request, session, email)
    }
    let submitted = false
    let confirmation
    const blocked = []
    const blockedCounts = new Map()
    const trials = new Set()
    const dialogues = new Set()
    await context.route('**/api/**', async route => {
      const req = route.request()
      const url = new URL(req.url())
      const path = url.pathname
      if (['GET', 'HEAD', 'OPTIONS'].includes(req.method())) return route.continue()
      try {
        if (url.origin !== origin) {
          if (!rtcHandshake(url, req.method(), req.headers())) throw Error('Outside dev QA write scope')
          const response = await route.fetch({ maxRedirects: 0 }).catch(() => { throw Error('RTC handshake failed') })
          if (response.status() >= 300 && response.status() < 400) throw Error('RTC redirect refused')
          return route.fulfill({ response })
        }
        if (/^\/api\/(billing|payments?|checkout|entitlements|auth|ops)(\/|$)/.test(path)) {
          const post = req.method() === 'POST' && req.headers().authorization === 'DokiSession ' + session.session_id
          const body = path.endsWith('/reserve') && post ? req.postDataJSON() : null
          if (post && freeRequest(path, body, trials, dialogues)) {
            if (!path.endsWith('/reserve')) return route.continue()
            const live = path === '/api/billing/live-chat/reserve'
            if (live && !(await check()).freeCall) throw Error('Free live trial unavailable')
            const response = await route.fetch({ maxRedirects: 0 }).catch(() => { throw Error('Reservation failed') })
            if (response.status() >= 300 && response.status() < 400) throw Error('Reservation redirect refused')
            if (response.ok()) {
              const receipt = await response.json().catch(() => { throw Error('Invalid reservation receipt') })
              if (live) {
                if (!freeReceipt(receipt)) throw Error('Unverified live trial receipt')
                trials.add(receipt.chargeId)
              } else {
                if (!freeDialogue(receipt, body)) throw Error('Unverified dialogue receipt')
                dialogues.add(receipt.chargeId)
              }
            }
            return route.fulfill({ response })
          }
          throw Error('Outside dev QA write scope')
        }
        if (/^\/api\/creator\/packs(?:\/stream)?\/?$/.test(path)) {
          if (!creator || !confirmation || submitted || req.method() !== 'POST' ||
              req.headers().authorization !== 'DokiSession ' + session.session_id ||
              req.postDataJSON()?.durationTier !== 'short') {
            throw Error('Only one free short story per QA Run')
          }
          submitted = true
          if (!(await check()).freeStory) throw Error('Free first short story unavailable')
          if (!confirmation) throw Error('Free confirmation expired')
          if (confirmation.preview) {
            await route.abort('blockedbyclient')
            confirmation?.resolve()
            return
          }
          confirmation.resolve()
        } else if (/^\/api\/creator\/packs\/[^/]+\/(resume|art|generation-checkpoint)(\/|$)/.test(path)) {
          throw Error('Paid retries and extra media are disabled')
        }
      } catch (error) {
        const reason = error instanceof SyntaxError ? 'Invalid request body' : error.message.split('\n')[0]
        const safePath = path.replace(/\/(ch_|qt_|ord_)[^/]+/g, '/:id')
          .replace(/[^/]*(?:@|%40)[^/]*/gi, ':email').replace(/[a-f0-9-]{20,}/gi, ':id')
        const message = req.method() + ' ' + (url.origin === origin ? '' : url.origin) + safePath + ' — ' + reason
        blocked.push(message)
        blockedCounts.set(message, (blockedCounts.get(message) ?? 0) + 1)
        confirmation?.reject(Error(message))
        return route.abort('blockedbyclient')
      }
      return route.continue()
    })
    const page = await context.newPage()
    const home = await page.goto(origin, { waitUntil: 'domcontentloaded' })
    if (!home?.ok() || new URL(page.url()).origin !== origin || page.url().includes('/gate.html')) {
      throw Error('dev homepage gate failed')
    }
    await check()
    // Only the visible, zero-diamond confirmation can arm the generation request.
    const confirmFree = async ({ preview = false } = {}) => {
      if (!creator || submitted || confirmation || new URL(page.url()).origin !== origin) {
        throw Error('QA generation not permitted')
      }
      const dialog = page.getByRole('dialog', { name: /^(Confirm free generation|确认免费生成|確認免費生成)$/ })
      await dialog.waitFor({ state: 'visible', timeout: 5000 })
      const row = dialog.locator('tr').filter({ hasText: /Charged now|本次实扣|本次實扣/ })
      if (!await row.isVisible() || !/^(Charged now|本次实扣|本次實扣)\s+0$/.test((await row.innerText()).trim())) {
        throw Error('Free story quote missing or nonzero')
      }
      const button = dialog.getByRole('button', { name: /^(Generate my story for free|免费生成我的故事|免費生成我的故事)$/ })
      const result = new Promise((resolve, reject) => { confirmation = { resolve, reject, preview } })
      const timer = setTimeout(() => confirmation?.reject(Error('Free confirmation timed out')), 15000)
      try {
        await Promise.all([
          result,
          button.click({ timeout: 5000 }),
        ])
      } finally {
        clearTimeout(timer)
        confirmation = undefined
      }
    }
    const prepare = async language => {
      await check()
      return ensureStory(language, session.user.id, (path, options = {}) =>
        json(context.request, path, { ...options, headers: {
          ...options.headers, Authorization: 'DokiSession ' + session.session_id,
        } }))
    }
    const pending = new Map()
    const story = language => {
      if (!pending.has(language)) pending.set(language, prepare(language).finally(() => pending.delete(language)))
      return pending.get(language)
    }
    return { slot, browser, context, page, check, story, confirmFree, blocked, blockedCounts }
  } catch (error) {
    if (browser) await browser.close()
    else account?.release()
    throw error
  } finally {
    await client.dispose()
  }
}

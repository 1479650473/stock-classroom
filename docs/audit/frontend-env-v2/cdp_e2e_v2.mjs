// 场景 6：新版视觉验证（起手页 / 回放中 / 结算）
import fs from 'node:fs'
import path from 'node:path'

const wsUrl = process.argv[2]
const shotDir = process.argv[3] || '.'
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

class Cdp {
  constructor(url) {
    this.ws = new WebSocket(url); this.id = 0; this.pending = new Map()
    this.ready = new Promise((res, rej) => {
      this.ws.addEventListener('open', () => res())
      this.ws.addEventListener('error', () => rej(new Error('ws error')))
    })
    this.ws.addEventListener('message', (ev) => {
      let m; try { m = JSON.parse(ev.data) } catch { return }
      if (m.id && this.pending.has(m.id)) {
        const { resolve, reject } = this.pending.get(m.id)
        this.pending.delete(m.id)
        m.error ? reject(new Error(JSON.stringify(m.error))) : resolve(m.result)
      }
    })
  }
  async send(method, params = undefined) {
    await this.ready
    const id = ++this.id
    const p = { id, method }; if (params !== undefined) p.params = params
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject }); this.ws.send(JSON.stringify(p))
      setTimeout(() => { if (this.pending.has(id)) { this.pending.delete(id); reject(new Error('timeout ' + method)) } }, 120000)
    })
  }
  async eval(expr) {
    const r = await this.send('Runtime.evaluate', { expression: expr, returnByValue: true })
    if (r.exceptionDetails) throw new Error('JS: ' + JSON.stringify(r.exceptionDetails).slice(0, 400))
    return r.result?.value
  }
  async shot(name) {
    const r = await this.send('Page.captureScreenshot', { format: 'png' })
    fs.writeFileSync(path.join(shotDir, name), Buffer.from(r.data, 'base64'))
    console.log('[shot]', name)
  }
}

const cdp = new Cdp(wsUrl)
await cdp.ready
await cdp.send('Page.enable'); await cdp.send('Runtime.enable')
await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1680, height: 1080, deviceScaleFactor: 1, mobile: false })
await cdp.send('Page.navigate', { url: 'about:blank' }); await sleep(600)
await cdp.send('Page.navigate', { url: 'http://localhost:5173/#/model?t=' + Date.now() })

let ready = false
for (let i = 0; i < 50; i++) {
  await sleep(400)
  if (await cdp.eval("document.body.innerText.indexOf('\u5f00\u59cb\u56de\u653e') >= 0")) { ready = true; break }
}
if (!ready) throw new Error('页面未渲染')
await sleep(900)
await cdp.shot('v2-1-hero.png')

// 深色主题快照（验证 token 双主题适配）
const prevTheme = await cdp.eval("document.documentElement.getAttribute('data-theme')")
await cdp.eval("document.documentElement.setAttribute('data-theme','graphite')")
await sleep(700)
await cdp.shot('v2-1b-hero-dark.png')
await cdp.eval("document.documentElement.setAttribute('data-theme','" + (prevTheme || 'ivory') + "')")
await sleep(400)

const hero = await cdp.eval(`JSON.stringify({
  title: document.body.innerText.slice(0, 120).replace(/\\n/g, ' | '),
  has_kicker: document.body.innerText.indexOf('ENV-V2') >= 0,
  has_quick: document.body.innerText.indexOf('\u5feb\u6377\u6807\u7684') >= 0,
  has_protocol: document.body.innerText.indexOf('P0-v1.1.0') >= 0,
})`)
console.log('[hero]', hero)

// 开始回放
await cdp.eval(`(() => {
  const ins = document.querySelectorAll('input');
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
  setter.call(ins[0], '002659'); ins[0].dispatchEvent(new Event('input', { bubbles: true }));
  setter.call(ins[1], '20260601'); ins[1].dispatchEvent(new Event('input', { bubbles: true }));
  const btn = [...document.querySelectorAll('button')].find(b => b.textContent.indexOf('\u5f00\u59cb\u56de\u653e') >= 0);
  btn.click(); return 'ok';
})()`)

for (let i = 0; i < 60; i++) {
  await sleep(400)
  if (await cdp.eval("!!document.querySelector('canvas') && document.body.innerText.indexOf('\u5df2\u63ed\u793a\u81f3') >= 0")) break
}
await sleep(800)
await cdp.shot('v2-2-session.png')

const click = async (label, wait = 800) => {
  const r = await cdp.eval(`(() => {
    const b = [...document.querySelectorAll('button')].find(x => x.textContent.trim().startsWith('${label}'));
    if (!b) return 'no-btn'; if (b.disabled) return 'disabled';
    b.click(); return 'clicked';
  })()`)
  await sleep(wait)
  return r
}

console.log('[buy]', await click('买', 900))
for (let i = 0; i < 6; i++) await click('持有', 500)
console.log('[sell]', await click('卖', 900))
for (let i = 0; i < 3; i++) await click('持有', 500)
await sleep(700)
await cdp.shot('v2-3-trades.png')

// 连续推进
console.log('[loop]', await click('连续', 3000))
await cdp.shot('v2-4-running.png')
await sleep(5000)
await cdp.shot('v2-5-running-later.png')

// 结算
const st = await cdp.eval("document.body.innerText.indexOf('\u56de\u653e\u7ed3\u7b97') >= 0 ? 'settled' : 'not-yet'")
console.log('[settle-state]', st)
if (st !== 'settled') {
  console.log('[settle-click]', await click('结算', 1800))
}
await sleep(900)
await cdp.shot('v2-6-result.png')

const result = await cdp.eval(`JSON.stringify({
  has_result: document.body.innerText.indexOf('\u56de\u653e\u7ed3\u7b97') >= 0,
  has_rnet: document.body.innerText.indexOf('R_net') >= 0,
  has_balance: document.body.innerText.indexOf('\u8d26\u52a1\u5e73\u8861') >= 0,
  trades: (document.body.innerText.match(/\\u6210\\u4ea4\\u660e\\u7ec6/g)||[]).length,
})`)
console.log('[result]', result)
console.log('[done]')
process.exit(0)

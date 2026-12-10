// R3 前端 E2E 验证：CDP 驱动 headless Edge
// 用法: node cdp_e2e.mjs <wsUrl> <shotDir>
import fs from 'node:fs'
import path from 'node:path'

const wsUrl = process.argv[2]
const shotDir = process.argv[3] || '.'
if (!wsUrl) { console.error('缺少 wsUrl'); process.exit(2) }

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

class Cdp {
  constructor(url) {
    this.ws = new WebSocket(url)
    this.id = 0
    this.pending = new Map()
    this.ready = new Promise((res, rej) => {
      this.ws.addEventListener('open', () => res())
      this.ws.addEventListener('error', (e) => rej(new Error('ws error')))
    })
    this.ws.addEventListener('message', (ev) => {
      let msg
      try { msg = JSON.parse(ev.data) } catch { return }
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id)
        this.pending.delete(msg.id)
        if (msg.error) reject(new Error(JSON.stringify(msg.error)))
        else resolve(msg.result)
      }
    })
  }
  async send(method, params = undefined) {
    await this.ready
    const id = ++this.id
    const payload = { id, method }
    if (params !== undefined) payload.params = params
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject })
      this.ws.send(JSON.stringify(payload))
      setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id)
          reject(new Error(`timeout ${method}`))
        }
      }, 120000)
    })
  }
  async eval(expr) {
    const r = await this.send('Runtime.evaluate', {
      expression: expr, returnByValue: true, awaitPromise: false,
    })
    if (r.exceptionDetails) {
      throw new Error('JS error: ' + JSON.stringify(r.exceptionDetails).slice(0, 400))
    }
    return r.result?.value
  }
  async shot(name) {
    const r = await this.send('Page.captureScreenshot', { format: 'png' })
    const p = path.join(shotDir, name)
    fs.writeFileSync(p, Buffer.from(r.data, 'base64'))
    console.log('[shot]', p)
  }
}

const cdp = new Cdp(wsUrl)
await cdp.ready
await cdp.send('Page.enable')
await cdp.send('Runtime.enable')

// 1) 导航
const url = 'http://localhost:5173/#/data?tab=env'
console.log('[nav]', url)
await cdp.send('Page.navigate', { url: 'about:blank' })
await sleep(800)
await cdp.send('Page.navigate', { url: url + '&_t=' + Date.now() })
await sleep(500)
await cdp.send('Page.reload', { ignoreCache: true })

let ready = false
for (let i = 0; i < 40; i++) {
  await sleep(500)
  try {
    const v = await cdp.eval(`document.body.innerText.indexOf('\u5f00\u59cb\u56de\u653e') >= 0`)
    if (v) { ready = true; break }
  } catch {}
}
if (!ready) throw new Error('SPA 未渲染')
console.log('[ok] SPA rendered')

const probe = await cdp.eval(`(() => {
  const t = document.body.innerText;
  const btns = [...document.querySelectorAll('button')].map(b => b.textContent.trim()).filter(Boolean);
  return JSON.stringify({
    env_tab: t.indexOf('\u4ea4\u6613\u73af\u5883') >= 0,
    legacy_tab: t.indexOf('K\u7ebf\u8bad\u7ec3(\u65e7)') >= 0,
    reveal_note: t.indexOf('revealed_through') >= 0,
    inputs: document.querySelectorAll('input').length,
    buttons: btns.slice(0, 12),
  });
})()`)
console.log('[probe]', probe)
await cdp.shot('e2e-1-initial.png')

// 2) 填表 + 开始回放
const fill = await cdp.eval(`(() => {
  const ins = document.querySelectorAll('input');
  if (ins.length < 2) return 'no-inputs';
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
  setter.call(ins[0], '002659'); ins[0].dispatchEvent(new Event('input', { bubbles: true }));
  setter.call(ins[1], '20260801'); ins[1].dispatchEvent(new Event('input', { bubbles: true }));
  const btn = [...document.querySelectorAll('button')].find(b => b.textContent.indexOf('\u5f00\u59cb\u56de\u653e') >= 0);
  if (!btn) return 'no-start-btn';
  btn.click();
  return 'clicked';
})()`)
console.log('[start]', fill)
if (fill !== 'clicked') throw new Error('无法开始回放: ' + fill)

let started = false
for (let i = 0; i < 60; i++) {
  await sleep(500)
  const v = await cdp.eval(`(() => {
    const t = document.body.innerText;
    const btns = [...document.querySelectorAll('button')].map(b => b.textContent.trim());
    return JSON.stringify({
      canvas: document.querySelectorAll('canvas').length,
      has_buy_btn: btns.indexOf('\u4e70') >= 0,
      has_settle_btn: btns.some(x => x.indexOf('\u7ed3\u7b97') >= 0),
      revealed: (t.match(/\u5df2\u63ed\u793a\u81f3[^\\n]*/) || [''])[0],
      cursor: (t.match(/\\d{8}\uff08\\d+\\/\\d+\uff09/) || [''])[0],
    });
  })()`)
  const o = JSON.parse(v)
  if (o.has_buy_btn || o.has_settle_btn) {
    started = true
    console.log('[started]', v)
    break
  }
  if (i % 10 === 9) console.log('[wait]', v)
}
if (!started) throw new Error('会话未建立')
await cdp.shot('e2e-2-session-started.png')

// 3) 买入
const buy = await cdp.eval(`(() => {
  const btn = [...document.querySelectorAll('button')].find(b => b.textContent.trim() === '\u4e70');
  if (!btn) return 'no-buy';
  if (btn.disabled) return 'disabled';
  btn.click();
  return 'clicked';
})()`)
console.log('[buy]', buy)
await sleep(3000)
const afterBuy = await cdp.eval(`(() => {
  const t = document.body.innerText;
  return JSON.stringify({
    filled_note: t.indexOf('\u5df2\u6210\u4ea4') >= 0,
    cash: (t.match(/\u73b0\u91d1[^\\n]*/) || [''])[0],
    qty: (t.match(/\u6301\u4ed3[^\\n]*/) || [''])[0],
    equity: (t.match(/\u603b\u6743\u76ca[^\\n]*/) || [''])[0],
  });
})()`)
console.log('[after-buy]', afterBuy)
await cdp.shot('e2e-3-after-buy.png')

// 4) 结算
const settle = await cdp.eval(`(() => {
  const btn = [...document.querySelectorAll('button')].find(b => b.textContent.trim().indexOf('\u7ed3\u7b97') >= 0);
  if (!btn) return 'no-settle';
  btn.click();
  return 'clicked';
})()`)
console.log('[settle]', settle)
await sleep(3000)
const afterSettle = await cdp.eval(`(() => {
  const t = document.body.innerText;
  const i = t.indexOf('R_net');
  return JSON.stringify({
    has_rnet: i >= 0,
    has_audit: t.indexOf('\u8d26\u52a1\u5e73\u8861') >= 0,
    has_liq: t.indexOf('\u53ef\u6e05\u7b97') >= 0,
    snippet: i >= 0 ? t.slice(i, i + 500) : '',
  });
})()`)
console.log('[after-settle]', afterSettle)
await cdp.shot('e2e-4-settlement.png')

console.log('\n[done]')
process.exit(0)

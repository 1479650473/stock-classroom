// 场景 4：交易模型一级页 + K线动态/买卖点/持仓区间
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
await cdp.send('Page.navigate', { url: 'about:blank' }); await sleep(700)
await cdp.send('Page.navigate', { url: 'http://localhost:5173/#/model?t=' + Date.now() })

let ok = false
for (let i = 0; i < 50; i++) {
  await sleep(400)
  const v = await cdp.eval("document.body.innerText.indexOf('\u5f00\u59cb\u56de\u653e') >= 0")
  if (v) { ok = true; break }
}
if (!ok) throw new Error('model 页未渲染')

const pageInfo = await cdp.eval(`(() => {
  const nav = [...document.querySelectorAll('nav a, aside a')].map(a => a.textContent.trim()).filter(Boolean);
  return JSON.stringify({
    url: location.hash,
    nav_items: nav.slice(0, 12),
    has_model_title: document.body.innerText.indexOf('\u4ea4\u6613\u6a21\u578b') >= 0,
    has_start_btn: document.body.innerText.indexOf('\u5f00\u59cb\u56de\u653e') >= 0,
    canvas: document.querySelectorAll('canvas').length,
  });
})()`)
console.log('[page]', pageInfo)
await cdp.shot('e2e-11-model-page.png')

// 开始回放
await cdp.eval(`(() => {
  const ins = document.querySelectorAll('input');
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
  setter.call(ins[0], '002659'); ins[0].dispatchEvent(new Event('input', { bubbles: true }));
  setter.call(ins[1], '20260701'); ins[1].dispatchEvent(new Event('input', { bubbles: true }));
  const btn = [...document.querySelectorAll('button')].find(b => b.textContent.indexOf('\u5f00\u59cb\u56de\u653e') >= 0);
  btn.click(); return 'ok';
})()`)

for (let i = 0; i < 60; i++) {
  await sleep(400)
  const v = await cdp.eval("!!document.querySelector('canvas') && document.body.innerText.indexOf('\u5df2\u63ed\u793a\u81f3') >= 0")
  if (v) break
}
console.log('[session] started')
await cdp.shot('e2e-12-session.png')

const clickBtn = async (label) => {
  const r = await cdp.eval(`(() => {
    const btn = [...document.querySelectorAll('button')].find(b => b.textContent.trim() === '${label}');
    if (!btn) return 'no-btn';
    if (btn.disabled) return 'disabled';
    btn.click(); return 'clicked';
  })()`)
  await sleep(900)
  return r
}

// 买 -> 持有 x3 -> 卖  (制造买卖点与持仓区间)
console.log('[buy]', await clickBtn('买'))
for (let i = 0; i < 9; i++) console.log('[hold]', await clickBtn('持有'))
console.log('[sell]', await clickBtn('卖'))
for (let i = 0; i < 2; i++) console.log('[hold]', await clickBtn('持有'))
await sleep(1200)
await cdp.shot('e2e-13-trades.png')

const afterTrades = await cdp.eval(`(() => {
  const t = document.body.innerText;
  return JSON.stringify({
    cursor: (t.match(/\\d{8}\uff08\\d+\\/\\d+\uff09/) || [''])[0],
    filled_toast: t.indexOf('\u5df2\u6210\u4ea4') >= 0,
    chart_series: (() => {
      const c = document.querySelector('canvas');
      const inst = window.echarts && c && window.echarts.getInstanceByDom ? null : null;
      return null;
    })(),
  });
})()`)
console.log('[after-trades]', afterTrades)

// 连续推进，观察动态
await clickBtn('连续')
await sleep(4000)
const mid = await cdp.eval("JSON.stringify({cursor:(document.body.innerText.match(/\\d{8}\uff08\\d+\\/\\d+\uff09/)||[''])[0], running: document.body.innerText.indexOf('\u8fd0\u884c\u4e2d')>=0})")
console.log('[mid-run]', mid)
await cdp.shot('e2e-14-running.png')
await sleep(6000)
const later = await cdp.eval("JSON.stringify({cursor:(document.body.innerText.match(/\\d{8}\uff08\\d+\\/\\d+\uff09/)||[''])[0]})")
console.log('[later]', later)
await cdp.shot('e2e-15-running-later.png')

console.log('[done]')
process.exit(0)

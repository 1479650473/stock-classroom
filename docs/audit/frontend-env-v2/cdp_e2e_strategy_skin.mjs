// 场景 9：策略回放换肤后验证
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
    if (r.exceptionDetails) throw new Error('JS: ' + JSON.stringify(r.exceptionDetails).slice(0, 500))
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
await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1680, height: 1120, deviceScaleFactor: 1, mobile: false })
await cdp.send('Page.navigate', { url: 'about:blank' }); await sleep(600)
await cdp.send('Page.navigate', { url: 'http://localhost:5173/#/model?mode=strategy&t=' + Date.now() })

for (let i = 0; i < 50; i++) {
  await sleep(400)
  if (await cdp.eval("document.body.innerText.indexOf('选择策略') >= 0")) break
}
await sleep(1500)
await cdp.shot('s1-strategy-hero.png')

const hero = await cdp.eval(`JSON.stringify({
  has_kicker: document.body.innerText.indexOf('策略回放 · 固定策略') >= 0,
  has_form: document.body.innerText.indexOf('股票代码') >= 0 && document.body.innerText.indexOf('策略') >= 0,
  has_guide: document.body.innerText.indexOf('还没有回放结果') >= 0,
})`)
console.log('[hero]', hero)

// 展开设置
await cdp.eval(`(() => {
  const b = [...document.querySelectorAll('button')].find(x => x.textContent.includes('回放设置'));
  if (b) b.click(); return 'ok';
})()`)
await sleep(800)
await cdp.shot('s2-strategy-settings.png')

// 选策略 + 开始回放
const picked = await cdp.eval(`(() => {
  const sels = [...document.querySelectorAll('select')];
  const s = sels.find(x => [...x.options].some(o => /E\\d|价值|family|策略/.test(o.textContent)) && x.options.length > 1);
  if (!s) return 'no-select';
  const opt = [...s.options].find(o => o.value);
  s.value = opt.value; s.dispatchEvent(new Event('change', { bubbles: true }));
  return 'picked:' + opt.textContent.trim();
})()`)
console.log('[pick]', picked)
await sleep(500)
await cdp.eval(`(() => {
  const b = [...document.querySelectorAll('button')].find(x => x.textContent.trim().includes('开始回放'));
  if (b && !b.disabled) { b.click(); return 'clicked'; } return 'not-clicked';
})()`)

let ok = false
for (let i = 0; i < 60; i++) {
  await sleep(500)
  const v = await cdp.eval("JSON.stringify({canvas: document.querySelectorAll('canvas').length, play: document.body.innerText.indexOf('播放') >= 0, metrics: document.body.innerText.indexOf('区间总收益') >= 0})")
  const o = JSON.parse(v)
  if (o.canvas > 0 && o.play) { ok = true; console.log('[loaded]', v); break }
}
await sleep(900)
await cdp.shot('s3-strategy-loaded.png')
if (!ok) console.log('[warn] 未加载')

// 播放一段时间
await cdp.eval(`(() => {
  const b = [...document.querySelectorAll('button')].find(x => x.textContent.trim().startsWith('播放'));
  if (b && !b.disabled) b.click(); return 'ok';
})()`)
await sleep(4500)
await cdp.shot('s4-strategy-playing.png')

// 深色
const prev = await cdp.eval("document.documentElement.getAttribute('data-theme')")
await cdp.eval("document.documentElement.setAttribute('data-theme','graphite')")
await sleep(900)
await cdp.shot('s5-strategy-dark.png')
await cdp.eval("document.documentElement.setAttribute('data-theme','" + (prev || 'ivory') + "')")

const info = await cdp.eval(`JSON.stringify({
  panel_head: document.body.innerText.indexOf('K 线播放') >= 0,
  has_slider: document.querySelectorAll('input[type=range]').length,
  has_side: document.body.innerText.indexOf('交易明细') >= 0,
  metrics: (document.body.innerText.match(/总资产|持仓市值|已实现盈亏/g) || []).length,
})`)
console.log('[layout]', info)
console.log('[done]')
process.exit(0)

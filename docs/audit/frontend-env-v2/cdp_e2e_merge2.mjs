// 场景 8：策略回放真实加载验证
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

// 选择第一个策略
const picked = await cdp.eval(`(() => {
  const sels = [...document.querySelectorAll('select')];
  const s = sels.find(x => [...x.options].some(o => /E\\d|family|策略/.test(o.textContent)) && x.options.length > 1);
  if (!s) return 'no-select:' + sels.map(x => x.options.length).join(',');
  const opt = [...s.options].find(o => o.value);
  if (!opt) return 'no-option';
  s.value = opt.value;
  s.dispatchEvent(new Event('change', { bubbles: true }));
  return 'picked:' + opt.textContent.trim();
})()`)
console.log('[pick]', picked)
await sleep(600)

// 点击「开始回放」
const started = await cdp.eval(`(() => {
  const b = [...document.querySelectorAll('button')].find(x => x.textContent.trim().includes('开始回放'));
  if (!b) return 'no-btn'; if (b.disabled) return 'disabled';
  b.click(); return 'clicked';
})()`)
console.log('[start]', started)

let ok = false
for (let i = 0; i < 60; i++) {
  await sleep(500)
  const v = await cdp.eval("JSON.stringify({canvas: document.querySelectorAll('canvas').length, has_play: document.body.innerText.indexOf('播放') >= 0})")
  const o = JSON.parse(v)
  if (o.canvas > 0 && o.has_play) { ok = true; console.log('[loaded]', v); break }
}
await sleep(800)
await cdp.shot('m4-strategy-loaded.png')
if (!ok) console.log('[warn] 策略回放未加载出图表')

// 点播放，验证逐日推进
const play = await cdp.eval(`(() => {
  const b = [...document.querySelectorAll('button')].find(x => x.textContent.trim().startsWith('播放'));
  if (!b) return 'no-play';
  b.click(); return 'clicked';
})()`)
console.log('[play]', play)
await sleep(3500)
await cdp.shot('m5-strategy-playing.png')
const after = await cdp.eval(`JSON.stringify({
  cursor: (document.body.innerText.match(/\\d{4}-\\d{2}-\\d{2}/) || [''])[0],
  has_pos_tag: document.body.innerText.indexOf('持仓中') >= 0,
  has_trade_table: document.body.innerText.indexOf('成交') >= 0,
})`)
console.log('[after-play]', after)
console.log('[done]')
process.exit(0)

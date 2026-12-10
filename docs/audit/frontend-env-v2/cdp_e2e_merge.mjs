// 场景 7：合并验证（环境回放增强 / 策略回放模式 / 策略页 tab / 旧链接重定向）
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
await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1680, height: 1120, deviceScaleFactor: 1, mobile: false })

async function goto(url, needle, maxWait = 40) {
  await cdp.send('Page.navigate', { url: 'about:blank' }); await sleep(600)
  await cdp.send('Page.navigate', { url })
  for (let i = 0; i < maxWait; i++) {
    await sleep(400)
    try { if (await cdp.eval(`document.body.innerText.indexOf('${needle}') >= 0`)) return true } catch {}
  }
  return false
}

const click = async (label, wait = 800) => {
  const r = await cdp.eval(`(() => {
    const b = [...document.querySelectorAll('button')].find(x => x.textContent.trim().startsWith('${label}'));
    if (!b) return 'no-btn'; if (b.disabled) return 'disabled';
    b.click(); return 'clicked';
  })()`)
  await sleep(wait)
  return r
}

// ── A. 环境回放（新模式默认） ──
if (!await goto('http://localhost:5173/#/model?t=' + Date.now(), '开始回放')) throw new Error('model 页未渲染')
await sleep(700)
await cdp.shot('m1-env-hero.png')

const heroInfo = await cdp.eval(`JSON.stringify({
  has_mode_bar: document.body.innerText.indexOf('\\u73af\\u5883\\u56de\\u653e') >= 0 && document.body.innerText.indexOf('\\u7b56\\u7565\\u56de\\u653e') >= 0,
  hint: (document.body.innerText.match(/环境回放.*/) || [''])[0].slice(0, 60),
})`)
console.log('[model-hero]', heroInfo)

// 起一个会话，买 -> 持有 -> 卖，验证持仓染色 + 权益副图 + 速度选择
await cdp.eval(`(() => {
  const ins = document.querySelectorAll('input');
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
  setter.call(ins[0], '002659'); ins[0].dispatchEvent(new Event('input', { bubbles: true }));
  setter.call(ins[1], '20260601'); ins[1].dispatchEvent(new Event('input', { bubbles: true }));
  [...document.querySelectorAll('button')].find(b => b.textContent.indexOf('\\u5f00\\u59cb\\u56de\\u653e') >= 0).click();
  return 'ok';
})()`)
for (let i = 0; i < 60; i++) { await sleep(400); if (await cdp.eval("!!document.querySelector('canvas')")) break }
await sleep(600)
await click('买', 900)
for (let i = 0; i < 5; i++) await click('持有', 420)
await click('卖', 900)
for (let i = 0; i < 3; i++) await click('持有', 420)
await sleep(900)
await cdp.shot('m2-env-trades.png')

const envInfo = await cdp.eval(`JSON.stringify({
  speed_select: document.querySelectorAll('select').length,
  has_equity_legend: document.body.innerText.indexOf('权益') >= 0,
  has_trade_rows: (document.body.innerText.match(/买入|卖出/g) || []).length,
  progress: (document.body.innerText.match(/回放进度[\\s\\S]{0,20}/) || [''])[0].replace(/\\n/g,' '),
})`)
console.log('[env-trades]', envInfo)

// ── B. 策略回放模式 ──
if (!await goto('http://localhost:5173/#/model?mode=strategy&t=' + Date.now(), '策略', 50)) throw new Error('策略回放未渲染')
await sleep(1500)
await cdp.shot('m3-strategy-mode.png')
const stratInfo = await cdp.eval(`JSON.stringify({
  hash: location.hash,
  has_replay_title: document.body.innerText.indexOf('策略回放') >= 0,
  has_strategy_label: document.body.innerText.indexOf('策略') >= 0,
  has_chart: document.querySelectorAll('canvas').length > 0,
  mode_bar: document.body.innerText.indexOf('环境回放') >= 0,
  has_hold_tab: document.body.innerText.indexOf('环境回放 · 逐日决策') >= 0,
})`)
console.log('[strategy-mode]', stratInfo)

// ── C. 策略页已无「策略回放」tab ──
await goto('http://localhost:5173/#/strategy?t=' + Date.now(), '策略进化', 40)
const stratTabs = await cdp.eval(`JSON.stringify({
  tabs: [...document.querySelectorAll('.page-toolbar button, [class*=toolbar] button')].map(b => b.textContent.trim()).filter(Boolean),
})`)
console.log('[strategy-tabs]', stratTabs)

// ── D. 旧 /replay 重定向 ──
await goto('http://localhost:5173/#/replay?t=' + Date.now(), '策略回放', 50)
const redir = await cdp.eval(`JSON.stringify({ hash: location.hash, has_strategy_ui: document.body.innerText.indexOf('策略') >= 0 })`)
console.log('[replay-redirect]', redir)

console.log('[done]')
process.exit(0)

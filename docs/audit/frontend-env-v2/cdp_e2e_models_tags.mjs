// 场景 3：模型下拉的标记与「显示归档」开关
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
    if (r.exceptionDetails) throw new Error('JS: ' + JSON.stringify(r.exceptionDetails).slice(0, 300))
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
await cdp.send('Page.navigate', { url: 'about:blank' })
await sleep(800)
await cdp.send('Page.navigate', { url: 'http://localhost:5173/#/data?tab=env&_t=' + Date.now() })
await sleep(600)
await cdp.send('Page.reload', { ignoreCache: true })

for (let i = 0; i < 40; i++) {
  await sleep(500)
  if (await cdp.eval("document.body.innerText.indexOf('\u5f00\u59cb\u56de\u653e') >= 0")) break
}

// 切到模型决策
await cdp.eval(`(() => {
  const sel = document.querySelector('select');
  if (!sel) return 'no-select';
  sel.value = 'model';
  sel.dispatchEvent(new Event('change', { bubbles: true }));
  return 'ok';
})()`)
await sleep(1500)

const before = await cdp.eval(`(() => {
  const sels = [...document.querySelectorAll('select')];
  const ms = sels.length > 1 ? sels[1] : null;
  const cb = document.querySelector('.archive-toggle input');
  return JSON.stringify({
    model_options: ms ? [...ms.options].map(o => o.textContent.trim()) : [],
    default_selected: ms ? ms.value : null,
    toggle_present: !!cb,
    toggle_checked: cb ? cb.checked : null,
    toggle_text: (document.querySelector('.archive-toggle') || {}).textContent?.trim() || ''
  });
})()`)
console.log('[default]', before)
await cdp.shot('e2e-9-model-tags.png')

// 勾选「显示归档」
await cdp.eval(`(() => {
  const cb = document.querySelector('.archive-toggle input');
  if (!cb) return 'no-checkbox';
  cb.click();
  return 'clicked';
})()`)
await sleep(2500)

const after = await cdp.eval(`(() => {
  const sels = [...document.querySelectorAll('select')];
  const ms = sels.length > 1 ? sels[1] : null;
  const opts = ms ? [...ms.options].map(o => o.textContent.trim()) : [];
  return JSON.stringify({
    count: opts.length,
    sample_head: opts.slice(0, 8),
    archived: opts.filter(x => x.indexOf('\u5df2\u53d6\u4ee3') >= 0 || x.indexOf('\u5df2\u5931\u8d25') >= 0).slice(0, 8),
    toggle_text: (document.querySelector('.archive-toggle') || {}).textContent?.trim() || ''
  });
})()`)
console.log('[include-all]', after)
await cdp.shot('e2e-10-model-archived.png')

console.log('[done]')
process.exit(0)

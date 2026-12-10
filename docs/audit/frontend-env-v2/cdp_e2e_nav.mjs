// 场景 5：数据页 tab 数量 + 旧链接重定向
const wsUrl = process.argv[2]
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
      setTimeout(() => { if (this.pending.has(id)) { this.pending.delete(id); reject(new Error('timeout ' + method)) } }, 60000)
    })
  }
  async eval(expr) {
    const r = await this.send('Runtime.evaluate', { expression: expr, returnByValue: true })
    if (r.exceptionDetails) throw new Error('JS: ' + JSON.stringify(r.exceptionDetails).slice(0, 300))
    return r.result?.value
  }
}

const cdp = new Cdp(wsUrl)
await cdp.ready
await cdp.send('Page.enable'); await cdp.send('Runtime.enable')

async function goto(hash) {
  await cdp.send('Page.navigate', { url: 'about:blank' }); await sleep(600)
  await cdp.send('Page.navigate', { url: 'http://localhost:5173/' + hash })
  await sleep(2500)
}

await goto('#/data')
const dataPage = await cdp.eval(`(() => {
  const tabs = [...document.querySelectorAll('.page-toolbar button, [class*=toolbar] button')]
    .map(b => b.textContent.trim()).filter(Boolean);
  const t = document.body.innerText;
  return JSON.stringify({
    tabs,
    has_pipeline: t.indexOf('\u6570\u636e\u7ba1\u9053') >= 0,
    has_db: t.indexOf('\u6570\u636e\u5e93') >= 0,
    has_env_tab: t.indexOf('\u4ea4\u6613\u73af\u5883') >= 0,
    has_title_data: t.indexOf('\u6570\u636e') >= 0,
  });
})()`)
console.log('[data]', dataPage)

await goto('#/trainer')
const redirect = await cdp.eval(`(() => {
  const t = document.body.innerText;
  return JSON.stringify({
    hash: location.hash,
    has_model_title: t.indexOf('\u4ea4\u6613\u6a21\u578b') >= 0,
    has_start: t.indexOf('\u5f00\u59cb\u56de\u653e') >= 0,
  });
})()`)
console.log('[trainer-redirect]', redirect)

await goto('#/env')
const redirect2 = await cdp.eval(`JSON.stringify({hash: location.hash, has_start: document.body.innerText.indexOf('\\u5f00\\u59cb\\u56de\\u653e') >= 0})`)
console.log('[env-redirect]', redirect2)

console.log('[done]')
process.exit(0)

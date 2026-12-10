// R3 前端 E2E 场景 2：模型决策路径
// 用法: node cdp_e2e_model.mjs <wsUrl> <shotDir>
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
      let msg; try { msg = JSON.parse(ev.data) } catch { return }
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id)
        this.pending.delete(msg.id)
        msg.error ? reject(new Error(JSON.stringify(msg.error))) : resolve(msg.result)
      }
    })
  }
  async send(method, params = undefined) {
    await this.ready
    const id = ++this.id
    const payload = { id, method }; if (params !== undefined) payload.params = params
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject }); this.ws.send(JSON.stringify(payload))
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
    const p = path.join(shotDir, name); fs.writeFileSync(p, Buffer.from(r.data, 'base64')); console.log('[shot]', p)
  }
}

const cdp = new Cdp(wsUrl)
await cdp.ready
await cdp.send('Page.enable'); await cdp.send('Runtime.enable')
await cdp.send('Page.navigate', { url: 'about:blank' })
await sleep(800)
const ts = Date.now()
await cdp.send('Page.navigate', { url: 'http://localhost:5173/#/data?tab=env&_t=' + ts })
await sleep(500)
await cdp.send('Page.reload', { ignoreCache: true })

let ready = false
for (let i = 0; i < 40; i++) {
  await sleep(500)
  if (await cdp.eval(`document.body.innerText.indexOf('\u5f00\u59cb\u56de\u653e') >= 0`)) { ready = true; break }
}
if (!ready) throw new Error('SPA 未渲染')

// 1) 切换到「模型决策」
const switched = await cdp.eval(`(() => {
  const sel = document.querySelector('select');
  if (!sel) return 'no-select';
  const opts = [...sel.options].map(o => ({ v: o.value, t: o.textContent.trim() }));
  const modelOpt = opts.find(o => o.v === 'model');
  if (!modelOpt) return 'no-model-option:' + JSON.stringify(opts);
  sel.value = 'model';
  sel.dispatchEvent(new Event('change', { bubbles: true }));
  return JSON.stringify(opts);
})()`)
console.log('[switch]', switched)
await sleep(1500)

// 2) 模型下拉是否出现、有哪些模型
const models = await cdp.eval(`(() => {
  const sels = [...document.querySelectorAll('select')];
  const s = sels.length > 1 ? sels[1] : null;
  if (!s) return JSON.stringify({ model_select: false, select_count: sels.length });
  const opts = [...s.options].map(o => o.textContent.trim());
  return JSON.stringify({ model_select: true, count: opts.length, first: opts.slice(0, 6) });
})()`)
console.log('[models]', models)
await cdp.shot('e2e-5-model-mode-form.png')

// 3) 填表并开始回放
const fill = await cdp.eval(`(() => {
  const ins = document.querySelectorAll('input');
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
  setter.call(ins[0], '002659'); ins[0].dispatchEvent(new Event('input', { bubbles: true }));
  setter.call(ins[1], '20260601'); ins[1].dispatchEvent(new Event('input', { bubbles: true }));
  const btn = [...document.querySelectorAll('button')].find(b => b.textContent.indexOf('\u5f00\u59cb\u56de\u653e') >= 0);
  if (!btn) return 'no-btn';
  btn.click(); return 'clicked';
})()`)
console.log('[start]', fill)

let started = false
for (let i = 0; i < 60; i++) {
  await sleep(500)
  const v = await cdp.eval(`(() => {
    const btns = [...document.querySelectorAll('button')].map(b => ({ t: b.textContent.trim(), d: b.disabled }));
    const auto = btns.find(b => b.t.indexOf('\u81ea\u52a8') >= 0);
    const t = document.body.innerText;
    return JSON.stringify({
      auto_btn: auto || null,
      revealed: (t.match(/\u5df2\u63ed\u793a\u81f3[^\\n]*/) || [''])[0],
      has_canvas: document.querySelectorAll('canvas').length,
    });
  })()`)
  const o = JSON.parse(v)
  if (o.auto_btn) { started = true; console.log('[started]', v); break }
  if (i % 10 === 9) console.log('[wait]', v)
}
if (!started) throw new Error('模型会话未建立')
await cdp.shot('e2e-6-model-session.png')

// 4) 点击「自动」让模型决策推进
const auto = await cdp.eval(`(() => {
  const btn = [...document.querySelectorAll('button')].find(b => b.textContent.trim().indexOf('\u81ea\u52a8') >= 0);
  if (!btn) return 'no-auto';
  if (btn.disabled) return 'disabled';
  btn.click();
  return 'clicked';
})()`)
console.log('[auto]', auto)
await sleep(3000)
const afterAuto = await cdp.eval(`(() => {
  const t = document.body.innerText;
  return JSON.stringify({
    cursor: (t.match(/\\d{8}\uff08\\d+\\/\\d+\uff09/) || [''])[0],
    revealed: (t.match(/\u5df2\u63ed\u793a\u81f3[^\\n]*/) || [''])[0],
    filled: t.indexOf('\u5df2\u6210\u4ea4') >= 0,
    no_fill_reason: (t.match(/\u672a\u6210\u4ea4[^\\n]*/) || [''])[0],
    body_len: t.length,
  });
})()`)
console.log('[after-auto]', afterAuto)
await cdp.shot('e2e-7-after-auto.png')

// 5) 连续推进 5 次（验证多次自动后仍有响应）
await cdp.eval(`(() => {
  const btn = [...document.querySelectorAll('button')].find(b => b.textContent.trim().indexOf('\u8fde\u7eed') >= 0);
  if (btn && !btn.disabled) btn.click();
  return 'clicked';
})()`)
await sleep(4000)
const afterLoop = await cdp.eval(`(() => {
  const t = document.body.innerText;
  return JSON.stringify({
    cursor: (t.match(/\\d{8}\uff08\\d+\\/\\d+\uff09/) || [''])[0],
    revealed: (t.match(/\u5df2\u63ed\u793a\u81f3[^\\n]*/) || [''])[0],
    running: t.indexOf('\u8fd0\u884c\u4e2d') >= 0,
  });
})()`)
console.log('[after-loop]', afterLoop)
await cdp.shot('e2e-8-after-loop.png')

console.log('\n[done]')
process.exit(0)

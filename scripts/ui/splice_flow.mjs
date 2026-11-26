import { chromium } from 'playwright'
import { mkdirSync } from 'node:fs'
const B = process.env.APP_BASE || 'http://127.0.0.1:8000'
const OUT = process.env.OUT_DIR || 'ui-shots-splice'
mkdirSync(OUT, { recursive: true })
const browser = await chromium.launch({
  headless: true,
  args: ['--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage'],
  ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : {}),
})
const ctx = await browser.newContext({ viewport: { width: 1500, height: 1000 } })
const page = await ctx.newPage()
const errs = []
page.on('pageerror', e => errs.push('PAGEERROR ' + e.message))
page.on('console', m => { if (m.type() === 'error') errs.push('CONSOLE ' + m.text()) })
const shot = async (n) => { await page.screenshot({ path: `${OUT}/${n}.png`, fullPage: true }) }
async function login(u, p) {
  await page.goto(B + '/login', { waitUntil: 'networkidle' })
  await page.evaluate(() => localStorage.clear())
  await page.goto(B + '/login', { waitUntil: 'networkidle' })
  await page.fill('input[type=text]', u)
  await page.fill('input[type=password]', p)
  await page.click('button[type=submit]')
  await page.waitForLoadState('networkidle')
  await page.waitForTimeout(500)
}
async function openFirstOrder() {
  await page.locator('button:has-text("查看 / 操作")').first().click()
  await page.waitForTimeout(500)
}

// planner: create splice requirement
await login('planner', 'planner123')
await page.goto(B + '/requirements', { waitUntil: 'networkidle' })
await page.click('text=＋ 新建需求')
await page.click('text=填入拼接例题 3000×1')
await page.fill('input[placeholder="REQ-..."]', 'REQ-SPLICE-UI')
await page.click('button:has-text("创建需求")')
await page.waitForURL('**/requirements/*', { timeout: 10000 })
await page.waitForTimeout(500)
const reqId = page.url().split('/').pop()

// splice page: evaluate good example
await page.goto(B + '/splice', { waitUntil: 'networkidle' })
await page.waitForTimeout(500)
await page.click('button:has-text("填入 1900+1200 例题")')
await page.click('button:has-text("服务端复核")')
await page.waitForTimeout(1000)
const evalTxt = await page.textContent('body')
console.log('CHECK joint 1800-1900 in eval:', /1800/.test(evalTxt) && /1900/.test(evalTxt))
await shot('s1-evaluated-ok')

// create order
await page.locator('input[type=checkbox]').last().check()
await page.click('button:has-text("生成拼接工单")')
await page.waitForTimeout(1000)
await shot('s2-draft')

// approve -> reserved
await page.click('button:has-text("批准拼接方案")')
await page.waitForTimeout(1000)
await shot('s3-reserved')

// picker pick
await login('picker', 'picker123')
await page.goto(B + '/splice', { waitUntil: 'networkidle' })
await page.waitForTimeout(500)
await openFirstOrder()
await page.click('button:has-text("工装员领取")')
await page.waitForTimeout(1000)
await shot('s4-picked')

// joiner glue -> curing
await login('joiner', 'joiner123')
await page.goto(B + '/splice', { waitUntil: 'networkidle' })
await page.waitForTimeout(500)
await openFirstOrder()
await page.click('button:has-text("实际胶接报工")')
await page.waitForTimeout(1000)
await shot('s5-glued')

// planner (correct role) tries to ship during curing -> must be rejected
await login('planner', 'planner123')
await page.goto(B + '/splice', { waitUntil: 'networkidle' })
await page.waitForTimeout(500)
const shipGuard = await page.evaluate(async () => {
  const token = localStorage.getItem('cutplan.token')
  const orders = await (await fetch('/api/splice/orders', { headers: { Authorization: 'Bearer ' + token } })).json()
  const o = orders.orders.find(x => x.status === 'glued')
  const r = await fetch(`/api/splice/orders/${o.id}/ship`, { method: 'POST', headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' }, body: '{}' })
  return { status: r.status, body: await r.json() }
})
console.log('SHIP DURING CURE blocked?', shipGuard.status === 409, shipGuard.body?.detail?.code)
await openFirstOrder()
await shot('s6-cure-in-progress')

// demo advance cure
await openFirstOrder()
await page.click('button:has-text("演示：推进固化计时到完成")')
await page.waitForTimeout(900)
await shot('s7-cure-done')

// inspector inspect pass -> piece
await login('inspector', 'inspector123')
await page.goto(B + '/splice', { waitUntil: 'networkidle' })
await page.waitForTimeout(500)
await openFirstOrder()
await page.click('button:has-text("验收通过")')
await page.waitForTimeout(1000)
await shot('s8-inspected-pass')

// planner ship
await login('planner', 'planner123')
await page.goto(B + '/splice', { waitUntil: 'networkidle' })
await page.waitForTimeout(500)
await openFirstOrder()
await page.click('button:has-text("发货")')
await page.waitForTimeout(900)
await shot('s9-shipped')

// cross page: requirement detail splice section + progress
await page.goto(B + `/requirements/${reqId}`, { waitUntil: 'networkidle' })
await page.waitForTimeout(600)
const reqTxt = await page.textContent('body')
console.log('REQ detail shows splice order?', /SPL-/.test(reqTxt))
await shot('s10-requirement-detail')

// handover sign the spliced piece
await page.goto(B + '/handover', { waitUntil: 'networkidle' })
await page.waitForTimeout(600)
await shot('s11-handover')
const signBtn = page.locator('button:has-text("提交项目签收")')
if (await signBtn.count()) {
  await signBtn.click()
  await page.waitForTimeout(900)
}
await shot('s12-handover-signed')

// inventory: short stock consumed, connectors consumed
await page.goto(B + '/inventory', { waitUntil: 'networkidle' })
await page.waitForTimeout(600)
await shot('s13-inventory')

// forbidden arrangement re-check
await login('planner', 'planner123')
await page.goto(B + '/splice', { waitUntil: 'networkidle' })
await page.waitForTimeout(500)
await page.click('button:has-text("填入 1600+1500 反例")')
await page.click('button:has-text("服务端复核")')
await page.waitForTimeout(1000)
const badTxt = await page.textContent('body')
console.log('FORBIDDEN detected?', /1500/.test(badTxt) && /1600/.test(badTxt) && /禁/.test(badTxt))
await shot('s14-forbidden')

console.log('ERRS', JSON.stringify(errs, null, 1))
await browser.close()

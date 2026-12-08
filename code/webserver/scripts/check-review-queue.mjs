/* ============================================================
 * 待确认队列「点一下只发一次写请求 + 跳过不会绕回同一批」的可执行校验
 * （`npm run check:review`）
 * ============================================================
 * 为什么必须是「真的执行」而不是看代码
 * ----------------------------------
 *   这类问题**不会报错**：链路仍然是"点跳过 -> 下一张"，只是
 *     ① 中间偷偷发了 11 次串行 GET（实测 3 秒多）；
 *     ② 跳过累积到几百条后，服务端又把同一批 20 张发回来，
 *        用户就一直在那 20 张里循环（实测复现，见 §「长跑」那段）。
 *   代码怎么看都正常，只有把「请求了什么、拿回来的是不是同一批」数出来才算证据。
 *
 * 要守住的性质：
 *     ① 确认/忽略一次 = 1 次写请求，**0 次读**（本地前进）；
 *     ② 跳过 = 0 次请求，只推进本机断点（**不再累积 faceCode 列表**）；
 *     ③ 补页 / 刷新续看都用**游标**（afterQuality/afterRecID），与跳过多少条无关 ——
 *        旧实现把跳过集塞进 GET query，被 16KB 请求头卡在 300 条，超了就重复；
 *     ④ 「剩余」与「总数」是两个数：跳过之后剩余要减少，总数不动；
 *     ⑤ 刷新后从断点续看；一轮走完可「开始下一轮」，只处理跳过的那些。
 *
 * 怎么跑：`npm run check:review`
 *   store 里用了 `@/api/*` 别名，Node 直接 import 不了，所以先用 vite 以
 *   **ssr** 模式打成 Node 可执行模块（产物在 dist-ssr/，已 gitignore），再 node 跑。
 *
 * 打桩方式：`@/api/request` 是 axios 实例的**单例模块对象**，直接把 get/put/post
 *   替换成记录函数即可 —— 不用引入测试框架，也不会碰真实网络。
 *   服务端用"质量分递减、recID 递增"的假队列，足以复现游标与轮次的行为。
 */
import { createPinia, setActivePinia } from 'pinia'
import request from '../src/api/request.js'
import { useReviewStore } from '../src/store/review.js'

const ROUND_KEY = 'pb.review.round.v2'

let failed = 0
function check(name, got, want) {
  const ok = JSON.stringify(got) === JSON.stringify(want)
  if (!ok) failed += 1
  console.log('%s %s -> %s%s', ok ? '[ok]  ' : '[FAIL]', name, JSON.stringify(got),
    ok ? '' : '（期望 ' + JSON.stringify(want) + '）')
}

// ---- localStorage 打桩（Node 没有；store 内部对缺失/异常都有兜底）----
const memory = new Map()
globalThis.localStorage = {
  getItem: (key) => (memory.has(key) ? memory.get(key) : null),
  setItem: (key, value) => memory.set(key, String(value)),
  removeItem: (key) => memory.delete(key),
}

// ---- 假服务端：质量分递减、recID 递增的一条队列 ----
const SERVER_ROWS = 5000
const serverRows = Array.from({ length: SERVER_ROWS }, (_, i) => ({
  faceCode: 'fc' + String(i).padStart(32, '0'),
  recID: i + 1,
  quality: Number((0.99 - i * 0.0001).toFixed(4)),
  photoCode: 'PH_' + i,
}))
/** 已处理（离队）的 faceCode —— assign/stranger 会加进来 */
const removed = new Set()
const pendingRows = () => serverRows.filter((row) => !removed.has(row.faceCode))

const calls = []
request.get = async (url, config = {}) => {
  const params = config.params || {}
  calls.push({ method: 'GET', url, params })
  if (url === '/review/pending/count') {
    return { ok: true, pendingCount: pendingRows().length, disputedCount: 0 }
  }
  if (url !== '/review/pending') return { ok: true }

  const size = Number(params.size) || 20
  // 游标语义：严格排在 (quality DESC, recID ASC) 之后
  const afterRecID = params.afterRecID === undefined ? null : Number(params.afterRecID)
  const afterQuality = params.afterQuality === undefined ? null : Number(params.afterQuality)
  const rows = pendingRows().filter((row) => {
    if (afterRecID === null) return true
    if (row.quality < afterQuality) return true
    return row.quality === afterQuality && row.recID > afterRecID
  })
  const page = rows.slice(0, size)
  const tail = page[page.length - 1]
  return {
    ok: true,
    // recID / quality 必须带出去：前端要把 (quality, recID) 存成本机断点
    items: page.map((row) => ({
      faceCode: row.faceCode, photoCode: row.photoCode,
      quality: row.quality, recID: row.recID, topCandidates: [],
    })),
    total: pendingRows().length,
    // 真接口口径：**请求游标之后**还剩多少条（queue.countPendingAfter）
    remaining: rows.length,
    exhausted: rows.length <= size,
    scanCapped: false,
    nextQuality: tail ? tail.quality : null,
    nextRecID: tail ? tail.recID : null,
  }
}

request.put = async (url, body) => {
  calls.push({ method: 'PUT', url, body })
  const matched = String(url).match(/^\/review\/([^/]+)\/assign$/)
  if (matched) removed.add(decodeURIComponent(matched[1]))
  return { ok: true, pendingCount: pendingRows().length, disputedCount: 0,
    person: { photoCount: 3, faceCount: 5 } }
}

request.post = async (url, body, config = {}) => {
  calls.push({ method: 'POST', url, body, params: config.params || {} })
  for (const code of body?.faceCodes || []) removed.add(String(code))
  return { ok: true, pendingCount: pendingRows().length, disputedCount: 0,
    assigned: (body?.faceCodes || []).length }
}

const countOf = (method, url) =>
  calls.filter((c) => c.method === method && c.url === url).length
const lastPendingCall = () => calls.filter((c) => c.url === '/review/pending').pop()

async function main() {
  // ---- ① 干净启动：首屏 1 次读，从队首取 ----
  setActivePinia(createPinia())
  const review = useReviewStore()
  await review.fetchPending({ reset: true })
  check('首屏取页只发 1 次 GET', countOf('GET', '/review/pending'), 1)
  check('首屏 20 条', review.pendingItems.length, 20)
  check('首屏从队首取（不带游标）',
    Object.prototype.hasOwnProperty.call(calls[0].params, 'afterRecID'), false)
  check('不再发送 excludeFaceCodes（URL 长度上限的根源）',
    Object.prototype.hasOwnProperty.call(calls[0].params, 'excludeFaceCodes'), false)
  check('不再发送 skippedFaceCodes（剩余改由游标数）',
    Object.prototype.hasOwnProperty.call(calls[0].params, 'skippedFaceCodes'), false)
  check('没有跳过时剩余 == 总数', review.remaining, review.pendingTotal)

  // ---- ② 连点 10 次确认：10 次 PUT，**0 次 GET** ----
  const totalBeforeConfirm = review.pendingTotal
  const before = calls.length
  for (let i = 0; i < 10; i += 1) {
    await review.confirmCandidate({ personCode: 'P_x', displayName: 'X' })
  }
  const afterTen = calls.slice(before)
  check('10 次确认 = 10 次 PUT', afterTen.filter((c) => c.method === 'PUT').length, 10)
  check('10 次确认 = 0 次 GET（缓冲还够，不补页）',
    afterTen.filter((c) => c.method === 'GET').length, 0)
  check('本地缓冲已摘掉 10 条', review.pendingItems.length, 10)
  check('剩余跟着减 10', review.remaining, totalBeforeConfirm - 10)

  // ---- ③ 跳过 3 次：0 次请求，但"剩余"要减少、"总数"不动、断点要落本机 ----
  const totalBeforeSkip = review.pendingTotal
  const remainingBeforeSkip = review.remaining
  const beforeSkip = calls.length
  for (let i = 0; i < 3; i += 1) await review.skip()
  check('跳过 3 次 = 0 次请求', calls.length - beforeSkip, 0)
  check('本轮跳过数 = 3', review.roundSkipped, 3)
  check('总数不动（跳过的脸仍在待确认里）', review.pendingTotal, totalBeforeSkip)
  check('剩余跟着减（跳过的不用再处理）', review.remaining, remainingBeforeSkip - 3)
  check('断点写进本机（不是 faceCode 列表）',
    Number.isInteger(JSON.parse(memory.get(ROUND_KEY) || '{}').after?.recID), true)

  // ---- ④ 缓冲见底补页：带游标，且**不再上报任何列表** ----
  //      缓冲 10 条 -> 再跳 5 条到低水位 -> 触发 1 次补页
  for (let i = 0; i < 5; i += 1) await review.skip()
  const prefetch = lastPendingCall()
  check('补页带游标 afterRecID', typeof prefetch?.params?.afterRecID, 'number')
  check('补页带游标 afterQuality', typeof prefetch?.params?.afterQuality, 'number')
  check('补页不带 excludeFaceCodes',
    Object.prototype.hasOwnProperty.call(prefetch?.params || {}, 'excludeFaceCodes'), false)
  check('补页不带 skippedFaceCodes',
    Object.prototype.hasOwnProperty.call(prefetch?.params || {}, 'skippedFaceCodes'), false)

  // ---- ⑤ 忽略 = 1 次写 + 0 次读，且带 withCentroid=0 ----
  const beforeIgnore = calls.length
  await review.ignoreCurrent()
  const ignoreCalls = calls.slice(beforeIgnore)
  check('忽略 = 1 次 POST', ignoreCalls.filter((c) => c.method === 'POST').length, 1)
  check('忽略 = 0 次 GET', ignoreCalls.filter((c) => c.method === 'GET').length, 0)
  check('忽略不带质心明细（withCentroid=0）', ignoreCalls[0].params.withCentroid, 0)

  // ---- ⑥ 刷新：断点还在，且**从断点续取**（不再靠排除集） ----
  const savedAfter = JSON.parse(memory.get(ROUND_KEY) || '{}').after
  setActivePinia(createPinia())
  const afterReload = useReviewStore()
  check('刷新后断点仍在', Number.isInteger(savedAfter?.recID), true)
  const beforeReload = calls.length
  await afterReload.fetchPending({ reset: true })
  const reloadCall = calls[beforeReload]
  check('刷新后续看带的是断点游标', Number(reloadCall.params.afterRecID),
    Number(savedAfter.recID))
  check('刷新后仍不发排除集',
    Object.prototype.hasOwnProperty.call(reloadCall.params, 'excludeFaceCodes'), false)
  // 断点之后的第一条：既不能重复已处理的，也不能漏掉没处理的
  check('刷新后第一条紧接断点之后（不重不漏）',
    Number(afterReload.pendingItems[0]?.recID), Number(savedAfter.recID) + 1)

  // ---- ⑦ 「从头再看一遍」：清断点，轮次不变 ----
  await afterReload.startOver()
  const overCall = lastPendingCall()
  check('从头再看：不带游标',
    Object.prototype.hasOwnProperty.call(overCall.params, 'afterRecID'), false)
  check('从头再看：本轮跳过清零', afterReload.roundSkipped, 0)
  check('从头再看：轮次不变', afterReload.roundNo, 1)

  // ---- ⑧ 「开始下一轮」：轮次 +1、断点清空 ----
  //      本轮跳过的脸仍在队列里，清空断点从队首取 = 只看它们（不需要任何列表）。
  await afterReload.startNextRound()
  check('开始第 2 轮：轮次 +1', afterReload.roundNo, 2)
  check('开始第 2 轮：断点清空', JSON.parse(memory.get(ROUND_KEY) || '{}').after, null)

  // ---- ⑨ 长跑（这是本次真正修的 bug）：连跳 400 次，缓冲里不许出现重复 ----
  //      旧实现被 300 条上限卡住，超了就开始重复，用户表现为"一直在那 20 张里循环"。
  setActivePinia(createPinia())
  const longRun = useReviewStore()
  await longRun.fetchPending({ reset: true })
  let duplicated = 0
  let emptyAt = -1
  for (let i = 0; i < 400; i += 1) {
    if (!longRun.current) {
      emptyAt = i
      break
    }
    await longRun.skip()
    const codes = longRun.pendingItems.map((one) => one.faceCode)
    if (new Set(codes).size !== codes.length) duplicated += 1
  }
  check('连跳 400 次：缓冲里没有重复的脸', duplicated, 0)
  check('连跳 400 次：缓冲没被跑空（队列还有的是）', emptyAt, -1)
  check('连跳 400 次：跳过数如实记到 400（**没有容量截断**）', longRun.roundSkipped, 400)
  check('补页请求数量与缓冲/低水位匹配（不是一次点击一页）',
    countOf('GET', '/review/pending') < 60, true)

  console.log(failed ? `\n${failed} 项不通过` : '\n全部通过')
  if (failed) process.exitCode = 1
}

main()

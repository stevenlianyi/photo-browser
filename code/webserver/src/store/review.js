/* ============================================================
 * 待确认 store —— 两条队列 + 侧栏角标
 * ============================================================
 * 侧栏/顶栏角标是**两个数**（pendingCount / disputedCount），不合并成一个
 * （设计稿 §4.6 明确要求）：「待确认」是没归属的脸，「我不同意」是机器自动认的，
 * 两者要处理的问题不同，合并后用户不知道该先看哪个。
 *
 * ⚠️ pendingCount / disputedCount 是两个不同口径的计数，别拿 pb_scan_job.pendingCount
 *    之类的字段顶替（步骤 3/7 已标注过这个坑）。
 *
 * 写操作为什么不逐个调 fetchBadge()
 * --------------------------------
 * /api/review/* 的每个写接口**都把新的 pendingCount / disputedCount 一起回带**
 * （api/review.py 的 `_counts()`）。所以确认/改判之后直接吃响应里的两个数即可，
 * 少一次往返；只有「别处改了库」时才需要重新拉（页面 onActivated 时做一次）。
 */
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { getPhoto, listPersons } from '@/api/browse'
import { createContact } from '@/api/contacts'
import {
  assignFace,
  batchAssign,
  fixFace,
  getClusterMembers,
  getDisputed,
  getPending,
  getPendingCount,
  splitFace,
} from '@/api/review'

export const REVIEW_TABS = [
  { name: 'pending', label: '待确认' },
  { name: 'disputed', label: '我不同意' },
]

/** 一页取多少条待确认（一次确认后要能连着看几条，别每确认一次就请求一次） */
const PENDING_PAGE_SIZE = 20

/**
 * 本地缓冲的**低水位**：剩余待处理条数 <= 这个值时，后台静默补一页。
 * -----------------------------------------------------------------
 * 取 5 而不是 1：用户连点确认时，补页请求要来得及在「看完第 3 条」前回来，
 * 于是永远不必停下来等网络。取太大（比如 10）则一次确认可能触发连补两页。
 */
const PENDING_LOW_WATER = 5

/**
 * 本轮的**断点**（跨会话，存本机）。
 * ---------------------------------
 * 跳过 = 「本轮先放一放」：这一轮不再出现，整轮走完后单独一轮集中处理。
 * 因此不需要保存任何 faceCode 列表 —— 只保存**最后一条已处理项的排序键**
 * `(quality, recID)`。队列本身就是按这个键全序的（见 queue._pendingRecIds）。
 *
 * ⚠️ 为什么不存「跳过集」了（这是本次改版的核心）
 *    旧实现把跳过的 faceCode 拼进 GET query 的 `excludeFaceCodes`，
 *    于是被 URL 长度卡死在 **300 条**（h11 请求头 16KB）。超了就 FIFO 丢弃，
 *    被丢弃的脸在下一次从队首取页时又回来 —— 用户看到的就是「翻几十页都在
 *    重复」。游标只有两个数字，与跳过多少条完全无关，不存在容量退化。
 *
 * ⚠️ 断点必须是「**用户已处理的那一条**」，不能是「这一页的最后一条」：
 *    后者会把手里还没看过的那几条整段跳过去（它们仍在队列里，却再也不出现）。
 *    所以 dropLocal() 摘条目时只把断点推进到「所有更靠前的条目都已处理」的位置
 *    （见 advanceRoundCursor：界面顺序 ≠ 队列顺序，不能简单取最靠后那条）。
 *
 * ⚠️ 键名带 `.v2`：旧键 `pb.review.deferred.v1` 是一份 faceCode 列表，
 *    结构完全不同 —— 换键名等于自然作废，不会读到半新半旧的数据。
 */
const ROUND_STORAGE_KEY = 'pb.review.round.v2'

/** 空轮次：第 1 轮、无断点、还没跳过 */
function emptyRound() {
  return { round: 1, after: null, skipped: 0 }
}

/**
 * 校验并归一化一条断点。坏数据一律当「没有断点」（从头开始）——
 * 断点失效最多"多问一次"，不该让页面起不来。
 */
function normalizeAfter(value) {
  if (!value || typeof value !== 'object') return null
  const recID = Number(value.recID)
  if (!Number.isInteger(recID) || recID <= 0) return null
  const quality = Number(value.quality)
  // quality 是队列的分页键（正式库全非空）。空值没法表达成 query 参数，
  // 存下来也发不出去 —— 索性当没有；这类脸本来就排在队尾，属极端边角。
  if (!Number.isFinite(quality)) return null
  return { quality, recID }
}

/** localStorage 在 Node（校验脚本）/ 隐私模式下可能不存在或抛异常，全部兜住 */
function readRoundState() {
  try {
    if (typeof localStorage === 'undefined') return emptyRound()
    // 旧版的跳过集（300 条 faceCode ≈ 10KB）已经没有任何消费者，顺手清掉：
    // 既省空间，也免得后来人以为它还在生效。
    try {
      localStorage.removeItem('pb.review.deferred.v1')
    } catch (e) { /* 隐私模式下删不掉也无所谓 */ }
    const raw = localStorage.getItem(ROUND_STORAGE_KEY)
    if (!raw) return emptyRound()
    const parsed = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object') return emptyRound()
    const round = Math.floor(Number(parsed.round))
    const skipped = Math.floor(Number(parsed.skipped))
    return {
      round: Number.isFinite(round) && round >= 1 ? round : 1,
      skipped: Number.isFinite(skipped) && skipped >= 0 ? skipped : 0,
      after: normalizeAfter(parsed.after),
    }
  } catch (e) {
    console.warn('[review] 读取本机断点失败，按「从头开始」处理：', e?.message || e)
    return emptyRound()
  }
}

function writeRoundState(state) {
  try {
    if (typeof localStorage === 'undefined') return
    localStorage.setItem(ROUND_STORAGE_KEY, JSON.stringify({
      round: state.round,
      skipped: state.skipped,
      after: state.after,
    }))
  } catch (e) {
    // 配额满 / 隐私模式：不影响本次会话（内存里仍然有效），只是下次打开会回队首
    console.warn('[review] 保存本机断点失败（仅影响下次打开）：', e?.message || e)
  }
}

/** 一条队列条目的排序键 `(quality, recID)`；取不到就是 null */
function sortKeyOf(item) {
  return normalizeAfter({ quality: item?.quality, recID: item?.recID })
}

/** a 是否排在 b 之后（队列序 = quality DESC, recID ASC） */
function sortKeyAfter(a, b) {
  if (a.quality !== b.quality) return a.quality < b.quality
  return a.recID > b.recID
}

export const useReviewStore = defineStore('review', () => {
  /** 侧栏角标（两个独立计数） */
  const pendingCount = ref(0)
  const disputedCount = ref(0)

  const activeTab = ref('pending')

  // ---- Tab1 待确认 ----
  const pendingItems = ref([])
  /** 队列总数（**含**本会话/本机跳过的脸）—— 与侧栏 pendingCount 同一个数 */
  const pendingTotal = ref(0)
  /**
   * 服务端算的「**断点之后**还剩多少条待确认」—— 不含手里缓冲里没处理的那些。
   * 进度文案显示的「剩余」由 `remaining` 再加上缓冲条数合成（见那里的注释）。
   */
  const pendingAfterRemaining = ref(0)
  /**
   * 取页用的页码。**恒为 1**（保留导出只为兼容）：取页靠的是游标
   * `afterQuality/afterRecID`，不靠 offset 往后翻，理由见 `fetchPending()`。
   */
  const pendingPage = ref(1)
  /** 当前处理到第几条（0 起）。确认/跳过会把该条从本地摘掉，游标不动 = 自动前进 */
  const cursor = ref(0)
  const pendingLoading = ref(false)
  /**
   * 取页游标 `{quality, recID}`：这一批的最后一条，补页时原样发回去。
   * 与「本机断点」（roundState.after）**不是一回事**：
   *   · 这个只活在内存里，决定"下一批从哪取"；
   *   · 断点写 localStorage，决定"刷新后从哪续看"，且只推进到**已处理**的那条。
   */
  const pendingAfter = ref(null)
  /** 服务端说「没有更多了」——避免空翻 */
  const pendingExhausted = ref(false)
  /** 后台补页是否在飞（防并发重复补页） */
  const pendingFetching = ref(false)
  /** 正在提交哪一条（禁用重复点击） */
  const busyFaceCode = ref('')

  /**
   * 本轮状态：`{round, after, skipped}`，存本机（见 ROUND_STORAGE_KEY 的注释）。
   * 跳过只让 `skipped` +1、把 `after` 推进到那条，**不保存任何 faceCode 列表**。
   */
  const roundState = ref(readRoundState())
  /** 第几轮（第 2 轮起 = 只看上一轮跳过的那些） */
  const roundNo = computed(() => roundState.value.round)
  /** 本轮已经跳过多少条（进度文案用；不保存具体是哪些） */
  const roundSkipped = computed(() => roundState.value.skipped)

  // ---- Tab2 我不同意 ----
  const disputedGroups = ref([])
  const disputedTotal = ref(0)
  const disputedPhotoTotal = ref(0)
  const disputedPage = ref(1)
  const disputedLoading = ref(false)
  const busyPhotoCode = ref('')

  /** 本次会话已处理条数（「剩余 N · 已完成 M」） */
  const doneCount = ref(0)

  // ---- 辅助数据 ----
  /** photoCode -> /api/photos/{code} 详情（左侧大图 + 人脸框需要 bbox） */
  const photoCache = ref({})
  /** personCode -> personSummary（候选的「关系提示」来自 pb_person.relation） */
  const personDirectory = ref({})
  /** 批量确认抽屉：当前簇的成员 */
  const clusterMembers = ref([])
  const clusterCode = ref('')
  const clusterLoading = ref(false)

  const badgeTotal = computed(() => pendingCount.value + disputedCount.value)
  const hasBadge = computed(() => badgeTotal.value > 0)

  const current = computed(() => pendingItems.value[cursor.value] || null)
  /**
   * 还要人处理多少条 = 「断点之后的条数」+「手里还没处理的缓冲条数」。
   *
   * ⚠️ 三个数**各有各的用途，不能互相顶替**（R17b 明确分家）：
   *    `pendingTotal`    队列总数，**含**本轮跳过的 —— 与侧栏「待确认」角标同一个数；
   *    `remaining`（本处）**不含**本轮跳过的 —— 进度文案"剩余 N 条"，
   *                      它必须能真的被点到 0，否则进度是个谎；
   *    `doneCount`       本次会话**确认/改判**过的条数（跳过不算）。
   *
   * 为什么是"服务端游标计数 + 缓冲条数：
   *   服务端数的是严格排在**取页游标**之后的行；而手里缓冲里的那几条
   *   仍然待确认、且排在游标之前，不加上就会让进度提前归零。
   *   确认/跳过都会把条目从缓冲里摘掉，于是这个数自然递减 ——
   *   不再需要"总数 - 跳过数"这种要前端上报整份跳过集的老口径。
   */
  const remaining = computed(() => {
    const buffered = Math.max(0, pendingItems.value.length - cursor.value)
    return Math.max(0, pendingAfterRemaining.value + buffered)
  })

  /** 角标取值（接口还没接上时为 0，侧栏显示「0」而不是隐藏按钮） */
  function badgeOf(tabName) {
    return tabName === 'disputed' ? disputedCount.value : pendingCount.value
  }

  /** 吃写接口回带的两个计数（少一次往返） */
  function applyCounts(data) {
    if (!data) return
    if (data.pendingCount !== undefined) pendingCount.value = Number(data.pendingCount) || 0
    if (data.disputedCount !== undefined) disputedCount.value = Number(data.disputedCount) || 0
  }

  async function fetchBadge() {
    const data = await getPendingCount()
    applyCounts(data)
    return data
  }

  /**
   * 取一页待确认。两条路径，**不要混用**：
   *
   *   reset（首屏、刷新、「开始下一轮/从头再看」）：从**本机断点**续取；
   *   补页（低水位）：带 `afterQuality / afterRecID` 游标，服务端只返回**严格排在它之后**的行。
   *
   * 为什么只用游标、不再发「排除集」（本次改版的核心）
   * ------------------------------------------------
   *   旧实现把跳过的 faceCode 拼进 `excludeFaceCodes` 发给服务端排除。
   *   但那是 GET query，撞上 h11 的 16KB 请求头上限，本地只能留 **300 条**；
   *   超了 FIFO 丢弃，被丢掉的脸下次从队首取页时又回来 —— 用户看到的就是
   *   「翻几十页都在重复」。游标只要一个 (quality, recID)，与跳过多少条无关，
   *   也不存在任何容量上限。
   *
   * ⚠️ 「还有没有下一页」看 `exhausted`，不看 `items.length < total`。
   *    `scanCapped` 只表示"这次扫到上限先停、游标已推进"，**不是**到头了。
   */
  async function fetchPending({ reset = false, silent = false } = {}) {
    if (reset) {
      pendingPage.value = 1
      cursor.value = 0
      pendingExhausted.value = false
      // 断点在本机：刷新/重开后从这里续看，不回到队首重来
      pendingAfter.value = roundState.value.after
    } else if (pendingExhausted.value || pendingFetching.value) {
      return null
    }
    if (!silent) pendingLoading.value = true
    pendingFetching.value = true
    try {
      const params = {
        page: 1,
        size: PENDING_PAGE_SIZE,
        topN: 5,
      }
      if (pendingAfter.value) {
        params.afterQuality = pendingAfter.value.quality
        params.afterRecID = pendingAfter.value.recID
      }
      const data = await getPending(params)
      const list = data?.items ?? []
      if (reset) {
        pendingItems.value = list
      } else {
        // 去重是**防御**：正常游标不会给重复，但一旦给了，本地就会出现
        // 同一张脸的两张卡（跳过一张还有一张顶着）——那正是体感 bug 的来源
        const seen = new Set(pendingItems.value.map((one) => one?.faceCode))
        const fresh = list.filter((one) => one?.faceCode && !seen.has(one.faceCode))
        pendingItems.value = [...pendingItems.value, ...fresh]
      }
      pendingTotal.value = Number(data?.total ?? pendingTotal.value) || 0
      // 「剩余」基线 = **取页游标之后**还剩多少条。
      // ⚠️ 必须减去这一批的条数：`data.remaining` 是相对**请求时**的游标数的，
      //    而这批已经取出来了，取完之后的新游标（= 末条的排序键）之后
      //    只剩 `remaining - list.length` 条。不减就会把这 20 条数两次，
      //    表现是「剩余」永远比实际多一页、走到最后也归不了零。
      pendingAfterRemaining.value = Math.max(0, (Number(data?.remaining ?? 0) || 0) - list.length)
      pendingAfter.value = data?.nextRecID === null || data?.nextRecID === undefined
        ? null
        : { quality: data.nextQuality, recID: data.nextRecID }
      // 扫到上限但游标也没推进 => 再问也是同一段，按"到头"处理，免得空转
      pendingExhausted.value = Boolean(data?.exhausted)
        || (Boolean(data?.scanCapped) && !pendingAfter.value)
      return data
    } finally {
      pendingLoading.value = false
      pendingFetching.value = false
    }
  }

  /**
   * 低水位补货：本地缓冲快见底时**后台静默**补一页。
   *
   * 为什么不 await 在点击路径里：用户要的是"点完立刻看到下一条"。
   * 补页是后台事 —— 成功就多 20 条，失败手上还有几条顶着，下次动作会再试。
   */
  async function ensureBuffer() {
    if (pendingExhausted.value) return
    if (pendingItems.value.length - cursor.value > PENDING_LOW_WATER) return
    try {
      await fetchPending({ silent: true })
    } catch (e) {
      // 补页失败不该打断正在逐条处理的用户
      console.warn('[review] 静默补页失败：', e?.message || e)
    }
  }

  /**
   * 把已经离队（或已跳过）的几条从本地缓冲里摘掉；**游标不动 = 自动前进**。
   *
   * 为什么不再整队重取：这些脸在服务端已经离队（assign/stranger 都改了归属），
   * 本地摘掉与"重新取 page 1"得到的结果等价，代价却从「1 次写 + N 次读」
   * 降到「1 次写」。旧链路实测一次点击要**串行取 11 页**（plan 里有日志证据）。
   */
  function dropLocal(codes, { countAsDone = true } = {}) {
    const gone = new Set((codes || []).filter(Boolean))
    if (!gone.size) return
    const before = pendingItems.value.length
    // 摘掉之前先记下这批条目的排序键：本机断点要推进到它们里**队列序最靠后**
    // 的那条，否则刷新后会从头再来，把已经处理过的脸又问一遍。
    const removedItems = pendingItems.value.filter((item) => gone.has(item?.faceCode))
    pendingItems.value = pendingItems.value.filter((item) => !gone.has(item?.faceCode))
    const removed = before - pendingItems.value.length
    if (countAsDone) doneCount.value += removed
    advanceRoundCursor(removedItems, pendingItems.value)
    // 游标不动：被摘掉的正是它指向的那条，后面的自然顶上。
    // 只有"摘到比游标还靠前/摘空了"才需要夹住，避免 current 变成 undefined 而不自知。
    if (cursor.value > pendingItems.value.length) cursor.value = pendingItems.value.length
  }

  /**
   * 把本机断点推进到「**所有更靠前的条目都已处理**」的那个位置。
   *
   * ⚠️ 不能简单取"已处理里队列序最靠后的一条"
   * -------------------------------------------
   *   一页 20 条在**界面上**按相似度排，在**队列里**按 (quality, recID) 排，
   *   两个顺序不同。用户顺着界面处理掉前 5 条，这 5 条在队列序里可能散布整页。
   *   若把断点直接推到其中队尾那条，刷新后中间那些**还没显示过**的脸会被整段
   *   跳过（它们仍在队列里，却要等到第 2 轮才出现 —— 而这种"丢条"不报错）。
   *
   *   所以断点只推进到 `min(还没处理的条目的排序键)` 之前：
   *     · 缓冲里还有未处理 -> 只接受**严格早于**其中最早那条的已处理项；
   *     · 缓冲已清空      -> 整页都处理过了，推进到取页游标（= 这批最后一条）。
   *   只进不退：退一步就是"处理过的脸又冒出来"。
   */
  function advanceRoundCursor(removedItems, remainItems) {
    const floor = minSortKey(remainItems)
    const candidates = (removedItems || []).map(sortKeyOf).filter(Boolean)
    // 缓冲清空了 = 整页都已处理，断点可以安全地走到取页游标。
    // 先归一化：游标里的 quality 若为空（极端边角）比较大小没有意义。
    const tail = normalizeAfter(pendingAfter.value)
    if (!floor && tail) candidates.push(tail)
    let best = roundState.value.after
    for (const key of candidates) {
      if (best && !sortKeyAfter(key, best)) continue      // 只进不退
      if (floor && !sortKeyAfter(floor, key)) continue    // 不越过还没处理的
      best = key
    }
    if (best === roundState.value.after) return
    roundState.value = { ...roundState.value, after: best }
    writeRoundState(roundState.value)
  }

  /** 一组条目里队列序最靠前的排序键（空 = null） */
  function minSortKey(items) {
    let best = null
    for (const one of (items || [])) {
      const key = sortKeyOf(one)
      if (key && (!best || sortKeyAfter(best, key))) best = key
    }
    return best
  }

  /**
   * 写接口回带的 pendingCount 就是队列的最新总数，顺手同步。
   *
   * ⚠️ 这里**不要**再算「剩余」：它是 `pendingAfterRemaining + 缓冲条数` 的
   *    computed，确认/改判把条目摘出缓冲后自然递减 —— 再减一次就是双重扣减
   *    （旧实现踩过：一次操作进度掉 2）。
   */
  function syncPendingTotal(data) {
    if (data?.pendingCount === undefined) return
    pendingTotal.value = Math.max(0, Number(data.pendingCount) || 0)
  }

  async function fetchDisputed({ reset = true } = {}) {
    if (reset) disputedPage.value = 1
    disputedLoading.value = true
    try {
      const data = await getDisputed({
        page: disputedPage.value,
        groupByPhoto: 1,
        size: 20,
      })
      disputedGroups.value = data?.items ?? []
      // ⚠️ 两个总数**不是一回事**（api/review.py 的说明）：
      //    total = 人脸行数（数据口径），photoGroupTotal = 照片组数（分页口径）。
      //    分页器必须用后者，否则 37 张脸分布在 5 张照片里时会翻出 2 个空页。
      disputedTotal.value = data?.total ?? 0
      disputedPhotoTotal.value = data?.photoGroupTotal ?? 0
      return data
    } finally {
      disputedLoading.value = false
    }
  }

  /**
   * 左侧大图需要的照片详情（relPath 拿文件名、faces[] 里才有 bbox 能画人脸框）。
   * 带缓存：同一张照片里的另一张脸被处理时不用重取。
   */
  async function ensurePhoto(photoCode) {
    const code = String(photoCode || '')
    if (!code) return null
    if (photoCache.value[code]) return photoCache.value[code]
    const data = await getPhoto(code)
    photoCache.value = { ...photoCache.value, [code]: data }
    return data
  }

  /**
   * 人物名录（候选的「关系提示」来自 pb_person.relation）。
   * 只取一次：几十~几百人，一次全查比按需查便宜。
   */
  async function ensurePersonDirectory() {
    if (Object.keys(personDirectory.value).length) return personDirectory.value
    const data = await listPersons({ page: 1, size: 200, orderBy: 'displayName' })
    const map = {}
    for (const one of data?.items ?? []) map[one.personCode] = one
    personDirectory.value = map
    return map
  }

  /**
   * 全库人物模糊搜索 —— 改判/确认浮层那个搜索框走这里。
   *
   * 为什么不复用候选（topCandidates）：
   *   候选只有 topN=5 条**相似度最高**的人，而用户搜的往往是
   *   「我知道他是谁，但机器没把这条脸排进前 5」（表弟、外婆、 seldom 出现的同事）。
   *   在那 5 条里 filter 一个名字，结果几乎永远是空 —— 表现就是「搜索完全没起作用」。
   *   服务端 /persons?keyword= 是对**全库**做 LIKE（displayName / familyName / email / phone）。
   *
   * ⚠️ 相似度必须留 null：搜索结果不是「比对出来的候选」，
   *    硬凑一个数字比不给更坏（FixFaceDialog 会把 null 渲染成「—」而不是百分比）。
   */
  async function searchPersons(keyword, { size = 20 } = {}) {
    const text = String(keyword || '').trim()
    if (!text) return []
    const data = await listPersons({
      page: 1,
      size,
      keyword: text,
      orderBy: 'displayName',
      desc: 0,
    })
    return (data?.items ?? []).map((one) => ({
      ...one,
      similarity: null,
      relation: one.relation || personDirectory.value[one.personCode]?.relation || '',
    }))
  }

  /** 给候选补上关系提示（后端 topCandidates 不带 relation） */
  function decorateCandidates(candidates) {
    return (candidates || []).map((candidate) => {
      const person = personDirectory.value[candidate.personCode]
      return {
        ...candidate,
        // 姓名以人物目录（/api/persons，直读 pb_person.displayName）为准：
        // 候选里的 displayName 是后端 scorer 顺手带上的，它对空姓名会用
        // personCode 兜底（'CS_BaoRui_Zhang' 这种），而前端把 personCode
        // 显示成人名是最糟的一种错 —— 用户只看到一串编码。
        // 目录是分页快照（只加载前 N 个），所以留两级兜底。
        displayName: person?.displayName || candidate.displayName || candidate.personCode,
        avatarFaceCode: candidate.avatarFaceCode || person?.avatarFaceCode || null,
        // ⚠️ 目录（/api/persons）里带的是服务端解析好的**实际展示那张**
        //    （coverFaceCode，DR-40）。不带上它的话，这些人只能靠队列侧的
        //    `avatarFaceCode`（= 用户手工指定的默认，绝大多数为空）⇒ 改判浮层
        //    的候选/搜索一列里只有少数几个有头像，其余是空圆。见 utils/avatar.js。
        coverFaceCode: candidate.coverFaceCode || person?.coverFaceCode || null,
        relation: person?.relation || '',
      }
    })
  }

  const currentCandidates = computed(() => decorateCandidates(current.value?.topCandidates))

  /**
   * 确认当前这张脸属于某人（Tab1 的主动作）。
   * 走 PUT /review/{faceCode}/assign —— 幂等，重复点不会写坏。
   * 响应里带回该人的 photoCount/faceCount（**照片数立即更新**，验收第 5 条）
   * 与两个角标，所以不需要再拉一次。
   *
   * ⚠️ 确认后**只做本地前进**，不再 `fetchPending({reset:true})`：
   *    这张脸已经在服务端离队，重取整队得到的结果和"本地摘掉它"等价，
   *    而重取要付一次完整取页（旧链路上还要连带串行补页）。
   */
  async function confirmCandidate(candidate) {
    const face = current.value
    if (!face || !candidate?.personCode) return null
    busyFaceCode.value = face.faceCode
    try {
      const data = await assignFace(face.faceCode, { personCode: candidate.personCode })
      applyCounts(data)
      syncPendingTotal(data)
      dropLocal([face.faceCode])
      await ensureBuffer()
      return data
    } finally {
      busyFaceCode.value = ''
    }
  }

  /**
   * 跳过：**本轮先放一放**（本轮不再出现，整轮走完后再集中处理）。
   * 只改本机状态，**零请求、不写库**。
   *
   * 实现：本轮跳过数 +1 -> 从本地缓冲摘掉（= 看到下一条，断点随之推进）-> 低水位补货。
   * 队列本身按 (quality DESC, recID ASC) 全序，断点之后的条目天然不会再被取到；
   * 整轮走完时队列里剩下的**恰好**是本轮跳过的那些。
   */
  async function skip() {
    const face = current.value
    if (face?.faceCode) {
      roundState.value = {
        ...roundState.value,
        skipped: roundState.value.skipped + 1,
      }
      writeRoundState(roundState.value)
      dropLocal([face.faceCode], { countAsDone: false })
    }
    await ensureBuffer()
    return null
  }

  /**
   * 开始下一轮：清空断点，从队首重走。
   *
   * 一轮结束时队列里剩下的**恰好**是本轮跳过的脸（确认/标陌生人都已离队），
   * 所以「清空断点 + 从队首取」= 只看这些跳过的，**不需要保存任何列表**。
   * 这也是为什么跳过可以无上限：轮次推进靠的是"队列自己变短"，不是靠记账。
   */
  async function startNextRound() {
    roundState.value = { round: roundState.value.round + 1, after: null, skipped: 0 }
    writeRoundState(roundState.value)
    pendingAfterRemaining.value = 0
    await fetchPending({ reset: true })
  }

  /**
   * 从头再看一遍（**不算**新一轮）。
   * 兜底场景：有新照片以更高 quality 入库，它们排在断点之前、本轮看不到 ——
   * 想先看这些新脸就从这儿重来。
   */
  async function startOver() {
    roundState.value = { ...roundState.value, after: null, skipped: 0 }
    writeRoundState(roundState.value)
    pendingAfterRemaining.value = 0
    await fetchPending({ reset: true })
  }

  /** 忽略此人脸 = 标记为陌生人（**永久排除**，入口处必须有二次确认） */
  function ignoreCurrent() {
    const face = current.value
    if (!face) return Promise.resolve(null)
    return fix('stranger', [face.faceCode])
  }

  /**
   * 改判（唯一纠错入口）。三种 action 共用。
   * ⚠️ stranger 永久排除该脸，调用方必须已做二次确认。
   * 成功后：两个角标与队列总数从响应里更新 + **本地前进**（不再整队重取）。
   *
   * `withCentroid: 0` —— 响应里那段「新旧两人的全部质心桶」是排障用的明细，
   * 界面从不读它，却要为每个人物查一次质心全表；逐条处理时必须关掉。
   */
  async function fix(action, faceCodes, personCode) {
    const codes = Array.isArray(faceCodes) ? faceCodes : [faceCodes].filter(Boolean)
    if (!codes.length) return null
    const data = await fixFace(
      { action, faceCodes: codes, personCode },
      { withCentroid: 0 },
    )
    applyCounts(data)
    syncPendingTotal(data)
    if (activeTab.value === 'disputed') await fetchDisputed({ reset: true })
    if (action === 'unknown') {
      // 退回待确认：这些脸**回到队列**了，本地缓冲里没有它们 ——
      // 不重取整队，下次补页（或用户重新进入页面）自然会带上。
      pendingExhausted.value = false
    } else {
      // assign / stranger：已离队 -> 本地摘掉，游标不动 = 自动前进到下一条
      dropLocal(codes)
    }
    await ensureBuffer()
    return data
  }

  /** 整张照片否决：这些脸退回待确认（= fix('unknown') 批量） */
  function fixWholePhoto(group) {
    const codes = (group?.faces || []).map((f) => f.faceCode).filter(Boolean)
    return fix('unknown', codes)
  }

  /**
   * **确认**「我不同意」里的一张脸：机器认的没错。
   * --------------------------------------------------
   * 走 PUT /review/{faceCode}/assign（= assigner.confirm）：
   *   isConfirmed 0 -> 1、link source=1、**立即重算质心**。
   * 效果有两层：① 这张脸离开「我不同意」（它不再"机器认的、还没人确认"）；
   *             ② 它成为该人质心的**训练样本** —— 确认得越多，自动匹配越准。
   *
   * ⚠️ 与「改判 / 拆分」的区别：那两者改的是**归属**（认成谁），
   *    确认只改**谁认过**（isConfirmed），归属一个人都不动。
   *    所以它不需要选人、不需要浮层 —— 一次点击就是正确语义。
   */
  async function confirmDisputedFace(face) {
    const code = String(face?.faceCode || '')
    const person = String(face?.personCode || '')
    if (!code || !person) return null
    busyPhotoCode.value = String(face?.photoCode || '')
    try {
      const data = await assignFace(code, { personCode: person })
      applyCounts(data)
      await refreshDisputedPage()
      return data
    } finally {
      busyPhotoCode.value = ''
    }
  }

  /**
   * 刷新「我不同意」列表但**留在当前页**（逐条处理的动作不能让列表跳回第一页）。
   *
   * ⚠️ 与 `fetchDisputed({ reset: true })`（fix/整张否决在用）的取舍：
   *    那些动作后面通常跟着"重看一遍队首"，而确认/整张确认是**一条一条往下清**，
   *    每点一次就跳回 page 1 等于让用户反复从头开始翻。
   * ⚠️ 本页被处理空时必须**退一页**，否则用户看到的是一页"暂无"而总数还有值
   *    （分页器与 items 对不上，最容易被当成数据丢了）。
   */
  async function refreshDisputedPage() {
    await fetchDisputed({ reset: false })
    if (!disputedGroups.value.length && disputedPage.value > 1) {
      disputedPage.value -= 1
      await fetchDisputed({ reset: false })
    }
  }

  /**
   * **整张确认**：这一张照片里机器认的脸全对。
   * --------------------------------------------------
   * ⚠️ 一张合影里可能认成**好几个人**（group.personCodes 往往不止一个），
   *    而 batch-assign 的契约是「一批脸归给**同一个人**」，所以先按
   *    personCode 分桶、每人一次事务。不这么分就只能逐张 assign
   *    = N 个事务 + N 次质心重算，与「一次点击解决一张照片」正好相反。
   */
  async function confirmDisputedGroup(group) {
    const faces = Array.isArray(group?.faces) ? group.faces : []
    const buckets = new Map()
    for (const face of faces) {
      const person = String(face?.personCode || '')
      const code = String(face?.faceCode || '')
      if (!person || !code) continue
      if (!buckets.has(person)) buckets.set(person, [])
      buckets.get(person).push(code)
    }
    if (!buckets.size) return null
    busyPhotoCode.value = String(group?.photoCode || '')
    try {
      let assigned = 0
      for (const [personCode, faceCodes] of buckets) {
        const data = await batchAssign({ faceCodes, personCode })
        applyCounts(data)
        assigned += Number(data?.assigned) || 0
      }
      await refreshDisputedPage()
      return { assigned }
    } finally {
      busyPhotoCode.value = ''
    }
  }

  /**
   * 批量确认：取当前这张脸所在簇的全部成员，一次 POST /review/batch-assign。
   * 验收第 6 条「50 张 ≤3 次点击」：点「批量确认」→ 点对话框里的「确认」= 2 次。
   */
  async function openCluster(cluster) {
    const code = String(cluster || current.value?.clusterCode || '')
    if (!code) return null
    clusterCode.value = code
    clusterLoading.value = true
    try {
      const data = await getClusterMembers(code, { size: 200 })
      clusterMembers.value = data?.members ?? []
      return clusterMembers.value
    } finally {
      clusterLoading.value = false
    }
  }

  async function batchConfirm(personCode) {
    const codes = clusterMembers.value.map((m) => m.faceCode).filter(Boolean)
    if (!codes.length || !personCode) return null
    const data = await batchAssign({ faceCodes: codes, personCode })
    applyCounts(data)
    syncPendingTotal(data)
    // 整簇离队：本地摘掉即可（不再整队重取）。簇里可能有尚未加载的脸，
    // 那些本来就不在本地缓冲里，摘不到也不影响。
    dropLocal(codes)
    clusterMembers.value = []
    clusterCode.value = ''
    await ensureBuffer()
    return data
  }

  /**
   * **拆分**：把一张脸真正换个人（POST /review/split）
   * --------------------------------------------------
   * 为什么不复用 fix()：
   *   fix('unknown')  = 丢回待确认队列，**不记「谁本来属于谁」**，日志 isRevertible=0；
   *   split           = 换一个主人，落 opType=SPLIT、isRevertible=1 的日志，
   *                    撤销能把双方归属**和质心**一起还原。
   * 「他其实是我表弟」这种修正只有后者表达得了，所以「拆分」必须是独立端点。
   *
   * personCode 三个取值：
   *   ''                -> 退回待确认队列（等价 fix('unknown')，但**可撤销**）
   *   库里有这个人       -> 归给他
   *   给了 displayName  -> 服务端自动建档再归给他（merger.split 的行为）
   */
  async function splitOne(faceCode, personCode, form) {
    const code = String(faceCode || '').trim()
    if (!code) throw new Error('拆分必须给 faceCode')
    const payload = { faceCode: code, personCode: String(personCode || '') || null }
    if (!payload.personCode) {
      // 只在「拆给一个还不存在的人」时才带 displayName / birthday；
      // 退回待确认时带它们没有意义（没建档），带上反而会让人以为建了档。
      const name = String(form?.displayName || '').trim()
      if (name) {
        payload.displayName = name
        payload.birthday = form?.birthday || undefined
      }
    }
    const data = await splitFace(payload)
    applyCounts(data)
    // 拆分会让两个档案的照片数/人脸数都变，目录缓存直接作废
    personDirectory.value = {}
    return data
  }

  /**
   * 新建人物并**立即把给定的脸归属给他**（设计稿 §4.8 第 ⑧ 条）。
   * 建完再走 fix('assign') —— 服务端会重算这个新人的质心。
   */
  async function createPersonAndAssign(form, faceCodes) {
    const payload = {
      displayName: String(form.displayName || '').trim(),
      familyName: form.familyName || undefined,
      relation: form.relation || undefined,
      familyGroupCode: form.familyGroupCode || undefined,
      birthday: form.birthday || undefined,
      email: form.email || undefined,
      phone: form.phone || undefined,
      categories: Array.isArray(form.categories) ? form.categories : [],
    }
    const created = await createContact(payload)
    const personCode =
      created?.personCode || created?.person?.personCode || created?.item?.personCode
    if (!personCode) throw new Error('新建人物成功但响应里没有 personCode')
    const result = await fix('assign', faceCodes, personCode)
    personDirectory.value = {}
    await ensurePersonDirectory()
    return { personCode, result }
  }

  function setTab(name) {
    activeTab.value = REVIEW_TABS.some((tab) => tab.name === name) ? name : 'pending'
  }

  function closeCluster() {
    clusterCode.value = ''
    clusterMembers.value = []
  }

  return {
    pendingCount,
    disputedCount,
    activeTab,
    pendingItems,
    pendingTotal,
    pendingPage,
    cursor,
    pendingLoading,
    pendingExhausted,
    busyFaceCode,
    roundNo,
    roundSkipped,
    disputedGroups,
    disputedTotal,
    disputedPhotoTotal,
    disputedPage,
    disputedLoading,
    busyPhotoCode,
    doneCount,
    photoCache,
    personDirectory,
    clusterMembers,
    clusterCode,
    clusterLoading,
    current,
    currentCandidates,
    remaining,
    badgeTotal,
    hasBadge,
    badgeOf,
    applyCounts,
    fetchBadge,
    fetchPending,
    fetchDisputed,
    ensurePhoto,
    ensurePersonDirectory,
    searchPersons,
    decorateCandidates,
    confirmCandidate,
    skip,
    startNextRound,
    startOver,
    ignoreCurrent,
    fix,
    fixWholePhoto,
    confirmDisputedFace,
    confirmDisputedGroup,
    splitOne,
    openCluster,
    closeCluster,
    batchConfirm,
    createPersonAndAssign,
    setTab,
  }
})

#! /usr/bin/env python3
#encoding: utf-8

#Filename: queue.py
#Description: photo-browser **两个队列**（待确认 / 「我不同意」）与四态计数（步骤 7）
#
# ⚠️⚠️ 本文件存在的全部理由：把两个队列的口径**钉死在一个地方**
# ------------------------------------------------------------------------
#   待确认队列   = `personCode IS NULL AND isStranger=0 AND delFlag='0'`
#   「我不同意」 = `personCode IS NOT NULL AND isConfirmed=0 AND isStranger=0
#                  AND delFlag='0'`，**按 photoCode 分组**
#   人工确认     = `isConfirmed=1`（两个队列都不进）
#   陌生人       = `isStranger=1`（**两个队列都不进，也不进聚类**，永久排除）
#
#   两者由 personCode / isConfirmed / isStranger 三字段推导（数据库设计.md §4.5 四态表），
#   **不新增 matchType、不新建队列表**（D-4 / Q-3b）。这三个字段就是状态机本身。
#
# 为什么「绝对不要」写成 `personCode IS NULL OR isConfirmed=0`
# ------------------------------------------------------
#   自动归属（score >= T_HIGH）**不会**把 isConfirmed 置 1 —— DR-16③ 定死的：
#   isConfirmed 只表示「经人工确认」。于是 `OR isConfirmed=0` 会把
#   **全部自动归属**扫进待确认队列：10 万张照片里 4~8 万条，
#   队列爆炸，用户看一眼就放弃，功能等于没有。
#   「自动归属」的正确去处是**「我不同意」列表**（纠错入口，DR-16②）。
#
# ⚠️ pendingCount 口径必须拆开（DR-11）
#   pb_scan_job.pendingCount = 「疑似移动/重命名待确认**张数**」（步骤 3 的
#   movedToPhotoCode，非空计数）。本文件算的是「待确认**人脸**条数」。
#   **两个不同的计数，不许共用一个字段**，否则侧栏角标会把
#   「移动 12 张」显示成「12 张脸待确认」。本文件一律直接 SQL count。
#
# 不新建表（硬约束）
#   「待确认」用 personCode 可空表达（D-4）；「我不同意」用
#   personCode + isConfirmed 组合表达（Q-3b）。两张表都不建。
#
# 硬约束
#   * **只读**：本模块一个字都不写。改判走 assigner.fix()，确认走 assigner.confirm()。
#   * 不碰 photoDir：头像 / 人脸裁剪图的**路径**由 faceCode 推导（DR-1），
#     本模块只把 faceCode 带出去，让 api 层去 urls。

import os
import sys
import threading
import time

_HERE_DIR = os.path.dirname(os.path.abspath(__file__))          # .../processor/review
_SRC_DIR = os.path.dirname(os.path.dirname(_HERE_DIR))          # .../src
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from common import globalDefinition as comGD                      # noqa: E402
from common import miscCommon as misc                             # noqa: E402
from config import basicSettings as basicSettings                 # noqa: E402
from database import queryCommon as query                         # noqa: E402
from database.auto_generated import sqliteCommon as sqliteCommon  # noqa: E402
from engine.match import bucket as bucket                        # noqa: E402
from engine.match import centroid as centroid                     # noqa: E402
from engine.match import matcher as matcher                       # noqa: E402

_VERSION = "20261108"

_LOG = misc.setLogNew("reviewQueue", "reviewqueue.log")

#: 待确认队列 = personCode 为空（IS NULL）。生成层只支持 nullFields，
#: `isStranger = 0` 在 Python 侧过滤 —— 与 movedToPhotoCode 同一个理由：
#: 不为一次筛选去改生成器 + 全库迁移。⚠️ 条件里**绝不能**加 isConfirmed。
PENDING_NULL_FIELDS: tuple = ("personCode",)

#: 四个 WHERE 条件串（**直接 SQL count** 的唯一出处）。
#: 写成常量而不是散落的字面量：这两个口径已经被写错过一次（DR-16），
#: 让它有且只有一个定义处，比在注释里写「别写错」可靠。
WHERE_PENDING: str = "personCode IS NULL AND isStranger = %s AND delFlag = %s"
WHERE_DISPUTED: str = ("personCode IS NOT NULL AND isConfirmed = %s"
                       " AND isStranger = %s AND delFlag = %s")
WHERE_CONFIRMED: str = "isConfirmed = %s AND isStranger = %s AND delFlag = %s"
WHERE_STRANGER: str = "isStranger = %s AND delFlag = %s"

#: 待确认队列**一次补页最多扫多少行**（排除集过滤之后仍不够 limit 时的兜底）。
#: 为什么需要它：前端会把「本会话跳过的脸」作为排除集发过来，若队列前段
#: 恰好全是被跳过的脸，不放上限就会一路扫到集合末尾（10 万张时是秒级）。
#: 4000 行的依据：一页 20 条，跳过集是"这一轮先放一放"（几十~几百条），
#: 4000 行足够跨过去；跨不过去就返回「本次扫不完」，让前端下次再试，
#: 而不是让一次点击卡住。
PENDING_SCAN_ROWS_MAX: int = 4000

#: 进程内缓存的有效期（秒）。**只是兜底**：正常路径由写接口显式
#: `invalidateCaches()` 失效（见 api/review.py / api/contacts.py），
#: TTL 只兜住「别处写了库但没通知到」的情况。
CACHE_TTL_SECONDS: float = 30.0


# ============================================================
# 零、进程内缓存（人物卡 / 质心索引）
# ============================================================
# 为什么这两样值得缓存
# -------------------
#   一次「忽略/改判」之后前端会重新取队列页（实测连取 11 页）。而每一页请求
#   都要重新做两件**与这一页无关**的事：
#     · `personCards()`：全库 2068 个人逐个算头像兜底（实测 87ms）；
#     · `centroid.loadAllCentroids()`：两遍全表扫描质心 + 解 2048B BLOB（37ms）。
#   它们的数据只在「有人被确认/改判/改名/停用」时才变，与翻到第几页无关，
#   所以按「进程内一份 + 写后失效」缓起来。
#
# ⚠️ 刻意**不缓存** countPending / countStates：
#   它们是「此刻库里有多少」的**事实**，而 api/photoAction.py、api/contacts.py、
#   api/browse.py 会拿写前后的两次计数做差值判断（"这张照片软删后待确认涨了 N 条"）。
#   缓存会让差值恒为 0，而那类错不会报错 —— 只会让统计悄悄失真。
_CACHE_LOCK = threading.RLock()
_CACHE: dict = {}


def invalidateCaches() -> None:
    """让「人物卡 / 质心索引」缓存立即作废（任何写人脸或人物的接口都要调）。

    ⚠️ 成对纪律：新增的写入端点（改判/确认/合并/拆分/撤销/建档/改名/停用/
       软删照片…）都要在**成功之后**调它，否则界面会继续用旧质心与旧姓名
       算出候选，表现为「改了但没生效」。
    """
    with _CACHE_LOCK:
        _CACHE.clear()
    _LOG.debug("invalidateCaches: 队列缓存已清空")


def _cacheKeyOf(key: str) -> str:
    """缓存键必须带上**库文件路径**。

    ⚠️ 这是被测试打出来的教训（也是 DR-10 的同一条）：`sqliteCommon.dbHandle(path)`
       可以**切库**，而本缓存是进程级的。只按 "cards" 存一份的话，
       切到另一个库（单测每个用例一个临时库、或运维用 --db 指别的库）后
       会把上一个库的人物卡/质心原样返回 —— 查询本身完全"成功"，
       只是答案是另一个库的。这类错只有对着具体用例才看得出来。
       按路径分键，切库即天然隔离；`invalidateCaches()` 仍然全清。
    """
    try:
        dbFile = str(sqliteCommon.dbFilePath() or "")
    except Exception:
        dbFile = ""
    return "%s|%s" % (dbFile.lower(), key)


def _cacheGet(key: str):
    """取缓存；过期/不存在返回 None。过期即删，避免内存里留着死数据。"""
    fullKey = _cacheKeyOf(key)
    with _CACHE_LOCK:
        entry = _CACHE.get(fullKey)
        if not entry:
            return None
        if (time.time() - float(entry["stamp"])) > CACHE_TTL_SECONDS:
            _CACHE.pop(fullKey, None)
            return None
        return entry["value"]


def _cacheSet(key: str, value):
    with _CACHE_LOCK:
        _CACHE[_cacheKeyOf(key)] = {"value": value, "stamp": time.time()}
    return value


def centroidIndex() -> tuple:
    """缓存的 **(matrix, index)**（质心全量装载结果）。

    ⚠️ 返回的 `matrix` 是**共享的 numpy 数组**，调用方只许读、不许原地改
       （matcher 里所有运算都是新建数组，安全）。要改就先 `.copy()`。
    """
    got = _cacheGet("centroids")
    if got is not None:
        return got
    matrix, index = centroid.loadAllCentroids()
    return _cacheSet("centroids", (matrix, index))


# ============================================================
# 一、计数（直接 SQL，不读 pb_scan_job.pendingCount）
# ============================================================

def countPending() -> int:
    """待确认人脸条数。**验收口径**：必须等于
    `SELECT COUNT(*) FROM pb_face WHERE personCode IS NULL AND isStranger=0
      AND delFlag='0'`。"""
    return sqliteCommon.countWhereGeneral("pb_face", WHERE_PENDING,
                                          (0, comGD.DEL_FLAG_NO))


def countDisputed() -> int:
    """「我不同意」条数 = `personCode IS NOT NULL AND isConfirmed=0
    AND isStranger=0 AND delFlag='0'` 的行数。"""
    return sqliteCommon.countWhereGeneral("pb_face", WHERE_DISPUTED,
                                          (0, 0, comGD.DEL_FLAG_NO))


#: `countExcludedPending` 一次 SQL 最多塞多少个 faceCode。
#: 500（服务端排除集上限）一次就能塞完，留点余量给"以后放宽上限"；
#: 再大就必须分批 —— SQLite 的绑定变量上限（老版本 999）不是无限的。
_EXCLUDE_COUNT_CHUNK: int = 400


def countExcludedPending(codes) -> int:
    """排除集里**此刻仍然待确认**的条数。

    为什么不能直接拿 `len(codes)` 充数
    ----------------------------------
      前端把「本会话跳过的脸」当排除集发过来，但那是**会变的**：
        · 跳过之后，同一张脸可能在别处被确认/标陌生人（多标签页、自动匹配）；
        · 跨会话持久化之后（R17b 二阶段），里面还会留着已经处理掉的历史项。
      拿列表长度当"还剩多少要处理"，进度数字就会虚高 —— 而进度数字是用户
      判断"还要点多久"的唯一依据。所以这里按**队列口径**再数一遍。

    代价：排除集 <=500 条、`faceCode` 是 UNIQUE 索引，逐条点是 O(500) 次索引查找，
    实测亚毫秒；比"全表扫一遍"便宜得多。
    """
    codes = [str(one) for one in (codes or []) if one]
    if not codes:
        return 0
    total = 0
    for start in range(0, len(codes), _EXCLUDE_COUNT_CHUNK):
        chunk = codes[start:start + _EXCLUDE_COUNT_CHUNK]
        marks = ",".join(["%s"] * len(chunk))
        sql = ("SELECT COUNT(*) AS n FROM pb_face WHERE " + WHERE_PENDING
               + " AND faceCode IN (" + marks + ")")
        total += int(query.selectValue(sql, (0, comGD.DEL_FLAG_NO, *chunk)) or 0)
    return total


def countStates() -> dict:
    """四态计数（互斥）。侧栏角标要**两个数**：待确认 / 我不同意。"""
    return {
        "pending": countPending(),
        "disputed": countDisputed(),
        "confirmed": sqliteCommon.countWhereGeneral(
            "pb_face", WHERE_CONFIRMED, (1, 0, comGD.DEL_FLAG_NO)),
        "stranger": sqliteCommon.countWhereGeneral(
            "pb_face", WHERE_STRANGER, (1, comGD.DEL_FLAG_NO)),
    }


def faceCountByState() -> dict:
    """四态计数，**从装载到的行走出来**（与 countStates 互为交叉验证）。

    为什么要两个口径：SQL count 与 Python 过滤如果给出不同的数，
    说明生成层的 nullFields 过滤或 isStranger 侧过滤里有东西不对 ——
    而这类错**不会报错**，只会让队列悄悄少一批人。
    步骤 7 的验收第 5 条就是拿这两个数对齐。
    """
    out = {"pending": 0, "disputed": 0, "confirmed": 0, "stranger": 0}
    for row in sqliteCommon.query_pb_face("pb_face", mode="light"):
        if int(row.get("isStranger") or 0):
            out["stranger"] += 1
        elif int(row.get("isConfirmed") or 0):
            out["confirmed"] += 1
        elif str(row.get("personCode") or ""):
            out["disputed"] += 1
        else:
            out["pending"] += 1
    return out


# ============================================================
# 二、人物卡片（候选人的头像 / 显示名）
# ============================================================

def personCards(needAvatarFallback: bool = True) -> dict:
    """{personCode: {displayName, avatarFaceCode}}（**进程内缓存，只读**）。

    avatarFaceCode 的**兜底**：pb_person.avatarFaceCode 可能为空
    （人刚导入、一张脸都还没确认）。空头像在待确认队列里等于「一排灰块」，
    用户根本没法判断，所以兜底取「该人**人工确认**样本里 detScore 最高的那张脸」。
    刻意**不用自动样本**兜底：自动样本正是「机器认的、可能认错了」的那些，
    拿它当头像等于把可疑结果摆在最显眼的位置（DR-16③ 防污染的同一条思路）。

    ⚠️ 兜底改成**一条 SQL 扫全部已确认样本**，不再逐人查
    --------------------------------------------------
      旧实现按人 `query_pb_face(personCode=...)`，注释里的假设是「缺头像的只是
      刚导入的个位数」。实测正式库 **2068 个人、几乎没人手工设过 avatarFaceCode**
      ⇒ 每取一页队列就发 2068 条查询（实测 87ms/页），而一页只有 20 张脸。
      现在换成一次扫「人工确认且非陌生人」的样本行（几百~几千行，走
      idx_pb_face_personCode），在 Python 里按人取 detScore 最大的一张。
      同分时的取舍与旧实现保持"先到先得"的确定行为：按 (detScore DESC, faceCode ASC)
      排序后取第一条 —— 否则同分的人在界面上**头像会自己换**。

    ⚠️ 返回的是**缓存对象本身**：调用方只许读，不许改（`_candidateDict` 等
       都只读）。要改就先 `dict(...)` 拷一份。
    """
    key = "cards" if needAvatarFallback else "cardsNoAvatar"
    cached = _cacheGet(key)
    if cached is not None:
        return cached

    out = {}
    for row in sqliteCommon.query_pb_person("pb_person", mode="light"):
        code = str(row.get("personCode") or "")
        if not code:
            continue
        out[code] = {"displayName": str(row.get("displayName") or ""),
                     "avatarFaceCode": str(row.get("avatarFaceCode") or "")}
    if not needAvatarFallback:
        return _cacheSet(key, out)

    lacking = [code for code, card in out.items() if not card["avatarFaceCode"]]
    best = _bestConfirmedFaceOf(lacking)
    for code in lacking:
        out[code]["avatarFaceCode"] = best.get(code) or ""
    return _cacheSet(key, out)


def _bestConfirmedFaceOf(personCodes) -> dict:
    """{personCode: faceCode} —— 这些人的「已确认样本里 detScore 最高」的那张脸。

    ⚠️ 必须**一次查完**（IN 列表 + 一条 SQL），逐人查在 2068 人的库上是
       2068 次往返 —— 这正是本次要消掉的那笔开销。
    ⚠️ `personCode IN (...)` 的占位符用**拼接个数**而不是 `%` 格式化：
       SQL 里还有别的 `%s`（delFlag 等），用 `%` 会把它们一起吃掉的坑在
       api/browse.py 的 personStatsOf 里已经踩过一次。
    ⚠️ 只认 `isConfirmed=1`：自动样本是「机器认的、可能认错的」，
       拿它当头像等于把可疑结果摆到最显眼的位置（DR-16③）。
    """
    codes = sorted({str(code) for code in (personCodes or ()) if str(code)})
    if not codes:
        return {}
    marks = ", ".join(["%s"] * len(codes))
    rows = query.selectList(
        "SELECT personCode AS personCode, faceCode AS faceCode, detScore AS detScore"
        " FROM pb_face"
        " WHERE personCode IN (" + marks + ")"
        " AND isConfirmed = 1 AND isStranger = 0 AND delFlag = '0'",
        tuple(codes))
    picked = {}
    for row in rows:
        code = str(row.get("personCode") or "")
        faceCode = str(row.get("faceCode") or "")
        if not code or not faceCode:
            continue
        try:
            score = float(row.get("detScore") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        current = picked.get(code)
        # 同分按 faceCode 升序取第一条：结果必须**确定**，否则同一批脸每次
        # 取一页都可能换一张头像（用户会当成"数据在乱跳"）。
        if current is None or score > current[0] or (
                score == current[0] and faceCode < current[1]):
            picked[code] = (score, faceCode)
    return {code: faceCode for code, (_score, faceCode) in picked.items()}


def _candidateDict(one: matcher.Candidate, cards: dict) -> dict:
    """matcher.Candidate -> 前端要的候选结构（含头像 faceCode）。

    姓名的**权威来源是 card**（personCards() 直读 pb_person.displayName），
    不是 one.displayName：matcher 那份是 CentroidIndex.displayNames 的引用，
    而它在 loadAllCentroids 时对空姓名用 personCode 兜过底
    （centroid._personDisplayNames 的 `or code`，那份要参与同分排序，
    不可能是空串）。于是只要**进程没重启**、质心索引还拿着旧值，
    `one.displayName` 就是一个非空的 'CS_BaoRui_Zhang' —— 真名反而被它盖掉，
    界面上就是一串代号。所以顺序必须是 card 优先。
    """
    card = cards.get(one.personCode) or {}
    return {"personCode": one.personCode,
            "displayName": card.get("displayName") or one.displayName or one.personCode,
            "avatarFaceCode": card.get("avatarFaceCode") or "",
            "similarity": round(float(one.score), 4),
            "bucketKey": one.bucketKey or None}


# ============================================================
# 三、待确认队列
# ============================================================

def iterPendingRows(pageRows: int = None, offset: int = 0,
                    orderBy: str = None, descFlag: bool = False,
                    photoCode: str = "", excludeCodes=None,
                    scanRowsMax: int = None, stats: dict = None,
                    after: tuple = None):
    """**逐页吐出**待确认队列的原始行（mode=full：要带 embedding 给 matcher 用）。

    orderBy 缺省 recID —— 但那只是"稳定"，不是"有��先级"（见 pendingQueue 的说明）。

    为什么是生成器而不是一次性 list
    ------------------------------
      10 万张未归属的脸 × 2048 字节 embedding = 200MB（DR-12 的同一个坑）。
      队列要"全量排序后取前 N"时，唯一能同时满足「排序正确」与「内存有界」
      的做法就是：分页读 -> 逐页打分 -> 只留 top-K，其余立刻扔掉。

    photoCode
    ---------
      非空 = 只看**这一张照片**的待确认脸（「识别这张照片人脸」用）。
      为什么不放在调用方自己筛：待确认口径只有本模块一处
      （PENDING_NULL_FIELDS + isStranger），api 层再写一遍 WHERE 必然漂移。
      走生成层的等值过滤 —— 与全量队列是同一条 SQL 的两个参数。

    excludeCodes / scanRowsMax / stats（补页用，全部可选）
    ----------------------------------------------------
      excludeCodes : 要**跳过**的 faceCode 集合（前端本会话"跳过"的那些脸）。
                     过滤发生在 yield 环节、**不占 limit/offset** ——
                     否则被排除的条目会吃掉 offset，翻页就会漏条（与
                     disputedPhotoCodes 头顶那个「多页返回同一批数据」同类）。
      scanRowsMax  : 本次最多扫多少行（含被排除的），缺省 PENDING_SCAN_ROWS_MAX。
                     防"队列前段全是被跳过的脸"时一路扫到集合末尾。
      stats        : 可选 dict，就地回填 {"scanned", "exhausted", "scanCapped"}，
                     让调用方知道「结果流到底了」还是「扫到上限先停」。
                     ⚠️ 用传入的 dict 而不是返回值：本函数是生成器，
                        返回值拿不到（生成器里 return X 只会变成 StopIteration.value）。

    ⚠️ 取行是**两段式**（R17b）：先按顺序取一批 recID（瘦查询、走覆盖索引），
       再按 recID 回表取整行。理由见 `_pendingRecIds`。
       顺便把过滤条件换成 **WHERE_PENDING**（与 countPending 逐字同一句）——
       口径只有一处定义，不再"SQL 过滤 personCode + Python 过滤 isStranger"
       两套规则拼起来的。
    """
    step = int(pageRows or basicSettings.QUEUE_PAGE_ROWS)
    at = int(offset or 0)
    excluded = excludeCodes if isinstance(excludeCodes, (set, frozenset)) else set(
        str(code) for code in (excludeCodes or ()) if str(code))
    maxScan = int(scanRowsMax if scanRowsMax is not None else PENDING_SCAN_ROWS_MAX)
    scanned = 0
    while True:
        batch = _pendingRecIds(pageRows=step, offset=(0 if after is not None else at),
                               orderBy=orderBy, descFlag=descFlag,
                               photoCode=photoCode, after=after)
        if not batch:
            if stats is not None:
                stats["exhausted"] = True
            return
        recIds = [one[0] for one in batch]
        if after is not None:
            # 游标模式：本批扫完后从"这批的最后一条"往后接着扫（不是靠 offset）
            after = batch[-1]
            if stats is not None:
                stats["after"] = after
        scanned += len(recIds)
        if stats is not None:
            stats["scanned"] = scanned
        for chunk in _chunks(recIds, _ROW_FETCH_CHUNK):
            for row in _rowsByRecIds(chunk):
                if excluded and str(row.get("faceCode") or "") in excluded:
                    continue
                yield row
                if maxScan > 0 and scanned >= maxScan:
                    break
            if maxScan > 0 and scanned >= maxScan:
                break
        if maxScan > 0 and scanned >= maxScan:
            if stats is not None:
                stats["scanCapped"] = True
            return
        if len(recIds) < step:
            if stats is not None:
                stats["exhausted"] = True
            return
        at += len(recIds)


#: 回表取整行时每批多少条（一条整行含 2KB 向量）。取 64 而不是 2000：
#: 上层通常只需要 20 条，按批取才不会为了 20 行把 4MB 向量全搬进内存。
_ROW_FETCH_CHUNK: int = 64


def _chunks(items: list, size: int):
    for start in range(0, len(items), max(1, int(size))):
        yield items[start:start + size]


def _afterFilter(field: str, after) -> tuple:
    """(SQL 片段, 绑定值)：只要**严格排在 after 之后**的行。

    ⚠️ 必须 NULL 安全：`quality` 可空，而 SQLite 里 NULL 比任何数值都小，
       DESC 排序时排在**最后**。只写 `quality < %s` 会把这批行整段漏掉
       （不报错，表现为"队列莫名少了几条"）。
    ⚠️ 这是「断点 / 续取」的**唯一出处**：取一页（_pendingRecIds）与算剩余
       （countPendingAfter）必须用同一句话，否则进度条会与队列错位 ——
       而那种错不报错，只会让「剩余 N 条」永远差几条。
    """
    cursorValue, cursorRecId = after[0], int(after[1])
    frag = (" AND ((" + field + " IS NOT NULL AND " + field + " < %s)"
            " OR (" + field + " IS NULL AND %s IS NOT NULL)"
            " OR (" + field + " = %s AND recID > %s)"
            " OR (" + field + " IS NULL AND %s IS NULL AND recID > %s))")
    return frag, [cursorValue, cursorValue, cursorValue, cursorRecId,
                  cursorValue, cursorRecId]


def countPendingAfter(after) -> int:
    """待确认集合里**严格排在游标之后**的条数 = 前端进度条上的「剩余」。

    为什么剩余要按游标数，而不是「总数 - 跳过数」
    --------------------------------------------
      跳过改成「本轮先放一放」后，跳过的脸**仍在队列里**，只是排在断点之前。
      「总数 - 跳过数」要求前端把整份跳过集报上来，而那份集合曾经因为塞在
      GET query 里被 URL 长度卡在 300 条（超了就 FIFO 丢弃 → 又看到重复的脸，
      正是本次要修的病）。按游标数只要一个 (quality, recID)：与跳过多少条无关，
      也不会被截断。

    口径与 pendingWindow 完全相同（同一句 WHERE_PENDING + 同一段游标条件），
    走 idx_pb_face_isStranger_delFlag_quality 的范围扫描，2 万行毫秒级。
    """
    if not after:
        return countPending()
    field = str(basicSettings.QUEUE_ORDER_BY)
    if field not in sqliteCommon.ORDER_FIELDS.get("pb_face", ()):
        return countPending()
    frag, extra = _afterFilter(field, after)
    sql = "SELECT COUNT(*) AS rowNum FROM pb_face WHERE " + WHERE_PENDING + frag
    return int(query.selectValue(sql, tuple([0, comGD.DEL_FLAG_NO] + list(extra))) or 0)


def _pendingRecIds(pageRows: int, offset: int = 0, orderBy: str = None,
                   descFlag: bool = False, photoCode: str = "",
                   after: tuple = None) -> list:
    """待确认队列按**排序键**取一批 ``(recID, 排序键值)``（瘦查询）。

    为什么先取 recID、再单独回表（R17b）
    -----------------------------------
      旧的取页是 `query_pb_face(mode="full", orderBy="quality", limit=2000)` ——
      一次把 2000 行整行（含 2KB embedding，约 4MB）读进内存，再从中取前 20 条。
      现在排序与过滤都只碰「覆盖索引里的列」（见 sqliteCodeGenerator 里
      idx_pb_face_isStranger_delFlag_quality 的说明），最后只对真正要用的
      那 20 行回表（分批取，见 _ROW_FETCH_CHUNK）。

      ⚠️ 实测的功劳要记清楚：**大部分提速来自那条覆盖索引**（取一页 72ms ->
      0.1ms 级），两段式本身解决的是"为 20 行搬 4MB 向量"的内存/解析浪费
      （每页少读 1980 行整行）。所以这两件事要一起存在，别只留一半：
      只加索引不两段式 = 快但每页仍搬 4MB；只两段式不加索引 = 每页仍要
      回表 2.2 万次判 isStranger/delFlag。

    ⚠️ `orderBy` 只接受生成层 ORDER BY 白名单里的列：它是拼进 SQL 的标识符，
       不能来自外部输入。传了白名单外的值一律回落 recID（与生成层同一策略）。
    ⚠️ 缺省排序键是 `basicSettings.QUEUE_ORDER_BY`（= quality），**不是** recID：
       分页键的选择在 pendingQueue 的文档里写死了（similarity 是算出来的、
       不能当分页键），这里必须与它一致，否则「缺省窗口」的语义会悄悄换掉。

    after（游标续取，R17b 修「跳过一会儿就循环」）
    --------------------------------------------
      `after=(排序键值, recID)` = "只要严格排在这条之后的行"。
      为什么必须有它：前端补页原先靠"把我手上已有的脸都发给服务端排除"，
      而排除集有 500 条上限 —— 跳过超过几百条之后，缓冲被挤出排除集，
      服务端把同一批 20 张又返回一遍，用户就**一直在那 20 张里循环**（实测复现）。
      换成游标后，请求里只需要一个 (quality, recID) 二元组：
      不重不漏，也不受"跳过多少条"影响。
    """
    field = str(orderBy or basicSettings.QUEUE_ORDER_BY)
    if field not in sqliteCommon.ORDER_FIELDS.get("pb_face", ()):
        field = "recID"
    if after is not None and (not descFlag or field != str(basicSettings.QUEUE_ORDER_BY)):
        raise ValueError("游标续取只支持按 %s 降序（收到 orderBy=%r descFlag=%r）"
                         % (basicSettings.QUEUE_ORDER_BY, orderBy, descFlag))
    where = WHERE_PENDING
    values = [0, comGD.DEL_FLAG_NO]
    if photoCode:
        where += " AND photoCode = %s"
        values.append(str(photoCode))
    if after is not None:
        frag, extra = _afterFilter(field, after)
        where += frag
        values += extra
    # ⚠️ 并列值必须有**写死的**兜底顺序（recID ASC）。
    #    不写的话，兜底顺序就成了"优化器/扫描方向说了算"：
    #    同一批 quality 相同的脸，走覆盖索引反向扫描是 recID DESC，
    #    换成别的计划又变成 recID ASC —— 表现是「同一页两块内容顺序自己换」。
    #    实测代价可忽略（只是 ORDER BY 最后一项走临时排序，0.1ms 量级），
    #    换来的是「分页键 + 兜底键」构成**全序**，翻页永不重不漏。
    order = field + (" DESC" if descFlag else "")
    if field != "recID":
        order += ", recID ASC"
    sql = ("SELECT recID AS recID, " + field + " AS " + field + " FROM pb_face WHERE " + where
           + " ORDER BY " + order + " LIMIT %s OFFSET %s")
    values += [int(pageRows), int(offset or 0)]
    out = []
    for row in query.selectList(sql, tuple(values)):
        try:
            out.append((int(row.get("recID")), row.get(field)))
        except (TypeError, ValueError):
            continue
    return out


def _rowsByRecIds(recIds) -> list:
    """按 recID 批量取**整行**，并保持传入顺序（顺序是队列语义的一部分）。

    ⚠️ 必须显式排序列名而不是 `SELECT *`：生成层的列清单是唯一真相
       （`TABLE_COLUMNS`），`*` 一旦和迁移后的物理列序不一致，
       拿到的字典键虽然还对，但白名单校验会被绕过 —— 这类洞不报错。
    """
    ids = [int(one) for one in (recIds or ())]
    if not ids:
        return []
    columns = ", ".join(column["name"] for column in sqliteCommon.TABLE_COLUMNS["pb_face"])
    marks = ", ".join(["%s"] * len(ids))
    rows = query.selectList("SELECT " + columns + " FROM pb_face WHERE recID IN ("
                            + marks + ")", tuple(ids))
    pos = dict((recID, index) for index, recID in enumerate(ids))
    rows.sort(key=lambda row: pos.get(int(row.get("recID") or 0), 0))
    return rows


def loadPendingRows(limit: int = 0, offset: int = 0, pageRows: int = None,
                    orderBy: str = None, descFlag: bool = False,
                    photoCode: str = "") -> list:
    """待确认队列的**原始行**（一个窗口）。

    过滤口径 = `personCode IS NULL`（生成层）+ `isStranger=0`（Python 侧）
    + `delFlag='0'`（生成层缺省）。

    photoCode 非空 = 只取这一张照片的待确认脸（见 iterPendingRows）。
    """
    out = []
    cap = int(limit or 0)
    for row in iterPendingRows(pageRows=pageRows, offset=offset,
                               orderBy=orderBy, descFlag=descFlag,
                               photoCode=photoCode):
        out.append(row)
        if cap and len(out) >= cap:
            break
    return out


def _entryOf(row: dict, result, cards: dict) -> dict:
    best = result.score if result is not None else None
    return {
        "faceCode": str(row.get("faceCode") or ""),
        "photoCode": str(row.get("photoCode") or ""),
        # recID 一起带出去：前端要把「断点」持久化成本机的 (quality, recID)，
        # 刷新后从这个位置续看（见 store/review.js 的 round 状态）。
        # 少这个字段，前端就只能拿"这一页的最后一条"当断点，
        # 刷新时会把手里还没处理的那几条**整段跳过去**。
        "recID": int(row.get("recID") or 0),
        "shotBucket": str(row.get("shotBucket") or "") or None,
        "detScore": (round(float(row["detScore"]), 4)
                     if row.get("detScore") is not None else None),
        "quality": (round(float(row["quality"]), 4)
                    if row.get("quality") is not None else None),
        "clusterCode": str(row.get("clusterCode") or "") or None,
        "similarity": (None if best is None else round(float(best), 4)),
        "decision": result.decision if result is not None else "",
        "reason": result.reason if result is not None else "",
        "topCandidates": [_candidateDict(c, cards)
                          for c in (result.topCandidates if result is not None else [])],
    }


def _queueOrder(item) -> tuple:
    """待确认队列的排序键：(-分数, 有簇优先, clusterCode, faceCode)

    ⚠️ 全序、无并列残留：clusterCode 相同的两条会再按 faceCode 分开，
    所以「两次查询顺序完全一致」—— 队列顺序抖动会被用户当成结果不可信。
    """
    return (-(item["similarity"] if item["similarity"] is not None else -1.0),
            0 if item["clusterCode"] else 1,
            item["clusterCode"] or "",
            item["faceCode"])


def pendingQueue(limit: int = 0, offset: int = 0, topN: int = None,
                 preset: str = None, matrix=None, index=None,
                 withCandidates: bool = True, sortFirst: bool = False,
                 orderBy: str = None, descFlag: bool = True) -> list:
    """待确认队列条目（每条带 Top-N 候选人物）。

    条目字段
    --------
      faceCode / photoCode : 定位这张脸
      shotBucket / detScore: 拍摄年代桶 / 检测置信度（UI 可据此提示"侧脸"）
      quality              : 综合质量分（**分页用的排序键**，见下）
      clusterCode          : 步骤 7 的簇编码（同一簇可批量处理）
      similarity           : 机器给出的最高分（**可空** = 没有可比质心）
      decision / reason    : 步骤 6 的三段式判定与原因码
      topCandidates        : [{personCode, displayName, avatarFaceCode,
                              similarity, bucketKey}, ...]

    ⚠️⚠️ 分页键必须是「**已落库**的列」，这是本函数最要紧的一条设计约束
    -----------------------------------------------------------
      生成层的 ORDER BY 只认白名单：pb_face 只有
      **recID / shotBucket / quality / faceCode** 四个可用。
      而队列「最该先确认」的主信号 similarity 是**算出来的**
      （步骤 6 明确：review 结果不落库，否则队列会以为已处理），
      没有任何可交给 SQL 的排序键。
      ⇒ 结论：**分页用 quality DESC（可排序、已落库、且永不变化），
        窗口内再按语义序排**。这不是折中的妥协，而是这份数据下
        唯一能拿到「全局正确分页」的办法。
      为什么 quality 够用：它衡量的是「这张脸本身清不清楚」
      （实测正式库 0.206~0.911、均值 0.590，全部非空）。
      脸清楚 -> 用户点开能认；脸糊 -> ��认了也是白认。
      而 similarity 会在质心长起来之后**持续变化**，拿它当分页键
      会出现「翻页时条目在眼前挪位」—— 那是分页最忌讳的事。
      ⇒ 关键论点：**队列是工单列表，处理完的条目会离队**。
        只要分页键稳定，page 1 永远是"当前最好的 20 张"，
        不需要每次重扫全量。

    窗口内的语义序（决定「这一页里先看哪一条」）
    ---------------------------------------------
      分数高 → 低；同分时**有簇的排前面**，再按 clusterCode、faceCode。
      ⚠️ 分数为空的排在最后：那是「库里根本没有可比的质心」（冷启动）。
      ⚠️ 「同分时簇优先」是实用需求：步骤 11 的效率来自
        「同一 clusterCode 批量改判」，而**冷启动时全员分数都是 None**
        （凑不够确认样本就没有质心），只按 faceCode 排会把簇成员打散。

    sortFirst —— 什么时候才需要全量排序
    -----------------------------------
      False（缺省）：一个 quality-DESC 窗口，O(1) 一页。**给 API 用。**
      True：分页扫全量、逐页打分，只保留 top-(offset+limit)。
        排序全局正确，内存仍有界，代价是每次调用走一遍全量未归属集合
        （正式库 73 张 <0.01s；10 万张约 40s）。
        **给 CLI 与「给我最该先确认的 N 张」这类一次性汇总用。**
    """
    if not sortFirst:
        # 走 pendingWindow（同一套扫描/排序实现）：它的第一个返回值就是这里要的列表。
        return pendingWindow(limit=limit, offset=offset, topN=topN, preset=preset,
                             matrix=matrix, index=index,
                             withCandidates=withCandidates,
                             orderBy=orderBy, descFlag=descFlag)["items"]

    cap = int(limit or 0)
    start = int(offset or 0)
    keep = (start + cap) if cap else 0
    pool = []
    batch = []
    for row in iterPendingRows():
        batch.append(row)
        if len(batch) < basicSettings.QUEUE_PAGE_ROWS:
            continue
        pool = _keepTop(pool, _scoreRows(batch, topN, preset, matrix, index,
                                         withCandidates), keep)
        batch = []
    if batch:
        pool = _keepTop(pool, _scoreRows(batch, topN, preset, matrix, index,
                                        withCandidates), keep)
    if not cap:
        pool.sort(key=_queueOrder)
        return pool
    return pool[start:start + cap]


def pendingWindow(limit: int = 0, offset: int = 0, topN: int = None,
                  preset: str = None, matrix=None, index=None,
                  withCandidates: bool = True, orderBy: str = None,
                  descFlag: bool = True, excludeCodes=None,
                  scanRowsMax: int = None, after: tuple = None) -> dict:
    """取一个待确认窗口，并**告诉调用方扫到哪了**：

    {"items": [...], "exhausted": bool, "scanCapped": bool,
     "scanned": int, "excludeCount": int, "after": (排序键值, recID) | None}

    `after` 是**续取游标**：把下一批请求的 `after` 原样传回来即可接着往下取，
    不重不漏（见 _pendingRecIds 里那段"跳过一会儿就循环"的说明）。
    前端只认这个游标，不要再靠"排除手里已有的脸"来续页 —— 那条路有 500 条上限。

    为什么需要这个返回值（而不是继续用 total 比较）
    ----------------------------------------------
      前端原先靠 `items.length < total` 判断「服务器还有没有下一页」。
      一旦引入 excludeCodes（本会话跳过的脸不进结果），这条判据就**失真**
      （被排除的条目永远补不上），于是要么提前停止翻页、要么空翻。
      所以由服务端在扫描时如实回报：exhausted = 结果流真的到底了；
      scanCapped = 撞到 PENDING_SCAN_ROWS_MAX 先停下（下次可以再试）。

    offset 的语义
    -------------
      作用在**排除之后**的结果流上（"第 n 条之后的窗口"）。
      前端正常只用 page=1；保留 offset 是为了 CLI 与测试能取任意窗口。
    """
    exclude = set(str(code) for code in (excludeCodes or ()) if str(code))
    cap = int(limit or 0)
    start = int(offset or 0)
    need = (start + cap) if cap else 0
    stats = {"scanned": 0, "exhausted": False, "scanCapped": False}
    rows = []
    for row in iterPendingRows(orderBy=orderBy or basicSettings.QUEUE_ORDER_BY,
                               descFlag=descFlag, excludeCodes=exclude,
                               scanRowsMax=scanRowsMax, stats=stats,
                               after=after):
        rows.append(row)
        if need and len(rows) >= need:
            break
    window = (rows[start:start + cap] if cap else rows[start:])
    items = _scoreRows(window, topN, preset, matrix, index, withCandidates)
    items.sort(key=_queueOrder)
    # 续取游标 = **真正交给前端的最后一条**的排序键。
    # ⚠️ 不能拿 stats["after"]（那是"本批扫到的最后一条 recID"）：一批扫 2000 行、
    #    只交出去 20 行时，用它会把中间的 1980 行整段跳过（丢条）。
    # ⚠️ 但 rows 为空时（这一批全被排除、撞到扫描上限）只能退回 stats["after"]，
    #    否则前端拿着同一个游标反复问同一段，又变成死循环。
    nextAfter = None
    if rows:
        tail = rows[-1]
        nextAfter = (tail.get("quality"), int(tail.get("recID") or 0))
    elif stats.get("after"):
        nextAfter = stats["after"]
    return {"items": items,
            "exhausted": bool(stats.get("exhausted")),
            "scanCapped": bool(stats.get("scanCapped")),
            "scanned": int(stats.get("scanned") or 0),
            "excludeCount": len(exclude),
            "after": nextAfter}


def _scoreRows(rows, topN, preset, matrix, index, withCandidates) -> list:
    """一批行 -> 队列条目（含Top-N 候选）。质心只加载一次（走进程内缓存）。"""
    if not rows:
        return []
    cards = personCards() if withCandidates else {}
    if not withCandidates:
        return [_entryOf(row, None, cards) for row in rows]
    if index is None:
        matrix, index = centroidIndex()
    results = matcher.matchMany(rows, matrix=matrix, index=index,
                                preset=preset, topN=topN)
    return [_entryOf(row, one, cards) for row, one in zip(rows, results)]


def _keepTop(pool: list, incoming: list, keep: int) -> list:
    """把 incoming 并进 pool，只保留排序键最小的 keep 条（keep=0 = 全留）。"""
    pool.extend(incoming)
    pool.sort(key=_queueOrder)
    if keep and len(pool) > keep:
        del pool[keep:]
    return pool


# ============================================================
# 四、「我不同意」列表
# ============================================================

def _lastAutoSimilarity(faceCode: str, personCode: str):
    """这张脸**当时**被认成这个人的余弦分数（取自 pb_review_log）。

    为什么 similarity 不在 pb_face 上
    ------------------------------
      同一个分数有两处消费者：pb_photo_person.confidence（关联行）与
      pb_review_log.similarity（操作留痕）。pb_face 上**故意没有**这一列：
      它是「某一次归属动作」的属性，不是「这张脸」的固有属性
      （同一张脸被改判三次就有三个分数，存哪一列都是错的）。
      所以这里回查日志 —— 顺便这正是日志表存在的意义（§4.9）。
    ⚠️ 人工确认**不写 similarity**（assigner.confirm 明确不编造分数），
       于是人工改判过的行这里返回 None，前端显示「人工改判」而不是「0.00」。
    """
    rows = sqliteCommon.query_pb_review_log(
        "pb_review_log", faceCode=str(faceCode), toPersonCode=str(personCode),
        orderBy="opYMDHMS", descFlag=True, limitNum=1)
    if not rows:
        return None
    value = rows[0].get("similarity")
    if value is None:
        return None
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


#: 「我不同意」列表真正用到的列。**刻意只取这 6 列**（不带 BLOB 向量）：
#: 生成层的 mode="light" 只是剔掉 BLOB，仍会带回十几个文本列，
#: 而本列表一次要装下 size 张照片的**全部**分组脸，少取一列就少一次拷贝。
_DISPUTED_COLUMNS: str = ("faceCode, photoCode, personCode, detScore, "
                          "shotBucket, clusterCode")


def _disputedWhere(photoCode: str = "") -> tuple:
    """(where 串, 绑定值)。口径**逐字**取自 WHERE_DISPUTED，可再限定一张照片。

    为什么 photoCode 收进 SQL（而不是在 api 层对结果再过滤）
    ------------------------------------------------------
      「只看某张照片」若在**取完一页之后**再过滤，被筛掉的行已经占掉了
      offset —— 分页器与数据又各按各的口径数，与本次修掉的
      「多页返回同一批数据」是同一类错。所以筛选必须进 SQL。
    """
    where = WHERE_DISPUTED
    values = [0, 0, comGD.DEL_FLAG_NO]
    if photoCode:
        where += " AND photoCode = %s"
        values.append(str(photoCode))
    return where, tuple(values)


def disputedFaces(limit: int = 0, offset: int = 0, photoCode: str = "") -> list:
    """「我不同意」的**人脸行**（不分组），offset 直接作用在人脸行上。

    ⚠️ 口径必须写进 SQL。旧实现是「按 recID 取一批原始行 -> Python 里过滤 ->
       不够就往后再扫」，offset 落在**未过滤行**上，等于没有分页 ——
       详见 disputedPhotoCodes 头顶那条 bug 记录。
    """
    where, values = _disputedWhere(photoCode)
    sql = ("SELECT " + _DISPUTED_COLUMNS + " FROM pb_face WHERE " + where
           + " ORDER BY recID")
    if int(limit or 0) > 0:
        sql += " LIMIT %s OFFSET %s"
        values += (int(limit), int(offset or 0))
    return query.selectList(sql, values)


def disputedPhotoCodes(limit: int = 0, offset: int = 0, photoCode: str = "") -> list:
    """「我不同意」涉及的**照片码**——即「按 photoCode 分组」时的分页轴。

    ⚠️⚠️ 分页轴必须是「照片」，不能是「人脸行」
    -------------------------------------------------
      这是一次线上 bug 的修复（用户报「第 1 页翻到第 2 页内容没变，
      跳到第 501 页又明显不一样」）。旧实现把 offset 当成 **pb_face 原始行**
      的偏移，Python 侧再「往后扫直到凑满 limit 张脸」——
      于是 page 只决定「从哪开始找」，不决定「返回哪 20 条」：
      一批 disputed 脸若集中在靠后的位置，多个页码会返回**完全相同**的数据。
      而前端分页器的总数恰好是 COUNT(DISTINCT photoCode)（= 照片组数），
      分页轴与总数口径不同，才会出现「翻几十页一动不动、某一页突然全变」。
      实测：10006 张照片 / 13762 张脸 的库上，旧实现第 1~76 页返回同一批数据。

      现在：先按 photoCode 分组分页（**一页 = 一组照片**），再取这些照片的脸。
      页号与分页器（photoGroupTotal）从此是同一个维度，不再有重复页。

    排序 = 该照片**最早那张脸**的 recID（MIN(recID)）：与 disputedFaces 的
    recID 序一致，对同一份数据稳定（只按 photoCode 字典序排会让「新照片」
    看不出先后，用户每次翻页看到的顺序也会莫名其妙）。
    """
    where, values = _disputedWhere(photoCode)
    sql = ("SELECT photoCode FROM pb_face WHERE " + where
           + " GROUP BY photoCode ORDER BY MIN(recID)")
    if int(limit or 0) > 0:
        sql += " LIMIT %s OFFSET %s"
        values += (int(limit), int(offset or 0))
    rows = query.selectList(sql, values)
    return [str(row.get("photoCode") or "") for row in rows
            if row.get("photoCode")]


def disputedFacesOfPhotos(photoCodes) -> list:
    """这批照片的**全部** disputed 人脸行（分组渲染用；此时页粒度已是照片）。

    为什么一次取整批（而不是逐张照片查一遍）：一页 20 张照片就是 20 次
    查询往返；IN(...) 一次走 idx_pb_face_personCode_isConfirmed 拿到同样结果。
    """
    codes = [str(code or "") for code in (photoCodes or ())]
    codes = [code for code in codes if code]
    if not codes:
        return []
    marks = ", ".join(["%s"] * len(codes))
    where, values = _disputedWhere()
    sql = ("SELECT " + _DISPUTED_COLUMNS + " FROM pb_face WHERE " + where
           + " AND photoCode IN (" + marks + ") ORDER BY recID")
    return query.selectList(sql, values + tuple(codes))


def disputedList(limit: int = 0, offset: int = 0, groupByPhoto: bool = True,
                 withSimilarity: bool = True, photoCode: str = "") -> list:
    """「我不同意」列表 = 自动归属但未经人工确认的脸，**按 photoCode 分组**。

    用途（DR-16②）：用户浏览时发现「这张照片里那张脸认错了」，
    在这里一键改判；同一簇（clusterCode）还能批量改判（步骤 11 的
    POST /api/review/batch-fix）。所以每条脸都带 clusterCode。

    ⚠️ limit/offset 作用在**照片组**上（groupByPhoto=1）—— 见
       disputedPhotoCodes 头顶的分页轴说明；只有 groupByPhoto=0 时才作用在
       人脸行上。两者都不能再用「原始行偏移 + 向后扫」那套写法。
       组数（画分页器要的那个数）是 `COUNT(DISTINCT photoCode)`，
       不是 countDisputed()（那是**脸**数）。
    """
    if groupByPhoto:
        rows = disputedFacesOfPhotos(
            disputedPhotoCodes(limit=limit, offset=offset, photoCode=photoCode))
    else:
        rows = disputedFaces(limit=limit, offset=offset, photoCode=photoCode)
    if not rows:
        return []
    cards = personCards()
    items = []
    for row in rows:
        personCode = str(row.get("personCode") or "")
        card = cards.get(personCode) or {}
        sim = _lastAutoSimilarity(str(row.get("faceCode") or ""),
                                  personCode) if withSimilarity else None
        items.append({
            "faceCode": str(row.get("faceCode") or ""),
            "photoCode": str(row.get("photoCode") or ""),
            "personCode": personCode,
            "displayName": card.get("displayName") or "",
            "avatarFaceCode": card.get("avatarFaceCode") or "",
            "similarity": sim,
            "detScore": (round(float(row["detScore"]), 4)
                         if row.get("detScore") is not None else None),
            "shotBucket": str(row.get("shotBucket") or "") or None,
            "clusterCode": str(row.get("clusterCode") or "") or None,
        })
    if not groupByPhoto:
        items.sort(key=lambda it: (-(it["similarity"] if it["similarity"] is not None
                                     else -1.0), it["faceCode"]))
        return items

    groups = {}
    for one in items:
        groups.setdefault(one["photoCode"], []).append(one)
    out = []
    for photoCode, faces in groups.items():
        faces.sort(key=lambda it: (-(it["similarity"] if it["similarity"] is not None
                                     else -1.0), it["faceCode"]))
        if len(faces) > basicSettings.DISPUTED_MAX_FACES_PER_PHOTO:
            faces = faces[:basicSettings.DISPUTED_MAX_FACES_PER_PHOTO]
        out.append({
            "photoCode": photoCode,
            "faceCount": len(faces),
            "personCodes": sorted(set(f["personCode"] for f in faces)),
            "faces": faces,
        })
    # 机器最有把握的排前面：用户最想否决的就是这些
    out.sort(key=lambda g: (-max((f["similarity"] if f["similarity"] is not None
                                 else -1.0) for f in g["faces"]), g["photoCode"]))
    return out


# ============================================================
# 四之二、簇视图（步骤 11 的「批量处理」入口）
# ============================================================
# ⚠️⚠️ clusterCode 是**内容指纹**，不是稳定身份
# ------------------------------------------------
#   编码 = sha256(簇内 faceCode 排序后拼接)[:12]，所以
#     · 同一份未归类集合重跑 -> 同一批编码（幂等，验收第 3 条）
#     · 簇成员**增减一张** -> 另一个簇 -> 编码随之改变
#   这不是缺陷，是「不建簇注册表」换来零状态维护的必然结果
#   （硬约束：不新建 pb_face_cluster 表，Q-3）。
#
#   ⇒ 由此定下的三条纪律（步骤 11 必须遵守，否则会出静默 bug）：
#     ① clusterCode **不得跨会话缓存**。UI 刷新后必须重新查
#        （clusterOverview / clusterMembers），拿旧编码去查会 0 行。
#     ② 任何「按簇操作」都要**先查后写**，且写完刷新簇列表：
#        用户确认掉一个成员后，剩下的脸可能分裂成两个新簇
#        —— 那是**正确行为**，UI 若还攥着旧编码就会显示「这个簇空了」。
#     ③ 需要「跨会话认出同一个未命名人物」时，锚点用
#        **representativeFaceCode**（detScore 最高那张）：
#        它比 clusterCode 稳定（成员变化不影响代表，
#        除非代表本人被确认掉了 —— 那时簇的归属本来就该变）。
#
# 为什么簇视图要单独一个函数（而不是让前端自己 group by）
#   簇大小是**聚合值**，SQL 表达不了（生成层没有 GROUP BY 通道，
#   业务层也不写裸 SQL）。这里一次**轻量全扫**
#   （mode="light" 不带 embedding，10 万行约 1~2 秒）在 Python 侧聚合，
#   换来「按簇大小排序 + 分页 + 代表样本」这三件前端真正需要的事。
#   逐条对比：sortFirst 的队列排序要读 embedding + 跑矩阵乘（10 万张约 40s），
#   这里便宜两个数量级 —— 因为它**不需要相似度**，只要 clusterCode 与 detScore。


def _pendingLightRows(pageRows: int = None):
    """待确认集合的**轻量行**（不带 embedding），逐页吐出。"""
    step = int(pageRows or basicSettings.QUEUE_PAGE_ROWS)
    at = 0
    while True:
        rows = sqliteCommon.query_pb_face(
            "pb_face", mode="light", orderBy="recID",
            nullFields=PENDING_NULL_FIELDS, limitNum=step, offsetNum=at)
        if not rows:
            return
        for row in rows:
            if int(row.get("isStranger") or 0):
                continue
            yield row
        if len(rows) < step:
            return
        at += len(rows)


def _bestDetRow(rows: list) -> dict:
    """代表样本 = detScore 最高的那一行（与 clustering.pickRepresentative 同规则）。

    detScore 为空/0 时**退化成"最后一行"**而不是"第一行"：
    队列里若所有脸都没有 detScore（脏数据），代表样本必须是**确定**的一张，
    否则每次调用挑出来的代表会跟着 SQL 返回顺序抖 —— 那正是
    「簇的代表样本在界面上自己变了」这种玄学 bug 的来源。
    """
    best = None
    bestScore = None
    for row in rows:
        try:
            score = float(row.get("detScore") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        if bestScore is None or score > bestScore:
            best, bestScore = row, score
    return best if best is not None else (rows[0] if rows else {})


def clusterOverview(limit: int = 0, offset: int = 0, minSize: int = 0,
                    faceRows: list = None) -> list:
    """待确认集合的**簇概览**（按簇大小降序，同大小按 clusterCode）。

    返回
    ----
      [{clusterCode, size, representativeFaceCode, representativeDetScore,
        shotBucket, faceCodes, photoCodes}, ...]

    faceCodes / photoCodes 只在 size <= CLUSTER_DETAIL_MAX 时给出
    （大簇把全部 faceCode 列出来会把响应撑爆，UI 本来也要分页才画得下）。

    faceRows 参数只为单测与复用留口子（传入已取好的行就不再查库）。
    """
    groups = {}
    order = []
    for row in (faceRows if faceRows is not None else _pendingLightRows()):
        code = str(row.get("clusterCode") or "")
        if not code:
            continue
        if code not in groups:
            groups[code] = []
            order.append(code)
        groups[code].append(row)

    out = []
    for code in order:
        rows = groups[code]
        best = _bestDetRow(rows)
        detail = len(rows) <= basicSettings.CLUSTER_DETAIL_MAX
        out.append({
            "clusterCode": code,
            "size": len(rows),
            "representativeFaceCode": str(best.get("faceCode") or ""),
            "representativeDetScore": (round(float(best["detScore"]), 4)
                                       if best.get("detScore") is not None else None),
            "shotBucket": str(rows[0].get("shotBucket") or "") or None,
            "faceCodes": ([str(r.get("faceCode") or "") for r in rows]
                          if detail else None),
            "photoCodes": ([str(r.get("photoCode") or "") for r in rows]
                           if detail else None),
        })
    # 排序键里加 clusterCode：两个同大小的簇必须有**确定**先后，
    # 否则「翻页时同一个簇在第 1 页和第 2 页之间跳」。
    out.sort(key=lambda it: (-it["size"], it["clusterCode"]))
    if int(minSize or 0) > 1:
        out = [it for it in out if it["size"] >= int(minSize)]
    start = int(offset or 0)
    end = (start + int(limit)) if limit else None
    return out[start:end]


def clusterMembers(clusterCode: str, limit: int = 0, offset: int = 0) -> dict:
    """某个簇的**活成员**（现查，不缓存 —— 见本节开头的三条纪律）。

    簇成员随确认/否决实时变化（确认掉一个，剩下的可能分裂成新簇），
    所以这里是「以库为准」的唯一入口：步骤 11 每次操作前都该调它。
    返回 {clusterCode, size, truncated, members:[...]}，
    members 每项 {faceCode, photoCode, detScore, quality, personCode,
    isConfirmed, isStranger, shotBucket}。
    """
    code = str(clusterCode or "")
    out = {"clusterCode": code, "size": 0, "truncated": False, "members": []}
    if not code:
        return out
    at = int(offset or 0)
    cap = int(limit or 0)
    size = 0
    while True:
        rows = sqliteCommon.query_pb_face(
            "pb_face", mode="light", orderBy="recID",
            nullFields=PENDING_NULL_FIELDS, limitNum=basicSettings.QUEUE_PAGE_ROWS,
            offsetNum=at)
        if not rows:
            break
        hit = 0
        for row in rows:
            if int(row.get("isStranger") or 0):
                continue
            if str(row.get("clusterCode") or "") != code:
                continue
            hit += 1
            size += 1
            if cap and len(out["members"]) >= cap:
                out["truncated"] = True
                continue
            out["members"].append({
                "faceCode": str(row.get("faceCode") or ""),
                "photoCode": str(row.get("photoCode") or ""),
                "detScore": (round(float(row["detScore"]), 4)
                             if row.get("detScore") is not None else None),
                "quality": (round(float(row["quality"]), 4)
                            if row.get("quality") is not None else None),
                "personCode": str(row.get("personCode") or "") or None,
                "isConfirmed": int(row.get("isConfirmed") or 0),
                "isStranger": int(row.get("isStranger") or 0),
                "shotBucket": str(row.get("shotBucket") or "") or None,
            })
        if len(rows) < basicSettings.QUEUE_PAGE_ROWS:
            break
        at += len(rows)
        if not hit and at > basicSettings.QUEUE_PAGE_ROWS * 50:
            break        # 防御：clusterCode 全表都不存在，别把 10 万行读完
    out["size"] = size
    return out


def clusterStats() -> dict:
    """簇的总量口径（给侧栏角标 / CLI 概览用，不带成员明细）。"""
    items = clusterOverview()
    sizes = [it["size"] for it in items] or [0]
    return {"clusters": len(items), "faces": sum(sizes),
            "largest": max(sizes), "smallest": min(sizes),
            "noise": (faceCountByState()["pending"] - sum(sizes))}


# ============================================================
# 四之三、簇 -> 候选人物建议（**机器猜测，只用于排除，不能用于确认**）
# ============================================================
# ⚠️⚠️ 这段代码存在的唯一意义是「帮用户少点几下」，它**绝不能**被用来写
#    isConfirmed=1
# ------------------------------------------------------------
#   isConfirmed 的语义是「**经人工确认**」（数据库设计.md §4.5 / DR-16③）。
#   质心只用 isConfirmed=1 的样本，正是为了防「一张误认的脸拉偏质心 ->
#   越错越错」。若让机器按年龄/相似度去写 isConfirmed=1，
#   这个防污染机制就整个失效了 —— 而且是**静默**失效。
#
#   所以这里输出的叫「建议」而不是「结果」：
#     · 年龄只够**排除**（1950 年生的人不可能出现在 2013 年的照片里），
#       够不了**确认**（同龄的可能是任何人）；
#     · 没有任何一项输出是"结论"，UI 上必须让人点一下。
#
# 为什么还要它（明明 matcher 已经能给 Top-N 候选）
#   matcher 需要质心，而质心需要 isConfirmed=1 —— **冷启动时质心是空的**，
#   于是队列里所有人脸的 similarity 都是 None、Top-N 候选也是空的。
#   这就是「先有鸡还是先有蛋」的死结。而年龄是**唯一不依赖质心**的信号
#   （它来自联系人的生日 + 照片的年代），能把 10 个候选人缩到 2~3 个，
#   让用户点得动 —— 打破死结的办法不是让机器猜，而是**让人更容易点**。
#
# 年龄容差（岁）
#   ① 「拍照那一年」与「实际年龄」差 1~2 岁很常见（虚岁/证件年龄/跨年）；
#   ② 桶宽 3~10 年，shotBucket='2010-2014' 本身就给了 5 年跨度；
#   ③ 极端情况下联系人的生日填错（农历、身份证明上的）。
#   取 3 岁：能挡住"隔代人"，又不会因为一两岁误差把人误排掉。
PROPOSAL_AGE_TOLERANCE: int = 3

#: fit 三档的排序权重（与 matcher.rankCandidates 同口径：先看档位再看人）
_FIT_RANK: dict = {"age-ok": 0, "age-unknown": 1, "age-mismatch": 2}


def _isDiscriminative(candidates: list, totalPeople: int) -> bool:
    """这个簇的年龄筛选**有没有区分力**（实测本库恒为 False，必须如实报）。

    为什么要有这个标志（而不是默默给一串候选）
    -----------------------------------------
      正式库实测：14 个簇**全部**落在 2010-2014 这一个年代桶里，
      而 10 个联系人的年龄跨度是 1938~2007 —— 于是「age-ok」的条件
      把**所有人**都放进来了（正式库实测：每个簇 7 个 age-ok / 3 个无生日，
      age-mismatch 0 个）。也就是说年龄在这个库上**一条也没排掉**。
      此刻若还端出一串「候选」让用户参考，那就是在制造虚假的把握 ——
      用户会以为机器已经帮它筛过一遍了。
      ⇒ 一律如实报 discriminative=False，并明确告诉调用方：
        **这个库上唯一的办法是让人看图**，别拿年龄当依据。
      判据：age-ok 的人数 <= 联系人总数的一半，才算有区分力。
    """
    if totalPeople <= 0:
        return False
    ok = sum(1 for c in candidates if c["fit"] == "age-ok")
    return ok * 2 <= totalPeople

def _shotSpanOf(bucketKeys) -> tuple:
    """一批 shotBucket -> (最小拍摄年, 最大拍摄年)。**空/无法解析 -> (0, 0)**。

    ⚠️ parseBucketKey 返回的是 **(起始年, 结束年)**，不是 (起始年, 宽度) ——
       当成宽度用会算出 2010+2014-1=4023 这种离谱年份，然后所有年龄判定全错，
       而且**不报错**（只是把所有人都判成 age-mismatch）。
    为什么要按「跨度」而不是取单一年份：
      ① pb_face 只有 shotBucket（3~10 年宽），没有 shotYear —— 年份本来就是区间；
      ② 同一个簇里的人可能横跨好几年（旅行照），取单一年会偏 1~2 岁。
    """
    years = []
    for key in bucketKeys:
        got = bucket.parseBucketKey(key)
        if not got or not got[0]:
            continue
        years.append(int(got[0]))
        if got[1]:
            years.append(int(got[1]))
    if not years:
        return (0, 0)
    return (min(years), max(years))


def _fitOf(ageLow: int, ageHigh: int) -> str:
    """一个年龄区间算不算「这个年代该出现的人」。"""
    if ageLow > 100 or ageHigh < 0:
        return "age-mismatch"
    if ageHigh > 100 + PROPOSAL_AGE_TOLERANCE or ageLow < -PROPOSAL_AGE_TOLERANCE:
        return "age-mismatch"
    return "age-ok"


def clusterProposals(limit: int = 0, minSize: int = 0, persons: dict = None,
                     clusters: list = None) -> list:
    """给每个簇列出「年龄上可能」的候选人（**只排除，不确认**）。

    参数
    ----
      persons  : {personCode: {displayName, birthday}}；不给就现查 pb_person
      clusters : clusterOverview() 的结果；不给就现查

    返回
    ----
      [{clusterCode, size, representativeFaceCode, shotSpan, candidates, note}, ...]
      candidates 每项 {personCode, displayName, birthday, ageSpan, fit}
      fit ∈ "age-ok" / "age-unknown"（联系人生日为空）/ "age-mismatch"

    ⚠️ `age-mismatch` **不是**"这个人被排除了"（万一是本人填错了生日），
       只是在 UI 上排到最后、标灰。真正的永久排除只有 isStranger。
    """
    cards = persons if persons is not None else {
        str(p["personCode"]): {"displayName": str(p.get("displayName") or ""),
                               "birthday": str(p.get("birthday") or "")}
        for p in sqliteCommon.query_pb_person("pb_person", mode="light")}
    people = []
    for code in sorted(cards or {}):
        one = cards[code] or {}
        people.append((str(code), str(one.get("displayName") or ""),
                       str(one.get("birthday") or ""),
                       bucket.birthYearOf(one.get("birthday") or "")))

    items = clusters if clusters is not None else clusterOverview(minSize=minSize)
    out = []
    for one in items:
        low, high = _shotSpanOf([one.get("shotBucket") or ""])
        candidates = []
        for code, name, birthday, birthYear in people:
            if birthYear <= 0 or low <= 0:
                candidates.append({"personCode": code, "displayName": name,
                                   "birthday": birthday or None,
                                   "ageSpan": None, "fit": "age-unknown"})
                continue
            ageLow, ageHigh = low - birthYear, high - birthYear
            candidates.append({"personCode": code, "displayName": name,
                               "birthday": birthday or None,
                               "ageSpan": [ageLow, ageHigh],
                               "fit": _fitOf(ageLow, ageHigh)})
        # 排序：年龄相符 > 无生日 > 年龄不符；同档按 displayName 再按 personCode
        #（与 matcher.rankCandidates 同口径：给人看的顺序必须稳定可复现）
        candidates.sort(key=lambda c: (_FIT_RANK[c["fit"]], c["displayName"],
                                       c["personCode"]))
        out.append({
            "clusterCode": one["clusterCode"],
            "size": one["size"],
            "representativeFaceCode": one.get("representativeFaceCode"),
            "shotSpan": [low, high] if low > 0 else None,
            "candidates": candidates,
            "discriminative": _isDiscriminative(candidates, len(people)),
            "note": "机器只按年龄排除，**必须人工点确认**；isConfirmed=1 只能由人写",
        })
    if limit:
        out = out[:int(limit)]
    return out


# ============================================================
# 五、自检
# ============================================================

def selfCheck() -> dict:
    """两个队列的条数与四态计数（供 CLI --queues / 验收脚本直接打印）。

    ⚠️ `match=False` 是**真问题**，不是噪音：SQL count 与装载过滤给出不同的数，
       说明 WHERE 串与生成层的过滤条件里有东西对不上 —— 而这类错不报错，
       只会让队列悄悄少一批人。
    """
    bySql = countStates()
    byRow = faceCountByState()
    return {"bySql": bySql, "byRow": byRow, "match": bySql == byRow,
            "pendingCountField": _scanJobPendingCount()}


def _scanJobPendingCount() -> dict:
    """pb_scan_job.pendingCount 的实际值（**另一个计数**，别混用）。

    它记的是「疑似移动/重命名待确认**张数**」（步骤 3 的 movedToPhotoCode）。
    与 pendingFaceCount（待确认**人脸**条数）是两码事。
    """
    total = 0
    rows = 0
    for row in sqliteCommon.query_pb_scan_job("pb_scan_job", mode="light"):
        rows += 1
        try:
            total += int(row.get("pendingCount") or 0)
        except (TypeError, ValueError):
            continue
    return {"jobs": rows, "pendingCountSum": total,
            "note": "疑似移动/重命名待确认张数 != 待确认人脸条数（DR-11）"}


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    print("queue.py _VERSION:", _VERSION)
    print("库:", sqliteCommon.dbFilePath())
    print("四态(SQL count) :", countStates())
    print("四态(装载过滤)  :", faceCountByState())
    print("pendingCount 字段:", _scanJobPendingCount())
    _q = pendingQueue(limit=5, sortFirst=True)
    print("\n待确认队列前 %d 条:" % len(_q))
    for _it in _q:
        print("  %-34s 分%s 桶%-10s 机器分=%-7s 簇=%-22s %s"
              % (_it["faceCode"], _it["photoCode"][:8], _it["shotBucket"] or "(无)",
                 _it["similarity"], _it["clusterCode"] or "(无)",
                 "; ".join("%s/%.4f" % (c["displayName"] or c["personCode"],
                                        c["similarity"])
                           for c in _it["topCandidates"][:3])))
    _d = disputedList(limit=20)
    print("\n「我不同意」%d 张（分 %d 组）:" % (len(_d), sum(g["faceCount"] for g in _d)))
    for _g in _d[:5]:
        print("  照片 %s  %d 张脸" % (_g["photoCode"], _g["faceCount"]))
        for _f in _g["faces"]:
            print("     %-34s -> %-10s 当时相似度 %s"
                  % (_f["faceCode"], _f["displayName"] or _f["personCode"],
                     _f["similarity"]))

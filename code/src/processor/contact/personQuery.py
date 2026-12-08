#! /usr/bin/env python3
#encoding: utf-8:

#Filename: personQuery.py
#Description: 多人搜索（人名表达式）的唯一解析层 —— `luwen + steven`
#
# 解决的是什么
# ------------
#   照片流的搜索框原来只能按路径 / 地点 / 机型搜，人物库只能搜**一个人**的
#   姓名 / 拼音 / 邮箱 / 电话。用户需要一次输入多个人名：
#     · 照片流：找这些人的**合影**（A 和 B 同时出现在一张照片里）；
#     · 人物库：一次列出这几个人。
#
# 为什么解析放在后端（而不是前端查一次 /api/persons 再拼 personCodes）
# ------------------------------------------------------------------
#   ① 拼音检索串 `displayNamePinyin` 是服务端 `common/pinyin` 生成的派生列，
#      前端要么复制拼音规则、要么为每个 token 额外打一次接口 —— 两套口径。
#   ② 照片侧的 AND 语义是「每个 token 至少命中一个人」，落到 SQL 是**每组一个
#      EXISTS**；这个条件必须与 COUNT(*)、分页、`anchorOffsetOf()` 共用同一份
#      cond/values，才能保证 total 与列表一致。前端拼 personCodes 做不到。
#   ③ 同名 / 模糊匹配（输 `bai` 命中多个白姓人）是**组内 OR**，而不同 token
#      之间是 AND —— 现有的 `personCodes + mode=and` 是「全部 code 同框」，
#      无法表达「每组任一人」，只能在服务端生成组条件。
#
# 两条纪律
# --------
#   * **只读**：本模块只跑 SELECT，不写库（browse 模块的硬约束）。
#   * **不裸 SQL**：所有值走参数，表名 / 列名走 queryCommon 白名单；
#       LIKE 的 `%` 由本模块包，绝不把用户输入拼进 sqlstr。
#
# ⚠️ 刻意**不转义** LIKE 里的 `%` / `_`：与现有 keyword 搜索的口径保持一致。
#    人名里出现这两个字符的概率极低，而如果在这里单独加 ESCAPE，两个入口
#    的匹配规则就会分叉 —— 那正是「同一个词在两个页面搜出不同结果」的来源。

import os
import sys

_HERE_DIR = os.path.dirname(os.path.abspath(__file__))          # .../processor/contact
_SRC_DIR = os.path.dirname(os.path.dirname(_HERE_DIR))          # .../src
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from common import globalDefinition as comGD                      # noqa: E402
from database import queryCommon as query                         # noqa: E402

#: 一次最多解析多少个人名。超过就报参数错误而不是静默截断 ——
#: 「我明明输了 10 个人，怎么只筛了 8 个」比一条明确的错误难查得多。
MAX_TOKENS = 8

#: 表达式的字符上限（防止把一整段文本粘进搜索框）。
MAX_LENGTH = 200

#: 单个 token 最多解析出多少个 personCode。
#:
#: 人名册是小表（正式库 2030 行），但某人可能只输了一个字母 `a` ——
#: 那样会命中几百人，照片侧的 EXISTS IN 会膨胀成几百个参数。
#: 200 足够覆盖「正常姓名 / 拼音 / 首字母」的模糊匹配；再多说明输入太泛，
#: 合影结果本来也会趋近于 0。
MAX_CODES_PER_TOKEN = 200


class PersonQueryError(ValueError):
    """人名表达式不合法（空表达式 / 超长 / token 过多）。"""


def normalize(text: str) -> str:
    """全角 `＋` 归一成半角 `+` 并去掉首尾空白。

    ⚠️ 必须做这一步：中文输入法下用户输入的 `＋` 与键盘的 `+` 码位不同，
       不归一的话 `luwen ＋ steven` 会被当成一个完整的人名去搜 —— 零结果，
       而界面上看起来「语法没错、就是搜不到」。
    """
    return str(text or "").replace("＋", "+").strip()


def splitTokens(text: str) -> list:
    """把表达式拆成 token 列表（保序、去空、去重）。

    拆分只认 `+`；空 token 直接丢弃（`a + + b` 等价于 `a + b`）。

    抛 PersonQueryError 的三种情况：空表达式 / 超长 / token 数超上限。
    """
    normalized = normalize(text)
    if not normalized:
        raise PersonQueryError("人名表达式为空")
    if len(normalized) > MAX_LENGTH:
        raise PersonQueryError("人名表达式过长（上限 %d 字符）" % MAX_LENGTH)
    tokens = [one.strip() for one in normalized.split("+")]
    tokens = [one for one in tokens if one]
    if not tokens:
        raise PersonQueryError("人名表达式里没有有效人名")
    if len(tokens) > MAX_TOKENS:
        raise PersonQueryError("一次最多同时搜 %d 个人名，收到 %d 个"
                               % (MAX_TOKENS, len(tokens)))
    # 去重但保序：`a + b + a` 的第三段不重复解析，也不会多出一个「自己和自己」
    return list(dict.fromkeys(tokens))


def keywordCondition(alias: str, token: str) -> tuple:
    """单个人名的 LIKE 条件 + 绑定值（人物库 keyword / personQuery 共用）。

    匹配五列：姓名 / 拼音检索串 / 姓氏 / 邮箱 / 电话。
    ⚠️ 这是「什么算命中一个人名」的**唯一口径**：人物库单人关键词、多人
       表达式的每个 token、照片侧解析 token 都用它（照片侧走 personCode IN，
       但认人规则同样来自这里查出的行）。
    """
    sql = ("(%s.displayName LIKE %%s OR %s.displayNamePinyin LIKE %%s"
           " OR %s.familyName LIKE %%s OR %s.email LIKE %%s OR %s.phone LIKE %%s)"
           % (alias, alias, alias, alias, alias))
    like = "%%%s%%" % str(token)
    return sql, [like, like, like, like, like]


def _personRowsOf(token: str, dbFile: str = None) -> list:
    """查一个 token 命中的未停用人员（personCode + displayName）。"""
    like = "%%%s%%" % str(token)
    return query.selectList(
        "SELECT p.personCode AS personCode, p.displayName AS displayName"
        " FROM pb_person p"
        " WHERE p.delFlag = %s"
        " AND (p.displayName LIKE %s OR p.displayNamePinyin LIKE %s"
        " OR p.familyName LIKE %s)"
        " ORDER BY p.displayName ASC LIMIT %s",
        (comGD.DEL_FLAG_NO, like, like, like, MAX_CODES_PER_TOKEN),
        dbFile=dbFile)


def resolve(text: str, dbFile: str = None) -> dict:
    """解析人名表达式（**唯一出口**）。

    返回:
      {
        "tokens": [{"token": "luwen", "codes": ["P_1"], "names": ["陆文"]}],
        "unmatched": ["stevn"],      # 一个人都没命中的 token
        "duplicates": ["luwen"],     # 命中的全是前面已经用过的人（重复词）
      }

    「组间去重」为什么必要
    --------------------
      两个人名都指向同一个人时（`luwen + luwen`，或一个词的子串关系），
      如果还保留两个组，照片侧会生成两个指向同一人的 EXISTS —
      语义变成「他和自己同框」，结果永远是 0。三处约定：
        · groups 里**只保留第一个组**；
        · 完全重复的 token 进 `duplicates`，不当作「没找到」；
        · `unmatched` 才是真的查无此人（照片侧据此返回空页）。
    """
    tokens = splitTokens(text)
    matched = []
    unmatched = []
    duplicates = []
    used = set()
    for token in tokens:
        rows = _personRowsOf(token, dbFile=dbFile)
        codeToName = {}
        for row in rows:
            code = str(row.get("personCode") or "")
            if code:
                codeToName[code] = str(row.get("displayName") or "")
        # 去掉前面 token 已经占用的人：不同 token 必须由**不同的人**满足
        fresh = [code for code in codeToName if code not in used]
        if not codeToName:
            unmatched.append(token)
            continue
        if not fresh:
            duplicates.append(token)
            continue
        used.update(fresh)
        matched.append({"token": token,
                        "codes": fresh,
                        "names": [codeToName[code] for code in fresh]})
    return {"tokens": matched, "unmatched": unmatched, "duplicates": duplicates}


def photoExistsSql(photoAlias: str, codes) -> tuple:
    """照片侧的组条件：`EXISTS (SELECT 1 FROM pb_photo_person ... IN (...))`。

    ⚠️ 关联走 `pb_photo_person`（照片 × 人），不是 `pb_face`：
       前者才是「这张照片里有没有这个人」的权威，且有
       `idx_pb_photo_person_personCode` 索引可用（与 listPhotos 现有口径一致）。
    ⚠️ `codes` 为空时返回恒假条件，调用方据此得到 0 条 ——
       **不能**返回空片段（那会让「查无此人」退化成「不筛选全库」）。
    """
    values = [str(code) for code in (codes or []) if str(code or "")]
    if not values:
        return "1 = 0", []
    marks = ", ".join(["%s"] * len(values))
    sql = ("EXISTS (SELECT 1 FROM pb_photo_person pp"
           " WHERE pp.photoCode = %s.photoCode"
           " AND pp.personCode IN (%s))" % (str(photoAlias), marks))
    return sql, values

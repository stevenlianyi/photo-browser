#! /usr/bin/env python3
#encoding: utf-8:

#Filename: test_api_multi_person_search.py
#Description: 多人搜索（`luwen + steven`）接口测试
#
# 覆盖
#   * `/api/photos?personQuery=`：
#       - 组间 AND（合影）：两人同框的那一张才返回
#       - 单人表达式 = 只看这个人
#       - 组内 OR：一个 token 命中多人时，出现任一人即可
#       - 重复 token（两个词指向同一个人）不能变成「自己和自己同框」恒 0
#       - 任一 token 查无此人 -> 空页（**不能**退化成不筛选全库）
#       - 全角 `＋` 与半角 `+` 等价
#       - 与既有 `personCodes/mode` 正交叠加
#   * `/api/persons?personQuery=`：
#       - 多 token 是 **OR**（列出匹配任一人名的人）
#       - 单 token 与既有 `keyword` 行为一致
#       - 部分 token 未命中不影响其他人名；全部未命中才返回空列表
#   * 参数校验：token 超过上限 -> 400
#
# ⚠️ 为什么要走 `PUT /api/review/{face}/assign` 而不是直接 INSERT
#    `pb_photo_person`：多人搜索的**权威数据源**就是这张关联表，而关联表是
#    review 层写出来的。直接插行只能证明「SQL 会读这张表」，证明不了
#    「确认一张脸之后合影筛选立刻出现」—— 后者才是用户实际走的路。
#    （与 test_api_person_places.py 的 `_assign` 同一理由。）

import pytest


def _newPerson(client, displayName):
    rtn = client.post("/api/contacts", json={"displayName": displayName})
    assert rtn.status_code == 201, rtn.text
    return rtn.json()["personCode"]


def _assign(client, faceCode, personCode):
    rtn = client.put("/api/review/%s/assign" % faceCode,
                     json={"personCode": personCode})
    assert rtn.status_code == 200, rtn.text


def _photoCodes(client, **params):
    body = client.get("/api/photos", params=dict(params, size=100)).json()
    return [one["photoCode"] for one in body["items"]], body["total"]


# ============================================================
# 一、照片流：组间 AND（合影）
# ============================================================

def test_photoQueryAndReturnsOnlyGroupShots(api_env):
    """`luwen + steven` 只返回**同时出现**两人的照片。

    夹具里：
      PH_2013_01 两张脸 -> Lu Wen + Steven Lian（合影）
      PH_2016_03 两张脸 -> 只给 Lu Wen
    预期：AND 只命中 PH_2013_01；单人表达式命中两张。
    """
    client = api_env["client"]
    lu = _newPerson(client, "Lu Wen")
    steven = _newPerson(client, "Steven Lian")
    _assign(client, "FC_PH_2013_01_0", lu)
    _assign(client, "FC_PH_2013_01_1", steven)
    _assign(client, "FC_PH_2016_03_0", lu)

    codes, total = _photoCodes(client, personQuery="luwen + steven")
    assert codes == ["PH_2013_01"], "合影筛选应只返回两人同框的那张"
    assert total == 1

    codes, total = _photoCodes(client, personQuery="luwen")
    assert set(codes) == {"PH_2013_01", "PH_2016_03"}
    assert total == 2


def test_photoQueryFullWidthPlusIsAccepted(api_env):
    """中文输入法打的 `＋` 必须与键盘 `+` 等价（否则「语法没错但搜不到」）。"""
    client = api_env["client"]
    lu = _newPerson(client, "Lu Wen")
    steven = _newPerson(client, "Steven Lian")
    _assign(client, "FC_PH_2013_01_0", lu)
    _assign(client, "FC_PH_2013_01_1", steven)

    codes, total = _photoCodes(client, personQuery="luwen ＋ steven")
    assert codes == ["PH_2013_01"]
    assert total == 1


def test_photoQueryGroupIsOrWithinOneToken(api_env):
    """一个 token 命中多人时是**组内 OR**：出现任一人即满足该组。

    构造两张照片，各有一位白姓人 + 同一位 Lu Wen：
      PH_2013_01 -> Bai Rui + Lu Wen
      PH_2016_03 -> Bai Qing + Lu Wen
    `bai + luwen` 两张都该命中 —— 如果错把组内也写成 AND（要求两个白姓人
    同时在这张照片里），结果会是 0。
    """
    client = api_env["client"]
    _newPerson(client, "Bai Rui")
    _newPerson(client, "Bai Qing")
    lu = _newPerson(client, "Lu Wen")
    _assign(client, "FC_PH_2013_01_0", lu)
    _assign(client, "FC_PH_2013_01_1",
            client.get("/api/persons", params={"keyword": "bai rui"}).json()["items"][0]["personCode"])
    _assign(client, "FC_PH_2016_03_0", lu)
    _assign(client, "FC_PH_2016_03_1",
            client.get("/api/persons", params={"keyword": "bai qing"}).json()["items"][0]["personCode"])

    codes, total = _photoCodes(client, personQuery="bai + luwen")
    assert set(codes) == {"PH_2013_01", "PH_2016_03"}
    assert total == 2


def test_photoQueryRepeatedTokenDoesNotZeroOut(api_env):
    """两个词指向**同一个人**时，不能变成「他和自己同框」的恒空条件。

    `luwen + luwen` / `luwen + Lu Wen` 都等价于「只看 Lu Wen 的照片」。
    """
    client = api_env["client"]
    lu = _newPerson(client, "Lu Wen")
    _assign(client, "FC_PH_2013_01_0", lu)
    _assign(client, "FC_PH_2016_03_0", lu)

    for expr in ("luwen + luwen", "luwen + Lu Wen"):
        codes, total = _photoCodes(client, personQuery=expr)
        assert set(codes) == {"PH_2013_01", "PH_2016_03"}, expr
        assert total == 2, expr


def test_photoQueryUnmatchedTokenReturnsEmptyPage(api_env):
    """任一人名查无此人 -> 空页，且 total 必须是 0（不能退化成全库）。"""
    client = api_env["client"]
    lu = _newPerson(client, "Lu Wen")
    _assign(client, "FC_PH_2013_01_0", lu)

    codes, total = _photoCodes(client, personQuery="luwen + stvn")
    assert codes == []
    assert total == 0


def test_photoQueryStacksWithPersonCodes(api_env):
    """与既有 `personCodes/mode` 正交：两个条件同时生效。"""
    client = api_env["client"]
    lu = _newPerson(client, "Lu Wen")
    steven = _newPerson(client, "Steven Lian")
    _assign(client, "FC_PH_2013_01_0", lu)
    _assign(client, "FC_PH_2013_01_1", steven)
    _assign(client, "FC_PH_2016_03_0", lu)

    # 只看 Lu Wen 能出两张；再叠加「Steven 出现」-> 只剩合影那张
    codes, total = _photoCodes(client, personQuery="luwen",
                               personCodes=steven, mode="and")
    assert codes == ["PH_2013_01"]
    assert total == 1


# ============================================================
# 二、人物库：多 token OR
# ============================================================

def test_personQueryListsAnyone(api_env):
    """人物库 `luwen + steven` 是 OR：两个人都在结果里。"""
    client = api_env["client"]
    lu = _newPerson(client, "Lu Wen")
    steven = _newPerson(client, "Steven Lian")

    body = client.get("/api/persons",
                      params={"personQuery": "luwen + steven", "size": 100}).json()
    codes = {one["personCode"] for one in body["items"]}
    assert codes == {lu, steven}
    assert body["total"] == 2


def test_personQuerySingleTokenMatchesKeyword(api_env):
    """单 token 与既有 `keyword` 行为一致（拼音命中同一个人）。"""
    client = api_env["client"]
    lu = _newPerson(client, "Lu Wen")

    byQuery = client.get("/api/persons", params={"personQuery": "luwen"}).json()
    byKeyword = client.get("/api/persons", params={"keyword": "luwen"}).json()
    assert [one["personCode"] for one in byQuery["items"]] == [lu]
    assert [one["personCode"] for one in byKeyword["items"]] == [lu]


def test_personQueryIgnoresPartialMissButNotTotalMiss(api_env):
    """拼错一个人名不影响其他人名的结果；全部查无此人才返回空列表。"""
    client = api_env["client"]
    lu = _newPerson(client, "Lu Wen")

    partial = client.get("/api/persons",
                         params={"personQuery": "luwen + zzzz"}).json()
    assert [one["personCode"] for one in partial["items"]] == [lu]

    totalMiss = client.get("/api/persons",
                           params={"personQuery": "zzzz + qqqq"}).json()
    assert totalMiss["items"] == []
    assert totalMiss["total"] == 0


# ============================================================
# 三、参数校验
# ============================================================

def test_personQueryTokenLimitIsExplicitError(api_env):
    """超过 token 上限要报参数错误，而不是静默截断（少筛几个人最难查）。"""
    client = api_env["client"]
    tooMany = "+".join("p%d" % i for i in range(9))
    for path in ("/api/photos", "/api/persons"):
        got = client.get(path, params={"personQuery": tooMany})
        assert got.status_code == 400, got.text
        assert got.json()["code"] == "PARAM_INVALID"

#! /usr/bin/env python3
#encoding: utf-8

#Filename: fetch_zh_geo.py
#Description: 地点中文名的**离线数据源**构建脚本（R4a · DR-28/DR-29）——
#             抓取全国省/市/县区级行政边界，合并成一个压缩文件落库到仓库
#
# 为什么需要这个脚本（依赖被换掉的原因，别改回去）
# ---------------------------------------------------
#   原始设计用的是 PyPI 的 `amap-geo`。**实测该包在 PyPI 上不存在**
#   （`pip index versions amap-geo` -> No matching distribution；
#     pypi.org/pypi/amap-geo/json -> 404；`amap_geo` / `geo-amap` / `amapgeo`
#     等候选名同样 404）。可替代的离线包里也没有一个带**区县多边形**：
#     `china-division`（31KB）与 `cpca` 都只有「6 位编码 + 中文名」，
#     没有坐标，做不了 point-in-polygon。
#   所以改成「**数据文件 + 可选包**」双来源（见 placeNameZh.py）：
#     ① `PLACE_AMAP_GEO_FILE` 指向的本地数据文件（**本脚本产出，入库**）
#     ② PyPI 的 `amap_geo` 包（仍然写进 requirements 的可选段，谁装了谁先用）
#     ③ 都没有 -> nameZh 全 NULL + 只记一次 warning（降级，不报错）
#   ⚠️ 联网只发生在这个**一次性**脚本里。生产代码（placeNameZh）**永不联网**，
#     这一点是 DR-29「不引入联网逆地理 API」的全部意义，别把它改成在线查。
#
# 数据源
# ------
#   阿里云 DataV.GeoAtlas（`geo.datav.aliyun.com/areas_v3/bound/`），公开、免费、
#   无需 key。它是**唯一**能免 key 拿到全国区县边界多边形的公开源。
#   ⚠️ 它按层级分文件：`_full.json` 只含**直接子级**（省的文件给市、
#     直辖市的文件直接给区），所以必须**逐层递归**：
#       100000_full.json            -> 34 个省级
#       <省 adcode>_full.json       -> 地级市（直辖市是区县）
#       <市 adcode>_full.json       -> 区县   <-- 本脚本要的层级
#     共约 375 次请求，只在 --apply 时跑一次。
#
# 多边形只取 `level == 'district'`（区县级），但**名称要带上市级**
# ----------------------------------------------------------------
#   DR-29 定死「判定精度 = 区县级」。市级多边形在直辖市/省辖市会造成
#   「同市不同区」显示成同一个名字，而家庭照片里「住的地方」恰恰是区。
#   省/市级多边形**仍然保留**（体积很小、约 0.6MB）——它们是
#   「点落在境内但没落进任何区县」时的兜底，让 placeNameZh 能报出
#   `insideProvince` 这个明确 reason，而不是笼统的「没命中」。
#
#   ⚠️ 但**显示名**必须带市级：只有「河南省 · 涧西区」时，同省同名区县
#      （实测 8 组，如两个「桥西区」）分不开，用户也看不出这是哪个市。
#      所以每个区县项额外记 `ca`（市 adcode）/ `cn`（市名），省项记
#      `cities` 名称表 —— 多边形仍然是区县级，**只是多了两级文字**。
#      直辖市 / 港澳 / 省直辖县级市没有独立地级市，`cn` 留空，
#      placeNameZh 拼名时自动跳过（「北京市 · 朝阳区」）。
#
#   `--base <已有数据.gz>`：复用已有的省/区县多边形，**只抓 34 个省级文件**
#   补齐市级名称。改显示名不必重新下载 ~375 个边界文件，几秒钟就能跑完。
#
# 坐标精度：5 位小数（≈ 1.1m）
# --------------------------------
#   原样保留是 15 位小数（亚毫米），而我们只用来做「照片中心点落在哪个区县」。
#   区县级判定用 1.1m 精度绰绰有余（人站在区县界上算哪边都不影响正确性），
#   而坐标位数直接决定文件体积：5 位小数比原样小一截，gzip 后更明显。
#   ⚠️ 取整可能让极小的环自相交。真发生了由 placeNameZh 侧记 `badGeometry`
#     计数并跳过该多边形，**不在这里 try/except 吞掉**。
#
# 用法
# ----
#   python code\src\tools\fetch_zh_geo.py --dry-run
#   python code\src\tools\fetch_zh_geo.py --apply
#   python code\src\tools\fetch_zh_geo.py --dry-run --limit-province 2
#   python code\src\tools\fetch_zh_geo.py --apply --base <已有数据.gz>  （只补市级名）
#
# 硬约束：只写 `--out` 指向的那一个数据文件；**绝不碰 photo 目录**。

import argparse
import gzip
import io
import json
import os
import sys
import time
import urllib.request

_HERE_DIR = os.path.dirname(os.path.abspath(__file__))
_SRC_DIR = os.path.dirname(_HERE_DIR)
_REPO_DIR = os.path.dirname(_SRC_DIR)
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from common import miscCommon as misc                              # noqa: E402

_VERSION = "20261128"

_LOG = misc.setLogNew("fetchZhGeo", "fetchzhgeo.log")

#: DataV.GeoAtlas 的边界文件目录（_full = 含直接子级）
DATA_URL_BASE: str = "https://geo.datav.aliyun.com/areas_v3/bound"
#: 全国根节点 adcode
ROOT_ADCODE: int = 100000
#: 保留到第几层（1=省 2=市 3=区）。**3 = 区县就是 DR-29 要的精度**
MAX_LEVEL: int = 3
#: 坐标取整位数（5 位小数 ≈ 1.1m，见文件头）
COORD_DIGITS: int = 5
#: 缺省输出（入库）。放在 code/src/data 下，**不是** pb_*.txt 那套数据源
DEFAULT_OUT: str = os.path.join(_SRC_DIR, "data", "china_district.json.gz")
#: 省级 adcode -> 中文名 的**权威来源是数据文件自身**（从 100000_full.json 读），
#:   本常量只用来断言「抓到的省级数必须是 34」，防止某次源站变更被静默接受。
EXPECT_PROVINCE_NUM: int = 34
#: 单次请求超时（秒）与重试次数
HTTP_TIMEOUT: int = 120
HTTP_RETRY: int = 3
#: DataV 没有 User-Agent 会 403
_USER_AGENT: str = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
                    " photo-browser/fetch_zh_geo")


def _fixConsole() -> None:
    """Windows 控制台默认 GBK，打印中文/路径会 UnicodeEncodeError"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _roundCoords(coords, digits: int = COORD_DIGITS):
    """递归把 [lon, lat] 取整到指定位数。输入结构原样保留（GeoJSON 嵌套数组）。"""
    if not coords:
        return coords
    head = coords[0]
    if isinstance(head, (int, float)):
        return [round(float(coords[0]), digits), round(float(coords[1]), digits)]
    return [_roundCoords(one, digits) for one in coords]


def fetchGeoJson(adcode: int) -> dict:
    """取一个 adcode 的 `_full.json`。失败抛异常（由调用方决定是跳过还是中止）。"""
    url = "%s/%d_full.json" % (DATA_URL_BASE, int(adcode))
    lastError = None
    for attempt in range(1, HTTP_RETRY + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as e:                      # noqa: BLE001 —— 逐类重试
            lastError = e
            if attempt < HTTP_RETRY:
                time.sleep(1.5 * attempt)
    raise RuntimeError("拉取 %s 失败（重试 %d 次）: %s: %s"
                       % (url, HTTP_RETRY, type(lastError).__name__, lastError))


def _featureOf(data: dict):
    return (data or {}).get("features") or []


def _adcodeOf(feature: dict) -> int:
    """要素的 adcode（取整）。**非纯数字一律返回 0**。

    ⚠️ 为什么必须防这一手：DataV 把香港拆成 `100000_JD`（九龙）/
      `100000_JR`（港岛）/`100000_MO`（澳门）这类**带后缀的伪 adcode**，
      直接 `int("100000_JD")` 会 ValueError 把整轮抓取炸掉 ——
      而那正是「已经抓完 34 个省、眼看要成功」的最后一秒。
      取不到就返回 0，由调用方按「跳过并计数」处理。
    """
    try:
        return int((feature.get("properties") or {}).get("adcode"))
    except (TypeError, ValueError):
        return 0


def _nameOf(feature: dict) -> str:
    return str((feature.get("properties") or {}).get("name") or "")


def _levelOf(feature: dict) -> str:
    return str((feature.get("properties") or {}).get("level") or "")


def build(districtOnly: bool = True, limitProvince: int = 0) -> dict:
    """递归抓取并组装数据包（**不写任何文件**）。"""
    startTime = time.time()
    root = fetchGeoJson(ROOT_ADCODE)
    provinces, skipped, empty = [], [], []
    for province in _featureOf(root):
        pAd = _adcodeOf(province)
        pName = str((province.get("properties") or {}).get("name") or "")
        if pAd == ROOT_ADCODE or pAd == 0 or not pName:
            continue                              # 南海诸岛那一条占位，不是省
        if limitProvince and len(provinces) >= limitProvince:
            break
        entry = {"adcode": pAd, "name": pName,
                 "polys": _roundCoords((province.get("geometry") or {})
                                       .get("coordinates") or []),
                 "cities": [], "districts": []}
        # 一级子级：省 -> 市（直辖市/特别行政区 -> 区县）
        provinceChildren = []
        try:
            provinceChildren = _featureOf(fetchGeoJson(pAd))
        except RuntimeError as e:
            _LOG.warning("fetch_zh_geo: 省 %s(%d) 子级拉取失败：%s" % (pName, pAd, e))
        for child in provinceChildren:
            cAd = _adcodeOf(child)
            cLevel = _levelOf(child)
            if cAd == 0:
                # 港澳的「九龙/港岛/澳门」等伪 adcode：它们不是可下钻的层
                skipped.append("%s/%s" % (pName, cLevel or "?"))
                continue
            # 直辖市（北京/上海/天津/重庆）的直接子级就是区县，不必再往下钻
            if cLevel == "district":
                entry["districts"].append(_oneDistrict(pAd, pName, child))
                continue
            if cLevel != "city":
                continue
            cName = _nameOf(child)
            entry["cities"].append({"adcode": cAd, "name": cName})
            try:
                cityChildren = _featureOf(fetchGeoJson(cAd))
            except RuntimeError as e:
                # ⚠️ 404 是**正常**的：省直辖县级市（济源 419001、仙桃 429004…）
                #    与不设区的地级市（东莞 441900、中山 442000…）在 DataV 里
                #    本身就是末级，没有下级文件。这类地方没有区县多边形，
                #    placeNameZh 只能给到省级 —— 与改造前一致，不是本次退化。
                _LOG.warning("fetch_zh_geo: 市 %s(%d) 子级拉取失败：%s" % (cName, cAd, e))
                continue
            for one in cityChildren:
                if _levelOf(one) != "district":
                    continue
                entry["districts"].append(_oneDistrict(pAd, pName, one, cAd, cName))
        if not entry["districts"]:
            # ⚠️ **必须报出来，不能静默**：实测 710000（台湾省）的 _full.json
            #   拉得到、但不含任何 district 要素，于是「台湾省的点永远查不到区县」。
            #   这类缺口靠日志一行提醒，人来决定要不要补源 —— 而不是等界面
            #   上出现「查不到地点」再去猜是数据缺还是代码错。
            empty.append(pName)
            _LOG.warning("fetch_zh_geo: 省 %s(%d) **没有任何区县要素**（源站该层级为空）",
                         pName, pAd)
        provinces.append(entry)
        print("   %-4d %-12s 区县 %4d 个" % (pAd, pName, len(entry["districts"])))

    payload = _payloadOf(provinces, "fetch_zh_geo.py _VERSION=%s" % _VERSION)
    return {"payload": payload, "elapsed": round(time.time() - startTime, 1),
            "provinceNum": len(provinces),
            "skipped": skipped, "emptyProvinces": empty,
            "districtNum": sum(len(p["districts"]) for p in provinces)}


def _payloadOf(provinces: list, generator: str) -> dict:
    """数据包外壳（两种构建路径共用，避免元字段两处各写一份）。"""
    return {
        "source": "DataV.GeoAtlas areas_v3 (geo.datav.aliyun.com)",
        "url": DATA_URL_BASE,
        "fetchedAt": misc.getTime(),
        "generator": generator,
        "level": "district",
        # ⚠️ 判定精度仍是 district；`withCity` 说明**名称**带市级（cn/ca）。
        #    placeNameZh 据此判断「这份数据能不能拼出省 · 市 · 区县」，
        #    老文件（没有这个字段）照样能读，只是退化成两级。
        "withCity": True,
        "coordDigits": COORD_DIGITS,
        "provinces": provinces,
    }


def _oneDistrict(pAdcode: int, pName: str, feature: dict,
                 cAdcode: int = 0, cName: str = "") -> dict:
    """一个区县要素 -> 数据文件里的一项。

    `cAdcode` / `cName` 是**所属地级市**的 adcode 与中文名：只用于拼显示名
    （「河南省 · 洛阳市 · 涧西区」），**不改变判定精度**。直辖市 / 港澳 /
    省直辖县级市没有独立地级市，留空，拼名时自动跳过。
    """
    props = feature.get("properties") or {}
    return {
        "adcode": int(props.get("adcode") or 0),
        "name": str(props.get("name") or ""),
        "pa": int(pAdcode),
        "pn": str(pName),
        "ca": int(cAdcode) if cName else None,
        "cn": str(cName),
        "g": _roundCoords((feature.get("geometry") or {}).get("coordinates") or []),
    }


def _readPayload(filePath: str) -> dict:
    """读已有数据文件（gzip 按扩展名判，不靠魔数）。"""
    if filePath.lower().endswith(".gz"):
        with gzip.open(filePath, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    with open(filePath, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _fetchCityMap(provinceAdcodes: list, limitProvince: int = 0) -> dict:
    """省级 adcode -> {市 adcode: 市名}。**只抓 34 个省级文件**。

    为什么市名要单独抓一遍：区县的 adcode 前 4 位就是所属地级市的编码，
    但「编码 -> 城市中文名」这张表只在省级文件里。多边形一个都不用重下。
    """
    result, count = {}, 0
    for pAd in provinceAdcodes:
        if limitProvince and count >= limitProvince:
            break
        cities = {}
        try:
            children = _featureOf(fetchGeoJson(pAd))
        except RuntimeError as e:
            _LOG.warning("fetch_zh_geo: 省 %d 市级名称拉取失败：%s" % (pAd, e))
            children = []
        for child in children:
            cAd = _adcodeOf(child)
            if not cAd or _levelOf(child) != "city":
                continue
            cities[cAd] = _nameOf(child)
        result[int(pAd)] = cities
        count += 1
        print("   %-4d 地级市 %3d 个" % (pAd, len(cities)))
    return result


def buildFromBase(baseFile: str, limitProvince: int = 0) -> dict:
    """复用已有数据文件的省/区县多边形，**只补市级名称**（约 34 次请求）。

    ⚠️ 为什么要有这条路：显示名要带市级，但区县边界（5.7MB、375 次请求）
       一点都没变。全量重抓既慢又把「本来没错的多边形」重下了一遍。
    """
    startTime = time.time()
    existing = _readPayload(baseFile)
    provinceList = existing.get("provinces") or []
    if not provinceList:
        raise RuntimeError("--base 文件里没有 provinces: %s" % baseFile)
    cityMap = _fetchCityMap([int(one.get("adcode") or 0) for one in provinceList],
                            limitProvince=limitProvince)
    provinces, empty = [], []
    for province in provinceList:
        pAd = int(province.get("adcode") or 0)
        pName = str(province.get("name") or "")
        cities = cityMap.get(pAd) or {}
        if not cities and (province.get("districts") or []) and \
                pName not in ("北京市", "天津市", "上海市", "重庆市",
                              "香港特别行政区", "澳门特别行政区"):
            # 抓取失败 / --limit-province 截断都会走到这里：**必须报出来**，
            # 否则产出的文件只是「悄悄少了一级市名」，看不出是漏抓。
            _LOG.warning("fetch_zh_geo: 省 %s(%d) 没有市级名称，其区县只能拼两级名",
                         pName, pAd)
            print("   ⚠️ %s 没拿到市级名称（区县只能拼两级名）" % pName)
        entry = {"adcode": pAd, "name": pName,
                 "polys": province.get("polys") or [],
                 "cities": [{"adcode": cAd, "name": cName}
                            for cAd, cName in sorted(cities.items())],
                 "districts": []}
        for one in province.get("districts") or []:
            dAd = int(one.get("adcode") or 0)
            # 区县 adcode 前 4 位 = 地级市编码；直辖市是 110100/120100… 这类
            # **不存在于 cities 表**的编码，于是 cName 查不到 -> cn 留空。
            cAd = (dAd // 100) * 100
            cName = cities.get(cAd, "")
            entry["districts"].append({
                "adcode": dAd, "name": str(one.get("name") or ""),
                "pa": int(one.get("pa") or pAd),
                "pn": str(one.get("pn") or pName),
                "ca": int(cAd) if cName else None,
                "cn": str(cName),
                "g": one.get("g") or [],
            })
        if not entry["districts"]:
            empty.append(pName)
        provinces.append(entry)
        print("   %-4d %-12s 地级市 %3d / 区县 %4d 个（其中带市名 %4d）"
              % (pAd, pName, len(entry["cities"]), len(entry["districts"]),
                 sum(1 for one in entry["districts"] if one["cn"])))

    payload = _payloadOf(provinces,
                         "fetch_zh_geo.py _VERSION=%s; base=%s"
                         % (_VERSION, os.path.basename(baseFile)))
    return {"payload": payload, "elapsed": round(time.time() - startTime, 1),
            "provinceNum": len(provinces),
            "skipped": [], "emptyProvinces": empty,
            "districtNum": sum(len(p["districts"]) for p in provinces)}



def writeOut(payload: dict, outFile: str) -> dict:
    """原子落盘：先写 .tmp 再 os.replace（磁盘上不许出现半个文件）。"""
    target = os.path.abspath(outFile)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmpFile = target + ".tmp"
    # ⚠️ 压缩级别取 9：这份文件是**一次性**产出、之后只读，
    #    多花几秒 CPU 换体积是纯赚（默认 6 差不多能省 8% 体积）。
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with gzip.open(tmpFile, "wt", encoding="utf-8", compresslevel=9) as out:
        out.write(raw)
    os.replace(tmpFile, target)
    return {"outFile": target, "rawBytes": len(raw.encode("utf-8")),
            "gzBytes": os.path.getsize(target)}


def measure(payload: dict) -> dict:
    """**只算体积不落盘**（dry-run 用）。在内存里压一遍，报真实 gzip 后的大小。

    为什么 dry-run 也要压一次：这份文件是**一次性产出**，
    「到底多大」是决定「要不要入库」的唯一依据。
    而凭原始 JSON 长度估 gzip 大小会差一倍，那个数字没法用来做决定。
    """
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9) as out:
        out.write(raw.encode("utf-8"))
    return {"outFile": os.path.abspath(DEFAULT_OUT),
            "rawBytes": len(raw.encode("utf-8")), "gzBytes": len(buf.getvalue())}


def main(argv=None) -> int:
    _fixConsole()
    parser = argparse.ArgumentParser(
        prog="fetch_zh_geo.py",
        description="抓取全国区县边界多边形，合并成一个压缩数据文件（地点中文名用）")
    parser.add_argument("--out", default=DEFAULT_OUT, help="输出文件（默认 %s）" % DEFAULT_OUT)
    parser.add_argument("--dry-run", action="store_true", help="只报不改（默认行为）")
    parser.add_argument("--apply", action="store_true", help="确认实跑（真正写文件）")
    parser.add_argument("--base", default="",
                        help="已有数据文件：复用其省/区县多边形，只补市级名称"
                             "（约 34 次请求，推荐）")
    parser.add_argument("--limit-province", type=int, default=0,
                        help="只抓前 N 个省（调试用；0 = 全部）")
    args = parser.parse_args(argv)
    dryRun = bool(args.dry_run) or not bool(args.apply)
    baseFile = str(args.base or "").strip()

    print("fetch_zh_geo _VERSION: %s" % _VERSION)
    print("数据源             : %s" % DATA_URL_BASE)
    print("精度               : level=district（第 %d 层），坐标 %d 位小数"
          % (MAX_LEVEL, COORD_DIGITS))
    if baseFile and not os.path.isfile(baseFile):
        parser.error("--base 指向的文件不存在: %s" % baseFile)
    print("")
    if baseFile:
        print("---- 复用 %s 的多边形，只补市级名称（约 34 次请求）----"
              % os.path.basename(baseFile))
        report = buildFromBase(baseFile, limitProvince=max(0, int(args.limit_province)))
    else:
        print("---- 抓取中（约 375 次请求，只在 --apply 时跑一次）----")
        report = build(limitProvince=max(0, int(args.limit_province)))
    payload = report["payload"]
    # ⚠️ dry-run **不写任何文件**（与 fix_placeholder_geo 同一纪律）：
    #   「改生产数据/落库文件必须显式 --apply」。体积照报，因为那是
    #   决定要不要入库的唯一依据，而 gzip 后的大小只能真压一遍才知道。
    size = measure(payload) if dryRun else writeOut(payload, args.out)

    cityNum = sum(len(p.get("cities") or []) for p in payload["provinces"])
    withCity = sum(1 for p in payload["provinces"]
                   for one in p.get("districts") or [] if one.get("cn"))
    print("\n---- 结果 ----")
    print("  省级 : %d 个%s" % (report["provinceNum"],
                              "（符合预期 %d）" % EXPECT_PROVINCE_NUM
                              if report["provinceNum"] == EXPECT_PROVINCE_NUM
                              else "（**预期 %d**）" % EXPECT_PROVINCE_NUM))
    print("  地级市 : %d 个" % cityNum)
    print("  区县 : %d 个（其中 %d 个带市级名称；直辖市/港澳/省直辖县级市无市名）"
          % (report["districtNum"], withCity))
    if report["skipped"]:
        print("  跳过 : %d 个伪 adcode（港澳下级，%s）"
              % (len(report["skipped"]), ", ".join(report["skipped"])))
    if report["emptyProvinces"]:
        print("  ⚠️ 无区县要素的省 : %s（该省点位只能给到省级中文，reason=insideProvince）"
              % ", ".join(report["emptyProvinces"]))
    print("  原始 : %.1f MB -> gzip %.1f MB" % (size["rawBytes"] / 1048576.0,
                                              size["gzBytes"] / 1048576.0))
    print("  文件 : %s" % size["outFile"])
    print("  耗时 : %.1f s" % report["elapsed"])

    if dryRun:
        print("\n[dry-run] 未写任何文件。确认无误后加 --apply 落库。")
    else:
        _LOG.info("fetch_zh_geo: 省级 %d / 区县 %d -> %s（%.1f MB -> %.1f MB）",
                  report["provinceNum"], report["districtNum"],
                  size["outFile"], size["rawBytes"] / 1048576.0,
                  size["gzBytes"] / 1048576.0)
        print("\n已落库。下一步：把 basicSettings.PLACE_AMAP_GEO_FILE 指向该文件。")
    return 0 if report["provinceNum"] == EXPECT_PROVINCE_NUM else 1


if __name__ == "__main__":
    sys.exit(main())

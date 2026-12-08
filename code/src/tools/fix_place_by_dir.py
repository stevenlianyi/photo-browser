#! /usr/bin/env python3
#encoding: utf-8

#Filename: fix_place_by_dir.py
#Description: 按目录批量人工修正地点（pb_photo.placeNameOverride）—— 一次性脚本
#
# 为什么会有这个脚本（R12 只做了单张，现实中有一整类的"整个目录都在同一个地方"）
# ------------------------------------------------------------------------------
#   R12 的 PlaceFixDialog 是**单张**修正（用户明确不做批量界面）。但
#   `2011/201101/aus/` 是 2011 年 1 月澳大利亚之行的照片（people / view / wds
#   三个子目录、1177 张）：没有 GPS，目录名 `aus` 又是英文缩写、地点判据
#   （DIR_PLACE_PATTERN）不认 ⇒ 地点维度上一直是"无地点"。用户已用弹窗手工
#   修过 18 张（placeNameOverride = '澳大利亚'，pb_place 里对应行
#   nameSource='manual'、photoCount=18），剩下的用这个脚本一次修完。
#
# 口径（与 placeFix.applyFix 逐条对齐，**别在这里另写一套**）
# ---------------------------------------------------------
#   ① 只写 pb_photo.placeNameOverride 一列 + modifyYMDHMS；不改 placeName /
#      placeNameDir / lat / lon / 任何识别事实（DR-52：修正完全可逆）；
#   ② 目标名走 placeFix.validateName（行政区规范名归一，与弹窗同一个入口）；
#   ③ 写完后**立刻** placeStore.rebuildPlaces() 一次 —— pb_place.photoCount
#      是派生缓存，不 rebuild 就会出现"照片详情说澳大利亚、地点列表说 0 张"
#      （接口 200、两处各自自洽的那种最难查的矛盾）；
#   ④ 本次**新建**的地点行标 nameSource='manual'（DR-53）—— 否则下一次
#      rebuildNameZh 会按坐标把用户输入的名字覆盖掉，而数据层完全正常；
#   ⑤ 不落 pb_review_log（地点修正不改变识别事实，与 DR-43 旋转同口径）。
#
# ⚠️ 与 applyFix 的两个刻意差异
# -----------------------------
#   · **批量一次事务、只 rebuild 一次**：applyFix 每张 rebuild 是因为单张交互
#     要"提交后立刻正确"；这里 1000+ 张若每张 rebuild，36k 行的 GROUP BY
#     要跑 1000 遍（单次 50–74ms ⇒ 一两分钟纯浪费）。
#   · **已有不同修正值的行默认跳过**（--force 才覆盖）：弹窗里的每个值都是
#     用户一张张显式点的，批量脚本不该静默改写另一个手工值。
#
# 安全纪律（与 fix_placeholder_geo / place_cli 相同）
# ------------------------------------------------
#   · 缺省 **dry-run**（只报不改），--apply 才写库；
#   · photo 目录只读（本脚本根本不碰文件）；
#   · 幂等：override 已是目标值的行跳过不写，重复跑无副作用；
#   · 全部写入包在**一个事务**里：要么全改，要么全不改；
#   · 不改行数：只 UPDATE，不 INSERT / DELETE。
#
# 用法
# ----
#   python code\src\tools\fix_place_by_dir.py --dry-run
#   python code\src\tools\fix_place_by_dir.py --apply
#   python code\src\tools\fix_place_by_dir.py --dir 2011/201102/ --place 澳大利亚 --dry-run
#   python code\src\tools\fix_place_by_dir.py --db d:\tmp\copy.db --dry-run
#   python code\src\tools\fix_place_by_dir.py --dir 2013美国游/ --place 美国 --only-no-place --apply
#
# 硬约束：只改数据库里的列；photo 目录只读（本脚本根本不碰文件）。

import argparse
import os
import sys
import time

_HERE_DIR = os.path.dirname(os.path.abspath(__file__))              # .../src/tools
_SRC_DIR = os.path.dirname(_HERE_DIR)                               # .../src
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from common import globalDefinition as comGD                        # noqa: E402
from common import miscCommon as misc                              # noqa: E402
from database import queryCommon as query                          # noqa: E402
from database.auto_generated import sqliteCommon as sqliteCommon   # noqa: E402

from processor.place import placeFix as placeFix                   # noqa: E402
from processor.place import placeStore as placeStore               # noqa: E402

_VERSION = "20261017"

_LOG = misc.setLogNew("fixPlaceByDir", "fixplacebydir.log")

#: 清单样例打印条数（只看前几条就够判断口径对不对）
_SAMPLE_NUM: int = 8


def _fixConsole() -> None:
    """Windows 控制台默认 GBK，打印中文/路径会 UnicodeEncodeError"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _normDirPrefix(text: str) -> str:
    """目录参数 -> relPath 前缀（统一 `/` 分隔、去开头斜杠、补结尾斜杠）。

    ⚠️ 结尾斜杠必须补：`2011/201101/aus` 不加斜杠会连 `ausxxx/` 一起命中，
       而这种前缀漂移**不报错**，只会多改几张照片。
    """
    text = str(text or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    if not text:
        raise ValueError("--dir 不能为空")
    if not text.endswith("/"):
        text += "/"
    return text


def _likePattern(prefix: str) -> str:
    """前缀 -> LIKE 模式（转义 `%` / `_` / `\\`，与 SQL 里的 ESCAPE 配对）。

    ⚠️ 不转义 `_` 的后果：`2016_05_01_三亚` 这类目录名里的下划线在 LIKE 里
       是**任意单字符**通配符 —— 会多命中一批名字相近的目录，且不报错。
    """
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"


def scan(dirPrefix: str, dbFile: str) -> dict:
    """扫一遍库，算出「谁该被改」。**不写任何一行。**

    走 query.selectList（占位符 %s，值一律绑定，不拼 SQL）—— relPath 前缀
    匹配没有对应的生成层 query（生成层的 query 只支持等值过滤），与
    placeFix._photoCountOfKeys 同一条路。

    delFlag 不限（含软删行）：applyFix 修正一张已软删的照片同样不 404
    （_photoRow 用 delFlag="*"）—— 软删只是不显示，"这张在澳大利亚"仍是事实。
    """
    if dbFile:
        sqliteCommon.dbHandle(dbFile)             # DR-10：必须显式才切库
    rows = query.selectList(
        "SELECT photoCode, relPath, placeName, placeNameDir, placeNameOverride,"
        " delFlag FROM pb_photo WHERE relPath LIKE %s ESCAPE '\\' ORDER BY recID",
        (_likePattern(dirPrefix),))
    return {"rows": rows, "dbFile": sqliteCommon.dbFilePath()}


def _placeRowOf(placeKey: str) -> dict:
    """目标地点在 pb_place 里的行（含软删；没有则返回 {}）。"""
    code = placeStore.makePlaceCode(str(placeKey or ""))
    if not code:
        return {}
    found = sqliteCommon.query_pb_place("pb_place", placeCode=code, delFlag="*")
    return found[0] if found else {}


def _writeOverride(photoCode: str, value: str, now: str) -> int:
    """写一张照片的 placeNameOverride（与 placeFix._writeOverride 同一写法）。

    ⚠️ 必须走 updateTableGeneral：它是纯 UPDATE，值原样进参数元组。
       走 upsert 的话 normalizeDataSet 会把整批为空的列丢掉（那是"恢复自动"
       写 NULL 的坑）；本脚本写的恒为非空字符串，但两处口径保持一致更重要。
    """
    rtn = sqliteCommon.updateTableGeneral(
        "pb_photo", "photoCode = %s", (str(photoCode),),
        {"placeNameOverride": value, "modifyYMDHMS": now})
    if rtn == -2:                        # sqliteHandle.RET_ERROR
        raise RuntimeError("pb_photo.placeNameOverride 写入失败: %s"
                           % sqliteCommon.dbHandle().lastErrMsg)
    if rtn is not None and rtn < 0:
        raise RuntimeError("pb_photo.placeNameOverride 写入返回 %r" % (rtn,))
    return rtn


def main(argv=None) -> int:
    _fixConsole()
    parser = argparse.ArgumentParser(
        prog="fix_place_by_dir.py",
        description="按目录批量人工修正地点（pb_photo.placeNameOverride + 全量 rebuild）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__)
    parser.add_argument("--dir", default="2011/201101/aus/", dest="dirPrefix",
                        help="照片目录（相对 photo 根的 relPath 前缀，默认 2011/201101/aus/）")
    parser.add_argument("--place", default="澳大利亚",
                        help="目标地点名（默认 澳大利亚；走 placeFix.validateName 归一）")
    parser.add_argument("--db", default="", help="库文件（缺省正式库）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只报不改（默认行为）")
    parser.add_argument("--apply", action="store_true",
                        help="确认实跑（真正写库 + rebuild）")
    parser.add_argument("--force", action="store_true",
                        help="覆盖**已有不同修正值**的行（缺省跳过，绝不静默改别的手工值）")
    parser.add_argument("--only-no-place", action="store_true", dest="onlyNoPlace",
                        help="只改当前**没有任何地点线索**的行（placeNameDir 与 placeName 都为空）；"
                             "已有目录名/GPS 地点的行保持原样（如 2013美国游 只补 128 张无地点的，"
                             "华盛顿/纽约等 546 张不动）")
    parser.add_argument("--restore-auto", action="store_true", dest="restoreAuto",
                        help="反向操作：把范围内 override=目标值、**但有目录名/GPS 地点线索**的行"
                             "清回 NULL（恢复自动地点）—— 用于把「批量为全目录」的误操作收窄成"
                             "--only-no-place 的最终状态")
    parser.add_argument("--sample", type=int, default=_SAMPLE_NUM,
                        help="清单样例打印条数（默认 %d）" % _SAMPLE_NUM)
    args = parser.parse_args(argv)
    # 默认只报不改：改生产数据必须显式 --apply
    dryRun = bool(args.dry_run) or not bool(args.apply)
    onlyNoPlace = bool(args.onlyNoPlace)
    restoreAuto = bool(args.restoreAuto)

    try:
        dirPrefix = _normDirPrefix(args.dirPrefix)
    except ValueError as err:
        print("[Error] %s" % err)
        return 2
    # 目标名与弹窗同一个入口（行政区规范名归一；'澳大利亚' 不在数据集里，原样返回）
    target = placeFix.validateName(args.place)
    if not target:
        print("[Error] 目标地点名为空（要清除修正请用界面的「恢复自动」，本脚本不批量为空）")
        return 2

    print("fix_place_by_dir _VERSION: %s" % _VERSION)
    print("placeFix._VERSION       : %s" % placeFix._VERSION)
    print("placeStore._VERSION     : %s" % placeStore._VERSION)
    print("目录前缀                : %r（LIKE %r ESCAPE）"
          % (dirPrefix, _likePattern(dirPrefix)))
    print("目标地点                : %r（写入 pb_photo.placeNameOverride）" % target)

    report = scan(dirPrefix, args.db or None)
    rows = report["rows"]
    toFix, alreadyOk, conflicts, hasAuto, deleted = [], [], [], [], 0
    for one in rows:
        override = str(one.get("placeNameOverride") or "").strip()
        if str(one.get("delFlag") or "") != comGD.DEL_FLAG_NO:
            deleted += 1
        if override == target:
            alreadyOk.append(one)
        elif override:
            conflicts.append(one)          # 有**别的**手工修正值：默认不碰
        elif onlyNoPlace and (str(one.get("placeNameDir") or "").strip()
                              or str(one.get("placeName") or "").strip()):
            hasAuto.append(one)            # 有目录名/GPS 地点：--only-no-place 时保持原样
        else:
            toFix.append(one)

    print("库                      : %s" % report["dbFile"])
    print("\n---- 盘点（pb_photo，delFlag 不限）----")
    print("  目录内照片总行数      : %d（其中软删 %d）" % (len(rows), deleted))
    print("  已是 %-12s     : %d 行（跳过不写，幂等）" % (target, len(alreadyOk)))
    print("  有待修正（override空%s）: %d 行"
          % ("且无任何地点" if onlyNoPlace else "", len(toFix)))
    print("  有**别的**修正值      : %d 行%s"
          % (len(conflicts), "（--force 才覆盖）" if conflicts else ""))
    if hasAuto:
        print("  已有目录名/GPS 地点    : %d 行（--only-no-place：保持原样，不改）"
              % len(hasAuto))
    if toFix:
        print("  样例 relPath：")
        for one in toFix[:max(0, args.sample)]:
            print("    %s" % str(one.get("relPath") or "")[:78])
    if conflicts:
        print("  ⚠️ 冲突样例（库里已有不同手工值，默认跳过）：")
        for one in conflicts[:max(0, args.sample)]:
            print("    %-58s override=%r"
                  % (str(one.get("relPath") or "")[:58], one.get("placeNameOverride")))
    if args.force and conflicts:
        print("  [--force] %d 行冲突值将被改写为 %r" % (len(conflicts), target))
        toFix.extend(conflicts)

    # ---- --restore-auto：误把全目录批量为目标值的行，有地点线索的清回自动 ----
    # ⚠️ 只清「override == 目标值 且 有目录名/GPS 地点线索」的行：前者保证不动
    #    别的手工值，后者保证清完之后那张照片**有地方去**（回落到 placeNameDir）。
    restoreList = []
    if restoreAuto:
        restoreList = [one for one in alreadyOk
                       if str(one.get("placeNameDir") or "").strip()
                       or str(one.get("placeName") or "").strip()]
        print("  将恢复自动（清回NULL）: %d 行（override=%r 且有目录名/GPS 地点）"
              % (len(restoreList), target))
        print("    样例（将回到各自的地点）：")
        for one in restoreList[:max(0, args.sample)]:
            print("    %-56s -> %s"
                  % (str(one.get("relPath") or "")[:56],
                     one.get("placeNameDir") or one.get("placeName")))

    # ---- 目标地点行的"改之前"状态（决定④要不要标 manual，以及前后张数对照）----
    placeBefore = _placeRowOf(target)
    placeExisted = bool(placeBefore)

    if dryRun:
        print("\n[dry-run] 未做任何修改。确认无误后加 --apply 实跑。")
        if toFix:
            print("          将写 %d 行 placeNameOverride=%r，然后 rebuildPlaces() 一次。"
                  % (len(toFix), target))
        if restoreList:
            print("          将把 %d 行 override 清回 NULL（恢复自动地点），然后 rebuildPlaces() 一次。"
                  % len(restoreList))
        return 0

    if not toFix and not restoreList:
        print("\n无需修正（目标目录的照片早已全部是 %r）。" % target)
        return 0

    # ---- ① 写 override（一个事务包住全部行：要么全改，要么全不改）----
    # 计划 = 待修正行写目标值 + 恢复自动行写 NULL（None 经 updateTableGeneral
    # 原样绑定成 SQL NULL，见 placeFix._writeOverride 对 upsert 会丢 None 的警告）。
    now = misc.getTime()
    started = time.time()
    db = sqliteCommon.dbHandle()
    plan = [(str(one.get("photoCode") or ""), target) for one in toFix]
    plan += [(str(one.get("photoCode") or ""), None) for one in restoreList]
    written = restored = 0
    with db.transaction():
        for code, value in plan:
            _writeOverride(code, value, now)
            if value is None:
                restored += 1
            else:
                written += 1
            if (written + restored) % 200 == 0:
                print("  已处理 %d/%d 行" % (written + restored, len(plan)))
    print("  已写 %d 行 %r / 恢复自动 %d 行（用时 %.2fs）"
          % (written, target, restored, time.time() - started))

    # ---- ② 立刻全量复算地点字典（与 applyFix 同一步；批量只做一次）----
    started = time.time()
    info = placeStore.rebuildPlaces(dbFile=args.db or None)
    print("\n② rebuildPlaces：地点数 %d（新建 %d / 更新 %d）｜进字典照片 %d｜未命名 %d"
          % (info["placeCount"], info["created"], info["updated"],
             info["total"], info["unnamed"]))
    print("   归零 %d 行（手工行拒绝归零 %d 行）｜用时 %d ms"
          % (info["zeroed"], info["manualZeroSkipped"],
             int(round((time.time() - started) * 1000))))
    if info["orphanCount"]:
        print("   ⚠️ 孤儿 nameZh %d 条（photoCount=0 但中文名非空）—— 请人工确认："
              % info["orphanCount"])
        for one in info["orphans"]:
            print("      %-32s %-24s nameZh=%s"
                  % (str(one.get("placeCode") or "")[:32],
                     str(one.get("placeName") or "")[:24],
                     str(one.get("nameZh") or "-")))
    else:
        print("   孤儿 nameZh：0 条")

    # ---- ③ 本次新建的地点行标 nameSource='manual'（DR-53；只标新建，已有行不碰）----
    # ⚠️ 必须在 rebuild **之后**：那一行是 rebuild 刚创建出来的。
    #    已有行一律不碰（它可能已经有人工名，或该由地理数据集命名）——
    #    判据 = 改之前 exists=False，与 applyFix ③ 同一条规则。
    namedManual = False
    if not placeExisted:
        namedManual = placeFix._markManualNamed(target)
        print("\n③ 新建地点行已标 nameSource='manual'：%s"
              % ("是" if namedManual else "否（见警告）"))
    else:
        print("\n③ 目标地点行改之前已存在（nameSource=%r），不碰它的 nameZh/nameSource"
              % (placeBefore.get("nameSource") or None))

    # ---- ④ 前后对照（行数不变 + 目标地点张数变化）----
    after = scan(dirPrefix, args.db or None)
    afterOk = len([one for one in after["rows"]
                   if str(one.get("placeNameOverride") or "").strip() == target])
    placeAfter = _placeRowOf(target)
    print("\n---- 实跑后对照 ----")
    print("  pb_photo 目录内行数   : %d（改前 %d -> %s）"
          % (len(after["rows"]), len(rows),
             "不变 ✅" if len(after["rows"]) == len(rows) else "**变了，有问题**"))
    print("  override=%r 的行数 : %d（改前 %d）"
          % (target, afterOk, len(alreadyOk)))
    if restored:
        print("  已恢复自动（NULL）    : %d 行（回落到各自目录名地点）" % restored)
    print("  pb_place[%r] photoCount：%s -> %s（nameSource=%r）"
          % (target, placeBefore.get("photoCount"), placeAfter.get("photoCount"),
             placeAfter.get("nameSource") or None))

    _LOG.info("按目录修正地点: dir=%r place=%r 写 %d 行 / 恢复自动 %d 行"
              "（跳过已有 %d / 冲突 %d）；"
              "rebuild created=%d updated=%d zeroed=%d placeCount=%d；"
              "photoCount %s -> %s；新建行标 manual=%s",
              dirPrefix, target, written, restored, len(alreadyOk), len(conflicts),
              info["created"], info["updated"], info["zeroed"], info["placeCount"],
              placeBefore.get("photoCount"), placeAfter.get("photoCount"),
              namedManual)
    return 0 if len(after["rows"]) == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())

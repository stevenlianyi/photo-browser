#! /usr/bin/env python3
#encoding: utf-8

#Filename: fix_oldphoto_shotyear.py
#Description: 仅作用 brqPhoto/oldPhoto 的年份回填（DR-42 / DR-22）
#
# 背景
# -----
#   `D:\PhotoLib\photo\brqPhoto\oldPhoto\<年>\*.jpg` 是老照片翻拍/扫描件，
#   子目录名就是真实拍摄年（1955/1965/1975/1985/1995）。库里这些照片的
#   shotYear 被兜底成 2026（文件名/ mtime 推的垃圾值），shotYearOverride 为空。
#
# 本工具与 backfill_shotyear_from_dir.py 的区别
# --------------------------------------------
#   · **只处理 oldPhoto 这一处**，绝不波及库里其它年份目录；
#   · **每张照片都改**（无视 EXIF 有无——这些图 takenAt 本就是空）；
#   · 复用 backfill.applyBackfill 的 DR-22 硬顺序联动：
#       写 shotYearOverride -> rebucket.rebucketPhoto 重刷年代档
#       -> centroid.recomputePerson 重算涉及人物的识别质心 -> 留 BUCKET_FIX 日志。
#
# 默认只读（dry-run），确认后加 --yes 实跑。

import argparse
import os
import shutil
import sys
import time

_HERE_DIR = os.path.dirname(os.path.abspath(__file__))          # .../src/tools
_SRC_DIR = os.path.dirname(_HERE_DIR)                           # .../src
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from common import miscCommon as misc                                # noqa: E402
from common import paths as paths                                    # noqa: E402
from config import basicSettings as basicSettings                    # noqa: E402
from database.auto_generated import sqliteCommon                     # noqa: E402
from engine.match import bucket as bucket                            # noqa: E402
from tools.backfill_shotyear_from_dir import (                         # noqa: E402
    applyBackfill, yearDirOf, _intOrNone,
)

_VERSION = "20261020"

# oldPhoto 在 photo 根之下的相对前缀（relPath 即相对 photo 根）
OLD_PHOTO_PREFIX: str = "brqPhoto/oldPhoto/"

_LOG = misc.setLogNew("fixOldPhotoShotYear", "fix_oldphoto_shotyear.log")


def _fixConsole() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def collect(minYear: int, maxYear: int) -> dict:
    """选出 oldPhoto 下、目录年落在 [minYear, maxYear] 内、且当前 override
    不等于目录年的照片，作为待修改清单。**纯读**。"""
    db = sqliteCommon.dbHandle()
    db.executeRead(
        "SELECT photoCode, relPath, shotYear, shotYearOverride "
        "FROM pb_photo "
        "WHERE relPath LIKE %s AND (delFlag IS NULL OR delFlag <> '1') "
        "ORDER BY relPath",
        (OLD_PHOTO_PREFIX + "%",))
    rows = db.fetchAll()

    changes = []
    byYear = {}
    skipped = []
    for row in rows:
        photoCode = row["photoCode"]
        relPath = row["relPath"]
        shotYear = row["shotYear"]
        override = row["shotYearOverride"]
        dirYear, _idx = yearDirOf(relPath, minYear, maxYear)
        if dirYear is None:
            skipped.append((relPath, "noYearDir"))
            continue
        cur_override = _intOrNone(override)
        if cur_override == dirYear:
            skipped.append((relPath, "already"))
            continue
        changes.append({
            "photoCode": photoCode, "relPath": relPath,
            "shotYear": _intOrNone(shotYear), "currentOverride": cur_override,
            "dirYear": dirYear, "newYear": dirYear,
            "effectiveYear": cur_override if cur_override is not None
            else _intOrNone(shotYear),
            "takenAt": None, "exifRaw": None, "action": "change",
            "reason": "", "note": "", "oldYear": cur_override,
        })
        byYear[dirYear] = byYear.get(dirYear, 0) + 1
    return {"changes": changes, "byYear": byYear, "skipped": skipped,
            "scanned": len(rows)}


def _backup(dbFile: str) -> str:
    """wal_checkpoint(TRUNCATE) 后复制主库文件，返回备份路径。"""
    db = sqliteCommon.dbHandle()
    try:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.commit()
    except Exception as e:                                       # 非致命
        _LOG.warning("wal_checkpoint 失败（继续备份主文件）: %s" % e)
    ts = misc.getTime().replace(":", "").replace("-", "")
    bak = "%s.fixoldphoto_%s.bak" % (dbFile, ts)
    shutil.copyfile(dbFile, bak)
    # 一并备份可能同存的 -wal / -shm（若有，便于整体还原）
    for suf in ("-wal", "-shm"):
        src = dbFile + suf
        if os.path.isfile(src):
            shutil.copyfile(src, bak + suf)
    _LOG.info("已备份: %s", bak)
    return bak


def main(argv=None) -> int:
    _fixConsole()
    ap = argparse.ArgumentParser(
        description="按 oldPhoto 子目录年回填 pb_photo.shotYearOverride（仅 oldPhoto）")
    ap.add_argument("--root", default=None, help="原图根（仅用于信息展示，本工具不读文件头）")
    ap.add_argument("--db", default=None, help="库文件（缺省 paths.db_file()）")
    ap.add_argument("--min-year", type=int, default=1950,
                    help="oldPhoto 目录年下界（缺省 1950，覆盖 1955..1995）")
    ap.add_argument("--max-year", type=int, default=2000,
                    help="oldPhoto 目录年上界（缺省 2000）")
    ap.add_argument("--limit", type=int, default=0, help="最多处理 N 张（试跑）")
    ap.add_argument("--no-backup", action="store_true", help="实跑前不备份库")
    ap.add_argument("--no-recompute", action="store_true", help="只写 override+刷桶，不重算质心")
    ap.add_argument("--no-report", action="store_true", help="不写报告文件")
    ap.add_argument("--yes", action="store_true", help="确认实跑（改生产数据必须显式给）")
    ap.add_argument("--quiet", action="store_true", help="少打印")
    args = ap.parse_args(argv if argv is not None else sys.argv[1:])

    apply = bool(args.yes)
    minYear = bucket.validShotYear(args.min_year)
    maxYear = bucket.validShotYear(args.max_year)
    if minYear is None or maxYear is None or minYear > maxYear:
        print("[Error] 年份范围非法：%s..%s" % (args.min_year, args.max_year),
              file=sys.stderr)
        return 2

    dbFile = os.path.abspath(args.db or paths.db_file())
    if not os.path.isfile(dbFile):
        print("[Error] 库文件不存在: %s" % dbFile, file=sys.stderr)
        return 1
    sqliteCommon.dbHandle(dbFile)
    if not sqliteCommon.chkTableExist("pb_photo"):
        print("[Error] 库里没有 pb_photo 表", file=sys.stderr)
        return 1

    photoRoot = os.path.abspath(args.root or paths.photo_dir())
    print("fix_oldphoto_shotyear.py _VERSION: %s" % _VERSION)
    print("库        : %s" % dbFile)
    print("作用范围  : %s 下、目录年 %d..%d" % (OLD_PHOTO_PREFIX, minYear, maxYear))
    print("模式      : %s" % ("APPLY（会写库）" if apply else "DRY-RUN（只读）"))

    result = collect(minYear, maxYear)
    changes = result["changes"]
    if args.limit and args.limit > 0:
        changes = changes[:args.limit]

    print("")
    print("扫描 oldPhoto 照片 : %d 张" % result["scanned"])
    print("待修改            : %d 张" % len(changes))
    for y in sorted(result["byYear"]):
        print("   %d 年 : %d 张" % (y, result["byYear"][y]))
    if result["skipped"]:
        from collections import Counter
        cc = Counter(r[1] for r in result["skipped"])
        print("跳过（无年份目录/已一致）: %d 张 %s" % (len(result["skipped"]), dict(cc)))

    applied = None
    if apply and changes:
        if not args.no_backup:
            bak = _backup(dbFile)
            print("备份      : %s" % bak)
        print("\n开始写库：%d 张 override -> 重刷年代档 -> 重算质心 -> 写日志 ..."
              % len(changes))
        applied = applyBackfill(changes, recompute=not args.no_recompute)
    elif apply:
        print("\n没有需要修改的照片，未写库。")

    if applied:
        print("")
        print("---- 落库联动 ----")
        print("  写 override   : %d 张（失败 %d）"
              % (applied.get("written", 0), len(applied.get("writeFailed") or [])))
        print("  重刷人脸      : %d 张（改桶 %d）"
              % (applied.get("rebucketed", 0), applied.get("bucketsChanged", 0)))
        print("  重算质心      : %d 人 / %d 个桶（无脸照片 %d 张）"
              % (applied.get("persons", 0), applied.get("centroids", 0),
                 applied.get("noFaces", 0)))
        print("  日志          : %d 条（BUCKET_FIX，可撤销）"
              % applied.get("logs", 0))
        print("  耗时          : %.2fs" % applied.get("elapsed", 0.0))
        for warn in applied.get("warnings") or []:
            print("  ⚠ %s" % warn)

    if not args.no_report:
        _CODE_DIR = os.path.dirname(_SRC_DIR)
        reportPath = os.path.join(_CODE_DIR, "log",
                                  "fix_oldphoto_shotyear_%s.txt" % misc.getTime())
        os.makedirs(os.path.dirname(reportPath), exist_ok=True)
        _writeReport(reportPath, dbFile, photoRoot, minYear, maxYear,
                     apply, result, applied)
        print("报告      : %s" % reportPath)

    return 0


def _writeReport(reportPath, dbFile, photoRoot, minYear, maxYear, apply,
                 result, applied) -> None:
    lines = []
    add = lines.append
    add("=" * 80)
    add("oldPhoto 年份回填报告")
    add("=" * 80)
    add("版本      : %s" % _VERSION)
    add("时间      : %s" % misc.getTime())
    add("库        : %s" % dbFile)
    add("范围      : %s  目录年 %d..%d" % (OLD_PHOTO_PREFIX, minYear, maxYear))
    add("模式      : %s" % ("APPLY" if apply else "DRY-RUN"))
    add("")
    add("扫描 oldPhoto 照片 : %d 张" % result["scanned"])
    add("待修改            : %d 张" % len(result["changes"]))
    for y in sorted(result["byYear"]):
        add("   %d 年 : %d 张" % (y, result["byYear"][y]))
    if result["skipped"]:
        add("跳过（无年份目录/已一致）: %d 张" % len(result["skipped"]))
    if applied:
        add("")
        add("---- 落库联动 ----")
        add("  写 override   : %d 张（失败 %d）"
            % (applied.get("written", 0), len(applied.get("writeFailed") or [])))
        add("  重刷人脸      : %d 张（改桶 %d）"
            % (applied.get("rebucketed", 0), applied.get("bucketsChanged", 0)))
        add("  重算质心      : %d 人 / %d 个桶"
            % (applied.get("persons", 0), applied.get("centroids", 0)))
        add("  日志          : %d 条" % applied.get("logs", 0))
    changed = result["changes"]
    add("")
    add("---- 待修改/已修改明细（%d 张）----" % len(changed))
    add("%-34s\t%-6s\t%-8s\t%-8s\t%s"
        % ("photoCode", "目录年", "原override", "原shotYear", "relPath"))
    for one in changed:
        add("%-34s\t%-6s\t%-8s\t%-8s\t%s"
            % (one["photoCode"], one["dirYear"],
               "(空)" if one["currentOverride"] is None else one["currentOverride"],
               "(空)" if one["shotYear"] is None else one["shotYear"],
               one["relPath"]))
    text = "\n".join(lines) + "\n"
    with open(reportPath, "w", encoding="utf-8", errors="replace") as h:
        h.write(text)


if __name__ == "__main__":
    sys.exit(main())

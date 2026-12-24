#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
框条档案索引生成器（多档案版）
==============================
按下面的 ARCHIVES 配置逐个扫描 NAS 目录，各生成一个索引 json，供看板
「档案检索」工具的各子档案做模糊搜索。

用法：
    python3 build_frame_index.py                  # 按 ARCHIVES 全量建档（跳过未挂载/不存在的根目录）
    python3 build_frame_index.py --archive zlk    # 只建某个档案（用 ARCHIVES 里的 id）
    python3 build_frame_index.py --root /path --out /tmp/x.json   # 临时单目录扫描（调试用）
    python3 build_frame_index.py --dry            # 只统计不写文件

新增子档案：在 ARCHIVES 里加一行（id/name/root/out），再在看板 index.html 的
FS_ARCHIVES 里加对应一行即可；文件夹放入文件后下次运行自动建档。

数据结构（刻意做紧凑，10 万条也能秒开）：
    {
      v, gen, root, total,
      dirs: ["", "0-贴纸库", "0-贴纸库/xxx", ...],   # 目录字典，文件里只存下标
      f: [[dirIdx, "文件名.jpg", 字节数, 天偏移], ...] # 天偏移 = 距 2020-01-01 的天数
    }
"""
import os
import sys
import json
import time
import argparse
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

BASE = "/Volumes/英科再生2/MARKETING/14.市场部内部文件"
# 展会资料不在「14.市场部内部文件」下，单独一条根（见 build_one 对 multi 的处理）
EXPO_BASE = "/Volumes/英科再生2/MARKETING/10.展会推广"

# 档案注册表：id 要和看板 FS_ARCHIVES 里的 id 一致；root 不存在时自动跳过（不报错）
# multi = 多个子目录合并扫描：这里展会只收 2022~2027 年，用 6 个「<年>年展会」子目录。
ARCHIVES = [
    {"id": "zlk",  "name": "框条新品资料库", "root": BASE + "/框条新品资料库", "out": "frame-index.json"},
    {"id": "ztk",  "name": "框条总图库",     "root": BASE + "/框条段样总图/框条总图(上海+山东)", "out": "gallery-index.json"},
    {"id": "zhjs", "name": "展会资料检索",   "root": EXPO_BASE, "out": "expo-index.json",
     "multi": ["2022年展会", "2023年展会", "2024年展会", "2025年展会", "2026年展会", "2027年展会"]},
    {"id": "dhly", "name": "框条大货留样",   "root": BASE + "/框条大货新品留样", "out": "sample-index.json"},
]

# mtime 用「距 2020-01-01 的天数」存，比 10 位时间戳省一半字节
EPOCH = datetime(2020, 1, 1).timestamp()

# 这些是系统/缩略图垃圾，不进档案
SKIP_NAMES = {".DS_Store", "Thumbs.db", "._.DS_Store", "desktop.ini", "Icon\r"}
SKIP_PREFIX = ("._", "~$")
# RAW 相机原始格式，体积大、浏览器不能直接预览/下载意义不大，排除（用户指定 2026-12-24）
SKIP_EXT = {".cr2", ".arw", ".nef"}


def scan(root, subdirs=None):
    """遍历目录树，返回 (dirs 列表, 文件条目列表, 文件数)。

    subdirs=None：扫整棵 root。
    subdirs=[...]：只扫 root 下这几个子目录，并把「子目录名」作为相对路径前缀拼进 dirs，
      这样下载时能正确拼回 root/<子目录>/... 的磁盘路径。

    性能说明（2026-12-24）：NAS(SMB) 上逐文件 os.stat 每个约 11ms（网络往返），
    7 万文件串行要 10+ 分钟。这里两阶段：先纯遍历收集 (dirIdx, filename, fullpath)，
    再用线程池并发 stat（IO 密集，16 线程能把首轮缩到 ~1 分钟内）。
    """
    dir_index = {}
    dirs = []
    n = 0

    def dir_id(rel):
        if rel in dir_index:
            return dir_index[rel]
        dir_index[rel] = len(dirs)
        dirs.append(rel)
        return dir_index[rel]

    # 阶段一：纯遍历，只收集目录映射和文件路径（不做 stat）
    pending = []   # (dirIdx, filename, fullpath)
    for top, prefix in ([(_t, _p) for _t, _p in
                         ([(os.path.join(root, sd), sd) for sd in subdirs] if subdirs
                          else [(root, "")])]):
        if not os.path.isdir(top):
            continue
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames.sort()
            rel_dir = os.path.relpath(dirpath, top)
            rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
            key = (prefix + "/" + rel_dir).strip("/") if prefix else rel_dir
            d_id = dir_id(key)
            for fn in filenames:
                if fn in SKIP_NAMES or fn.startswith(SKIP_PREFIX):
                    continue
                if os.path.splitext(fn)[1].lower() in SKIP_EXT:
                    continue
                pending.append((d_id, fn, os.path.join(dirpath, fn)))

    # 阶段二：并发 stat（IO 密集）
    def stat_one(item):
        d_id, fn, full = item
        try:
            st = os.stat(full)
            return (d_id, fn, st.st_size, int((st.st_mtime - EPOCH) // 86400))
        except OSError:
            return (d_id, fn, 0, 0)

    files = [list(x) for x in pending]
    if pending:
        with ThreadPoolExecutor(max_workers=16) as ex:
            files = [list(x) for x in ex.map(stat_one, pending)]
    n = len(files)
    return dirs, files, n


def build_one(arch, out_path, dry=False):
    """扫一个档案并写索引；返回结果 dict（ok/total/...）"""
    root = arch["root"]
    t0 = time.time()
    if not os.path.isdir(root):
        return {"id": arch["id"], "name": arch["name"], "ok": False,
                "skip": "根目录不存在（未挂载或尚未创建）", "root": root}
    dirs, files, total = scan(root, arch.get("multi"))
    secs = round(time.time() - t0, 1)

    payload = {
        "v": 1,
        "gen": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "root": root,
        "epoch": int(EPOCH),   # 天数的基准（2020-01-01 本地时间戳），浏览器靠它还原日期
        "total": total,
        "dirs": dirs,
        "f": files,
    }
    if dry:
        return {"id": arch["id"], "name": arch["name"], "ok": True,
                "total": total, "dirs": len(dirs), "secs": secs, "dry": True}

    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, out_path)

    mb = os.path.getsize(out_path) / 1048576.0
    return {"id": arch["id"], "name": arch["name"], "ok": True,
            "total": total, "dirs": len(dirs), "secs": secs,
            "mb": round(mb, 2), "out": out_path}


def main():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", default=None, help="只建 ARCHIVES 里某个 id")
    ap.add_argument("--root", default=None, help="临时单目录扫描（覆盖 ARCHIVES）")
    ap.add_argument("--out", default=None)
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()

    # 临时单目录模式（保持旧用法兼容）
    if a.root:
        arch = {"id": "tmp", "name": "临时扫描", "root": a.root}
        out = a.out or os.path.join(here, "frame-index.json")
        print(json.dumps(build_one(arch, out, a.dry), ensure_ascii=False))
        return

    targets = ARCHIVES
    if a.archive:
        targets = [x for x in ARCHIVES if x["id"] == a.archive]
        if not targets:
            print(json.dumps({"ok": False, "err": "ARCHIVES 里没有 id=" + a.archive}, ensure_ascii=False))
            sys.exit(2)

    results = []
    for arch in targets:
        out_path = a.out or os.path.join(here, arch["out"])
        r = build_one(arch, out_path, a.dry)
        results.append(r)
        print(json.dumps(r, ensure_ascii=False), flush=True)

    built = [r for r in results if r.get("ok")]
    skipped = [r for r in results if not r.get("ok")]
    print(json.dumps({"done": True, "built": len(built), "skipped": len(skipped),
                      "total_files": sum(r.get("total", 0) for r in built)},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()

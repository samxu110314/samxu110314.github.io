#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
框条档案图片中转服务（零依赖，Python 3 标准库）
=================================================
让局域网内多台电脑的浏览器能「下载」NAS 上的档案图片。

为什么需要它：
  看板是纯静态网页，浏览器受安全沙箱限制，无法直接读 /Volumes/... 这类本地磁盘路径，
  也无法直接访问 NAS。这个服务把 NAS 档案目录映射成 HTTP 地址，
  浏览器点「下载」时按 URL 取原图 —— 只在点击那一刻才读盘，平时零开销。

用法：
    python3 archive_server.py            # 默认监听 0.0.0.0:8770
    python3 archive_server.py --port 8771 --bind 127.0.0.1
    python3 archive_server.py --config my_roots.json

映射规则：
    GET /<档案id>/<相对路径>   →   返回对应文件（Content-Disposition 附件，触发浏览器下载）
    GET /                     →   服务说明 + 各档案在线状态
    档案 id 与看板 FS_ARCHIVES 一致：zlk / ztk / zhjs / dhly

前置条件：
  - 运行此服务的机器必须能访问 NAS（/Volumes/英科再生2 已挂载，或改配置指向别的挂载点/UNC 路径）。
  - 建议放在 NAS 本身、或一台常开机的电脑上跑；各电脑把看板里的「图库服务地址」指到它。
"""
import os
import sys
import json
import time
import argparse
import mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

# 档案共享根目录：每次请求时**动态判定**（不能启动时定死！）。
# ⚠️ 关键教训（2026-12-24）：开机自启的服务往往比 NAS 挂载更早启动，
#   启动时判定的 BASE 会永久锁死在回退路径上 —— NAS 后来挂载了也不会恢复，
#   表现为「服务正常但所有档案 offline」。
#   所以改成每次请求都重新判定：NAS 何时挂载，下一次请求就自动可用。
_BASE_ENV = os.environ.get("FRAME_ARCHIVE_BASE", "").strip()
_BASE_VOL = "/Volumes/英科再生2/MARKETING/14.市场部内部文件"
_BASE_UNC = "//192.168.80.2/英科再生2/MARKETING/14.市场部内部文件"
_VOL_MOUNT = "/Volumes/英科再生2"

# 展会资料单独一条根（不在「14.市场部内部文件」下）
_EXPO_VOL = "/Volumes/英科再生2/MARKETING/10.展会推广"
_EXPO_UNC = "//192.168.80.2/英科再生2/MARKETING/10.展会推广"


def current_base():
    """当前该用哪个根：环境变量 > 已挂载的 NAS > UNC 回退（Windows 服务器部署用）。"""
    if _BASE_ENV:
        return _BASE_ENV
    if os.path.isdir(_VOL_MOUNT):
        return _BASE_VOL
    return _BASE_UNC


def current_expo_base():
    """展会档案的根（同样按 NAS 是否挂载动态判定）。"""
    if _BASE_ENV:
        return _BASE_ENV  # 环境变量只覆盖主根，展会仍按挂载判定更稳，但保留一致性
    if os.path.isdir(_VOL_MOUNT):
        return _EXPO_VOL
    return _EXPO_UNC


# 与看板 board-site/index.html 的 FS_ARCHIVES 一一对应（id 必须一致）
# sub = 相对根的子目录；root 由 arch_root() 动态拼，不写死。
# 展会资料不在「14.市场部内部文件」下，用独立的 base（见 _EXPO_BASE 与 arch_root 的 expo 分支）。
ARCHIVES = {
    "zlk":  {"name": "框条新品资料库", "sub": "框条新品资料库"},
    "ztk":  {"name": "框条总图库",     "sub": "框条段样总图/框条总图(上海+山东)"},
    "zhjs": {"name": "展会资料检索",   "sub": "展会推广"},
    "dhly": {"name": "框条大货留样",   "sub": "框条大货新品留样"},
}


def arch_root(arch_id):
    """某个档案当前的根目录（每次调用都重新判定，NAS 挂载后自动恢复）。"""
    if arch_id == "zhjs":
        return current_expo_base()
    return current_base() + "/" + ARCHIVES[arch_id]["sub"]


def safe_rel(rel):
    """把 URL 里的相对路径清洗成安全的磁盘相对路径（防目录穿越 ../）"""
    rel = unquote(rel or "")
    rel = rel.replace("\\", "/").strip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
    return "/".join(parts)


def read_file(arch_id, rel):
    arch = ARCHIVES.get(arch_id)
    if not arch:
        return None, "未知档案 id：" + str(arch_id)
    root = arch_root(arch_id)          # 每次请求重新判定，NAS 挂载后自动恢复
    if not os.path.isdir(root):
        if not os.path.isdir(_VOL_MOUNT):
            return None, "NAS 未挂载：请先在访达里连接共享盘（//192.168.80.2/英科再生2）后再下载"
        return None, "档案根目录不可访问：" + root
    full = os.path.normpath(os.path.join(root, rel))
    # 再保险一次：确保最终路径仍在 root 之内
    if not full.startswith(os.path.normpath(root) + os.sep) and full != os.path.normpath(root):
        return None, "非法路径"
    if not os.path.isfile(full):
        return None, "文件不存在：" + rel
    return full, None


def build_payload():
    rows = []
    mounted = os.path.isdir(_VOL_MOUNT)
    for aid, a in ARCHIVES.items():
        root = arch_root(aid)
        rows.append({
            "id": aid, "name": a["name"], "root": root,
            "online": os.path.isdir(root),
        })
    return {"service": "frame-archive", "version": 1,
            "nasMounted": mounted, "base": current_base(),
            "archives": rows}


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if body is not None:
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("", "/"):
            pl = build_payload()
            if pl["nasMounted"]:
                nas = "<p style='color:#1a7f37'>✅ NAS 已挂载（%s）</p>" % _VOL_MOUNT
            else:
                nas = ("<p style='color:#b03a2e'>⚠ NAS 未挂载：请在访达里连接共享盘 "
                       "//192.168.80.2/英科再生2（挂载后刷新本页即自动恢复，无需重启服务）</p>")
            body = "<h2>框条档案图片中转服务</h2>" + nas
            body += "<p>当前根路径：<code>%s</code></p><ul>" % pl["base"]
            for a in pl["archives"]:
                st = "在线" if a["online"] else "⚠ 不可访问"
                body += "<li><b>%s</b>（%s）— %s · %s</li>" % (a["name"], a["id"], st, a["root"])
            body += "</ul><p>用法：<code>/&lt;档案id&gt;/&lt;相对路径&gt;</code></p>"
            return self._send(200, body)
        if path == "/api/archives":
            return self._send(200, json.dumps(build_payload(), ensure_ascii=False), "application/json; charset=utf-8")

        # /<arch_id>/<rel path>
        seg = path.strip("/").split("/", 1)
        arch_id = seg[0]
        rel = seg[1] if len(seg) > 1 else ""
        full, err = read_file(arch_id, safe_rel(rel))
        if err:
            return self._send(404, err)
        size = os.path.getsize(full)
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        # 附件下载（图片类可直接内联显示，但这里按下载语义走 attachment）
        disp = 'attachment; filename="%s"' % os.path.basename(full)
        self._send(200, None, ctype, {"Content-Length": str(size), "Content-Disposition": disp})
        with open(full, "rb") as fh:
            while True:
                chunk = fh.read(1 << 16)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def log_message(self, *a):
        pass  # 关掉默认的逐请求日志，省得刷屏


def main():
    ap = argparse.ArgumentParser(description="框条档案图片中转服务")
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--bind", default="0.0.0.0")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.bind, args.port), H)
    print("框条档案图片中转服务已启动：http://%s:%d" % (args.bind, args.port))
    print("各电脑浏览器访问 http://<本机IP>:%d/<档案id>/<相对路径> 下载图片" % args.port)
    for a in build_payload()["archives"]:
        print("  - %s（%s）%s" % (a["name"], a["id"], "在线" if a["online"] else "⚠ NAS 未挂载"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()

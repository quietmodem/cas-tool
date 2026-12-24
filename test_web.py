#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cas_web 端到端测试:用 mock OpenList + mock 139 接口跑通全部 API。
运行: python3 test_web.py  (全部通过时最后一行打印 ALL PASS)"""
import base64
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import urllib.error

import cas_tool as ct
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ---- 测试数据:11MiB 确定性内容(跨 10MiB 分片边界) ----
PATTERN = b"0123456789abcdef"
CONTENT = (PATTERN * (11534336 // len(PATTERN) + 1))[:11534336]
FNAME = "测试电影.mkv"
FPATH = "/天翼云盘/" + FNAME
SCAN_CAS = None  # main() 里用真实 cas_tool 编码生成

captured = {"put": [], "seed": [], "create139": [], "put139": b"", "complete139": None,
            "mkdir": [], "trash139": [], "remove": []}


class MockOL(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        ln = int(self.headers.get("Content-Length", "0") or "0")
        body = json.loads(self.rfile.read(ln) or b"{}")
        if self.path == "/api/fs/list":
            if self.headers.get("Authorization") == "bad-token":
                return self._json({"code": 401, "message": "token is invalidated"})
            if body.get("path") == "/":
                content = [{"name": "天翼云盘", "size": 0, "is_dir": True},
                           {"name": "移动云盘", "size": 0, "is_dir": True}]
            elif body.get("path") == "/天翼云盘":
                content = [{"name": FNAME, "size": len(CONTENT), "is_dir": False}]
            elif body.get("path") == "/移动云盘":
                content = [{"name": "中转", "size": 0, "is_dir": True, "id": "CATID-999"},
                           {"name": "备份", "size": 0, "is_dir": True, "id": "LISTID-555"}]
            elif body.get("path") == "/扫描":
                content = [{"name": "a.cas", "size": len(SCAN_CAS), "is_dir": False},
                           {"name": "扫描到的影片.mkv", "size": 123456, "is_dir": False},
                           {"name": "视频.mp4", "size": 99, "is_dir": False},
                           {"name": "子目录", "size": 0, "is_dir": True}]
            elif body.get("path") == "/扫描/子目录":
                content = [{"name": "b.cas", "size": len(SCAN_CAS), "is_dir": False},
                           {"name": "扫描到的影片.mkv", "size": 999, "is_dir": False}]
            elif body.get("path") == "/删除测试":
                content = [{"name": "待删源文件.mkv", "size": len(CONTENT), "is_dir": False},
                           {"name": "待删源文件.mkv.cas", "size": len(SCAN_CAS), "is_dir": False}]
            else:
                content = []
            return self._json({"code": 200, "data": {"content": content, "total": len(content)}})
        if self.path == "/api/fs/get":
            if body.get("path") == "/移动盘2":
                return self._json({"code": 200, "data": {"name": "移动盘2",
                                                         "is_dir": True}})
            if body.get("path") == "/移动云盘/中转":
                return self._json({"code": 200, "data": {"name": "中转",
                                                         "is_dir": True,
                                                         "id": "CATID-999"}})
            if str(body.get("path", "")).endswith(".cas"):
                return self._json({"code": 200, "data": {
                    "name": "x.cas", "size": len(SCAN_CAS),
                    "raw_url": "http://127.0.0.1:%d/rawcas" % self.server.server_address[1]}})
            return self._json({"code": 200, "data": {
                "name": FNAME, "size": len(CONTENT),
                "raw_url": "http://127.0.0.1:%d/raw" % self.server.server_address[1]}})
        if self.path == "/api/fs/mkdir":
            captured["mkdir"].append(body.get("path"))
            return self._json({"code": 200, "data": {}})
        if self.path == "/api/fs/remove":
            captured["remove"].append(body)
            return self._json({"code": 200, "data": {}})
        if self.path == "/api/fs/seed/capabilities":
            captured["seed"].append(("capabilities", body))
            return self._json({"code": 200, "data": {"method": "189pc_cas"}})
        if self.path == "/api/fs/seed/rapid_upload":
            captured["seed"].append(("rapid_upload", body))
            return self._json({"code": 200, "data": {"task_id": "t1"}})
        return self._json({"code": 400, "message": "unknown " + self.path})

    def do_PUT(self):
        ln = int(self.headers.get("Content-Length", "0") or "0")
        data = self.rfile.read(ln)
        if self.path == "/api/fs/put":
            captured["put"].append((self.headers.get("File-Path"), data))
            return self._json({"code": 200, "data": None})
        return self._json({"code": 400})

    def do_GET(self):
        if self.path.startswith("/api/admin/storage/list"):
            return self._json({"code": 200, "data": {"content": [
                {"mount_path": "/移动云盘", "driver": "139Yun",
                 "addition": json.dumps({"root_folder_id": "/"})},
                {"mount_path": "/移动盘2", "driver": "139Yun",
                 "addition": json.dumps({"root_folder_id": "ROOTCAT"})},
            ]}})
        if self.path == "/rawcas":
            self.send_response(200)
            self.send_header("Content-Length", str(len(SCAN_CAS)))
            self.end_headers()
            self.wfile.write(SCAN_CAS)
            return
        if self.path == "/raw":
            self.send_response(200)
            self.send_header("Content-Length", str(len(CONTENT)))
            self.end_headers()
            self.wfile.write(CONTENT)
            return
        self.send_response(404)
        self.end_headers()


M139_FILE = "139测试.mkv"
MOCK_CAS_BYTES = ct.encode_cas({
    "name": "奥德赛.2026.2160p.V2.BluRay.REMUX.HDR10.10bit.H.265.DTS.5.1.mkv",
    "size": 88188041773, "md5": "", "sliceMd5": "",
    "sha256": "a645a49a267973cbf156f5d458bc0f7a08234b00e01e67a83a62831655f24775",
    "recover_pass": "", "create_time": "1794055893"})
M139_LOGIN = {"step1": 0, "step2": 0, "step3": 0, "refresh": 0,
              "refresh_ok": True, "step1_pw_ok": False, "step3_plain": {}}


def _m139_token(days=30):
    exp = int(time.time() * 1000) + days * 24 * 3600 * 1000
    return "p1|p2|p3|%d" % exp


def _m139_auth(days=30):
    return base64.b64encode(
        ("pc:13800138000:%s" % _m139_token(days)).encode()).decode()


MOCK189 = {"mode": "exists", "headers": []}


class Mock189(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/api/security/generateRsaKey.action"):
            if MOCK189["mode"] == "badkey":
                return self._json({"errorCode": "InvalidSessionKey",
                                   "errorMsg": "bad session"})
            return self._json({"pubKey": ct.MAIL_PUBKEY_B64, "pkId": "PK1",
                               "expire": 1999999999000, "ver": "1"})
        if self.path.startswith("/person/initMultiUpload"):
            MOCK189["headers"].append(dict(self.headers))
            return self._json({"code": "SUCCESS",
                               "data": {"uploadFileId": "UP189"}})
        if self.path.startswith("/person/checkTransSecond"):
            if MOCK189["mode"] == "black":
                return self._json({"errorCode": "FileDataBlack",
                                   "errorMsg": "文件已被拉黑"})
            return self._json({"code": "SUCCESS", "data": {
                "fileDataExists": MOCK189["mode"] == "exists"}})
        return self._json({"code": "FAIL"})


MOCKTG = {"updates": [], "sent": []}


class MockTG(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/file/botTESTTOKEN/"):
            self.send_response(200)
            self.send_header("Content-Length", str(len(SCAN_CAS)))
            self.end_headers()
            self.wfile.write(SCAN_CAS)
            return
        return self._json({"ok": False})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path.endswith("/getUpdates"):
            return self._json({"ok": True, "result": MOCKTG["updates"]})
        if self.path.endswith("/getFile"):
            return self._json({"ok": True, "result": {"file_path": "docs/a.cas"}})
        if self.path.endswith("/sendMessage"):
            MOCKTG["sent"].append(body)
            return self._json({"ok": True, "result": {}})
        return self._json({"ok": False})


class Mock139(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/raw139":
            self.send_response(200)
            self.send_header("Content-Length", str(len(CONTENT)))
            self.end_headers()
            self.wfile.write(CONTENT)
            return
        if self.path == "/raw139cas":
            self.send_response(200)
            self.send_header("Content-Length", str(len(MOCK_CAS_BYTES)))
            self.end_headers()
            self.wfile.write(MOCK_CAS_BYTES)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        ln = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(ln)
        upath = urllib.parse.urlparse(self.path).path
        if upath == "/Login/Login.ashx":
            M139_LOGIN["step1"] += 1
            form = urllib.parse.parse_qs(raw.decode("utf-8", "replace"))
            exp_pw = hashlib.sha1("fetion.com.cn:pw139".encode()).hexdigest()
            M139_LOGIN["step1_pw_ok"] = form.get("Password") == [exp_pw] \
                and form.get("UserName") == ["139user@test"]
            body = b""
            self.send_response(302)
            self.send_header("Location",
                             "https://mail.10086.cn/default.html?sid=SID-1")
            self.send_header("Set-Cookie", "Os_SSo_Sid=SID-1; Path=/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if upath == "/setting/s":
            M139_LOGIN["step2"] += 1
            data = json.dumps({"var": {"artifact": "DYCPWD-TEST"}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if upath == "/user/thirdlogin":
            M139_LOGIN["step3"] += 1
            dec = base64.b64decode(raw)
            plain = ct.aes_cbc_decrypt(dec[16:], ct._KEY1, dec[:16])
            M139_LOGIN["step3_plain"] = json.loads(plain)
            final = {"authToken": _m139_token(30), "account": "13800138000",
                     "userDomainId": "UD-9"}
            layer2 = ct.aes_ecb_encrypt(
                ct.pkcs7_pad(json.dumps(final).encode()), ct._KEY2).hex()
            layer1 = json.dumps({"data": layer2}).encode()
            iv = os.urandom(16)
            data = base64.b64encode(iv + ct.aes_cbc_encrypt(layer1, ct._KEY1, iv))
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if upath == "/tellin/authTokenRefresh.do":
            M139_LOGIN["refresh"] += 1
            if M139_LOGIN["refresh_ok"]:
                xml = ("<root><return>0</return><desc>ok</desc>"
                       "<token>%s</token></root>" % _m139_token(30)).encode()
            else:
                xml = b"<root><return>100</return><desc>token invalid</desc></root>"
            self.send_response(200)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(xml)))
            self.end_headers()
            self.wfile.write(xml)
            return
        if self.path == "/hcy/file/list":
            body = json.loads(raw)
            parent = body.get("parentFileId") or "/"
            if parent == "/":
                items = [{"fileId": "D1", "name": "视频", "size": 0, "type": "folder"},
                         {"fileId": "F139", "name": M139_FILE, "size": len(CONTENT),
                          "type": "file"}]
            elif parent == "D1":
                items = [{"fileId": "F139B", "name": "子文件.mkv",
                          "size": len(CONTENT), "type": "file"},
                         {"fileId": "ORIG1",
                          "name": "奥德赛.2026.2160p.V2.BluRay.REMUX.HDR10.10bit.H.265.DTS.5.1.mkv",
                          "size": 88188041773, "type": "file"},
                         {"fileId": "CAS1", "name": "样本.cas",
                          "size": len(MOCK_CAS_BYTES), "type": "file"}]
            elif parent == "HITDIR":
                items = [{"fileId": "FHIT", "name": "命中形状.cas",
                          "size": 9, "type": "file"}]
            elif parent == "DEL139":
                items = [{"fileId": "FDEL", "name": "待删源文件.mkv",
                          "size": len(CONTENT), "type": "file"},
                         {"fileId": "CDEL", "name": "待删源文件.mkv.cas",
                          "size": len(MOCK_CAS_BYTES), "type": "file"}]
            else:
                items = []
            data = json.dumps({"code": "0000", "data": {"items": items,
                                                        "nextPageCursor": ""}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/hcy/file/getDownloadUrl":
            fid = (json.loads(raw) or {}).get("fileId")
            url = "http://127.0.0.1:%d/%s" % (
                self.server.server_address[1],
                "raw139cas" if fid == "CAS1" else "raw139")
            data = json.dumps({"code": "0000", "data": {"url": url}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/hcy/file/create":
            captured["create139"].append((dict(self.headers), json.loads(raw)))
            pl = json.loads(raw)
            if pl.get("name") in ("命中形状.cas", "假命中.cas"):
                # 内容已在云端时 create 直接返回文件对象的形状:
                # 只有 fileId/parentFileId,无 exist、无 uploadId、无分片
                data = json.dumps({"code": "0000", "data": {
                    "fileId": "FIDHIT",
                    "parentFileId": pl.get("parentFileId") or ""}}).encode()
            elif str(pl.get("name") or "").endswith(".cas"):
                up = "http://127.0.0.1:%d/rawup139" % self.server.server_address[1]
                data = json.dumps({"code": "0000", "data": {
                    "fileId": "CASF1", "uploadId": "UP1", "exist": False,
                    "partInfos": [{"partNumber": 1, "uploadUrl": up}]}}).encode()
            else:
                data = json.dumps({"code": "0000", "data": {"fileId": "F123", "exist": True}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/hcy/recyclebin/batchTrash":
            captured["trash139"].extend(json.loads(raw).get("fileIds") or [])
            data = json.dumps({"code": "0000", "data": {}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/hcy/file/complete":
            captured["complete139"] = json.loads(raw)
            data = json.dumps({"code": "0000", "data": {}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(404)
        self.end_headers()

    def do_PUT(self):
        if self.path == "/rawup139":
            n = int(self.headers.get("Content-Length") or 0)
            captured["put139"] = self.rfile.read(n)
            self.send_response(200)
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()


POOL_CAS = {}
POOL_STATE = {"device_seq": 0, "polled": set(), "device_body": None}


class MockPool(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        ln = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(ln) if ln else b""

    def _authed(self):
        return (self.headers.get("Authorization") or "").startswith("Bearer at")

    def do_POST(self):
        raw = self._body()
        if self.path == "/api/v1/auth/app/device":
            POOL_STATE["device_body"] = json.loads(raw or b"{}")
            POOL_STATE["device_seq"] += 1
            return self._json({"device_code": "dev%d" % POOL_STATE["device_seq"],
                               "user_code": "ABCD1234",
                               "verification_uri": "http://pool.example/device",
                               "interval": 5, "expires_in": 600})
        if self.path == "/api/v1/auth/app/token":
            form = urllib.parse.parse_qs(raw.decode("utf-8"))
            gt = (form.get("grant_type") or [""])[0]
            if gt == "refresh_token":
                return self._json({"access_token": "at2", "refresh_token": "rt2",
                                   "expires_in": 3600})
            code = (form.get("device_code") or [""])[0]
            if code not in POOL_STATE["polled"]:
                POOL_STATE["polled"].add(code)
                return self._json({"error": "authorization_pending"}, status=400)
            return self._json({"access_token": "at1", "refresh_token": "rt1",
                               "expires_in": 3600})
        if not self._authed():
            return self._json({"error": "unauthorized"}, status=401)
        if self.path == "/api/v1/issues":
            return self._json({"cas_url": "/api/v1/issues/tok9001.cas"})
        if self.path == "/api/v1/issues/batch":
            return self._json({"items": [
                {"entry_id": 9001, "cas_url": "/api/v1/issues/tok9001.cas"},
                {"entry_id": 9002,
                 "cas_content": POOL_CAS[9002].decode("ascii")}]})
        return self._json({"error": "not found"}, status=404)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if not self._authed():
            return self._json({"error": "unauthorized"}, status=401)
        if path == "/api/v1/auth/me":
            return self._json({"username": "tester"})
        if path == "/api/v1/catalog":
            return self._json({"data": {"items": [
                {"tmdb_id": 101, "title": "测试剧", "media_type": "tv",
                 "poster_path": "/p1.jpg", "first_air_date": "2025-01-01",
                 "episode_count": 2},
                {"tmdb_id": 202, "title": "测试电影", "media_type": "movie",
                 "poster_url": "https://img.example/x.jpg",
                 "release_date": "2024-05-01"}], "total": 2}})
        if path == "/api/v1/search":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if not qs.get("q"):
                return self._json({"detail": [{"type": "missing",
                    "loc": ["query", "q"], "msg": "Field required"}]}, status=422)
            return self._json({"items": [
                {"tmdb_id": 101, "title": "测试剧", "media_type": "tv",
                 "year": 2025, "in_pool": True, "episodes_with_source": 2,
                 "total_episodes": 2, "gap": 0, "poster_url": "/p1.jpg"}],
                "degraded": False, "source": "pool", "tmdb_ready": True})
        if path == "/api/v1/series/101":
            return self._json({
                "series": {"series_id": 11, "tmdb_id": 101, "media_type": "tv",
                           "title": "测试剧", "year": 2025, "overview": "简介",
                           "episode_count": 2, "with_source": 2,
                           "poster_url": "/p1.jpg"},
                "seasons": [1], "season_stats": [
                    {"season": 1, "episodes": 2, "with_source": 2}],
                "season": 1,
                "episodes": [
                    {"episode": 1, "state": "available", "dead_count": 0,
                     "sources": [{"entry_id": 9001, "variant": "4K",
                                  "size": 1234567, "uploader": "u1"}]},
                    {"episode": 2, "state": "available", "dead_count": 0,
                     "sources": [{"entry_id": 9002, "variant": "4K",
                                  "size": 2345678, "uploader": "u1"}]}],
                "meta_stale": False})
        if path == "/api/v1/issues/tok9001.cas":
            data = POOL_CAS[9001]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        return self._json({"error": "not found"}, status=404)


def serve(cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def req(method, url, body=None, headers=None, raw=False):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            out = resp.read()
            return resp.status, (out if raw else json.loads(out)), resp.headers
    except urllib.error.HTTPError as e:
        out = e.read()
        try:
            return e.code, (out if raw else json.loads(out)), e.headers
        except ValueError:
            return e.code, out, e.headers


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" " + str(extra) if extra and not cond else ""))
    if not cond:
        raise SystemExit("测试失败: " + name)


def main():
    mock_ol = serve(MockOL)
    mock_139 = serve(Mock139)
    mock_189 = serve(Mock189)
    ol_port = mock_ol.server_address[1]
    os.environ["OPENLIST_URL"] = "http://127.0.0.1:%d" % ol_port
    os.environ["OPENLIST_TOKEN"] = "test-token"
    os.environ["CAS139_PHONE"] = "13800138000"
    os.environ["CAS139_AUTH"] = "Basic dGVzdA=="
    os.environ["CAS_DATA_DIR"] = tempfile.mkdtemp(prefix="casweb-test-")

    import cas_tool as ct
    import cas_web
    global SCAN_CAS
    SCAN_CAS = ct.encode_cas({
        "name": "扫描到的影片.mkv", "size": 123456, "md5": "", "sliceMd5": "",
        "sha256": "b" * 64, "recover_pass": "", "create_time": "1794055893"})
    ct.FILE_CREATE_URL = "http://127.0.0.1:%d/hcy/file/create" % mock_139.server_address[1]
    ct.FILE_COMPLETE_URL = "http://127.0.0.1:%d/hcy/file/complete" % mock_139.server_address[1]
    ct.RECYCLE_TRASH_URL = "http://127.0.0.1:%d/hcy/recyclebin/batchTrash" % mock_139.server_address[1]
    ct.WEB189_URL = "http://127.0.0.1:%d" % mock_189.server_address[1]
    ct.UPLOAD189_URL = "http://127.0.0.1:%d" % mock_189.server_address[1]
    ct.FILE_LIST_URL = "http://127.0.0.1:%d/hcy/file/list" % mock_139.server_address[1]
    ct.FILE_DOWNLOAD_URL = "http://127.0.0.1:%d/hcy/file/getDownloadUrl" % mock_139.server_address[1]
    _p139 = mock_139.server_address[1]
    ct.MAIL_LOGIN_URL = "http://127.0.0.1:%d/Login/Login.ashx" % _p139
    ct.MAIL_SMS_URL = "http://127.0.0.1:%d/s" % _p139
    ct.ARTIFACT_URL = "http://127.0.0.1:%d/setting/s" % _p139
    ct.THIRDLOGIN_URL = "http://127.0.0.1:%d/user/thirdlogin" % _p139
    ct.REFRESH_URL = "http://127.0.0.1:%d/tellin/authTokenRefresh.do" % _p139

    web = ThreadingHTTPServer(("127.0.0.1", 0), cas_web.Handler)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % web.server_address[1]

    # a) 首页
    st, html, _ = req("GET", base + "/", raw=True)
    check("首页可打开", st == 200 and "CAS 双云工具".encode() in html)
    check("首页含目录选择器", all(x in html for x in
          ["选目录".encode(), b'id="picker"', b"pickerPick", b"loadPicker", b"renderPicker"]))
    check("首页含批量/zip 支持", all(x in html for x in
          [b"multiple", b"unzipcas", b"batchItems", b"/api/exists", b'id="sidecar"']))
    check("首页含三选项卡与设置页", all(x in html for x in
          [b'id="tab-restore"', b'id="tab-gen"', b'id="tab-settings"', b"switchTab",
           b'id="home189"', b'id="cfgaccess"', b"/api/settings"])
          and b'id="home139"' not in html)
    check("首页含新选择器(面包屑/筛选)且无 cas 库", all(x in html for x in
          [b'id="pickerfilter"', b'id="crumbs"', b"renderCrumbs", b"pickerHome"])
          and b"saveToLib" not in html and b'id="lib"' not in html)
    check("首页含扫描功能与弹窗选择器", all(x in html for x in
          [b'id="scanpath"', b"/api/scan", b"scanCas", b'class="overlay"', b'class="sheet"']))
    check("首页含扫描独立列表与后台配置区", all(x in html for x in
          [b"renderScan", b"pushScanToRestore", b'id="scanlist"', b'id="cfgurl"', b'id="cfgtoken"', b'id="cfgpw"']))
    check("首页含云盘路径校验", all(x in html for x in
          [b'id="paths189"', b"cloudPathSet", b"inCloud", b"itemCloud"])
          and b'id="paths139"' not in html)
    check("v1.10 还原只剩两个按钮,无 OL 按钮", all(x in html for x in
          ["还原到天翼云盘".encode(), "还原到移动云盘".encode(), b"selAllBtn", b"batchAll"])
          and "经 OpenList 还原".encode() not in html and "OL按钮".encode() not in html)
    check("还原列表有全选/全不选按钮", b'id="selAllBtn"' in html and "batchAll(false)".encode() in html and b"class=\"itchk\"" in html)

    # b) 状态
    st, d, _ = req("GET", base + "/api/status")
    check("status OpenList 连通", d["data"]["openlist_ok"] is True, d)
    check("status 移动凭据已配置", d["data"]["m139_configured"] is True)

    # c) 浏览
    st, d, _ = req("GET", base + "/api/list?path=" + urllib.parse.quote("/"))
    check("根目录两个挂载", len(d["data"]["entries"]) == 2)
    st, d, _ = req("GET", base + "/api/list?path=" + urllib.parse.quote("/天翼云盘"))
    ent = d["data"]["entries"][0]
    check("天翼目录有测试文件", ent["name"] == FNAME and ent["size"] == len(CONTENT))

    # d) 生成 cas(带上传回网盘)
    st, d, _ = req("POST", base + "/api/gen",
                   {"path": FPATH, "size": len(CONTENT), "upload_back": True})
    check("gen 任务已建", d["ok"] and d["data"]["job_id"])
    job = None
    for _ in range(60):
        st, d, _ = req("GET", base + "/api/jobs")
        job = d["data"][0]
        if job["status"] != "running":
            break
        time.sleep(0.5)
    check("gen 任务完成", job["status"] == "done", job)
    cas_bytes = base64.b64decode(job["result"]["cas_b64"])
    cas_file = FNAME + ".cas"
    check("gen 结果记录上传路径", job["result"].get("uploaded_to") == FPATH + ".cas", job["result"])
    obj = ct.decode_cas_bytes(cas_bytes)
    exp_md5 = hashlib.md5(CONTENT).hexdigest().upper()
    exp_sha = hashlib.sha256(CONTENT).hexdigest()
    pieces = [hashlib.md5(CONTENT[i:i + 10 * 1024 * 1024]).hexdigest().upper()
              for i in range(0, len(CONTENT), 10 * 1024 * 1024)]
    exp_slice = hashlib.md5("\n".join(pieces).encode()).hexdigest().upper()
    check("生成 cas 的 md5/sha256/sliceMd5 与独立计算一致",
          obj["md5"] == exp_md5 and obj["sha256"] == exp_sha and obj["sliceMd5"] == exp_slice,
          obj)
    check("fs/put 已把 cas 上传回同目录",
          len(captured["put"]) == 1 and captured["put"][0][1] == cas_bytes
          and urllib.parse.unquote(captured["put"][0][0]) == FPATH + ".cas",
          captured["put"])

    # e) inspect 移动版样本(优先用真实样品;没有时用同结构合成一份,保证自包含)
    sample = os.path.expanduser("~/workspace/user/files/2026_2160p_V2_BluRay_REMUX_HDR10_10bit_H_265_DTS_5_1_mkv.cas")
    if os.path.exists(sample):
        with open(sample, "rb") as f:
            sample_bytes = f.read()
    else:
        sample_bytes = ct.encode_cas({
            "name": "奥德赛.2026.2160p.V2.BluRay.REMUX.HDR10.10bit.H.265.DTS.5.1.mkv",
            "size": 88188041773, "md5": "", "sliceMd5": "",
            "sha256": "a645a49a267973cbf156f5d458bc0f7a08234b00e01e67a83a62831655f24775",
            "recover_pass": "", "create_time": "1794055893"})
    sample_b64 = base64.b64encode(sample_bytes).decode()
    st, d, _ = req("POST", base + "/api/inspect", {"cas_b64": sample_b64})
    check("inspect 样品=移动版", d["ok"] and d["data"]["kind"].startswith("mobile"), d)

    # f) 还原到移动(mock 命中)
    st, d, _ = req("POST", base + "/api/restore139", {"cas_b64": sample_b64, "parent": "/"})
    check("restore139 命中", d["ok"], d)

    # p) 移动直调(v2.3.0 起):只认 parent fileId,OpenList 路径不再解析
    st, d, _ = req("POST", base + "/api/restore139",
                   {"cas_b64": sample_b64, "target": "/移动云盘/中转"})
    check("只给 OpenList 路径时落根目录", d["ok"] and captured["create139"][-1][1]["parentFileId"] == "/", d)
    st, d, _ = req("POST", base + "/api/restore139", {"cas_b64": sample_b64, "target": ""})
    check("直调无目录落根目录", d["ok"] and captured["create139"][-1][1]["parentFileId"] == "/", d)
    st, d, _ = req("POST", base + "/api/restore139",
                   {"cas_b64": sample_b64, "parent": "MANUAL-ID", "target": "/移动云盘/中转"})
    check("手填 fileId 优先", d["ok"] and captured["create139"][-1][1]["parentFileId"] == "MANUAL-ID", d)

    # q) 旧的挂载根解析已下线:任何 OpenList 路径都不再换算
    st, d, _ = req("POST", base + "/api/restore139",
                   {"cas_b64": sample_b64, "target": "/移动云盘"})
    check("挂载根路径落139根", d["ok"] and captured["create139"][-1][1]["parentFileId"] == "/", d)
    st, d, _ = req("POST", base + "/api/restore139",
                   {"cas_b64": sample_b64, "target": "/移动盘2"})
    check("另一挂载路径同样落根", d["ok"] and captured["create139"][-1][1]["parentFileId"] == "/", d)

    # r) ID 对照设置仍可存(兼容),但不再影响直连还原落点
    st, d, _ = req("POST", base + "/api/restore139",
                   {"cas_b64": sample_b64, "target": "/移动云盘/备份"})
    check("子目录路径同样落根", d["ok"] and captured["create139"][-1][1]["parentFileId"] == "/", d)
    st, d, _ = req("POST", base + "/api/settings",
                   {"mobile_dir_ids_text": "/TV/移动云盘/中转 = FID-777\n坏行\n/另一目录,FID-888"})
    check("文件夹ID对照保存", d["ok"], d)
    st, d, _ = req("GET", base + "/api/settings")
    txt = d["data"].get("mobile_dir_ids_text", "")
    check("对照回显含两条", "FID-777" in txt and "FID-888" in txt and "坏行" not in txt, d)
    st, d, _ = req("POST", base + "/api/restore139",
                   {"cas_b64": sample_b64, "target": "/TV/移动云盘/中转"})
    check("对照不再影响直连落点", d["ok"] and captured["create139"][-1][1]["parentFileId"] == "/", d)

    # s) 移动直连:列表 / 生成 / 状态探针
    st, d, _ = req("POST", base + "/api/m139/list", {"parent": "/"})
    names = [e["name"] for e in d["data"]["items"]] if d["ok"] else []
    check("139 直连列表", d["ok"] and "视频" in names and M139_FILE in names, d)
    fid139 = [e["id"] for e in d["data"]["items"] if e["name"] == M139_FILE][0]
    st, d, _ = req("GET", base + "/api/status")
    check("状态含移动直连已连通", d["ok"] and d["data"].get("m139_ok") is True, d)
    st, d, _ = req("POST", base + "/api/m139/gen",
                   {"file_id": fid139, "name": M139_FILE, "size": len(CONTENT)})
    check("139 直连生成任务已建", d["ok"] and d["data"]["job_id"], d)
    jid = d["data"]["job_id"]
    job = None
    for _ in range(60):
        st, d, _ = req("GET", base + "/api/jobs")
        job = [j for j in d["data"] if j["id"] == jid][0]
        if job["status"] != "running":
            break
        time.sleep(0.5)
    check("139 直连生成完成", job and job["status"] == "done", job)
    obj = ct.decode_cas_bytes(base64.b64decode(job["result"]["cas_b64"]))
    check("139 直连生成哈希正确",
          obj["md5"] == exp_md5 and obj["sha256"] == exp_sha and obj["sliceMd5"] == exp_slice,
          obj)

    # cc) v2.5.1:139 生成旁存到视频旁 + 结果可推送还原区(前端)
    n_create = len(captured["create139"])
    st, d, _ = req("POST", base + "/api/m139/gen",
                   {"file_id": fid139, "name": M139_FILE, "size": len(CONTENT),
                    "parent": "D1", "upload_back": True})
    jid = d["data"]["job_id"]
    job = None
    for _ in range(60):
        st, d, _ = req("GET", base + "/api/jobs")
        job = [j for j in d["data"] if j["id"] == jid][0]
        if job["status"] != "running":
            break
        time.sleep(0.5)
    new_creates = [p for (_u, p) in captured["create139"][n_create:]]
    cas_create = [p for p in new_creates if str(p.get("name", "")).endswith(".cas")]
    check("139 生成旁存 cas 已上传", job and job["status"] == "done"
          and bool(job["result"].get("uploaded_to"))
          and cas_create and cas_create[0].get("parentFileId") == "D1"
          and captured["complete139"], job and job["result"])
    check("生成结果带推送按钮", b"pushGenToRestore" in html and b"upback139" in html)
    check("还原区有清空按钮", b"clearRestore" in html)

    # dd) v2.6.0:天翼检测(仿油猴脚本 init+checkTransSecond)
    dd_b64 = base64.b64encode(ct.encode_cas({
        "name": "检测样例.mkv", "size": 123456789,
        "md5": "A" * 32, "sliceMd5": "B" * 32, "sha256": "c" * 64,
        "recover_pass": "", "create_time": "1794055893"})).decode()
    st, d, _ = req("POST", base + "/api/settings",
                   {"tianyi_session_key": "SK-TEST"})
    check("SessionKey 已存", d["ok"] and d["data"]["tianyi_session_key_set"], d)
    MOCK189["mode"] = "exists"

    # ee) v2.6.1:任务历史持久化 + 清空 + 路径展示
    st, d, _ = req("POST", base + "/api/m139/gen",
                   {"file_id": fid139, "name": M139_FILE, "size": len(CONTENT),
                    "parent": "D1", "upload_back": False,
                    "path": "视频/" + M139_FILE})
    jid_ee = d["data"]["job_id"]
    job = None
    for _ in range(60):
        st, d, _ = req("GET", base + "/api/jobs")
        job = [j for j in d["data"] if j["id"] == jid_ee][0]
        if job["status"] != "running":
            break
        time.sleep(0.5)
    check("任务带文件路径", job and job.get("path") == "视频/" + M139_FILE, job)
    cas_web.JOBS.clear()
    cas_web._load_jobs()
    st, d, _ = req("GET", base + "/api/jobs")
    kept = [j for j in d["data"] if j["id"] == jid_ee]
    check("重启后任务历史还在", bool(kept) and kept[0]["status"] == "done"
          and bool(kept[0]["result"]["cas_b64"]), d["data"][:1])
    st, d, _ = req("POST", base + "/api/jobs/clear", {"ids": [jid_ee]})
    st, d2, _ = req("GET", base + "/api/jobs")
    check("清空已选生效", d["ok"] and d["data"]["removed"] == 1
          and all(j["id"] != jid_ee for j in d2["data"]), d)
    st, d, _ = req("POST", base + "/api/jobs/clear", {"all": True})
    st, d2, _ = req("GET", base + "/api/jobs")
    check("全部清空生效", d["ok"] and d2["data"] == [], d)
    check("任务区有清空按钮", b"clearJobs" in html)

    # ff) v2.6.2:139 生成覆盖旁存(先删同名旧 cas 再上传)
    st, d, _ = req("POST", base + "/api/m139/gen",
                   {"file_id": "CAS1", "name": "样本",
                    "size": len(MOCK_CAS_BYTES), "parent": "D1",
                    "upload_back": True, "overwrite": True})
    jid = d["data"]["job_id"]
    job = None
    for _ in range(60):
        st, d, _ = req("GET", base + "/api/jobs")
        job = [j for j in d["data"] if j["id"] == jid][0]
        if job["status"] != "running":
            break
        time.sleep(0.5)
    check("覆盖生成:旧 cas 先删后传", job and job["status"] == "done"
          and "CAS1" in captured["trash139"]
          and bool(job["result"].get("uploaded_to")), job)
    st, d, _ = req("POST", base + "/api/check189", {"cas_b64": dd_b64})
    check("检测:云端有文件可秒传", d["ok"] and d["data"]["state"] == "ok", d)
    _raw = MOCK189["headers"][-1] if MOCK189["headers"] else {}
    hdrs = {k.lower(): v for k, v in _raw.items()}
    check("检测请求头齐全", hdrs.get("sessionkey") == "SK-TEST"
          and bool(hdrs.get("encryptiontext")) and bool(hdrs.get("signature"))
          and hdrs.get("pkid") == "PK1", hdrs)
    MOCK189["mode"] = "missing"
    st, d, _ = req("POST", base + "/api/check189", {"cas_b64": dd_b64})
    check("检测:云端无文件", d["ok"] and d["data"]["state"] == "missing", d)
    MOCK189["mode"] = "black"
    st, d, _ = req("POST", base + "/api/check189", {"cas_b64": dd_b64})
    check("检测:拉黑原话返回", d["ok"] and d["data"]["state"] == "error"
          and "拉黑" in d["data"]["msg"], d)
    MOCK189["mode"] = "badkey"
    ct._RSA189_CACHE.clear()
    st, d, _ = req("POST", base + "/api/check189", {"cas_b64": dd_b64})
    check("检测:SessionKey 过期提示", (not d["ok"]) and "过期" in d["msg"], d)
    MOCK189["mode"] = "exists"
    check("类型不匹配有预警", b"casWarnFor" in html and b"warn139" in html)
    check("移动所选只写地址栏", b"pick139label" not in html and b"picked139Path" in html)
    cas_creates = [p for (_u, p) in captured["create139"]
                   if str(p.get("name", "")).endswith(".cas")]
    lp = cas_creates[-1] if cas_creates else {}
    check("139 上传分片带 parallelHashCtx",
          bool(lp) and lp["partInfos"][0].get("parallelHashCtx", {}).get("partOffset") == 0,
          lp)

    # t) 移动密码登录回退(移植 OpenList 139 驱动的机制)
    check("AES NIST 向量(ECB-128)",
          ct.aes_ecb_encrypt(bytes.fromhex("6bc1bee22e409f96e93d7e117393172a"),
                             bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
                             ).hex() == "3ad77bb40d7a3660a89ecaf32466ef97")
    st, d, _ = req("POST", base + "/api/settings", {
        "cas139_user": "139user@test", "cas139_pass": "pw139",
        "cas139_mail_cookies": "Os_SSo_Sid=SID-OLD; RMKEY=RK-1; other=x",
        "cas139_auth": _m139_auth(30)})
    check("回退三项已保存且回显到期日",
          d["ok"] and d["data"]["cas139_pass_set"]
          and d["data"]["cas139_mail_cookies_set"]
          and bool(d["data"]["cas139_auth_expiry"]), d)
    st, d, _ = req("POST", base + "/api/m139/list", {"parent": "/"})
    check("健康授权不触发登录/刷新",
          d["ok"] and M139_LOGIN["step1"] == 0 and M139_LOGIN["step3"] == 0
          and M139_LOGIN["refresh"] == 0, M139_LOGIN)
    st, d, _ = req("POST", base + "/api/settings", {"cas139_auth": _m139_auth(1)})
    st, d, _ = req("POST", base + "/api/m139/list", {"parent": "/"})
    check("临期授权自动刷新",
          d["ok"] and M139_LOGIN["refresh"] == 1 and M139_LOGIN["step1"] == 0,
          M139_LOGIN)
    M139_LOGIN["refresh_ok"] = False
    st, d, _ = req("POST", base + "/api/settings", {"cas139_auth": _m139_auth(-1)})
    st, d, _ = req("POST", base + "/api/m139/list", {"parent": "/"})
    check("过期+刷新失败回退密码登录",
          d["ok"] and M139_LOGIN["step1"] == 1 and M139_LOGIN["step2"] == 1
          and M139_LOGIN["step3"] == 1, M139_LOGIN)
    check("step1 密码哈希与账号正确", M139_LOGIN["step1_pw_ok"])
    p3 = M139_LOGIN["step3_plain"]
    check("step3 载荷正确",
          p3.get("msisdn") == "139user@test" and p3.get("dycpwd") == "DYCPWD-TEST"
          and p3.get("secinfo") == hashlib.sha1(
              "fetion.com.cn:DYCPWD-TEST".encode()).hexdigest().upper(), p3)
    saved = cas_web.load_settings()
    check("新授权与合并 Cookie 已回存",
          base64.b64decode(saved["cas139_auth"]).decode().startswith(
              "pc:13800138000:p1|")
          and "Os_SSo_Sid=SID-1" in saved["cas139_mail_cookies"],
          saved["cas139_auth"][:24])
    env_auth = os.environ.pop("CAS139_AUTH", None)
    try:
        st, d, _ = req("POST", base + "/api/settings",
                       {"clear_cas139_auth": True, "clear_cas139_pass": True})
        s1_before, s3_before = M139_LOGIN["step1"], M139_LOGIN["step3"]
        st, d, _ = req("POST", base + "/api/m139/list", {"parent": "/"})
        check("无授权走 Cookie 快速登录",
              d["ok"] and M139_LOGIN["step1"] == s1_before
              and M139_LOGIN["step3"] == s3_before + 1, M139_LOGIN)
    finally:
        if env_auth is not None:
            os.environ["CAS139_AUTH"] = env_auth
    M139_LOGIN["refresh_ok"] = True
    st, d, _ = req("POST", base + "/api/m139/relogin", {})
    check("手动刷新授权接口", d["ok"], d)

    # u) 移动主目录(直连):设置往返 + 按主目录 ID 还原
    st, d, _ = req("POST", base + "/api/settings",
                   {"mobile_home_id": "HOMEID-42",
                    "mobile_home_name": "移动云盘/中转"})
    check("直连主目录已保存",
          d["ok"] and d["data"]["mobile_home_id"] == "HOMEID-42"
          and d["data"]["mobile_home_name"] == "移动云盘/中转", d)
    n_create = len(captured["create139"])
    st, d, _ = req("POST", base + "/api/restore139",
                   {"cas_b64": sample_b64, "parent": "HOMEID-42"})
    check("按直连主目录 ID 还原",
          d["ok"] and len(captured["create139"]) == n_create + 1
          and captured["create139"][-1][1]["parentFileId"] == "HOMEID-42", d)

    # v) 手动刷新的兜底话术
    M139_LOGIN["refresh_ok"] = False
    st, d, _ = req("POST", base + "/api/settings",
                   {"cas139_auth": _m139_auth(30), "clear_cas139_pass": True,
                    "clear_cas139_mail_cookies": True, "cas139_user": ""})
    st, d, _ = req("POST", base + "/api/m139/relogin", {})
    check("有效授权刷新失败给兜底说明", d["ok"] and "有效到" in d["data"]["msg"], d)
    st, d, _ = req("POST", base + "/api/settings", {"cas139_auth": _m139_auth(-1)})
    st, d, _ = req("POST", base + "/api/m139/relogin", {})
    check("过期且无回退时报错指明要填三项",
          not d["ok"] and "MailCookies" in d["msg"], d)
    M139_LOGIN["refresh_ok"] = True

    # w) v2.2.0:设置分两区 + 首页选择器限定挂载目录(前端结构断言)
    import cas_web as cw2
    html = cw2.INDEX_HTML
    check("设置页有天翼/移动两区", "☁️ 天翼云盘" in html and "📱 移动云盘" in html)
    check("天翼区标注 OpenList 接入", "接入方式" in html and "OpenList" in html)
    check("选择器带挂载目录限定", "pickerScope" in html and "pickerEnterRoot" in html)
    check("旧的主目录设置卡已移除", "主目录设置" not in html)

    # x) v2.3.0:移动旁存走直连上传(create→PUT→complete)+ 天翼接入方式
    ct.FILE_COMPLETE_URL = "http://127.0.0.1:%d/hcy/file/complete" % mock_139.server_address[1]
    st, d, _ = req("POST", base + "/api/settings", {"tianyi_access": "openlist"})
    st, d, _ = req("GET", base + "/api/settings")
    check("天翼接入方式设置往返", d["data"].get("tianyi_access") == "openlist", d)
    st, d, _ = req("POST", base + "/api/restore139",
                   {"cas_b64": sample_b64, "parent": "D1", "sidecar": True})
    check("移动还原带旁存成功", d["ok"] and "已保存至同目录" in d["msg"], d)
    check("旁存 .cas 字节经 PUT 直传",
          captured.get("put139") == base64.b64decode(sample_b64),
          str(captured.get("put139"))[:60])
    check("旁存 complete 已调",
          (captured.get("complete139") or {}).get("fileId") == "CASF1",
          captured.get("complete139"))

    # y) v2.4.0:移动多目录设置 + 139 直连扫描 .cas
    st, d, _ = req("POST", base + "/api/settings",
                   {"mobile_dirs_text": "中转 = DIRID-001\nDIRID-002\n坏行 = \n"})
    st, d, _ = req("GET", base + "/api/settings")
    dirs = d["data"].get("mobile_dirs") or []
    check("移动多目录往返", len(dirs) == 2 and dirs[0]["id"] == "DIRID-001"
          and dirs[0]["name"] == "中转" and dirs[1]["id"] == "DIRID-002", dirs)
    st, d, _ = req("POST", base + "/api/m139/scan", {"parent": "/", "recursive": True})
    names = [x["cas_name"] for x in d["data"]] if d["ok"] else []
    check("139 直连扫描找到 cas", d["ok"] and "样本.cas" in names, d)
    it0 = [x for x in d["data"] if x["cas_name"] == "样本.cas"][0]
    check("139 扫描条目可解析", it0["kind"].startswith("mobile")
          and it0["path"].startswith("移动云盘"), it0)
    st, d, _ = req("POST", base + "/api/m139/scan", {"parent": "D1", "recursive": False})
    check("139 扫描指定目录", d["ok"] and len(d["data"]) == 1, d)

    # z) v2.4.1:移动页只列配置目录(无根目录项);选目录按已填路径落点
    check("移动根列表无云盘根目录项",
          "{id:'/', name:'移动云盘根目录'}" not in html)
    check("选目录按已选移动目录直达", "p139Stack=[{id:pid, name:nm}]" in html)

    # aa) v2.4.2:填入移动后地址栏显示 + 生成页限定挂载目录
    check("填入移动后地址栏有显示", "'移动云盘:'+nm" in html)
    check("生成页天翼根归一", "function tianyiRoots()" in html
          and "genEnterRoot" in html and "m139EnterRoot" in html)

    # bb) v2.5.0:新建目录(双云)+ 扫描推送 + 拖拽区
    st, d, _ = req("POST", base + "/api/mkdir", {"path": "/TV/天翼云盘在线/新目录"})
    check("OpenList 新建目录", d["ok"] and captured["mkdir"][-1] == "/TV/天翼云盘在线/新目录", d)
    st, d, _ = req("POST", base + "/api/m139/mkdir", {"parent": "D1", "name": "新目录"})
    lp = captured["create139"][-1][1]
    check("139 新建目录", d["ok"] and lp.get("type") == "folder"
          and lp.get("name") == "新目录" and lp.get("parentFileId") == "D1", d)
    check("扫描推送与拖拽区存在", "pushScanToRestore" in html and "dropzone" in html
          and "scanRestore" not in html)
    hdrs, payload = [c for c in captured["create139"]
                     if str(c[1].get("name") or "").endswith(".mkv")][-1]
    check("139 请求带正确 contentHash", payload["contentHash"] ==
          "a645a49a267973cbf156f5d458bc0f7a08234b00e01e67a83a62831655f24775")
    check("139 请求带 Authorization 与三段签名",
          hdrs.get("Authorization", "").startswith("Basic ")
          and len(hdrs.get("Mcloud-Sign", "").split(",")) == 3, hdrs.get("Mcloud-Sign"))

    # gg) v2.7.0:扫描原目录信息 + 原目录还原入口 + 生成后删除源文件
    st, d, _ = req("POST", base + "/api/scan", {"path": "/扫描", "recursive": True})
    scan_by_name = {x["cas_name"]: x for x in d["data"]} if d["ok"] else {}
    check("OpenList 扫描带原目录", d["ok"]
          and scan_by_name["a.cas"]["source_type"] == "ol"
          and scan_by_name["a.cas"]["source_dir"] == "/扫描"
          and scan_by_name["b.cas"]["source_dir"] == "/扫描/子目录",
          d)
    st, d, _ = req("POST", base + "/api/m139/scan", {"parent": "/", "recursive": True})
    scan139_item = [x for x in d["data"] if x["cas_name"] == "样本.cas"][0] if d["ok"] else {}
    check("139 扫描带原目录 ID", d["ok"]
          and scan139_item.get("source_type") == "139"
          and scan139_item.get("source_parent_id") == "D1"
          and scan139_item.get("source_dir") == "移动云盘/视频",
          scan139_item)
    check("扫描区有原目录还原", "restoreScanInPlace" in html and "原目录还原" in html)
    # hh) v2.7.1:扫描标题改名 + 原文件状态判定 + 还原前跳过
    check("扫描标题已改为扫描网盘CAS", "扫描网盘CAS" in html
          and "扫描网盘目录里的 .cas" not in html)
    check("OpenList 扫描判定原文件状态", d is not None
          and scan_by_name["a.cas"]["original_state"] == "existing"
          and scan_by_name["a.cas"]["original_size"] == 123456
          and scan_by_name["b.cas"]["original_state"] == "name_conflict"
          and scan_by_name["b.cas"]["original_size"] == 999,
          scan_by_name)
    check("139 扫描判定原文件已存在",
          scan139_item.get("original_state") == "existing"
          and scan139_item.get("original_size") == 88188041773,
          scan139_item)
    helper = cas_web._scan_original_state
    check("状态判定:同名同大小", helper({"name": "A.mkv", "size": 10},
          [{"name": " a.mkv ", "size": 10, "is_dir": False}]) == ("existing", 10))
    check("状态判定:同名异大小", helper({"name": "A.mkv", "size": 10},
          [{"name": "A.mkv", "size": 9, "is_dir": False}]) == ("name_conflict", 9))
    check("状态判定:无同名文件", helper({"name": "A.mkv", "size": 10},
          [{"name": "B.mkv", "size": 10, "is_dir": False}]) == ("missing", None))
    check("状态判定:目录不算原文件", helper({"name": "A.mkv", "size": 10},
          [{"name": "A.mkv", "size": 10, "is_dir": True}]) == ("missing", None))
    check("前端含状态刷新与跳过逻辑", all(x in html for x in
          ["refreshScanState", "原文件已存在,已跳过", "同名文件大小不一致,已跳过",
           "scanStateInfo", "全选可还原"]))
    # ii) v2.7.2:状态行不显示 OpenList 地址;.cas 文件不提供生成按钮且接口拒绝
    st, d, _ = req("GET", base + "/api/status")
    check("状态行不带 OpenList 地址", d["ok"]
          and d["data"].get("openlist_msg") == "已连通", d["data"].get("openlist_msg"))
    st, d, _ = req("POST", base + "/api/gen",
                   {"path": "/天翼云盘/某影片.mkv.cas", "size": 100})
    check("OpenList 生成拒绝 .cas 源文件", not d["ok"]
          and "不能生成" in d.get("msg", ""), d)
    st, d, _ = req("POST", base + "/api/m139/gen",
                   {"file_id": "CAS1", "name": "样本.cas",
                    "size": len(MOCK_CAS_BYTES), "parent": "D1"})
    check("139 生成拒绝 .cas 源文件", not d["ok"]
          and "不能生成" in d.get("msg", ""), d)
    check("生成页 .cas 条目无生成按钮", "endsWith('.cas')" in html
          and "生成 CAS" in html)
    # jj) v2.7.3:iOS 文件选择器对未知扩展名 .cas 会置灰,文件输入不设 accept
    casfile_tag = html.split('id="casfile"')[1].split(">")[0] if 'id="casfile"' in html else ""
    check("文件选择不限制扩展名(iOS 可选 .cas)", "accept" not in casfile_tag,
          casfile_tag)
    # kk) v2.7.4:天翼选择器进子目录后可回退到第一级(根面包屑直达 base + 上级按钮)
    check("选择器根面包屑直达第一级", "esc(base)" in html
          and "⇄ 全部目录" in html)
    check("选择器有上级按钮", "pickerUp()" in html and "⬆ 上级" in html)
    # ll) v2.8.0:选目录双云操作统一(移动向天翼看齐)
    check("移动选择器面包屑可点击", all(x in html for x in
          ["render139Crumbs", "p139GoLevel", "p139ToRoots"]))
    check("移动选择器行内选这个与筛选", all(x in html for x in
          ["p139Pick", "p139filter", "render139Picker", "没有匹配的文件夹"]))
    check("移动选择器上级按钮与空目录文案", 'onclick="p139Up()">⬆ 上级' in html
          and "当前层级无子文件夹" in html and "当前目录无子文件夹" not in html)
    check("移动根条目不显示目录 ID", "esc(r.id)" not in html)
    check("生成页移动浏览有上级按钮", "m139UpBtn" in html)
    # mm) v2.9.0:生成页文件夹操作与还原页选择器统一
    check("生成页双云面包屑可点击", all(x in html for x in
          ["renderGenCrumbs", "genGoPath", "genToRoots",
           "renderM139Crumbs", "m139Up("]))
    check("生成页双云有本层筛选", all(x in html for x in
          ["genfilter", "genfilter139", "renderGenEntries", "renderM139Entries",
           "没有匹配的文件或文件夹"]))
    check("生成页底部上级与新建目录", all(x in html for x in
          ['onclick="goUp()">⬆ 上级', 'onclick="m139UpBtn()">⬆ 上级',
           "genMkdir('189')", "genMkdir('139')"]))
    check("生成页直达按钮已删除", "跳到天翼挂载目录" not in html
          and "跳到移动默认目录" not in html and "goHome" not in html
          and "m139GoHome" not in html)
    check("生成页空目录文案统一", "当前目录为空" in html
          and "(空文件夹)" not in html)
    # nn) v2.10.0:卡片标题对称 + 生成页批量多选生成
    check("生成页两卡片标题一致", html.count("浏览网盘 · 生成 CAS") == 2
          and "移动云盘(直连) · 生成 CAS" not in html)
    check("生成页双云批量生成齐备", all(x in html for x in
          ["batchGenOl", "batchGen139", "genCheckAll", "genCheckAll139",
           "genSel", "genSel139", "批量生成 CAS", "genChkChange",
           "genChk139Change"]))
    # oo) v2.11.0:扫描独立选项卡 + 批量打包下载 + 确认对话框
    check("扫描为独立选项卡且位于生成与设置之间",
          'id="tab-scan"' in html and 'id="tabbtn-scan"' in html
          and html.index('id="tabbtn-gen"') < html.index('id="tabbtn-scan"')
          < html.index('id="tabbtn-settings"')
          and html.index('id="tab-gen"') < html.index('id="tab-scan"')
          < html.index('id="tab-settings"')
          and "'scan'" in html)
    check("扫描块已移出还原页",
          html.index("扫描网盘CAS") > html.index('id="tab-scan"'))
    check("批量打包下载齐备", all(x in html for x in
          ["downloadScanZip", "downloadJobsZip", "makeZip", "crc32",
           "dedupeNames", "cas-scan.zip", "cas-jobs.zip", "打包下载所选",
           "批量下载 CAS"]))
    check("删除与清空使用确认对话框", all(x in html for x in
          ["askConfirm", "confirmbox", "confirmDone"])
          and html.count("await askConfirm") >= 2)
    # pp) v2.11.1:扫描区补普通「全选」(不区分原文件状态)
    check("扫描区有普通全选", "scanCheckAllFull" in html
          and 'onclick="scanCheckAllFull()">全选</button>' in html)
    check("任务区有删除源文件", "deleteJobSources" in html and "删除源文件" in html
          and "/api/jobs/delete-source" in html)
    check("旁存文案已书面化", "还原成功后,CAS文件保存至同目录" in html
          and "生成后,CAS文件保存至同目录" in html
          and "把 .cas 也存到目标目录" not in html)
    check("指定设置备注已删除", "天翼 CAS 还到非天翼目录" not in html)

    def wait_job(job_id):
        found = None
        for _ in range(60):
            _st, jobs_resp, _ = req("GET", base + "/api/jobs")
            found = [j for j in jobs_resp["data"] if j["id"] == job_id][0]
            if found["status"] != "running":
                break
            time.sleep(0.5)
        return found

    st, d, _ = req("POST", base + "/api/gen",
                   {"path": "/删除测试/待删源文件.mkv", "size": len(CONTENT),
                    "upload_back": True})
    jid_ol_del = d["data"]["job_id"]
    job = wait_job(jid_ol_del)
    check("删除测试的 OpenList 生成完成", job and job["status"] == "done"
          and bool(job["result"].get("uploaded_to")), job)
    st, d, _ = req("POST", base + "/api/jobs/delete-source", {"ids": [jid_ol_del]})
    check("OpenList 源文件已删除", d["ok"] and d["data"]["deleted"] == 1
          and captured["remove"][-1] == {"dir": "/删除测试", "names": ["待删源文件.mkv"]},
          d)
    job = wait_job(jid_ol_del)
    check("OpenList 删除状态已记录", job["result"].get("source_deleted") is True, job)

    st, d, _ = req("POST", base + "/api/m139/gen",
                   {"file_id": "FDEL", "name": "待删源文件.mkv",
                    "size": len(CONTENT), "parent": "DEL139",
                    "upload_back": True, "path": "删除测试/待删源文件.mkv"})
    jid_139_del = d["data"]["job_id"]
    job = wait_job(jid_139_del)
    check("删除测试的 139 生成完成", job and job["status"] == "done"
          and bool(job["result"].get("uploaded_to")), job)
    trash_before = list(captured["trash139"])
    st, d, _ = req("POST", base + "/api/jobs/delete-source", {"ids": [jid_139_del]})
    check("139 源文件已移入回收站", d["ok"] and d["data"]["deleted"] == 1
          and captured["trash139"] == trash_before + ["FDEL"], d)
    job = wait_job(jid_139_del)
    check("139 删除状态已记录", job["result"].get("source_deleted") is True, job)

    st, d, _ = req("POST", base + "/api/gen",
                   {"path": "/删除测试/待删源文件.mkv", "size": len(CONTENT),
                    "upload_back": False})
    jid_no_up = d["data"]["job_id"]
    job = wait_job(jid_no_up)
    remove_before = list(captured["remove"])
    st, d, _ = req("POST", base + "/api/jobs/delete-source", {"ids": [jid_no_up]})
    check("未保存 cas 的任务禁止删除源文件", d["ok"] and d["data"]["deleted"] == 0
          and "未保存回原目录" in d["data"]["results"][0]["msg"]
          and captured["remove"] == remove_before, d)

    # qq) v2.12.0:批量删除 CAS(从原目录删除任务保存的同名 .cas)
    st, d, _ = req("POST", base + "/api/gen",
                   {"path": "/删除测试/待删源文件.mkv", "size": len(CONTENT),
                    "upload_back": True})
    jid_ol_cas = d["data"]["job_id"]
    job = wait_job(jid_ol_cas)
    check("删CAS测试的 OpenList 生成完成", job and job["status"] == "done"
          and bool(job["result"].get("uploaded_to")), job)
    st, d, _ = req("POST", base + "/api/jobs/delete-cas", {"ids": [jid_ol_cas]})
    check("OpenList 同名 CAS 已从原目录删除", d["ok"] and d["data"]["deleted"] == 1
          and captured["remove"][-1] == {"dir": "/删除测试",
                                         "names": ["待删源文件.mkv.cas"]}, d)
    job = wait_job(jid_ol_cas)
    check("OpenList CAS 删除状态已记录", job["result"].get("cas_deleted") is True
          and not job["result"].get("uploaded_to"), job)
    st, d, _ = req("POST", base + "/api/jobs/delete-cas", {"ids": [jid_ol_del]})
    check("源文件已删除时拒绝删 CAS", d["ok"] and d["data"]["deleted"] == 0
          and "仅剩" in d["data"]["results"][0]["msg"], d)
    st, d, _ = req("POST", base + "/api/m139/gen",
                   {"file_id": "FDEL", "name": "待删源文件.mkv",
                    "size": len(CONTENT), "parent": "DEL139",
                    "upload_back": True, "path": "删除测试/待删源文件.mkv"})
    jid_139_cas = d["data"]["job_id"]
    job = wait_job(jid_139_cas)
    check("删CAS测试的 139 生成完成", job and job["status"] == "done"
          and bool(job["result"].get("uploaded_to")), job)
    trash_before = list(captured["trash139"])
    st, d, _ = req("POST", base + "/api/jobs/delete-cas", {"ids": [jid_139_cas]})
    check("139 同名 CAS 已移入回收站", d["ok"] and d["data"]["deleted"] == 1
          and captured["trash139"] == trash_before + ["CDEL"], d)
    check("批量删除 CAS 前端齐备", all(x in html for x in
          ["deleteJobCas", "批量删除 CAS", "/api/jobs/delete-cas"]))

    # rr) 还原前重命名(v2.13.0):只改 name,哈希不变;两路还原都用新名
    orig_obj = ct.decode_cas_bytes(sample_bytes)
    ren_obj = ct.decode_cas_bytes(ct.rename_cas_bytes(sample_bytes, "新片名.mkv"))
    check("rename_cas_bytes 改名且哈希不变",
          ren_obj["name"] == "新片名.mkv" and ren_obj["sha256"] == orig_obj["sha256"]
          and ren_obj["size"] == orig_obj["size"], ren_obj)
    st, d, _ = req("POST", base + "/api/renamecas",
                   {"cas_b64": sample_b64, "name": "167 4K 改名版.mp4"})
    check("renamecas 接口改名", d["ok"] and d["data"]["name"] == "167 4K 改名版.mp4", d)
    ren_b64 = d["data"]["cas_b64"] if d["ok"] else sample_b64
    st, d, _ = req("POST", base + "/api/renamecas",
                   {"cas_b64": sample_b64, "name": "a/b.mp4"})
    check("renamecas 拒绝带斜杠的名字", not d["ok"], d)
    st, d, _ = req("POST", base + "/api/restore139", {"cas_b64": ren_b64, "parent": "/"})
    check("改名后 restore139 用新名创建",
          d["ok"] and captured["create139"][-1][1]["name"] == "167 4K 改名版.mp4", d)
    ty_bytes = ct.encode_cas({"name": "旧名.mkv", "size": 123456,
                              "md5": "A" * 32, "sliceMd5": "B" * 32, "sha256": "",
                              "recover_pass": "", "create_time": "1700000000"})
    st, d, _ = req("POST", base + "/api/renamecas",
                   {"cas_b64": base64.b64encode(ty_bytes).decode(), "name": "新名.mkv"})
    st, d2, _ = req("POST", base + "/api/restoreol",
                    {"cas_b64": d["data"]["cas_b64"], "cas_name": "新名.mkv.cas",
                     "target": "/天翼云盘"})
    rapid = [b for k, b in captured["seed"] if k == "rapid_upload"][-1]
    seed_obj = ct.decode_cas_bytes(base64.b64decode(rapid["seed_data"]))
    check("改名后 restoreol 种子载荷为新名",
          d2["ok"] and seed_obj.get("name") == "新名.mkv" and seed_obj.get("md5") == "A" * 32, d2)
    captured["seed"].clear()  # 不影响 g) 对种子调用顺序的断言
    html = cw2.INDEX_HTML
    check("前端含重命名入口",
          all(x in html for x in ["renameStart", "renameSave", "/api/renamecas", "重命名"]), "")

    # ss) 还原页移除「填入挂载目录」两个快捷按钮(v2.13.1,选目录已覆盖)
    html = cw2.INDEX_HTML
    check("填入挂载目录按钮已移除",
          "填入天翼挂载目录" not in html and "填入移动云盘挂载目录" not in html
          and "fillHome" not in html, "")
    check("目标目录提示词已更新(v2.15.0)",
          "天翼按钮用天翼挂载目录" not in html
          and "目标目录(不填:天翼用设置里的挂载目录,移动用默认目录)" in html, "")
    check("选目录按 CAS 类型拦截错云标签(v2.15.0)",
          "if(w && (pickerTarget==='target189'||pickerTarget==='inboxsave'||pickerTarget==='inboxbatch'||pickerTarget==='poolsave'||pickerTarget==='poolrestore'))" in html, "")
    check("共享池另存/还原到网盘按钮(v2.28.0)",
          "openPoolSave()" in html and "openPoolRestore()" in html
          and "doPoolSave(p)" in html and "doPoolRestore(p)" in html, "")

    # tt) 记住上次目录(v2.14.0):/api/lastdir 写入,设置接口透出,分云互不覆盖
    st, d, _ = req("POST", base + "/api/lastdir",
                   {"cloud": "189", "target189": "/TV/上次天翼目录"})
    check("lastdir 写天翼", d["ok"] and d["data"]["last_target189"] == "/TV/上次天翼目录", d)
    st, d, _ = req("POST", base + "/api/lastdir",
                   {"cloud": "139", "parent139": "PID9", "parent139_name": "中转"})
    check("lastdir 写移动且不覆盖天翼",
          d["ok"] and d["data"]["last_parent139"] == "PID9"
          and d["data"]["last_cloud"] == "139"
          and d["data"]["last_target189"] == "/TV/上次天翼目录", d)
    st, d, _ = req("GET", base + "/api/settings", None)
    check("设置接口透出上次目录",
          d["ok"] and d["data"]["last_parent139_name"] == "中转"
          and d["data"]["last_target189"] == "/TV/上次天翼目录", d)
    html = cw2.INDEX_HTML
    check("前端含记忆目录逻辑",
          all(x in html for x in ["rememberLastDir", "applyLastDir", "/api/lastdir"]), "")

    # vv) 目录标签删除/地址栏按类型同步/混合 CAS 分组选择(v2.16.0)
    html = cw2.INDEX_HTML
    check("移动默认目录标签已删除",
          "home139label" not in html and "updateHome139Label" not in html, "")
    check("地址栏按类型同步齐备",
          all(x in html for x in ["syncTargetToKinds", "touched189", "touched139"]), "")
    check("混合 CAS 分组选择齐备",
          all(x in html for x in ["isMixed", "applyMixSelection", "全选天翼", "全选移动",
                                  "不能同时还原"]), "")

    # ww) 移动选目录:已选目录按完整路径名重建层级栈(v2.16.1,修上级/面包屑失效)
    html = cw2.INDEX_HTML
    check("移动目录层级栈重建齐备", "seed139Stack" in html, "")

    # xx) 类型警告只限还原选目录,扫描/设置选目录不受还原区 CAS 影响(v2.16.2)
    html = cw2.INDEX_HTML
    check("类型警告限定还原上下文",
          "(pickerTarget==='target189'||pickerTarget==='inboxsave'||pickerTarget==='inboxbatch'||pickerTarget==='poolsave'||pickerTarget==='poolrestore')? casWarnFor(c)" in html, "")

    # yy) Telegram 收件箱(v2.17.0):白名单接收、去重、删除;不影响既有功能
    mock_tg = serve(MockTG)
    cas_web.TG_API = "http://127.0.0.1:%d" % mock_tg.server_address[1]
    st, d, _ = req("POST", base + "/api/settings",
                   {"tg_bot_token": "TESTTOKEN", "tg_allow_id": "42"})
    check("TG 设置可保存", d["ok"], d)
    st, d, _ = req("GET", base + "/api/settings")
    check("TG Token 只报已设置", d["data"]["tg_bot_token_set"] is True
          and d["data"]["tg_allow_id"] == "42", d["data"])
    doc = {"file_id": "F1", "file_name": "扫描到的影片.cas"}
    MOCKTG["updates"] = [{"update_id": 1001, "message": {
        "from": {"id": 42}, "chat": {"id": 42}, "document": doc}}]
    off = cas_web.tg_poll_once("TESTTOKEN", "42", 0)
    check("TG 轮询 offset 推进", off == 1002, off)
    st, d, _ = req("GET", base + "/api/inbox")
    check("TG 文件已存入收件箱", len(d["data"]) == 1
          and d["data"][0]["info"]["name"] == "扫描到的影片.mkv", d["data"])
    check("TG 已回复存入确认", any("已存入收件箱" in (m.get("text") or "")
                                   for m in MOCKTG["sent"]), MOCKTG["sent"])
    inbox_id = d["data"][0]["id"]
    MOCKTG["updates"] = [{"update_id": 1002, "message": {
        "from": {"id": 99}, "chat": {"id": 99}, "document": doc}}]
    cas_web.tg_poll_once("TESTTOKEN", "42", 1002)
    st, d, _ = req("GET", base + "/api/inbox")
    check("非白名单用户文件被忽略", len(d["data"]) == 1, d["data"])
    MOCKTG["updates"] = [{"update_id": 1003, "message": {
        "from": {"id": 42}, "chat": {"id": 42}, "document": doc}}]
    cas_web.tg_poll_once("TESTTOKEN", "42", 1003)
    st, d, _ = req("GET", base + "/api/inbox")
    check("重复文件不重复存入", len(d["data"]) == 1, d["data"])
    st, d, _ = req("POST", base + "/api/inbox/delete", {"ids": [inbox_id]})
    check("收件箱删除", d["ok"] and d["data"]["deleted"] == 1, d)
    st, d, _ = req("GET", base + "/api/inbox")
    check("收件箱已清空", d["data"] == [], d["data"])
    html = cw2.INDEX_HTML
    check("收件箱前端齐备", 'id="tab-inbox"' in html
          and "pushInboxToRestore" in html and 'id="cfgtg"' in html, "")

    # zz) 收件箱另存到网盘(v2.18.0):类型校验与还原一致,保存后回查
    ty_raw = ct.encode_cas({"name": "待删源文件.mkv", "size": 12345,
                            "md5": "A" * 32, "sliceMd5": "B" * 32,
                            "sha256": "", "recover_pass": "",
                            "create_time": 1700000000})
    mb_raw = ct.encode_cas({"name": "样本.mkv", "size": 12345,
                            "md5": "", "sliceMd5": "",
                            "sha256": "c" * 64, "recover_pass": "",
                            "create_time": 1700000000})
    st_ty, it_ty = cas_web.inbox_add("待删源文件.mkv.cas", ty_raw)
    st_mb, it_mb = cas_web.inbox_add("样本.cas", mb_raw)
    check("另存测试 CAS 已入收件箱", st_ty == "added" and st_mb == "added",
          (st_ty, st_mb))
    n_put = len(captured["put"])
    st, d, _ = req("POST", base + "/api/inbox/save",
                   {"id": it_ty["id"], "cloud": "189", "dir": "/删除测试"})
    check("天翼 CAS 另存到天翼目录", d["ok"], d)
    check("另存走 fs/put 且路径正确",
          len(captured["put"]) == n_put + 1
          and urllib.parse.unquote(captured["put"][-1][0])
          == "/删除测试/待删源文件.mkv.cas", captured["put"][-1:])
    st, d, _ = req("POST", base + "/api/inbox/save",
                   {"id": it_ty["id"], "cloud": "139", "parent": "D1"})
    check("天翼 CAS 禁止存移动", not d["ok"] and "移动" in d["msg"], d)
    st, d, _ = req("POST", base + "/api/inbox/save",
                   {"id": it_mb["id"], "cloud": "189", "dir": "/删除测试"})
    check("移动 CAS 禁止存天翼", not d["ok"] and "天翼" in d["msg"], d)
    st, d, _ = req("POST", base + "/api/inbox/save",
                   {"id": it_mb["id"], "cloud": "139", "parent": "D1"})
    check("移动 CAS 另存到移动目录", d["ok"], d)
    html = cw2.INDEX_HTML
    check("另存前端齐备", "openInboxSave" in html and "另存到网盘" in html
          and "/api/inbox/save" in html, "")

    # aaa) 双云启用开关(v2.19.0):默认全开,可单独停用,禁止同时停用
    st, d, _ = req("GET", base + "/api/settings")
    check("启用开关默认全开", d["data"]["tianyi_enabled"] is True
          and d["data"]["mobile_enabled"] is True, d["data"])
    st, d, _ = req("POST", base + "/api/settings", {"tianyi_enabled": False})
    check("可单独停用天翼", d["ok"] and d["data"]["tianyi_enabled"] is False
          and d["data"]["mobile_enabled"] is True, d)
    st, d, _ = req("POST", base + "/api/settings",
                   {"tianyi_enabled": False, "mobile_enabled": False})
    check("允许同时停用两云(前端屏蔽各选项卡)", d["ok"]
          and d["data"]["tianyi_enabled"] is False
          and d["data"]["mobile_enabled"] is False, d)
    st, d, _ = req("POST", base + "/api/settings",
                   {"tianyi_enabled": True, "mobile_enabled": True})
    check("可重新启用两云", d["ok"] and d["data"]["tianyi_enabled"] is True
          and d["data"]["mobile_enabled"] is True, d)
    html = cw2.INDEX_HTML
    check("启用开关前端齐备", 'id="cfgen189"' in html and 'id="cfgen139"' in html
          and "applyCloudVisibility" in html and "未启用" in html
          and "cloudOn" in html and 'id="nb-restore"' in html
          and 'id="nb-inbox"' in html, "")

    # bbb) 收件箱批量另存(v2.20.0):混合时分组全选,选目录只开一次
    html = cw2.INDEX_HTML
    check("批量另存前端齐备", "openInboxBatchSave" in html
          and "doInboxBatchSave" in html and "批量另存到网盘" in html
          and "applyInboxSelection" in html and "inboxMixed" in html
          and "pickerTarget==='inboxbatch'" in html, "")

    # ccc) 139 上传:create 直接返回文件对象(无 exist/分片)时回查确认(v2.20.1)
    basic = cas_web.m139_basic()
    r = ct.upload_139_bytes(basic, "HITDIR", "命中形状.cas", b"cas-bytes")
    check("文件对象形状按命中处理", r.get("exist") is True
          and r.get("fileId") == "FIDHIT", r)
    try:
        ct.upload_139_bytes(basic, "HITDIR", "假命中.cas", b"cas-bytes")
        check("回查不到仍报失败", False, "应当抛出异常")
    except RuntimeError as e:
        check("回查不到仍报失败", "未返回上传地址" in str(e), str(e))

    # ddd) 通用另存接口 + 单份推送/生成区批量另存前端(v2.21.0)
    import base64 as _b64
    both_raw = ct.encode_cas({"name": "待删源文件.mkv", "size": 12345,
                              "md5": "A" * 32, "sliceMd5": "B" * 32,
                              "sha256": "d" * 64, "recover_pass": "",
                              "create_time": 1700000000})
    st, d, _ = req("POST", base + "/api/savecas",
                   {"cas_b64": _b64.b64encode(both_raw).decode(),
                    "cloud": "189", "dir": "/删除测试",
                    "file_name": "待删源文件.mkv.cas"})
    check("通用另存:双填存天翼", d["ok"], d)
    st, d, _ = req("POST", base + "/api/savecas",
                   {"cas_b64": _b64.b64encode(ty_raw).decode(),
                    "cloud": "139", "parent": "D1",
                    "file_name": "待删源文件.mkv.cas"})
    check("通用另存:天翼版禁止存移动", not d["ok"] and "移动" in d["msg"], d)
    st, d, _ = req("POST", base + "/api/savecas",
                   {"cas_b64": _b64.b64encode(mb_raw).decode(),
                    "cloud": "189", "dir": "/删除测试",
                    "file_name": "样本.cas"})
    check("通用另存:移动版禁止存天翼", not d["ok"] and "天翼" in d["msg"], d)
    st, d, _ = req("POST", base + "/api/savecas",
                   {"cas_b64": _b64.b64encode(mb_raw).decode(),
                    "cloud": "139", "parent": "D1",
                    "file_name": "样本.cas"})
    check("通用另存:移动版存移动", d["ok"], d)
    html = cw2.INDEX_HTML
    check("单份推送与生成区批量另存前端齐备", "pushOneInbox" in html
          and "openGenBatchSave" in html and "doGenBatchSave" in html
          and "/api/savecas" in html and "genbatch" in html, "")

    # eee) 四个列表关键字筛选(v2.22.0)
    html = cw2.INDEX_HTML
    check("关键字筛选前端齐备", "kwMatch" in html and "applyListFilter" in html
          and 'id="batchfilter"' in html and 'id="scanfilter"' in html
          and 'id="jobfilter"' in html and 'id="inboxfilter"' in html
          and "applyBatchFilter" in html and "applyScanFilter" in html
          and "applyJobFilter" in html and "applyInboxFilter" in html
          and "rowVisible" in html, "")

    # fff) 还原区与收件箱默认不勾选(v2.23.0)
    html = cw2.INDEX_HTML
    check("默认不勾选规则齐备", "it.checked" in html
          and "if(isMixed()) applyMixSelection('ty')" not in html
          and "if(inboxMixed()) applyInboxSelection('ty')" not in html
          and "仅还原已勾选的" in html, "")

    # ggg) 混合判定按筛选后可见行计算(v2.24.0)
    html = cw2.INDEX_HTML
    check("可见行混合判定齐备", "inboxVisMixed" in html
          and "batchVisMixed" in html and "renderInboxSelRow" in html
          and "updateBatchHead" in html and 'id="mixTy"' in html, "")

    # hhh) 还原区全选/全不选按钮(v2.25.0)
    html = cw2.INDEX_HTML
    check("还原区按钮式全选齐备", 'id="selAllBtn"' in html
          and 'onclick="batchAll(true)"' in html
          and 'onclick="batchAll(false)"' in html
          and 'id="batchall"' not in html, "")

    # iii) 筛选提示词写明空格分隔,不用斜杠(v2.25.1)
    html = cw2.INDEX_HTML
    check("筛选提示词无斜杠误导", "多个关键字用空格分隔" in html
          and "仙逆 / S01E16" not in html, "")

    # jjj) 收件箱清空按钮(v2.26.0)
    html = cw2.INDEX_HTML
    check("清空收件箱前端齐备", "clearInbox" in html and "清空收件箱" in html, "")

    # kkk) 共享池接入(可选功能,默认关闭;地址/客户端 ID 由用户填写)
    POOL_CAS[9001] = ct.encode_cas({
        "name": "测试剧.S01E01.mkv", "size": 1234567, "md5": "A" * 32,
        "sliceMd5": "B" * 32, "sha256": "", "recover_pass": "",
        "create_time": "1794055893"})
    POOL_CAS[9002] = ct.encode_cas({
        "name": "测试剧.S01E02.mkv", "size": 2345678, "md5": "C" * 32,
        "sliceMd5": "D" * 32, "sha256": "", "recover_pass": "",
        "create_time": "1794055893"})
    mock_pool = serve(MockPool)
    pool_base = "http://127.0.0.1:%d" % mock_pool.server_address[1]
    st, d, _ = req("POST", base + "/api/settings",
                   {"pool_base_url": pool_base, "pool_client_id": "test-client-id"})
    check("共享池设置保存且未授权", d["ok"] and d["data"]["pool_authorized"] is False
          and d["data"]["pool_base_url"] == pool_base, d)
    st, d, _ = req("POST", base + "/api/pool/device", {})
    check("共享池设备码发起", d["ok"] and d["data"]["user_code"] == "ABCD1234"
          and POOL_STATE["device_body"]["client_id"] == "test-client-id"
          and POOL_STATE["device_body"]["scope"] == "catalog:read issues:write quota:read"
          and bool(POOL_STATE["device_body"].get("device_id"))
          and POOL_STATE["device_body"].get("device_name") == "NAS", d)
    dev_code = d["data"]["device_code"]
    st, d, _ = req("POST", base + "/api/pool/token", {"device_code": dev_code})
    check("共享池授权等待中", d["ok"] and d["data"].get("pending") is True, d)
    st, d, _ = req("POST", base + "/api/pool/token", {"device_code": dev_code})
    check("共享池授权成功并取账号名", d["ok"] and d["data"]["authorized"] is True
          and d["data"]["account"] == "tester", d)
    st, d, _ = req("GET", base + "/api/settings")
    check("共享池已授权且令牌不回显", d["data"]["pool_authorized"] is True
          and "pool_access_token" not in d["data"]
          and "pool_refresh_token" not in d["data"], d)
    st, d, _ = req("GET", base + "/api/pool/catalog?page=1")
    check("共享池目录浏览归一化", d["ok"] and len(d["data"]["items"]) == 2
          and d["data"]["items"][0]["title"] == "测试剧"
          and d["data"]["items"][0]["poster"].endswith("/p1.jpg")
          and d["data"]["items"][1]["media_type"] == "movie", d)
    st, d, _ = req("GET", base + "/api/pool/search?q=" + urllib.parse.quote("测试剧"))
    check("共享池搜索", d["ok"] and len(d["data"]["items"]) == 1, d)
    st, d, _ = req("GET", base + "/api/pool/series?tmdb_id=101&media_type=tv")
    check("共享池详情按季集解析源", d["ok"] and len(d["data"]["entries"]) == 2
          and d["data"]["entries"][0]["entry_id"] == 9001
          and d["data"]["entries"][0]["season"] == 1
          and d["data"]["entries"][1]["episode"] == 2
          and "S01E01" in d["data"]["entries"][0]["name"]
          and d["data"]["meta"]["title"] == "测试剧"
          and d["data"]["seasons"] == [1], d)
    st, d, _ = req("POST", base + "/api/pool/issue", {"entry_ids": [9001]})
    check("共享池单取 CAS(下载地址)", d["ok"] and len(d["data"]["items"]) == 1
          and d["data"]["items"][0]["info"]["name"] == "测试剧.S01E01.mkv"
          and "tianyi" in d["data"]["items"][0]["info"]["kind"], d)
    st, d, _ = req("POST", base + "/api/pool/issue", {"entry_ids": [9001, 9002]})
    check("共享池批量取 CAS(地址+内嵌)", d["ok"] and len(d["data"]["items"]) == 2
          and d["data"]["items"][1]["info"]["name"] == "测试剧.S01E02.mkv", d)
    st, d, _ = req("POST", base + "/api/pool/issue",
                   {"entry_ids": [9001], "names": {"9001": "测试剧.S01E01.4K"}})
    check("共享池取用按剧名集号改名", d["ok"]
          and d["data"]["items"][0]["info"]["name"] == "测试剧.S01E01.4K.mkv", d)
    # STRM:配置目录后生成文件树,点播解析 302 到直链,错令牌 403
    st, d, _ = req("POST", base + "/api/settings",
                   {"strm_dir": "/NAS/strm", "strm_temp_dir": "/TV/中转",
                    "strm_base_url": "http://192.168.111.2:8099"})
    check("STRM 设置保存", d["ok"] and d["data"]["strm_dir"] == "/NAS/strm", d)
    put_before = len(captured["put"])
    st, d, _ = req("POST", base + "/api/pool/strm",
                   {"tmdb_id": 101, "media_type": "tv",
                    "title": "测试剧", "year": 2026})
    check("STRM 生成", d["ok"] and d["data"]["count"] >= 1, d)
    strm_puts = [(urllib.parse.unquote(p or ""), b)
                 for p, b in captured["put"][put_before:]]
    check("STRM 文件路径与内容",
          any(p.endswith(".strm") and b"/play/" in b and b"t=" in b
              for p, b in strm_puts), strm_puts)
    check("STRM 文件名带年份",
          any("(2026).S" in p and p.endswith(".strm") for p, b in strm_puts),
          strm_puts)
    play_url = [b.decode() for p, b in strm_puts if p.endswith(".strm")][0]
    play_path = play_url.split("8099", 1)[1]
    class _NoRedir(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(_NoRedir)
    try:
        opener.open(base + play_path, timeout=30)
        play_status, play_loc = 200, ""
    except urllib.error.HTTPError as e:
        play_status, play_loc = e.code, e.headers.get("Location") or ""
    check("STRM 单个点播直接 302 直链", play_status == 302 and "/raw" in play_loc,
          (play_status, play_loc))
    check("STRM 点播 CAS 归档到同目录",
          any(urllib.parse.unquote(p or "").endswith(".mkv.cas")
              for p, b in captured["put"][put_before:]),
          captured["put"][put_before:])
    st, d, _ = req("POST", base + "/api/pool/strm/follow",
                   {"action": "add", "tmdb_id": 101, "media_type": "tv",
                    "title": "测试剧", "year": 2026})
    check("追剧加入并生成", d["ok"] and d["data"]["following"]
          and d["data"]["count"] >= 1, d)
    st, d, _ = req("GET", base + "/api/pool/strm/follows")
    check("追剧列表", d["ok"] and len(d["data"]) == 1, d)
    st, d, _ = req("POST", base + "/api/pool/strm/check", {})
    check("追剧检查无新集", d["ok"] and d["data"]["updates"] == [], d)
    st, d, _ = req("POST", base + "/api/pool/strm/follow",
                   {"action": "remove", "tmdb_id": 101})
    check("取消追剧", d["ok"] and not d["data"]["following"], d)
    st, d, _ = req("POST", base + "/api/settings",
                   {"strm_check_cron": "30 3 * * *", "strm_temp_keep_days": "7",
                    "strm_antiprobe": "0"})
    check("cron/保留天数/防刮削保存",
          d["ok"] and d["data"]["strm_check_cron"] == "30 3 * * *"
          and d["data"]["strm_temp_keep_days"] == "7"
          and d["data"]["strm_antiprobe"] is False, d)
    st, d, _ = req("POST", base + "/api/settings",
                   {"strm_check_cron": "0 4 * * *", "strm_temp_keep_days": "30",
                    "strm_antiprobe": "1"})
    st, d, _ = req("POST", base + "/api/pool/strm/cleanup", {})
    check("中转目录清理接口", d["ok"] and "removed" in d["data"], d)
    st, d, _ = req("GET", base + "/play/9001?t=wrong-token")
    check("STRM 错令牌 403", st == 403, (st, d))
    st, d, _ = req("GET", base + "/api/pool/diag")
    check("共享池诊断仅结构无令牌", d["ok"] and "catalog" in d["data"]
          and "at1" not in json.dumps(d["data"]), d)
    html = cw2.INDEX_HTML
    check("共享池前端齐备且不预置站点信息", "tabbtn-pool" in html
          and "cfgpoolurl" in html and "poolConnect" in html
          and 'id="cfgpoolurl" placeholder="如 https://example.com"' in html
          and 'id="cfgpoolcid" placeholder="应用登记后获得的 client_id"' in html, "")
    st, d, _ = req("POST", base + "/api/settings", {"pool_client_id": "other-client-id"})
    check("共享池改客户端 ID 清除授权", d["ok"] and d["data"]["pool_authorized"] is False, d)
    req("POST", base + "/api/settings", {"pool_client_id": "test-client-id"})
    st, d, _ = req("POST", base + "/api/pool/device", {})
    dev_code = d["data"]["device_code"]
    req("POST", base + "/api/pool/token", {"device_code": dev_code})
    st, d, _ = req("POST", base + "/api/pool/token", {"device_code": dev_code})
    check("共享池重新授权", d["ok"] and d["data"]["authorized"] is True, d)
    st, d, _ = req("POST", base + "/api/pool/disconnect", {})
    st2, d2, _ = req("GET", base + "/api/settings")
    check("共享池断开清除令牌", d["ok"] and d2["data"]["pool_authorized"] is False, d2)
    st, d, _ = req("GET", base + "/api/pool/catalog?page=1")
    check("共享池未授权浏览报错", not d["ok"] and "授权" in d["msg"], d)

    # g) 还原到天翼(经 mock OpenList 种子接口)
    st, d, _ = req("POST", base + "/api/restore189",
                   {"cas_b64": base64.b64encode(cas_bytes).decode(),
                    "cas_name": cas_file, "target": "/天翼云盘/电影"})
    check("restore189 成功", d["ok"], d)
    kinds = [k for k, _ in captured["seed"]]
    rapid = [b for k, b in captured["seed"] if k == "rapid_upload"][-1]
    check("种子接口先预检后秒传", kinds == ["capabilities", "rapid_upload"], kinds)
    check("rapid_upload 载荷正确",
          rapid["path"] == "/天翼云盘/电影" and rapid["file_name"] == cas_file
          and base64.b64decode(rapid["seed_data"]) == cas_bytes)

    # j) 经 OpenList 通用还原(移动版 cas -> 移动挂载目录,交给 OpenList 预检裁决)
    before = len([1 for k, _ in captured["seed"] if k == "rapid_upload"])
    st, d, _ = req("POST", base + "/api/restoreol",
                   {"cas_b64": sample_b64, "cas_name": "sample.cas", "target": "/移动云盘/电影"})
    check("restoreol 提交成功", d["ok"], d)
    rapids = [b for k, b in captured["seed"] if k == "rapid_upload"]
    check("restoreol 载荷指向移动挂载",
          len(rapids) == before + 1 and rapids[-1]["path"] == "/移动云盘/电影"
          and base64.b64decode(rapids[-1]["seed_data"]) == sample_bytes)

    # k) zip 解包出多个 cas + 还原后核验 + 空目标默认根目录
    import io as _io, zipfile as _zf
    buf = _io.BytesIO()
    with _zf.ZipFile(buf, "w") as z:
        z.writestr("a.cas", sample_bytes)
        z.writestr("sub/b.cas", sample_bytes)
        z.writestr("readme.txt", "ignore me")
    st, d, _ = req("POST", base + "/api/unzipcas",
                   {"zip_b64": base64.b64encode(buf.getvalue()).decode()})
    check("unzipcas 取出 2 份 cas", d["ok"] and len(d["data"]) == 2
          and sorted(x["name"] for x in d["data"]) == ["a.cas", "b.cas"]
          and all(base64.b64decode(x["cas_b64"]) == sample_bytes for x in d["data"]), d)
    st, d, _ = req("POST", base + "/api/exists", {"path": "/天翼云盘", "name": FNAME})
    check("exists 命中已有文件", d["ok"] and d["data"]["found"] is True, d)
    st, d, _ = req("POST", base + "/api/exists", {"path": "/天翼云盘", "name": "nope.bin"})
    check("exists 未命中不存在文件", d["ok"] and d["data"]["found"] is False, d)
    st, d, _ = req("POST", base + "/api/restore189",
                   {"cas_b64": base64.b64encode(cas_bytes).decode(),
                    "cas_name": cas_file, "target": ""})
    rapid = [b for k, b in captured["seed"] if k == "rapid_upload"][-1]
    check("空目标默认提交到根目录 /", d["ok"] and rapid["path"] == "/", d)
    nput = len(captured["put"])
    st, d, _ = req("POST", base + "/api/sidecar",
                   {"dir": "/天翼云盘/中转", "video_name": FNAME, "cas_b64": sample_b64})
    check("sidecar 存到视频旁边", d["ok"] and len(captured["put"]) == nput + 1
          and urllib.parse.unquote(captured["put"][-1][0]) == "/天翼云盘/中转/" + FNAME + ".cas"
          and captured["put"][-1][1] == sample_bytes, d)

    # m) 扫描目录里的 cas
    st, d, _ = req("POST", base + "/api/scan", {"path": "/扫描", "recursive": True})
    check("扫描递归找到 2 份 cas", d["ok"] and len(d["data"]) == 2
          and sorted(x["cas_name"] for x in d["data"]) == ["a.cas", "b.cas"]
          and all(x["name"] == "扫描到的影片.mkv" and x["kind"] for x in d["data"])
          and all(base64.b64decode(x["cas_b64"]) == SCAN_CAS for x in d["data"]), d)
    st, d, _ = req("POST", base + "/api/scan", {"path": "/扫描", "recursive": False})
    check("扫描不递归只找到 1 份", d["ok"] and len(d["data"]) == 1, d)

    # l) 设置:主目录读写
    st, d, _ = req("GET", base + "/api/settings")
    check("设置默认为空", d["ok"] and d["data"]["tianyi_home"] == "" and d["data"]["mobile_home"] == "", d)
    st, d, _ = req("POST", base + "/api/settings",
                   {"tianyi_home": "/TV/天翼云盘在线/", "mobile_home": "/TV/移动云盘"})
    check("设置保存(尾斜杠归一)", d["ok"] and d["data"]["tianyi_home"] == "/TV/天翼云盘在线"
          and d["data"]["mobile_home"] == "/TV/移动云盘", d)
    st, d, _ = req("GET", base + "/api/settings")
    check("设置回读一致", d["ok"] and d["data"]["mobile_home"] == "/TV/移动云盘", d)
    st, d, _ = req("POST", base + "/api/settings", {"tianyi_home": "相对路径", "mobile_home": ""})
    check("设置拒绝无斜杠路径", not d["ok"], d)
    st, d, _ = req("POST", base + "/api/settings",
                   {"tianyi_paths": ["/TV/天翼云盘在线/", "/天翼云盘", "/TV/天翼云盘在线"],
                    "mobile_paths": "/TV/移动云盘\n/移动云盘"})
    check("云盘路径清单保存(去重/归一)", d["ok"]
          and d["data"]["tianyi_paths"] == ["/TV/天翼云盘在线", "/天翼云盘"]
          and d["data"]["mobile_paths"] == ["/TV/移动云盘", "/移动云盘"], d)
    st, d, _ = req("POST", base + "/api/settings", {"tianyi_paths": ["相对路径"]})
    check("云盘路径拒绝无斜杠", not d["ok"], d)

    # n) 配置存后台:页面设置优先、密钥不回显、口令可设可清
    st, d, _ = req("POST", base + "/api/settings",
                   {"openlist_url": "http://127.0.0.1:%d" % ol_port,
                    "cas139_phone": "13900001111", "openlist_token": "settings-token-xyz"})
    check("设置保存网盘配置", d["ok"] and d["data"]["openlist_url"].endswith(str(ol_port))
          and d["data"]["cas139_phone"] == "13900001111" and d["data"]["openlist_token_set"] is True, d)
    check("设置不回显密钥明文", "openlist_token" not in d["data"] and "cas139_auth" not in d["data"]
          and "web_pw_hash" not in d["data"], d["data"])
    st, d, _ = req("GET", base + "/api/status")
    check("用页面配置仍连通 OpenList", d["ok"] and d["data"]["openlist_ok"] is True, d)
    st, d, _ = req("POST", base + "/api/settings", {"web_password": "pw-from-settings"})
    check("设置页可设访问口令", d["ok"] and d["data"]["web_password_set"] is True, d)
    st, d, _ = req("GET", base + "/api/status")
    check("设口令后未登录被拒(后台口令)", st == 401, st)
    st, d, hdrs = req("POST", base + "/api/login", {"password": "pw-from-settings"})
    cookie2 = hdrs.get("Set-Cookie", "")
    check("后台口令可登录", d["ok"] and "cas_sess=" in cookie2, d)
    st, d, _ = req("POST", base + "/api/settings", {"clear_web_password": True},
                   headers={"Cookie": cookie2.split(";")[0]})
    check("可清除后台口令", d["ok"] and d["data"]["web_password_set"] is False, d)
    st, d, _ = req("GET", base + "/api/status")
    check("清除口令后恢复免登录", st == 200 and d["ok"], d)

    # o) Token 保存前校验:坏 token 不落盘、Bearer 前缀自动剥离
    st, d, _ = req("POST", base + "/api/settings", {"openlist_token": "bad-token"})
    check("无效 token 被保存校验拒绝", not d["ok"] and "token is invalidated" in d["msg"], d)
    st, d, _ = req("GET", base + "/api/settings")
    check("拒绝后旧 token 仍在生效", d["ok"] and d["data"]["openlist_token_set"] is True
          and d["data"]["openlist_token_source"] == "页面设置", d)
    st, d, _ = req("POST", base + "/api/settings", {"openlist_token": "Bearer settings-token-xyz"})
    check("粘贴带 Bearer 前缀可自动剥离", d["ok"], d)

    # i) 口令保护
    cas_web.WEB_PASSWORD = "pw123"
    st, d, _ = req("GET", base + "/api/status")
    check("设口令后未登录被拒", st == 401, st)
    st, d, _ = req("POST", base + "/api/login", {"password": "wrong"})
    check("错误口令被拒", d["ok"] is False)
    st, d, hdrs = req("POST", base + "/api/login", {"password": "pw123"})
    cookie = hdrs.get("Set-Cookie", "")
    check("正确口令发 cookie", d["ok"] and "cas_sess=" in cookie, cookie)
    st, d, _ = req("GET", base + "/api/status", headers={"Cookie": cookie.split(";")[0]})
    check("带 cookie 可访问", st == 200 and d["ok"])
    cas_web.WEB_PASSWORD = ""

    print("ALL PASS")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cas_web.py — cas_tool 的 Web 后台(iOS 友好),配合 cas_tool.py 使用。

设计:
  - 网盘访问全部走 OpenList 接口(OPENLIST_URL / OPENLIST_TOKEN),
    等于复用你在 OpenList 里已经配好的全部挂载(天翼 189pc、移动、本地等):
    浏览目录、流式下载算哈希生成 .cas、把 .cas 上传回网盘、种子秒传保存。
  - 移动版 .cas 还原仍直调 139 接口(CAS139_PHONE / CAS139_AUTH),
    因为 OpenList 的种子秒传保存没有接移动 CAS。
  - v1.5.0 起不再保存本地 cas 库:生成的 .cas 在任务里直接下载,或上传回
    网盘原文件旁边;还原确认成功后 .cas 也旁存到视频同目录。服务端数据目录
    (CAS_DATA_DIR,容器里是 /data)只存设置(天翼/移动主目录)。
  - 页面为单文件原生 HTML/CSS/JS,大按钮、响应式,针对 iPhone Safari 操作优化。

环境变量:
  OPENLIST_URL / OPENLIST_TOKEN   必需(网盘挂载接口)
  CAS139_PHONE / CAS139_AUTH      移动还原时必需(或 YDYP_PHONE / YDYP_AUTH)
  WEB_PASSWORD                    可选:设置后打开页面需要先输口令(局域网也建议设)
  PORT                            默认 8099
  CAS_DATA_DIR                    默认 ./data(容器里 /data)
"""

import base64
import hashlib
import io
import json
import os
import re
import zipfile
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cas_tool as ct

VERSION = "2.45.85"
PORT = int(os.environ.get("PORT", "8099"))
DATA_DIR = os.environ.get("CAS_DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
WEB_PASSWORD = os.environ.get("WEB_PASSWORD", "")
MIB = 1024 * 1024

os.makedirs(DATA_DIR, exist_ok=True)

# ---------------------------------------------------------------------------
# OpenList 接口
# ---------------------------------------------------------------------------

def ol_cfg():
    return effective_openlist()


def ol_post(route, payload):
    base, token = ol_cfg()
    if not base or not token:
        raise RuntimeError("未配置 OPENLIST_URL / OPENLIST_TOKEN")
    st, txt = ct.openlist_post(base, token, route, payload)
    try:
        resp = json.loads(txt)
    except ValueError:
        raise RuntimeError("OpenList %s 返回非 JSON (HTTP %s)" % (route, st))
    if resp.get("code") != 200:
        raise RuntimeError("OpenList %s 失败: %s" % (route, resp.get("message") or txt[:200]))
    return resp.get("data")


def ol_list(path, refresh=False):
    content, page = [], 1
    while True:
        data = ol_post("/fs/list", {"path": path, "page": page,
                                    "per_page": 1000,
                                    "refresh": bool(refresh) and page == 1})
        batch = (data or {}).get("content") or []
        seen = {e.get("name") for e in content}
        fresh = [e for e in batch if e.get("name") not in seen]
        content.extend(fresh)
        if not fresh:
            break
        page += 1
    return [{"name": e.get("name", ""), "size": e.get("size", 0),
             "is_dir": bool(e.get("is_dir")), "id": e.get("id", ""),
             "modified": e.get("modified") or ""} for e in content]


def ol_get(path):
    return ol_post("/fs/get", {"path": path})


def ol_storages():
    base, token = ol_cfg()
    if not base or not token:
        raise RuntimeError("未配置 OpenList")
    req = urllib.request.Request(base.rstrip("/") + "/api/admin/storage/list",
                                 headers={"Authorization": token})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as e:
        raise RuntimeError("读取 OpenList 存储列表失败: %s" % e)
    if data.get("code") != 200:
        raise RuntimeError("读取 OpenList 存储列表失败: %s"
                           % (data.get("message") or data.get("code")))
    return (data.get("data") or {}).get("content") or []


def ol_download_iter(path, info=None):
    """流式下载 OpenList 里的一个文件,逐块 yield bytes。
    先用 fs/get 的 raw_url;失败再退回 /d/<path> 带令牌。"""
    base, token = ol_cfg()
    if info is None:
        info = ol_get(path)
    raw_url = (info or {}).get("raw_url") or ""
    urls = []
    if raw_url:
        urls.append((raw_url, {}))
    urls.append((base.rstrip("/") + "/d" + urllib.parse.quote(path),
                 {"Authorization": token}))
    last_err = None
    for url, headers in urls:
        try:
            req = urllib.request.Request(url, headers=headers)
            resp = urllib.request.urlopen(req, timeout=120)
            return resp  # 调用方负责 read/close
        except Exception as e:  # noqa: BLE001
            last_err = e
    raise RuntimeError("下载 %s 失败: %s" % (path, last_err))


def ol_put(path, data: bytes):
    base, token = ol_cfg()
    url = base.rstrip("/") + "/api/fs/put"
    req = urllib.request.Request(url, data=data, method="PUT", headers={
        "Authorization": token,
        "File-Path": urllib.parse.quote(path),
        "Content-Type": "application/octet-stream",
    })
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            txt = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
    resp_json = json.loads(txt)
    if resp_json.get("code") != 200:
        raise RuntimeError("上传 %s 失败: %s" % (path, resp_json.get("message") or txt[:200]))


# ---------------------------------------------------------------------------
# 任务(后台生成 .cas,带进度)
# ---------------------------------------------------------------------------

JOBS = {}
JOBS_LOCK = threading.Lock()


def _jobs_file():
    return os.path.join(DATA_DIR, "jobs.json")


_JOBS_SAVE_LAST = [0.0]


def _save_jobs(force=False):
    """任务历史落盘(保留最近 100 条),刷新/重启不丢;只存记录,
    不涉及任何已生成的文件。"""
    now = time.time()
    if not force and now - _JOBS_SAVE_LAST[0] < 2:
        return
    _JOBS_SAVE_LAST[0] = now
    try:
        with JOBS_LOCK:
            items = sorted(JOBS.values(), key=lambda j: -j["ts"])[:100]
        tmp = _jobs_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
        os.replace(tmp, _jobs_file())
    except OSError:
        pass


def _load_jobs():
    try:
        with open(_jobs_file(), encoding="utf-8") as f:
            items = json.load(f)
    except (OSError, ValueError):
        return
    with JOBS_LOCK:
        for j in items:
            if j.get("status") == "running":
                j["status"] = "error"
                j["message"] = "服务重启,任务中断"
            JOBS[j["id"]] = j


_load_jobs()


def job_new(kind, title, path="", source=None):
    jid = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[jid] = {"id": jid, "kind": kind, "title": title, "status": "running",
                     "progress": None, "message": "", "result": None,
                     "path": path, "source": source or {},
                     "ts": int(time.time())}
    _save_jobs(force=True)
    return jid


def job_update(jid, **kw):
    with JOBS_LOCK:
        if jid in JOBS:
            JOBS[jid].update(kw)
    _save_jobs(force=("status" in kw))


def _split_ol_path(path):
    path = (path or "").rstrip("/")
    if "/" not in path:
        return "/", path
    parent, name = path.rsplit("/", 1)
    return parent or "/", name


def _job_source(job):
    """生成任务的源文件定位信息；旧任务仅 OpenList 类型可由 path 补齐。"""
    source = job.get("source") or {}
    if source:
        return source
    if job.get("kind") == "gen" and job.get("path"):
        parent, name = _split_ol_path(job["path"])
        return {"type": "ol", "path": job["path"], "dir": parent, "name": name}
    return {}


_SOURCE_DELETING = set()
_SOURCE_DELETING_LOCK = threading.Lock()


def delete_job_source(jid):
    with _SOURCE_DELETING_LOCK:
        if jid in _SOURCE_DELETING:
            raise RuntimeError("该任务的源文件正在删除")
        _SOURCE_DELETING.add(jid)
    try:
        return _delete_job_source_once(jid)
    finally:
        with _SOURCE_DELETING_LOCK:
            _SOURCE_DELETING.discard(jid)


def _delete_job_source_once(jid):
    """删除一个已生成任务的源文件本体。

    仅处理已完成且结果显示 .cas 已保存回原目录的任务；删除前再次
    列源目录确认同名 .cas 仍在，避免源文件与 .cas 同时丢失。
    """
    with JOBS_LOCK:
        job = json.loads(json.dumps(JOBS.get(jid) or {}))
    if not job:
        raise RuntimeError("任务不存在")
    if job.get("kind") not in ("gen", "gen139"):
        raise RuntimeError("该任务不是生成任务")
    if job.get("status") != "done":
        raise RuntimeError("任务尚未生成完成")
    result = job.get("result") or {}
    if not result.get("uploaded_to"):
        raise RuntimeError(".cas 未保存回原目录，不能删除源文件")
    if result.get("source_deleted"):
        return "源文件已删除"
    source = _job_source(job)
    name = source.get("name") or result.get("name") or ""
    if not name:
        raise RuntimeError("任务缺少源文件信息，不能删除")
    cas_name = name + ".cas"
    if source.get("type") == "ol":
        parent = source.get("dir") or _split_ol_path(source.get("path") or "")[0]
        entries = ol_list(parent, refresh=True)
        if not any(e.get("name") == cas_name and not e.get("is_dir")
                   for e in entries):
            raise RuntimeError("源目录未找到已保存的 .cas，已取消删除")
        ol_post("/fs/remove", {"dir": parent, "names": [name]})
    elif source.get("type") == "139":
        parent = source.get("parent") or ""
        file_id = source.get("file_id") or ""
        if not parent or not file_id:
            raise RuntimeError("任务缺少移动云盘源文件标识，不能删除")
        entries = ct.list_139_files(m139_basic(), parent)
        if not any(e.get("name") == cas_name and not e.get("is_dir")
                   for e in entries):
            raise RuntimeError("源目录未找到已保存的 .cas，已取消删除")
        ct.trash_139(m139_basic(), file_id)
    else:
        raise RuntimeError("任务缺少源文件定位信息，不能删除")
    with JOBS_LOCK:
        current = JOBS.get(jid)
        if not current:
            return "源文件已删除"
        new_result = dict(current.get("result") or {})
        new_result["source_deleted"] = True
        current["result"] = new_result
    _save_jobs(force=True)
    return "源文件已删除"


def delete_job_cas(jid):
    """删除一个已生成任务保存在源目录中的同名 .cas 文件。

    仅处理已完成且 .cas 已保存回原目录的任务;源文件已删除的任务
    仅剩 .cas,拒绝删除,避免数据完全丢失。源文件本身不受影响。
    """
    with JOBS_LOCK:
        job = json.loads(json.dumps(JOBS.get(jid) or {}))
    if not job:
        raise RuntimeError("任务不存在")
    if job.get("kind") not in ("gen", "gen139"):
        raise RuntimeError("该任务不是生成任务")
    if job.get("status") != "done":
        raise RuntimeError("任务尚未生成完成")
    result = job.get("result") or {}
    if result.get("source_deleted"):
        raise RuntimeError("源文件已删除,仅剩 .cas,不能删除")
    if result.get("cas_deleted"):
        return "CAS 文件已删除"
    if not result.get("uploaded_to"):
        raise RuntimeError(".cas 未保存回原目录,无可删除的 CAS 文件")
    source = _job_source(job)
    name = source.get("name") or result.get("name") or ""
    if not name:
        raise RuntimeError("任务缺少源文件信息,不能删除")
    cas_name = name + ".cas"
    if source.get("type") == "ol":
        parent = source.get("dir") or _split_ol_path(source.get("path") or "")[0]
        entries = ol_list(parent, refresh=True)
        if not any(e.get("name") == cas_name and not e.get("is_dir")
                   for e in entries):
            raise RuntimeError("源目录未找到该 .cas 文件")
        ol_post("/fs/remove", {"dir": parent, "names": [cas_name]})
    elif source.get("type") == "139":
        parent = source.get("parent") or ""
        if not parent:
            raise RuntimeError("任务缺少移动云盘源目录标识,不能删除")
        entries = ct.list_139_files(m139_basic(), parent)
        cas_entry = next((e for e in entries
                          if e.get("name") == cas_name
                          and not e.get("is_dir")), None)
        if not cas_entry:
            raise RuntimeError("源目录未找到该 .cas 文件")
        ct.trash_139(m139_basic(), cas_entry["id"])
    else:
        raise RuntimeError("任务缺少源文件定位信息,不能删除")
    with JOBS_LOCK:
        current = JOBS.get(jid)
        if not current:
            return "CAS 文件已删除"
        new_result = dict(current.get("result") or {})
        new_result["cas_deleted"] = True
        new_result["uploaded_to"] = None
        current["result"] = new_result
    _save_jobs(force=True)
    return "CAS 文件已删除"


def _fmt_speed(bps):
    if bps >= MIB:
        return "%.1f MB/s" % (bps / MIB)
    if bps >= 1024:
        return "%.0f KB/s" % (bps / 1024)
    return "%d B/s" % bps


def _fmt_eta(sec):
    sec = int(sec)
    if sec >= 3600:
        return "%d 小时 %d 分" % (sec // 3600, sec % 3600 // 60)
    if sec >= 60:
        return "%d 分 %d 秒" % (sec // 60, sec % 60)
    return "%d 秒" % sec


_GEN_ACTIVE = {"n": 0}
_JOB_CANCEL = set()
_GEN_LOCK = threading.Lock()


def _gen_acquire(jid):
    while True:
        if jid in _JOB_CANCEL:
            raise RuntimeError("任务已取消")
        try:
            limit = max(1, int(load_settings().get("gen_concurrency") or 2))
        except (TypeError, ValueError):
            limit = 2
        with _GEN_LOCK:
            if _GEN_ACTIVE["n"] < limit:
                _GEN_ACTIVE["n"] += 1
                return
        job_update(jid, message="排队等待生成(并发上限 %s)..." % limit)
        time.sleep(3)


def _gen_release():
    with _GEN_LOCK:
        _GEN_ACTIVE["n"] = max(0, _GEN_ACTIVE["n"] - 1)


def _run_gen(jid, size, opener, name, uploader, upload_pool=False):
    """流式读取一遍算完 md5/逐片 md5/sha256,生成双填 .cas。
    opener() 返回可 read 的响应;uploader(cas_bytes) 可选,返回上传到的位置。"""
    _gen_acquire(jid)
    try:
        job_update(jid, message="连接数据源 ...")
        resp = opener()
        slice_size = ct.cas_slice_size(size)
        whole_md5 = hashlib.md5()
        whole_sha = hashlib.sha256()
        pieces = []
        buf = bytearray()
        done = 0
        t0 = time.time()
        last_t, last_done, speed = t0, 0, 0.0
        with resp:
            while True:
                chunk = resp.read(4 * MIB)
                if not chunk:
                    break
                whole_sha.update(chunk)
                buf.extend(chunk)
                done += len(chunk)
                while len(buf) >= slice_size:
                    piece = bytes(buf[:slice_size])
                    del buf[:slice_size]
                    pieces.append(hashlib.md5(piece).hexdigest().upper())
                    whole_md5.update(piece)
                if size > 0:
                    now = time.time()
                    if now - last_t >= 1:
                        inst = (done - last_done) / (now - last_t)
                        speed = inst if not speed else speed * 0.7 + inst * 0.3
                        last_t, last_done = now, done
                    msg = "已读 %s / %s" % (ct.fmt_size(done), ct.fmt_size(size))
                    if speed > 0:
                        msg += " · %s" % _fmt_speed(speed)
                        if done < size:
                            msg += " · 剩余约 %s" % _fmt_eta((size - done) / speed)
                    job_update(jid, progress=round(done * 100 / size, 1),
                               message=msg)
        if buf:
            piece = bytes(buf)
            pieces.append(hashlib.md5(piece).hexdigest().upper())
            whole_md5.update(piece)
        if done != size:
            raise RuntimeError("读到的字节数 %d 与文件大小 %d 不符,已中止(文件可能在变动)" % (done, size))
        file_md5 = whole_md5.hexdigest().upper()
        cas_obj = {
            "name": name,
            "size": size,
            "md5": file_md5,
            "sliceMd5": ct.slice_md5_from_pieces(pieces, file_md5),
            "sha256": whole_sha.hexdigest(),
            "recover_pass": "",
            "create_time": str(int(time.time())),
        }
        cas_bytes = ct.encode_cas(cas_obj)
        result = {"name": name, "size": size,
                  "cas_b64": base64.b64encode(cas_bytes).decode()}
        if uploader:
            job_update(jid, message="正在将CAS文件保存至同目录 ...")
            result["uploaded_to"] = uploader(cas_bytes)
        if upload_pool:
            job_update(jid, message="正在上传共享池 ...")
            result["pool_upload"] = pool_upload(
                [{"b64": result["cas_b64"], "name": name + ".cas"}])
        elapsed = time.time() - t0
        msg = "完成"
        if elapsed > 0 and done > 0:
            msg += " · 平均 %s · 用时 %s" % (_fmt_speed(done / elapsed),
                                               _fmt_eta(elapsed))
        job_update(jid, status="done", progress=100, message=msg, result=result)
    except Exception as e:  # noqa: BLE001
        job_update(jid, status="error", message=str(e)[:300])
    finally:
        _gen_release()


def run_gen_batch_job(jid, items, upload_back, upload_pool=False):
    """一个任务:全部生成 CAS 后,打包一次上传共享池,TG 只通知一次。"""
    from concurrent.futures import ThreadPoolExecutor
    try:
        limit = max(1, int(load_settings().get("gen_concurrency") or 2))
    except (TypeError, ValueError):
        limit = 2
    done_items, failed = [], []
    item_status = [{"name": it["path"].split("/")[-1], "path": it["path"],
                    "state": "排队"}
                   for it in items]
    job_update(jid, result={"items": item_status})

    def one(it):
        path = it["path"]
        if jid in _JOB_CANCEL:
            for st in item_status:
                if st["name"] == path.split("/")[-1]:
                    st["state"] = "已取消"
            return None
        # 同目录已有 .cas 直接使用,不重新生成
        try:
            parent = path.rsplit("/", 1)[0] or "/"
            cas_name = path.split("/")[-1] + ".cas"
            if any(e.get("name") == cas_name for e in ol_list(parent)):
                with ol_download_iter(path + ".cas") as r:
                    cas_bytes = r.read()
                ct.decode_cas_bytes(cas_bytes)
                for st in item_status:
                    if st["name"] == path.split("/")[-1]:
                        st["state"] = "已有 CAS,直接使用"
                        st["b64"] = base64.b64encode(cas_bytes).decode()
                        st["uploaded_to"] = path + ".cas"
                job_update(jid, result={"items": item_status})
                return {"name": path.split("/")[-1],
                        "b64": base64.b64encode(cas_bytes).decode()}
        except Exception:  # noqa: BLE001
            pass
        for st in item_status:
            if st["name"] == path.split("/")[-1]:
                st["state"] = "生成中"
        job_update(jid, result={"items": item_status})
        name = path.rstrip("/").split("/")[-1]
        _gen_acquire(jid)
        try:
            resp = ol_download_iter(path)
            size = int(it.get("size") or 0)
            slice_size = ct.cas_slice_size(size)
            whole_md5, whole_sha = hashlib.md5(), hashlib.sha256()
            pieces, buf, done = [], bytearray(), 0
            t0 = time.time()
            last_t, last_done, speed = t0, 0, 0.0
            with resp:
                while True:
                    chunk = resp.read(4 * MIB)
                    if not chunk:
                        break
                    whole_sha.update(chunk)
                    buf.extend(chunk)
                    done += len(chunk)
                    now = time.time()
                    if size > 0 and now - last_t >= 1:
                        inst = (done - last_done) / (now - last_t)
                        speed = inst if not speed else speed * 0.7 + inst * 0.3
                        last_t, last_done = now, done
                        msg = "已读 %s / %s" % (ct.fmt_size(done),
                                                ct.fmt_size(size))
                        if speed > 0:
                            msg += " · %s" % _fmt_speed(speed)
                            if done < size:
                                msg += " · 剩余约 %s" % _fmt_eta(
                                    (size - done) / speed)
                        for st in item_status:
                            if st["name"] == name:
                                st["state"] = msg
                                st["progress"] = round(done * 100 / size, 1)
                        job_update(jid, result={"items": item_status})
                    while len(buf) >= slice_size:
                        piece = bytes(buf[:slice_size])
                        del buf[:slice_size]
                        pieces.append(hashlib.md5(piece).hexdigest().upper())
                        whole_md5.update(piece)
            if buf:
                piece = bytes(buf)
                pieces.append(hashlib.md5(piece).hexdigest().upper())
                whole_md5.update(piece)
            if done != size:
                raise RuntimeError("字节数不符 %d/%d" % (done, size))
            file_md5 = whole_md5.hexdigest().upper()
            cas_bytes = ct.encode_cas({
                "name": name, "size": size, "md5": file_md5,
                "sliceMd5": ct.slice_md5_from_pieces(pieces, file_md5),
                "sha256": whole_sha.hexdigest(), "recover_pass": "",
                "create_time": str(int(time.time()))})
            if upload_back:
                ol_put(path + ".cas", cas_bytes)
                for st in item_status:
                    if st["name"] == name:
                        st["uploaded_to"] = path + ".cas"
            for st in item_status:
                if st["name"] == name:
                    elapsed = time.time() - t0
                    st["state"] = "完成" + (
                        " · 平均 %s · 用时 %s" % (
                            _fmt_speed(size / elapsed), _fmt_eta(elapsed))
                        if elapsed > 0 and size > 0 else "")
                    st["b64"] = base64.b64encode(cas_bytes).decode()
            job_update(jid, result={"items": item_status})
            return {"name": name,
                    "b64": base64.b64encode(cas_bytes).decode()}
        finally:
            _gen_release()

    job_update(jid, message="批量生成 %s 个文件(并发 %s)..." % (len(items), limit))
    with ThreadPoolExecutor(max_workers=limit) as ex:
        for it, fut in [(it, ex.submit(one, it)) for it in items]:
            try:
                done_items.append(fut.result())
                job_update(jid, progress=round(
                    (len(done_items) + len(failed)) * 100 / len(items), 1),
                    message="已生成 %s/%s" % (len(done_items) + len(failed),
                                              len(items)))
            except Exception as e:  # noqa: BLE001
                failed.append("%s: %s" % (it["path"].split("/")[-1],
                                          str(e)[:120]))
                for st in item_status:
                    if st["name"] == it["path"].split("/")[-1]:
                        st["state"] = "失败:" + str(e)[:80]
                job_update(jid, result={"items": item_status})
    result = {"count": len(done_items), "failed": failed,
              "items": item_status,
              "name": done_items[0]["name"] if len(done_items) == 1 else "",
              "cas_b64": done_items[0]["b64"] if len(done_items) == 1 else ""}
    if upload_pool and done_items:
        job_update(jid, message="正在打包上传共享池(%s 份)..." % len(done_items))
        try:
            result["pool_upload"] = pool_upload(
                [{"b64": d["b64"], "name": d["name"] + ".cas"}
                 for d in done_items])
        except Exception as e:  # noqa: BLE001
            result["pool_upload_error"] = str(e)[:200]
            s = load_settings()
            if s.get("tg_bot_token") and s.get("tg_allow_id"):
                tg_send(s["tg_bot_token"], s["tg_allow_id"],
                        "共享池批量上传失败:%s" % str(e)[:200])
    if failed:
        s = load_settings()
        if s.get("tg_bot_token") and s.get("tg_allow_id"):
            tg_send(s["tg_bot_token"], s["tg_allow_id"],
                    "批量生成 CAS 有 %s 个失败:\n%s"
                    % (len(failed), "\n".join(failed[:20])))
    job_update(jid, status="done" if not failed else "error", progress=100,
               message="完成 · 生成 %s · 失败 %s" % (len(done_items), len(failed)),
               result=result)


def run_gen_job(jid, ol_path, size, upload_back, upload_pool=False):
    name = ol_path.rstrip("/").split("/")[-1]
    up = None
    if upload_back:
        def up(cas_bytes):
            ol_put(ol_path + ".cas", cas_bytes)
            return ol_path + ".cas"
    _run_gen(jid, size, lambda: ol_download_iter(ol_path), name, up, upload_pool)


def run_gen_job139(jid, file_id, name, size, parent="/", upload_back=True,
                   overwrite=False, upload_pool=False):
    up = None
    if upload_back and parent:
        def up(cas_bytes):
            if overwrite:
                for it in ct.list_139_files(m139_basic(), parent):
                    if it["name"] == name + ".cas" and not it["is_dir"]:
                        ct.trash_139(m139_basic(), it["id"])
            ct.upload_139_bytes(m139_basic(), parent, name + ".cas", cas_bytes)
            return "移动云盘:" + name + ".cas(同目录)"
    _run_gen(jid, size, lambda: m139_download_iter(file_id), name, up, upload_pool)


# ---------------------------------------------------------------------------
# 还原(与 cas_tool CLI 同逻辑,输入为 cas 字节)
# ---------------------------------------------------------------------------

_M139_LOCK = threading.Lock()


def _m139_cfg():
    s = load_settings()
    env_phone, env_auth = ct.get_139_credentials()
    return {"phone": s["cas139_phone"] or env_phone,
            "auth": s["cas139_auth"] or env_auth,
            "user": s["cas139_user"], "pw": s["cas139_pass"],
            "cookies": s["cas139_mail_cookies"], "sms": s["cas139_sms_code"]}


def _m139_persist(res):
    patch = {}
    if res.get("auth"):
        patch["cas139_auth"] = res["auth"]
    if res.get("mail_cookies"):
        patch["cas139_mail_cookies"] = res["mail_cookies"]
    if res.get("udid"):
        patch["cas139_udid"] = res["udid"]
    if "sms_code" in res:
        patch["cas139_sms_code"] = res["sms_code"]
    if patch:
        cur = load_settings()
        cur.update(patch)
        store_settings(cur)


def _m139_login(cfg, allow_fast):
    """按 OpenList 驱动的顺序登录:先 Cookie 快速登录,再密码登录。"""
    errs = []
    if allow_fast and cfg["cookies"]:
        try:
            return ct.login_139_fast(cfg["user"] or cfg["phone"], cfg["cookies"])
        except Exception as e:  # noqa: BLE001
            errs.append("快速登录:%s" % e)
    if cfg["user"] and cfg["pw"]:
        try:
            return ct.login_139_password(cfg["user"], cfg["pw"],
                                         cfg["cookies"], cfg["sms"])
        except ct.SmsVerificationNeeded as e:
            if e.mail_cookies:
                cur = load_settings()
                cur["cas139_mail_cookies"] = e.mail_cookies
                store_settings(cur)
            raise
        except Exception as e:  # noqa: BLE001
            errs.append("密码登录:%s" % e)
    if not errs:
        raise RuntimeError("未配置密码登录回退:请先把 OpenList 139 存储里的 "
                           "MailCookies、Username、Password 复制到设置页对应三项并保存")
    raise RuntimeError("移动自动登录失败(%s)" % ";".join(errs))


def m139_ensure_auth(force=False):
    """返回可用的 Authorization(不带 Basic 前缀)。
    与 OpenList 驱动同逻辑:到期 15 天内先刷新,刷新失败回退密码登录;
    无授权时先 Cookie 快速登录、再密码登录;新授权自动回存设置。"""
    with _M139_LOCK:
        cfg = _m139_cfg()
        auth = cfg["auth"]
        if auth:
            exp = ct.auth_expiry_ms(auth)
            if exp is None:
                if not force:
                    return auth
            else:
                remain = exp - int(time.time() * 1000)
                if remain > 15 * 24 * 3600 * 1000 and not force:
                    return auth
                try:
                    new = ct.refresh_139_auth(auth)
                    _m139_persist({"auth": new})
                    return new
                except Exception:  # noqa: BLE001
                    if remain > 0 and not force:
                        try:
                            res = _m139_login(cfg, allow_fast=False)
                            _m139_persist(res)
                            return res["auth"]
                        except ct.SmsVerificationNeeded:
                            raise
                        except Exception:  # noqa: BLE001
                            return auth  # 还没过期,先用旧的
                    res = _m139_login(cfg, allow_fast=False)
                    _m139_persist(res)
                    return res["auth"]
        res = _m139_login(cfg, allow_fast=True)
        _m139_persist(res)
        return res["auth"]


def m139_basic():
    cfg = _m139_cfg()
    if not cfg["phone"] and not cfg["auth"] and not cfg["cookies"] \
            and not cfg["user"]:
        raise RuntimeError("未配置移动凭据(设置页填 AUTH,或配置密码登录回退三项)")
    return ct.build_basic_auth(cfg["phone"], m139_ensure_auth())


def m139_download_iter(file_id):
    url = ct.download_url_139(m139_basic(), file_id)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    return urllib.request.urlopen(req, timeout=120)


def restore_139(cas_bytes, parent="/"):
    obj = ct.decode_cas_bytes(cas_bytes)
    sha = str(obj.get("sha256", "")).strip().lower()
    if not sha:
        return False, "该 .cas 不含 sha256(天翼版),无法还原到移动云盘"
    try:
        basic = m139_basic()
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    name = obj.get("name", "")
    size = int(obj.get("size", 0))
    import mimetypes
    payload = {
        "contentHash": sha,
        "contentHashAlgorithm": "SHA256",
        "contentType": mimetypes.guess_type(name)[0] or "application/octet-stream",
        "parallelUpload": False,
        "partInfos": ct.build_139_part_infos(size),
        "size": size,
        "parentFileId": parent or "/",
        "name": name,
        "type": "file",
        "fileRenameMode": "auto_rename",
    }
    st, txt = ct.personal_post(basic, ct.FILE_CREATE_URL, payload)
    if st != 200:
        return False, "file/create HTTP %s: %s" % (st, txt[:200])
    try:
        resp = json.loads(txt)
    except ValueError:
        return False, "file/create 返回非 JSON: %s" % txt[:200]
    if str(resp.get("code")) not in ("0000", "0"):
        return False, "file/create 失败 code=%s: %s" % (resp.get("code"), txt[:300])
    data = resp.get("data") or {}
    ret_parts = data.get("partInfos") or []
    has_upload = any(isinstance(p, dict) and p.get("uploadUrl") for p in ret_parts)
    if data.get("exist") is True or (data.get("fileId") and not has_upload):
        return True, "✓ 秒传命中:《%s》已还原到移动云盘" % name
    return False, ("文件不存在于云端,无法秒传(移动云盘未找到 "
                   "sha256=%s... 对应的文件)" % sha[:16])


def restore_189(cas_bytes, cas_name, target):
    obj = ct.decode_cas_bytes(cas_bytes)
    if not str(obj.get("md5", "")).strip():
        return False, "该 .cas 不含 md5(移动版),无法还原到天翼云盘"
    return restore_openlist(cas_bytes, cas_name, target)


def restore_openlist(cas_bytes, cas_name, target, precheck=True):
    """经 OpenList 种子秒传保存还原到任意挂载目录(天翼/移动都可):
    本工具不预判哈希够不够,把 cas 原样交给 OpenList,以它的预检结果为准。
    目标目录不填 = OpenList 根目录 / 。"""
    target = (target or "").strip() or "/"
    payload = {
        "seed_data": base64.b64encode(cas_bytes).decode("ascii"),
        "file_name": cas_name or "file.cas",
        "path": target,
        "selected_files": [0],
    }
    try:
        cap_note = ""
        if precheck:
            try:
                cap = ol_post("/fs/seed/capabilities", payload)
                cap_note = json.dumps(cap, ensure_ascii=False)[:300]
            except RuntimeError as e:
                cap_note = "预检未通过: %s" % e
        ol_post("/fs/seed/rapid_upload", payload)
        return True, "✓ 已提交秒传保存到 %s(预检: %s)" % (target, cap_note)
    except RuntimeError as e:
        return False, "秒传保存失败: %s" % e


def unzip_cas(zip_bytes):
    """从 zip 压缩包里取出全部 .cas 条目,返回 [{name, cas_b64}]。
    只取小文件(单个 ≤1MB、总解压 ≤16MB、最多 200 个),防压缩包炸弹。"""
    items, total = [], 0
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            base = os.path.basename(info.filename.replace("\\", "/"))
            if not base.lower().endswith(".cas"):
                continue
            if info.file_size > 1024 * 1024:
                continue
            total += info.file_size
            if total > 16 * 1024 * 1024 or len(items) >= 200:
                break
            items.append({"name": base,
                          "cas_b64": base64.b64encode(z.read(info)).decode("ascii")})
    return items


# ---------------- Telegram 收件箱 ----------------
# 用户在 Telegram 里把 .cas(或含 .cas 的 zip)发给机器人,文件只存入
# 收件箱(data/inbox.json),不触发任何还原;之后由用户在网页处理。
# 仅接收设置里白名单用户 ID 发来的文件。轮询线程只读设置,未配置时空转。

TG_API = "https://api.telegram.org"
INBOX_LOCK = threading.Lock()
INBOX_MAX = 300


def inbox_path():
    return os.path.join(DATA_DIR, "inbox.json")


def load_inbox():
    try:
        with open(inbox_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except Exception:  # noqa: BLE001
        return []


def store_inbox(items):
    with open(inbox_path(), "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)


def inbox_add(fname, raw):
    """把一份 CAS 原始字节存入收件箱。返回 (状态, 条目):
    状态为 added / dup / bad。"""
    try:
        info = cas_summary(raw)
    except Exception:  # noqa: BLE001
        return "bad", None
    digest = hashlib.sha256(raw).hexdigest()
    with INBOX_LOCK:
        items = load_inbox()
        if any(it.get("digest") == digest for it in items):
            return "dup", None
        item = {"id": uuid.uuid4().hex[:12],
                "name": fname or (info.get("name") or "file") + ".cas",
                "b64": base64.b64encode(raw).decode("ascii"),
                "info": info, "digest": digest,
                "time": time.strftime("%Y-%m-%d %H:%M")}
        items.insert(0, item)
        store_inbox(items[:INBOX_MAX])
        return "added", item


def inbox_delete(ids):
    wanted = set(ids or [])
    with INBOX_LOCK:
        items = load_inbox()
        kept = [it for it in items if it.get("id") not in wanted]
        store_inbox(kept)
        return len(items) - len(kept)


def tg_call(token, method, payload=None, timeout=40):
    url = "%s/bot%s/%s" % (TG_API, token, method)
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def tg_send(token, chat_id, text):
    try:
        tg_call(token, "sendMessage", {"chat_id": chat_id, "text": text},
                timeout=15)
    except Exception:  # noqa: BLE001
        pass


def tg_download(token, file_id):
    d = tg_call(token, "getFile", {"file_id": file_id}, timeout=15)
    path = ((d.get("result") or {}).get("file_path") or "")
    if not path:
        raise ValueError("Telegram 未返回文件路径")
    req = urllib.request.Request("%s/file/bot%s/%s" % (TG_API, token, path))
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def tg_ingest(token, chat_id, doc):
    """处理一份收到的文件:下载、拆 zip、逐份入收件箱,结果回复到 TG。"""
    fname = str(doc.get("file_name") or "")
    try:
        raw = tg_download(token, doc.get("file_id") or "")
    except Exception as e:  # noqa: BLE001
        tg_send(token, chat_id, "收件箱:文件下载失败(%s)" % str(e)[:120])
        return
    cands = []
    low = fname.lower()
    if low.endswith(".zip"):
        try:
            cands = [(it["name"], base64.b64decode(it["cas_b64"]))
                     for it in unzip_cas(raw)]
        except Exception:  # noqa: BLE001
            cands = []
        if not cands:
            tg_send(token, chat_id, "收件箱:压缩包里没找到 .cas 文件")
            return
    elif low.endswith(".cas"):
        cands = [(fname, raw)]
    else:
        tg_send(token, chat_id, "收件箱:仅接收 .cas 文件或含 .cas 的 zip 压缩包")
        return
    added, dup, bad = [], 0, 0
    for name, data in cands:
        st, item = inbox_add(name, data)
        if st == "added":
            added.append(item)
        elif st == "dup":
            dup += 1
        else:
            bad += 1
    lines = []
    for it in added:
        lines.append("已存入收件箱:%s(%s)" % (it["info"].get("name") or it["name"],
                                              it["info"].get("kind") or ""))
    if dup:
        lines.append("%d 份已在收件箱中,跳过" % dup)
    if bad:
        lines.append("%d 份不是有效的 CAS 文件,未存入" % bad)
    if lines:
        tg_send(token, chat_id, "\n".join(lines))


def tg_handle_update(token, allow, upd):
    msg = upd.get("message") or {}
    frm = msg.get("from") or {}
    if str(frm.get("id") or "") != str(allow):
        return
    chat_id = (msg.get("chat") or {}).get("id")
    doc = msg.get("document")
    if doc:
        tg_ingest(token, chat_id, doc)
    elif msg.get("text"):
        tg_send(token, chat_id,
                "把 .cas 文件(或含 .cas 的 zip)发给我,即可存入 cas-tool 收件箱。")


def tg_poll_once(token, allow, offset):
    """拉取并处理一批更新,返回新的 offset。"""
    resp = tg_call(token, "getUpdates",
                   {"offset": offset, "timeout": 25,
                    "allowed_updates": ["message"]}, timeout=35)
    for upd in resp.get("result") or []:
        offset = max(offset, int(upd.get("update_id") or 0) + 1)
        try:
            tg_handle_update(token, allow, upd)
        except Exception:  # noqa: BLE001
            pass
    return offset


def tg_poll_loop():
    while True:
        try:
            s = load_settings()
            token = (s.get("tg_bot_token") or "").strip()
            allow = (s.get("tg_allow_id") or "").strip()
            if not token or not allow:
                time.sleep(10)
                continue
            try:
                offset = int(s.get("tg_offset") or 0)
            except (TypeError, ValueError):
                offset = 0
            new_offset = tg_poll_once(token, allow, offset)
            if new_offset != offset:
                cur = load_settings()
                cur["tg_offset"] = str(new_offset)
                store_settings(cur)
        except Exception:  # noqa: BLE001
            time.sleep(8)


def settings_path():
    return os.path.join(DATA_DIR, "settings.json")


SETTINGS_KEYS = ("tianyi_home", "mobile_home", "openlist_url", "openlist_token",
                 "cas139_phone", "cas139_auth", "web_pw_hash",
                 "cas139_user", "cas139_pass", "cas139_mail_cookies",
                 "cas139_sms_code", "cas139_udid",
                 "mobile_home_id", "mobile_home_name", "tianyi_access",
                 "tianyi_session_key",
                 "last_target189", "last_parent139", "last_parent139_name",
                 "last_cloud", "tg_bot_token", "tg_allow_id", "tg_offset",
                 "tianyi_enabled", "mobile_enabled",
                 "pool_base_url", "pool_client_id", "pool_access_token",
                 "pool_refresh_token", "pool_access_exp", "pool_device_id",
                 "pool_device_name",
                 "pool_account", "pool_username", "pool_password", "pool_web_cookie",
                 "strm_dir", "strm_temp_dir", "strm_base_url", "strm_token",
                 "strm_temp_keep_days", "strm_check_cron", "strm_antiprobe",
                 "strm_prefetch_batch", "strm_prefetch_interval", "api_token",
                 "gen_concurrency")
PATH_KEYS = ("tianyi_paths", "mobile_paths")


def load_settings():
    try:
        with open(settings_path(), encoding="utf-8") as f:
            d = json.load(f)
    except Exception:  # noqa: BLE001
        d = {}
    out = {k: str(d.get(k) or "") for k in SETTINGS_KEYS}
    for k in PATH_KEYS:
        v = d.get(k) or []
        out[k] = [str(x).strip().rstrip("/") or "/" for x in v if str(x).strip()]
    out["mobile_dir_ids"] = {str(k).rstrip("/") or "/": str(v).strip()
                             for k, v in (d.get("mobile_dir_ids") or {}).items()
                             if str(v).strip()}
    out["mobile_dirs"] = [{"name": str(x.get("name") or "").strip(),
                           "id": str(x.get("id") or "").strip()}
                          for x in (d.get("mobile_dirs") or [])
                          if isinstance(x, dict) and str(x.get("id") or "").strip()]
    return out


def store_settings(data):
    with open(settings_path(), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def hash_password(pw):
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 120000)
    return "pbkdf2$%s$%s" % (salt.hex(), dk.hex())


def check_stored_password(pw, stored):
    try:
        _, salt_hex, dk_hex = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", (pw or "").encode(),
                                  bytes.fromhex(salt_hex), 120000)
        return dk.hex() == dk_hex
    except Exception:  # noqa: BLE001
        return False


def password_required():
    return bool(WEB_PASSWORD or load_settings()["web_pw_hash"])


def verify_password(pw):
    if WEB_PASSWORD and pw == WEB_PASSWORD:
        return True
    h = load_settings()["web_pw_hash"]
    return bool(h) and check_stored_password(pw, h)


def probe_openlist(base, token):
    """保存前实测一组 OpenList 地址+Token,不通就报错,避免把坏 token 存进去。"""
    st, txt = ct.openlist_post(base.rstrip("/"), token, "/fs/list",
                               {"path": "/", "page": 1, "per_page": 0})
    try:
        resp = json.loads(txt)
    except ValueError:
        raise ValueError("OpenList 地址 %s 返回异常(HTTP %s),本次配置未保存" % (base, st))
    if resp.get("code") != 200:
        raise ValueError("OpenList 校验失败:%s —— 这组地址/Token 未保存,请核对后重新粘贴"
                         % (resp.get("message") or txt[:120]))


def update_settings(body):
    """设置页提交:密钥类字段留空 = 不改;clear_* 为真 = 清除该项。"""
    cur = load_settings()
    old_url = cur["openlist_url"]
    for k in ("tianyi_home", "mobile_home"):
        if k in body:
            v = str(body.get(k) or "").strip()
            if v and not v.startswith("/"):
                raise ValueError("主目录要以 / 开头(OpenList 里的完整路径),或留空")
            cur[k] = v.rstrip("/") or ("/" if v else "")
    for k in PATH_KEYS:
        if k in body:
            raw = body.get(k) or []
            if isinstance(raw, str):
                raw = raw.splitlines()
            vals = []
            for x in raw:
                v = str(x).strip()
                if not v:
                    continue
                if not v.startswith("/"):
                    raise ValueError("云盘路径要以 / 开头:%s" % v)
                v = v.rstrip("/") or "/"
                if v not in vals:
                    vals.append(v)
            cur[k] = vals
    if "openlist_url" in body:
        cur["openlist_url"] = str(body.get("openlist_url") or "").strip().rstrip("/")
    if "cas139_phone" in body:
        cur["cas139_phone"] = str(body.get("cas139_phone") or "").strip()
    tok_in = str(body.get("openlist_token") or "").strip()
    if tok_in.lower().startswith("bearer "):
        tok_in = tok_in[7:].strip()
    if tok_in:
        cur["openlist_token"] = tok_in
    auth_in = str(body.get("cas139_auth") or "").strip()
    if auth_in:
        cur["cas139_auth"] = auth_in
    sk_in = str(body.get("tianyi_session_key") or "").strip()
    if sk_in:
        cur["tianyi_session_key"] = sk_in
    if body.get("clear_tianyi_session_key"):
        cur["tianyi_session_key"] = ""
    tg_in = str(body.get("tg_bot_token") or "").strip()
    if tg_in:
        cur["tg_bot_token"] = tg_in
    if body.get("clear_tg_bot_token"):
        cur["tg_bot_token"] = ""
    if "tg_allow_id" in body:
        cur["tg_allow_id"] = str(body.get("tg_allow_id") or "").strip()
    pool_changed = False
    if "pool_base_url" in body:
        v = str(body.get("pool_base_url") or "").strip().rstrip("/")
        if v != cur.get("pool_base_url", ""):
            cur["pool_base_url"] = v
            pool_changed = True
    if "pool_device_name" in body:
        cur["pool_device_name"] = str(body.get("pool_device_name") or "").strip()
    if "pool_username" in body:
        cur["pool_username"] = str(body.get("pool_username") or "").strip()
    if body.get("pool_password"):
        cur["pool_password"] = str(body.get("pool_password"))
    for k in ("strm_dir", "strm_temp_dir"):
        if k in body:
            v = str(body.get(k) or "").strip()
            if v and not v.startswith("/"):
                raise ValueError("STRM 目录要以 / 开头(OpenList 里的完整路径),或留空")
            cur[k] = v.rstrip("/") or ("/" if v else "")
    if "strm_base_url" in body:
        cur["strm_base_url"] = str(body.get("strm_base_url") or "").strip().rstrip("/")
    if "strm_check_cron" in body:
        v = str(body.get("strm_check_cron") or "").strip()
        if v:
            _cron_validate(v)
        cur["strm_check_cron"] = v
    if "strm_temp_keep_days" in body:
        v = str(body.get("strm_temp_keep_days") or "").strip()
        if v:
            try:
                if int(v) < 0:
                    raise ValueError
            except (TypeError, ValueError):
                raise ValueError("中转目录保留天数须为不小于 0 的整数")
        cur["strm_temp_keep_days"] = v
    for _k, _label in (("strm_prefetch_batch", "预取每批集数"),
                       ("strm_prefetch_interval", "预取间隔分钟"),
                       ("gen_concurrency", "生成 CAS 并发数")):
        if _k in body:
            v = str(body.get(_k) or "").strip()
            if v:
                try:
                    if int(v) < 1:
                        raise ValueError
                except (TypeError, ValueError):
                    raise ValueError("%s须为不小于 1 的整数" % _label)
            cur[_k] = v
    if "strm_antiprobe" in body:
        cur["strm_antiprobe"] = "1" if str(body.get("strm_antiprobe")) == "1" else "0"
    if body.get("strm_token_regen"):
        import secrets as _secrets
        cur["strm_token"] = _secrets.token_urlsafe(24)
    if "pool_client_id" in body:
        v = str(body.get("pool_client_id") or "").strip()
        if v != cur.get("pool_client_id", ""):
            cur["pool_client_id"] = v
            pool_changed = True
    if pool_changed:
        # 地址或客户端变更后旧令牌不再适用,清掉以免误用
        cur["pool_access_token"] = ""
        cur["pool_refresh_token"] = ""
        cur["pool_access_exp"] = ""
        cur["pool_account"] = ""
    if "tianyi_enabled" in body:
        cur["tianyi_enabled"] = "1" if body.get("tianyi_enabled") else "0"
    if "mobile_enabled" in body:
        cur["mobile_enabled"] = "1" if body.get("mobile_enabled") else "0"
    # 两家同时停用是允许的:前端各选项卡会整体屏蔽并提示先启用(见 applyCloudVisibility)
    if "cas139_user" in body:
        cur["cas139_user"] = str(body.get("cas139_user") or "").strip()
    if "tianyi_access" in body:
        cur["tianyi_access"] = ("direct" if str(body.get("tianyi_access")) == "direct"
                                else "openlist")
    if "mobile_dirs_text" in body:
        dirs = []
        for line in str(body.get("mobile_dirs_text") or "").splitlines():
            line = line.strip()
            if not line:
                continue
            if "=" in line:
                nm, fid = line.split("=", 1)
                nm, fid = nm.strip(), fid.strip()
            else:
                nm, fid = "", line
            if fid:
                dirs.append({"name": nm, "id": fid})
        cur["mobile_dirs"] = dirs
    if "mobile_home_id" in body:
        cur["mobile_home_id"] = str(body.get("mobile_home_id") or "").strip()
    if "mobile_home_name" in body:
        cur["mobile_home_name"] = str(body.get("mobile_home_name") or "").strip()
    for _k in ("cas139_pass", "cas139_mail_cookies", "cas139_sms_code"):
        _v = str(body.get(_k) or "").strip()
        if _v:
            cur[_k] = _v
    if body.get("clear_cas139_pass"):
        cur["cas139_pass"] = ""
    if body.get("clear_cas139_mail_cookies"):
        cur["cas139_mail_cookies"] = ""
    if body.get("clear_openlist_token"):
        cur["openlist_token"] = ""
    if body.get("clear_cas139_auth"):
        cur["cas139_auth"] = ""
    pw = str(body.get("web_password") or "")
    if pw:
        cur["web_pw_hash"] = hash_password(pw)
    if body.get("clear_web_password"):
        cur["web_pw_hash"] = ""
    if "mobile_dir_ids_text" in body:
        mp = {}
        for line in str(body.get("mobile_dir_ids_text") or "").splitlines():
            line = line.strip()
            idx = line.find("=")
            if idx < 0:
                idx = line.find(",")
            if idx <= 0:
                continue
            pth, fid = line[:idx].strip(), line[idx + 1:].strip()
            if pth.startswith("/") and fid:
                mp[pth.rstrip("/") or "/"] = fid
        cur["mobile_dir_ids"] = mp
    if (tok_in or ("openlist_url" in body and cur["openlist_url"] != old_url)) \
            and not body.get("clear_openlist_token"):
        base = cur["openlist_url"] or os.environ.get("OPENLIST_URL", "").strip()
        token = cur["openlist_token"] or os.environ.get("OPENLIST_TOKEN", "").strip()
        if base and token:
            probe_openlist(base, token)
    store_settings(cur)
    return public_settings(cur)


def _auth_expiry_text(auth):
    exp = ct.auth_expiry_ms(auth or "")
    if not exp:
        return ""
    from datetime import datetime
    return datetime.fromtimestamp(exp / 1000).strftime("%Y-%m-%d")


def public_settings(s=None):
    """给页面看的设置:密钥只报已设置/未设置,绝不回显明文。"""
    s = s or load_settings()
    return {"tianyi_home": s["tianyi_home"], "mobile_home": s["mobile_home"],
            "tianyi_paths": s["tianyi_paths"], "mobile_paths": s["mobile_paths"],
            "mobile_dir_ids_text": "\n".join(
                "%s = %s" % (k, v)
                for k, v in sorted((s.get("mobile_dir_ids") or {}).items())),
            "openlist_url": s["openlist_url"],
            "openlist_token_set": bool(s["openlist_token"]
                                       or os.environ.get("OPENLIST_TOKEN")),
            "openlist_token_source": ("页面设置" if s["openlist_token"] else
                                      ("环境变量" if os.environ.get("OPENLIST_TOKEN") else "")),
            "cas139_phone": s["cas139_phone"],
            "cas139_auth_set": bool(s["cas139_auth"]
                                    or ct.get_139_credentials()[1]),
            "cas139_auth_expiry": _auth_expiry_text(
                s["cas139_auth"] or ct.get_139_credentials()[1]),
            "cas139_user": s["cas139_user"],
            "cas139_pass_set": bool(s["cas139_pass"]),
            "cas139_mail_cookies_set": bool(s["cas139_mail_cookies"]),
            "cas139_sms_code_set": bool(s["cas139_sms_code"]),
            "tianyi_access": s.get("tianyi_access") or "openlist",
            "mobile_dirs": s.get("mobile_dirs") or [],
            "mobile_dirs_text": "\n".join(
                (d["name"] + " = " + d["id"]) if d["name"] else d["id"]
                for d in (s.get("mobile_dirs") or [])),
            "mobile_home_id": s["mobile_home_id"],
            "mobile_home_name": s["mobile_home_name"],
            "last_target189": s.get("last_target189") or "",
            "last_parent139": s.get("last_parent139") or "",
            "last_parent139_name": s.get("last_parent139_name") or "",
            "last_cloud": s.get("last_cloud") or "",
            "web_password_set": bool(s["web_pw_hash"] or WEB_PASSWORD),
            "api_token": _ensure_api_token(s),
            "tg_bot_token_set": bool(s.get("tg_bot_token")),
            "tg_allow_id": s.get("tg_allow_id") or "",
            "tianyi_enabled": s.get("tianyi_enabled") != "0",
            "mobile_enabled": s.get("mobile_enabled") != "0",
            "pool_base_url": s.get("pool_base_url") or "",
            "pool_client_id": s.get("pool_client_id") or "",
            "pool_authorized": bool(s.get("pool_refresh_token")),
            "pool_device_name": s.get("pool_device_name") or "",
            "pool_account": s.get("pool_account") or "",
            "pool_username": s.get("pool_username") or "",
            "pool_password_set": bool(s.get("pool_password")),
            "strm_dir": s.get("strm_dir") or "",
            "strm_temp_dir": s.get("strm_temp_dir") or "",
            "strm_base_url": s.get("strm_base_url") or "",
            "strm_token_set": bool(s.get("strm_token")),
            "strm_temp_keep_days": s.get("strm_temp_keep_days") or "30",
            "strm_prefetch_batch": s.get("strm_prefetch_batch") or "3",
            "gen_concurrency": s.get("gen_concurrency") or "2",
            "strm_prefetch_interval": s.get("strm_prefetch_interval") or "5",
            "strm_check_cron": s.get("strm_check_cron") or "0 4 * * *",
            "strm_antiprobe": s.get("strm_antiprobe") == "1",
            "tianyi_session_key_set": bool(s["tianyi_session_key"])}


def _ensure_api_token(s):
    if not s.get("api_token"):
        import secrets as _secrets
        s["api_token"] = _secrets.token_urlsafe(24)
        store_settings(s)
    return s["api_token"]


def effective_openlist():
    s = load_settings()
    base = s["openlist_url"] or os.environ.get("OPENLIST_URL", "").strip()
    token = s["openlist_token"] or os.environ.get("OPENLIST_TOKEN", "").strip()
    return base.rstrip("/"), token


def m139_creds():
    s = load_settings()
    if s["cas139_phone"] and s["cas139_auth"]:
        return s["cas139_phone"], s["cas139_auth"]
    return ct.get_139_credentials()


# ---------------------------------------------------------------------------
# 共享池(可选功能,默认关闭):第三方 CAS 共享源的 OAuth2 设备码接入。
# 地址与客户端 ID 均由用户在设置页自行填写,代码内不预置任何站点信息;
# 未配置/未授权时前端不显示相关入口。接口字段按多候选名防御式解析。
# ---------------------------------------------------------------------------

POOL_SCOPE = "catalog:read issues:write quota:read"
_POOL_DIAG = {}


def _pool_shape(obj, depth=0):
    """只保留结构(键名与类型),不含任何值,供诊断时贴回对齐字段。"""
    if depth > 4:
        return "..."
    if isinstance(obj, dict):
        return {str(k): _pool_shape(v, depth + 1)
                for k, v in list(obj.items())[:40]}
    if isinstance(obj, list):
        return {"__list_len__": len(obj),
                "__item__": _pool_shape(obj[0], depth + 1) if obj else None}
    if isinstance(obj, bool):
        return "bool"
    if isinstance(obj, (int, float)):
        return "number"
    if isinstance(obj, str):
        return "string"
    return "null"


def _pool_http(method, url, headers=None, body=None):
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("User-Agent", "cas-tool/" + VERSION)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read()
    except Exception as e:  # noqa: BLE001
        raise ValueError("连接共享池失败: %s" % e)


def _pool_cfg():
    s = load_settings()
    base = (s.get("pool_base_url") or "").strip().rstrip("/")
    cid = (s.get("pool_client_id") or "").strip()
    if base and "://" not in base:
        base = "https://" + base
    if not base or not cid:
        raise ValueError("尚未配置共享池地址与客户端 ID,请先在设置页填写")
    return base, cid


def _pool_device_id(s):
    did = (s.get("pool_device_id") or "").strip()
    if not did:
        did = uuid.uuid4().hex
        s["pool_device_id"] = did
        store_settings(s)
    return did


def _pool_err_text(status, raw):
    try:
        d = json.loads(raw.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        d = {}
    if isinstance(d, dict):
        for k in ("error_description", "message", "msg", "detail", "error"):
            v = d.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
            if isinstance(v, list) and v:
                parts = []
                for it in v[:3]:
                    if isinstance(it, dict):
                        loc = ".".join(str(x) for x in (it.get("loc") or []))
                        parts.append((loc + ": " if loc else "")
                                     + str(it.get("msg") or it.get("type") or ""))
                if parts:
                    return "共享池接口错误(HTTP %s): %s" % (status, "; ".join(parts))
    return "共享池接口错误(HTTP %s)" % status


def _pool_json(method, url, headers=None, body=None, diag_key=None):
    status, hdrs, raw = _pool_http(method, url, headers, body)
    if status == 429:
        wait = hdrs.get("retry-after") or ""
        raise ValueError("请求过于频繁,请稍后再试" + ("(约 %s 秒)" % wait if wait else ""))
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        data = None
    if diag_key and data is not None:
        _POOL_DIAG[diag_key] = _pool_shape(data)
        if status >= 400:
            _POOL_DIAG[diag_key + "_error"] = raw.decode("utf-8", "replace")[:600]
    return status, data, raw


def pool_start_device():
    base, cid = _pool_cfg()
    s = load_settings()
    payload = {"client_id": cid, "scope": POOL_SCOPE,
               "device_id": _pool_device_id(s),
               "device_name": (s.get("pool_device_name") or "").strip() or "NAS"}
    status, data, raw = _pool_json(
        "POST", base + "/api/v1/auth/app/device",
        {"Content-Type": "application/json"},
        json.dumps(payload).encode("utf-8"), diag_key="device")
    if status >= 400 or not isinstance(data, dict) or not data.get("device_code"):
        raise ValueError(_pool_err_text(status, raw))
    return {"device_code": data.get("device_code"),
            "user_code": data.get("user_code") or "",
            "verification_uri": data.get("verification_uri") or "",
            "verification_uri_complete": data.get("verification_uri_complete") or "",
            "interval": int(data.get("interval") or 5),
            "expires_in": int(data.get("expires_in") or 600)}


def _pool_store_tokens(data):
    s = load_settings()
    if data.get("access_token"):
        s["pool_access_token"] = str(data["access_token"])
    if data.get("refresh_token"):
        s["pool_refresh_token"] = str(data["refresh_token"])
    exp_in = data.get("expires_in")
    s["pool_access_exp"] = str(int(time.time()) + int(exp_in)) if exp_in else ""
    store_settings(s)
    return s


def _pool_token_request(form):
    base, cid = _pool_cfg()
    form = dict(form, client_id=cid)
    return _pool_json(
        "POST", base + "/api/v1/auth/app/token",
        {"Content-Type": "application/x-www-form-urlencoded"},
        urllib.parse.urlencode(form).encode("utf-8"), diag_key="token")


def pool_poll_token(device_code):
    status, data, raw = _pool_token_request(
        {"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
         "device_code": str(device_code or "")})
    if isinstance(data, dict) and data.get("access_token"):
        _pool_store_tokens(data)
        account = pool_account_name()
        return {"authorized": True, "account": account}
    err = ""
    if isinstance(data, dict):
        err = str(data.get("error") or "")
    if err == "authorization_pending" or status == 400 and "pending" in _pool_err_text(status, raw):
        return {"authorized": False, "pending": True}
    if err == "slow_down":
        return {"authorized": False, "pending": True, "slow_down": True}
    raise ValueError(_pool_err_text(status, raw))


_POOL_TOKEN_LOCK = threading.Lock()


def pool_access_token(force_refresh=False):
    # 串行刷新:refresh token 可能轮换,并发刷新会互相作废
    with _POOL_TOKEN_LOCK:
        s = load_settings()
        tok = (s.get("pool_access_token") or "").strip()
        exp = s.get("pool_access_exp") or ""
        fresh = tok and (not exp or int(exp) > int(time.time()) + 60)
        if fresh and not force_refresh:
            return tok
        refresh = (s.get("pool_refresh_token") or "").strip()
        if not refresh:
            raise ValueError("共享池尚未授权,请先在设置页连接")
        status, data, raw = _pool_token_request(
            {"grant_type": "refresh_token", "refresh_token": refresh,
             "device_id": _pool_device_id(s)})
        if isinstance(data, dict) and data.get("access_token"):
            _pool_store_tokens(data)
            return str(data["access_token"])
        raise ValueError("共享池授权已失效,请重新连接(%s)"
                         % _pool_err_text(status, raw))


def pool_request(method, path, query=None, json_body=None, diag_key=None):
    base, _cid = _pool_cfg()
    url = base + path
    if query:
        url += "?" + urllib.parse.urlencode(
            {k: v for k, v in query.items() if v not in (None, "")})
    body = None
    headers = {"Accept": "application/json"}
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    for attempt in (0, 1):
        headers["Authorization"] = "Bearer " + pool_access_token(force_refresh=bool(attempt))
        status, data, raw = _pool_json(method, url, headers, body, diag_key=diag_key)
        if status == 401 and attempt == 0:
            continue
        if status >= 400:
            raise ValueError(_pool_err_text(status, raw))
        return data
    raise ValueError("共享池授权已失效,请重新连接")


def _pool_pick(d, keys, default=None):
    if isinstance(d, dict):
        for k in keys:
            v = d.get(k)
            if v not in (None, ""):
                return v
    return default


def _pool_unwrap(data):
    """剥掉常见外层包装(data/result),返回内层。"""
    seen = 0
    while isinstance(data, dict) and seen < 3:
        inner = None
        for k in ("data", "result", "payload"):
            if isinstance(data.get(k), (dict, list)):
                inner = data[k]
                break
        if inner is None:
            break
        data = inner
        seen += 1
    return data


def _pool_list_and_total(data):
    data = _pool_unwrap(data)
    total = None
    has_more = None
    if isinstance(data, dict):
        total = _pool_pick(data, ("total", "total_count", "count"))
        has_more = _pool_pick(data, ("has_more", "hasMore", "has_next"))
        for k in ("items", "results", "list", "series", "catalog", "entries", "records"):
            if isinstance(data.get(k), list):
                return data[k], total, has_more
        # 兜底:取第一个 dict 列表值
        for v in data.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return v, total, has_more
        return [], total, has_more
    if isinstance(data, list):
        return data, len(data), False
    return [], total, has_more


def _pool_poster(base, x):
    p = _pool_pick(x, ("poster_url", "poster", "poster_path", "cover_url",
                       "cover", "image_url", "backdrop_url", "backdrop"))
    if not p or not isinstance(p, str):
        return ""
    if p.startswith("http://") or p.startswith("https://"):
        return p
    if p.startswith("/"):
        # TMDB 相对路径与站内相对路径无法区分:站内路径通常带目录段,
        # TMDB 路径形如 /abc123.jpg;前者拼域名,后者拼 TMDB 图床。
        if p.count("/") >= 2:
            return base + p
        return "https://image.tmdb.org/t/p/w342" + p
    return base + "/" + p


def _pool_norm_item(base, x):
    if not isinstance(x, dict):
        return None
    title = _pool_pick(x, ("title", "name", "series_title", "original_title",
                           "original_name"))
    tmdb = _pool_pick(x, ("tmdb_id", "tmdbId", "tmdb", "id"))
    if title is None and tmdb is None:
        return None
    media = str(_pool_pick(x, ("media_type", "kind", "type"), "") or "").lower()
    if media not in ("movie", "tv"):
        media = "tv" if _pool_pick(x, ("episode_count", "total_episodes",
                                       "season_count", "first_air_date")) else "movie"
    year = _pool_pick(x, ("year",))
    if not year:
        date = str(_pool_pick(x, ("release_date", "first_air_date", "air_date"), "") or "")
        year = date[:4] if len(date) >= 4 and date[:4].isdigit() else ""
    return {"title": str(title or ""), "tmdb_id": tmdb, "media_type": media,
            "poster": _pool_poster(base, x), "year": str(year or ""),
            "rating": _pool_pick(x, ("rating", "vote_average", "score")),
            "overview": str(_pool_pick(x, ("overview", "description",
                                           "intro", "summary"), "") or ""),
            "episode_count": _pool_pick(x, ("with_source", "episodes_with_source",
                                            "episodesWithSource", "episode_count",
                                            "total_episodes")),
            "is_completed": bool(x.get("is_completed")),
            "gap": x.get("gap"),
            "max_variant": x.get("max_variant"),
            "resolutions": x.get("resolutions"),
            "total_episodes": _pool_pick(
                x, ("effective_episode_count", "episode_count",
                    "total_episodes")),
            "last_entry_at": x.get("last_entry_at"), "in_pool": x.get("in_pool", True)}


_POOL_CACHE = {}


def pool_catalog(page=1, limit=60, order="", media_type="", year="",
                 category=""):
    cache_key = ("catalog", page, order, media_type, year, category)
    hit = _POOL_CACHE.get(cache_key)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    base, _cid = _pool_cfg()
    query = {"page": page, "page_num": page,
             "offset": (page - 1) * limit,
             "page_size": limit, "limit": limit}
    if order:
        query["sort"] = order
    if year:
        query["year"] = year
    # 类型切换走分类根节点(tv/movie),子分类优先
    eff_category = category or media_type
    if eff_category:
        query["category"] = eff_category
    data = pool_request("GET", "/api/v1/catalog", query=query,
                        diag_key="catalog")
    items, total, has_more = _pool_list_and_total(data)
    out = [y for y in (_pool_norm_item(base, x) for x in items) if y]
    if has_more is None:
        has_more = bool(total and page * limit < int(total)) or len(items) >= limit
    applied = data.get("applied") if isinstance(data, dict) else None
    result = {"items": out, "page": page, "total": total,
              "has_more": bool(has_more), "applied": applied}
    _POOL_CACHE[cache_key] = (time.time(), result)
    return result


def pool_categories(media_type=""):
    cache_key = ("categories", media_type)
    hit = _POOL_CACHE.get(cache_key)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    query = {"media_type": media_type} if media_type else None
    data = pool_request("GET", "/api/v1/categories", query=query,
                        diag_key="categories")
    out = []
    if isinstance(data, dict) and isinstance(data.get("tree"), list):
        counts = data.get("counts") or {}

        def walk(nodes, depth):
            for n in nodes or []:
                if not isinstance(n, dict) or not n.get("code"):
                    continue
                out.append({"name": n["code"],
                            "label": ("　" * depth) + str(n.get("label") or n["code"]),
                            "count": counts.get(n["code"])})
                walk(n.get("children"), depth + 1)
        walk(data["tree"], 0)
        _POOL_CACHE[cache_key] = (time.time(), out)
        return out
    items, _t, _h = _pool_list_and_total(data)
    for x in items:
        if isinstance(x, str):
            out.append({"name": x, "label": x, "count": None})
        elif isinstance(x, dict):
            name = (x.get("code") or x.get("name") or x.get("label")
                    or x.get("category") or x.get("value") or "")
            if name:
                out.append({"name": str(name),
                            "label": str(x.get("label") or name),
                            "count": x.get("count") or x.get("total")})
    _POOL_CACHE[cache_key] = (time.time(), out)
    return out


def pool_search(q):
    base, _cid = _pool_cfg()
    data = pool_request("GET", "/api/v1/search", query={"q": q},
                        diag_key="search")
    items, total, _hm = _pool_list_and_total(data)
    out = [y for y in (_pool_norm_item(base, x) for x in items) if y]
    return {"items": out, "total": total}


def _pool_collect_entries(node, out, season_hint=None, episode_hint=None, depth=0):
    """递归收集可取用条目:含 entry_id 且带文件名/大小的 dict。"""
    if depth > 6:
        return
    if isinstance(node, dict):
        season = _pool_pick(node, ("season", "season_number", "seasonNumber"),
                            season_hint)
        episode = _pool_pick(node, ("episode", "episode_number", "episodeNumber"),
                             episode_hint)
        entry_id = _pool_pick(node, ("entry_id", "entryId"))
        fname = _pool_pick(node, ("file_name", "filename", "fileName", "name", "title"))
        if entry_id is not None and fname:
            out.append({
                "entry_id": entry_id,
                "name": str(fname),
                "size": _pool_pick(node, ("size", "file_size", "fileSize")),
                "quality": str(_pool_pick(node, ("quality", "quality_label",
                                                 "qualityLabel", "label",
                                                 "resolution"), "") or ""),
                "season": season,
                "episode": episode,
            })
            return
        for v in node.values():
            _pool_collect_entries(v, out, season, episode, depth + 1)
    elif isinstance(node, list):
        for v in node:
            _pool_collect_entries(v, out, season_hint, episode_hint, depth + 1)


def pool_series(tmdb_id, media_type, season=None):
    base, _cid = _pool_cfg()
    path = "/api/v1/series/" + urllib.parse.quote(str(tmdb_id), safe="")
    query = {"media_type": media_type or "", "limit": 1000, "page_size": 1000}
    if season not in (None, ""):
        query["season"] = season
    data = pool_request("GET", path, query=query, diag_key="series")
    inner = _pool_unwrap(data)
    meta = None
    seasons = []
    entries = []
    if isinstance(inner, dict) and isinstance(inner.get("episodes"), list):
        if isinstance(inner.get("series"), dict):
            meta = _pool_norm_item(base, inner["series"])
        seasons = [s for s in (inner.get("seasons") or [])
                   if isinstance(s, (int, float))]
        cur_season = inner.get("season")
        ep_states = {}
        for ep in inner["episodes"]:
            if isinstance(ep, dict) and ep.get("episode") is not None:
                ep_states[str(ep["episode"])] = {"state": ep.get("state"),
                                                 "dead": ep.get("dead_count") or 0}
            if not isinstance(ep, dict):
                continue
            ep_no = ep.get("episode")
            for s in (ep.get("sources") or []):
                if not isinstance(s, dict) or s.get("entry_id") is None:
                    continue
                variant = str(s.get("variant") or "")
                if variant.lower() == "unknown":
                    variant = ""
                label = "S%02dE%02d" % (int(cur_season or 0), int(ep_no or 0)) \
                    if ep_no is not None else "条目"
                entries.append({
                    "entry_id": s["entry_id"],
                    "name": label + (" · " + variant if variant else ""),
                    "size": s.get("size"),
                    "quality": variant,
                    "season": cur_season,
                    "episode": ep_no,
                    "air_date": ep.get("air_date") or ep.get("date") or ep.get("aired") or ep.get("first_air_date"),
                })
    else:
        meta = _pool_norm_item(base, inner) if isinstance(inner, dict) else None
        _pool_collect_entries(inner, entries)
    # 去重(同一 entry_id 只留一份)
    seen = set()
    uniq = []
    for e in entries:
        if e["entry_id"] in seen:
            continue
        seen.add(e["entry_id"])
        uniq.append(e)
    uniq.sort(key=lambda e: (e["season"] or 0, e["episode"] or 0, e["name"]))
    try:
        _s = load_settings()
        _temp = (_s.get("strm_temp_dir") or "").rstrip("/")
        if _temp:
            _names = {e.get("name") for e in ol_list(_temp)
                      if not e.get("is_dir")}
            with _STRM_CACHE_LOCK:
                _cache = _strm_cache_load()
            for e in uniq:
                _fn = (_cache.get(str(e["entry_id"])) or {}).get("name")
                e["restored"] = bool(_fn and _fn in _names)
    except Exception:  # noqa: BLE001
        pass
    cur = inner.get("season") if isinstance(inner, dict) else None
    stats = inner.get("season_stats") if isinstance(inner, dict) else None
    return {"meta": meta, "entries": uniq, "seasons": seasons, "season": cur,
            "season_stats": stats, "ep_states": ep_states if "ep_states" in dir() else {}}


def _pool_cas_item(raw, fallback_name=""):
    obj = ct.decode_cas_bytes(raw)
    text = raw.decode("utf-8", "replace").strip()
    file_bytes = text.encode("utf-8") if not text.startswith("{") else ct.encode_cas(obj)
    return {"name": str(obj.get("name") or fallback_name or "未命名"),
            "b64": base64.b64encode(file_bytes).decode("ascii"),
            "info": cas_summary(file_bytes)}


def _pool_download_cas(url, token_hint=""):
    base, _cid = _pool_cfg()
    if url.startswith("/"):
        url = base + url
    attempts = [{"Authorization": "Bearer " + pool_access_token()}]
    if token_hint:
        sep = "&" if "?" in url else "?"
        attempts.append({})
        url_tok = url + sep + "token=" + urllib.parse.quote(str(token_hint))
    else:
        url_tok = None
    last = None
    for i, headers in enumerate(attempts):
        u = url if i == 0 else url_tok
        status, _h, raw = _pool_http("GET", u, headers)
        if status < 400:
            return raw
        last = _pool_err_text(status, raw)
    raise ValueError("下载 CAS 失败: %s" % (last or "未知错误"))


def _pool_extract_cas(resp, want_ids):
    """从取用响应里提取 CAS:优先内嵌内容,其次下载地址。

    返回 (items, failures):items 为 [{entry_id, name, b64, info}],
    failures 为 [{entry_id, msg}]。
    """
    import re as _re
    inner = _pool_unwrap(resp)
    nodes = []
    if isinstance(inner, list):
        nodes = [x for x in inner if isinstance(x, dict)]
    elif isinstance(inner, dict):
        lst, _t, _h = _pool_list_and_total(inner)
        nodes = [x for x in lst if isinstance(x, dict)] or [inner]
    by_id = {}
    loose = []
    for n in nodes:
        eid = _pool_pick(n, ("entry_id", "entryId", "id"))
        if eid is not None:
            by_id[eid] = n
        else:
            loose.append(n)
    items, failures = [], []
    for eid in want_ids:
        node = by_id.get(eid)
        if node is None and len(want_ids) == 1 and loose:
            node = loose[0]
        if node is None and len(want_ids) == 1 and isinstance(inner, dict):
            node = inner
        try:
            if node is None:
                raise ValueError("响应中未找到该条目的取用结果")
            err = _pool_pick(node, ("error", "error_message", "message"))
            content = _pool_pick(node, ("cas_content", "content", "cas"))
            url = _pool_pick(node, ("cas_url", "download_url", "file_url", "url"))
            token_hint = _pool_pick(node, ("token", "issue_token", "download_token"), "")
            if content and isinstance(content, str):
                item = _pool_cas_item(content.encode("utf-8"))
            elif url and isinstance(url, str):
                item = _pool_cas_item(_pool_download_cas(url, token_hint))
            else:
                m = _re.search(r"/api/v1/issues/[A-Za-z0-9_\-\.]+\.cas",
                               json.dumps(node, ensure_ascii=False))
                if m:
                    item = _pool_cas_item(_pool_download_cas(m.group(0), token_hint))
                elif err:
                    raise ValueError(str(err))
                else:
                    raise ValueError("取用响应中没有 CAS 内容或下载地址")
            item["entry_id"] = eid
            items.append(item)
        except Exception as e:  # noqa: BLE001
            failures.append({"entry_id": eid, "msg": str(e)})
    return items, failures


def pool_issue(entry_ids, names=None):
    ids = [x for x in (entry_ids or []) if x not in (None, "")]
    if not ids:
        raise ValueError("未选择要取用的条目")
    if len(ids) == 1:
        resp = pool_request("POST", "/api/v1/issues",
                            json_body={"entry_id": ids[0]}, diag_key="issue")
    else:
        resp = pool_request("POST", "/api/v1/issues/batch",
                            json_body={"entry_ids": ids}, diag_key="issue_batch")
    items, failures = _pool_extract_cas(resp, ids)
    # 共享源 CAS 的 name 可能是匿名 ID,按前端给的剧名+集号改名(秒传只认哈希,不受影响)
    names = names or {}
    for it in items:
        want = str(names.get(str(it.get("entry_id"))) or names.get(it.get("entry_id")) or "").strip()
        if not want:
            continue
        ext = os.path.splitext(it["info"].get("name") or "")[1] or ".mkv"
        if not want.lower().endswith(ext.lower()):
            want += ext
        raw = base64.b64decode(it["b64"])
        renamed = ct.rename_cas_bytes(raw, want)
        it["b64"] = base64.b64encode(renamed).decode("ascii")
        it["name"] = want
        it["info"] = cas_summary(renamed)
    return {"items": items, "failures": failures}


def pool_account_name():
    try:
        data = pool_request("GET", "/api/v1/auth/me", diag_key="me")
    except Exception:  # noqa: BLE001
        return ""
    inner = _pool_unwrap(data)
    name = ""
    if isinstance(inner, dict):
        name = str(_pool_pick(inner, ("username", "display_name", "nickname",
                                      "name", "email", "account"), "") or "")
    if name:
        s = load_settings()
        s["pool_account"] = name
        store_settings(s)
    return name


def _pool_web_session():
    """带 CookieJar 的 opener,预载本地保存的会话。"""
    import http.cookiejar
    jar = http.cookiejar.CookieJar()
    saved = (load_settings().get("pool_web_cookie") or "").strip()
    base, _cid = _pool_cfg()
    host = urllib.parse.urlparse(base).hostname or ""
    for pair in saved.split("; "):
        if "=" in pair:
            k, v = pair.split("=", 1)
            jar.set_cookie(http.cookiejar.Cookie(
                0, k.strip(), v.strip(), None, False, host, True,
                host.startswith("."), "/", True, False, None, False,
                None, None, {}))
    return jar, urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar))


def _pool_web_call(opener, path, body):
    base, _cid = _pool_cfg()
    req = urllib.request.Request(
        base + "/web-api/v1" + path,
        data=json.dumps(body).encode(), method="POST")
    req.add_header("User-Agent", "cas-tool/" + VERSION)
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Requested-With", "XMLHttpRequest")
    try:
        with opener.open(req, timeout=30) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise ValueError(_pool_err_text(e.code, e.read()))
    except Exception as e:  # noqa: BLE001
        raise ValueError("连接共享池失败: %s" % e)
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return {}


def pool_upload(items, is_remux=None):
    """网页账号登录后批量提交 CAS 到共享池,结果 TG 推送。
    会话保存在本地复用,失效才重新登录。"""
    s = load_settings()
    user = (s.get("pool_username") or "").strip()
    pw = s.get("pool_password") or ""
    if not user or not pw:
        raise ValueError("请先在设置里填写共享池账号密码")
    entries = []
    for it in items or []:
        b64 = str(it.get("b64") or "").strip()
        if not b64:
            continue
        try:
            cas_text = base64.b64decode(b64).decode("utf-8", "replace").strip()
        except Exception:  # noqa: BLE001
            cas_text = b64
        fname = str(it.get("name") or "")
        try:
            inner = json.loads(base64.b64decode(cas_text).decode(
                "utf-8", "replace"))
            if inner.get("name"):
                fname = str(inner["name"]) + ".cas"
        except Exception:  # noqa: BLE001
            pass
        entries.append({"base64": cas_text,
                        "filename": fname or None,
                        "is_remux": is_remux})
    if not entries:
        raise ValueError("没有可上传的 CAS")
    jar, opener = _pool_web_session()

    def _login_and_save():
        _pool_web_call(opener, "/auth/login",
                       {"name": user, "password": pw})
        cookie = "; ".join("%s=%s" % (c.name, c.value) for c in jar)
        if not cookie:
            raise ValueError("共享池登录未返回会话,请检查账号密码")
        s2 = load_settings()
        s2["pool_web_cookie"] = cookie
        store_settings(s2)

    if not list(jar):
        _login_and_save()
    try:
        resp = _pool_web_call(opener, "/sync/entries",
                              {"entries": entries})
    except ValueError as e:
        if "authentication" not in str(e).lower() and "401" not in str(e):
            raise
        _login_and_save()
        resp = _pool_web_call(opener, "/sync/entries",
                              {"entries": entries})
    result = resp if isinstance(resp, dict) else {"raw": resp}
    _upload_notify(entries, result)
    return result


_UPLOAD_PENDING = {"items": [], "timer": None}
_UPLOAD_LOCK = threading.Lock()


def _upload_notify(entries, result):
    """上传结果聚合:60 秒内多次上传合并一条 TG,避免批量刷屏。"""
    with _UPLOAD_LOCK:
        _UPLOAD_PENDING["items"].append((entries, result))
        if _UPLOAD_PENDING["timer"] is not None:
            _UPLOAD_PENDING["timer"].cancel()
        t = threading.Timer(60, _upload_notify_flush)
        t.daemon = True
        _UPLOAD_PENDING["timer"] = t
        t.start()


def _upload_notify_flush():
    with _UPLOAD_LOCK:
        items = _UPLOAD_PENDING["items"]
        _UPLOAD_PENDING["items"] = []
        _UPLOAD_PENDING["timer"] = None
    if not items:
        return
    s = load_settings()
    token_tg = s.get("tg_bot_token") or ""
    allow = s.get("tg_allow_id") or ""
    if not token_tg or not allow:
        return
    total = sum(len(e) for e, _r in items)
    acc = sum(r.get("accepted", 0) for _e, r in items)
    dup = sum(r.get("duplicated", 0) for _e, r in items)
    staged = sum(r.get("staged", 0) for _e, r in items)
    failed = sum(r.get("failed", 0) for _e, r in items)
    names = [e.get("filename") or "" for entries, _r in items
             for e in entries]
    title = names[0] if names else ""
    if len(names) > 1:
        import os.path as _osp
        title = _osp.commonprefix(names).rstrip(" ._-SE0123456789") or title
    lines = ["共享池上传完成:%s" % title,
             "提交 %s 份 CAS" % total,
             "入库 %s · 重复 %s · 待处理 %s · 失败 %s"
             % (acc, dup, staged, failed)]
    shown = 0
    for entries, result in items:
        for d in result.get("details") or []:
            if isinstance(d, dict) and d.get("status") not in (
                    "accepted", "duplicated") and shown < 20:
                idx = d.get("index")
                fname = (entries[idx].get("filename")
                         if isinstance(idx, int) and idx < len(entries)
                         else "")
                lines.append("%s:%s(%s)" % (fname or idx, d.get("status"),
                                            d.get("reason") or ""))
                shown += 1
    tg_send(token_tg, allow, "\n".join(lines))


def pool_disconnect():
    _POOL_CACHE.clear()
    s = load_settings()
    s["pool_access_token"] = ""
    s["pool_refresh_token"] = ""
    s["pool_access_exp"] = ""
    s["pool_account"] = ""
    store_settings(s)
    return {"authorized": False}



# ---------------------------------------------------------------------------
# STRM:把共享池条目生成 .strm 文件库(写入 OpenList 挂载的 NAS 本地目录),
# 点播时经 /play 解析:取 CAS -> 秒传还原到天翼中转目录 -> 302 到直链。
# ---------------------------------------------------------------------------
_STRM_CACHE_LOCK = threading.Lock()


def _strm_cache_path():
    return os.path.join(DATA_DIR, "strm_cache.json")


def _strm_cache_load():
    try:
        with open(_strm_cache_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _strm_cache_save(d):
    tmp = _strm_cache_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, _strm_cache_path())


def _strm_sanitize(name):
    return re.sub(r'[\\/:*?"<>|]', " ", str(name or "")).strip() or "未命名"


def _strm_score(entry):
    q = str(entry.get("quality") or "")
    m = re.search(r"(4320|2160|1440|1080|720|480)", q)
    return (int(m.group(1)) if m else 0, entry.get("size") or 0)


def _ol_mkdir_p(path):
    parts = [p for p in path.split("/") if p]
    cur = ""
    for p in parts:
        cur += "/" + p
        try:
            ol_post("/fs/mkdir", {"path": cur})
        except Exception:  # noqa: BLE001  # 已存在等错误忽略,写入时会再报错
            pass


def _pool_best_entries(body, multi=False):
    """全部季每集选源,返回 [(season, episode, entry)]。
    multi=True 时每集每个分辨率各选一个最佳源(entry 带 _variant 标签)。"""
    first = pool_series(body.get("tmdb_id"), body.get("media_type") or "", "")
    seasons = first.get("seasons") or []
    by_season = {}
    if seasons:
        for sn in seasons:
            d = first if sn == first.get("season") else pool_series(
                body.get("tmdb_id"), body.get("media_type") or "", sn)
            by_season[sn] = d.get("entries") or []
    else:
        by_season[None] = first.get("entries") or []
    out = []
    for sn, entries in by_season.items():
        best = {}
        for e in entries:
            if multi:
                q = str(e.get("quality") or "")
                m = re.search(r"(4320|2160|1440|1080|720|480)p?", q)
                variant = (m.group(1) + "p") if m else ""
                e = dict(e, _variant=variant)
                key = (e.get("season"), e.get("episode"), variant)
            else:
                key = (e.get("season"), e.get("episode"))
            if key not in best or _strm_score(e) > _strm_score(best[key]):
                best[key] = e
        # 同集只有一个版本时不带分辨率后缀
        counts = {}
        for k in best:
            counts[(k[0], k[1])] = counts.get((k[0], k[1]), 0) + 1
        for key, e in sorted(
                best.items(),
                key=lambda kv: (kv[0][0] or 0, kv[0][1] or 0,
                                -_strm_score(kv[1])[0])):
            if counts.get((key[0], key[1]), 0) <= 1:
                e = dict(e, _variant="")
            out.append((key[0], key[1], e))
    return out


def pool_strm_generate(body, host):
    """为一部剧/电影生成 STRM 文件树,返回 {count, dir}。"""
    s = load_settings()
    strm_dir = (s.get("strm_dir") or "").rstrip("/")
    if not strm_dir:
        raise ValueError("尚未配置 STRM 目录,请先在设置页填写")
    if not (s.get("strm_temp_dir") or ""):
        raise ValueError("尚未配置 STRM 中转目录(天翼),请先在设置页填写")
    if not s.get("strm_token"):
        import secrets as _secrets
        s["strm_token"] = _secrets.token_urlsafe(24)
        store_settings(s)
    base = (s.get("strm_base_url") or "").rstrip("/") or ("http://" + host)
    title = _strm_sanitize(body.get("title") or "")
    year = str(body.get("year") or "").strip()
    folder = title + (" (%s)" % year if year else "")
    written = 0
    prefetch_items = []
    is_movie = str(body.get("media_type") or "").lower() == "movie"
    entries = _pool_best_entries(body, multi=True)
    only = body.get("entry_ids")
    if only:
        only = {str(x) for x in only}
        entries = [t for t in entries if str(t[2].get("entry_id")) in only]
    for season, episode, e in entries:
        if True:
            variant = e.get("_variant") or ""
            suffix = "." + variant if variant else ""
            if not is_movie and season is not None and episode is not None:
                label = "S%02dE%02d" % (season, episode)
                name = "%s.%s%s" % (folder, label, suffix)
                dest_dir = "%s/%s/Season %02d" % (strm_dir, folder, season)
            else:
                name = folder + suffix
                dest_dir = "%s/%s" % (strm_dir, folder)
            rel_dir = dest_dir[len(strm_dir):].lstrip("/")
            url = "%s/play/%s?t=%s&name=%s&p=%s" % (
                base, urllib.parse.quote(str(e["entry_id"])),
                urllib.parse.quote(s["strm_token"]),
                urllib.parse.quote(name),
                urllib.parse.quote(rel_dir))
            _ol_mkdir_p(dest_dir)
            ol_put(dest_dir + "/" + name + ".strm", url.encode("utf-8"))
            written += 1
            prefetch_items.append({"entry_id": e["entry_id"], "name": name,
                                   "rel_dir": rel_dir, "title": folder})
    if not written:
        raise ValueError("该条目暂无可生成 STRM 的源")
    if is_movie:
        # 电影直接领 CAS 归档,不依赖池子后续可用性
        for it in prefetch_items:
            try:
                d = pool_issue([it["entry_id"]],
                               {str(it["entry_id"]): it["name"]})
                items = d.get("items") or []
                if items:
                    fname = items[0]["info"].get("name") or items[0]["name"]
                    _strm_archive_cas(it["entry_id"], it["name"],
                                      it["rel_dir"], items[0]["b64"], fname)
            except Exception:  # noqa: BLE001
                strm_prefetch_enqueue([it])
    else:
        strm_prefetch_enqueue(prefetch_items)
    return {"count": written, "episodes": len({(s_, e_) for s_, e_, _ in entries}), "dir": strm_dir + "/" + folder}


_STRM_RECENT = []
_STRM_NEW_RESTORES = []
_STRM_ENTRY_HITS = {}
_STRM_LOG = []
_STRM_ENTRY_LOCKS = {}
_STRM_ENTRY_LOCKS_GUARD = threading.Lock()
_STRM_URL_CACHE = {}
_STRM_FAIL_NOTIFIED = {}


def _strm_entry_lock(entry_id):
    with _STRM_ENTRY_LOCKS_GUARD:
        return _STRM_ENTRY_LOCKS.setdefault(str(entry_id), threading.Lock())


def _strm_burst(entry_id):
    """记录本次未还原请求,返回近 20 秒不同条目数(刮削探针是密集多条目)。"""
    now = time.time()
    _STRM_RECENT.append((now, str(entry_id)))
    del _STRM_RECENT[:-200]
    return len({e for ts, e in _STRM_RECENT if now - ts <= 20})


class _StrmProbe(Exception):
    pass


def strm_play_url(entry_id, token, name, rel_dir="", ua="", range_hdr=""):
    """点播解析:校验令牌,取 CAS(缓存),还原到中转目录,返回直链。"""
    s = load_settings()
    want = s.get("strm_token") or ""
    if not want or not token or token != want:
        raise PermissionError("令牌无效")
    temp = (s.get("strm_temp_dir") or "").rstrip("/")
    if not temp:
        raise ValueError("尚未配置 STRM 中转目录")
    _STRM_LOG.append({"ts": int(time.time()), "entry_id": str(entry_id),
                      "name": name, "ua": ua, "range": range_hdr})
    del _STRM_LOG[:-50]
    hit_url = _STRM_URL_CACHE.get(str(entry_id))
    if hit_url and time.time() - hit_url[1] < 600:
        return hit_url[0]
    with _strm_entry_lock(entry_id):
        return _strm_play_resolve(entry_id, name, rel_dir, temp, s)


def _strm_play_resolve(entry_id, name, rel_dir, temp, s):
    hit_url = _STRM_URL_CACHE.get(str(entry_id))
    if hit_url and time.time() - hit_url[1] < 600:
        return hit_url[0]
    with _STRM_CACHE_LOCK:
        cache = _strm_cache_load()
        hit = cache.get(str(entry_id)) or {}
        cas_b64 = hit.get("cas_b64") or ""
        fname = hit.get("name") or ""
        if not cas_b64 and name:
            # 本地优先:STRM 同目录已归档 CAS 则直接用,不请求共享池
            try:
                _sd = (s.get("strm_dir") or "").rstrip("/")
                _rel = "/".join(p for p in str(rel_dir or "").split("/")
                                if p and p not in (".", ".."))
                if _sd and _rel:
                    for _e in ol_list(_sd + "/" + _rel):
                        _n = _e.get("name") or ""
                        if _n.startswith(name + ".") and _n.endswith(".cas"):
                            _info = ol_get(_sd + "/" + _rel + "/" + _n)
                            _raw = (_info or {}).get("raw_url")
                            if _raw:
                                with urllib.request.urlopen(_raw, timeout=30) as _r:
                                    _data = _r.read()
                                cas_b64 = base64.b64encode(_data).decode()
                                fname = _n[:-4]
                                cache[str(entry_id)] = {
                                    "cas_b64": cas_b64, "name": fname,
                                    "ts": int(time.time()), "archived": True}
                                _strm_cache_save(cache)
                            break
            except Exception:  # noqa: BLE001
                cas_b64 = ""
        if not cas_b64:
            d = pool_issue([entry_id], {str(entry_id): name} if name else {})
            items = d.get("items") or []
            if not items:
                fails = d.get("failures") or []
                raise ValueError("取用 CAS 失败: %s"
                                 % (fails[0]["msg"] if fails else "无可用源"))
            cas_b64 = items[0]["b64"]
            fname = items[0]["info"].get("name") or items[0]["name"]
            if name and not str(entry_id).startswith("local-"):
                try:
                    _ext = os.path.splitext(fname)[1] or ".mkv"
                    cas_b64 = base64.b64encode(ct.rename_cas_bytes(
                        base64.b64decode(cas_b64), name + _ext)).decode("ascii")
                    fname = name + _ext
                except Exception:  # noqa: BLE001
                    pass
            cache[str(entry_id)] = {"cas_b64": cas_b64, "name": fname,
                                    "ts": int(time.time())}
            _strm_cache_save(cache)
        # CAS 归档到 STRM 同目录(失败不影响播放)
        strm_dir = (s.get("strm_dir") or "").rstrip("/")
        rel = "/".join(p for p in str(rel_dir or "").split("/")
                       if p and p not in (".", ".."))
        if strm_dir and rel and not hit.get("archived"):
            def _archive():
                for attempt in range(3):
                    try:
                        ol_put(strm_dir + "/" + rel + "/" + fname + ".cas",
                               base64.b64decode(cas_b64))
                        with _STRM_CACHE_LOCK:
                            c = _strm_cache_load()
                            c[str(entry_id)] = dict(
                                c.get(str(entry_id)) or {},
                                cas_b64=cas_b64, name=fname, archived=True)
                            _strm_cache_save(c)
                        return
                    except Exception as e:  # noqa: BLE001
                        if attempt == 2:
                            _STRM_LOG.append(
                                {"ts": int(time.time()),
                                 "entry_id": str(entry_id),
                                 "result": "archive_fail", "error": str(e)})
                        time.sleep(2)
            threading.Thread(target=_archive, daemon=True).start()
    dest = temp + "/" + fname

    def _fetch():
        try:
            info = ol_get(dest)
        except Exception:  # noqa: BLE001
            return None
        if info and not info.get("is_dir") and info.get("raw_url"):
            return info["raw_url"]
        return None

    url = _fetch()
    if not url:
        # 还原前先刷新目录确认文件是否已存在,避免重复还原产生重名文件
        exists = False
        try:
            exists = any(e.get("name") == fname and not e.get("is_dir")
                         for e in ol_list(temp, refresh=True))
        except Exception:  # noqa: BLE001
            exists = False
        if not exists:
            ok, msg = restore_openlist(base64.b64decode(cas_b64),
                                        fname + ".cas", temp, precheck=False)
            if not ok:
                raise ValueError("还原失败: %s" % msg)
        deadline = time.time() + 30
        last_refresh = 0
        while time.time() < deadline and not url:
            url = _fetch()
            if not url:
                # 秒传后 OpenList 目录缓存可能不立即出现新文件,定期强制刷新
                if time.time() - last_refresh >= 2:
                    last_refresh = time.time()
                    try:
                        ol_list(temp, refresh=True)
                    except Exception:  # noqa: BLE001
                        pass
                    url = _fetch()
                if not url:
                    time.sleep(0.3)
    if not url:
        raise ValueError("还原后未取到播放直链,请稍后重试")
    _STRM_URL_CACHE[str(entry_id)] = (url, time.time())
    return url



_STRM_FOLLOW_LOCK = threading.Lock()


def _strm_follows_path():
    return os.path.join(DATA_DIR, "strm_follows.json")


def strm_follows_load():
    try:
        with open(_strm_follows_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except Exception:  # noqa: BLE001
        return []


def _strm_follows_save(items):
    tmp = _strm_follows_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)
    os.replace(tmp, _strm_follows_path())


def _play_history_path():
    return os.path.join(DATA_DIR, "play_history.json")
def play_history_load():
    try:
        with open(_play_history_path(), encoding="utf-8") as f:
            d=json.load(f); return d if isinstance(d,list) else []
    except Exception:
        return []
def _play_history_save(items):
    tmp=_play_history_path()+".tmp"
    with open(tmp,"w",encoding="utf-8") as f: json.dump(items,f,ensure_ascii=False)
    os.replace(tmp,_play_history_path())

def pool_strm_follow(body, host):
    """追剧开关:加入时立即生成 STRM 并记录集数;取消时仅移除记录。"""
    tmdb_id = str(body.get("tmdb_id") or "")
    if not tmdb_id:
        raise ValueError("缺少 tmdb_id")
    with _STRM_FOLLOW_LOCK:
        items = strm_follows_load()
        if body.get("action") == "remove":
            items = [x for x in items if str(x.get("tmdb_id")) != tmdb_id]
            _strm_follows_save(items)
            return {"following": False, "follows": items}
        if body.get("pending"):
            # 未收录蹲守:先记录,检查时发现收录再生成
            item = {"tmdb_id": tmdb_id,
                    "media_type": body.get("media_type") or "",
                    "title": body.get("title") or "",
                    "year": body.get("year") or "",
                    "count": 0, "pending": True, "poster": body.get("poster") or "",
                    "last_check": int(time.time()), "last_new": 0}
            items = [x for x in items if str(x.get("tmdb_id")) != tmdb_id]
            items.append(item)
            _strm_follows_save(items)
            return {"following": True, "pending": True, "count": 0,
                    "follows": items}
        gen = pool_strm_generate(body, host)
        item = {"tmdb_id": tmdb_id,
                "media_type": body.get("media_type") or "",
                "title": body.get("title") or "",
                "year": body.get("year") or "",
                "count": gen["count"], "episodes": gen.get("episodes"), "poster": body.get("poster") or "",
                "last_check": int(time.time()),
                "last_new": int(time.time())}
        items = [x for x in items if str(x.get("tmdb_id")) != tmdb_id]
        items.append(item)
        _strm_follows_save(items)
        return {"following": True, "count": gen["count"], "dir": gen["dir"],
                "follows": items}


def strm_follow_check_once(host=""):
    """检查一轮追剧:有新集则重新生成 STRM。返回更新列表。"""
    s = load_settings()
    if not (s.get("strm_dir") and s.get("strm_temp_dir")):
        return []
    with _STRM_FOLLOW_LOCK:
        items = strm_follows_load()
    updates = []
    for item in items:
        body = {"tmdb_id": item["tmdb_id"],
                "media_type": item.get("media_type"),
                "title": item.get("title"), "year": item.get("year")}
        try:
            _eps = len({e.get("episode") for e in _pool_best_entries(body) if e.get("episode")})
            count = _eps or len(_pool_best_entries(body))
            if count > int(item.get("episodes") or item.get("count") or 0):
                was_pending = bool(item.get("pending"))
                item["pending"] = False
                gen = pool_strm_generate(body, host or "127.0.0.1:8099")
                count = gen.get("episodes") or count
                item["count"] = gen["count"]
                updates.append({"title": item.get("title"),
                                "old": int(item.get("episodes") or 0),
                                "new": count, "pending": was_pending})
                item["last_new"] = int(time.time())
        except Exception:  # noqa: BLE001  # 单部失败不影响其他,下轮再试
            continue
        item["episodes"] = count
        item["last_check"] = int(time.time())
        # 已完结且集数齐全:移出追剧列表
        if (item.get("media_type") == "tv" and count > 0
                and not item.get("pending")):
            try:
                meta = (pool_series(item["tmdb_id"], "tv", "")
                        .get("meta") or {})
                queue = _strm_prefetch_load()
                cas_done = not any(q.get("title") == item.get("title")
                                   for q in queue)
                if (meta.get("is_completed") and not meta.get("gap")
                        and cas_done):
                    item["_done"] = True
                    updates.append({"title": item.get("title"),
                                    "old": count, "new": count,
                                    "completed": True})
            except Exception:  # noqa: BLE001
                pass
        if (item.get("media_type") == "movie" and count > 0
                and not item.get("pending")):
            queue = _strm_prefetch_load()
            if not any(q.get("title") == item.get("title") for q in queue):
                item["_done"] = True
                updates.append({"title": item.get("title"), "old": count,
                                "new": count, "completed": True})
        time.sleep(2)
    items = [x for x in items if not x.pop("_done", False)]
    with _STRM_FOLLOW_LOCK:
        _strm_follows_save(items)
    if updates:
        token = (s.get("tg_bot_token") or "").strip()
        allow = (s.get("tg_allow_id") or "").strip()
        if token and allow:
            for u in updates:
                try:
                    tg_send(token, allow,
                            ("追剧完结:《%s》共 %s 集已齐,已移出追剧列表"
                             % (u.get("title"), u.get("new")))
                            if u.get("completed") else
                            ("蹲守收录:《%s》已收录,STRM 已生成(%s 集)"
                             % (u.get("title"), u.get("new"))) if u.get("pending")
                            else "追剧更新:《%s》%s → %s 集,STRM 已更新"
                            % (u.get("title"), u.get("old"), u.get("new")))
                except Exception:  # noqa: BLE001
                    pass
    return updates


def _cron_field_match(field, value, lo, hi):
    for part in field.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            step = int(s)
            if step <= 0:
                raise ValueError("cron 步长不合法")
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
        else:
            a = b = int(part)
        if not (lo <= a <= b <= hi):
            raise ValueError("cron 数值超出范围")
        if a <= value <= b and (value - a) % step == 0:
            return True
    return False


def _cron_validate(expr):
    f = expr.split()
    if len(f) != 5:
        raise ValueError("cron 须为 5 段:分 时 日 月 周")
    for field, lo, hi in zip(f, (0, 0, 1, 1, 0), (59, 23, 31, 12, 7)):
        _cron_field_match(field, lo, lo, hi)
    return f


def _cron_match(expr, dt):
    try:
        f = _cron_validate(expr)
    except Exception:  # noqa: BLE001
        return False
    dow = (dt.weekday() + 1) % 7
    return (_cron_field_match(f[0], dt.minute, 0, 59)
            and _cron_field_match(f[1], dt.hour, 0, 23)
            and _cron_field_match(f[2], dt.day, 1, 31)
            and _cron_field_match(f[3], dt.month, 1, 12)
            and (_cron_field_match(f[4], dow, 0, 7)
                 or (dow == 0 and _cron_field_match(f[4], 7, 0, 7))))


def strm_temp_cleanup():
    """删除中转目录中超过保留天数的文件,返回删除数量。"""
    s = load_settings()
    temp = (s.get("strm_temp_dir") or "").rstrip("/")
    try:
        keep = int(s.get("strm_temp_keep_days") or 30)
    except (TypeError, ValueError):
        keep = 30
    if not temp or keep <= 0:
        return 0
    cutoff = time.time() - keep * 86400
    names = []
    for e in ol_list(temp):
        if e.get("is_dir"):
            continue
        ts = 0
        mod = str(e.get("modified") or "")
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z",
                    "%Y-%m-%d %H:%M:%S"):
            try:
                ts = time.mktime(time.strptime(mod[:26], fmt))
                break
            except Exception:  # noqa: BLE001
                continue
        if ts and ts < cutoff:
            names.append(e["name"])
    if names:
        ol_post("/fs/remove", {"dir": temp, "names": names})
    return len(names)


def strm_temp_stat():
    s = load_settings()
    temp = (s.get("strm_temp_dir") or "").rstrip("/")
    if not temp:
        return {"count": 0, "bytes": 0}
    files = [e for e in ol_list(temp) if not e.get("is_dir")]
    return {"count": len(files),
            "bytes": sum(int(e.get("size") or 0) for e in files)}


def strm_temp_clear_all():
    """清空中转全部文件,返回删除数量。"""
    s = load_settings()
    temp = (s.get("strm_temp_dir") or "").rstrip("/")
    if not temp:
        return 0
    names = [e["name"] for e in ol_list(temp) if not e.get("is_dir")]
    if names:
        ol_post("/fs/remove", {"dir": temp, "names": names})
    _STRM_URL_CACHE.clear()
    return len(names)


_STRM_PREFETCH_LOCK = threading.Lock()
_STRM_PREFETCH_LAST = [0]


def _strm_prefetch_path():
    return os.path.join(DATA_DIR, "strm_prefetch.json")


def _strm_prefetch_load():
    try:
        with open(_strm_prefetch_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except Exception:  # noqa: BLE001
        return []


def _strm_prefetch_save(items):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(_strm_prefetch_path(), "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)


def _scan_cas_items(root):
    """服务端扫描目录下全部 .cas,返回 scan_strm_generate 的 items。"""
    items = []

    def walk(dirpath, depth=0):
        if len(items) >= 5000 or depth > 6:
            return
        for e in ol_list(dirpath):
            p = dirpath.rstrip("/") + "/" + e["name"]
            if e.get("is_dir"):
                walk(p, depth + 1)
            elif e["name"].lower().endswith(".cas"):
                try:
                    with ol_download_iter(p) as r:
                        cas_bytes = r.read()
                    info = ct.decode_cas_bytes(cas_bytes)
                except Exception:  # noqa: BLE001
                    continue
                if not str(info.get("name") or "").lower().endswith(
                        (".mkv", ".mp4")):
                    continue
                items.append({
                    "b64": base64.b64encode(cas_bytes).decode(),
                    "info": info, "src": p})
    walk(root.rstrip("/") or "/")
    return items

def scan_strm_generate(items, host):
    """自有 CAS 生成 STRM:剧名/年份/季从来源路径解析,集号/分辨率从
    CAS 内部文件名解析;CAS 归档到 STRM 同目录,点播不依赖共享池。"""
    import hashlib as _hl
    s = load_settings()
    strm_dir = (s.get("strm_dir") or "").rstrip("/")
    if not strm_dir:
        raise ValueError("尚未配置 STRM 目录,请先在设置页填写")
    if not (s.get("strm_temp_dir") or ""):
        raise ValueError("尚未配置 STRM 中转目录(天翼),请先在设置页填写")
    if not s.get("strm_token"):
        import secrets as _secrets
        s["strm_token"] = _secrets.token_urlsafe(24)
        store_settings(s)
    base = (s.get("strm_base_url") or "").rstrip("/") or ("http://" + host)
    written = 0
    for it in items or []:
        b64 = it.get("b64") or ""
        if not b64:
            continue
        info_name = str((it.get("info") or {}).get("name") or it.get("name") or "")
        src_path = str(it.get("src") or "")
        segs = [p for p in src_path.split("/") if p]
        dirs = segs[:-1]
        season = None
        title_folder = ""
        for i, seg in enumerate(dirs):
            m = re.match(r"(?i)season\s*(\d+)$", seg) or re.match(r"(?i)s(\d+)$", seg)
            if m:
                season = int(m.group(1))
                if i > 0:
                    title_folder = dirs[i - 1]
                break
        if not title_folder and dirs:
            title_folder = dirs[-1]
        m = re.search(r"(?i)S(\d{1,2})E(\d{1,3})", info_name)
        episode = None
        if m:
            if season is None:
                season = int(m.group(1))
            episode = int(m.group(2))
        else:
            m = re.search(r"第\s*(\d{1,3})\s*集", info_name)
            if m:
                episode = int(m.group(1))
                if season is None:
                    season = 1
        # 剧名/年份:优先路径文件夹,其次 CAS 内部文件名
        folder = _strm_sanitize(title_folder)
        if not folder or folder.lower() in ("season",):
            ym = re.search(r"(19|20)\d{2}", info_name)
            base_title = re.split(r"(?i)S\d{1,2}E\d{1,3}", info_name)[0]
            base_title = re.sub(r"[._]+", " ", base_title).strip(" -")
            folder = _strm_sanitize(base_title)
            if ym and folder and not re.search(r"\d{4}", folder):
                folder = "%s (%s)" % (folder, ym.group(0))
        if not folder:
            folder = "未命名"
        vm = re.search(r"(4320|2160|1440|1080|720|480)p", info_name, re.I)
        variant = (vm.group(1) + "p") if vm else ""
        # 手动确认/修改的字段优先
        if it.get("title"):
            folder = _strm_sanitize(str(it["title"]))
            if it.get("year"):
                folder = "%s (%s)" % (folder, it["year"])
        if it.get("season") not in (None, ""):
            season = int(it["season"])
        if it.get("episode") not in (None, ""):
            episode = int(it["episode"])
            if season is None:
                season = 1
        if it.get("variant") is not None:
            variant = str(it["variant"] or "")
        # 同集多分辨率才带后缀:先按无后缀命名,冲突时由同名覆盖风险提示
        if season is not None and episode is not None:
            name = "%s.S%02dE%02d" % (folder, season, episode)
            dest_dir = "%s/%s/Season %02d" % (strm_dir, folder, season)
        else:
            name = folder
            dest_dir = "%s/%s" % (strm_dir, folder)
        if variant:
            name = name + "." + variant
        rel_dir = dest_dir[len(strm_dir):].lstrip("/")
        entry_id = "local-" + _hl.sha1(b64.encode()).hexdigest()[:16]
        url = "%s/play/%s?t=%s&name=%s&p=%s" % (
            base, entry_id, urllib.parse.quote(s["strm_token"]),
            urllib.parse.quote(name), urllib.parse.quote(rel_dir))
        _ol_mkdir_p(dest_dir)
        ol_put(dest_dir + "/" + name + ".strm", url.encode("utf-8"))
        ext = os.path.splitext(info_name)[1] or ".mkv"
        try:
            renamed = ct.rename_cas_bytes(base64.b64decode(b64), name + ext)
            b64 = base64.b64encode(renamed).decode("ascii")
        except Exception:  # noqa: BLE001
            pass
        _strm_archive_cas(entry_id, name, rel_dir, b64, name + ext)
        written += 1
    if not written:
        raise ValueError("未选择可生成 STRM 的 CAS")
    return {"count": written}


def scan_strm_parse(items):
    """预览解析:返回每份 CAS 解析出的剧名/年份/季/集/分辨率,供确认修改。"""
    out = []
    for it in items or []:
        info_name = str((it.get("info") or {}).get("name") or it.get("name") or "")
        segs = [p for p in str(it.get("src") or "").split("/") if p]
        dirs = segs[:-1]
        season = None
        title_folder = ""
        for i, seg in enumerate(dirs):
            m = re.match(r"(?i)season\s*(\d+)$", seg) or re.match(r"(?i)s(\d+)$", seg)
            if m:
                season = int(m.group(1))
                if i > 0:
                    title_folder = dirs[i - 1]
                break
        if not title_folder and dirs:
            title_folder = dirs[-1]
        episode = None
        m = re.search(r"(?i)S(\d{1,2})E(\d{1,3})", info_name)
        if m:
            if season is None:
                season = int(m.group(1))
            episode = int(m.group(2))
        else:
            m = re.search(r"第\s*(\d{1,3})\s*集", info_name)
            if m:
                episode = int(m.group(1))
                if season is None:
                    season = 1
        folder = _strm_sanitize(title_folder)
        year = ""
        ym = re.search(r"\((\d{4})\)", folder)
        if ym:
            year = ym.group(1)
            folder = folder[:ym.start()].strip()
        if not folder or folder.lower() in ("season",):
            ym = re.search(r"(19|20)\d{2}", info_name)
            base_title = re.split(r"(?i)S\d{1,2}E\d{1,3}", info_name)[0]
            folder = _strm_sanitize(re.sub(r"[._]+", " ", base_title).strip(" -"))
            year = ym.group(0) if ym else ""
        vm = re.search(r"(4320|2160|1440|1080|720|480)p", info_name, re.I)
        out.append({"title": folder, "year": year, "season": season,
                    "episode": episode,
                    "variant": (vm.group(1) + "p") if vm else "",
                    "info_name": info_name})
    return out


def strm_prefetch_enqueue(items):
    """items: [{entry_id, name, rel_dir, title}],已缓存/已在队列的跳过。"""
    with _STRM_PREFETCH_LOCK:
        queue = _strm_prefetch_load()
        queued = {str(q.get("entry_id")) for q in queue}
        cache = _strm_cache_load()
        added = 0
        for it in items:
            eid = str(it["entry_id"])
            if eid in queued:
                continue
            hit = cache.get(eid) or {}
            if hit.get("cas_b64") and hit.get("archived"):
                continue
            queue.append({"entry_id": eid, "name": it.get("name") or "",
                          "rel_dir": it.get("rel_dir") or "",
                          "title": it.get("title") or ""})
            queued.add(eid)
            added += 1
        _strm_prefetch_save(queue)
        return added


def _strm_archive_cas(entry_id, name, rel_dir, cas_b64, fname):
    s = load_settings()
    strm_dir = (s.get("strm_dir") or "").rstrip("/")
    rel = "/".join(p for p in str(rel_dir or "").split("/")
                   if p and p not in (".", ".."))
    if strm_dir and rel:
        ol_put(strm_dir + "/" + rel + "/" + fname + ".cas",
               base64.b64decode(cas_b64))
    with _STRM_CACHE_LOCK:
        c = _strm_cache_load()
        c[str(entry_id)] = {"cas_b64": cas_b64, "name": fname,
                            "ts": int(time.time()), "archived": True}
        _strm_cache_save(c)


def strm_prefetch_once():
    """领一批预取 CAS 并归档,返回 (领到数, 剩余数)。"""
    s = load_settings()
    try:
        batch = max(1, int(s.get("strm_prefetch_batch") or 3))
    except (TypeError, ValueError):
        batch = 3
    with _STRM_PREFETCH_LOCK:
        queue = _strm_prefetch_load()
    if not queue:
        return 0, 0
    take = queue[:batch]
    names = {q["entry_id"]: q["name"] for q in take if q.get("name")}
    ids = [int(q["entry_id"]) if str(q["entry_id"]).isdigit()
           else q["entry_id"] for q in take]
    d = pool_issue(ids, names)
    if d.get("failures"):
        _STRM_LOG.append({"ts": int(time.time()), "result": "prefetch_fail",
                          "error": str(d["failures"])[:300]})
    by_id = {}
    for it in d.get("items") or []:
        by_id[str(it.get("entry_id"))] = it
    done_ids = set()
    for q in take:
        it = by_id.get(q["entry_id"])
        if not it:
            continue
        fname = it["info"].get("name") or it["name"]
        _strm_archive_cas(q["entry_id"], q["name"], q["rel_dir"],
                          it["b64"], fname)
        done_ids.add(q["entry_id"])
    with _STRM_PREFETCH_LOCK:
        queue = [q for q in _strm_prefetch_load()
                 if q["entry_id"] not in done_ids]
        _strm_prefetch_save(queue)
    return len(done_ids), len(queue)


def strm_prefetch_loop():
    notified = False
    while True:
        try:
            s = load_settings()
            try:
                interval = max(1, int(s.get("strm_prefetch_interval") or 5))
            except (TypeError, ValueError):
                interval = 5
            queue = _strm_prefetch_load()
            if queue and time.time() - _STRM_PREFETCH_LAST[0] >= interval * 60:
                _STRM_PREFETCH_LAST[0] = time.time()
                got, remain = strm_prefetch_once()
                notified = False
                if remain == 0 and got:
                    token = (s.get("tg_bot_token") or "").strip()
                    allow = (s.get("tg_allow_id") or "").strip()
                    if token and allow:
                        tg_send(token, allow, "STRM 预取完成:CAS 已全部归档")
        except Exception as e:  # noqa: BLE001
            if not notified:
                notified = True
                try:
                    s = load_settings()
                    token = (s.get("tg_bot_token") or "").strip()
                    allow = (s.get("tg_allow_id") or "").strip()
                    if token and allow:
                        tg_send(token, allow,
                                "STRM 预取暂停:%s(恢复后自动继续)" % e)
                except Exception:  # noqa: BLE001
                    pass
        time.sleep(20)


def strm_audit_once():
    """定期比对 STRM 库:缺归档 CAS 的池子条目入预取队列补漏,
    自有 CAS 缺失只报告。返回 {checked, enqueued, missing_local}。"""
    s = load_settings()
    strm_dir = (s.get("strm_dir") or "").rstrip("/")
    if not strm_dir:
        return {"checked": 0, "enqueued": 0, "missing_local": []}
    checked = 0
    enqueue = []
    missing_local = []

    def walk(path, rel, depth):
        nonlocal checked
        if depth > 4:
            return
        try:
            entries = ol_list(path)
        except Exception:  # noqa: BLE001
            return
        names = [e["name"] for e in entries if not e["is_dir"]]
        for e in entries:
            if e["is_dir"]:
                walk(path + "/" + e["name"],
                     (rel + "/" + e["name"]).strip("/"), depth + 1)
            elif e["name"].lower().endswith(".strm"):
                checked += 1
                stem = e["name"][:-5]
                if any(n.startswith(stem + ".") and n.lower().endswith(".cas")
                       for n in names):
                    continue
                # 缺归档 CAS:读 STRM 内容解析 entry_id
                try:
                    info = ol_get(path + "/" + e["name"])
                    raw = info.get("raw_url") or ""
                    text = _fetch(raw).decode("utf-8", "ignore") if raw else ""
                except Exception:  # noqa: BLE001
                    continue
                m = re.search(r"/play/([^?&]+)", text)
                if not m:
                    continue
                entry_id = urllib.parse.unquote(m.group(1))
                q = urllib.parse.parse_qs(urllib.parse.urlparse(text.strip()).query)
                name = (q.get("name") or [stem])[0]
                rel_dir = (q.get("p") or [rel])[0]
                if entry_id.startswith("local-"):
                    missing_local.append(rel + "/" + e["name"])
                else:
                    enqueue.append({"entry_id": entry_id, "name": name,
                                    "rel_dir": rel_dir, "title": stem})

    walk(strm_dir, "", 0)
    added = strm_prefetch_enqueue(enqueue) if enqueue else 0
    if added or missing_local:
        token = (s.get("tg_bot_token") or "").strip()
        allow = (s.get("tg_allow_id") or "").strip()
        if token and allow:
            lines = []
            if added:
                lines.append("STRM 补漏:%d 份 CAS 未归档,已入预取队列" % added)
            if missing_local:
                lines.append("自有 CAS 缺失 %d 份(需手动补):\n%s"
                             % (len(missing_local),
                                "\n".join(missing_local[:10])))
            try:
                tg_send(token, allow, "\n".join(lines))
            except Exception:  # noqa: BLE001
                pass
    return {"checked": checked, "enqueued": added,
            "missing_local": missing_local}


def strm_follow_loop():
    import datetime as _dt
    last_run = ""
    while True:
        try:
            expr = (load_settings().get("strm_check_cron") or "0 4 * * *").strip()
            stamp = time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() + 8 * 3600))
            if stamp != last_run and _cron_match(expr, _dt.datetime.utcnow() + _dt.timedelta(hours=8)):
                last_run = stamp
                strm_follow_check_once()
                strm_temp_cleanup()
                strm_audit_once()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(30)


def cas_summary(cas_bytes):
    obj = ct.decode_cas_bytes(cas_bytes)
    return {
        "name": obj.get("name", ""), "size": obj.get("size", ""),
        "md5": obj.get("md5", ""), "sliceMd5": obj.get("sliceMd5", ""),
        "sha256": obj.get("sha256", ""), "kind": ct.cas_kind(obj),
        "create_time": obj.get("create_time", ""),
        "has_recover_pass": bool(obj.get("recover_pass")),
    }


def _scan_original_state(summary, entries):
    """根据 CAS 所在目录的文件清单判定原文件状态。

    返回 (state, existing_size)：同名且同大小为 existing；同名但
    大小不同为 name_conflict；未找到同名文件为 missing。
    """
    target = str(summary.get("name") or "").strip().lower()
    if not target:
        return "missing", None
    try:
        wanted_size = int(summary.get("size"))
    except (TypeError, ValueError):
        wanted_size = None
    for entry in entries:
        if entry.get("is_dir"):
            continue
        if str(entry.get("name") or "").strip().lower() != target:
            continue
        try:
            existing_size = int(entry.get("size") or 0)
        except (TypeError, ValueError):
            existing_size = None
        if wanted_size is not None and existing_size == wanted_size:
            return "existing", existing_size
        return "name_conflict", existing_size
    return "missing", None


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------

SESSIONS = set()
SESSIONS_LOCK = threading.Lock()


def make_session():
    tok = uuid.uuid4().hex + uuid.uuid4().hex
    with SESSIONS_LOCK:
        SESSIONS.add(tok)
    return tok


def session_ok(handler):
    # 自动化接口:X-API-Token 头与设置中的 api_token 一致即放行
    tok = handler.headers.get("X-API-Token") or ""
    if tok:
        saved = (load_settings().get("api_token") or "")
        if saved and tok == saved:
            return True
    if not password_required():
        return True
    cookie = handler.headers.get("Cookie", "")
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith("cas_sess="):
            with SESSIONS_LOCK:
                return part[9:] in SESSIONS
    return False


class Handler(BaseHTTPRequestHandler):
    server_version = "cas-web/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # -- 基础读写 -----------------------------------------------------------
    def send_bytes(self, data, ctype="application/json; charset=utf-8", status=200, extra=None):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, obj, status=200):
        self.send_bytes(json.dumps(obj, ensure_ascii=False), status=status)

    def ok(self, data=None, msg="ok"):
        self.send_json({"ok": True, "msg": msg, "data": data})

    def fail(self, msg, status=200):
        self.send_json({"ok": False, "msg": str(msg), "data": None}, status=status)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8"))

    # -- 路由 ---------------------------------------------------------------
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if path == "/healthz":
            return self.send_bytes("ok", "text/plain")
        if path.startswith("/play/"):
            entry_id = urllib.parse.unquote(
                path[len("/play/"):].split("/")[0])
            t0 = time.time()
            try:
                url = strm_play_url(entry_id, (qs.get("t") or [""])[0],
                                    (qs.get("name") or [""])[0],
                                    (qs.get("p") or [""])[0],
                                    self.headers.get("User-Agent") or "",
                                    self.headers.get("Range") or "")
            except PermissionError as e:
                _STRM_LOG.append({"ts": int(time.time()), "entry_id": entry_id,
                                  "result": "403", "ms": int((time.time() - t0) * 1000),
                                  "error": str(e)})
                return self.fail(str(e), status=403)
            except Exception as e:  # noqa: BLE001
                _STRM_LOG.append({"ts": int(time.time()), "entry_id": entry_id,
                                  "result": "502", "ms": int((time.time() - t0) * 1000),
                                  "error": str(e)})
                # 点播还原失败 TG 通知(同集 1 小时内只发一次,避免重试刷屏)
                last = _STRM_FAIL_NOTIFIED.get(entry_id, 0)
                if time.time() - last > 3600:
                    _STRM_FAIL_NOTIFIED[entry_id] = time.time()
                    s = load_settings()
                    token = (s.get("tg_bot_token") or "").strip()
                    allow = (s.get("tg_allow_id") or "").strip()
                    if token and allow:
                        try:
                            tg_send(token, allow,
                                    "点播还原失败:%s\n%s"
                                    % ((qs.get("name") or [entry_id])[0], e))
                        except Exception:  # noqa: BLE001
                            pass
                return self.fail(str(e), status=502)
            _STRM_LOG.append({"ts": int(time.time()), "entry_id": entry_id,
                              "result": "302",
                              "ms": int((time.time() - t0) * 1000)})
            del _STRM_LOG[:-50]
            return self.send_bytes("", status=302, extra={"Location": url})
        if path == "/":
            if password_required() and not session_ok(self):
                return self.send_bytes(LOGIN_HTML, "text/html; charset=utf-8")
            return self.send_bytes(INDEX_HTML, "text/html; charset=utf-8")
        if not session_ok(self):
            return self.fail("未登录", status=401)
        try:
            if path == "/api/status":
                return self.api_status()
            if path == "/api/settings":
                return self.ok(public_settings())
            if path == "/api/inbox":
                return self.ok(load_inbox())
            if path == "/api/pool/catalog":
                page = int((qs.get("page") or ["1"])[0] or 1)
                return self.ok(pool_catalog(
                    page=page, order=(qs.get("order") or [""])[0],
                    media_type=(qs.get("media_type") or [""])[0],
                    year=(qs.get("year") or [""])[0],
                    category=(qs.get("category") or [""])[0]))
            if path == "/api/pool/categories":
                return self.ok(pool_categories(
                    (qs.get("media_type") or [""])[0]))
            if path == "/api/pool/search":
                return self.ok(pool_search((qs.get("q") or [""])[0]))
            if path == "/api/pool/series":
                return self.ok(pool_series((qs.get("tmdb_id") or [""])[0],
                                           (qs.get("media_type") or [""])[0],
                                           (qs.get("season") or [""])[0]))
            if path == "/api/pool/strm/follows":
                items = strm_follows_load()
                queue = _strm_prefetch_load()
                for x in items:
                    left = sum(1 for q in queue
                               if q.get("title") == x.get("title"))
                    x["cas_done"] = max(0, int(x.get("count") or 0) - left)
                return self.ok(items)
            if path == "/api/play/history":
                return self.ok(play_history_load())
            if path == "/api/pool/diag":
                return self.ok(dict(_POOL_DIAG, play_log=_STRM_LOG[-20:]))
            if path == "/api/list":
                return self.api_list(qs)
            if path == "/api/jobs":
                with JOBS_LOCK:
                    jobs = sorted(JOBS.values(), key=lambda j: -j["ts"])
                return self.ok(jobs[:100])
            return self.fail("无此路径", status=404)
        except Exception as e:  # noqa: BLE001
            return self.fail(e)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/login":
            body = self.read_json()
            if verify_password(body.get("password") or ""):
                tok = make_session()
                return self.send_bytes(
                    json.dumps({"ok": True, "msg": "ok", "data": None}),
                    extra={"Set-Cookie": "cas_sess=%s; Path=/; HttpOnly; SameSite=Lax" % tok})
            if not password_required():
                return self.ok()
            return self.fail("口令不对")
        if not session_ok(self):
            return self.fail("未登录", status=401)
        try:
            body = self.read_json()
            if path == "/api/check189":
                try:
                    cas_bytes = base64.b64decode(body.get("cas_b64", ""))
                    meta = ct.decode_cas_bytes(cas_bytes)
                    sk = load_settings()["tianyi_session_key"]
                    return self.ok(ct.check_189_cas(sk, meta))
                except Exception as e:  # noqa: BLE001
                    return self.fail(str(e))
            if path == "/api/inspect":
                cas_bytes = base64.b64decode(body.get("cas_b64", ""))
                return self.ok(cas_summary(cas_bytes))
            if path == "/api/renamecas":
                new_name = str(body.get("name") or "").strip()
                if not new_name:
                    return self.fail("新文件名不能为空")
                if "/" in new_name or "\\" in new_name:
                    return self.fail("文件名不能包含 / 或 \\")
                if len(new_name) > 200:
                    return self.fail("文件名过长(上限 200 字符)")
                try:
                    cas_bytes = base64.b64decode(body.get("cas_b64", ""))
                    renamed = ct.rename_cas_bytes(cas_bytes, new_name)
                except Exception as e:  # noqa: BLE001
                    return self.fail("重命名失败: %s" % e)
                return self.ok({"cas_b64": base64.b64encode(renamed).decode("ascii"),
                                "name": new_name})
            if path == "/api/lastdir":
                cur = load_settings()
                if "target189" in body:
                    cur["last_target189"] = str(body.get("target189") or "").strip()
                if "parent139" in body:
                    cur["last_parent139"] = str(body.get("parent139") or "").strip()
                    cur["last_parent139_name"] = str(
                        body.get("parent139_name") or "").strip()
                if body.get("cloud") in ("189", "139"):
                    cur["last_cloud"] = body["cloud"]
                store_settings(cur)
                return self.ok({"last_target189": cur["last_target189"],
                                "last_parent139": cur["last_parent139"],
                                "last_parent139_name": cur["last_parent139_name"],
                                "last_cloud": cur["last_cloud"]})
            if path == "/api/inbox/delete":
                return self.ok({"deleted": inbox_delete(body.get("ids") or [])})
            if path == "/api/pool/device":
                return self.ok(pool_start_device())
            if path == "/api/pool/token":
                return self.ok(pool_poll_token(body.get("device_code")))
            if path == "/api/pool/strm/follow":
                return self.ok(pool_strm_follow(
                    body, self.headers.get("Host") or "127.0.0.1:8099"))
            if path == "/api/play/history/delete":
                with _STRM_FOLLOW_LOCK:
                    _h=play_history_load()
                    if body.get("clear"): _h=[]
                    else: _h=[x for x in _h if x.get("name")!=body.get("name")]
                    _play_history_save(_h)
                return self.ok(_h)
            if path == "/api/pool/strm/audit":
                return self.ok(strm_audit_once())
            if path == "/api/pool/strm/cleanup":
                return self.ok({"removed": strm_temp_cleanup()})
            if path == "/api/pool/playurl":
                s = load_settings()
                if not s.get("strm_token"):
                    import secrets as _secrets
                    s["strm_token"] = _secrets.token_urlsafe(24)
                    store_settings(s)
                base = (s.get("strm_base_url") or "").rstrip("/") or (
                    "http://" + (self.headers.get("Host") or "127.0.0.1:8099"))
                eid = str(body.get("entry_id") or "")
                _pname = str(body.get("name") or "play")
                try:
                    with _STRM_FOLLOW_LOCK:
                        _items = strm_follows_load()
                        for _x in _items:
                            if _x.get("title") and _pname.startswith(_x["title"]):
                                _x["last_play"] = _pname
                                _x["last_play_at"] = int(time.time())
                        _strm_follows_save(_items)
                        _h=[x for x in play_history_load() if x.get("name")!=_pname]
                        _h.insert(0,{"name":_pname,"at":int(time.time()),"entry_id":eid,"tmdb_id":str(body.get("tmdb_id") or ""),"media_type":str(body.get("media_type") or "")})
                        _play_history_save(_h[:100])
                except Exception:
                    pass
                with _STRM_CACHE_LOCK:
                    _c0 = _strm_cache_load()
                    _hit0 = _c0.get(eid) or {}
                    if eid and _hit0.get("cas_b64"):
                        try:
                            _ext0 = os.path.splitext(
                                _hit0.get("name") or "")[1] or ".mkv"
                            _ren0 = ct.rename_cas_bytes(
                                base64.b64decode(_hit0["cas_b64"]),
                                _pname + _ext0)
                            _hit0["cas_b64"] = base64.b64encode(
                                _ren0).decode("ascii")
                            _hit0["name"] = _pname + _ext0
                            _c0[eid] = _hit0
                            _strm_cache_save(_c0)
                        except Exception:  # noqa: BLE001
                            pass
                if body.get("b64"):
                    import hashlib as _hl2
                    eid = "local-" + _hl2.sha1(
                        str(body["b64"]).encode()).hexdigest()[:16]
                    with _STRM_CACHE_LOCK:
                        _c = _strm_cache_load()
                        _c[eid] = {"cas_b64": str(body["b64"]),
                                   "name": str(body.get("name") or "play"),
                                   "ts": int(time.time())}
                        _strm_cache_save(_c)
                _nm = str(body.get("name") or "play")
                url = "%s/play/%s/%s.mkv?t=%s&name=%s&p=" % (
                    base, urllib.parse.quote(eid),
                    urllib.parse.quote(_nm),
                    urllib.parse.quote(s["strm_token"]),
                    urllib.parse.quote(_nm))
                return self.ok({"url": url})
            if path == "/api/pool/strm/tempstat":
                return self.ok(strm_temp_stat())
            if path == "/api/pool/strm/clear":
                return self.ok({"removed": strm_temp_clear_all()})
            if path == "/api/pool/strm/check":
                return self.ok({"updates": strm_follow_check_once(
                    self.headers.get("Host") or "")})
            if path == "/api/pool/strm":
                return self.ok(pool_strm_generate(
                    body, self.headers.get("Host") or "127.0.0.1:8099"))
            if path == "/api/scan/strm/parse":
                return self.ok(scan_strm_parse(body.get("items") or []))
            if path == "/api/scan/strm":
                items = body.get("items") or []
                if body.get("path"):
                    items = _scan_cas_items(body["path"])
                return self.ok(scan_strm_generate(
                    items,
                    self.headers.get("Host") or "127.0.0.1:8099"))
            if path == "/api/pool/issue":
                return self.ok(pool_issue(body.get("entry_ids") or [],
                                          body.get("names") or {}))
            if path == "/api/pool/upload":
                return self.ok(pool_upload(body.get("items") or [],
                                           body.get("is_remux")))
            if path == "/api/pool/disconnect":
                return self.ok(pool_disconnect())
            if path == "/api/inbox/save":
                try:
                    return self.api_inbox_save(body)
                except Exception as e:  # noqa: BLE001
                    return self.fail(str(e))
            if path == "/api/savecas":
                try:
                    return self.api_save_cas(body)
                except Exception as e:  # noqa: BLE001
                    return self.fail(str(e))
            if path == "/api/scan":
                return self.api_scan(body)
            if path == "/api/settings":
                try:
                    return self.ok(update_settings(body))
                except ValueError as e:
                    return self.fail(str(e))
            if path == "/api/unzipcas":
                try:
                    items = unzip_cas(base64.b64decode(body.get("zip_b64", "")))
                except zipfile.BadZipFile:
                    return self.fail("这不是有效的 zip 压缩包")
                if not items:
                    return self.fail("压缩包里没找到 .cas 文件")
                return self.ok(items)
            if path == "/api/exists":
                # 天翼目录列表有延迟/缓存:轮询最多约 30 秒,第二次起强制刷新,名字大小写不敏感
                epath = (body.get("path") or "/").rstrip("/") or "/"
                ename = (body.get("name") or "").strip().lower()
                found = False
                for attempt in range(8):
                    entries = ol_list(epath, refresh=attempt > 0)
                    if any((e.get("name") or "").strip().lower() == ename for e in entries):
                        found = True
                        break
                    if attempt < 7:
                        time.sleep(4)
                return self.ok({"found": found})
            if path == "/api/sidecar":
                return self.api_sidecar(body)
            if path == "/api/mkdir":
                p = str(body.get("path") or "").strip()
                if not p.startswith("/") or p == "/":
                    return self.fail("目录路径不对")
                ol_post("/fs/mkdir", {"path": p})
                return self.ok({"path": p})
            if path == "/api/m139/mkdir":
                nm = str(body.get("name") or "").strip()
                if not nm or "/" in nm:
                    return self.fail("目录名不对")
                data = ct.mkdir_139(m139_basic(),
                                    str(body.get("parent") or "/").strip() or "/",
                                    nm)
                return self.ok({"fileId": data.get("fileId") or ""})
            if path == "/api/m139/scan":
                return self.api_m139_scan(body)
            if path == "/api/m139/relogin":
                try:
                    m139_ensure_auth(force=True)
                    return self.ok({"msg": "移动授权已刷新/重新登录,新授权已保存"})
                except ct.SmsVerificationNeeded as e:
                    return self.fail(str(e))
                except Exception as e:  # noqa: BLE001
                    cfg = _m139_cfg()
                    exp = ct.auth_expiry_ms(cfg["auth"]) if cfg["auth"] else None
                    if exp and exp > int(time.time() * 1000):
                        return self.ok({"msg": "本次刷新未成功(%s);现有授权"
                                               "有效到 %s,暂不受影响。请填写上方"
                                               "密码登录回退三项并保存后,再执行"
                                               "刷新以自动续期"
                                               % (str(e)[:140],
                                                  _auth_expiry_text(cfg["auth"]))})
                    return self.fail(str(e))
            if path == "/api/m139/list":
                try:
                    items = ct.list_139_files(m139_basic(), body.get("parent") or "/")
                    return self.ok({"items": items})
                except Exception as e:  # noqa: BLE001
                    return self.fail(str(e))
            if path == "/api/m139/gen":
                fid = body.get("file_id") or ""
                gname = body.get("name") or ""
                gsize = int(body.get("size") or 0)
                if not fid or gsize <= 0:
                    return self.fail("缺少 file_id / size")
                if gname.lower().endswith(".cas"):
                    return self.fail("CAS 文件本身不能生成 CAS")
                parent = str(body.get("parent") or "/")
                jid = job_new("gen139", "生成 cas(移动直连): " + gname,
                              str(body.get("path") or ""),
                              {"type": "139", "file_id": fid,
                               "parent": parent, "name": gname})
                threading.Thread(target=run_gen_job139,
                                 args=(jid, fid, gname, gsize, parent,
                                       bool(body.get("upload_back", True)),
                                       bool(body.get("overwrite")),
                                       bool(body.get("upload_pool"))),
                                 daemon=True).start()
                return self.ok({"job_id": jid})
            if path == "/api/jobs/delete-source":
                results = []
                seen = set()
                for jid in body.get("ids") or []:
                    if jid in seen:
                        continue
                    seen.add(jid)
                    try:
                        msg = delete_job_source(jid)
                        results.append({"id": jid, "ok": True, "msg": msg})
                    except Exception as e:  # noqa: BLE001
                        results.append({"id": jid, "ok": False,
                                        "msg": str(e)[:300]})
                deleted = sum(1 for r in results if r["ok"])
                return self.ok({"deleted": deleted, "results": results})
            if path == "/api/jobs/delete-cas":
                results = []
                seen = set()
                for jid in body.get("ids") or []:
                    if jid in seen:
                        continue
                    seen.add(jid)
                    try:
                        msg = delete_job_cas(jid)
                        results.append({"id": jid, "ok": True, "msg": msg})
                    except Exception as e:  # noqa: BLE001
                        results.append({"id": jid, "ok": False,
                                        "msg": str(e)[:300]})
                deleted = sum(1 for r in results if r["ok"])
                return self.ok({"deleted": deleted, "results": results})
            if path == "/api/cleanup-uuid-cas":
                import re as _re
                root = (body.get("path") or "").rstrip("/")
                names = [e["name"] for e in ol_list(root, refresh=True)
                         if _re.fullmatch(r"[0-9a-f-]{30,40}\.cas", e["name"])]
                for i in range(0, len(names), 100):
                    ol_post("/fs/remove",
                            {"dir": root, "names": names[i:i + 100]})
                return self.ok({"removed": len(names)})
            if path == "/api/jobs/cancel":
                _JOB_CANCEL.add(body.get("id") or "")
                return self.ok({"cancelled": body.get("id")})
            if path == "/api/jobs/clear":
                removed = 0
                with JOBS_LOCK:
                    if body.get("all"):
                        removed = len(JOBS)
                        JOBS.clear()
                    else:
                        for jid in body.get("ids") or []:
                            if JOBS.pop(jid, None) is not None:
                                removed += 1
                _save_jobs(force=True)
                return self.ok({"removed": removed})
            if path == "/api/gen":
                return self.api_gen(body)
            if path == "/api/gen/batch":
                items = [i for i in (body.get("items") or [])
                         if str(i.get("path") or "").startswith("/")]
                if not items:
                    return self.fail("没有可生成的文件")
                title = ("生成 cas: " + items[0]["path"]) if len(items) == 1 else \
                    "批量生成 %s 个文件" % len(items)
                jid = job_new("genbatch", title, "", {})
                threading.Thread(
                    target=run_gen_batch_job,
                    args=(jid, items, bool(body.get("upload_back")),
                          bool(body.get("upload_pool"))),
                    daemon=True).start()
                return self.ok({"job_id": jid, "count": len(items)})
            if path == "/api/restore139":
                cas_bytes = base64.b64decode(body.get("cas_b64", ""))
                parent = str(body.get("parent") or "").strip() or "/"
                ok, msg = restore_139(cas_bytes, parent)
                if ok and parent == "/":
                    msg += "(移动云盘根目录)"
                if ok and body.get("sidecar"):
                    try:
                        obj = ct.decode_cas_bytes(cas_bytes)
                        ct.upload_139_bytes(m139_basic(), parent,
                                            (obj.get("name") or "file") + ".cas",
                                            cas_bytes)
                        msg += "(CAS文件已保存至同目录)"
                    except Exception as e:  # noqa: BLE001
                        msg += "(CAS文件保存至同目录失败: %s)" % str(e)[:120]
                return self.ok(msg=msg) if ok else self.fail(msg)
            if path == "/api/restore189":
                cas_bytes = base64.b64decode(body.get("cas_b64", ""))
                ok, msg = restore_189(cas_bytes, body.get("cas_name") or "file.cas",
                                      body.get("target") or "")
                return self.ok(msg=msg) if ok else self.fail(msg)
            if path == "/api/restoreol":
                cas_bytes = base64.b64decode(body.get("cas_b64", ""))
                ok, msg = restore_openlist(cas_bytes, body.get("cas_name") or "file.cas",
                                            body.get("target") or "")
                return self.ok(msg=msg) if ok else self.fail(msg)
            return self.fail("无此路径", status=404)
        except Exception as e:  # noqa: BLE001
            return self.fail(e)

    # -- API 实现 -------------------------------------------------------------
    def api_status(self):
        base, token = ol_cfg()
        status = {"version": VERSION,
                  "tianyi_access": load_settings().get("tianyi_access") or "openlist",
                  "openlist_configured": bool(base and token),
                  "openlist_ok": False, "openlist_msg": "",
                  "m139_configured": bool(_m139_cfg()["auth"]
                                          or _m139_cfg()["cookies"]
                                          or _m139_cfg()["user"])}
        if base and token:
            try:
                ol_list("/")
                status["openlist_ok"] = True
                status["openlist_msg"] = "已连通"
            except Exception as e:  # noqa: BLE001
                status["openlist_msg"] = str(e)[:200]
        status["m139_ok"] = False
        status["m139_msg"] = ""
        if status["m139_configured"]:
            try:
                ct.list_139_files(m139_basic(), "/")
                status["m139_ok"] = True
                status["m139_msg"] = "移动直连已连通"
            except Exception as e:  # noqa: BLE001
                status["m139_msg"] = str(e)[:200]
        return self.ok(status)

    def api_list(self, qs):
        path = (qs.get("path") or ["/"])[0]
        refresh = (qs.get("refresh") or [""])[0] == "1"
        entries = ol_list(path, refresh=refresh)
        return self.ok({"path": path, "entries": entries})

    def api_gen(self, body):
        path = body.get("path") or ""
        size = int(body.get("size") or 0)
        if not path or size <= 0:
            return self.fail("缺少 path / size")
        if path.lower().endswith(".cas"):
            return self.fail("CAS 文件本身不能生成 CAS")
        parent, name = _split_ol_path(path)
        jid = job_new("gen", "生成 cas: " + path, path,
                      {"type": "ol", "path": path, "dir": parent, "name": name})
        t = threading.Thread(target=run_gen_job,
                             args=(jid, path, size, bool(body.get("upload_back")), bool(body.get("upload_pool"))),
                             daemon=True)
        t.start()
        return self.ok({"job_id": jid})

    def api_scan(self, body):
        """扫描指定 OpenList 目录下的 .cas 文件:逐个下载解析,返回可直接还原的清单。"""
        root = (body.get("path") or "").rstrip("/") or "/"
        recursive = bool(body.get("recursive", True))
        found = []

        def walk(dirpath, depth):
            if len(found) >= 5000:
                return
            try:
                entries = ol_list(dirpath, refresh=True)
            except Exception:  # noqa: BLE001
                return
            for e in entries:
                if len(found) >= 5000:
                    break
                p = (dirpath.rstrip("/") + "/" + e["name"]) if dirpath != "/" else "/" + e["name"]
                if e.get("is_dir"):
                    if recursive and depth < 6:
                        walk(p, depth + 1)
                elif e["name"].lower().endswith(".cas") and 0 < (e.get("size") or 0) <= 1024 * 1024:
                    try:
                        with ol_download_iter(p) as resp:
                            data = resp.read()
                        summary = cas_summary(data)
                        state, original_size = _scan_original_state(summary, entries)
                        found.append({"path": p, "cas_name": e["name"],
                                      "cas_b64": base64.b64encode(data).decode(),
                                      "source_type": "ol",
                                      "source_dir": dirpath,
                                      "source_parent_id": "",
                                      "original_state": state,
                                      "original_size": original_size,
                                      **summary})
                    except Exception:  # noqa: BLE001
                        continue

        walk(root, 0)
        return self.ok(found)

    def api_m139_scan(self, body):
        """扫描 139 文件夹(直连)下的 .cas:递归列目录,逐个下载解析,
        返回与 /api/scan 同形的清单。"""
        root_id = str(body.get("parent") or "/").strip() or "/"
        recursive = bool(body.get("recursive", True))
        basic = m139_basic()
        found = []

        def walk(fid, disp, depth):
            if len(found) >= 5000:
                return
            try:
                entries = ct.list_139_files(basic, fid)
            except Exception:  # noqa: BLE001
                return
            for e in entries:
                if len(found) >= 5000:
                    break
                if e.get("is_dir"):
                    if recursive and depth < 6:
                        walk(e["id"], disp + "/" + e["name"], depth + 1)
                elif (e["name"].lower().endswith(".cas")
                        and 0 < (e.get("size") or 0) <= 1024 * 1024):
                    try:
                        url = ct.download_url_139(basic, e["id"])
                        req = urllib.request.Request(
                            url, headers={"User-Agent": "cas-tool"})
                        with urllib.request.urlopen(req, timeout=60) as resp:
                            data = resp.read()
                        summary = cas_summary(data)
                        state, original_size = _scan_original_state(summary, entries)
                        found.append({"path": disp + "/" + e["name"],
                                      "cas_name": e["name"],
                                      "cas_b64": base64.b64encode(data).decode(),
                                      "source_type": "139",
                                      "source_dir": disp,
                                      "source_parent_id": fid,
                                      "original_state": state,
                                      "original_size": original_size,
                                      **summary})
                    except Exception:  # noqa: BLE001
                        continue

        walk(root_id, "移动云盘", 0)
        return self.ok(found)

    def api_sidecar(self, body):
        """把 .cas 作为侧车文件存到目标目录里视频旁边:<dir>/<视频名>.cas。"""
        cas_bytes = base64.b64decode(body.get("cas_b64", ""))
        summary = cas_summary(cas_bytes)
        video = body.get("video_name") or summary.get("name") or ""
        if not video:
            return self.fail("CAS文件中未包含源文件名,无法确定保存名称")
        dest = (body.get("dir") or "/").rstrip("/") + "/" + video + ".cas"
        ol_put(dest, cas_bytes)
        return self.ok({"path": dest})

    def _save_cas_to_cloud(self, raw, fname, cloud, body):
        """把一份 .cas 字节存入所选云盘目录。类型校验与还原一致:
        天翼版只能存天翼、移动版只能存移动、双填版均可;
        保存后回查目标目录确认文件已在。成功返回展示路径,失败抛 ValueError。"""
        kind = cas_summary(raw).get("kind") or ""
        if cloud == "189":
            if kind.startswith("mobile"):
                raise ValueError("移动版 CAS 不能保存到天翼云盘")
            d = (body.get("dir") or "/").rstrip("/") or "/"
            dest = d.rstrip("/") + "/" + fname
            ol_put(dest, raw)
            entries = ol_list(d, refresh=True)
            if not any((e.get("name") or "") == fname for e in entries):
                raise ValueError("保存后回查未在目标目录中找到该文件")
            return "天翼云盘:" + dest
        if cloud == "139":
            if kind.startswith("tianyi"):
                raise ValueError("天翼版 CAS 不能保存到移动云盘")
            parent = (body.get("parent") or "/").strip() or "/"
            ct.upload_139_bytes(m139_basic(), parent, fname, raw)
            entries = ct.list_139_files(m139_basic(), parent)
            base = fname[:-4] if fname.lower().endswith(".cas") else fname
            if not any((e.get("name") or "") == fname
                       or (e.get("name") or "").startswith(base + "(")
                       for e in entries):
                raise ValueError("保存后回查未在目标目录中找到该文件")
            return "移动云盘:" + fname
        raise ValueError("未指定保存到哪个云盘")

    def api_inbox_save(self, body):
        """收件箱「另存到网盘」:把收件箱中的 .cas 存入所选云盘目录。"""
        item = next((x for x in load_inbox()
                     if x.get("id") == (body.get("id") or "")), None)
        if not item:
            return self.fail("收件箱中已无此文件")
        raw = base64.b64decode(item["b64"])
        try:
            path = self._save_cas_to_cloud(raw, item["name"],
                                           body.get("cloud") or "", body)
        except ValueError as e:
            return self.fail(str(e))
        return self.ok({"path": path})

    def api_save_cas(self, body):
        """把请求中携带的一份 .cas 存入所选云盘目录(生成区批量另存用)。"""
        try:
            raw = base64.b64decode(body.get("cas_b64") or "")
            summary = cas_summary(raw)
        except Exception:  # noqa: BLE001
            return self.fail("CAS 数据无效")
        fname = (body.get("file_name") or "").strip() \
            or ((summary.get("name") or "file") + ".cas")
        if "/" in fname or "\\" in fname:
            return self.fail("文件名不合法")
        try:
            path = self._save_cas_to_cloud(raw, fname,
                                           body.get("cloud") or "", body)
        except ValueError as e:
            return self.fail(str(e))
        return self.ok({"path": path})



# ---------------------------------------------------------------------------
# 页面(单文件,移动优先)
# ---------------------------------------------------------------------------

LOGIN_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<link rel="icon" href="data:image/svg+xml,%3Csvg%20xmlns%3D%27http%3A//www.w3.org/2000/svg%27%20viewBox%3D%270%200%2064%2064%27%3E%3Crect%20width%3D%2764%27%20height%3D%2764%27%20rx%3D%2714%27%20fill%3D%27%23177245%27/%3E%3Ctext%20x%3D%2732%27%20y%3D%2742%27%20font-family%3D%27Georgia%2Cserif%27%20font-size%3D%2726%27%20font-weight%3D%27bold%27%20fill%3D%27%23fdfcf8%27%20text-anchor%3D%27middle%27%3ECAS%3C/text%3E%3C/svg%3E">
<title>CAS 工具 · 登录</title><style>
body{font-family:-apple-system,system-ui,sans-serif;margin:0;background:#f7f5ef;color:#1c1c1a}
.wrap{max-width:420px;margin:15vh auto;padding:20px}
input,button{width:100%;box-sizing:border-box;font-size:17px;padding:13px;border-radius:10px;border:1px solid #c7c7cc;margin-top:10px}
button{background:#1c1c1a;color:#fdfcf8;border:none;font-weight:600}
</style></head><body><div class="wrap"><h2>🔐 CAS 双云工具</h2>
<input id="pw" type="password" placeholder="访问口令" autocomplete="current-password">
<button onclick="login()">进入</button><p id="m" style="color:#c00"></p></div>
<script>
async function login(){
  const r = await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},
    body: JSON.stringify({password: document.getElementById('pw').value})});
  const d = await r.json();
  if(d.ok){ location.reload(); } else { document.getElementById('m').textContent = d.msg; }
}
document.getElementById('pw').addEventListener('keydown',e=>{if(e.key==='Enter')login()});
</script></body></html>"""

INDEX_HTML = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<link rel="icon" href="data:image/svg+xml,%3Csvg%20xmlns%3D%27http%3A//www.w3.org/2000/svg%27%20viewBox%3D%270%200%2064%2064%27%3E%3Crect%20width%3D%2764%27%20height%3D%2764%27%20rx%3D%2714%27%20fill%3D%27%23177245%27/%3E%3Ctext%20x%3D%2732%27%20y%3D%2742%27%20font-family%3D%27Georgia%2Cserif%27%20font-size%3D%2726%27%20font-weight%3D%27bold%27%20fill%3D%27%23fdfcf8%27%20text-anchor%3D%27middle%27%3ECAS%3C/text%3E%3C/svg%3E">
<title>CAS 双云工具</title><style>
:root{color-scheme:light dark}
*{box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,system-ui,sans-serif;margin:0;background:#f7f5ef;color:#1c1c1a;-webkit-tap-highlight-color:transparent}
.wrap{max-width:720px;margin:0 auto;padding:18px 16px 56px}
h1{font-family:Georgia,'Songti SC','STSong',serif;font-size:24px;margin:4px 2px 0;font-weight:700;letter-spacing:.5px;border-bottom:3px double #1c1c1a;padding-bottom:10px}
h2{font-size:15px;margin:0 0 10px;font-weight:700;letter-spacing:.4px}
.card{background:#fff;border:1px solid #e5e1d5;border-radius:8px;padding:18px;margin:14px 0;box-shadow:0 1px 3px rgba(60,50,20,.05)}
button{font-size:15px;padding:11px 16px;border-radius:8px;border:1px solid transparent;background:#1c1c1a;color:#fdfcf8;font-weight:600;min-height:46px;cursor:pointer}
button:active{opacity:.75}
button.grey{background:#f1eee5;color:#1c1c1a;border-color:#ddd8c8}
button.green{background:#177245;color:#fff}
button.red{background:#c62f3b;color:#fff}
button.small{padding:7px 12px;min-height:36px;font-size:13px;border-radius:7px}
input,textarea,select{width:100%;box-sizing:border-box;font-size:16px;padding:11px 12px;border-radius:8px;border:1px solid #d8d3c1;margin:6px 0;background:#fff;outline:none}
input:focus,textarea:focus,select:focus{border-color:#177245;box-shadow:0 0 0 3px rgba(23,114,69,.13)}
textarea{min-height:64px}
.row{display:flex;align-items:center;gap:9px;padding:9px 2px;border-bottom:1px solid #f0ede2}
.row .grow{flex:1;min-width:0;word-break:break-all}
.dirrow{cursor:pointer;border-radius:6px}
.dirrow:active{background:#f2f6f0}
.bar{height:8px;background:#e9e6da;border-radius:4px;overflow:hidden;margin-top:6px}
.bar>i{display:block;height:100%;background:#177245}
.mut{color:#8a8577;font-size:13px}
.msg{white-space:pre-wrap;word-break:break-all;font-size:14px;margin-top:8px;line-height:1.55}
.err{color:#c62f3b}.good{color:#177245}
.kv{font-size:13px;color:#6d675a;word-break:break-all}
.tabbar{position:sticky;top:10px;z-index:6;display:flex;gap:4px;background:#eae7db;padding:4px;border-radius:9px;margin:14px 0 2px}
.tabbtn{flex:1;background:transparent;color:#6d675a;border:none;border-radius:7px;min-height:42px;box-shadow:none}
.tabbtn.on{background:#fff;color:#1c1c1a;box-shadow:0 1px 4px rgba(60,50,20,.16)}
.crumbs{padding:8px 2px 2px;font-size:14px;line-height:2.1}
.crumb{color:#177245;background:#edf3ec;padding:4px 10px;border-radius:6px;cursor:pointer;white-space:nowrap}
#restorebox>button{display:block;width:100%;margin-top:9px}
#scanbtns>button{display:block;width:100%;margin-top:9px}
.dropzone{border:1.5px dashed #c9c2ab;border-radius:8px;padding:20px 14px;text-align:center;color:#6d675a;background:#fbfaf5;cursor:pointer;margin:6px 0}
.dropzone.drag{border-color:#177245;background:#eef5ee;color:#177245}
.overlay{position:fixed;inset:0;background:rgba(22,20,14,.46);z-index:50;align-items:flex-start;justify-content:center;padding:5vh 12px 12px}
.sheet{background:#fff;border-radius:12px;padding:18px;width:100%;max-width:560px;max-height:88vh;overflow:auto;box-shadow:0 16px 48px rgba(0,0,0,.28)}
@media (prefers-color-scheme:dark){body{background:#141412;color:#ece9df}.card{background:#1f1f1d!important;border-color:#35342c!important;box-shadow:none!important}h1{border-bottom-color:#ece9df}input,textarea,select{background:#28281f!important;color:#ece9df;border-color:#403f35!important}.tabbar{background:#28281f!important}.tabbtn{color:#a49d8a!important}.tabbtn.on{background:#3b3a30!important;color:#fff!important;box-shadow:none!important}button{background:#ece9df;color:#141412}button.grey{background:#33322a!important;color:#ece9df!important;border-color:#48473c!important}button.green{background:#1e8a52!important;color:#fff!important}.crumb{background:#22301f!important;color:#a5d3b2!important}.row{border-color:#2d2d28!important}.dirrow:active{background:#22301f!important}.sheet{background:#1f1f1d}.dropzone{background:#22221c;border-color:#4a493e;color:#a49d8a}}
button:disabled{opacity:.35}
#poolentrylist{max-height:46vh;overflow:auto;border:1px solid #e5e1d5;border-radius:8px;padding:8px}
#pooldetail .row:last-of-type{position:sticky;bottom:0;background:inherit;padding:10px 0;flex-wrap:wrap}
#tab-settings label.mut{display:block;margin:12px 0 2px;font-size:13px;font-weight:600;color:inherit}
#tab-settings h2{border-bottom:1px solid #e5e1d5;padding-bottom:8px}
#pooldetail:not(:empty){position:fixed;inset:0;z-index:60;background:rgba(22,20,14,.5);overflow:auto;padding:4vh 12px}
#pooldetail:not(:empty)>*{background:#fff;border-radius:12px;padding:18px;max-width:720px;margin:0 auto}
@media (prefers-color-scheme:dark){#pooldetail:not(:empty)>*{background:#1f1f1d}}
button{border-radius:9px;letter-spacing:.3px;transition:opacity .15s,transform .05s}
button:active{transform:scale(.98)}
button.green{background:#177245}
button.grey{font-weight:500}
.tabbtn{font-size:14px;font-weight:600}
.tabbtn.on{color:#177245}
.card button{margin:4px 4px 4px 0}
.row button{margin:0}.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.row button{white-space:nowrap;flex:0 0 auto}#followgrid .mut{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wrap{padding-bottom:calc(56px + env(safe-area-inset-bottom))}
.tabbar{overflow-x:auto;scrollbar-width:none}.tabbar::-webkit-scrollbar{display:none}
.tabbtn{white-space:nowrap;padding:11px 10px}
#poolentrylist{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}#poolentrylist details{border:1px solid #ddd;border-radius:8px;padding:6px}#followgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(104px,1fr));gap:10px;align-items:start;align-content:start}
#poolgrid{display:flex!important;flex-wrap:wrap;gap:10px}
#poolgrid>div,#followgrid>div{transition:transform .25s ease}
#poolgrid>div:hover,#followgrid>div:hover{transform:scale(1.05)}
#poolgrid img,#followgrid img{transition:box-shadow .25s ease}
#poolgrid>div:hover img,#followgrid>div:hover img{box-shadow:0 10px 28px rgba(0,0,0,.35)}
#poolgrid>div{width:104px!important}
#poolgrid img{width:104px!important;height:156px!important}
@media (min-width:768px){.wrap{max-width:980px;padding:24px 24px 64px}
#poolgrid{gap:14px!important}#poolgrid>div{width:132px!important}#poolgrid>div>div:first-child{width:132px!important;height:198px!important}#poolgrid img{width:132px!important;height:198px!important}
button{min-height:42px}.sheet{max-width:640px}}
@media (min-width:1200px){.wrap{max-width:1180px}
#poolgrid>div{width:148px!important}#poolgrid>div>div:first-child{width:148px!important;height:222px!important}#poolgrid img{width:148px!important;height:222px!important}}
@media (max-width:480px){.wrap{padding:12px 10px 48px}button{padding:11px 12px}
#poolgrid{gap:8px!important}#poolgrid>div{width:calc(33.33% - 6px)!important}#poolgrid img{width:100%!important;height:auto!important;aspect-ratio:2/3}.card{padding:14px}}
</style></head><body><div class="wrap">
<h1>🗂 CAS 双云工具 <span class="mut" id="ver"></span></h1>
<div class="card"><div id="status" class="msg">检查连接中…</div></div>

<div class="tabbar">
<button id="tabbtn-pool" class="tabbtn" onclick="switchTab('pool')" style="display:none">共享池</button>
<button id="tabbtn-follows" class="tabbtn" onclick="switchTab('follows')" style="display:none">追剧</button>
<button id="tabbtn-restore" class="tabbtn on" onclick="switchTab('restore')">CAS 还原</button>
<button id="tabbtn-gen" class="tabbtn" onclick="switchTab('gen')">CAS 生成</button>
<button id="tabbtn-scan" class="tabbtn" onclick="switchTab('scan')">CAS 扫描</button>
<button id="tabbtn-inbox" class="tabbtn" onclick="switchTab('inbox')">收件箱</button>
<button id="tabbtn-settings" class="tabbtn" onclick="switchTab('settings')">设置</button>
</div>

<div id="confirmbox" class="overlay" style="display:none"><div class="sheet"><div id="confirmtext" style="margin-bottom:14px"></div><div class="row"><button class="grey grow" onclick="confirmDone(false)">取消</button><button class="grow" onclick="confirmDone(true)">确认</button></div></div></div>
<div id="picker" class="overlay" style="display:none" onclick="if(event.target===this)togglePicker()"><div class="sheet">
<div class="row"><b class="grow">📁 选择目录</b>
<button class="small green" onclick="pickerUse()">✔ 用当前目录</button>
<button class="small grey" onclick="togglePicker()">关闭</button></div>
<div class="row" id="pickercloudtabs"><button class="tabbtn on" id="ptab189" onclick="showPickerCloud('189')">☁️ 天翼云盘</button>
<button class="tabbtn" id="ptab139" onclick="showPickerCloud('139')">📱 移动云盘</button></div>
<div id="pane189">
<div id="warn189" class="msg err" style="display:none"></div>
<div id="crumbs" class="crumbs"></div>
<div class="row"><input id="pickerfilter" class="grow" placeholder="筛选本层文件夹…" oninput="renderPicker()">
<button class="small grey" id="ph189" onclick="pickerHome('189')">天翼挂载目录</button></div>
<div id="pickerlist"></div>
<div class="row"><button class="small grey" onclick="pickerUp()">⬆ 上级</button><button class="small grey" onclick="mkdirHere('189')">＋ 新建目录</button></div>
</div>
<div id="pane139" style="display:none">
<div id="warn139" class="msg err" style="display:none"></div>
<div id="p139crumbs" class="crumbs"></div>
<div class="row"><input id="p139filter" class="grow" placeholder="筛选本层文件夹…" oninput="render139Picker()"></div>
<div id="p139list"></div>
<div class="row"><button class="small grey" onclick="p139Up()">⬆ 上级</button><button class="small grey" onclick="mkdirHere('139')">＋ 新建目录</button><button class="small grey" onclick="p139SaveDir()">＋ 把当前目录存到设置</button></div>
</div>
</div></div>

<div id="tab-restore">
<div class="card" id="nb-restore" style="display:none"><h2>未启用云盘</h2><div class="mut">天翼云盘与移动云盘均未启用,本页功能不可用。请先到「设置」页面启用至少一家云盘。</div></div>
<div class="card"><h2>还原 CAS</h2>
<input type="file" id="casfile" multiple hidden onchange="inspectCas()">
<div id="dropzone" class="dropzone" onclick="$('casfile').click()">📥 把 .cas / .zip 拖到这里,或点击选择文件(可多选)</div>
<textarea id="castext" placeholder="或把 .cas 的内容(Base64 文本)粘贴到这里"></textarea>
<div class="row"><span><button onclick="inspectCas()">解析</button></span><button class="grey" onclick="clearRestore()">清空</button></div>
<div id="inspect" class="msg"></div>
<div id="restorebox" style="display:none">
<div class="row"><input id="target189" class="grow" placeholder="目标目录(不填:天翼用设置里的挂载目录,移动用默认目录)" oninput="$('parent139').value='';picked139Path='';touched189=true">
<button class="small grey" onclick="togglePicker('target189')">📁 选目录</button></div>
<input id="parent139" type="hidden" value="">
<label class="mut"><input type="checkbox" id="sidecar" style="width:auto" checked> 还原成功后,CAS文件保存至同目录</label>
<button class="green" id="btnTy" onclick="doRestore('tianyi')">还原到天翼云盘</button>
<button class="green" id="btnMb" onclick="doRestore('mobile')">还原到移动云盘</button>
<button onclick="batchGenStrm()">生成 STRM</button>
<button class="poolupbtn" onclick="batchUploadPool()" style="display:none">上传共享池</button>
</div><div id="restoremsg" class="msg"></div>
</div>
</div>

<div id="tab-gen" style="display:none">
<div class="card" id="nb-gen" style="display:none"><h2>未启用云盘</h2><div class="mut">天翼云盘与移动云盘均未启用,本页功能不可用。请先到「设置」页面启用至少一家云盘。</div></div>
<div class="row"><button class="small grey" id="srcOl" onclick="setBrowseSrc('ol')">☁️ 天翼云盘</button>
<button class="small grey" id="src139" onclick="setBrowseSrc('139')">📱 移动云盘(直连)</button></div>
<div class="card" id="olbrowse"><h2>浏览网盘 · 生成 CAS</h2>
<div class="row"><span class="grow crumbs" id="curpath" style="padding-top:0">/</span>
<button class="small grey" onclick="loadList()">刷新</button></div>
<div class="row"><input id="genfilter" class="grow" placeholder="筛选本层文件或文件夹…" oninput="renderGenEntries()"></div>
<div class="row"><button class="small grey" onclick="genCheckAll(true)">全选</button><button class="small grey" onclick="genCheckAll(false)">全不选</button><button class="small green" id="genbatchbtn" onclick="batchGenOl()">批量生成 CAS</button><button class="small poolupbtn" onclick="batchGenOl(true)" style="display:none">生成并上传</button></div>
<label class="mut"><input type="checkbox" id="upback" style="width:auto" checked> 生成后,CAS文件保存至同目录</label>
<div id="entries"></div>
<div class="row"><button class="small grey" onclick="goUp()">⬆ 上级</button><button class="small grey" onclick="genMkdir('189')">＋ 新建目录</button></div></div>
<div class="card" id="m139browse" style="display:none"><h2>浏览网盘 · 生成 CAS</h2>
<div class="row"><span class="grow crumbs" id="m139crumbs" style="padding-top:0">移动云盘</span>
<button class="small grey" onclick="loadM139()">刷新</button></div>
<div class="row"><input id="genfilter139" class="grow" placeholder="筛选本层文件或文件夹…" oninput="renderM139Entries()"></div>
<div class="row"><button class="small grey" onclick="genCheckAll139(true)">全选</button><button class="small grey" onclick="genCheckAll139(false)">全不选</button><button class="small green" id="genbatchbtn139" onclick="batchGen139()">批量生成 CAS</button><button class="small poolupbtn" onclick="batchGen139(true)" style="display:none">生成并上传</button></div>
<label class="mut"><input type="checkbox" id="upback139" style="width:auto" checked> 生成后,CAS文件保存至同目录</label>
<div id="m139entries"></div>
<div class="row"><button class="small grey" onclick="m139UpBtn()">⬆ 上级</button><button class="small grey" onclick="genMkdir('139')">＋ 新建目录</button></div></div>

<div class="card"><h2>任务</h2><div class="row"><input id="jobfilter" class="grow" placeholder="输入关键字筛选,多个关键字用空格分隔,如:仙逆 S01E16" oninput="applyJobFilter()"><button class="small grey" onclick="$('jobfilter').value='';applyJobFilter()">清除</button><span class="mut" id="jobcount"></span></div><div id="jobs" class="mut">暂无</div><div id="jobsmsg" class="msg"></div></div>
</div>

<div id="tab-scan" style="display:none">
<div class="card" id="nb-scan" style="display:none"><h2>未启用云盘</h2><div class="mut">天翼云盘与移动云盘均未启用,本页功能不可用。请先到「设置」页面启用至少一家云盘。</div></div>
<div class="card"><h2>🔍 扫描网盘CAS</h2>
<div class="row"><input id="scanpath" class="grow" placeholder="要扫描的目录(选目录里可切换天翼/移动)" oninput="scanSrc='ol';scan139=null">
<button class="small grey" onclick="togglePicker('scanpath')">📁 选目录</button>
<button class="small" onclick="scanCas()">开始扫描</button></div>
<label class="mut"><input type="checkbox" id="scanrec" style="width:auto" checked> 包含子文件夹(递归最多 6 层,最多取 300 份)</label>
<div id="scanmsg" class="msg"></div>
<div class="row"><input id="scanfilter" class="grow" placeholder="输入关键字筛选,多个关键字用空格分隔,如:仙逆 S01E16" oninput="applyScanFilter()"><button class="small grey" onclick="$('scanfilter').value='';applyScanFilter()">清除</button><span class="mut" id="scancount"></span></div>
<div id="scanlist"></div>
<div id="scanbtns" style="display:none">
<div class="row"><button class="small grey" onclick="scanCheckAllFull()">全选</button>
<button class="small grey" onclick="scanCheckAll(true)">全选可还原</button>
<button class="small grey" onclick="scanCheckAll(false)">全不选</button>
<span class="mut">「全选可还原」仅选择可还原条目</span></div>
<div class="row"><button class="green" onclick="pushScanToRestore()">推送还原区</button>
<button onclick="restoreScanInPlace()">原目录还原</button>
<button onclick="scanGenStrm()">生成 STRM</button>
<button class="poolupbtn" onclick="scanUploadPool()" style="display:none">上传共享池</button>
<button class="grey" onclick="downloadScanZip()">打包下载</button></div>
<div id="scanrestoremsg" class="msg"></div>
</div>
</div></div>

<div id="tab-inbox" style="display:none">
<div class="card" id="nb-inbox" style="display:none"><h2>未启用云盘</h2><div class="mut">天翼云盘与移动云盘均未启用,本页功能不可用。请先到「设置」页面启用至少一家云盘。</div></div>
<div class="card"><h2>📥 收件箱</h2>
<div class="mut">通过 Telegram 机器人发来的 CAS 文件存放在这里,与还原区互不影响;勾选后推送到还原区,再选目录还原。</div>
<div id="inboxmsg" class="msg"></div>
<div class="row"><input id="inboxfilter" class="grow" placeholder="输入关键字筛选,多个关键字用空格分隔,如:仙逆 S01E16" oninput="applyInboxFilter()"><button class="small grey" onclick="$('inboxfilter').value='';applyInboxFilter()">清除</button><span class="mut" id="inboxcount"></span></div>
<div id="inboxlist"></div>
<div id="inboxbtns" style="display:none">
<div class="row" id="inboxselrow"></div>
<div class="row"><button class="green" onclick="pushInboxToRestore()">推送还原区</button>
<button class="grey" onclick="downloadInboxZip()">打包下载</button>
<button class="grey" onclick="deleteInboxSel()">删除所选</button>
<button class="grey" onclick="clearInbox()">清空收件箱</button></div>
<div class="row"><button onclick="openInboxBatchSave()">批量另存</button>
<button onclick="inboxGenStrm()">生成 STRM</button></div>
</div>
</div></div>

<div id="tab-pool" style="display:none">
<div class="card"><h2>🗂️ 共享池</h2>
<div class="mut">浏览共享池资源,取用 CAS 后自动推送到还原区,再选目录还原。</div>
<div class="row"><input id="poolq" class="grow" placeholder="搜索片名" onkeydown="if(event.key==='Enter')poolSearch()">
<button class="small green" onclick="poolSearch()">搜索</button>
<button class="small grey" onclick="poolLoadCatalog(1,false)">浏览全部</button></div>
<div class="row" id="poolfilter">
<span class="mut">排序</span>
<button class="small grey" data-order="recent" onclick="poolSetFilter('order','recent')">最近更新</button>
<button class="small grey" data-order="added" onclick="poolSetFilter('order','added')">最新入库</button>
<button class="small grey" data-order="gaps" onclick="poolSetFilter('order','gaps')">缺集最多</button>
<span class="mut">类型</span>
<button class="small grey" data-type="" onclick="poolSetFilter('type','')">全部</button>
<button class="small grey" data-type="tv" onclick="poolSetFilter('type','tv')">剧集</button>
<button class="small grey" data-type="movie" onclick="poolSetFilter('type','movie')">电影</button>
</div>
<div class="row">
<span class="mut">分类</span>
<select id="poolcat" onchange="poolSetFilter('category',this.value)"><option value="">全部</option></select>
<span class="mut">年份</span>
<select id="poolyear" onchange="poolSetFilter('year',this.value)">
<option value="">全部</option></select>
<input id="poolyearcustom" placeholder="指定年份" style="width:90px"
 onkeydown="if(event.key==='Enter')poolSetFilter('year',this.value.trim())">
</div>
<div id="poolmsg" class="msg"></div>
<div id="poolgrid" style="display:flex;flex-wrap:wrap;gap:10px;margin-top:8px"></div>
<div class="row" id="poolmore" style="display:none"><button class="grey" onclick="poolLoadMore()">加载更多</button></div>
<div id="pooldetail"></div>
</div></div>

<div id="tab-follows" style="display:none"><div class="card"><h2>追剧列表</h2>
<div class="mut">按设置里的 cron 自动检查新集并更新 STRM。</div>
<div id="strmfollows"></div>
<div class="row"><button class="small grey" onclick="strmCheckNow()">检查更新</button>
<button class="small grey" onclick="strmAuditNow()">比对补漏 CAS</button>
<button class="small grey" onclick="strmClearNow()">清空中转</button>
<span id="strmcheckmsg" class="msg"></span></div><div id="strmtempstat" class="mut"></div><h3>播放记录</h3><div id="playhistorymenu"></div><div id="playhistory"></div></div></div>

<div id="tab-settings" style="display:none">
<div class="card"><h2>☁️ 天翼云盘</h2>
<label class="mut"><input type="checkbox" id="cfgen189" style="width:auto" checked> <b>启用天翼云盘</b>(停用后,各页面隐藏天翼相关选项,顶部状态显示未启用)</label>
<div class="mut">密钥类留空 = 不修改,不回显明文。</div>
<label class="mut">接入方式</label>
<select id="cfgaccess"><option value="openlist">OpenList</option><option value="direct" disabled>直连(开发中)</option></select>
<label class="mut">OpenList 地址</label>
<input id="cfgurl" placeholder="如 http://192.168.111.2:5244">
<label class="mut">OpenList Token <span id="tokstate" class="kv"></span></label>
<input id="cfgtoken" type="password" placeholder="粘贴 OpenList 后台的令牌">
<div class="mut">填 OpenList 后台「设置 → 其他 → 令牌」里的长期令牌(F12 抓的会过期)。保存时先实测连通,不通不存。</div>
<label class="mut"><input type="checkbox" id="cfgtokclear" style="width:auto"> 清除页面里存的 Token(改回用 compose 环境变量里的)</label>
<label class="mut">SessionKey(网页版)<span id="skstate" class="kv"></span></label>
<input id="cfgsk189" type="password" placeholder="用于还原失败时查询原因,与 OpenList 还原无关">
<div class="mut">获取:电脑浏览器登录 cloud.189.cn,按 F12 打开控制台,输入 sessionStorage.getItem('sessionKey') 回车,复制结果填入。会过期,失效重新获取。</div>
<label class="mut"><input type="checkbox" id="cfgskclear" style="width:auto"> 清除已存的 SessionKey</label>
<label class="mut">挂载目录(天翼云盘在 OpenList 里的目录)</label>
<div class="row"><input id="home189" class="grow" placeholder="如 /TV/天翼云盘在线">
<button class="small grey" onclick="togglePicker('home189')">📁 选目录</button></div>
<div class="mut">首页选目录只能在这里面选;还原目标留空时用它。</div>
<label class="mut">额外目录(可多个,一行一个;还原校验用)</label>
<textarea id="paths189" placeholder="/TV/天翼云盘在线&#10;/天翼云盘"></textarea>
<button class="small grey" onclick="togglePicker('append:paths189')">📁 添加一个目录</button>
</div>
<div class="card"><h2>📱 移动云盘</h2>
<label class="mut"><input type="checkbox" id="cfgen139" style="width:auto" checked> <b>启用移动云盘</b>(停用后,各页面隐藏移动相关选项,顶部状态显示未启用)</label>
<div class="mut">接入方式:<b>直连 139 接口</b>,不经 OpenList。</div>
<label class="mut">移动云盘手机号(可不填,AUTH 为完整形式时用不到)</label>
<input id="cfgphone" placeholder="手机号">
<label class="mut">移动 AUTH <span id="authstate" class="kv"></span></label>
<input id="cfgauth" type="password" placeholder="形如 Basic xxxxx,留空 = 不修改">
<label class="mut"><input type="checkbox" id="cfgauthclear" style="width:auto"> 清除页面里存的移动 AUTH</label>
<label class="mut">—— 密码登录回退(与 OpenList 的 139 存储配置同名同格式,可直接复制过来)——</label>
<label class="mut">139 用户名 Username(139 邮箱 / 手机号)</label>
<input id="cfguser" placeholder="Username">
<label class="mut">139 密码 Password <span id="passstate" class="kv"></span></label>
<input id="cfgpass139" type="password" placeholder="留空 = 不修改">
<label class="mut">邮箱 Cookie MailCookies(mail.10086.cn 的 Cookie 整串) <span id="cookstate" class="kv"></span></label>
<textarea id="cfgcookies" rows="2" placeholder="形如 Os_SSo_Sid=...; RMKEY=...;留空 = 不修改"></textarea>
<label class="mut">移动短信验证码 SmsCode <span id="smsstate" class="kv"></span></label>
<input id="cfgsms" type="password" placeholder="平时留空;登录触发风控、收到验证码后填这里再点下方刷新">
<div class="mut">填好后 AUTH 到期自动刷新、失败自动重登;触发短信风控时把验证码填到 SmsCode 再点刷新。</div>
<div class="row"><button class="small green" onclick="relogin139()">🔄 立即刷新移动授权</button><span id="reloginmsg" class="mut"></span></div>
<label class="mut"><input type="checkbox" id="cfgpassclear" style="width:auto"> 清除 139 密码</label>
<label class="mut"><input type="checkbox" id="cfgcookclear" style="width:auto"> 清除邮箱 Cookie</label>
<label class="mut">移动云盘目录(可多个,一行一个:名称 = 目录 ID;第一行 = 默认目录)</label>
<textarea id="dirs139" rows="3" placeholder="中转 = 0123456789abcdef&#10;电影 = fedcba9876543210"></textarea>
<div class="mut">目录 ID:在还原页「选目录 → 移动云盘」里进入文件夹点「把当前目录存到设置」即可;或看 yun.139.com F12 里 file/list 请求的 parentFileId。</div>
</div>
<div class="card"><h2>📥 Telegram 收件箱</h2>
<div class="mut">在 Telegram 里把 .cas 文件(或含 .cas 的 zip)发给机器人,文件会存入「收件箱」选项卡,之后在网页里处理。此功能仅接收存入,不自动还原。</div>
<label class="mut">Bot Token <span id="tgstate" class="kv"></span></label>
<input id="cfgtg" type="password" placeholder="粘贴机器人 Token(留空 = 不修改)">
<div class="mut">机器人由 @BotFather 创建;可与通知共用,也可单独新建。仅接收下方用户 ID 发来的文件,其余一概忽略。</div>
<label class="mut"><input type="checkbox" id="cfgtgclear" style="width:auto"> 清除 Bot Token(停用收件箱接收)</label>
<label class="mut">允许的用户 ID</label>
<input id="cfgtgid" placeholder="自己的 Telegram 用户 ID(数字)">
<div class="mut">获取:在 Telegram 里给 @userinfobot 发任意消息,它会回复你的用户 ID。</div>
</div>
<div class="card" id="poolcard" style="display:none"><h2>🗂️ 共享池</h2>
<div class="mut">可选功能:接入第三方 CAS 共享源,浏览并取用 CAS。地址与客户端 ID 由使用者自行填写;未配置或未授权时不显示「共享池」选项卡。</div>
<label class="mut">共享池地址</label>
<input id="cfgpoolurl" placeholder="如 https://example.com">
<label class="mut">客户端 ID</label>
<input id="cfgpoolcid" placeholder="应用登记后获得的 client_id">
<label class="mut">设备名称(授权列表中显示)</label>
<input id="cfgpooldev" placeholder="如 NAS(留空默认 NAS)">
<label class="mut">共享池账号(上传 CAS 用)</label>
<input id="cfgpooluser" placeholder="网页登录用户名">
<label class="mut">共享池密码</label>
<input id="cfgpoolpass" type="password" placeholder="留空不改">
<div class="row"><button class="small green" onclick="poolConnect()">连接共享池</button>
<button class="small grey" id="pooldiscbtn" onclick="poolDisconnect()" style="display:none">断开连接</button>
<span id="poolstate" class="mut"></span></div>
<div id="pooldev" class="msg"></div>
<label class="mut">STRM 目录(OpenList 挂载的 NAS 本地目录)</label>
<div class="row"><input id="cfgstrmdir" class="grow" placeholder="如 /NAS/strm">
<button class="small grey" onclick="togglePicker('cfgstrmdir')">选目录</button></div>
<label class="mut">STRM 中转目录(天翼云盘,点播临时还原)</label>
<div class="row"><input id="cfgstrmtemp" class="grow" placeholder="如 /TV/天翼云盘在线/中转">
<button class="small grey" onclick="togglePicker('cfgstrmtemp')">选目录</button></div>
<label class="mut">STRM 解析地址(留空 = 生成时用当前访问地址)</label>
<input id="cfgstrmbase" placeholder="如 http://192.168.111.2:8099">
<div class="row"><span class="mut" id="strmtokenstate"></span>
</div>
<div class="mut">共享池详情页点「生成 STRM」后,Infuse 挂载 OpenList 即可刮削播放;重新生成令牌后旧 STRM 失效,需重新生成。</div>
<label class="mut">自动检查时间(cron,分 时 日 月 周;同时清理中转目录)</label>
<input id="cfgstrmcron" placeholder="0 4 * * *">
<label class="mut">中转目录保留天数(超期自动删除,0 = 不清理)</label>
<input id="cfgstrmkeep" type="number" min="0" placeholder="30">
<label class="mut">生成 CAS 并发数(同时生成几集,其余排队,防网盘风控)</label>
<input id="cfggenconc" type="number" min="1" placeholder="2">
<label class="mut">CAS 预取(剧集生成 STRM 后后台慢慢领 CAS 归档,防共享池失效)</label>
<div class="row"><span class="mut">每批</span><input id="cfgstrmpfbatch" type="number" min="1" placeholder="3" style="width:70px">
<span class="mut">集,间隔</span><input id="cfgstrmpfinterval" type="number" min="1" placeholder="5" style="width:70px">
<span class="mut">分钟</span></div>
<details><summary class="mut">诊断信息(接口结构,仅字段名)</summary>
<div class="mut">连接或浏览后若显示异常,把下面内容复制发给维护者对齐字段;不含令牌与账号信息。</div>
<textarea id="pooldiag" rows="6" readonly placeholder="暂无"></textarea>
<div class="row"><button class="small grey" onclick="poolLoadDiag()">刷新诊断</button></div></details>
</div>
<div class="card"><h2>🔒 页面与安全</h2>
<label class="mut">页面访问口令 <span id="pwstate" class="kv"></span></label>
<input id="cfgpw" type="password" placeholder="留空 = 不修改">
<label class="mut"><input type="checkbox" id="cfgpwclear" style="width:auto"> 清除访问口令(打开页面不再要口令)</label>
<label class="mut">自动化 API 令牌(请求头 X-API-Token)</label>
<input id="cfgapitoken" readonly placeholder="保存设置后生成">
<button onclick="saveSettings()">保存设置</button>
<div id="setmsg" class="msg"></div>
<div class="mut">设置存群晖数据目录,所有设备共用;口令忘了可用 compose 的 WEB_PASSWORD 救急。</div>
<div class="mut" style="text-align:right"><a href="#" onclick="revealPoolCard();return false" style="color:inherit">可选功能</a></div>
</div>
</div>
</div>
<div id="strmpreview" class="card" style="display:none;position:fixed;left:4%;right:4%;top:8%;max-height:84%;overflow:auto;z-index:50;box-shadow:0 4px 24px rgba(0,0,0,.25)">
<h2>确认 STRM 命名</h2>
<div class="mut">识别结果如下,可修改剧名/年份/季/集/分辨率,确认后生成。季集留空按电影生成。</div>
<div id="strmpreviewrows"></div>
<div class="row"><button class="green" onclick="confirmGenStrm()">确认生成</button>
<button class="grey" onclick="$('strmpreview').style.display='none'">取消</button></div>
</div>
<script>
let curPath='/', curCasB64='', curCasName='';
const $=id=>document.getElementById(id);
async function api(url, body){
  const opt = body? {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)} : {};
  const r = await fetch(url,opt); const d = await r.json();
  if(r.status===401){ location.reload(); throw new Error('未登录'); }
  return d;
}
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function cloudOn(c){ return c==='189'? SETTINGS.tianyi_enabled!==false : SETTINGS.mobile_enabled!==false; }
function kwMatch(text, kw){
  const words=String(kw||'').trim().toLowerCase().split(/\s+/).filter(Boolean);
  if(!words.length) return true;
  const t=String(text||'').toLowerCase();
  return words.every(w=>t.indexOf(w)>=0);
}
function applyListFilter(listEl, inputEl, countEl){
  if(!listEl) return;
  const kw=inputEl? inputEl.value : '';
  let vis=0, tot=0;
  Array.from(listEl.children).forEach(row=>{
    if(row.dataset.kw===undefined) return;
    tot++;
    const show=kwMatch(row.dataset.kw, kw);
    row.style.display=show? '' : 'none';
    if(show) vis++;
  });
  if(countEl) countEl.textContent = String(kw||'').trim()? ('显示 '+vis+' / 共 '+tot+' 份') : '';
}
function rowVisible(c){ const r=c.closest('[data-kw]'); return !r || r.style.display!=='none'; }
function applyCloudVisibility(){
  const ty=cloudOn('189'), mb=cloudOn('139');
  if($('btnTy')) $('btnTy').style.display=ty?'':'none';
  if($('btnMb')) $('btnMb').style.display=mb?'':'none';
  if($('srcOl')) $('srcOl').style.display=ty?'':'none';
  if($('src139')) $('src139').style.display=mb?'':'none';
  if(!ty && browseSrc==='ol') setBrowseSrc('139');
  if(!mb && browseSrc==='139') setBrowseSrc('ol');
  const bothOff=!ty && !mb;
  for(const t of ['restore','gen','scan','inbox']){
    const tab=$('tab-'+t); if(!tab) continue;
    Array.from(tab.children).forEach(ch=>{ if(ch.id!==('nb-'+t)) ch.style.display=bothOff? 'none':''; });
    const nb=$('nb-'+t); if(nb) nb.style.display=bothOff? '':'none';
  }
  if(!bothOff) setBrowseSrc(browseSrc);
}
async function status(){
  const d = await api('/api/status');
  if(!d.ok){ $('status').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  const s=d.data; $('ver').textContent='v'+s.version;
  const tmode = s.tianyi_access==='direct'? '直连' : 'OpenList';
  $('status').innerHTML =
    (!cloudOn('189')? '🔴 天翼云盘 未启用' : (s.openlist_configured? (s.openlist_ok? '🟢 天翼云盘 '+tmode+' '+esc(s.openlist_msg) : '🔴 天翼云盘 '+tmode+' 未连通: '+esc(s.openlist_msg)) : '🔴 天翼云盘未配置(设置页天翼云盘区填 OpenList 地址 / Token)'))
    +'<br>'+(!cloudOn('139')? '🔴 移动云盘 未启用' : (s.m139_configured? (s.m139_ok? '🟢 移动直连已连通' : '🔴 移动直连未通: '+esc(s.m139_msg||'')) : '🟡 未配置移动凭据(设置页可填;移动还原不可用,天翼不受影响)'));
}
function fileToB64(file){return new Promise((res,rej)=>{const r=new FileReader();
  r.onload=()=>res(r.result.split(',')[1]); r.onerror=rej; r.readAsDataURL(file);});}
let batchItems=[], dropFiles=null;
let touched189=false, touched139=false, mixSide='ty';
function isMixed(){
  let a=false,b=false;
  for(const it of batchItems){ if(!it.info) continue; const c=itemCloud(it); if(c==='189') a=true; else if(c==='139') b=true; }
  return a&&b;
}
function applyMixSelection(side){
  if(side==='ty' && !cloudOn('189')) side='mb';
  if(side==='mb' && !cloudOn('139')) side='ty';
  mixSide=side;
  batchItems.forEach((it,i)=>{ const c=document.querySelector('.itchk[data-i="'+i+'"]'); if(!c||!it.info) return; if(!rowVisible(c)) return; const cl=itemCloud(it);
    c.checked = cl==='both'? true : (side==='ty'? cl==='189' : cl==='139'); it.checked=c.checked; });
  syncBatchAll();
}
async function collectItems(){
  const items=[];
  const fl = dropFiles || $('casfile').files; dropFiles=null;
  for(const f of fl){
    if(/\.zip$/i.test(f.name)){
      const d = await api('/api/unzipcas',{zip_b64:await fileToB64(f)});
      if(!d.ok) throw new Error(f.name+': '+d.msg);
      for(const it of d.data) items.push({name:it.name, b64:it.cas_b64});
    } else {
      items.push({name:f.name, b64:await fileToB64(f)});
    }
  }
  const t=$('castext').value.trim();
  if(t) items.push({name:'pasted.cas', b64:btoa(unescape(encodeURIComponent(t)))});
  return items;
}
async function inspectCas(){
  $('inspect').textContent='解析中…';
  try{ batchItems = await collectItems(); }
  catch(e){ $('inspect').innerHTML='<span class=err>'+esc(e.message)+'</span>'; return; }
  if(!batchItems.length){ $('inspect').innerHTML='<span class=err>先选择 .cas/.zip 文件或粘贴内容</span>'; $('restorebox').style.display='none'; return; }
  for(const it of batchItems){
    const d = await api('/api/inspect',{cas_b64:it.b64});
    it.info = d.ok? d.data : null; it.err = d.ok? '' : d.msg;
  }
  touched189=false; touched139=false; mixSide='ty';
  renderBatch(); refreshBtns();
  syncTargetToKinds();
  $('restorebox').style.display='block';
}
function clearRestore(){
  batchItems=[]; dropFiles=null; touched189=false; touched139=false; mixSide='ty';
  $('casfile').value='';
  $('castext').value='';
  $('inspect').innerHTML='';
  $('restoremsg').innerHTML='';
  $('restorebox').style.display='none';
  refreshBtns();
}
let batchKw='';
function batchVisMixed(){
  let a=false,b=false;
  batchItems.forEach((it,i)=>{ const c=document.querySelector('.itchk[data-i="'+i+'"]'); if(!c || !rowVisible(c)) return; const cl=itemCloud(it); if(cl==='189') a=true; else if(cl==='139') b=true; });
  return a&&b;
}
function updateBatchHead(){
  const vm=batchVisMixed();
  const b=$('selAllBtn'); if(b) b.disabled=vm;
  const t=$('mixTy'), m=$('mixMb'), n=$('mixNote');
  if(t) t.style.display=(vm && cloudOn('189'))? '' : 'none';
  if(m) m.style.display=(vm && cloudOn('139'))? '' : 'none';
  if(n) n.style.display=vm? '' : 'none';
}
function applyBatchFilter(){ applyListFilter($('inspect'), $('batchfilter'), $('batchcount')); updateBatchHead(); }
function batchAll(v){ if(v && batchVisMixed()) return; document.querySelectorAll('.itchk').forEach(c=>{ if(!v || rowVisible(c)){ c.checked = v; const it=batchItems[Number(c.dataset.i)]; if(it) it.checked=v; } }); refreshBtns(); syncTargetToKinds(); }
function syncBatchAll(){ const cs = Array.from(document.querySelectorAll('.itchk')); cs.forEach(c=>{ const it=batchItems[Number(c.dataset.i)]; if(it) it.checked=c.checked; }); refreshBtns(); syncTargetToKinds(); }
function renderBatch(){
  const mixed = isMixed();
  const head = batchItems.length? '<div><button class="small grey" id="selAllBtn" onclick="batchAll(true)"'+(mixed?' disabled':'')+'>全选</button> '
    +(mixed? (cloudOn('189')? '<button class="small grey" id="mixTy" onclick="applyMixSelection(\'ty\')">全选天翼</button> ' : '')+(cloudOn('139')? '<button class="small grey" id="mixMb" onclick="applyMixSelection(\'mb\')">全选移动</button> ' : '') : '')
    +'<button class="small grey" onclick="batchAll(false)">全不选</button> <span class=mut>共 '+batchItems.length+' 份 cas(仅还原已勾选的)</span>'
    +(mixed? ' <span class=mut id="mixNote">含天翼版与移动版 CAS,须分开还原</span>' : '')+'</div>' : '';
  const filterRow = batchItems.length? '<div class="row" style="margin:6px 0"><input id="batchfilter" class="grow" placeholder="输入关键字筛选,多个关键字用空格分隔,如:仙逆 S01E16" value="'+esc(batchKw)+'" oninput="batchKw=this.value;applyBatchFilter()"><button class="small grey" onclick="batchKw=\'\';renderBatch()">清除</button><span class="mut" id="batchcount"></span></div>' : '';
  $('inspect').innerHTML = head + filterRow + batchItems.map((it,i)=>
    it.info? '<div data-kw="'+esc(it.info.name+' '+(it.src||''))+'"><label><input type="checkbox" class="itchk" data-i="'+i+'" style="width:auto"'+(it.checked? ' checked':'')+' onchange="syncBatchAll()"> 📄 '+esc(it.info.name)+'</label> <span class=mut>'+esc(it.info.kind)+' · '+fmtSize(it.info.size)+i+'"></span>'+
      ' <button class="small grey" onclick="renameStart('+i+')">重命名</button>'+
      (it.origName && it.origName!==it.info.name? '<br><span class=kv>原名: '+esc(it.origName)+'</span>':'')+
      '<div id="rn'+i+'" style="display:none;margin:4px 0"><input id="rnin'+i+'" style="width:70%"> <button class="small green" onclick="renameSave('+i+')">保存</button> <button class="small grey" onclick="renderBatch()">取消</button></div>'+
      (it.src? '<br><span class=kv>来源: '+esc(it.src)+'</span>':'')+
      '<br><span class=kv>md5: '+esc(it.info.md5||'(空)')+' · sliceMd5: '+esc(it.info.sliceMd5||'(空)')+' · sha256: '+esc(it.info.sha256||'(空)')+'</span>'
      +'</div>'
           : '<div data-kw="'+esc(it.name)+'">📄 '+esc(it.name)+' <span class=err>解析失败: '+esc(it.err)+'</span></div>'
  ).join('');
  applyBatchFilter();
}
function renameStart(i){
  const ed=$('rn'+i); if(!ed) return;
  ed.style.display='block';
  const inp=$('rnin'+i); inp.value=batchItems[i].info.name; inp.focus();
}
async function renameSave(i){
  const it=batchItems[i];
  const v=$('rnin'+i).value.trim();
  if(!v){ alert('新文件名不能为空'); return; }
  if(v===it.info.name){ renderBatch(); return; }
  const d=await api('/api/renamecas',{cas_b64:it.b64, name:v});
  if(!d.ok){ alert(d.msg); return; }
  if(!it.origName) it.origName=it.info.name;
  it.b64=d.data.cas_b64; it.info.name=d.data.name;
  renderBatch();
  syncBatchAll();
  setSt(i,'已重命名为《'+v+'》,还原与保存的 CAS 都会用新名','good');
}
let scanItems=[], scanSrc='ol', scan139=null;
async function scanCas(){
  let d;
  $('scanmsg').textContent='扫描中,请稍候';
  $('scanbtns').style.display='none';
  if(scanSrc==='139' && scan139){
    d=await api('/api/m139/scan',{parent:scan139.id,recursive:$('scanrec').checked});
  } else {
    const p=$('scanpath').value.trim();
    if(!p){ alert('请先填写要扫描的目录(或点「选目录」)'); return; }
    d=await api('/api/scan',{path:p,recursive:$('scanrec').checked});
  }
  if(!d.ok){ $('scanmsg').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  if(!d.data.length){ $('scanmsg').textContent='该目录下未找到 CAS 文件'; scanItems=[]; $('scanlist').innerHTML=''; return; }
  scanItems = d.data.map(x=>({name:x.cas_name, b64:x.cas_b64, src:x.path,
    srcType:x.source_type || (scanSrc==='139'? '139' : 'ol'),
    srcDir:x.source_dir || '', srcParent:x.source_parent_id || '',
    origState:x.original_state || 'missing', origSize:x.original_size,
    info:{name:x.name, size:x.size, kind:x.kind, md5:x.md5, sliceMd5:x.sliceMd5, sha256:x.sha256}}));
  renderScan();
  $('restorebox').style.display='block';
  $('scanbtns').style.display='block';
  const counts={missing:0, existing:0, name_conflict:0};
  scanItems.forEach(it=>{ counts[it.origState]=(counts[it.origState]||0)+1; });
  $('scanmsg').innerHTML='<span class=good>找到 '+d.data.length+' 份 CAS</span>'
    +' —— 可还原 '+counts.missing+' 份 · 原文件已存在 '+counts.existing+' 份 · 同名大小不一致 '+counts.name_conflict+' 份';
}
function scanStateInfo(it){
  if(it.origState==='existing') return {text:' ✓ 原文件已存在', cls:'good'};
  if(it.origState==='name_conflict') return {text:' ⚠ 同名文件大小不一致(现有 '+fmtSize(it.origSize), cls:'err'};
  return {text:'', cls:'mut'};
}
function applyScanFilter(){ applyListFilter($('scanlist'), $('scanfilter'), $('scancount')); }
function renderScan(){ setTimeout(refreshBtns, 0);
  $('scanlist').innerHTML = scanItems.map((it,i)=>
    '<div data-kw="'+esc(it.info.name+' '+it.src)+'"><label><input type="checkbox" class="scanchk" data-i="'+i+'" style="width:auto" onchange="refreshBtns()"> 📄 '+esc(it.info.name)+'</label> <span class=mut>'+esc(it.info.kind)+' · '+fmtSize(it.info.size)+i+'" class="'+scanStateInfo(it).cls+'">'+scanStateInfo(it).text+'</span>'+
    ' <button class="small grey" onclick="scanPlayMenu('+i+')">播放</button><span id="scanplay'+i+'"></span>'
    +'<br><span class=kv>来源: '+esc(it.src)+'</span></div>').join('');
  applyScanFilter();
}
function scanCheckAll(v){ document.querySelectorAll('.scanchk').forEach(c=>{ if(v && !rowVisible(c)) return; const it=scanItems[Number(c.dataset.i)]; c.checked = v && it && it.origState==='missing'; }); refreshBtns(); }
function scanCheckAllFull(){ document.querySelectorAll('.scanchk').forEach(c=>{ if(!rowVisible(c)) return; c.checked=true; }); refreshBtns(); }
function scanSetSt(i,txt,cls){ const el=$('sst'+i); if(el){ el.textContent=txt; el.className=cls; } }
function pushScanToRestore(){
  const picked=[];
  scanItems.forEach((it,i)=>{ const c=document.querySelector('.scanchk[data-i="'+i+'"]'); if(c && c.checked) picked.push(it); });
  if(!picked.length){ alert('请先在扫描列表中勾选 cas'); return; }
  let added=0;
  for(const it of picked){
    if(batchItems.some(b=>b.b64===it.b64)) continue;
    batchItems.push({name:it.name, b64:it.b64, src:it.src, info:it.info});
    added++;
  }
  renderBatch();
  $('restorebox').style.display='block';
  refreshBtns();
  syncTargetToKinds();
  $('scanrestoremsg').innerHTML='<span class=good>已推送 '+added+' 份到还原区</span>'
    +(added<picked.length? '(另有 '+(picked.length-added)+' 份已在还原区,跳过)':'');
  switchTab('restore');
  window.scrollTo({top:0, behavior:'smooth'});
}
async function scanUploadPool(){
  const picked=[];
  scanItems.forEach((it,i)=>{ const c=document.querySelector('.scanchk[data-i="'+i+'"]'); if(c && c.checked) picked.push(it); });
  if(!picked.length){alert('请先勾选要上传的 CAS');return;}
  if(!await askConfirm('把所选 '+picked.length+' 份 CAS 上传共享池?'))return;
  const msg=$('scanmsg'); msg.textContent='正在上传共享池...';
  try{
    const d=await api('/api/pool/upload',
      {items:picked.map(it=>({b64:it.b64,name:it.name}))});
    msg.textContent='上传完成:'+JSON.stringify(d.data||d);
  }catch(e){ msg.textContent='上传失败:'+e.message; }
}
function scanGenStrm(){
  const picked=[];
  scanItems.forEach((it,i)=>{ const c=document.querySelector('.scanchk[data-i="'+i+'"]'); if(c && c.checked) picked.push(it); });
  genStrmFrom(picked, 'scanrestoremsg');
}
let scanRestoring=false;
async function refreshScanState(it, cache){
  const key = it.srcType==='139'? '139:'+it.srcParent : 'ol:'+(it.srcDir||'');
  if(!cache.has(key)){
    cache.set(key, (async()=>{
      try{
        if(it.srcType==='139'){
          const d=await api('/api/m139/list',{parent:it.srcParent});
          return d.ok? (d.data.items||[]) : null;
        }
        const target=it.srcDir || (it.src.replace(/\/[^\/]*$/,'') || '/');
        const d=await api('/api/list?path='+encodeURIComponent(target)+'&refresh=1');
        return d.ok? (d.data.entries||[]) : null;
      }catch(e){ return null; }
    })());
  }
  const entries=await cache.get(key);
  if(!entries) return it.origState;
  const wanted=String(it.info.name||'').trim().toLowerCase();
  const found=entries.find(e=>!e.is_dir && String(e.name||'').trim().toLowerCase()===wanted);
  if(!found){ it.origState='missing'; it.origSize=null; }
  else {
    const sz=Number(found.size||0);
    it.origSize=sz;
    it.origState = sz===Number(it.info.size)? 'existing' : 'name_conflict';
  }
  return it.origState;
}
async function restoreScanInPlace(){
  if(scanRestoring) return;
  const picked=[];
  scanItems.forEach((it,i)=>{ const c=document.querySelector('.scanchk[data-i="'+i+'"]'); if(c && c.checked) picked.push(i); });
  if(!picked.length){ alert('请先在扫描列表中勾选 CAS'); return; }
  scanRestoring=true;
  let okN=0, skipN=0, badN=0;
  const cache=new Map(), actionable=[];
  for(const i of picked){
    const it=scanItems[i];
    scanSetSt(i,' 状态确认中…','mut');
    await refreshScanState(it, cache);
    if(it.origState==='existing'){ scanSetSt(i,' ✓ 原文件已存在,已跳过','good'); skipN++; }
    else if(it.origState==='name_conflict'){ scanSetSt(i,' ⚠ 同名文件大小不一致,已跳过','err'); skipN++; }
    else actionable.push(i);
  }
  if(actionable.length && !confirm('将对 '+actionable.length+' 份 CAS 执行原目录还原'+(skipN? ',另有 '+skipN+' 份将跳过':'')+',是否继续?')){
    actionable.forEach(i=>scanSetSt(i,'','mut'));
    $('scanrestoremsg').textContent='已取消原目录还原';
    scanRestoring=false;
    return;
  }
  for(const i of actionable){
    const it=scanItems[i];
    scanSetSt(i,' 原目录还原中…','mut');
    try{
      if(it.srcType==='139'){
        if(!it.srcParent) throw new Error('缺少来源目录 ID');
        const d=await api('/api/restore139',{cas_b64:it.b64,parent:it.srcParent,sidecar:false});
        if(!d.ok) throw new Error(d.msg||'还原失败');
        it.origState='existing'; it.origSize=Number(it.info.size);
        scanSetSt(i,' ✓ 已还原到原目录','good'); okN++;
      } else {
        const target=it.srcDir || (it.src.replace(/\/[^\/]*$/,'') || '/');
        const d=await api('/api/restoreol',{cas_b64:it.b64,cas_name:it.name,target:target});
        if(!d.ok){
          const why=await failReason189(it);
          throw new Error(why||d.msg||'还原失败');
        }
        scanSetSt(i,' 回查中…','mut');
        await sleepMs(1500);
        const ex=await api('/api/exists',{path:target,name:it.info.name});
        if(ex.ok && ex.data.found){
          it.origState='existing'; it.origSize=Number(it.info.size);
          scanSetSt(i,' ✓ 已还原到原目录','good'); okN++;
        }
        else {
          const why=await failReason189(it);
          throw new Error(why||'文件不存在于云端,无法秒传');
        }
      }
    }catch(e){ scanSetSt(i,' ✗ '+e.message,'err'); badN++; }
  }
  if(actionable.length){
    $('scanrestoremsg').innerHTML='<span class='+(badN? 'err':'good')+'>原目录还原完成: 成功 '+okN+' · 跳过 '+skipN+' · 失败 '+badN+'</span>';
  } else {
    $('scanrestoremsg').innerHTML='<span class=good>所选 CAS 均无需还原: 已跳过 '+skipN+' 份</span>';
  }
  scanRestoring=false;
}
function setSt(i,txt,cls){ const el=$('st'+i); if(el) el.innerHTML='<span class='+cls+'>'+esc(txt)+'</span>'; }
const dz=$('dropzone');
['dragenter','dragover'].forEach(ev=>dz.addEventListener(ev,e=>{ e.preventDefault(); dz.classList.add('drag'); }));
['dragleave','drop'].forEach(ev=>dz.addEventListener(ev,e=>{ e.preventDefault(); dz.classList.remove('drag'); }));
dz.addEventListener('drop',e=>{ const fs=e.dataTransfer.files; if(fs && fs.length){ dropFiles=fs; inspectCas(); } });
['dragover','drop'].forEach(ev=>window.addEventListener(ev,e=>e.preventDefault()));
let pickerPath='/', pickerTarget='target189', pickerScope=null;
function switchTab(name){
  for(const n of ['restore','gen','scan','inbox','pool','follows','settings']){
    $('tab-'+n).style.display = n===name? 'block':'none';
    $('tabbtn-'+n).classList.toggle('on', n===name);
  }
  if(name==='inbox') loadInbox();
  if(name==='pool' && !poolLoaded){ poolLoadCategories(); poolLoadCatalog(1,false); }
}
let inboxItems=[];
async function loadInbox(){
  const d=await api('/api/inbox');
  inboxItems = d.ok? (d.data||[]) : [];
  renderInbox();
}
function inboxMixed(){
  let a=false,b=false;
  for(const it of inboxItems){ const c=itemCloud(it); if(c==='189') a=true; else if(c==='139') b=true; }
  return a&&b;
}
function inboxVisMixed(){
  let a=false,b=false;
  inboxItems.forEach((it,i)=>{ const c=document.querySelector('.inboxchk[data-i="'+i+'"]'); if(!c || !rowVisible(c)) return; const cl=itemCloud(it); if(cl==='189') a=true; else if(cl==='139') b=true; });
  return a&&b;
}
function renderInboxSelRow(){
  const el=$('inboxselrow'); if(!el) return;
  if(!inboxItems.length){ el.innerHTML=''; return; }
  const mixed=inboxVisMixed();
  el.innerHTML = mixed?
    '<button class="small grey" disabled>全选</button>'
    +(cloudOn('189')? '<button class="small grey" onclick="applyInboxSelection(\'ty\')">全选天翼</button>' : '')
    +(cloudOn('139')? '<button class="small grey" onclick="applyInboxSelection(\'mb\')">全选移动</button>' : '')
    +'<button class="small grey" onclick="inboxCheckAll(false)">全不选</button> <span class=mut>含天翼版与移动版 CAS,须分开另存</span>'
    : '<button class="small grey" onclick="inboxCheckAll(true)">全选</button><button class="small grey" onclick="inboxCheckAll(false)">全不选</button>';
}
function applyInboxSelection(side){
  if(side==='ty' && !cloudOn('189')) side='mb';
  if(side==='mb' && !cloudOn('139')) side='ty';
  inboxItems.forEach((it,i)=>{ const c=document.querySelector('.inboxchk[data-i="'+i+'"]'); if(!c) return; if(!rowVisible(c)) return; const cl=itemCloud(it);
    c.checked = cl==='both'? true : (side==='ty'? cl==='189' : cl==='139'); });
}
function applyInboxFilter(){ applyListFilter($('inboxlist'), $('inboxfilter'), $('inboxcount')); renderInboxSelRow(); }
function renderInbox(){
  $('inboxbtns').style.display = inboxItems.length? 'block':'none';
  $('inboxlist').innerHTML = inboxItems.length? inboxItems.map((it,i)=>
    '<div data-kw="'+esc(it.info.name+' '+(it.name||''))+'"><label><input type="checkbox" class="inboxchk" data-i="'+i+'" style="width:auto"> 📄 '+esc(it.info.name)+'</label> <span class=mut>'+esc(it.info.kind)+' · '+fmtSize(it.info.size)+
    '<br><span class=kv>来源: Telegram · '+esc(it.time||'')+'</span> <button class="small green" onclick="pushOneInbox('+i+')">推送还原区</button>'+(((itemCloud(it)==='189'&&!cloudOn('189'))||(itemCloud(it)==='139'&&!cloudOn('139')))? '' : ' <button class="small" onclick="openInboxSave('+i+')">另存到网盘</button>')+'</div>').join('')
    : '<div class="mut" style="padding:8px 2px">收件箱为空。在 Telegram 里把 .cas 文件发给机器人即可存入(需先在设置里配置机器人)。</div>';
  applyInboxFilter();
}
function inboxCheckAll(v){ if(v && inboxVisMixed()) return; document.querySelectorAll('.inboxchk').forEach(c=>{ if(v && !rowVisible(c)) return; c.checked=v; }); }
let strmPreviewItems=[], strmPreviewMsg='';
async function genStrmFrom(picked, msgId){
  if(!picked.length){ alert('请先勾选 CAS'); return; }
  strmPreviewItems=picked; strmPreviewMsg=msgId;
  const d=await api('/api/scan/strm/parse', {items:picked.map(it=>({src:it.src||'', name:it.name, info:it.info}))});
  if(!d.ok){ $(msgId).innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  $('strmpreviewrows').innerHTML=d.data.map((p,i)=>
    '<div class=row style="flex-wrap:wrap"><span class=mut style="min-width:180px">'+esc(p.info_name)+'</span>'
    +'<input id="sp_title'+i+'" value="'+esc(p.title)+'" placeholder="剧名/片名" style="width:150px">'
    +'<input id="sp_year'+i+'" value="'+esc(p.year)+'" placeholder="年份" style="width:60px">'
    +'<span class=mut>S</span><input id="sp_season'+i+'" type=number value="'+(p.season==null?'':p.season)+'" style="width:50px">'
    +'<span class=mut>E</span><input id="sp_episode'+i+'" type=number value="'+(p.episode==null?'':p.episode)+'" style="width:50px">'
    +'<input id="sp_variant'+i+'" value="'+esc(p.variant)+'" placeholder="分辨率" style="width:70px"></div>').join('');
  $('strmpreview').style.display='block';
}
async function confirmGenStrm(){
  const items=strmPreviewItems.map((it,i)=>({b64:it.b64, src:it.src||'', name:it.name, info:it.info,
    title:$('sp_title'+i).value.trim(), year:$('sp_year'+i).value.trim(),
    season:$('sp_season'+i).value, episode:$('sp_episode'+i).value,
    variant:$('sp_variant'+i).value.trim()}));
  $('strmpreview').style.display='none';
  $(strmPreviewMsg).innerHTML='<span class=mut>生成 STRM 中…</span>';
  const d=await api('/api/scan/strm', {items:items});
  $(strmPreviewMsg).innerHTML=d.ok? '<span class=good>已生成 '+d.data.count+' 个 STRM,CAS 已归档到同目录</span>'
    : '<span class=err>生成 STRM 失败:'+esc(d.msg)+'</span>';
}
async function batchUploadPool(){
  const sel=batchItems.filter(it=>it.checked);
  if(!sel.length){alert('请先勾选要上传的 CAS');return;}
  if(!await askConfirm('把所选 '+sel.length+' 份 CAS 上传共享池?'))return;
  const msg=$('restoremsg'); msg.textContent='正在上传共享池...';
  try{
    const d=await api('/api/pool/upload',
      {items:sel.map(it=>({b64:it.b64,name:it.name}))});
    msg.textContent='上传完成:'+JSON.stringify(d.data||d);
  }catch(e){ msg.textContent='上传失败:'+e.message; }
}
function batchGenStrm(){ genStrmFrom(batchItems.filter(it=>it.checked), 'restoremsg'); }
function inboxGenStrm(){ genStrmFrom(pickedInbox(), 'inboxmsg'); }
function pickedInbox(){ const out=[]; inboxItems.forEach((it,i)=>{ const c=document.querySelector('.inboxchk[data-i="'+i+'"]'); if(c && c.checked) out.push(it); }); return out; }
function pushOneInbox(i){
  const it=inboxItems[i]; if(!it) return;
  if(batchItems.some(b=>b.b64===it.b64)){
    $('inboxmsg').innerHTML='<span class=mut>这份 CAS 已在还原区</span>';
  } else {
    batchItems.push({name:it.name, b64:it.b64, src:'收件箱', info:it.info});
    $('inboxmsg').innerHTML='<span class=good>已推送 1 份到还原区</span>';
  }
  renderBatch();
  $('restorebox').style.display='block';
  refreshBtns();
  syncTargetToKinds();
  switchTab('restore');
  window.scrollTo({top:0, behavior:'smooth'});
}
function pushInboxToRestore(){
  const picked=pickedInbox();
  if(!picked.length){ alert('请先在收件箱中勾选 cas'); return; }
  let added=0;
  for(const it of picked){
    if(batchItems.some(b=>b.b64===it.b64)) continue;
    batchItems.push({name:it.name, b64:it.b64, src:'收件箱', info:it.info});
    added++;
  }
  renderBatch();
  $('restorebox').style.display='block';
  refreshBtns();
  syncTargetToKinds();
  $('inboxmsg').innerHTML='<span class=good>已推送 '+added+' 份到还原区</span>'
    +(added<picked.length? '(另有 '+(picked.length-added)+' 份已在还原区,跳过)':'');
  switchTab('restore');
  window.scrollTo({top:0, behavior:'smooth'});
}
let poolLoaded=false, poolPage=1, poolHasMore=false, poolItems=[], poolEntries=[], poolPollTimer=null;
let poolFilter={order:'recent', type:'', year:'', category:''};
function poolMarkFilter(){
  document.querySelectorAll('#poolfilter [data-order]').forEach(b=>
    b.className='small '+(b.dataset.order===poolFilter.order? 'green':'grey'));
  document.querySelectorAll('#poolfilter [data-type]').forEach(b=>
    b.className='small '+(b.dataset.type===poolFilter.type? 'green':'grey'));
}
function poolSetFilter(k, v){
  poolFilter[k]=v; poolMarkFilter();
  if(k==='type') poolLoadCategories();
  poolLoadCatalog(1,false);
}
async function poolLoadCategories(){
  const sel=$('poolcat'); if(!sel) return;
  const d=await api('/api/pool/categories?media_type='+encodeURIComponent(poolFilter.type));
  const cur=poolFilter.category;
  sel.innerHTML='<option value="">全部</option>'+((d.ok? d.data:[])||[]).map(c=>
    '<option value="'+esc(c.name)+'"'+(c.name===cur? ' selected':'')+'>'
    +esc(c.label||c.name)+(c.count!=null? ' ('+c.count+')':'')+'</option>').join('');
}
(function(){ const y=$('poolyear'); if(!y) return;
  const now=new Date().getFullYear();
  for(let i=0;i<8;i++) y.innerHTML+='<option value="'+(now-i)+'">'+(now-i)+'</option>';
})();
function fmtSize(n){n=Number(n)||0;const u=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<4){n/=1024;i++;}return n.toFixed(2)+' '+u[i];}
function poolFmtSize(n){
  n=Number(n); if(!n) return '';
  const u=['B','KB','MB','GB','TB']; let i=0;
  while(n>=1024 && i<u.length-1){ n/=1024; i++; }
  return n.toFixed(i? 2:0)+' '+u[i];
}
async function poolConnect(){
  $('pooldev').innerHTML='<span class=mut>正在发起授权…</span>';
  const sd = await api('/api/settings', {pool_base_url:$('cfgpoolurl').value.trim(),
    pool_client_id:$('cfgpoolcid').value.trim(),
    pool_device_name:$('cfgpooldev').value.trim(),
    pool_username:$('cfgpooluser').value.trim(),
    pool_password:$('cfgpoolpass').value});
  if(!sd.ok){ $('pooldev').innerHTML='<span class=err>'+esc(sd.msg)+'</span>'; return; }
  const d = await api('/api/pool/device', {});
  if(!d.ok){ $('pooldev').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  const v=d.data;
  const link=v.verification_uri_complete||v.verification_uri;
  $('pooldev').innerHTML='请在共享池网页的「授权应用」页输入设备码 <b style="font-size:1.3em;letter-spacing:2px">'+esc(v.user_code)+'</b> 并同意授权'
    +(link? '<br><a href="'+esc(link)+'" target="_blank" rel="noopener">打开授权页面</a>' : '')
    +'<br><span class=mut>等待授权确认中…</span>';
  const interval=Math.max(3, v.interval||5)*1000;
  const deadline=Date.now()+(v.expires_in||600)*1000;
  if(poolPollTimer) clearInterval(poolPollTimer);
  poolPollTimer=setInterval(async()=>{
    if(Date.now()>deadline){ clearInterval(poolPollTimer);
      $('pooldev').innerHTML='<span class=err>设备码已过期,请重新连接</span>'; return; }
    const t=await api('/api/pool/token', {device_code:v.device_code});
    if(t.ok && t.data && t.data.authorized){
      clearInterval(poolPollTimer);
      $('pooldev').innerHTML='<span class=good>已连接共享池'+(t.data.account? ' · '+esc(t.data.account):'')+',「共享池」选项卡已出现</span>';
      poolLoaded=false; loadSettings();
    } else if(!t.ok){
      clearInterval(poolPollTimer);
      $('pooldev').innerHTML='<span class=err>'+esc(t.msg)+'</span>';
    }
  }, interval);
}
async function poolDisconnect(){
  if(!await askConfirm('断开与共享池的连接?本地保存的令牌将被清除(共享池网页端也可吊销该授权)。')) return;
  const d=await api('/api/pool/disconnect', {});
  if(d.ok){ $('pooldev').innerHTML='<span class=good>已断开</span>'; poolLoaded=false; loadSettings(); }
}
async function poolLoadDiag(){
  const d=await api('/api/pool/diag');
  $('pooldiag').value = d.ok? JSON.stringify(d.data,null,1) : ('读取失败: '+d.msg);
}
function poolBadge(it){
  const v=String(it.max_variant||'').toLowerCase();
  const rs=(it.resolutions||[]).join(' ').toLowerCase();
  const s=v+' '+rs;
  let b='';
  if(s.includes('2160')||s.includes('4k')) b='4K';
  else if(s.includes('1080')) b='1080P';
  else if(s.includes('720')) b='720P';
  return b;
}
function poolHdrBadge(it){
  const s=(String(it.max_variant||'')+' '+(it.resolutions||[]).join(' ')).toLowerCase();
  if(/dv|dovi|dolby/.test(s)) return 'DV';
  if(s.includes('hdr10')) return 'HDR10';
  if(s.includes('hdr')) return 'HDR';
  return '';
}
function renderPoolGrid(){
  $('poolgrid').innerHTML = poolItems.map((it,i)=>
    '<div style="width:104px;cursor:pointer" onclick="poolOpenDetail('+i+')">'
    +'<div style="position:relative;width:104px;height:156px">'
    +(it.poster? '<img src="'+esc(it.poster)+'" referrerpolicy="no-referrer" loading="lazy" style="width:104px;height:156px;object-fit:cover;border-radius:6px;background:#ddd" onerror="this.style.display=\'none\'">' : '<div style="width:104px;height:156px;border-radius:6px;background:#ddd"></div>')
    +(it.media_type==='tv'&&it.total_episodes? '<span style="position:absolute;left:4px;top:4px;background:rgba(0,0,0,.65);color:#fff;font-size:.7em;padding:1px 6px;border-radius:4px">'+(it.episode_count||0)+'/'+it.total_episodes+'</span>':'')
    +'<span style="position:absolute;left:4px;bottom:4px;display:flex;gap:3px">'
    +(poolBadge(it)? '<span style="background:rgba(0,0,0,.65);color:#fff;font-size:.7em;padding:1px 5px;border-radius:4px">'+esc(poolBadge(it))+'</span>':'')
    +(poolHdrBadge(it)? '<span style="background:#f5c518;color:#1a1a1a;font-size:.7em;font-weight:700;padding:1px 5px;border-radius:4px">'+esc(poolHdrBadge(it))+'</span>':'')
    +'</span>'
    +(it.last_entry_at&&new Date(it.last_entry_at).toLocaleDateString('sv',{timeZone:'Asia/Shanghai'})===new Date().toLocaleDateString('sv',{timeZone:'Asia/Shanghai'})? '<span style="position:absolute;right:4px;top:4px;background:#b7a6f5;color:#241b4d;font-size:.7em;font-weight:700;padding:1px 6px;border-radius:4px">NEW</span>':'')
    +'</div>'
    +'<div style="font-size:.9em;font-weight:700;margin-top:4px">'+esc(it.title)+'</div>'
    +'<div class=mut style="font-size:.8em">'+esc(it.year||'')+(it.media_type==='tv'?' · 剧集':' · 电影')
    +(it.in_pool===false? ' · 未收录' : (it.media_type==='tv'?
      (it.gap>0? ' · <span style="color:#c0392b">缺 '+esc(it.gap)+' 集</span>'
        : (it.episode_count? ' · <span style="color:#1e8449">已齐</span>':''))

      : ''))
    +(it.rating? ' · ★'+esc(it.rating):'')+'</div></div>'
  ).join('') || '<div class=mut>暂无内容</div>';
  $('poolmore').style.display = poolHasMore? '' : 'none';
}
async function poolLoadCatalog(page, append){
  $('poolmsg').innerHTML='<span class=mut>加载中…</span>';
  poolMarkFilter();
  const qs=new URLSearchParams({page:page, order:poolFilter.order,
    media_type:poolFilter.type, year:poolFilter.year,
    category:poolFilter.category});
  const d=await api('/api/pool/catalog?'+qs.toString());
  if(!d.ok){ $('poolmsg').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  poolLoaded=true; poolPage=d.data.page; poolHasMore=!!d.data.has_more;
  poolItems = append? poolItems.concat(d.data.items||[]) : (d.data.items||[]);
  $('pooldetail').innerHTML='';
  $('poolmsg').innerHTML='<span class=mut>共 '+(d.data.total??poolItems.length)+' 部,已显示 '+poolItems.length+' 部</span>';
  renderPoolGrid();
}
function poolLoadMore(){ poolLoadCatalog(poolPage+1, true); }
async function poolSearch(){
  const q=$('poolq').value.trim();
  if(!q){ poolLoadCatalog(1,false); return; }
  $('poolmsg').innerHTML='<span class=mut>搜索中…</span>';
  const d=await api('/api/pool/search?q='+encodeURIComponent(q));
  if(!d.ok){ $('poolmsg').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  poolLoaded=true; poolHasMore=false; poolItems=d.data.items||[];
  $('pooldetail').innerHTML='';
  $('poolmsg').innerHTML='<span class=mut>搜索「'+esc(q)+'」共 '+poolItems.length+' 条结果</span>';
  renderPoolGrid();
}
let poolDetailIdx=-1, poolDetailTitle='', poolDetailTmdb='', poolDetailType='';
async function poolOpenDetail(i, season){
  const it=poolItems[i]; if(!it) return;
  poolDetailIdx=i;
  if(it.in_pool===false){
    if(await askConfirm('该条目尚未收录。加入蹲守?收录后自动生成 STRM 并推送通知。')){
      const d=await api('/api/pool/strm/follow', {action:'add', pending:true,
        tmdb_id:it.tmdb_id, media_type:it.media_type||'',
        title:it.title||'', year:it.year||'', poster:it.poster||''});
      alert(d.ok? '已加入蹲守,收录后自动生成 STRM' : '加入失败:'+d.msg);
      loadStrmFollows();
    }
    return;
  }
  $('pooldetail').innerHTML='<div class=mut>加载详情中…</div>';
  const d=await api('/api/pool/series?tmdb_id='+encodeURIComponent(it.tmdb_id)
    +'&media_type='+encodeURIComponent(it.media_type||'')
    +(season!=null? '&season='+encodeURIComponent(season) : ''));
  if(!d.ok){ $('pooldetail').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  poolEntries=d.data.entries||[];
  const meta=d.data.meta||it;
  poolDetailTitle=meta.title||it.title||''; poolDetailTmdb=it.tmdb_id||''; poolDetailType=it.media_type||'';
  let html='<div class="card" style="margin-top:10px"><h2>'+esc(meta.title||it.title)+'</h2>';
  html+='<div class=mut>'+esc(meta.year||it.year||'')+' · '+(meta.media_type==='tv'?'剧集':'电影')
    +(meta.total_episodes? ' · 共 '+meta.total_episodes+' 集':'')
    +(meta.episode_count? ' · '+meta.episode_count+' 集有源':'')
    +(meta.gap>0? ' · <span style="color:#c0392b">缺 '+meta.gap+' 集</span>':(meta.media_type==='tv'&&meta.episode_count?' · <span style="color:#1e8449">已齐</span>':''))
    +'</div>';
  if(meta.overview) html+='<div class=mut>'+esc(meta.overview)+'</div>';
  const seasons=d.data.seasons||[];
  if(seasons.length>1){
    html+='<div class="row">'+seasons.map(s=>
      '<button class="small '+(s===d.data.season? 'green':'grey')+'" onclick="poolOpenDetail('+i+','+s+')">第 '+s+' 季</button>'
    ).join('')+'</div>';
  }
  if(!poolEntries.length){
    html+='<div class=mut>该条目暂无可取用的源</div>';
  } else {
    html+='<div class="row"><button class="small grey" onclick="poolCheckAll(true)">全选</button>'
      +'<button class="small grey" onclick="poolCheckAll(false)">全不选</button>'
      +'<span class=mut>共 '+poolEntries.length+' 个源</span></div>';
    if(meta.media_type==='tv'&&meta.total_episodes){ const _pct=Math.round((meta.episode_count||0)/meta.total_episodes*100); html+='<div style="height:6px;background:#ddd;border-radius:3px;margin:8px 0"><div style="height:6px;width:'+_pct+'%;background:#177245;border-radius:3px"></div></div><div class=mut>'+(meta.episode_count||0)+'/'+meta.total_episodes+' 集有源</div>'; }
    html+='<div class="row"><label><input type="checkbox" id="poolreverse" style="width:auto" onchange="poolReverse()"> 倒序</label></div>';
    html+='<div class="row" style="margin:6px 0"><input id="pooldetailfilter" class="grow" placeholder="输入关键字筛选,多个关键字用空格分隔,如:S01E16 2160p" oninput="applyPoolFilter()">'
      +'<button class="small grey" onclick="poolClearFilter()">清除</button>'
      +'<span class=mut id="poolcount"></span></div>';
    const _st=(d.data.season_stats||[]).find(s=>s.season===d.data.season);
    const _seasonTotal=_st? _st.episodes : Math.max(0,...poolEntries.map(e=>e.episode||0));
    const _missing=[];
    if(meta.media_type==='tv'&&_seasonTotal){
      const cnt={}; poolEntries.forEach(e=>{if(e.episode)cnt[e.episode]=(cnt[e.episode]||0)+1;});
      for(let ep=1;ep<=_seasonTotal;ep++) if(!cnt[ep])
        _missing.push('E'+String(ep).padStart(2,'0')+' '+(((d.data.ep_states||{})[ep]||{}).dead>0?'已失效':'无源'));
    }
    const _row=(e,j)=>'<div data-kw="'+esc(e.name+' '+(e.quality||''))+'"><label><input type="checkbox" class="poolchk" onchange="poolSelHint()" data-i="'+j+'" style="width:auto"> '
      +esc(e.name)+'</label> <span class=mut>'+poolFmtSize(e.size)+'</span>'+(e.restored? ' <span style="color:#177245" title="已还原">●</span>':'')+' <button class="small grey" onclick="poolPlayMenu('+j+')">播放</button><span id="poolplay'+j+'"></span></div>';
    const _eps={}; poolEntries.forEach((e,j)=>{ const k=e.episode||0; (_eps[k]=_eps[k]||[]).push(j); });
    const _keys=Object.keys(_eps).map(Number).sort((a,b)=>a-b);
    html+='<div id="poolentrylist">'+(_keys.length>1&&_keys.some(k=>k>0)
      ? _keys.map(k=>'<details'+(k===_keys.find(x=>x>0)?' open':'')+'><summary style="cursor:pointer;padding:4px 0">'
          +(k>0? 'E'+String(k).padStart(2,'0')+' · '+_eps[k].length+' 源':'其他 · '+_eps[k].length+' 源')
          +' <button class="small grey" onclick="event.preventDefault();this.closest(\'details\').open=true;poolEpSel('+k+',true)">选本集</button>'
          +' <button class="small grey" onclick="event.preventDefault();poolEpSel('+k+',false)">不选</button>'
          +' <button class="small grey" onclick="event.preventDefault();this.closest(\'details\').open=true;poolEpPlay('+k+')">播放</button>'
          +'</summary>'+_eps[k].map(j=>_row(poolEntries[j],j)).join('')+'</details>').join('')
      : poolEntries.map(_row).join(''))+(_missing.length? '<div class=mut style="color:#a33;padding:4px 0">'+_missing.join(' · ')+'</div>':'')+'</div>';
    html+='<div class="row"><button class="green" onclick="poolIssueSelected()">取用 CAS</button>'
      +'<button onclick="openPoolSave()">另存 CAS</button>'
      +'<button onclick="openPoolRestore()">还原到网盘</button>'
      +'<button onclick="poolGenStrm()">生成 STRM</button>'
      +'<button id="poolfollowbtn" onclick="poolToggleFollow()">追剧</button></div>'
      +'<div id="poolselhint" class=mut>未勾选:生成全部 STRM;勾选后只处理已选源</div>'
      +'<div id="poolissuemsg" class="msg"></div>';
  }
  html+='</div>';
  html=html.replace('</h2>','</h2><button class="small grey" style="position:sticky;top:8px;float:right;z-index:2" onclick="document.getElementById(\'pooldetail\').innerHTML=\'\';document.body.style.overflow=\'\'">关闭</button>');
  $('pooldetail').innerHTML=html; document.body.style.overflow='hidden';
  poolRefreshFollowBtn();
}
async function poolPlayMenu(j){
  const e=poolEntries[j]; const box=$('poolplay'+j);
  box.innerHTML=' <span class=mut>获取直链中…</span>';
  const d=await api('/api/pool/playurl',{entry_id:e.entry_id,tmdb_id:poolDetailTmdb,media_type:poolDetailType,name:(poolDetailTitle? poolDetailTitle+'.':'')+e.name.replace(/\s*·\s*/g,'.').replace(/_hdr/i,'')});
  if(!d.ok){ box.innerHTML=' <span class=err>'+esc(d.msg)+'</span>'; return; }
  const u=d.data.url;
  box.innerHTML=' <button class="small green" onclick="poolPlayInBrowser(\''+u+'\')">浏览器</button>'
    +((/iPhone|iPad|iPod|Macintosh/i.test(navigator.userAgent))? ' <a href="infuse://x-callback-url/play?url='+encodeURIComponent(u)+'"><button class="small">Infuse</button></a>' : '')
    +' <a href="'+(/Android/i.test(navigator.userAgent)? 'intent://'+u.replace(/^https?:\/\//,'')+'#Intent;scheme=http;package=org.videolan.vlc;type=video/*;end' : 'vlc://'+u.replace(/^https?:\/\//,''))+'"><button class="small">VLC</button></a>'
    +(/Android/i.test(navigator.userAgent)? ' <a href="intent://'+u.replace(/^https?:\/\//,'')+'#Intent;scheme=http;package=com.mxtech.videoplayer.ad;type=video/*;end"><button class="small">MX Player</button></a>' : '')
    +(/Windows/i.test(navigator.userAgent)? ' <a href="potplayer://'+u+'"><button class="small">PotPlayer</button></a>' : '')
    +((/iPhone|iPad|iPod/i.test(navigator.userAgent)||(/Macintosh/i.test(navigator.userAgent)&&navigator.maxTouchPoints>1))? ' <a href="nplayer-'+u+'"><button class="small">nPlayer</button></a>' : '')
    +' <button class="small grey" onclick="copyText(\''+u+'\',this)">复制直链</button>'
    +' <a href="'+u+'" download><button class="small grey">下载</button></a>'
    +'<div id="poolplayer"></div>';
}
function poolPlayInBrowser(u){
  $('poolplayer').innerHTML='<video controls autoplay style="width:100%;max-height:60vh;background:#000" src="'+u+'" onerror="this.outerHTML=\'<div class=err>浏览器无法播放此格式,请用 Infuse/VLC 播放</div>\'"></video>'
    +'<div class=mut>MKV/HEVC 在浏览器可能播不了或无声音,可改用外部播放器</div>';
}
async function scanPlayMenu(i){
  const it=scanItems[i]; const box=$('scanplay'+i);
  box.innerHTML=' <span class=mut>获取直链中…</span>';
  const d=await api('/api/pool/playurl',{b64:it.b64,name:it.info.name});
  if(!d.ok){ box.innerHTML=' <span class=err>'+esc(d.msg)+'</span>'; return; }
  const u=d.data.url;
  box.innerHTML=' <button class="small green" onclick="scanPlayInBrowser('+i+',\''+u+'\')">浏览器</button>'
    +((/iPhone|iPad|iPod|Macintosh/i.test(navigator.userAgent))? ' <a href="infuse://x-callback-url/play?url='+encodeURIComponent(u)+'"><button class="small">Infuse</button></a>' : '')
    +' <a href="'+(/Android/i.test(navigator.userAgent)? 'intent://'+u.replace(/^https?:\/\//,'')+'#Intent;scheme=http;package=org.videolan.vlc;type=video/*;end' : 'vlc://'+u.replace(/^https?:\/\//,''))+'"><button class="small">VLC</button></a>'
    +(/Android/i.test(navigator.userAgent)? ' <a href="intent://'+u.replace(/^https?:\/\//,'')+'#Intent;scheme=http;package=com.mxtech.videoplayer.ad;type=video/*;end"><button class="small">MX Player</button></a>' : '')
    +(/Windows/i.test(navigator.userAgent)? ' <a href="potplayer://'+u+'"><button class="small">PotPlayer</button></a>' : '')
    +((/iPhone|iPad|iPod/i.test(navigator.userAgent)||(/Macintosh/i.test(navigator.userAgent)&&navigator.maxTouchPoints>1))? ' <a href="nplayer-'+u+'"><button class="small">nPlayer</button></a>' : '')
    +' <button class="small grey" onclick="copyText(\''+u+'\',this)">复制直链</button>'
    +' <a href="'+u+'" download><button class="small grey">下载</button></a>'
    +'<div id="scanplayer'+i+'"></div>';
}
function scanPlayInBrowser(i,u){
  $('scanplayer'+i).innerHTML='<video controls autoplay style="width:100%;max-height:60vh;background:#000" src="'+u+'" onerror="this.outerHTML=\'<div class=err>浏览器无法播放此格式,请用 Infuse/VLC 播放</div>\'"></video>'
    +'<div class=mut>MKV/HEVC 在浏览器可能播不了或无声音,可改用外部播放器</div>';
}
function copyText(t,btn){
  const done=()=>{ if(btn) btn.textContent='已复制'; };
  if(navigator.clipboard&&window.isSecureContext){
    navigator.clipboard.writeText(t).then(done).catch(()=>copyFallback(t,done));
  } else copyFallback(t,done);
}
function copyFallback(t,done){
  const ta=document.createElement('textarea'); ta.value=t;
  ta.style.position='fixed'; ta.style.opacity='0';
  document.body.appendChild(ta); ta.focus(); ta.select();
  try{ document.execCommand('copy'); done(); }
  catch(e){ prompt('复制直链',t); }
  document.body.removeChild(ta);
}
function poolReverse(){ const el=$('poolentrylist'); if(!el) return; [...el.children].reverse().forEach(c=>el.appendChild(c)); }
function poolEpSel(ep,v){
  poolEntries.forEach((e,j)=>{ if((e.episode||0)===ep){
    const c=document.querySelector('.poolchk[data-i="'+j+'"]');
    if(c) c.checked=v;
  }});
  poolSelHint();
}
function poolEpPlay(ep){
  const cands=poolEntries.map((e,j)=>({e:e,j:j})).filter(x=>(x.e.episode||0)===ep);
  if(!cands.length) return;
  const score=e=>{ const m=String(e.name).match(/(\d{3,4})p/); return m? parseInt(m[1]) : 0; };
  cands.sort((a,b)=>score(b.e)-score(a.e));
  poolPlayMenu(cands[0].j);
}
function poolClearFilter(){ $('pooldetailfilter').value=''; applyPoolFilter(); }
function applyPoolFilter(){
  const kw0=$('pooldetailfilter').value; let vis=0,tot=0;
  document.querySelectorAll('#poolentrylist [data-kw]').forEach(r=>{
    tot++; const show=kwMatch(r.dataset.kw,kw0);
    r.style.display=show? '':'none'; if(show)vis++;
  });
  $('poolcount').textContent=String(kw0||'').trim()? ('显示 '+vis+' / 共 '+tot+' 份') : '';
  const kw=String($('pooldetailfilter').value||'').trim();
  document.querySelectorAll('#poolentrylist details').forEach(d=>{
    const rows=Array.from(d.querySelectorAll('[data-kw]'));
    const vis=rows.some(r=>r.style.display!=='none');
    d.style.display=(!kw||vis)? '':'none';
    if(kw&&vis) d.open=true;
  });
}
function poolSelHint(){
  const n=poolSelected().ids.length;
  const el=$('poolselhint'); if(!el) return;
  el.textContent=n? '已选 '+n+' 个源:取用/另存/还原/生成 STRM 只处理已选'
    : '未勾选:生成全部 STRM;勾选后只处理已选源';
}
function poolCheckAll(v){
  document.querySelectorAll('#poolentrylist details').forEach(d=>d.open=true);
  document.querySelectorAll('.poolchk').forEach(c=>{
    if(v && !rowVisible(c)) return;
    c.checked=v;
  });
  poolSelHint();
}
function poolSelected(){
  const ids=[], names={};
  document.querySelectorAll('.poolchk').forEach(c=>{
    if(!c.checked) return;
    const e=poolEntries[Number(c.dataset.i)];
    ids.push(e.entry_id);
    const label=(e.season!=null&&e.episode!=null)?
      'S'+String(e.season).padStart(2,'0')+'E'+String(e.episode).padStart(2,'0') : '';
    names[e.entry_id]=[poolDetailTitle, label, e.quality||''].filter(Boolean).join('.');
  });
  return {ids:ids, names:names};
}
function openPoolSave(){
  if(!poolSelected().ids.length){ alert('请先勾选要另存的源'); return; }
  if(!cloudOn('189')){ alert('天翼云盘未启用'); return; }
  pickerTarget='poolsave';
  seedPicker('189');
}
function openPoolRestore(){
  if(!poolSelected().ids.length){ alert('请先勾选要还原的源'); return; }
  if(!cloudOn('189')){ alert('天翼云盘未启用'); return; }
  pickerTarget='poolrestore';
  seedPicker('189');
}
async function poolIssueItems(){
  const sel=poolSelected();
  const d=await api('/api/pool/issue', {entry_ids:sel.ids, names:sel.names});
  return d;
}
async function doPoolSave(dir){
  $('poolissuemsg').innerHTML='<span class=mut>取用并另存中…</span>';
  const d=await poolIssueItems();
  if(!d.ok){ $('poolissuemsg').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  rememberLastDir('189', dir);
  let okN=0; const fails=(d.data.failures||[]).map(f=>f.msg);
  for(const it of (d.data.items||[])){
    const r=await api('/api/savecas', {cas_b64:it.b64, file_name:(it.info.name||it.name)+'.cas', cloud:'189', dir:dir});
    if(r.ok) okN++; else fails.push((it.info.name||it.name)+':'+(r.msg||'失败'));
  }
  $('poolissuemsg').innerHTML='<span class=good>另存完成:成功 '+okN+' 份 CAS 到 '+esc(dir)+'</span>'
    +(fails.length? '<br><span class=err>失败 '+fails.length+' 份:'+esc(fails.join('; '))+'</span>' : '');
}
async function doPoolRestore(dir){
  $('poolissuemsg').innerHTML='<span class=mut>取用并还原中…</span>';
  const d=await poolIssueItems();
  if(!d.ok){ $('poolissuemsg').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  rememberLastDir('189', dir);
  const items=d.data.items||[];
  let okN=0; const fails=(d.data.failures||[]).map(f=>f.msg);
  for(let i=0;i<items.length;i++){
    const it=items[i];
    $('poolissuemsg').innerHTML='<span class=mut>还原中 '+(i+1)+' / '+items.length+':'+esc(it.info.name||it.name)+'</span>';
    const r=await api('/api/restoreol', {cas_b64:it.b64, cas_name:it.name, target:dir});
    if(!r.ok){ const why=await failReason189(it); fails.push((it.info.name||it.name)+':'+(why||r.msg)); continue; }
    await sleepMs(1500);
    const ex=await api('/api/exists', {path:dir, name:it.info.name});
    if(ex.ok && ex.data.found){
      await api('/api/sidecar', {dir:dir, video_name:it.info.name, cas_b64:it.b64});
      okN++;
    } else {
      const why=await failReason189(it);
      fails.push((it.info.name||it.name)+':'+(why||'文件不存在于云端,无法秒传'));
    }
  }
  $('poolissuemsg').innerHTML='<span class=good>还原完成:成功 '+okN+' 份到 '+esc(dir)+'(CAS文件已保存至同目录)</span>'
    +(fails.length? '<br><span class=err>失败 '+fails.length+' 份:'+esc(fails.join('; '))+'</span>' : '');
}
async function poolRefreshFollowBtn(){
  const b=$('poolfollowbtn'); if(!b) return;
  const it=poolItems[poolDetailIdx]; if(!it) return;
  const d=await api('/api/pool/strm/follows');
  if(!d.ok) return;
  const on=(d.data||[]).some(x=>String(x.tmdb_id)===String(it.tmdb_id));
  b.textContent=on? '取消追剧' : '追剧';
  b.dataset.on=on? '1':'';
}
async function poolToggleFollow(){
  const it=poolItems[poolDetailIdx]; if(!it) return;
  const b=$('poolfollowbtn');
  const remove=b && b.dataset.on==='1';
  $('poolissuemsg').innerHTML='<span class=mut>'+(remove? '取消追剧中…' : '加入追剧并生成 STRM 中…')+'</span>';
  const d=await api('/api/pool/strm/follow', {action:remove? 'remove':'add',
    tmdb_id:it.tmdb_id, media_type:it.media_type||'',
    title:poolDetailTitle||it.title||'', year:it.year||'', poster:it.poster||''});
  if(d.ok){
    $('poolissuemsg').innerHTML='<span class=good>'+(remove? '已取消追剧'
      : '已加入追剧,共 '+(d.data.episodes??d.data.count)+' 集,生成 '+d.data.count+' 个 STRM,每天自动检查新集')+'</span>';
    poolRefreshFollowBtn(); loadStrmFollows();
  } else $('poolissuemsg').innerHTML='<span class=err>'+esc(d.msg)+'</span>';
}
async function followOpenDetail(i){
  const x=(window._followItems||[])[i]; if(!x) return;
  poolItems=[{tmdb_id:x.tmdb_id,media_type:x.media_type,title:x.title,year:x.year,poster:x.poster}];
  switchTab('pool'); poolOpenDetail(0);
}
async function loadTempStat(){
  const d=await api('/api/pool/strm/tempstat', {});
  const el=$('strmtempstat'); if(!el||!d.ok) return;
  el.textContent='中转目录:'+d.data.count+' 个文件 · 共 '+(d.data.bytes/1073741824).toFixed(2)+' GB';
}
async function loadPlayHistory(){
  const el=$('playhistory'); if(!el) return;
  const d=await api('/api/play/history'); if(!d.ok) return;
  const items=d.data||[];
  el.innerHTML=items.length? items.map(x=>'<div class="row"><span style="cursor:pointer" onclick="openHistoryDetail(\''+esc(x.tmdb_id||'')+'\',\''+esc(x.media_type||'')+'\',\''+esc(x.name)+'\')">'+esc(x.name)+'</span> <span class=mut>'+new Date(x.at*1000).toLocaleString()+'</span> <button class="small grey" onclick="delPlayHistory(\''+esc(x.name)+'\')">删除</button></div>').join('')+'<div class="row"><button class="small grey" onclick="clearPlayHistory()">清空记录</button></div>' : '<div class=mut>暂无播放记录</div>';
}
async function openHistoryDetail(tmdb,type,name){
  if(!tmdb) return;
  poolItems=[{tmdb_id:tmdb,media_type:type,title:name.split('.')[0]}];
  switchTab('pool'); await poolOpenDetail(0);
  const m=name.match(/S(\d+)E(\d+)/i);
  if(m){ const ep=parseInt(m[2]); const el=document.querySelector('[data-ep="'+ep+'"]'); if(el){ el.open=true; el.scrollIntoView({behavior:'smooth',block:'center'}); } }
}
async function playHistoryItem(eid,name){
  if(!eid) return;
  const d=await api('/api/pool/playurl',{entry_id:eid,name:name});
  if(!d.ok) return;
  const u=d.data.url;
  const box=$('playhistorymenu'); if(box) box.innerHTML=' <a href="'+u+'"><button class="small green">浏览器</button></a>'
    +(/iPhone|iPad|iPod|Macintosh/i.test(navigator.userAgent)? ' <a href="infuse://x-callback-url/play?url='+encodeURIComponent(u)+'"><button class="small">Infuse</button></a>' : '')
    +' <a href="'+(/Android/i.test(navigator.userAgent)? 'intent://'+u.replace(/^https?:\/\//,'')+'#Intent;scheme=http;package=org.videolan.vlc;type=video/*;end' : 'vlc://'+u.replace(/^https?:\/\//,''))+'"><button class="small">VLC</button></a>'
    +(/Android/i.test(navigator.userAgent)? ' <a href="intent://'+u.replace(/^https?:\/\//,'')+'#Intent;scheme=http;package=com.mxtech.videoplayer.ad;type=video/*;end"><button class="small">MX Player</button></a>' : '');
}
async function delPlayHistory(name){ await api('/api/play/history/delete',{name:name}); loadPlayHistory(); }
async function clearPlayHistory(){ await api('/api/play/history/delete',{clear:true}); loadPlayHistory(); }
async function loadStrmFollows(){
  loadTempStat(); loadPlayHistory();
  const el=$('strmfollows'); if(!el) return;
  const d=await api('/api/pool/strm/follows');
  if(!d.ok){ el.innerHTML=''; return; }
  const items=d.data||[];
  window._followItems=items;
  el.innerHTML=items.length? '<div id="followgrid">'+items.map((x,i)=>
    '<div style="cursor:pointer" onclick="followOpenDetail('+i+')">'
    +(x.poster? '<img src="'+esc(x.poster)+'" referrerpolicy="no-referrer" loading="lazy" style="width:100%;aspect-ratio:2/3;object-fit:cover;border-radius:6px;background:#ddd" onerror="this.style.display=\'none\'">':'<div style="width:100%;aspect-ratio:2/3;border-radius:6px;background:#ddd"></div>')
    +'<div style="font-size:.85em;margin-top:4px">'+esc(x.title)+'</div>'
    +'<div class=mut style="font-size:.8em">'+(x.pending? '待收录蹲守中' : (x.episodes??x.count)+' 集 · CAS '+(x.cas_done??x.count))+(x.last_play? '<br>上次播放 '+esc(x.last_play):'')+'</div>'
    +'<button class="small grey" onclick="event.stopPropagation();strmUnfollow(\''+esc(String(x.tmdb_id))+'\')">取消追剧</button></div>'
  ).join('')+'</div>' : '<div class=mut>暂无追剧,在共享池详情页点「追剧」加入</div>';
}
async function strmUnfollow(tmdbId){
  await api('/api/pool/strm/follow', {action:'remove', tmdb_id:tmdbId});
  loadStrmFollows(); poolRefreshFollowBtn();
}
async function strmAuditNow(){
  $('strmcheckmsg').innerHTML='<span class=mut>比对中…</span>';
  const d=await api('/api/pool/strm/audit', {});
  $('strmcheckmsg').innerHTML=d.ok
    ? '<span class=good>已比对 '+d.data.checked+' 个 STRM,补漏入队 '+d.data.enqueued+' 份'
      +(d.data.missing_local.length? ',自有 CAS 缺失 '+d.data.missing_local.length+' 份(见 TG 通知)' : '')+'</span>'
    : '<span class=err>'+esc(d.msg)+'</span>';
}
async function strmCheckNow(){
  $('strmcheckmsg').innerHTML='<span class=mut>检查中…</span>';
  const d=await api('/api/pool/strm/check', {});
  if(!d.ok){ $('strmcheckmsg').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  const ups=d.data.updates||[];
  $('strmcheckmsg').innerHTML='<span class=good>检查完成</span>'+(ups.length?
    ups.map(u=>'<br>'+esc(u.title)+':'+u.old+' → '+u.new+' 集,STRM 已更新').join('')
    : '<span class=mut>(无新集)</span>');
  loadStrmFollows();
}
async function strmCleanupNow(){
  $('strmcheckmsg').innerHTML='<span class=mut>清理中…</span>';
  const d=await api('/api/pool/strm/cleanup', {});
  $('strmcheckmsg').innerHTML=d.ok? '<span class=good>已删除 '+d.data.removed+' 个超期文件</span>'
    : '<span class=err>'+esc(d.msg)+'</span>';
}
function revealPoolCard(){
  $('poolcard').style.display='';
  $('poolcard').scrollIntoView({behavior:'smooth'});
}
async function strmClearNow(){
  if(!await askConfirm('清空中转全部文件?已还原的集下次播放会重新还原并消耗配额。')) return;
  $('strmcheckmsg').innerHTML='<span class=mut>清空中…</span>';
  const d=await api('/api/pool/strm/clear', {});
  $('strmcheckmsg').innerHTML=d.ok? '<span class=good>已删除 '+d.data.removed+' 个文件</span>'
    : '<span class=err>'+esc(d.msg)+'</span>';
}
async function poolGenStrm(){
  const it=poolItems[poolDetailIdx]; if(!it) return;
  $('poolissuemsg').innerHTML='<span class=mut>生成 STRM 中…</span>';
  const sel=poolSelected();
  const d=await api('/api/pool/strm', {tmdb_id:it.tmdb_id, media_type:it.media_type||'',
    title:poolDetailTitle||it.title||'', year:it.year||'',
    entry_ids:sel.ids.length? sel.ids:undefined});
  if(d.ok) $('poolissuemsg').innerHTML='<span class=good>已生成 '+d.data.count+' 个 STRM 到 '+esc(d.data.dir)+'</span>';
  else $('poolissuemsg').innerHTML='<span class=err>生成 STRM 失败:'+esc(d.msg)+'</span>';
}
async function regenStrmToken(){
  if(!await askConfirm('重新生成解析令牌后,已生成的 STRM 将失效,需要重新生成。确定吗?')) return;
  const d=await api('/api/settings', {strm_token_regen:true});
  if(d.ok){ $('setmsg').innerHTML='<span class=good>解析令牌已重新生成</span>'; loadSettings(); }
  else $('setmsg').innerHTML='<span class=err>'+esc(d.msg)+'</span>';
}
async function poolIssueSelected(){
  const sel=poolSelected(), ids=sel.ids, names=sel.names;
  if(!ids.length){ alert('请先勾选要取用的源'); return; }
  $('poolissuemsg').innerHTML='<span class=mut>取用中…</span>';
  const d=await api('/api/pool/issue', {entry_ids:ids, names:names});
  if(!d.ok){ $('poolissuemsg').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  let added=0;
  for(const it of (d.data.items||[])){
    if(batchItems.some(b=>b.b64===it.b64)) continue;
    batchItems.push({name:it.name, b64:it.b64, src:'共享池', info:it.info});
    added++;
  }
  const fails=d.data.failures||[];
  $('poolissuemsg').innerHTML='<span class=good>已取用 '+added+' 份 CAS 并推送到还原区</span>'
    +(fails.length? '<br><span class=err>'+fails.length+' 份失败: '
      +fails.map(f=>esc(f.msg)).join('; ')+'</span>' : '');
  if(added){
    renderBatch();
    $('restorebox').style.display='block';
    refreshBtns();
    syncTargetToKinds();
    switchTab('restore');
    window.scrollTo({top:0, behavior:'smooth'});
  }
}
let inboxSaveIdx=-1;
function seedPicker(cloud){
  $('pickercloudtabs').style.display='';
  const roots=tianyiRoots().map((p,j)=>({label: j===0? '☁️ 天翼云盘' : '☁️ 天翼目录', path:p}));
  pickerScope=roots.length? {roots:roots, base:''} : null;
  if(cloud==='139'){
    pickerCloud='139';
    const pid=SETTINGS.last_parent139||'';
    const d0=(SETTINGS.mobile_dirs||[]).find(d=>d.id===pid);
    if(pid) p139Stack=[{id:pid, name:(d0&&d0.name)||SETTINGS.last_parent139_name||'已选目录'}];
    else { const r=pickerRoots139(); p139Stack=r.length? [{id:r[0].id, name:r[0].name}] : []; }
  } else {
    pickerCloud='189';
    const tval=SETTINGS.last_target189||'';
    if(pickerScope){
      const hit=pickerScope.roots.find(r=>tval && (tval===r.path || tval.startsWith(r.path+'/')));
      if(hit){ pickerScope.base=hit.path; pickerPath=tval; }
      else if(pickerScope.roots.length===1){ pickerScope.base=pickerScope.roots[0].path; pickerPath=pickerScope.roots[0].path; }
      else pickerPath='';
    } else pickerPath=tval||'/';
    p139Stack=[];
  }
  $('ph189').style.display=pickerScope? 'none':'';
  $('picker').style.display='flex';
  syncPickerTabs();
  showPickerCloud(pickerCloud);
  if(pickerCloud==='139' && p139Stack.length===1 && p139Stack[0].name.indexOf('/')>=0){
    const pid0=p139Stack[0].id, nm0=p139Stack[0].name;
    seed139Stack(pid0, nm0).then(st=>{ if(st.length>1 && $('picker').style.display!=='none' && pickerCloud==='139'){ p139Stack=st; load139Pane(); } });
  }
}
function openInboxSave(i){
  inboxSaveIdx=i;
  const it=inboxItems[i]; if(!it) return;
  pickerTarget='inboxsave';
  seedPicker(itemCloud(it)==='139'? '139':'189');
}
function openInboxBatchSave(){
  const picked=pickedInbox();
  if(!picked.length){ alert('请先勾选要另存的 CAS'); return; }
  let hasTy=false, hasMb=false;
  for(const it of picked){ const cl=itemCloud(it); if(cl==='189') hasTy=true; else if(cl==='139') hasMb=true; }
  if(hasTy && hasMb){ alert('天翼版与移动版 CAS 不能同时另存,请用「全选天翼」或「全选移动」分开另存'); return; }
  if(hasTy && !cloudOn('189')){ alert('天翼云盘未启用'); return; }
  if(hasMb && !cloudOn('139')){ alert('移动云盘未启用'); return; }
  pickerTarget='inboxbatch';
  seedPicker(hasMb? '139':'189');
}
async function doInboxBatchSave(cloud, target){
  const picked=pickedInbox();
  if(!picked.length) return;
  $('inboxmsg').innerHTML='<span class=mut>正在批量另存,共 '+picked.length+' 份…</span>';
  let okN=0; const fails=[];
  for(const it of picked){
    const body = cloud==='139'? {id:it.id, cloud:'139', parent:target} : {id:it.id, cloud:'189', dir:target};
    const d=await api('/api/inbox/save', body);
    if(d.ok) okN++; else fails.push((it.info.name||it.name)+':'+(d.msg||'失败'));
  }
  $('inboxmsg').innerHTML='<span class=good>批量另存完成:成功 '+okN+' 份</span>'
    +(fails.length? '<br><span class=err>失败 '+fails.length+' 份:'+esc(fails.join(';'))+'</span>' : '');
}
async function doInboxSave(cloud, target){
  const it=inboxItems[inboxSaveIdx]; if(!it) return;
  $('inboxmsg').innerHTML='<span class=mut>正在保存到网盘…</span>';
  const body = cloud==='139'? {id:it.id, cloud:'139', parent:target} : {id:it.id, cloud:'189', dir:target};
  const d=await api('/api/inbox/save', body);
  if(d.ok) $('inboxmsg').innerHTML='<span class=good>已保存:'+esc(d.data.path)+'</span>';
  else $('inboxmsg').innerHTML='<span class=err>保存失败:'+esc(d.msg)+'</span>';
}
function downloadInboxZip(){
  const sel=pickedInbox();
  if(!sel.length){ alert('请先勾选要打包下载的 CAS'); return; }
  saveBlob(makeZip(dedupeNames(sel.map(it=>({name:it.name, bytes:b64ToBytes(it.b64)})))), 'cas-inbox.zip');
}
async function clearInbox(){
  if(!inboxItems.length) return;
  if(!await askConfirm('确定要清空收件箱吗?共 '+inboxItems.length+' 份 CAS 将全部删除,仅删除收件箱中的记录,此操作不可恢复。')) return;
  const d=await api('/api/inbox/delete',{ids:inboxItems.map(x=>x.id)});
  if(d.ok){ $('inboxmsg').innerHTML='<span class=good>收件箱已清空,共删除 '+d.data.deleted+' 份</span>'; loadInbox(); }
  else $('inboxmsg').innerHTML='<span class=err>'+esc(d.msg)+'</span>';
}
async function deleteInboxSel(){
  const picked=pickedInbox();
  if(!picked.length){ alert('请先勾选要删除的 CAS'); return; }
  if(!await askConfirm('删除收件箱中所选 '+picked.length+' 份 CAS?仅删除收件箱中的记录。')) return;
  const d=await api('/api/inbox/delete',{ids:picked.map(x=>x.id)});
  if(d.ok){ $('inboxmsg').innerHTML='<span class=good>已删除 '+d.data.deleted+' 份</span>'; loadInbox(); }
  else $('inboxmsg').innerHTML='<span class=err>'+esc(d.msg)+'</span>';
}
let SETTINGS={tianyi_home:'',mobile_home:''};
const MASK='••••••••';
function secVal(id){ const v=$(id).value; return v===MASK? '' : v.trim(); }
function secValRaw(id){ const v=$(id).value; return v===MASK? '' : v; }
['cfgtoken','cfgauth','cfgpw','cfgpass139','cfgsms','cfgcookies'].forEach(function(id){ const el=$(id); if(el) el.addEventListener('focus', function(){ if(el.value===MASK) el.select(); }); });
async function relogin139(){
  $('reloginmsg').textContent='先保存设置...';
  await saveSettings();
  $('reloginmsg').textContent='刷新/登录中...';
  const d = await api('/api/m139/relogin',{});
  $('reloginmsg').innerHTML = d.ok? '<span class=good>'+esc(d.data.msg)+'</span>' : '<span class=err>'+esc(d.msg)+'</span>';
  loadSettings(); status();
}
let lastDirApplied=false;
function applyLastDir(){
  if($('target189').value) return;
  if(SETTINGS.last_cloud==='139' && SETTINGS.last_parent139){
    $('parent139').value=SETTINGS.last_parent139;
    picked139Path=SETTINGS.last_parent139_name||'';
    $('target189').value='移动云盘:'+(SETTINGS.last_parent139_name||SETTINGS.last_parent139);
  } else if(SETTINGS.last_target189){
    $('target189').value=SETTINGS.last_target189;
  }
}
function syncTargetToKinds(){
  const s=checkedKinds(); if(!s.size) return;
  const canTy=s.has('189')||s.has('both'), canMb=s.has('139')||s.has('both');
  if(canMb && !canTy){
    if(touched139) return;
    const dirs=SETTINGS.mobile_dirs||[];
    const pid=SETTINGS.last_parent139 || (dirs[0]&&dirs[0].id) || SETTINGS.mobile_home_id || '';
    if(!pid){ $('parent139').value=''; picked139Path=''; $('target189').value=''; return; }
    let nm='';
    if(pid===SETTINGS.last_parent139 && SETTINGS.last_parent139_name) nm=SETTINGS.last_parent139_name;
    else { const d0=dirs.find(d=>d.id===pid); nm=d0? (d0.name||pid) : (SETTINGS.mobile_home_name||pid); }
    $('parent139').value=pid; picked139Path=nm; $('target189').value='移动云盘:'+nm;
  } else if(canTy && !canMb){
    if(touched189) return;
    $('parent139').value=''; picked139Path='';
    $('target189').value=SETTINGS.last_target189||'';
  }
}
function rememberLastDir(cloud, value, name){
  if(!value) return;
  const body={cloud:cloud};
  if(cloud==='139'){ body.parent139=value; body.parent139_name=name||''; SETTINGS.last_parent139=value; SETTINGS.last_parent139_name=name||''; }
  else { body.target189=value; SETTINGS.last_target189=value; }
  SETTINGS.last_cloud=cloud;
  api('/api/lastdir', body);
}
async function loadSettings(){
  const d = await api('/api/settings');
  if(!d.ok) return;
  SETTINGS=d.data;
  if(!lastDirApplied){ lastDirApplied=true; applyLastDir(); }
  $('home189').value=SETTINGS.tianyi_home||''; $('cfgaccess').value=SETTINGS.tianyi_access||'openlist';
  $('cfgurl').value=SETTINGS.openlist_url||''; $('cfgphone').value=SETTINGS.cas139_phone||'';
  $('paths189').value=(SETTINGS.tianyi_paths||[]).join('\n');
  $('dirs139').value=SETTINGS.mobile_dirs_text||'';
  $('cfgtoken').value = SETTINGS.openlist_token_set? MASK : '';
  $('cfgsk189').value = SETTINGS.tianyi_session_key_set? MASK : '';
  $('skstate').textContent = SETTINGS.tianyi_session_key_set? '(已设置)' : '(未设置)';
  $('cfgauth').value = SETTINGS.cas139_auth_set? MASK : '';
  $('cfguser').value=SETTINGS.cas139_user||'';
  $('cfgpass139').value = SETTINGS.cas139_pass_set? MASK : '';
  $('cfgcookies').value = SETTINGS.cas139_mail_cookies_set? MASK : '';
  $('cfgsms').value = SETTINGS.cas139_sms_code_set? MASK : '';
  $('passstate').textContent = SETTINGS.cas139_pass_set? '(已设置)' : '(未设置)';
  $('cookstate').textContent = SETTINGS.cas139_mail_cookies_set? '(已设置)' : '(未设置)';
  $('smsstate').textContent = SETTINGS.cas139_sms_code_set? '(已填,下次登录时用)' : '';
  $('cfgpw').value = SETTINGS.web_password_set? MASK : '';
  $('cfgtg').value = SETTINGS.tg_bot_token_set? MASK : '';
  $('tgstate').textContent = SETTINGS.tg_bot_token_set? '(已设置)' : '(未设置)';
  $('cfgtgid').value=SETTINGS.tg_allow_id||'';
  $('cfgen189').checked = SETTINGS.tianyi_enabled!==false;
  $('cfgen139').checked = SETTINGS.mobile_enabled!==false;
  $('cfgpoolurl').value=SETTINGS.pool_base_url||'';
  $('cfgpoolcid').value=SETTINGS.pool_client_id||'';
  $('cfgpooldev').value=SETTINGS.pool_device_name||'';
  $('cfgpooluser').value=SETTINGS.pool_username||'';
  $('cfgpoolpass').placeholder=SETTINGS.pool_password_set?'已保存,留空不改':'网页登录密码';
  $('cfgstrmdir').value=SETTINGS.strm_dir||'';
  $('cfgstrmtemp').value=SETTINGS.strm_temp_dir||'';
  $('cfgstrmbase').value=SETTINGS.strm_base_url||'';
  $('cfgstrmcron').value=SETTINGS.strm_check_cron||'0 4 * * *';
  $('cfgstrmkeep').value=SETTINGS.strm_temp_keep_days||'30';
  $('cfgstrmpfbatch').value=SETTINGS.strm_prefetch_batch||'3';
  if($('cfggenconc')) $('cfggenconc').value=SETTINGS.gen_concurrency||'2';
  $('cfgstrmpfinterval').value=SETTINGS.strm_prefetch_interval||'5';
  $('strmtokenstate').textContent=SETTINGS.strm_token_set? '解析令牌已生成' : '解析令牌未生成(首次生成 STRM 时自动创建)';
  $('tabbtn-pool').style.display = SETTINGS.pool_authorized? '' : 'none';
  $('tabbtn-follows').style.display = SETTINGS.pool_authorized? '' : 'none';
  if(!window._defaultTabDone){ window._defaultTabDone=true;
    if(SETTINGS.pool_authorized) switchTab('pool'); }
  document.querySelectorAll('.poolupbtn').forEach(b=>
    b.style.display = (SETTINGS.pool_authorized && SETTINGS.pool_username)? '' : 'none');
  $('poolcard').style.display =
    (SETTINGS.pool_base_url || SETTINGS.pool_authorized)? '' : 'none';
  $('pooldiscbtn').style.display = SETTINGS.pool_authorized? '' : 'none';
  $('poolstate').textContent = SETTINGS.pool_authorized?
    ('已连接'+(SETTINGS.pool_account? ' · '+SETTINGS.pool_account : '')) : '未连接';
  applyCloudVisibility(); status(); loadStrmFollows();
  $('tokstate').textContent = SETTINGS.openlist_token_set? '(已设置'+(SETTINGS.openlist_token_source? ' · 来自'+SETTINGS.openlist_token_source : '')+')' : '(未设置)';
  $('authstate').textContent = SETTINGS.cas139_auth_set? '(已设置'+(SETTINGS.cas139_auth_expiry? ' · 授权到期 '+SETTINGS.cas139_auth_expiry : '')+')' : '(未设置)';
  loadList();
  $('pwstate').textContent = SETTINGS.web_password_set? '(已设置)' : '(未设置)';
  if($('cfgapitoken')) $('cfgapitoken').value = SETTINGS.api_token || '';
}
async function saveSettings(){
  const body={tianyi_home:$('home189').value.trim(), tianyi_access:$('cfgaccess').value,
    tianyi_paths:$('paths189').value.split('\n').map(s=>s.trim()).filter(Boolean),
    mobile_dirs_text:$('dirs139').value,
    openlist_url:$('cfgurl').value.trim(), openlist_token:secVal('cfgtoken'),
    tianyi_session_key: secVal('cfgsk189'),
    clear_tianyi_session_key:$('cfgskclear').checked,
    cas139_phone:$('cfgphone').value.trim(), cas139_auth:secVal('cfgauth'),
    web_password:secValRaw('cfgpw'), clear_web_password:$('cfgpwclear').checked,
    clear_openlist_token:$('cfgtokclear').checked, clear_cas139_auth:$('cfgauthclear').checked,
    cas139_user:$('cfguser').value.trim(), cas139_pass:secVal('cfgpass139'),
    cas139_mail_cookies:secVal('cfgcookies'), cas139_sms_code:secVal('cfgsms'),
    tg_bot_token:secVal('cfgtg'), clear_tg_bot_token:$('cfgtgclear').checked,
    tg_allow_id:$('cfgtgid').value.trim(),
    tianyi_enabled:$('cfgen189').checked, mobile_enabled:$('cfgen139').checked,
    pool_base_url:$('cfgpoolurl').value.trim(), pool_client_id:$('cfgpoolcid').value.trim(),
    pool_device_name:$('cfgpooldev').value.trim(),
    pool_username:$('cfgpooluser').value.trim(),
    pool_password:$('cfgpoolpass').value,
    strm_dir:$('cfgstrmdir').value.trim(), strm_temp_dir:$('cfgstrmtemp').value.trim(),
    strm_base_url:$('cfgstrmbase').value.trim(),
    strm_check_cron:$('cfgstrmcron').value.trim(),
    strm_temp_keep_days:$('cfgstrmkeep').value.trim(),
    strm_prefetch_batch:$('cfgstrmpfbatch').value.trim(),
    gen_concurrency:$('cfggenconc')?$('cfggenconc').value.trim():'',
    strm_prefetch_interval:$('cfgstrmpfinterval').value.trim(),
    clear_cas139_pass:$('cfgpassclear').checked, clear_cas139_mail_cookies:$('cfgcookclear').checked};
  const d = await api('/api/settings', body);
  $('setmsg').innerHTML = d.ok? '<span class=good>已保存</span>' : '<span class=err>'+esc(d.msg)+'</span>';
  if(d.ok){ $('cfgtoken').value=''; $('cfgauth').value=''; $('cfgpw').value=''; $('cfgpwclear').checked=false; $('cfgtokclear').checked=false; $('cfgsk189').value=''; $('cfgskclear').checked=false; $('cfgauthclear').checked=false; $('cfgpassclear').checked=false; $('cfgcookclear').checked=false; $('cfgtg').value=''; $('cfgtgclear').checked=false; loadSettings(); status(); }
}
function checkedKinds(){
  const s=new Set();
  batchItems.forEach((it,i)=>{ const c=document.querySelector('.itchk[data-i="'+i+'"]');
    if(it.info && (c? c.checked : true)){ const cl=itemCloud(it); if(cl) s.add(cl); } });
  return s;
}
function casWarnFor(cloud){
  let s;
  if(pickerTarget==='inboxsave' && inboxSaveIdx>=0 && inboxItems[inboxSaveIdx]){
    const c=itemCloud(inboxItems[inboxSaveIdx]);
    s=new Set(c? [c] : []);
  } else if(pickerTarget==='inboxbatch'){
    s=new Set();
    for(const it of pickedInbox()){ const c=itemCloud(it); if(c) s.add(c); }
  } else if(pickerTarget==='genbatch'){
    s=new Set(['both']);
  } else if(pickerTarget==='poolsave'||pickerTarget==='poolrestore'){
    s=new Set(['189']);
  } else s=checkedKinds();
  if(!s.size) return '';
  if(cloud==='139' && !s.has('139') && !s.has('both')) return '所选 cas 为天翼版,仅可还原到天翼云盘';
  if(cloud==='189' && !s.has('189') && !s.has('both')) return '所选 cas 为移动版,仅可还原到移动云盘';
  return '';
}
let pickerCloud='189', p139Stack=[], p139Items=[], picked139Path='';
function tianyiRoots(){
  const roots=[];
  if(SETTINGS.tianyi_home) roots.push(SETTINGS.tianyi_home);
  for(const x of (SETTINGS.tianyi_paths||[])){ if(x && roots.indexOf(x)<0) roots.push(x); }
  if(roots.indexOf('/')>=0) return ['/'];
  return roots;
}
function pickerRoots139(){
  const roots=[];
  for(const d of (SETTINGS.mobile_dirs||[])) roots.push({id:d.id, name:d.name||d.id});
  if(!roots.length && SETTINGS.mobile_home_id)
    roots.push({id:SETTINGS.mobile_home_id, name:SETTINGS.mobile_home_name||'主目录'});
  return roots;
}
async function seed139Stack(pid, fullName){
  // 已选目录只存了叶子 id 与完整路径名,上级目录的 id 无从得知;
  // 从命中的已配置根目录起按路径段逐层列目录,重建完整的层级栈,上级/面包屑才能用。
  const single=[{id:pid, name:fullName}];
  const roots=pickerRoots139();
  if(roots.some(r=>r.id===pid)) return single;
  let root=null, rest=[];
  for(const r of roots){
    if(fullName===r.name) return single;
    if(r.name && fullName.startsWith(r.name+'/')){ root=r; rest=fullName.slice(r.name.length+1).split('/').filter(Boolean); break; }
  }
  if(!root){
    const segs=String(fullName||'').split('/').filter(Boolean);
    if(segs.length<2) return single;
    root=roots.find(r=>r.name===segs[0]);
    if(!root) return single;
    rest=segs.slice(1);
  }
  const stack=[{id:root.id, name:root.name}];
  for(const seg of rest){
    const cur=stack[stack.length-1];
    const d=await api('/api/m139/list',{parent:cur.id});
    if(!d.ok) return single;
    const child=(d.data.items||[]).find(e=>e.is_dir && e.name===seg);
    if(!child) return single;
    stack.push({id:child.id, name:child.name});
  }
  return stack[stack.length-1].id===pid? stack : single;
}
function togglePicker(targetId){
  if(targetId) pickerTarget=targetId;
  const p=$('picker'); const show=p.style.display==='none';
  if(show){
    const settingsCtx = !(pickerTarget==='target189' || pickerTarget==='scanpath');
    $('pickercloudtabs').style.display = settingsCtx? 'none':'';
    pickerScope=null;
    if(settingsCtx){
      pickerCloud='189';
      if(pickerTarget.indexOf('append:')!==0) pickerPath = ($(pickerTarget).value||'').trim() || '/';
    } else {
      const roots = tianyiRoots().map((p,i)=>({label: i===0? '☁️ 天翼云盘' : '☁️ 天翼目录', path:p}));
      pickerScope = roots.length? {roots:roots, base:''} : null;
      const isRestore = pickerTarget==='target189';
      const tval = (isRestore? ($('target189').value||'') : ($('scanpath').value||'')).trim();
      const pid = isRestore? ($('parent139').value||'').trim() : (scan139? scan139.id : '');
      if(pid){
        pickerCloud='139';
        let nm='';
        const d0=(SETTINGS.mobile_dirs||[]).find(d=>d.id===pid);
        if(d0) nm=d0.name||pid;
        else if(SETTINGS.mobile_home_id===pid) nm=SETTINGS.mobile_home_name||pid;
        else if(isRestore) nm=picked139Path||'已选目录';
        else nm=(scan139&&scan139.name)||'已选目录';
        p139Stack=[{id:pid, name:nm}];
      } else if(tval && !tval.startsWith('移动云盘:')){
        pickerCloud='189';
        if(pickerScope){
          const hit=pickerScope.roots.find(r=>tval===r.path || tval.startsWith(r.path+'/'));
          pickerScope.base = hit? hit.path : tval;
        }
        pickerPath=tval;
        p139Stack=[];
      } else {
        pickerCloud='189';
        if(pickerScope){
          if(pickerScope.roots.length===1){ pickerScope.base=pickerScope.roots[0].path; pickerPath=pickerScope.roots[0].path; }
          else pickerPath='';
        } else pickerPath='/';
        p139Stack=[];
      }
    }
    $('ph189').style.display = pickerScope? 'none':'';
    syncPickerTabs();
    showPickerCloud(pickerCloud);
    if(pickerCloud==='139' && p139Stack.length===1 && p139Stack[0].name.indexOf('/')>=0){
      const pid0=p139Stack[0].id, nm0=p139Stack[0].name;
      seed139Stack(pid0, nm0).then(st=>{ if(st.length>1 && $('picker').style.display!=='none' && pickerCloud==='139'){ p139Stack=st; load139Pane(); } });
    }
  }
  p.style.display=show?'flex':'none';
}
function syncPickerTabs(){
  const gated = pickerTarget==='target189'||pickerTarget==='scanpath'||pickerTarget==='inboxsave'||pickerTarget==='inboxbatch'||pickerTarget==='genbatch'||pickerTarget==='poolsave'||pickerTarget==='poolrestore';
  $('ptab189').style.display = (gated && !cloudOn('189'))? 'none':'';
  $('ptab139').style.display = (gated && !cloudOn('139'))? 'none':'';
}
function showPickerCloud(c){
  if((pickerTarget==='target189'||pickerTarget==='scanpath'||pickerTarget==='inboxsave'||pickerTarget==='inboxbatch'||pickerTarget==='genbatch'||pickerTarget==='poolsave'||pickerTarget==='poolrestore') && !cloudOn(c)) c = c==='189'? '139':'189';
  let w=(pickerTarget==='target189'||pickerTarget==='inboxsave'||pickerTarget==='inboxbatch'||pickerTarget==='poolsave'||pickerTarget==='poolrestore')? casWarnFor(c) : '';
  if(w && (pickerTarget==='target189'||pickerTarget==='inboxsave'||pickerTarget==='inboxbatch'||pickerTarget==='poolsave'||pickerTarget==='poolrestore')){
    const other=c==='139'? '189':'139';
    if(!casWarnFor(other)){ alert('⚠ '+w); c=other; w=''; }
  }
  const el=$(c==='139'? 'warn139':'warn189');
  if(el){ el.textContent = w? '⚠ '+w : ''; el.style.display = w? 'block' : 'none'; }
  pickerCloud=c;
  $('ptab189').classList.toggle('on', c==='189');
  $('ptab139').classList.toggle('on', c==='139');
  $('pane189').style.display = c==='189'? 'block':'none';
  $('pane139').style.display = c==='139'? 'block':'none';
  if(c==='189') loadPicker(); else load139Pane();
}
function pickerEnterRoot(i){ const r=pickerScope.roots[i]; pickerScope.base=r.path; pickerPath=r.path; $('pickerfilter').value=''; loadPicker(); }
function pickerToChoice(){ if(pickerScope && pickerScope.roots.length>1){ pickerScope.base=''; pickerPath=''; loadPicker(); } }
let pickerDirs=[];
async function loadPicker(){
  renderCrumbs();
  if(pickerScope && !pickerScope.base){
    $('pickerlist').innerHTML = pickerScope.roots.map((r,i)=>'<div class="row dirrow" onclick="pickerEnterRoot('+i+')"><span>📁</span><span class="grow">'+esc(r.label)+'<br><span class="mut">'+esc(r.path)+'</span></span></div>').join('');
    return;
  }
  $('pickerlist').innerHTML='<div class="mut" style="padding:8px 2px">加载中…</div>';
  const d = await api('/api/list?path='+encodeURIComponent(pickerPath));
  if(!d.ok){ $('pickerlist').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  pickerDirs = d.data.entries.filter(e=>e.is_dir);
  renderPicker();
}
function renderCrumbs(){
  if(pickerScope){
    if(!pickerScope.base){ $('crumbs').innerHTML='<span class="crumb">先选一个云盘挂载目录</span>'; return; }
    const base=pickerScope.base;
    const root=pickerScope.roots.find(r=>r.path===base);
    let h=(pickerScope.roots.length>1? '<span class="crumb" onclick="pickerToChoice()">⇄ 全部目录</span> <span class="mut">›</span> ' : '')
      +'<span class="crumb" onclick="pickerGo(\''+esc(base)+'\')">'+esc(root? root.label : '挂载目录')+'</span>';
    const baseParts = base==='/'? [] : base.split('/').filter(Boolean);
    const allParts = pickerPath.split('/').filter(Boolean);
    let acc = base==='/'? '' : base;
    for(let k=baseParts.length;k<allParts.length;k++){ acc+='/'+allParts[k]; h+=' <span class="mut">›</span> <span class="crumb" onclick="pickerGo(\''+esc(acc)+'\')">'+esc(allParts[k])+'</span>'; }
    $('crumbs').innerHTML=h;
    return;
  }
  const parts = pickerPath==='/'? [] : pickerPath.split('/').filter(Boolean);
  let html='<span class="crumb" onclick="pickerGo(\'/\')">根目录</span>';
  let acc='';
  for(const p of parts){ acc+='/'+p; html+=' <span class="mut">›</span> <span class="crumb" onclick="pickerGo(\''+esc(acc)+'\')">'+esc(p)+'</span>'; }
  $('crumbs').innerHTML=html;
}
function renderPicker(){
  const q=(($('pickerfilter').value)||'').trim().toLowerCase();
  const items=pickerDirs.filter(e=>!q||e.name.toLowerCase().includes(q));
  $('pickerlist').innerHTML = items.length? items.map(e=>{
    const p=(pickerPath==='/'?'':pickerPath)+'/'+e.name;
    return '<div class="row dirrow" onclick="pickerEnter(\''+esc(p)+'\')"><span>📁</span><span class="grow">'+esc(e.name)+'</span>'+
      '<button class="small green" onclick="event.stopPropagation();pickerPick(\''+esc(p)+'\')">选这个</button></div>';
  }).join('') : '<div class="mut" style="padding:8px 2px">'+(q?'没有匹配的文件夹':'当前层级无子文件夹,可点「✔ 用当前目录」确认')+'</div>';
}
function pickerGo(p){
  if(pickerScope && pickerScope.base){
    const b=pickerScope.base;
    if(b!=='/' && !(p===b || p.startsWith(b+'/'))) p=b;
  }
  pickerPath=p; $('pickerfilter').value=''; loadPicker();
}
function pickerEnter(p){ pickerGo(p); }
function pickerUp(){
  if(pickerScope && pickerScope.base && pickerPath===pickerScope.base){ if(pickerScope.roots.length>1) pickerToChoice(); return; }
  if(pickerPath && pickerPath!=='/') pickerGo(pickerPath.split('/').slice(0,-1).join('/')||'/');
}
function pickerHome(which){ const v=SETTINGS.tianyi_home; if(v){ pickerGo(v); } else alert('未设置挂载目录,请先在「设置」页配置'); }
function pickerPick(p){
  if(pickerTarget==='inboxsave'){ $('picker').style.display='none'; doInboxSave('189', p); return; }
  if(pickerTarget==='inboxbatch'){ $('picker').style.display='none'; doInboxBatchSave('189', p); return; }
  if(pickerTarget==='genbatch'){ $('picker').style.display='none'; doGenBatchSave('189', p); return; }
  if(pickerTarget==='poolsave'){ $('picker').style.display='none'; doPoolSave(p); return; }
  if(pickerTarget==='poolrestore'){ $('picker').style.display='none'; doPoolRestore(p); return; }
  if(pickerTarget.indexOf('append:')===0){
    const ta=$(pickerTarget.slice(7));
    const lines=ta.value.split('\n').map(s=>s.trim()).filter(Boolean);
    if(lines.indexOf(p)<0) lines.push(p);
    ta.value=lines.join('\n');
  } else { $(pickerTarget).value=p; if(pickerTarget==='scanpath'){ scanSrc='ol'; scan139=null; } }
  if(pickerTarget==='target189'){ touched189=true; rememberLastDir('189', p); }
  $('picker').style.display='none';
}
function p139CurName(){ return p139Stack.map(c=>c.name).join('/'); }
function render139Crumbs(){
  const cr=$('p139crumbs');
  if(!p139Stack.length){ cr.innerHTML='<span class="crumb">移动云盘目录</span>'; return; }
  let h=(pickerRoots139().length>1? '<span class="crumb" onclick="p139ToRoots()">⇄ 全部目录</span> <span class="mut">›</span> ' : '');
  p139Stack.forEach((c,i)=>{ if(i) h+=' <span class="mut">›</span> '; h+='<span class="crumb" onclick="p139GoLevel('+i+')">'+esc(c.name)+'</span>'; });
  cr.innerHTML=h;
}
function p139ToRoots(){ p139Stack=[]; $('p139filter').value=''; load139Pane(); }
function p139GoLevel(i){ p139Stack=p139Stack.slice(0,i+1); $('p139filter').value=''; load139Pane(); }
async function load139Pane(){
  render139Crumbs();
  const box=$('p139list');
  if(!p139Stack.length){
    box.innerHTML = pickerRoots139().map((r,i)=>'<div class="row dirrow" onclick="p139EnterRoot('+i+')"><span>📁</span><span class="grow">'+esc(r.name)+'</span></div>').join('')
      || '<div class="mut" style="padding:8px 2px">未配置目录(设置页「移动云盘目录」)</div>';
    return;
  }
  box.innerHTML='<div class="mut" style="padding:8px 2px">加载中…</div>';
  const cur=p139Stack[p139Stack.length-1];
  const d = await api('/api/m139/list',{parent:cur.id});
  if(!d.ok){ box.innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  p139Items=d.data.items.filter(e=>e.is_dir);
  render139Picker();
}
function render139Picker(){
  const box=$('p139list'); if(!box || !p139Stack.length) return;
  const q=(($('p139filter').value)||'').trim().toLowerCase();
  const vis=p139Items.map((e,i)=>({e:e,i:i})).filter(x=>!q||x.e.name.toLowerCase().includes(q));
  box.innerHTML = vis.length? vis.map(x=>'<div class="row dirrow" onclick="p139Down('+x.i+')"><span>📁</span><span class="grow">'+esc(x.e.name)+'</span>'
      +'<button class="small green" onclick="event.stopPropagation();p139Pick('+x.i+')">选这个</button></div>').join('')
    : '<div class="mut" style="padding:8px 2px">'+(q?'没有匹配的文件夹':'当前层级无子文件夹,可点「✔ 用当前目录」确认')+'</div>';
}
function p139Pick(i){
  const e=p139Items[i];
  p139Stack.push({id:e.id, name:e.name});
  pickerUse();
}
function p139EnterRoot(i){ const r=pickerRoots139()[i]; p139Stack=[{id:r.id,name:r.name}]; $('p139filter').value=''; load139Pane(); }
function p139Down(i){ const e=p139Items[i]; p139Stack.push({id:e.id,name:e.name}); $('p139filter').value=''; load139Pane(); }
function p139Up(){ p139Stack.pop(); load139Pane(); }
async function p139SaveDir(){
  if(!p139Stack.length){ alert('请先进入一个目录'); return; }
  const cur=p139Stack[p139Stack.length-1];
  const dirs=(SETTINGS.mobile_dirs||[]).slice();
  if(dirs.some(d=>d.id===cur.id)){ alert('这个目录已在设置里'); return; }
  dirs.push({name:p139CurName(), id:cur.id});
  const d = await api('/api/settings',{mobile_dirs_text:dirs.map(x=>(x.name? x.name+' = ':'')+x.id).join('\n')});
  if(d.ok){ SETTINGS.mobile_dirs=dirs; const el=$('dirs139'); if(el) el.value=dirs.map(x=>(x.name? x.name+' = ':'')+x.id).join('\n'); alert('已存到设置「移动云盘目录」'); }
  else alert(d.msg);
}
async function mkdirHere(cloud){
  let name = prompt('新目录名');
  if(name===null) return;
  name = name.trim();
  if(!name || name.includes('/')){ alert('目录名不能为空,也不能带 /'); return; }
  if(cloud==='189'){
    if(pickerScope && !pickerScope.base){ alert('请先进入一个挂载目录'); return; }
    const p = (pickerPath==='/'?'':pickerPath)+'/'+name;
    const d = await api('/api/mkdir',{path:p});
    if(d.ok) loadPicker(); else alert(d.msg);
  } else {
    if(!p139Stack.length){ alert('先进入一个目录'); return; }
    const cur=p139Stack[p139Stack.length-1];
    const d = await api('/api/m139/mkdir',{parent:cur.id, name:name});
    if(d.ok) load139Pane(); else alert(d.msg);
  }
}
function pickerUse(){
  if(pickerCloud==='139'){
    if(!p139Stack.length){ alert('先进入一个目录'); return; }
    const cur=p139Stack[p139Stack.length-1];
    const nm=p139CurName();
    if(pickerTarget==='inboxsave'){ $('picker').style.display='none'; doInboxSave('139', cur.id); return; }
    if(pickerTarget==='inboxbatch'){ $('picker').style.display='none'; doInboxBatchSave('139', cur.id); return; }
    if(pickerTarget==='genbatch'){ $('picker').style.display='none'; doGenBatchSave('139', cur.id); return; }
    if(pickerTarget==='target189'){ $('parent139').value=cur.id; picked139Path=nm; $('target189').value='移动云盘:'+nm; touched139=true; rememberLastDir('139', cur.id, nm); }
    else if(pickerTarget==='scanpath'){ scan139={id:cur.id,name:nm}; scanSrc='139'; $('scanpath').value='移动云盘:'+nm; }
    $('picker').style.display='none';
    return;
  }
  if(pickerScope && !pickerScope.base){ alert('先进入一个挂载目录,再点「用当前目录」'); return; }
  pickerPick(pickerPath);
  if(pickerTarget==='target189'){ $('parent139').value=''; picked139Path=''; }
}
const sleepMs=ms=>new Promise(r=>setTimeout(r,ms));
function cloudPathSet(which){
  const list = (which==='189'? SETTINGS.tianyi_paths : SETTINGS.mobile_paths) || [];
  const home = which==='189'? SETTINGS.tianyi_home : SETTINGS.mobile_home;
  const set = list.slice();
  if(home && set.indexOf(home)<0) set.push(home);
  return set;
}
function inCloud(target, which){
  const set = cloudPathSet(which);
  if(!set.length) return null;
  const t = (target||'/').replace(/\/+$/,'') || '/';
  return set.some(p=>{ const q=(p||'/').replace(/\/+$/,'') || '/'; return q==='/' || t===q || t.indexOf(q+'/')===0; });
}
function kindsOf(items, sel){
  const s=new Set();
  items.forEach((it,i)=>{ if(it.info && sel(i)){ const c=itemCloud(it); if(c) s.add(c); } });
  return s;
}
function applyBtns(ty, mb, s){
  if(ty) ty.disabled = !(s.has('189')||s.has('both'));
  if(mb) mb.disabled = !(s.has('139')||s.has('both'));
}
function refreshBtns(){
  if(isMixed()){
    let hasTy=false, hasMb=false;
    batchItems.forEach((it,i)=>{ const c=document.querySelector('.itchk[data-i="'+i+'"]'); if(!it.info || !(c? c.checked : true)) return; const cl=itemCloud(it); if(cl==='189') hasTy=true; else if(cl==='139') hasMb=true; });
    if($('btnTy')) $('btnTy').disabled=hasMb;
    if($('btnMb')) $('btnMb').disabled=hasTy;
    return;
  }
  applyBtns($('btnTy'), $('btnMb'), kindsOf(batchItems, i=>{ const c=document.querySelector('.itchk[data-i="'+i+'"]'); return c? c.checked : true; }));
}
function itemCloud(it){
  const k=(it.info&&it.info.kind)||'';
  if(k.indexOf('both')===0) return 'both';
  if(k.indexOf('tianyi')===0) return '189';
  if(k.indexOf('mobile')===0) return '139';
  return '';
}
async function failReason189(it){
  // 天翼还原失败后,用网页版接口向 189 查具体原因;查不到返回空串
  const c=itemCloud(it);
  if(c!=='189' && c!=='both') return '';
  try{
    const d=await api('/api/check189',{cas_b64:it.b64});
    if(!d.ok) return '';
    if(d.data.state==='missing') return '文件不存在于天翼云端,无法秒传';
    if(d.data.state==='error') return '秒传被拒绝:'+d.data.msg;
    if(d.data.state==='ok') return '云端存在该文件,但本次秒传未成功';
  }catch(e){}
  return '';
}
async function restoreCore(to, items, setStatus){
  const url = to==='mobile'? '/api/restore139' : (to==='openlist'? '/api/restoreol' : '/api/restore189');
  let target = $('target189').value.trim();
  if(to!=='mobile' && target.startsWith('移动云盘:')) target = SETTINGS.tianyi_home || '/';
  const dirs139 = SETTINGS.mobile_dirs||[];
  const directHome139 = (to==='mobile' && !$('parent139').value.trim())? ((dirs139[0]&&dirs139[0].id) || SETTINGS.mobile_home_id || '') : '';
  if(to!=='mobile' && !target) target = SETTINGS.tianyi_home || '/';
  {
    const warns=[];
    for(const it of items){
      if(!it.info || it._skip) continue;
      const c=itemCloud(it);
      if(to==='mobile'){
        // 移动走直连选目录,不做 OpenList 路径校验
      } else if(to==='tianyi'){
        if(inCloud(target,'189')===false) warns.push('《'+it.info.name+'》要还原到天翼,但目标目录 '+target+' 不在设置的天翼云盘路径下');
      } else if(c==='189'){
        if(inCloud(target,'189')===false) warns.push('《'+it.info.name+'》是天翼 cas,目标目录 '+target+' 不在设置的天翼云盘路径下');
      } else if(c==='139'){
        if(inCloud(target,'139')===false) warns.push('《'+it.info.name+'》是移动 cas,目标目录 '+target+' 不在设置的移动云盘路径下');
      } else if(c==='both'){
        if(inCloud(target,'189')===false && inCloud(target,'139')===false) warns.push('《'+it.info.name+'》是双填 cas,目标目录 '+target+' 既不在天翼也不在移动云盘路径下');
      }
    }
    if(warns.length){
      const shown = warns.slice(0,5).join('\n') + (warns.length>5? '\n…等共 '+warns.length+' 条' : '');
      if(!confirm('⚠ 目录可能选错了:\n\n'+shown+'\n\n仍要继续还原吗？')) return null;
    }
  }
  if(to==='mobile'){
    const pid=$('parent139').value||directHome139;
    if(pid){ const nm=picked139Path || ((dirs139.find(d=>d.id===pid)||{}).name) || ''; rememberLastDir('139', pid, nm); }
  } else {
    rememberLastDir('189', target);
  }
  let okN=0, badN=0;
  for(let i=0;i<items.length;i++){
    const it=items[i];
    if(!it.info){ badN++; continue; }
    if(it._skip){ continue; }
    setStatus(i,'还原中…','mut');
    const body = to==='mobile'? {cas_b64:it.b64,parent:$('parent139').value||directHome139||'',sidecar:!!$('sidecar').checked}
                              : {cas_b64:it.b64,cas_name:it.name,target:target};
    const d = await api(url,body);
    if(!d.ok){ let m2=d.msg; const why=await failReason189(it); if(why) m2=why; setStatus(i,'✗ '+m2,'err'); badN++; continue; }
    if(to==='mobile'){
      setStatus(i,'✓ '+(d.msg||'已还原'),'good'); okN++; continue;
    }
    await sleepMs(1500);
    const ex = await api('/api/exists',{path:target,name:it.info.name});
    if(ex.ok && ex.data.found){
      let note='✓ 已确认文件在 '+target;
      if($('sidecar').checked){
        const sc = await api('/api/sidecar',{dir:target,video_name:it.info.name,cas_b64:it.b64});
        note += sc.ok? '(CAS文件已保存至同目录)' : '(CAS文件保存至同目录失败: '+sc.msg+')';
      }
      setStatus(i,note,'good'); okN++;
    }
    else { const why=await failReason189(it); setStatus(i,'✗ '+(why||'文件不存在于云端,无法秒传'),'err'); badN++; }
  }
  return {okN:okN, badN:badN, target:target};
}
async function doRestore(to){
  if(!batchItems.length){ alert('先解析 cas'); return; }
  batchItems.forEach((it,i)=>{ const c=document.querySelector('.itchk[data-i="'+i+'"]'); it._skip = c? !c.checked : false; });
  let gTy=false, gMb=false;
  batchItems.forEach(it=>{ if(it._skip||!it.info) return; const cl=itemCloud(it); if(cl==='189') gTy=true; else if(cl==='139') gMb=true; });
  if(gTy&&gMb){ alert('天翼版与移动版 CAS 不能同时还原,请用「全选天翼」或「全选移动」分开还原'); return; }
  const r = await restoreCore(to, batchItems, setSt);
  if(!r){ $('restoremsg').innerHTML='已取消还原'; return; }
  $('restoremsg').innerHTML='批量还原完成: 确认成功 '+r.okN+' · 未确认/失败 '+r.badN+'(目标目录: '+esc(r.target)+')';
}
let browseSrc='ol';
let m139Stack=[], m139Items=[], genSel139=new Set();
function setBrowseSrc(s){
  if(s==='ol' && !cloudOn('189')) s='139';
  if(s==='139' && !cloudOn('139')) s='ol';
  browseSrc=s;
  $('olbrowse').style.display = s==='ol'? '' : 'none';
  $('m139browse').style.display = s==='139'? '' : 'none';
  if(s==='139') loadM139();
}
function renderM139Crumbs(){
  const el=$('m139crumbs');
  if(!m139Stack.length){ el.innerHTML='<span class="crumb">移动云盘目录</span>'; return; }
  let h=(pickerRoots139().length>1? '<span class="crumb" onclick="m139Roots()">⇄ 全部目录</span> <span class="mut">›</span> ' : '');
  m139Stack.forEach((c,i)=>{ if(i) h+=' <span class="mut">›</span> '; h+='<span class="crumb" onclick="m139Up('+i+')">'+esc(c.name)+'</span>'; });
  el.innerHTML=h;
}
async function loadM139(){
  const roots=pickerRoots139();
  if(!m139Stack.length && roots.length===1) m139Stack=[{id:roots[0].id, name:roots[0].name}];
  renderM139Crumbs();
  if(!m139Stack.length){
    $('m139entries').innerHTML = roots.length? roots.map((r,i)=>'<div class="row dirrow" onclick="m139EnterRoot('+i+')"><span>📁</span><span class="grow">'+esc(r.name)+'</span></div>').join('')
      : '<span class=mut>未配置目录(设置页「移动云盘目录」)</span>';
    return;
  }
  const cur=m139Stack[m139Stack.length-1];
  $('m139entries').innerHTML='<span class=mut>加载中...</span>';
  const d = await api('/api/m139/list',{parent:cur.id});
  if(!d.ok){ $('m139entries').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  m139Items=d.data.items;
  renderM139Entries();
}
function renderM139Entries(){
  const q=(($('genfilter139').value)||'').trim().toLowerCase();
  const vis=m139Items.map((e,i)=>({e:e,i:i})).filter(x=>!q||x.e.name.toLowerCase().includes(q));
  $('m139entries').innerHTML = vis.length? vis.map(x=> x.e.is_dir
    ? '<div class="row dirrow" onclick="m139Down('+x.i+')"><span>📁</span><span class="grow">'+esc(x.e.name)+'</span></div>'
    : (x.e.name.toLowerCase().endsWith('.cas')
      ? '<div class=row><span class=grow>📄 '+esc(x.e.name)+'<br><span class=mut>'+fmtSize(x.e.size)+'</span></span></div>'
      : '<div class=row><input type="checkbox" style="width:auto" onchange="genChk139Change(this,'+x.i+')"'+(genSel139.has(x.e.id)?' checked':'')+'><span class=grow>📄 '+esc(x.e.name)+'<br><span class=mut>'+fmtSize(x.e.size)+'</span></span><button class="small" onclick="genCas139('+x.i+')">生成 CAS</button></div>')
  ).join('') : '<span class=mut>'+(q?'没有匹配的文件或文件夹':'当前目录为空')+'</span>';
  updateGenBatchBtn139();
}
function m139EnterRoot(i){ const r=pickerRoots139()[i]; m139Stack=[{id:r.id,name:r.name}]; genSel139.clear(); $('genfilter139').value=''; loadM139(); }
function m139Roots(){ m139Stack=[]; genSel139.clear(); $('genfilter139').value=''; loadM139(); }
function m139UpBtn(){ if(m139Stack.length>1){ genSel139.clear(); m139Stack.pop(); $('genfilter139').value=''; loadM139(); } else if(m139Stack.length===1){ m139Roots(); } }
function m139Down(i){ const e=m139Items[i]; m139Stack.push({id:e.id,name:e.name}); genSel139.clear(); $('genfilter139').value=''; loadM139(); }
function m139Up(i){ m139Stack=m139Stack.slice(0,i+1); genSel139.clear(); $('genfilter139').value=''; loadM139(); }
async function genCas139(i){
  const e=m139Items[i];
  const cur=m139Stack[m139Stack.length-1];
  let up=$('upback139').checked, ow=false;
  if(up && m139Items.some(x=>!x.is_dir && x.name===e.name+'.cas')){
    if(confirm('源目录已有 '+e.name+'.cas,覆盖保存新 cas?\n确定=覆盖;取消=只生成、不上传回目录')) ow=true;
    else up=false;
  }
  const d = await api('/api/m139/gen',{file_id:e.id,name:e.name,size:e.size,
    parent:cur? cur.id : '/', upload_back:up, overwrite:ow,
    path:m139Stack.map(c=>c.name).join('/')+'/'+e.name});
  if(d.ok){ alert('已开始生成,进度见「任务」区'); loadJobs(); } else alert(d.msg);
}
function genChk139Change(cb,i){ const e=m139Items[i]; if(cb.checked) genSel139.add(e.id); else genSel139.delete(e.id); updateGenBatchBtn139(); }
function updateGenBatchBtn139(){ const b=$('genbatchbtn139'); if(b) b.textContent='批量生成 CAS'+(genSel139.size? ' ('+genSel139.size+')' : ''); }
function genCheckAll139(v){
  const q=(($('genfilter139').value)||'').trim().toLowerCase();
  m139Items.forEach(e=>{
    if(e.is_dir || e.name.toLowerCase().endsWith('.cas')) return;
    if(q && !e.name.toLowerCase().includes(q)) return;
    if(v) genSel139.add(e.id); else genSel139.delete(e.id);
  });
  renderM139Entries();
}
async function batchGen139(uploadPool){
  const cur=m139Stack[m139Stack.length-1];
  if(!cur){ alert('请先进入一个目录'); return; }
  const files=m139Items.filter(e=>!e.is_dir && genSel139.has(e.id));
  if(!files.length){ alert('请先勾选要生成 CAS 的文件'); return; }
  let up=$('upback139').checked, ow=true;
  const withCas=files.filter(e=>m139Items.some(x=>!x.is_dir && x.name===e.name+'.cas'));
  if(up && withCas.length){
    ow=confirm('所选 '+files.length+' 个文件中有 '+withCas.length+' 个已有同名 .cas。\n确定=覆盖保存;取消=这 '+withCas.length+' 个只生成、不保存至同目录');
  }
  let n=0;
  for(const e of files){
    const keep = up && (ow || !withCas.includes(e));
    const d=await api('/api/m139/gen',{file_id:e.id, name:e.name, size:e.size,
      parent:cur.id, upload_back:keep, overwrite:keep && ow, upload_pool:!!uploadPool,
      path:m139Stack.map(c=>c.name).join('/')+'/'+e.name});
    if(d.ok) n++;
  }
  genSel139.clear(); renderM139Entries();
  alert('已开始批量生成 '+n+' 个任务,进度见「任务」区');
  loadJobs();
}
let genRoot=null, curEntries=[], genSel=new Set();
function renderGenCrumbs(){
  const el=$('curpath');
  if(genRoot===null){ el.innerHTML='<span class="crumb">天翼挂载目录</span>'; return; }
  const roots=tianyiRoots();
  const label = genRoot===roots[0]? '☁️ 天翼云盘' : '☁️ 天翼目录';
  let h=(roots.length>1? '<span class="crumb" onclick="genToRoots()">⇄ 全部目录</span> <span class="mut">›</span> ' : '')
    +'<span class="crumb" onclick="genGoPath(\''+esc(genRoot)+'\')">'+esc(label)+'</span>';
  const baseParts = genRoot==='/'? [] : genRoot.split('/').filter(Boolean);
  const allParts = curPath.split('/').filter(Boolean);
  let acc = genRoot==='/'? '' : genRoot;
  for(let k=baseParts.length;k<allParts.length;k++){ acc+='/'+allParts[k]; h+=' <span class="mut">›</span> <span class="crumb" onclick="genGoPath(\''+esc(acc)+'\')">'+esc(allParts[k])+'</span>'; }
  el.innerHTML=h;
}
function genToRoots(){ genRoot=null; curPath=''; genSel.clear(); $('genfilter').value=''; loadList(); }
function genGoPath(p){ curPath=p; genSel.clear(); $('genfilter').value=''; loadList(); }
async function loadList(){
  const roots=tianyiRoots();
  if(genRoot===null){
    if(roots.length===1){ genRoot=roots[0]; curPath=genRoot; }
    else {
      renderGenCrumbs();
      $('entries').innerHTML = roots.length? roots.map((r,i)=>'<div class="row dirrow" onclick="genEnterRoot('+i+')"><span>📁</span><span class="grow">'+esc(i===0? '☁️ 天翼云盘' : '☁️ 天翼目录')+'<br><span class="mut">'+esc(r)+'</span></span></div>').join('')
        : '<div class=mut>请先在「设置」页配置天翼挂载目录</div>';
      return;
    }
  }
  renderGenCrumbs();
  const d = await api('/api/list?path='+encodeURIComponent(curPath));
  if(!d.ok){ $('entries').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  curEntries = d.data.entries || [];
  renderGenEntries();
}
function renderGenEntries(){
  const q=(($('genfilter').value)||'').trim().toLowerCase();
  const vis=curEntries.filter(e=>!q||e.name.toLowerCase().includes(q));
  $('entries').innerHTML = vis.length? vis.map(e=>{
    const p = (curPath==='/'?'':curPath)+'/'+e.name;
    if(e.is_dir) return '<div class="row dirrow" onclick="enterDir(\''+esc(p)+'\')"><span>📁</span><span class="grow">'+esc(e.name)+'</span></div>';
    if(e.name.toLowerCase().endsWith('.cas')) return '<div class=row><span class=grow>📄 '+esc(e.name)+'<br><span class=mut>'+fmtSize(e.size)+'</span></span></div>';
    return '<div class=row><input type="checkbox" style="width:auto" onchange="genChkChange(this,\''+esc(p)+'\')"'+(genSel.has(p)?' checked':'')+'><span class=grow>📄 '+esc(e.name)+'<br><span class=mut>'+fmtSize(e.size)+'</span></span><button class="small" onclick="genCas(\''+esc(p)+'\','+e.size+')">生成 CAS</button></div>';
  }).join('') : '<div class=mut>'+(q?'没有匹配的文件或文件夹':'当前目录为空')+'</div>';
  updateGenBatchBtn();
}
function genEnterRoot(i){ genRoot=tianyiRoots()[i]; curPath=genRoot; genSel.clear(); $('genfilter').value=''; loadList(); }
function enterDir(p){ curPath=p; genSel.clear(); $('genfilter').value=''; loadList(); }
function goUp(){
  if(genRoot===null) return;
  if(curPath===genRoot){ if(tianyiRoots().length>1) genToRoots(); return; }
  if(curPath!=='/'){ genSel.clear(); curPath=curPath.split('/').slice(0,-1).join('/')||'/'; $('genfilter').value=''; loadList(); }
}
async function genMkdir(cloud){
  let name = prompt('新目录名');
  if(name===null) return;
  name = name.trim();
  if(!name || name.includes('/')){ alert('目录名不能为空,也不能带 /'); return; }
  if(cloud==='189'){
    if(genRoot===null){ alert('请先进入一个挂载目录'); return; }
    const d = await api('/api/mkdir',{path:(curPath==='/'?'':curPath)+'/'+name});
    if(d.ok) loadList(); else alert(d.msg);
  } else {
    if(!m139Stack.length){ alert('请先进入一个目录'); return; }
    const cur=m139Stack[m139Stack.length-1];
    const d = await api('/api/m139/mkdir',{parent:cur.id, name:name});
    if(d.ok) loadM139(); else alert(d.msg);
  }
}
async function genCas(p,size){
  let up=$('upback').checked;
  if(up){
    const nm=p.split('/').pop();
    if(curEntries.some(e=>!e.is_dir && e.name===nm+'.cas')
       && !confirm('源目录已有 '+nm+'.cas,覆盖保存新 cas?\n确定=覆盖;取消=只生成、不上传回目录')) up=false;
  }
  const d = await api('/api/gen',{path:p,size:size,upload_back:up});
  alert(d.ok? '已开始生成,进度见「任务」区' : d.msg);
  loadJobs();
}
function genChkChange(cb,p){ if(cb.checked) genSel.add(p); else genSel.delete(p); updateGenBatchBtn(); }
function updateGenBatchBtn(){ const b=$('genbatchbtn'); if(b) b.textContent='批量生成 CAS'+(genSel.size? ' ('+genSel.size+')' : ''); }
function genCheckAll(v){
  const q=(($('genfilter').value)||'').trim().toLowerCase();
  curEntries.forEach(e=>{
    if(e.is_dir || e.name.toLowerCase().endsWith('.cas')) return;
    if(q && !e.name.toLowerCase().includes(q)) return;
    const p=(curPath==='/'?'':curPath)+'/'+e.name;
    if(v) genSel.add(p); else genSel.delete(p);
  });
  renderGenEntries();
}
async function batchGenOl(uploadPool){
  const files=curEntries.filter(e=>!e.is_dir && genSel.has((curPath==='/'?'':curPath)+'/'+e.name));
  if(!files.length){ alert('请先勾选要生成 CAS 的文件'); return; }
  let up=$('upback').checked, ow=true;
  const withCas=files.filter(e=>curEntries.some(x=>!x.is_dir && x.name===e.name+'.cas'));
  if(up && withCas.length){
    ow=confirm('所选 '+files.length+' 个文件中有 '+withCas.length+' 个已有同名 .cas。\n确定=覆盖保存;取消=这 '+withCas.length+' 个只生成、不保存至同目录');
  }
  const items=files.map(e=>({path:(curPath==='/'?'':curPath)+'/'+e.name, size:e.size}));
  const d=await api('/api/gen/batch',{items:items, upload_back:up, upload_pool:!!uploadPool});
  genSel.clear(); renderGenEntries();
  alert(d.ok? '已开始批量任务 '+items.length+' 个文件,进度见「任务」区' : '启动失败:'+d.msg);
  loadJobs();
}
const genResults={};
let jobRecords={}, checkedJobIds=new Set();
async function pushGenToRestore(jid, btn){
  const g=genResults[jid]; if(!g) return;
  if(!batchItems.some(b=>b.b64===g.b64)){
    const ins=await api('/api/inspect',{cas_b64:g.b64});
    batchItems.push({name:(g.name||'file')+'.cas', b64:g.b64, src:'生成区推送',
      info:ins.ok? ins.data : null, err:ins.ok? '' : ins.msg});
    renderBatch();
  }
  $('restorebox').style.display='block';
  refreshBtns();
  if(btn) btn.textContent='✓ 已推送到还原区';
  showTab('restore');
  window.scrollTo({top:0, behavior:'smooth'});
}
function applyJobFilter(){ applyListFilter($('jobs'), $('jobfilter'), $('jobcount')); }
function jobsAll(v){ document.querySelectorAll('.jobchk').forEach(c=>{ if(v && !rowVisible(c)) return; c.checked=v; if(v) checkedJobIds.add(c.dataset.id); else checkedJobIds.delete(c.dataset.id); }); }
function jobCheckChanged(c){ if(c.checked) checkedJobIds.add(c.dataset.id); else checkedJobIds.delete(c.dataset.id); }
let confirmResolve=null;
function askConfirm(text){ return new Promise(res=>{ confirmResolve=res; $('confirmtext').textContent=text; $('confirmbox').style.display='flex'; }); }
function confirmDone(v){ $('confirmbox').style.display='none'; if(confirmResolve){ const r=confirmResolve; confirmResolve=null; r(v); } }
function b64ToBytes(b64){ const s=atob(b64); const u=new Uint8Array(s.length); for(let i=0;i<s.length;i++) u[i]=s.charCodeAt(i); return u; }
const CRC_TABLE=(()=>{ const t=[]; for(let n=0;n<256;n++){ let c=n; for(let k=0;k<8;k++) c=c&1? (0xEDB88320^(c>>>1)) : (c>>>1); t[n]=c>>>0; } return t; })();
function crc32(u){ let c=0xFFFFFFFF; for(let i=0;i<u.length;i++) c=CRC_TABLE[(c^u[i])&0xFF]^(c>>>8); return (c^0xFFFFFFFF)>>>0; }
function concatU8(parts){ let len=0; parts.forEach(p=>len+=p.length); const out=new Uint8Array(len); let o=0; parts.forEach(p=>{ out.set(p,o); o+=p.length; }); return out; }
function makeZip(files){
  const enc=new TextEncoder(); const locals=[]; const centrals=[]; let offset=0;
  const u16=v=>new Uint8Array([v&255,(v>>>8)&255]);
  const u32=v=>new Uint8Array([v&255,(v>>>8)&255,(v>>>16)&255,(v>>>24)&255]);
  for(const f of files){
    const name=enc.encode(f.name), data=f.bytes, crc=crc32(data);
    const lh=concatU8([u32(0x04034b50),u16(20),u16(0x0800),u16(0),u16(0),u16(0x5821),u32(crc),u32(data.length),u32(data.length),u16(name.length),u16(0),name]);
    locals.push(lh,data);
    centrals.push(concatU8([u32(0x02014b50),u16(20),u16(20),u16(0x0800),u16(0),u16(0),u16(0x5821),u32(crc),u32(data.length),u32(data.length),u16(name.length),u16(0),u16(0),u16(0),u16(0),u32(0),u32(offset),name]));
    offset+=lh.length+data.length;
  }
  const central=concatU8(centrals);
  const end=concatU8([u32(0x06054b50),u16(0),u16(0),u16(files.length),u16(files.length),u32(central.length),u32(offset),u16(0)]);
  return new Blob([concatU8(locals.concat([central,end]))],{type:'application/zip'});
}
function dedupeNames(files){ const seen={}; files.forEach(f=>{ if(seen[f.name]){ seen[f.name]++; const dot=f.name.lastIndexOf('.'); f.name = dot>0? f.name.slice(0,dot)+'('+seen[f.name]+')'+f.name.slice(dot) : f.name+'('+seen[f.name]+')'; } else seen[f.name]=1; }); return files; }
function saveBlob(blob, filename){ const a=document.createElement('a'); a.href=URL.createObjectURL(blob); a.download=filename; document.body.appendChild(a); a.click(); a.remove(); setTimeout(()=>URL.revokeObjectURL(a.href), 4000); }
function downloadScanZip(){
  const sel=[];
  scanItems.forEach((it,i)=>{ const c=document.querySelector('.scanchk[data-i="'+i+'"]'); if(c && c.checked && it.b64) sel.push(it); });
  if(!sel.length){ alert('请先勾选要打包下载的 CAS'); return; }
  saveBlob(makeZip(dedupeNames(sel.map(it=>({name:it.name, bytes:b64ToBytes(it.b64)})))), 'cas-scan.zip');
}
function checkedGenJobs(){
  const out=[];
  Array.from(checkedJobIds).forEach(id=>{ const j=jobRecords[id];
    if(j && j.status==='done' && j.result && j.result.cas_b64) out.push(j); });
  return out;
}
async function uploadJobsPool(){
  const items=[];
  Array.from(checkedJobIds).forEach(id=>{ const g=genResults[id];
    if(g) items.push({b64:g.b64, name:(g.name||'file')+'.cas'}); });
  if(!items.length){alert('请先勾选已生成的 CAS 任务');return;}
  if(!await askConfirm('把所选 '+items.length+' 份 CAS 上传共享池?'))return;
  try{
    const d=await api('/api/pool/upload',{items:items});
    alert('上传完成:'+JSON.stringify(d.data||d));
  }catch(e){ alert('上传失败:'+e.message); }
}
function openGenBatchSave(){
  const jobs=checkedGenJobs();
  if(!jobs.length){ alert('请先勾选已生成完成的任务'); return; }
  pickerTarget='genbatch';
  seedPicker(cloudOn('139') && !cloudOn('189')? '139':'189');
}
async function doGenBatchSave(cloud, target){
  const jobs=checkedGenJobs();
  if(!jobs.length) return;
  $('jobsmsg').innerHTML='<span class=mut>正在批量另存,共 '+jobs.length+' 份…</span>';
  let okN=0; const fails=[];
  for(const j of jobs){
    const fname=(j.result.name||'file')+'.cas';
    const body = cloud==='139'? {cas_b64:j.result.cas_b64, cloud:'139', parent:target, file_name:fname}
                              : {cas_b64:j.result.cas_b64, cloud:'189', dir:target, file_name:fname};
    const d=await api('/api/savecas', body);
    if(d.ok) okN++; else fails.push(fname+':'+(d.msg||'失败'));
  }
  $('jobsmsg').innerHTML='<span class=good>批量另存完成:成功 '+okN+' 份</span>'
    +(fails.length? '<br><span class=err>失败 '+fails.length+' 份:'+esc(fails.join(';'))+'</span>' : '');
}
function downloadJobsZip(){
  const files=[];
  Array.from(checkedJobIds).forEach(id=>{ const j=jobRecords[id];
    if(j && j.status==='done' && j.result && j.result.cas_b64) files.push({name:(j.result.name||'file')+'.cas', bytes:b64ToBytes(j.result.cas_b64)}); });
  if(!files.length){ alert('请先勾选已生成完成的任务'); return; }
  saveBlob(makeZip(dedupeNames(files)), 'cas-jobs.zip');
}
async function clearJobs(all){
  let ids=[];
  if(!all){
    ids=Array.from(checkedJobIds);
    if(!ids.length){ alert('请先勾选要清空的任务'); return; }
  }
  if(!await askConfirm(all? '确认清空全部任务记录?(只清列表,不删除已生成的 CAS 文件)' : '确认清空所选 '+ids.length+' 条任务记录?(只清列表,不删除已生成的 CAS 文件)')) return;
  const d = await api('/api/jobs/clear', all? {all:true} : {ids:ids});
  if(d.ok){ if(all) checkedJobIds.clear(); else ids.forEach(id=>checkedJobIds.delete(id)); loadJobs(); } else alert(d.msg);
}
async function deleteJobSources(){
  const ids=Array.from(checkedJobIds);
  if(!ids.length){ alert('请先勾选要删除源文件的生成任务'); return; }
  const eligible=ids.filter(id=>{ const j=jobRecords[id]; return j && j.status==='done' && j.result && j.result.uploaded_to && !j.result.source_deleted; });
  if(!eligible.length){ alert('所选任务中没有可删除源文件的任务(须生成完成,且 .cas 已保存回原目录)'); return; }
  if(!await askConfirm('确认删除所选 '+eligible.length+' 个任务的源文件?删除后仅保留 CAS 文件,源文件不可恢复。')) return;
  $('jobsmsg').textContent='正在删除源文件…';
  const d=await api('/api/jobs/delete-source',{ids:eligible});
  if(!d.ok){ $('jobsmsg').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  const failed=(d.data.results||[]).filter(r=>!r.ok);
  $('jobsmsg').innerHTML='<span class='+(failed.length? 'err':'good')+'>源文件删除完成: 成功 '+d.data.deleted+' · 失败 '+failed.length+'</span>'
    +(failed.length? '<br>'+failed.map(r=>esc(r.msg)).join('<br>') : '');
  loadJobs();
}
async function deleteJobCas(){
  const ids=Array.from(checkedJobIds);
  if(!ids.length){ alert('请先勾选任务'); return; }
  const eligible=ids.filter(id=>{ const j=jobRecords[id]; return j && j.status==='done' && j.result && j.result.uploaded_to && !j.result.source_deleted && !j.result.cas_deleted; });
  if(!eligible.length){ alert('所选任务中没有可删除的 CAS 文件(须生成完成、CAS 已保存回原目录,且源文件未删除)'); return; }
  if(!await askConfirm('确认从原目录删除所选 '+eligible.length+' 个任务的 CAS 文件?源文件本身不受影响。')) return;
  $('jobsmsg').textContent='正在删除 CAS 文件…';
  const d=await api('/api/jobs/delete-cas',{ids:eligible});
  if(!d.ok){ $('jobsmsg').innerHTML='<span class=err>'+esc(d.msg)+'</span>'; return; }
  const failed=(d.data.results||[]).filter(r=>!r.ok);
  $('jobsmsg').innerHTML='<span class='+(failed.length? 'err':'good')+'>CAS 文件删除完成: 成功 '+d.data.deleted+' · 失败 '+failed.length+'</span>'
    +(failed.length? '<br>'+failed.map(r=>esc(r.msg)).join('<br>') : '');
  loadJobs();
}
let openJobDetails=new Set();
async function cancelJob(id){ if(!await askConfirm('取消该任务?已生成的 CAS 保留。')) return;
  await api('/api/jobs/cancel',{id}); loadJobs(); }
async function loadJobs(){
  const d = await api('/api/jobs');
  if(!d.ok) return;
  if(!d.data.length){ jobRecords={}; checkedJobIds.clear(); $('jobs').innerHTML='暂无'; return; }
  jobRecords={};
  d.data.forEach(j=>{ jobRecords[j.id]=j; if(j.status==='done'&&j.result&&j.result.cas_b64) genResults[j.id]={name:j.result.name, b64:j.result.cas_b64}; });
  checkedJobIds=new Set(Array.from(checkedJobIds).filter(id=>jobRecords[id]));
  $('jobs').innerHTML =
    '<div class=row style="flex-wrap:wrap"><label><input type="checkbox" style="width:auto" onchange="jobsAll(this.checked)"> <b>全选</b></label><span class=grow></span><button class="small green" onclick="downloadJobsZip()">批量下载 CAS</button><button class="small" onclick="openGenBatchSave()">批量另存</button>'+(SETTINGS.pool_authorized&&SETTINGS.pool_username?'<button class="small" onclick="uploadJobsPool()">批量上传</button>':'')+'<span style="display:none"></span><button class="small grey" onclick="deleteJobCas()">批量删除 CAS</button><button class="small grey" onclick="deleteJobSources()">删除源文件</button><button class="small grey" onclick="clearJobs(false)">清空已选</button><button class="small grey" onclick="clearJobs(true)">全部清空</button></div>'
    + d.data.map(j=>
    '<div data-kw="'+esc(j.title+' '+(j.path||''))+'" style="margin:8px 0"><div><label><input type="checkbox" class="jobchk" data-id="'+j.id+'" style="width:auto" onchange="jobCheckChanged(this)"'+(checkedJobIds.has(j.id)? ' checked':'')+'> '+esc(j.title)+'</label></div>'
    +(j.path? '<div class=kv>📁 '+esc(j.path)+'</div>':'')+
    '<div class=mut>'+esc(j.status)+(j.progress!=null? ' · '+j.progress+'%':'')+' · '+esc(j.message||'')+(j.status==='running'? ' <button class="small red" onclick="cancelJob(\''+j.id+'\')">取消任务</button>':'')+'</div>'+
    (j.progress!=null&&j.status==='running'? '<div class=bar><i style="width:'+j.progress+'%"></i></div>':'')+
    (j.result&&j.result.items? '<details data-jid="'+j.id+'"'+(openJobDetails.has(j.id)?' open':'')+' ontoggle="if(this.open)openJobDetails.add(this.dataset.jid);else openJobDetails.delete(this.dataset.jid)"><summary class=mut>展开明细('+j.result.items.length+')</summary>'+j.result.items.map(x=>'<div class=mut>'+esc(x.path||x.name)+'<br>'+esc(x.state)+(x.uploaded_to? '<br><span class=good>已保存至 '+esc(x.uploaded_to)+'</span>':'')+(x.b64? ' <a download="'+esc(x.name+'.cas')+'" href="data:text/plain;base64,'+x.b64+'"><button class="small green">⬇ 下载 .cas</button></a>':'')+'</div>').join('')+'</details>':'')+
    (j.result&&j.result.pool_upload? '<div class=good>共享池上传:入库 '+(j.result.pool_upload.accepted||0)+' · 重复 '+(j.result.pool_upload.duplicated||0)+' · 待处理 '+(j.result.pool_upload.staged||0)+' · 失败 '+(j.result.pool_upload.failed||0)+'</div>':'')+
    (j.result&&j.result.pool_upload_error? '<div class=err>共享池上传失败:'+esc(j.result.pool_upload_error)+'</div>':'')+
    (j.status==='done'&&j.result? '<div class=good>生成完成'+(j.result.uploaded_to? ' · 已保存至 '+esc(j.result.uploaded_to):'')+(j.result.source_deleted? ' · 源文件已删除':'')+(j.result.cas_deleted? ' · CAS 文件已从原目录删除':'')+'</div>'+(j.result.cas_b64? '<div class=row style="margin-top:6px"><a download="'+esc((j.result.name||'file')+'.cas')+'" href="data:text/plain;base64,'+j.result.cas_b64+'"><button class="small green">⬇ 下载 .cas</button></a><button class="small" onclick="pushGenToRestore(\''+j.id+'\',this)">推送还原区</button></div>':''):'')+
    '</div>').join('');
  applyJobFilter();
}
status(); loadSettings(); loadList(); loadJobs(); refreshBtns();
setInterval(loadJobs, 2500);
</script></body></html>"""


def main():
    threading.Thread(target=tg_poll_loop, daemon=True).start()
    threading.Thread(target=strm_follow_loop, daemon=True).start()
    threading.Thread(target=strm_prefetch_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("cas-web v%s 监听 :%d  数据目录 %s  口令保护:%s"
          % (VERSION, PORT, DATA_DIR, "开" if password_required() else "关"))
    srv.serve_forever()


if __name__ == "__main__":
    main()

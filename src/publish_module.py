"""B 站投稿使用的本地会话、封面和分片上传。"""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path

import requests

AUTH_DIR = Path(__file__).resolve().parents[1] / "work/studio/publish/auth"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {} if default is None else default


BILI_QR_GEN = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
BILI_QR_POLL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
BILI_NAV = "https://api.bilibili.com/x/web-interface/nav"


def bili_auth_path() -> Path:
    return AUTH_DIR / "bilibili.json"


def bili_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": "https://member.bilibili.com/"})
    auth = _read_json(bili_auth_path())
    for k, v in (auth.get("cookies") or {}).items():
        s.cookies.set(k, v, domain=".bilibili.com")
    return s


def bili_logged_in(s: requests.Session | None = None) -> tuple[bool, str]:
    s = s or bili_session()
    try:
        r = s.get(BILI_NAV, timeout=10)
        data = r.json().get("data") or {}
        if data.get("isLogin"):
            return True, data.get("uname") or "已登录"
    except Exception:
        pass
    return False, ""


def _bili_upload_cover(s: requests.Session, csrf: str, image: bytes) -> str:
    """传封面,返回 https 图片 URL。"""
    b64 = "data:image/jpeg;base64," + base64.b64encode(image).decode()
    r = s.post("https://member.bilibili.com/x/vu/web/cover/up",
               params={"csrf": csrf}, data={"cover": b64}, timeout=30)
    j = r.json()
    if j.get("code") != 0:
        raise RuntimeError(f"封面上传失败: {j.get('message')}")
    url = (((j.get("data") or {}).get("image_url"))
           or ((j.get("data") or {}).get("url")) or "")
    if url.startswith("//"):
        url = "https:" + url
    if not url:
        raise RuntimeError(f"封面响应异常: {json.dumps(j)[:200]}")
    return url


def _bili_preupload(s: requests.Session, fname: str, size: int) -> dict:
    # profile=ugcupos/bup(投稿客户端档案):其 upos 鉴权走 preupload 返回的
    # auth 签名串(X-Upos-Auth),而非 SESSDATA;ugcfx/bup 网页档案实测 405/403
    r = s.get(
        "https://member.bilibili.com/preupload?upcdn=bda2&probe_version=20221109",
        params={
            "r": "upos", "profile": "ugcupos/bup", "ssl": 0,
            "version": "2.8.12", "build": 2081200,
            "name": fname, "size": size,
        }, timeout=30)
    j = r.json()
    if not j.get("upos_uri") or not j.get("auth"):
        raise RuntimeError(f"preupload 失败: {json.dumps(j)[:300]}")
    return j


def _bili_upos_upload(s: requests.Session, pre: dict, sessdata: str,
                      filepath: Path, log) -> str:
    """分块 PUT 到 upos,返回 bili_filename。鉴权用 pre['auth'] 签名串。"""
    upos_uri = pre["upos_uri"]
    endpoint = pre["endpoint"]
    if endpoint.startswith("//"):
        endpoint = "https:" + endpoint
    # upos_uri 形如 "upos://ugcever/xxx.mp4";上传路径为
    # {endpoint}/{bucket}/{object},去掉 upos:// 前缀直接拼
    path_part = re.sub(r"^upos://", "", upos_uri)
    base = f"{endpoint}/{path_part}"
    auth_header = {"X-Upos-Auth": pre["auth"]}
    chunk = min(int(pre.get("chunk_size", 4 * 1024 * 1024)),
                16 * 1024 * 1024)
    size = filepath.stat().st_size
    parts_total = max(1, (size + chunk - 1) // chunk)

    r = s.post(f"{base}?uploads&output=json",
               headers=auth_header, timeout=30)
    r.raise_for_status()
    upload_id = r.json()["upload_id"]

    with filepath.open("rb") as f:
        for idx in range(parts_total):
            data = f.read(chunk)
            # upos PUT 参数与 biliup 对齐(驼峰 uploadId + 全量分块上下文)
            pr = s.put(base, params={
                "uploadId": upload_id, "chunks": parts_total,
                "total": size, "chunk": idx, "size": chunk,
                "partNumber": idx + 1,
                "start": idx * chunk,
                "end": min((idx + 1) * chunk, size),
            }, data=data, timeout=600, headers=auth_header)
            if pr.status_code >= 400:
                raise RuntimeError(
                    f"分块{idx+1}/{parts_total} 上传失败 HTTP {pr.status_code}: {pr.text[:200]}")
            log(f"    分块 {idx+1}/{parts_total}")

    parts = [{"partNumber": i + 1, "eTag": "etag"} for i in range(parts_total)]
    fr = s.post(base, params={
        "name": filepath.name, "uploadId": upload_id,
        "biz_id": str(pre.get("biz_id", "")), "output": "json",
        "profile": "ugcupos/bup",
    }, json={"parts": parts}, headers=auth_header, timeout=60)
    if fr.status_code >= 400 or '"OK":1' not in fr.text and '"OK": 1' not in fr.text:
        # upos 合并成功返回 {"OK":1,...};其余视为失败
        try:
            j = fr.json()
            if int(j.get("OK", -1)) != 1:
                raise RuntimeError(f"upos 合并失败: {fr.text[:200]}")
        except ValueError:
            raise RuntimeError(f"upos 合并响应异常: {fr.text[:200]}")
    name = upos_uri.rsplit("/", 1)[-1]
    return re.sub(r"\.\w+$", "", name)

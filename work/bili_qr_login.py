"""B 站投稿账号扫码登录。依次执行 gen、poll、verify，二维码仅在本机查看。"""
from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import publish_module as pm  # noqa: E402  (UA / API 常量 / 落盘路径复用)

import requests  # noqa: E402
import segno  # noqa: E402

STATE = ROOT / "work/studio/publish/qr_state.json"
FRAG_DIR = STATE.parent
FRAG = FRAG_DIR / "bili-qr.html"


def _gen() -> int:
    s = requests.Session()
    s.headers.update({"User-Agent": pm.UA})
    j = s.get(pm.BILI_QR_GEN, timeout=10).json()["data"]
    url, key = j["url"], j["qrcode_key"]

    buf = io.BytesIO()
    segno.make(url, error="h").save(buf, kind="svg", scale=6, border=2)
    svg = buf.getvalue().decode()
    FRAG_DIR.mkdir(parents=True, exist_ok=True)
    FRAG.write_text(
        '<div style="display:flex;flex-direction:column;align-items:center;'
        'gap:14px;font-family:PingFang SC,sans-serif;padding:18px;'
        'background:#fbfbfd;border-radius:12px;width:340px;margin:0 auto;">'
        f'<div style="font-size:17px;font-weight:600;color:#fb7299;">B 站扫码登录</div>'
        f'<div style="width:300px;height:300px;background:#fff;padding:10px;'
        f'border:1px solid #e3e5e7;border-radius:8px;">{svg}</div>'
        '<div style="font-size:14px;color:#61666d;line-height:1.6;text-align:center;">'
        '打开<b>哔哩哔哩 App</b> → 右上角 <b>+</b> → <b>扫一扫</b>,<br>'
        '扫码后在手机上点<b>确认登录</b></div></div>',
        encoding="utf-8")
    # 生成期 cookies 一并存下,poll 侧重建同会话(对齐官方流程习惯)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({
        "qr_url": url, "key": key,
        "gen_cookies": {c.name: c.value for c in s.cookies},
        "created": time.time(),
    }, ensure_ascii=False), encoding="utf-8")
    print(f"QR_READY key={key} frag={FRAG}")
    return 0


def _poll_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": pm.UA})
    state = json.loads(STATE.read_text(encoding="utf-8"))
    for k, v in state.get("gen_cookies", {}).items():
        s.cookies.set(k, v, domain=".bilibili.com")
    return s, state["key"]


def _poll() -> int:
    s, key = _poll_session()
    deadline = time.time() + 190
    last = None
    while time.time() < deadline:
        r = s.get(pm.BILI_QR_POLL, params={"qrcode_key": key}, timeout=10,
                  allow_redirects=False)
        code = int((r.json().get("data") or {}).get("code", -1))
        if code != last:
            print(f"[{time.strftime('%H:%M:%S')}] poll code={code} "
                  f"({ {180: '等待扫码', 86090: '已扫待确认', 0: '登录成功', 86038: '二维码过期'}.get(code, '未知') })",
                  flush=True)
            last = code
        if code == 86038:
            print("EXPIRED")
            return 3
        if code == 0:
            cookies = {c.name: c.value for c in s.cookies}
            for c in r.cookies:  # SESSDATA/bili_jct 在响应 Set-Cookie 里
                cookies[c.name] = c.value
            check = requests.Session()
            check.headers.update({"User-Agent": pm.UA,
                                  "Referer": "https://member.bilibili.com/"})
            for k, v in cookies.items():
                check.cookies.set(k, v, domain=".bilibili.com")
            nav = check.get(pm.BILI_NAV, timeout=10).json().get("data") or {}
            if not nav.get("isLogin"):
                print("ERROR 登录校验未通过")
                return 4
            auth = pm.bili_auth_path()
            auth.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({
                "cookies": cookies,
                "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }, ensure_ascii=False, indent=1)
            auth.write_text(payload, encoding="utf-8")
            auth.chmod(0o600)
            print(f"OK uname={nav.get('uname')} auth={auth}")
            return 0
        time.sleep(2)
    print("TIMEOUT")
    return 5


def _verify() -> int:
    ok, uname = pm.bili_logged_in()
    print(f"{'LOGIN_OK' if ok else 'LOGIN_FAIL'} uname={uname} "
          f"auth={pm.bili_auth_path()}")
    return 0 if ok else 1


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    raise SystemExit({"gen": _gen, "poll": _poll, "verify": _verify}[cmd]())

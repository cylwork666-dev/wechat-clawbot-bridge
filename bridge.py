#!/usr/bin/env python3
"""
Muse <-> WeChat ClawBot bridge, minimal text version.

Built from Tencent's official openclaw-weixin protocol doc
(github.com/tencent/openclaw-weixin, docs/protocol_zh_CN.md)
and its public source (src/api/api.ts, src/auth/login-qr.ts,
src/messaging/send.ts). No third-party installer is run.
Uses only the Python standard library (urllib) -- the `requests`
library hangs against this host in this VM, curl/urllib do not.

Endpoints (base https://ilinkai.weixin.qq.com):
  POST /ilink/bot/get_bot_qrcode?bot_type=3   (no auth, no base_info)
  GET  /ilink/bot/get_qrcode_status?qrcode=...
  POST /ilink/bot/getupdates                  (Bearer bot_token)
  POST /ilink/bot/sendmessage                 (Bearer bot_token)

State lives in this directory only:
  state.json  (0600) bot_token, ilink_bot_id, baseurl, ilink_user_id, cursor
  login.json  qrcode value + qrcode_img_content (no token)
  inbox/<id>.json  one file per inbound user message, status pending/done
Secrets are never printed; only redacted summaries go to stdout.
"""
import base64
import hashlib
import json
import os
import random
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
# State (bot token, session, inbox) lives in WECHAT_BRIDGE_HOME when set,
# otherwise next to this script. Point it outside the repo checkout when you
# publish this code, so no credential ever sits in the repository.
BRIDGE_HOME = Path(os.environ.get("WECHAT_BRIDGE_HOME", BASE_DIR))
STATE_FILE = BRIDGE_HOME / "state.json"
LOGIN_FILE = BRIDGE_HOME / "login.json"
INBOX_DIR = BRIDGE_HOME / "inbox"
FIXED_BASE = "https://ilinkai.weixin.qq.com"
CDN_BASE = "https://novac2c.cdn.weixin.qq.com/c2c"
CHANNEL_VERSION = "3.0.0/muse-wechat-bridge-1.0.0"
BOT_AGENT = "Muse/1.0.0"
CLIENT_VERSION = (3 << 16) | (0 << 8) | 0  # 3.0.0 -> 0x00030000


def _uin_header():
    n = random.getrandbits(32)
    return base64.b64encode(str(n).encode()).decode()


def _common_headers():
    return {
        "iLink-App-Id": "bot",
        "iLink-App-ClientVersion": str(CLIENT_VERSION),
    }


def _qr_headers():
    return {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": _uin_header(),
        **_common_headers(),
    }


def _auth_headers(token):
    return {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "Authorization": f"Bearer {token}",
        "X-WECHAT-UIN": _uin_header(),
        **_common_headers(),
    }


def _base_info():
    return {"channel_version": CHANNEL_VERSION, "bot_agent": BOT_AGENT}


def _post(url, headers, payload, timeout=20):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read().decode("utf-8", "replace")
    return json.loads(body) if body.strip() else {}


def _post_bytes(url, data_bytes, timeout=30):
    """POST raw bytes (CDN upload); returns (response headers, body text)."""
    req = urllib.request.Request(
        url, data=data_bytes,
        headers={"Content-Type": "application/octet-stream"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.headers, r.read().decode("utf-8", "replace")


def _get(url, headers, timeout=40):
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read().decode("utf-8", "replace")
    return json.loads(body) if body.strip() else {}


def _load_state():
    if not STATE_FILE.exists():
        return {}
    return json.loads(STATE_FILE.read_text())


def _save_state(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    os.chmod(STATE_FILE, 0o600)


def _save_login(data):
    LOGIN_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    os.chmod(LOGIN_FILE, 0o600)


def cmd_qr():
    """Request a bind QR code (self-bind, no real-name ticket)."""
    state = _load_state()
    local_tokens = [state["bot_token"]] if state.get("bot_token") else []
    data = _post(
        f"{FIXED_BASE}/ilink/bot/get_bot_qrcode?bot_type=3",
        _qr_headers(),
        {"local_token_list": local_tokens},
        timeout=20,
    )
    if not data.get("qrcode") or not data.get("qrcode_img_content"):
        print(json.dumps({"ok": False, "error": "no qrcode in response", "keys": list(data.keys())}, ensure_ascii=False))
        sys.exit(1)
    _save_login({"qrcode": data["qrcode"], "qrcode_img_content": data["qrcode_img_content"], "started_at": int(time.time())})
    print(json.dumps({"ok": True, "qrcode_img_content": data["qrcode_img_content"]}, ensure_ascii=False))


def cmd_poll_qr(verify_code=None):
    """Poll QR status once (35s long-poll). Writes result to login.json/state.json."""
    if not LOGIN_FILE.exists():
        print(json.dumps({"ok": False, "error": "no login.json, run qr first"}, ensure_ascii=False))
        sys.exit(1)
    login = json.loads(LOGIN_FILE.read_text())
    base = login.get("baseurl") or FIXED_BASE
    qrcode = login["qrcode"]
    url = f"{base}/ilink/bot/get_qrcode_status?qrcode={urllib.parse.quote(qrcode)}"
    if verify_code:
        url += f"&verify_code={urllib.parse.quote(str(verify_code))}"
    try:
        data = _get(url, _common_headers(), timeout=40)
    except Exception as e:
        print(json.dumps({"ok": True, "status": "wait", "note": f"poll error treated as wait: {e}"}, ensure_ascii=False))
        return
    status = data.get("status")
    login["last_status"] = status
    if data.get("redirect_host"):
        login["baseurl"] = f"https://{data['redirect_host']}"
    _save_login(login)
    if status == "confirmed" and data.get("bot_token"):
        state = _load_state()
        state.update({
            "bot_token": data["bot_token"],
            "ilink_bot_id": data.get("ilink_bot_id"),
            "baseurl": data.get("baseurl") or login.get("baseurl") or FIXED_BASE,
            "ilink_user_id": data.get("ilink_user_id"),
            "get_updates_buf": state.get("get_updates_buf", ""),
        })
        _save_state(state)
        print(json.dumps({"ok": True, "status": "confirmed", "ilink_bot_id": data.get("ilink_bot_id")}, ensure_ascii=False))
    else:
        print(json.dumps({"ok": True, "status": status}, ensure_ascii=False))


def _extract_text(msg):
    parts = []
    for item in msg.get("item_list") or []:
        t = item.get("type")
        if t == 1 and item.get("text_item", {}).get("text"):
            parts.append(item["text_item"]["text"])
        elif t == 3 and item.get("voice_item", {}).get("text"):
            parts.append("[语音转写] " + item["voice_item"]["text"])
    return "".join(parts).strip()


def cmd_poll_updates():
    """One getUpdates long-poll (35s). Saves new user messages to inbox/."""
    state = _load_state()
    token = state.get("bot_token")
    if not token:
        print(json.dumps({"ok": False, "error": "not logged in, no bot_token"}, ensure_ascii=False))
        sys.exit(1)
    base = state.get("baseurl") or FIXED_BASE
    try:
        data = _post(
            f"{base}/ilink/bot/getupdates",
            _auth_headers(token),
            {"get_updates_buf": state.get("get_updates_buf", ""), "base_info": _base_info()},
            timeout=40,
        )
    except urllib.error.URLError:
        print(json.dumps({"ok": True, "new": 0, "note": "long-poll timeout/empty"}, ensure_ascii=False))
        return
    if data.get("get_updates_buf"):
        state["get_updates_buf"] = data["get_updates_buf"]
        _save_state(state)
    INBOX_DIR.mkdir(exist_ok=True)
    new = 0
    for msg in data.get("msgs") or []:
        if msg.get("message_type") != 1:  # 1 = user, 2 = bot (our own echoes)
            continue
        text = _extract_text(msg)
        if not text:
            continue
        mid = str(msg.get("message_id") or msg.get("seq") or uuid.uuid4())
        fname = INBOX_DIR / f"{msg.get('seq', 0)}_{mid}.json"
        if fname.exists():
            continue
        record = {
            "message_id": mid,
            "seq": msg.get("seq"),
            "from_user_id": msg.get("from_user_id"),
            "to_user_id": msg.get("to_user_id"),
            "context_token": msg.get("context_token"),
            "run_id": msg.get("run_id"),
            "create_time_ms": msg.get("create_time_ms"),
            "text": text,
            "status": "pending",
            "created_at": int(time.time()),
        }
        fname.write_text(json.dumps(record, ensure_ascii=False, indent=2))
        new += 1
    print(json.dumps({"ok": True, "new": new, "ret": data.get("ret")}, ensure_ascii=False))


def _send_msg(state, to_user_id, context_token, item_list):
    token = state.get("bot_token")
    base = state.get("baseurl") or FIXED_BASE
    client_id = f"muse-wechat-{uuid.uuid4().hex[:16]}"
    body = {
        "msg": {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": client_id,
            "message_type": 2,
            "message_state": 2,
            "item_list": item_list,
        },
        "base_info": _base_info(),
    }
    if context_token:
        body["msg"]["context_token"] = context_token
    try:
        data = _post(f"{base}/ilink/bot/sendmessage", _auth_headers(token), body, timeout=20)
    except urllib.error.HTTPError as e:
        print(json.dumps({"ok": False, "http": e.code, "body": e.read().decode("utf-8", "replace")[:300]}, ensure_ascii=False))
        sys.exit(1)
    if data.get("ret") not in (0, None):
        print(json.dumps({"ok": False, "ret": data.get("ret"), "errmsg": data.get("errmsg")}, ensure_ascii=False))
        sys.exit(1)
    return client_id, str(data.get("message_id") or "")


def cmd_send(to_user_id, context_token, text):
    state = _load_state()
    if not state.get("bot_token"):
        print(json.dumps({"ok": False, "error": "not logged in"}, ensure_ascii=False))
        sys.exit(1)
    client_id, server_id = _send_msg(
        state, to_user_id, context_token,
        [{"type": 1, "text_item": {"text": text}}],
    )
    print(json.dumps({"ok": True, "client_id": client_id, "server_message_id": server_id}, ensure_ascii=False))


def _media_ref(uploaded):
    """media object exactly as the official client builds it: aes_key is
    base64 of the 32-char HEX string of the key, not of the raw bytes."""
    return {
        "encrypt_query_param": uploaded["download_param"],
        "aes_key": base64.b64encode(uploaded["aeskey"].hex().encode()).decode(),
        "encrypt_type": 1,
    }


def _upload_media(state, to_user_id, file_path, media_type):
    """Official upload pipeline shared by image/video/file:
    getuploadurl -> AES-128-ECB encrypt (openssl) -> CDN POST.
    Returns dict with download_param, aeskey, filesize (ciphertext), rawsize, filekey."""
    token = state.get("bot_token")
    base = state.get("baseurl") or FIXED_BASE
    plaintext = Path(file_path).read_bytes()
    rawsize = len(plaintext)
    rawmd5 = hashlib.md5(plaintext).hexdigest()
    filesize = ((rawsize + 1 + 15) // 16) * 16  # AES-ECB PKCS7 padded size
    filekey = secrets.token_hex(16)
    aeskey = secrets.token_bytes(16)
    try:
        up = _post(
            f"{base}/ilink/bot/getuploadurl",
            _auth_headers(token),
            {
                "filekey": filekey, "media_type": media_type, "to_user_id": to_user_id,
                "rawsize": rawsize, "rawfilemd5": rawmd5, "filesize": filesize,
                "no_need_thumb": True, "aeskey": aeskey.hex(),
                "base_info": _base_info(),
            },
            timeout=20,
        )
    except urllib.error.HTTPError as e:
        print(json.dumps({"ok": False, "step": "getuploadurl", "http": e.code, "body": e.read().decode("utf-8", "replace")[:300]}, ensure_ascii=False))
        sys.exit(1)
    upload_full_url = (up.get("upload_full_url") or "").strip()
    upload_param = up.get("upload_param")
    if upload_full_url:
        cdn_url = upload_full_url
    elif upload_param:
        cdn_url = (
            f"{CDN_BASE}/upload?encrypted_query_param="
            f"{urllib.parse.quote(upload_param)}&filekey={urllib.parse.quote(filekey)}"
        )
    else:
        print(json.dumps({"ok": False, "step": "getuploadurl", "error": "no upload url", "keys": list(up.keys())}, ensure_ascii=False))
        sys.exit(1)
    # AES-128-ECB, PKCS7 padding, no salt header -- via openssl (no AES in stdlib).
    with tempfile.TemporaryDirectory() as td:
        plain_p, cipher_p = Path(td) / "plain", Path(td) / "cipher"
        plain_p.write_bytes(plaintext)
        r = subprocess.run(
            ["openssl", "enc", "-aes-128-ecb", "-K", aeskey.hex(), "-nosalt",
             "-in", str(plain_p), "-out", str(cipher_p)],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0:
            print(json.dumps({"ok": False, "step": "aes-encrypt", "error": r.stderr[:300]}, ensure_ascii=False))
            sys.exit(1)
        ciphertext = cipher_p.read_bytes()
    if len(ciphertext) != filesize:
        print(json.dumps({"ok": False, "step": "aes-encrypt", "error": f"ciphertext size {len(ciphertext)} != {filesize}"}, ensure_ascii=False))
        sys.exit(1)
    headers = None
    last_err = None
    for _attempt in range(3):
        try:
            headers, _body = _post_bytes(cdn_url, ciphertext, timeout=120)
            break
        except urllib.error.HTTPError as e:
            last_err = e
            headers = None
            time.sleep(2)
        except Exception as e:  # read timeouts etc: retry, upload is idempotent-ish
            last_err = e
            headers = None
            time.sleep(2)
    if headers is None:
        body_txt = ""
        if isinstance(last_err, urllib.error.HTTPError):
            try:
                body_txt = last_err.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
        print(json.dumps({"ok": False, "step": "cdn-upload", "error": str(last_err)[:300], "body": body_txt, "via": "full_url" if upload_full_url else "param"}, ensure_ascii=False))
        sys.exit(1)
    download_param = headers.get("x-encrypted-param")
    if not download_param:
        print(json.dumps({"ok": False, "step": "cdn-upload", "error": "no x-encrypted-param header"}, ensure_ascii=False))
        sys.exit(1)
    return {"download_param": download_param, "aeskey": aeskey, "filesize": filesize,
            "rawsize": rawsize, "filekey": filekey}


def _send_media(state, to_user_id, context_token, file_path, media_type, item, caption=""):
    """Upload then send one media item, with an optional text caption first,
    mirroring the official sendMediaItems flow."""
    uploaded = _upload_media(state, to_user_id, file_path, media_type)
    if caption:
        _send_msg(state, to_user_id, context_token,
                  [{"type": 1, "text_item": {"text": caption}}])
    client_id, server_id = _send_msg(state, to_user_id, context_token, [item(uploaded)])
    print(json.dumps({"ok": True, "client_id": client_id, "server_message_id": server_id, "filekey": uploaded["filekey"]}, ensure_ascii=False))


def _require_login():
    state = _load_state()
    if not state.get("bot_token"):
        print(json.dumps({"ok": False, "error": "not logged in"}, ensure_ascii=False))
        sys.exit(1)
    return state


def cmd_send_image(to_user_id, context_token, file_path, caption=""):
    state = _require_login()
    _send_media(state, to_user_id, context_token, file_path, 1, lambda u: {
        "type": 2,
        "image_item": {"media": _media_ref(u), "mid_size": u["filesize"]},
    }, caption)


def cmd_send_video(to_user_id, context_token, file_path, caption=""):
    state = _require_login()
    _send_media(state, to_user_id, context_token, file_path, 2, lambda u: {
        "type": 5,
        "video_item": {"media": _media_ref(u), "video_size": u["filesize"]},
    }, caption)


def cmd_send_file(to_user_id, context_token, file_path, caption=""):
    state = _require_login()
    name = Path(file_path).name
    _send_media(state, to_user_id, context_token, file_path, 3, lambda u: {
        "type": 4,
        "file_item": {"media": _media_ref(u), "file_name": name, "len": str(u["rawsize"])},
    }, caption)


def cmd_status():
    state = _load_state()
    pending = []
    if INBOX_DIR.exists():
        for name in sorted(p.name for p in INBOX_DIR.glob("*.json")):
            try:
                rec = json.loads((INBOX_DIR / name).read_text())
                if rec.get("status") == "pending":
                    pending.append(name)
            except Exception:
                pass
    print(json.dumps({
        "ok": True,
        "logged_in": bool(state.get("bot_token")),
        "ilink_bot_id": state.get("ilink_bot_id"),
        "baseurl": state.get("baseurl"),
        "pending_inbox": pending,
    }, ensure_ascii=False))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: bridge.py qr|poll-qr [--verify-code N]|poll-updates|send <to> <context_token|-> <text>|send-image|send-video|send-file <to> <context_token|-> <file> [caption]|status")
        sys.exit(2)
    cmd = sys.argv[1]
    if cmd == "qr":
        cmd_qr()
    elif cmd == "poll-qr":
        code = None
        if "--verify-code" in sys.argv:
            code = sys.argv[sys.argv.index("--verify-code") + 1]
        cmd_poll_qr(code)
    elif cmd == "poll-updates":
        cmd_poll_updates()
    elif cmd == "send":
        if len(sys.argv) < 5:
            print("usage: bridge.py send <to_user_id> <context_token|-> <text>")
            sys.exit(2)
        ctx = sys.argv[3]
        cmd_send(sys.argv[2], None if ctx == "-" else ctx, " ".join(sys.argv[4:]))
    elif cmd == "send-image":
        if len(sys.argv) < 5:
            print("usage: bridge.py send-image <to_user_id> <context_token|-> <file> [caption]")
            sys.exit(2)
        ctx = sys.argv[3]
        cmd_send_image(sys.argv[2], None if ctx == "-" else ctx, sys.argv[4], " ".join(sys.argv[5:]))
    elif cmd == "send-video":
        if len(sys.argv) < 5:
            print("usage: bridge.py send-video <to_user_id> <context_token|-> <file> [caption]")
            sys.exit(2)
        ctx = sys.argv[3]
        cmd_send_video(sys.argv[2], None if ctx == "-" else ctx, sys.argv[4], " ".join(sys.argv[5:]))
    elif cmd == "send-file":
        if len(sys.argv) < 5:
            print("usage: bridge.py send-file <to_user_id> <context_token|-> <file> [caption]")
            sys.exit(2)
        ctx = sys.argv[3]
        cmd_send_file(sys.argv[2], None if ctx == "-" else ctx, sys.argv[4], " ".join(sys.argv[5:]))
    elif cmd == "status":
        cmd_status()
    else:
        print(f"unknown command: {cmd}")
        sys.exit(2)

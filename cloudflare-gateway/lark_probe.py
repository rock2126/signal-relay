"""E2E 探针：飞书加密模式（官方 AES-256-CBC + 验签 + url_verification）。

用 relay venv 运行（需要 cryptography 做加密侧）；服务端在 workerd 里
用 WebCrypto AES-CBC 解密——两套实现互解即证明协议一致。
需要 .dev.vars 配置 LARK_ENCRYPT_KEY / LARK_VERIFICATION_TOKEN（与本文件一致）。
"""

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from base64 import b64encode

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

PORT = sys.argv[1] if len(sys.argv) > 1 else "8797"
BASE = f"http://127.0.0.1:{PORT}"
ENCRYPT_KEY = "e2e-encrypt-key"          # 与 .dev.vars 一致
VERIFICATION_TOKEN = "e2e-verif-token"   # 与 .dev.vars 一致


def lark_encrypt(key_str: str, payload: dict) -> str:
    """飞书官方加密：AES-256-CBC，key=SHA256(EncryptKey)，Base64(iv+ct)，PKCS7。"""
    key = hashlib.sha256(key_str.encode()).digest()
    iv = os.urandom(16)
    data = json.dumps(payload).encode()
    pad = 16 - len(data) % 16
    data += bytes([pad]) * pad
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return b64encode(iv + enc.update(data) + enc.finalize()).decode()


def post(body: str, headers: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"{BASE}/webhook/lark", data=body.encode(),
        headers={"content-type": "application/json", **headers}, method="POST",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=120)
        return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, {}


def signed_headers(body: str) -> dict:
    ts = str(int(time.time()))
    nonce = "e2e-nonce"
    sig = hashlib.sha256((ts + nonce + ENCRYPT_KEY + body).encode()).hexdigest()
    return {
        "X-Lark-Request-Timestamp": ts,
        "X-Lark-Request-Nonce": nonce,
        "X-Lark-Signature": sig,
    }


# 1) 加密形态 url_verification（模拟控制台保存地址：无签名头，靠 token 校验）
challenge_body = json.dumps({"encrypt": lark_encrypt(ENCRYPT_KEY, {
    "type": "url_verification", "challenge": "c4a11", "token": VERIFICATION_TOKEN,
})})
status, resp = post(challenge_body, {})
assert status == 200 and resp.get("challenge") == "c4a11", (status, resp)

# 2) token 错误的 url_verification 必须拒绝
bad_body = json.dumps({"encrypt": lark_encrypt(ENCRYPT_KEY, {
    "type": "url_verification", "challenge": "x", "token": "wrong",
})})
status, _ = post(bad_body, {})
assert status == 401, status

# 3) 加密事件 + 合法签名 → 正常入链
event_body = json.dumps({"encrypt": lark_encrypt(ENCRYPT_KEY, {
    "header": {"event_type": "im.message.receive_v1", "event_id": f"evt_e2e_{int(time.time()*1000)}"},
    "event": {
        "message": {
            "message_id": "om_e2e", "chat_id": "oc_e2e", "message_type": "text",
            "content": json.dumps({"text": "现在空 4600"}),
            "create_time": str(int(time.time() * 1000)),
        },
        "sender": {"sender_id": {"open_id": "ou_e2e"}},
    },
})})
status, resp = post(event_body, signed_headers(event_body))
assert status == 200 and resp == {"status": "ok"}, (status, resp)

# 4) 篡改签名必须拒绝
status, _ = post(event_body, {**signed_headers(event_body), "X-Lark-Signature": "0" * 64})
assert status == 401, status

# 5) 无签名头的真实事件必须拒绝
status, _ = post(event_body, {})
assert status == 401, status

print("LARK_ENCRYPTED_PROBE_OK (CBC 解密 / token 校验 / 验签 / 缺签名拒绝 全通过)")

"""E2E 探针：飞书加密模式（验签 + WebCrypto AES-GCM 解密）。

用 relay venv 运行（需要 cryptography 做加密侧）；服务端在 workerd 里
用 WebCrypto 解密——两套实现互解即证明协议一致。
需要 .dev.vars 里配置 LARK_ENCRYPT_KEY（见本文件 KEY_B64）。
"""

import hashlib
import json
import os
import sys
import time
import urllib.request
from base64 import b64decode, b64encode

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PORT = sys.argv[1] if len(sys.argv) > 1 else "8797"
KEY_B64 = "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="  # b64(b"0"*32)，仅本地 E2E

event = {
    "header": {"event_type": "im.message.receive_v1", "event_id": f"evt_e2e_{int(time.time()*1000)}"},
    "event": {
        "message": {
            "message_id": "om_e2e",
            "chat_id": "oc_e2e",
            "message_type": "text",
            "content": json.dumps({"text": "现在空 4600"}),
            "create_time": str(int(time.time() * 1000)),
        },
        "sender": {"sender_id": {"open_id": "ou_e2e"}},
    },
}

raw_key = b64decode(KEY_B64)
nonce = os.urandom(12)
ciphertext = AESGCM(raw_key).encrypt(nonce, json.dumps(event).encode(), None)
body = json.dumps({"encrypt": b64encode(nonce + ciphertext).decode()})

ts = str(int(time.time()))
nonce_hdr = "e2e-nonce"
sig = hashlib.sha256((ts + nonce_hdr + KEY_B64 + body).encode()).hexdigest()

req = urllib.request.Request(
    f"http://127.0.0.1:{PORT}/webhook/lark",
    data=body.encode(),
    headers={
        "content-type": "application/json",
        "X-Lark-Request-Timestamp": ts,
        "X-Lark-Request-Nonce": nonce_hdr,
        "X-Lark-Signature": sig,
    },
    method="POST",
)
resp = json.loads(urllib.request.urlopen(req, timeout=120).read())
assert resp == {"status": "ok"}, f"unexpected: {resp}"

# 篡改签名必须被拒
bad = urllib.request.Request(
    f"http://127.0.0.1:{PORT}/webhook/lark", data=body.encode(),
    headers={"content-type": "application/json", "X-Lark-Request-Timestamp": ts,
             "X-Lark-Request-Nonce": nonce_hdr, "X-Lark-Signature": "0" * 64},
    method="POST",
)
try:
    urllib.request.urlopen(bad, timeout=60)
    raise AssertionError("bad signature was accepted")
except urllib.error.HTTPError as e:
    assert e.code == 401, e.code

print("LARK_ENCRYPTED_PROBE_OK (WebCrypto 解密 + 验签拒绝均通过)")

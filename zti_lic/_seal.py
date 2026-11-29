# -*- coding: utf-8 -*-
"""字体密钥封套：把"内容密钥"绑定到一份有效授权上。

要解决的问题
------------
1.2 的字体加密密钥 `FONT_KEY` 是写死在 `_fontkey.py` 里的常量。AI 逆向
（pyinstxtractor → 反编译 → grep 32 字节十六进制）几分钟就能找到它，然后
不用授权、不用卡密，直接把 `ziti_fonts.zfp` 解成 TTF。**只要密钥在二进制里，
任何混淆都只是把几分钟变成几十分钟。**

1.3 的做法：内容密钥（DEK，32 字节随机数）只存在于服务端和一次性的封套里。
封套用 `KEK = HKDF(授权签名, 机器码, kid)` 加密，客户端必须**先验签成功**
才能算出 KEK：

    授权签名（Ed25519，没有私钥伪造不了）
        └─ KEK ── 解开封套 ── DEK ── 解密字体块

于是"把 require() 打个补丁"不再有用：补丁能跳过弹窗，但算不出 KEK，
字体解出来就是乱码。这是本系统从"防君子"升级到"防补丁"的关键一步。

封套格式（同时用 Python 和 JS 实现，必须逐字节一致）
--------------------------------------------------
    {"v": 2, "kid": "z1", "n": <base64 16B nonce>,
     "c": <base64 32B 密文>, "t": <base64 16B 认证标签>}

    salt   = SHA-256("ZTi/font/v2|salt|" + 机器码)
    KEK    = HKDF-SHA256(ikm=签名64B, salt=salt, info="ZTi/font/v2|kek|" + kid)
    密钥流 = HKDF-SHA256(ikm=KEK, salt="", info="ZTi/font/v2|ct|" + nonce, 32)
    c      = DEK XOR 密钥流
    t      = HMAC-SHA256(KEK, "ZTi/font/v2|tag|" + nonce + c)[:16]

诚实边界
--------
封套挡的是"没有有效授权的人"。已经买了一份授权的人，在自己机器上运行时
总能把 DEK 从内存里抠出来——这是任何本地解密的宿命，不承诺解决。
它把"随便拷个 exe 就能用"变成"必须先买到一份真授权"，把批量破解的成本
抬到高于购买价。
"""

from __future__ import annotations

import os

from ._crypto import (
    b64_decode,
    b64_encode,
    constant_time_equals,
    hkdf_sha256,
    hmac_sha256,
    sha256,
    xor_bytes,
)
from .machine import canonical_code

__all__ = [
    "SEAL_VERSION",
    "DEFAULT_KID",
    "DEK_SIZE",
    "SealError",
    "derive_kek",
    "wrap_dek",
    "unwrap_dek",
    "seal_document",
    "open_document_dek",
    "doc_signature",
    "document_machine",
    "is_seal",
]

SEAL_VERSION = 2
DEFAULT_KID = "z1"
DEK_SIZE = 32
NONCE_SIZE = 16
TAG_SIZE = 16
SIG_SIZE = 64

_CTX = b"ZTi/font/v2"
_KID_MAX = 32


class SealError(ValueError):
    """封套格式不对 / 认证失败 / 与当前授权不匹配。"""


def _check_kid(kid) -> str:
    if not isinstance(kid, str) or not kid or len(kid) > _KID_MAX:
        raise SealError("字体密钥标识不合法")
    try:
        kid.encode("ascii")
    except UnicodeEncodeError as exc:
        raise SealError("字体密钥标识不合法") from exc
    return kid


def _normalize_machine(machine) -> str:
    text = canonical_code(machine)
    if len(text) < 8:
        raise SealError("机器码不合法")
    return text


def _salt(machine: str) -> bytes:
    return sha256(_CTX + b"|salt|" + machine.encode("ascii"))


def derive_kek(signature: bytes, machine: str, kid: str) -> bytes:
    """由授权签名 + 机器码 + kid 导出封套密钥。"""
    if not isinstance(signature, (bytes, bytearray)) or len(signature) != SIG_SIZE:
        raise SealError("授权签名长度不对")
    kid = _check_kid(kid)
    machine = _normalize_machine(machine)
    return hkdf_sha256(bytes(signature),
                       salt=_salt(machine),
                       info=_CTX + b"|kek|" + kid.encode("ascii"),
                       length=32)


def _keystream(kek: bytes, nonce: bytes) -> bytes:
    return hkdf_sha256(kek, salt=b"", info=_CTX + b"|ct|" + nonce, length=DEK_SIZE)


def _tag(kek: bytes, nonce: bytes, cipher: bytes) -> bytes:
    return hmac_sha256(kek, _CTX + b"|tag|" + nonce + cipher)[:TAG_SIZE]


def wrap_dek(dek: bytes, signature: bytes, machine: str, kid: str = DEFAULT_KID,
             nonce: bytes | None = None) -> dict:
    """把 DEK 包成一份可放进授权文件的封套。"""
    if not isinstance(dek, (bytes, bytearray)) or len(dek) != DEK_SIZE:
        raise SealError("内容密钥必须是 %d 字节" % DEK_SIZE)
    kid = _check_kid(kid)
    nonce = bytes(nonce) if nonce is not None else os.urandom(NONCE_SIZE)
    if len(nonce) != NONCE_SIZE:
        raise SealError("nonce 长度不对")
    kek = derive_kek(signature, machine, kid)
    cipher = xor_bytes(bytes(dek), _keystream(kek, nonce))
    return {
        "v": SEAL_VERSION,
        "kid": kid,
        "n": b64_encode(nonce),
        "c": b64_encode(cipher),
        "t": b64_encode(_tag(kek, nonce, cipher)),
    }


def is_seal(value) -> bool:
    return isinstance(value, dict) and int(value.get("v") or 0) == SEAL_VERSION


def _parse_seal(seal) -> tuple[str, bytes, bytes, bytes]:
    if not isinstance(seal, dict):
        raise SealError("没有字体密钥封套")
    try:
        version = int(seal.get("v"))
    except (TypeError, ValueError) as exc:
        raise SealError("字体密钥封套版本不合法") from exc
    if version != SEAL_VERSION:
        raise SealError("字体密钥封套版本不受支持")
    kid = _check_kid(seal.get("kid"))
    try:
        nonce = b64_decode(seal.get("n"))
        cipher = b64_decode(seal.get("c"))
        tag = b64_decode(seal.get("t"))
    except ValueError as exc:
        raise SealError("字体密钥封套内容不完整") from exc
    if len(nonce) != NONCE_SIZE or len(cipher) != DEK_SIZE or len(tag) != TAG_SIZE:
        raise SealError("字体密钥封套长度不对")
    return kid, nonce, cipher, tag


def unwrap_dek(seal, signature: bytes, machine: str) -> bytes:
    """验封套并取回 DEK。认证失败抛 SealError。"""
    kid, nonce, cipher, tag = _parse_seal(seal)
    kek = derive_kek(signature, machine, kid)
    expected = _tag(kek, nonce, cipher)
    if not constant_time_equals(expected, tag):
        raise SealError("字体密钥封套校验失败（授权或本机信息不匹配）")
    return xor_bytes(cipher, _keystream(kek, nonce))


# ---------------------------------------------------------------------------
# 与授权容器的衔接
# ---------------------------------------------------------------------------

def doc_signature(doc: dict) -> bytes:
    """从授权容器里取出 64 字节签名。"""
    if not isinstance(doc, dict):
        raise SealError("授权容器不是对象")
    try:
        raw = b64_decode(doc.get("sig"))
    except ValueError as exc:
        raise SealError("授权签名不是合法的 base64") from exc
    if len(raw) != SIG_SIZE:
        raise SealError("授权签名长度不对")
    return raw


def document_machine(doc: dict) -> str:
    payload = doc.get("payload") if isinstance(doc, dict) else None
    if not isinstance(payload, dict):
        raise SealError("授权容器里没有载荷")
    return _normalize_machine(payload.get("machine"))


def seal_document(doc: dict, dek: bytes, kid: str = DEFAULT_KID,
                  nonce: bytes | None = None) -> dict:
    """给授权容器补上封套（就地复制，不改原对象）。签发端用。"""
    if not isinstance(doc, dict):
        raise SealError("授权容器不是对象")
    machine = document_machine(doc)
    signature = doc_signature(doc)
    sealed = dict(doc)
    sealed["seal"] = wrap_dek(dek, signature, machine, kid=kid, nonce=nonce)
    return sealed


def open_document_dek(doc: dict, machine: str | None = None) -> bytes:
    """客户端用：验封套并取回 DEK。

    关键：**优先用调用方传入的"本机机器码"派生 KEK**，而不是授权里写的
    机器码。服务端签发封套时用的就是激活请求里的机器码，所以在原机器上
    两者相同、能解开；把 license.dat 拷到另一台电脑，即使把机器码校验
    补丁掉，用本机机器码算出的 KEK 也对不上，认证标签直接失败。

    machine 省略时才退回授权里的机器码（仅供签发端/测试自检使用）。
    """
    if not isinstance(doc, dict):
        raise SealError("授权容器不是对象")
    seal = doc.get("seal")
    if not is_seal(seal):
        raise SealError("这份授权里没有字体密钥封套")
    signature = doc_signature(doc)
    owner = document_machine(doc)
    target = _normalize_machine(machine) if machine is not None else owner
    if machine is not None and target != owner:
        raise SealError("授权绑定的机器与当前机器不一致")
    return unwrap_dek(seal, signature, target)

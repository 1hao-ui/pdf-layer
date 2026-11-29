# -*- coding: utf-8 -*-
"""加固层用的对称密码原语（只用标准库）。

为什么不引第三方库
------------------
本包要打进 300MB 的 exe，多一个带二进制的密码库就多三份风险（3.14 轮子、
PyInstaller 收集、杀软误报）。这里只需要 HKDF / HMAC / 常量时间比较，
用 hashlib + hmac 就能实现，且能通过 RFC 5869 官方测试向量。

这里**不是**通用密码库：只有加固层需要的几个函数，参数都是 bytes。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac

__all__ = [
    "sha256",
    "hkdf_sha256",
    "hmac_sha256",
    "xor_bytes",
    "constant_time_equals",
    "b64_encode",
    "b64_decode",
]


def sha256(data: bytes) -> bytes:
    return hashlib.sha256(bytes(data)).digest()


def _hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(bytes(key), bytes(data), hashlib.sha256).digest()


def hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """RFC 5869 HKDF-SHA256（extract + expand）。

    salt 为空时按 RFC 用 HashLen 个 0 作为盐；HMAC 的 key 为空串与全 0
    在填充后等价，所以这里直接用 b"" 也是标准行为。
    """
    if length <= 0:
        return b""
    if length > 255 * 32:
        raise ValueError("HKDF 输出过长")
    prk = _hmac(bytes(salt or b""), bytes(ikm))
    out = bytearray()
    block = b""
    counter = 1
    while len(out) < length:
        block = _hmac(prk, block + bytes(info) + bytes([counter]))
        out += block
        counter += 1
    return bytes(out[:length])


def hmac_sha256(key: bytes, data: bytes) -> bytes:
    return _hmac(key, data)


def xor_bytes(a: bytes, b: bytes) -> bytes:
    """等长异或。长度不等时抛 ValueError，避免静默截断。"""
    if len(a) != len(b):
        raise ValueError("异或长度不一致")
    return bytes(x ^ y for x, y in zip(a, b))


def constant_time_equals(a: bytes, b: bytes) -> bool:
    return hmac.compare_digest(bytes(a), bytes(b))


def b64_encode(data: bytes) -> str:
    return base64.b64encode(bytes(data)).decode("ascii")


def b64_decode(text: str) -> bytes:
    """严格 base64 解码；非法输入统一抛 ValueError。"""
    if not isinstance(text, str) or not text:
        raise ValueError("base64 内容为空")
    try:
        return base64.b64decode(text.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise ValueError("base64 内容非法") from exc

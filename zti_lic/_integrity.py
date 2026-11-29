# -*- coding: utf-8 -*-
"""代码完整性自检：用签名清单比对关键函数的字节码。

为什么是"函数字节码"而不是"文件哈希"
------------------------------------
PyInstaller 把 .py 编译进 PYZ，磁盘上没有独立的 .pyc 可哈希；而直接哈希 exe
（300MB）会击穿"启动 < 100ms"红线。折中方案：只挑 10 来个**关键函数**
（验签、解封、字体解密、门禁、指纹），对它们的 code object 做规范化摘要。
每个约 0.1ms，总开销 < 2ms。

清单为什么要签名
----------------
只放哈希的话，破解者改完代码再重算哈希写回清单即可。清单用 Ed25519 私钥
签名，客户端只有公钥 —— 改一个字都会验签失败。攻击者要么拿到私钥（不可能），
要么连"校验清单"这段逻辑一起 patch（比改一行跳转难得多）。

清单不存在时
------------
失败开放（不阻断），只记日志。这样源码运行、开发调试、以及忘记跑
`tools/build_manifest.py` 的构建都不会因为加固层而打不开。
清单存在但校验失败 → 失败关闭（字体密钥不推导），但仍然不弹窗、不退出。
"""

from __future__ import annotations

import hashlib
import json
import threading
import types

from ._crypto import b64_decode
from ._ed25519 import verify as _verify_signature

__all__ = [
    "ANCHORS",
    "digest_function",
    "collect",
    "signed_bytes",
    "verify",
    "reset_cache",
]

# 关键函数的锚点。这些函数任何一行被改，都应当被清单抓到。
ANCHORS = (
    ("zti_lic.guard", "check"),
    ("zti_lic.guard", "require"),
    ("zti_lic.guard", "should_bypass"),
    ("zti_lic.license", "verify"),
    ("zti_lic.license", "validate"),
    ("zti_lic._crypto", "hkdf_sha256"),
    ("zti_lic._seal", "derive_kek"),
    ("zti_lic._seal", "unwrap_dek"),
    ("zti_lic._seal", "open_document_dek"),
    ("zti_lic._attest", "report"),
    ("zti_lic._attest", "runtime_ok"),
    ("zti_lic._clock", "effective_today"),
    ("zti_lic.fonts", "unseal"),
    ("zti_lic.fonts", "ensure_unsealed"),
    ("zti_lic.machine", "machine_code"),
    ("zti_lic.machine", "_digest"),
    ("zti_lic.store", "atomic_write"),
    ("zti_lic.store", "load_license"),
    ("zti_lic.store", "_load_doc"),
    ("zti_lic.license", "sig_bytes"),
    ("zti_lic.sealrefresh", "refresh_seal"),
)

_CACHE: bool | None = None
_LOCK = threading.Lock()


def _feed_code(h, code: types.CodeType) -> None:
    """把 code object 里与"逻辑"有关的字段喂给哈希。

    刻意排除 co_filename / co_firstlineno / co_linetable：
      · co_filename 在源码态是绝对路径、打包态是 PYZ 内的虚拟路径；
      · 行号会随无关的排版变动，不代表逻辑被改。
    其余字段（字节码、常量、变量名、嵌套函数）全部纳入。
    """
    h.update(code.co_code)
    h.update(repr((
        code.co_argcount,
        getattr(code, "co_posonlyargcount", 0),
        code.co_kwonlyargcount,
        code.co_nlocals,
        code.co_stacksize,
        code.co_flags,
        code.co_name,
        code.co_qualname,
    )).encode("utf-8", "replace"))
    for seq in (code.co_names, code.co_varnames, code.co_freevars, code.co_cellvars):
        h.update(repr(tuple(seq)).encode("utf-8", "replace"))
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            h.update(b"<code>")
            _feed_code(h, const)
        else:
            h.update(repr(const).encode("utf-8", "replace"))
        h.update(b"\x1f")


def digest_function(func) -> str:
    """一个函数的规范化 SHA-256（hex）。"""
    code = getattr(func, "__code__", None)
    if not isinstance(code, types.CodeType):
        raise TypeError("不是可摘要的函数：%r" % (func,))
    h = hashlib.sha256(b"ZTi-code-v1\x00")
    _feed_code(h, code)
    return h.hexdigest()


def _resolve(module_name: str, attr: str):
    import importlib
    module = importlib.import_module(module_name)
    return getattr(module, attr)


def collect(anchors=ANCHORS, resolve=_resolve) -> dict:
    """采集所有锚点的摘要。失败的锚点会抛异常，由 verify 统一处理。"""
    out = {}
    for module_name, attr in anchors:
        func = resolve(module_name, attr)
        out["%s:%s" % (module_name, attr)] = digest_function(func)
    return out


def signed_bytes(build: str, digests: dict) -> bytes:
    """清单签名对象：稳定的规范化 JSON。"""
    blob = json.dumps({"build": build, "digests": digests},
                      sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return blob.encode("utf-8")


def _load_manifest():
    from . import _manifest
    return {
        "build": getattr(_manifest, "BUILD_ID", ""),
        "digests": getattr(_manifest, "DIGESTS", {}) or {},
        "sig": getattr(_manifest, "SIG", ""),
    }


def verify(manifest=None, collect_fn=collect, public_key=None) -> bool:
    """校验清单；清单缺失返回 True（失败开放）。

    任何异常都收敛成 False，不向上抛。
    """
    global _CACHE
    with _LOCK:
        if _CACHE is not None and manifest is None and collect_fn is collect:
            return _CACHE

        result = _verify_uncached(manifest, collect_fn, public_key)
        if manifest is None and collect_fn is collect:
            _CACHE = result
        return result


def _verify_uncached(manifest, collect_fn, public_key) -> bool:
    try:
        if manifest is None:
            manifest = _load_manifest()
        digests = manifest.get("digests") or {}
        if not digests:
            # 源码态放行（开发调试）；打包态缺清单 = 构建不合格，
            # 同时也防止攻击者"删掉清单"来绕过校验。
            try:
                from . import paths
                return not paths.is_frozen()
            except Exception:
                return True

        if public_key is None:
            from ._pubkey import PUBLIC_KEY
            public_key = PUBLIC_KEY
        try:
            signature = b64_decode(manifest.get("sig"))
        except ValueError:
            return False
        message = signed_bytes(manifest.get("build", ""), digests)
        if not _verify_signature(signature, message, public_key):
            return False

        computed = collect_fn()
        if set(computed) != set(digests):
            return False
        for name, expected in digests.items():
            if computed.get(name) != expected:
                return False
        return True
    except Exception:
        return False


def reset_cache() -> None:
    global _CACHE
    with _LOCK:
        _CACHE = None

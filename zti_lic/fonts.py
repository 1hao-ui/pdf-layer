# -*- coding: utf-8 -*-
"""手写字体加密：打包时封存，授权通过后才解密。

为什么要做
----------
ZTi-Han / ZTi-Sym 是真人手写的字形，是这个产品最核心的东西。
打包成绿色版后，`_internal\\字体输出\\*.ttf` 是明文文件——任何人拷走文件夹
就能直接装进 Word / Photoshop 用，甚至换个名字拿去卖。

1.2 的做法是"一个写死的密钥 + 一个加密块"。它能挡住拷文件夹的人，但密钥
就在 `_fontkey.py` 里，AI 逆向几分钟就能拿到。1.3 起：

    只发 v2 块      DEK 由服务端签发，用授权签名封套；二进制里没有可用密钥
    v1 块          明确拒绝，避免 1.2 的旧包变成免授权入口

运行时流程
----------
    · 授权通过 → 用授权签名 + 机器码解开 DEK → 解密还原到渲染器要找的位置
    · 退出时 → 删掉还原出来的文件；下次启动先清残留

渲染链路（hwrender / symbols / fontcal）**一行都不用改** —— 它们本来就按
`_MEIPASS/字体输出/ZTi-Han/pass2.ttf` 这样的路径找文件，我们把文件放回去即可。

三道闸门
--------
v2 解封前要同时满足：授权签名有效（_seal）、运行环境没被调试/注入
（_attest）、关键代码没被改（_integrity）。任何一项不过就不推导密钥，
结果是"字体还原失败 → 渲染回退到开源字体"，程序照常启动、不弹窗、不退出。
"""

from __future__ import annotations

import hashlib
import os
import struct
import sys
import threading
import zlib

from ._fontkey import BLOB_NAME

__all__ = [
    "seal",
    "unseal",
    "ensure_unsealed",
    "cleanup",
    "is_sealed_build",
    "blob_path",
    "blob_kid",
    "fonts_root",
    "font_dirs",
    "read_blob_header",
    "describe",
    "FontKeyError",
    "BLOB_VERSION_V2",
]

_MAGIC = b"ZTIFONT"
BLOB_VERSION_V2 = 2
_MARKER = ".unsealed"
_FONT_DIRS = ("ZTi-Han", "ZTi-Sym")
_EXT = (".ttf", ".otf")
_KID_MAX = 32


def font_dirs(fonts_dir: str | None = None) -> tuple[str, ...]:
    """要封存/还原的字库目录：内置两套 + 注册表里**启用**的自建库。

    只认 `字体输出/字库索引.json` 里登记过的目录；`_` 开头的留档目录、
    已停用的库、以及索引里没有的杂目录都不进包——发布包里的字体永远是
    「程序真会用到的那几套」。
    """
    base = list(_FONT_DIRS)
    root = fonts_dir or fonts_root()
    try:
        import json
        with open(os.path.join(root, "字库索引.json"), encoding="utf-8") as f:
            data = json.load(f)
        for lib in data.get("libraries") or []:
            if lib.get("enabled") is False:
                continue
            d = lib.get("dir") or lib.get("id")
            if not d or d.startswith("_") or "/" in d or "\\" in d:
                continue
            if os.path.isdir(os.path.join(root, d)):
                base.append(d)
    except Exception:
        pass
    out: list[str] = []
    for d in base:
        if d not in out:
            out.append(d)
    return tuple(out)

_lock = threading.Lock()
_unsealed_files: list[str] = []
_atexit_registered = False
_watchdog_started = False
_watchdog_stop = threading.Event()


class FontKeyError(ValueError):
    """字体加密块需要授权密钥，但当前上下文给不出来。"""


# ---------------------------------------------------------------------------
# 位置
# ---------------------------------------------------------------------------

def fonts_root() -> str:
    """「字体输出」目录：优先 _MEIPASS（打包态），否则源码树。"""
    mei = getattr(sys, "_MEIPASS", None)
    if mei:
        return os.path.join(mei, "字体输出")
    here = os.path.dirname(os.path.abspath(__file__))
    app = os.path.dirname(os.path.dirname(here))
    return os.path.normpath(os.path.join(app, os.pardir, "字体输出"))


def blob_path() -> str | None:
    """加密块路径；不存在返回 None。"""
    candidates = [
        os.path.join(fonts_root(), BLOB_NAME),
        os.path.join(fonts_root(), "_sealed", BLOB_NAME),
    ]
    app = getattr(sys, "_MEIPASS", None)
    if app:
        candidates.append(os.path.join(app, BLOB_NAME))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def is_sealed_build() -> bool:
    """当前是否是"字体已加密"的打包版。"""
    return blob_path() is not None


# ---------------------------------------------------------------------------
# 加密块格式
# ---------------------------------------------------------------------------
#
#   v1  magic b"ZTIFONT1" + u16 version + u16 count + entries + payload
#   v2  magic b"ZTIFONT2" + u16 version + u8 kid_len + kid + u16 count
#       + entries + payload
#
#   entry: u16 name_len, name(utf-8), u32 size, u32 crc32
#
# 加密：keystream = SHAKE-256(key || 头字节) 取等长，与明文做大整数异或。
# 头部不加密（里面没有内容），但参与密钥导出，改头会导致解密出垃圾并被 CRC 抓到。

def _keystream(key: bytes, header: bytes, length: int) -> bytes:
    return hashlib.shake_256(key + header).digest(length)


def _xor(data: bytes, stream: bytes) -> bytes:
    """大整数异或 —— 比逐字节循环快两个数量级。"""
    if not data:
        return b""
    n = len(data)
    return (int.from_bytes(data, "little")
            ^ int.from_bytes(stream, "little")).to_bytes(n, "little")


# ---------------------------------------------------------------------------
# 封存（构建期）
# ---------------------------------------------------------------------------

def _collect_entries(fonts_dir: str) -> list[tuple[str, bytes]]:
    entries = []
    for sub in font_dirs(fonts_dir):
        directory = os.path.join(fonts_dir, sub)
        if not os.path.isdir(directory):
            continue
        for name in sorted(os.listdir(directory)):
            if not name.lower().endswith(_EXT):
                continue
            path = os.path.join(directory, name)
            if not os.path.isfile(path):
                continue
            with open(path, "rb") as f:
                entries.append((sub + "/" + name, f.read()))
    return entries


def _build_header(entries, kid: str | None) -> bytes:
    kid_raw = (kid or "z1").encode("ascii")
    if not 1 <= len(kid_raw) <= _KID_MAX:
        raise ValueError("kid 长度不合法")
    header = _MAGIC + b"2"
    header += struct.pack("<H", BLOB_VERSION_V2) + bytes([len(kid_raw)]) + kid_raw
    header += struct.pack("<H", len(entries))
    for name, data in entries:
        raw = name.encode("utf-8")
        header += struct.pack("<H", len(raw)) + raw
        header += struct.pack("<II", len(data), zlib.crc32(data) & 0xFFFFFFFF)
    return header


def seal(fonts_dir: str, out_path: str | None = None,
         verbose: bool = False, dek: bytes | None = None,
         kid: str | None = None) -> dict:
    """把 fonts_dir 下的字体加密成一块（**只生成 v2，必须提供 DEK**）。

    DEK 由服务端持有；构建机从 `keys/font_dek_<kid>.txt` 读取后传进来。
    这样发布包里不存在任何能独立解密字体的密钥。

    返回 {"path","files","bytes","version","kid"}。
    """
    entries = _collect_entries(fonts_dir)
    if not entries:
        raise FileNotFoundError("没找到任何字体文件：%s" % fonts_dir)
    if dek is None:
        raise ValueError(
            "必须提供 32 字节内容密钥（DEK）：先运行 tools/seal_fonts.py，"
            "构建时从 keys/font_dek_<kid>.txt 读取")
    dek = bytes(dek)
    if len(dek) != 32:
        raise ValueError("dek 必须是 32 字节")
    kid_text = (kid or "z1").strip() or "z1"
    key, version = dek, BLOB_VERSION_V2

    header = _build_header(entries, kid_text)
    plain = b"".join(data for _name, data in entries)
    cipher = _xor(plain, _keystream(key, header, len(plain)))

    out_path = out_path or os.path.join(fonts_dir, BLOB_NAME)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(header)
        f.write(cipher)

    info = {"path": out_path, "files": len(entries),
            "bytes": len(plain), "header": len(header),
            "version": version, "kid": kid_text}
    if verbose:
        print("已封存 %d 个字体 / %.2f MB -> %s（v%d%s）"
              % (len(entries), len(plain) / 1048576, out_path, version,
                 "，kid=%s" % kid_text if kid_text else ""))
    return info


# ---------------------------------------------------------------------------
# 解密（运行期）
# ---------------------------------------------------------------------------

def read_blob_header(path: str) -> dict:
    """解析加密块头部，返回 {"version","kid","entries","header_len"}。"""
    with open(path, "rb") as f:
        head = f.read(8)
        if len(head) < 8 or head[:7] != _MAGIC:
            raise ValueError("不是本程序的字体数据块")
        if head[7:8] == b"1":
            version, count = struct.unpack("<HH", f.read(4))
            kid = None
        elif head[7:8] == b"2":
            version = struct.unpack("<H", f.read(2))[0]
            kid_len = f.read(1)
            if not kid_len:
                raise ValueError("字体数据块头部不完整")
            kid = f.read(kid_len[0]).decode("ascii", "replace")
            count = struct.unpack("<H", f.read(2))[0]
        else:
            raise ValueError("字体数据块版本无法识别")
        entries = []
        for _ in range(count):
            raw_len = f.read(2)
            if len(raw_len) != 2:
                raise ValueError("字体数据块头部不完整")
            name_len = struct.unpack("<H", raw_len)[0]
            name = f.read(name_len).decode("utf-8")
            size, crc = struct.unpack("<II", f.read(8))
            entries.append((name, size, crc))
        header_len = f.tell()
    return {"version": version, "kid": kid, "entries": entries,
            "header_len": header_len}


def blob_kid(blob: str | None = None) -> str | None:
    """当前字体块的 kid（v1 返回 None）。"""
    blob = blob or blob_path()
    if not blob:
        return None
    try:
        return read_blob_header(blob)["kid"]
    except (OSError, ValueError):
        return None


def unseal(blob: str | None = None, target_root: str | None = None,
           dek: bytes | None = None) -> list[str]:
    """把加密块解密还原成字体文件，返回写出的路径列表。

    只接受 v2 块，且必须传入 32 字节 dek；v1 块或缺少 dek 一律抛 FontKeyError。
    """
    blob = blob or blob_path()
    if not blob:
        return []
    target_root = target_root or os.path.dirname(os.path.abspath(blob))

    with open(blob, "rb") as f:
        raw = f.read()
    info = read_blob_header(blob)
    if info["version"] < BLOB_VERSION_V2:
        raise FontKeyError(
            "这是 1.2 的旧版字体块（v1，静态密钥），1.3 不再支持。"
            "请使用 1.3 的完整安装包（会用明文 TTF 重新封存成 v2）。")
    if dek is None or len(dek) != 32:
        raise FontKeyError("字体已用授权密钥加密，当前没有可用密钥")
    key = bytes(dek)

    header = raw[:info["header_len"]]
    cipher = raw[info["header_len"]:]
    plain = _xor(cipher, _keystream(key, header, len(cipher)))

    written = []
    offset = 0
    for name, size, crc in info["entries"]:
        data = plain[offset:offset + size]
        offset += size
        if len(data) != size or (zlib.crc32(data) & 0xFFFFFFFF) != crc:
            raise ValueError("字体数据校验失败：%s" % name)
        path = os.path.join(target_root, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        written.append(path)
    return written


def _watchdog() -> None:
    """后台看门狗：启动后再附加调试器/注入时，把已还原的字体删掉。

    反调试只在解封前查一次；有人可能在程序跑起来后再挂调试器去 dump 明文。
    这个线程每 15 秒复查一次，命中就删字体并退出。它挡不住能改线程的人，
    但把"attach 之后慢慢翻目录"的窗口关掉了。
    """
    import time
    while not _watchdog_stop.wait(15):
        try:
            from . import _attest
            if not _attest.runtime_ok(force=True):
                cleanup()
                return
        except Exception:
            continue


def _start_watchdog() -> None:
    global _watchdog_started
    if _watchdog_started or not getattr(sys, "frozen", False):
        return
    _watchdog_started = True
    try:
        thread = threading.Thread(target=_watchdog, name="zti-guard",
                                  daemon=True)
        thread.start()
    except Exception:
        _watchdog_started = False


def _runtime_trusted() -> tuple[bool, str]:
    """反调试 + 代码完整性。任何一项不过，字体密钥就不该被推导。"""
    try:
        from . import _attest
        if not _attest.runtime_ok():
            return False, "运行环境自检未通过"
    except Exception as exc:
        return False, "运行环境自检异常：%r" % (exc,)
    try:
        from . import _integrity
        if not _integrity.verify():
            return False, "代码完整性校验未通过"
    except Exception as exc:
        return False, "代码完整性校验异常：%r" % (exc,)
    return True, ""


def _remove(paths: list[str]) -> int:
    removed = 0
    for path in paths:
        try:
            os.unlink(path)
            removed += 1
        except OSError:
            pass
    return removed


def _cleanup_stale(target_root: str) -> None:
    """清掉上次异常退出留下的明文（先清再解密，避免长期滞留）。"""
    for sub in font_dirs(target_root):
        directory = os.path.join(target_root, sub)
        if not os.path.isdir(directory):
            continue
        for name in os.listdir(directory):
            if name.lower().endswith(_EXT):
                try:
                    os.unlink(os.path.join(directory, name))
                except OSError:
                    pass


def cleanup() -> int:
    """删除本次还原出来的字体文件，返回删掉的个数。"""
    global _unsealed_files
    with _lock:
        paths = list(_unsealed_files)
        _unsealed_files = []
    if not paths:
        return 0
    removed = _remove(paths)
    # 目录空了就一并删掉，避免留下空壳目录
    for path in paths:
        directory = os.path.dirname(path)
        try:
            if os.path.isdir(directory) and not os.listdir(directory):
                os.rmdir(directory)
        except OSError:
            pass
    root = os.path.dirname(os.path.dirname(paths[0])) if paths else None
    if root:
        try:
            marker = os.path.join(root, _MARKER)
            if removed == len(paths):
                os.unlink(marker)
        except OSError:
            pass
    return removed


def ensure_unsealed(doc: dict | None = None, product: str = "ziti",
                    app_version: str | None = None) -> bool:
    """确保字体文件可用。幂等、线程安全。

    · 非打包态（源码运行）：字体本来就是明文，直接返回 True；
    · 没有加密块：说明这版没加密，也返回 True；
    · v2 块：必须传授权容器 doc，先在本地重新验签 + 校验本机机器码，
      再用**本机机器码**派生的 KEK 解封套。即使有人把 guard.require 补丁掉，
      字体这条路径仍然要求"授权有效 + 是这台机器 + 环境可信 + 代码没改"，
      缺一项就抛 FontKeyError，由 guard 记录日志并回退到开源字体。
    """
    global _atexit_registered, _unsealed_files

    blob = blob_path()
    if blob is None:
        return True                      # 源码态或未加密的包

    if not getattr(sys, "_MEIPASS", None):
        return True                      # 源码态不做解密

    target_root = os.path.dirname(os.path.abspath(blob))

    with _lock:
        if _unsealed_files:
            return True                  # 本次已经还原过

        try:
            from . import _console
            _console.debug_log("fonts: 开始解封 %s" % blob)
        except Exception:
            pass
        header = read_blob_header(blob)
        dek = None
        if header["version"] >= BLOB_VERSION_V2:
            if doc is None:
                raise FontKeyError("字体已加密：缺少授权信息")
            from . import _clock, _seal, license as lic, machine as machine_mod
            from ._pubkey import PUBLIC_KEY
            local_machine = machine_mod.machine_code()
            effective_today = _clock.effective_today()
            try:
                from . import _console
                _console.debug_log("fonts: 校验授权与本机 %s" % local_machine)
            except Exception:
                pass
            # 关键：不信任调用方已经校验过 —— 字体路径自己再验一遍签名、
            # 产品、期限和**本机机器码**，并让封套的 KEK 也必须用本机机器码。
            try:
                lic.validate(doc, product=product,
                             machine_code=local_machine,
                             public_key=PUBLIC_KEY,
                             app_version=app_version,
                             today=effective_today)
            except Exception as exc:
                raise FontKeyError("授权校验未通过：%s"
                                   % getattr(exc, "message", exc)) from exc
            try:
                from . import _console
                _console.debug_log("fonts: 授权校验通过，准备解封套")
            except Exception:
                pass
            seal = doc.get("seal") or {}
            if header.get("kid") and seal.get("kid") != header["kid"]:
                raise FontKeyError("字体密钥版本与授权不匹配（kid）")
            dek = _seal.open_document_dek(doc, machine=local_machine)
            try:
                from . import _console
                _console.debug_log("fonts: 封套已解开，开始环境/完整性自检")
            except Exception:
                pass

            trusted, why = _runtime_trusted()
            if not trusted:
                try:
                    from . import _console
                    _console.debug_log("fonts: 拒绝解封（%s）" % why)
                except Exception:
                    pass
                raise FontKeyError(why)
            try:
                from . import _console
                _console.debug_log("fonts: 自检通过，开始还原 %s" % target_root)
            except Exception:
                pass

        _cleanup_stale(target_root)
        written = unseal(blob, target_root, dek=dek)
        _unsealed_files = written

        try:
            import datetime as _dt
            with open(os.path.join(target_root, _MARKER), "w",
                      encoding="utf-8") as f:
                f.write("%d %s\n" % (os.getpid(),
                                     _dt.datetime.now().isoformat(timespec="seconds")))
        except OSError:
            pass

        if not _atexit_registered:
            import atexit
            atexit.register(cleanup)
            _atexit_registered = True
        _start_watchdog()
        return True


def describe() -> str:
    """给诊断用的文字说明。"""
    blob = blob_path()
    if blob is None:
        return "字体未加密（源码态或未封存的包），直接从磁盘读取 TTF"
    try:
        info = read_blob_header(blob)
        version, kid = info["version"], info["kid"]
    except (OSError, ValueError):
        version, kid = 0, None
    if version >= BLOB_VERSION_V2:
        return "字体已加密 v2（kid=%s）：%s，需授权密钥" % (kid or "?", blob)
    return "字体是旧版 v1 块（1.3 不支持，请用 1.3 完整安装包）：%s" % blob

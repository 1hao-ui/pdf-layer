# -*- coding: utf-8 -*-
"""旧授权补封套（1.3 升级兼容）。

1.2 的授权里没有字体密钥封套。升级到 1.3 后第一次启动，客户端拿现有授权
去 `/api/seal` 换一份封套：服务端验签通过才给，**不需要卡密、不需要重新购买**。
换上后完整手写字体恢复；断网时先降级运行（开源字体），下次联网自动补。

安全边界
--------
这个接口只对"已经有效的授权"开放，且封套仍然绑定授权签名和机器码。
它不会让没有授权的人得到密钥；最坏情况是有人拿一份有效授权在自己的机器上
换到密钥 —— 那他本来就能在授权期内使用字体。
"""

from __future__ import annotations

import os

from . import _endpoint, _seal, fonts, license as lic, net, store
from .errors import LicenseError, Reason

__all__ = ["refresh_seal", "NO_NETWORK_ENV"]

NO_NETWORK_ENV = "ZTI_NO_NETWORK"


def _offline() -> bool:
    return os.environ.get(NO_NETWORK_ENV) == "1"


def refresh_seal(doc: dict, timeout: float | None = None) -> dict:
    """用现有有效授权换一份字体密钥封套，成功返回补好 seal 的容器（已落盘）。"""
    if _offline():
        raise LicenseError(Reason.INTERNAL, "已禁用联网")
    if not isinstance(doc, dict):
        raise LicenseError(Reason.MALFORMED, "授权文件结构不完整")
    try:
        sig = lic.sig_bytes(doc)
        machine_str = _seal.document_machine(doc)
    except Exception as exc:
        raise LicenseError(Reason.MALFORMED,
                           "授权文件结构不完整：%s" % exc) from exc

    kid = fonts.blob_kid() or _seal.DEFAULT_KID
    payload = {
        "license": doc,
        "machine": machine_str,
        "kid": kid,
    }
    result = net.post_json(_endpoint.seal_endpoint(), payload,
                           timeout=timeout if timeout is not None else _endpoint.TIMEOUT)
    if result.kind == "network":
        raise LicenseError(
            Reason.INTERNAL,
            "无法连接激活服务器（%s）。\n"
            "完整手写字体需要联网补一次密钥；联网后重启程序会自动完成。"
            % result.message)
    if not result.ok:
        raise LicenseError(Reason.INTERNAL,
                           result.message or "服务器没有返回字体密钥")

    seal = result.get("seal")
    if isinstance(seal, dict) and seal.get("kid") != kid:
        raise LicenseError(
            Reason.MALFORMED,
            "服务端返回的字体密钥版本（%s）与本程序（%s）不一致，"
            "请把软件更新到最新版。" % (seal.get("kid"), kid))
    # 先在本地验一遍，确认服务端给的东西真的能解开，再落盘
    _seal.unwrap_dek(seal, sig, machine_str)

    updated = dict(doc)
    updated["seal"] = seal
    store.save_license(updated)
    return updated

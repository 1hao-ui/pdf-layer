# -*- coding: utf-8 -*-
"""llm_client.py — 「自动做题」的大模型接入（OpenAI 兼容 Chat Completions）。

做题模块本身不内置模型：它负责「划题区 + 出做题提示词 + 把答案写成手写」，
真正答题的 AI 有两种接法：
  1. **外部 AI 调用本服务的接口**（POST /worksheet/analyze → prompt → answer）；
  2. **本模块直接调模型**：配置好 OpenAI 兼容端点后，POST /worksheet/solve
     或 `py -3 做题.py solve` 就能一步完成「划题 → AI 作答 → 手写写回 PDF」。

配置优先级：环境变量 > 配置文件（pdf-layer/llm.json 或 ~/.handwrite_llm.json）> 默认值
--------------------------------------------------------------------
    HANDWRITE_LLM_BASE_URL   默认 https://api.deepseek.com/v1
    HANDWRITE_LLM_API_KEY    必填（也兼容 OPENAI_API_KEY / DEEPSEEK_API_KEY）
    HANDWRITE_LLM_MODEL      默认 deepseek-chat
    HANDWRITE_LLM_TIMEOUT    默认 300 秒（题多/难题时模型可能要写很久；
                             图形界面「AI 设置」里也能改，存进 llm.json）
    HANDWRITE_LLM_VISION     1/0，是否把扫描件题干截图作为图片发给模型
                             （默认 1：视觉模型效果最好；纯文本模型可设 0）
    HANDWRITE_LLM_MAX_TOKENS 默认 8192（题多时 2048 会把答案截断；
                             图形界面「AI 设置」里也能改）

配置文件 llm.json 示例（放在 pdf-layer 下，别提交到公开仓库）：
    {"provider": "deepseek", "api_key": "sk-...",
     "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"}

普通用户不用记地址和模型名：程序内置了常见服务商（DeepSeek / 通义千问 /
Kimi / 智谱 GLM / 豆包 / 硅基流动 / 腾讯混元 / MiniMax / 阶跃 /
百度千帆 / OpenRouter / OpenAI / Gemini），在「AI 设置」里选服务商、
粘贴 API Key 即可；地址与模型会自动带出，也能「获取模型」实时刷新。
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"
DEFAULT_TIMEOUT = 300.0          # 题多/难题时模型可能要写几分钟，别过早掐断
DEFAULT_MAX_TOKENS = 8192        # 整份作业一次性作答时的兜底上限（旧接口用）
# 逐题作答时的单题输出上限：一道题的答案远用不到 8192；单题封顶后，长题
# 只会浪费自己那一道的额度，不会把整份作业的 token 预算一次性吃光。
DEFAULT_QUESTION_MAX_TOKENS = 3072
# 用户可填的上限天花板。原来卡在 32768，长题（多页推导、带大量公式）写
# 到一半就 finish=length；放到 100000 让设置项能直接开到百万级以内。
MAX_TOKENS_CAP = 100000

# 自有 User-Agent：不少网关（Cloudflare 前置）会直接 403 掉 urllib 默认的
# "Python-urllib/x.y"（OpenCode 返回 error code: 1010）。
DEFAULT_UA = "ZTi-Handwriting/2.0"

# OpenCode Go 网关要求每个会话带稳定 ID，否则 400 MissingSessionID。
_OPENCODE_HOSTS = ("opencode.ai", "www.opencode.ai")
_SESSION_ID = "zti-" + uuid.uuid4().hex

# ---------------------------------------------------------------- 服务商预设
# 设计目标：普通用户**只填 API Key**。选一个服务商 → base_url 和推荐模型自动带出。
# models 第一项是该服务商的推荐模型；界面上的「获取模型」会实时拉 /models
# 纠正过期/改名的模型，所以这里不必追着官方发布节奏改。
# key_url 只用于界面上的「去哪拿 Key」按钮。
PROVIDERS = [
    {"id": "deepseek", "name": "DeepSeek（推荐）",
     "base_url": "https://api.deepseek.com/v1",
     "models": ["deepseek-v4-pro", "deepseek-flash", "deepseek-reasoner", "deepseek-chat"],
     "key_url": "https://platform.deepseek.com/api_keys"},
    {"id": "qwen", "name": "通义千问（阿里云百炼）",
     "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
     "models": ["qwen4-max", "qwen3.8-flash", "qwen-plus"],
     "key_url": "https://bailian.console.aliyun.com/"},
    {"id": "kimi", "name": "Kimi（月之暗面）",
     "base_url": "https://api.moonshot.cn/v1",
     "models": ["kimi-k3", "kimi-k3.1-pro", "kimi-k2.7-code"],
     "key_url": "https://platform.moonshot.cn/console/api-keys"},
    {"id": "glm", "name": "智谱 GLM",
     "base_url": "https://open.bigmodel.cn/api/paas/v4",
     "models": ["glm-5.3", "glm-5.2", "glm-4.6"],
     "key_url": "https://open.bigmodel.cn/usercenter/apikeys"},
    {"id": "doubao", "name": "豆包（火山方舟）",
     "base_url": "https://ark.cn-beijing.volces.com/api/v3",
     "models": ["doubao-seed-2-1-pro-260915"],
     "key_url": "https://console.volcengine.com/ark"},
    {"id": "siliconflow", "name": "硅基流动 SiliconFlow",
     "base_url": "https://api.siliconflow.cn/v1",
     "models": ["deepseek-ai/DeepSeek-V3", "Qwen/Qwen3-235B-A22B"],
     "key_url": "https://cloud.siliconflow.cn/account/ak"},
    {"id": "hunyuan", "name": "腾讯混元",
     "base_url": "https://api.hunyuan.cloud.tencent.com/v1",
     "models": ["hunyuan-turbos-latest", "hunyuan-t1-latest"],
     "key_url": "https://console.cloud.tencent.com/hunyuan/api-key"},
    {"id": "minimax", "name": "MiniMax",
     "base_url": "https://api.minimax.chat/v1",
     "models": ["MiniMax-M3.1-Flash", "MiniMax-M3"],
     "key_url": "https://platform.minimaxi.com/user-center/basic-information/interface-key"},
    {"id": "stepfun", "name": "阶跃星辰 StepFun",
     "base_url": "https://api.stepfun.com/v1",
     "models": ["step-5-preview", "step-2-16k"],
     "key_url": "https://platform.stepfun.com/interface-key"},
    {"id": "qianfan", "name": "百度千帆（文心）",
     "base_url": "https://qianfan.baidubce.com/v2",
     "models": ["ernie-4.5-turbo-128k"],
     "key_url": "https://console.bce.baidu.com/iam/#/iam/apikey/list"},
    {"id": "openrouter", "name": "OpenRouter（聚合）",
     "base_url": "https://openrouter.ai/api/v1",
     "models": ["deepseek/deepseek-chat", "openai/gpt-4o-mini"],
     "key_url": "https://openrouter.ai/keys"},
    {"id": "openai", "name": "OpenAI",
     "base_url": "https://api.openai.com/v1",
     "models": ["gpt-4o-mini", "gpt-4.1-mini"],
     "key_url": "https://platform.openai.com/api-keys"},
    {"id": "gemini", "name": "Google Gemini",
     "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
     "models": ["gemini-2.5-flash"],
     "key_url": "https://aistudio.google.com/apikey"},
    {"id": "custom", "name": "自定义（OpenAI 兼容）",
     "base_url": "", "models": [], "key_url": ""},
]
DEFAULT_PROVIDER = "deepseek"

# ---------------------------------------------------------------- 思考模式
# 同一个「深度思考」开关，各家参数名不一样，这里统一翻译：
#   DeepSeek : thinking.type + reasoning_effort
#   通义千问 : enable_thinking
#   GLM/豆包/Kimi : thinking.type (+ reasoning_effort)
#   Gemini   : thinking_config.thinking_budget
#   OpenRouter : reasoning.effort / reasoning.enabled
#   其余 OpenAI 兼容 : reasoning_effort
# 服务商若报「未知参数」，solve_worksheet 会自动去掉这些参数重试一次。
THINKING_MODES = [
    ("off", "关闭（最快）"),
    ("auto", "自动（服务商默认）"),
    ("high", "深度思考（更准，慢）"),
]
DEFAULT_THINKING = "auto"
THINKING_LABELS = dict(THINKING_MODES)


def thinking_body(provider, level):
    """把统一的思考档位翻译成该服务商的请求体参数（auto 返回空）。"""
    level = str(level or DEFAULT_THINKING).strip().lower()
    if level not in ("off", "auto", "high"):
        level = DEFAULT_THINKING
    if level == "auto":
        return {}
    on = level == "high"
    if provider == "deepseek":
        body = {"thinking": {"type": "enabled" if on else "disabled"}}
        if on:
            body["reasoning_effort"] = "high"
        return body
    if provider == "qwen":
        return {"enable_thinking": on}
    if provider in ("glm", "doubao", "kimi"):
        body = {"thinking": {"type": "enabled" if on else "disabled"}}
        if on:
            body["reasoning_effort"] = "high"
        return body
    if provider == "gemini":
        return {"thinking_config": {"thinking_budget": 8192 if on else 0}}
    if provider == "openrouter":
        return ({"reasoning": {"effort": "high"}} if on
                else {"reasoning": {"enabled": False}})
    return {"reasoning_effort": "high" if on else "low"}

HERE = os.path.dirname(os.path.abspath(__file__))
# 打包版优先读 exe 同目录的 llm.json（用户看得见、可改）；源码版读 pdf-layer/llm.json
CONFIG_FILES = tuple(
    ([os.path.join(os.path.dirname(sys.executable), "llm.json")]
     if getattr(sys, "frozen", False) else [])
    + [os.path.join(HERE, "llm.json"),
       os.path.expanduser("~/.handwrite_llm.json")]
)


class LlmError(RuntimeError):
    """大模型调用失败（带建议的 HTTP 状态/提示，便于 API 层返回错误）。"""

    def __init__(self, message, code=502, hint=None):
        super().__init__(message)
        self.code = int(code)
        self.hint = hint


def _file_cfg():
    """读 llm.json（环境变量优先；文件便于把 key 存一次、不用每次设）。"""
    for path in CONFIG_FILES:
        try:
            if os.path.exists(path):
                with open(path, encoding="utf-8-sig") as f:
                    obj = json.load(f)
                if isinstance(obj, dict):
                    return obj
        except Exception:
            continue
    return {}


def _env(name, default=""):
    return (os.environ.get(name) or default).strip()


def _number(name, file_cfg, key, default, cast):
    """读数值配置：环境变量 > llm.json 字段 > 默认值（非法值回退默认）。"""
    raw = _env(name)
    if not raw:
        raw = file_cfg.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return cast(raw)
    except (TypeError, ValueError):
        return default


def normalize_base_url(url):
    """把用户可能粘贴的「完整端点」收敛成 base_url。

    程序内部固定拼接 ``/chat/completions``，所以 base_url 只能填到 ``/v1``。
    用户从各家文档复制时经常连端点一起粘进来：

        https://api.deepseek.com/v1/chat/completions  ->  .../v1
        https://opencode.ai/inference/go/v1/chat/completions  ->  .../go/v1

    不收敛的话会拼成 ``/chat/completions/chat/completions``（404）。
    """
    u = (url or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/completions"):
        if u.endswith(suffix):
            u = u[: -len(suffix)].rstrip("/")
            break
    return u


def provider_list():
    """给界面用的服务商列表（拷贝，防止调用方改到常量）。"""
    return [dict(p) for p in PROVIDERS]


def provider_by_id(pid):
    for p in PROVIDERS:
        if p["id"] == str(pid or "").strip():
            return dict(p)
    return None


def provider_for_base(base_url):
    """按 base_url 反查服务商（兼容手写 llm.json、没有 provider 字段的老配置）。"""
    b = normalize_base_url(base_url)
    if not b:
        return None
    for p in PROVIDERS:
        if p["id"] == "custom" or not p.get("base_url"):
            continue
        if normalize_base_url(p["base_url"]) == b:
            return dict(p)
    return None


def provider_id_for(base_url):
    p = provider_for_base(base_url)
    return p["id"] if p else "custom"


def provider_name(pid):
    p = provider_by_id(pid)
    return p["name"] if p else "自定义（OpenAI 兼容）"


def save_config(base_url, api_key, model, path=None,
                timeout=None, max_tokens=None, provider=None,
                thinking=None, question_max_tokens=None):
    """把 AI 配置写到 llm.json（打包版写在 exe 同目录），返回路径。

    timeout / max_tokens / question_max_tokens / thinking 只在显式传入时写入；
    不传则保留目标文件里原值（这样老版本界面保存时不会把用户手改的设置抹掉）。
    """
    if path is None:
        for cand in CONFIG_FILES:
            d = os.path.dirname(cand)
            if d and os.path.isdir(d) and os.access(d, os.W_OK):
                path = cand
                break
        path = path or CONFIG_FILES[0]
    old = {}
    try:
        if os.path.exists(path):
            with open(path, encoding="utf-8-sig") as f:
                obj = json.load(f)
            if isinstance(obj, dict):
                old = obj
    except Exception:
        old = {}
    if not old:
        old = _file_cfg()
    pid = str(provider or "").strip()
    preset = provider_by_id(pid) if pid else None
    base = normalize_base_url(base_url)
    model_clean = (model or "").strip()
    if not base and preset and preset["id"] != "custom":
        # 只选了服务商、没填地址：用预设地址兜底
        base = normalize_base_url(preset["base_url"])
    if not model_clean and preset and preset.get("models"):
        model_clean = preset["models"][0]
    data = {"provider": (preset["id"] if preset else provider_id_for(base)),
            "base_url": base,
            "api_key": (api_key or "").strip(),
            "model": model_clean}
    if thinking is not None:
        lvl = str(thinking).strip().lower()
        data["thinking"] = lvl if lvl in ("off", "auto", "high") \
            else DEFAULT_THINKING
    elif str(old.get("thinking") or "").strip():
        data["thinking"] = str(old.get("thinking")).strip().lower()
    else:
        data["thinking"] = DEFAULT_THINKING
    if timeout is None and old.get("timeout") is not None:
        data["timeout"] = old.get("timeout")
    if max_tokens is None and old.get("max_tokens") is not None:
        data["max_tokens"] = old.get("max_tokens")
    if timeout is not None:
        try:
            data["timeout"] = round(float(timeout), 1)
        except (TypeError, ValueError):
            pass
    if max_tokens is not None:
        try:
            data["max_tokens"] = int(max_tokens)
        except (TypeError, ValueError):
            pass
    if question_max_tokens is None and old.get("question_max_tokens") is not None:
        data["question_max_tokens"] = old.get("question_max_tokens")
    if question_max_tokens is not None:
        try:
            data["question_max_tokens"] = int(question_max_tokens)
        except (TypeError, ValueError):
            pass
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return path


def config():
    """读取配置：环境变量 > llm.json（含服务商预设）> 默认值。

    老配置只有 base_url 没有 provider 时，按 base_url 反查服务商；
    只写了 provider、没写 base_url/model 时，用该服务商的预设兜底。
    """
    fc = _file_cfg()
    preset = provider_by_id(str(fc.get("provider") or ""))
    if preset is None:
        preset = provider_for_base(str(fc.get("base_url") or ""))
    env_base = _env("HANDWRITE_LLM_BASE_URL") or _env("OPENAI_BASE_URL")
    env_model = _env("HANDWRITE_LLM_MODEL") or _env("OPENAI_MODEL")
    base_raw = (env_base or str(fc.get("base_url") or "")
                or (preset or {}).get("base_url") or DEFAULT_BASE_URL)
    model_raw = (env_model or str(fc.get("model") or "")
                 or ((preset or {}).get("models") or [""])[0] or DEFAULT_MODEL)
    base = normalize_base_url(base_raw)
    key = (_env("HANDWRITE_LLM_API_KEY") or _env("OPENAI_API_KEY")
           or _env("DEEPSEEK_API_KEY") or str(fc.get("api_key") or ""))
    timeout = _number("HANDWRITE_LLM_TIMEOUT", fc, "timeout",
                      DEFAULT_TIMEOUT, float)
    max_tokens = _number("HANDWRITE_LLM_MAX_TOKENS", fc, "max_tokens",
                         DEFAULT_MAX_TOKENS, int)
    q_tokens = _number("HANDWRITE_LLM_QUESTION_TOKENS", fc,
                       "question_max_tokens", DEFAULT_QUESTION_MAX_TOKENS, int)
    pid = provider_id_for(base)
    think_raw = (_env("HANDWRITE_LLM_THINKING")
                 or str(fc.get("thinking") or "")).strip().lower()
    think_alias = {"1": "high", "true": "high", "on": "high", "yes": "high",
                   "max": "high", "deep": "high",
                   "0": "off", "false": "off", "no": "off", "none": "off",
                   "auto": "auto", "high": "high", "off": "off"}
    thinking = think_alias.get(think_raw, DEFAULT_THINKING)
    return {
        "base_url": base.rstrip("/"),
        "api_key": key,
        "model": (model_raw or DEFAULT_MODEL).strip() or DEFAULT_MODEL,
        "provider": pid,
        "provider_name": provider_name(pid),
        "thinking": thinking,
        "thinking_label": THINKING_LABELS.get(thinking, thinking),
        "timeout": max(5.0, min(1800.0, timeout)),
        "max_tokens": max(256, min(MAX_TOKENS_CAP, max_tokens)),
        "question_max_tokens": max(512, min(MAX_TOKENS_CAP, q_tokens)),
        "vision": _env("HANDWRITE_LLM_VISION", "1") not in
                  ("0", "false", "False", "no"),
    }


def available():
    c = config()
    return bool(c["base_url"] and c["api_key"])


def public_config():
    """给 /capabilities、日志用的脱敏配置。"""
    c = config()
    key = c["api_key"]
    masked = (key[:4] + "…" + key[-4:]) if len(key) > 8 else ("***" if key else "")
    return {"base_url": c["base_url"], "model": c["model"],
            "provider": c["provider"], "provider_name": c["provider_name"],
            "thinking": c["thinking"], "thinking_label": c["thinking_label"],
            "configured": bool(c["base_url"] and key),
            "api_key": masked,
            "vision": c["vision"],
            "timeout": c["timeout"], "max_tokens": c["max_tokens"],
            "question_max_tokens": c["question_max_tokens"],
            "env": ["HANDWRITE_LLM_BASE_URL", "HANDWRITE_LLM_API_KEY",
                    "HANDWRITE_LLM_MODEL", "HANDWRITE_LLM_VISION",
                    "HANDWRITE_LLM_TIMEOUT", "HANDWRITE_LLM_MAX_TOKENS",
                    "HANDWRITE_LLM_QUESTION_TOKENS",
                    "HANDWRITE_LLM_THINKING"],
            "config_files": list(CONFIG_FILES)}


# ---------------------------------------------------------------- HTTP
def _headers(api_key, base_url):
    """请求头：自有 UA + 鉴权；OpenCode 网关另需会话 ID。"""
    h = {"Content-Type": "application/json", "User-Agent": DEFAULT_UA}
    if api_key:
        h["Authorization"] = "Bearer " + api_key
    host = urllib.parse.urlsplit(base_url).hostname or ""
    if host in _OPENCODE_HOSTS:
        h["x-opencode-session"] = _SESSION_ID
    return h


def _error_hint(code, body):
    """把常见的接口错误翻译成可操作的建议。"""
    low = (body or "").lower()
    if code == 403 and "1010" in body:
        return ("接口前置的 Cloudflare 按客户端特征拦截了请求"
                "（error code: 1010），不是 Key 或模型名的问题。"
                "需要程序发送正常的 User-Agent（v1.2 之后的版本已内置）")
    if "missingsessionid" in low or "x-opencode-session" in low:
        return ("该网关要求 x-opencode-session 会话头。"
                "OpenCode Go 接口需用内置会话 ID 的客户端调用")
    if code == 400 and "model" in low and (
            "not found" in low or "not exist" in low or "invalid" in low
            or "不存在" in low or "无权限" in low or "not available" in low):
        return ("模型名不对或这个账号没开通它：在「AI 设置」里点"
                "「获取模型」选一个可用模型")
    if code == 402:
        return "账户余额/额度不足，去服务商控制台充值或换一个 Key"
    if code == 404:
        return ("404 多为 BASE_URL 重复拼了 /chat/completions："
                "只填到 /v1 即可，程序会自动补 /chat/completions")
    if code in (401, 403):
        return "Key 无效或没有该模型的权限，检查 API Key"
    if code == 429:
        return "触发限流：稍后重试，或减少一次作答的题量"
    return "检查 HANDWRITE_LLM_BASE_URL / MODEL / API_KEY"


def _post_json(url, payload, headers, timeout):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:500]
        raise LlmError("模型接口返回 HTTP %s：%s" % (e.code, body),
                       code=502 if e.code >= 500 else 400,
                       hint=_error_hint(e.code, body))
    except (socket.timeout, TimeoutError):
        raise LlmError("模型调用超时（%.0f 秒）" % timeout, code=504,
                       hint="在「AI 设置」里调大等待上限（或环境变量 "
                            "HANDWRITE_LLM_TIMEOUT），也可以减少一次作答的题量")
    except urllib.error.URLError as e:
        raise LlmError("连不上模型接口：%s" % e.reason, code=502,
                       hint="检查网络 / BASE_URL / 代理设置")


def _get_json(url, headers, timeout):
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:500]
        raise LlmError("接口返回 HTTP %s：%s" % (e.code, body),
                       code=502 if e.code >= 500 else 400,
                       hint=_error_hint(e.code, body))
    except (socket.timeout, TimeoutError):
        raise LlmError("请求超时（%.0f 秒）" % timeout, code=504,
                       hint="网络慢或需要代理，稍后重试")
    except urllib.error.URLError as e:
        raise LlmError("连不上接口：%s" % e.reason, code=502,
                       hint="检查网络 / 代理设置")


def list_models(base_url=None, api_key=None, timeout=20):
    """拉取该服务商的模型列表（GET /models），供界面下拉选择。

    需要地址和 Key；Key 无效会抛 LlmError（带原因）。
    """
    c = config()
    base = normalize_base_url(base_url if base_url is not None else c["base_url"])
    key = (api_key if api_key is not None else c["api_key"]).strip()
    if not base:
        raise LlmError("还没有接口地址", code=400,
                       hint="先在「AI 设置」里选服务商")
    if not key:
        raise LlmError("还没有填 API Key", code=400,
                       hint="先填 Key，再点「获取模型」")
    data = _get_json(base + "/models", _headers(key, base), timeout)
    items = data.get("data") if isinstance(data, dict) else data
    ids = []
    for it in items or []:
        if isinstance(it, dict):
            mid = it.get("id") or it.get("name")
        else:
            mid = it
        if mid:
            ids.append(str(mid))
    if not ids:
        raise LlmError("模型列表是空的：%s" % str(data)[:200], code=502,
                       hint="该服务商可能不提供 /models；直接手填模型名即可")
    return sorted(set(ids))


def test_connection(base_url=None, api_key=None, model=None, timeout=30):
    """用最小请求验证「地址 + Key + 模型」是否真的能用。"""
    c = config()
    base = normalize_base_url(base_url if base_url is not None else c["base_url"])
    key = (api_key if api_key is not None else c["api_key"]).strip()
    mdl = (model if model is not None else c["model"]).strip() or c["model"]
    if not base:
        raise LlmError("还没有接口地址", code=400, hint="先选服务商或填地址")
    if not key:
        raise LlmError("还没有填 API Key", code=400, hint="先填 API Key")
    payload = {"model": mdl,
               "messages": [{"role": "user", "content": "只回复两个字：在线"}],
               "max_tokens": 16, "temperature": 0}
    t0 = time.perf_counter()
    resp = _post_json(base + "/chat/completions", payload,
                      _headers(key, base), timeout)
    try:
        reply = resp["choices"][0]["message"]["content"] or ""
    except Exception:
        raise LlmError("接口返回结构异常：%s" % str(resp)[:200], code=502)
    return {"ok": True, "model": mdl, "reply": reply.strip()[:40],
            "elapsed_ms": int(round((time.perf_counter() - t0) * 1000))}


def _crops_from_spec(spec, limit=16, max_bytes=4 * 1024 * 1024):
    """从 spec 里取题目区域截图，返回 [(题号, data URI)]，按题序排列。

    扫描页的截图来自 `_image_questions()`，数字版 PDF 的截图来自
    `_pdf_question_crop()`（图只在图纸里、文字层没有）。limit/max_bytes 防止
    一份几十题的作业把请求撑爆。
    """
    out = []
    total = 0
    for pg in (spec or {}).get("pages") or []:
        for q in pg.get("questions") or []:
            b64 = q.get("crop_png_base64")
            if not b64:
                continue
            label = str(q.get("number") or q.get("id") or "")
            out.append((label, "data:image/png;base64," + b64))
            total += len(b64)
            if len(out) >= limit or total >= max_bytes:
                return out
    return out


def _messages(prompt, spec, vision):
    """组装 chat messages：system 提示词 + 用户题目文本（+ 题目区域截图）。

    没有截图时用纯字符串 content：纯文本模型（如 deepseek-chat）对
    ``[{type:text}]`` 这种数组形式并不都兼容，字符串最稳。
    system 只放「身份 + 服从格式」这一句：详细约束在 user 的做题提示词里，
    这里再抄一遍会互相打架。

    有截图时每张前面标「第 X 题区域截图」：一张作业常常七八张图，不标题号
    模型只能靠猜顺序对号。
    """
    sys = ("你是严谨的工科答题助手：严格按用户给的格式与约束作答，"
           "数学式写成 $...$，只输出一个 JSON 对象。")
    text = prompt + "\n\n请按上面的格式直接输出 JSON。"
    crops = _crops_from_spec(spec) if vision else []
    if crops:
        content = [{"type": "text", "text": text}]
        for label, uri in crops:
            content.append({"type": "text",
                            "text": "第 %s 题区域截图：" % (label or "?")})
            content.append({"type": "image_url", "image_url": {"url": uri}})
        content.append({"type": "text",
                        "text": "以上截图按题号排列；图上标注的元件参数以截图为准。"})
    else:
        content = text
    return [{"role": "system", "content": sys},
            {"role": "user", "content": content}]


_JSON_ESC_OK = set('"\\/bfnrtu')


def _repair_json_escapes(text):
    """把 JSON 里非法的反斜杠转义补成双反斜杠。

    模型写公式（``\\sqrt{3}``、``\\dot{U}``、``\\frac``）时，经常忘记在 JSON 里
    转义反斜杠，``\\d``/``\\f``/``\\s`` 直接就是非法转义，``json.loads`` 当场报
    ``Invalid \\escape``。这类回复内容本身是对的、只是转义不规范，丢掉整题太亏
    （旧版就是把整份作业判为失败），这里修一下再解析。
    """
    out = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        nxt = text[i + 1] if i + 1 < n else ""
        if not nxt:
            out.append("\\\\")
            i += 1
            continue
        if nxt in _JSON_ESC_OK:
            if nxt == "u":
                hexpart = text[i + 2:i + 6]
                if len(hexpart) == 4 and all(h in "0123456789abcdefABCDEF"
                                             for h in hexpart):
                    out.append(text[i:i + 6])
                    i += 6
                    continue
            elif nxt in "bfnrt":
                # \frac \beta \theta \rho \nu —— 这些「合法转义」后紧跟字母，
                # 说明模型本来想写的是 LaTeX 命令，不是换行/换页。
                after = text[i + 2] if i + 2 < n else ""
                if after.isascii() and after.isalpha():
                    out.append("\\\\" + nxt)
                    i += 2
                    continue
            out.append(text[i:i + 2])
            i += 2
            continue
        out.append("\\\\")
        i += 1
    return "".join(out)


def _extract_answers(text):
    """从模型回复里解析 {"answers": {...}}（容忍代码块/前后废话）。"""
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)

    def _loads(s):
        # 先修一遍转义再解析：模型写公式时几乎总忘转义反斜杠，而 \frac/\beta
        # 这类恰好又是「合法转义」，不先修就会把 \f 吃成换页符，答案里的公式糊掉。
        try:
            return json.loads(_repair_json_escapes(s))
        except Exception:
            return json.loads(s)

    try:
        obj = _loads(raw)
    except Exception:
        i, j = raw.find("{"), raw.rfind("}")
        if i < 0 or j <= i:
            raise LlmError("模型没有返回 JSON：%r" % raw[:200], code=502,
                           hint="换更强/更听话的模型，或检查提示词是否被截断")
        try:
            obj = _loads(raw[i:j + 1])
        except Exception as e:
            raise LlmError("模型返回的 JSON 解析失败：%s" % e, code=502)
    answers = obj.get("answers") if isinstance(obj, dict) else None
    if isinstance(answers, list):
        # 个别模型会把 answers 写成 [{题号, 答案}] 数组
        fixed = {}
        for item in answers:
            if isinstance(item, dict):
                key = (item.get("题号") or item.get("number") or item.get("id")
                       or item.get("q") or item.get("question"))
                val = (item.get("答案") or item.get("answer") or item.get("text")
                       or item.get("content"))
                if key is not None and val is not None:
                    fixed[str(key)] = val
        answers = fixed
    if not isinstance(answers, dict) or not answers:
        raise LlmError("模型 JSON 里缺少 answers 对象：%r" % str(obj)[:300],
                       code=502)
    out = {}
    for k, v in answers.items():
        # 以前只收 str，模型把答案写成数字/数组时会被**静默丢掉**（用户看到
        # 「有的题目答案没了」）。这里统一转成文本，宁可变丑也不丢题。
        if v is None:
            continue
        if isinstance(v, str):
            text = v
        elif isinstance(v, (int, float, bool)):
            text = str(v)
        elif isinstance(v, dict):
            text = (v.get("text") or v.get("answer") or v.get("content")
                    or v.get("答案"))
            if text is None:
                text = "".join(str(x) for x in v.values() if isinstance(x, str))
        elif isinstance(v, (list, tuple)):
            text = "".join(str(x) if not isinstance(x, str) else x for x in v)
        else:
            text = str(v)
        if isinstance(text, str) and text.strip():
            out[str(k)] = text
    if not out:
        raise LlmError("模型返回的 answers 里没有任何可用文本：%r"
                       % str(answers)[:300], code=502)
    return out


_VAGUE_END_RE = re.compile(
    r"(?:按图代入|如上|同上|略|按上述|代入即可|依此类推|同前|照此计算)[。．\.\s]*$")
_VAGUE_BODY_RE = re.compile(r"由.{0,12}(?:可|即)得|可解得|可求出|求出即可")


def looks_vague(text):
    """答案是不是「由某某可解得」这类占位语（没有落到具体结果）。

    提示词已经禁止占位语，但模型偶尔还是偷懒；这里只做检测，交给上层提示用户
    重答（不擅自删答案）。
    """
    t = (text or "").strip()
    if not t:
        return True
    if _VAGUE_END_RE.search(t):
        return True
    if _VAGUE_BODY_RE.search(t) and not re.search(r"\d", t):
        return True
    return False


def _post_with_retry(payload, headers, c):
    """发请求；遇到「服务商不认某个参数」就摘掉该参数重试（最多 4 次）。"""
    thinking_sent = bool(payload.get("thinking") or payload.get("enable_thinking")
                         or payload.get("reasoning")
                         or payload.get("thinking_config"))
    last_err = None
    for _attempt in range(4):
        try:
            return _post_json(c["base_url"] + "/chat/completions", payload,
                              headers, c["timeout"]), thinking_sent
        except LlmError as e:
            last_err = e
            msg = str(e).lower()
            changed = False
            # 服务商不认思考参数：去掉重试（保持其余设置不变）
            if thinking_sent and any(k in msg for k in (
                    "thinking", "reasoning", "enable_thinking",
                    "thinking_config", "unknown", "unsupported",
                    "unexpected", "invalid", "extra")):
                for k in ("thinking", "enable_thinking", "reasoning",
                          "reasoning_effort", "thinking_config"):
                    payload.pop(k, None)
                thinking_sent = False
                changed = True
            elif "response_format" in payload and (
                    "response_format" in msg or "json_object" in msg):
                # 部分兼容服务不支持 response_format，去掉重试
                payload.pop("response_format", None)
                changed = True
            elif "temperature" in payload and "temperature" in msg:
                payload.pop("temperature", None)
                changed = True
            elif ("max_tokens" in msg
                  and int(payload.get("max_tokens") or 0) > 1024):
                # 个别模型上限更低：对半降一次再试，避免直接失败
                payload["max_tokens"] = max(
                    1024, int(payload["max_tokens"]) // 2)
                changed = True
            if not changed:
                raise
    raise last_err


def _question_table(spec):
    """{题号: 题目 dict}（同时用题号与 id 作键），用于查漏题。"""
    out = {}
    for pg in (spec or {}).get("pages") or []:
        for q in pg.get("questions") or []:
            for key in (q.get("number"), q.get("id")):
                if key not in (None, ""):
                    out[str(key)] = q
    return out


def solve_worksheet(spec, prompt, vision=None, model=None, repair=True):
    """调模型给整份作业出答案，返回 {"answers": {...}, "meta": {...}}。"""
    c = config()
    if not c["api_key"]:
        raise LlmError("还没有配置模型的 API Key", code=400,
                       hint="打开「AI 设置」，选一个服务商（如 DeepSeek），"
                            "把 API Key 粘进去保存即可")
    use_vision = c["vision"] if vision is None else bool(vision)
    use_model = model or c["model"]
    thinking = c.get("thinking") or DEFAULT_THINKING
    extra = thinking_body(c["provider"], thinking)
    payload = {
        "model": use_model,
        "messages": _messages(prompt, spec, use_vision),
        "max_tokens": c["max_tokens"],
        "response_format": {"type": "json_object"},
    }
    # 思考模式下 temperature 常被模型拒绝（部分只允许默认值），干脆不传
    if thinking == "off":
        payload["temperature"] = 0.2
    payload.update(extra)

    headers = _headers(c["api_key"], c["base_url"])
    t0 = time.perf_counter()
    resp, thinking_sent = _post_with_retry(payload, headers, c)
    try:
        choice = resp["choices"][0]
        text = choice["message"]["content"]
    except Exception:
        raise LlmError("模型响应结构异常：%s" % str(resp)[:300], code=502)
    finish = str(choice.get("finish_reason") or "")
    if finish == "length":
        raise LlmError(
            "模型输出被 max_tokens=%d 截断（题多/答案长时常见），"
            "JSON 不完整无法写回" % int(payload.get("max_tokens")
                                         or c["max_tokens"]),
            code=502,
            hint="把「AI 设置」里的最大输出 tokens 调大（或环境变量 "
                 "HANDWRITE_LLM_MAX_TOKENS）；开了「深度思考」时思考过程也占 "
                 "tokens，可以调得更大或改回「自动」；也可以先用 --page 分页、"
                 "减少一次作答的题量")
    answers = _extract_answers(text)

    # 漏题补救：模型偶尔少答几题（长答案时更容易），以前就是「有的题目答案
    # 直接没了」。这里查漏，最多补一轮——只把漏掉的题（含截图）再问一次。
    table = _question_table(spec)
    order = []
    for pg in (spec or {}).get("pages") or []:
        for q in pg.get("questions") or []:
            num = str(q.get("number") or q.get("id") or "")
            if num and num not in order:
                order.append(num)

    def _hit(num):
        for key in (num, "Q" + num, num.lstrip("Q")):
            if key in answers and str(answers[key]).strip():
                return True
        return False

    missing = [n for n in order if not _hit(n)]
    repaired = []
    if repair and missing and len(missing) <= 12:
        try:
            import ai_prompt
            sub = {"pages": [{"page": 0, "width_pt": 595, "height_pt": 842,
                              "questions": [table[n] for n in missing
                                            if n in table]}]}
            sub_payload = dict(payload)
            sub_payload["messages"] = _messages(
                ai_prompt.worksheet_prompt(sub), sub, use_vision)
            sub_resp, _sent = _post_with_retry(sub_payload, headers, c)
            sub_text = (sub_resp["choices"][0]["message"] or {}).get("content") or ""
            for k, v in _extract_answers(sub_text).items():
                key = str(k).lstrip("Q")
                if key in missing and not _hit(key):
                    answers[key] = v
                    repaired.append(key)
            missing = [n for n in order if not _hit(n)]
        except Exception:
            # 补答失败不影响主流程：把漏题如实报给上层
            pass

    vague = [k for k, v in answers.items() if looks_vague(v)]
    usage = resp.get("usage") or {}
    return {
        "answers": answers,
        "vague": vague,
        "missing": missing,
        "repaired": repaired,
        "meta": {
            "model": use_model,
            "base_url": c["base_url"],
            "elapsed_ms": int(round((time.perf_counter() - t0) * 1000)),
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "vision": use_vision,
            "crops": len(_crops_from_spec(spec)) if use_vision else 0,
            "raw_chars": len(text or ""),
            "finish_reason": finish,
            "thinking": thinking,
            "thinking_applied": thinking_sent,
            "timeout_s": c["timeout"],
            "max_tokens": int(payload.get("max_tokens") or c["max_tokens"]),
            "vague_questions": vague,
            "missing_questions": missing,
            "repaired_questions": repaired,
        },
    }


def _flatten_questions(spec):
    """把 spec 摊平成 [(源页号, 页宽, 页高, 题目 dict)]，保持版面顺序。"""
    out = []
    for pg in (spec or {}).get("pages") or []:
        pw = float(pg.get("width_pt") or 595.0)
        ph = float(pg.get("height_pt") or 842.0)
        for q in pg.get("questions") or []:
            out.append((pg.get("page", 0), pw, ph, q))
    return out


def _question_key(q):
    """缓存键：题目 id 优先，其次题号。"""
    return str(q.get("id") or q.get("number") or "")


def _question_no(q):
    return str(q.get("number") or q.get("id") or "")


def _one_payload(prompt, sub_spec, use_vision, c, use_model, limit, thinking):
    payload = {
        "model": use_model,
        "messages": _messages(prompt, sub_spec, use_vision),
        "max_tokens": int(limit),
        "response_format": {"type": "json_object"},
    }
    if thinking == "off":
        payload["temperature"] = 0.2
    payload.update(thinking_body(c["provider"], thinking))
    return payload


def solve_worksheet_progressive(spec, cache=None, on_event=None,
                                ask_more_tokens=None, stop=None,
                                question_max_tokens=None, model=None,
                                vision=None, questions=None):
    """逐题调模型作答，边解边回报进度，单题超出 token 上限时问用户。

    与 :func:`solve_worksheet` 的区别：不再「一次把整份作业塞进一个请求」，
    而是**一道题一个请求**——

    * 每题有自己的 ``max_tokens`` 上限（默认 config 里的
      ``question_max_tokens``，3072）。某题写不完只会截断自己，不影响别的题；
    * ``cache`` 里已有的题（``{题目 id 或题号: 答案}``）直接跳过，不重复花钱；
    * 每解完一题回调 ``on_event``，界面可以弹「第几页第几题已完成」；
    * 某题 ``finish_reason == "length"`` 时回调
      ``ask_more_tokens(题号, 页号, 当前上限)``，返回更大的上限就重解该题，
      返回 None/0 就把这题记为「超出上限未作答」，继续下一题。

    参数
    ----
    spec              : worksheet.analyze() 的结果（可含 ``answer_mode``）
    cache             : 可选的答案缓存 dict（会被就地更新）
    on_event          : ``f(kind, **info)``，kind ∈ start/done/cached/token_limit/
                        skipped/final；在**工作线程**里被调用
    ask_more_tokens   : ``f(题号, 页号, 当前上限) -> 新上限或 None``；
                        也在工作线程里被调用，需自行阻塞到用户做出选择
    stop              : 可选的 ``f() -> bool``，返回 True 时在中途停下
    questions         : 可选，只解这些题（题目 dict 列表或题号集合）

    返回 ``{"answers": {...}, "meta": {...}, "token_short": [...],
    "failed": {...}, "cached": [...], "order": [...]}``
    """
    c = config()
    if not c["api_key"]:
        raise LlmError("还没有配置模型的 API Key", code=400,
                       hint="打开「AI 设置」，选一个服务商（如 DeepSeek），"
                            "把 API Key 粘进去保存即可")
    cache = cache if cache is not None else {}
    use_vision = c["vision"] if vision is None else bool(vision)
    use_model = model or c["model"]
    thinking = c.get("thinking") or DEFAULT_THINKING
    headers = _headers(c["api_key"], c["base_url"])
    per_q_limit = int(question_max_tokens or c["question_max_tokens"]
                      or DEFAULT_QUESTION_MAX_TOKENS)
    answer_mode = str((spec or {}).get("answer_mode") or "").strip().lower()

    import ai_prompt                       # 延迟导入：llm_client 可单独用

    items = _flatten_questions(spec)
    if questions:
        want = set()
        for it in questions:
            if isinstance(it, dict):
                want.add(_question_key(it))
                want.add(_question_no(it))
            else:
                want.add(str(it))
        items = [it for it in items
                 if _question_key(it[3]) in want or _question_no(it[3]) in want]
    total = len(items)
    answers, failed, token_short, cached, order = {}, {}, [], [], []
    t0 = time.perf_counter()

    def emit(kind, **info):
        if on_event is not None:
            try:
                on_event(kind, **info)
            except Exception:
                pass

    for idx, (page_no, pw, ph, q) in enumerate(items, 1):
        if stop is not None and stop():
            break
        qid, num = _question_key(q), _question_no(q)
        order.append(num)
        emit("start", index=idx, total=total, page=page_no, number=num,
             question=qid)
        hit = cache.get(qid) or cache.get(num)
        if hit and str(hit).strip():
            answers[num] = str(hit)
            cached.append(num)
            emit("cached", index=idx, total=total, page=page_no, number=num,
                 answer=str(hit))
            continue

        limit = per_q_limit
        attempt = 0
        while True:
            attempt += 1
            sub = {"pages": [{"page": page_no, "width_pt": pw, "height_pt": ph,
                              "questions": [q]}],
                   "answer_mode": answer_mode} if answer_mode else \
                  {"pages": [{"page": page_no, "width_pt": pw, "height_pt": ph,
                              "questions": [q]}]}
            prompt = ai_prompt.worksheet_prompt(sub)
            payload = _one_payload(prompt, sub, use_vision, c, use_model,
                                   limit, thinking)
            resp, _sent = _post_with_retry(payload, headers, c)
            try:
                choice = resp["choices"][0]
                text = choice["message"]["content"]
            except Exception:
                raise LlmError("模型响应结构异常：%s" % str(resp)[:300],
                               code=502)
            finish = str(choice.get("finish_reason") or "")
            if finish == "length":
                # 单题撞上限：只影响这一题，问用户要不要把这一题的上限调大
                if num not in token_short:
                    token_short.append(num)
                emit("token_limit", index=idx, total=total, page=page_no,
                     number=num, limit=limit, attempt=attempt)
                new_limit = None
                if ask_more_tokens is not None and attempt <= 3:
                    try:
                        new_limit = ask_more_tokens(num, page_no, limit)
                    except Exception:
                        new_limit = None
                if not new_limit or int(new_limit) <= limit:
                    failed[num] = "超出单题 tokens 上限（%d），未取到完整答案" % limit
                    emit("skipped", index=idx, total=total, page=page_no,
                         number=num, limit=limit)
                    break
                limit = int(new_limit)
                continue
            try:
                got = _extract_answers(text)
            except LlmError as e:
                failed[num] = str(e)
                emit("skipped", index=idx, total=total, page=page_no,
                     number=num, limit=limit)
                break
            # 单题请求里模型可能仍用别的键，取第一条可用答案
            val = None
            for key in (num, qid, "Q" + num, num.lstrip("Q")):
                if key in got and str(got[key]).strip():
                    val = str(got[key])
                    break
            if val is None and got:
                val = str(next(iter(got.values())))
            if not val:
                failed[num] = "模型没有返回这一题的答案"
                emit("skipped", index=idx, total=total, page=page_no,
                     number=num, limit=limit)
                break
            answers[num] = val
            if num in token_short:          # 加大上限后补回来了，不算「欠账」
                token_short.remove(num)
            cache[qid] = val
            cache[num] = val
            emit("done", index=idx, total=total, page=page_no, number=num,
                 answer=val, limit=limit,
                 elapsed_ms=int(round((time.perf_counter() - t0) * 1000)))
            break

    vague = [k for k, v in answers.items() if looks_vague(v)]
    result = {
        "answers": answers,
        "vague": vague,
        "missing": [n for n in order if n not in answers],
        "repaired": [],
        "token_short": token_short,
        "failed": failed,
        "cached": cached,
        "order": order,
        "meta": {
            "model": use_model,
            "base_url": c["base_url"],
            "elapsed_ms": int(round((time.perf_counter() - t0) * 1000)),
            "vision": use_vision,
            "thinking": thinking,
            "timeout_s": c["timeout"],
            "mode": "per-question",
            "questions": total,
            "question_max_tokens": per_q_limit,
            "answered": len(answers),
            "cached_questions": len(cached),
            "token_short_questions": list(token_short),
        },
    }
    emit("final", index=total, total=total, answers=dict(answers),
         failed=dict(failed), meta=result["meta"])
    return result


if __name__ == "__main__":
    cfg = public_config()
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    if not available():
        print("未配置：设置 HANDWRITE_LLM_API_KEY（可选 BASE_URL/MODEL），"
              "或写 pdf-layer/llm.json 后即可自动做题")

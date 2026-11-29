# -*- coding: utf-8 -*-
"""tests/test_llm_providers.py — M6 模型服务商预设的回归。

跑法（在 源码/pdf-layer 下）：
    py -3 tests\test_llm_providers.py

只验配置解析与预设表，不发网络请求（真实连通性用 diagnose 脚本或界面「测试连接」）。
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

import llm_client  # noqa: E402

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(("PASS  " if ok else "FAIL  ") + name
          + (("   [" + str(detail) + "]") if detail else ""))


def load_cfg(obj):
    """把一份临时 llm.json 塞给 llm_client（不碰真实配置文件）。"""
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    llm_client.CONFIG_FILES = (path,)
    for name in ("HANDWRITE_LLM_BASE_URL", "HANDWRITE_LLM_API_KEY",
                 "HANDWRITE_LLM_MODEL", "HANDWRITE_LLM_THINKING",
                 "OPENAI_BASE_URL",
                 "OPENAI_API_KEY", "OPENAI_MODEL", "DEEPSEEK_API_KEY"):
        os.environ.pop(name, None)
    return path


def main():
    provs = llm_client.provider_list()
    check("预设数量 ≥ 10", len(provs) >= 10, len(provs))
    ids = [p["id"] for p in provs]
    check("id 唯一", len(ids) == len(set(ids)))
    check("有自定义兜底", "custom" in ids)
    bad = [p["id"] for p in provs
           if p["id"] != "custom" and not p["base_url"].startswith("https://")]
    check("非自定义的地址都是 https", not bad, bad)
    check("除自定义外都有推荐模型",
          all(p["models"] for p in provs if p["id"] != "custom"))
    check("除自定义外都有拿 Key 的链接",
          all(p["key_url"] for p in provs if p["id"] != "custom"))

    # 1) 只写 provider + key：地址/模型由预设兜底
    path = load_cfg({"provider": "kimi", "api_key": "sk-test"})
    c = llm_client.config()
    check("只选服务商也能补全地址", c["base_url"] == "https://api.moonshot.cn/v1",
          c["base_url"])
    check("只选服务商也能补全模型", c["model"] == "kimi-k3", c["model"])
    check("provider 正确回读", c["provider"] == "kimi", c["provider"])
    os.unlink(path)

    # 2) 老配置（只有完整端点、没有 provider）
    path = load_cfg({"base_url": "https://api.deepseek.com/v1/chat/completions",
                     "api_key": "sk-test", "model": "deepseek-chat"})
    c = llm_client.config()
    check("老配置的完整端点被归一化",
          c["base_url"] == "https://api.deepseek.com/v1", c["base_url"])
    check("老配置能反查出服务商", c["provider"] == "deepseek", c["provider"])
    os.unlink(path)

    # 3) 自定义地址
    path = load_cfg({"provider": "custom", "api_key": "sk-test",
                     "base_url": "https://example.com/v1",
                     "model": "my-model"})
    c = llm_client.config()
    check("自定义地址保持 custom", c["provider"] == "custom", c["provider"])
    os.unlink(path)

    # 4) 保存后 provider 落盘
    fd, out = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    llm_client.save_config("https://api.moonshot.cn/v1", "sk-x", "kimi-k3",
                           path=out, provider="kimi")
    with open(out, encoding="utf-8") as f:
        saved = json.load(f)
    check("保存时写入 provider", saved.get("provider") == "kimi", saved)
    os.unlink(out)

    # 5) 没有 Key 时不可用（不再有本地免 Key 分支）
    path = load_cfg({"provider": "deepseek"})
    check("没有 Key 时 available() 为 False", not llm_client.available())
    os.unlink(path)

    # 6) 思考模式
    path = load_cfg({"provider": "deepseek", "api_key": "sk-test",
                     "thinking": "off"})
    check("thinking 能从配置读出", llm_client.config()["thinking"] == "off")
    os.unlink(path)

    path = load_cfg({"provider": "deepseek", "api_key": "sk-test"})
    check("thinking 默认 auto", llm_client.config()["thinking"] == "auto")
    os.unlink(path)

    check("DeepSeek 关闭思考",
          llm_client.thinking_body("deepseek", "off")
          == {"thinking": {"type": "disabled"}})
    body = llm_client.thinking_body("deepseek", "high")
    check("DeepSeek 深度思考",
          body.get("thinking", {}).get("type") == "enabled"
          and body.get("reasoning_effort") == "high", body)
    check("通义用 enable_thinking",
          llm_client.thinking_body("qwen", "high") == {"enable_thinking": True}
          and llm_client.thinking_body("qwen", "off")
          == {"enable_thinking": False})
    check("GLM/豆包用 thinking.type",
          llm_client.thinking_body("glm", "off")
          == {"thinking": {"type": "disabled"}}
          and llm_client.thinking_body("doubao", "high").get(
              "thinking", {}).get("type") == "enabled")
    check("Gemini 用 thinking_config",
          llm_client.thinking_body("gemini", "off")
          == {"thinking_config": {"thinking_budget": 0}})
    check("OpenRouter 用 reasoning",
          llm_client.thinking_body("openrouter", "high")
          == {"reasoning": {"effort": "high"}})
    check("OpenAI 用 reasoning_effort",
          llm_client.thinking_body("openai", "high")
          == {"reasoning_effort": "high"})
    check("auto 不额外传参", llm_client.thinking_body("deepseek", "auto") == {})

    fd, out = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    llm_client.save_config("https://api.deepseek.com/v1", "sk-x",
                           "deepseek-chat", path=out, thinking="high")
    with open(out, encoding="utf-8") as f:
        saved = json.load(f)
    check("保存时写入 thinking", saved.get("thinking") == "high", saved)
    os.unlink(out)

    ok = sum(1 for _n, o, _d in RESULTS if o)
    print("-" * 60)
    print("结果: %d/%d 通过" % (ok, len(RESULTS)))
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())

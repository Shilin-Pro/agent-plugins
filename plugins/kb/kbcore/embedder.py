# -*- coding: utf-8 -*-
"""向量化：只指向本机 Ollama（用户选定：纯本地，文档绝不出内网）。

kbcore 里唯一发网络请求的模块。接口：
    embed(texts) -> list[list[float]]   顺序调用，失败抛 EmbedError
    available()  -> bool                Ollama 可达且模型存在

配置（环境变量 / agent-plugins/.env）：
    KB_OLLAMA_BASE    默认 http://127.0.0.1:11434
    KB_EMBED_MODEL    默认 bge-m3（首次使用需 `ollama pull bge-m3`，约 1.2GB）
    KB_EMBED_TIMEOUT  单请求超时秒数，默认 60
"""
import json
import os
import urllib.error
import urllib.request

from .. import _paths


class EmbedError(RuntimeError):
    """Ollama 不可达 / 模型缺失 / 返回非法。"""


def _cfg(name, default):
    v = os.environ.get(name) or _paths.read_env_value(name)
    return (v or default).strip().rstrip("/")


def base_url():
    return _cfg("KB_OLLAMA_BASE", "http://127.0.0.1:11434")


def model():
    return _cfg("KB_EMBED_MODEL", "bge-m3")


def timeout_s():
    try:
        return max(5, int(os.environ.get("KB_EMBED_TIMEOUT") or
                          _paths.read_env_value("KB_EMBED_TIMEOUT") or 60))
    except (TypeError, ValueError):
        return 60


def _post(path, payload):
    url = base_url() + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s()) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise EmbedError("Ollama HTTP %s：%s" % (e.code, e.read()[:120].decode("utf-8", "replace")))
    except (urllib.error.URLError, OSError) as e:
        raise EmbedError("连不上本机 Ollama（%s）：%s" % (base_url(), e))
    try:
        return json.loads(body)
    except ValueError as e:
        raise EmbedError("Ollama 返回不是 JSON：%s" % e)


def available():
    """Ollama 可达且向量模型已拉取。探测失败一律 False（不抛）。"""
    try:
        url = base_url() + "/api/tags"
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        names = {m.get("name", "").split(":")[0] for m in data.get("models") or []}
        return model() in names
    except Exception:  # noqa: BLE001  探测只回答可达性
        return False


def embed(texts):
    """批量向量化。texts -> [[float,...], ...]；与输入顺序一一对应。"""
    out = []
    for t in texts:
        data = _post("/api/embeddings", {"model": model(), "prompt": t})
        vec = data.get("embedding")
        if not vec or not isinstance(vec, list):
            raise EmbedError("Ollama 没返回向量（检查模型 %s 是否正确）" % model())
        out.append([float(x) for x in vec])
    return out

"""统一 LLM Provider 适配器（OpenAI 兼容 /chat/completions）。

当前仅实现 DeepSeek（用于市场标题中文化）；业务代码不写死模型名，
模型名来自配置（Settings.deepseek_model / app_config）。密钥不落日志。
"""
from __future__ import annotations

import json
import re
from typing import Any

import httpx

from app.config import Settings

# DeepSeek 服务端联网搜索工具（Chat Completions 扩展）。只对 provider=deepseek 生效：
# - 必须与 response_format=json_object 分开使用：官方接口在声明该工具时只接受 text，返回 400。
# - thinking disabled 为普通联网搜索，thinking enabled 为深度思考搜索；由模型自行决定是否检索。
_WEB_SEARCH_TOOL = {"type": "deepseek_web_search"}
_WEB_SOURCES_LIMIT = 12
_WEB_SOURCE_SNIPPET_LIMIT = 240


class LLMError(Exception):
    pass


def _extract_json_object(content: Any) -> dict[str, Any]:
    """从模型文本中取出 JSON 对象。

    未声明 response_format=json_object（联网搜索时不支持）时，模型可能输出 ```json 围栏
    或前后带说明文字，这里按第一个可解析的 JSON 对象容错提取。
    """
    text = str(content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    raise ValueError("content does not contain a JSON object")


def _collect_web_sources(message: dict[str, Any]) -> list[dict[str, Any]]:
    """收集联网搜索返回的真实来源（去重、限量，供审计与界面展示）。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(item: Any) -> None:
        if not isinstance(item, dict) or len(out) >= _WEB_SOURCES_LIMIT:
            return
        url = item.get("url")
        if not isinstance(url, str) or not url.strip() or url in seen:
            return
        seen.add(url)
        entry: dict[str, Any] = {"url": url, "title": str(item.get("title") or url)}
        for key in ("published_at", "site_name"):
            if item.get(key):
                entry[key] = str(item[key])
        snippet = item.get("snippet")
        if isinstance(snippet, str) and snippet.strip():
            entry["snippet"] = snippet.strip()[:_WEB_SOURCE_SNIPPET_LIMIT]
        out.append(entry)

    for step in message.get("server_tool_calls") or []:
        if not isinstance(step, dict):
            continue
        for call in step.get("calls") or []:
            if not isinstance(call, dict):
                continue
            for src in call.get("sources") or []:
                add(src)
            page = call.get("page")
            if isinstance(page, dict):
                add(page)
    for ann in message.get("annotations") or []:
        add(ann)
    return out


class OpenAICompatClient:
    """OpenAI 兼容 /chat/completions 客户端（DeepSeek / GPT relay 共用）。"""

    def __init__(self, *, base_url: str, api_key: str, model: str, provider: str,
                 proxy_url: str | None = None, transport: httpx.BaseTransport | None = None,
                 timeout: float = 90.0) -> None:
        if not api_key:
            raise LLMError(f"{provider} API Key 未配置")
        if not base_url:
            raise LLMError(f"{provider} base_url 未配置")
        self.base_url = base_url
        self.provider = provider
        self.model = model
        self._client = httpx.Client(
            proxy=proxy_url,
            timeout=timeout,
            headers={"Authorization": f"Bearer {api_key}",
                     "Content-Type": "application/json"},
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def chat_json(self, system: str, user: str, *, max_tokens: int = 2000,
                  temperature: float = 0.2, model: str | None = None,
                  thinking: str | None = None,
                  web_search: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
        """调用 /chat/completions 并解析 JSON 对象。

        thinking="disabled" 时传 DeepSeek 的 {"type": "disabled"}：简单翻译/抽取任务不需要
        推理链，避免 reasoning token 占满 max_tokens 导致正文 JSON 被截断（finish_reason=length）。
        web_search=True 且 provider=deepseek 时声明服务端工具 deepseek_web_search，由模型自行
        决定是否联网；该工具不能与 response_format=json_object 同时使用，因此改由
        _extract_json_object 容错解析正文，并返回 usage["web_sources"] / ["web_search_requests"]。
        """
        url = self.base_url.rstrip("/") + "/chat/completions"
        model_name = model or self.model
        use_web_search = bool(web_search) and (self.provider or "").strip().lower() == "deepseek"
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if use_web_search:
            payload["tools"] = [_WEB_SEARCH_TOOL]
        else:
            payload["response_format"] = {"type": "json_object"}
        if thinking in ("disabled", "enabled"):
            payload["thinking"] = {"type": thinking}
        try:
            r = self._client.post(url, json=payload)
        except Exception as exc:  # noqa: BLE001
            raise LLMError(f"LLM 请求失败: {type(exc).__name__}: {exc}") from exc
        if r.status_code >= 400:
            raise LLMError(f"LLM HTTP {r.status_code}: {r.text[:200]}")
        body: Any = None
        message: dict[str, Any] = {}
        try:
            body = r.json()
            choice = body["choices"][0]
            message = choice["message"]
            parsed = _extract_json_object(message.get("content"))
            if not isinstance(parsed, dict):
                raise ValueError("content is not a JSON object")
        except Exception as exc:  # noqa: BLE001
            finish = None
            try:
                finish = body["choices"][0].get("finish_reason")
            except Exception:  # noqa: BLE001
                pass
            if finish == "length":
                raise LLMError(f"LLM 输出被截断（finish_reason=length，max_tokens 不足）: {exc}") from exc
            raise LLMError(f"LLM 返回无法解析为 JSON（finish_reason={finish}）: {exc}") from exc
        usage = body.get("usage") or {}
        tool_use = usage.get("server_tool_use") or {}
        try:
            web_search_requests = int(tool_use.get("tool_search") or 0)
        except (TypeError, ValueError):
            web_search_requests = 0
        usage_info = {
            "provider": self.provider,
            "model": str(body.get("model") or model_name),
            "input_tokens": usage.get("prompt_tokens"),
            "cached_input_tokens": usage.get("prompt_cache_hit_tokens"),
            "output_tokens": usage.get("completion_tokens"),
            "web_search_requests": web_search_requests,
            "web_sources": _collect_web_sources(message) if use_web_search else [],
        }
        return parsed, usage_info


class DeepSeekChatClient(OpenAICompatClient):
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None,
                 timeout: float = 90.0) -> None:
        super().__init__(
            base_url=settings.deepseek_base_url, api_key=settings.deepseek_api_key,
            model=settings.deepseek_model, provider="deepseek", proxy_url=settings.proxy_url,
            transport=transport, timeout=timeout,
        )


def make_llm_client(provider: str, settings: Settings, model: str | None = None,
                    transport: httpx.BaseTransport | None = None) -> OpenAICompatClient:
    """按 provider 配置构造客户端；当前部署仅配置 DeepSeek（模型名来自角色配置，不写死）。"""
    p = (provider or "").strip().lower()
    if p == "deepseek":
        return DeepSeekChatClient(settings, transport=transport)
    raise LLMError(f"unknown LLM provider: {provider}")

"""LLM客户端 - 支持多种模型"""

import json
from abc import ABC, abstractmethod
from typing import Optional, Any

from loguru import logger

from ..utils.http_client import get_http_client as _get_http_client


def get_shared_client():
    """Get or create a shared HTTP client with connection pooling."""
    return _get_http_client("llm", max_connections=50, max_keepalive=10, timeout=60)


async def close_shared_client() -> None:
    """Close the shared HTTP client."""
    from ..utils.http_client import close_http_client as _close

    await _close("llm")


class BaseLLMClient(ABC):
    """LLM客户端基类"""

    @abstractmethod
    async def chat(self, prompt: str) -> str:
        """发送聊天请求"""
        pass


class OpenAIClient(BaseLLMClient):
    """OpenAI客户端"""

    def __init__(
        self,
        api_key: str,
        model: str = "gpt-4",
        base_url: Optional[str] = None,
    ):
        self.api_key = api_key
        self.model = model
        self.base_url = base_url or "https://api.openai.com/v1"

    async def chat(self, prompt: str) -> str:
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
        }

        client = get_shared_client()
        response = await client.post(url, headers=headers, json=payload, timeout=60)
        response.raise_for_status()
        data = response.json()

        choices = data.get("choices", [])
        if not choices:
            raise ValueError(f"Unexpected LLM response (no choices): {data}")
        return choices[0].get("message", {}).get("content", "")


class AnthropicClient(BaseLLMClient):
    """Anthropic客户端"""

    def __init__(
        self,
        api_key: str,
        model: str = "claude-3-5-sonnet-20241022",
        base_url: Optional[str] = None,
    ):
        self.api_key = api_key
        self.model = model
        self.base_url = base_url or "https://api.anthropic.com"

    async def chat(self, prompt: str) -> str:
        url = f"{self.base_url}/v1/messages"
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": prompt}],
        }

        client = get_shared_client()
        response = await client.post(url, headers=headers, json=payload, timeout=60)
        response.raise_for_status()
        data = response.json()

        content = data.get("content", [])
        if not content:
            raise ValueError(f"Unexpected Anthropic response (no content): {data}")
        return content[0].get("text", "")


class CustomLLMClient(BaseLLMClient):
    """自定义LLM客户端 - 兼容OpenAI格式"""

    def __init__(self, api_key: str, model: str, base_url: str):
        self.api_key = api_key
        self.model = model
        self.base_url = base_url

    async def chat(self, prompt: str) -> str:
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
        }

        client = get_shared_client()
        response = await client.post(url, headers=headers, json=payload, timeout=60)
        response.raise_for_status()
        data = response.json()

        choices = data.get("choices", [])
        if not choices:
            raise ValueError(f"Unexpected LLM response (no choices): {data}")
        return choices[0].get("message", {}).get("content", "")


class GLMClient(BaseLLMClient):
    """智谱 GLM (BigModel) 客户端"""

    def __init__(
        self,
        api_key: str,
        model: str = "glm-4-plus",
        base_url: Optional[str] = None,
    ):
        self.api_key = api_key
        self.model = model
        self.base_url = base_url or "https://open.bigmodel.cn/api/paas/v4"

    async def chat(self, prompt: str) -> str:
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
        }

        client = get_shared_client()
        response = await client.post(url, headers=headers, json=payload, timeout=60)
        response.raise_for_status()
        data = response.json()

        choices = data.get("choices", [])
        if not choices:
            raise ValueError(f"Unexpected LLM response (no choices): {data}")
        return choices[0].get("message", {}).get("content", "")


class QwenClient(BaseLLMClient):
    """通义千问 (DashScope) 客户端"""

    def __init__(
        self,
        api_key: str,
        model: str = "qwen-plus",
        base_url: Optional[str] = None,
    ):
        self.api_key = api_key
        self.model = model
        self.base_url = base_url or "https://coding.dashscope.aliyuncs.com/v1"

    async def chat(self, prompt: str) -> str:
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
        }

        client = get_shared_client()
        response = await client.post(url, headers=headers, json=payload, timeout=60)
        response.raise_for_status()
        data = response.json()

        choices = data.get("choices", [])
        if not choices:
            raise ValueError(f"Unexpected LLM response (no choices): {data}")
        return choices[0].get("message", {}).get("content", "")


def create_llm_client(
    provider: str,
    api_key: str,
    model: str,
    base_url: Optional[str] = None,
) -> BaseLLMClient:
    """创建LLM客户端"""
    if provider == "openai":
        return OpenAIClient(api_key, model, base_url)
    elif provider == "anthropic":
        return AnthropicClient(api_key, model, base_url)
    elif provider == "glm":
        return GLMClient(api_key, model, base_url)
    elif provider == "qwen":
        return QwenClient(api_key, model, base_url)
    elif provider == "custom":
        if not base_url:
            raise ValueError("base_url is required for custom LLM provider")
        return CustomLLMClient(api_key, model, base_url)
    else:
        raise ValueError(f"Unknown LLM provider: {provider}")


class LLMClient(BaseLLMClient):
    """统一的LLM客户端"""

    MAX_RETRIES = 2
    RETRY_DELAY = 2  # seconds

    def __init__(
        self,
        provider: str,
        api_key: str,
        model: str,
        base_url: Optional[str] = None,
    ):
        self._client = create_llm_client(provider, api_key, model, base_url)
        self.provider = provider
        self.model = model

    async def chat(self, prompt: str) -> str:
        import asyncio
        last_error = None
        for attempt in range(self.MAX_RETRIES + 1):
            try:
                return await self._client.chat(prompt)
            except Exception as e:
                last_error = e
                if attempt < self.MAX_RETRIES:
                    logger.warning(f"LLM request failed (attempt {attempt + 1}/{self.MAX_RETRIES + 1}), retrying in {self.RETRY_DELAY}s: {e}")
                    await asyncio.sleep(self.RETRY_DELAY)
                else:
                    logger.error(f"LLM request failed after {self.MAX_RETRIES + 1} attempts: {e}")
        raise last_error

    async def chat_json(self, prompt: str) -> dict:
        """发送聊天请求，返回JSON"""
        response = await self.chat(prompt)

        try:
            # 清理markdown代码块标记
            cleaned = response.strip()
            if cleaned.startswith("```json"):
                cleaned = cleaned[7:]
            elif cleaned.startswith("```"):
                cleaned = cleaned[3:]
            if cleaned.endswith("```"):
                cleaned = cleaned[:-3]
            cleaned = cleaned.strip()

            return json.loads(cleaned)
        except json.JSONDecodeError as e:
            logger.warning(f"Failed to parse JSON response: {response}")
            raise ValueError(f"Invalid JSON response: {e}")
from __future__ import annotations

from .mock import MockProvider
from .ollama import OllamaProvider
from .stub import NeutralStubProvider
from .xai import XAIProvider


def make_provider(name: str, timeout_seconds: int = 3600, *, api_key: str | None = None):
    normalized = name.strip().lower()
    if normalized == "mock":
        return MockProvider()
    if normalized in {"stub", "neutral"}:
        return NeutralStubProvider()
    if normalized == "ollama":
        return OllamaProvider(timeout_seconds=timeout_seconds)
    if normalized == "xai":
        return XAIProvider(timeout_seconds=timeout_seconds, api_key=api_key)
    raise ValueError(f"unsupported provider: {name}")


__all__ = [
    "MockProvider",
    "NeutralStubProvider",
    "OllamaProvider",
    "XAIProvider",
    "make_provider",
]

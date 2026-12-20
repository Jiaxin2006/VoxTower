"""Multi-platform AI coding agent adapters for VoicePilot."""

from __future__ import annotations

from typing import Dict, Type, Union

from voicepilot.adapters.antigravity import (
    AntigravityAdapter,
    list_antigravity_app_conversations,
)
from voicepilot.adapters.base import (
    BaseAgentAdapter,
    condense_for_speech,
    detect_approval_needed,
)
from voicepilot.adapters.chatgpt import ChatGPTAdapter
from voicepilot.adapters.claude import ClaudeAdapter
from voicepilot.adapters.mock import MockAdapter
from voicepilot.models import Provider

_ADAPTER_REGISTRY: Dict[Provider, Type[BaseAgentAdapter]] = {
    Provider.ANTIGRAVITY: AntigravityAdapter,
    Provider.CHATGPT: ChatGPTAdapter,
    Provider.CLAUDE: ClaudeAdapter,
    Provider.MOCK: MockAdapter,
}


def get_adapter(provider: Union[Provider, str]) -> BaseAgentAdapter:
    """Instantiate the platform adapter corresponding to a Provider enum or alias string."""
    normalized = provider if isinstance(provider, Provider) else Provider.normalize(str(provider))
    adapter_cls = _ADAPTER_REGISTRY.get(normalized)
    if adapter_cls is None:
        raise ValueError(f"No adapter registered for provider: {provider}")
    return adapter_cls()


__all__ = [
    "BaseAgentAdapter",
    "AntigravityAdapter",
    "ChatGPTAdapter",
    "ClaudeAdapter",
    "MockAdapter",
    "condense_for_speech",
    "detect_approval_needed",
    "list_antigravity_app_conversations",
    "get_adapter",
]

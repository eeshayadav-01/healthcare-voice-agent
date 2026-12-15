"""Wire a ConversationEngine for one session."""

from __future__ import annotations

from clinic_agent.agent.engine import ConversationEngine
from clinic_agent.agent.llm import AnthropicProvider, LLMProvider, OfflineMockProvider
from clinic_agent.agent.state import SessionState
from clinic_agent.clock import Clock
from clinic_agent.config import Settings, has_anthropic_credentials
from clinic_agent.tools.client import ClinicClient
from clinic_agent.tools.executor import ToolExecutor
from clinic_agent.tools.faq import FaqKnowledgeBase


def build_provider(settings: Settings) -> LLMProvider:
    mode = settings.llm_mode
    if mode == "live" or (mode == "auto" and has_anthropic_credentials()):
        return AnthropicProvider(
            model=settings.model, effort=settings.effort, timeout_s=settings.llm_timeout_s, fallbacks=settings.llm_fallbacks
        )
    return OfflineMockProvider()


def build_engine(provider: LLMProvider, client: ClinicClient, faq: FaqKnowledgeBase, clock: Clock) -> ConversationEngine:
    return ConversationEngine(provider, ToolExecutor(client, SessionState(), faq, clock))

"""Text chat with the receptionist in the terminal (same engine as voice).

    uv run python -m clinic_agent.cli            # live if credentials exist, else offline mock
    AGENT_LLM_MODE=mock uv run python -m clinic_agent.cli

Runs the clinic backend in-process (over an in-memory HTTP transport). Every
read-back is treated as delivered once printed.
"""

from __future__ import annotations

import asyncio
import logging
import sys

from clinic_agent.agent.factory import build_engine, build_provider
from clinic_agent.backend.api import create_app
from clinic_agent.clock import SystemClock
from clinic_agent.config import FAQ_PATH, load_settings
from clinic_agent.observability import configure_logging
from clinic_agent.tools.client import ClinicClient
from clinic_agent.tools.faq import FaqKnowledgeBase


async def main() -> None:
    configure_logging(logging.INFO if "-v" in sys.argv else logging.WARNING)
    settings = load_settings()
    clock = SystemClock()
    client = ClinicClient.in_process(create_app(settings, clock))
    provider = build_provider(settings)
    engine = build_engine(provider, client, FaqKnowledgeBase.load(FAQ_PATH), clock)
    label = f"LIVE {provider.model}" if provider.mode == "live" else "OFFLINE MOCK (no LLM; set ANTHROPIC_API_KEY for live)"
    print(f"[{label}]  session {engine.session_id}. Ctrl-D to quit.\n")
    print(f"agent> {engine.greeting}")
    interactive = sys.stdin.isatty()
    while True:
        try:
            text = input("you> " if interactive else "")
        except EOFError:
            break
        if not interactive:
            print(f"you> {text}")
        res = await engine.handle(text)
        tools = ", ".join(f"{c['tool']}{'' if c['ok'] else ':' + str(c['code'])}" for c in res.tool_calls)
        print(f"agent> {res.reply}")
        print(f"       ({res.latency_ms} ms{'; tools: ' + tools if tools else ''}{'; DEGRADED' if res.degraded else ''})")
        if res.awaiting_confirmation:
            engine.mark_delivered(res.awaiting_confirmation)
        if res.ended:
            break
    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())

"""Published prices, for cost estimates. The only place prices are written down.

Checked on PRICED_ON against platform.claude.com/docs/en/about-claude/pricing
and deepgram.com/pricing (pay as you go). Twilio: twilio.com/en-us/voice/pricing/us,
checked on 2026-12-23. Estimates leave out discounts, credits
and taxes, so they are not the bill.
"""

from __future__ import annotations

import math

PRICED_ON = "2026-12-22"

# USD per million tokens. Cache writes at the 5-minute rate, the one the agent uses.
# The older models are there because a refused request may be answered by one of them.
CLAUDE = {
    "claude-opus-5-6": {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 5.00},
    "claude-opus-5-5": {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 5.00},
    "claude-opus-5": {"input": 5.00, "output": 25.00, "cache_read": 0.50, "cache_write": 6.25},
    "claude-opus-4-8": {"input": 5.00, "output": 25.00, "cache_read": 0.50, "cache_write": 6.25},
}
FLUX_PER_MINUTE = 0.0065  # audio sent to be transcribed; a promotional price, "was $0.0077"
TWILIO_PER_MINUTE = 0.0085 + 0.0044  # receiving a call on a US local number, and its audio stream
AURA_PER_1000_CHARS = 0.030  # text sent to be spoken, even if playback is cut off

TOKEN_FIELDS = {
    "input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_tokens", "cache_write": "cache_write_tokens",
}


def claude_usd(model: str, usage: dict) -> float | None:
    """Cost of one model call; None if tokens were used at a price we don't know."""
    tokens = {kind: usage.get(name) or 0 for kind, name in TOKEN_FIELDS.items()}
    if not any(tokens.values()):
        return 0.0
    price = CLAUDE.get(model)
    if price is None:
        return None
    return sum(tokens[kind] * price[kind] for kind in tokens) / 1e6


def listening_usd(audio_seconds: float) -> float:
    return audio_seconds / 60 * FLUX_PER_MINUTE


def phone_usd(seconds: float) -> float:
    """Twilio's part of a call. Every minute that was started is billed in full."""
    return max(1, math.ceil(seconds / 60)) * TWILIO_PER_MINUTE


def speech_usd(characters: int) -> float:
    return characters / 1000 * AURA_PER_1000_CHARS

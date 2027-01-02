"""The one place that names OpenAI's text models and the settings they accept.

OpenAI retires models on published dates
(https://developers.openai.com/api/docs/deprecations). GPT-4 and GPT-3.5 stopped
on 23 October 2026; GPT-4o and GPT-4.1 stop on 14 January 2027. A retired name
can still sit in a server's environment or in the stored drafting settings, so
``current_model`` replaces it wherever a name is read.

The GPT-6 models also refuse what the older ones needed: ``max_tokens`` is an
error, and so is any temperature but the default unless reasoning is off.
Reasoning is off here because its hidden tokens count against the same limit,
and the limits in this code were sized for the visible answer alone.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

#: Drafting, checking and extraction: the work GPT-4o and GPT-4.1 did.
DEFAULT_CHAT_MODEL = "gpt-6.1-terra"

#: Reviews, categories and word lists: the work GPT-4o mini did.
LIGHT_CHAT_MODEL = "gpt-6-luna"

#: Length limit for the plan written before a letter draft. gpt-6-luna writes
#: 2,100 to 2,900 tokens where GPT-4o mini stayed under 1,800.
PLAN_REPLY_TOKENS = 6000

#: OpenAI text models an administrator can pick for letter drafting.
SELECTABLE_CHAT_MODELS = (DEFAULT_CHAT_MODEL, LIGHT_CHAT_MODEL)

# Text models only: the speech and transcription models that share the "gpt-4o"
# prefix have their own replacements and are not used here.
_RETIRED = re.compile(
    r"(?:gpt-4o(?:-mini)?|gpt-4\.1(?:-mini|-nano)?|gpt-4(?:-turbo|-32k)?|gpt-3\.5-turbo(?:-16k)?)"
    r"(?:-\d{4}(?:-\d{2}-\d{2})?)?(?:-preview)?",
    re.IGNORECASE,
)


def current_model(name: Optional[str]) -> str:
    """``name``, or its replacement when it is missing or has been retired."""
    cleaned = (name or "").strip()
    if not cleaned:
        return DEFAULT_CHAT_MODEL
    if _RETIRED.fullmatch(cleaned):
        small = re.search(r"mini|nano|gpt-3\.5", cleaned, re.IGNORECASE)
        return LIGHT_CHAT_MODEL if small else DEFAULT_CHAT_MODEL
    return cleaned


def reasoning_can_be_off(model: str) -> bool:
    """True for the GPT-6 family, which takes the newer call settings."""
    return model.lower().startswith("gpt-6")


def chat_settings(model: Optional[str], *, max_tokens: int, temperature: float) -> Dict[str, Any]:
    """Model, length limit and temperature for a Chat Completions call."""
    chosen = current_model(model)
    if reasoning_can_be_off(chosen):
        return {
            "model": chosen,
            "max_completion_tokens": max_tokens,
            "reasoning_effort": "none",
            "temperature": temperature,
        }
    return {"model": chosen, "max_tokens": max_tokens, "temperature": temperature}


def responses_settings(
    model: Optional[str], *, max_tokens: int, temperature: float
) -> Dict[str, Any]:
    """Model, length limit and temperature for a Responses API call."""
    chosen = current_model(model)
    settings: Dict[str, Any] = {
        "model": chosen,
        "max_output_tokens": max_tokens,
        "temperature": temperature,
    }
    if reasoning_can_be_off(chosen):
        settings["reasoning"] = {"effort": "none"}
    return settings

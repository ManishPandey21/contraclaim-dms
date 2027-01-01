### Config Module: config/openai_config.py

from ..core.openai_models import DEFAULT_CHAT_MODEL

OPENAI_MODELS = {
"embedding": "text-embedding-3-small",
"chat": DEFAULT_CHAT_MODEL,
"responses": DEFAULT_CHAT_MODEL
}

"""User text used in a MongoDB ``$regex`` must match literally.

Search boxes, filters and reference lookups put caller text into ``$regex``.
Unescaped, that text is a pattern: ``.*`` matches every row in scope, ``(``
raises a server error, and a nested quantifier can keep the primary busy on a
large collection. Every such site goes through ``literal_pattern`` (contains)
or ``exact_pattern`` (whole value), which escape the text and cap its length.
"""

from __future__ import annotations

import re
from typing import Any

#: Longer search text is cut, not refused, so a pasted paragraph still searches.
MAX_SEARCH_CHARS = 200


def literal_pattern(value: Any, *, max_chars: int = MAX_SEARCH_CHARS) -> str:
    """A ``$regex`` that matches ``value`` as plain text anywhere in the field."""
    return re.escape(str(value if value is not None else "").strip()[:max_chars])


def exact_pattern(value: Any, *, max_chars: int = MAX_SEARCH_CHARS) -> str:
    """A ``$regex`` that matches the whole field equal to ``value`` (case per ``$options``)."""
    return f"^{literal_pattern(value, max_chars=max_chars)}$"

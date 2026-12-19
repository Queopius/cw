from __future__ import annotations

import re
import unicodedata

MIN_WIDTH = 36
DEFAULT_WIDTH = 80
MAX_WIDTH = 88


def bounded_width(terminal_width: int) -> int:
    """Keep the canvas readable without overflowing or stretching indefinitely."""
    return max(20, min(MAX_WIDTH, terminal_width))


def display_width(value: str) -> int:
    """Return terminal cells occupied by ordinary Unicode text."""
    return sum(
        0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
        for char in value
    )


def truncate(value: str, width: int, *, ellipsis: str = "…") -> str:
    if width <= 0:
        return ""
    if display_width(value) <= width:
        return value
    ellipsis_width = display_width(ellipsis)
    limit = max(0, width - ellipsis_width)
    result: list[str] = []
    used = 0
    for char in value:
        char_width = display_width(char)
        if used + char_width > limit:
            break
        result.append(char)
        used += char_width
    return "".join(result) + (ellipsis if ellipsis_width <= width else "")


def visible_ljust(left: str, right: str, width: int) -> str:
    if width <= 0:
        return ""
    if not right:
        left = truncate(left, width)
        return left + " " * max(0, width - display_width(left))
    right = truncate(right, width)
    left = truncate(left, max(0, width - display_width(right) - (1 if right else 0)))
    gap = max(1, width - display_width(left) - display_width(right)) if left and right else 0
    return f"{left}{' ' * gap}{right}"


def wrap(value: str, width: int) -> list[str]:
    width = max(1, width)
    lines: list[str] = []
    for paragraph in value.splitlines() or [""]:
        current = ""
        pending_space = ""
        for token in re.findall(r"\s+|\S+", paragraph.expandtabs()):
            if token.isspace():
                if current:
                    pending_space = token
                continue
            candidate = f"{current}{pending_space}{token}"
            if display_width(candidate) <= width:
                current = candidate
                pending_space = ""
                continue
            if display_width(token) <= width:
                if current:
                    lines.append(current)
                current = token
                pending_space = ""
                continue
            if current:
                available = width - display_width(current) - display_width(pending_space)
                if available > 0:
                    piece, token = _take_prefix(token, available)
                    lines.append(f"{current}{pending_space}{piece}")
                else:
                    lines.append(current)
                current = ""
                pending_space = ""
            while display_width(token) > width:
                piece, token = _take_prefix(token, width)
                lines.append(piece)
            current = token
        if current or not paragraph.strip():
            lines.append(current)
    return lines or [""]


def _take_prefix(value: str, width: int) -> tuple[str, str]:
    result: list[str] = []
    used = 0
    index = 0
    while index < len(value):
        char_width = display_width(value[index])
        if used + char_width > width:
            break
        result.append(value[index])
        used += char_width
        index += 1
    if not result and value:
        result.append(value[0])
        index = 1
    return "".join(result), value[index:]


def display_state(value: str) -> str:
    return value.replace("_", " ")

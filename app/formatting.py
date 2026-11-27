"""Безопасное форматирование Markdown, TipTap JSON, LaTeX-формул и дат."""

from __future__ import annotations

import html
import json
import re
from datetime import datetime
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from markdown_it import MarkdownIt

from app.config import DEFAULT_TIMEZONE

_MD = MarkdownIt("commonmark", {"html": False, "breaks": True, "linkify": False}).enable("table")

_MEDIA_RE = re.compile(
    r"(?:https?://[^/\s\"')]+)?(?:/api)?/(?:(lessons)/(\d+)/inline-media/([A-Za-z0-9_.-]+)|(problems)/(\d+)/statement-media/([A-Za-z0-9_.-]+))"
)


def rewrite_media_urls(text: str) -> str:
    """Переписывает внутренние ссылки на медиа youit-edu.ru на локальные маршруты прокси."""

    def _replace(match: re.Match[str]) -> str:
        if match.group(1) == "lessons":
            return f"/media/lesson/{match.group(2)}/{match.group(3)}"
        return f"/media/problem/{match.group(5)}/{match.group(6)}"

    return _MEDIA_RE.sub(_replace, text)


def extract_media_refs(value: Any) -> list[tuple[str, int, str]]:
    """Извлекает ссылки вида (lesson|problem, owner_id, media_id) из строки или TipTap JSON."""
    raw = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value or "")
    refs: list[tuple[str, int, str]] = []
    seen: set[tuple[str, int, str]] = set()
    for match in _MEDIA_RE.finditer(raw):
        if match.group(1) == "lessons":
            item = ("lesson", int(match.group(2)), match.group(3))
        else:
            item = ("problem", int(match.group(5)), match.group(6))
        if item not in seen:
            seen.add(item)
            refs.append(item)
    return refs


def _sanitize_href(url: str) -> str:
    rewritten = rewrite_media_urls(url.strip())
    if rewritten.startswith("/"):
        return rewritten
    parsed = urlparse(rewritten)
    if parsed.scheme in {"http", "https", "mailto"}:
        return rewritten
    return "#"


def _protect_math(text: str) -> tuple[str, list[tuple[str, bool]]]:
    """Выносит $$...$$, $...$, \\[...\\], \\(...\\) в безопасные плейсхолдеры перед Markdown."""
    placeholders: list[tuple[str, bool]] = []
    out: list[str] = []
    i = 0
    n = len(text)
    in_code_fence = False
    in_inline_code = False

    while i < n:
        if text.startswith("```", i) and not in_inline_code:
            in_code_fence = not in_code_fence
            out.append("```")
            i += 3
            continue
        if not in_code_fence and text[i] == "`":
            in_inline_code = not in_inline_code
            out.append("`")
            i += 1
            continue
        if in_code_fence or in_inline_code:
            out.append(text[i])
            i += 1
            continue
        if text[i] == "\\" and i + 1 < n and text[i + 1] == "$":
            out.append("&#36;")
            i += 2
            continue
        if text.startswith("$$", i):
            end = text.find("$$", i + 2)
            if end != -1:
                idx = len(placeholders)
                placeholders.append((text[i + 2 : end], True))
                out.append(f"@@MATHBLOCK_{idx}@@")
                i = end + 2
                continue
        if text.startswith(r"\[", i):
            end = text.find(r"\]", i + 2)
            if end != -1:
                idx = len(placeholders)
                placeholders.append((text[i + 2 : end], True))
                out.append(f"@@MATHBLOCK_{idx}@@")
                i = end + 2
                continue
        if text.startswith(r"\(", i):
            end = text.find(r"\)", i + 2)
            if end != -1:
                idx = len(placeholders)
                placeholders.append((text[i + 2 : end], False))
                out.append(f"@@MATHINLINE_{idx}@@")
                i = end + 2
                continue
        if text[i] == "$":
            # Ищем закрывающий одинарный $ (без переноса на пустую строку)
            j = i + 1
            found = -1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "$":
                    found = j
                    break
                if text[j : j + 2] == "\n\n":
                    break
                j += 1
            if found != -1 and found > i + 1:
                idx = len(placeholders)
                placeholders.append((text[i + 1 : found], False))
                out.append(f"@@MATHINLINE_{idx}@@")
                i = found + 1
                continue
        out.append(text[i])
        i += 1
    return "".join(out), placeholders


def _restore_math(rendered_html: str, placeholders: list[tuple[str, bool]]) -> str:
    for idx, (latex, is_block) in enumerate(placeholders):
        escaped = html.escape(latex)
        if is_block:
            token = f"@@MATHBLOCK_{idx}@@"
            replacement = f'<div class="math-block">$${escaped}$$</div>'
        else:
            token = f"@@MATHINLINE_{idx}@@"
            replacement = f'<span class="math-inline">${escaped}$</span>'
        rendered_html = rendered_html.replace(token, replacement)
    return rendered_html


def _render_tiptap_marks(text: str, marks: list[dict[str, Any]] | None) -> str:
    escaped = html.escape(text)
    if not marks:
        return escaped
    for mark in marks:
        mtype = mark.get("type")
        attrs = mark.get("attrs") or {}
        if mtype == "bold":
            escaped = f"<strong>{escaped}</strong>"
        elif mtype == "italic":
            escaped = f"<em>{escaped}</em>"
        elif mtype == "underline":
            escaped = f"<u>{escaped}</u>"
        elif mtype == "strike":
            escaped = f"<s>{escaped}</s>"
        elif mtype == "code":
            escaped = f"<code>{escaped}</code>"
        elif mtype == "link":
            href = html.escape(_sanitize_href(str(attrs.get("href") or "#")))
            escaped = f'<a href="{href}" target="_blank" rel="noopener noreferrer">{escaped}</a>'
    return escaped


def _render_tiptap_node(node: dict[str, Any]) -> str:
    ntype = node.get("type", "")
    attrs = node.get("attrs") or {}
    children = "".join(_render_tiptap_node(child) for child in (node.get("content") or []))

    if ntype == "doc":
        return children
    if ntype == "text":
        return _render_tiptap_marks(str(node.get("text") or ""), node.get("marks"))
    if ntype == "hardBreak":
        return "<br>"
    if ntype == "horizontalRule":
        return "<hr>"
    if ntype == "paragraph":
        return f"<p>{children}</p>"
    if ntype == "heading":
        level = min(6, max(1, int(attrs.get("level") or 3)))
        return f"<h{level}>{children}</h{level}>"
    if ntype == "bulletList":
        return f"<ul>{children}</ul>"
    if ntype == "orderedList":
        start = int(attrs.get("start") or 1)
        return f'<ol start="{start}">{children}</ol>'
    if ntype == "listItem":
        return f"<li>{children}</li>"
    if ntype == "blockquote":
        return f"<blockquote>{children}</blockquote>"
    if ntype == "codeBlock":
        lang = html.escape(str(attrs.get("language") or ""))
        return f'<pre><code class="language-{lang}">{children}</code></pre>'
    if ntype == "inlineMath":
        latex = html.escape(str(attrs.get("latex") or ""))
        return f'<span class="math-inline">${latex}$</span>'
    if ntype == "blockMath":
        latex = html.escape(str(attrs.get("latex") or ""))
        return f'<div class="math-block">$${latex}$$</div>'
    if ntype == "image":
        src = html.escape(_sanitize_href(str(attrs.get("src") or "")))
        alt = html.escape(str(attrs.get("alt") or ""))
        return f'<figure class="statement-image"><img src="{src}" alt="{alt}" loading="lazy"></figure>'
    if ntype == "table":
        return f'<table class="rich-table"><tbody>{children}</tbody></table>'
    if ntype == "tableRow":
        return f"<tr>{children}</tr>"
    if ntype == "tableHeader":
        return f"<th>{children}</th>"
    if ntype == "tableCell":
        return f"<td>{children}</td>"
    if ntype == "blank":
        return '<span class="quiz-blank-slot">[ ___ ]</span>'
    return children


def render_rich_content(value: Any) -> str:
    """Рендерит Markdown+LaTeX или TipTap JSON в безопасный HTML."""
    if value is None:
        return ""
    if isinstance(value, dict) and value.get("type") == "doc":
        return _render_tiptap_node(value)

    text = str(value)
    stripped = text.strip()
    if not stripped:
        return ""

    if stripped.startswith("{") and '"type"' in stripped:
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict) and parsed.get("type") == "doc":
                return _render_tiptap_node(parsed)
        except json.JSONDecodeError:
            pass

    rewritten = rewrite_media_urls(text)
    protected, placeholders = _protect_math(rewritten)
    rendered = _MD.render(protected)
    return _restore_math(rendered, placeholders)


def format_dt_local(iso_str: str | None, *, include_seconds: bool = False) -> str:
    """Форматирует ISO-дату в часовом поясе пользователя."""
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        local_dt = dt.astimezone(ZoneInfo(DEFAULT_TIMEZONE))
        fmt = "%d.%m.%Y %H:%M:%S" if include_seconds else "%d.%m.%Y %H:%M"
        return local_dt.strftime(fmt)
    except ValueError:
        return iso_str


def format_time_range(start_iso: str | None, end_iso: str | None) -> str:
    """Форматирует интервал начала и окончания занятия."""
    if not start_iso:
        return "—"
    try:
        start_dt = datetime.fromisoformat(start_iso.replace("Z", "+00:00")).astimezone(ZoneInfo(DEFAULT_TIMEZONE))
        if end_iso:
            end_dt = datetime.fromisoformat(end_iso.replace("Z", "+00:00")).astimezone(ZoneInfo(DEFAULT_TIMEZONE))
            return f"{start_dt.strftime('%d.%m.%Y %H:%M')} – {end_dt.strftime('%H:%M')}"
        return start_dt.strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return start_iso


VERDICT_LABELS: dict[str, tuple[str, str]] = {
    "correct": ("Полное решение", "verdict-ac"),
    "ac": ("Полное решение", "verdict-ac"),
    "accepted": ("Полное решение", "verdict-ac"),
    "wrong-answer": ("Неправильный ответ", "verdict-wa"),
    "wrong_answer": ("Неправильный ответ", "verdict-wa"),
    "compiler-error": ("Ошибка компиляции", "verdict-ce"),
    "compile-error": ("Ошибка компиляции", "verdict-ce"),
    "compilation-error": ("Ошибка компиляции", "verdict-ce"),
    "runtime-error": ("Ошибка исполнения", "verdict-re"),
    "run-error": ("Ошибка исполнения", "verdict-re"),
    "timelimit": ("Превышено ограничение времени", "verdict-tl"),
    "time-limit": ("Превышено ограничение времени", "verdict-tl"),
    "time limit": ("Превышено ограничение времени", "verdict-tl"),
    "time-limit-exceeded": ("Превышено ограничение времени", "verdict-tl"),
    "memory-limit": ("Превышено ограничение памяти", "verdict-ml"),
    "memory limit exceeded": ("Превышено ограничение памяти", "verdict-ml"),
    "output-limit": ("Превышен лимит вывода", "verdict-wa"),
    "output-limit-exceeded": ("Превышен лимит вывода", "verdict-wa"),
    "presentation-error": ("Ошибка представления", "verdict-pe"),
    "presentation": ("Ошибка представления", "verdict-pe"),
    "presentation error": ("Ошибка представления", "verdict-pe"),
    "no-output": ("Нет вывода", "verdict-wa"),
    "security-violation": ("Нарушение безопасности", "verdict-re"),
    "pending": ("В очереди / тестируется", "verdict-pending"),
    "judging": ("Тестируется", "verdict-pending"),
    "queued": ("В очереди", "verdict-pending"),
    "queue": ("В очереди", "verdict-pending"),
    "compiling": ("Компиляция", "verdict-pending"),
    "running": ("Выполняется", "verdict-pending"),
    "executing": ("Выполняется", "verdict-pending"),
    "in-progress": ("Проверяется", "verdict-pending"),
    "in progress": ("Проверяется", "verdict-pending"),
    "skipped": ("Пропущено", "verdict-muted"),
    "aborted": ("Прервано", "verdict-muted"),
}


def format_verdict(code: str | None) -> tuple[str, str]:
    """Возвращает человекочитаемое описание вердикта и CSS-класс."""
    if not code:
        return "Неизвестно", "verdict-muted"
    normalized = code.strip().lower()
    return VERDICT_LABELS.get(normalized, (code, "verdict-wa"))

#!/data/data/com.termux/files/usr/bin/python3
"""Lightweight Telegram <-> Antigravity CLI (agy) bridge for Termux.

Uses Python standard library only (zero external packages).
Calls Termux `agy` via `node /data/data/com.termux/files/usr/bin/agy` to avoid
the `/usr/bin/env: bad interpreter` shebang issue on Termux.

Env file (default: ~/.config/tg_agy_bridge/env, chmod 600):
  TG_BOT_TOKEN=<separate bot token from @BotFather>
  ALLOWED_USER_IDS=<comma-separated positive numeric Telegram user IDs>
  AGY_WORKDIR=/data/data/com.termux/files/home
  AGY_MODEL=                  # optional default model
  AGY_EFFORT=                 # optional default effort (none|low|medium|high|xhigh|max)
  AGY_MODE=plan               # optional default mode (plan|accept-edits|auto)
  AGY_TIMEOUT_SEC=300         # optional timeout per turn (seconds)
  AGY_SKIP_PERMISSIONS=false  # keep false unless explicitly wanted
"""

from __future__ import annotations

import datetime
import html
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_ENV_PATH = Path.home() / ".config" / "tg_agy_bridge" / "env"
DEFAULT_STATE_PATH = Path.home() / ".local" / "state" / "tg_agy_bridge" / "state.json"
DEFAULT_NODE_BIN = "/data/data/com.termux/files/usr/bin/node"
DEFAULT_AGY_BIN = "/data/data/com.termux/files/usr/bin/agy"
VALID_EFFORTS = {"none", "low", "medium", "high", "xhigh", "max"}
VALID_MODES = {"plan", "accept-edits", "auto"}
TELEGRAM_MAX_LEN = 4000
TELEGRAM_HTML_MAX_LEN = 4096
TELEGRAM_MD_CHUNK_LEN = 3200
TELEGRAM_TABLE_COMPACT_MAX_WIDTH = 52
MAX_TG_FILE_BYTES = 20 * 1024 * 1024
MEDIA_GROUP_DEBOUNCE_SEC = 1.3
DEFAULT_ATTACHMENT_PROMPT = "첨부한 파일을 확인하고 핵심 내용을 정리해 주십시오."
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9가-힣ㄱ-ㅎㅏ-ㅣ._-]+")
_SAFE_URL_RE = re.compile(r"^(?:https?://|tg://|mailto:)", re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})([^\s`]*)\s*$")
_FENCE_LANG_RE = re.compile(r"^[A-Za-z0-9_+#.-]+$")
_HEADING_RE = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_BULLET_RE = re.compile(r"^(\s*)[-*+]\s+(.+)$")
_NUMBERED_RE = re.compile(r"^(\s*)(\d+[.)])\s+(.+)$")
_INLINE_CODE_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1")
_MD_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(((?:https?|tg)://[^\s<>()]*(?:\([^\s<>()]*\)[^\s<>()]*)*|mailto:[^\s<>()]+)\)")
_FILE_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(file://[^\s<>()]*(?:\([^\s<>()]*\)[^\s<>()]*)*\)", re.IGNORECASE)
_STRIKE_RE = re.compile(r"~~(?!\s)(.+?)(?<!\s)~~")
_BOLD_ITALIC_RE = re.compile(r"(?<!\*)\*\*\*(?!\*)(.+?)(?<!\*)\*\*\*(?!\*)")
_BOLD_STAR_RE = re.compile(r"(?<!\*)\*\*(?!\*)(.+?)(?<!\*)\*\*(?!\*)")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__(?!\s)(.+?)(?<!\s)__(?!\w)")
_DUNDER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*(?!\s|\*)(.+?)(?<!\s|\*)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<![\w/])_(?!\s)([^_\n]+?)(?<!\s)_(?![\w/])")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{1,}:?$")


def parse_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.is_file():
        return data
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        data[key] = val
    return data


def parse_allowed_ids(raw: str) -> set[int]:
    """Fail-closed whitelist parser: rejects empty, zero, negative, or non-numeric entries."""
    ids: set[int] = set()
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        if not re.fullmatch(r"[0-9]+", tok):
            raise ValueError(f"ALLOWED_USER_IDS contains non-numeric entry: {tok!r}")
        uid = int(tok)
        if uid <= 0:
            raise ValueError("ALLOWED_USER_IDS must contain strictly positive integers")
        ids.add(uid)
    if not ids:
        raise ValueError("ALLOWED_USER_IDS is empty (fail-closed: refusing to start)")
    return ids


def parse_bool(raw: str, default: bool = False) -> bool:
    if raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def redact(text: str, token: str) -> str:
    if token:
        text = text.replace(token, "<TG_BOT_TOKEN>")
    return re.sub(r"[0-9]{7,}:[A-Za-z0-9_-]{20,}", "<TG_BOT_TOKEN>", text)


def chunk_text(text: str, max_len: int = TELEGRAM_MAX_LEN) -> list[str]:
    if not text:
        return ["(빈 응답)"]
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    rest = text
    while rest:
        if len(rest) <= max_len:
            chunks.append(rest)
            break
        split_at = rest.rfind("\n", 0, max_len)
        if split_at < max_len // 2:
            split_at = max_len
        chunks.append(rest[:split_at])
        rest = rest[split_at:].lstrip("\n") if split_at < len(rest) and rest[split_at : split_at + 1] == "\n" else rest[split_at:]
    return chunks


def _make_sentinel(text: str) -> str:
    prefix = "TGPH"
    while prefix in text:
        prefix += "X"
    return prefix


def chunk_markdown(text: str, max_len: int = TELEGRAM_MD_CHUNK_LEN) -> list[str]:
    """Split markdown on line boundaries while keeping fenced code blocks balanced."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized:
        return ["(빈 응답)"]
    if len(normalized) <= max_len:
        return [normalized]

    lines = normalized.split("\n")
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    in_fence = False
    fence_marker = ""
    fence_lang = ""

    def flush(close_fence: bool) -> None:
        nonlocal cur, cur_len
        if close_fence and fence_marker:
            cur.append(fence_marker)
        chunk = "\n".join(cur)
        if chunk:
            chunks.append(chunk)
        cur = []
        cur_len = 0

    for line in lines:
        add_len = len(line) + (1 if cur else 0)
        reserve = (len(fence_marker) + 1) if in_fence else 0
        if cur and (cur_len + add_len + reserve) > max_len:
            flush(close_fence=in_fence)
            if in_fence and fence_marker:
                reopen = f"{fence_marker}{fence_lang}"
                cur.append(reopen)
                cur_len = len(reopen)

        if len(line) + reserve > max_len and not cur:
            # Single line longer than max_len: split conservatively on spaces when possible.
            rest = line
            while rest:
                limit = max(1, max_len - reserve - (len(fence_marker) + 1 if in_fence else 0))
                if len(rest) <= limit:
                    cur.append(rest)
                    cur_len = len(rest)
                    rest = ""
                    break
                sp = rest.rfind(" ", 0, limit)
                cut = sp if sp >= limit // 2 else limit
                cur.append(rest[:cut])
                cur_len = len(rest[:cut])
                flush(close_fence=in_fence)
                if in_fence and fence_marker:
                    reopen = f"{fence_marker}{fence_lang}"
                    cur.append(reopen)
                    cur_len = len(reopen)
                rest = rest[cut:].lstrip(" ") if sp >= limit // 2 else rest[cut:]
            continue

        cur.append(line)
        cur_len += len(line) + (1 if len(cur) > 1 else 0)

        if not in_fence:
            m = _FENCE_OPEN_RE.match(line)
            if m:
                in_fence = True
                fence_marker = m.group(1)
                fence_lang = m.group(2)
        else:
            stripped = line.strip()
            if stripped.startswith(fence_marker) and stripped == fence_marker[0] * len(stripped) and len(stripped) >= len(fence_marker):
                in_fence = False
                fence_marker = ""
                fence_lang = ""

    if cur:
        flush(close_fence=in_fence)
    return chunks or ["(빈 응답)"]


def _apply_emphasis(escaped_text: str) -> str:
    s = _STRIKE_RE.sub(r"<s>\1</s>", escaped_text)
    s = _BOLD_ITALIC_RE.sub(r"<b><i>\1</i></b>", s)
    s = _BOLD_STAR_RE.sub(lambda m: f"<b>{m.group(1)}</b>", s)
    s = _BOLD_UNDER_RE.sub(lambda m: m.group(0) if _DUNDER_RE.fullmatch(m.group(1)) else f"<b>{m.group(1)}</b>", s)
    s = _ITALIC_STAR_RE.sub(r"<i>\1</i>", s)
    s = _ITALIC_UNDER_RE.sub(r"<i>\1</i>", s)
    return s


def _format_inline_md(text: str, sentinel: str, store: dict[str, str]) -> str:
    def put(value: str) -> str:
        key = f"{sentinel}I{len(store)}E"
        store[key] = value
        return key

    # 1) Protect inline code spans before HTML escaping so backtick contents stay verbatim.
    def repl_code(m: re.Match[str]) -> str:
        return put(f"<code>{html.escape(m.group(2), quote=False)}</code>")

    protected = _INLINE_CODE_RE.sub(repl_code, text)

    # 2) Escape remaining plain text for Telegram HTML.
    escaped = html.escape(protected, quote=False)

    # 3) Protect markdown links (whitelisted schemes only).
    def repl_link(m: re.Match[str]) -> str:
        raw_label = m.group(1)
        raw_url = html.unescape(m.group(2))
        if not _SAFE_URL_RE.match(raw_url):
            return m.group(0)
        safe_url = html.escape(raw_url, quote=True)
        safe_label = _apply_emphasis(raw_label)
        return put(f'<a href="{safe_url}">{safe_label}</a>')

    escaped = _MD_LINK_RE.sub(repl_link, escaped)

    # 3b) Render local file:// markdown links as their label only (Telegram cannot open file:// URLs).
    def repl_file_link(m: re.Match[str]) -> str:
        safe_label = _apply_emphasis(m.group(1))
        return put(safe_label)

    escaped = _FILE_LINK_RE.sub(repl_file_link, escaped)

    # 4) Apply inline emphasis markers on non-code, non-URL text.
    return _apply_emphasis(escaped)


def _split_md_table_row(line: str) -> list[str] | None:
    """Split a GFM markdown table row into cells while respecting escaped pipes and inline code."""
    s = line.strip()
    if "|" not in s:
        return None
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]

    cells: list[str] = []
    buf: list[str] = []
    in_code_ticks = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n and s[i + 1] == "|" and in_code_ticks == 0:
            buf.append("|")
            i += 2
            continue
        if ch == "`":
            j = i
            while j < n and s[j] == "`":
                j += 1
            tick_len = j - i
            if in_code_ticks == 0:
                in_code_ticks = tick_len
            elif tick_len == in_code_ticks:
                in_code_ticks = 0
            buf.append(s[i:j])
            i = j
            continue
        if ch == "|" and in_code_ticks == 0:
            cells.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    cells.append("".join(buf).strip())
    return cells


def _parse_table_alignments(sep_cells: list[str]) -> list[str] | None:
    if len(sep_cells) < 2:
        return None
    aligns: list[str] = []
    for cell in sep_cells:
        c = cell.strip()
        if not _TABLE_SEP_CELL_RE.fullmatch(c):
            return None
        if c.startswith(":") and c.endswith(":"):
            aligns.append("center")
        elif c.endswith(":"):
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def _plain_display_text(cell: str) -> str:
    """Strip common inline markdown markers to compute monospace display text/width."""
    s = cell.strip()
    s = _MD_LINK_RE.sub(lambda m: m.group(1), s)
    s = _FILE_LINK_RE.sub(lambda m: m.group(1), s)
    s = _INLINE_CODE_RE.sub(lambda m: m.group(2), s)
    for _ in range(2):
        s = _STRIKE_RE.sub(r"\1", s)
        s = _BOLD_ITALIC_RE.sub(r"\1", s)
        s = _BOLD_STAR_RE.sub(r"\1", s)
        s = _BOLD_UNDER_RE.sub(lambda m: m.group(0) if _DUNDER_RE.fullmatch(m.group(1)) else m.group(1), s)
        s = _ITALIC_STAR_RE.sub(r"\1", s)
        s = _ITALIC_UNDER_RE.sub(r"\1", s)
    return " ".join(s.split())


def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _normalize_table_row(row: list[str], ncols: int) -> list[str]:
    if len(row) == ncols:
        return row
    if len(row) < ncols:
        return row + ([""] * (ncols - len(row)))
    return row[: ncols - 1] + [" | ".join(row[ncols - 1 :])]


def _format_table_cards(
    headers: list[str],
    rows: list[list[str]],
    sentinel: str,
    inlines: dict[str, str],
) -> list[str]:
    ncols = len(headers)
    plain_headers = [_plain_display_text(h) for h in headers]

    use_compact = False
    if ncols >= 3 and rows:
        max_summary_width = 0
        for row in rows:
            parts = [
                f"{plain_headers[c] or f'항목{c + 1}'}: {_plain_display_text(row[c])}"
                for c in range(1, ncols)
                if row[c]
            ]
            if parts:
                summary_w = _display_width("▸ " + " · ".join(parts))
                max_summary_width = max(max_summary_width, summary_w)
        use_compact = max_summary_width <= TELEGRAM_TABLE_COMPACT_MAX_WIDTH

    cards: list[list[str]] = []
    for row in rows:
        card: list[str] = []
        title_raw = row[0] if row else ""
        title_html = _format_inline_md(title_raw, sentinel, inlines).replace("<b>", "").replace("</b>", "")
        if not title_html:
            title_html = "-"
        if ncols == 2:
            val_raw = row[1]
            val_html = _format_inline_md(val_raw, sentinel, inlines)
            if _display_width(_plain_display_text(val_raw)) <= 36:
                card.append(f"• <b>{title_html}</b>: {val_html}")
            else:
                card.append(f"• <b>{title_html}</b>")
                if val_html:
                    hdr = html.escape(plain_headers[1], quote=False)
                    card.append(f"▸ {hdr}: {val_html}")
        elif use_compact:
            card.append(f"• <b>{title_html}</b>")
            parts: list[str] = []
            for col_idx in range(1, ncols):
                val_raw = row[col_idx]
                if not val_raw:
                    continue
                hdr = html.escape(plain_headers[col_idx] or f"항목{col_idx + 1}", quote=False)
                val_html = _format_inline_md(val_raw, sentinel, inlines)
                parts.append(f"{hdr}: {val_html}")
            if parts:
                card.append("▸ " + " · ".join(parts))
        else:
            card.append(f"• <b>{title_html}</b>")
            for col_idx in range(1, ncols):
                val_raw = row[col_idx]
                if not val_raw:
                    continue
                hdr = html.escape(plain_headers[col_idx] or f"항목{col_idx + 1}", quote=False)
                val_html = _format_inline_md(val_raw, sentinel, inlines)
                card.append(f"▸ {hdr}: {val_html}")
        cards.append(card)

    add_blank = any(len(card) > 1 for card in cards)
    out: list[str] = []
    for idx, card in enumerate(cards):
        if idx > 0 and add_blank:
            out.append("")
        out.extend(card)
    return out


def markdown_to_telegram_html(text: str) -> str:
    """Convert common Markdown syntax to safe Telegram Bot API HTML."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    sentinel = _make_sentinel(normalized)
    blocks: dict[str, str] = {}
    inlines: dict[str, str] = {}

    def put_block(value: str) -> str:
        key = f"{sentinel}B{len(blocks)}E"
        blocks[key] = value
        return key

    # 1) Extract fenced code blocks first so inner markdown is never transformed.
    lines = normalized.split("\n")
    staged_lines: list[str] = []
    i = 0
    while i < len(lines):
        m = _FENCE_OPEN_RE.match(lines[i])
        if not m:
            staged_lines.append(lines[i])
            i += 1
            continue
        marker = m.group(1)
        lang = m.group(2)
        code_lines: list[str] = []
        i += 1
        while i < len(lines):
            stripped = lines[i].strip()
            if (
                stripped.startswith(marker)
                and stripped == marker[0] * len(stripped)
                and len(stripped) >= len(marker)
            ):
                i += 1
                break
            code_lines.append(lines[i])
            i += 1
        escaped_code = html.escape("\n".join(code_lines), quote=False)
        if lang and _FENCE_LANG_RE.match(lang):
            safe_lang = html.escape(lang, quote=True)
            block_html = f'<pre><code class="language-{safe_lang}">{escaped_code}</code></pre>'
        else:
            block_html = f"<pre><code>{escaped_code}</code></pre>"
        staged_lines.append(put_block(block_html))

    # 2) Convert block-level markdown structures line by line.
    out_lines: list[str] = []
    i = 0
    while i < len(staged_lines):
        line = staged_lines[i]
        if line in blocks:
            out_lines.append(line)
            i += 1
            continue

        qm = _QUOTE_RE.match(line)
        if qm:
            quote_lines: list[str] = []
            while i < len(staged_lines):
                if staged_lines[i] in blocks:
                    break
                cur_qm = _QUOTE_RE.match(staged_lines[i])
                if not cur_qm:
                    break
                quote_lines.append(_format_inline_md(cur_qm.group(1), sentinel, inlines))
                i += 1
            out_lines.append(put_block(f"<blockquote>{chr(10).join(quote_lines)}</blockquote>"))
            continue

        hm = _HEADING_RE.match(line)
        if hm:
            inner = _format_inline_md(hm.group(2), sentinel, inlines)
            # Avoid nested <b> inside heading text.
            inner = inner.replace("<b>", "").replace("</b>", "")
            out_lines.append(f"<b>{inner}</b>")
            i += 1
            continue

        if _HR_RE.match(line):
            out_lines.append("──────────")
            i += 1
            continue

        # GFM markdown table: header row + separator row (+ optional body rows).
        if i + 1 < len(staged_lines) and staged_lines[i + 1] not in blocks:
            hdr_cells = _split_md_table_row(line)
            sep_cells = _split_md_table_row(staged_lines[i + 1])
            aligns = _parse_table_alignments(sep_cells) if sep_cells is not None else None
            if hdr_cells is not None and aligns is not None and len(hdr_cells) == len(aligns):
                ncols = len(hdr_cells)
                body_rows: list[list[str]] = []
                j = i + 2
                while j < len(staged_lines):
                    nxt = staged_lines[j]
                    if not nxt.strip() or nxt in blocks:
                        break
                    if _HEADING_RE.match(nxt) or _HR_RE.match(nxt) or _QUOTE_RE.match(nxt):
                        break
                    row_cells = _split_md_table_row(nxt)
                    if row_cells is None:
                        break
                    body_rows.append(_normalize_table_row(row_cells, ncols))
                    j += 1

                out_lines.extend(_format_table_cards(hdr_cells, body_rows, sentinel, inlines))
                i = j
                continue

        bm = _BULLET_RE.match(line)
        if bm:
            out_lines.append(f"{bm.group(1)}• {_format_inline_md(bm.group(2), sentinel, inlines)}")
            i += 1
            continue

        nm = _NUMBERED_RE.match(line)
        if nm:
            out_lines.append(f"{nm.group(1)}{nm.group(2)} {_format_inline_md(nm.group(3), sentinel, inlines)}")
            i += 1
            continue

        out_lines.append(_format_inline_md(line, sentinel, inlines))
        i += 1

    rendered = "\n".join(out_lines)
    # Restore in reverse order so links containing inline code tokens resolve completely.
    for key in reversed(list(inlines.keys())):
        rendered = rendered.replace(key, inlines[key])
    for key in reversed(list(blocks.keys())):
        rendered = rendered.replace(key, blocks[key])
    return rendered


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def clean_cli_output(text: str) -> str:
    """Strip ANSI codes and carriage-return spinner frames from CLI output."""
    out_lines: list[str] = []
    for raw_line in text.split("\n"):
        line = raw_line.split("\r")[-1]
        line = ANSI_RE.sub("", line).strip()
        if not line:
            continue
        if "Fetching usage..." in line or "Fetching available models..." in line:
            continue
        out_lines.append(line)
    return "\n".join(out_lines)


def _short(text: str, limit: int = 56) -> str:
    clean = " ".join(str(text).split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1] + "…"


def sanitize_filename(raw_name: str, default_ext: str = "") -> str:
    """Create a safe single-component filename without path traversal characters."""
    base = os.path.basename((raw_name or "").replace("\\", "/")).strip()
    base = _SAFE_FILENAME_RE.sub("_", base).lstrip(".")
    stem, ext = os.path.splitext(base)
    if ext and len(ext) > 16:
        ext = ext[:16]
    if not ext and default_ext:
        ext = default_ext if default_ext.startswith(".") else f".{default_ext}"
    stem = stem.strip("._-")[:80]
    if not stem:
        stem = "file"
    return f"{stem}{ext}"


def extract_attachment_info(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Extract normalized Telegram attachment metadata from a message dict."""
    caption = msg.get("caption")
    cap_text = caption.strip() if isinstance(caption, str) else ""
    msg_id = msg.get("message_id")
    msg_id_str = str(msg_id) if isinstance(msg_id, int) else str(int(time.time()))

    photos = msg.get("photo")
    if isinstance(photos, list) and photos:
        valid_photos = [p for p in photos if isinstance(p, dict) and isinstance(p.get("file_id"), str)]
        if valid_photos:
            best = max(
                valid_photos,
                key=lambda p: (p.get("file_size") or 0, (p.get("width") or 0) * (p.get("height") or 0)),
            )
            return {
                "kind": "photo",
                "file_id": best["file_id"],
                "file_name": f"photo_{msg_id_str}.jpg",
                "mime_type": "image/jpeg",
                "file_size": best.get("file_size"),
                "default_ext": ".jpg",
                "msg_id": msg_id_str,
                "caption": cap_text,
            }

    for key, default_ext, default_mime in (
        ("document", "", "application/octet-stream"),
        ("audio", ".mp3", "audio/mpeg"),
        ("voice", ".ogg", "audio/ogg"),
        ("video", ".mp4", "video/mp4"),
        ("video_note", ".mp4", "video/mp4"),
    ):
        obj = msg.get(key)
        if isinstance(obj, dict) and isinstance(obj.get("file_id"), str):
            raw_name = obj.get("file_name") if isinstance(obj.get("file_name"), str) else ""
            if not raw_name:
                raw_name = f"{key}_{msg_id_str}{default_ext}"
            mime = obj.get("mime_type") if isinstance(obj.get("mime_type"), str) else default_mime
            return {
                "kind": key,
                "file_id": obj["file_id"],
                "file_name": raw_name,
                "mime_type": mime,
                "file_size": obj.get("file_size"),
                "default_ext": default_ext,
                "msg_id": msg_id_str,
                "caption": cap_text,
            }

    return None


def build_attachment_prompt(saved_items: list[dict[str, Any]], caption: str) -> str:
    """Build a prompt instructing agy to read the downloaded Telegram attachments first."""
    lines = ["[텔레그램 첨부 파일]"]
    for item in saved_items:
        size_val = item.get("saved_size")
        size_str = f"{size_val:,} B" if isinstance(size_val, int) else "크기 미상"
        mime = item.get("mime_type") or "unknown"
        lines.append(f"- {item['path']} ({item['kind']}, {mime}, {size_str})")
    lines.append("")
    lines.append("위 첨부 파일을 read_file 도구로 직접 확인한 뒤 아래 요청에 답해 주십시오.")
    lines.append("")
    lines.append(caption.strip() if caption.strip() else DEFAULT_ATTACHMENT_PROMPT)
    return "\n".join(lines)


def format_tool_label(tool_name: str, params: Any, token: str = "") -> str:
    """Create a concise, secret-safe 1-line label for a tool call."""
    detail = ""
    if isinstance(params, dict):
        if params.get("toolSummary"):
            detail = str(params["toolSummary"])
        elif params.get("CommandLine"):
            detail = str(params["CommandLine"])
        elif params.get("query"):
            detail = str(params["query"])
        elif params.get("Path") or params.get("AbsolutePath"):
            p = str(params.get("Path") or params.get("AbsolutePath"))
            detail = os.path.basename(p.rstrip("/")) or p
        elif params.get("Url") or params.get("url"):
            detail = str(params.get("Url") or params.get("url"))
        elif params.get("ToolName"):
            detail = str(params.get("ToolName"))
    if detail:
        detail = _short(redact(detail, token), 52)
        return f"{tool_name} — {detail}"
    return tool_name


def format_result_dict(parsed: dict[str, Any]) -> tuple[str, str | None]:
    conv_id: str | None = None
    for key in ("conversation_id", "conversationId", "session_id", "sessionId"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            conv_id = val.strip()
            break

    reply = ""
    for key in ("result", "response", "text", "output", "message", "content"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            reply = val.strip()
            break
        if isinstance(val, dict):
            for inner in ("text", "content", "message"):
                iv = val.get(inner)
                if isinstance(iv, str) and iv.strip():
                    reply = iv.strip()
                    break
            if reply:
                break

    denied = parsed.get("denied_actions")
    denied_names: list[str] = []
    if isinstance(denied, list):
        for item in denied:
            if isinstance(item, dict):
                dn = item.get("display_name") or item.get("action") or "unknown"
                denied_names.append(str(dn))
            elif isinstance(item, str):
                denied_names.append(item)

    if not reply:
        err = parsed.get("error")
        if err:
            reply = f"오류: {err}"
        elif denied_names:
            joined = ", ".join(dict.fromkeys(denied_names))
            reply = (
                f"도구 권한 제한으로 작업을 실행하지 못했습니다.\n"
                f"차단된 항목: {joined}\n"
                f"(/status 로 현재 모드 확인, /mode auto 또는 설정 검토)"
            )
        else:
            reply = json.dumps(parsed, ensure_ascii=False, indent=2)
    elif denied_names:
        joined = ", ".join(dict.fromkeys(denied_names))
        reply = f"{reply}\n\n[참고: 권한 제한으로 차단된 항목 — {joined}]"
    return reply, conv_id


def extract_agy_response(stdout: str) -> tuple[str, str | None]:
    """Extract (reply_text, conversation_id) from `agy --output-format json` stdout."""
    raw = stdout.strip()
    if not raw:
        return "", None
    parsed: Any = None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
    if not isinstance(parsed, dict):
        return raw, None
    return format_result_dict(parsed)


def render_progress_text(
    header: str,
    steps: list[dict[str, Any]],
    elapsed: float,
    writing: bool = False,
    preview: str = "",
    max_steps: int = 8,
) -> str:
    lines = [f"{header} ({elapsed:.1f}초)"]
    hidden = max(0, len(steps) - max_steps)
    if hidden:
        lines.append(f"... 이전 단계 {hidden}개 완료")
    for s in steps[-max_steps:]:
        icon = "✓" if s.get("done") else "…"
        dur = f" ({s['dur']:.1f}s)" if s.get("done") and s.get("dur") is not None else ""
        lines.append(f"{icon} {s['label']}{dur}")
    if writing:
        lines.append("✍️ 답변 작성 중...")
        if preview.strip():
            tail = preview.strip()[-600:]
            lines.append("")
            lines.append(tail)
    text = "\n".join(lines)
    if len(text) > TELEGRAM_MAX_LEN:
        text = text[: TELEGRAM_MAX_LEN - 1] + "…"
    return text


def load_config(env_path: Path) -> dict[str, Any]:
    file_env = parse_env_file(env_path)

    def get(key: str, default: str = "") -> str:
        if key in os.environ and os.environ[key] != "":
            return os.environ[key]
        return file_env.get(key, default)

    token = get("TG_BOT_TOKEN").strip()
    if not token or token == "YOUR_BOT_TOKEN_HERE":
        raise ValueError("TG_BOT_TOKEN is missing or placeholder")
    if not re.fullmatch(r"[0-9]{6,}:[A-Za-z0-9_-]{20,}", token):
        raise ValueError("TG_BOT_TOKEN format looks invalid")

    allowed_ids = parse_allowed_ids(get("ALLOWED_USER_IDS"))

    node_bin = get("NODE_BIN", DEFAULT_NODE_BIN)
    agy_bin = get("AGY_BIN", DEFAULT_AGY_BIN)
    if not os.path.isfile(node_bin):
        raise ValueError(f"NODE_BIN not found: {node_bin}")
    if not os.path.isfile(agy_bin):
        raise ValueError(f"AGY_BIN not found: {agy_bin}")

    workdir = get("AGY_WORKDIR", str(Path.home()))
    if not os.path.isdir(workdir):
        raise ValueError(f"AGY_WORKDIR not found: {workdir}")

    effort = get("AGY_EFFORT", "").strip().lower()
    if effort and effort not in VALID_EFFORTS:
        raise ValueError(f"Invalid AGY_EFFORT: {effort!r}")

    mode = get("AGY_MODE", "plan").strip().lower()
    if mode and mode not in VALID_MODES:
        raise ValueError(f"Invalid AGY_MODE: {mode!r}")

    timeout_sec = int(get("AGY_TIMEOUT_SEC", "300"))
    if timeout_sec < 10 or timeout_sec > 3600:
        raise ValueError("AGY_TIMEOUT_SEC must be between 10 and 3600")

    state_path = Path(get("STATE_PATH", str(DEFAULT_STATE_PATH)))

    return {
        "token": token,
        "allowed_ids": allowed_ids,
        "node_bin": node_bin,
        "agy_bin": agy_bin,
        "workdir": workdir,
        "model": get("AGY_MODEL", "").strip(),
        "effort": effort,
        "mode": mode,
        "timeout_sec": timeout_sec,
        "skip_permissions": parse_bool(get("AGY_SKIP_PERMISSIONS", "false"), default=False),
        "state_path": state_path,
    }


class TelegramClient:
    def __init__(self, token: str) -> None:
        self._token = token
        self._base = f"https://api.telegram.org/bot{token}"

    def call(self, method: str, payload: dict[str, Any] | None = None, http_timeout: int = 45) -> dict[str, Any]:
        url = f"{self._base}/{method}"
        body = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=http_timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(redact(f"Telegram HTTP {e.code} on {method}: {detail}", self._token)) from None
        except Exception as e:
            raise RuntimeError(redact(f"Telegram error on {method}: {e}", self._token)) from None

    def send_text(self, chat_id: int, text: str) -> int | None:
        last_id: int | None = None
        for chunk in chunk_text(text):
            resp = self.call(
                "sendMessage",
                {"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True},
            )
            mid = (resp.get("result") or {}).get("message_id")
            if isinstance(mid, int):
                last_id = mid
        return last_id

    def _send_markdown_chunk(self, chat_id: int, raw_chunk: str, depth: int = 0) -> int | None:
        rendered = markdown_to_telegram_html(raw_chunk)
        if len(rendered) > TELEGRAM_HTML_MAX_LEN:
            if depth < 3 and len(raw_chunk) > 200:
                last_id: int | None = None
                for sub in chunk_markdown(raw_chunk, max_len=max(200, len(raw_chunk) // 2)):
                    mid = self._send_markdown_chunk(chat_id, sub, depth + 1)
                    if mid is not None:
                        last_id = mid
                return last_id
            return self.send_text(chat_id, raw_chunk)

        try:
            resp = self.call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": rendered,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            mid = (resp.get("result") or {}).get("message_id")
            return mid if isinstance(mid, int) else None
        except RuntimeError as e:
            err_msg = str(e)
            if "HTTP 400" in err_msg or "parse entities" in err_msg.lower():
                print(redact(f"[warn] HTML sendMessage failed, falling back to plain text: {err_msg}", self._token), file=sys.stderr, flush=True)
                return self.send_text(chat_id, raw_chunk)
            raise

    def send_markdown(self, chat_id: int, text: str) -> int | None:
        if not text:
            return self.send_text(chat_id, "(빈 응답)")
        last_id: int | None = None
        for chunk in chunk_markdown(text, max_len=TELEGRAM_MD_CHUNK_LEN):
            mid = self._send_markdown_chunk(chat_id, chunk)
            if mid is not None:
                last_id = mid
        return last_id

    def edit_text(self, chat_id: int, message_id: int, text: str) -> None:
        safe = text if len(text) <= TELEGRAM_MAX_LEN else text[: TELEGRAM_MAX_LEN - 1] + "…"
        try:
            self.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": safe,
                    "disable_web_page_preview": True,
                },
                http_timeout=15,
            )
        except Exception as e:
            if "message is not modified" in str(e).lower():
                return
            print(redact(f"[warn] editMessageText failed: {e}", self._token), file=sys.stderr, flush=True)

    def send_typing(self, chat_id: int) -> None:
        try:
            self.call("sendChatAction", {"chat_id": chat_id, "action": "typing"}, http_timeout=10)
        except Exception:
            pass

    def download_file(
        self,
        file_id: str,
        dest_dir: Path,
        prefix: str,
        preferred_name: str,
        default_ext: str = "",
        expected_size: int | None = None,
    ) -> tuple[Path, int]:
        """Download a Telegram file (<=20MB) safely into dest_dir with mode 0600."""
        if isinstance(expected_size, int) and expected_size > MAX_TG_FILE_BYTES:
            raise ValueError(f"파일 크기가 Telegram Bot API 제한(20MB)을 초과했습니다 ({expected_size:,} B).")

        info = self.call("getFile", {"file_id": file_id}, http_timeout=30)
        result = info.get("result") or {}
        remote_path = result.get("file_path")
        api_size = result.get("file_size")
        if isinstance(api_size, int) and api_size > MAX_TG_FILE_BYTES:
            raise ValueError(f"파일 크기가 Telegram Bot API 제한(20MB)을 초과했습니다 ({api_size:,} B).")
        if not isinstance(remote_path, str) or not remote_path.strip():
            raise RuntimeError("Telegram getFile 응답에 file_path가 없습니다.")
        remote_path = remote_path.strip()
        if (
            remote_path.startswith("/")
            or ".." in remote_path.split("/")
            or "://" in remote_path
            or "\\" in remote_path
        ):
            raise RuntimeError("비정상적인 Telegram file_path가 반환되었습니다.")

        remote_ext = os.path.splitext(remote_path)[1]
        safe_name = sanitize_filename(preferred_name, default_ext=default_ext or remote_ext)
        safe_prefix = sanitize_filename(prefix).split(".", 1)[0] or "file"
        dest_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(dest_dir.parent, 0o700)
            os.chmod(dest_dir, 0o700)
        except OSError:
            pass

        target = (dest_dir / f"{safe_prefix}_{safe_name}").resolve()
        # Fail-closed containment check.
        target.relative_to(dest_dir.resolve())
        if target.exists():
            stem, ext = os.path.splitext(target.name)
            n = 1
            while True:
                cand = (dest_dir / f"{stem}_{n}{ext}").resolve()
                cand.relative_to(dest_dir.resolve())
                if not cand.exists():
                    target = cand
                    break
                n += 1

        tmp = target.with_name(target.name + ".part")
        encoded_path = urllib.parse.quote(remote_path, safe="/")
        url = f"https://api.telegram.org/file/bot{self._token}/{encoded_path}"
        total = 0
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_TG_FILE_BYTES:
                        raise ValueError("다운로드 크기가 20MB 제한을 초과했습니다.")
                    out.write(chunk)
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
            return target, total
        except ValueError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise
        except Exception as e:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise RuntimeError(redact(f"파일 다운로드 실패: {e}", self._token)) from None


class Bridge:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.tg = TelegramClient(cfg["token"])
        self.state_path: Path = cfg["state_path"]
        self.lock = threading.Lock()
        self.state = self._load_state()
        self.active_proc: subprocess.Popen[str] | None = None
        self.active_preparing = False
        self.active_cancelled = False
        self.running = True
        self.worker: threading.Thread | None = None
        self.inbox_dir = self.state_path.parent / "inbox"
        self._media_groups: dict[str, dict[str, Any]] = {}

    def _load_state(self) -> dict[str, Any]:
        defaults = {
            "offset": 0,
            "conversation_id": None,
            "model": self.cfg["model"],
            "effort": self.cfg["effort"],
            "mode": self.cfg["mode"],
        }
        if not self.state_path.is_file():
            return defaults
        try:
            loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                defaults.update(loaded)
        except Exception as e:
            print(f"[warn] failed to load state: {e}", file=sys.stderr, flush=True)
        return defaults

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.state_path)

    def _stop_active(self) -> bool:
        with self.lock:
            proc = self.active_proc
            if proc is None or proc.poll() is not None:
                return False
            self.active_cancelled = True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        return True

    def _is_busy(self) -> bool:
        with self.lock:
            return self.active_preparing or (self.active_proc is not None and self.active_proc.poll() is None)

    def _try_acquire_turn(self) -> bool:
        with self.lock:
            if self.active_preparing or (self.active_proc is not None and self.active_proc.poll() is None):
                return False
            self.active_preparing = True
            self.active_cancelled = False
            return True

    def _release_turn(self) -> None:
        with self.lock:
            self.active_preparing = False
            self.active_proc = None
            self.active_cancelled = False

    def _build_cmd(self, prompt: str) -> list[str]:
        with self.lock:
            conv_id = self.state.get("conversation_id")
            model = self.state.get("model") or ""
            effort = self.state.get("effort") or ""
            mode = self.state.get("mode") or ""
        cmd = [
            self.cfg["node_bin"],
            self.cfg["agy_bin"],
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--print-timeout",
            f"{self.cfg['timeout_sec']}s",
        ]
        if conv_id:
            cmd.extend(["--conversation", str(conv_id)])
        if model:
            cmd.extend(["--model", str(model)])
        if effort:
            cmd.extend(["--effort", str(effort)])
        if mode:
            cmd.extend(["--mode", str(mode)])
        if self.cfg["skip_permissions"]:
            cmd.append("--dangerously-skip-permissions")
        return cmd

    def _run_turn(self, chat_id: int, prompt: str, pre_acquired: bool = False) -> None:
        if not pre_acquired and not self._try_acquire_turn():
            self.tg.send_text(chat_id, "이전 요청을 처리 중입니다. 완료 후 다시 보내거나 /stop 으로 중단해 주십시오.")
            return
        stop_typing = threading.Event()

        def typing_loop() -> None:
            while not stop_typing.is_set():
                self.tg.send_typing(chat_id)
                stop_typing.wait(4.0)

        t_thread = threading.Thread(target=typing_loop, daemon=True)
        t_thread.start()
        started = time.monotonic()
        status_msg_id: int | None = None
        try:
            status_msg_id = self.tg.send_text(chat_id, "⏳ 처리 중...")
        except Exception:
            status_msg_id = None

        steps: list[dict[str, Any]] = []
        step_by_idx: dict[int, dict[str, Any]] = {}
        writing = False
        delta_buf = ""
        result_dict: dict[str, Any] | None = None
        new_conv_id: str | None = None
        stderr_chunks: list[str] = []
        raw_non_json: list[str] = []
        last_edit = 0.0
        last_rendered = ""

        def maybe_edit(header: str = "⏳ 작업 중", force: bool = False) -> None:
            nonlocal last_edit, last_rendered
            if status_msg_id is None:
                return
            now = time.monotonic()
            if not force and (now - last_edit) < 1.2:
                return
            text = render_progress_text(
                header=header,
                steps=steps,
                elapsed=now - started,
                writing=writing and not force,
                preview=delta_buf if (writing and not force) else "",
            )
            if text == last_rendered:
                return
            self.tg.edit_text(chat_id, status_msg_id, text)
            last_rendered = text
            last_edit = now

        timed_out = False
        try:
            cmd = self._build_cmd(prompt)
            proc = subprocess.Popen(
                cmd,
                cwd=self.cfg["workdir"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            with self.lock:
                self.active_proc = proc
                self.active_cancelled = False

            def read_stderr() -> None:
                if proc.stderr is None:
                    return
                for line in proc.stderr:
                    stderr_chunks.append(line)
                    if len(stderr_chunks) > 200:
                        del stderr_chunks[:100]

            err_thread = threading.Thread(target=read_stderr, daemon=True)
            err_thread.start()

            def watchdog() -> None:
                nonlocal timed_out
                if proc.poll() is not None:
                    return
                timed_out = True
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

            timer = threading.Timer(self.cfg["timeout_sec"] + 15, watchdog)
            timer.daemon = True
            timer.start()
            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        raw_non_json.append(line)
                        continue
                    if not isinstance(ev, dict):
                        continue

                    kind = ev.get("event")
                    if kind == "init":
                        cid = ev.get("conversation_id")
                        if isinstance(cid, str) and cid.strip():
                            new_conv_id = cid.strip()
                        maybe_edit("⏳ 작업 중", force=False)
                    elif kind == "step_update":
                        su = ev.get("step_update") or {}
                        cid = su.get("conversation_id")
                        if isinstance(cid, str) and cid.strip():
                            new_conv_id = cid.strip()
                        stype = su.get("step_type")
                        state = su.get("state")
                        sidx = su.get("step_index")
                        if stype == "tool" and isinstance(sidx, int):
                            tname = str(su.get("tool_name") or (su.get("tool_info") or {}).get("name") or "tool")
                            params = (su.get("tool_info") or {}).get("parameters")
                            entry = step_by_idx.get(sidx)
                            if entry is None:
                                entry = {
                                    "label": format_tool_label(tname, params, self.cfg["token"]),
                                    "done": state == "DONE",
                                    "dur": su.get("duration_seconds"),
                                }
                                step_by_idx[sidx] = entry
                                steps.append(entry)
                                maybe_edit("⏳ 작업 중", force=True)
                            else:
                                if state == "DONE":
                                    entry["done"] = True
                                    entry["dur"] = su.get("duration_seconds")
                                maybe_edit("⏳ 작업 중", force=False)
                        elif stype == "agent_response":
                            td = su.get("text_delta")
                            if isinstance(td, str) and td:
                                writing = True
                                delta_buf += td
                                maybe_edit("⏳ 작업 중", force=False)
                    elif kind == "result":
                        res = ev.get("result")
                        if isinstance(res, dict):
                            result_dict = res
                            cid = res.get("conversation_id")
                            if isinstance(cid, str) and cid.strip():
                                new_conv_id = cid.strip()
                proc.wait(timeout=5)
            finally:
                timer.cancel()
                err_thread.join(timeout=2)

            with self.lock:
                cancelled = self.active_cancelled

            elapsed = time.monotonic() - started
            if timed_out:
                maybe_edit("⏱ 시간 초과", force=True)
                self.tg.send_text(chat_id, f"시간 초과({self.cfg['timeout_sec']}초)로 중단했습니다.")
                return
            if cancelled:
                maybe_edit("🛑 중단됨", force=True)
                self.tg.send_text(chat_id, "실행 중이던 요청을 중단했습니다.")
                return

            if result_dict is not None:
                reply, res_cid = format_result_dict(result_dict)
                if res_cid:
                    new_conv_id = res_cid
            elif delta_buf.strip():
                reply = delta_buf.strip()
            elif raw_non_json:
                reply, res_cid = extract_agy_response("\n".join(raw_non_json))
                if res_cid:
                    new_conv_id = res_cid
            else:
                reply = ""

            if new_conv_id:
                with self.lock:
                    self.state["conversation_id"] = new_conv_id
                    self._save_state()

            if proc.returncode != 0 and not reply:
                maybe_edit(f"⚠️ 오류 (종료 코드 {proc.returncode})", force=True)
                err_tail = redact("".join(stderr_chunks).strip()[-800:], self.cfg["token"])
                self.tg.send_text(chat_id, f"agy 종료 코드 {proc.returncode} ({elapsed:.1f}초)\n{err_tail}")
                return

            done_header = f"✅ 완료 (도구 {len(steps)}회)" if steps else "✅ 완료"
            maybe_edit(done_header, force=True)
            if not reply:
                reply = f"(빈 응답, 종료 코드 {proc.returncode}, {elapsed:.1f}초)"
            self.tg.send_markdown(chat_id, reply)
        except Exception as e:
            maybe_edit("⚠️ 실행 오류", force=True)
            self.tg.send_text(chat_id, redact(f"실행 오류: {e}", self.cfg["token"]))
        finally:
            stop_typing.set()
            self._release_turn()

    def _download_and_run_turn(self, chat_id: int, items: list[dict[str, Any]], caption: str) -> None:
        day_dir = self.inbox_dir / datetime.datetime.now().strftime("%Y-%m-%d")
        saved: list[dict[str, Any]] = []
        errors: list[str] = []
        self.tg.send_typing(chat_id)
        for item in items:
            try:
                path, saved_size = self.tg.download_file(
                    file_id=item["file_id"],
                    dest_dir=day_dir,
                    prefix=item["msg_id"],
                    preferred_name=item["file_name"],
                    default_ext=item.get("default_ext", ""),
                    expected_size=item.get("file_size"),
                )
                saved.append(
                    {
                        "path": str(path),
                        "kind": item["kind"],
                        "mime_type": item.get("mime_type") or "unknown",
                        "saved_size": saved_size,
                    }
                )
            except Exception as e:
                errors.append(f"{item['file_name']}: {redact(str(e), self.cfg['token'])}")

        if not saved:
            self._release_turn()
            err_text = "\n".join(errors) if errors else "첨부 파일을 저장하지 못했습니다."
            self.tg.send_text(chat_id, f"첨부 파일 처리 실패:\n{err_text}")
            return

        if errors:
            self.tg.send_text(chat_id, "일부 첨부 파일을 받지 못해 나머지 파일만 전달합니다:\n" + "\n".join(errors))

        prompt = build_attachment_prompt(saved, caption)
        self._run_turn(chat_id, prompt, pre_acquired=True)

    def _enqueue_media_group(self, chat_id: int, group_id: str, item: dict[str, Any]) -> None:
        key = f"{chat_id}:{group_id}"
        with self.lock:
            grp = self._media_groups.get(key)
            if grp is None:
                if self.active_preparing or (self.active_proc is not None and self.active_proc.poll() is None):
                    busy = True
                else:
                    busy = False
                    grp = {"chat_id": chat_id, "items": [], "timer": None}
                    self._media_groups[key] = grp
            else:
                busy = False

            if not busy and grp is not None:
                grp["items"].append(item)
                old_timer = grp.get("timer")
                if old_timer is not None:
                    old_timer.cancel()
                timer = threading.Timer(MEDIA_GROUP_DEBOUNCE_SEC, self._flush_media_group, args=(key,))
                timer.daemon = True
                grp["timer"] = timer
                timer.start()

        if busy:
            self.tg.send_text(chat_id, "이전 요청을 처리 중입니다. 완료 후 다시 보내거나 /stop 으로 중단해 주십시오.")

    def _flush_media_group(self, key: str) -> None:
        with self.lock:
            grp = self._media_groups.pop(key, None)
        if not grp:
            return
        chat_id = grp["chat_id"]
        items = grp["items"]
        if not self._try_acquire_turn():
            self.tg.send_text(chat_id, "이전 요청을 처리 중입니다. 완료 후 다시 보내거나 /stop 으로 중단해 주십시오.")
            return
        captions = [it["caption"] for it in items if it.get("caption")]
        combined_caption = "\n".join(dict.fromkeys(captions))
        self.worker = threading.Thread(
            target=self._download_and_run_turn,
            args=(chat_id, items, combined_caption),
            daemon=True,
        )
        self.worker.start()

    def _run_subcommand(self, chat_id: int, subcmd: str, timeout: int = 30) -> None:
        self.tg.send_typing(chat_id)
        try:
            proc = subprocess.run(
                [self.cfg["node_bin"], self.cfg["agy_bin"], subcmd],
                cwd=self.cfg["workdir"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=timeout,
            )
            cleaned = clean_cli_output(proc.stdout or "")
            if proc.returncode != 0 and not cleaned:
                self.tg.send_text(chat_id, f"agy {subcmd} 실패 (종료 코드 {proc.returncode})")
                return
            self.tg.send_text(chat_id, redact(cleaned or "(출력 없음)", self.cfg["token"]))
        except subprocess.TimeoutExpired:
            self.tg.send_text(chat_id, f"agy {subcmd} 시간 초과 ({timeout}초)")
        except Exception as e:
            self.tg.send_text(chat_id, redact(f"실행 오류: {e}", self.cfg["token"]))

    def _register_commands(self) -> None:
        commands = [
            {"command": "usage", "description": "계정 할당량 조회"},
            {"command": "models", "description": "사용 가능한 모델 목록"},
            {"command": "model", "description": "모델 변경 (/model <이름|reset>)"},
            {"command": "status", "description": "현재 세션·설정 상태"},
            {"command": "new", "description": "새 대화 시작"},
            {"command": "effort", "description": "추론 강도 변경"},
            {"command": "mode", "description": "실행 모드 변경"},
            {"command": "stop", "description": "실행 중인 요청 중단"},
            {"command": "help", "description": "도움말"},
        ]
        try:
            self.tg.call("setMyCommands", {"commands": commands}, http_timeout=15)
        except Exception as e:
            print(redact(f"[warn] setMyCommands failed: {e}", self.cfg["token"]), file=sys.stderr, flush=True)

    def _handle_command(self, chat_id: int, text: str) -> None:
        parts = text.split(None, 1)
        cmd = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("/start", "/help"):
            self.tg.send_text(
                chat_id,
                "Termux agy 브릿지 명령어:\n"
                "/usage — 계정 할당량 조회\n"
                "/models — 사용 가능한 모델 목록\n"
                "/model <이름|reset> — 모델 변경\n"
                "/new — 새 대화 시작\n"
                "/status — 현재 상태 확인\n"
                "/effort <none|low|medium|high|xhigh|max|reset> — 추론 강도 변경\n"
                "/mode <plan|accept-edits|auto|reset> — 실행 모드 변경\n"
                "/stop — 실행 중인 요청 중단\n"
                "/help — 도움말\n\n"
                "일반 텍스트나 사진·파일·음성·동영상(20MB 이하)을 보내면 agy에 전달합니다.",
            )
            return

        if cmd == "/usage":
            threading.Thread(target=self._run_subcommand, args=(chat_id, "usage"), daemon=True).start()
            return

        if cmd == "/models":
            threading.Thread(target=self._run_subcommand, args=(chat_id, "models"), daemon=True).start()
            return

        if cmd == "/new":
            with self.lock:
                self.state["conversation_id"] = None
                self._save_state()
            self.tg.send_text(chat_id, "새 대화를 시작할 준비가 되었습니다.")
            return

        if cmd == "/status":
            with self.lock:
                busy = self.active_proc is not None and self.active_proc.poll() is None
                conv = self.state.get("conversation_id") or "(없음)"
                model = self.state.get("model") or "(기본값)"
                effort = self.state.get("effort") or "(기본값)"
                mode = self.state.get("mode") or "(기본값)"
            self.tg.send_text(
                chat_id,
                f"상태: {'실행 중' if busy else '대기 중'}\n"
                f"세션 ID: {conv}\n"
                f"모델: {model}\n"
                f"추론 강도: {effort}\n"
                f"실행 모드: {mode}\n"
                f"skip-permissions: {'ON' if self.cfg['skip_permissions'] else 'OFF'}\n"
                f"작업 경로: {self.cfg['workdir']}",
            )
            return

        if cmd in ("/stop", "/cancel"):
            if self._stop_active():
                self.tg.send_text(chat_id, "중단 신호를 보냈습니다.")
            else:
                self.tg.send_text(chat_id, "현재 실행 중인 요청이 없습니다.")
            return

        if cmd == "/model":
            if not arg:
                self.tg.send_text(chat_id, f"현재 모델: {self.state.get('model') or '(기본값)'}\n예: /model reset")
                return
            with self.lock:
                self.state["model"] = "" if arg.lower() == "reset" else arg
                self._save_state()
            self.tg.send_text(chat_id, f"모델 설정: {self.state['model'] or '(기본값)'}")
            return

        if cmd == "/effort":
            val = arg.lower()
            if val == "reset":
                val = ""
            elif val not in VALID_EFFORTS:
                self.tg.send_text(chat_id, f"허용 값: {', '.join(sorted(VALID_EFFORTS))}, reset")
                return
            with self.lock:
                self.state["effort"] = val
                self._save_state()
            self.tg.send_text(chat_id, f"추론 강도 설정: {val or '(기본값)'}")
            return

        if cmd == "/mode":
            val = arg.lower()
            if val == "reset":
                val = ""
            elif val not in VALID_MODES:
                self.tg.send_text(chat_id, f"허용 값: {', '.join(sorted(VALID_MODES))}, reset")
                return
            with self.lock:
                self.state["mode"] = val
                self._save_state()
            self.tg.send_text(chat_id, f"실행 모드 설정: {val or '(기본값)'}")
            return

        self.tg.send_text(chat_id, f"알 수 없는 명령어입니다: {cmd} (/help 참고)")

    def _handle_update(self, upd: dict[str, Any]) -> None:
        msg = upd.get("message") or upd.get("edited_message")
        if not isinstance(msg, dict):
            return
        sender = msg.get("from") or {}
        uid = sender.get("id")
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        if not isinstance(uid, int) or not isinstance(chat_id, int):
            return
        if uid not in self.cfg["allowed_ids"]:
            print(f"[deny] unauthorized user_id={uid}", file=sys.stderr, flush=True)
            return

        text = msg.get("text")
        if isinstance(text, str) and text.strip():
            text = text.strip()
            if text.startswith("/"):
                self._handle_command(chat_id, text)
                return
            if not self._try_acquire_turn():
                self.tg.send_text(chat_id, "이전 요청을 처리 중입니다. 완료 후 다시 보내거나 /stop 으로 중단해 주십시오.")
                return
            self.worker = threading.Thread(target=self._run_turn, args=(chat_id, text, True), daemon=True)
            self.worker.start()
            return

        att = extract_attachment_info(msg)
        if att is not None:
            mgid = msg.get("media_group_id")
            if isinstance(mgid, str) and mgid.strip():
                self._enqueue_media_group(chat_id, mgid.strip(), att)
                return
            if not self._try_acquire_turn():
                self.tg.send_text(chat_id, "이전 요청을 처리 중입니다. 완료 후 다시 보내거나 /stop 으로 중단해 주십시오.")
                return
            self.worker = threading.Thread(
                target=self._download_and_run_turn,
                args=(chat_id, [att], att.get("caption", "")),
                daemon=True,
            )
            self.worker.start()
            return

        self.tg.send_text(chat_id, "현재 지원 형식: 텍스트, 사진, 문서(파일), 음성, 오디오, 동영상 (20MB 이하)")

    def run(self) -> None:
        def on_signal(signum: int, _frame: Any) -> None:
            print(f"[info] signal {signum} received, shutting down", flush=True)
            self.running = False
            with self.lock:
                for grp in self._media_groups.values():
                    t = grp.get("timer")
                    if t is not None:
                        t.cancel()
                self._media_groups.clear()
            self._stop_active()

        signal.signal(signal.SIGINT, on_signal)
        signal.signal(signal.SIGTERM, on_signal)

        me = self.tg.call("getMe", http_timeout=15)
        username = (me.get("result") or {}).get("username", "unknown")
        self._register_commands()
        print(f"[info] started bot=@{username} allowed_count={len(self.cfg['allowed_ids'])} mode={self.state.get('mode')}", flush=True)

        while self.running:
            try:
                resp = self.tg.call(
                    "getUpdates",
                    {
                        "offset": int(self.state.get("offset", 0)),
                        "timeout": 30,
                        "allowed_updates": ["message"],
                    },
                    http_timeout=45,
                )
                for upd in resp.get("result") or []:
                    upd_id = upd.get("update_id")
                    if isinstance(upd_id, int):
                        with self.lock:
                            self.state["offset"] = max(int(self.state.get("offset", 0)), upd_id + 1)
                            self._save_state()
                    self._handle_update(upd)
            except Exception as e:
                if not self.running:
                    break
                print(redact(f"[warn] poll error: {e}", self.cfg["token"]), file=sys.stderr, flush=True)
                time.sleep(3)


def main(argv: list[str]) -> int:
    env_path = DEFAULT_ENV_PATH
    check_only = False
    i = 1
    while i < len(argv):
        if argv[i] == "--env" and i + 1 < len(argv):
            env_path = Path(argv[i + 1])
            i += 2
        elif argv[i] == "--check":
            check_only = True
            i += 1
        elif argv[i] in ("-h", "--help"):
            print(__doc__)
            return 0
        else:
            print(f"Unknown argument: {argv[i]}", file=sys.stderr)
            return 2

    try:
        cfg = load_config(env_path)
    except Exception as e:
        print(f"[error] config invalid ({env_path}): {e}", file=sys.stderr)
        return 1

    if check_only:
        print(
            f"CONFIG OK | env={env_path} | allowed_count={len(cfg['allowed_ids'])} "
            f"| mode={cfg['mode']} | skip_permissions={cfg['skip_permissions']} | workdir={cfg['workdir']}"
        )
        return 0

    Bridge(cfg).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

# gemini-edited: 2026-12-30 | Gemini Helium (High) | Termux용 경량 Telegram-agy 브릿지 MVP 작성
# gemini-edited: 2026-12-30 | Gemini Helium (High) | denied_actions 한국어 안내 및 빈 응답 처리 개선
# gemini-edited: 2026-12-30 | Gemini Helium (High) | stream-json 기반 실시간 도구 진행·작성 중 표시 추가
# gemini-edited: 2026-12-30 | Gemini Helium (High) | /usage·/models 명령어 및 setMyCommands 메뉴 등록 추가
# gemini-edited: 2026-12-30 | Gemini Helium (High) | 최종 답변 마크다운->Telegram HTML 변환·안전 분할·일반 텍스트 폴백 추가
# gemini-edited: 2026-12-30 | Gemini Helium (High) | 사진·문서·음성·오디오·동영상(20MB 이하) 첨부 및 앨범 묶기 지원 추가
# gemini-edited: 2026-12-30 | Gemini Helium (High) | file:// 마크다운 링크를 라벨(파일명)만 남기도록 텔레그램 HTML 변환 개선
# gemini-edited: 2026-12-30 | Gemini Helium (High) | 마크다운 표 하이브리드(<pre> 고정폭/카드형 목록) 텔레그램 HTML 렌더링 추가
# gemini-edited: 2026-12-30 | Gemini Helium (High) | 마크다운 표를 전체 카드형(하위 줄 ▸ 표시·짧은 행 한 줄 압축)으로 통일
# gemini-edited: 2026-12-30 | Gemini Helium (High) | 카드형 표에서 여러 줄 항목 사이에 빈 줄 1개 추가
# gemini-edited: 2026-12-30 | Gemini Helium (High) | send_text·edit_text에 disable_web_page_preview 추가(.json URL 미리보기 카드 방지)

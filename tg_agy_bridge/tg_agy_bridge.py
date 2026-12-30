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
  AGY_TIMEOUT_SEC=1200        # optional timeout per turn (seconds)
  AGY_SKIP_PERMISSIONS=false  # keep false unless explicitly wanted
"""

from __future__ import annotations

import datetime
import fcntl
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
from typing import Any, Callable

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
DEFAULT_TIMEOUT_SEC = 1200
TERMINATE_GRACE_SEC = 5.0
SHUTDOWN_WAIT_SEC = 8.0
REVIEW_STALE_SEC = 20.0
REVIEW_POLL_SEC = 5.0
REVIEW_MAX_DISPLAY = 3
REVIEW_STATE_DIR_DEFAULT = Path.home() / ".local" / "state" / "tg_review"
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


def _is_fence_close(line: str, marker: str) -> bool:
    stripped = line.strip()
    return (
        bool(marker)
        and stripped.startswith(marker)
        and stripped == marker[0] * len(stripped)
        and len(stripped) >= len(marker)
    )


def _escape_table_cell(cell: str) -> str:
    out: list[str] = []
    in_code_ticks = 0
    i = 0
    n = len(cell)
    while i < n:
        ch = cell[i]
        if ch == "`":
            j = i
            while j < n and cell[j] == "`":
                j += 1
            tick_len = j - i
            if in_code_ticks == 0:
                in_code_ticks = tick_len
            elif tick_len == in_code_ticks:
                in_code_ticks = 0
            out.append(cell[i:j])
            i = j
            continue
        if ch == "|" and in_code_ticks == 0:
            out.append("\\|")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _format_table_row(cells: list[str]) -> str:
    return "| " + " | ".join(_escape_table_cell(c) for c in cells) + " |"


def _split_text_pieces(text: str, limit: int) -> list[str]:
    if limit <= 0:
        return [text] if text else [""]
    if len(text) <= limit:
        return [text]
    pieces: list[str] = []
    rest = text
    while rest:
        if len(rest) <= limit:
            pieces.append(rest)
            break
        sp = rest.rfind(" ", 0, limit)
        if sp >= limit // 2:
            pieces.append(rest[:sp])
            rest = rest[sp:].lstrip(" ")
        else:
            pieces.append(rest[:limit])
            rest = rest[limit:]
    return pieces or [""]


def _split_oversized_table_row(row_cells: list[str], ncols: int, avail_len: int) -> list[str]:
    norm = _normalize_table_row(row_cells, ncols)
    full_line = _format_table_row(norm)
    if len(full_line) <= avail_len:
        return [full_line]

    title = norm[0]
    if ncols < 2:
        return [_format_table_row([p]) for p in _split_text_pieces(title, max(1, (avail_len - 4) // 2))]

    empty_tail = [""] * (ncols - 1)
    base_len = len(_format_table_row([""] + empty_tail))
    # 첫 칸은 나뉜 행마다 되풀이된다. 길면 전체는 앞에서 한 번만 내보내고 짧은 이름만 되풀이한다
    # (그대로 되풀이하면 값 자리가 없어져 한 글자씩 수천 조각으로 쪼개진다).
    extra_title_rows: list[str] = []
    title_limit = max(1, (avail_len - base_len) // 4)
    if len(_escape_table_cell(title)) > title_limit:
        extra_title_rows = [
            _format_table_row([tp] + empty_tail)
            for tp in _split_text_pieces(title.replace("`", ""), max(1, (avail_len - base_len) // 2))
        ]
        title = title.replace("`", "").replace("|", "/")[: min(40, title_limit)].rstrip() + "…"

    out_rows: list[str] = list(extra_title_rows)
    cur_cells = [title] + list(empty_tail)
    has_val = False

    def flush_cur() -> None:
        nonlocal cur_cells, has_val
        if has_val:
            out_rows.append(_format_table_row(cur_cells))
            cur_cells = [title] + list(empty_tail)
            has_val = False

    for col_idx in range(1, ncols):
        val = norm[col_idx]
        if not val:
            continue
        candidate = list(cur_cells)
        candidate[col_idx] = val
        if len(_format_table_row(candidate)) <= avail_len:
            cur_cells = candidate
            has_val = True
            continue
        if has_val:
            flush_cur()
            candidate = list(cur_cells)
            candidate[col_idx] = val
            if len(_format_table_row(candidate)) <= avail_len:
                cur_cells = candidate
                has_val = True
                continue
        empty_row_len = len(_format_table_row([title] + empty_tail))
        cell_limit = max(1, avail_len - empty_row_len)
        # 인라인 코드가 중간에서 잘리면 백틱 짝이 깨져 뒤 칸 구분까지 흐트러지므로 잘리는 칸은 백틱을 뺀다.
        piece_rest = val.replace("`", "")
        while piece_rest:
            take = min(len(piece_rest), cell_limit)
            while take > 1:
                row = [title] + list(empty_tail)
                row[col_idx] = piece_rest[:take]
                rendered_row = _format_table_row(row)
                if len(rendered_row) <= avail_len:
                    break
                # `|`는 `\|`로 두 배가 되므로 넘친 길이의 절반씩 줄인다(한 번에 다 빼면 한 글자까지 떨어진다).
                take = max(1, take - max(1, (len(rendered_row) - avail_len) // 2))
            row = [title] + list(empty_tail)
            row[col_idx] = piece_rest[:take]
            out_rows.append(_format_table_row(row))
            piece_rest = piece_rest[take:]

    flush_cur()
    if not out_rows:
        out_rows.append(_format_table_row([title] + empty_tail))
    return out_rows


def _halve_table_chunk(raw: str) -> list[str] | None:
    """본문 행이 둘 이상인 첫 표를 가운데 행에서 둘로 나눈다(머리글은 양쪽에 둔다). 없으면 None."""
    lines = raw.split("\n")
    fence = ""
    for i in range(len(lines) - 1):
        if fence:
            if _is_fence_close(lines[i], fence):
                fence = ""
            continue
        m_open = _FENCE_OPEN_RE.match(lines[i])
        if m_open:
            fence = m_open.group(1)
            continue
        header = _split_md_table_row(lines[i])
        sep = _split_md_table_row(lines[i + 1])
        aligns = _parse_table_alignments(sep) if sep is not None else None
        if header is None or aligns is None or len(header) != len(aligns):
            continue
        end = i + 2
        while end < len(lines) and lines[end].strip() and _split_md_table_row(lines[end]) is not None:
            end += 1
        if end - (i + 2) < 2:
            continue
        mid = i + 2 + (end - i - 2) // 2
        return ["\n".join(lines[:mid]), "\n".join([lines[i], lines[i + 1], *lines[mid:]])]
    return None


def chunk_markdown(text: str, max_len: int = TELEGRAM_MD_CHUNK_LEN) -> list[str]:
    """Split markdown on line boundaries while keeping fenced code blocks and tables valid."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized:
        return ["(빈 응답)"]
    if len(normalized) <= max_len:
        return [normalized]

    lines = normalized.split("\n")
    n = len(lines)
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    in_fence = False
    fence_marker = ""
    fence_lang = ""
    fence_has_body = False
    fence_reopened = False
    fence_open_idx = -1

    def set_cur(new_lines: list[str]) -> None:
        nonlocal cur, cur_len
        cur = new_lines
        cur_len = sum(len(x) for x in cur) + max(0, len(cur) - 1)

    def flush_plain() -> None:
        nonlocal cur, cur_len
        if cur:
            chunk = "\n".join(cur)
            if chunk:
                chunks.append(chunk)
        cur = []
        cur_len = 0

    def flush_fence_chunk(reopen_after: bool) -> None:
        nonlocal cur, cur_len, fence_has_body, fence_reopened, fence_open_idx
        if not fence_has_body:
            prefix = cur[:fence_open_idx] if fence_open_idx >= 0 else []
            set_cur(prefix)
            flush_plain()
            if reopen_after and fence_marker:
                reopen = f"{fence_marker}{fence_lang}"
                set_cur([reopen])
                fence_open_idx = 0
                fence_has_body = False
                fence_reopened = True
            return
        if fence_marker:
            cur.append(fence_marker)
        chunk = "\n".join(cur)
        if chunk:
            chunks.append(chunk)
        cur = []
        cur_len = 0
        if reopen_after and fence_marker:
            reopen = f"{fence_marker}{fence_lang}"
            set_cur([reopen])
            fence_open_idx = 0
            fence_has_body = False
            fence_reopened = True

    def append_line(line: str) -> None:
        nonlocal cur_len
        cur.append(line)
        cur_len += len(line) + (1 if len(cur) > 1 else 0)

    i = 0
    while i < n:
        line = lines[i]

        if in_fence:
            if _is_fence_close(line, fence_marker):
                if not fence_has_body and fence_reopened:
                    prefix = cur[:fence_open_idx] if fence_open_idx >= 0 else []
                    set_cur(prefix)
                else:
                    append_line(line)
                in_fence = False
                fence_marker = ""
                fence_lang = ""
                fence_has_body = False
                fence_reopened = False
                fence_open_idx = -1
                i += 1
                continue

            reserve = len(fence_marker) + 1
            add_len = len(line) + (1 if cur else 0)
            if cur and (cur_len + add_len + reserve) > max_len:
                if fence_has_body or fence_open_idx > 0:
                    flush_fence_chunk(reopen_after=True)

            add_len = len(line) + (1 if cur else 0)
            if (cur_len + add_len + reserve) <= max_len:
                append_line(line)
                fence_has_body = True
                i += 1
                continue

            rest = line
            while rest:
                sep_len = 1 if cur else 0
                limit = max(1, max_len - cur_len - sep_len - reserve)
                if len(rest) <= limit:
                    append_line(rest)
                    fence_has_body = True
                    rest = ""
                    break
                piece = rest[:limit]
                rest = rest[limit:]
                append_line(piece)
                fence_has_body = True
                flush_fence_chunk(reopen_after=True)
            i += 1
            continue

        m_open = _FENCE_OPEN_RE.match(line)
        if m_open:
            add_len = len(line) + (1 if cur else 0)
            if cur and (cur_len + add_len) > max_len:
                flush_plain()
            fence_open_idx = len(cur)
            append_line(line)
            in_fence = True
            fence_marker = m_open.group(1)
            fence_lang = m_open.group(2)
            fence_has_body = False
            fence_reopened = False
            i += 1
            continue

        if i + 1 < n and not _FENCE_OPEN_RE.match(lines[i + 1]):
            hdr_cells = _split_md_table_row(line)
            sep_cells = _split_md_table_row(lines[i + 1])
            aligns = _parse_table_alignments(sep_cells) if sep_cells is not None else None
            # 머리글만으로 조각의 절반을 넘으면 행마다 되풀이할 수 없다 — 표로 나누지 않고 일반 줄로 보낸다.
            header_fits = len(line) + len(lines[i + 1]) + 1 <= max_len // 2
            if header_fits and hdr_cells is not None and aligns is not None and len(hdr_cells) == len(aligns):
                ncols = len(hdr_cells)
                hdr_line = line
                sep_line = lines[i + 1]
                raw_body_rows: list[tuple[str, list[str]]] = []
                j = i + 2
                while j < n:
                    nxt = lines[j]
                    if not nxt.strip() or _FENCE_OPEN_RE.match(nxt):
                        break
                    if _HEADING_RE.match(nxt) or _HR_RE.match(nxt) or _QUOTE_RE.match(nxt):
                        break
                    row_cells = _split_md_table_row(nxt)
                    if row_cells is None:
                        break
                    raw_body_rows.append((nxt, _normalize_table_row(row_cells, ncols)))
                    j += 1

                header_block = f"{hdr_line}\n{sep_line}"
                avail_row_len = max(16, max_len - len(header_block) - 1)
                expanded_rows: list[str] = []
                for orig_line, norm_cells in raw_body_rows:
                    if len(orig_line) <= avail_row_len:
                        expanded_rows.append(orig_line)
                    else:
                        expanded_rows.extend(_split_oversized_table_row(norm_cells, ncols, avail_row_len))

                if not expanded_rows:
                    add_len = len(header_block) + (1 if cur else 0)
                    if cur and (cur_len + add_len) > max_len:
                        flush_plain()
                    append_line(hdr_line)
                    append_line(sep_line)
                    i = j
                    continue

                first_row = expanded_rows[0]
                first_unit_len = len(header_block) + 1 + len(first_row)
                if cur and (cur_len + 1 + first_unit_len) > max_len:
                    flush_plain()
                append_line(hdr_line)
                append_line(sep_line)
                append_line(first_row)
                for row_line in expanded_rows[1:]:
                    if (cur_len + 1 + len(row_line)) > max_len:
                        flush_plain()
                        append_line(hdr_line)
                        append_line(sep_line)
                    append_line(row_line)
                i = j
                continue

        add_len = len(line) + (1 if cur else 0)
        if cur and (cur_len + add_len) > max_len:
            flush_plain()

        if len(line) > max_len:
            rest = line
            while rest:
                if len(rest) <= max_len:
                    append_line(rest)
                    break
                sp = rest.rfind(" ", 0, max_len)
                cut = sp if sp >= max_len // 2 else max_len
                append_line(rest[:cut])
                flush_plain()
                rest = rest[cut:].lstrip(" ") if sp >= max_len // 2 else rest[cut:]
        else:
            append_line(line)
        i += 1

    if cur:
        if in_fence:
            flush_fence_chunk(reopen_after=False)
        else:
            flush_plain()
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


class _CancelledError(Exception):
    """Internal signal raised when an active turn is cancelled mid-download."""


class TelegramRateLimitError(RuntimeError):
    """Raised when Telegram returns HTTP 429 Too Many Requests."""

    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _parse_retry_after(err: BaseException) -> float | None:
    ra_attr = getattr(err, "retry_after", None)
    if isinstance(ra_attr, (int, float)) and not isinstance(ra_attr, bool) and ra_attr >= 0:
        return float(ra_attr)
    msg = str(err)
    if "429" not in msg and "too many requests" not in msg.lower():
        return None
    m = re.search(r"retry[_ ]after[\"']?\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)", msg, re.IGNORECASE)
    if m:
        return float(m.group(1))
    return 1.0


def _read_proc_info(pid: int) -> tuple[str, int, int] | None:
    """Return (state, ppid, starttime) from /proc/<pid>/stat or None."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen == -1:
        return None
    fields = raw[rparen + 2 :].split()
    if len(fields) < 20:
        return None
    try:
        return fields[0], int(fields[1]), int(fields[19])
    except ValueError:
        return None


def _get_pid_start(pid: int) -> int | None:
    info = _read_proc_info(pid)
    return info[2] if info is not None else None


def _is_pid_alive(pid: int, expected_start: int | None = None) -> bool:
    info = _read_proc_info(pid)
    if info is None or info[0] == "Z":
        return False
    if expected_start is not None and info[2] != expected_start:
        return False
    return True


def _collect_descendant_identities(root_pid: int) -> list[tuple[int, int]]:
    children_map: dict[int, list[tuple[int, int]]] = {}
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return []
    for entry in entries:
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name)
        info = _read_proc_info(pid)
        if info is None or info[0] == "Z":
            continue
        children_map.setdefault(info[1], []).append((pid, info[2]))

    result: list[tuple[int, int]] = []
    visited = {root_pid}
    stack = [root_pid]
    while stack:
        cur_pid = stack.pop()
        for child_pid, child_start in children_map.get(cur_pid, ()):
            if child_pid in visited:
                continue
            visited.add(child_pid)
            result.append((child_pid, child_start))
            stack.append(child_pid)
    return result


def _signal_pid_if_matches(pid: int, expected_start: int | None, sig: int) -> None:
    if expected_start is not None and _get_pid_start(pid) != expected_start:
        return
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _signal_pgrp(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _pgrp_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _format_ko_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}초"
    mins, secs = divmod(total, 60)
    if mins < 60:
        return f"{mins}분 {secs}초"
    hours, mins = divmod(mins, 60)
    return f"{hours}시간 {mins}분 {secs}초"


def _read_matching_reviews(
    root_pid: int,
    root_start: int | None,
    state_dir: Path,
    limit: int | None = REVIEW_MAX_DISPLAY,
) -> list[dict[str, Any]]:
    if root_start is None or not state_dir.is_dir():
        return []
    matches: list[dict[str, Any]] = []
    try:
        entries = list(state_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        if entry.suffix != ".json" or not entry.is_file():
            continue
        try:
            rec = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(rec, dict) or rec.get("v") != 1:
            continue
        state = rec.get("state")
        if state not in ("reviewing", "writing", "done", "failed"):
            continue
        ancestors = rec.get("ancestors")
        if not isinstance(ancestors, list):
            continue
        matched = False
        for anc in ancestors:
            if (
                isinstance(anc, list)
                and len(anc) == 2
                and not isinstance(anc[0], bool)
                and not isinstance(anc[1], bool)
                and anc[0] == root_pid
                and anc[1] == root_start
            ):
                matched = True
                break
        if not matched:
            continue
        matches.append(rec)

    def sort_key(r: dict[str, Any]) -> float:
        sa = r.get("started_at")
        return float(sa) if isinstance(sa, (int, float)) and not isinstance(sa, bool) else 0.0

    matches.sort(key=sort_key, reverse=True)
    if limit is not None:
        matches = matches[:limit]
    matches.reverse()
    return matches


def _find_matching_review_pids(
    root_pid: int,
    root_start: int | None,
    state_dir: Path,
) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for rec in _read_matching_reviews(root_pid, root_start, state_dir, limit=None):
        pid = rec.get("pid")
        pid_start = rec.get("pid_start")
        if (
            isinstance(pid, int)
            and not isinstance(pid, bool)
            and isinstance(pid_start, int)
            and not isinstance(pid_start, bool)
        ):
            if _is_pid_alive(pid, pid_start):
                out.append((pid, pid_start))
    return out


def _format_review_line(
    rec: dict[str, Any],
    now_epoch: float,
    stale_sec: float = REVIEW_STALE_SEC,
    turn_ended: bool = False,
    token: str = "",
) -> str:
    state = rec.get("state")
    label = str(rec.get("label") or "리뷰어").strip() or "리뷰어"
    started_at = rec.get("started_at")
    start_ts = float(started_at) if isinstance(started_at, (int, float)) and not isinstance(started_at, bool) else now_epoch
    finished_at = rec.get("finished_at")
    end_ts = float(finished_at) if isinstance(finished_at, (int, float)) and not isinstance(finished_at, bool) else now_epoch
    if state in ("done", "failed"):
        dur = _format_ko_duration(end_ts - start_ts)
    else:
        dur = _format_ko_duration(now_epoch - start_ts)

    if state in ("reviewing", "writing"):
        if turn_ended:
            return "❌ 리뷰 결과를 받지 못한 채 턴 종료"
        hb = rec.get("heartbeat")
        hb_ts = float(hb) if isinstance(hb, (int, float)) and not isinstance(hb, bool) else start_ts
        if (now_epoch - hb_ts) > stale_sec:
            return f"⚠️ 리뷰어 응답 없음 — {label} ({dur})"
        if state == "writing":
            verdict = rec.get("verdict")
            if isinstance(verdict, str) and verdict.strip():
                return f"✍️ 리뷰어({label}) 작성 중 — 판정: {verdict.strip()} ({dur})"
            return f"✍️ 리뷰어({label}) 작성 중 — {dur}"
        return f"🔍 리뷰어({label}) 검토 중 — {dur}"

    if state == "done":
        defects = rec.get("defects")
        if isinstance(defects, int) and not isinstance(defects, bool):
            return f"✅ 리뷰어 완료 — {dur}, 결함 {defects}건"
        verdict = rec.get("verdict")
        if isinstance(verdict, str) and verdict.strip():
            return f"✅ 리뷰어 완료 — {dur}, 판정: {verdict.strip()}"
        return f"✅ 리뷰어 완료 — {dur}"

    if state == "failed":
        err = rec.get("error")
        if isinstance(err, str) and err.strip():
            clean_err = _short(redact(err.strip(), token), 120)
            return f"❌ 리뷰어 실패 — {clean_err}"
        return "❌ 리뷰어 실패"

    return ""


_AGY_FAILED_STATUSES = ("ERROR", "FAILED", "CANCELLED", "DEADLINE_EXCEEDED")


def _extract_agy_result_error(result_dict: dict[str, Any] | None) -> str:
    if not isinstance(result_dict, dict):
        return ""
    res_status = result_dict.get("status")
    res_err = result_dict.get("error")
    err_str = ""
    if isinstance(res_err, str):
        err_str = res_err.strip()
    elif isinstance(res_err, (dict, list)):
        err_str = json.dumps(res_err, ensure_ascii=False) if res_err else ""
    elif res_err is not None and res_err is not False:
        err_str = str(res_err).strip()
    if err_str:
        return err_str
    if res_status in _AGY_FAILED_STATUSES:
        return f"status={res_status}"
    return ""


def render_progress_text(
    header: str,
    steps: list[dict[str, Any]],
    elapsed: float,
    writing: bool = False,
    preview: str = "",
    max_steps: int = 8,
    review_lines: list[str] | None = None,
) -> str:
    lines = [f"{header} ({elapsed:.1f}초)"]
    hidden = max(0, len(steps) - max_steps)
    if hidden:
        lines.append(f"... 이전 단계 {hidden}개 완료")
    for s in steps[-max_steps:]:
        icon = "✓" if s.get("done") else "…"
        dur = f" ({s['dur']:.1f}s)" if s.get("done") and s.get("dur") is not None else ""
        lines.append(f"{icon} {s['label']}{dur}")
    if review_lines:
        lines.extend(review_lines)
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
        if key in file_env:
            return file_env[key]
        if key in os.environ and os.environ[key] != "":
            return os.environ[key]
        return default

    def get_nonempty(key: str, default: str) -> str:
        val = get(key, default).strip()
        return val if val else default

    token = get("TG_BOT_TOKEN").strip()
    if not token or token == "YOUR_BOT_TOKEN_HERE":
        raise ValueError("TG_BOT_TOKEN is missing or placeholder")
    if not re.fullmatch(r"[0-9]{6,}:[A-Za-z0-9_-]{20,}", token):
        raise ValueError("TG_BOT_TOKEN format looks invalid")

    allowed_ids = parse_allowed_ids(get("ALLOWED_USER_IDS"))

    node_bin = get_nonempty("NODE_BIN", DEFAULT_NODE_BIN)
    agy_bin = get_nonempty("AGY_BIN", DEFAULT_AGY_BIN)
    if not os.path.isfile(node_bin):
        raise ValueError(f"NODE_BIN not found: {node_bin}")
    if not os.path.isfile(agy_bin):
        raise ValueError(f"AGY_BIN not found: {agy_bin}")

    workdir = get_nonempty("AGY_WORKDIR", str(Path.home()))
    if not os.path.isdir(workdir):
        raise ValueError(f"AGY_WORKDIR not found: {workdir}")

    effort = get("AGY_EFFORT", "").strip().lower()
    if effort and effort not in VALID_EFFORTS:
        raise ValueError(f"Invalid AGY_EFFORT: {effort!r}")

    mode = get("AGY_MODE", "plan").strip().lower()
    if mode and mode not in VALID_MODES:
        raise ValueError(f"Invalid AGY_MODE: {mode!r}")

    timeout_sec = int(get_nonempty("AGY_TIMEOUT_SEC", str(DEFAULT_TIMEOUT_SEC)))
    if timeout_sec < 10 or timeout_sec > 3600:
        raise ValueError("AGY_TIMEOUT_SEC must be between 10 and 3600")

    state_path = Path(get_nonempty("STATE_PATH", str(DEFAULT_STATE_PATH)))
    review_state_dir = Path(get_nonempty("TG_REVIEW_STATE_DIR", str(REVIEW_STATE_DIR_DEFAULT)))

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
        "review_state_dir": review_state_dir,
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
            raw_detail = e.read().decode("utf-8", errors="replace")
            if e.code == 429:
                retry_after = 1.0
                try:
                    parsed_err = json.loads(raw_detail)
                    ra = (parsed_err.get("parameters") or {}).get("retry_after")
                    if isinstance(ra, (int, float)) and not isinstance(ra, bool) and ra >= 0:
                        retry_after = float(ra)
                except Exception:
                    m_ra = re.search(r"retry[_ ]after[\"']?\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)", raw_detail, re.IGNORECASE)
                    if m_ra:
                        retry_after = float(m_ra.group(1))
                raise TelegramRateLimitError(
                    redact(f"Telegram HTTP 429 on {method}: {raw_detail[:300]}", self._token),
                    retry_after=retry_after,
                ) from None
            raise RuntimeError(redact(f"Telegram HTTP {e.code} on {method}: {raw_detail[:300]}", self._token)) from None
        except Exception as e:
            raise RuntimeError(redact(f"Telegram error on {method}: {e}", self._token)) from None

    def _call_with_429_retry(
        self,
        method: str,
        payload: dict[str, Any],
        http_timeout: int = 45,
        max_retries: int = 3,
    ) -> dict[str, Any]:
        for attempt in range(max_retries + 1):
            try:
                return self.call(method, payload, http_timeout=http_timeout)
            except Exception as e:
                ra = _parse_retry_after(e)
                if ra is None or attempt >= max_retries:
                    raise
                time.sleep(min(max(ra, 0.0), 60.0))
        raise RuntimeError("unreachable")

    def send_text(self, chat_id: int, text: str) -> int | None:
        last_id: int | None = None
        for chunk in chunk_text(text):
            resp = self._call_with_429_retry(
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
            # 열 제목은 카드마다 되풀이되어 HTML이 원문보다 훨씬 길어진다 — 글자 수가 아니라 행 수를 줄인다.
            subs = _halve_table_chunk(raw_chunk) if depth < 8 else None
            if subs is None and depth < 3 and len(raw_chunk) > 200:
                subs = chunk_markdown(raw_chunk, max_len=max(200, len(raw_chunk) // 2))
            if subs is not None:
                last_id: int | None = None
                for sub in subs:
                    mid = self._send_markdown_chunk(chat_id, sub, depth + 1)
                    if mid is not None:
                        last_id = mid
                return last_id
            return self.send_text(chat_id, raw_chunk)

        try:
            resp = self._call_with_429_retry(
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

    def edit_text(self, chat_id: int, message_id: int, text: str) -> float | None:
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
            return None
        except Exception as e:
            if "message is not modified" in str(e).lower():
                return None
            ra = _parse_retry_after(e)
            if ra is not None:
                print(redact(f"[warn] editMessageText rate-limited (retry_after={ra}): {e}", self._token), file=sys.stderr, flush=True)
                return ra
            print(redact(f"[warn] editMessageText failed: {e}", self._token), file=sys.stderr, flush=True)
            return None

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
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[Path, int]:
        """Download a Telegram file (<=20MB) safely into dest_dir with mode 0600."""
        if cancel_check is not None and cancel_check():
            raise _CancelledError("cancelled before download")
        if isinstance(expected_size, int) and expected_size > MAX_TG_FILE_BYTES:
            raise ValueError(f"파일 크기가 Telegram Bot API 제한(20MB)을 초과했습니다 ({expected_size:,} B).")

        info = self.call("getFile", {"file_id": file_id}, http_timeout=30)
        if cancel_check is not None and cancel_check():
            raise _CancelledError("cancelled after getFile")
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
                    if cancel_check is not None and cancel_check():
                        raise _CancelledError("cancelled during download")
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
        except (_CancelledError, ValueError):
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
        self.active_proc_start: int | None = None
        self.active_preparing = False
        self.active_cancelled = False
        self.session_epoch = 0
        self.turn_epoch: int | None = None  # 요청을 받은 시점의 session_epoch
        self.running = True
        self.worker: threading.Thread | None = None
        self.inbox_dir = self.state_path.parent / "inbox"
        self._media_groups: dict[str, dict[str, Any]] = {}
        self.terminate_grace_sec = TERMINATE_GRACE_SEC
        self.shutdown_wait_sec = SHUTDOWN_WAIT_SEC
        self.review_poll_sec = REVIEW_POLL_SEC
        self.review_stale_sec = REVIEW_STALE_SEC
        self.media_group_debounce_sec = MEDIA_GROUP_DEBOUNCE_SEC
        self.watchdog_grace_sec = 15.0
        self.exit_drain_sec = 5.0
        self._aux_procs: set[subprocess.Popen[str]] = set()
        self.edit_min_interval_sec = 1.2
        raw_rdir = cfg.get("review_state_dir")
        if raw_rdir:
            self.review_state_dir = Path(raw_rdir)
        else:
            env_rdir = os.environ.get("TG_REVIEW_STATE_DIR", "").strip()
            self.review_state_dir = Path(env_rdir) if env_rdir else REVIEW_STATE_DIR_DEFAULT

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

    def _is_cancelled(self) -> bool:
        with self.lock:
            return self.active_cancelled

    def _terminate(
        self,
        proc: subprocess.Popen[str],
        root_start: int | None = None,
        grace_sec: float | None = None,
    ) -> None:
        grace = self.terminate_grace_sec if grace_sec is None else grace_sec
        tracked: dict[int, int] = {}
        for dpid, dstart in _collect_descendant_identities(proc.pid):
            tracked[dpid] = dstart
        for rpid, rstart in _find_matching_review_pids(proc.pid, root_start, self.review_state_dir):
            tracked[rpid] = rstart

        # 1) SIGTERM process group, descendants, and matching detached reviews.
        _signal_pgrp(proc.pid, signal.SIGTERM)
        for pid, pstart in list(tracked.items()):
            _signal_pid_if_matches(pid, pstart, signal.SIGTERM)
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

        # 2) Wait up to grace_sec for everything to exit.
        deadline = time.monotonic() + max(0.0, grace)
        while time.monotonic() < deadline:
            proc_done = proc.poll() is not None
            pgrp_up = _pgrp_alive(proc.pid)
            any_tracked = any(_is_pid_alive(pid, pstart) for pid, pstart in tracked.items())
            if proc_done and not pgrp_up and not any_tracked:
                return
            time.sleep(0.05)

        # 3) Re-scan in case new descendants/reviews appeared, then SIGKILL.
        for dpid, dstart in _collect_descendant_identities(proc.pid):
            tracked[dpid] = dstart
        for rpid, rstart in _find_matching_review_pids(proc.pid, root_start, self.review_state_dir):
            tracked[rpid] = rstart

        _signal_pgrp(proc.pid, signal.SIGKILL)
        for pid, pstart in list(tracked.items()):
            _signal_pid_if_matches(pid, pstart, signal.SIGKILL)
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass

    def _reap_unfinished_reviews(self, root_pid: int, root_start: int | None) -> None:
        """턴이 끝났는데 남은 리뷰를 정리한다.

        CLI는 끝날 때 도구로 띄운 리뷰 명령을 KILL하기도 한다. 그러면 리뷰 명령이 제 자식(agy)을 정리하지
        못해 결과를 받을 곳 없는 리뷰가 계속 돈다(실측).
        """
        recs = [
            r
            for r in _read_matching_reviews(root_pid, root_start, self.review_state_dir, limit=None)
            if r.get("state") in ("reviewing", "writing")
        ]
        pairs: list[tuple[int, int]] = []
        for key in ("self", "child"):
            for r in recs:
                pair = [r.get("pid"), r.get("pid_start")] if key == "self" else r.get("child")
                if isinstance(pair, list) and len(pair) == 2 and all(type(v) is int and v > 1 for v in pair):
                    if pair[0] != os.getpid() and _is_pid_alive(pair[0], pair[1]):
                        pairs.append((pair[0], pair[1]))
        if not pairs:
            return
        for sig, wait_sec in ((signal.SIGTERM, self.terminate_grace_sec), (signal.SIGKILL, 1.0)):
            for pid, start in pairs:
                if _is_pid_alive(pid, start):
                    # agy는 제 프로세스 그룹의 우두머리로 뜬다 — 그룹째 끝내야 손자까지 끝난다.
                    try:
                        own_group = os.getpgid(pid) == pid
                    except OSError:
                        own_group = False
                    if own_group:
                        _signal_pgrp(pid, sig)
                    else:
                        _signal_pid_if_matches(pid, start, sig)
            deadline = time.monotonic() + wait_sec
            while time.monotonic() < deadline:
                if not any(_is_pid_alive(pid, start) for pid, start in pairs):
                    return
                time.sleep(0.05)

    def _stop_active(self, sync: bool = False) -> bool:
        cancelled_something = False
        timers_to_cancel: list[threading.Timer] = []
        proc: subprocess.Popen[str] | None = None
        proc_start: int | None = None
        with self.lock:
            if self._media_groups:
                for grp in self._media_groups.values():
                    t = grp.get("timer")
                    if t is not None:
                        timers_to_cancel.append(t)
                self._media_groups.clear()
                cancelled_something = True
            if self.active_preparing:
                self.active_cancelled = True
                cancelled_something = True
            if self.active_proc is not None:
                proc = self.active_proc
                proc_start = self.active_proc_start
                self.active_cancelled = True
                cancelled_something = True
        for t in timers_to_cancel:
            t.cancel()
        if proc is not None:
            if sync:
                self._terminate(proc, root_start=proc_start)
            else:
                threading.Thread(
                    target=self._terminate,
                    args=(proc, proc_start),
                    daemon=True,
                ).start()
        return cancelled_something

    def _is_busy(self) -> bool:
        with self.lock:
            return self.active_preparing or self.active_proc is not None

    def _try_acquire_turn(self) -> bool:
        with self.lock:
            if self.active_preparing or self.active_proc is not None:
                return False
            self.active_preparing = True
            self.active_cancelled = False
            self.turn_epoch = self.session_epoch
            return True

    def _release_turn(self) -> None:
        with self.lock:
            self.active_preparing = False
            self.active_proc = None
            self.active_proc_start = None
            self.active_cancelled = False
            self.turn_epoch = None

    def _build_cmd_with_epoch(self, prompt: str) -> tuple[list[str], int]:
        with self.lock:
            epoch = self.session_epoch if self.turn_epoch is None else self.turn_epoch
            # 준비 중에 /new가 들어왔으면 이 요청은 어느 대화에도 이어 붙이지 않는다.
            detached = epoch != self.session_epoch
            conv_id = None if detached else self.state.get("conversation_id")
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
        return cmd, epoch

    def _build_cmd(self, prompt: str) -> list[str]:
        return self._build_cmd_with_epoch(prompt)[0]

    def _run_turn(self, chat_id: int, prompt: str, pre_acquired: bool = False) -> None:
        if not pre_acquired and not self._try_acquire_turn():
            self.tg.send_text(chat_id, "이전 요청을 처리 중입니다. 완료 후 다시 보내거나 /stop 으로 중단해 주십시오.")
            return
        stop_typing = threading.Event()
        stop_review = threading.Event()

        def typing_loop() -> None:
            while not stop_typing.is_set():
                self.tg.send_typing(chat_id)
                stop_typing.wait(4.0)

        t_thread = threading.Thread(target=typing_loop, daemon=True)
        t_thread.start()
        started = time.monotonic()
        status_msg_id: int | None = None
        if not self._is_cancelled():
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
        edit_lock = threading.Lock()
        progress_lock = threading.Lock()
        finalized = False
        edit_pause_until = 0.0
        current_review_lines: list[str] = []
        r_thread: threading.Thread | None = None

        def maybe_edit(
            header: str = "⏳ 작업 중",
            force: bool = False,
            final: bool = False,
            is_periodic: bool = False,
            extra_lines: list[str] | None = None,
        ) -> None:
            nonlocal last_edit, last_rendered, finalized, edit_pause_until
            if status_msg_id is None:
                return
            if final:
                with edit_lock:
                    if finalized:
                        return
                    finalized = True
                    now = time.monotonic()
                    with progress_lock:
                        rlines = list(extra_lines) if extra_lines is not None else list(current_review_lines)
                    text = render_progress_text(
                        header=header,
                        steps=steps,
                        elapsed=now - started,
                        writing=False,
                        preview="",
                        review_lines=rlines,
                    )
                    for attempt in range(4):
                        try:
                            res = self.tg.edit_text(chat_id, status_msg_id, text)
                            ra = float(res) if isinstance(res, (int, float)) and not isinstance(res, bool) else None
                        except Exception as e:
                            ra = _parse_retry_after(e)
                            if ra is None:
                                print(redact(f"[warn] final editMessageText failed: {e}", self.cfg["token"]), file=sys.stderr, flush=True)
                                break
                        if ra is None:
                            last_rendered = text
                            last_edit = time.monotonic()
                            break
                        if attempt >= 3:
                            break
                        time.sleep(min(max(ra, 0.0), 60.0))
                return

            if not edit_lock.acquire(blocking=False):
                return
            try:
                if finalized:
                    return
                now = time.monotonic()
                if now < edit_pause_until:
                    return
                if not force and not is_periodic and (now - last_edit) < self.edit_min_interval_sec:
                    return
                with progress_lock:
                    rlines = list(extra_lines) if extra_lines is not None else list(current_review_lines)
                text = render_progress_text(
                    header=header,
                    steps=steps,
                    elapsed=now - started,
                    writing=writing and not force,
                    preview=delta_buf if (writing and not force) else "",
                    review_lines=rlines,
                )
                if text == last_rendered:
                    return
                try:
                    res = self.tg.edit_text(chat_id, status_msg_id, text)
                    ra = float(res) if isinstance(res, (int, float)) and not isinstance(res, bool) else None
                except Exception as e:
                    ra = _parse_retry_after(e)
                    if ra is None:
                        print(redact(f"[warn] editMessageText failed: {e}", self.cfg["token"]), file=sys.stderr, flush=True)
                        return
                if ra is not None:
                    edit_pause_until = time.monotonic() + ra
                    return
                last_rendered = text
                last_edit = time.monotonic()
            finally:
                edit_lock.release()

        timed_out = False
        killed_by_bridge = False
        proc: subprocess.Popen[str] | None = None
        proc_start: int | None = None

        def collect_final_review_lines(turn_ended: bool = True) -> list[str]:
            if proc is None or proc_start is None:
                return []
            recs = _read_matching_reviews(proc.pid, proc_start, self.review_state_dir)
            return [
                ln
                for ln in (
                    _format_review_line(
                        r,
                        time.time(),
                        stale_sec=self.review_stale_sec,
                        turn_ended=turn_ended,
                        token=self.cfg["token"],
                    )
                    for r in recs
                )
                if ln
            ]

        try:
            if self._is_cancelled():
                maybe_edit("🛑 중단됨", force=True, final=True)
                self.tg.send_text(chat_id, "실행 중이던 요청을 중단했습니다.")
                return

            cmd, cmd_epoch = self._build_cmd_with_epoch(prompt)
            if self._is_cancelled():
                maybe_edit("🛑 중단됨", force=True, final=True)
                self.tg.send_text(chat_id, "실행 중이던 요청을 중단했습니다.")
                return

            proc = subprocess.Popen(
                cmd,
                cwd=self.cfg["workdir"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
            proc_start = _get_pid_start(proc.pid)
            with self.lock:
                self.active_proc = proc
                self.active_proc_start = proc_start
                self.active_preparing = False
                cancelled_early = self.active_cancelled

            if cancelled_early:
                self._terminate(proc, root_start=proc_start)
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
                maybe_edit("🛑 중단됨", force=True, final=True)
                self.tg.send_text(chat_id, "실행 중이던 요청을 중단했습니다.")
                return

            def read_stderr() -> None:
                assert proc is not None
                if proc.stderr is None:
                    return
                for line in proc.stderr:
                    stderr_chunks.append(line)
                    if len(stderr_chunks) > 200:
                        del stderr_chunks[:100]

            err_thread = threading.Thread(target=read_stderr, daemon=True)
            err_thread.start()

            def review_loop() -> None:
                assert proc is not None
                while not stop_review.wait(self.review_poll_sec):
                    recs = _read_matching_reviews(proc.pid, proc_start, self.review_state_dir)
                    if not recs:
                        continue
                    lines = [
                        ln
                        for ln in (
                            _format_review_line(
                                r,
                                time.time(),
                                stale_sec=self.review_stale_sec,
                                token=self.cfg["token"],
                            )
                            for r in recs
                        )
                        if ln
                    ]
                    if not lines:
                        continue
                    with progress_lock:
                        current_review_lines[:] = lines
                    maybe_edit("⏳ 작업 중", force=False, is_periodic=True)

            r_thread = threading.Thread(target=review_loop, daemon=True)
            r_thread.start()

            read_done = threading.Event()

            def watchdog() -> None:
                nonlocal timed_out
                assert proc is not None
                if read_done.is_set():
                    return
                timed_out = True
                self._terminate(proc, root_start=proc_start)

            def release_held_stdout() -> None:
                # CLI는 끝났는데 남은 자식이 stdout을 쥐고 있으면 제한 시간까지 기다리지 않는다.
                assert proc is not None
                proc.wait()
                if not read_done.wait(self.exit_drain_sec):
                    self._terminate(proc, root_start=proc_start)

            threading.Thread(target=release_held_stdout, daemon=True).start()

            timer_delay = max(0.05, float(self.cfg["timeout_sec"]) + float(self.watchdog_grace_sec))
            timer = threading.Timer(timer_delay, watchdog)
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
                read_done.set()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    if not timed_out and not self._is_cancelled():
                        killed_by_bridge = True
                    self._terminate(proc, root_start=proc_start)
            finally:
                read_done.set()
                timer.cancel()
                stop_review.set()
                if r_thread is not None:
                    r_thread.join(timeout=1.0)
                err_thread.join(timeout=2)

            cancelled = self._is_cancelled()
            final_rlines = collect_final_review_lines(turn_ended=True)
            elapsed = time.monotonic() - started
            if timed_out:
                maybe_edit("⏱ 시간 초과", force=True, final=True, extra_lines=final_rlines)
                self.tg.send_text(chat_id, f"시간 초과({self.cfg['timeout_sec']}초)로 중단했습니다.")
                return
            if cancelled:
                maybe_edit("🛑 중단됨", force=True, final=True, extra_lines=final_rlines)
                self.tg.send_text(chat_id, "실행 중이던 요청을 중단했습니다.")
                return

            result_error = _extract_agy_result_error(result_dict)
            if result_dict is None and not raw_non_json and proc.returncode == 0:
                result_error = "결과를 받지 못한 채 끝났습니다(답변이 중간에 끊겼을 수 있습니다)."
            if result_dict is not None:
                reply, res_cid = format_result_dict(result_dict)
                if res_cid:
                    new_conv_id = res_cid
                if result_error and reply == f"오류: {result_error}" and delta_buf.strip():
                    reply = delta_buf.strip()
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
                    if self.session_epoch == cmd_epoch:
                        self.state["conversation_id"] = new_conv_id
                        self._save_state()

            rc_error = proc.returncode is not None and proc.returncode != 0 and not killed_by_bridge
            if result_error or rc_error:
                header = f"⚠️ 오류 (종료 코드 {proc.returncode})" if (rc_error and not result_error) else "⚠️ 오류"
                maybe_edit(header, force=True, final=True, extra_lines=final_rlines)
                reasons: list[str] = []
                if result_error:
                    reasons.append(f"agy 오류: {result_error}")
                if rc_error:
                    err_tail = "".join(stderr_chunks).strip()[-800:]
                    rc_msg = f"agy 종료 코드 {proc.returncode} ({elapsed:.1f}초)"
                    if err_tail:
                        rc_msg += f"\n{err_tail}"
                    reasons.append(rc_msg)
                reason_text = redact("\n".join(reasons), self.cfg["token"])
                if reply and reply != f"오류: {result_error}":
                    self.tg.send_markdown(chat_id, reply)
                    self.tg.send_text(chat_id, f"⚠️ {reason_text}")
                else:
                    self.tg.send_text(chat_id, reason_text)
                return

            done_header = f"✅ 완료 (도구 {len(steps)}회)" if steps else "✅ 완료"
            maybe_edit(done_header, force=True, final=True, extra_lines=final_rlines)
            if not reply:
                reply = f"(빈 응답, 종료 코드 {proc.returncode}, {elapsed:.1f}초)"
            self.tg.send_markdown(chat_id, reply)
        except Exception as e:
            maybe_edit("⚠️ 실행 오류", force=True, final=True, extra_lines=collect_final_review_lines(turn_ended=True))
            self.tg.send_text(chat_id, redact(f"실행 오류: {e}", self.cfg["token"]))
        finally:
            if proc is not None and proc.poll() is None:
                self._terminate(proc, root_start=proc_start)
            if proc is not None:
                self._reap_unfinished_reviews(proc.pid, proc_start)
            stop_typing.set()
            stop_review.set()
            self._release_turn()

    def _download_and_run_turn(self, chat_id: int, items: list[dict[str, Any]], caption: str) -> None:
        day_dir = self.inbox_dir / datetime.datetime.now().strftime("%Y-%m-%d")
        saved: list[dict[str, Any]] = []
        errors: list[str] = []
        self.tg.send_typing(chat_id)
        for item in items:
            if self._is_cancelled():
                self._release_turn()
                self.tg.send_text(chat_id, "실행 중이던 요청을 중단했습니다.")
                return
            try:
                path, saved_size = self.tg.download_file(
                    file_id=item["file_id"],
                    dest_dir=day_dir,
                    prefix=item["msg_id"],
                    preferred_name=item["file_name"],
                    default_ext=item.get("default_ext", ""),
                    expected_size=item.get("file_size"),
                    cancel_check=self._is_cancelled,
                )
                saved.append(
                    {
                        "path": str(path),
                        "kind": item["kind"],
                        "mime_type": item.get("mime_type") or "unknown",
                        "saved_size": saved_size,
                    }
                )
            except _CancelledError:
                self._release_turn()
                self.tg.send_text(chat_id, "실행 중이던 요청을 중단했습니다.")
                return
            except Exception as e:
                errors.append(f"{item['file_name']}: {redact(str(e), self.cfg['token'])}")

        if self._is_cancelled():
            self._release_turn()
            self.tg.send_text(chat_id, "실행 중이던 요청을 중단했습니다.")
            return

        if not saved:
            self._release_turn()
            err_text = "\n".join(errors) if errors else "첨부 파일을 저장하지 못했습니다."
            self.tg.send_text(chat_id, f"첨부 파일 처리 실패:\n{err_text}")
            return

        if errors:
            try:
                self.tg.send_text(chat_id, "일부 첨부 파일을 받지 못해 나머지 파일만 전달합니다:\n" + "\n".join(errors))
            except Exception as e:  # 안내가 실패해도 턴은 이어 간다(여기서 빠져나가면 턴이 풀리지 않는다)
                print(redact(f"[warn] attachment notice failed: {e}", self.cfg["token"]), file=sys.stderr, flush=True)

        prompt = build_attachment_prompt(saved, caption)
        self._run_turn(chat_id, prompt, pre_acquired=True)

    def _enqueue_media_group(self, chat_id: int, group_id: str, item: dict[str, Any]) -> None:
        key = f"{chat_id}:{group_id}"
        with self.lock:
            grp = self._media_groups.get(key)
            if grp is None:
                if self.active_preparing or self.active_proc is not None:
                    busy = True
                else:
                    busy = False
                    grp = {"chat_id": chat_id, "items": [], "timer": None, "epoch": self.session_epoch}
                    self._media_groups[key] = grp
            else:
                busy = False

            if not busy and grp is not None:
                grp["items"].append(item)
                old_timer = grp.get("timer")
                if old_timer is not None:
                    old_timer.cancel()
                timer = threading.Timer(self.media_group_debounce_sec, self._flush_media_group, args=(key,))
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
            if self.active_preparing or self.active_proc is not None:
                busy = True
            else:
                busy = False
                self.active_preparing = True
                self.active_cancelled = False
                self.turn_epoch = grp["epoch"]
        chat_id = grp["chat_id"]
        items = grp["items"]
        if busy:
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

    def _run_aux(self, cmd: list[str], timeout: float, env: dict[str, str] | None = None) -> tuple[int, str]:
        """보조 명령을 돌려 (종료 코드, 출력)을 준다. 시간 초과·브리지 종료 때 자식까지 끝낸다."""
        proc = subprocess.Popen(
            cmd,
            cwd=self.cfg["workdir"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        with self.lock:
            self._aux_procs.add(proc)
        try:
            out, _ = proc.communicate(timeout=timeout)
            return proc.returncode, out or ""
        finally:
            if proc.poll() is None:
                self._terminate(proc, grace_sec=1.0)
            with self.lock:
                self._aux_procs.discard(proc)

    def _run_subcommand(self, chat_id: int, subcmd: str, timeout: int = 30) -> None:
        self.tg.send_typing(chat_id)
        try:
            rc, out = self._run_aux([self.cfg["node_bin"], self.cfg["agy_bin"], subcmd], timeout)
            cleaned = clean_cli_output(out)
            if rc != 0 and not cleaned:
                self.tg.send_text(chat_id, f"agy {subcmd} 실패 (종료 코드 {rc})")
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
                self.session_epoch += 1
                self.state["conversation_id"] = None
                self._save_state()
            self.tg.send_text(chat_id, "새 대화를 시작할 준비가 되었습니다.")
            return

        if cmd == "/status":
            with self.lock:
                if self.active_proc is not None and self.active_proc.poll() is None:
                    status_label = "실행 중"
                elif self.active_preparing:
                    status_label = "준비 중"
                else:
                    status_label = "대기 중"
                conv = self.state.get("conversation_id") or "(없음)"
                model = self.state.get("model") or "(기본값)"
                effort = self.state.get("effort") or "(기본값)"
                mode = self.state.get("mode") or "(기본값)"
            self.tg.send_text(
                chat_id,
                f"상태: {status_label}\n"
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
            if arg.lower() != "reset" and (arg.startswith("-") or any(ch.isspace() for ch in arg)):
                self.tg.send_text(chat_id, "모델 이름은 '-'로 시작하거나 공백을 포함할 수 없습니다.")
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
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return
        sender = msg.get("from") or {}
        uid = sender.get("id")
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

    def _acquire_instance_lock(self) -> Any:
        lock_path = self.state_path.with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise RuntimeError(f"이미 다른 브릿지 인스턴스가 실행 중입니다 (lock: {lock_path})")
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n")
        fh.flush()
        return fh

    def run(self) -> None:
        lock_fh = self._acquire_instance_lock()

        def on_signal(_signum: int, _frame: Any) -> None:
            self.running = False

        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, on_signal)
            signal.signal(signal.SIGTERM, on_signal)
            if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:  # nohup으로 띄웠으면 그대로 무시한다
                signal.signal(signal.SIGHUP, on_signal)

        try:
            me = self.tg.call("getMe", http_timeout=15)
            username = (me.get("result") or {}).get("username", "unknown")
            self._register_commands()
            print(f"[info] started bot=@{username} allowed_count={len(self.cfg['allowed_ids'])} mode={self.state.get('mode')}", flush=True)

            def poll_loop() -> None:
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
                        if not self.running:
                            break
                        for upd in resp.get("result") or []:
                            if not self.running:
                                break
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
                        deadline = time.monotonic() + 3.0
                        while self.running and time.monotonic() < deadline:
                            time.sleep(0.1)

            poll_thread = threading.Thread(target=poll_loop, daemon=True)
            poll_thread.start()
            while self.running:
                time.sleep(0.5)
        finally:
            self.running = False
            print("[info] shutting down", flush=True)
            shutdown_deadline = time.monotonic() + self.shutdown_wait_sec
            with self.lock:
                aux = list(self._aux_procs)
            for p in aux:
                self._terminate(p, grace_sec=1.0)
            self._stop_active(sync=True)
            worker = self.worker
            if worker is not None and worker.is_alive():
                rem = max(0.1, shutdown_deadline - time.monotonic())
                worker.join(timeout=rem)
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                lock_fh.close()
            except OSError:
                pass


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

    try:
        Bridge(cfg).run()
    except RuntimeError as e:
        print(f"[error] {e}", file=sys.stderr)
        return 1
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
# gemini-edited: 2026-12-30 | Gemini Helium (High) | PLAN A-F·H, 리뷰 상태·진행 메시지 락·429·flock·result 오류 처리 반영
# claude-edited: 2026-12-30 | 독립 검토에서 나온 결함 수정
# claude-verified: 2026-12-30 | 변경 구간 diff 전체 읽기, 단위 시험(n100·Termux) — 화면 표시는 별도 확인

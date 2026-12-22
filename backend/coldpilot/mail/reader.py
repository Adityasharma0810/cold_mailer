"""Create an offline reading view. No mail HTML or attributes enter the app DOM."""
from __future__ import annotations

import email.policy
import hashlib
import re
from email.parser import BytesParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from bs4 import Comment, NavigableString, Tag

from .mime import _MARKUP, _html_to_text, extract_body, normalize_message_id, visible_html

_BLOCK = {"p", "div", "section", "article", "address", "header", "footer", "main", "center", "figure", "figcaption",
          "table", "thead", "tbody", "tfoot", "tr", "dl", "dt", "dd"}
_KINDS = {"strong": "bold", "b": "bold", "em": "italic", "i": "italic", "li": "item", "ul": "list",
          "ol": "ordered", "pre": "pre", "code": "code", "blockquote": "quote", "td": "cell", "th": "bold",
          "br": "break", "hr": "rule", "s": "strike", "del": "strike", "u": "underline"}


def _web_link(value: str) -> bool:
    if len(value) > 8192 or re.search(r"[\s\\\x00-\x1f]", value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme in {"http", "https"} and bool(url.hostname) and url.username is None
    except ValueError:
        return False


def reading_tree(markup: str) -> list:
    """Return a small vocabulary of formatting tokens. Drop layout tables and tracking resources."""
    if not markup or len(markup) > 2_000_000:
        return []
    soup = visible_html(markup)
    remaining = 20000

    def walk(parent: Tag, level: int) -> list:
        nonlocal remaining
        result = []
        if level > 60:
            return [parent.get_text(" ", strip=True)]
        for node in parent.children:
            remaining -= 1
            if remaining < 0:
                raise ValueError("Use the text view for very large documents")
            if isinstance(node, Comment):
                continue
            if isinstance(node, NavigableString):
                text = re.sub(r"[\u200b\u00ad\u034f\ufeff\u2060]", "", str(node)).replace("\xa0", " ")
                if text:
                    result.append(text)
                continue
            if not isinstance(node, Tag):
                continue
            kind = _KINDS.get(node.name)
            if node.name in _BLOCK:
                kind = "paragraph" if node.name == "p" else "block"
            elif node.name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                kind = "heading"
            children = walk(node, level + 1)
            if node.name == "a":
                href = str(node.get("href", "")).strip()
                if _web_link(href) and node.get_text(strip=True):
                    result.append({"kind": "link", "url": href, "text": node.get_text(" ", strip=True)})
                    continue
            if kind in ("break", "rule") or (kind and children):
                result.append({"kind": kind, "children": children})
            else:
                result.extend(children)
        return result

    if not re.sub(r"[\s\u200b\u00ad\u034f\ufeff\u2060]", "", soup.get_text()):
        return []
    return walk(soup, 0)


def _original(message: dict[str, Any], directory: Path):
    # Only use the app's own hashed .eml files, even after a data folder move.
    if not message.get("raw_path") or not message.get("message_id"):
        return None
    key = hashlib.sha1(message["message_id"].encode("utf-8", "replace")).hexdigest()[:16]
    path = directory / (key + ".eml")
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
        return None
    raw = path.read_bytes()
    msg = BytesParser(policy=email.policy.default).parsebytes(raw)
    identifier = normalize_message_id(str(msg.get("Message-ID") or "")) or f"<{hashlib.sha1(raw).hexdigest()[:24]}@coldpilot.local>"
    return msg if identifier == message["message_id"] else None


def prepare_reader(message: dict[str, Any], directory: Path) -> None:
    """Reparse saved originals on demand. Do not re-ingest, classify, mark read or modify the database."""
    plain = message.get("body_text") or ""
    rich = message.get("body_html") or ""
    message["attachment_names"] = []
    try:
        original = _original(message, directory)
        if original is not None:
            text, markup = extract_body(original)
            if text or markup:
                plain, rich = text, markup
            message["attachment_names"] = [
                name for part in original.walk() if (name := part.get_filename())
                and part.get_content_disposition() != "inline"
            ]
    except Exception:
        # A malformed or missing original must not prevent reading the stored body.
        pass
    try:
        if _MARKUP.match(plain):
            rich = rich or plain
            plain = _html_to_text(plain)
        message["reader"] = reading_tree(rich)
        if not plain.strip() and rich:
            plain = _html_to_text(rich)
    except Exception:
        message["reader"] = []
    message["body_text"] = plain.strip() or message.get("snippet") or ""

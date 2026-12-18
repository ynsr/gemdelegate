"""dom_inspect.py: sanitize Gemini DOM, rank semantic selector candidates, render TOML, dump HTML."""

from __future__ import annotations

import contextlib
import datetime
import html as html_lib
import json
import os
import re
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pydantic
import tomli_w

from .config import Config, config_path, state_dir
from .dom_extract import probe_raf_active, read_page_visibility_state
from .errors import GemdelegateError

IDENTITY_SELECTORS: tuple[str, ...] = (
    'a[href*="accounts.google.com"]',
    'button[aria-label*="@"]',
    "[data-email]",
    'a[aria-label*="Google Account"]',
    'button[aria-label*="Google Account"]',
)
IDENTITY_FIELD = "account_identity"
CONFIG_FIELDS: tuple[str, ...] = (
    "task_mode_button",
    "composer",
    "send_button",
    "model_picker_button",
    "stop_button",
)
ALL_FIELDS: tuple[str, ...] = (*CONFIG_FIELDS, IDENTITY_FIELD)
TOP_N = 3

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_GOOGLE_ACCOUNT_RE = re.compile(r"(?i)\bGoogle Account\s*:[^\n]*")
_GOOGLE_ACCOUNT_LABEL_RE = re.compile(r"(?is)\bGoogle Account\s*:.*")
_LOCALE_ACCOUNT_RE = re.compile(r"^([^:\n]{1,40}?)\s*:\s*(?!\[email\]\s*$)[^\n]+?\[email\][^\n]*$")
_LOCALE_ACCOUNT_LABEL_RE = re.compile(r"(?s)^([^:\n]{1,40}?)\s*:\s*(?!\[email\]\s*$).+?\[email\].*$")
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-./+=]{32,}")
_COOKIE_RE = re.compile(r"\b(?:__Secure-[\w-]+|SID|HSID|SSID|APISID|SAPISID|NID|SIDCC)=[^;\s\"']+")
_SECRET_KEY = (
    r"[A-Za-z0-9_-]*?"
    r"(?:token|cookie|secret|password|passwd|credential|(?:api|auth|private|access|secret|csrf|session)[_-]?key"
    r"|session_id|csrf)[A-Za-z0-9_-]*"
)
_SECRET_VAL = r'(?:"[^"\n]*"|\'[^\'\n]*\'|\S+)'
_AUTH_SCHEME = r"(?:bearer|basic|token)"
_SECRET_RE = re.compile(
    rf"(?i)\b(?:authorization(?:[ \t]*[:=][ \t]*(?:{_AUTH_SCHEME}[ \t]+)?|[ \t]+(?:bearer|basic)[ \t]+){_SECRET_VAL}"
    rf"|bearer(?:[ \t]*[:=])?[ \t]+{_SECRET_VAL}"
    rf"|{_SECRET_KEY}[\"']?[ \t]*[:=][ \t]*{_SECRET_VAL})"
)
_EMBEDDED_URL_RE = re.compile(r"https?://[^\s\"'<>]+")
_URL_SCHEME_HOST_RE = re.compile(r"^((?:https?:)?//)([^/\s]+)([^\s]*)$", re.IGNORECASE)
_DROP_ATTR_RE = re.compile(r"(?i)^(jslog|jsaction|jscontroller|jsname|jsmodel|jsdata|nonce|value|style)$")
_SECRET_ATTR_RE = re.compile(r"(?i)(cookie|token|auth|secret|csrf|session|password)")
_URL_ATTRS = frozenset({"href", "src", "action", "data-url", "data-href", "formaction"})
_DROP_TEXT_TAGS = frozenset({"textarea"})
_DROP_TEXT_PREFIXES = ("model-response", "user-query")
_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})
_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)
_TITLE_RE = re.compile(r"(?i)(conversation-title|chat-title|conversation-name)")
_MAX_TEXT = 60
_BAD_SELECTOR_RE = re.compile(r":nth-|:first-child|:last-child|#|_ngcontent|_nghost|ng-tns|cdk-\w+-\d|\bmat-mdc-\w+-\d")
_SAFE_TAG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*$")


def _token_sub(m: re.Match[str]) -> str:
    tok = m.group(0)
    mixed = any(c.isdigit() for c in tok) or (any(c.isupper() for c in tok) and any(c.islower() for c in tok))
    return "[redacted]" if mixed or len(tok) >= 48 else tok


def _sanitize_url(url: str, *, keep_path: bool = False) -> str:
    base = re.split(r"[?#]", url.strip(), maxsplit=1)[0]
    m = _URL_SCHEME_HOST_RE.match(base)
    if m:
        prefix, authority, path = m.group(1), m.group(2), m.group(3)
        host_port = authority.rsplit("@", 1)[-1]
        if not keep_path or not path:
            return f"{prefix}{host_port}"
        clean_path = "/".join(_redact(seg, preserve_urls=False) for seg in path.split("/"))
        return f"{prefix}{host_port}{clean_path}"
    if "/" in base and not base.lower().startswith(("data:", "javascript:", "vbscript:")):
        return "/".join(_redact(seg, preserve_urls=False) for seg in base.split("/"))
    return _redact(base, preserve_urls=False)


def _redact(value: str, *, preserve_urls: bool = True) -> str:
    value = _GOOGLE_ACCOUNT_RE.sub("Google Account", value)
    value = _EMAIL_RE.sub("[email]", value)
    value = _LOCALE_ACCOUNT_RE.sub(r"\1", value)
    value = _COOKIE_RE.sub("[redacted]", value)
    value = _SECRET_RE.sub("[redacted]", value)
    if not preserve_urls:
        return _LONG_TOKEN_RE.sub(_token_sub, value)
    out: list[str] = []
    pos = 0
    for m in _EMBEDDED_URL_RE.finditer(value):
        out.append(_LONG_TOKEN_RE.sub(_token_sub, value[pos : m.start()]))
        out.append(_sanitize_url(m.group(0), keep_path=True))
        pos = m.end()
    out.append(_LONG_TOKEN_RE.sub(_token_sub, value[pos:]))
    return "".join(out)


def _clean_srcset(value: str) -> str:
    parts: list[str] = []
    for item in re.split(r"\s*,\s+|(?<=\d[wx]),(?=\S)|,(?=(?:https?:)?//|/)", value.strip()):
        if not item:
            continue
        tokens = item.split(None, 1)
        url_part = _sanitize_url(tokens[0], keep_path=False)
        parts.append(f"{url_part} {_redact(tokens[1])}" if len(tokens) == 2 else url_part)
    return ", ".join(parts)


def _clean_attr(name: str, value: str) -> str | None:
    lname = name.lower()
    if _DROP_ATTR_RE.match(lname) or lname.startswith(("_ngcontent", "_nghost")) or _SECRET_ATTR_RE.search(lname):
        return None
    if lname in _URL_ATTRS:
        return _sanitize_url(value, keep_path=False)
    if lname == "ping":
        return " ".join(_sanitize_url(tok, keep_path=False) for tok in value.split())
    if lname == "srcset":
        return _clean_srcset(value)
    if lname in {"aria-label", "title"}:
        value = _GOOGLE_ACCOUNT_LABEL_RE.sub("Google Account", value)
        value = _LOCALE_ACCOUNT_LABEL_RE.sub(r"\1", _EMAIL_RE.sub("[email]", value))
    return _redact(value)


@dataclass(frozen=True)
class _Frame:
    tag: str
    is_title: bool
    drop_text: bool


class _Sanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._stack: list[_Frame] = []
        self._skip: str | None = None
        self._skip_depth = 0
        self._title_emitted = False

    def _open(self, tag: str, attrs: list[tuple[str, str | None]], *, selfclose: bool) -> None:
        ltag = tag.lower()
        if self._skip is not None:
            if ltag == self._skip and not selfclose:
                self._skip_depth += 1
            return
        if ltag in _SKIP_TAGS:
            if not selfclose:
                self._skip, self._skip_depth = ltag, 1
            return
        is_title = bool(_TITLE_RE.search(ltag)) or any(
            n.lower() in {"class", "data-test-id"} and _TITLE_RE.search(v or "") for n, v in attrs
        )
        drop_text = (
            ltag in _DROP_TEXT_TAGS
            or ltag.startswith(_DROP_TEXT_PREFIXES)
            or any(
                (n.lower() == "contenteditable" and (v is None or v.strip().lower() != "false"))
                or (n.lower() == "data-test-id" and (v or "").strip().lower().startswith(_DROP_TEXT_PREFIXES))
                or (n.lower() == "class" and any(c.startswith(_DROP_TEXT_PREFIXES) for c in (v or "").lower().split()))
                for n, v in attrs
            )
        )
        in_title = is_title or any(f.is_title for f in self._stack)
        parts = []
        for name, raw in attrs:
            if in_title and name.lower() in {"aria-label", "title"}:
                continue
            val = raw or ""
            cleaned = _clean_attr(name, val)
            if cleaned is not None:
                parts.append(f' {name}="{html_lib.escape(cleaned, quote=True)}"' if raw is not None else f" {name}")
        self.out.append(f"<{ltag}{''.join(parts)}>")
        if ltag not in _VOID_TAGS and not selfclose:
            if is_title and not any(f.is_title for f in self._stack):
                self._title_emitted = False
            self._stack.append(_Frame(ltag, is_title, drop_text))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open(tag, attrs, selfclose=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open(tag, attrs, selfclose=True)

    def handle_endtag(self, tag: str) -> None:
        ltag = tag.lower()
        if self._skip is not None:
            if ltag == self._skip:
                self._skip_depth -= 1
                if self._skip_depth == 0:
                    self._skip = None
            return
        if ltag in _VOID_TAGS or ltag not in [f.tag for f in self._stack]:
            return
        while self._stack:
            frame = self._stack.pop()
            self.out.append(f"</{frame.tag}>")
            if frame.tag == ltag:
                break

    def handle_data(self, data: str) -> None:
        if self._skip is not None:
            return
        if any(f.drop_text for f in self._stack):
            return
        text = " ".join(data.split())
        if not text:
            return
        if any(f.is_title for f in self._stack):
            if not self._title_emitted:
                self.out.append("[title]")
                self._title_emitted = True
            return
        text = _redact(text)
        if len(text) > _MAX_TEXT:
            text = text[:40] + "…"
        self.out.append(html_lib.escape(text, quote=False))


def sanitize_html(raw: str) -> str:
    """Strip emails, jslog, Angular scope attrs, cookies/tokens, long/title text, script/style."""
    parser = _Sanitizer()
    parser.feed(raw)
    parser.close()
    while parser._stack:
        parser.out.append(f"</{parser._stack.pop().tag}>")
    return "".join(parser.out)


@dataclass
class Node:
    tag: str
    attrs: dict[str, str]
    parent: Node | None = None
    children: list[Node] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)

    def text(self) -> str:
        return " ".join([*self.texts, *(c.text() for c in self.children)]).strip()

    def ancestors(self) -> list[Node]:
        out, cur = [], self.parent
        while cur is not None:
            out.append(cur)
            cur = cur.parent
        return out


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#root", {})
        self.nodes: list[Node] = []
        self._cur = self.root

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = Node(tag, {k: v or "" for k, v in attrs}, self._cur)
        self._cur.children.append(node)
        self.nodes.append(node)
        if tag not in _VOID_TAGS:
            self._cur = node

    def handle_endtag(self, tag: str) -> None:
        cur: Node | None = self._cur
        while cur is not None and cur.tag != tag:
            cur = cur.parent
        if cur is not None and cur.parent is not None:
            self._cur = cur.parent

    def handle_data(self, data: str) -> None:
        self._cur.texts.append(data.strip())


def parse_tree(sanitized: str) -> list[Node]:
    builder = _TreeBuilder()
    builder.feed(sanitized)
    builder.close()
    return builder.nodes


@dataclass
class Candidate:
    selector: str
    score: int
    evidence: dict[str, str]
    matches: int | None = None

    def rank(self) -> int:
        if type(self.matches) is int and self.matches == 1:
            return self.score
        if self.matches is None or not isinstance(self.matches, int) or isinstance(self.matches, bool):
            return self.score - 300
        if self.matches == 0:
            return self.score - 200
        return self.score - 100

    def to_dict(self) -> dict[str, Any]:
        return {"selector": self.selector, "score": self.score, "matches": self.matches, "evidence": self.evidence}


@dataclass
class FieldReport:
    name: str
    configured: list[dict[str, Any]]
    matched: bool
    candidates: list[Candidate]


@dataclass
class InspectReport:
    profile: str
    url: str
    fields: list[FieldReport]
    proposed_toml: str = ""
    dump_path: str | None = None
    config_written: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "url": self.url,
            "fields": {
                f.name: {
                    "matched": f.matched,
                    "configured": f.configured,
                    "candidates": [c.to_dict() for c in f.candidates],
                }
                for f in self.fields
            },
            "proposed_toml": self.proposed_toml,
            "dump_path": self.dump_path,
            "config_written": self.config_written,
        }


def _clickable(n: Node) -> bool:
    return n.tag in {"button", "a"} or n.attrs.get("role") in {"button", "tab", "radio", "menuitem"}


def _attrs_blob(n: Node, *names: str) -> str:
    return " ".join(n.attrs.get(a, "") for a in names).lower()


def _is_field(name: str, n: Node) -> bool:
    text = n.text().lower()
    blob = _attrs_blob(n, "aria-label", "data-test-id", "title")
    if name == "task_mode_button":
        return _clickable(n) and len(text) <= 20 and (text == "task" or "task" in blob)
    if name == "composer":
        return n.attrs.get("contenteditable") == "true" or n.tag == "textarea" or n.attrs.get("role") == "textbox"
    if name == "send_button":
        return _clickable(n) and ("send" in blob or "submit" in blob)
    if name == "model_picker_button":
        hosts = " ".join(a.tag for a in n.ancestors())
        return _clickable(n) and "task" not in blob and (
            any(k in blob for k in ("model", "mode-menu", "mode menu"))
            or any(k in hosts for k in ("mode-switcher", "model-picker"))
        )
    if name == "stop_button":
        return _clickable(n) and "stop" in blob
    return any("[email]" in v for k, v in n.attrs.items() if k in {"aria-label", "title", "data-email"}) or (
        n.tag == "a" and "accounts.google.com" in n.attrs.get("href", "")
    )


def _safe_val(val: str) -> str | None:
    if not val or any(ch in val for ch in ('"', "\\", "\n", "\r")):
        return None
    low = val.lower()
    if "[redacted]" in low or "[email]" in low or "[title]" in low:
        return None
    return val


def _selectors_for(name: str, n: Node) -> list[tuple[str, int]]:
    t, a = n.tag, n.attrs
    if not _SAFE_TAG_RE.match(t):
        return []
    out: list[tuple[str, int]] = []
    custom = [x for x in n.ancestors() if "-" in x.tag and _SAFE_TAG_RE.match(x.tag)][:3]
    root = custom[-1] if custom else None
    if dtid := _safe_val(a.get("data-test-id", "")):
        out.append((f'{t}[data-test-id="{dtid}"]', 95))
    raw_label = a.get("aria-label", "")
    if "[email]" in raw_label or "[email]" in a.get("title", ""):
        out.append((f'{t}[aria-label*="@"]', 85))
    elif (label := _safe_val(raw_label)) and len(label) <= 60:
        out.append((f'{t}[aria-label="{label}"]', 90))
    if root is not None:
        for dv in custom:
            if dval := _safe_val(dv.attrs.get("data-value", "")):
                scope = f"{root.tag} " if dv is not root else ""
                out.append((f'{scope}{dv.tag}[data-value="{dval}"] {t}', 96))
                break
    if name not in {"composer", IDENTITY_FIELD} and (text := _safe_val(n.text())) and len(text) <= 24:
        if root is not None:
            out.append((f'{root.tag} {t}:has-text("{text}")', 88))
        if role := _safe_val(a.get("role", "")):
            out.append((f'{t}[role="{role}"]:text-is("{text}")', 80))
    role_val = _safe_val(a.get("role", ""))
    if a.get("contenteditable") == "true" and custom:
        out.append((f'{custom[0].tag} {t}[contenteditable="true"]', 75))
    if a.get("contenteditable") == "true" and role_val:
        out.append((f'{t}[contenteditable="true"][role="{role_val}"]', 70))
    if role_val and root is not None:
        out.append((f'{root.tag} {t}[role="{role_val}"]', 60))
    elif role_val:
        out.append((f'{t}[role="{role_val}"]', 45))
    if t == "a" and "accounts.google.com" in a.get("href", ""):
        out.append(('a[href*="accounts.google.com"]', 70))
    if "-" in t:
        out.append((t, 30))
    if root is not None:
        out.append((f"{root.tag} {t}", 30))
    return out


def is_semantic(selector: str) -> bool:
    if not selector or "\n" in selector or "\r" in selector:
        return False
    low = selector.lower()
    if "[redacted]" in low or "[email]" in low or "[title]" in low:
        return False
    if selector.count('"') % 2 != 0 or re.search(r'([=\(])"[^"]*"([^\]\)\s,])', selector):
        return False
    return not _BAD_SELECTOR_RE.search(selector)


def generate_candidates(name: str, nodes: list[Node]) -> list[Candidate]:
    best: dict[str, Candidate] = {}
    for n in [x for x in nodes if _is_field(name, x)][:8]:
        evidence = {
            k: v for k, v in (
                ("tag", n.tag), ("text", n.text()[:24] if name != "composer" else ""),
                ("aria-label", n.attrs.get("aria-label", "")), ("role", n.attrs.get("role", "")),
                ("data-test-id", n.attrs.get("data-test-id", "")), ("data-value", n.attrs.get("data-value", "")),
            ) if v
        }
        for sel, score in _selectors_for(name, n):
            if is_semantic(sel) and (sel not in best or best[sel].score < score):
                best[sel] = Candidate(sel, score, evidence)
    return list(best.values())


async def _count(page: Any, selector: str) -> int | None:
    try:
        loc = page.locator(selector)
        total = int(await loc.count())
    except Exception:
        return None
    if total <= 0:
        return 0
    if not callable(getattr(loc, "nth", None)):
        return total
    visible = 0
    limit = min(total, 50)
    for idx in range(limit):
        try:
            el = loc.nth(idx)
            is_vis = getattr(el, "is_visible", None)
            if not callable(is_vis):
                return total
            if await is_vis():
                visible += 1
        except Exception:
            continue
    return total if total > limit and visible > 0 else visible


async def build_report(
    page: Any, configured: dict[str, tuple[str, ...]], *, profile: str, url: str = ""
) -> tuple[InspectReport, str]:
    """Inspect a live (or fake) page. Returns (report, sanitized_html). Reads page.content() only."""
    sanitized = sanitize_html(await page.content())
    nodes = parse_tree(sanitized)
    fields: list[FieldReport] = []
    for name in ALL_FIELDS:
        conf: list[dict[str, Any]] = []
        for sel in configured.get(name, ()):
            conf.append({"selector": sel, "matches": await _count(page, sel)})
        cands = generate_candidates(name, nodes)
        for c in cands:
            c.matches = await _count(page, c.selector)
        cands.sort(key=lambda c: (-c.rank(), c.selector))
        matched = any((c["matches"] or 0) > 0 for c in conf)
        fields.append(FieldReport(name, conf, matched, cands[:TOP_N]))
    clean_url = _sanitize_url(url or str(getattr(page, "url", "")), keep_path=True)
    report = InspectReport(profile=profile, url=clean_url, fields=fields)
    report.proposed_toml = render_toml(proposals(report))
    return report, sanitized


def proposals(report: InspectReport) -> dict[str, list[str]]:
    """Fields whose configured selectors all miss, with unique visible live-matching candidates (max 2)."""
    out: dict[str, list[str]] = {}
    for f in report.fields:
        if f.name == IDENTITY_FIELD or f.matched:
            continue
        sels = [
            c.selector
            for c in f.candidates
            if type(c.matches) is int and c.matches == 1 and is_semantic(c.selector)
        ][:2]
        if sels:
            out[f.name] = sels
    return out


def render_toml(props: dict[str, list[str]]) -> str:
    return tomli_w.dumps({"selectors": props}) if props else ""


def render_text(report: InspectReport) -> str:
    lines = [f"profile: {report.profile}", f"url: {report.url}"]
    for f in report.fields:
        lines.append(f"\n[{f.name}] {'OK' if f.matched else 'NO MATCH'}")
        for cfg_sel in f.configured:
            lines.append(f"  configured: {cfg_sel['selector']}  matches={cfg_sel['matches']}")
        for cand in f.candidates:
            ev = ", ".join(f"{k}={v}" for k, v in cand.evidence.items())
            lines.append(f"  candidate : {cand.selector}  score={cand.score} matches={cand.matches}  ({ev})")
    lines.append("\nProposed config:")
    lines.append(report.proposed_toml.rstrip() or "# all configured selectors match; nothing to change")
    if report.dump_path:
        lines.append(f"\nDOM dump: {report.dump_path}")
    if report.config_written:
        lines.append(f"config updated: {report.config_written}")
    return "\n".join(lines)


def _ensure_private_dir(directory: Path) -> None:
    """Create missing directories with 0o700; never chmod pre-existing directories."""
    missing: list[Path] = []
    cur = directory
    while not cur.exists():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    for d in reversed(missing):
        try:
            d.mkdir(mode=0o700)
        except FileExistsError:
            if not d.is_dir():
                raise
            continue
        os.chmod(d, 0o700)


def dump_sanitized_dom(sanitized: str, directory: Path, prefix: str = "gemini-dom") -> Path:
    try:
        _ensure_private_dir(directory)
        stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%S%fZ")
        path = directory / f"{prefix}-{stamp}.html"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(sanitized)
    except OSError as exc:
        raise GemdelegateError(
            "CONFIG_ERROR", f"cannot write DOM dump to {directory}: {exc}", "pass a writable --dump-dom directory"
        ) from exc
    return path


async def dump_page_dom(page: Any, directory: Path, prefix: str = "gemini-dom-failure") -> Path | None:
    """Best-effort sanitized dump; never raises so it cannot mask the original error."""
    try:
        path = dump_sanitized_dom(sanitize_html(await page.content()), directory, prefix)
    except Exception as exc:
        print(f"warning: DOM dump failed: {type(exc).__name__}", file=sys.stderr)
        return None
    print(f"sanitized DOM dump written: {path}", file=sys.stderr)
    return path


def _redact_diagnostic_text(raw: str, *, max_len: int = 80) -> str:
    cleaned = _GOOGLE_ACCOUNT_LABEL_RE.sub("Google Account: [redacted]", raw)
    cleaned = _redact(cleaned)
    cleaned = _LOCALE_ACCOUNT_LABEL_RE.sub(r"\1", cleaned)
    return " ".join(cleaned.split())[:max_len]


def _redact_diagnostic_url(raw_url: str) -> str:
    return _sanitize_url(raw_url, keep_path=True)


def _read_stderr_tail(profile_dir: Path | None, *, max_lines: int = 10, max_bytes: int = 16384) -> list[str]:
    if profile_dir is None:
        return []
    stderr_log = profile_dir / "browser-stderr.log"
    try:
        with stderr_log.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            truncated = size > max_bytes
            fh.seek(max(0, size - max_bytes))
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = chunk.splitlines()
    if truncated and len(lines) > 1:
        lines = lines[1:]
    raw_lines = [ln.strip() for ln in lines if ln.strip()]
    return [_redact_diagnostic_text(ln, max_len=160) for ln in raw_lines[-max_lines:]]


def _sanitize_extra_value(val: Any, *, max_len: int = 160, depth: int = 0) -> tuple[bool, Any]:
    if isinstance(val, str):
        return True, _redact_diagnostic_text(val, max_len=max_len)
    if isinstance(val, (bool, int, float)) or val is None:
        return True, val
    if depth >= 2:
        return False, None
    if isinstance(val, dict):
        cleaned_dict: dict[str, Any] = {}
        for k, v in val.items():
            ok, cv = _sanitize_extra_value(v, max_len=120, depth=depth + 1)
            if ok:
                cleaned_dict[str(k)] = cv
        return True, cleaned_dict
    if isinstance(val, (list, tuple)):
        cleaned_list: list[Any] = []
        for item in val[:20]:
            ok, cv = _sanitize_extra_value(item, max_len=120, depth=depth + 1)
            if ok:
                cleaned_list.append(cv)
        return True, cleaned_list
    return False, None


async def write_failure_diagnostic(
    page: Any,
    *,
    error_code: str,
    error_message: str,
    directory: Path | None = None,
    keep_last: int = 10,
    probe_selectors: dict[str, tuple[str, ...]] | None = None,
    extra: dict[str, Any] | None = None,
    profile_dir: Path | None = None,
    capture_screenshot: bool = True,
) -> Path | None:
    """Write a compact, PII-free, ring-buffered JSON failure snapshot (and optional unredacted PNG); never raises."""
    try:
        target_dir = directory or (state_dir() / "diagnostics")
        _ensure_private_dir(target_dir)
        vis_state = await read_page_visibility_state(page)
        raf_active = await probe_raf_active(page, timeout_ms=300)
        dom_snapshot: dict[str, Any] = {}
        if hasattr(page, "evaluate"):
            with contextlib.suppress(Exception):
                raw_snap = await page.evaluate(
                    """() => {
                        const customTags = [...document.querySelectorAll('*')]
                            .filter(e => e.tagName.includes('-'))
                            .map(e => e.tagName)
                            .filter((v, i, a) => a.indexOf(v) === i)
                            .slice(0, 60);
                        const ia = document.querySelector('input-area-v2 .input-area');
                        const signIn = document.querySelector(
                            'a[href*="ServiceLogin"], a[aria-label*="Sign in"], button[aria-label*="Sign in"]'
                        );
                        const buttons = [...document.querySelectorAll('button')]
                            .filter(b => b.offsetParent !== null)
                            .map(b => ({
                                data_test_id: b.getAttribute('data-test-id') || '',
                                aria_label: b.getAttribute('aria-label') || '',
                                text: (b.innerText || '').trim().slice(0, 40),
                            }))
                            .filter(b => b.data_test_id || b.aria_label || b.text)
                            .slice(0, 30);
                        return {
                            title: document.title || '',
                            viewport: {
                                inner_width: window.innerWidth || 0,
                                inner_height: window.innerHeight || 0,
                                outer_width: window.outerWidth || 0,
                                outer_height: window.outerHeight || 0,
                                dpr: window.devicePixelRatio || 1,
                            },
                            sign_in_link_visible: !!(signIn && signIn.offsetParent !== null),
                            custom_tags: customTags,
                            input_area_class: ia ? String(ia.className || '') : '',
                            visible_buttons: buttons,
                        };
                    }"""
                )
                if isinstance(raw_snap, dict):
                    dom_snapshot = raw_snap
        raw_buttons = dom_snapshot.get("visible_buttons")
        sanitized_buttons: list[dict[str, str]] = []
        if isinstance(raw_buttons, list):
            for btn in raw_buttons[:30]:
                if not isinstance(btn, dict):
                    continue
                sanitized_buttons.append(
                    {
                        "data_test_id": str(btn.get("data_test_id") or "")[:80],
                        "aria_label": _redact_diagnostic_text(str(btn.get("aria_label") or ""), max_len=80),
                        "text": _redact_diagnostic_text(str(btn.get("text") or ""), max_len=40),
                    }
                )
        selector_probes: dict[str, list[dict[str, Any]]] = {}
        if probe_selectors and hasattr(page, "locator"):
            for group, sels in probe_selectors.items():
                group_results: list[dict[str, Any]] = []
                for sel in sels:
                    count = 0
                    visible = False
                    with contextlib.suppress(Exception):
                        loc = page.locator(sel)
                        if hasattr(loc, "count"):
                            count = int(await loc.count())
                        if count > 0 and hasattr(loc, "first") and hasattr(loc.first, "is_visible"):
                            visible = bool(await loc.first.is_visible())
                    group_results.append({"selector": sel, "count": count, "visible": visible})
                selector_probes[group] = group_results
        stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%S%fZ")
        screenshot_path_str = ""
        if capture_screenshot and hasattr(page, "screenshot"):
            png_path = target_dir / f"diag-{stamp}.png"
            with contextlib.suppress(Exception):
                png_bytes = await page.screenshot(full_page=False, timeout=5000)
                if isinstance(png_bytes, (bytes, bytearray)) and png_bytes:
                    png_fd = os.open(png_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(png_fd, "wb") as png_fh:
                        png_fh.write(png_bytes)
                    screenshot_path_str = str(png_path)
        payload: dict[str, Any] = {
            "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
            "error_code": error_code,
            "error_message": _redact_diagnostic_text(error_message, max_len=300),
            "url": _redact_diagnostic_url(str(getattr(page, "url", "") or "")),
            "title": _redact_diagnostic_text(str(dom_snapshot.get("title") or ""), max_len=120),
            "visibility_state": vis_state,
            "raf_active": raf_active,
            "viewport": dom_snapshot.get("viewport") if isinstance(dom_snapshot.get("viewport"), dict) else {},
            "sign_in_link_visible": bool(dom_snapshot.get("sign_in_link_visible", False)),
            "input_area_class": str(dom_snapshot.get("input_area_class") or "")[:160],
            "custom_tags": [str(t)[:60] for t in (dom_snapshot.get("custom_tags") or [])[:60]]
            if isinstance(dom_snapshot.get("custom_tags"), list)
            else [],
            "visible_buttons": sanitized_buttons,
        }
        if selector_probes:
            payload["selector_probes"] = selector_probes
        stderr_tail = _read_stderr_tail(profile_dir)
        if stderr_tail:
            payload["browser_stderr_tail"] = stderr_tail
        if screenshot_path_str:
            payload["screenshot_path"] = screenshot_path_str
        if extra:
            sanitized_extra: dict[str, Any] = {}
            for key, val in extra.items():
                ok, cleaned_val = _sanitize_extra_value(val, max_len=160, depth=0)
                if ok:
                    sanitized_extra[key] = cleaned_val
            if sanitized_extra:
                payload["context"] = sanitized_extra
        path = target_dir / f"diag-{stamp}.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        if keep_last > 0:
            for pattern in ("diag-*.json", "diag-*.png"):
                existing = sorted(target_dir.glob(pattern))
                for stale in existing[:-keep_last]:
                    with contextlib.suppress(OSError):
                        stale.unlink()
    except Exception:
        return None
    print(f"failure diagnostic written: {path}", file=sys.stderr)
    return path


def write_selectors_config(props: dict[str, list[str]], path: Path | None = None) -> Path:
    """Merge proposed selectors (prepended, deduped) into config.toml atomically, keeping other config."""
    target = path or config_path()
    data: dict[str, Any] = {}
    try:
        if target.exists():
            data = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise GemdelegateError("CONFIG_ERROR", f"cannot read {target}: {exc}", f"fix {target}") from exc
    section = data.setdefault("selectors", {})
    if not isinstance(section, dict):
        raise GemdelegateError("CONFIG_ERROR", f"invalid [selectors] table in {target}", f"fix {target}")
    for name, sels in props.items():
        existing = section.get(name, [])
        if not isinstance(existing, list):
            raise GemdelegateError("CONFIG_ERROR", f"invalid selectors.{name} in {target}", f"fix {target}")
        section[name] = [*sels, *(s for s in existing if s not in sels)]
    try:
        Config.model_validate(data)
    except pydantic.ValidationError as exc:
        raise GemdelegateError("CONFIG_ERROR", f"merged config invalid: {exc}", f"fix {target}") from exc
    tmp: str | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".config-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(tomli_w.dumps(data))
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        tmp = None
    except OSError as exc:
        raise GemdelegateError(
            "CONFIG_ERROR", f"cannot write {target}: {exc}", f"ensure {target.parent} is writable"
        ) from exc
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
    return target

"""Shared main-frame DOM snapshots for browser backends."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from ..errors import OperationError
from .models import BrowserSnapshot, SnapshotReference

_SCAN = r"""
(() => {
  const controls = 'a[href],button,input:not([type=hidden]),textarea,select,summary,img,'
                 + '[role],[contenteditable=true]';
  function role(el) {
    const explicit = el.getAttribute('role');
    if (explicit) return explicit;
    switch (el.localName) {
      case 'a': return 'link';
      case 'button': case 'summary': return 'button';
      case 'select': return 'combobox';
      case 'img': return 'img';
      case 'input':
        if (['button','submit','reset'].includes(el.type)) return 'button';
        if (['checkbox','radio'].includes(el.type)) return el.type;
        return 'textbox';
      default: return 'textbox';
    }
  }
  function name(el) {
    const ids = el.getAttribute('aria-labelledby');
    const labelled = ids && ids.split(/\s+/)
      .map(id => document.getElementById(id)?.textContent || '').join(' ');
    const labels = el.labels &&
      Array.from(el.labels, label => label.innerText || label.textContent).join(' ');
    const buttonValue = el.localName === 'input' && role(el) === 'button' && el.value;
    return (labelled || el.getAttribute('aria-label') || labels || el.getAttribute('alt')
      || buttonValue || el.innerText || el.getAttribute('placeholder') || el.getAttribute('title')
      || (role(el) === 'textbox' && el.getAttribute('name')) || '')
      .replace(/\s+/g, ' ').trim().slice(0, 240);
  }
  function selector(el) {
    const path = [];
    for (let node = el; node && node.nodeType === 1; node = node.parentElement) {
      if (node.id) {
        const id = '#' + CSS.escape(node.id);
        if (document.querySelectorAll(id).length === 1) {
          path.unshift(id); break;
        }
      }
      let n = 1;
      for (let sibling = node.previousElementSibling; sibling;
           sibling = sibling.previousElementSibling) {
        if (sibling.localName === node.localName) n++;
      }
      path.unshift(CSS.escape(node.localName) + ':nth-of-type(' + n + ')');
    }
    return path.join(' > ');
  }
  const locators = [...document.querySelectorAll(controls)].filter(el =>
    el.getClientRects().length && getComputedStyle(el).visibility === 'visible'
      && !el.closest('[aria-hidden=true],[inert]')).map(el => ({
        selector: selector(el), role: role(el), name: name(el), url: el.getAttribute('href') || ''
      }));
  return { locators, document: [location.href, performance.timeOrigin] };
})()
"""


class DOMHandle:
    """Resolve presentation references to current controls before sending input."""

    snapshot_world = "isolated"

    def __init__(self) -> None:
        self._handle_id = uuid4().hex
        self._snapshot_id: str | None = None
        self._document: Any = None
        self._controls: dict[SnapshotReference, dict[str, str]] = {}

    async def evaluate_json(self, expression: str, *, world: str = "isolated") -> Any:
        raise NotImplementedError

    def invalidate_snapshot(self) -> None:
        self._snapshot_id = None
        self._controls.clear()

    async def _scan(self) -> tuple[object, list[dict[str, str]]]:
        result = await self.evaluate_json(_SCAN, world=self.snapshot_world)
        if not isinstance(result, dict) or not isinstance(result.get("locators"), list):
            raise OperationError(
                "BROWSER_SNAPSHOT_FAILED", "Cannot inspect the current page"
            )
        return result["document"], result["locators"]

    async def snapshot(self) -> BrowserSnapshot:
        document, controls = await self._scan()
        snapshot_id = uuid4().hex
        self._snapshot_id, self._document = snapshot_id, document
        self._controls.clear()
        lines = []
        for index, item in enumerate(controls, 1):
            ref = SnapshotReference(self._handle_id, snapshot_id, "main", f"e{index}")
            self._controls[ref] = item
            lines.append(
                f"{item['role']} {json.dumps(item['name'], ensure_ascii=False)} [ref={ref.ref}]"
            )
            if item["role"] == "link" and item["url"]:
                lines.append(f"  /url: {json.dumps(item['url'], ensure_ascii=False)}")
        return BrowserSnapshot("\n".join(lines), snapshot_id, tuple(self._controls))

    async def selector(self, reference: SnapshotReference) -> str:
        item = self._controls.get(reference)
        if item is None or reference.snapshot_id != self._snapshot_id:
            raise OperationError(
                "STALE_REFERENCE", "Take a fresh snapshot before acting"
            )
        document, controls = await self._scan()
        if document != self._document or item not in controls:
            self.invalidate_snapshot()
            raise OperationError("STALE_REFERENCE", "The referenced control changed")
        self.invalidate_snapshot()
        return item["selector"]


def proxy_parts(value: str) -> tuple[str, str | None, str | None]:
    """Validate an explicitly configured proxy without echoing user information."""
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https", "socks5"}
            or not parsed.hostname
            or parsed.port is None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        if any(character.isspace() for character in host):
            raise ValueError
    except ValueError:
        raise OperationError(
            "INVALID_INPUT", "Expected an HTTP, HTTPS, or SOCKS5 proxy URL"
        ) from None
    return f"{parsed.scheme}://{host}:{parsed.port}", parsed.username, parsed.password


def require_profile(profile: str | None) -> Path:
    if profile is None:
        raise OperationError("INVALID_INPUT", "A dedicated browser profile is required")
    path = Path(profile).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path

"""Decoder for the turbo-stream v2 payload React Router embeds in diy.com pages.

Mirrors React Router's `vendor/turbo-stream-v2/unflatten.ts` and `turbo-stream.ts`: line 1 is a
flat JSON array of values (element 0 is the root), later `P<id>:` / `E<id>:` lines settle promises.
Decoding is iterative, so deep payloads cannot exhaust the Python stack.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

HOLE = -1
NAN = -2
NEGATIVE_INFINITY = -3
NEGATIVE_ZERO = -4
NULL = -5
POSITIVE_INFINITY = -6
UNDEFINED = -7

_SENTINELS: dict[int, Callable[[], Any]] = {
    NAN: lambda: float("nan"),
    NEGATIVE_INFINITY: lambda: float("-inf"),
    NEGATIVE_ZERO: lambda: Decimal("-0"),
    NULL: lambda: None,
    POSITIVE_INFINITY: lambda: float("inf"),
    UNDEFINED: lambda: None,
}

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_KEY = re.compile(r"_(\d+)")
_DEFERRED_LINE = re.compile(r"([PE])(\d+):(.*)", re.DOTALL)
_ENQUEUE = re.compile(r"\benqueue\(\s*(?=\")")
_STRING_LITERAL = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"\s*\)', re.DOTALL)

_MISSING: Any = object()
_IN_PROGRESS: Any = object()

Setter = Callable[[Any], None]


class TurboStreamError(ValueError):
    """Malformed turbo-stream input (also used as the decoded value of an `E` entry)."""


@dataclass(frozen=True)
class Pending:
    """A promise whose value was not delivered in the stream."""

    index: int


def _load_json(text: str) -> Any:
    def reject_constant(name: str) -> Any:
        raise TurboStreamError(f"invalid JSON constant {name}")

    try:
        return json.loads(text, parse_float=Decimal, parse_constant=reject_constant)
    except (ValueError, RecursionError) as exc:
        if isinstance(exc, TurboStreamError):
            raise
        raise TurboStreamError(f"invalid JSON: {exc}") from exc


def _is_index(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _append_chunk(values: list[Any], parsed: Any) -> Any:
    """Add a parsed line to the value table; return the index (or sentinel) of its root."""
    if _is_index(parsed):
        return parsed
    if not isinstance(parsed, list) or not parsed:
        raise TurboStreamError("expected a non-empty array or an index")
    start = len(values)
    values.extend(parsed)
    return start


def _item_setter(container: Any, key: Any) -> Setter:
    def put(value: Any) -> None:
        container[key] = value

    return put


def _assign_pairs(
    target: dict[Any, Any], pair: list[Any], require_str_key: bool
) -> Callable[[], None]:
    def run() -> None:
        key, value = pair
        if require_str_key and not isinstance(key, str):
            raise TurboStreamError(f"object key must be a string, got {type(key).__name__}")
        try:
            target[key] = value
        except TypeError as exc:
            raise TurboStreamError(f"unhashable map key: {exc}") from exc

    return run


def _date(raw: Any) -> datetime | None:
    try:
        if _is_index(raw):
            return _EPOCH + timedelta(milliseconds=raw)
        if isinstance(raw, Decimal):
            return _EPOCH + timedelta(microseconds=int(raw * 1000))
        if raw == "invalid":
            return None
        if isinstance(raw, str):
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC)
    except (OverflowError, ValueError, InvalidOperation) as exc:
        raise TurboStreamError(f"invalid date {raw!r}") from exc
    raise TurboStreamError(f"invalid date {raw!r}")


def _string(raw: Any, tag: str) -> str:
    if not isinstance(raw, str):
        raise TurboStreamError(f"{tag} value must be a string")
    return raw


def _bigint(raw: Any) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise TurboStreamError(f"invalid bigint {raw!r}") from exc


class _Decoder:
    def __init__(self, values: list[Any], resolutions: dict[int, Any]) -> None:
        self.values = values
        self.resolutions = resolutions
        self.hydrated: list[Any] = [_MISSING] * len(values)
        self.stack: list[tuple[Any, Setter]] = []
        self.post_run: list[Callable[[], None]] = []

    def _check_index(self, index: Any) -> int:
        if not _is_index(index) or index < 0 or index >= len(self.values):
            raise TurboStreamError(f"invalid index {index!r}")
        return int(index)

    def _caching(self, index: int, put: Setter) -> Setter:
        def store(value: Any) -> None:
            self.hydrated[index] = value
            put(value)

        return store

    def _push_object(self, target: dict[Any, Any], encoded: Any, require_str_key: bool) -> None:
        if not isinstance(encoded, dict):
            raise TurboStreamError("object entry must be a JSON object")
        for key in reversed(list(encoded)):
            match = _KEY.fullmatch(key)
            if match is None:
                raise TurboStreamError(f"bad object key {key!r}")
            pair: list[Any] = [None, None]
            self.stack.append((encoded[key], _item_setter(pair, 1)))
            self.stack.append((int(match.group(1)), _item_setter(pair, 0)))
            self.post_run.append(_assign_pairs(target, pair, require_str_key))

    def _typed(self, index: int, entry: list[Any], put: Setter) -> None:
        tag = entry[0]
        arg = entry[1] if len(entry) > 1 else None
        hydrated = self.hydrated
        if tag == "D":
            hydrated[index] = _date(arg)
        elif tag == "U" or tag == "Y" or tag == "R":
            hydrated[index] = _string(arg, tag)
        elif tag == "B":
            hydrated[index] = _bigint(arg)
        elif tag == "E":
            hydrated[index] = TurboStreamError("" if arg is None else str(arg))
        elif tag == "S":
            items: list[Any] = [None] * (len(entry) - 1)
            hydrated[index] = items
            for position in range(len(entry) - 1, 0, -1):
                self.stack.append((entry[position], _item_setter(items, position - 1)))
        elif tag == "M":
            mapping: dict[Any, Any] = {}
            hydrated[index] = mapping
            for position in range(len(entry) - 2, 0, -2):
                pair: list[Any] = [None, None]
                self.stack.append((entry[position + 1], _item_setter(pair, 1)))
                self.stack.append((entry[position], _item_setter(pair, 0)))
                self.post_run.append(_assign_pairs(mapping, pair, require_str_key=False))
        elif tag == "N":
            null_object: dict[Any, Any] = {}
            hydrated[index] = null_object
            self._push_object(null_object, arg, require_str_key=True)
        elif tag == "P":
            target = self._check_index(arg)
            if hydrated[target] is not _MISSING and hydrated[target] is not _IN_PROGRESS:
                hydrated[index] = hydrated[target]
            elif target in self.resolutions:
                hydrated[index] = _IN_PROGRESS
                self.stack.append((self.resolutions[target], self._caching(index, put)))
                return
            else:
                hydrated[index] = Pending(target)
        elif tag == "Z":
            target = self._check_index(arg)
            hydrated[index] = _IN_PROGRESS
            self.stack.append((target, self._caching(index, put)))
            return
        else:
            raise TurboStreamError(f"unknown type {tag!r}")
        put(hydrated[index])

    def run(self, root: Any) -> Any:
        result: list[Any] = [None]
        self.stack.append((root, _item_setter(result, 0)))
        values, hydrated, stack = self.values, self.hydrated, self.stack
        while stack:
            index, put = stack.pop()
            if _is_index(index) and index in _SENTINELS:
                put(_SENTINELS[index]())
                continue
            index = self._check_index(index)
            cached = hydrated[index]
            if cached is _IN_PROGRESS:
                raise TurboStreamError(f"reference cycle through index {index}")
            if cached is not _MISSING:
                put(cached)
                continue
            entry = values[index]
            if isinstance(entry, list):
                if entry and isinstance(entry[0], str):
                    self._typed(index, entry, put)
                    continue
                array: list[Any] = [None] * len(entry)
                hydrated[index] = array
                for position, item in enumerate(entry):
                    if not (_is_index(item) and item == HOLE):
                        stack.append((item, _item_setter(array, position)))
                put(array)
            elif isinstance(entry, dict):
                obj: dict[str, Any] = {}
                hydrated[index] = obj
                self._push_object(obj, entry, require_str_key=True)
                put(obj)
            else:
                hydrated[index] = entry
                put(entry)
        while self.post_run:
            self.post_run.pop()()
        return result[0]


def _promise_ids(values: list[Any]) -> set[Any]:
    return {
        v[1]
        for v in values
        if isinstance(v, list) and len(v) > 1 and v[0] == "P" and _is_index(v[1])
    }


def decode(lines: list[str]) -> Any:
    """Decode a turbo-stream already split into lines (empty lines ignored)."""
    lines = [line for line in lines if line]
    if not lines:
        raise TurboStreamError("empty stream")
    values: list[Any] = []
    root = _append_chunk(values, _load_json(lines[0]))
    resolutions: dict[int, Any] = {}
    for line in lines[1:]:
        match = _DEFERRED_LINE.fullmatch(line)
        if match is None:
            raise TurboStreamError(f"unexpected line {line[:40]!r}")
        deferred_id = int(match.group(2))
        target = _append_chunk(values, _load_json(match.group(3)))
        resolutions.setdefault(deferred_id, target)
    unknown = set(resolutions) - _promise_ids(values)
    if unknown:
        raise TurboStreamError(f"deferred ids {sorted(unknown)} not found in stream")
    return _Decoder(values, resolutions).run(root)


def extract_router_state(html: bytes | str) -> Any | None:
    """Decode the React Router state from the page's `streamController.enqueue("…")` calls."""
    text = html.decode("utf-8", errors="replace") if isinstance(html, bytes) else html
    chunks: list[str] = []
    for call in _ENQUEUE.finditer(text):
        literal = _STRING_LITERAL.match(text, call.end())
        if literal is None:
            raise TurboStreamError("unterminated enqueue string literal")
        chunk = _load_json(literal.group(0).rstrip()[:-1])
        if not isinstance(chunk, str):
            raise TurboStreamError("enqueue argument is not a string")
        chunks.append(chunk)
    if not chunks:
        return None
    return decode("".join(chunks).split("\n"))


def pdp_attributes(state: Any) -> dict[str, Any] | None:
    """`loaderData["routes/pdp"].product.attributes` when present and a dict."""
    node = state
    for key in ("loaderData", "routes/pdp", "product", "attributes"):
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node if isinstance(node, dict) else None


def plp_paging(state: Any) -> dict[str, Any] | None:
    """`loaderData["routes/plp"].lister.meta.paging` when present and a dict."""
    node = state
    for key in ("loaderData", "routes/plp", "lister", "meta", "paging"):
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node if isinstance(node, dict) else None

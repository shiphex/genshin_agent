"""Small shared helpers for deterministic, traceable role dialogue artifacts."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Iterable

from . import SCHEMA_VERSION

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RAW_ROOT = PROJECT_ROOT / "data/raw/genshin_wiki_data_20260605_261106"
OUTPUT_ROOT = PROJECT_ROOT / "roleplay/outputs"
FAMILIES = ("archon-quests", "character-quests", "event-quests")


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stable_id(kind: str, *parts: object) -> str:
    digest = hashlib.sha256(canonical_json(parts).encode("utf-8")).hexdigest()[:24]
    return f"{kind}_{digest}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def make_source(page: dict, start: int, end: int, rule: str) -> dict:
    keys = ("page_id", "page_title", "raw_file", "json_pointer", "wikitext_sha256", "revision_id")
    return {**{key: page.get(key) for key in keys}, "span": [start, end], "display_rule": rule}


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    with Path(path).open(encoding="utf-8") as stream:
        for index, line in enumerate(stream, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f"{path}:{index}: expected JSON object")
            rows.append(row)
    return rows


def write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    with Path(path).open("w", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(canonical_json(row) + "\n")


def write_json(path: Path, value: object) -> None:
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def resolve_pointer(value: object, pointer: str) -> object:
    if not isinstance(pointer, str) or (pointer and not pointer.startswith("/")):
        raise ValueError("invalid JSON Pointer")
    for segment in pointer.split("/")[1:]:
        key = segment.replace("~1", "/").replace("~0", "~")
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


def safe_relative(root: Path, name: str) -> Path:
    if not isinstance(name, str) or not name or Path(name).is_absolute():
        raise ValueError("expected nonempty relative path")
    root = Path(root).resolve()
    path = (root / name).resolve()
    if not path.is_relative_to(root) or path == root:
        raise ValueError(f"path outside root: {name}")
    return path


def allocate_output(root: Path, requested: Path | None = None, *, protected: tuple[Path, ...] = ()) -> Path:
    """Reserve a fresh directory; never place generated artifacts inside input data."""
    root = Path(root).resolve()
    path = Path(requested).resolve() if requested is not None else root
    for source in protected:
        source = Path(source).resolve()
        if path == source or path.is_relative_to(source) or source.is_relative_to(path):
            raise ValueError(f"output overlaps protected input: {source}")
    if requested is None:
        root.mkdir(parents=True, exist_ok=True)
        for number in range(1, 1000000):
            candidate = root / f"r{number:03d}"
            try:
                candidate.mkdir()
                return candidate
            except FileExistsError:
                continue
        raise ValueError("output run numbers exhausted")
    path.mkdir(parents=True, exist_ok=False)
    return path

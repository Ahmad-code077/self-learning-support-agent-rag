"""Load your own documents into the vector store: markdown/text files or JSONL rows."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any

MAX_CHUNK_CHARS = 1600
_HEADING = re.compile(r"(?m)^(#{1,3})\s+(.+)$")


def chunk_markdown(text: str, max_chars: int = MAX_CHUNK_CHARS) -> list[tuple[str | None, str]]:
    """Split on headings, then on paragraphs when a section is too long."""
    sections: list[tuple[str | None, str]] = []
    matches = list(_HEADING.finditer(text))
    if not matches:
        sections.append((None, text))
    else:
        if matches[0].start() > 0:
            sections.append((None, text[: matches[0].start()]))
        for i, m in enumerate(matches):
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            sections.append((m.group(2).strip(), text[m.end() : end]))

    chunks: list[tuple[str | None, str]] = []
    for title, body in sections:
        body = body.strip()
        if not body:
            continue
        buf = ""
        for para in re.split(r"\n\s*\n", body):
            if buf and len(buf) + len(para) > max_chars:
                chunks.append((title, buf.strip()))
                buf = ""
            buf += para + "\n\n"
        if buf.strip():
            chunks.append((title, buf.strip()))
    return chunks


def load_documents(path: Path, source: str, category: str | None) -> list[dict[str, Any]]:
    files = sorted(p for p in ([path] if path.is_file() else path.rglob("*")) if p.is_file())
    rows: list[dict[str, Any]] = []
    for file in files:
        if file.suffix == ".jsonl":
            for line in file.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    item = json.loads(line)
                    rows.append(
                        {
                            "source": source,
                            "title": item.get("title"),
                            "category": item.get("category", category),
                            "content": item["content"],
                            "metadata": item.get("metadata") or {},
                        }
                    )
        elif file.suffix in {".md", ".txt"}:
            for title, content in chunk_markdown(file.read_text(encoding="utf-8")):
                rows.append(
                    {
                        "source": source,
                        "title": title or file.stem,
                        "category": category,
                        "content": content,
                        "metadata": {"file": file.name},
                    }
                )
    return rows


def load_product_specs(path: Path) -> list[dict[str, Any]]:
    """CSV with columns: sku, name, inner_length_in, inner_width_in, inner_depth_in, notes."""
    with path.open(newline="", encoding="utf-8") as fh:
        return [
            {
                "sku": row["sku"].strip(),
                "name": row["name"].strip(),
                "inner_length_in": float(row["inner_length_in"]),
                "inner_width_in": float(row["inner_width_in"]),
                "inner_depth_in": float(row["inner_depth_in"]),
                "notes": (row.get("notes") or "").strip() or None,
            }
            for row in csv.DictReader(fh)
        ]

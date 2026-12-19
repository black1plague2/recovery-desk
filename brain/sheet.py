"""Loads the aftercare sheet (design/aftercare_sheet.md) into topics T01 to T18."""
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

SHEET_PATH = Path(__file__).resolve().parent.parent / "design" / "aftercare_sheet.md"


@dataclass(frozen=True)
class Topic:
    id: str
    title: str
    en: str
    hi: str


def parse_sheet(text: str) -> dict[str, Topic]:
    topics: dict[str, Topic] = {}
    current = None
    for line in text.splitlines():
        m = re.match(r"^## (T\d\d) (.+)$", line)
        if m:
            current = {"id": m.group(1), "title": m.group(2).strip()}
            continue
        if line.startswith("## "):
            current = None
            continue
        if current is not None:
            if line.startswith("- EN:"):
                current["en"] = line[5:].strip()
            elif line.startswith("- HI:"):
                current["hi"] = line[5:].strip()
                topics[current["id"]] = Topic(**current)
    return topics


@lru_cache(maxsize=1)
def load_sheet(path: Path = SHEET_PATH) -> dict[str, Topic]:
    return parse_sheet(Path(path).read_text(encoding="utf-8"))


def topic_ids() -> frozenset[str]:
    return frozenset(load_sheet())

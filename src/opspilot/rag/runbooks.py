"""Runbook retrieval.

Runbooks are short markdown files, split by "## " heading into sections. Retrieval is
BM25 over those sections, implemented here to keep the worker image small. For a few
dozen runbooks with distinctive vocabulary this is fast and accurate enough (see the
runbook hit rate in evals/). Swapping in vector search later only means replacing `search`.
"""

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

RUNBOOK_DIR = Path(__file__).resolve().parents[3] / "runbooks"
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "and", "or", "of", "to", "in", "is", "for", "on", "with", "it", "be", "if", "this", "that"}


def tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOP]


@dataclass
class Chunk:
    runbook: str
    title: str
    text: str


def load_chunks(root: Path = RUNBOOK_DIR) -> list[Chunk]:
    chunks: list[Chunk] = []
    for f in sorted(root.glob("*.md")):
        content = f.read_text()
        doc_title = content.splitlines()[0].lstrip("# ").strip() if content else f.stem
        for section in re.split(r"\n(?=## )", content):
            heading = section.splitlines()[0].lstrip("# ").strip()
            chunks.append(Chunk(f.stem, f"{doc_title} / {heading}", section.strip()))
    return chunks


class BM25Index:
    def __init__(self, chunks: list[Chunk], k1: float = 1.5, b: float = 0.75):
        self.chunks = chunks
        self.k1, self.b = k1, b
        # Title words are repeated so a heading match counts more than a passing mention.
        self.docs = [tokenize(c.title) * 3 + tokenize(c.text) for c in chunks]
        self.tf = [Counter(d) for d in self.docs]
        self.avgdl = sum(map(len, self.docs)) / max(len(self.docs), 1)
        df: Counter[str] = Counter()
        for d in self.docs:
            df.update(set(d))
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def search(self, query: str, k: int = 3) -> list[tuple[Chunk, float]]:
        q = tokenize(query)
        scores = []
        for i, tf in enumerate(self.tf):
            dl = len(self.docs[i])
            s = 0.0
            for t in q:
                if t not in tf:
                    continue
                f = tf[t]
                s += self.idf[t] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * dl / self.avgdl))
            if s > 0:
                scores.append((self.chunks[i], s))
        scores.sort(key=lambda x: x[1], reverse=True)
        return scores[:k]


_INDEX: BM25Index | None = None


def get_index() -> BM25Index:
    global _INDEX
    if _INDEX is None:
        _INDEX = BM25Index(load_chunks())
    return _INDEX

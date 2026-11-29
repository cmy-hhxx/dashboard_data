"""Pure-stdlib helpers, question normalization, cluster path parsing, and TaxonomyMap."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

SEV_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3, "P4": 4}
Q_CUTS = (
    "\n\n--- ---\n",
    "\n--- ---\n",
    "# Content of attachments and URLs",
    "# Attachments and URLs",
    "# Content of attachments",
)
URL_ONLY_RE = re.compile(r"^\s*https?://\S+\s*$", re.I)
_DROP_RE = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_ISO_DAY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_ISO_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
_SPACE_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})$")


def clean(val: Any) -> str:
    """Coerce to str and drop isolated UTF-16 surrogates occasionally present in upstream text."""
    if val is None:
        return ""
    s = val if isinstance(val, str) else str(val)
    if any("\ud800" <= ch <= "\udfff" for ch in s):
        return s.encode("utf-8", "ignore").decode("utf-8")
    return s


def iso_time(val: Any) -> str:
    """Normalize timestamp-like value into an ISO-8601 string."""
    if hasattr(val, "isoformat"):
        return val.isoformat().replace("+00:00", "Z")
    s = clean(val).strip()
    if not s:
        return ""
    if _ISO_TS_RE.match(s):
        return s
    m = _SPACE_TS_RE.match(s)
    return f"{m.group(1)}T{m.group(2)}+08:00" if m else ""


def request_day(val: Any) -> str:
    """Extract YYYY-MM-DD prefix from a timestamp/date value."""
    if hasattr(val, "strftime") and not hasattr(val, "hour"):
        return val.strftime("%Y-%m-%d")
    t = iso_time(val)
    m = _ISO_DAY_RE.match(t)
    if m:
        return m.group(1)
    m2 = _ISO_DAY_RE.match(clean(val).strip())
    return m2.group(1) if m2 else ""


def norm_question(q: Any) -> str:
    """Normalize question text for duplicate-question collapsing (NFKC + lowercase + CJK/alnum)."""
    s = unicodedata.normalize("NFKC", clean(q)).strip().lower()
    return _DROP_RE.sub("", s)


def split_question(raw: Any) -> tuple[str, str]:
    """Strip injected attachment/URL instruction footer from raw question text."""
    q = clean(raw)
    cut = min((q.find(marker) for marker in Q_CUTS if q.find(marker) > 0), default=-1)
    if cut <= 0:
        return q, ""
    head = q[:cut].strip()
    return (head, q) if head else (q, "")


def stable_hash(seed: Any, key: Any) -> str:
    """Deterministic ordering hash matching legacy `md5(f'{seed}\\x1f{key}')`."""
    return hashlib.md5(f"{seed}\x1f{key}".encode("utf-8")).hexdigest()


def round_bucket(n: Any) -> str:
    """Bucket session turn count into '1', '2-3', '4-10', '11+'."""
    try:
        cnt = int(n or 0)
    except (TypeError, ValueError):
        cnt = 0
    if cnt <= 1:
        return "1"
    if cnt <= 3:
        return "2-3"
    if cnt <= 10:
        return "4-10"
    return "11+"


def parse_cluster_path(code: Any) -> tuple[str, str, str, str] | None:
    """Parse L3 (`S1.M2.3`) or L4 (`S1.M2.3.1`) cluster code into `(l1, l2, l3, full_code)`."""
    full = clean(code).strip()
    if not full:
        return None
    parts = full.split(".")
    if len(parts) < 3:
        return None
    l1, l2_raw = parts[0].strip(), parts[1].strip()
    if not l1.startswith("S") or not l2_raw.startswith("M") or not parts[2].strip():
        return None
    l3 = ".".join(p.strip() for p in parts[:3])
    return l1, l2_raw, l3, full


@dataclass
class TaxonomyMap:
    """Read-only cluster node names loaded from PG `cluster_trees`/`cluster_nodes`."""

    l1: dict[str, str] = field(default_factory=dict)
    l2: dict[str, str] = field(default_factory=dict)
    leaf: dict[str, str] = field(default_factory=dict)

    def stage_name(self, stage: str) -> str:
        return self.l1.get(stage) or (stage or "NA")

    def mech_name(self, mech: str) -> str:
        if not mech:
            return "NA"
        if mech in self.l2:
            return self.l2[mech]
        short = mech.split(".")[-1] if "." in mech else mech
        return self.l2.get(short) or mech

    def leaf_name(self, code: str) -> str:
        if not code:
            return ""
        if code in self.leaf:
            return self.leaf[code]
        parsed = parse_cluster_path(code)
        if parsed:
            return self.leaf.get(parsed[2], "")
        return ""

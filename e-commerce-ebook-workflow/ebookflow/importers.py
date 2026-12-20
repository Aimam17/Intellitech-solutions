"""Parsers for files people upload: trend exports and marketplace royalty reports.

Only files the studio is authorized to use: exports from its own Google Trends / Pinterest Trends sessions, its own
KDP and Shopify reports, and data it has licensed. Nothing here fetches marketplace pages.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
      "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}


class ImportProblem(Exception):
    pass


# ---------------------------------------------------------------------------------------------- tables
def read_table(data: bytes, ext: str) -> dict[str, list[dict]]:
    """Return {sheet name: rows as dicts}. CSV/TSV have one sheet called 'data'."""
    if ext == ".xlsx":
        return read_xlsx(data)
    text = data.decode("utf-8-sig", "replace")
    lines = text.splitlines()
    # Google Trends exports start with a category line and a blank line before the header.
    while lines and ("," not in lines[0] and "\t" not in lines[0]):
        lines.pop(0)
    while lines and not lines[0].strip():
        lines.pop(0)
    delim = "\t" if ext == ".tsv" or (lines and lines[0].count("\t") > lines[0].count(",")) else ","
    return {"data": list(csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delim))}


def _col_index(ref: str) -> int:
    letters = re.match(r"[A-Z]+", ref).group(0)
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def read_xlsx(data: bytes) -> dict[str, list[dict]]:
    """Minimal reader for values in .xlsx sheets (no formulas evaluated; cached values are used)."""
    out: dict[str, list[dict]] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ElementTree.fromstring(z.read("xl/sharedStrings.xml"))  # noqa: S314 - zip member, no entities
            for si in root.findall("m:si", NS):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{NS['m']}}}t")))
        wb = ElementTree.fromstring(z.read("xl/workbook.xml"))  # noqa: S314
        rels = ElementTree.fromstring(z.read("xl/_rels/workbook.xml.rels"))  # noqa: S314
        targets = {r.get("Id"): r.get("Target") for r in rels}
        for sheet in wb.find("m:sheets", NS):
            target = targets[sheet.get(f"{{{NS['r']}}}id")].lstrip("/")
            path = target if target.startswith("xl/") else f"xl/{target}"
            root = ElementTree.fromstring(z.read(path))  # noqa: S314
            rows = []
            for row in root.iter(f"{{{NS['m']}}}row"):
                values: dict[int, str] = {}
                for cell in row.findall("m:c", NS):
                    v = cell.find("m:v", NS)
                    t = cell.get("t")
                    if t == "s" and v is not None:
                        val = shared[int(v.text)]
                    elif t == "inlineStr":
                        val = "".join(x.text or "" for x in cell.iter(f"{{{NS['m']}}}t"))
                    else:
                        val = v.text if v is not None else ""
                    values[_col_index(cell.get("r"))] = val or ""
                if values:
                    rows.append([values.get(i, "") for i in range(max(values) + 1)])
            header_at = next((i for i, r in enumerate(rows) if sum(1 for c in r if c) >= 3), None)
            if header_at is None:
                continue
            header = [h.strip() for h in rows[header_at]]
            out[sheet.get("name")] = [dict(zip(header, r + [""] * (len(header) - len(r)), strict=False))
                                      for r in rows[header_at + 1:] if any(str(c).strip() for c in r)]
    return out


def to_decimal(v) -> Decimal:
    s = str(v or "").replace(",", "").replace("$", "").replace("£", "").replace("€", "").strip()
    if s in ("", "-", "N/A"):
        return Decimal(0)
    try:
        return Decimal(s)
    except InvalidOperation:
        return Decimal(0)


def to_date(v) -> date | None:
    s = str(v or "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", s):  # Excel serial date
        from datetime import timedelta

        return date(1899, 12, 30) + timedelta(days=int(float(s)))
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y-%m", "%b %Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:10] if fmt != "%b %Y" else s, fmt).date()
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------------------------- trends
@dataclass
class Signal:
    topic: str
    metric: str
    value: float
    period: str | None


METRICS = {"interest", "growth", "competition", "units", "revenue", "rating", "season", "profitability"}


def parse_trends(sheets: dict[str, list[dict]]) -> list[Signal]:
    """Two layouts:
    - long:   topic, metric, value[, period]        (any source, one signal per row)
    - series: Week|Month|Day|Date, <topic 1>, <topic 2>, ...   (Google Trends / Pinterest Trends exports)
      → interest = mean of the last 4 points; growth = % change of the last 4 points against the 4 before."""
    signals: list[Signal] = []
    for rows in sheets.values():
        if not rows:
            continue
        cols = {c.strip().lower(): c for c in rows[0]}
        if {"topic", "metric", "value"} <= set(cols):
            for r in rows:
                metric = str(r[cols["metric"]]).strip().lower()
                if metric not in METRICS:
                    raise ImportProblem(f"unknown metric {metric!r}; use one of {sorted(METRICS)}")
                signals.append(Signal(str(r[cols["topic"]]).strip().lower()[:200], metric,
                                      float(to_decimal(r[cols["value"]])), r.get(cols.get("period", ""), None) or None))
            continue
        first = next(iter(rows[0]))
        if first.strip().lower() in ("week", "month", "day", "date"):
            for col in list(rows[0])[1:]:
                topic = re.sub(r":\s*\(.*\)$", "", col).strip().lower()
                series = [float(to_decimal(str(r[col]).replace("<1", "0"))) for r in rows]
                if not series:
                    continue
                last = series[-4:]
                prev = series[-8:-4] or series[:1]
                interest = sum(last) / len(last)
                base = sum(prev) / len(prev)
                growth = ((interest - base) / base * 100) if base else 0.0
                period = str(rows[-1][first])
                signals += [Signal(topic, "interest", round(interest, 2), period),
                            Signal(topic, "growth", round(growth, 2), period)]
            continue
        raise ImportProblem("unrecognised layout: use topic,metric,value[,period] or a Week/Month time series export")
    return signals


# ---------------------------------------------------------------------------------------------- royalties
@dataclass
class RoyaltyRow:
    day: date
    asin_or_isbn: str
    title: str
    marketplace: str
    format: str
    units: int
    list_price: Decimal
    royalty: Decimal
    currency: str


def _pick(cols: dict[str, str], *names: str) -> str | None:
    """First column matching a name exactly, else the first that starts with it."""
    for n in names:
        if n in cols:
            return cols[n]
        for low, original in cols.items():
            if low.startswith(n):
                return original
    return None


def parse_kdp_royalties(sheets: dict[str, list[dict]], period_default: date) -> list[RoyaltyRow]:
    """KDP royalty reports (eBook / Paperback / Hardcover sheets, or a CSV export). Columns are matched by name so
    small changes to KDP's layout do not break the import; unknown layouts fail loudly."""
    out: list[RoyaltyRow] = []
    for name, rows in sheets.items():
        if not rows:
            continue
        cols = {c.strip().lower(): c for c in rows[0]}
        asin = _pick(cols, "asin/isbn", "asin", "isbn")
        units = _pick(cols, "net units sold", "units sold", "net units")
        royalty = _pick(cols, "royalty")
        if not (asin and units and royalty):
            continue  # summary sheets, KENP sheets
        price = _pick(cols, "avg. list price", "list price", "avg. offer price")
        day_col = _pick(cols, "royalty date", "date", "order date")
        fmt = "paperback" if "paperback" in name.lower() else "hardcover" if "hardcover" in name.lower() else "ebook"
        for r in rows:
            key = str(r.get(asin, "")).strip()
            if not key:
                continue
            out.append(RoyaltyRow(day=to_date(r.get(day_col)) or period_default, asin_or_isbn=key,
                                  title=str(r.get(_pick(cols, "title") or "", ""))[:300],
                                  marketplace=str(r.get(_pick(cols, "marketplace") or "", "")),
                                  format=fmt, units=int(to_decimal(r.get(units))), list_price=to_decimal(r.get(price)),
                                  royalty=to_decimal(r.get(royalty)),
                                  currency=str(r.get(_pick(cols, "currency") or "", "USD")) or "USD"))
    if not out:
        raise ImportProblem("no royalty rows found (need ASIN/ISBN, units sold and royalty columns)")
    return out

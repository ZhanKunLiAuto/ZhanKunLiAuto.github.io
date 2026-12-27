#!/usr/bin/env python3
"""Fetch/parse Google Scholar metrics and update site data & HTML."""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import re
import sys
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse
from zoneinfo import ZoneInfo
from bs4 import BeautifulSoup

USER_ID = "1J061HIAAAAJ"
DEFAULT_URL = f"https://scholar.google.com/citations?user={USER_ID}&hl=en&pagesize=100"
ROOT = Path(__file__).resolve().parent.parent
PUBS_PATH = ROOT / "data" / "publications.json"
SOURCES_DIR = ROOT / "data" / "sources"
SHANGHAI = ZoneInfo("Asia/Shanghai")
MONTH_SHORT = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MONTH_FULL = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]


def extract_article_id(url: str) -> str:
    qs = parse_qs(urlparse(url).query)
    vals = qs.get("citation_for_view", [])
    if len(vals) != 1 or not vals[0].startswith(f"{USER_ID}:"):
        raise ValueError(f"Invalid scholarUrl: {url!r}")
    aid = vals[0].split(":", 1)[1].strip()
    if not aid:
        raise ValueError(f"Empty article ID in {url!r}")
    return aid


def parse_int(text: str, allow_star: bool = False) -> int:
    s = text.strip()
    if allow_star and s.endswith("*"):
        s = s[:-1].strip()
    if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)", s):
        raise ValueError(f"Invalid integer: {text!r}")
    return int(s.replace(",", ""))


def parse_html(raw: bytes, source_url: str) -> dict:
    soup = BeautifulSoup(raw, "html.parser")
    table = soup.select_one("#gsc_rsb_st")
    if not table:
        raise ValueError("Missing #gsc_rsb_st metrics table")
    nums = [parse_int(td.get_text()) for td in table.select(".gsc_rsb_std")]
    if len(nums) != 6:
        raise ValueError(f"Expected 6 metrics in #gsc_rsb_st, got {len(nums)}")
    m_since = re.search(r"Since\s+(\d{4})", table.get_text(" ", strip=True))
    if not m_since:
        raise ValueError("Missing 'Since YYYY' header in #gsc_rsb_st")
    since_year = int(m_since.group(1))
    more_btn = soup.select_one("#gsc_bpf_more")
    if more_btn is not None and not more_btn.has_attr("disabled"):
        raise ValueError("Truncated Scholar page: #gsc_bpf_more is enabled")
    rows = soup.select(".gsc_a_tr")
    if not rows:
        raise ValueError("No .gsc_a_tr entries found")
    entries = []
    for row in rows:
        title_el = row.select_one(".gsc_a_at")
        ac_el = row.select_one(".gsc_a_ac")
        if not title_el or not title_el.get("href") or ac_el is None:
            raise ValueError("Incomplete publication row in HTML")
        grays = row.select(".gs_gray")
        authors = grays[0].get_text(" ", strip=True) if len(grays) > 0 else ""
        venue = ""
        if len(grays) > 1:
            v_el = copy.copy(grays[1])
            for oph in v_el.select(".gs_oph"):
                oph.decompose()
            venue = v_el.get_text(" ", strip=True).rstrip(", ")
        y_el = row.select_one(".gsc_a_y")
        y_txt = y_el.get_text(strip=True) if y_el else ""
        year = y_txt if y_txt.isdigit() else ""
        ac_txt, ac_href = ac_el.get_text(strip=True), ac_el.get("href")
        if ac_href is None:
            raise ValueError("Missing href on .gsc_a_ac")
        cites = 0 if (not ac_txt and ac_href == "") else parse_int(ac_txt, allow_star=True)
        entries.append({
            "title": title_el.get_text(" ", strip=True),
            "authors": authors,
            "venue": venue,
            "year": year,
            "citationCount": cites,
            "scholarUrl": urljoin("https://scholar.google.com/", title_el["href"]),
        })
    return {
        "retrievedAt": dt.datetime.now(SHANGHAI).strftime("%Y-%m-%d"),
        "sourceUrl": source_url,
        "metrics": {
            "citations": nums[0], "hIndex": nums[2], "i10Index": nums[4],
            f"since{since_year}": {"citations": nums[1], "h_index": nums[3], "i10_index": nums[5]},
        },
        "entries": entries,
    }


def validate_snapshot(snap: dict, existing_date: str | None) -> tuple[dt.date, int, dict, dict[str, dict]]:
    date_str = snap.get("retrievedAt")
    if not isinstance(date_str, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        raise ValueError(f"Invalid ISO date: {date_str!r}")
    d = dt.date.fromisoformat(date_str)
    today = dt.datetime.now(SHANGHAI).date()
    if d > today:
        raise ValueError(f"Future snapshot date {date_str} > {today.isoformat()}")
    if existing_date and date_str < existing_date:
        raise ValueError(f"Stale snapshot date {date_str} < {existing_date}")
    m = snap.get("metrics") or {}
    since_keys = [k for k in m if re.fullmatch(r"since\d{4}", k)]
    if len(since_keys) != 1:
        raise ValueError("Metrics must contain exactly one 'sinceYYYY' object")
    since_year = int(since_keys[0][5:])
    s = m[since_keys[0]]
    vals = [m.get("citations"), m.get("hIndex"), m.get("i10Index"), s.get("citations"), s.get("h_index"), s.get("i10_index")]
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in vals):
        raise ValueError(f"Invalid metric values: {vals}")
    if vals[3] > vals[0] or vals[4] > vals[1] or vals[5] > vals[2]:
        raise ValueError("Since-year metrics cannot exceed all-time metrics")
    entries = snap.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("Snapshot entries must be a non-empty list")
    by_id: dict[str, dict] = {}
    for e in entries:
        aid = extract_article_id(e.get("scholarUrl", ""))
        c = e.get("citationCount")
        if isinstance(c, bool) or not isinstance(c, int) or c < 0:
            raise ValueError(f"Invalid citationCount for {aid}: {c!r}")
        if aid in by_id:
            raise ValueError(f"Duplicate article ID in snapshot: {aid}")
        by_id[aid] = e
    return d, since_year, m, by_id


def sub_exact(pattern: str, repl, text: str, expected: int, label: str, flags: int = 0) -> str:
    new_text, count = re.subn(pattern, repl, text, flags=flags)
    if count != expected:
        raise ValueError(f"{label}: expected {expected} replacements, got {count}")
    return new_text


def render_index(html: str, zh: bool, d: dt.date, since_year: int, prof: dict, url_cites: dict[str, int]) -> str:
    since = prof[f"since_{since_year}"]
    snap_txt = f"{d.year} 年 {d.month} 月快照" if zh else f"{MONTH_SHORT[d.month]} {d.year} snapshot"
    prefix = f"{since_year} 年以来：" if zh else f"Since {since_year}: "
    targets = [
        (str(prof["papers"]), snap_txt),
        (f"{prof['citations']:,}", f"{prefix}{since['citations']:,}"),
        (f"{prof['h_index']:,}", f"{prefix}{since['h_index']:,}"),
        (f"{prof['i10_index']:,}", f"{prefix}{since['i10_index']:,}"),
    ]
    idx = 0
    def repl_metric(m: re.Match) -> str:
        nonlocal idx
        if idx >= 4:
            raise ValueError("More than 4 metric blocks found")
        val, det = targets[idx]
        idx += 1
        blk = sub_exact(r"(<strong>)[^<]*(</strong>)", rf"\g<1>{val}\2", m.group(0), 1, "metric strong")
        return sub_exact(r'(<span class="metric__detail">)[^<]*(</span>)', rf"\g<1>{det}\2", blk, 1, "metric detail")
    html = sub_exact(r'<div class="metric">.*?</div>', repl_metric, html, 4, "metric blocks", re.S)
    time_txt = f"{d.year} 年 {d.month} 月 {d.day} 日" if zh else f"{MONTH_SHORT[d.month]} {d.day}, {d.year}"
    html = sub_exact(
        r'(<p class="metrics__source">.*?<time datetime=")[^"]*(">)[^<]*(</time>)',
        rf'\g<1>{d.isoformat()}\g<2>{time_txt}\g<3>', html, 1, "metrics__source", re.S,
    )
    def repl_card(m: re.Match) -> str:
        href = m.group(1)
        if href not in url_cites:
            raise ValueError(f"Paper card href not found in publications: {href}")
        unit = f"{url_cites[href]:,} 次引用" if zh else f"{url_cites[href]:,} citations"
        pat = r"(<span>)[\d,]+\s*次引用(</span>)" if zh else r"(<span>)[\d,]+\s*citations(</span>)"
        return sub_exact(pat, rf"\g<1>{unit}\g<2>", m.group(0), 1, f"card {href}")
    return sub_exact(r'<a\s+[^>]*class="paper-card reveal"[^>]*\bhref="([^"]+)"[^>]*>.*?</a>', repl_card, html, 5, "paper cards", re.S)


def render_pubs_page(html: str, zh: bool, d: dt.date) -> str:
    if zh:
        html = sub_exact(r"引用数取自 \d{4} 年 \d{1,2} 月 \d{1,2} 日的 Google Scholar", f"引用数取自 {d.year} 年 {d.month} 月 {d.day} 日的 Google Scholar", html, 1, "zh pubs date")
    else:
        html = sub_exact(r"Google Scholar on [A-Z][a-z]+ \d{1,2}, \d{4}", f"Google Scholar on {MONTH_FULL[d.month]} {d.day}, {d.year}", html, 1, "en pubs date")
    return sub_exact(r"publications\.json\?v=\d{8}", f"publications.json?v={d:%Y%m%d}", html, 1, "publications.json?v")


def main() -> int:
    ap = argparse.ArgumentParser(description="Update Google Scholar metrics and HTML.")
    ap.add_argument("--write", action="store_true", help="Write updated files to disk")
    ap.add_argument("--snapshot", type=Path, help="Load offline snapshot JSON")
    ap.add_argument("--html", type=Path, help="Parse offline Scholar HTML file")
    args = ap.parse_args()
    if args.snapshot and args.html:
        ap.error("Use either --snapshot or --html, not both")
    if args.snapshot:
        snap = json.loads(args.snapshot.read_text(encoding="utf-8"))
    elif args.html:
        snap = parse_html(args.html.read_bytes(), DEFAULT_URL)
    else:
        req = urllib.request.Request(DEFAULT_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            snap = parse_html(resp.read(), DEFAULT_URL)

    data = json.loads(PUBS_PATH.read_text(encoding="utf-8"))
    prof, pubs = data["profile"], data["publications"]
    d, since_year, m, by_id = validate_snapshot(snap, prof.get("updated_at") or prof.get("metrics_updated_at"))
    existing_ids: set[str] = set()
    changed_papers = 0
    new_pubs = copy.deepcopy(pubs)
    for p in new_pubs:
        aid = extract_article_id(p["scholarUrl"])
        if aid in existing_ids:
            raise ValueError(f"Duplicate article ID in publications.json: {aid}")
        if aid not in by_id:
            raise ValueError(f"Existing publication missing from Scholar snapshot: {aid}")
        existing_ids.add(aid)
        new_c = by_id[aid]["citationCount"]
        if p.get("citationCount") != new_c:
            p["citationCount"] = new_c
            changed_papers += 1
        p["citationUpdatedAt"] = d.isoformat()

    if m["citations"] > 0 and all(p["citationCount"] == 0 for p in new_pubs):
        raise ValueError("All paper citations dropped to 0 while total citations > 0")
    if m["citations"] == 0 and (prof.get("citations") or 0) > 0:
        raise ValueError("Total citations dropped to 0 from non-zero value")
    extra = [e for aid, e in by_id.items() if aid not in existing_ids]
    new_since_key = f"since_{since_year}"
    new_since = m[f"since{since_year}"]
    old_since_keys = [k for k in prof if re.fullmatch(r"since_\d{4}", k)]
    metrics_changed = (
        prof.get("citations") != m["citations"]
        or prof.get("h_index") != m["hIndex"]
        or prof.get("i10_index") != m["i10Index"]
        or prof.get("scholar_entries") != len(by_id)
        or old_since_keys != [new_since_key]
        or prof.get(new_since_key) != new_since
    )
    print(f"Changed papers: {changed_papers} | Total citations: {m['citations']:,} | Extra Scholar entries: {len(extra)}")
    for e in extra:
        print(f"  [extra] {e['title']} ({e['citationCount']} citations)")
    if not metrics_changed and changed_papers == 0:
        print("No data changes detected; skipping writes.")
        return 0

    new_prof = copy.deepcopy(prof)
    for k in old_since_keys:
        if k != new_since_key:
            del new_prof[k]
    new_prof.update({
        "citations": m["citations"], "h_index": m["hIndex"], "i10_index": m["i10Index"],
        new_since_key: new_since, "updated_at": d.isoformat(),
        "metrics_updated_at": d.isoformat(), "papers_updated_at": d.isoformat(),
        "scholar_entries": len(by_id), "papers_source_url": snap.get("sourceUrl", DEFAULT_URL),
    })
    url_cites = {p["externalUrl"]: p["citationCount"] for p in new_pubs if p.get("externalUrl")}
    updates: dict[Path, str] = {
        SOURCES_DIR / f"scholar-{d.isoformat()}.json": json.dumps(snap, ensure_ascii=False, indent=2) + "\n",
        PUBS_PATH: json.dumps({**data, "profile": new_prof, "publications": new_pubs}, ensure_ascii=False, indent=2) + "\n",
        ROOT / "index.html": render_index((ROOT / "index.html").read_text(encoding="utf-8"), False, d, since_year, new_prof, url_cites),
        ROOT / "zh" / "index.html": render_index((ROOT / "zh" / "index.html").read_text(encoding="utf-8"), True, d, since_year, new_prof, url_cites),
        ROOT / "publications" / "index.html": render_pubs_page((ROOT / "publications" / "index.html").read_text(encoding="utf-8"), False, d),
        ROOT / "zh" / "publications" / "index.html": render_pubs_page((ROOT / "zh" / "publications" / "index.html").read_text(encoding="utf-8"), True, d),
    }
    if not args.write:
        print("Preview only (pass --write to apply updates).")
        return 0
    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    for path, content in updates.items():
        path.write_text(content, encoding="utf-8")
    print(f"Wrote {len(updates)} files.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

from __future__ import annotations

import contextlib
import copy
import io
import json
import random
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import update_scholar as us

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_HTML = """<!doctype html>
<html><body>
<table id="gsc_rsb_st">
  <thead><tr><th></th><th>All</th><th>Since 2021</th></tr></thead>
  <tbody>
    <tr><td>Citations</td><td class="gsc_rsb_std">1,234</td><td class="gsc_rsb_std">1,000</td></tr>
    <tr><td>h-index</td><td class="gsc_rsb_std">15</td><td class="gsc_rsb_std">12</td></tr>
    <tr><td>i10-index</td><td class="gsc_rsb_std">20</td><td class="gsc_rsb_std">18</td></tr>
  </tbody>
</table>
<table><tbody>
  <tr class="gsc_a_tr">
    <td class="gsc_a_t">
      <a class="gsc_a_at" href="/citations?view_op=view_citation&amp;hl=en&amp;user=1J061HIAAAAJ&amp;citation_for_view=1J061HIAAAAJ:abc123">Paper A</a>
      <div class="gs_gray">Author One, Author Two</div>
      <div class="gs_gray">CVPR<span class="gs_oph">, 2024</span></div>
    </td>
    <td class="gsc_a_c"><a class="gsc_a_ac" href="https://scholar.google.com/scholar?cites=1">1,024*</a></td>
    <td class="gsc_a_y"><span>2024</span></td>
  </tr>
  <tr class="gsc_a_tr">
    <td class="gsc_a_t">
      <a class="gsc_a_at" href="/citations?view_op=view_citation&amp;hl=en&amp;user=1J061HIAAAAJ&amp;citation_for_view=1J061HIAAAAJ:def456">Paper B</a>
      <div class="gs_gray">Author One</div>
      <div class="gs_gray">arXiv</div>
    </td>
    <td class="gsc_a_c"><a class="gsc_a_ac" href=""></a></td>
    <td class="gsc_a_y"><span></span></td>
  </tr>
</tbody></table>
<button id="gsc_bpf_more" disabled></button>
</body></html>
"""


class ParseHtmlTests(unittest.TestCase):
    def test_parse_valid_html(self) -> None:
        snap = us.parse_html(SAMPLE_HTML.encode("utf-8"), us.DEFAULT_URL)
        self.assertEqual(snap["metrics"]["citations"], 1234)
        self.assertEqual(snap["metrics"]["hIndex"], 15)
        self.assertEqual(snap["metrics"]["i10Index"], 20)
        self.assertEqual(
            snap["metrics"]["since2021"],
            {"citations": 1000, "h_index": 12, "i10_index": 18},
        )
        self.assertEqual(len(snap["entries"]), 2)
        self.assertEqual(snap["entries"][0]["citationCount"], 1024)
        self.assertEqual(snap["entries"][0]["venue"], "CVPR")
        self.assertEqual(snap["entries"][0]["year"], "2024")
        self.assertEqual(snap["entries"][1]["citationCount"], 0)
        self.assertEqual(snap["entries"][1]["year"], "")

    def test_reject_captcha_or_missing_table(self) -> None:
        captcha = b"<html><body>Please show you're not a robot</body></html>"
        with self.assertRaises(ValueError):
            us.parse_html(captcha, us.DEFAULT_URL)

    def test_reject_enabled_more_button(self) -> None:
        html = SAMPLE_HTML.replace('id="gsc_bpf_more" disabled', 'id="gsc_bpf_more"')
        with self.assertRaises(ValueError):
            us.parse_html(html.encode("utf-8"), us.DEFAULT_URL)

    def test_reject_missing_ac_href(self) -> None:
        html = SAMPLE_HTML.replace('<a class="gsc_a_ac" href=""></a>', '<a class="gsc_a_ac"></a>')
        with self.assertRaises(ValueError):
            us.parse_html(html.encode("utf-8"), us.DEFAULT_URL)

    def test_reject_missing_title_node(self) -> None:
        html = re.sub(r'<a class="gsc_a_at"[^>]*>Paper A</a>', "", SAMPLE_HTML)
        with self.assertRaises(ValueError):
            us.parse_html(html.encode("utf-8"), us.DEFAULT_URL)


class ValidateSnapshotTests(unittest.TestCase):
    def _base_snap(self) -> dict:
        return {
            "retrievedAt": "2025-01-15",
            "sourceUrl": us.DEFAULT_URL,
            "metrics": {
                "citations": 100,
                "hIndex": 5,
                "i10Index": 4,
                "since2021": {"citations": 80, "h_index": 4, "i10_index": 3},
            },
            "entries": [
                {
                    "title": "A",
                    "authors": "X",
                    "venue": "V",
                    "year": "2024",
                    "citationCount": 10,
                    "scholarUrl": f"https://scholar.google.com/citations?citation_for_view={us.USER_ID}:id1",
                }
            ],
        }

    def test_reject_duplicate_ids(self) -> None:
        snap = self._base_snap()
        snap["entries"].append(copy.deepcopy(snap["entries"][0]))
        with self.assertRaises(ValueError):
            us.validate_snapshot(snap, "2025-01-01")

    def test_reject_negative_and_bool(self) -> None:
        snap = self._base_snap()
        snap["entries"][0]["citationCount"] = -1
        with self.assertRaises(ValueError):
            us.validate_snapshot(snap, "2025-01-01")

        snap_bool = self._base_snap()
        snap_bool["metrics"]["citations"] = True
        with self.assertRaises(ValueError):
            us.validate_snapshot(snap_bool, "2025-01-01")

    def test_reject_stale_and_future_date(self) -> None:
        snap = self._base_snap()
        with self.assertRaises(ValueError):
            us.validate_snapshot(snap, "2025-02-01")

        snap_future = self._base_snap()
        snap_future["retrievedAt"] = "2099-01-01"
        with self.assertRaises(ValueError):
            us.validate_snapshot(snap_future, "2025-01-01")


class IntegrationTests(unittest.TestCase):
    SITE_FILES = (
        "data/publications.json",
        "index.html",
        "zh/index.html",
        "publications/index.html",
        "zh/publications/index.html",
    )

    def _setup_workspace(self, tmp: Path) -> tuple[dict, dict, str]:
        for rel in self.SITE_FILES:
            src = REPO_ROOT / rel
            dst = tmp / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        data = json.loads((tmp / "data" / "publications.json").read_text(encoding="utf-8"))
        prof = data["profile"]
        pubs = data["publications"]
        snap_date = prof["updated_at"]
        since_key = next(k for k in prof if re.fullmatch(r"since_\d{4}", k))
        since_year = since_key.split("_", 1)[1]

        entries = []
        for idx, p in enumerate(pubs):
            entries.append({
                "title": p.get("title", ""),
                "authors": ", ".join(p["authors"]) if isinstance(p.get("authors"), list) else str(p.get("authors", "")),
                "venue": p.get("venue", ""),
                "year": str(p.get("year", "")),
                "citationCount": p["citationCount"] + (1 if idx == 0 else 0),
                "scholarUrl": p["scholarUrl"],
            })
        entries.append({
            "title": "Extra Unlisted Entry",
            "authors": "Test",
            "venue": "Workshop",
            "year": "2025",
            "citationCount": 2,
            "scholarUrl": f"https://scholar.google.com/citations?citation_for_view={us.USER_ID}:extra999",
        })
        random.Random(42).shuffle(entries)

        snap = {
            "retrievedAt": snap_date,
            "sourceUrl": us.DEFAULT_URL,
            "metrics": {
                "citations": prof["citations"] + 1,
                "hIndex": prof["h_index"],
                "i10Index": prof["i10_index"],
                f"since{since_year}": copy.deepcopy(prof[since_key]),
            },
            "entries": entries,
        }
        return data, snap, snap_date

    def _run_cli(self, tmp: Path, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with (
            mock.patch.object(us, "ROOT", tmp),
            mock.patch.object(us, "PUBS_PATH", tmp / "data" / "publications.json"),
            mock.patch.object(us, "SOURCES_DIR", tmp / "data" / "sources"),
            mock.patch.object(sys, "argv", ["update_scholar.py", *argv]),
            contextlib.redirect_stdout(buf),
        ):
            rc = us.main()
        return rc, buf.getvalue()

    def test_preview_missing_write_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            orig_data, snap, snap_date = self._setup_workspace(tmp)
            snap_file = tmp / "input_snapshot.json"
            snap_file.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
            before_files = {rel: (tmp / rel).read_text(encoding="utf-8") for rel in self.SITE_FILES}

            # 1. Preview mode must not modify any file
            rc, out = self._run_cli(tmp, ["--snapshot", str(snap_file)])
            self.assertEqual(rc, 0)
            self.assertIn("Preview only", out)
            for rel, content in before_files.items():
                self.assertEqual((tmp / rel).read_text(encoding="utf-8"), content)
            self.assertFalse((tmp / "data" / "sources" / f"scholar-{snap_date}.json").exists())

            # 2. Missing an existing publication must fail without modifying any file
            bad_snap = copy.deepcopy(snap)
            bad_snap["entries"] = [
                e for e in bad_snap["entries"] if e["scholarUrl"] != orig_data["publications"][0]["scholarUrl"]
            ]
            bad_file = tmp / "bad_snapshot.json"
            bad_file.write_text(json.dumps(bad_snap, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ValueError):
                self._run_cli(tmp, ["--snapshot", str(bad_file), "--write"])
            for rel, content in before_files.items():
                self.assertEqual((tmp / rel).read_text(encoding="utf-8"), content)

            # 3. Write mode updates JSON, snapshot archive, and HTML
            rc, out = self._run_cli(tmp, ["--snapshot", str(snap_file), "--write"])
            self.assertEqual(rc, 0)
            self.assertIn("Changed papers: 1", out)
            updated = json.loads((tmp / "data" / "publications.json").read_text(encoding="utf-8"))
            self.assertEqual(updated["profile"]["citations"], orig_data["profile"]["citations"] + 1)
            self.assertEqual(updated["profile"]["scholar_entries"], len(snap["entries"]))
            self.assertEqual(
                [p["scholarUrl"] for p in updated["publications"]],
                [p["scholarUrl"] for p in orig_data["publications"]],
            )
            self.assertEqual(
                updated["publications"][0]["citationCount"],
                orig_data["publications"][0]["citationCount"] + 1,
            )
            self.assertTrue(all(p["citationUpdatedAt"] == snap_date for p in updated["publications"]))
            self.assertTrue((tmp / "data" / "sources" / f"scholar-{snap_date}.json").exists())

            new_total_fmt = f"{updated['profile']['citations']:,}"
            self.assertIn(f"<strong>{new_total_fmt}</strong>", (tmp / "index.html").read_text(encoding="utf-8"))
            self.assertIn(f"<strong>{new_total_fmt}</strong>", (tmp / "zh/index.html").read_text(encoding="utf-8"))
            v_tag = f"publications.json?v={snap_date.replace('-', '')}"
            self.assertIn(v_tag, (tmp / "publications/index.html").read_text(encoding="utf-8"))
            self.assertIn(v_tag, (tmp / "zh/publications/index.html").read_text(encoding="utf-8"))

            # 4. Re-running with identical snapshot is idempotent
            after_write = {rel: (tmp / rel).read_text(encoding="utf-8") for rel in self.SITE_FILES}
            rc2, out2 = self._run_cli(tmp, ["--snapshot", str(snap_file), "--write"])
            self.assertEqual(rc2, 0)
            self.assertIn("No data changes detected", out2)
            for rel, content in after_write.items():
                self.assertEqual((tmp / rel).read_text(encoding="utf-8"), content)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Field Notes: a local-only CV-to-Typst job-application workspace."""

from __future__ import annotations

import base64
import hashlib
from html import escape as xml_escape, unescape as html_unescape
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import unicodedata
import zipfile
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from http.cookies import CookieError, SimpleCookie
from urllib.parse import parse_qs, urlencode, unquote, urlparse
from urllib.request import Request, urlopen
from xml.etree import ElementTree

APP_ROOT = Path(__file__).resolve().parent
DATA_ROOT = APP_ROOT / "local_data"
WORKSPACES_ROOT = DATA_ROOT / "workspaces"
UPLOADS = DATA_ROOT / "uploads"  # Legacy local-pilot path; never used by authenticated workspaces.

try:  # The AI layer is optional: without it the deterministic reader is the whole reader.
    if str(APP_ROOT) not in sys.path:
        sys.path.insert(0, str(APP_ROOT))
    import ai_reader
except ImportError:  # pragma: no cover
    ai_reader = None
DOCUMENTS = DATA_ROOT / "documents"  # Retained for isolated document-generation tests.
CV_STUDIO_RUNTIME = APP_ROOT / "cv_studio_runtime"
PROFILE_FILE = DATA_ROOT / "profile.json"
JOB_CACHE_FILE = DATA_ROOT / "job_matches.json"
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_IMPORT_TEXT_BYTES = 512 * 1024
# A photo or a scan carries no text layer: the reader cannot see it, and we say so plainly
# instead of handing back a half-empty profile.
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".tif", ".tiff", ".bmp", ".heic", ".heif"}
MIN_USEFUL_WORDS = 12
SCAN_MESSAGE = ("This looks like a scan or a photo of your CV. There is no OCR here, so we cannot read the words in it. "
                "Upload the file your word processor made — PDF, DOCX, TXT or Markdown — and we will read that. "
                "Reading scans is on the list for the paid version.")
EMPTY_MESSAGE = "This file holds no readable text. Upload the CV document itself, not a picture of it."
JOBICY_ENDPOINT = "https://jobicy.com/api/v2/remote-jobs"
FREEHIRE_ENDPOINT = "https://freehire.me/api/v1/jobs/search"
WORKSPACE_TTL_SECONDS = 30 * 24 * 60 * 60
WORKSPACE_COOKIE = "field_notes_workspace"
CV_TEMPLATES = {"ats-plain", "crest", "emblem", "grid", "horizon", "index", "letterhead", "meridian", "quietude", "ridgeline", "soft-and-hard", "spine", "vertex"}
PUBLIC_DOCUMENT_EXTENSIONS = {".pdf", ".docx"}

JOBS = [
    {
        "id": "nordbeam-quant",
        "title": "Senior Quantitative Analyst",
        "company": "Nordbeam Capital",
        "location": "Frankfurt · Hybrid",
        "posted": "3 days ago",
        "keywords": ["python", "financial engineering", "risk models", "time series", "quant", "research"],
        "summary": "Build and explain quantitative risk models used by portfolio and trading teams.",
    },
    {
        "id": "mosaic-ml",
        "title": "Applied ML Scientist",
        "company": "Mosaic Risk",
        "location": "Remote · EU",
        "posted": "5 days ago",
        "keywords": ["python", "machine learning", "nlp", "time series", "research", "data science"],
        "summary": "Develop applied machine-learning models for financial decision support.",
    },
    {
        "id": "helio-risk",
        "title": "Market Risk Data Scientist",
        "company": "Helio Bank",
        "location": "Berlin · On-site",
        "posted": "1 week ago",
        "keywords": ["python", "risk models", "data science", "statistics", "german", "financial engineering"],
        "summary": "Turn market-risk data into practical analysis and reporting for senior stakeholders.",
    },
]

KNOWN_SKILLS = {
    "python": "Python",
    "machine learning": "Machine learning",
    "ml": "Machine learning",
    "nlp": "NLP",
    "time series": "Time series",
    "quant": "Quantitative research",
    "financial engineering": "Financial engineering",
    "risk model": "Risk modelling",
    "data science": "Data science",
    "statistics": "Statistics",
    "sql": "SQL",
    "pandas": "Pandas",
}


def ensure_data_directories() -> None:
    for folder in (DATA_ROOT, WORKSPACES_ROOT, UPLOADS, DOCUMENTS):
        folder.mkdir(parents=True, exist_ok=True)


def safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name).strip("._")
    return cleaned or "cv.txt"


def workspace_key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def workspace_root(token: str) -> Path:
    return WORKSPACES_ROOT / workspace_key(token)


def workspace_profile_file(token: str) -> Path:
    return workspace_root(token) / "profile.json"


def workspace_uploads(token: str) -> Path:
    return workspace_root(token) / "uploads"


def workspace_documents(token: str) -> Path:
    return workspace_root(token) / "documents"


def workspace_job_cache_file(token: str) -> Path:
    return workspace_root(token) / "job_matches.json"


def ensure_workspace(token: str) -> Path:
    root = workspace_root(token)
    for folder in (root, workspace_uploads(token), workspace_documents(token)):
        folder.mkdir(parents=True, exist_ok=True)
    return root


def reset_workspace(old_token: str) -> tuple[str, dict[str, str]]:
    """Delete every file for this browser workspace and issue a fresh identity."""
    root = workspace_root(old_token)
    if root.is_dir() and root.parent.resolve() == WORKSPACES_ROOT.resolve():
        shutil.rmtree(root)
    if ai_reader is not None:
        cache = getattr(ai_reader, "_cache", None)
        if isinstance(cache, dict):
            with getattr(ai_reader, "_cache_lock", threading.Lock()):
                cache.clear()
    _TAILORING_CACHE.clear()
    new_token = new_workspace_token()
    ensure_workspace(new_token)
    return new_token, {"Set-Cookie": workspace_cookie(new_token)}


def read_profile(token: str) -> dict:
    profile_file = workspace_profile_file(token)
    if profile_file.exists():
        return json.loads(profile_file.read_text(encoding="utf-8"))
    return empty_profile()


def empty_profile() -> dict:
    return {
        "name": "",
        "email": "",
        "phone": "",
        "location": "",
        "headline": "",
        "skills": [],
        "experiences": [],
        "education": [],
        "projects": [],
        "languages": [],
        "source_excerpt": "",
        "cv_template": "ats-plain",
        "uploaded_file": "",
        "updated_at": "",
    }


def _resolve_profile_records(profile: dict, array_key: str, text_key: str, limit: int) -> list[dict]:
    """Prefer edited `*_text` form fields whenever present so stale arrays never shadow edits."""
    if text_key in profile and profile[text_key] is not None:
        return normalize_records(profile[text_key], limit)
    return normalize_records(profile.get(array_key, []), limit)


def write_profile(profile: dict, workspace_token: str) -> dict:
    ensure_workspace(workspace_token)
    clean = {
        "name": str(profile.get("name", "")).strip()[:100],
        "email": str(profile.get("email", "")).strip()[:160],
        "phone": str(profile.get("phone", "")).strip()[:80],
        "location": str(profile.get("location", "")).strip()[:100],
        "headline": str(profile.get("headline", "")).strip()[:220],
        "skills": normalize_skills(profile.get("skills", [])),
        "experiences": _resolve_profile_records(profile, "experiences", "experience_text", 8),
        "education": _resolve_profile_records(profile, "education", "education_text", 6),
        "projects": _resolve_profile_records(profile, "projects", "project_text", 6),
        "languages": normalize_skills(profile.get("languages", [])),
        "source_excerpt": str(profile.get("source_excerpt", "")).strip()[:12000],
        "cv_template": str(profile.get("cv_template", "ats-plain")).strip().lower() if str(profile.get("cv_template", "ats-plain")).strip().lower() in CV_TEMPLATES else "ats-plain",
        "uploaded_file": str(profile.get("uploaded_file", "")).strip()[:180],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    workspace_profile_file(workspace_token).write_text(json.dumps(clean, indent=2), encoding="utf-8")
    return clean


def normalize_skills(value: object) -> list[str]:
    raw = value.split(",") if isinstance(value, str) else value if isinstance(value, list) else []
    found: list[str] = []
    for item in raw:
        skill = str(item).strip()
        if len(skill) > 70:   # cut on a word, not mid-word
            skill = skill[:70].rsplit(" ", 1)[0] or skill[:70]
            skill = re.sub(r"\s+(?:and|or|the|of|with|in|for|to|a|an|on|by|as|at|incl\.?)$", "", skill, flags=re.I)
        if skill and skill.lower() not in {s.lower() for s in found}:
            found.append(skill)
    return found[:24]


def normalize_records(value: object, limit: int) -> list[dict]:
    """Keep only candidate-reviewed CV records; never infer jobs, dates, or achievements."""
    if isinstance(value, str):
        blocks = [block.strip() for block in re.split(r"\n\s*\n", value.strip()) if block.strip()]
        records: list[object] = []
        for block in blocks:
            lines = [line.strip() for line in block.splitlines() if line.strip()]
            if not lines:
                continue
            fields = [field.strip() for field in lines[0].split("|")]
            records.append({
                "title": fields[0] if fields else "",
                "subtitle": fields[1] if len(fields) > 1 else "",
                "dates": fields[2] if len(fields) > 2 else "",
                "location": fields[3] if len(fields) > 3 else "",
                "bullets": [re.sub(r"^(?:[-*•●▪‣])\s*", "", line).strip() for line in lines[1:] if re.sub(r"^(?:[-*•●▪‣])\s*", "", line).strip()],
            })
    else:
        records = value if isinstance(value, list) else []
    clean: list[dict] = []
    for item in records:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()[:160]
        subtitle = str(item.get("subtitle", item.get("company", ""))).strip()[:160]
        dates = str(item.get("dates", "")).strip()[:80]
        location = str(item.get("location", "")).strip()[:100]
        raw_bullets = item.get("bullets", item.get("lines", []))
        bullets = [str(bullet).strip()[:500] for bullet in (raw_bullets if isinstance(raw_bullets, list) else []) if str(bullet).strip()][:8]
        if title or subtitle or bullets:
            clean.append({"title": title, "subtitle": subtitle, "dates": dates, "location": location, "bullets": bullets})
    return clean[:limit]


INVISIBLE_CHARS = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)


def normalize_text(text: str) -> str:
    """Normalise Unicode accents to NFC and strip invisible extractor characters.

    Word exports and `pdftotext` emit zero-width spaces inside field labels
    ("Name:\u200b Ricky") and decomposed accents ("Gonza\u0301lez"), which silently
    break downstream patterns unless normalised first.
    """
    text = unicodedata.normalize("NFC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.translate(INVISIBLE_CHARS)
    for space in ("\u00a0", "\u202f", "\u2007", "\u2009", "\u2002"):
        text = text.replace(space, " ")
    return text


class _PdfSpan:
    __slots__ = ("x0", "y0", "x1", "y1", "text")

    def __init__(self, x0: float, y0: float, x1: float, y1: float, text: str) -> None:
        self.x0 = x0
        self.y0 = y0
        self.x1 = x1
        self.y1 = y1
        self.text = text

    @property
    def h(self) -> float:
        return max(1.0, self.y1 - self.y0)

    @property
    def ymid(self) -> float:
        return 0.5 * (self.y0 + self.y1)


def _group_pdf_rows(spans: list[_PdfSpan]) -> list[list[_PdfSpan]]:
    if not spans:
        return []
    ordered = sorted(spans, key=lambda span: (span.y0, span.x0))
    rows: list[list[_PdfSpan]] = []
    row_y0 = row_y1 = 0.0
    for span in ordered:
        if not rows:
            rows.append([span])
            row_y0, row_y1 = span.y0, span.y1
            continue
        row_h = max(1.0, row_y1 - row_y0)
        row_mid = 0.5 * (row_y0 + row_y1)
        min_h = min(row_h, span.h)
        overlap = min(row_y1, span.y1) - max(row_y0, span.y0)
        if overlap >= 0.45 * min_h and abs(span.ymid - row_mid) <= 0.45 * min_h:
            rows[-1].append(span)
            row_y0 = min(row_y0, span.y0)
            row_y1 = max(row_y1, span.y1)
        else:
            rows.append([span])
            row_y0, row_y1 = span.y0, span.y1
    return rows


def _render_pdf_column(spans: list[_PdfSpan]) -> list[str]:
    rows = _group_pdf_rows(spans)
    if not rows:
        return []
    heights = sorted(max(span.h for span in row) for row in rows)
    median_h = heights[len(heights) // 2]
    lines: list[str] = []
    prev_y1: float | None = None
    for row in rows:
        ordered = sorted(row, key=lambda span: span.x0)
        row_y0 = min(span.y0 for span in ordered)
        row_y1 = max(span.y1 for span in ordered)
        if prev_y1 is not None and (row_y0 - prev_y1) > 0.9 * median_h:
            lines.append("")
        parts = [ordered[0].text]
        for previous, current in zip(ordered, ordered[1:]):
            gap = current.x0 - previous.x1
            parts.append(("   " if gap > 18.0 else " ") + current.text)
        lines.append("".join(parts))
        prev_y1 = row_y1
    return lines


def _is_pdf_date_rail(spans: list[_PdfSpan]) -> bool:
    """Detect a narrow margin rail holding only dates, locations, work modes, or section labels."""
    rows = [" ".join(span.text for span in sorted(row, key=lambda item: item.x0)).strip() for row in _group_pdf_rows(spans)]
    non_empty = [row for row in rows if row]
    if not non_empty:
        return False
    known_headings = {heading_key(name) for name in EXPERIENCE_HEADINGS + EDUCATION_HEADINGS + SECTION_BREAKS}
    meta_count = 0
    for row in non_empty:
        cleaned = clean_cv_line(row)
        stripped_meta = strip_work_mode(clean_cv_line(DATE_PATTERN.sub(" ", cleaned))).strip(" ,;:|·•–—-")
        if (
            DATE_PATTERN.fullmatch(cleaned)
            or re.fullmatch(r"(?:19|20)\d{2}", cleaned)
            or not stripped_meta
            or stripped_meta.lower() == "distance learning"
            or looks_like_place(stripped_meta)
            or heading_key(cleaned) in known_headings
        ):
            meta_count += 1
    return (meta_count / len(non_empty)) >= 0.6


def _is_pdf_compact_table(left_spans: list[_PdfSpan], right_spans: list[_PdfSpan]) -> bool:
    """Keep short row-aligned tables (such as a 3-row language proficiency matrix) on single rows."""
    left_rows = _group_pdf_rows(left_spans)
    right_rows = _group_pdf_rows(right_spans)
    if len(left_rows) <= 4 and len(right_rows) <= 4:
        right_texts = [" ".join(span.text for span in row) for row in right_rows]
        if all(len(text.split()) <= 3 for text in right_texts):
            return True
    return False


def _split_pdf_region(spans: list[_PdfSpan], page_width: float, depth: int = 0) -> list[str]:
    if not spans:
        return []
    min_x = min(span.x0 for span in spans)
    max_x = max(span.x1 for span in spans)
    region_w = max_x - min_x
    if depth >= 3 or len(spans) < 6 or region_w < 140.0:
        return _render_pdf_column(spans)

    min_gutter = max(14.0, 0.024 * page_width)
    half_gutter = 0.5 * min_gutter
    min_major_col = 100.0 if depth == 0 else 65.0
    best_score: tuple[int, int, float] | None = None
    best_plan: list[tuple[str, list[_PdfSpan], list[_PdfSpan], list[_PdfSpan]]] | None = None

    x_cut = min_x + 0.14 * region_w
    end_x = max_x - 0.14 * region_w
    ordered_by_y = sorted(spans, key=lambda span: (span.y0, span.x0))

    while x_cut <= end_x:
        blockers = [span for span in ordered_by_y if span.x0 < x_cut + half_gutter and span.x1 > x_cut - half_gutter]
        merged_blockers: list[tuple[float, float]] = []
        for y0, y1 in sorted((span.y0 - 0.5, span.y1 + 0.5) for span in blockers):
            if merged_blockers and y0 <= merged_blockers[-1][1]:
                merged_blockers[-1] = (merged_blockers[-1][0], max(merged_blockers[-1][1], y1))
            else:
                merged_blockers.append((y0, y1))

        bands: list[tuple[str, list[_PdfSpan]]] = []
        cursor = 0
        for block_y0, block_y1 in merged_blockers:
            before: list[_PdfSpan] = []
            during: list[_PdfSpan] = []
            while cursor < len(ordered_by_y):
                span = ordered_by_y[cursor]
                if span.y1 <= block_y0:
                    before.append(span)
                    cursor += 1
                elif span.y0 < block_y1:
                    during.append(span)
                    cursor += 1
                else:
                    break
            if before:
                bands.append(("clear", before))
            if during:
                bands.append(("full", during))
        if cursor < len(ordered_by_y):
            bands.append(("clear", ordered_by_y[cursor:]))

        valid_span_count = 0
        min_side_rows = 0
        narrowest_gutter = 9999.0
        has_valid_band = False
        plan: list[tuple[str, list[_PdfSpan], list[_PdfSpan], list[_PdfSpan]]] = []

        for kind, band_spans in bands:
            if kind == "full":
                plan.append(("full", band_spans, [], []))
                continue
            left = [span for span in band_spans if span.x1 <= x_cut - half_gutter]
            right = [span for span in band_spans if span.x0 >= x_cut + half_gutter]
            if left and right:
                both_start_y = max(min(span.y0 for span in left), min(span.y0 for span in right))
                lead_in = [span for span in band_spans if span.y1 <= both_start_y + 2.0]
                rem_left = [span for span in left if span.y1 > both_start_y + 2.0]
                rem_right = [span for span in right if span.y1 > both_start_y + 2.0]
            else:
                lead_in, rem_left, rem_right = [], left, right

            left_rows = _group_pdf_rows(rem_left)
            right_rows = _group_pdf_rows(rem_right)
            left_h = (max(span.y1 for span in rem_left) - min(span.y0 for span in rem_left)) if rem_left else 0.0
            right_h = (max(span.y1 for span in rem_right) - min(span.y0 for span in rem_right)) if rem_right else 0.0
            y_overlap = (
                min(max(span.y1 for span in rem_left), max(span.y1 for span in rem_right))
                - max(min(span.y0 for span in rem_left), min(span.y0 for span in rem_right))
            ) if (rem_left and rem_right) else 0.0
            gutter_left = max((span.x1 for span in rem_left), default=0.0)
            gutter_right = min((span.x0 for span in rem_right), default=0.0)
            gutter_w = gutter_right - gutter_left
            left_w = (gutter_left - min(span.x0 for span in rem_left)) if rem_left else 0.0
            right_w = (max(span.x1 for span in rem_right) - gutter_right) if rem_right else 0.0

            if (
                len(left_rows) >= 3
                and len(right_rows) >= 3
                and left_h >= 40.0
                and right_h >= 40.0
                and y_overlap >= 35.0
                and gutter_w >= min_gutter
                and left_w >= 45.0
                and right_w >= 45.0
                and max(left_w, right_w) >= min_major_col
                and not _is_pdf_date_rail(rem_left)
                and not _is_pdf_date_rail(rem_right)
                and not _is_pdf_compact_table(rem_left, rem_right)
            ):
                has_valid_band = True
                valid_span_count += len(rem_left) + len(rem_right)
                min_side_rows += min(len(left_rows), len(right_rows))
                narrowest_gutter = min(narrowest_gutter, gutter_w)
                if lead_in:
                    plan.append(("full", lead_in, [], []))
                plan.append(("cols", [], rem_left, rem_right))
            else:
                plan.append(("full", band_spans, [], []))

        if has_valid_band:
            score = (valid_span_count, min_side_rows, round(narrowest_gutter, 1))
            if best_score is None or score > best_score:
                best_score = score
                best_plan = plan
        x_cut += 2.0

    if best_plan is None:
        return _render_pdf_column(spans)

    output: list[str] = []
    for kind, full_spans, left_spans, right_spans in best_plan:
        if output and output[-1] != "":
            output.append("")
        if kind == "full":
            output.extend(_render_pdf_column(full_spans))
        else:
            output.extend(_split_pdf_region(left_spans, page_width, depth + 1))
            if output and output[-1] != "":
                output.append("")
            output.extend(_split_pdf_region(right_spans, page_width, depth + 1))
    return output


def _parse_pdftotext_bbox_xml(xml_text: str) -> str:
    cleaned_xml = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", xml_text)
    start_idx = cleaned_xml.find("<html")
    if start_idx < 0:
        start_idx = cleaned_xml.find("<doc")
    if start_idx < 0:
        return ""
    root = ElementTree.fromstring(cleaned_xml[start_idx:])
    pages = [elem for elem in root.iter() if elem.tag.rsplit("}", 1)[-1] == "page"]
    if not pages:
        return ""
    all_lines: list[str] = []
    total_words = 0
    for page in pages:
        page_width = float(page.attrib.get("width", "595.0") or 595.0)
        spans: list[_PdfSpan] = []
        for line_elem in page.iter():
            if line_elem.tag.rsplit("}", 1)[-1] != "line":
                continue
            words = [
                word for word in line_elem
                if word.tag.rsplit("}", 1)[-1] == "word" and (word.text or "").strip()
            ]
            if not words:
                continue
            total_words += len(words)
            words.sort(key=lambda word: float(word.attrib.get("xMin", "0")))
            group = [words[0]]
            for word in words[1:]:
                prev = group[-1]
                prev_x1 = float(prev.attrib.get("xMax", "0"))
                prev_h = max(6.0, float(prev.attrib.get("yMax", "0")) - float(prev.attrib.get("yMin", "0")))
                word_x0 = float(word.attrib.get("xMin", "0"))
                if word_x0 - prev_x1 > max(14.0, 1.6 * prev_h):
                    spans.append(_PdfSpan(
                        min(float(item.attrib.get("xMin", "0")) for item in group),
                        min(float(item.attrib.get("yMin", "0")) for item in group),
                        max(float(item.attrib.get("xMax", "0")) for item in group),
                        max(float(item.attrib.get("yMax", "0")) for item in group),
                        " ".join((item.text or "").strip() for item in group),
                    ))
                    group = [word]
                else:
                    group.append(word)
            spans.append(_PdfSpan(
                min(float(item.attrib.get("xMin", "0")) for item in group),
                min(float(item.attrib.get("yMin", "0")) for item in group),
                max(float(item.attrib.get("xMax", "0")) for item in group),
                max(float(item.attrib.get("yMax", "0")) for item in group),
                " ".join((item.text or "").strip() for item in group),
            ))
        page_lines = _split_pdf_region(spans, page_width)
        if page_lines:
            if all_lines and all_lines[-1] != "":
                all_lines.append("")
            all_lines.extend(page_lines)
    return "\n".join(all_lines) if total_words > 0 else ""


def _extract_pdf_text(path: Path) -> str:
    bbox_cmd = ["pdftotext", "-enc", "UTF-8", "-bbox-layout", str(path), "-"]
    try:
        bbox_res = subprocess.run(bbox_cmd, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
        parsed = _parse_pdftotext_bbox_xml(bbox_res.stdout)
        if parsed.strip():
            return parsed
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, ElementTree.ParseError, ValueError):
        pass
    fallback_cmd = ["pdftotext", "-enc", "UTF-8", str(path), "-"]
    try:
        result = subprocess.run(fallback_cmd, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
        return result.stdout
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        raise ValueError("This PDF could not be read. Try a text-based PDF or a .docx/.txt CV.") from error


def _extract_docx_text(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("word/document.xml")
        root = ElementTree.fromstring(xml)
    except (KeyError, zipfile.BadZipFile, ElementTree.ParseError, OSError) as error:
        raise ValueError("This .docx file could not be read.") from error
    paragraphs: list[str] = []
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] != "p":
            continue
        chunks: list[str] = []
        for child in node.iter():
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "t" and child.text:
                chunks.append(child.text)
            elif tag in {"tab", "ptab"}:
                chunks.append("\t")
            elif tag in {"br", "cr"}:
                chunks.append("\n")
        for subline in "".join(chunks).split("\n"):
            cleaned = subline.strip(" \r")
            if cleaned.strip():
                paragraphs.append(cleaned)
    return "\n".join(paragraphs)


def extract_text(path: Path) -> str:
    return normalize_text(raw_extract_text(path))


def raw_extract_text(path: Path) -> str:
    extension = path.suffix.lower()
    if extension == ".pdf":
        return _extract_pdf_text(path)
    if extension == ".docx":
        return _extract_docx_text(path)
    if extension in {".txt", ".md"}:
        return path.read_text(encoding="utf-8", errors="replace")
    raise ValueError("Use a PDF, DOCX, TXT, or Markdown CV.")


def looks_like_scan(path: Path, text: str) -> bool:
    """A PDF whose pages carry no text layer — a scan of a printed CV."""
    return path.suffix.lower() == ".pdf" and len(re.findall(r"[^\W\d_]{2,}", text)) < MIN_USEFUL_WORDS


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
LETTER = r"[^\W\d_]"
NAME_WORD = re.compile(rf"{LETTER}(?:{LETTER}|[.'’\-])*")

# Leading honorifics ("Dr. María José López", "Prof. François Müller", "Eng. Søren Østergaard").
HONORIFIC_WORDS = {"dr", "prof", "eng", "ing", "mr", "mrs", "ms", "mx", "rev"}

# Lowercase name particles ("Maria de la Cruz", "van der Berg") are still a person.
NAME_PARTICLES = {"de", "del", "della", "der", "den", "van", "von", "bin", "ibn", "al", "el", "da", "di", "du", "dos", "das", "le", "la", "los", "mac", "mc", "ap", "af", "o"}

# Professional titles that trail a name ("Ricky Sambo Macharm, PEM™") are not the name.
CREDENTIAL_WORDS = {"pem", "pmp", "mba", "msc", "m.sc", "bsc", "b.sc", "phd", "ph.d", "acca", "cfa", "cpa",
                    "ceng", "c.eng", "rn", "md", "pgd", "hnd", "ond", "cipm", "mnim", "fca", "ccna", "pmi",
                    "shrm", "meng", "beng", "ba", "ma", "llb", "llm", "dr", "prof", "eng", "csm", "itil",
                    "ceh", "cissp", "cfp", "cisa", "cism", "prince2", "six", "sigma"}

# Field labels on a personal-data block must never be read as a name.
CV_LABEL_WORDS = {"name", "names", "surname", "given", "first", "last", "middle", "address", "email",
                  "e-mail", "phone", "mobile", "nationality", "date", "place", "birth", "dob", "sex",
                  "gender", "marital", "status", "contact", "tel", "fax", "website", "linkedin", "github", "portfolio"}

# Section headings and job titles must never be mistaken for a person's name.
CV_SECTION_WORDS = {
    "curriculum", "vitae", "resume", "résumé", "lebenslauf", "cv", "profile", "summary", "objective", "experience",
    "employment", "history", "education", "academic", "background", "skills", "skill",
    "qualifications", "languages", "language", "certifications", "certificates", "projects",
    "interests", "references", "contact", "details", "personal", "professional", "key",
    "other", "relevant", "about", "achievements", "awards", "publications", "training",
    "courses", "volunteering", "competencies", "competence", "expertise", "proficiencies",
}

CV_ROLE_WORDS = {
    "senior", "junior", "lead", "head", "chief", "principal", "staff", "associate", "assistant",
    "deputy", "executive", "officer", "manager", "management", "director", "engineer",
    "engineering", "developer", "programmer", "architect", "scientist", "analyst", "analytics",
    "consultant", "consulting", "advisor", "adviser", "specialist", "coordinator",
    "administrator", "researcher", "research", "intern", "trainee", "graduate", "student",
    "teacher", "lecturer", "professor", "tutor", "designer", "technician", "accountant",
    "auditor", "lawyer", "attorney", "nurse", "doctor", "pharmacist", "driver", "marketer",
    "sales", "marketing", "product", "project", "program", "programme", "business", "finance",
    "financial", "software", "data", "machine", "learning", "science", "quantitative", "quant",
    "risk", "portfolio", "investment", "banking", "energy", "climate", "policy", "strategy",
    "operations", "logistics", "human", "resources", "recruiter", "communications", "writer",
    "editor", "photographer", "artist", "chef", "welder", "electrician", "plumber", "mechanic",
    "supervisor", "foreman", "fitter", "operator", "midwife", "physician", "surgeon", "dentist",
    "psychologist", "counselor", "counsellor", "social", "worker", "trainer", "instructor",
    "coach", "freelance", "remote", "available", "open", "backend", "frontend", "fullstack",
    "devops", "platform", "cloud", "security", "systems", "infrastructure",
    "chemist", "economist", "statistician", "biologist", "physicist",
}

COUNTRY_WORDS = (
    "nigeria", "germany", "ghana", "kenya", "south africa", "tanzania", "uganda", "rwanda",
    "ethiopia", "senegal", "cameroon", "ivory coast", "côte d'ivoire", "benin", "togo", "mali",
    "zambia", "zimbabwe", "botswana", "namibia", "malawi", "mozambique", "egypt", "morocco",
    "tunisia", "algeria", "libya", "sudan", "somalia", "eritrea", "liberia", "sierra leone",
    "gambia", "guinea", "burkina faso", "niger", "chad", "gabon", "congo", "angola", "lesotho",
    "eswatini", "swaziland", "mauritius", "madagascar", "cape verde", "united kingdom", "uk",
    "england", "scotland", "wales", "ireland", "france", "spain", "portugal", "italy", "greece",
    "netherlands", "holland", "belgium", "luxembourg", "switzerland", "austria", "denmark",
    "sweden", "norway", "finland", "iceland", "poland", "czech", "slovakia", "hungary",
    "romania", "bulgaria", "croatia", "serbia", "slovenia", "bosnia", "albania", "estonia",
    "latvia", "lithuania", "ukraine", "russia", "turkey", "cyprus", "malta", "usa",
    "united states", "canada", "mexico", "brazil", "argentina", "chile", "colombia", "peru",
    "venezuela", "ecuador", "bolivia", "uruguay", "paraguay", "costa rica", "panama", "cuba",
    "jamaica", "india", "pakistan", "bangladesh", "sri lanka", "nepal", "china", "japan",
    "korea", "singapore", "malaysia", "indonesia", "philippines", "vietnam", "thailand",
    "cambodia", "myanmar", "australia", "new zealand", "united arab emirates", "uae", "qatar",
    "saudi arabia", "kuwait", "bahrain", "oman", "jordan", "lebanon", "israel", "iran", "iraq",
    "kazakhstan", "europe", "africa", "asia", "north america", "latin america",
)

CITY_WORDS = (
    "madrid", "barcelona", "valencia", "seville", "sevilla", "bilbao", "málaga", "malaga", "zaragoza",
    "berlin", "munich", "münchen", "frankfurt", "hamburg", "cologne", "köln", "stuttgart", "düsseldorf",
    "erlangen", "bonn", "oberursel", "paris", "lyon", "marseille", "toulouse", "london", "manchester",
    "edinburgh", "birmingham", "bristol", "cambridge", "oxford", "dublin", "amsterdam", "rotterdam",
    "utrecht", "brussels", "zurich", "zürich", "geneva", "genève", "basel", "bern", "vienna", "wien",
    "lisbon", "lisboa", "porto", "milan", "milano", "rome", "roma", "turin", "copenhagen", "københavn",
    "aarhus", "odense", "stockholm", "gothenburg", "malmö", "oslo", "helsinki", "warsaw", "kraków",
    "prague", "budapest", "bucharest", "athens", "lagos", "abuja", "kano", "ibadan", "port harcourt",
    "kaduna", "zaria", "jos", "asaba", "accra", "kumasi", "nairobi", "mombasa", "kampala", "kigali",
    "dar es salaam", "addis ababa", "johannesburg", "cape town", "durban", "pretoria", "cairo",
    "alexandria", "casablanca", "rabat", "tunis", "dakar", "abidjan", "new york", "san francisco",
    "los angeles", "chicago", "boston", "seattle", "austin", "washington", "atlanta", "denver",
    "toronto", "vancouver", "montreal", "ottawa", "mexico city", "ciudad de méxico", "monterrey",
    "guadalajara", "bogotá", "bogota", "medellín", "buenos aires", "santiago", "lima", "são paulo",
    "sao paulo", "rio de janeiro", "montevideo", "sydney", "melbourne", "brisbane", "auckland",
    "tokyo", "osaka", "seoul", "singapore", "hong kong", "taipei", "dubai", "abu dhabi", "doha",
    "riyadh", "bengaluru", "bangalore", "mumbai", "delhi", "hyderabad", "pune", "chennai",
)


def _normalize_tab_line(line: str) -> str:
    """Convert field-separating DOCX tabs into ` | `, keeping indentation and table tabs as spaces."""
    if "\t" not in line:
        return line
    stripped = line.lstrip(" \t")
    if not stripped:
        return ""
    # Bullet + tab ("•\tBuilt...") or "Label:\tValue" uses a tab for alignment, not column piping.
    stripped = re.sub(r"^([•●○◦▪▫‣*·–—-])\t+", r"\1 ", stripped)
    stripped = re.sub(r"^([^:\t|]{1,28}:)\t+", r"\1 ", stripped)
    if "\t" not in stripped:
        return stripped
    tab_parts = [part.strip() for part in stripped.split("\t") if part.strip()]
    if len(tab_parts) >= 2:
        lower_tail = [part.lower().strip(".,;:()[]") for part in tab_parts[1:]]
        if any(token in LANGUAGE_COLUMNS or token in LANGUAGE_LEVELS for token in lower_tail):
            return "   ".join(tab_parts)
        return " | ".join(tab_parts)
    return " ".join(tab_parts)


def normalize_cv_text(text: str) -> str:
    """Clean Markdown formatting, bullets, tabs and tight `|` delimiters without losing evidence."""
    raw = normalize_text(text)
    cleaned_lines: list[str] = []
    in_code_fence = False
    for raw_line in raw.split("\n"):
        trimmed = raw_line.strip()
        if trimmed.startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if not trimmed or re.fullmatch(r"(?:---+|\*\*\*+|___+)", trimmed):
            cleaned_lines.append("")
            continue
        line = _normalize_tab_line(raw_line)
        if not in_code_fence:
            line = re.sub(r"^\s*#{1,6}\s+", "", line)
            line = re.sub(r"^\s*(?:[*•●○◦▪▫‣]|-(?=\s))\s+", "• ", line)
            line = re.sub(r"\[([^\[\]\n]+)\]\([^()\s]+\)", r"\1", line)
            line = re.sub(r"\*\*([^\n*]+?)\*\*", r"\1", line)
            line = re.sub(r"(?<![A-Za-z0-9])__([^\n_]+?)__(?![A-Za-z0-9])", r"\1", line)
            line = re.sub(r"(?<!\*)\*([^\s*][^*\n]*?[^\s*]|[^\s*])\*(?!\*)", r"\1", line)
            line = re.sub(r"(?<![\w@./-])_([^\s_][^_\n]*?[^\s_]|[^\s_])_(?![\w@./-])", r"\1", line)
            line = re.sub(r"`([^`\n]+?)`", r"\1", line)
        line = line.replace("│", "|")
        if "|" in line:
            line = re.sub(r"\s*\|\s*", " | ", line).strip()
        line = re.sub(r"[ \t]+", " ", line).strip()
        cleaned_lines.append(line)
    # Collapse runs of multiple blank lines down to a single blank line.
    collapsed: list[str] = []
    for line in cleaned_lines:
        if line == "" and (not collapsed or collapsed[-1] == ""):
            continue
        collapsed.append(line)
    while collapsed and collapsed[-1] == "":
        collapsed.pop()
    return "\n".join(collapsed)


def _is_standalone_email_or_page_line(line: str) -> bool:
    if re.match(r"^Page(?:\s*\|\s*|\s+)\d+(?:\s*(?:of|/)\s*\d+)?$", line, flags=re.I):
        return True
    if "@" not in line or not EMAIL_RE.search(line):
        return False
    without_label = re.sub(r"^\s*(?:e-?mail(?:\s+address)?|mail)\s*[:|\-–]?\s*", "", line, flags=re.I)
    remainder = EMAIL_RE.sub(" ", without_label)
    remainder = re.sub(r"[\s,;:|·•()\[\]<>-]+", "", remainder)
    return remainder == ""


def cv_lines(text: str) -> list[str]:
    # Normalise Markdown, tight pipes and zero-width characters while keeping role `@` and contact header lines.
    normalized = normalize_cv_text(text)
    return [line for line in normalized.splitlines() if line and not _is_standalone_email_or_page_line(line)]


def _is_known_place_phrase(value: str) -> bool:
    lowered = value.lower().strip(" .,;·|-")
    if not lowered:
        return False
    return any(re.search(rf"(?<!{LETTER})" + re.escape(place) + rf"(?!{LETTER})", lowered) for place in COUNTRY_WORDS + CITY_WORDS)


def _line_has_contact_tail(line: str) -> bool:
    """True when a `|` / `·` header line carries email, phone, link, or location alongside a name."""
    parts = [part.strip() for part in re.split(r"[|·•]", line) if part.strip()]
    if len(parts) < 2 or DATE_PATTERN.search(line):
        return False
    tail = " | ".join(parts[1:])
    if EMAIL_RE.search(tail) or "http" in tail.lower() or "linkedin.com" in tail.lower() or "github.com" in tail.lower():
        return True
    if extract_phone(tail):
        return True
    return any(_is_known_place_phrase(piece) for piece in parts[1:])


def name_candidate(line: str) -> str:
    """Return the line when it reads like a person's name, otherwise an empty string."""
    pieces = [line, re.split(r"[,;(]", line)[0]]
    if _line_has_contact_tail(line):
        first_cell = re.split(r"[|·•]", line)[0].strip()
        pieces.append(first_cell)
        pieces.append(re.split(r"[,;(]", first_cell)[0].strip())
    all_section_keys = CV_SECTION_WORDS | {
        heading_key(h)
        for h in EXPERIENCE_HEADINGS + EDUCATION_HEADINGS + SECTION_BREAKS + SKILL_HEADINGS + LANGUAGE_HEADINGS
    }
    for piece in pieces:
        candidate = re.sub(r"[™®©]", "", piece)
        candidate = re.sub(r"\s+", " ", candidate).strip(" ,;:|•·-")
        if not candidate or not 4 <= len(candidate) <= 70:
            continue
        if any(char.isdigit() for char in candidate) or "http" in candidate.lower():
            continue
        if any(char in candidate for char in ":|/\\()[]{}<>*&+=%$#@"):
            continue
        words = candidate.split()
        # Reject letter-spaced headings ("P R O F I L E", "C V", "S K I L L S").
        if all(len(word.strip(".'-")) <= 1 for word in words):
            continue
        if sum(1 for word in words if len(word) == 1 and word.isalpha()) >= 2 and all(len(word) <= 2 for word in words):
            continue
        if heading_key(candidate) in all_section_keys:
            continue
        # Strip trailing credentials ("Ricky Sambo Macharm PEM"), while keeping leading honorifics ("Dr.").
        lead_count = 0
        while lead_count < len(words) and words[lead_count].lower().strip(".'-") in HONORIFIC_WORDS:
            lead_count += 1
        while len(words) - lead_count > 2 and (
            words[-1].lower().strip(".'-") in CREDENTIAL_WORDS
            or (words[-1].isupper() and 2 <= len(words[-1]) <= 5 and not all(w.isupper() for w in words[lead_count:-1]))
        ):
            words = words[:-1]
        # Also handle ALL-CAPS name with a known trailing credential ("PRIYA RAMAN MBA").
        while len(words) - lead_count > 2 and words[-1].lower().strip(".'-") in CREDENTIAL_WORDS:
            words = words[:-1]
        core_words = words[lead_count:]
        candidate = " ".join(words)
        if not (2 <= len(core_words) <= 5 and len(words) <= 6):
            continue
        if not all(NAME_WORD.fullmatch(word) for word in words):
            continue
        if any(not word[:1].isupper() and word.lower().strip(".'-") not in NAME_PARTICLES for word in core_words):
            continue
        if sum(1 for word in core_words if word[:1].isupper()) < 2:
            continue
        lowered_core = {word.lower().strip(".'-") for word in core_words}
        if lowered_core & CV_SECTION_WORDS or lowered_core & CV_ROLE_WORDS or lowered_core & CV_LABEL_WORDS:
            continue
        if ORG_WORDS.search(candidate) or _is_known_place_phrase(candidate):
            continue
        return candidate
    return ""


def parsed_name(lines: list[str]) -> str:
    # 1. An explicit label: "Name: Jane Doe". Anything after a comma is a title, not the name.
    for line in lines[:30]:
        labelled = re.match(r"^\s*(?:full\s+name|candidate\s+name|name)\b\s*[:|\-–]\s*(.+)$", line, flags=re.I)
        if not labelled:
            # Also handle "Personal Data ... Name: Jane Doe" where Name is followed by ':' or whitespace.
            if not re.match(r"^\s*name\b", line, flags=re.I):
                continue
            candidate_raw = re.sub(r"^\s*name\b\s*[:|\-–]?\s*", "", line, flags=re.I).strip()
        else:
            candidate_raw = labelled.group(1).strip()
        if not candidate_raw or candidate_raw == line:
            continue
        candidate_raw = re.split(r"[,;(]", candidate_raw)[0].strip(" .'-")
        words = candidate_raw.split()
        lead_count = 0
        while lead_count < len(words) and words[lead_count].lower().strip(".'-") in HONORIFIC_WORDS:
            lead_count += 1
        while len(words) - lead_count > 2 and (words[-1].lower().strip(".'-") in CREDENTIAL_WORDS or (words[-1].isupper() and 2 <= len(words[-1]) <= 5)):
            words = words[:-1]
        candidate = " ".join(words)
        if re.fullmatch(rf"{LETTER}(?:{LETTER}|[ .'\-]){{2,69}}", candidate):
            return candidate
    # 2. A "CV" / "Resume" / "Curriculum Vitae" heading with the name underneath it.
    doc_titles = {"curriculum", "vitae", "curriculum vitae", "cv", "resume", "résumé", "lebenslauf"}
    for index, line in enumerate(lines[:15]):
        if line.lower().strip(" :#-") in doc_titles and index + 1 < len(lines):
            for offset in (1, 2):
                if index + offset < len(lines):
                    candidate = name_candidate(lines[index + offset])
                    if candidate:
                        return candidate
    # 3. The common case: the name sits near the top. Score candidates instead of trusting the first match.
    best, best_score = "", 0
    for index, line in enumerate(lines[:12]):
        candidate = name_candidate(line)
        if not candidate:
            continue
        words = candidate.split()
        core_count = sum(1 for word in words if word.lower().strip(".'-") not in HONORIFIC_WORDS)
        score = 3 if index == 0 else (2 if index <= 2 else 1)
        score += 1 if candidate.isupper() else 0
        score += 1 if 2 <= core_count <= 4 else 0
        if score > best_score:
            best, best_score = candidate, score
    if best_score >= 3:
        return best
    # 4. Left-sidebar two-column fallback: when the left sidebar held Contact/Skills/Languages,
    #    the candidate's name sits at the top of the main column right before a headline or Experience.
    non_name_headings = {
        heading_key(h)
        for h in SKILL_HEADINGS + LANGUAGE_HEADINGS + EXPERIENCE_HEADINGS + EDUCATION_HEADINGS
        + ("certifications", "certificates", "projects", "publications", "references", "referees", "interests", "hobbies", "awards")
    }
    opener_headings = {heading_key(h) for h in EXPERIENCE_HEADINGS + ("profile", "summary", "professional summary", "about")}
    in_section = False
    for index, line in enumerate(lines[:45]):
        key = heading_key(clean_cv_line(line))
        if key in non_name_headings:
            if key in {heading_key(h) for h in EXPERIENCE_HEADINGS + EDUCATION_HEADINGS}:
                break
            in_section = True
            continue
        if key in {"contact", "personaldata", "personaldetails"}:
            in_section = False
            continue
        candidate = name_candidate(line)
        if not candidate:
            continue
        if not in_section:
            return candidate
        if index + 1 < len(lines):
            next_line = lines[index + 1]
            next_key = heading_key(clean_cv_line(next_line))
            next_words = {w.lower().strip(".,;:|") for w in next_line.split()}
            if next_key in opener_headings or (next_words & CV_ROLE_WORDS) or EMAIL_RE.search(next_line):
                return candidate
    return ""


def clean_location(line: str) -> str:
    """Trim a header line down to the place itself, dropping phones and separators."""
    value = re.split(r"[·|•]", line)[0]
    value = re.sub(r"\s*[-–—]?\s*\(?\+?\d[\d ()/-]{6,}\d\)?.*$", "", value)
    return value.strip(" ,;·|-")


def parsed_location(lines: list[str]) -> str:
    for index, line in enumerate(lines[:35]):
        labelled = re.match(r"^(?:address|location|based in|residence|city|town)\s*[:|\-]\s*(.+)$", line, re.I)
        if not labelled or len(labelled.group(1).strip()) > 120:
            continue
        value = clean_location(labelled.group(1).strip()).strip(" .,;·|-")
        for extra in lines[index + 1:index + 3]:
            # A postal address that wraps keeps going on the next line.
            continuation = clean_cv_line(extra)
            if not continuation or ":" in continuation or len(continuation) > 60 or any(char.isdigit() for char in continuation):
                break
            if re.search(r"[.!?]\s*$", value):
                break
            value = clean_cv_line(f"{value}, {continuation}").strip(" .,;·|-")
        pieces = [piece.strip() for piece in value.split(",") if piece.strip()]
        # A full postal address is not a useful location: keep the town and region.
        if len(pieces) >= 3 and not any(char.isdigit() for char in pieces[-1]):
            value = ", ".join(pieces[-2:])
        return value
    for line in lines[:25]:
        if len(line) > 160 or DATE_PATTERN.search(line):
            continue
        for piece in re.split(r"[|·•]", line):
            value = re.sub(r"^[A-Za-z][A-Za-z #/()'-]{1,26}:\s*", "", clean_location(piece))
            if not 3 <= len(value) <= 60 or "@" in value or any(char.isdigit() for char in value) or "http" in value.lower():
                continue
            if {w.lower().strip(".,") for w in value.split()} & (CV_ROLE_WORDS | CV_SECTION_WORDS):
                continue
            if _is_known_place_phrase(value):
                return value
    for line in lines[:15]:
        head, separator, tail = line.partition(",")
        if separator and tail.strip().lower().strip(" .") in COUNTRY_WORDS:
            return clean_location(line)
    return ""


def clean_cv_line(value: str) -> str:
    return re.sub(r"\s+", " ", value.replace("│", "|").replace("", "").replace("•", "").strip(" -|•")).strip()


def heading_key(line: str) -> str:
    """Normalise a heading for comparison; also collapses letter-spaced headings."""
    return re.sub(r"[^a-z&/]", "", line.lower())


EXPERIENCE_HEADINGS = (
    "work experience", "professional experience", "employment experience", "experience",
    "employment history", "career history", "work history", "professional background",
    "relevant experience", "related professional experience", "regional/international experience",
)
EDUCATION_HEADINGS = (
    "academic background", "acad. background", "education", "education and training",
    "academic qualifications", "academic record", "education & certifications", "qualifications",
)
LANGUAGE_HEADINGS = ("languages", "language skills", "language proficiency", "spoken languages")
SECTION_BREAKS = (
    *EXPERIENCE_HEADINGS,
    "academic background", "acad. background", "education", "education and training", "education & certifications", "languages",
    "language skills", "language proficiency", "spoken languages", "certifications", "certificates", "publications",
    "projects", "interests", "hobbies", "references", "core competencies", "core competence", "skills",
    "key skills", "technical skills", "key qualifications", "profile", "summary", "awards", "training", "courses",
    "volunteering", "additional information", "additional training", "affiliations",
    "additional training, experience and affiliations", "computer/internet proficiency",
    "computer skills", "computer proficiency", "personal data", "personal details", "contact",
    "other relevant", "other relevant information", "referees", "regional/international experience",
    "regional experience", "international experience",
)

# Headings that are distinctive enough to recognise as a single word at the start of a line.
DISTINCTIVE_HEADINGS = {
    "languages", "language", "education", "skills", "profile", "summary", "interests", "references",
    "referees", "certifications", "certificates", "publications", "awards", "hobbies", "training",
    "courses", "qualifications", "affiliations",
}

# Bullets come in many glyphs: Word and PDF exports use ●, ▪, ‣ as often as •.
BULLET_RE = re.compile(r"^(?:[•●○◦▪▫‣·*·–—]|o\s|-)\s*(.+)$")

# Month names (English + common Spanish/French/German abbreviations) paired with a 4-digit year.
_MONTH_TOKEN = (
    r"(?:Jan(?:uary|v)?|Feb(?:ruary|rero)?|Févr(?:ier)?|Mar(?:ch|zo|s)?|Mär(?:z)?|"
    r"Apr(?:il)?|Abr(?:il)?|Avr(?:il)?|May(?:o)?|Mai|Jun(?:e|io)?|Juin|"
    r"Jul(?:y|io)?|Juil(?:let)?|Aug(?:ust)?|Ago(?:sto)?|Août|"
    r"Sep(?:t(?:ember)?|tiembre)?|Oct(?:ober|ubre)?|Okt(?:ober)?|"
    r"Nov(?:ember|iembre)?|Dec(?:ember)?|Dic(?:iembre)?|Déc(?:embre)?|Ene(?:ro)?)"
)
_DATE_ENDPOINT = rf"(?:\b{_MONTH_TOKEN}\.?\s+(?:19|20)\d{{2}}\b|(?:0?[1-9]|1[0-2])[/.-](?:19|20)\d{{2}}\b|\b(?:19|20)\d{{2}}\b)"
DATE_RANGE = (
    rf"{_DATE_ENDPOINT}\s*(?:[–—−-]|\bto\b)\s*"
    rf"(?:{_DATE_ENDPOINT}|\b(?:till\s+date|to\s+date|present|current|now|date|actualidad|heute)\b)"
)
DATE_PATTERN = re.compile(DATE_RANGE, re.I)

ORG_WORDS = re.compile(
    r"\b(?:GmbH|AG|Ltd|Limited|Inc|LLC|PLC|S\.L\.|S\.A\.|B\.V\.|ApS|A/S|SAS|SARL|"
    r"University|Universidad|Universit[äa]t|Université|College|Institute|Instituto|Polytechnic|"
    r"Foundation|Group|Bank|Ministry|Authority|Company|Corp|Corporation|Agency|Department|Trust|Labs|Laboratories|Hospital)\b",
    re.I,
)
ROLE_WORDS = re.compile(
    r"^(?:Senior|Head|Chief|Lead|Principal|Staff|Junior|Deputy|Assistant|Associate|Research|Researcher|"
    r"Manager|Director|Coordinator|Advisor|Engineer|Scientist|Analyst|Developer|Architect|Consultant|"
    r"Specialist|Officer|Teacher|Lecturer|Professor|Intern|Trainee|Project|Programme|Program|Operations|"
    r"Software|Backend|Frontend|Full[- ]?Stack|Data|Machine|Quantitative|Product|Designer)\b",
    re.I,
)


def heading_remainder(line: str, wanted: set[str]) -> str | None:
    """When a heading shares its line with the content after it, return that content.

    Two-column PDFs print `Work Experience   Africa Partnerships Energy Coordinator`
    on one line; the heading has to be recognised without swallowing the job title.
    """
    words = line.split()
    for count in range(min(4, len(words) - 1), 0, -1):
        prefix = " ".join(words[:count])
        key = heading_key(prefix.rstrip(":|·-"))
        if key not in wanted:
            continue
        if count == 1:
            # A single generic word ("Experience Manager | Acme") is a job title, not a heading.
            follows = line[len(prefix):]
            if follows[:1] not in {":", "|", "·"} and key not in DISTINCTIVE_HEADINGS:
                continue
        return " ".join(words[count:])
    return None


def section_start(lines: list[str], names: tuple[str, ...], after: int = 0) -> tuple[int, str] | None:
    """The first heading line, plus anything sharing that line with it."""
    wanted = {heading_key(name) for name in names}
    for index in range(after, len(lines)):
        line = lines[index]
        if len(line) > 120 or BULLET_RE.match(line.strip()):
            continue
        if heading_key(line) in wanted:
            return index, ""
        remainder = heading_remainder(line, wanted)
        if remainder:
            return index, remainder
    return None


def section_index(lines: list[str], names: tuple[str, ...], after: int = 0) -> int | None:
    """Index of the first heading line naming one of `names`, searched from `after`."""
    found = section_start(lines, names, after)
    return found[0] if found else None


def split_trailing_place(value: str) -> tuple[str, str]:
    """Peel a trailing "City, Country" off an organisation or school name."""
    cleaned = re.sub(r"\b([A-Z][\w'’-]*(?:, [A-Z][\w'’-]*)?)\s+\1\b", r"\1", clean_cv_line(value))
    pieces = [piece.strip() for piece in cleaned.split(",") if piece.strip()]
    if len(pieces) < 2:
        return cleaned, ""
    take = 2 if len(pieces) >= 3 and pieces[-1].lower().strip(".") in COUNTRY_WORDS else 1
    return clean_cv_line(", ".join(pieces[:-take])), clean_cv_line(", ".join(pieces[-take:]))


WORK_MODES = ("hybrid", "remote", "on-site", "onsite", "part-time", "parttime", "full-time", "fulltime",
              "contract", "permanent", "temporary", "freelance", "internship", "working remotely")


def strip_work_mode(value: str) -> str:
    """Drop a trailing work-mode word ("· Hybrid", "Remote") from a header line."""
    cleaned = clean_cv_line(value)
    while cleaned:
        trimmed = re.sub(r"(?:^|[\s·|,\-]+)(?:" + "|".join(re.escape(mode) for mode in WORK_MODES) + r")\s*$", "", cleaned, flags=re.I).strip(" ,;·|-")
        if trimmed == cleaned:
            return cleaned
        cleaned = trimmed
    return cleaned


def _split_role_and_org_segment(segment: str) -> tuple[str, str]:
    """Split a single segment on ` @ `, em/en-dash, ` - ` or `: ` when present."""
    if not EMAIL_RE.search(segment) and re.search(r"\s+@\s*|\s*@\s+", segment):
        left, right = re.split(r"\s+@\s*|\s*@\s+", segment, maxsplit=1)
        return clean_cv_line(left), clean_cv_line(right)
    parts = re.split(r"\s*[—–]\s*|\s+-\s+|:\s+", segment, maxsplit=1)
    return clean_cv_line(parts[0]), clean_cv_line(parts[1]) if len(parts) > 1 else ""


def split_role_header(header: str, date_pattern: re.Pattern) -> tuple[str, str, str]:
    """Split "Title — Organisation, City (2022 – Present)" or "Title | Org | Dates | City"."""
    text = strip_work_mode(re.sub(r"\(\s*\)|\[\s*\]", " ", date_pattern.sub(" ", header)))
    # Date-led entries often write "2017-Date: Employer — Role". Removing the date must
    # also remove its separator, otherwise the empty text before ':' becomes the title.
    text = re.sub(r"^\s*[:|·–—-]+\s*", "", text)
    organisation = location = ""

    if "|" in text:
        pipe_parts = [strip_work_mode(clean_cv_line(part)) for part in text.split("|")]
        pipe_parts = [part for part in pipe_parts if part]
        if len(pipe_parts) >= 3:
            title, inline_org = _split_role_and_org_segment(pipe_parts[0])
            if inline_org:
                organisation = inline_org
                location = ", ".join(pipe_parts[1:])
            else:
                organisation = pipe_parts[1]
                location = ", ".join(pipe_parts[2:])
            return strip_work_mode(title), clean_cv_line(organisation), strip_work_mode(location)
        if len(pipe_parts) == 2:
            left_title, left_org = _split_role_and_org_segment(pipe_parts[0])
            if left_org:
                return strip_work_mode(left_title), clean_cv_line(left_org), strip_work_mode(pipe_parts[1])
            title = pipe_parts[0]
            organisation, location = split_trailing_place(pipe_parts[1])
            return strip_work_mode(title), organisation, strip_work_mode(location)
        text = pipe_parts[0] if pipe_parts else ""

    # A bracket that is not a date carries the organisation: "Title (Organisation, City)" —
    # but only when no separator ("|", "—", ":", "@") already split title from organisation.
    inside = re.search(r"\(([^()]*)\)", text)
    separator = re.search(r"[|—–]|\s-\s|:\s|\s@\s", text)
    if inside and inside.group(1).strip() and (separator is None or separator.start() > inside.start()):
        title = clean_cv_line(text[:inside.start()])
        organisation = clean_cv_line(inside.group(1))
        trailing = clean_cv_line(text[inside.end():])
        if trailing:
            organisation = clean_cv_line(f"{organisation} {trailing}")
        organisation, location = split_trailing_place(organisation)
    else:
        text = re.sub(r"\(\s*\)|\[\s*\]", " ", text)   # the brackets a removed date left behind
        text = re.sub(r"\)\s*\S+$", "", text)          # text glued after the closing bracket
        text = re.sub(r"[()\[\]]", " ", text)
        text = re.sub(r"\s+", " ", text).strip(" -–—·|,.;")
        title, organisation = _split_role_and_org_segment(text)
        # Handle "Role, Employer (Dates) — City" where the dash only separated a bare city.
        if organisation and "," in title and "," not in organisation and len(organisation.split()) <= 2 and looks_like_place(organisation):
            comma_parts = [part.strip() for part in title.split(",") if part.strip()]
            if len(comma_parts) == 2 and (ROLE_WORDS.search(comma_parts[0]) or {w.lower() for w in comma_parts[0].split()} & CV_ROLE_WORDS):
                location = organisation
                title, organisation = comma_parts[0], comma_parts[1]
            else:
                organisation, location = split_trailing_place(organisation)
        elif not organisation and "," in title:
            # Handle "2017–now  Chief Chemist, Sahel Labs, Abuja" when comma-separated.
            comma_parts = [part.strip() for part in title.split(",") if part.strip()]
            if len(comma_parts) >= 3 and (ROLE_WORDS.search(comma_parts[0]) or {w.lower() for w in comma_parts[0].split()} & CV_ROLE_WORDS) and _is_known_place_phrase(comma_parts[-1]):
                title = comma_parts[0]
                organisation = ", ".join(comma_parts[1:-1])
                location = comma_parts[-1]
            elif len(comma_parts) == 2 and ROLE_WORDS.search(comma_parts[0]) and ORG_WORDS.search(comma_parts[1]):
                title, organisation = comma_parts[0], comma_parts[1]
        else:
            organisation, location = split_trailing_place(organisation)
    return strip_work_mode(title), organisation, strip_work_mode(location)


# A frequent Nigerian and international-CV convention is: "Dates: Employer, place — Role".
# Swap only when the right-hand side clearly starts like a role and the left can safely be
# split into an employer plus place (or explicitly carries an organisation legal suffix).
EMPLOYER_FIRST_ROLE = re.compile(
    r"^(?:assistant|associate|campus|chief|coordinator|data|director|electrical|engineer|head|"
    r"lead|manager|officer|principal|project|programme|program|research|researcher|scientist|"
    r"analyst|developer|architect|consultant|senior|junior|staff|specialist)\b",
    re.I,
)
ROLE_CONTINUATION = re.compile(
    r"^(?:advisor|analyst|architect|associate|coordinator|consultant|director|engineer|"
    r"i{1,3}|manager|officer|scientist|specialist|supervisor|technician)\b",
    re.I,
)


def correct_employer_first_header(title: str, organisation: str, location: str) -> tuple[str, str, str]:
    title_is_role = bool(EMPLOYER_FIRST_ROLE.search(title)) and not bool(ORG_WORDS.search(title))
    if not title or not organisation or title_is_role or not EMPLOYER_FIRST_ROLE.search(organisation):
        return title, organisation, location
    employer, inferred_location = split_trailing_place(title)
    if inferred_location:
        return organisation, employer, location or inferred_location
    if ORG_WORDS.search(title):
        return organisation, title, location
    return title, organisation, location


def looks_like_place(line: str) -> bool:
    value = strip_work_mode(clean_cv_line(line))
    if not 3 <= len(value) <= 45 or any(char.isdigit() for char in value) or "@" in value:
        return False
    if ORG_WORDS.search(value) or "|" in line or "—" in line or "–" in line:
        return False
    words = {w.lower().strip(".,;:") for w in value.split()}
    if words & CV_ROLE_WORDS or words & CV_SECTION_WORDS or len(value.split()) > 4:
        return False
    return _is_known_place_phrase(value)


INSTITUTION_RE = re.compile(
    r"\b(?:Universit\w*|Universidad\w*|Universit[äa]t\w*|Université\w*|Institute|Instituto|"
    r"College|Polytechnic|Politécnica|School|Escuela|Academy|Hochschule|TU|ETH|EPFL|Seminary|Faculty|Campus)\b",
    re.I,
)


def institution_below(section: list[str], start: int) -> tuple[str, str]:
    """The school named on one of the lines after a qualification line."""
    for line in section[start:start + 4]:
        clean = clean_cv_line(line)
        if not clean or len(clean) > 120 or DATE_PATTERN.search(clean):
            continue
        if INSTITUTION_RE.search(clean):
            clean = re.sub(r"\b(?:P\.?\s?M\.?\s?B\.?|PMB)\b.*$", "", clean, flags=re.I)
            return split_trailing_place(clean)
    return "", ""


def absorb_bleed(rows: list[str]) -> list[str]:
    """A line that opens with a date and continues in prose is the tail of the entry above.

    A two-column PDF keeps printing the right column while the left column has already
    moved on to the next date ("10/2020 – 10/2022   and other GET.transform donors).").
    """
    merged: list[str] = []
    for line in rows:
        clean = clean_cv_line(line)
        lead = re.match(r"^(" + DATE_RANGE + r")\s+(\S.*)$", clean, re.I)
        if lead and merged:
            tail = lead.group(2)
            previous = clean_cv_line(merged[-1])
            if tail[:1].islower() or previous[-1:] in {",", "(", "-", "–", "—", ":"}:
                merged[-1] = clean_cv_line(f"{merged[-1]} {tail}")
                merged.append(lead.group(1))
                continue
        merged.append(line)
    return merged


def _date_line_meta_location(line: str, date_pattern: re.Pattern) -> tuple[bool, str]:
    """Check whether a dated line holds only dates (+ optional location/work-mode) and no role/employer."""
    without_dates = re.sub(r"\(\s*\)|\[\s*\]", " ", date_pattern.sub(" ", line))
    cleaned = strip_work_mode(clean_cv_line(without_dates)).strip(" ,;:|·•–—-")
    if not cleaned:
        return True, ""
    if looks_like_place(cleaned):
        return True, cleaned
    return False, ""


def _is_pre_date_header_line(chunk: list[str], index: int, date_pattern: re.Pattern) -> bool:
    """True when `chunk[index]` is a role/employer header line rather than a bullet or wrapped bullet tail."""
    raw = chunk[index].strip()
    cleaned = clean_cv_line(raw)
    if not cleaned or len(cleaned) > 120 or BULLET_RE.match(raw) or date_pattern.search(raw):
        return False
    if not cleaned[:1].isupper() or cleaned.endswith(("!", "?")):
        return False
    has_header_sep = bool(re.search(r"[|—–]|\s@\s", cleaned))
    ends_abbrev = bool(re.search(r"(?:\b[A-Z]\.|Inc\.|Ltd\.|Corp\.|Co\.|LLC\.|PLC\.)$", cleaned, re.I))
    if cleaned.endswith(".") and not has_header_sep and not ends_abbrev:
        return False
    # Make sure it is not a wrapped continuation of an unfinished bullet right above it.
    if index > 0 and BULLET_RE.match(chunk[index - 1].strip()):
        prev_bullet = clean_cv_line(chunk[index - 1])
        has_header_structure = bool(
            re.search(r"[|—–]|\s@\s|\s-\s", cleaned)
            or ORG_WORDS.search(cleaned)
            or ROLE_WORDS.search(cleaned)
            or ({w.lower().strip(".,;:") for w in cleaned.split()} & CV_ROLE_WORDS)
        )
        if not prev_bullet.endswith((".", ";", "!")) and not has_header_structure:
            return False
    return True


def parse_work_experience(lines: list[str]) -> list[dict]:
    found = section_start(lines, EXPERIENCE_HEADINGS)
    if not found:
        return []
    start, remainder = found
    if remainder:
        # The heading shared its line with the first role's title.
        lines = list(lines)
        lines[start] = remainder
    non_exp_breaks = tuple(h for h in SECTION_BREAKS if heading_key(h) not in {heading_key(e) for e in EXPERIENCE_HEADINGS})
    end = section_index(lines, non_exp_breaks, start + 1) or len(lines)
    chunk = absorb_bleed(lines[start + 1:end])
    date_pattern = DATE_PATTERN
    boundaries = [index for index, line in enumerate(chunk) if date_pattern.search(line)]
    records: list[dict] = []

    def collect_bullets(segment: list[str]) -> list[str]:
        bullets: list[str] = []
        current = ""
        for line in segment:
            clean = clean_cv_line(line)
            if not clean:
                continue
            marker = BULLET_RE.match(line.strip())
            if marker:
                if current:
                    bullets.append(current)
                current = clean_cv_line(marker.group(1))
            elif current and len(current) < 220:
                current = clean_cv_line(current + " " + clean)
            elif current:
                bullets.append(current)
                current = clean
        if current:
            bullets.append(current)
        return bullets[:7]

    # Some two-column PDFs put the first role on the same line as the section heading.
    # An exact heading has no lead role. In particular, stripping "professional experience"
    # from "RELATED PROFESSIONAL EXPERIENCE" must not turn "RELATED" into a job title.
    lead_raw = remainder
    lead_title, lead_org, lead_location = split_role_header(lead_raw.strip(" |·-"), date_pattern)
    consumed: set[int] = set()

    # Pre-claim header lines sitting immediately above date-only / date+location lines
    # ("Role — Employer" on line N, "Jan 2020 – Mar 2023 | Madrid" on line N+1) so Role N's
    # bullet collector never swallows or steals Role N+1's header.
    pre_headers: dict[int, list[int]] = {}
    claimed_lines: set[int] = set()
    for pos, boundary in enumerate(boundaries):
        if pos == 0 and lead_title:
            continue
        is_meta_only, _ = _date_line_meta_location(chunk[boundary], date_pattern)
        if not is_meta_only:
            continue
        lower_bound = (boundaries[pos - 1] + 1) if pos > 0 else 0
        header_idxs: list[int] = []
        candidate_idx = boundary - 1
        while candidate_idx >= lower_bound and len(header_idxs) < 2 and candidate_idx not in claimed_lines:
            if _is_pre_date_header_line(chunk, candidate_idx, date_pattern):
                header_idxs.append(candidate_idx)
                candidate_idx -= 1
            else:
                break
        if header_idxs:
            header_idxs.reverse()
            pre_headers[boundary] = header_idxs
            claimed_lines.update(header_idxs)

    def segment_end_for(position_idx: int) -> int:
        if position_idx + 1 >= len(boundaries):
            return len(chunk)
        next_b = boundaries[position_idx + 1]
        if next_b in pre_headers:
            return pre_headers[next_b][0]
        return next_b

    if lead_title:
        first_line = clean_cv_line(chunk[0]) if chunk else ""
        if not lead_org and first_line and not BULLET_RE.match(chunk[0].strip()) and not date_pattern.fullmatch(first_line):
            if date_pattern.search(first_line) or any(re.search(r"(?<![a-z])" + re.escape(mode) + r"(?![a-z])", first_line, re.I) for mode in WORK_MODES):
                _, lead_org, lead_location = split_role_header(chunk[0], date_pattern)
            else:
                lead_org, lead_location = split_trailing_place(first_line)
        if boundaries:
            first_date = date_pattern.search(chunk[boundaries[0]])
            first_end = segment_end_for(0)
            lead_dates = first_date.group(0)[:80] if first_date else ""
            lead_bullets = collect_bullets(chunk[boundaries[0] + 1:first_end])
            consumed.add(boundaries[0])
        else:
            lead_dates, lead_bullets = "", collect_bullets(chunk)
        records.append({
            "title": lead_title[:160],
            "subtitle": lead_org[:160],
            "dates": lead_dates,
            "location": lead_location[:80],
            "bullets": lead_bullets,
        })

    for position, begin in enumerate(boundaries):
        if begin in consumed:
            continue
        finish = segment_end_for(position)
        segment = chunk[begin:finish]
        date_match = date_pattern.search(segment[0])
        if not date_match:
            continue

        if begin in pre_headers:
            pre_lines = [chunk[idx] for idx in pre_headers[begin]]
            _, meta_location = _date_line_meta_location(segment[0], date_pattern)
            if len(pre_lines) == 2 and not re.search(r"[|—–]|\s@\s", pre_lines[0]) and not re.search(r"[|—–]|\s@\s", pre_lines[1]):
                joined_pre = f"{clean_cv_line(pre_lines[0])} | {clean_cv_line(pre_lines[1])}"
            else:
                joined_pre = clean_cv_line(" ".join(pre_lines))
            title, organisation, location = split_role_header(joined_pre, date_pattern)
            title, organisation, location = correct_employer_first_header(title, organisation, location)
            location = location or meta_location
            following = segment[1:]
            if following and looks_like_place(following[0]):
                place = clean_cv_line(following[0])
                location = location or place
                following = following[1:]
            elif following and not BULLET_RE.match(following[0].strip()) and not date_pattern.search(following[0]) and strip_work_mode(following[0]) and not organisation:
                organisation, extra_location = split_trailing_place(strip_work_mode(following[0]))
                location = location or extra_location
                following = following[1:]
            bullets = collect_bullets(following)
            if title and (organisation or bullets):
                records.append({"title": title[:160], "subtitle": organisation[:160], "dates": date_match.group(0)[:80], "location": location[:80], "bullets": bullets[:7]})
            continue

        # A date-only line with no pre-date header means the title sits further down, as in a left-column layout.
        header_index = 0
        bordered_header = False
        if date_pattern.fullmatch(clean_cv_line(segment[0]).strip()):
            # Left-column layouts mark the title cell with a border glyph ("Title │ Org"),
            # and the lines above the title belong to the entry before this one.
            bordered = next(
                (offset for offset, line in enumerate(segment)
                 if offset > 0 and ("│" in line or "|" in line) and not BULLET_RE.match(line.strip())),
                None,
            )
            if bordered is not None:
                bordered_header = True
                header_index = bordered
                while header_index > 1 and clean_cv_line(segment[header_index])[:1].islower():
                    header_index -= 1   # the title cell wrapped onto the line above
            else:
                header_index = next(
                    (offset for offset, line in enumerate(segment)
                     if offset > 0 and not BULLET_RE.match(line.strip())
                     and not date_pattern.fullmatch(clean_cv_line(line).strip())),
                    0,
                )
        header_lines = [segment[header_index]]
        cursor = header_index + 1
        while cursor < len(segment) and not BULLET_RE.match(segment[cursor].strip()):
            following_line = clean_cv_line(segment[cursor])
            if not following_line:
                break
            previous_raw = segment[cursor - 1].strip()
            previous_no_date = date_pattern.sub(" ", previous_raw).strip(" ·|,-")
            unclosed_paren = " ".join(header_lines).count("(") > " ".join(header_lines).count(")") and ")" in segment[cursor]
            wraps = (
                unclosed_paren
                or following_line[:1].islower()
                or bool(re.search(r"[|│&,–—/]\s*$|\b(?:and|of|the|in|for|with|to|by|at)\s*$", previous_raw, re.I))
                or bool(re.search(r"[|│&,–—/]\s*$|\b(?:and|of|the|in|for|with|to|by|at)\s*$", previous_no_date, re.I))
            )
            # In "Dates: Employer — Principal Electrical" / "Engineer", the role's
            # final word sits alone on the next line. Keep that compact role-word line
            # with the header, rather than feeding it to the bullet reader.
            date_led_employer_first = (
                header_index == 0
                and bool(date_pattern.search(segment[0]))
                and bool(re.search(r"[–—]\s*\S", segment[0]))
            )
            if date_led_employer_first and ROLE_CONTINUATION.match(following_line):
                wraps = True
            if not wraps and (
                not bordered_header                      # a title cell that spans lines
                or len(" ".join(header_lines)) >= 140
                or previous_raw[-1:] in ".!?;"
            ):
                break   # the line above finished cleanly, so this is a new block
            header_lines.append(segment[cursor])
            cursor += 1
        title, organisation, location = split_role_header(clean_cv_line(" ".join(header_lines)), date_pattern)
        title, organisation, location = correct_employer_first_header(title, organisation, location)
        if header_index == 0 and (not title or not organisation) and begin > 0 and (begin - 1) not in claimed_lines:
            if _is_pre_date_header_line(chunk, begin - 1, date_pattern):
                previous_title, previous_org, previous_location = split_role_header(chunk[begin - 1], date_pattern)
                title = title or previous_title
                organisation = organisation or previous_org
                location = location or previous_location
        following = segment[cursor:]
        if following and looks_like_place(following[0]):
            place = clean_cv_line(following[0])
            if not location:
                location = place
            elif place.lower() not in location.lower():
                location = f"{location}, {place}"   # "Vom" on one line, "Nigeria" on the next
            following = following[1:]
        elif following and not BULLET_RE.match(following[0].strip()) and not date_pattern.search(following[0]) and strip_work_mode(following[0]) and not organisation:
            organisation, extra_location = split_trailing_place(clean_cv_line(" ".join(filter(None, [organisation, strip_work_mode(following[0])]))))
            location = location or extra_location
            following = following[1:]
        bullets = collect_bullets(following)
        orphans = collect_bullets(segment[1:header_index])
        if orphans and records:
            # Lines printed above the title of this entry close the entry before it.
            records[-1]["bullets"] = (records[-1]["bullets"] + orphans)[:10]
        if title and (organisation or bullets):
            records.append({"title": title[:160], "subtitle": organisation[:160], "dates": date_match.group(0)[:80], "location": location[:80], "bullets": bullets[:7]})
    return records[:8]


def parse_education(lines: list[str]) -> list[dict]:
    found = section_start(lines, EDUCATION_HEADINGS)
    if not found:
        return []
    start, remainder = found
    non_edu_breaks = tuple(h for h in SECTION_BREAKS if heading_key(h) not in {heading_key(e) for e in EDUCATION_HEADINGS})
    end = section_index(lines, non_edu_breaks, start + 1) or len(lines)
    section = ([remainder] if remainder else []) + lines[start + 1:end]
    records: list[dict] = []
    degree_pattern = re.compile(
        r"\b(?:MBA|M\.?S\.?c\.?|MA|M\.?Eng\.?|B\.?S\.?c\.?|B\.?Eng\.?|BA|Bachelor|Master|Máster|"
        r"Grado|Licenciatura|Ingenier[íi]a|PhD|Ph\.D\.?|Doctorate|Doctorado|Dipl\.?-Ing\.?|Certificate|Diploma|HND|OND|PGD)\b",
        re.I,
    )
    junk_pattern = re.compile(r"\b(?:Thesis|Dissertation|Graduated|Grade|Grades|Result|Results|Modules|Distance|Award|Awards|Ref|Ref\.|Project|Projects)\b.*$", re.I)
    for index, line in enumerate(section):
        if not degree_pattern.search(line):
            continue
        date_hit = DATE_PATTERN.search(line)
        years = re.findall(r"\b(?:19|20)\d{2}\b", line)
        if (not years or re.search(r"[–-]\s*$|\(\s*$", clean_cv_line(line))) and index + 1 < len(section):
            years += re.findall(r"\b(?:19|20)\d{2}\b", section[index + 1])
        detail = DATE_PATTERN.sub(" ", line)
        detail = re.sub(r"\(([^()]*)\)\s*", lambda match: " " if re.search(r"\d{4}", match.group(1)) else match.group(0), detail)
        degree = degree_pattern.search(detail)
        # A wrapped line carries the tail of the entry above ("…portfolios.BEng …"); a degree
        # that simply starts this entry's name ("Senior Secondary Certificate …") does not.
        if degree and degree.start() > 0 and not detail[degree.start() - 1].isspace():
            detail = detail[degree.start():]
        detail = re.sub(r"\b(?:19|20)\d{2}\b", " ", detail)
        detail = re.sub(r"[()\[\]]", " ", detail)
        detail = re.sub(r"\s*[–-]\s*$", "", detail)
        detail = junk_pattern.sub("", detail)
        school = location = ""
        if "|" in detail:
            segs = [clean_cv_line(seg) for seg in detail.split("|") if clean_cv_line(seg)]
            title = segs[0] if segs else ""
            if len(segs) >= 3:
                school = segs[1]
                location = ", ".join(segs[2:])
            elif len(segs) == 2:
                school, location = split_trailing_place(segs[1])
        else:
            parts = re.split(r"\s*[|—–]\s*|\s+-\s+", clean_cv_line(detail), maxsplit=1)
            title = clean_cv_line(parts[0])
            school, location = split_trailing_place(parts[1]) if len(parts) > 1 else ("", "")
            if not school and "," in title:
                comma_parts = [p.strip() for p in title.split(",") if p.strip()]
                if len(comma_parts) >= 2 and INSTITUTION_RE.search(comma_parts[1]):
                    title = comma_parts[0]
                    school, location = split_trailing_place(", ".join(comma_parts[1:]))
        if title.endswith(".") and "." not in title[:-1]:
            title = title[:-1]   # "MBA." -> "MBA", but leave "B.Sc." alone
        if not school:
            # The qualification and the school are usually on separate lines.
            school, location = institution_below(section, index + 1)
        dates_str = date_hit.group(0) if date_hit else (f"{years[0]} – {years[-1]}" if len(years) > 1 else (years[0] if years else ""))
        if title:
            records.append({"title": title[:160], "subtitle": school[:160], "dates": dates_str[:80], "location": location[:80], "bullets": []})
    return records[:5]


LANGUAGE_COLUMNS = {"language", "languages", "written", "spoken", "reading", "listening", "speaking",
                    "level", "proficiency", "fluency", "score", "skill", "skills"}
LANGUAGE_LEVELS = ("mother tongue", "above average", "full professional", "professional working", "bilingual",
                   "conversational", "native", "fluent", "fluency", "proficiency", "excellent", "advanced",
                   "intermediate", "proficient", "average", "beginner", "elementary", "basic", "good", "fair",
                   "poor", "working", "limited", "reading", "c2", "c1", "b2", "b1", "a2", "a1")


SKILL_HEADINGS = ("skills", "key skills", "technical skills", "core competencies", "core competence",
                  "areas of expertise", "expertise", "competencies", "computer skills",
                  "computer/internet proficiency", "computer proficiency", "key qualifications",
                  "proficiencies", "technical proficiencies")
SKILL_LABELS = re.compile(
    r"^(?:core competenc(?:e|ies)|key skills|skills|technical skills|areas of expertise|"
    r"key qualifications|proficiencies|technical proficiencies|computer skills)\s*[:|]\s*(.+)$", re.I)


def _split_skill_list_item(item: str) -> list[str]:
    """Split compact skill lists (`Python, FastAPI, SQL` or `Docker · AWS`) without breaking prose bullets."""
    cleaned = clean_cv_line(item)
    if not cleaned:
        return []
    if cleaned.endswith("."):
        return [cleaned]
    # Split outside parentheses on `,`, `;`, `|`, `·`, `•`.
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in cleaned:
        if ch in "([":
            depth += 1
            buf.append(ch)
        elif ch in ")]" and depth > 0:
            depth -= 1
            buf.append(ch)
        elif depth == 0 and ch in ",;|·•":
            piece = clean_cv_line("".join(buf))
            if piece:
                parts.append(piece)
            buf = []
        else:
            buf.append(ch)
    tail = clean_cv_line("".join(buf))
    if tail:
        parts.append(tail)
    if len(parts) > 1 and all(len(part) <= 45 for part in parts):
        return [part for part in parts if len(part) >= 2]
    return [cleaned]


def skills_from_lines(lines: list[str]) -> list[str]:
    """Read a labelled competence line, or a Skills / Computer proficiency section."""
    found: list[str] = []
    headings = {heading_key(name) for name in SKILL_HEADINGS}
    breaks = {heading_key(name) for name in SECTION_BREAKS}
    for index, line in enumerate(lines):
        clean = clean_cv_line(line)
        labelled = SKILL_LABELS.match(clean)
        if labelled:
            value = labelled.group(1)
            # A wrapped line continues the last item: "… Adapting technology to" / "meet objectives."
            if not value.rstrip().endswith((".", ";")) and index + 1 < len(lines):
                following = clean_cv_line(lines[index + 1])
                starts_lower = bool(following) and following[:1].islower()
                if starts_lower and len(following) <= 60 and ":" not in following and heading_key(following) not in breaks | headings:
                    value = f"{value.rstrip()} {following}"
            for piece in re.split(r"[,;|·•]", value):
                piece = clean_cv_line(piece)
                if 1 < len(piece) <= 120:
                    found.append(piece)
            continue
        if len(clean) > 60 or heading_key(clean) not in headings:
            continue
        current = ""
        for extra in lines[index + 1:index + 24]:
            if heading_key(clean_cv_line(extra)) in breaks:
                break
            marker = BULLET_RE.match(extra.strip())
            value = clean_cv_line(marker.group(1) if marker else extra)
            if not value:
                continue
            if marker:
                if current:
                    found.extend(_split_skill_list_item(current))
                current = value
            elif current:
                # Only join onto `current` when `extra` looks like a wrapped prose continuation.
                wraps = (
                    value[:1].islower()
                    or current.endswith((",", "(", "and", "or", "of", "for", "with", "to", "in", "on"))
                    or (current.count("(") > current.count(")"))
                )
                if wraps and not current.endswith("."):
                    current = clean_cv_line(f"{current} {value}")
                else:
                    found.extend(_split_skill_list_item(current))
                    current = value
            else:
                current = value
        if current:
            found.extend(_split_skill_list_item(current))
    return normalize_skills(found)


def language_entry(clean: str) -> str:
    """One row of a language table, or one item of a list: "ENGLISH   excellent …"."""
    tokens = clean.split()
    if not tokens:
        return ""
    name = tokens[0].strip(".,;:()[]")
    if (
        not name
        or name.lower() in LANGUAGE_COLUMNS
        or name.lower() in LANGUAGE_LEVELS
        or not re.fullmatch(rf"{LETTER}(?:{LETTER}|[' -]){{1,24}}", name)
    ):
        return ""
    rest = clean[len(tokens[0]):].strip(" -–—:·|,.;()[]")
    level = ""
    words = rest.split()
    for position in range(len(words)):
        phrase = " ".join(words[position:position + 2]).lower().strip(".,;:()[]")
        single = words[position].lower().strip(".,;:()[]")
        if position + 1 < len(words) and phrase in LANGUAGE_LEVELS:
            level = phrase
            break
        if single in LANGUAGE_LEVELS:
            level = single.upper() if re.fullmatch(r"[abc][12]", single) else single
            break
    if level:
        # "English: Oral and writing proficiency" — the level is prose, keep it whole.
        first_clean = words[0].lower().strip(".,;:()[]") if words else ""
        if words and first_clean != level.lower() and not re.fullmatch(r"[abc][12]", first_clean):
            return f"{name} — {rest[:60]}"
        return f"{name} — {level}"
    return name if not rest else ""


def _split_language_line(line: str) -> list[str]:
    """Split a line holding one or more languages (`·`, `•`, `|`, `;`, or `,`)."""
    entries: list[str] = []
    primary_chunks = re.split(r"[·•|;]", line)
    for chunk in primary_chunks:
        cleaned_chunk = clean_cv_line(chunk)
        if not cleaned_chunk:
            continue
        if "," in cleaned_chunk:
            comma_pieces = [clean_cv_line(piece) for piece in cleaned_chunk.split(",") if clean_cv_line(piece)]
            comma_entries = [language_entry(piece) for piece in comma_pieces]
            if len(comma_pieces) >= 2 and all(comma_entries):
                entries.extend(comma_entries)
                continue
        entry = language_entry(cleaned_chunk)
        if entry:
            entries.append(entry)
    return entries


def parse_languages(lines: list[str]) -> list[str]:
    # "Languages: English (fluent), German (basic)" on one line.
    inline: list[str] = []
    for line in lines:
        match = re.match(r"^\s*languages?\s*[:|]\s*(.+)$", line, re.I)
        if not match:
            continue
        inline.extend(_split_language_line(match.group(1)))
    if inline:
        return normalize_skills(inline)
    found = section_start(lines, LANGUAGE_HEADINGS)
    if not found:
        return []
    start, remainder = found
    non_lang_breaks = tuple(h for h in SECTION_BREAKS if heading_key(h) not in {heading_key(l) for l in LANGUAGE_HEADINGS})
    end = section_index(lines, non_lang_breaks, start + 1) or len(lines)
    entries: list[str] = []
    head = remainder or re.sub(r"^\s*languages?\s*[:|·-]?\s*", "", lines[start], flags=re.I)
    section_lines = [line for line in [head, *lines[start + 1:end]] if line and line.strip()]
    # Rejoin wrapped level words onto the line above ("… French —" / "reading").
    merged_lines: list[str] = []
    for raw_line in section_lines:
        stripped = clean_cv_line(raw_line)
        if merged_lines and stripped and stripped.lower() in LANGUAGE_LEVELS:
            merged_lines[-1] = f"{merged_lines[-1]} {stripped}"
        else:
            merged_lines.append(raw_line)
    for line in merged_lines:
        entries.extend(_split_language_line(line))
    return normalize_skills(entries)


_DOB_OR_NUMERIC_DATE_RE = re.compile(r"\b\d{1,2}[/.-]\d{1,2}[/.-](?:19|20)\d{2}\b")
_YEAR_PAIR_RE = re.compile(r"\b(?:19|20)\d{2}\s*[–—−/-]\s*(?:19|20)\d{2}\b")
_PHONE_CANDIDATE_RE = re.compile(r"(?<!\w)(?:\+\d{1,3}[\s().-]*)?(?:\(\d{1,5}\)[\s.-]*|\d{1,5}[\s.-]+)?\d[\d ()-]{5,18}\d(?!\w)")


def extract_phone(text: str) -> str:
    """Extract a phone number while rejecting 4-digit year ranges (`2016 - 2019`) and dates."""
    masked = DATE_PATTERN.sub(" ", text)
    masked = _DOB_OR_NUMERIC_DATE_RE.sub(" ", masked)
    masked = _YEAR_PAIR_RE.sub(" ", masked)
    for line in masked.splitlines():
        labelled = re.search(r"\b(?:phone|mobile|tel|telephone|cell)\b[^:\d+]{0,8}[:#]?\s*(\+?\d[\d ()/-]{6,22}\d)", line, flags=re.I)
        if labelled:
            candidate = labelled.group(1).strip()
            digits = re.sub(r"\D", "", candidate)
            if 8 <= len(digits) <= 15 and not _YEAR_PAIR_RE.search(candidate):
                return candidate
    for match in _PHONE_CANDIDATE_RE.finditer(masked):
        candidate = match.group(0).strip()
        if _YEAR_PAIR_RE.search(candidate) or DATE_PATTERN.search(candidate):
            continue
        digits = re.sub(r"\D", "", candidate)
        min_digits = 8 if candidate.startswith("+") else 9
        if min_digits <= len(digits) <= 15:
            return candidate
    return ""


def rules_fields(text: str) -> dict:
    """What the deterministic reader can see in a CV, before anything is written down."""
    cleaned = normalize_cv_text(text)
    lines = cv_lines(cleaned)
    email_match = EMAIL_RE.search(cleaned)
    phone = extract_phone(cleaned)
    candidate_name = parsed_name(lines)
    lower = cleaned.lower()
    skills: list[str] = []
    for key, label in KNOWN_SKILLS.items():
        if re.search(r"(?<!\w)" + re.escape(key) + r"(?!\w)", lower) and label not in skills:
            skills.append(label)
    experiences = parse_work_experience(lines)
    if experiences:
        headline = experiences[0]["title"]
    else:
        # Fall back to a line that reads like a job title — never a labelled field, contact header, or address.
        headline = next(
            (
                line for line in lines
                if 4 < len(line) < 80
                and ":" not in line
                and "@" not in line
                and "|" not in line
                and not any(char.isdigit() for char in line)
                and not {word.lower().strip(".,") for word in line.split()} & CV_LABEL_WORDS
                and any(
                    word in line.lower()
                    for word in (
                        "analyst", "scientist", "engineer", "research", "manager", "coordinator",
                        "advisor", "consultant", "specialist", "developer", "architect", "officer",
                        "lead", "teacher", "lecturer", "nurse", "accountant",
                    )
                )
            ),
            "",
        )
    skills.extend(skills_from_lines(lines))
    location = parsed_location(lines)
    return {
        "name": candidate_name,
        "email": email_match.group(0) if email_match else "",
        "phone": phone,
        "headline": headline,
        "location": location,
        "skills": normalize_skills(skills),
        "experiences": experiences,
        "education": parse_education(lines),
        "projects": [],
        "languages": parse_languages(lines),
        "source_excerpt": "\n".join(lines[:180]),
    }


def parse_profile(text: str) -> dict:
    """Pure, side-effect-free CV parser returning normalised profile fields without touching disk."""
    fields = rules_fields(text)
    return {
        "name": str(fields.get("name", "")).strip()[:100],
        "email": str(fields.get("email", "")).strip()[:160],
        "phone": str(fields.get("phone", "")).strip()[:80],
        "location": str(fields.get("location", "")).strip()[:100],
        "headline": str(fields.get("headline", "")).strip()[:220],
        "skills": normalize_skills(fields.get("skills", [])),
        "experiences": normalize_records(fields.get("experiences", []), 8),
        "education": normalize_records(fields.get("education", []), 6),
        "projects": normalize_records(fields.get("projects", []), 6),
        "languages": normalize_skills(fields.get("languages", [])),
        "source_excerpt": str(fields.get("source_excerpt", "")).strip()[:12000],
    }


def profile_from_text(text: str, uploaded_file: str, workspace_token: str) -> dict:
    return write_profile({**parse_profile(text), "uploaded_file": uploaded_file}, workspace_token)


def _section_from(lines: list[str], heading: str) -> list[str]:
    """Re-read the CV as if it began at `heading`, so the rules parser starts in the right place."""
    try:
        index = lines.index(heading)
    except ValueError:
        index = 0
    split = ai_reader.split_heading_line(heading)
    first = [split[1]] if split and split[1] else []
    return ["Work Experience"] + first + lines[index + 1:]


def doubtful_role(role: dict) -> bool:
    """A role whose header the rules may have split the wrong way round.

    An organisation in the title and a job title in the organisation is the shape an
    employer-first CV leaves behind, and it is the one the reader cannot see by itself.
    """
    title, subtitle = role.get("title", ""), role.get("subtitle", "")
    return bool(title and subtitle and ORG_WORDS.search(title) and ROLE_WORDS.match(subtitle))


def header_candidates(units: list[str], dates: str) -> list[str]:
    """The lines just above a role's dates — any of them could be that role's own header."""
    index = next((position for position, unit in enumerate(units) if dates and unit.strip() == dates.strip()), -1)
    if index < 0:
        return []
    found = []
    for unit in reversed(units[max(0, index - 3):index]):
        if BULLET_RE.match(unit) or DATE_PATTERN.search(unit) or len(unit) > 90:
            continue
        found.append(unit)
    return list(reversed(found))


def role_bullets(units: list[str], dates: str) -> list[str]:
    """The bullets that sit under a role's own dates, up to the next role."""
    index = next((position for position, unit in enumerate(units) if dates and unit.strip() == dates.strip()), -1)
    if index < 0:
        return []
    found = []
    for unit in units[index + 1:]:
        bullet = BULLET_RE.match(unit)
        if bullet:
            found.append(clean_cv_line(bullet.group(1)))
        elif DATE_PATTERN.search(unit):
            break
    return found


def ai_hybrid_profile(text: str, uploaded_file: str, workspace_token: str) -> tuple[dict, list[str]]:
    """The rules read the CV; Jev settles only the judgements code is bad at.

    Every value still comes out of the candidate's own text: the model picks between
    candidates this code computed, or answers a bounded question about them. If TypeSafe is
    unreachable or disabled, the rules' reading is returned unchanged with zero network calls.
    """
    cleaned = normalize_cv_text(text)
    if ai_reader is None:
        return write_profile({**parse_profile(cleaned), "uploaded_file": uploaded_file}, workspace_token), ["ai module missing"]
    enabled_fn = getattr(ai_reader, "enabled", None)
    api_key_fn = getattr(ai_reader, "api_key", None)
    if callable(enabled_fn) and (not enabled_fn() or (callable(api_key_fn) and not str(api_key_fn() or "").strip())):
        return write_profile({**parse_profile(cleaned), "uploaded_file": uploaded_file}, workspace_token), ["ai disabled"]

    fields = parse_profile(cleaned)
    lines = cv_lines(cleaned)
    units = ai_reader.merge_units(lines)
    notes: list[str] = []
    try:
        # 1. Which line is the person's own name — the failure the freebie users hit most.
        chosen, confidence = ai_reader.name_choice(units)
        if chosen and chosen != "none" and confidence >= 0.5:
            cleaned = name_candidate(ai_reader.clean_name_line(chosen))
            if cleaned and cleaned != fields["name"]:
                fields["name"] = cleaned
                notes.append(f"name {confidence:.2f}")

        # 2. A role whose header the rules may have split the wrong way round (an employer-first
        #    CV): let the model pick that role's own header line, then split it in code.
        for role in fields["experiences"]:
            if not doubtful_role(role):
                continue
            candidates = header_candidates(units, role["dates"])
            chosen, confidence = ai_reader.header_choice(candidates, role["dates"])
            if chosen and chosen != "none" and confidence >= 0.5:
                title, organisation, location = split_role_header(chosen, DATE_PATTERN)
                if title or organisation:
                    role["title"], role["subtitle"] = title, organisation
                    role["location"] = location or role["location"]
                    role["bullets"] = role_bullets(units, role["dates"]) or role["bullets"]
                    notes.append(f"header {confidence:.2f}")

        # A complete deterministic record is candidate evidence, not an AI suggestion.
        # The model may select a header only for a role the structural reader flagged as
        # doubtful above; a broad yes/no answer must never reverse sound title/employer data.

        # 4. No roles found: ask which line opens the experience part, then re-read from there.
        if not fields["experiences"]:
            candidates = [unit for unit in units if len(unit) < 70][:20]
            heading, confidence = ai_reader.section_choice(candidates)
            if heading and heading != "none" and heading in units:
                fields["experiences"] = parse_work_experience(_section_from(units, heading))
                notes.append(f"section {confidence:.2f}")

        # 5. Still thin: let the model label the whole CV and keep whatever the rules missed.
        if not fields["experiences"] or not fields["name"]:
            rescued = ai_reader.read_profile(lines, language_formatter=language_entry)
            fields["name"] = fields["name"] or name_candidate(ai_reader.clean_name_line(rescued["name_line"]))
            fields["experiences"] = fields["experiences"] or rescued["experiences"]
            fields["education"] = fields["education"] or rescued["education"]
            fields["languages"] = fields["languages"] or rescued["languages"]
            fields["headline"] = fields["headline"] or rescued["headline"]
            notes.append("rescue")
    except ai_reader.Unavailable as error:
        notes.append(f"rules only ({error})")
    return write_profile({**fields, "uploaded_file": uploaded_file}, workspace_token), notes


def job_matches(profile: dict) -> list[dict]:
    searchable = " ".join(profile.get("skills", []) + [profile.get("headline", ""), profile.get("source_excerpt", "")]).lower()
    results = []
    for job in JOBS:
        hits = [keyword for keyword in job["keywords"] if keyword in searchable]
        score = min(97, 48 + len(hits) * 8)
        results.append({**job, "score": score, "matches": hits})
    return sorted(results, key=lambda item: item["score"], reverse=True)


def candidate_search_term(profile: dict) -> str:
    """Derive a narrow, user-approved search term; never send the raw CV."""
    headline_words = re.findall(r"[A-Za-z]{3,}", profile.get("headline", ""))
    if headline_words:
        return " ".join(headline_words[:4])
    skills = profile.get("skills", [])
    return str(skills[0]) if skills else "remote"


def score_listings(profile: dict, listings: list[dict]) -> list[dict]:
    searchable = " ".join(profile.get("skills", []) + [profile.get("headline", ""), profile.get("source_excerpt", "")]).lower()
    scored = []
    for listing in listings:
        haystack = " ".join([listing.get("title", ""), listing.get("summary", "")] + listing.get("keywords", [])).lower()
        skill_hits = [skill for skill in profile.get("skills", []) if skill.lower() in haystack]
        title_hits = [word for word in re.findall(r"[a-z]{4,}", listing.get("title", "").lower()) if word in searchable]
        scored.append({**listing, "score": min(97, 35 + len(skill_hits) * 13 + len(title_hits) * 5), "matches": skill_hits + title_hits})
    return sorted(scored, key=lambda item: item["score"], reverse=True)


def normalize_jobicy_listing(raw: dict) -> dict:
    job_id = str(raw.get("id") or raw.get("jobSlug") or "")
    if not job_id:
        raise ValueError("A remote listing did not include an identifier.")
    description = re.sub(r"<[^>]+>", " ", str(raw.get("jobDescription") or ""))
    description = html_unescape(description)
    return {
        "id": "jobicy-" + job_id,
        "title": str(raw.get("jobTitle") or "Untitled role").strip(),
        "company": str(raw.get("companyName") or "Company not supplied").strip(),
        "location": str(raw.get("jobGeo") or "Remote").strip(),
        "posted": str(raw.get("pubDate") or "Recently listed").strip(),
        "keywords": [str(value) for value in raw.get("jobIndustry", []) + raw.get("jobType", [])],
        "summary": re.sub(r"\s+", " ", description).strip()[:900] or "Open the original listing for the full description.",
        "apply_url": str(raw.get("url") or "").strip(),
        "source": "Jobicy",
    }


def fetch_jobicy_jobs(profile: dict) -> list[dict]:
    def request_listings(parameters: dict[str, object]) -> list[dict]:
        request = Request(JOBICY_ENDPOINT + "?" + urlencode(parameters), headers={"Accept": "application/json", "User-Agent": "FieldNotesCareerStudioLocalPilot/0.1"})
        with urlopen(request, timeout=12) as response:  # nosec B310 - fixed HTTPS endpoint
            payload = json.loads(response.read().decode("utf-8"))
        return [normalize_jobicy_listing(item) for item in payload.get("jobs", [])]

    listings = request_listings({"count": 30, "geo": "anywhere", "tag": candidate_search_term(profile)[:50]})
    if not listings:
        listings = request_listings({"count": 30, "geo": "anywhere"})
    return listings


def normalize_freehire_listing(raw: dict) -> dict:
    job_id = str(raw.get("public_slug") or "")
    if not job_id:
        raise ValueError("A FreeHire listing did not include a public identifier.")
    description = re.sub(r"<[^>]+>", " ", str(raw.get("description") or ""))
    description = html_unescape(description)
    enrichment = raw.get("enrichment") if isinstance(raw.get("enrichment"), dict) else {}
    keywords = [str(value) for value in raw.get("skills", [])]
    if enrichment.get("category"):
        keywords.append(str(enrichment["category"]))
    if raw.get("work_mode"):
        keywords.append(str(raw["work_mode"]))
    return {
        "id": "freehire-" + job_id,
        "title": str(raw.get("title") or "Untitled role").strip(),
        "company": str(raw.get("company") or "Company not supplied").strip(),
        "location": str(raw.get("location") or raw.get("work_mode") or "").strip(),
        "posted": str(raw.get("posted_at") or "Recently listed").strip(),
        "keywords": keywords,
        "summary": re.sub(r"\s+", " ", description).strip()[:900] or "Open the original listing for the full description.",
        "apply_url": str(raw.get("url") or "").strip(),
        "source": "FreeHire",
    }


def fetch_freehire_jobs(profile: dict) -> list[dict]:
    parameters = {"q": candidate_search_term(profile)[:50], "limit": 30}
    request = Request(FREEHIRE_ENDPOINT + "?" + urlencode(parameters), headers={"Accept": "application/json", "User-Agent": "FieldNotesCareerStudioLocalPilot/0.1"})
    with urlopen(request, timeout=12) as response:  # nosec B310 - fixed HTTPS endpoint
        payload = json.loads(response.read().decode("utf-8"))
    return [normalize_freehire_listing(item) for item in payload.get("data", [])]


def fetch_remote_jobs(profile: dict) -> tuple[list[dict], list[str]]:
    listings: list[dict] = []
    sources: list[str] = []
    for source, fetcher in (("Jobicy", fetch_jobicy_jobs), ("FreeHire", fetch_freehire_jobs)):
        try:
            provider_listings = fetcher(profile)
        except Exception:
            continue
        if provider_listings:
            listings.extend(provider_listings)
            sources.append(source)
    if not listings:
        raise ValueError("No configured job provider was available.")
    unique: dict[str, dict] = {}
    for listing in listings:
        identity = listing.get("apply_url") or "|".join((listing["title"], listing["company"], listing["location"])).lower()
        unique.setdefault(identity, listing)
    return score_listings(profile, list(unique.values()))[:40], sources


def production_mode() -> bool:
    return os.getenv("FIELD_NOTES_ENV", "development").strip().lower() == "production"


def browser_workspace_token(cookie_header: str) -> str | None:
    if not cookie_header:
        return None
    cookie = SimpleCookie()
    try:
        cookie.load(cookie_header)
    except (CookieError, ValueError):
        return None
    morsel = cookie.get(WORKSPACE_COOKIE)
    if not morsel or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", morsel.value):
        return None
    return morsel.value


def new_workspace_token() -> str:
    return secrets.token_urlsafe(32)


def workspace_cookie(token: str) -> str:
    secure = "; Secure" if production_mode() else ""
    return f"{WORKSPACE_COOKIE}={token}; Max-Age={WORKSPACE_TTL_SECONDS}; Path=/; HttpOnly; SameSite=Lax{secure}"


def current_jobs(profile: dict, owner_email: str) -> tuple[list[dict], str]:
    if not (profile.get("headline") or profile.get("skills") or profile.get("source_excerpt")):
        return [], "Save a candidate profile to search remote jobs."
    try:
        jobs, providers = fetch_remote_jobs(profile)
    except Exception:
        jobs = job_matches(profile)
        source = "Local demo roles — live remote search was unavailable"
    else:
        source = "Live roles from " + " + ".join(providers)
    ensure_workspace(owner_email)
    workspace_job_cache_file(owner_email).write_text(json.dumps(jobs, indent=2), encoding="utf-8")
    return jobs, source


def job_by_id(job_id: str, owner_email: str | None = None) -> dict | None:
    job_cache = workspace_job_cache_file(owner_email) if owner_email else JOB_CACHE_FILE
    if job_cache.exists():
        cached = json.loads(job_cache.read_text(encoding="utf-8"))
        match = next((item for item in cached if item.get("id") == job_id), None)
        if match:
            return match
    return next((item for item in JOBS if item["id"] == job_id), None)


def typst_escape(value: str) -> str:
    """Escape every character Typst reads as markup or code.

    A job listing is untrusted text: `$75b` opens math mode, `#` starts code, `@` a
    reference. One unescaped `$` in a description was enough to break a whole letter.
    """
    replacements = {"\\": "\\\\", "#": "\\#", "@": "\\@", "[": "\\[", "]": "\\]", "{": "\\{", "}": "\\}",
                    "*": "\\*", "_": "\\_", "$": "\\$", "`": "\\`", "~": "\\~", "<": "\\<", ">": "\\>", "%": "\\%"}
    return "".join(replacements.get(character, character) for character in value)


def typst_string(value: object) -> str:
    """A Typst string literal for candidate-entered plain text."""
    clean = str(value or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{clean}"'


def typst_content(value: object) -> str:
    return "[" + typst_escape(str(value or "")) + "]"


def role_terms(job: dict) -> list[str]:
    text = " ".join([job.get("title", ""), job.get("summary", ""), *job.get("keywords", [])]).lower()
    ignored = {"with", "that", "this", "from", "into", "your", "role", "work", "team", "remote", "data", "the", "and", "for", "are", "job"}
    terms = [term for term in re.findall(r"[a-z][a-z+#.-]{2,}", text) if term not in ignored]
    return list(dict.fromkeys(terms))[:24]


def relevance_score(text: str, terms: list[str]) -> int:
    lowered = text.lower()
    return sum(1 for term in terms if re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", lowered))


def fallback_experience(profile: dict) -> list[dict]:
    evidence = [line.strip(" -•\t") for line in profile.get("source_excerpt", "").splitlines() if len(line.strip()) >= 20]
    if not evidence:
        return []
    return [{"title": "Approved career evidence", "subtitle": "Review and structure before sending", "dates": "", "location": "", "bullets": evidence[:8]}]


_TAILORING_CACHE: dict[str, tuple[dict, dict]] = {}


def candidate_evidence(profile: dict) -> list[dict]:
    """Flatten only candidate-approved facts into selectable evidence units."""
    evidence: list[dict] = []
    for section in ("experiences", "projects"):
        for record_index, record in enumerate(profile.get(section, []) or []):
            label = " | ".join(value for value in (record.get("title"), record.get("subtitle")) if value) or "Approved experience"
            for bullet_index, bullet in enumerate(record.get("bullets", []) or []):
                text = str(bullet).strip()
                if text:
                    evidence.append({"id": f"e{len(evidence)}", "section": section, "record": label, "text": text})
    return evidence[:32]


def job_requirements(job: dict) -> list[str]:
    """Build a small, human-readable shortlist before Jev reranks candidate evidence."""
    title = re.sub(r"\b(junior|senior|lead|principal|chief|head)\b", " ", str(job.get("title", "")), flags=re.I)
    chunks = re.split(r"\s+(?:and|&|at)\s+|\s*[-–—/]\s*|\s*\([^)]*\)", title, flags=re.I)
    raw = [chunk.strip(" ,") for chunk in chunks if len(chunk.strip(" ,")) > 2]
    raw.extend(str(value).strip() for value in job.get("keywords", []) if str(value).strip())
    first = listing_phrase(job.get("summary"), limit=120)
    if first:
        raw.append(first)
    stop = {"the", "this", "that", "with", "from", "your", "role", "work", "team", "remote", "and", "for", "are", "job", "our"}
    requirements: list[str] = []
    for value in raw:
        value = re.sub(r"\s+", " ", value).strip()
        if not value or value.lower() in stop or value.lower() in {item.lower() for item in requirements}:
            continue
        requirements.append(value)
    return requirements[:10]


def evidence_anchor(text: str, requirement: str) -> bool:
    """Conservative lexical guard against a confident but unsupported semantic match."""
    words = {word for word in re.findall(r"[a-z]{5,}", requirement.lower()) if word not in {"about", "their", "these", "those"}}
    evidence_words = set(re.findall(r"[a-z]{5,}", text.lower()))
    return any(left == right or left[:5] == right[:5] for left in words for right in evidence_words)


def ai_tailored_evidence(profile: dict, job: dict) -> tuple[dict, dict]:
    """Use Jev to select existing evidence for requirements; code assembles the CV."""
    terms = job_requirements(job)
    evidence = candidate_evidence(profile)
    if not terms or not evidence or ai_reader is None or not ai_reader.enabled():
        raise RuntimeError("AI evidence matching is unavailable")
    selected: dict[str, list[str]] = {}
    evidence_by_id = {item["id"]: item for item in evidence}
    for term in terms:
        criteria = {item["id"]: f"Use this exact candidate evidence: {item['text']}" for item in evidence}
        criteria["none"] = "No candidate evidence supports this requirement; do not claim it."
        choice, confidence = ai_reader._ask(
            "Which single candidate-approved evidence item best supports this job requirement? Choose none if no item supports it. "
            "Do not infer a skill or achievement that is not stated in the evidence.",
            criteria,
            {"requirement": term, "job_title": job.get("title", ""), "candidate_evidence": evidence},
        )
        chosen = evidence_by_id.get(choice)
        has_anchor = bool(chosen and evidence_anchor(chosen["text"] + " " + chosen["record"], term))
        if chosen and confidence >= 0.45 and has_anchor:
            selected.setdefault(term, []).append(choice)
    selected_ids = {item_id for values in selected.values() for item_id in values}
    tailored = {**profile}
    tailored["skills"] = [skill for skill in (profile.get("skills", []) or []) if any(relevance_score(skill, [term]) for term in terms)] or list(profile.get("skills", []) or [])
    tailored["experiences"] = []
    for record in profile.get("experiences", []) or []:
        copied = {**record, "bullets": [bullet for bullet in record.get("bullets", []) if any(item["text"] == bullet and item["id"] in selected_ids for item in evidence)]}
        if copied["bullets"]:
            tailored["experiences"].append(copied)
    for record in profile.get("experiences", []) or []:
        if record not in tailored["experiences"]:
            tailored["experiences"].append({**record, "bullets": []})
    matched_terms = [term for term in terms if term in selected]
    evidence_map = [{"requirement": term, "evidence": [evidence_by_id[item_id]["text"] for item_id in ids]} for term, ids in selected.items()]
    return tailored, {
        "matched_terms": matched_terms,
        "foregrounded_evidence": [evidence_by_id[item_id]["record"] for item_id in selected_ids],
        "unverified_terms": [term for term in terms if term not in selected],
        "evidence_map": evidence_map,
        "mode": "AI evidence matching over candidate-approved facts; document structure and wording are assembled in code.",
    }


def tailored_evidence(profile: dict, job: dict) -> tuple[dict, dict]:
    """Select or reorder reviewed facts by job vocabulary; never invent facts."""
    cache_key = hashlib.sha256(json.dumps({"profile": profile, "job": job}, sort_keys=True, default=str).encode()).hexdigest()
    if cache_key in _TAILORING_CACHE:
        return _TAILORING_CACHE[cache_key]
    if ai_reader is not None and ai_reader.enabled():
        try:
            result = ai_tailored_evidence(profile, job)
            _TAILORING_CACHE[cache_key] = result
            return result
        except Exception as error:
            print(f"[Field Notes] AI evidence matching fell back to rules: {error}")
    terms = role_terms(job)
    experiences = profile.get("experiences", []) or fallback_experience(profile)
    ordered_experiences = []
    matched_evidence: list[str] = []
    for experience in experiences:
        copied = {**experience, "bullets": list(experience.get("bullets", []))}
        copied["bullets"].sort(key=lambda bullet: relevance_score(bullet, terms), reverse=True)
        score = relevance_score(" ".join([copied.get("title", ""), copied.get("subtitle", ""), *copied["bullets"]]), terms)
        copied["_relevance"] = score
        if score:
            matched_evidence.append(copied.get("title") or copied.get("subtitle") or "Approved evidence")
        ordered_experiences.append(copied)
    ordered_experiences.sort(key=lambda experience: experience.pop("_relevance"), reverse=True)
    skills = list(profile.get("skills", []))
    skills.sort(key=lambda skill: relevance_score(skill, terms), reverse=True)
    candidate_text = " ".join([*skills, *[" ".join(item.get("bullets", [])) for item in ordered_experiences]]).lower()
    gaps = [term for term in terms[:12] if term not in candidate_text][:5]
    return {
        **profile,
        "skills": skills,
        "experiences": ordered_experiences,
    }, {
        "matched_terms": [term for term in terms if term in candidate_text][:10],
        "foregrounded_evidence": list(dict.fromkeys(matched_evidence))[:5],
        "unverified_terms": gaps,
        "mode": "Local evidence ordering only — no achievements or qualifications were rewritten or invented.",
    }


def cv_content_typst(profile: dict, job: dict | None = None) -> tuple[str, dict]:
    if job:
        tailored, tailoring = tailored_evidence(profile, job)
        summary = f"{tailored.get('headline') or 'Professional profile'}. This application version orders only approved evidence against the selected {job.get('title', 'role')} listing."
    else:
        # The primary freebie is a faithful, candidate-approved CV. It does not imply an
        # application or reorder the person's evidence around a listing they did not choose.
        tailored = {**profile}
        tailoring = {"mode": "Candidate-approved CV in its original record order.", "matched_terms": [], "foregrounded_evidence": [], "unverified_terms": [], "evidence_map": []}
        summary = tailored.get("headline") or "Candidate-approved professional profile."
    contact_parts = [value for value in [tailored.get("email"), tailored.get("phone")] if value]
    contact = " | ".join(contact_parts) or "Contact details to be confirmed"
    skills = tailored.get("skills", [])
    sections: list[str] = []
    skill_bullets = ", ".join(skills) if skills else "Add verified skills before using this CV."
    sections.append("""    (
      title: "Core Competencies",
      entries: ((title: "Verified skills", subtitle: "", bullets: (%s,)),),
    )""" % typst_string(skill_bullets))

    def render_entries(records: list[dict]) -> str:
        entries = []
        for record in records:
            bullets = ",\n            ".join(typst_string(bullet) for bullet in record.get("bullets", []))
            bullet_value = f"({bullets},)" if bullets else "()"
            entries.append("""        (
          title: %s,
          subtitle: %s,
          dates: %s,
          location: %s,
          bullets: %s,
        )""" % (typst_string(record.get("title")), typst_string(record.get("subtitle")), typst_string(record.get("dates")), typst_string(record.get("location")), bullet_value))
        return ",\n".join(entries) + ","

    if tailored.get("experiences"):
        sections.append("    (\n      title: \"Professional Experience\",\n      entries: (\n%s\n      ),\n    )" % render_entries(tailored["experiences"]))
    if tailored.get("projects"):
        sections.append("    (\n      title: \"Projects\",\n      entries: (\n%s\n      ),\n    )" % render_entries(tailored["projects"]))
    if tailored.get("education"):
        sections.append("    (\n      title: \"Education\",\n      entries: (\n%s\n      ),\n    )" % render_entries(tailored["education"]))
    if tailored.get("languages"):
        sections.append("""    (
      title: "Languages",
      entries: ((title: "", subtitle: "", lines: (%s,)),),
    )""" % typst_string(" · ".join(tailored["languages"])))
    headline = tailored.get("headline") or "Professional profile"
    contact_items = [item for item in [*contact_parts, tailored.get("location")] if item] or ["Contact details to be confirmed"]
    return f'''// Generated locally by Field Notes Career Studio.
// Facts are candidate-approved. Tailoring only changes ordering; it does not invent claims.
#let cv = (
  author: {typst_string(tailored.get("name") or "Candidate")},
  profession: {typst_string(headline)},
  location: {typst_string(tailored.get("location") or "")},
  email: {typst_string(tailored.get("email"))},
  phone: {typst_string(tailored.get("phone"))},
  social: (),
  contact: {typst_content(contact)},
  contact-items: ({", ".join(typst_content(item) for item in contact_items)},),
  doc-title: "Curriculum Vitae",
  tagline: none,
  meta: none,
  sections: (
    (
      title: "Profile",
      prose: {typst_content(summary)},
    ),
{",\n".join(sections)}
  ),
)
''', tailoring


def listing_phrase(summary: object, limit: int = 170) -> str:
    """The listing's own first sentence: the letter quotes the employer, it does not paste the advert."""
    text = re.sub(r"\s+", " ", str(summary or "")).strip()
    match = re.match(r"(.+?[.!?])(\s|$)", text)
    sentence = match.group(1) if match else text
    if len(sentence) > limit:
        sentence = sentence[:limit].rsplit(" ", 1)[0] + "…"
    return sentence


def cover_evidence(profile: dict, job: dict) -> list[str]:
    tailored, _ = tailored_evidence(profile, job)
    bullets = [str(bullet).strip() for record in tailored.get("experiences", []) for bullet in record.get("bullets", []) if str(bullet).strip()]
    return list(dict.fromkeys(bullets))[:2]


def cover_typst(profile: dict, job: dict) -> str:
    tailored, _ = tailored_evidence(profile, job)
    name = typst_escape(tailored.get("name") or "Candidate")
    contact = " · ".join(filter(None, [tailored.get("email"), tailored.get("phone")])) or "Contact details to be confirmed"
    skills = ", ".join(tailored.get("skills", [])[:5]) or "the verified skills in my profile"
    evidence = cover_evidence(profile, job)
    evidence_text = " ".join(typst_escape(item) for item in evidence) or "I would welcome the opportunity to discuss the evidence in my application."
    return f'''#set page(paper: "a4", margin: (x: 22mm, y: 20mm))
#set text(font: "DejaVu Sans", size: 10.5pt)
#set par(leading: 0.85em)

#text(size: 18pt, weight: "bold")[{name}]
{typst_escape(contact)}

#v(18pt)
{typst_escape(job['company'])}
{typst_escape(job['location']) if job.get('location') else ""}

#v(18pt)
Dear hiring team,

I am applying for the *{typst_escape(job['title'])}* role at *{typst_escape(job['company'])}*. My approved profile includes {typst_escape(skills)}. Relevant evidence from my experience includes: {evidence_text}

Your listing describes the work as: *{typst_escape(listing_phrase(job.get('summary')))}* I would welcome the chance to discuss how this evidence fits the role. The statements above are drawn from my approved candidate record and should be reviewed before sending.

Thank you for considering my application.

Sincerely,

{name}
'''


def compile_typst(source: Path, output: Path) -> tuple[bool, str]:
    if not shutil.which("typst"):
        return False, "Typst is not installed. Download the .typ source and compile it locally."
    try:
        result = subprocess.run(["typst", "compile", str(source), str(output)], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    if result.returncode != 0:
        return False, result.stderr.strip() or "Typst could not compile this document."
    return True, ""


def compile_cv_studio(studio: Path, template: str) -> tuple[Path | None, str]:
    if template not in CV_TEMPLATES:
        return None, "Choose a supported CV Studio template."
    if not shutil.which("typst"):
        return None, "Typst is not installed."
    adapter = studio / "adapters" / f"{template}.typ"
    output = studio / "out" / f"{template}.pdf"
    output.parent.mkdir(exist_ok=True)
    try:
        result = subprocess.run(
            ["typst", "compile", "--root", str(studio), str(adapter), str(output)],
            capture_output=True, text=True, timeout=90,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, str(error)
    if result.returncode != 0:
        return None, result.stderr.strip() or f"Typst could not compile {template}."
    return output, ""


def word_run(text: object, *, bold: bool = False, italic: bool = False) -> str:
    """Small, dependency-free OOXML writer for editable, content-first Word files."""
    properties = "<w:rPr>" + ("<w:b/>" if bold else "") + ("<w:i/>" if italic else "") + "</w:rPr>"
    pieces = str(text or "").split("\n")
    return properties + "".join(f'<w:t xml:space="preserve">{xml_escape(piece)}</w:t>' + ("<w:br/>" if index < len(pieces) - 1 else "") for index, piece in enumerate(pieces))


def word_paragraph(text: object = "", *, style: str = "", bold: bool = False, italic: bool = False, centered: bool = False) -> str:
    properties = (f'<w:pStyle w:val="{style}"/>' if style else "") + ("<w:jc w:val=\"center\"/>" if centered else "")
    return f"<w:p><w:pPr>{properties}</w:pPr><w:r>{word_run(text, bold=bold, italic=italic)}</w:r></w:p>"


def word_bullet(text: object) -> str:
    return f'<w:p><w:pPr><w:pStyle w:val="ListBullet"/></w:pPr><w:r>{word_run("• " + str(text or ""))}</w:r></w:p>'


def write_docx(path: Path, paragraphs: list[str], title: str) -> None:
    """Write an editable DOCX without adding a runtime dependency to the local app."""
    created = datetime.now(timezone.utc).isoformat()
    document = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>%s
<w:sectPr><w:pgSz w:w="12240" w:h="15840"/><w:pgMar w:top="1080" w:right="1080" w:bottom="1080" w:left="1080"/></w:sectPr></w:body></w:document>""" % "".join(paragraphs)
    styles = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
 <w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial"/><w:color w:val="000000"/><w:sz w:val="21"/></w:rPr></w:rPrDefault></w:docDefaults>
 <w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/><w:pPr><w:spacing w:after="110" w:line="276" w:lineRule="auto"/></w:pPr></w:style>
 <w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/><w:pPr><w:spacing w:after="80"/><w:jc w:val="center"/></w:pPr><w:rPr><w:color w:val="000000"/><w:b/><w:sz w:val="34"/></w:rPr></w:style>
 <w:style w:type="paragraph" w:styleId="Subtitle"><w:name w:val="Subtitle"/><w:basedOn w:val="Normal"/><w:pPr><w:spacing w:after="190"/><w:jc w:val="center"/></w:pPr><w:rPr><w:color w:val="000000"/><w:sz w:val="23"/></w:rPr></w:style>
 <w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/><w:pPr><w:spacing w:before="230" w:after="80"/><w:keepNext/></w:pPr><w:rPr><w:color w:val="000000"/><w:b/><w:sz w:val="25"/></w:rPr></w:style>
 <w:style w:type="paragraph" w:styleId="Role"><w:name w:val="Role"/><w:basedOn w:val="Normal"/><w:pPr><w:spacing w:before="120" w:after="20"/><w:keepNext/></w:pPr><w:rPr><w:color w:val="000000"/><w:b/></w:rPr></w:style>
 <w:style w:type="paragraph" w:styleId="Meta"><w:name w:val="Meta"/><w:basedOn w:val="Normal"/><w:pPr><w:spacing w:after="35"/></w:pPr><w:rPr><w:color w:val="404040"/><w:i/><w:sz w:val="19"/></w:rPr></w:style>
 <w:style w:type="paragraph" w:styleId="ListBullet"><w:name w:val="List Bullet"/><w:basedOn w:val="Normal"/><w:pPr><w:ind w:left="360" w:hanging="180"/><w:spacing w:after="35"/></w:pPr></w:style>
</w:styles>"""
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/><Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/><Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/><Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/></Types>"""
    relationships = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/><Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/></Relationships>"""
    document_relationships = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>"""
    core = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><dc:title>{xml_escape(title)}</dc:title><dc:creator>Field Notes Career Studio</dc:creator><dcterms:created xsi:type="dcterms:W3CDTF">{created}</dcterms:created></cp:coreProperties>'''
    app = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"><Application>Field Notes Career Studio</Application></Properties>"""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", relationships)
        archive.writestr("word/document.xml", document)
        archive.writestr("word/styles.xml", styles)
        archive.writestr("word/_rels/document.xml.rels", document_relationships)
        archive.writestr("docProps/core.xml", core)
        archive.writestr("docProps/app.xml", app)


def cv_docx(profile: dict, job: dict | None, output: Path) -> dict:
    if job:
        tailored, tailoring = tailored_evidence(profile, job)
        profile_copy = f"{tailored.get('headline') or 'Professional profile'}. This application version orders only approved evidence against the selected {job.get('title', 'role')} listing."
    else:
        tailored = {**profile}
        tailoring = {"mode": "Candidate-approved CV in its original record order.", "matched_terms": [], "foregrounded_evidence": [], "unverified_terms": [], "evidence_map": []}
        profile_copy = tailored.get("headline") or "Candidate-approved professional profile."
    title = "Curriculum Vitae"
    contact = " | ".join(value for value in (tailored.get("email"), tailored.get("phone"), tailored.get("location")) if value)
    paragraphs = [word_paragraph(title, style="Title", centered=True), word_paragraph(tailored.get("name") or "Candidate", style="Subtitle", centered=True)]
    if tailored.get("headline"):
        paragraphs.append(word_paragraph(tailored["headline"], style="Meta", centered=True))
    if contact:
        paragraphs.append(word_paragraph(contact, style="Meta", centered=True))
    paragraphs.extend([word_paragraph("Profile", style="Heading1"), word_paragraph(profile_copy)])
    if tailored.get("skills"):
        paragraphs.extend([word_paragraph("Core Competencies", style="Heading1"), word_paragraph(" • ".join(tailored["skills"]))])

    def add_records(heading: str, records: list[dict]) -> None:
        if not records:
            return
        paragraphs.append(word_paragraph(heading, style="Heading1"))
        for record in records:
            heading_line = " | ".join(value for value in (record.get("title"), record.get("subtitle")) if value)
            meta = " | ".join(value for value in (record.get("dates"), record.get("location")) if value)
            paragraphs.append(word_paragraph(heading_line, style="Role"))
            if meta:
                paragraphs.append(word_paragraph(meta, style="Meta"))
            paragraphs.extend(word_bullet(bullet) for bullet in record.get("bullets", []))

    add_records("Experience", tailored.get("experiences", []))
    add_records("Projects", tailored.get("projects", []))
    add_records("Education", tailored.get("education", []))
    if tailored.get("languages"):
        paragraphs.extend([word_paragraph("Languages", style="Heading1"), word_paragraph(" • ".join(tailored["languages"]))])
    write_docx(output, paragraphs, title)
    return tailoring


def cover_docx(profile: dict, job: dict, output: Path) -> None:
    tailored, _ = tailored_evidence(profile, job)
    title = f"Cover Letter for {job['title']} at {job['company']}"
    contact = " | ".join(filter(None, [tailored.get("email"), tailored.get("phone"), tailored.get("location")]))
    skills = ", ".join(tailored.get("skills", [])[:5]) or "the verified skills in my profile"
    evidence = cover_evidence(profile, job)
    evidence_text = " ".join(evidence) or "I would welcome the opportunity to discuss the evidence in my application."
    paragraphs = [word_paragraph(title, style="Title", centered=True), word_paragraph(tailored.get("name") or "Candidate", style="Subtitle", centered=True)]
    if contact:
        paragraphs.append(word_paragraph(contact, style="Meta", centered=True))
    paragraphs.extend([
        word_paragraph(f"{job['company']}\n{job['location']}"),
        word_paragraph("Dear hiring team,"),
        word_paragraph(f"I am applying for the {job['title']} role at {job['company']}. My approved profile includes {skills}. Relevant evidence from my experience includes: {evidence_text}"),
        word_paragraph(f"Your listing describes the work as: {listing_phrase(job.get('summary'))} I would welcome the chance to discuss how this evidence fits the role. The statements above are drawn from my approved candidate record and should be reviewed before sending."),
        word_paragraph("Thank you for considering my application."),
        word_paragraph("Sincerely,"),
        word_paragraph(tailored.get("name") or "Candidate"),
    ])
    write_docx(output, paragraphs, title)


def prepare_cv_studio(folder: Path, profile: dict, job: dict | None = None) -> tuple[Path, dict]:
    """Create an isolated, local render project so one candidate's data never becomes shared template data."""
    if not CV_STUDIO_RUNTIME.is_dir():
        raise ValueError("The local CV Studio runtime is missing. Reinstall the template runtime before generating.")
    studio = folder / "cv_studio"
    shutil.copytree(CV_STUDIO_RUNTIME, studio, ignore=shutil.ignore_patterns("out", "__pycache__"))
    content, tailoring = cv_content_typst(profile, job)
    (studio / "cv-content.typ").write_text(content, encoding="utf-8")
    return studio, tailoring


def generate_cv(profile: dict, owner_email: str | None = None) -> dict:
    """Create the candidate's chosen-template CV, with no job selection required."""
    if not profile.get("name"):
        raise ValueError("Review and save the candidate name before generating the CV.")
    if not profile.get("experiences"):
        raise ValueError("Add and save at least one structured experience record before generating the CV.")
    template = profile.get("cv_template", "ats-plain")
    if template not in CV_TEMPLATES:
        raise ValueError("Choose one of the CV Studio templates before generating.")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    documents_root = workspace_documents(owner_email) if owner_email else DOCUMENTS
    documents_root.mkdir(parents=True, exist_ok=True)
    folder = documents_root / stamp
    folder.mkdir(parents=True, exist_ok=True)
    studio, _ = prepare_cv_studio(folder, profile)
    selected_pdf = folder / f"cv_{template}.pdf"
    editable_cv = folder / "cv_editable.docx"
    cv_docx(profile, None, editable_cv)
    selected_studio_pdf, selected_error = compile_cv_studio(studio, template)
    files = [editable_cv]
    if selected_studio_pdf:
        shutil.copy2(selected_studio_pdf, selected_pdf)
        files.insert(0, selected_pdf)
    file_root = workspace_root(owner_email) if owner_email else DATA_ROOT
    return {
        "compiled": selected_studio_pdf is not None,
        "template": template,
        "primary_cv": selected_pdf.name if selected_studio_pdf else "",
        "message": "Your CV is ready in the selected template." if selected_studio_pdf else "Your editable Word CV is ready; PDF compilation needs attention.",
        "errors": [error for error in (selected_error,) if error],
        "files": [{"name": file.name, "url": "/files/" + file.relative_to(file_root).as_posix()} for file in files],
    }


def generate_documents(profile: dict, job_id: str, owner_email: str | None = None) -> dict:
    job = job_by_id(job_id, owner_email)
    if not job:
        raise ValueError("Choose a job before generating documents.")
    if not profile.get("name"):
        raise ValueError("Review and save the candidate name before generating documents.")
    if not profile.get("experiences"):
        raise ValueError("Add and save at least one structured experience record before generating. The original CV text is reference material, not CV content.")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    documents_root = workspace_documents(owner_email) if owner_email else DOCUMENTS
    documents_root.mkdir(parents=True, exist_ok=True)
    folder = documents_root / stamp
    folder.mkdir(parents=True, exist_ok=True)
    template = profile.get("cv_template", "ats-plain")
    if template not in CV_TEMPLATES:
        raise ValueError("Choose one of the CV Studio templates before generating.")
    studio, _ = prepare_cv_studio(folder, profile, job)
    render_source = folder / "render_source"
    render_source.mkdir(exist_ok=True)
    letter_source = render_source / "cover_letter.typ"
    selected_pdf = folder / f"tailored_cv_{template}.pdf"
    ats_pdf = folder / "tailored_cv_ats_plain.pdf"
    letter_pdf = folder / "cover_letter.pdf"
    editable_cv = folder / "tailored_cv_editable.docx"
    editable_letter = folder / "cover_letter_editable.docx"
    letter_source.write_text(cover_typst(profile, job), encoding="utf-8")
    docx_tailoring = cv_docx(profile, job, editable_cv)
    cover_docx(profile, job, editable_letter)
    selected_studio_pdf, selected_error = compile_cv_studio(studio, template)
    selected_ok = selected_studio_pdf is not None
    if selected_studio_pdf:
        shutil.copy2(selected_studio_pdf, selected_pdf)
    ats_ok, ats_error = True, ""
    if template != "ats-plain":
        ats_studio_pdf, ats_error = compile_cv_studio(studio, "ats-plain")
        ats_ok = ats_studio_pdf is not None
        if ats_studio_pdf:
            shutil.copy2(ats_studio_pdf, ats_pdf)
    letter_ok, letter_error = compile_typst(letter_source, letter_pdf)
    files = [editable_cv, editable_letter]
    if selected_ok:
        files.append(selected_pdf)
    if template != "ats-plain" and ats_ok:
        files.append(ats_pdf)
    if letter_ok:
        files.append(letter_pdf)
    file_root = workspace_root(owner_email) if owner_email else DATA_ROOT
    return {
        "job": job,
        "compiled": selected_ok and ats_ok and letter_ok,
        "template": template,
        "primary_cv": selected_pdf.name if selected_ok else "",
        "cover_letter": letter_pdf.name if letter_ok else "",
        "tailoring": docx_tailoring,
        "message": "PDF and editable Word CV and cover letter are ready." if selected_ok and ats_ok and letter_ok else "Editable Word documents are ready; PDF compilation needs attention.",
        "errors": [error for error in (selected_error, ats_error, letter_error) if error],
        "files": [{"name": file.name, "url": "/files/" + file.relative_to(file_root).as_posix()} for file in files],
    }


def _ingest_cv_text(raw_text: str, filename: str, token: str) -> dict:
    """Clean, persist, and parse extracted or pasted CV text in the caller's workspace."""
    ensure_workspace(token)
    cleaned_text = normalize_cv_text(raw_text)
    (workspace_root(token) / "extracted_cv.txt").write_text(cleaned_text, encoding="utf-8")
    if ai_reader is not None and ai_reader.enabled():
        profile, notes = ai_hybrid_profile(cleaned_text, filename, token)
    else:
        profile, notes = profile_from_text(cleaned_text, filename, token), []
    used_ai = bool(notes) and not any(
        note.startswith("rules only") or note in {"ai module missing", "ai disabled"}
        for note in notes
    )
    message = (
        "CV read — a language model helped label the tricky lines. Check every field before you go on."
        if used_ai
        else "CV read. Review the extracted profile before generating documents."
    )
    word_count = len(re.findall(r"[^\W\d_]{2,}", cleaned_text))
    missing = [label for field, label in (("name", "candidate name"), ("experiences", "work experience")) if not profile.get(field)]
    if word_count < MIN_USEFUL_WORDS:
        warning = "Very little text was provided; review and complete the profile fields below."
    elif missing:
        warning = f"Could not automatically detect {', '.join(missing)}; please review the fields below."
    else:
        warning = ""
    return {
        "profile": profile,
        "extracted_text": cleaned_text,
        "warning": warning,
        "reader": "ai" if used_ai else "rules",
        "message": message,
    }
class FieldNotesHandler(SimpleHTTPRequestHandler):
    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, format: str, *args: object) -> None:
        print("[Field Notes] " + format % args)

    def send_json(self, value: object, status: HTTPStatus = HTTPStatus.OK, headers: dict[str, str] | None = None) -> None:
        payload = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def browser_workspace(self) -> tuple[str, dict[str, str]]:
        token = browser_workspace_token(self.headers.get("Cookie", ""))
        if token:
            return token, {}
        token = new_workspace_token()
        ensure_workspace(token)
        return token, {"Set-Cookie": workspace_cookie(token)}

    def json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length > MAX_UPLOAD_BYTES * 2:
            raise ValueError("Request is too large.")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        if path == "/api/status":
            return self.send_json({"typst_available": bool(shutil.which("typst")), "local_only": not production_mode()})
        if path == "/api/profile":
            token, headers = self.browser_workspace()
            return self.send_json(read_profile(token), headers=headers)
        if path == "/api/jobs":
            token, headers = self.browser_workspace()
            jobs, source = current_jobs(read_profile(token), token)
            return self.send_json({"jobs": jobs, "source": source}, headers=headers)
        if path.startswith("/files/"):
            token = browser_workspace_token(self.headers.get("Cookie", ""))
            if not token:
                return self.send_json({"error": "This download belongs to a different browser workspace."}, HTTPStatus.UNAUTHORIZED)
            root = workspace_root(token).resolve()
            requested = (root / unquote(path.removeprefix("/files/"))).resolve()
            if not requested.is_file() or requested.suffix.lower() not in PUBLIC_DOCUMENT_EXTENSIONS or root not in requested.parents:
                return self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            mime, _ = mimetypes.guess_type(requested.name)
            content = requested.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime or "application/octet-stream")
            preview_requested = "preview" in parse_qs(parsed_url.query)
            disposition = "inline" if preview_requested and requested.suffix.lower() == ".pdf" else "attachment"
            self.send_header("Content-Disposition", f'{disposition}; filename="{requested.name}"')
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            return self.wfile.write(content)
        if path in {"/", "/index.html"}:
            path = "/index.html"
        if path.startswith("/template-samples/"):
            samples_root = (APP_ROOT / "template_samples").resolve()
            requested = (samples_root / unquote(path.removeprefix("/template-samples/"))).resolve()
            if not requested.is_file() or samples_root not in requested.parents:
                return self.send_error(HTTPStatus.NOT_FOUND, "Template sample not found")
            mime, _ = mimetypes.guess_type(requested.name)
            content = requested.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            return self.wfile.write(content)
        if path in {"/index.html", "/styles.css", "/app.js"}:
            self.path = path
            return super().do_GET()
        return self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        try:
            path = urlparse(self.path).path
            body = self.json_body()
            token, headers = self.browser_workspace()
            if path in {"/api/upload", "/api/cv"}:
                name = safe_filename(str(body.get("name", "cv.txt")))
                encoded = str(body.get("content", ""))
                try:
                    content = base64.b64decode(encoded, validate=True)
                except ValueError as error:
                    raise ValueError("The selected file could not be decoded.") from error
                if not content or len(content) > MAX_UPLOAD_BYTES:
                    raise ValueError("Use a non-empty CV smaller than 8 MB.")
                destination = workspace_uploads(token) / (datetime.now().strftime("%Y%m%d-%H%M%S-") + name)
                destination.write_bytes(content)
                if destination.suffix.lower() in IMAGE_EXTENSIONS:
                    return self.send_json({"scan": True, "message": SCAN_MESSAGE, "extracted_text": "", "warning": SCAN_MESSAGE}, headers=headers)
                raw_text = extract_text(destination)
                cleaned_text = normalize_cv_text(raw_text)
                if looks_like_scan(destination, cleaned_text):
                    return self.send_json({"scan": True, "message": SCAN_MESSAGE, "extracted_text": "", "warning": SCAN_MESSAGE}, headers=headers)
                if len(re.findall(r"[^\W\d_]{2,}", cleaned_text)) < MIN_USEFUL_WORDS:
                    return self.send_json({"scan": True, "message": EMPTY_MESSAGE, "extracted_text": cleaned_text, "warning": EMPTY_MESSAGE}, headers=headers)
                return self.send_json(_ingest_cv_text(cleaned_text, name, token), headers=headers)
            if path == "/api/import-text":
                raw_input = body.get("text")
                if not isinstance(raw_input, str) or not raw_input.strip():
                    raise ValueError("Paste non-empty CV text before importing.")
                encoded_bytes = raw_input.encode("utf-8", errors="replace")
                if len(encoded_bytes) > MAX_IMPORT_TEXT_BYTES:
                    raise ValueError("Pasted CV text is too large. Keep it under 512 KB.")
                cleaned_text = normalize_cv_text(raw_input)
                if not cleaned_text.strip() or not re.search(r"[^\W\d_]{2,}", cleaned_text):
                    raise ValueError("Paste readable CV text before importing.")
                raw_filename = body.get("filename") if body.get("filename") is not None else body.get("name", "pasted-cv.md")
                filename = safe_filename(str(raw_filename or "pasted-cv.md"))
                destination = workspace_uploads(token) / (datetime.now().strftime("%Y%m%d-%H%M%S-") + filename)
                destination.write_bytes(encoded_bytes)
                return self.send_json(_ingest_cv_text(cleaned_text, filename, token), headers=headers)
            if path == "/api/reset":
                new_token, reset_headers = reset_workspace(token)
                return self.send_json({"reset": True, "profile": empty_profile(), "message": "Everything has been reset. This workspace contains no previous CV, jobs or documents."}, headers=reset_headers)
            if path == "/api/profile":
                return self.send_json({"profile": write_profile(body, token), "message": "Profile saved in this browser workspace."}, headers=headers)
            if path == "/api/generate-cv":
                return self.send_json(generate_cv(read_profile(token), token), headers=headers)
            if path == "/api/generate":
                profile = read_profile(token)
                return self.send_json(generate_documents(profile, str(body.get("job_id", "")), token), headers=headers)
            return self.send_error(HTTPStatus.NOT_FOUND, "Not found")
        except PermissionError as error:
            return self.send_json({"error": str(error)}, HTTPStatus.UNAUTHORIZED)
        except (ValueError, json.JSONDecodeError) as error:
            return self.send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
        except Exception as error:  # pragma: no cover - defensive local-app boundary
            message = "Unexpected server error. Please try again." if production_mode() else "Unexpected local error: " + str(error)
            return self.send_json({"error": message}, HTTPStatus.INTERNAL_SERVER_ERROR)


def main() -> None:
    ensure_data_directories()
    host, port = "127.0.0.1", 8765
    print(f"Field Notes is running at http://{host}:{port}")
    print("Your CV and generated files stay in this folder's local_data directory.")
    ThreadingHTTPServer((host, port), FieldNotesHandler).serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)

"""HTTP-level acceptance checks for anonymous browser workspaces."""

from __future__ import annotations

import base64
import http.client
import importlib.util
import json
import os
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_app():
    spec = importlib.util.spec_from_file_location("field_notes_workspace", ROOT / "app.py")
    app = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(app)
    return app


def call_raw(port: int, method: str, path: str, raw_body: str | bytes | None = None, cookie: str = "") -> tuple[int, dict, str]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    encoded = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    connection.request(method, path, body=encoded, headers=headers)
    response = connection.getresponse()
    payload = json.loads(response.read().decode("utf-8"))
    set_cookie = response.getheader("Set-Cookie") or ""
    connection.close()
    return response.status, payload, set_cookie


def call(port: int, method: str, path: str, body: dict | None = None, cookie: str = "") -> tuple[int, dict, str]:
    return call_raw(port, method, path, json.dumps(body) if body is not None else None, cookie=cookie)


def main() -> None:
    os.environ["FIELD_NOTES_AI"] = "0"
    app = load_app()
    with tempfile.TemporaryDirectory(prefix="field-notes-workspace-") as temporary:
        app.DATA_ROOT = Path(temporary) / "local_data"
        app.WORKSPACES_ROOT = app.DATA_ROOT / "workspaces"
        app.UPLOADS = app.DATA_ROOT / "uploads"
        app.DOCUMENTS = app.DATA_ROOT / "documents"
        app.PROFILE_FILE = app.DATA_ROOT / "profile.json"
        app.JOB_CACHE_FILE = app.DATA_ROOT / "job_matches.json"
        app.ensure_data_directories()
        extracted = app.profile_from_text("Name Candidate A\ncandidate@example.com\nAddress: Lagos, Nigeria", "sample.txt", "test-workspace-token-012345678901234567890123456")
        assert extracted["email"] == "candidate@example.com"
        assert extracted["location"] == "Lagos, Nigeria"
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.FieldNotesHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            status, profile, cookie = call(port, "GET", "/api/profile")
            assert status == 200 and profile["email"] == "" and "HttpOnly" in cookie
            cookie = cookie.split(";", 1)[0]

            status, saved, _ = call(port, "POST", "/api/profile", {"name": "Candidate A", "email": "candidate@example.com"}, cookie=cookie)
            assert status == 200 and saved["profile"]["email"] == "candidate@example.com"
            status, profile, _ = call(port, "GET", "/api/profile", cookie=cookie)
            assert status == 200 and profile["name"] == "Candidate A"

            # Markdown imports retain both the contact targets and the visible name.
            markdown_body = (
                "[Call](tel:+1-202-555-0142) | Madrid, Spain\n\n"
                "## Skills\n"
                "- `Python`, `FastAPI`, `PostgreSQL`\n\n"
                "## Work Experience\n"
                "### **Senior Backend Engineer** | *FinTech Iberia* | Jan 2021 – Present | Madrid\n"
                "- Built instant settlement services in Python.\n\n"
                "## Education\n"
                "- MSc Computer Science | Universidad Politécnica de Madrid | 2016 - 2018\n"
            )
            markdown_cv = (
                "# Inés Valdés\n"
                "**Senior Backend Engineer** | [Email](mailto:ines.valdes@example.com) | "
                + markdown_body
            )
            linked_name_cv = "# [Inés Valdés](mailto:ines.valdes@example.com)\n" + markdown_body
            encoded_cv = base64.b64encode(markdown_cv.encode("utf-8")).decode("ascii")
            for text_cv in (markdown_cv, linked_name_cv):
                encoded = base64.b64encode(text_cv.encode("utf-8")).decode("ascii")
                filename = "candidate.md"
                upload = {"name": filename, "content": encoded}
                for route, payload in (
                    ("/api/import-text", {"text": text_cv, "filename": filename}),
                    ("/api/upload", upload),
                    ("/api/cv", upload),
                ):
                    status, result, _ = call(port, "POST", route, payload, cookie=cookie)
                    assert status == 200, (route, result)
                    candidate = result["profile"]
                    assert candidate["name"] == "Inés Valdés", (route, result)
                    assert candidate["email"] == "ines.valdes@example.com", (route, result)
                    assert candidate["phone"] == "+1-202-555-0142", (route, result)
                    assert candidate["uploaded_file"] == filename
                    role, = candidate["experiences"]
                    assert (role["title"], role["subtitle"]) == ("Senior Backend Engineer", "FinTech Iberia")
                    assert "Inés Valdés" in result["extracted_text"]
                    assert "mailto:ines.valdes@example.com" in result["extracted_text"]
                    assert "tel:+1-202-555-0142" in result["extracted_text"]
                    assert "Senior Backend Engineer | FinTech Iberia" in result["extracted_text"]
                    assert result["warning"] == "" and result["reader"] == "rules" and "message" in result

            # Verify empty and oversized text imports return HTTP 400.
            status, empty_err, _ = call(port, "POST", "/api/import-text", {"text": "   "}, cookie=cookie)
            assert status == 400 and "error" in empty_err
            status, huge_err, _ = call(port, "POST", "/api/import-text", {"text": "a" * (app.MAX_IMPORT_TEXT_BYTES + 10)}, cookie=cookie)
            assert status == 400 and "error" in huge_err

            # Verify write_profile() `*_text` edit persistence when stale arrays coexist in payload.
            status, before_edit, _ = call(port, "GET", "/api/profile", cookie=cookie)
            assert status == 200 and before_edit["experiences"][0]["title"] == "Senior Backend Engineer"
            browser_like_payload = {
                **before_edit,
                "experience_text": (
                    "Principal Platform Engineer | Iberia Cloud S.L. | Mar 2023 – Present | Madrid\n"
                    "- Led zero-downtime ledger migration across 12 services.\n\n"
                    "Senior Backend Engineer | FinTech Iberia | Jan 2021 – Feb 2023 | Madrid\n"
                    "- Built instant settlement services in Python."
                ),
                "project_text": (
                    "OpenSEPA Toolkit | Maintainer | 2022 – Present | Remote\n"
                    "- Published ISO 20022 validation library in Python."
                ),
                "education_text": (
                    "MSc Distributed Systems | Universidad Politécnica de Madrid | 2016 – 2018 | Madrid"
                ),
            }
            status, edited_resp, _ = call(port, "POST", "/api/profile", browser_like_payload, cookie=cookie)
            assert status == 200, edited_resp
            saved_p = edited_resp["profile"]
            assert len(saved_p["experiences"]) == 2, saved_p["experiences"]
            assert saved_p["experiences"][0]["title"] == "Principal Platform Engineer"
            assert saved_p["experiences"][0]["subtitle"] == "Iberia Cloud S.L."
            assert len(saved_p["projects"]) == 1 and saved_p["projects"][0]["title"] == "OpenSEPA Toolkit"
            assert len(saved_p["education"]) == 1 and saved_p["education"][0]["title"] == "MSc Distributed Systems"

            # Confirm GET /api/profile persisted the edited records to disk, and array-only saves still work.
            status, reloaded, _ = call(port, "GET", "/api/profile", cookie=cookie)
            assert status == 200
            assert reloaded["experiences"][0]["title"] == "Principal Platform Engineer"
            assert reloaded["projects"][0]["title"] == "OpenSEPA Toolkit"
            assert reloaded["education"][0]["title"] == "MSc Distributed Systems"

            status, array_only, _ = call(
                port,
                "POST",
                "/api/profile",
                {
                    "name": "Inés Valdés",
                    "experiences": [{"title": "Array Only Role", "subtitle": "Example Org", "dates": "2024", "location": "Madrid", "bullets": ["Verified backward compatibility."]}],
                },
                cookie=cookie,
            )
            assert status == 200 and array_only["profile"]["experiences"][0]["title"] == "Array Only Role"

            # B2(a): Unchanged browser form save preserves records whose title contains `|` (including location "Leeds").
            pipe_title_seed = call(
                port,
                "POST",
                "/api/profile",
                {
                    "name": "Jane London",
                    "experiences": [
                        {
                            "title": "Engineer | Research",
                            "subtitle": "Example Org",
                            "dates": "2020–2023",
                            "location": "Leeds",
                            "bullets": ["Built distributed research tooling."],
                        }
                    ],
                    "projects": [
                        {
                            "title": "Core | Ledger",
                            "subtitle": "Maintainer",
                            "dates": "2022",
                            "location": "Leeds",
                            "bullets": ["Open-source settlement library."],
                        }
                    ],
                    "education": [
                        {
                            "title": "MSc | Computing",
                            "subtitle": "University of Leeds",
                            "dates": "2018–2020",
                            "location": "Leeds",
                            "bullets": [],
                        }
                    ],
                },
                cookie=cookie,
            )
            assert pipe_title_seed[0] == 200
            seeded_profile = pipe_title_seed[1]["profile"]
            unchanged_browser_form = {
                **seeded_profile,
                "experience_text": "Engineer | Research | Example Org | 2020–2023 | Leeds\r\n- Built distributed research tooling.",
                "project_text": "Core | Ledger | Maintainer | 2022 | Leeds\n- Open-source settlement library.",
                "education_text": "MSc | Computing | University of Leeds | 2018–2020 | Leeds",
            }
            status, unchanged_saved, _ = call(port, "POST", "/api/profile", unchanged_browser_form, cookie=cookie)
            assert status == 200, unchanged_saved
            unchanged_exp = unchanged_saved["profile"]["experiences"][0]
            assert (unchanged_exp["title"], unchanged_exp["subtitle"], unchanged_exp["dates"], unchanged_exp["location"]) == (
                "Engineer | Research",
                "Example Org",
                "2020–2023",
                "Leeds",
            ), unchanged_exp
            assert unchanged_saved["profile"]["projects"][0]["title"] == "Core | Ledger"
            assert unchanged_saved["profile"]["projects"][0]["location"] == "Leeds"
            assert unchanged_saved["profile"]["education"][0]["title"] == "MSc | Computing"
            assert unchanged_saved["profile"]["education"][0]["location"] == "Leeds"

            # B2(a2): Editing ONLY a bullet on a pipe-bearing record preserves `(title, subtitle, dates, location)`
            # across `experiences`, `projects`, AND `education`.
            pipe_uniform_seed = call(
                port,
                "POST",
                "/api/profile",
                {
                    "name": "Jane London",
                    "experiences": [
                        {
                            "title": "Engineer | Research",
                            "subtitle": "Example Org",
                            "dates": "2020–2023",
                            "location": "Leeds",
                            "bullets": ["Built distributed research tooling."],
                        }
                    ],
                    "projects": [
                        {
                            "title": "Engineer | Research",
                            "subtitle": "Example Org",
                            "dates": "2020–2023",
                            "location": "Leeds",
                            "bullets": ["Initial project milestone."],
                        }
                    ],
                    "education": [
                        {
                            "title": "Engineer | Research",
                            "subtitle": "Example Org",
                            "dates": "2020–2023",
                            "location": "Leeds",
                            "bullets": ["Initial thesis note."],
                        }
                    ],
                },
                cookie=cookie,
            )
            assert pipe_uniform_seed[0] == 200
            bullet_only_edit = {
                **pipe_uniform_seed[1]["profile"],
                "experience_text": "Engineer | Research | Example Org | 2020–2023 | Leeds\n- Updated experience achievement.",
                "project_text": "Engineer | Research | Example Org | 2020–2023 | Leeds\n- Updated project deliverable.",
                "education_text": "Engineer | Research | Example Org | 2020–2023 | Leeds\n- Updated dissertation focus.",
            }
            status, bullet_edited_saved, _ = call(port, "POST", "/api/profile", bullet_only_edit, cookie=cookie)
            assert status == 200, bullet_edited_saved
            for section_key, expected_bullet in (
                ("experiences", "Updated experience achievement."),
                ("projects", "Updated project deliverable."),
                ("education", "Updated dissertation focus."),
            ):
                rec = bullet_edited_saved["profile"][section_key][0]
                assert (rec["title"], rec["subtitle"], rec["dates"], rec["location"], rec["bullets"]) == (
                    "Engineer | Research",
                    "Example Org",
                    "2020–2023",
                    "Leeds",
                    [expected_bullet],
                ), (section_key, rec)

            # B2(a3): Editing ONLY location `"Leeds"` -> `"York"` on a pipe-bearing record preserves `title == "Engineer | Research"`.
            location_only_edit = {
                **bullet_edited_saved["profile"],
                "experience_text": "Engineer | Research | Example Org | 2020–2023 | York\n- Updated experience achievement.",
                "project_text": "Engineer | Research | Example Org | 2020–2023 | York\n- Updated project deliverable.",
                "education_text": "Engineer | Research | Example Org | 2020–2023 | York\n- Updated dissertation focus.",
            }
            status, location_edited_saved, _ = call(port, "POST", "/api/profile", location_only_edit, cookie=cookie)
            assert status == 200, location_edited_saved
            for section_key, expected_bullet in (
                ("experiences", "Updated experience achievement."),
                ("projects", "Updated project deliverable."),
                ("education", "Updated dissertation focus."),
            ):
                rec = location_edited_saved["profile"][section_key][0]
                assert (rec["title"], rec["subtitle"], rec["dates"], rec["location"], rec["bullets"]) == (
                    "Engineer | Research",
                    "Example Org",
                    "2020–2023",
                    "York",
                    [expected_bullet],
                ), (section_key, rec)

            # B2(a4): Editing ONLY organization to contain `|` (`"Example Org | Labs"`) on the `"Engineer | Research"`
            # record preserves `title == "Engineer | Research"`, `subtitle == "Example Org | Labs"`,
            # `dates == "2020–2023"`, and `location == "Leeds"`.
            org_pipe_seed = call(
                port,
                "POST",
                "/api/profile",
                {
                    "name": "Jane London",
                    "experiences": [
                        {
                            "title": "Engineer | Research",
                            "subtitle": "Example Org",
                            "dates": "2020–2023",
                            "location": "Leeds",
                            "bullets": ["Built distributed research tooling."],
                        }
                    ],
                    "projects": [
                        {
                            "title": "Engineer | Research",
                            "subtitle": "Example Org",
                            "dates": "2020–2023",
                            "location": "Leeds",
                            "bullets": ["Initial project milestone."],
                        }
                    ],
                    "education": [
                        {
                            "title": "Engineer | Research",
                            "subtitle": "Example Org",
                            "dates": "2020–2023",
                            "location": "Leeds",
                            "bullets": ["Initial thesis note."],
                        }
                    ],
                },
                cookie=cookie,
            )
            assert org_pipe_seed[0] == 200
            org_only_pipe_edit = {
                **org_pipe_seed[1]["profile"],
                "experience_text": "Engineer | Research | Example Org | Labs | 2020–2023 | Leeds\n- Built distributed research tooling.",
                "project_text": "Engineer | Research | Example Org | Labs | 2020–2023 | Leeds\n- Initial project milestone.",
                "education_text": "Engineer | Research | Example Org | Labs | 2020–2023 | Leeds\n- Initial thesis note.",
            }
            status, org_pipe_saved, _ = call(port, "POST", "/api/profile", org_only_pipe_edit, cookie=cookie)
            assert status == 200, org_pipe_saved
            for section_key, expected_bullet in (
                ("experiences", "Built distributed research tooling."),
                ("projects", "Initial project milestone."),
                ("education", "Initial thesis note."),
            ):
                rec = org_pipe_saved["profile"][section_key][0]
                assert (rec["title"], rec["subtitle"], rec["dates"], rec["location"], rec["bullets"]) == (
                    "Engineer | Research",
                    "Example Org | Labs",
                    "2020–2023",
                    "Leeds",
                    [expected_bullet],
                ), (section_key, rec)

            # B2(a5): Single-field edit on multi-pipe record (`title="Engineer | Research"`,
            # `organization="Example Org | Labs"`, `dates="2020–2023"`, `location="Leeds | York"`):
            # changing ONLY `dates` to `"Undated"` preserves all four pipe-bearing slots cleanly.
            multi_pipe_seed = call(
                port,
                "POST",
                "/api/profile",
                {
                    "name": "Jane London",
                    "experiences": [
                        {
                            "title": "Engineer | Research",
                            "organization": "Example Org | Labs",
                            "dates": "2020–2023",
                            "location": "Leeds | York",
                            "bullets": ["Built distributed research tooling."],
                        }
                    ],
                    "projects": [
                        {
                            "title": "Engineer | Research",
                            "organization": "Example Org | Labs",
                            "dates": "2020–2023",
                            "location": "Leeds | York",
                            "bullets": ["Initial project milestone."],
                        }
                    ],
                    "education": [
                        {
                            "title": "Engineer | Research",
                            "organization": "Example Org | Labs",
                            "dates": "2020–2023",
                            "location": "Leeds | York",
                            "bullets": ["Initial thesis note."],
                        }
                    ],
                },
                cookie=cookie,
            )
            assert multi_pipe_seed[0] == 200
            undated_multi_pipe_edit = {
                **multi_pipe_seed[1]["profile"],
                "experience_text": "Engineer | Research | Example Org | Labs | Undated | Leeds | York\n- Built distributed research tooling.",
                "project_text": "Engineer | Research | Example Org | Labs | Undated | Leeds | York\n- Initial project milestone.",
                "education_text": "Engineer | Research | Example Org | Labs | Undated | Leeds | York\n- Initial thesis note.",
            }
            status, undated_multi_pipe_saved, _ = call(port, "POST", "/api/profile", undated_multi_pipe_edit, cookie=cookie)
            assert status == 200, undated_multi_pipe_saved
            for section_key, expected_bullet in (
                ("experiences", "Built distributed research tooling."),
                ("projects", "Initial project milestone."),
                ("education", "Initial thesis note."),
            ):
                rec = undated_multi_pipe_saved["profile"][section_key][0]
                assert (rec["title"], rec["subtitle"], rec["dates"], rec["location"], rec["bullets"]) == (
                    "Engineer | Research",
                    "Example Org | Labs",
                    "Undated",
                    "Leeds | York",
                    [expected_bullet],
                ), (section_key, rec)

            # Also verify single-slot anchor matcher directly for title, organization, dates, and location edits.
            anchor_existing = {
                "title": "Engineer | Research",
                "subtitle": "Example Org | Labs",
                "dates": "2020–2023",
                "location": "Leeds | York",
            }
            assert app._parse_edited_header_against_existing(
                "Engineer | Research | Example Org | Labs | Undated | Leeds | York",
                anchor_existing,
            ) == ("Engineer | Research", "Example Org | Labs", "Undated", "Leeds | York")
            assert app._parse_edited_header_against_existing(
                "Engineer | Research | Example Org | Labs | 2020–2023 | London | Remote",
                anchor_existing,
            ) == ("Engineer | Research", "Example Org | Labs", "2020–2023", "London | Remote")
            assert app._parse_edited_header_against_existing(
                "Engineer | Research | New Org | Core | 2020–2023 | Leeds | York",
                anchor_existing,
            ) == ("Engineer | Research", "New Org | Core", "2020–2023", "Leeds | York")
            assert app._parse_edited_header_against_existing(
                "Principal | Staff | Example Org | Labs | 2020–2023 | Leeds | York",
                anchor_existing,
            ) == ("Principal | Staff", "Example Org | Labs", "2020–2023", "Leeds | York")

            for old_dates, new_dates in (("2020–2023", ""), ("", ""), ("2020–2023", "2021–2024")):
                status, saved, _ = call(
                    port, "POST", "/api/profile",
                    {"experiences": [{
                        **anchor_existing,
                        "dates": old_dates,
                        "location": "Leeds",
                        "bullets": ["Built distributed research tooling."],
                    }]},
                    cookie=cookie,
                )
                assert status == 200, saved
                status, edited, _ = call(
                    port, "POST", "/api/profile",
                    {"experience_text": (
                        f"Engineer | Research | Example Org | Labs | Core | {new_dates} | Leeds\n"
                        "- Built distributed research tooling."
                    )},
                    cookie=cookie,
                )
                assert status == 200, edited
                rec, = edited["profile"]["experiences"]
                assert (rec["title"], rec["subtitle"], rec["dates"], rec["location"], rec["bullets"]) == (
                    "Engineer | Research", "Example Org | Labs | Core", new_dates, "Leeds",
                    ["Built distributed research tooling."],
                ), (old_dates, new_dates, rec)

            # Preserve date ranges across combined edits and leave a postcode in the location.
            date_edits = (
                ("2020–2021 | 2022–2024", [
                    (old_dates, location, location)
                    for old_dates in ("", "2020–2021", "2022–2024")
                    for location in ("", "Leeds | York")
                ] + [("", "Leeds", "Sydney")]),
                ("2018 | 2020–2023", [("", "Leeds", "York"), ("2018", "Leeds", "Leeds"), ("2018", "Leeds", "York")]),
                ("2018 | Jan 2020", [("2018", "Leeds", "Leeds"), ("2018", "Leeds", "York")]),
                ("2018 | 2019", [("2018", "", "")]),
                ("2018", [("2018", location, "2000 | Sydney") for location in ("Leeds", "Sydney")]),
            )
            for new_dates, prior_fields in date_edits:
                for old_dates, old_location, new_location in prior_fields:
                    status, saved, _ = call(
                        port, "POST", "/api/profile",
                        {"experiences": [{
                            **anchor_existing,
                            "dates": old_dates,
                            "location": old_location,
                            "bullets": ["Built distributed research tooling."],
                        }]},
                        cookie=cookie,
                    )
                    assert status == 200, saved
                    status, edited, _ = call(
                        port, "POST", "/api/profile",
                        {"experience_text": (
                            f"Engineer | Research | Example Org | Labs | {new_dates} | {new_location}\n"
                            "- Built distributed research tooling."
                        )},
                        cookie=cookie,
                    )
                    assert status == 200, edited
                    rec, = edited["profile"]["experiences"]
                    assert rec == {
                        **saved["profile"]["experiences"][0],
                        "dates": new_dates,
                        "location": new_location,
                    }, (old_dates, old_location, new_location, rec)

            # General fallback in `normalize_records` when `len(parts) > 4` without any prior saved record.
            direct_pipe_parsed = app.normalize_records(
                "Engineer | Research | Example Org | 2020–2023 | York\n- Standalone fallback bullet.",
                1,
            )
            assert len(direct_pipe_parsed) == 1
            assert (
                direct_pipe_parsed[0]["title"],
                direct_pipe_parsed[0]["subtitle"],
                direct_pipe_parsed[0]["dates"],
                direct_pipe_parsed[0]["location"],
                direct_pipe_parsed[0]["bullets"],
            ) == ("Engineer | Research", "Example Org", "2020–2023", "York", ["Standalone fallback bullet."])

            # B2(b): Genuinely edited `experience_text` updates records even when stale array is present.
            edited_form = {
                **location_edited_saved["profile"],
                "experience_text": "Staff Engineer | Example Org | 2023–Present | Leeds\n- Led platform reliability.",
            }
            status, genuinely_edited, _ = call(port, "POST", "/api/profile", edited_form, cookie=cookie)
            assert status == 200, genuinely_edited
            assert genuinely_edited["profile"]["experiences"][0]["title"] == "Staff Engineer"
            assert genuinely_edited["profile"]["experiences"][0]["location"] == "Leeds"

            # B2(c): Cleared `""` clears records to `[]` even when stale array is present.
            cleared_form = {
                **genuinely_edited["profile"],
                "experience_text": "",
                "project_text": "",
                "education_text": "",
            }
            status, cleared_saved, _ = call(port, "POST", "/api/profile", cleared_form, cookie=cookie)
            assert status == 200, cleared_saved
            assert cleared_saved["profile"]["experiences"] == []
            assert cleared_saved["profile"]["projects"] == []
            assert cleared_saved["profile"]["education"] == []

            # B2(d): `null` (`None`) falls back to the supplied array.
            null_text_payload = {
                "name": "Jane London",
                "experiences": [{"title": "Fallback Role", "subtitle": "Example Org", "dates": "2024", "location": "Leeds", "bullets": []}],
                "experience_text": None,
            }
            status, null_fallback, _ = call(port, "POST", "/api/profile", null_text_payload, cookie=cookie)
            assert status == 200, null_fallback
            assert len(null_fallback["profile"]["experiences"]) == 1
            assert null_fallback["profile"]["experiences"][0]["title"] == "Fallback Role"

            # B2(e): Non-string `*_text` (such as `42`) returns HTTP 400 without clearing saved records.
            for bad_key, bad_val in (("experience_text", 42), ("project_text", 42), ("education_text", ["not-a-string"])):
                status, bad_resp, _ = call(
                    port,
                    "POST",
                    "/api/profile",
                    {**null_fallback["profile"], bad_key: bad_val},
                    cookie=cookie,
                )
                assert status == 400 and "error" in bad_resp, (bad_key, status, bad_resp)
            status, intact_after_400, _ = call(port, "GET", "/api/profile", cookie=cookie)
            assert status == 200 and intact_after_400["experiences"][0]["title"] == "Fallback Role"

            # B5(1): Non-object JSON bodies (`[]` and `null`) return HTTP 400 (never 500) and create no stray workspaces.
            ws_count_before = len(list(app.WORKSPACES_ROOT.iterdir()))
            for bad_raw in ("[]", "null"):
                for route in ("/api/import-text", "/api/upload", "/api/cv", "/api/profile"):
                    status, err_payload, err_cookie = call_raw(port, "POST", route, bad_raw)
                    assert status == 400 and "error" in err_payload, (route, bad_raw, status, err_payload)
                    assert err_cookie == "", (route, bad_raw, err_cookie)
            assert len(list(app.WORKSPACES_ROOT.iterdir())) == ws_count_before

            # B5(2): 250-letter + `.txt` filenames succeed with HTTP 200 and stay well within OS NAME_MAX.
            long_name = ("a" * 250) + ".txt"
            status, long_upload, _ = call(port, "POST", "/api/upload", {"name": long_name, "content": encoded_cv}, cookie=cookie)
            assert status == 200, long_upload
            assert long_upload["profile"]["uploaded_file"].endswith(".txt")
            assert len(long_upload["profile"]["uploaded_file"].encode("utf-8")) <= 120
            status, long_cv_alias, _ = call(port, "POST", "/api/cv", {"name": long_name, "content": encoded_cv}, cookie=cookie)
            assert status == 200, long_cv_alias
            status, long_import, _ = call(port, "POST", "/api/import-text", {"text": markdown_cv, "filename": long_name}, cookie=cookie)
            assert status == 200, long_import
            for stored in app.WORKSPACES_ROOT.rglob("*.txt"):
                assert len(stored.name.encode("utf-8")) < 255, stored.name

            status, second_profile, second_cookie = call(port, "GET", "/api/profile")
            assert status == 200 and second_profile["name"] == "" and second_profile["email"] == ""
            assert cookie != second_cookie.split(";", 1)[0]
        finally:
            server.shutdown()
            server.server_close()
    print("Field Notes workspace test passed: isolated workspaces, /api/import-text, /api/cv, and *_text edit persistence verified.")


if __name__ == "__main__":
    main()

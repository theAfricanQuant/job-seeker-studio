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


def call(port: int, method: str, path: str, body: dict | None = None, cookie: str = "") -> tuple[int, dict, str]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
    response = connection.getresponse()
    payload = json.loads(response.read().decode("utf-8"))
    set_cookie = response.getheader("Set-Cookie") or ""
    connection.close()
    return response.status, payload, set_cookie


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

            # Verify POST /api/import-text end-to-end with pasted Markdown CV.
            markdown_cv = (
                "# Jorge González\n"
                "**Senior Backend Engineer** | jorge.gonzalez@example.com | +34 600 123 456 | Madrid, Spain\n\n"
                "## Skills\n"
                "- `Python`, `FastAPI`, `PostgreSQL`\n\n"
                "## Work Experience\n"
                "### **Senior Backend Engineer** | *FinTech Iberia* | Jan 2021 – Present | Madrid\n"
                "- Built instant settlement services in Python.\n\n"
                "## Education\n"
                "- MSc Computer Science | Universidad Politécnica de Madrid | 2016 - 2018\n"
            )
            status, imported, _ = call(port, "POST", "/api/import-text", {"text": markdown_cv, "filename": "pasted-cv.md"}, cookie=cookie)
            assert status == 200, imported
            assert imported["profile"]["name"] == "Jorge González", imported
            assert imported["profile"]["email"] == "jorge.gonzalez@example.com"
            assert imported["profile"]["uploaded_file"] == "pasted-cv.md"
            assert len(imported["profile"]["experiences"]) == 1
            assert imported["profile"]["experiences"][0]["title"] == "Senior Backend Engineer"
            assert imported["profile"]["experiences"][0]["subtitle"] == "FinTech Iberia"
            assert "extracted_text" in imported and "Senior Backend Engineer | FinTech Iberia" in imported["extracted_text"]
            assert "warning" in imported and imported["warning"] == ""

            # Verify empty and oversized text imports return HTTP 400.
            status, empty_err, _ = call(port, "POST", "/api/import-text", {"text": "   "}, cookie=cookie)
            assert status == 400 and "error" in empty_err
            status, huge_err, _ = call(port, "POST", "/api/import-text", {"text": "a" * (app.MAX_IMPORT_TEXT_BYTES + 10)}, cookie=cookie)
            assert status == 400 and "error" in huge_err

            # Verify POST /api/upload and POST /api/cv return `extracted_text` alongside `profile`.
            encoded_cv = base64.b64encode(markdown_cv.encode("utf-8")).decode("ascii")
            for upload_route in ("/api/upload", "/api/cv"):
                status, uploaded, _ = call(port, "POST", upload_route, {"name": "jorge.md", "content": encoded_cv}, cookie=cookie)
                assert status == 200, (upload_route, uploaded)
                assert uploaded["profile"]["name"] == "Jorge González"
                assert "extracted_text" in uploaded and "Jorge González" in uploaded["extracted_text"]
                assert uploaded["reader"] == "rules" and "message" in uploaded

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
                    "name": "Jorge González",
                    "experiences": [{"title": "Array Only Role", "subtitle": "Example Org", "dates": "2024", "location": "Madrid", "bullets": ["Verified backward compatibility."]}],
                },
                cookie=cookie,
            )
            assert status == 200 and array_only["profile"]["experiences"][0]["title"] == "Array Only Role"

            status, second_profile, second_cookie = call(port, "GET", "/api/profile")
            assert status == 200 and second_profile["name"] == "" and second_profile["email"] == ""
            assert cookie != second_cookie.split(";", 1)[0]
        finally:
            server.shutdown()
            server.server_close()
    print("Field Notes workspace test passed: isolated workspaces, /api/import-text, /api/cv, and *_text edit persistence verified.")


if __name__ == "__main__":
    main()

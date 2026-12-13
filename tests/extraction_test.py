"""Regression checks for reading a candidate's name and location out of a CV.

A CV that simply puts the name on the first line is the common case and must work;
a CV that never states a name must not have one invented for it.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TEXT_CASES = [
    ("name on the first line", "Priya Raman\npriya@example.com\nFrankfurt, Germany\n\nWork Experience\nAnalyst | Acme | 2020 - 2023", "Priya Raman", "Frankfurt, Germany"),
    ("name in capitals", "PRIYA RAMAN\nFrankfurt, Germany\n\nWork Experience\nAnalyst | Acme | 2020 - 2023", "PRIYA RAMAN", "Frankfurt, Germany"),
    ("name after a CV heading", "Curriculum Vitae\nPriya Raman\nOberursel, Germany\n", "Priya Raman", "Oberursel, Germany"),
    ("name labelled", "Name: Priya Raman\nLocation: Frankfurt, Germany\n", "Priya Raman", "Frankfurt, Germany"),
    ("job title before the name", "Senior Data Scientist\nPriya Raman\nFrankfurt, Germany\n", "Priya Raman", "Frankfurt, Germany"),
    ("name with credentials", "Priya Raman, MSc\nFrankfurt, Germany\n", "Priya Raman", "Frankfurt, Germany"),
    ("name with particles", "Maria de la Cruz Fernandez\nMadrid, Spain\n", "Maria de la Cruz Fernandez", "Madrid, Spain"),
    ("three-part name", "Ene Sandra Macharm\nOberursel, Germany\n", "Ene Sandra Macharm", "Oberursel, Germany"),
    ("city and country", "Tiku Allu\ntiku@example.com | +234 803 555 0199\nAbuja, Nigeria\n", "Tiku Allu", "Abuja, Nigeria"),
    (
        "personal data block with a title after the comma",
        "Personal Data:\nName: Ricky Sambo Macharm, PEM™\nDate of Birth: 27/10/1974\nPlace of Birth: Jos, Nigeria\nNationality: Nigerian\nAddress: Works and maintenance, National Veterinary Research Institute, Vom, Plateau State.\nE-Mail: ricky.macharm@gmail.com\nMobile #: +2347055743990; +2348033866978\n",
        "Ricky Sambo Macharm",
        "Vom, Plateau State",
    ),
    (
        "personal data block, title without a comma",
        "Name: Ricky Sambo Macharm PEM\nNationality: Nigerian\nAddress: Vom, Plateau State\nMobile #: +2347055743990\n",
        "Ricky Sambo Macharm",
        "Vom, Plateau State",
    ),
    (
        # Word exports put a zero-width space inside the label; it must not reach the name.
        "labelled name carrying a zero-width space",
        "Personal Data:\nName:\u200b Priya Raman, PhD\nDate of Birth: 01/01/1985\nAddress: 12 Main Street, Oberursel,\n        Germany\n",
        "Priya Raman",
        "Oberursel, Germany",
    ),
    (
        # A postal address that wraps must keep its last two parts, not its first two.
        "wrapped postal address",
        "Priya Raman\nAddress: Works and maintenance, Federal Research Institute,\n        Zaria, Kaduna State.\n",
        "Priya Raman",
        "Zaria, Kaduna State",
    ),
    ("accented Spanish name on contact header line", "Jorge González | jorge.gonzalez@example.com | +34 600 123 456 | Madrid, Spain\n", "Jorge González", "Madrid, Spain"),
    ("decomposed Unicode accent normalised to NFC", "Jorge Gonza\u0301lez\njorge.gonzalez@example.com\nMadrid\n", "Jorge González", "Madrid"),
    ("leading honorific with three-part accented name", "Dr. María José López\nmaria.lopez@example.es | Barcelona, Spain\n", "Dr. María José López", "Barcelona, Spain"),
    ("French and German accented name", "François Müller\nfrancois.muller@example.ch | Zurich, Switzerland\n", "François Müller", "Zurich, Switzerland"),
    ("Nordic accented name with Eng. honorific", "Eng. Søren Østergaard\nsoren.ostergaard@example.dk | Copenhagen, Denmark\n", "Eng. Søren Østergaard", "Copenhagen, Denmark"),
    ("Prof. honorific name", "Prof. François Müller\nGeneva, Switzerland\n", "Prof. François Müller", "Geneva, Switzerland"),
    ("three-word name below CV heading", "CV\nJorge Luis González\nMadrid, Spain\n", "Jorge Luis González", "Madrid, Spain"),
    ("three-word name below Resume heading", "Resume\nMaría José López\nMadrid, Spain\n", "María José López", "Madrid, Spain"),
]

NO_NAME_CASES = [
    ("headings only", "Curriculum Vitae\nProfessional Summary\nExperience\nAnalyst | Acme | 2020 - 2023"),
    ("job title only", "Senior Data Scientist\nFrankfurt, Germany\n\nExperience\nAnalyst | Acme | 2020 - 2023"),
    ("letter-spaced PROFILE heading", "P R O F I L E\nExperience\nAnalyst | Acme | 2020 - 2023"),
    ("letter-spaced CV and SUMMARY headings", "C V\nS U M M A R Y\nS K I L L S\nPython, SQL"),
]

EXPERIENCE_CASES = [
    (
        "a date-led employer-first header whose role wraps onto the next line",
        "Priya Raman\n\nProfessional Experience\n"
        "2007-2018: Research Institute, Vom, Nigeria – Principal Electrical\n"
        "Engineer\n• Led laboratory maintenance work.\n",
        "Principal Electrical Engineer",
        "2007-2018",
        "Research Institute",
        1,
    ),
    (
        "a related-professional-experience heading with employer-first role headers",
        "Ricky Example\n\nRELATED PROFESSIONAL EXPERIENCE\n"
        "2017-Date: Example Energy Ltd., FCT Nigeria – Data Scientist/Energy Manager\n"
        "• Built solar-load models for client sites.\n"
        "2007-2018: National Research Institute, Vom, Nigeria – Principal Electrical Engineer\n"
        "• Led laboratory maintenance work.\n"
        "EDUCATION & CERTIFICATIONS\nBachelor of Engineering\n",
        "Data Scientist/Energy Manager",
        "2017-Date",
        "Example Energy Ltd.",
        1,
        2,
    ),
    (
        "a role dated \"2007-Date\", bullet glyphs, and the country on its own line",
        "Priya Raman\n\nWork Experience\n2007-Date   SENIOR Engineer: Acme Works, Frankfurt,\n            Germany\n            \u25cf Maintenance of laboratory equipment;\n            \u25cf Calibration of new and old equipment;\n2001-2005   Other Company, Berlin\n            \u25cf Publishing quarterly newsletters;\n",
        "SENIOR Engineer",
        "2007-Date",
        "Acme Works",
        2,
    ),
    (
        "a two-column CV: the heading shares its line, dates sit in a left column, border glyphs",
        "Ene Example\n\nWork Experience   Africa Partnerships Energy Coordinator|\n"
        "GIZ - GET.transform Germany\n11/2022 - till date\n"
        "\u2022 Responsibility for African Partnerships in the Renewable Energy Sector\n"
        "10/2020 - 10/2022\n"
        "\u2022 Coordination of GIZ support to the African School of Reg-\nulation\n"
        "Head of Component Solar Electrification & Market Development|\n"
        "GIZ (1700 + G300) - Energy Programme Ethiopia\n"
        "\u2022 Implementation responsibility for EnDev's biggest component\n",
        "Africa Partnerships Energy Coordinator",
        "11/2022 - till date",
        "GIZ - GET.transform Germany",
        2,
        2,
    ),
    (
        "month-name date ranges and tight inline pipes",
        "Jorge González\n\nWork Experience\n"
        "Senior Backend Engineer|FinTech Iberia|Jan 2020 – Mar 2023|Madrid\n"
        "- Built SEPA instant payment APIs in Python.\n"
        "- Cut settlement latency by 40%.\n"
        "Software Engineer|Norte Digital|May 2018 - Dec 2019|Barcelona\n"
        "- Automated reconciliation jobs.\n",
        "Senior Backend Engineer",
        "Jan 2020 – Mar 2023",
        "FinTech Iberia",
        2,
        2,
    ),
    (
        "full month name with 'to Present' and @ role separator",
        "Jorge González\n\nExperience\n"
        "Software Engineer @ ExamplePay | September 2019 to Present | Madrid\n"
        "• Designed event-driven ledger services.\n"
        "Junior Developer @ IberiaLabs | 01/2017-08/2019 | Valencia\n"
        "• Built internal analytics dashboards.\n",
        "Software Engineer",
        "September 2019 to Present",
        "ExamplePay",
        1,
        2,
    ),
    (
        "header-above-date segmentation without stealing role 2 header",
        "Jorge González\n\nProfessional Experience\n"
        "Staff Software Engineer — FinTech Iberia\n"
        "Jan 2021 – Mar 2024 | Madrid, Spain\n"
        "• Led migration of core ledger services to Python.\n"
        "• Mentored five backend engineers.\n\n"
        "Backend Engineer | Norte Digital S.L.\n"
        "05/2018 - 12/2020 | Barcelona\n"
        "• Built high-throughput webhook delivery workers.\n",
        "Staff Software Engineer",
        "Jan 2021 – Mar 2024",
        "FinTech Iberia",
        2,
        2,
    ),
]

LANGUAGE_CASES = [
    (
        "a language table",
        "Priya Raman\n\nLANGUAGE PROFICIENCY\nLANGUAGE   WRITTEN   SPOKEN   READING   LISTENING\nENGLISH    excellent excellent excellent excellent\nHAUSA      average   average   average   above average\n\nHOBBIES\n\u25cf Reading\n",
        ["ENGLISH — excellent", "HAUSA — average"],
    ),
    (
        "languages as a list",
        "Priya Raman\n\nLanguages: English (fluent), German (basic)\n",
        ["English — fluent", "German — basic"],
    ),
    (
        "a language block whose heading shares its line",
        "Ene Example\n\nLanguages   English: Oral and writing proficiency\nGerman: Basic\n"
        "Other relevant information (e.g., Publications):\nGEISSLER, S (2018): Transition to-\n",
        ["English — Oral and writing proficiency", "German — basic"],
    ),
    (
        "multi-item languages separated by middle dots in a Languages section",
        "Jorge González\n\nLanguages\nSpanish (Native) · English (Fluent) · French (Basic)\n\nExperience\nEngineer | Acme | 2020-2023\n",
        ["Spanish — native", "English — fluent", "French — basic"],
    ),
    (
        "multi-item languages separated by pipes and bullets with CEFR levels",
        "Jorge González\n\nSpoken Languages\nSpanish — Native | English — C1 • German — B2\n",
        ["Spanish — native", "English — C1", "German — B2"],
    ),
]


def load_app():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location("field_notes_extraction", ROOT / "app.py")
    assert spec is not None
    app = importlib.util.module_from_spec(spec)
    sys.modules["field_notes_extraction"] = app
    assert spec.loader
    spec.loader.exec_module(app)
    return app


def configure_temp_workspace(app, temp_dir: Path) -> None:
    app.DATA_ROOT = temp_dir / "local_data"
    app.WORKSPACES_ROOT = app.DATA_ROOT / "workspaces"
    app.UPLOADS = app.DATA_ROOT / "uploads"
    app.DOCUMENTS = app.DATA_ROOT / "documents"
    app.PROFILE_FILE = app.DATA_ROOT / "profile.json"
    app.JOB_CACHE_FILE = app.DATA_ROOT / "job_matches.json"
    app.ensure_data_directories()


def fixture_pdfs(app, temp_dir: Path) -> list[Path]:
    """Use pre-rendered fixture PDFs; compile into temp_dir only if a .pdf is missing."""
    rendered: list[Path] = []
    for source in sorted((ROOT / "tests" / "fixtures").glob("*.typ")):
        tracked_pdf = source.with_suffix(".pdf")
        if tracked_pdf.exists():
            rendered.append(tracked_pdf)
            continue
        output = temp_dir / f"{source.stem}.pdf"
        ok, error = app.compile_typst(source, output)
        if not ok:
            raise SystemExit(f"could not render {source.name}: {error}")
        rendered.append(output)
    return rendered


def ai_cannot_reverse_a_sound_role(app) -> tuple[str, str]:
    """A confident model answer must not undo a complete deterministic role record."""
    class IncorrectSwapper:
        class Unavailable(RuntimeError):
            pass

        @staticmethod
        def merge_units(lines):
            return lines

        @staticmethod
        def name_choice(_units):
            return "none", 1.0

        @staticmethod
        def header_order(_title, _organisation):
            return True, 0.99

    body = (
        "Priya Raman\n\nWork Experience\n"
        "2020-2023: Acme Energy Ltd., Lagos, Nigeria – Data Scientist\n"
        "• Built research models.\n"
    )
    original = app.ai_reader
    app.ai_reader = IncorrectSwapper
    try:
        profile, _ = app.ai_hybrid_profile(body, "sample.txt", "ai-safety-fixture-token")
    finally:
        app.ai_reader = original
    role = profile["experiences"][0]
    return role["title"], role["subtitle"]


def check_two_column_pdf(app, temp_dir: Path, failures: list[str]) -> None:
    if not shutil.which("typst"):
        failures.append("two-column PDF: typst binary is missing")
        return
    typst_source = temp_dir / "two_column_jorge.typ"
    pdf_output = temp_dir / "two_column_jorge.pdf"
    typst_source.write_text(
        """#set page(paper: "a4", margin: (x: 18mm, y: 16mm))
#set text(font: "DejaVu Sans", size: 9.5pt)

#text(size: 18pt, weight: "bold")[Jorge González] \\
#text(size: 11pt)[Senior Backend Engineer]
#v(8pt)

#grid(
  columns: (155pt, 1fr),
  gutter: 24pt,
  [
    *CONTACT* \\
    jorge.gonzalez\\@example.com \\
    +34 600 123 456 \\
    Madrid, Spain

    #v(10pt)
    *SKILLS* \\
    Python, FastAPI, PostgreSQL \\
    Docker, Kubernetes, SQL

    #v(10pt)
    *LANGUAGES* \\
    Spanish — Native \\
    English — Fluent \\
    French — Basic
  ],
  [
    *WORK EXPERIENCE*

    *Senior Backend Engineer | FinTech Iberia* \\
    Jan 2021 – Present | Madrid \\
    • Built SEPA instant settlement pipelines in Python. \\
    • Cut database query latency by 45% across core ledgers.

    #v(6pt)
    *Software Engineer \\@ NortePay* \\
    May 2018 - Dec 2020 | Barcelona \\
    • Migrated monolithic billing service to event-driven workers. \\
    • Automated nightly reconciliation checks.

    #v(10pt)
    *EDUCATION* \\
    MSc Computer Science | Universidad Politécnica de Madrid | 2016 – 2018
  ],
)
""",
        encoding="utf-8",
    )
    ok, error = app.compile_typst(typst_source, pdf_output)
    if not ok:
        failures.append(f"two-column PDF compile failed: {error}")
        return
    extracted = app.extract_text(pdf_output)
    sidebar_tokens = ("jorge.gonzalez@example.com", "+34 600 123 456", "FastAPI", "Kubernetes", "Spanish")
    main_tokens = ("FinTech Iberia", "NortePay", "Universidad Politécnica", "SEPA instant")
    for raw_line in extracted.splitlines():
        if any(s in raw_line for s in sidebar_tokens) and any(m in raw_line for m in main_tokens):
            failures.append(f"two-column PDF glued left and right columns onto one line: {raw_line!r}")
            break
    profile = app.parse_profile(extracted)
    if profile["name"] != "Jorge González":
        failures.append(f"two-column PDF name: got {profile['name']!r}")
    if profile["email"] != "jorge.gonzalez@example.com" or profile["phone"] != "+34 600 123 456":
        failures.append(f"two-column PDF contact: got email={profile['email']!r} phone={profile['phone']!r}")
    if profile["location"] != "Madrid, Spain":
        failures.append(f"two-column PDF location: got {profile['location']!r}")
    if len(profile["experiences"]) != 2:
        failures.append(f"two-column PDF roles: got {len(profile['experiences'])} ({profile['experiences']!r})")
    else:
        r0, r1 = profile["experiences"]
        if (r0["title"], r0["subtitle"], r0["dates"], len(r0["bullets"])) != ("Senior Backend Engineer", "FinTech Iberia", "Jan 2021 – Present", 2):
            failures.append(f"two-column PDF role 1 mismatch: {r0!r}")
        if (r1["title"], r1["subtitle"], r1["dates"], len(r1["bullets"])) != ("Software Engineer", "NortePay", "May 2018 - Dec 2020", 2):
            failures.append(f"two-column PDF role 2 mismatch: {r1!r}")
    if len(profile["education"]) != 1 or profile["education"][0]["subtitle"] != "Universidad Politécnica de Madrid":
        failures.append(f"two-column PDF education mismatch: {profile['education']!r}")
    if profile["languages"] != ["Spanish — native", "English — fluent", "French — basic"]:
        failures.append(f"two-column PDF languages mismatch: {profile['languages']!r}")
    for skill in ("FastAPI", "PostgreSQL", "Docker", "Kubernetes"):
        if skill not in profile["skills"]:
            failures.append(f"two-column PDF missing skill {skill!r} in {profile['skills']!r}")
    if any("FinTech" in s or "SEPA" in s or "Senior Backend" in s for s in profile["skills"]):
        failures.append(f"two-column PDF skills leaked into Work Experience: {profile['skills']!r}")

    # Variant 2: Full-height left sidebar starting at page top alongside right main column holding candidate name.
    full_sidebar_typ = temp_dir / "full_sidebar_jorge.typ"
    full_sidebar_pdf = temp_dir / "full_sidebar_jorge.pdf"
    full_sidebar_typ.write_text(
        """#set page(paper: "a4", margin: (x: 18mm, y: 16mm))
#set text(font: "DejaVu Sans", size: 9.5pt)

#grid(
  columns: (155pt, 1fr),
  gutter: 24pt,
  [
    *CONTACT* \\
    jorge.gonzalez\\@example.com \\
    +34 600 123 456 \\
    Madrid, Spain

    #v(10pt)
    *SKILLS* \\
    Python, FastAPI, PostgreSQL \\
    Docker, Kubernetes, SQL

    #v(10pt)
    *LANGUAGES* \\
    Spanish — Native \\
    English — Fluent
  ],
  [
    #text(size: 17pt, weight: "bold")[Jorge González] \\
    Senior Backend Engineer

    #v(8pt)
    *WORK EXPERIENCE* \\
    *Senior Backend Engineer | FinTech Iberia* \\
    Jan 2021 – Present | Madrid \\
    • Built SEPA instant settlement pipelines in Python.

    #v(8pt)
    *EDUCATION* \\
    MSc Computer Science | Universidad Politécnica de Madrid | 2016 – 2018
  ],
)
""",
        encoding="utf-8",
    )
    ok2, error2 = app.compile_typst(full_sidebar_typ, full_sidebar_pdf)
    if not ok2:
        failures.append(f"full-sidebar two-column PDF compile failed: {error2}")
        return
    extracted2 = app.extract_text(full_sidebar_pdf)
    profile2 = app.parse_profile(extracted2)
    if profile2["name"] != "Jorge González" or len(profile2["experiences"]) != 1 or not profile2["education"]:
        failures.append(f"full-sidebar two-column PDF parse mismatch: {profile2!r}")
    if app._parse_pdftotext_bbox_xml("") != "" or app._parse_pdftotext_bbox_xml("<html><body><doc><page width='595' height='842'/></doc></body></html>") != "":
        failures.append("empty bbox XML should return empty string to trigger clean pdftotext UTF-8 fallback")


def check_compact_inline_pipe_and_markdown_cvs(app, failures: list[str]) -> None:
    compact_cv = (
        "Jorge Gonza\u0301lez|jorge.gonzalez@example.com|+34 600 123 456|Madrid\n"
        "Skills\n"
        "Python|FastAPI|PostgreSQL|Docker\n"
        "Experience\n"
        "Senior Backend Engineer|FinTech Iberia|Jan 2020-Mar 2023|Madrid\n"
        "- Built SEPA payment APIs in Python and SQL.\n"
        "Software Engineer|Norte Digital S.L.|01/2018-12/2019|Barcelona\n"
        "- Designed event-driven invoicing services.\n"
        "Education\n"
        "MSc Computer Science|Universidad Polite\u0301cnica de Madrid|2016-2018|Madrid\n"
        "Languages: Spanish (Native)|English (C1)|French (Basic)\n"
    )
    parsed = app.parse_profile(compact_cv)
    if parsed["name"] != "Jorge González":
        failures.append(f"compact pipe CV name: got {parsed['name']!r}")
    if parsed["email"] != "jorge.gonzalez@example.com" or parsed["phone"] != "+34 600 123 456" or parsed["location"] != "Madrid":
        failures.append(f"compact pipe CV contact mismatch: {parsed['email']!r} / {parsed['phone']!r} / {parsed['location']!r}")
    if len(parsed["experiences"]) != 2:
        failures.append(f"compact pipe CV experiences count: {len(parsed['experiences'])}")
    else:
        first, second = parsed["experiences"]
        if (first["title"], first["subtitle"], first["dates"], first["location"]) != ("Senior Backend Engineer", "FinTech Iberia", "Jan 2020-Mar 2023", "Madrid"):
            failures.append(f"compact pipe CV role 1 mismatch: {first!r}")
        if (second["title"], second["subtitle"], second["dates"], second["location"]) != ("Software Engineer", "Norte Digital S.L.", "01/2018-12/2019", "Barcelona"):
            failures.append(f"compact pipe CV role 2 mismatch: {second!r}")
    if not parsed["education"] or parsed["education"][0]["subtitle"] != "Universidad Politécnica de Madrid":
        failures.append(f"compact pipe CV education mismatch: {parsed['education']!r}")
    if parsed["languages"] != ["Spanish — native", "English — C1", "French — basic"]:
        failures.append(f"compact pipe CV languages mismatch: {parsed['languages']!r}")
    if any("FinTech" in s or "Senior Backend" in s or "SEPA" in s for s in parsed["skills"]):
        failures.append(f"compact pipe CV skills leaked across Experience heading: {parsed['skills']!r}")

    # Year-range phone guard: 4-digit year ranges and numeric dates must never match as phone numbers.
    no_phone_cv = (
        "Jorge González\njorge.gonzalez@example.com | Madrid, Spain\nDate of Birth: 14/05/1990\n\n"
        "Work Experience\nSoftware Engineer | FinTech Iberia | 2016 - 2019 | Madrid\n"
        "• Built risk pipelines from 01/2017 - 03/2019.\n"
    )
    if app.parse_profile(no_phone_cv)["phone"] != "":
        failures.append(f"year-range phone guard failed: got {app.parse_profile(no_phone_cv)['phone']!r}")

    # Pasted Markdown CV (unit-level check).
    markdown_cv = """# Jorge González
**Senior Backend Engineer** | [jorge.gonzalez@example.com](mailto:jorge.gonzalez@example.com) | +34 600 123 456 | Madrid, Spain

## Skills
- `Python`, `FastAPI`, `PostgreSQL`, `Docker`

## Work Experience
### **Senior Backend Engineer** | *FinTech Iberia* | Jan 2021 – Present | Madrid
* Built *low-latency* settlement workers in `Python`.
* Reduced batch processing window by **60%**.

### **Backend Developer** @ __NortePay__ | May 2018 - Dec 2020 | Barcelona
- Shipped webhook retry queues.

## Education
- **MSc Computer Science** — Universidad Politécnica de Madrid (2016 - 2018)

## Languages
Spanish (Native) · English (Fluent)
"""
    md_parsed = app.parse_profile(markdown_cv)
    if md_parsed["name"] != "Jorge González" or md_parsed["email"] != "jorge.gonzalez@example.com":
        failures.append(f"markdown CV header mismatch: {md_parsed['name']!r} / {md_parsed['email']!r}")
    if len(md_parsed["experiences"]) != 2:
        failures.append(f"markdown CV roles mismatch: {md_parsed['experiences']!r}")
    elif (md_parsed["experiences"][0]["title"], md_parsed["experiences"][0]["subtitle"]) != ("Senior Backend Engineer", "FinTech Iberia"):
        failures.append(f"markdown CV role 1 mismatch: {md_parsed['experiences'][0]!r}")
    elif (md_parsed["experiences"][1]["title"], md_parsed["experiences"][1]["subtitle"]) != ("Backend Developer", "NortePay"):
        failures.append(f"markdown CV role 2 mismatch: {md_parsed['experiences'][1]!r}")
    if "FastAPI" not in md_parsed["skills"] or any("#" in s or "*" in s or "`" in s for s in md_parsed["skills"]):
        failures.append(f"markdown CV skills not cleaned: {md_parsed['skills']!r}")


def check_hard_text_fixtures(app, failures: list[str]) -> None:
    hard_dir = ROOT / "tests" / "fixtures" / "hard"
    emp = app.parse_profile((hard_dir / "employer-first.txt").read_text(encoding="utf-8"))
    if emp["name"] != "Dr. Tobias Bergmann" or len(emp["experiences"]) != 2:
        failures.append(f"employer-first.txt header/count: name={emp['name']!r} roles={len(emp['experiences'])}")
    else:
        if (emp["experiences"][0]["title"], emp["experiences"][0]["subtitle"], len(emp["experiences"][0]["bullets"])) != ("Senior Perception Engineer", "Acme Robotics GmbH", 2):
            failures.append(f"employer-first.txt role 1: {emp['experiences'][0]!r}")
        if (emp["experiences"][1]["title"], emp["experiences"][1]["subtitle"], len(emp["experiences"][1]["bullets"])) != ("Research Engineer", "Siemens AG", 1):
            failures.append(f"employer-first.txt role 2: {emp['experiences'][1]!r}")

    glued = app.parse_profile((hard_dir / "glued-career-history.txt").read_text(encoding="utf-8"))
    if glued["phone"] != "":
        failures.append(f"glued-career-history.txt matched year range as phone: {glued['phone']!r}")
    if len(glued["experiences"]) != 2 or glued["experiences"][0]["subtitle"] != "Kano Freight Services":
        failures.append(f"glued-career-history.txt roles: {glued['experiences']!r}")


def check_docx_tabs_and_breaks(app, temp_dir: Path, failures: list[str]) -> None:
    docx_path = temp_dir / "tab_break_fixture.docx"
    document_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p>
      <w:r><w:t>Jorge González</w:t><w:tab/><w:t>jorge.gonzalez@example.com</w:t><w:tab/><w:t>Madrid, Spain</w:t></w:r>
    </w:p>
    <w:p>
      <w:r>
        <w:t>Work Experience</w:t><w:br/>
        <w:t>Senior Backend Engineer</w:t><w:tab/><w:t>FinTech Iberia</w:t><w:tab/><w:t>Jan 2020 – Mar 2023</w:t><w:br/>
        <w:t>• Built distributed payment services in Python.</w:t>
      </w:r>
    </w:p>
  </w:body>
</w:document>"""
    with zipfile.ZipFile(docx_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", document_xml)
    extracted = app.extract_text(docx_path)
    if "\t" not in extracted or "\n" not in extracted or "Jorge Gonzálezjorge" in extracted:
        failures.append(f".docx <w:tab/> or <w:br/> lost during extraction: {extracted!r}")
    parsed = app.parse_profile(extracted)
    if parsed["name"] != "Jorge González" or parsed["email"] != "jorge.gonzalez@example.com" or parsed["location"] != "Madrid, Spain":
        failures.append(f".docx parsed header mismatch: {parsed!r}")
    if len(parsed["experiences"]) != 1 or (parsed["experiences"][0]["title"], parsed["experiences"][0]["subtitle"], parsed["experiences"][0]["dates"]) != ("Senior Backend Engineer", "FinTech Iberia", "Jan 2020 – Mar 2023"):
        failures.append(f".docx parsed experience mismatch: {parsed['experiences']!r}")


def check_ai_network_guard(app, failures: list[str]) -> None:
    import ai_reader

    saved_env = {k: os.environ.get(k) for k in ("FIELD_NOTES_AI", "TYPESAFE_API_KEY", "FIELD_NOTES_AI_ENV")}
    original_urlopen = urllib.request.urlopen

    def forbidden_urlopen(*_args, **_kwargs):
        raise AssertionError("Outbound network call attempted while AI is disabled or missing API key!")

    sample_cv = "Jorge González\njorge.gonzalez@example.com\nMadrid, Spain\n\nWork Experience\nSoftware Engineer | FinTech Iberia | 2020 - 2023\n• Built payment APIs.\n"
    urllib.request.urlopen = forbidden_urlopen
    try:
        for ai_flag, api_key_val in (("0", "present-but-disabled-key"), ("", "present-but-unset-flag"), ("1", "")):
            os.environ["FIELD_NOTES_AI"] = ai_flag
            os.environ["TYPESAFE_API_KEY"] = api_key_val
            os.environ["FIELD_NOTES_AI_ENV"] = "/nonexistent-field-notes-env"
            profile, notes = app.ai_hybrid_profile(sample_cv, "sample.txt", "network-guard-token")
            if profile["name"] != "Jorge González" or not profile["experiences"]:
                failures.append(f"AI guard fallback corrupted profile ({ai_flag!r}, {api_key_val!r}): {profile!r}")
            if "ai disabled" not in notes:
                failures.append(f"AI guard expected ['ai disabled'] note ({ai_flag!r}, {api_key_val!r}), got {notes!r}")
            try:
                ai_reader._ask("Pick one", {"a": "option a", "none": "none"}, {"x": 1})
                failures.append(f"ai_reader._ask() did not raise Unavailable when disabled ({ai_flag!r}, {api_key_val!r})")
            except ai_reader.Unavailable:
                pass
    except AssertionError as error:
        failures.append(str(error))
    finally:
        urllib.request.urlopen = original_urlopen
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def main() -> None:
    app = load_app()
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="field-notes-extraction-") as temporary:
        temp_dir = Path(temporary)
        configure_temp_workspace(app, temp_dir)

        for label, body, expected_name, expected_location in TEXT_CASES:
            lines = app.cv_lines(body)
            name, location = app.parsed_name(lines), app.parsed_location(lines)
            if name != expected_name or location != expected_location:
                failures.append(f"{label}: got name={name!r} location={location!r}, expected {expected_name!r} / {expected_location!r}")

        for label, body in NO_NAME_CASES:
            name = app.parsed_name(app.cv_lines(body))
            if name:
                failures.append(f"{label}: invented the name {name!r}")

        for case in EXPERIENCE_CASES:
            label, body, expected_title, expected_dates, expected_org, expected_bullets = case[:6]
            expected_roles = case[6] if len(case) > 6 else None
            records = app.parse_work_experience(app.cv_lines(body))
            if not records:
                failures.append(f"{label}: no role was read")
                continue
            if expected_roles is not None and len(records) != expected_roles:
                failures.append(f"{label}: read {len(records)} roles, expected {expected_roles}")
            first = records[0]
            if first["title"] != expected_title or first["dates"] != expected_dates or first["subtitle"] != expected_org or len(first["bullets"]) != expected_bullets:
                failures.append(
                    f"{label}: got {first['title']!r} / {first['dates']!r} / {first['subtitle']!r} / "
                    f"{len(first['bullets'])} bullets, expected {expected_title!r} / {expected_dates!r} / {expected_org!r} / {expected_bullets}"
                )
            if label == "header-above-date segmentation without stealing role 2 header" and len(records) == 2:
                second = records[1]
                if (second["title"], second["subtitle"], second["dates"], second["location"], len(second["bullets"])) != (
                    "Backend Engineer", "Norte Digital S.L.", "05/2018 - 12/2020", "Barcelona", 1
                ):
                    failures.append(f"{label} role 2 mismatch: {second!r}")

        ai_title, ai_org = ai_cannot_reverse_a_sound_role(app)
        if (ai_title, ai_org) != ("Data Scientist", "Acme Energy Ltd."):
            failures.append(f"AI reversed a sound role: got {ai_title!r} / {ai_org!r}")

        for label, body, expected in LANGUAGE_CASES:
            got = app.parse_languages(app.cv_lines(body))
            if got != expected:
                failures.append(f"{label}: got {got!r}, expected {expected!r}")

        samples = sorted((ROOT / "template_samples" / "pdfs").glob("*.pdf"))
        for sample in samples:
            name = app.parsed_name(app.cv_lines(app.extract_text(sample)))
            if not name:
                failures.append(f"{sample.name}: no name found in the rendered sample CV")

        fixtures = fixture_pdfs(app, temp_dir)
        for fixture in fixtures:
            text = app.extract_text(fixture)
            if "\u200b" in text:
                failures.append(f"{fixture.name}: the reader kept a zero-width space")
            profile = app.profile_from_text(text, fixture.name, "fixture-token")
            for field in ("name", "location", "headline"):
                if not profile[field]:
                    failures.append(f"{fixture.name}: no {field} read from the fixture CV")
            if not profile["experiences"] or not profile["education"] or not profile["languages"]:
                failures.append(f"{fixture.name}: roles, education or languages came back empty")

        check_two_column_pdf(app, temp_dir, failures)
        check_compact_inline_pipe_and_markdown_cvs(app, failures)
        check_hard_text_fixtures(app, failures)
        check_docx_tabs_and_breaks(app, temp_dir, failures)
        check_ai_network_guard(app, failures)

    if failures:
        print("Field Notes extraction test FAILED")
        for failure in failures:
            print(f"  - {failure}")
        raise SystemExit(1)
    print(
        f"Field Notes extraction test passed: {len(TEXT_CASES)} text shapes, {len(NO_NAME_CASES)} refusals, "
        f"{len(EXPERIENCE_CASES)} role shapes, {len(LANGUAGE_CASES)} language shapes, "
        f"{len(samples)} rendered sample PDFs, {len(fixtures)} fixtures, plus 2-column PDF, Markdown, DOCX, and AI network guard checks."
    )


if __name__ == "__main__":
    main()

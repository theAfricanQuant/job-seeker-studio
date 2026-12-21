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
import time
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
    ("three-part name", "Sade Miriam Afolayan\nOberursel, Germany\n", "Sade Miriam Afolayan", "Oberursel, Germany"),
    ("city and country", "Yemi Okoro\nyemi@example.com | +1 202 555 0142\nAbuja, Nigeria\n", "Yemi Okoro", "Abuja, Nigeria"),
    (
        "personal data block with a title after the comma",
        "Personal Data:\nName: Emeka David Okoro, PEM™\nDate of Birth: 01/02/1980\nPlace of Birth: Jos, Nigeria\nNationality: Nigerian\nAddress: Works and maintenance, Example Research Institute, Vom, Plateau State.\nE-Mail: emeka.okoro@example.com\nMobile #: +12025550143; +12025550144\n",
        "Emeka David Okoro",
        "Vom, Plateau State",
    ),
    (
        "personal data block, title without a comma",
        "Name: Emeka David Okoro PEM\nNationality: Nigerian\nAddress: Vom, Plateau State\nMobile #: +12025550143\n",
        "Emeka David Okoro",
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
    ("accented Spanish name on contact header line", "Inés Valdés | ines.valdes@example.com | +1 202 555 0142 | Madrid, Spain\n", "Inés Valdés", "Madrid, Spain"),
    ("decomposed Unicode accent normalised to NFC", "Inés Valde\u0301s\nines.valdes@example.com\nMadrid\n", "Inés Valdés", "Madrid"),
    ("leading honorific with three-part accented name", "Dr. María José López\nmaria.lopez@example.com | Barcelona, Spain\n", "Dr. María José López", "Barcelona, Spain"),
    ("French and German accented name", "François Müller\nfrancois.muller@example.com | Zurich, Switzerland\n", "François Müller", "Zurich, Switzerland"),
    ("Nordic accented name with Eng. honorific", "Eng. Søren Østergaard\nsoren.ostergaard@example.com | Copenhagen, Denmark\n", "Eng. Søren Østergaard", "Copenhagen, Denmark"),
    ("Prof. honorific name", "Prof. François Müller\nGeneva, Switzerland\n", "Prof. François Müller", "Geneva, Switzerland"),
    ("three-word name below CV heading", "CV\nInés Lucía Valdés\nMadrid, Spain\n", "Inés Lucía Valdés", "Madrid, Spain"),
    ("three-word name below Resume heading", "Resume\nMaría José López\nMadrid, Spain\n", "María José López", "Madrid, Spain"),
    ("personal name containing a city word (Jane London)", "Jane London\njane.london@example.com\nLeeds, United Kingdom\n\nWork Experience\nAnalyst | Acme | 2020 - 2023 | Frankfurt", "Jane London", "Leeds, United Kingdom"),
    ("inline contact header with Jane London", "Jane London | jane@example.com | +44 20 7946 0958 | Leeds\n", "Jane London", "Leeds"),
    ("mixed-case labelled name with uppercase surname", "Name: Anna Maria LIU\nLocation: Bonn, Germany\n", "Anna Maria LIU", "Bonn, Germany"),
]

NO_NAME_CASES = [
    ("headings only", "Curriculum Vitae\nProfessional Summary\nExperience\nAnalyst | Acme | 2020 - 2023"),
    ("job title only", "Senior Data Scientist\nFrankfurt, Germany\n\nExperience\nAnalyst | Acme | 2020 - 2023"),
    ("letter-spaced PROFILE heading", "P R O F I L E\nExperience\nAnalyst | Acme | 2020 - 2023"),
    ("letter-spaced CV and SUMMARY headings", "C V\nS U M M A R Y\nS K I L L S\nPython, SQL"),
    ("standalone place line only", "London, United Kingdom\n\nWork Experience\nAnalyst | Acme | 2020 - 2023"),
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
        "Inés Valdés\n\nWork Experience\n"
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
        "Inés Valdés\n\nExperience\n"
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
        "Inés Valdés\n\nProfessional Experience\n"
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
    (
        "bullet containing a date range stays a bullet rather than splitting into a second job",
        "Jane London\n\nWork Experience\n"
        "Engineer | Example Org | 2022 – Present\n"
        "• Ran Jan 2023 to Mar 2024 migration\n"
        "• Built payment services.\n",
        "Engineer",
        "2022 – Present",
        "Example Org",
        2,
        1,
    ),
    (
        "wrapped achievement line before date-only boundary is not stolen as role 2 header",
        "Jane London\n\nWork Experience\n"
        "Engineer | Example Org | 2022 – Present\n"
        "• Shipped event pipelines across core teams\n"
        "Improved adoption across the core stack\n"
        "03/2019 – 01/2022\n"
        "Senior Analyst | Other Org\n"
        "• Built reporting tools.\n",
        "Engineer",
        "2022 – Present",
        "Example Org",
        1,
        2,
    ),
    (
        "wrapped bullet continuation with inline date before second role",
        "Jane London\n\nWork Experience\n"
        "Engineer | Example Org | 2022 – Present\n"
        "• Ran a phased migration\n"
        "during the Jan 2023 to Mar 2024 rollout\n"
        "03/2019 – 01/2022\n"
        "Senior Analyst | Other Org\n"
        "• Built reporting tools.\n",
        "Engineer",
        "2022 – Present",
        "Example Org",
        1,
        2,
    ),
    (
        "wrapped bullet continuation starting with date range in single-role CV",
        "Jane London\n\nWork Experience\n"
        "Engineer | Example Org | 2022 – Present\n"
        "• Ran a phased migration from\n"
        "Jan 2023 to Mar 2024 across the billing stack\n"
        "• Built payment services.\n",
        "Engineer",
        "2022 – Present",
        "Example Org",
        2,
        1,
    ),
    (
        "completed bullet followed by lowercase-initial eBay structured role header",
        "Jane London\n\nWork Experience\n"
        "Engineer | Example Org | 2022 – Present\n"
        "• Built payment services.\n"
        "eBay Inc. | Senior Analyst | 03/2019 – 01/2022\n"
        "• Built marketplace reporting pipelines.\n",
        "Engineer",
        "2022 – Present",
        "Example Org",
        1,
        2,
    ),
    (
        "wrapped bullet date continuation with em-dash after abbreviation before eBay role header",
        "Jane London\n\nWork Experience\n"
        "Engineer | Example Org | 2022 – Present\n"
        "• Ran a phased migration for Example Inc.\n"
        "during the Jan 2023 to Mar 2024 rollout — without downtime\n"
        "eBay Inc. | Senior Analyst | 03/2019 – 01/2022\n"
        "• Built marketplace reporting pipelines.\n",
        "Engineer",
        "2022 – Present",
        "Example Org",
        1,
        2,
    ),
    (
        "single-role wrapped bullet date continuation with em-dash after trailing abbreviation",
        "Jane London\n\nWork Experience\n"
        "Engineer | Example Org | 2022 – Present\n"
        "• Ran a phased migration for Example Inc.\n"
        "during the Jan 2023 to Mar 2024 rollout — without downtime\n"
        "• Built payment services.\n",
        "Engineer",
        "2022 – Present",
        "Example Org",
        2,
        1,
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
        "Inés Valdés\n\nLanguages\nSpanish (Native) · English (Fluent) · French (Basic)\n\nExperience\nEngineer | Acme | 2020-2023\n",
        ["Spanish — native", "English — fluent", "French — basic"],
    ),
    (
        "multi-item languages separated by pipes and bullets with CEFR levels",
        "Inés Valdés\n\nSpoken Languages\nSpanish — Native | English — C1 • German — B2\n",
        ["Spanish — native", "English — C1", "German — B2"],
    ),
    (
        "pasted pipe language table with Language | Speaking | Writing header",
        "Jane London\n\nLanguage | Speaking | Writing\nEnglish | C1 | B2\nFrench | C2 | C1\n",
        ["English — C1", "French — C2"],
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

#text(size: 18pt, weight: "bold")[Inés Valdés] \\
#text(size: 11pt)[Senior Backend Engineer]
#v(8pt)

#grid(
  columns: (155pt, 1fr),
  gutter: 24pt,
  [
    *CONTACT* \\
    ines.valdes\\@example.com \\
    +1 202 555 0142 \\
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
    sidebar_tokens = ("ines.valdes@example.com", "+1 202 555 0142", "FastAPI", "Kubernetes", "Spanish")
    main_tokens = ("FinTech Iberia", "NortePay", "Universidad Politécnica", "SEPA instant")
    for raw_line in extracted.splitlines():
        if any(s in raw_line for s in sidebar_tokens) and any(m in raw_line for m in main_tokens):
            failures.append(f"two-column PDF glued left and right columns onto one line: {raw_line!r}")
            break
    profile = app.parse_profile(extracted)
    if profile["name"] != "Inés Valdés":
        failures.append(f"two-column PDF name: got {profile['name']!r}")
    if profile["email"] != "ines.valdes@example.com" or profile["phone"] != "+1 202 555 0142":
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
    ines.valdes\\@example.com \\
    +1 202 555 0142 \\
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
    #text(size: 17pt, weight: "bold")[Inés Valdés] \\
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
    if profile2["name"] != "Inés Valdés" or len(profile2["experiences"]) != 1 or not profile2["education"]:
        failures.append(f"full-sidebar two-column PDF parse mismatch: {profile2!r}")
    if app._parse_pdftotext_bbox_xml("") != "" or app._parse_pdftotext_bbox_xml("<html><body><doc><page width='595' height='842'/></doc></body></html>") != "":
        failures.append("empty bbox XML should return empty string to trigger clean pdftotext UTF-8 fallback")

    # NB3: Invalid/incomplete/non-finite PDF word bounding boxes must fall back cleanly instead of defaulting to 0.0.
    for bad_word_attrs in (
        "xMin='10' yMin='20' xMax='50'",  # missing yMax
        "xMin='nan' yMin='20' xMax='50' yMax='30'",
        "xMin='10' yMin='20' xMax='inf' yMax='30'",
        "xMin='80' yMin='20' xMax='50' yMax='30'",  # inverted box
    ):
        bad_xml = f"<html><body><doc><page width='595' height='842'><flow><block><line><word {bad_word_attrs}>Jane</word></line></block></flow></page></doc></body></html>"
        if app._parse_pdftotext_bbox_xml(bad_xml) != "":
            failures.append(f"invalid bbox XML ({bad_word_attrs}) should return '' for clean fallback")

    # B4(1): 3 aligned rows per column ("Technical Skills" on left; "Work Experience", job header, dates on right)
    # must NOT misclassify the right-hand work column as a date rail or return zero roles.
    three_row_typ = temp_dir / "three_row_columns.typ"
    three_row_pdf = temp_dir / "three_row_columns.pdf"
    three_row_typ.write_text(
        """#set page(paper: "a4", margin: (x: 18mm, y: 16mm))
#set text(font: "DejaVu Sans", size: 9.5pt)

#text(size: 16pt, weight: "bold")[Jane London] \\
jane.london\\@example.com | Leeds, UK
#v(10pt)

#grid(
  columns: (170pt, 1fr),
  gutter: 24pt,
  [
    *Technical Skills* \\
    Python, FastAPI \\
    PostgreSQL, Docker
  ],
  [
    *Work Experience* \\
    Software Engineer | Example Org \\
    Jan 2021 – Present
  ],
)
""",
        encoding="utf-8",
    )
    ok3, err3 = app.compile_typst(three_row_typ, three_row_pdf)
    if not ok3:
        failures.append(f"3-row two-column PDF compile failed: {err3}")
    else:
        prof3 = app.parse_profile(app.extract_text(three_row_pdf))
        if len(prof3["experiences"]) != 1:
            failures.append(f"3-row two-column PDF roles expected 1, got {prof3['experiences']!r}")
        else:
            role3 = prof3["experiences"][0]
            if (role3["title"], role3["subtitle"], role3["dates"]) != ("Software Engineer", "Example Org", "Jan 2021 – Present"):
                failures.append(f"3-row two-column PDF role mismatch: {role3!r}")
        for expected_skill in ("Python", "FastAPI", "PostgreSQL", "Docker"):
            if expected_skill not in prof3["skills"]:
                failures.append(f"3-row two-column PDF missing skill {expected_skill!r}: {prof3['skills']!r}")

    # B4(2): Rendered 5-row Language + Proficiency table must keep each row paired rather than splitting columns.
    five_row_lang_typ = temp_dir / "five_row_languages.typ"
    five_row_lang_pdf = temp_dir / "five_row_languages.pdf"
    five_row_lang_typ.write_text(
        """#set page(paper: "a4", margin: (x: 18mm, y: 16mm))
#set text(font: "DejaVu Sans", size: 9.5pt)

#text(size: 16pt, weight: "bold")[Jane London] \\
jane.london\\@example.com | Leeds, UK

#v(10pt)
*Work Experience* \\
Software Engineer | Example Org | 2021 – Present \\
• Built distributed payment services in Python.

#v(10pt)
*Languages*
#grid(
  columns: (130pt, 170pt),
  row-gutter: 6pt,
  [*Language*], [*Proficiency*],
  [English], [Native],
  [German], [Fluent],
  [French], [Professional working],
  [Spanish], [Basic],
)
""",
        encoding="utf-8",
    )
    ok4, err4 = app.compile_typst(five_row_lang_typ, five_row_lang_pdf)
    if not ok4:
        failures.append(f"5-row language table PDF compile failed: {err4}")
    else:
        prof4 = app.parse_profile(app.extract_text(five_row_lang_pdf))
        expected_langs = ["English — native", "German — fluent", "French — professional working", "Spanish — basic"]
        if prof4["languages"] != expected_langs:
            failures.append(f"5-row language table PDF languages: got {prof4['languages']!r}, expected {expected_langs!r}")

    # B4(3): Short-header 3-row 2-column 9.5pt PDF with 21pt gutter (right column width ~90.1pt < 100pt)
    # must split cleanly and extract 1 role (`Analyst` @ `Acme`, `2021–2024`) and all 4 skills.
    short_col_typ = temp_dir / "short_header_two_col.typ"
    short_col_pdf = temp_dir / "short_header_two_col.pdf"
    short_col_typ.write_text(
        """#set page(paper: "a4", margin: (x: 18mm, y: 16mm))
#set text(font: "DejaVu Sans", size: 9.5pt)

#grid(
  columns: (auto, auto),
  gutter: 21pt,
  [
    *Technical Skills* \\
    Python, SQL \\
    Docker, Linux
  ],
  [
    *Work Experience* \\
    Analyst | Acme \\
    2021–2024
  ],
)
""",
        encoding="utf-8",
    )
    ok5, err5 = app.compile_typst(short_col_typ, short_col_pdf)
    if not ok5:
        failures.append(f"short-header 3-row two-column PDF compile failed: {err5}")
    else:
        prof5 = app.parse_profile(app.extract_text(short_col_pdf))
        if len(prof5["experiences"]) != 1:
            failures.append(f"short-header 3-row two-column PDF roles expected 1, got {prof5['experiences']!r}")
        else:
            role5 = prof5["experiences"][0]
            if (role5["title"], role5["subtitle"], role5["dates"]) != ("Analyst", "Acme", "2021–2024"):
                failures.append(f"short-header 3-row two-column PDF role mismatch: {role5!r}")
        for expected_skill in ("Python", "SQL", "Docker", "Linux"):
            if expected_skill not in prof5["skills"]:
                failures.append(f"short-header 3-row two-column PDF missing skill {expected_skill!r}: {prof5['skills']!r}")


def check_experience_text_and_pdf(app, temp_dir: Path, failures: list[str], name, lines, expected) -> None:
    lines = ["Jane London", "Work Experience", *lines]
    typst_source = temp_dir / f"{name}.typ"
    pdf_output = temp_dir / f"{name}.pdf"
    typst_source.write_text(
        '\n'.join(f'#text(font: "DejaVu Sans")[{line}] #linebreak()' for line in lines), encoding="utf-8"
    )
    compiled, error = app.compile_typst(typst_source, pdf_output)
    if not compiled:
        failures.append(f"{name} PDF compile failed: {error}")
    inputs = [("pasted text", "\n".join(lines))]
    if compiled:
        inputs.append(("PDF extract", app.extract_text(pdf_output)))
    for label, body in inputs:
        roles = app.parse_profile(body)["experiences"]
        got = [(r["title"], r["subtitle"], r["dates"], r["location"], r["bullets"]) for r in roles]
        if got != expected:
            failures.append(f"{name} in {label}: got {got!r}, expected {expected!r}")


def check_wrapped_bullet_before_dated_header(app, temp_dir: Path, failures: list[str]) -> None:
    check_experience_text_and_pdf(app, temp_dir, failures, "wrapped_bullet", [
        "Engineer | Example Org | 2022 – Present",
        "• Coordinated delivery with several suppliers,",
        "including adidas AG — a key regional partner",
        "Senior Analyst | Prior Org",
        "03/2019 – 01/2022",
        "• Built reporting tools.",
    ], [
        ("Engineer", "Example Org", "2022 – Present", "", [
            "Coordinated delivery with several suppliers, including adidas AG — a key regional partner",
        ]),
        ("Senior Analyst", "Prior Org", "03/2019 – 01/2022", "", ["Built reporting tools."]),
    ])


def check_company_description_before_dated_header(app, temp_dir: Path, failures: list[str]) -> None:
    description = "adidas AG — Germany’s largest sportswear supplier"
    first_date = "01/2022 – 06/2024"
    first_bullet = "Improved warehouse reporting."
    prior_role_lines = [
        "Electrical Engineer | Prior Org",
        "03/2019 – 01/2022",
        "• Designed control panels.",
    ]
    prior_role = ("Electrical Engineer", "Prior Org", "03/2019 – 01/2022", "", ["Designed control panels."])
    check_experience_text_and_pdf(app, temp_dir, failures, "dated_adidas_description", [
        first_date,
        f"• {first_bullet}",
        description,
        *prior_role_lines,
    ], [
        ("adidas AG", "Germany’s largest sportswear supplier", first_date, "", [first_bullet]),
        prior_role,
    ])
    check_experience_text_and_pdf(app, temp_dir, failures, "adidas_description_after_bullet", [
        "Operations Analyst | adidas AG",
        first_date,
        f"• {first_bullet}",
        description,
        *prior_role_lines,
    ], [
        ("Operations Analyst", "adidas AG", first_date, "", [first_bullet, description]),
        prior_role,
    ])
    check_experience_text_and_pdf(app, temp_dir, failures, "adidas_description_before_bullet", [
        "Operations Analyst | adidas AG",
        first_date,
        description,
        f"• {first_bullet}",
        *prior_role_lines,
    ], [
        ("Operations Analyst", "adidas AG", first_date, "", [description, first_bullet]),
        prior_role,
    ])
    check_experience_text_and_pdf(app, temp_dir, failures, "wrapped_parenthetical_employer", [
        first_date,
        "Operations Analyst | Tech Group (joint venture with",
        f"{description})",
        f"• {first_bullet}",
    ], [
        ("Operations Analyst", f"Tech Group (joint venture with {description})", first_date, "", [first_bullet]),
    ])
    check_experience_text_and_pdf(app, temp_dir, failures, "wrapped_employer_ending_on_date_line", [
        *prior_role_lines,
        "Operations Analyst | Tech Group (joint venture with",
        f"{description}) | {first_date}",
        f"• {first_bullet}",
    ], [
        prior_role,
        ("Operations Analyst", f"Tech Group (joint venture with {description})", first_date, "", [first_bullet]),
    ])


def check_compact_inline_pipe_and_markdown_cvs(app, failures: list[str]) -> None:
    compact_cv = (
        "Inés Valde\u0301s|ines.valdes@example.com|+1 202 555 0142|Madrid\n"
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
    if parsed["name"] != "Inés Valdés":
        failures.append(f"compact pipe CV name: got {parsed['name']!r}")
    if parsed["email"] != "ines.valdes@example.com" or parsed["phone"] != "+1 202 555 0142" or parsed["location"] != "Madrid":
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
        "Inés Valdés\nines.valdes@example.com | Madrid, Spain\nDate of Birth: 14/05/1990\n\n"
        "Work Experience\nSoftware Engineer | FinTech Iberia | 2016 - 2019 | Madrid\n"
        "• Built risk pipelines from 01/2017 - 03/2019.\n"
    )
    if app.parse_profile(no_phone_cv)["phone"] != "":
        failures.append(f"year-range phone guard failed: got {app.parse_profile(no_phone_cv)['phone']!r}")

    # Pasted Markdown CV (unit-level check).
    markdown_cv = """# Inés Valdés
**Senior Backend Engineer** | [ines.valdes@example.com](mailto:ines.valdes@example.com) | +1 202 555 0142 | Madrid, Spain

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
    if md_parsed["name"] != "Inés Valdés" or md_parsed["email"] != "ines.valdes@example.com":
        failures.append(f"markdown CV header mismatch: {md_parsed['name']!r} / {md_parsed['email']!r}")
    if len(md_parsed["experiences"]) != 2:
        failures.append(f"markdown CV roles mismatch: {md_parsed['experiences']!r}")
    elif (md_parsed["experiences"][0]["title"], md_parsed["experiences"][0]["subtitle"]) != ("Senior Backend Engineer", "FinTech Iberia"):
        failures.append(f"markdown CV role 1 mismatch: {md_parsed['experiences'][0]!r}")
    elif (md_parsed["experiences"][1]["title"], md_parsed["experiences"][1]["subtitle"]) != ("Backend Developer", "NortePay"):
        failures.append(f"markdown CV role 2 mismatch: {md_parsed['experiences'][1]!r}")
    if "FastAPI" not in md_parsed["skills"] or any("#" in s or "*" in s or "`" in s for s in md_parsed["skills"]):
        failures.append(f"markdown CV skills not cleaned: {md_parsed['skills']!r}")

    # B6: Linear O(n) execution of `normalize_cv_text` on 20,000+ horizontal spaces around/before `|`.
    adversarial_spaces = (
        "Jane London\n"
        + "Senior Engineer" + (" " * 25000) + "|" + (" " * 25000) + "Example Org" + (" " * 25000) + "Leeds\n"
    )
    t0 = time.perf_counter()
    norm_adv = app.normalize_cv_text(adversarial_spaces)
    elapsed = time.perf_counter() - t0
    if elapsed >= 0.1:
        failures.append(f"normalize_cv_text quadratic backtracking regression: took {elapsed:.3f}s (>= 0.1s)")
    if "Senior Engineer | Example Org Leeds" not in norm_adv:
        failures.append(f"normalize_cv_text corrupted long-whitespace pipe line: {norm_adv!r}")

    # NB1 & NB2 & NB4: Work Experience cities must not leak into profile location; Academic Qualifications stops
    # work experience; anchored date endpoints reject `112/2020 – 03/2022`; parenthesized labelled phone extracts cleanly.
    edge_cv = (
        "Name: Anna Maria LIU\n"
        "Phone: (020) 7946 0958\n"
        "anna.liu@example.com\n\n"
        "Work Experience\n"
        "Software Engineer | Mainhatten Systems | 03/2021 – Present | Frankfurt\n"
        "• Processed batch 112/2020 – 03/2022 ledger records.\n\n"
        "Academic Qualifications\n"
        "MSc Computer Science | University of Bonn | 2018 – 2020 | Bonn\n"
    )
    edge_parsed = app.parse_profile(edge_cv)
    if edge_parsed["name"] != "Anna Maria LIU":
        failures.append(f"labelled mixed-case name mismatch: {edge_parsed['name']!r}")
    if edge_parsed["phone"] != "(020) 7946 0958":
        failures.append(f"labelled parenthesized phone mismatch: {edge_parsed['phone']!r}")
    if edge_parsed["location"] != "":
        failures.append(f"profile location leaked from Work Experience / Education: {edge_parsed['location']!r}")
    if len(edge_parsed["experiences"]) != 1:
        failures.append(f"Academic Qualifications or 112/2020 leaked into experiences: {edge_parsed['experiences']!r}")
    if len(edge_parsed["education"]) != 1 or edge_parsed["education"][0]["subtitle"] != "University of Bonn":
        failures.append(f"Academic Qualifications education mismatch: {edge_parsed['education']!r}")
    if app.DATE_PATTERN.search("112/2020 – 03/2022") is not None:
        failures.append("DATE_PATTERN matched partial start month inside '112/2020 – 03/2022'")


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

    caps_inline = app.parse_profile((hard_dir / "caps-name-inline-entry.txt").read_text(encoding="utf-8"))
    if len(caps_inline["experiences"]) != 2 or (
        caps_inline["experiences"][1]["title"],
        caps_inline["experiences"][1]["subtitle"],
        caps_inline["experiences"][1]["dates"],
    ) != ("Chemist", "Delta Water Authority", "2013–2017"):
        failures.append(f"caps-name-inline-entry.txt roles mismatch: {caps_inline['experiences']!r}")


def check_docx_tabs_and_breaks(app, temp_dir: Path, failures: list[str]) -> None:
    docx_path = temp_dir / "tab_break_fixture.docx"
    document_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"
            xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
            xmlns:wpg="http://schemas.microsoft.com/office/word/2010/wordprocessingGroup"
            xmlns:v="urn:schemas-microsoft-com:vml">
  <w:body>
    <w:p>
      <w:pPr><w:tabs><w:tab w:val="left" w:pos="720"/><w:tab w:val="right" w:pos="9000"/></w:tabs></w:pPr>
      <w:r><w:t>Inés Valdés</w:t><w:tab/><w:t>ines.valdes@example.com</w:t></w:r>
      <w:r>
        <mc:AlternateContent>
          <mc:Choice Requires="wps">
            <w:drawing><wps:txbx><w:txbxContent><w:p><w:r><w:t>Madrid, Spain</w:t></w:r></w:p></w:txbxContent></wps:txbx></w:drawing>
          </mc:Choice>
          <mc:Choice Requires="wpg">
            <w:drawing><wpg:wgp><wps:txbx><w:txbxContent><w:p><w:r><w:t>Madrid, Spain (Second Choice)</w:t></w:r></w:p></w:txbxContent></wps:txbx></wpg:wgp></w:drawing>
          </mc:Choice>
          <mc:Fallback>
            <w:pict><v:textbox><w:txbxContent><w:p><w:r><w:t>Madrid, Spain</w:t></w:r></w:p></w:txbxContent></v:textbox></w:pict>
          </mc:Fallback>
        </mc:AlternateContent>
      </w:r>
    </w:p>
    <w:p>
      <w:pPr><w:tabs><w:tab w:val="left" w:pos="1440"/></w:tabs></w:pPr>
      <w:r>
        <w:t>Work Experience</w:t><w:br/>
        <w:t>Senior Backend Engineer</w:t><w:tab/><w:t>FinTech Iberia</w:t><w:tab/><w:t>Jan 2020 – Mar 2023</w:t><w:br/>
      </w:r>
      <mc:AlternateContent>
        <mc:Choice Requires="wps"><w:r><w:t>• Built distributed payment services in Python.</w:t></w:r></mc:Choice>
        <mc:Choice Requires="wpg"><w:r><w:t>• Duplicate second choice bullet.</w:t></w:r></mc:Choice>
        <mc:Fallback><w:r><w:t>• Fallback bullet.</w:t></w:r></mc:Fallback>
      </mc:AlternateContent>
    </w:p>
    <w:p>
      <mc:AlternateContent>
        <mc:Fallback><w:r><w:t>Skills: Python, SQL</w:t></w:r></mc:Fallback>
      </mc:AlternateContent>
    </w:p>
    <w:p>
      <w:r>
        <mc:AlternateContent>
          <mc:Choice Requires="a14">
            <w:drawing><a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"/></w:drawing>
          </mc:Choice>
          <mc:Choice Requires="wps">
            <w:drawing><wps:txbx><w:txbxContent><w:p><w:r><w:t>Languages: Spanish (Native), English (Fluent)</w:t></w:r></w:p></w:txbxContent></wps:txbx></w:drawing>
          </mc:Choice>
          <mc:Choice Requires="wpg">
            <w:drawing><wpg:wgp><wps:txbx><w:txbxContent><w:p><w:r><w:t>Languages: Spanish (Third Choice Duplicate)</w:t></w:r></w:p></w:txbxContent></wps:txbx></wpg:wgp></w:drawing>
          </mc:Choice>
          <mc:Fallback>
            <w:pict><v:textbox><w:txbxContent><w:p><w:r><w:t>Languages: Spanish (Fallback)</w:t></w:r></w:p></w:txbxContent></v:textbox></w:pict>
          </mc:Fallback>
        </mc:AlternateContent>
      </w:r>
    </w:p>
  </w:body>
</w:document>"""
    with zipfile.ZipFile(docx_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", document_xml)
    extracted = app.extract_text(docx_path)
    if "\t" not in extracted or "\n" not in extracted or "Inés Valdésines" in extracted:
        failures.append(f".docx <w:tab/> or <w:br/> lost during extraction: {extracted!r}")
    if extracted.splitlines()[0].startswith("\t") or extracted.count("Madrid, Spain") != 1:
        failures.append(f".docx <w:pPr><w:tabs> leaked or multi-Choice textbox duplicated: {extracted!r}")
    if "Second Choice" in extracted or "Duplicate second choice" in extracted or "Fallback bullet" in extracted:
        failures.append(f".docx multi-Choice AlternateContent leaked non-first branch: {extracted!r}")
    if extracted.count("Languages: Spanish (Native), English (Fluent)") != 1:
        failures.append(f".docx empty first Choice failed to emit second Choice textbox once: {extracted!r}")
    if "Third Choice Duplicate" in extracted or "Spanish (Fallback)" in extracted:
        failures.append(f".docx empty first Choice leaked duplicate Choice or Fallback: {extracted!r}")
    if "Skills: Python, SQL" not in extracted:
        failures.append(f".docx AlternateContent without Choice failed to read Fallback: {extracted!r}")
    parsed = app.parse_profile(extracted)
    if parsed["name"] != "Inés Valdés" or parsed["email"] != "ines.valdes@example.com" or parsed["location"] != "Madrid, Spain":
        failures.append(f".docx parsed header mismatch: {parsed!r}")
    if len(parsed["experiences"]) != 1 or (parsed["experiences"][0]["title"], parsed["experiences"][0]["subtitle"], parsed["experiences"][0]["dates"], parsed["experiences"][0]["bullets"]) != ("Senior Backend Engineer", "FinTech Iberia", "Jan 2020 – Mar 2023", ["Built distributed payment services in Python."]):
        failures.append(f".docx parsed experience mismatch: {parsed['experiences']!r}")
    if "Python" not in parsed["skills"] or "SQL" not in parsed["skills"]:
        failures.append(f".docx Fallback-only skills missing: {parsed['skills']!r}")
    if parsed["languages"] != ["Spanish — native", "English — fluent"]:
        failures.append(f".docx second-Choice languages mismatch: {parsed['languages']!r}")


def check_slice_b_summary_certs_social(app, temp_dir: Path, failures: list[str]) -> None:
    """Slice B: synthetic regression tests for summary, certifications, social links, and ats-plain polish."""
    synthetic_cv = """# Mateo Delgado
Madrid, Spain | +34 600 123 456 | mateo.delgado@example.test | [LinkedIn](https://linkedin.com/in/mateo-delgado-example) | www.github.com/mateo-example

PROFESSIONAL SUMMARY
Reliability-focused engineer with eight years delivering distributed telemetry platforms
and automated deployment pipelines for regulated infrastructure. Known for mentoring teams
and turning complex incident reviews into measurable uptime improvements.

WORK EXPERIENCE
Senior Systems Engineer | Solaria Grid Technologies | 2021 – Present | Madrid, Spain
- Designed multi-region observability pipelines reducing mean time to detection by 42%.
- Led platform migration across three production clusters with zero unplanned downtime.

Systems Engineer | Cantabria Cloud Systems | 2018 – 2021 | Bilbao, Spain
- Built automated infrastructure validation suites covering 140 production services.

EDUCATION
BSc Computer Engineering | Technical University of Example | 2014 – 2018 | Madrid, Spain

CERTIFICATIONS & COURSES
Certified Cloud Architect | Example Cloud Institute | 2024
Site Reliability Foundations — Example Academy (2023)
Distributed Tracing Workshop, Telemetry Guild, 2022
Incident Command Essentials (2021)
Kubernetes Operations Lab | 2020

LANGUAGES
Spanish — Native
English — C1 (Advanced)

SKILLS
Python, Terraform, Observability, Distributed Systems
"""
    fields = app.rules_fields(synthetic_cv)
    expected_summary_start = "Reliability-focused engineer with eight years"
    if expected_summary_start not in fields.get("summary", ""):
        failures.append(f"slice-b summary missing or truncated: {fields.get('summary')!r}")
    if "measurable uptime improvements." not in fields.get("summary", ""):
        failures.append(f"slice-b summary lost multi-line continuation: {fields.get('summary')!r}")
    if fields.get("headline") != "Senior Systems Engineer":
        failures.append(f"slice-b headline clobbered: got {fields.get('headline')!r}")
    if len(fields.get("experiences", [])) != 2:
        failures.append(f"slice-b experiences leaked or dropped: {len(fields.get('experiences', []))}")
    if len(fields.get("education", [])) != 1:
        failures.append(f"slice-b education leaked or dropped: {len(fields.get('education', []))}")

    certs = fields.get("certifications", [])
    if len(certs) != 5:
        failures.append(f"slice-b expected 5 certifications, got {len(certs)}: {certs!r}")
    else:
        expected_certs = [
            ("Certified Cloud Architect", "Example Cloud Institute", "2024"),
            ("Site Reliability Foundations", "Example Academy", "2023"),
            ("Distributed Tracing Workshop", "Telemetry Guild", "2022"),
            ("Incident Command Essentials", "", "2021"),
            ("Kubernetes Operations Lab", "", "2020"),
        ]
        for idx, (exp_title, exp_issuer, exp_date) in enumerate(expected_certs):
            got = (certs[idx]["title"], certs[idx]["subtitle"], certs[idx]["dates"])
            if got != (exp_title, exp_issuer, exp_date):
                failures.append(f"slice-b cert {idx + 1} mismatch: got {got!r}, expected {(exp_title, exp_issuer, exp_date)!r}")

    social = fields.get("social", [])
    if "https://linkedin.com/in/mateo-delgado-example" not in social:
        failures.append(f"slice-b missing Markdown LinkedIn URL in social: {social!r}")
    if "https://www.github.com/mateo-example" not in social:
        failures.append(f"slice-b missing GitHub URL in social: {social!r}")
    if any("@" in link for link in social):
        failures.append(f"slice-b email leaked into social: {social!r}")

    # Alternate summary heading names and bare LinkedIn link variants.
    for heading in ("SUMMARY", "PROFILE", "EXECUTIVE SUMMARY", "ABOUT"):
        alt_cv = f"Clara Benitez\nlinkedin.com/in/clara-benitez-example\n\n{heading}\nOperations specialist focused on supply-chain resilience.\n\nSKILLS\nPython, SQL\n"
        alt = app.rules_fields(alt_cv)
        if "Operations specialist focused on supply-chain resilience." not in alt.get("summary", ""):
            failures.append(f"slice-b heading {heading!r} failed to capture summary: {alt.get('summary')!r}")
        if alt.get("social") != ["https://linkedin.com/in/clara-benitez-example"]:
            failures.append(f"slice-b bare LinkedIn extraction failed for {heading!r}: {alt.get('social')!r}")

    # Profile persistence round-trip (structured + form text).
    token = "slice-b-roundtrip"
    saved = app.write_profile({**fields, "uploaded_file": "synthetic-mateo.md"}, token)
    reloaded = app.read_profile(token)
    if reloaded.get("summary") != saved.get("summary"):
        failures.append("slice-b summary did not survive write_profile/read_profile round-trip")
    if reloaded.get("social") != saved.get("social"):
        failures.append("slice-b social did not survive write_profile/read_profile round-trip")
    if reloaded.get("certifications") != saved.get("certifications"):
        failures.append("slice-b certifications did not survive write_profile/read_profile round-trip")

    edited = app.write_profile(
        {
            "name": saved["name"],
            "headline": saved["headline"],
            "email": saved["email"],
            "phone": saved["phone"],
            "location": saved["location"],
            "summary": "Updated concise reliability summary.",
            "social": "https://linkedin.com/in/mateo-delgado-example, https://mateo.example.test",
            "certifications_text": "Security Audit Certificate | Example Board | 2025 |\n\nCloud FinOps Course | Example School | 2024 |",
            "experience_text": app._format_records_for_form(saved["experiences"]),
            "education_text": app._format_records_for_form(saved["education"]),
            "skills": "Python, Terraform",
            "languages": "Spanish — Native, English — C1",
        },
        token,
    )
    if edited.get("summary") != "Updated concise reliability summary.":
        failures.append(f"slice-b edited summary mismatch: {edited.get('summary')!r}")
    if len(edited.get("social", [])) != 2:
        failures.append(f"slice-b edited social mismatch: {edited.get('social')!r}")
    if len(edited.get("certifications", [])) != 2 or edited["certifications"][0]["title"] != "Security Audit Certificate":
        failures.append(f"slice-b edited certifications_text mismatch: {edited.get('certifications')!r}")

    # Verify cv_content_typst output with and without Slice B fields.
    typst_full, _ = app.cv_content_typst(saved)
    if "Verified skills" in typst_full:
        failures.append("slice-b cv_content_typst still contains 'Verified skills'")
    if "Reliability-focused engineer with eight years" not in typst_full:
        failures.append("slice-b cv_content_typst did not render parsed summary in Profile")
    if "Certifications & Courses" not in typst_full or "Certified Cloud Architect" not in typst_full:
        failures.append("slice-b cv_content_typst did not render Certifications & Courses")
    if '("https://linkedin.com/in/mateo-delgado-example", "linkedin.com/in/mateo-delgado-example")' not in typst_full:
        failures.append(f"slice-b cv_content_typst missing expected social tuple: {typst_full[:600]!r}")

    typst_minimal, _ = app.cv_content_typst({"name": "Clara Example", "headline": "Data Analyst", "skills": ["SQL"]})
    if "social: ()" not in typst_minimal:
        failures.append("slice-b cv_content_typst should emit social: () when no links exist")
    if "Certifications & Courses" in typst_minimal:
        failures.append("slice-b cv_content_typst should omit Certifications & Courses when empty")
    if "prose: [Data Analyst]" not in typst_minimal:
        failures.append("slice-b cv_content_typst should fall back to headline when summary is empty")

    # Verify DOCX export contains summary, certifications, and social link.
    docx_out = temp_dir / "slice_b_test.docx"
    app.cv_docx(saved, None, docx_out)
    import zipfile
    with zipfile.ZipFile(docx_out) as archive:
        doc_xml = archive.read("word/document.xml").decode("utf-8")
    for expected_token in ("Reliability-focused engineer", "Certifications &amp; Courses", "Certified Cloud Architect", "linkedin.com/in/mateo-delgado-example"):
        if expected_token not in doc_xml:
            failures.append(f"slice-b DOCX missing {expected_token!r}")

    # Verify ALL 13 Typst templates compile cleanly with summary, certifications, and social links.
    if shutil.which("typst"):
        studio_dir, _ = app.prepare_cv_studio(temp_dir / "slice_b_studio", saved)
        for template_id in sorted(app.CV_TEMPLATES):
            pdf_path, error = app.compile_cv_studio(studio_dir, template_id)
            if not pdf_path or not pdf_path.exists():
                failures.append(f"slice-b template {template_id!r} failed to compile with summary/certs/social: {error}")
                continue
            if template_id == "ats-plain":
                import subprocess
                pdf_text = subprocess.run(["pdftotext", str(pdf_path), "-"], check=True, capture_output=True, text=True).stdout
                if "Verified skills" in pdf_text:
                    failures.append("slice-b ats-plain PDF still contains 'Verified skills'")
                for needle in ("Reliability-focused engineer", "CERTIFICATIONS & COURSES", "Certified Cloud Architect", "linkedin.com/in/mateo-delgado-example"):
                    if needle not in pdf_text:
                        failures.append(f"slice-b ats-plain PDF missing {needle!r}")

        # Verify ats-plain also compiles cleanly with empty summary/certs/social.
        empty_studio_dir, _ = app.prepare_cv_studio(temp_dir / "slice_b_studio_empty", {"name": "Clara Example", "headline": "Data Analyst", "skills": ["SQL"], "experiences": saved["experiences"][:1]})
        empty_pdf, empty_error = app.compile_cv_studio(empty_studio_dir, "ats-plain")
        if not empty_pdf or not empty_pdf.exists():
            failures.append(f"slice-b ats-plain failed to compile without summary/certs/social: {empty_error}")

    # Round 2: allow '@' in URL paths (Mastodon/Medium/YouTube) while rejecting emails/mailto/userinfo.
    at_path_url = "https://mastodon.social/@alex_example"
    gh_repo_url = "https://github.com/alex-example/grid-tools"
    mixed_social_cv = (
        f"Alex Example\n"
        f"{at_path_url} | alex@example.test | mailto:alex@example.test | "
        f"https://user:pass@example.test/x | {gh_repo_url}\n\n"
        f"SKILLS\nPython\n"
    )
    mixed_social = app.extract_social_links(mixed_social_cv)
    if mixed_social != [at_path_url, gh_repo_url]:
        failures.append(f"slice-b round2 social extraction mismatch: got {mixed_social!r}, expected {[at_path_url, gh_repo_url]!r}")

    at_token = "slice-b-at-path"
    at_saved = app.write_profile(
        {
            "name": "Alex Example",
            "headline": "Systems Engineer",
            "social": f"{at_path_url}, alex@example.test, mailto:alex@example.test, https://user:pass@example.test/x",
            "skills": ["Python"],
        },
        at_token,
    )
    at_reloaded = app.read_profile(at_token)
    if at_reloaded.get("social") != [at_path_url]:
        failures.append(f"slice-b round2 @-path URL did not survive save/reload: {at_reloaded.get('social')!r}")
    at_typst, _ = app.cv_content_typst(at_saved)
    if f'("{at_path_url}", "mastodon.social/@alex_example")' not in at_typst:
        failures.append(f"slice-b round2 Typst missing expected @-path social tuple: {at_typst[:500]!r}")
    if shutil.which("typst"):
        at_studio_dir, _ = app.prepare_cv_studio(temp_dir / "slice_b_studio_at_path", at_saved)
        for template_id in sorted(app.CV_TEMPLATES):
            pdf_path, error = app.compile_cv_studio(at_studio_dir, template_id)
            if not pdf_path or not pdf_path.exists():
                failures.append(f"slice-b round2 template {template_id!r} failed with @-path URL: {error}")
            elif template_id == "ats-plain":
                import subprocess
                at_pdf_text = subprocess.run(["pdftotext", str(pdf_path), "-"], check=True, capture_output=True, text=True).stdout
                if "mastodon.social/@alex_example" not in at_pdf_text:
                    failures.append(f"slice-b round2 ats-plain PDF missing @-path URL: {at_pdf_text[:400]!r}")


def check_ai_network_guard(app, temp_dir: Path, failures: list[str]) -> None:
    import builtins
    import ai_reader

    saved_env = {k: os.environ.get(k) for k in ("FIELD_NOTES_AI", "TYPESAFE_API_KEY", "FIELD_NOTES_AI_ENV")}
    original_urlopen = urllib.request.urlopen
    original_open = builtins.open

    def forbidden_urlopen(*_args, **_kwargs):
        raise AssertionError("Outbound network call attempted while AI is disabled or missing API key!")

    dotenv_file = temp_dir / "populated_ai.env"
    dotenv_file.write_text('TYPESAFE_API_KEY="dotenv-populated-secret"\n', encoding="utf-8")

    sample_cv = "Inés Valdés\nines.valdes@example.com\nMadrid, Spain\n\nWork Experience\nSoftware Engineer | FinTech Iberia | 2020 - 2023\n• Built payment APIs.\n"
    urllib.request.urlopen = forbidden_urlopen
    try:
        # 1. Explicit `FIELD_NOTES_AI_ENV` works ONLY when `TYPESAFE_API_KEY` is not set in `os.environ`.
        os.environ["FIELD_NOTES_AI"] = "1"
        os.environ.pop("TYPESAFE_API_KEY", None)
        os.environ["FIELD_NOTES_AI_ENV"] = str(dotenv_file)
        if ai_reader.api_key() != "dotenv-populated-secret" or not ai_reader.enabled():
            failures.append("explicit FIELD_NOTES_AI_ENV failed when TYPESAFE_API_KEY was unset")

        # 2. B1 exact scenarios:
        #    (a) FIELD_NOTES_AI=1, TYPESAFE_API_KEY="", FIELD_NOTES_AI_ENV unset
        #    (b) FIELD_NOTES_AI=1, TYPESAFE_API_KEY="", FIELD_NOTES_AI_ENV pointing to populated dotenv file (explicit empty overrides!)
        #    (c) FIELD_NOTES_AI=1, TYPESAFE_API_KEY unset, FIELD_NOTES_AI_ENV unset (no implicit /root/.hermes/.env fallback!)
        #    (d) FIELD_NOTES_AI=0 or "", even with key or dotenv present
        guard_cases = (
            ("1", "", None),
            ("1", "   ", str(dotenv_file)),
            ("1", None, None),
            ("0", "present-but-disabled-key", str(dotenv_file)),
            ("", "present-but-unset-flag", str(dotenv_file)),
        )
        for ai_flag, api_key_val, env_path in guard_cases:
            os.environ["FIELD_NOTES_AI"] = ai_flag
            if api_key_val is None:
                os.environ.pop("TYPESAFE_API_KEY", None)
            else:
                os.environ["TYPESAFE_API_KEY"] = api_key_val
            if env_path is None:
                os.environ.pop("FIELD_NOTES_AI_ENV", None)
            else:
                os.environ["FIELD_NOTES_AI_ENV"] = env_path

            if ai_reader.enabled() is not False:
                failures.append(f"ai_reader.enabled() returned True for ({ai_flag!r}, {api_key_val!r}, {env_path!r})")

            # When FIELD_NOTES_AI is off, credentials/dotenv must not even be opened before checking `enabled()`.
            if ai_flag in {"0", ""} and env_path:
                def guard_dotenv_open(file, *args, **kwargs):
                    if str(file) == str(dotenv_file):
                        raise AssertionError("Dotenv file was read while FIELD_NOTES_AI was disabled!")
                    return original_open(file, *args, **kwargs)

                builtins.open = guard_dotenv_open
            try:
                profile, notes = app.ai_hybrid_profile(sample_cv, "sample.txt", "network-guard-token")
                if profile["name"] != "Inés Valdés" or not profile["experiences"]:
                    failures.append(f"AI guard fallback corrupted profile ({ai_flag!r}, {api_key_val!r}): {profile!r}")
                if "ai disabled" not in notes:
                    failures.append(f"AI guard expected ['ai disabled'] note ({ai_flag!r}, {api_key_val!r}), got {notes!r}")
                for fn_label, call_fn in (
                    ("_post", lambda: ai_reader._post({"line": "Jorge"}, key="caller-supplied-key")),
                    ("_ask", lambda: ai_reader._ask("Pick one", {"a": "option a", "none": "none"}, {"x": 1}, key="caller-supplied-key")),
                    ("classify", lambda: ai_reader.classify(["Inés Valdés", "Engineer | Acme | 2020 - 2023"], key="caller-supplied-key")),
                ):
                    try:
                        call_fn()
                        failures.append(f"ai_reader.{fn_label}() did not raise Unavailable for ({ai_flag!r}, {api_key_val!r}, {env_path!r})")
                    except ai_reader.Unavailable:
                        pass
            finally:
                builtins.open = original_open
    except AssertionError as error:
        failures.append(str(error))
    finally:
        builtins.open = original_open
        urllib.request.urlopen = original_urlopen
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def check_slice2_parser_and_ats_plain(app, temp_dir: Path, failures: list[str]) -> None:
    """Synthetic regression coverage for Slice 2 parser and ats-plain.typ fixes."""
    # 1. Long (>120 char) delimited pre-date header + em-dash/legal-suffix org/location splits
    #    + Engineer degree with bare year + balanced parenthetical language proficiency.
    long_header = (
        "Senior Electrical Engineer / Independent Technical Advisor / QA Lead | "
        "Solstice Grid, S.A. / Meridian Telemetry (Norte, Coast) — Valverde, Norte"
    )
    assert len(long_header) > 120, f"expected synthetic header > 120 chars, got {len(long_header)}"
    long_prose = (
        "Delivered cross-functional reliability audits for regional substation protection schemes "
        "while mentoring junior field engineers across multiple industrial client sites."
    )
    synthetic_cv = "\n".join([
        "Mateo Delgado",
        "Valverde, Norte, Fictionalia | mateo.delgado@example.test | +1 555 010 2030",
        "PROFESSIONAL EXPERIENCE",
        long_header,
        "Dec 2018 – Present",
        "• Led technical advisory for low-voltage distribution compliance.",
        "• Audited operational telemetry in English with 99% accuracy.",
        "Project Director | Harbor Works, S.A. / Solstice Grid — Valverde, Norte",
        "Aug 2016 – Oct 2016",
        "• Managed structural restoration inspections across regional facilities.",
        "Engineering Intern | Apex Energy, S.A. (APEX) — North Terminal",
        "Feb 2014 – Aug 2015",
        "• Evaluated electrical load distribution for central workshop panels.",
        long_prose,
        "Jan 2013 – Dec 2013",
        "EDUCATION",
        "Electrical Engineer | National Polytechnic Institute",
        "2006",
        "Mechanical Engineer | Coastal Technical College",
        "2004 – 2005",
        "Ingeniero Civil | Sierra State University",
        "2003",
        "LANGUAGES",
        "• Spanish: Native • English: Advanced (Professional / Technical & Corporate Work)",
        "German (fluent)",
        "French (intermediate",
        "Portuguese native)",
    ])
    profile = app.parse_profile(synthetic_cv)
    if profile["headline"] != "Senior Electrical Engineer / Independent Technical Advisor / QA Lead":
        failures.append(f"slice2 headline mismatch: {profile['headline']!r}")
    roles = profile["experiences"]
    if len(roles) != 3:
        failures.append(f"slice2 expected 3 roles (long delimited kept, long prose rejected), got {len(roles)}: {roles!r}")
    else:
        r0, r1, r2 = roles
        if r0["dates"] != "Dec 2018 – Present" or len(r0["bullets"]) != 2:
            failures.append(f"slice2 role 1 mismatch: {r0!r}")
        if r0["subtitle"] != "Solstice Grid, S.A. / Meridian Telemetry (Norte, Coast)" or r0["location"] != "Valverde, Norte":
            failures.append(f"slice2 role 1 org/location split mismatch: {r0!r}")
        if r1["subtitle"] != "Harbor Works, S.A. / Solstice Grid" or r1["location"] != "Valverde, Norte":
            failures.append(f"slice2 role 2 org/location split mismatch: {r1!r}")
        if r2["subtitle"] != "Apex Energy, S.A. (APEX)" or r2["location"] != "North Terminal":
            failures.append(f"slice2 role 3 legal-suffix split mismatch: {r2!r}")

    # 2. Direct split_trailing_place legal-suffix, postal-code, and em-dash cases.
    place_cases = [
        ("Solstice Grid — Valverde, Norte", ("Solstice Grid", "Valverde, Norte")),
        ("Apex Energy, S.A. (APEX) — North Terminal", ("Apex Energy, S.A. (APEX)", "North Terminal")),
        ("Harbor Labs, Inc.", ("Harbor Labs, Inc.", "")),
        ("Acme Systems, LLC", ("Acme Systems, LLC", "")),
        ("Solstice Grid, S.A., Madrid", ("Solstice Grid, S.A.", "Madrid")),
        ("Nordic Tech, GmbH, Berlin, Germany", ("Nordic Tech, GmbH", "Berlin, Germany")),
        ("Acme Labs, CA", ("Acme Labs", "CA")),
        ("Acme Labs, CO", ("Acme Labs", "CO")),
        ("Acme Labs, NV", ("Acme Labs", "NV")),
        ("Acme Labs, C.A.", ("Acme Labs, C.A.", "")),
        ("Acme — Cloud Division", ("Acme — Cloud Division", "")),
        ("Acme — Research Campus", ("Acme", "Research Campus")),
        ("Acme — Engineering Site", ("Acme", "Engineering Site")),
        ("Acme — Operations Plant", ("Acme", "Operations Plant")),
        ("Acme — Site Operations Team", ("Acme — Site Operations Team", "")),
    ]
    for raw, expected in place_cases:
        got = app.split_trailing_place(raw)
        if got != expected:
            failures.append(f"slice2 split_trailing_place({raw!r}): got {got!r}, expected {expected!r}")

    div_title, div_org, div_loc = app.split_role_header("Engineer | Acme — Cloud Division", app.DATE_PATTERN)
    if (div_title, div_org, div_loc) != ("Engineer", "Acme — Cloud Division", ""):
        failures.append(f"slice2 division em-dash split mismatch: got {(div_title, div_org, div_loc)!r}")

    long_dash_prose = (
        "Expanded reliable power distribution across regional facilities — coordinated field engineers "
        "and maintained strict regulatory compliance metrics for industrial substations across multiple customer zones"
    )
    if len(long_dash_prose) <= 120:
        failures.append("slice2 test setup error: long_dash_prose must exceed 120 chars")
    if app._is_pre_date_header_line([long_dash_prose, "Jan 2020 – Dec 2021"], 0, app.DATE_PATTERN):
        failures.append(f"slice2 long em-dash narrative prose accepted as pre-date header: {long_dash_prose!r}")
    long_dash_header = (
        "Principal Electrical Reliability Engineer — Solstice Grid, S.A. / "
        "Meridian Telemetry Systems — Valverde Industrial Complex, Norte"
    )
    if len(long_dash_header) <= 120:
        failures.append("slice2 test setup error: long_dash_header must exceed 120 chars")
    if not app._is_pre_date_header_line([long_dash_header, "Jan 2020 – Dec 2021"], 0, app.DATE_PATTERN):
        failures.append(f"slice2 long structured em-dash header rejected: {long_dash_header!r}")

    # 3. Engineer degree titles with bare year on the next line.
    edu = profile["education"]
    if len(edu) != 3:
        failures.append(f"slice2 expected 3 education entries, got {len(edu)}: {edu!r}")
    else:
        got_edu = [(e["title"], e["subtitle"], e["dates"]) for e in edu]
        expected_edu = [
            ("Electrical Engineer", "National Polytechnic Institute", "2006"),
            ("Mechanical Engineer", "Coastal Technical College", "2004 – 2005"),
            ("Ingeniero Civil", "Sierra State University", "2003"),
        ]
        if got_edu != expected_edu:
            failures.append(f"slice2 education mismatch: got {got_edu!r}, expected {expected_edu!r}")

    # 4. Balanced parentheses preserved and unmatched brackets stripped in languages.
    expected_langs = [
        "Spanish — native",
        "English — Advanced (Professional / Technical & Corporate Work)",
        "German — fluent",
        "French — intermediate",
        "Portuguese — native",
    ]
    if profile["languages"] != expected_langs:
        failures.append(f"slice2 languages mismatch: got {profile['languages']!r}, expected {expected_langs!r}")

    # 5. ats-plain.typ date/location separator check (compiled PDF via Typst).
    studio_dir = temp_dir / "slice2_ats_plain"
    studio_dir.mkdir(parents=True, exist_ok=True)
    studio_path, _ = app.prepare_cv_studio(studio_dir, profile)
    pdf_path, error = app.compile_cv_studio(studio_path, "ats-plain")
    if not pdf_path or not pdf_path.exists():
        failures.append(f"slice2 ats-plain Typst compile failed: {error}")
    else:
        pdf_text = app.extract_text(pdf_path)
        if "(Aug 2016 – Oct 2016)Valverde" in pdf_text or "(Dec 2018 – Present)Valverde" in pdf_text:
            failures.append(f"slice2 ats-plain glued date and location without separator: {pdf_text!r}")
        if "(Dec 2018 – Present) · Valverde, Norte" not in pdf_text:
            failures.append(f"slice2 ats-plain missing ' · ' separator between dates and location: {pdf_text!r}")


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
            if label == "bullet containing a date range stays a bullet rather than splitting into a second job":
                if first["bullets"] != ["Ran Jan 2023 to Mar 2024 migration", "Built payment services."]:
                    failures.append(f"{label} bullets mismatch: {first['bullets']!r}")
            if label == "wrapped achievement line before date-only boundary is not stolen as role 2 header" and len(records) == 2:
                if "Improved adoption across the core stack" not in first["bullets"][0]:
                    failures.append(f"{label} role 1 lost wrapped achievement: {first['bullets']!r}")
                second = records[1]
                if (second["title"], second["subtitle"], second["dates"], second["bullets"]) != (
                    "Senior Analyst", "Other Org", "03/2019 – 01/2022", ["Built reporting tools."]
                ):
                    failures.append(f"{label} role 2 mismatch: {second!r}")
            if label == "wrapped bullet continuation with inline date before second role" and len(records) == 2:
                if first["bullets"] != ["Ran a phased migration during the Jan 2023 to Mar 2024 rollout"]:
                    failures.append(f"{label} role 1 bullets mismatch: {first['bullets']!r}")
                second = records[1]
                if (second["title"], second["subtitle"], second["dates"], second["bullets"]) != (
                    "Senior Analyst", "Other Org", "03/2019 – 01/2022", ["Built reporting tools."]
                ):
                    failures.append(f"{label} role 2 mismatch: {second!r}")
            if label == "wrapped bullet continuation starting with date range in single-role CV":
                if first["bullets"] != [
                    "Ran a phased migration from Jan 2023 to Mar 2024 across the billing stack",
                    "Built payment services.",
                ]:
                    failures.append(f"{label} role 1 bullets mismatch: {first['bullets']!r}")
            if label == "completed bullet followed by lowercase-initial eBay structured role header" and len(records) == 2:
                if first["bullets"] != ["Built payment services."]:
                    failures.append(f"{label} role 1 bullets mismatch: {first['bullets']!r}")
                second = records[1]
                if (second["title"], second["subtitle"], second["dates"], second["bullets"]) != (
                    "Senior Analyst",
                    "eBay Inc.",
                    "03/2019 – 01/2022",
                    ["Built marketplace reporting pipelines."],
                ):
                    failures.append(f"{label} role 2 mismatch: {second!r}")
            if label == "wrapped bullet date continuation with em-dash after abbreviation before eBay role header" and len(records) == 2:
                if first["bullets"] != [
                    "Ran a phased migration for Example Inc. during the Jan 2023 to Mar 2024 rollout — without downtime"
                ]:
                    failures.append(f"{label} role 1 bullets mismatch: {first['bullets']!r}")
                second = records[1]
                if (second["title"], second["subtitle"], second["dates"], second["bullets"]) != (
                    "Senior Analyst",
                    "eBay Inc.",
                    "03/2019 – 01/2022",
                    ["Built marketplace reporting pipelines."],
                ):
                    failures.append(f"{label} role 2 mismatch: {second!r}")
            if label == "single-role wrapped bullet date continuation with em-dash after trailing abbreviation":
                if first["bullets"] != [
                    "Ran a phased migration for Example Inc. during the Jan 2023 to Mar 2024 rollout — without downtime",
                    "Built payment services.",
                ]:
                    failures.append(f"{label} role 1 bullets mismatch: {first['bullets']!r}")

        adidas_cv = (
            "Jane London\n\nWork Experience\n"
            "Engineer | Example Org | 2022 – Present\n"
            "• Built payment services.\n"
            "adidas AG — Senior Analyst\n"
            "03/2019 – 01/2022\n"
            "• Built reporting tools.\n"
        )
        adidas_roles = app.parse_profile(adidas_cv)["experiences"]
        if [(r["title"], r["subtitle"], r["dates"], r["bullets"]) for r in adidas_roles] != [
            ("Engineer", "Example Org", "2022 – Present", ["Built payment services."]),
            ("Senior Analyst", "adidas AG", "03/2019 – 01/2022", ["Built reporting tools."]),
        ]:
            failures.append(f"lowercase adidas role before a standalone date was misparsed: {adidas_roles!r}")

        for abbrev in (
            "Inc.", "Ltd.", "Corp.", "Co.", "GmbH.", "Dr.", "Prof.", "Mr.", "Mrs.",
            "Ms.", "Jr.", "Sr.", "St.", "vs.", "etc.", "e.g.", "i.e.", "U.S.", "U.K.",
        ):
            abbrev_cv = (
                "Jane London\n\nWork Experience\n"
                "Engineer | Example Org | 2022 – Present\n"
                f"• Ran a phased migration for Example {abbrev}\n"
                "during the Jan 2023 to Mar 2024 rollout — without downtime\n"
                "eBay Inc. | Senior Analyst | 03/2019 – 01/2022\n"
                "• Built marketplace reporting pipelines.\n"
            )
            abbrev_roles = app.parse_work_experience(app.cv_lines(abbrev_cv))
            if len(abbrev_roles) != 2 or abbrev_roles[0]["bullets"] != [
                f"Ran a phased migration for Example {abbrev} during the Jan 2023 to Mar 2024 rollout — without downtime"
            ]:
                failures.append(f"trailing abbreviation {abbrev!r} broke wrapped dated em-dash bullet: {abbrev_roles!r}")

        ai_title, ai_org = ai_cannot_reverse_a_sound_role(app)
        if (ai_title, ai_org) != ("Data Scientist", "Acme Energy Ltd."):
            failures.append(f"AI reversed a sound role: got {ai_title!r} / {ai_org!r}")

        for label, body, expected in LANGUAGE_CASES:
            got = app.parse_languages(app.cv_lines(body))
            if got != expected:
                failures.append(f"{label}: got {got!r}, expected {expected!r}")

        samples = sorted((ROOT / "template_samples" / "pdfs").glob("*.pdf"))
        if len(samples) != 13:
            failures.append(f"expected 13 bundled sample PDFs, found {len(samples)}")
        expected_sample_roles = [
            ("Senior Data Scientist", "Northwind Insurance Group", "2022 – Present", "Frankfurt", 4),
            ("Data Scientist, Health Analytics", "Meridian Health Trust", "2019 – 2022", "London", 3),
            ("Machine Learning Engineer", "Kestrel Analytics", "2017 – 2019", "Lagos, Nigeria", 3),
            ("Instructor, Applied Machine Learning", "Example", "2018 – Present", "", 3),
            ("Analyst, Actuarial & Data", "Sabine Reinsurance", "2015 – 2017", "Zurich, Switzerland", 2),
        ]
        for sample in samples:
            sample_lines = app.cv_lines(app.extract_text(sample))
            name = app.parsed_name(sample_lines)
            location = app.parsed_location(sample_lines)
            sample_roles = app.parse_work_experience(sample_lines)
            if name != "Simi Dalo Mwadkwon":
                failures.append(f"{sample.name}: got name={name!r}, expected 'Simi Dalo Mwadkwon'")
            if sample.name == "ridgeline.pdf" and location != "Bonn, Germany":
                failures.append(f"ridgeline.pdf location regression: got {location!r}, expected 'Bonn, Germany'")
            elif location != "Bonn, Germany":
                failures.append(f"{sample.name}: got location={location!r}, expected 'Bonn, Germany'")
            if len(sample_roles) != 5:
                failures.append(f"{sample.name}: read {len(sample_roles)} roles, expected 5: {sample_roles!r}")
                continue
            for idx, (exp_title, exp_org, exp_dates, exp_loc_substr, exp_bcount) in enumerate(expected_sample_roles):
                role = sample_roles[idx]
                for field_name in ("title", "subtitle", "location"):
                    if "no incident" in role[field_name].lower() or "no retrofit" in role[field_name].lower():
                        failures.append(f"{sample.name} role {idx + 1} leaked prose fragment into {field_name}: {role!r}")
                if role["title"] != exp_title or role["dates"] != exp_dates or len(role["bullets"]) != exp_bcount:
                    failures.append(
                        f"{sample.name} role {idx + 1} mismatch: got {role!r}, expected {exp_title!r} / {exp_dates!r} / {exp_bcount} bullets"
                    )
                if idx == 3:
                    if not role["subtitle"].startswith(exp_org):
                        failures.append(f"{sample.name} role 4 employer mismatch: got {role['subtitle']!r}, expected prefix {exp_org!r}")
                elif role["subtitle"] != exp_org:
                    failures.append(f"{sample.name} role {idx + 1} employer mismatch: got {role['subtitle']!r}, expected {exp_org!r}")
                if exp_loc_substr and exp_loc_substr not in role["location"]:
                    failures.append(
                        f"{sample.name} role {idx + 1} location mismatch: got {role['location']!r}, expected {exp_loc_substr!r}"
                    )
            if sample.name == "quietude.pdf":
                exact_quietude = [
                    ("Senior Data Scientist", "Northwind Insurance Group", "2022 – Present", "Frankfurt", 4),
                    ("Data Scientist, Health Analytics", "Meridian Health Trust", "2019 – 2022", "London, UK", 3),
                    ("Machine Learning Engineer", "Kestrel Analytics", "2017 – 2019", "Lagos, Nigeria", 3),
                    ("Instructor, Applied Machine Learning", "Example Institute", "2018 – Present", "Jos, Nigeria", 3),
                    ("Analyst, Actuarial & Data", "Sabine Reinsurance", "2015 – 2017", "Zurich, Switzerland", 2),
                ]
                got_quietude = [
                    (r["title"], r["subtitle"], r["dates"], r["location"], len(r["bullets"])) for r in sample_roles
                ]
                if got_quietude != exact_quietude:
                    failures.append(f"quietude.pdf exact roles mismatch: got {got_quietude!r}, expected {exact_quietude!r}")
                if not any("moved — no incident, no retrofit." in b for b in sample_roles[1]["bullets"]):
                    failures.append(f"quietude.pdf role 2 lost wrapped em-dash bullet fragment: {sample_roles[1]['bullets']!r}")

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
        check_wrapped_bullet_before_dated_header(app, temp_dir, failures)
        check_company_description_before_dated_header(app, temp_dir, failures)
        check_compact_inline_pipe_and_markdown_cvs(app, failures)
        check_hard_text_fixtures(app, failures)
        check_docx_tabs_and_breaks(app, temp_dir, failures)
        check_slice2_parser_and_ats_plain(app, temp_dir, failures)
        check_slice_b_summary_certs_social(app, temp_dir, failures)
        check_ai_network_guard(app, temp_dir, failures)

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

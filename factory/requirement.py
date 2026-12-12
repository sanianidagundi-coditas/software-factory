"""Read the requirement: a text/Markdown file or a PDF (text plus the links behind clickable words)."""

from __future__ import annotations

import re
from pathlib import Path

GITHUB_REPO = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")


def read_requirement(path: str | Path) -> str:
    path = Path(path)
    if path.suffix.lower() == ".pdf":
        return pdf_text(path)
    return path.read_text(encoding="utf-8", errors="replace").strip()


def pdf_text(path: Path) -> str:
    """Text of every page, then the link targets (a repo link is often only in a link annotation)."""
    try:
        from pypdf import PdfReader
    except ImportError as e:  # pragma: no cover - listed in requirements.txt
        raise RuntimeError("reading a PDF needs pypdf: pip install -r requirements.txt") from e
    reader = PdfReader(str(path))
    pages: list[str] = []
    links: list[str] = []
    has_text = False
    for i, page in enumerate(reader.pages, 1):
        text = (page.extract_text() or "").strip()
        has_text = has_text or bool(text)
        pages.append(f"<!-- page {i} -->\n{text}")
        for annot in page.get("/Annots") or []:
            try:
                uri = annot.get_object().get("/A", {}).get("/URI")
            except Exception:
                continue
            if uri and str(uri) not in links:
                links.append(str(uri))
    text = "\n\n".join(pages).strip()
    if not has_text:
        raise RuntimeError(f"{path.name} has no text layer (a scanned PDF?); give the requirement as text")
    if links:
        text += "\n\n## Links in the document\n\n" + "\n".join(f"- {u}" for u in links)
    return text


def find_repo_url(text: str) -> str:
    """First GitHub repository link in the text, as https://github.com/owner/repo.git ('' if none)."""
    for m in GITHUB_REPO.finditer(text):
        owner, name = m.group(1), m.group(2).rstrip(".")
        name = name.removesuffix(".git")
        if owner.lower() in ("orgs", "settings", "features", "topics", "about") or not name:
            continue
        return f"https://github.com/{owner}/{name}.git"
    return ""

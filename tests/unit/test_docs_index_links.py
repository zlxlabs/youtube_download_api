from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[2]


def test_docs_readme_relative_markdown_links_exist() -> None:
    readme = ROOT / "docs" / "README.md"
    links = re.findall(r"\]\(([^)]+)\)", readme.read_text(encoding="utf-8"))

    for link in links:
        target = urlsplit(link.strip())
        if target.scheme or target.netloc:
            continue
        relative_path = unquote(target.path)
        if not relative_path:
            continue
        resolved = (readme.parent / relative_path).resolve()
        assert resolved.is_file() or resolved.is_dir(), (
            f"docs/README.md contains a broken relative link: {link}"
        )


def test_agents_backticked_repository_paths_exist() -> None:
    agents = ROOT / "AGENTS.md"
    inline_code = re.findall(r"`([^`]+)`", agents.read_text(encoding="utf-8"))

    for value in inline_code:
        if "\n" in value:
            continue
        for token in value.split():
            candidate = token.strip(".,;:()[]{}").replace("\\", "/")
            # Only path-like references are checked; bare command names and prose are not paths.
            if "/" not in candidate and not candidate.startswith("."):
                continue
            if "*" in candidate or "?" in candidate:
                continue
            assert (ROOT / candidate).exists(), (
                f"AGENTS.md contains a missing repository path: {candidate}"
            )

"""Lightweight repository secret scanner for local hygiene checks.

Scans workspace source/config files (excluding .venv, .git, node_modules, and
ignored .env files) for accidental hardcoded secrets, private keys, or real PDFs.
"""

from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent

SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".pytest_tmp",
    "node_modules",
    "dist",
    "logs",
}

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Private Key Header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("AWS Access Key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Generic Bearer/API Token", re.compile(r"\b(?:ghp|gho|sk|xoxb)-[A-Za-z0-9_-]{20,}\b")),
    (
        "Hardcoded Password Assignment",
        re.compile(
            r"""(?i)\b(?:neo4j_password|password|secret_key|api_key)\s*[:=]\s*["'](?!CHANGE_ME|test-only)[^"']{6,}["']"""
        ),
    ),
]


def scan_repository() -> list[str]:
    """Return a list of human-readable findings; empty list means clean."""
    findings: list[str] = []

    for path in ROOT.rglob("*"):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if not path.is_file():
            continue

        rel = path.relative_to(ROOT).as_posix()

        # Skip local .env (which is gitignored) and binary files.
        if rel == ".env" or rel.startswith(".env.") and rel != ".env.example":
            continue
        if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".ico", ".woff2", ".pyc"}:
            continue

        # Enforce privacy rule: no PDFs outside data/samples/.
        if path.suffix.lower() == ".pdf" and not rel.startswith("data/samples/"):
            findings.append(f"[PRIVACY] PDF outside data/samples/: {rel}")
            continue

        # Skip scanning the scanner itself.
        if rel == "scripts/secret_scan.py":
            continue

        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue

        for line_no, line in enumerate(text.splitlines(), start=1):
            for label, pattern in SECRET_PATTERNS:
                if pattern.search(line):
                    findings.append(f"[SECRET:{label}] {rel}:{line_no}")

    return findings


def main() -> int:
    findings = scan_repository()
    if findings:
        print("Secret/privacy scan FAILED:")
        for item in findings:
            print(f"  - {item}")
        return 1
    print("Secret/privacy scan PASSED: 0 findings.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

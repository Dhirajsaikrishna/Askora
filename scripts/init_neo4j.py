r"""Repeatable CLI script to initialize Neo4j constraints and indexes.

Usage (PowerShell):
  .\.venv\Scripts\python.exe scripts\init_neo4j.py
"""

import asyncio
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.core.config import get_settings  # noqa: E402
from app.db.neo4j_schema import init_neo4j_from_settings  # noqa: E402


def main() -> int:
    settings = get_settings()
    try:
        indexes = asyncio.run(init_neo4j_from_settings(settings))
    except Exception as exc:
        print(f"Neo4j schema initialization failed: {exc}")
        return 1

    print("Neo4j schema initialized successfully. Active indexes:")
    for item in indexes:
        print(f"  - {item}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

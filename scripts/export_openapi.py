"""Write the local config API's OpenAPI document where the frontend generates its types from.

    uv run python -m scripts.export_openapi
    pnpm --dir frontend run generate:api

The first command rewrites `frontend/src/api/openapi.json` from the FastAPI app; the second
regenerates `frontend/src/api/schema.ts` from it. A pytest and a vitest test fail while
either file is stale.
"""

from pathlib import Path
from typing import Final

from omnissiah.local.http import openapi_json

DOCUMENT: Final = Path(__file__).resolve().parent.parent / "frontend/src/api/openapi.json"


def main() -> None:
    """Rewrite the committed OpenAPI document."""
    DOCUMENT.write_text(openapi_json(), encoding="utf-8")


if __name__ == "__main__":
    main()

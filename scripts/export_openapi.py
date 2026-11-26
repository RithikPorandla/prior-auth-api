"""Export a deterministic OpenAPI 3.1 JSON specification to `docs/openapi.json`.

Usage:
    uv run python scripts/export_openapi.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.main import create_app  # noqa: E402

OUTPUT_PATH = REPO_ROOT / "docs" / "openapi.json"


def export_openapi(output_path: Path = OUTPUT_PATH) -> Path:
    """Generate and validate the OpenAPI 3.1 schema and write deterministic JSON to disk."""
    app = create_app()
    schema = app.openapi()

    openapi_version = str(schema.get("openapi", ""))
    if not openapi_version.startswith("3.1."):
        raise RuntimeError(f"Expected OpenAPI 3.1.x schema, got {openapi_version!r}.")

    schemas = schema.get("components", {}).get("schemas", {})
    if "ProblemDetails" not in schemas:
        raise RuntimeError("Exported OpenAPI schema is missing RFC 9457 ProblemDetails.")

    paths = schema.get("paths", {})
    if not paths:
        raise RuntimeError("Exported OpenAPI schema contains zero paths.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(schema, indent=2, sort_keys=True) + "\n"
    output_path.write_text(serialized, encoding="utf-8")
    print(
        f"Exported OpenAPI {openapi_version} ({len(paths)} paths, {len(schemas)} schemas) "
        f"to {output_path}"
    )
    return output_path


def main() -> int:
    export_openapi()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

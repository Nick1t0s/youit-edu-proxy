#!/usr/bin/env python3
"""Generate artifacts/client_endpoints.json from the shared JS bundle extractor."""
import json
from pathlib import Path
from verify_endpoints import extract_all_endpoints

ART = Path(__file__).resolve().parent / "artifacts"


def main() -> None:
    endpoints = extract_all_endpoints()
    out = [
        {
            "service": ep["service"],
            "transport": ep["transport"],
            "method": ep["method"],
            "full_path": ep["full_url"],
            "count": ep["count"],
            "functions": ep["wrappers"],
            "sample_args": ", ".join(x for x in (ep.get("arg2"), ep.get("arg3")) if x),
            "source_files": ep["source_files"],
        }
        for ep in endpoints
    ]
    out_file = ART / "client_endpoints.json"
    out_file.write_text(json.dumps(out, ensure_ascii=False, indent=2))
    print(f"Saved {len(out)} clean client endpoint signatures to {out_file}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Inspect all API endpoints across all JS chunks using verify_endpoints."""
from collections import defaultdict
from verify_endpoints import extract_all_endpoints


def main() -> None:
    endpoints = extract_all_endpoints()
    by_domain = defaultdict(list)
    for ep in endpoints:
        p = ep["path"].strip("/")
        seg = p.split("/")[0] if p else ep["service"]
        by_domain[seg].append(ep)

    print(f"Total clean unique endpoints across all chunks: {len(endpoints)}")
    print(f"Domains ({len(by_domain)}):")
    for dom, items in sorted(by_domain.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        print(f"  {dom}: {len(items)}")


if __name__ == "__main__":
    main()

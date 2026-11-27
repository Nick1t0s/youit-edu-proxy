#!/usr/bin/env python3
"""Accurately extract all API endpoints and transport contracts from Vite JS bundles.

Scans index.pretty.js, assets_all/*.js, and chunks/*.js using a string/bracket-aware
JS scanner (never greedy DOTALL regexes), resolves imported Axios client bindings,
handles dynamic base-path helpers, and includes SSE, sendBeacon, WebSocket, media,
and presigned upload endpoints.

Produces:
  - artifacts/verified_endpoints.json
  - artifacts/endpoints.json
"""
import glob
import json
import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ART = ROOT / "artifacts"

SERVICE_BASES = {
    "Main": "/api",
    "Billing": "/api",
    "Chat": "/api/chat-api",
    "Notifications": "/notifications-api",
    "Realtime WS": "",
    "External S3": "",
}


def read_js_string_literal(txt: str, pos: int) -> tuple[str, int]:
    """Read a JS string or template literal starting at quote index `pos`."""
    q = txt[pos]
    i = pos + 1
    depth = 0
    out: list[str] = []
    n = len(txt)
    while i < n:
        ch = txt[i]
        if ch == "\\":
            out.append(txt[i : i + 2])
            i += 2
            continue
        if q == "`" and txt[i : i + 2] == "${":
            depth += 1
            out.append("${")
            i += 2
            continue
        if q == "`" and depth > 0:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            out.append(ch)
            i += 1
            continue
        if ch == q and depth == 0:
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    return "".join(out), i


def read_balanced_args(txt: str, open_paren_pos: int) -> tuple[list[str], int]:
    """Parse top-level comma-separated arguments inside `(...)`."""
    i = open_paren_pos + 1
    depth = 1
    args: list[str] = []
    cur: list[str] = []
    n = len(txt)
    while i < n and depth > 0:
        ch = txt[i]
        if ch in ('"', "'", "`"):
            s, nxt = read_js_string_literal(txt, i)
            cur.append(ch + s + ch)
            i = nxt
            continue
        if ch in ("(", "[", "{"):
            depth += 1
            cur.append(ch)
        elif ch in (")", "]", "}"):
            depth -= 1
            if depth == 0:
                tail = "".join(cur).strip()
                if tail:
                    args.append(tail)
                return args, i + 1
            cur.append(ch)
        elif ch == "," and depth == 1:
            args.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        args.append(tail)
    return args, i


def resolve_clients_for_file(fname: str, txt: str) -> dict[str, tuple[str, str]]:
    """Map local JS variable names -> (service, base_url) for a bundle file."""
    if fname == "index.pretty.js":
        return {
            "ae": ("Main", "/api"),
            "dt": ("Chat", "/api/chat-api"),
            "nu": ("Notifications", "/notifications-api"),
        }
    mapping: dict[str, tuple[str, str]] = {}
    for m in re.finditer(r'import\s*\{([^}]+)\}\s*from\s*"\./index-DQytr6Lw\.js"', txt):
        for item in m.group(1).split(","):
            parts = [p.strip() for p in item.split(" as ")]
            orig = parts[0]
            local = parts[1] if len(parts) > 1 else orig
            if orig in ("cc", "fu"):
                mapping[local] = ("Main", "/api")
            elif orig == "dt":
                mapping[local] = ("Chat", "/api/chat-api")
            elif orig == "nu":
                mapping[local] = ("Notifications", "/notifications-api")
            elif orig == "f5":
                mc = re.search(
                    rf"\b([a-zA-Z0-9_$]+)\s*=\s*[a-zA-Z0-9_$]+\.create\(\{{[^}}]*baseURL:\s*{re.escape(local)}\b",
                    txt,
                )
                if mc:
                    mapping[mc.group(1)] = ("Billing", "/api")
    return mapping


def extract_enclosing_fn(txt: str, call_pos: int) -> tuple[str, str]:
    """Return (wrapper_name, enclosing_function_slice) up to call_pos."""
    window = txt[max(0, call_pos - 1200) : call_pos]
    # Find the last enclosing async function/method declaration before the call
    matches = list(
        re.finditer(
            r"(?:([a-zA-Z0-9_$]+)\s*:\s*async\s*(?:\([^)]*\)|[a-zA-Z0-9_$]+)\s*=>|"
            r"(?:const|let|var)\s+([a-zA-Z0-9_$]+)\s*=\s*async\s*(?:\([^)]*\)|[a-zA-Z0-9_$]+)\s*=>|"
            r"async\s+([a-zA-Z0-9_$]+)\s*\([^)]*\)\s*\{)",
            window,
        )
    )
    if not matches:
        return "", window[-250:]
    last = matches[-1]
    name = next((g for g in last.groups() if g), "")
    return name, window[last.start() :]


def structural_key(path: str) -> str:
    """Replace `{...}` placeholders with `{_}` for structural deduplication."""
    return re.sub(r"\{[^}]+\}", "{_}", path)


def normalize_template_path(raw: str) -> str:
    """Normalize leading slash and convert `${var}` placeholders to `{var}`."""
    p = raw.strip()
    if not p.startswith("/"):
        p = "/" + p
    p = re.sub(r"\$\{([^}]+)\}", r"{\1}", p)
    return p


def expand_url_arg(fname: str, url_arg: str) -> list[str]:
    """Extract one or more concrete URL templates from a JS URL expression."""
    if not url_arg:
        return []
    if fname == "index.pretty.js" and '"enrollmentId" in e' in url_arg:
        return [
            "/course-enrollments/{e.enrollmentId}/invitation",
            "/course-enrollments/invitations/unassigned/{e.inviteId}/code",
        ]
    if url_arg[0] in ('"', "'", "`"):
        inner, _ = read_js_string_literal(url_arg, 0)
        if fname == "platformRepository-BuEQZH4E.js" and inner.startswith("${l}/"):
            inner = "/problem-editor" + inner[4:]
        elif fname == "EditAbsenceFeature-DGapMZlk.js" and inner.startswith("${Y(e,t)}"):
            inner = "users/${e}/absences/${t}" + inner[9:]
        return [normalize_template_path(inner)]
    if fname == "EditAbsenceFeature-DGapMZlk.js" and url_arg == "Y(e,t)":
        return ["/users/{e}/absences/{t}"]
    if fname == "RichTextEditorPreview-t6VVjSTW.js" and url_arg == "r":
        # Media previewer fetches relative URLs resolved by oM() through rg (/api)
        return [
            "/lessons/{lessonId}/inline-media/{mediaId}",
            "/faq/pages/{pageId}/inline-media/{mediaId}",
            "/problems/{problemId}/statement-media/{mediaId}",
        ]
    return []


def parse_call_metadata(args: list[str], method: str) -> dict:
    """Inspect arg2/arg3 for params, body type, headers, responseType, and timeout."""
    arg2 = args[1] if len(args) > 1 else None
    arg3 = args[2] if len(args) > 2 else None
    joined = " ".join(x for x in (arg2, arg3) if x)
    content_type = "application/json"
    if "FormData" in joined or re.search(r"\b(n|o|i|p|a)\b", arg2 or "") and "FormData" in joined:
        pass
    m_ct = re.search(r'"Content-Type"\s*:\s*"([^"]+)"', joined)
    if m_ct:
        content_type = m_ct.group(1)
    elif method in ("POST", "PUT", "PATCH") and arg2 in ("t", "n", "o", "p", "i", "a") and "FormData" in " ".join(args):
        content_type = "multipart/form-data"

    m_rt = re.search(r'responseType\s*:\s*"([^"]+)"', joined)
    response_type = m_rt.group(1) if m_rt else "json"

    m_to = re.search(r"timeout\s*:\s*([0-9eE+]+)", joined)
    timeout_ms = int(float(m_to.group(1))) if m_to else 30000

    headers = re.findall(r'"([A-Za-z-]+)"\s*:', joined)
    return {
        "arg2": arg2[:180] if arg2 else None,
        "arg3": arg3[:180] if arg3 else None,
        "content_type": content_type if method in ("POST", "PUT", "PATCH", "DELETE") else None,
        "response_type": response_type,
        "timeout_ms": timeout_ms,
        "special_headers": sorted(set(headers)),
    }


def extract_all_endpoints() -> list[dict]:
    """Scan all SPA JS bundle files and return clean deduplicated endpoint contracts."""
    all_files = (
        [ART / "index.pretty.js"]
        + sorted(Path(p) for p in glob.glob(str(ART / "assets_all/*.js")))
        + sorted(Path(p) for p in glob.glob(str(ART / "chunks/*.js")))
    )

    extracted: dict[tuple[str, str, str, str], dict] = {}

    for fpath in all_files:
        if not fpath.exists() or fpath.name == "index-DQytr6Lw.js":
            continue
        txt = fpath.read_text(errors="ignore")
        clients = resolve_clients_for_file(fpath.name, txt)
        if not clients:
            continue

        for var, (service, base) in clients.items():
            pat = re.compile(rf"\b{re.escape(var)}\.(get|post|put|patch|delete)\s*\(")
            for m in pat.finditer(txt):
                method = m.group(1).upper()
                args, _ = read_balanced_args(txt, m.end() - 1)
                if not args:
                    continue
                paths = expand_url_arg(fpath.name, args[0])
                if not paths:
                    continue
                meta = parse_call_metadata(args, method)
                wrapper, fn_ctx = extract_enclosing_fn(txt, m.start())

                # Detect FormData / URLSearchParams only within the enclosing function body
                if "new FormData" in fn_ctx and method in ("POST", "PUT", "PATCH"):
                    meta["content_type"] = "multipart/form-data"
                elif "new URLSearchParams" in fn_ctx and method == "POST" and meta["content_type"] == "application/json":
                    meta["content_type"] = "application/x-www-form-urlencoded"

                for p_norm in paths:
                    p_clean = p_norm[:-1] if p_norm.endswith("?") else p_norm
                    full_url = f"{base}{p_clean}"
                    key = (service, "axios", method, base, structural_key(p_clean))
                    if key not in extracted:
                        extracted[key] = {
                            "service": service,
                            "transport": "axios",
                            "method": method,
                            "base": base,
                            "path": p_clean,
                            "full_url": full_url,
                            "client_var": var,
                            "source_files": [fpath.name],
                            "wrappers": [wrapper] if wrapper else [],
                            "arg2": meta["arg2"],
                            "arg3": meta["arg3"],
                            "content_type": meta["content_type"],
                            "response_type": meta["response_type"],
                            "timeout_ms": meta["timeout_ms"],
                            "special_headers": meta["special_headers"],
                            "count": 0,
                        }
                    else:
                        entry = extracted[key]
                        # Prefer descriptive multi-char parameter names over single-letter minified ones
                        if len(p_clean) > len(entry["path"]) and "{" in p_clean:
                            entry["path"] = p_clean
                            entry["full_url"] = full_url
                        if fpath.name not in entry["source_files"]:
                            entry["source_files"].append(fpath.name)
                        if wrapper and wrapper not in entry["wrappers"]:
                            entry["wrappers"].append(wrapper)
                    extracted[key]["count"] += 1

    # Non-Axios endpoints explicitly used by the SPA (SSE, sendBeacon, WebSocket, external S3)
    non_axios = [
        {
            "service": "Notifications",
            "transport": "fetch-sse",
            "method": "GET",
            "base": "/notifications-api",
            "path": "/notifications/stream",
            "full_url": "/notifications-api/notifications/stream",
            "client_var": "fetch",
            "source_files": ["index.pretty.js"],
            "wrappers": ["sie (notifications SSE)"],
            "arg2": None,
            "arg3": '{credentials:"include",signal}',
            "content_type": None,
            "response_type": "text/event-stream",
            "timeout_ms": None,
            "special_headers": [],
            "count": 1,
        },
        {
            "service": "Main",
            "transport": "fetch-sse",
            "method": "GET",
            "base": "/api",
            "path": "/contests/{contestId}/submissions/stream",
            "full_url": "/api/contests/{contestId}/submissions/stream",
            "client_var": "fetch",
            "source_files": ["CodeEditorExecutableWidget-D4pOZ9X5.js"],
            "wrappers": ["Pi (submission status SSE)"],
            "arg2": "?submission_id={submissionId}",
            "arg3": '{credentials:"include",signal}',
            "content_type": None,
            "response_type": "text/event-stream",
            "timeout_ms": None,
            "special_headers": [],
            "count": 1,
        },
        {
            "service": "Main",
            "transport": "sendBeacon/fetch",
            "method": "POST",
            "base": "/api",
            "path": "/client-errors",
            "full_url": "/api/client-errors",
            "client_var": "navigator.sendBeacon",
            "source_files": ["index.pretty.js"],
            "wrappers": ["hF (client error telemetry)"],
            "arg2": "JSON payload (componentStack / error)",
            "arg3": '{credentials:"same-origin",keepalive:true}',
            "content_type": "application/json",
            "response_type": "json",
            "timeout_ms": None,
            "special_headers": ["Content-Type"],
            "count": 1,
        },
        {
            "service": "Realtime WS",
            "transport": "websocket",
            "method": "WS",
            "base": "wss://youit-edu.ru",
            "path": "/connection/websocket",
            "full_url": "wss://youit-edu.ru/connection/websocket",
            "client_var": "Centrifuge (Jh)",
            "source_files": ["index.pretty.js"],
            "wrappers": ["qse (Centrifugo v5 JSON)"],
            "arg2": "connect / subscribe / {} ping frames",
            "arg3": "channel chat:user:{userId}",
            "content_type": "application/json",
            "response_type": "json",
            "timeout_ms": None,
            "special_headers": [],
            "count": 1,
        },
        {
            "service": "External S3",
            "transport": "fetch-presigned",
            "method": "POST",
            "base": "<presigned.url>",
            "path": "",
            "full_url": "<presigned.url>",
            "client_var": "fetch",
            "source_files": ["api-B8kgTT3N.js"],
            "wrappers": ["p (presigned multipart upload)"],
            "arg2": "FormData(presigned.fields + file)",
            "arg3": None,
            "content_type": "multipart/form-data",
            "response_type": "empty",
            "timeout_ms": None,
            "special_headers": [],
            "count": 1,
        },
    ]

    for item in non_axios:
        key = (item["service"], item["transport"], item["method"], item["base"], structural_key(item["path"]))
        extracted[key] = item

    # Sort deterministically by full_url, method, service
    return sorted(extracted.values(), key=lambda x: (x["full_url"], x["method"], x["service"]))


def main() -> None:
    endpoints = extract_all_endpoints()
    ART.mkdir(parents=True, exist_ok=True)

    verified_file = ART / "verified_endpoints.json"
    verified_file.write_text(json.dumps(endpoints, ensure_ascii=False, indent=2))

    # Also write clean deduplicated summary to artifacts/endpoints.json
    by_path: dict[str, dict] = {}
    for ep in endpoints:
        u = ep["full_url"]
        rec = by_path.setdefault(u, {"path": u, "methods": set(), "services": set(), "transports": set()})
        rec["methods"].add(ep["method"])
        rec["services"].add(ep["service"])
        rec["transports"].add(ep["transport"])

    ep_summary = [
        {
            "path": path,
            "methods": ",".join(sorted(v["methods"])),
            "services": sorted(v["services"]),
            "transports": sorted(v["transports"]),
        }
        for path, v in sorted(by_path.items())
    ]
    (ART / "endpoints.json").write_text(json.dumps(ep_summary, ensure_ascii=False, indent=2))

    by_svc = defaultdict(int)
    for ep in endpoints:
        by_svc[ep["service"]] += 1
    print(f"Extracted {len(endpoints)} clean unique endpoint contracts ({len(ep_summary)} unique paths).")
    for svc, cnt in sorted(by_svc.items()):
        print(f"  {svc}: {cnt}")


if __name__ == "__main__":
    main()

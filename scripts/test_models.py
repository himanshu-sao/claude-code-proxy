#!/usr/bin/env python3
"""Check reachability and latency of models configured in .env.

Usage:
    python3 scripts/test_models.py
    python3 scripts/test_models.py --api-key-env NVIDIA_BUILD_HSAO3103_CODEX_API_KEY
    python3 scripts/test_models.py --timeout 30 --include-catalog
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional, Tuple


def load_env_file(env_path: Path) -> Dict[str, str]:
    """Parse simple KEY=VALUE lines from a .env file without modifying os.environ."""
    values: Dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def parse_model_list(raw: str) -> List[str]:
    return [m.strip() for m in raw.split(",") if m.strip()]


def fetch_catalog(base_url: str, api_key: str, timeout: int) -> Optional[set]:
    url = f"{base_url.rstrip('/')}/models"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "claude-proxy-model-check/1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return {m["id"] for m in data.get("data", []) if "id" in m}
    except Exception:
        return None


def probe_model(
    base_url: str,
    api_key: str,
    model: str,
    timeout: int,
    max_tokens: int,
    retest_warm: bool,
) -> Tuple[str, str, float, Optional[float], str]:
    """Send a minimal chat completion request to verify a model is reachable."""
    url = f"{base_url.rstrip('/')}/chat/completions"
    payload = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": "Say ok"}],
            "max_tokens": max_tokens,
            "stream": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "claude-proxy-model-check/1.0",
        },
        method="POST",
    )

    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
            dt1 = time.monotonic() - t0
            dt2 = None
            if retest_warm:
                t1 = time.monotonic()
                with urllib.request.urlopen(req, timeout=timeout) as resp2:
                    resp2.read()
                    dt2 = time.monotonic() - t1
            return model, f"{resp.status} OK", dt1, dt2, ""
    except urllib.error.HTTPError as exc:
        dt1 = time.monotonic() - t0
        body = exc.read().decode("utf-8", errors="replace").replace("\n", " ")
        if api_key and len(api_key) >= 8:
            body = body.replace(api_key, "[redacted]")
        return model, f"{exc.code} FAIL", dt1, None, body[:120]
    except Exception as exc:
        dt1 = time.monotonic() - t0
        return model, "TIMEOUT" if isinstance(exc, TimeoutError) else "ERROR", dt1, None, f"{type(exc).__name__}: {exc}"


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Test reachability of models configured in .env")
    parser.add_argument("--env-file", type=Path, default=repo_root / ".env", help="Path to .env file")
    parser.add_argument("--base-url", help="Override OPENAI_BASE_URL from .env")
    parser.add_argument(
        "--api-key-env",
        default="OPENAI_API_KEY",
        help="Environment variable holding the API key (default: OPENAI_API_KEY)",
    )
    parser.add_argument("--timeout", type=int, default=15, help="Per-request timeout in seconds (default: 15)")
    parser.add_argument("--max-tokens", type=int, default=8, help="max_tokens for probe request (default: 8)")
    parser.add_argument("--workers", type=int, default=6, help="Max concurrent probe requests (default: 6)")
    parser.add_argument("--retest-warm", action="store_true", help="Send a 2nd request to measure warm latency")
    parser.add_argument("--include-catalog", action="store_true", help="Also check presence in GET /models")
    parser.add_argument("--extra", nargs="*", default=[], help="Extra model IDs to test")
    args = parser.parse_args()

    env_vars = load_env_file(args.env_file)
    base_url = args.base_url or os.environ.get("OPENAI_BASE_URL") or env_vars.get("OPENAI_BASE_URL")
    if not base_url:
        print("Error: OPENAI_BASE_URL not found in environment or .env", file=sys.stderr)
        return 2

    api_key = os.environ.get(args.api_key_env)
    if not api_key and args.api_key_env == "OPENAI_API_KEY":
        api_key = env_vars.get("OPENAI_API_KEY")
    if api_key and "," in api_key:
        api_key = api_key.split(",", 1)[0].strip()
    if not api_key:
        print(f"Error: API key not set in env var '{args.api_key_env}'", file=sys.stderr)
        return 2

    tiers: List[Tuple[str, List[str]]] = [
        ("BIG", parse_model_list(env_vars.get("BIG_MODEL", ""))),
        ("MIDDLE", parse_model_list(env_vars.get("MIDDLE_MODEL", ""))),
        ("SMALL", parse_model_list(env_vars.get("SMALL_MODEL", ""))),
    ]
    if args.extra:
        tiers.append(("EXTRA", list(args.extra)))

    unique_models: List[str] = []
    for _, models in tiers:
        for m in models:
            if m not in unique_models:
                unique_models.append(m)

    if not unique_models:
        print("Error: No models found in .env or --extra", file=sys.stderr)
        return 2

    catalog = fetch_catalog(base_url, api_key, args.timeout) if args.include_catalog else None
    print(f"Testing {len(unique_models)} unique model(s) against {base_url} (timeout={args.timeout}s)\n")

    results: Dict[str, Tuple[str, str, float, Optional[float], str]] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(args.workers, len(unique_models)))) as ex:
        futures = [
            ex.submit(probe_model, base_url, api_key, m, args.timeout, args.max_tokens, args.retest_warm)
            for m in unique_models
        ]
        for fut in futures:
            res = fut.result()
            results[res[0]] = res

    tier_ok: Dict[str, bool] = {}
    for tier_name, models in tiers:
        if not models:
            continue
        any_ok = False
        print(f"[{tier_name}]")
        for m in models:
            _, status, dt1, dt2, detail = results[m]
            is_ok = status.endswith("OK")
            any_ok = any_ok or is_ok
            cat_str = ""
            if catalog is not None:
                cat_str = " | catalog=YES" if m in catalog else " | catalog=NO "
            latency = f"{dt1:5.2f}s" + (f" (2nd={dt2:5.2f}s)" if dt2 is not None else "")
            line = f"  {m:46s} | {status:8s} | {latency}{cat_str}"
            if detail:
                line += f" | {detail}"
            print(line)
        print()
        if tier_name != "EXTRA":
            tier_ok[tier_name] = any_ok

    missing_tiers = [t for t, ok in tier_ok.items() if not ok]
    if missing_tiers:
        print(f"WARNING: No reachable model in tier(s): {', '.join(missing_tiers)}")
        return 1
    print("OK: Every configured tier has at least one reachable model.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

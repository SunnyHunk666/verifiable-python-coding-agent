"""Local configuration check. Never sends a model request or prints credentials."""
from __future__ import annotations

import argparse
import importlib.metadata
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--require-key", action="store_true")
    args = parser.parse_args()
    if sys.version_info < (3, 12):
        raise SystemExit("Python 3.12 or newer is required")
    root = Path(__file__).resolve().parents[2]
    try:
        from dotenv import load_dotenv
        load_dotenv(root / ".env", override=False)
        from core.llm_config import get_config
        cfg = get_config(reload=True)
        provider, model = cfg.resolve_tier("primary")
        packages = {name: importlib.metadata.version(name)
                    for name in ("pytest", "openai", "pyyaml", "ddgs")}
    except Exception as exc:
        # Avoid exception contents: config/SDK errors may include credential data.
        raise SystemExit(f"Preflight failed ({type(exc).__name__}). Check dependencies and config.yaml.") from None
    print(json.dumps({"python": sys.version.split()[0], "executable": sys.executable,
                      "destination_host": urlsplit(provider.base_url).hostname,
                      "model": model, "api_key_configured": bool(provider.api_key),
                      "packages": packages, "network_tested": False}, ensure_ascii=False, indent=2))
    if args.require_key and not provider.api_key:
        raise SystemExit("No API key configured. Check config.yaml and .env; no model request was sent.")


if __name__ == "__main__":
    main()

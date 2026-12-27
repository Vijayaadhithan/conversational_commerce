"""Validate and publish one merchant feed without modifying the demo catalog."""

import argparse
import json
from pathlib import Path

from fastapi import HTTPException

from app.merchant_catalog import import_feed

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path)
    p.add_argument("--merchant", required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    try:
        print(json.dumps(import_feed(args.source, args.output, args.merchant)))
    except (ValueError, HTTPException, OSError) as exc:
        p.error(str(exc))

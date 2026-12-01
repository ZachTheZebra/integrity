#!/usr/bin/env python3
"""Log into Coop and print the env the bridge needs for a demo report."""

import json
import sys
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from integrity.coop_setup import main  # noqa: E402

if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        raise SystemExit(f"coop failed: {error.code} {detail}") from error
    except (urllib.error.URLError, RuntimeError, TimeoutError, json.JSONDecodeError) as error:
        raise SystemExit(str(error)) from error

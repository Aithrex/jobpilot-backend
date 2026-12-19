#!/usr/bin/env python3
"""Read-only Gmail test-user planner. See docs/ops/gmail-google-cloud.md.

By default prints counts only. An explicit export creates a new private file.
No email is sent and neither Google nor Aspirely records are changed.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "shared" / "python"))

from services.gmail_tester_service import preview  # noqa: E402
from services.gmail_access_service import GmailAccessError  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--existing", type=Path, help="Current Google tester list, separated by commas or lines")
    parser.add_argument("--used", type=int, help="Test-user quota already consumed in Google Cloud")
    parser.add_argument("--include-custom-domains", action="store_true",
                        help="Also consider verified addresses with unknown Google account status")
    parser.add_argument("--output", type=Path, help="Create a new comma list outside the workspace")
    args = parser.parse_args(argv)
    if (args.output or args.existing or args.used is not None) and (args.existing is None or args.used is None):
        parser.error("Export requires both --existing and --used.")
    if args.used is not None and not 0 <= args.used <= 100:
        parser.error("--used must be between 0 and 100.")
    try:
        if args.output and args.output.resolve().is_relative_to(ROOT.parent):
            parser.error("Choose a private directory outside the workspace.")
        existing = args.existing.read_text(encoding="utf-8-sig") if args.existing else ""
        result = preview(existing, args.used or 0, include_custom_domains=args.include_custom_domains)
        batch = result.pop("addresses")
        print(" ".join(f"{key}={count}" for key, count in result.items()), f"batch={len(batch)}")
        if not args.output:
            print("Preview only. Confirm current testers and quota in Google Cloud before export.")
        elif batch:
            with open(args.output, "x", encoding="utf-8", newline="\n",
                      opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
                output.write(",".join(batch) + "\n")
            print("Created a private list for owner review. No accounts were added.")
        else:
            print("No addresses to export. No file created.")
        return 0
    except GmailAccessError as exc:
        print(str(exc), file=sys.stderr)
    except FileExistsError:
        print("Output already exists. Choose a new private file.", file=sys.stderr)
    except (OSError, ValueError):
        print("Check the tester list format and file permissions.", file=sys.stderr)
    except Exception as exc:
        # DB errors can contain sensitive connection details.
        print(f"Could not prepare tester list ({type(exc).__name__}).", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Stage the pinned official Hermes WebUI for the Android payload.

The dashboard comes from the locked upstream checkout. Android-specific import
support is staged separately; this entry point does not inject a terminal
button, download CDN assets, or add another terminal route.
"""

from pathlib import Path
import sys

from stage_android_attachment_receipts import stage_receipts
from stage_android_import import stage_import


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: stage_android_webui.py <staged-webui-root>", file=sys.stderr)
        return 2
    root = Path(sys.argv[1]).resolve()
    index = root / "static/index.html"
    if not index.is_file():
        print(f"official WebUI entry point not found: {index}", file=sys.stderr)
        return 1
    stage_receipts(root)
    stage_import(root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
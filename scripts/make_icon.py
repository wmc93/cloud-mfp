"""Save the app icon (mfp/appicon.py) as assets/cloudmfp.ico for the .exe."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mfp.appicon import draw  # noqa: E402

OUT = ROOT / "assets" / "cloudmfp.ico"


def main() -> None:
    OUT.parent.mkdir(exist_ok=True)
    draw().save(OUT, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print(OUT)


if __name__ == "__main__":
    main()

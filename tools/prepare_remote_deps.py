#!/usr/bin/env python3
"""Prepare the remote receiver's Python dependencies inside this project."""
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
target = root / "work/remote-python"
sys.path.insert(0, str(target))
try:
    import cryptography
    from PIL import Image
    from websockets.asyncio.client import connect
    from websockets import __version__ as ws_version
    if ws_version.split(".")[0] != "15":
        raise ImportError("websockets 15 is required for explicit proxy control")
except ImportError:
    subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
                    "--upgrade", "--target", str(target), "cryptography>=44,<47", "websockets>=15,<16",
                    "pillow>=11,<14"], check=True)
print("Remote receiver dependencies ready; system packages unchanged.")

#!/usr/bin/env python3
"""Stage the checked-in UI assets for existing desktop launchers."""
from pathlib import Path
import shutil

root = Path(__file__).resolve().parents[1]
source = root / "ui/assets"
target = root / "dist/native-assets"
shutil.copytree(source, target, dirs_exist_ok=True)
print(f"Prepared desktop assets in {target}")

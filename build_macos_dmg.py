"""Build standalone macOS .app bundle and drag-and-drop .dmg installer for The Marauder's Map."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
BUILD_DIR = ROOT / "build"
DIST_DIR = ROOT / "dist"
APP_NAME = "The Marauder's Map"
VERSION = "0.11.0"
DMG_NAME = f"The-Marauders-Map-v{VERSION}-macOS.dmg"


def generate_app_icon(icns_path: Path) -> None:
    """Render a vintage parchment & sealing-wax Marauder's Map icon and convert to .icns."""
    iconset_dir = BUILD_DIR / "AppIcon.iconset"
    if iconset_dir.exists():
        shutil.rmtree(iconset_dir)
    iconset_dir.mkdir(parents=True, exist_ok=True)

    size = 1024
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded macOS squircle background in aged vellum parchment
    pad = 64
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=210,
        fill=(238, 224, 192, 255),
        outline=(112, 78, 45, 255),
        width=18,
    )
    # Inner double antique rule
    draw.rounded_rectangle(
        [pad + 34, pad + 34, size - pad - 34, size - pad - 34],
        radius=178,
        outline=(150, 112, 68, 210),
        width=6,
    )

    # Central crimson wax seal circle
    cx, cy, r = size // 2, size // 2, 280
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(138, 44, 34, 255), outline=(88, 26, 20, 255), width=14)
    draw.ellipse([cx - r + 26, cy - r + 26, cx + r - 26, cy + r - 26], outline=(232, 198, 134, 210), width=5)

    # Stylized Marauder's footprints inside the seal in warm antique gold
    gold = (244, 226, 182, 255)
    # Left footprint
    draw.ellipse([cx - 125, cy - 135, cx - 25, cy + 5], fill=gold)
    draw.ellipse([cx - 102, cy + 25, cx - 32, cy + 108], fill=gold)
    # Right footprint (slightly lower)
    draw.ellipse([cx + 25, cy - 80, cx + 125, cy + 60], fill=gold)
    draw.ellipse([cx + 32, cy + 80, cx + 102, cy + 163], fill=gold)

    # Corner brass diamond flourishes
    for dx, dy in [(160, 160), (size - 160, 160), (160, size - 160), (size - 160, size - 160)]:
        d = 22
        draw.polygon([(dx, dy - d), (dx + d, dy), (dx, dy + d), (dx - d, dy)], fill=(122, 84, 46, 220))

    # Save all required macOS iconset sizes
    sizes = [16, 32, 128, 256, 512]
    for s in sizes:
        img.resize((s, s), Image.Resampling.LANCZOS).save(iconset_dir / f"icon_{s}x{s}.png")
        s2 = s * 2
        img.resize((s2, s2), Image.Resampling.LANCZOS).save(iconset_dir / f"icon_{s}x{s}@2x.png")

    subprocess.run(["iconutil", "-c", "icns", str(iconset_dir), "-o", str(icns_path)], check=True)
    print(f"[Icon] Generated {icns_path}")


def build_app(icns_path: Path) -> Path:
    """Bundle standalone .app using PyInstaller."""
    pyinstaller = Path(sys.executable).parent / "pyinstaller"
    cmd = [
        str(pyinstaller),
        "--noconfirm",
        "--clean",
        "--windowed",
        "--onedir",
        "--name", APP_NAME,
        "--icon", str(icns_path),
        "--osx-bundle-identifier", "com.maraudersmap.wikiworldreader",
        "--add-data", f"{ROOT / 'frontend'}:frontend",
        "--add-data", f"{ROOT / 'packs'}:packs",
        "--add-data", f"{ROOT / 'data' / 'world.db'}:seed_data",
        "--add-data", f"{ROOT / 'data' / 'synced_overlay.json'}:seed_data",
        "--add-data", f"{ROOT / 'data' / 'cache' / 'images'}:seed_data/cache/images",
        "--hidden-import", "uvicorn.logging",
        "--hidden-import", "uvicorn.loops",
        "--hidden-import", "uvicorn.loops.auto",
        "--hidden-import", "uvicorn.protocols",
        "--hidden-import", "uvicorn.protocols.http",
        "--hidden-import", "uvicorn.protocols.http.auto",
        "--hidden-import", "uvicorn.protocols.websockets",
        "--hidden-import", "uvicorn.protocols.websockets.auto",
        "--hidden-import", "uvicorn.lifespan",
        "--hidden-import", "uvicorn.lifespan.on",
        str(ROOT / "desktop_app.py"),
    ]
    print("[PyInstaller] Building standalone .app bundle...")
    subprocess.run(cmd, cwd=str(ROOT), check=True)
    app_path = DIST_DIR / f"{APP_NAME}.app"
    if not app_path.exists():
        raise FileNotFoundError(f"Expected .app bundle not found at {app_path}")
    print(f"[PyInstaller] Built {app_path}")
    return app_path


def build_dmg(app_path: Path) -> Path:
    """Create a compressed drag-and-drop macOS .dmg installer."""
    dmg_staging = BUILD_DIR / "dmg_staging"
    if dmg_staging.exists():
        shutil.rmtree(dmg_staging)
    dmg_staging.mkdir(parents=True, exist_ok=True)

    shutil.copytree(app_path, dmg_staging / app_path.name, symlinks=True)
    os.symlink("/Applications", dmg_staging / "Applications")

    dmg_path = DIST_DIR / DMG_NAME
    if dmg_path.exists():
        dmg_path.unlink()

    print("[hdiutil] Creating compressed .dmg installer...")
    subprocess.run(
        [
            "hdiutil",
            "create",
            "-volname", APP_NAME,
            "-srcfolder", str(dmg_staging),
            "-ov",
            "-format", "UDZO",
            str(dmg_path),
        ],
        check=True,
    )
    print(f"[DMG] Created {dmg_path} ({dmg_path.stat().st_size / (1024 * 1024):.1f} MB)")
    return dmg_path


def main() -> None:
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    icns_path = BUILD_DIR / "AppIcon.icns"
    generate_app_icon(icns_path)
    app_path = build_app(icns_path)
    dmg_path = build_dmg(app_path)
    print(f"\nSUCCESS!\n  App: {app_path}\n  DMG: {dmg_path}")


if __name__ == "__main__":
    main()

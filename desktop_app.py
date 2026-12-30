"""Native macOS Desktop App launcher for The Marauder's Map — Wiki World Reader (v0.11)."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import sys
import threading
import time
import urllib.request


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _bundle_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def _app_support_data_dir() -> Path:
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "The Marauders Map" / "data"
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home())) / "The Marauders Map" / "data"
    else:
        base = Path.home() / ".local" / "share" / "the-marauders-map" / "data"
    return base


def _seed_user_data_if_needed(target_data_dir: Path, seed_dir: Path) -> None:
    """Copy pre-synced Wiki database & image cache into writable App Support on first launch."""
    target_data_dir.mkdir(parents=True, exist_ok=True)
    if not seed_dir.exists():
        return

    # Copy world.db only if user does not already have one (preserves player saves across updates)
    seed_db = seed_dir / "world.db"
    target_db = target_data_dir / "world.db"
    if seed_db.exists() and not target_db.exists():
        shutil.copy2(seed_db, target_db)

    # Copy synced_overlay.json if missing
    seed_overlay = seed_dir / "synced_overlay.json"
    target_overlay = target_data_dir / "synced_overlay.json"
    if seed_overlay.exists() and not target_overlay.exists():
        shutil.copy2(seed_overlay, target_overlay)

    # Copy cached thumbnail images if target cache is empty/missing
    seed_imgs = seed_dir / "cache" / "images"
    target_imgs = target_data_dir / "cache" / "images"
    if seed_imgs.exists():
        target_imgs.mkdir(parents=True, exist_ok=True)
        if not any(target_imgs.iterdir()):
            shutil.copytree(seed_imgs, target_imgs, dirs_exist_ok=True)


def _find_free_port(start: int = 8765, end: int = 8899) -> int:
    for port in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_server(url: str, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.12)
    return False


def main() -> None:
    if _is_frozen() or "--app-support" in sys.argv:
        data_dir = _app_support_data_dir()
        os.environ["WIKI_WORLD_DATA_DIR"] = str(data_dir)
        _seed_user_data_if_needed(data_dir, _bundle_root() / "seed_data")

    import uvicorn
    import webview
    from engine.server import app as fastapi_app

    port = _find_free_port()
    config = uvicorn.Config(
        fastapi_app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[assignment]

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    _wait_for_server(f"{base_url}/api/health", timeout=15.0)

    webview.create_window(
        title="The Marauder's Map — Wiki World Reader",
        url=base_url,
        width=1420,
        height=880,
        min_size=(1060, 700),
        resizable=True,
        background_color="#efe4cc",
    )
    try:
        webview.start(debug=False)
    finally:
        server.should_exit = True
        thread.join(timeout=2.0)


if __name__ == "__main__":
    main()

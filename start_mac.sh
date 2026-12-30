#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

echo "=== The Marauder's Map — Wiki World Reader v0.11 (macOS) ==="

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 not found. Install via: brew install python"
  exit 1
fi

if [ ! -d ".venv" ]; then
  echo "First-time setup: creating virtual environment..."
  python3 -m venv .venv
fi

source .venv/bin/activate

# Only install dependencies when missing (enables instant & offline daily launches)
if ! python -c "import fastapi, uvicorn, httpx, yaml, mwparserfromhell" >/dev/null 2>&1; then
  echo "First-time setup: installing Python dependencies..."
  pip install --quiet --upgrade pip
  pip install --quiet -r requirements.txt
fi

PORT=$(python -c '
import socket
for p in range(8765, 8780):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex(("127.0.0.1", p)) != 0:
            print(p)
            break
else:
    print(8765)
')

echo "Starting local server at http://127.0.0.1:${PORT}"
echo "Close this window or press Control+C to stop the game."
(sleep 1 && open "http://127.0.0.1:${PORT}") &
exec uvicorn engine.server:app --host 127.0.0.1 --port "${PORT}"

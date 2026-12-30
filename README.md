# The Marauder's Map — Wiki World Reader v0.11

An interactive, 19th-century parchment-styled **Harry Potter Wizarding World** reader, collection compendium, and real-time life-sim built on top of the **Harry Potter Fandom MediaWiki API**.

## What's New in v0.11
- **Full-Screen Marauder's Map Stage (Zero Scroll)**: 4-fold aged vellum texture, hand-drawn ink roads, Victorian cameo medallions, animated walking footprints, and rare clickable canonical Easter egg sightings.
- **3 Regions via The Floo Network**:
  - **Diagon Alley & Knockturn Alley** (16 shops, including The Leaky Cauldron, Gringotts Bank, Flourish & Blotts, Ollivanders, Potage's Cauldron Shop, and Borgin & Burkes).
  - **Hogsmeade Village** (10 locations, including The Three Broomsticks, The Hog's Head, Honeydukes, Zonko's, Dervish & Banges, Gladrags, and Shrieking Shack).
  - **St. Mungo's Hospital** (6 wards offering emergency triage, curse/creature/fever treatments, medicines, and the Hospital Tea Room).
- **The Traveller's Illustrated Compendium (10 Chapters)**: Automatically records dishes, inns, brewed potions, reagents, creatures, books, brewing apparatus, curios, Knockturn artefacts, and St. Mungo's remedies—with wax-sealed keepsakes awaiting completed chapters.
- **Real-World 1× Wall-Clock Actions & 10-Point Health System**: Walking, Floo travel, odd jobs, inn sleep, hospital treatments, and multi-step potion brewing run on live real-world countdowns alongside daily 08:00 AM meals/sleep checks.
- **100% Local SQLite & Disk Cache (Offline-Ready)**: Stores 1,000+ synced Wiki entries, canon price anchors, thumbnail mappings, pre-cached disk image plates (`data/cache/images/`), and player save state (`player_saves` in `data/world.db`) locally on disk instead of browser `localStorage`.

## Quick Start

```bash
git clone git@github.com:Cameron76/wiki-world-reader.git
cd wiki-world-reader
```

### macOS
- **Double-Click Launch**: Double-click `Start Marauder's Map.command` in Finder (instant offline startup after first setup).
- **Terminal Launch**:
  ```bash
  bash start_mac.sh
  ```

### Windows
Double-click `start_windows.bat` or run it from Command Prompt inside the project folder.

### First Run: Sync the Wiki
The local SQLite database and image cache (`data/world.db`, `data/cache/`) are not committed. Click **Wiki Sync** in the app (or run `python engine/sync_wiki.py`) once while online to download all entries and thumbnails; afterwards everything works offline.

### Build the Standalone macOS App & DMG
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-desktop.txt
.venv/bin/python build_macos_dmg.py
```
Outputs `dist/The Marauder's Map.app` and `dist/The-Marauders-Map-v0.11.0-macOS.dmg`. Run a Wiki Sync first so the pre-synced data is bundled into the app.

The local server automatically selects the first open port starting at `http://127.0.0.1:8765`.

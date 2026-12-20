#!/usr/bin/env python3
"""Move a Plex collection's row to the top when the collection gains a new item.

Plex shows promoted collections as rows on Home and the library's Recommended
tab, in the order of the library's "Manage Recommendations" list. This script
remembers every item each collection in that list has ever contained
(STATE_FILE). When a promoted collection gains an item it never had before (a
new download, or an existing title added to its list), the collection is moved
directly below the last built-in row (Recently Added, Seasonal, ...).
Collections placed above that row are treated as manually pinned and never
moved. Items that leave and later rejoin a collection do not count as new.

The first run for a library only records the current items.

Runs on a schedule via Ofelia (see compose labels) or manually:
  docker exec plex-arr-date-sync python3 /app/bump_collections.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from typing import NamedTuple

from plexapi.server import PlexServer
from sync import DRY_RUN, PLEX_MOVIE_LIBRARY, PLEX_TOKEN, PLEX_URL, env, log

STATE_FILE = env("STATE_FILE", "/data/collection-bump-state.json")
BUMP_LIBRARIES = [
    name.strip() for name in (env("BUMP_LIBRARIES") or PLEX_MOVIE_LIBRARY).split(",") if name.strip()
]


class Item(NamedTuple):
    rating_key: int
    title: str
    added_at: int


def collection_items(plex: PlexServer, rating_key: str) -> list[Item]:
    # Raw XML instead of plexapi objects: ~25 MiB less peak memory (container limit is 80 MiB).
    return [
        Item(int(el.attrib["ratingKey"]), el.attrib.get("title", ""), int(el.attrib.get("addedAt") or 0))
        for el in plex.query(f"/library/collections/{rating_key}/children")
        if "ratingKey" in el.attrib
    ]


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(state: dict) -> None:
    directory = os.path.dirname(STATE_FILE) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".collection-bump-")
    os.fchmod(fd, 0o644)  # mkstemp creates 0600 files; keep the state readable on the host
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def is_promoted(hub) -> bool:
    return hub.promotedToRecommended or hub.promotedToOwnHome or hub.promotedToSharedHome


def bump_library(plex: PlexServer, name: str, state: dict) -> None:
    section = plex.library.section(name)
    prefix = f"custom.collection.{section.key}."
    hubs = section.managedHubs()
    builtin_positions = [i for i, hub in enumerate(hubs) if not hub.identifier.startswith(prefix)]
    if not builtin_positions:
        log.warning("%s: no built-in rows to place collections under, skipping", name)
        return
    anchor_position = builtin_positions[-1]
    anchor = hubs[anchor_position]

    # Work on a copy and commit it at the end, so a failure mid-library doesn't
    # mark new items as seen without moving their collections.
    first_run = str(section.key) not in state
    seen = dict(state.get(str(section.key), {}))
    collection_keys = {str(c.ratingKey) for c in section.collections()}

    bumps = []
    for position, hub in enumerate(hubs):
        rating_key = hub.identifier[len(prefix):] if hub.identifier.startswith(prefix) else None
        if rating_key not in collection_keys:
            continue
        items = collection_items(plex, rating_key)
        known = seen.get(rating_key, [])
        known_keys = set(known)
        new_items = [item for item in items if item.rating_key not in known_keys]
        seen[rating_key] = sorted(known_keys | {item.rating_key for item in items})
        if first_run or not new_items or not is_promoted(hub):
            continue
        if position < anchor_position:
            log.info("%s: '%s' gained %d item(s) but is pinned above the built-in rows, leaving it",
                     name, hub.title, len(new_items))
            continue
        newest = max(item.added_at for item in new_items)
        bumps.append((newest, -position, hub, new_items, rating_key, known))

    for rating_key in set(seen) - collection_keys:
        del seen[rating_key]

    if first_run:
        state[str(section.key)] = seen
        log.info("%s: first run, recorded the items of %d collection(s)", name, len(seen))
        return

    # Each move lands directly below the anchor, so moving the collection with the
    # newest item last puts it on top; ties keep their current relative order.
    for _newest, _position, hub, new_items, rating_key, known in sorted(bumps, key=lambda bump: bump[:2]):
        titles = ", ".join(item.title for item in new_items[:3])
        if len(new_items) > 3:
            titles += f" (+{len(new_items) - 3} more)"
        if DRY_RUN:
            log.info("[dry-run] %s: would move '%s' to the top (new: %s)", name, hub.title, titles)
            continue
        try:
            hub.move(after=anchor)
            log.info("%s: moved '%s' to the top (new: %s)", name, hub.title, titles)
        except Exception as exc:  # noqa: BLE001 - keep going on per-collection errors
            log.error("%s: failed to move '%s', will retry next run: %s", name, hub.title, exc)
            seen[rating_key] = known

    if not bumps:
        log.info("%s: no collection gained new items", name)
    state[str(section.key)] = seen


def main() -> None:
    log.info("Connecting to Plex at %s (dry_run=%s)", PLEX_URL, DRY_RUN)
    try:
        plex = PlexServer(PLEX_URL, PLEX_TOKEN)
    except Exception as exc:  # noqa: BLE001
        log.error("Could not connect to Plex: %s", exc)
        sys.exit(1)

    state = load_state()
    failed = False
    for name in BUMP_LIBRARIES:
        try:
            bump_library(plex, name, state)
        except Exception as exc:  # noqa: BLE001 - other libraries can still be processed
            log.error("%s: collection bump failed: %s", name, exc)
            failed = True

    if not DRY_RUN:
        save_state(state)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()

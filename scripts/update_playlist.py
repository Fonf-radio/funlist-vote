#!/usr/bin/env python3
"""Update the playlist cards in index.html from a sanitized playlist JSON file.

The script never reads the confidential Excel workbook. Power Automate and an
Office Script extract only the public fields that are needed by the site.
"""

from __future__ import annotations

import argparse
import base64
import difflib
import hashlib
import html
import json
import re
import sys
import unicodedata
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

ALLOWED_CATEGORIES = {"A", "B", "C", "S1", "S2", "QF"}
START_MARKER = "<!-- PLAYLIST:START -->"
END_MARKER = "<!-- PLAYLIST:END -->"


def clean(value: Any) -> str:
    return " ".join(str(value or "").replace("\u00a0", " ").split()).strip()


def loose(value: str) -> str:
    text = unicodedata.normalize("NFKD", clean(value)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def track_key(artist: str, title: str) -> str:
    return f"{loose(artist)}::{loose(title)}"


def load_tracks(path: Path) -> list[dict[str, str]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw_tracks = payload.get("tracks") if isinstance(payload, dict) else payload
    if not isinstance(raw_tracks, list):
        raise ValueError("Le JSON doit contenir un tableau 'tracks'.")

    tracks: list[dict[str, str]] = []
    seen: set[str] = set()
    qf_sections: set[str] = set()

    for item in raw_tracks:
        if not isinstance(item, dict):
            raise ValueError("Chaque titre doit être un objet JSON.")
        category = clean(item.get("category")).upper()
        section = clean(item.get("section")) or category
        artist = clean(item.get("artist"))
        title = clean(item.get("title"))

        if category not in ALLOWED_CATEGORIES:
            raise ValueError(f"Catégorie interdite détectée: {category or '(vide)'}")
        if not artist or not title:
            raise ValueError("Un titre contient un artiste ou un nom vide.")
        if category == "QF":
            if section not in {"QF-1", "QF-2"}:
                raise ValueError(f"Bloc QF invalide: {section}")
            qf_sections.add(section)

        key = track_key(artist, title)
        if key in seen:
            continue
        seen.add(key)
        tracks.append({"category": category, "section": section, "artist": artist, "title": title})

    categories = {track["category"] for track in tracks}
    missing = ALLOWED_CATEGORIES - categories
    if missing:
        raise ValueError("Catégories absentes: " + ", ".join(sorted(missing)))
    if qf_sections != {"QF-1", "QF-2"}:
        raise ValueError("Les deux blocs QF sont obligatoires.")
    if not 20 <= len(tracks) <= 100:
        raise ValueError(f"Nombre de titres anormal: {len(tracks)}")
    return tracks


def existing_covers(index_text: str) -> dict[str, str]:
    pattern = re.compile(
        r'<div\s+class="card"[^>]*data-artist="([^"]*)"[^>]*data-title="([^"]*)"[^>]*>'
        r'\s*<img\s+src="([^"]*)"',
        re.IGNORECASE | re.DOTALL,
    )
    covers: dict[str, str] = {}
    for artist, title, source in pattern.findall(index_text):
        covers[track_key(html.unescape(artist), html.unescape(title))] = html.unescape(source)
    return covers


def load_cache(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items() if k and v}
    except (OSError, ValueError, TypeError):
        return {}


def placeholder(artist: str, title: str) -> str:
    a = html.escape(artist[:35])
    t = html.escape(title[:42])
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="600">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        '<stop stop-color="#0365ca"/><stop offset="1" stop-color="#ff0055"/>'
        '</linearGradient></defs><rect width="600" height="600" fill="url(#g)"/>'
        f'<text x="300" y="270" text-anchor="middle" fill="white" font-family="Arial" '
        f'font-size="30" font-weight="bold">{a}</text>'
        f'<text x="300" y="330" text-anchor="middle" fill="white" font-family="Arial" '
        f'font-size="24">{t}</text></svg>'
    )
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def itunes_cover(artist: str, title: str) -> str | None:
    params = urllib.parse.urlencode(
        {"term": f"{artist} {title}", "media": "music", "entity": "song", "limit": 8, "country": "FR"}
    )
    request = urllib.request.Request(
        "https://itunes.apple.com/search?" + params,
        headers={"User-Agent": "funlist-vote-playlist-updater/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.load(response)
    except Exception as exc:  # Network failure must not block a valid playlist update.
        print(f"Avertissement: recherche de pochette impossible pour {artist} - {title}: {exc}", file=sys.stderr)
        return None

    wanted = loose(f"{artist} {title}")
    candidates: list[tuple[float, str]] = []
    for item in payload.get("results", []):
        artwork = item.get("artworkUrl100")
        if not artwork:
            continue
        candidate = loose(f"{item.get('artistName', '')} {item.get('trackName', '')}")
        score = difflib.SequenceMatcher(None, wanted, candidate).ratio()
        candidates.append((score, artwork.replace("100x100bb", "600x600bb")))
    if not candidates:
        return None
    score, artwork = max(candidates)
    return artwork if score >= 0.52 else None


def choose_cover(
    track: dict[str, str], existing: dict[str, str], cache: dict[str, str], offline: bool
) -> str:
    key = track_key(track["artist"], track["title"])
    if key in existing:
        return existing[key]
    if key in cache:
        return cache[key]

    # Reuse a cover after small spelling corrections, such as LAVINIA -> LAVINA.
    best_key = None
    best_score = 0.0
    for old_key in existing:
        score = difflib.SequenceMatcher(None, key, old_key).ratio()
        if score > best_score:
            best_key, best_score = old_key, score
    if best_key and best_score >= 0.94:
        cache[key] = existing[best_key]
        return cache[key]

    cover = None if offline else itunes_cover(track["artist"], track["title"])
    cache[key] = cover or placeholder(track["artist"], track["title"])
    return cache[key]


def card_html(index: int, track: dict[str, str], cover: str) -> str:
    artist_attr = html.escape(track["artist"], quote=True)
    title_attr = html.escape(track["title"], quote=True)
    category = html.escape(track["category"], quote=True)
    section = html.escape(track["section"], quote=True)
    cover_attr = html.escape(cover, quote=True)
    artist_text = html.escape(track["artist"])
    title_text = html.escape(track["title"])
    return f'''    <div class="card" onclick="toggleVote(this)" data-id="{index}" data-category="{category}" data-section="{section}" data-artist="{artist_attr}" data-title="{title_attr}">
        <img src="{cover_attr}" alt="{artist_attr} - {title_attr}" loading="lazy">
        <div class="info">
            <div class="artist">{artist_text}</div>
            <div class="title">{title_text}</div>
        </div>
        <div class="check">✓</div>
    </div>'''


def replace_playlist(index_text: str, cards: str) -> str:
    replacement = f"{START_MARKER}\n{cards}\n    {END_MARKER}"
    if START_MARKER in index_text and END_MARKER in index_text:
        pattern = re.compile(re.escape(START_MARKER) + r".*?" + re.escape(END_MARKER), re.DOTALL)
        updated, count = pattern.subn(replacement, index_text, count=1)
        if count != 1:
            raise ValueError("Impossible de remplacer le bloc playlist balisé.")
        return updated

    grid = re.search(r'<div\s+class="grid"\s*>', index_text, flags=re.IGNORECASE)
    if not grid:
        raise ValueError("Bloc <div class=\"grid\"> introuvable dans index.html.")
    button_pos = index_text.find('<button class="vote-btn"', grid.end())
    if button_pos < 0:
        raise ValueError("Bouton de vote introuvable dans index.html.")
    grid_close = index_text.rfind("</div>", grid.end(), button_pos)
    if grid_close < 0:
        raise ValueError("Fin de la grille introuvable dans index.html.")
    return index_text[: grid.end()] + "\n            " + replacement + "\n        " + index_text[grid_close:]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", default="playlist-source.json")
    parser.add_argument("--html", default="index.html")
    parser.add_argument("--cache", default=".automation/cover-cache.json")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()

    json_path = Path(args.json)
    html_path = Path(args.html)
    cache_path = Path(args.cache)

    tracks = load_tracks(json_path)
    original = html_path.read_text(encoding="utf-8")
    covers = existing_covers(original)
    cache = load_cache(cache_path)
    rendered = [card_html(i, track, choose_cover(track, covers, cache, args.offline)) for i, track in enumerate(tracks)]
    updated = replace_playlist(original, "\n\n".join(rendered))

    html_path.write_text(updated, encoding="utf-8")
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(dict(sorted(cache.items())), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    counts = Counter(track["category"] for track in tracks)
    digest = hashlib.sha256(json_path.read_bytes()).hexdigest()[:12]
    print(json.dumps({"tracks": len(tracks), "categories": counts, "source_sha256": digest}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

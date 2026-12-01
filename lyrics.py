import re
from typing import Optional

import aiohttp

LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"

# YouTube başlıklarındaki gereksiz ekleri temizlemek için kalıplar
_NOISE_PATTERNS = [
    r"\s*[\(\[](?:official\s*)?(?:music\s*)?(?:video|audio|lyric(?:s)?|visualizer|hd|4k|hq|live|remastered|mv|clip)[^\)\]]*[\)\]]",
    r"\s*[\(\[](?:feat\.?|ft\.?|prod\.?)[^\)\]]*[\)\]]",
    r"\s*(?:\||//)\s*.*$",
]


def clean_song_title(raw_title: str) -> str:
    cleaned = raw_title
    for pattern in _NOISE_PATTERNS:
        cleaned = re.sub(pattern, "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—")
    return cleaned or raw_title.strip()


async def fetch_lyrics(query: str) -> Optional[dict]:
    """lrclib.net ücretsiz API'sinden şarkı sözlerini çeker."""
    cleaned_query = clean_song_title(query)
    headers = {"User-Agent": "DiscordYouTubeMusicBot/1.0"}
    timeout = aiohttp.ClientTimeout(total=10)

    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        for q in (cleaned_query, query.strip()):
            if not q:
                continue
            try:
                async with session.get(LRCLIB_SEARCH_URL, params={"q": q}) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json()
            except Exception:
                continue

            if not isinstance(data, list) or not data:
                continue

            for item in data:
                plain = (item.get("plainLyrics") or "").strip()
                if plain:
                    return {
                        "track_name": item.get("trackName") or cleaned_query,
                        "artist_name": item.get("artistName") or "",
                        "lyrics": plain,
                    }
                synced = (item.get("syncedLyrics") or "").strip()
                if synced:
                    # [00:12.34] zaman damgalarını temizle
                    plain_from_synced = re.sub(r"^\[\d+:\d+(?:\.\d+)?\]\s*", "", synced, flags=re.MULTILINE)
                    return {
                        "track_name": item.get("trackName") or cleaned_query,
                        "artist_name": item.get("artistName") or "",
                        "lyrics": plain_from_synced.strip(),
                    }

    return None

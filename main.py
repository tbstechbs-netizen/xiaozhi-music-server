
import hashlib
import re
import time
import unicodedata
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import StreamingResponse

app = FastAPI()

PLAYLIST_URL = (
    "https://raw.githubusercontent.com/"
    "tbstechbs-netizen/xiaozhi-mp3-library/"
    "main/playlist.json"
)

SECRET_KEY = "your-esp32-secret-key-2024"

ALLOWED_HOST = "raw.githubusercontent.com"
ALLOWED_PATH_PREFIX = (
    "/tbstechbs-netizen/xiaozhi-mp3-library/main/mp3/"
)

playlist_cache = {"data": None, "time": 0}


def normalize(text):
    text = unicodedata.normalize("NFD", str(text or ""))
    text = "".join(
        c for c in text
        if unicodedata.category(c) != "Mn"
    )
    text = text.lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def verify_device(mac, chip_id, timestamp, dynamic_key):
    if not all([mac, chip_id, timestamp, dynamic_key]):
        return False

    expected_chip_id = mac.replace(":", "").upper()

    if chip_id.upper() != expected_chip_id:
        return False

    try:
        int(timestamp)
    except ValueError:
        return False

    data = (
        mac + ":" + chip_id + ":" +
        timestamp + ":" + SECRET_KEY
    )

    expected = hashlib.sha256(
        data.encode("utf-8")
    ).digest()[:16].hex().upper()

    return expected == dynamic_key.upper()


async def get_playlist():
    now = time.time()

    if (
        playlist_cache["data"] is not None
        and now - playlist_cache["time"] < 60
    ):
        return playlist_cache["data"]

    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(PLAYLIST_URL)
        response.raise_for_status()
        data = response.json()

    if not isinstance(data, list):
        raise HTTPException(502, "Invalid playlist")

    playlist_cache["data"] = data
    playlist_cache["time"] = now

    return data


def find_song(playlist, song, artist=""):
    query = normalize(song)
    artist_query = normalize(artist)

    if not query:
        return None

    for item in playlist:
        title = normalize(item.get("title", ""))
        item_artist = normalize(item.get("artist", ""))

        aliases = [
            normalize(alias)
            for alias in item.get("aliases", [])
        ]

        candidates = [title] + aliases

        for candidate in candidates:
            if candidate == query:
                if (
                    not artist_query
                    or not item_artist
                    or artist_query in item_artist
                    or item_artist in artist_query
                ):
                    return item

    for item in playlist:
        title = normalize(item.get("title", ""))
        aliases = [
            normalize(alias)
            for alias in item.get("aliases", [])
        ]

        candidates = [title] + aliases

        if any(
            query in candidate or candidate in query
            for candidate in candidates
            if candidate
        ):
            return item

    return None


@app.get("/")
async def home():
    return {
        "service": "Xiaozhi Music Server",
        "status": "running"
    }


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/stream_pcm")
async def stream_pcm(
    song: str,
    artist: str = "",
    mac: str = Header(default="", alias="X-MAC-Address"),
    chip_id: str = Header(default="", alias="X-Chip-ID"),
    timestamp: str = Header(default="", alias="X-Timestamp"),
    dynamic_key: str = Header(default="", alias="X-Dynamic-Key"),
):
    if not verify_device(mac, chip_id, timestamp, dynamic_key):
        raise HTTPException(401, "Device authentication failed")

    try:
        playlist = await get_playlist()
    except Exception:
        raise HTTPException(502, "Cannot load music playlist")

    item = find_song(playlist, song, artist)

    if not item:
        raise HTTPException(404, "Song not found")

    audio_url = item.get("url", "")

    if not audio_url:
        raise HTTPException(404, "Audio URL missing")

    return {
        "artist": item.get("artist", ""),
        "title": item.get("title", song),
        "audio_url": "/proxy/stream?url=" + audio_url,
        "lyric_url": "",
        "duration": item.get("duration", 0)
    }


@app.get("/proxy/stream")
async def proxy_stream(url: str = Query(...)):
    parsed = urlparse(url)

    if (
        parsed.scheme != "https"
        or parsed.hostname != ALLOWED_HOST
        or not parsed.path.startswith(ALLOWED_PATH_PREFIX)
        or parsed.query
        or parsed.fragment
    ):
        raise HTTPException(403, "URL not allowed")

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(60, connect=20),
        follow_redirects=False
    )

    headers = {}
    range_header = None

    try:
        from fastapi import Request
    except ImportError:
        await client.aclose()
        raise HTTPException(500, "Server error")

    try:
        upstream = await client.get(
            url,
            headers=headers,
            timeout=60
        )

        if upstream.status_code not in (200, 206):
            await client.aclose()
            raise HTTPException(
                upstream.status_code,
                "Audio source unavailable"
            )

        content_type = upstream.headers.get(
            "content-type", "audio/mpeg"
        )

        response_headers = {
            "Content-Type": content_type,
            "Accept-Ranges": "bytes"
        }

        for name in (
            "content-length",
            "content-range"
        ):
            if name in upstream.headers:
                response_headers[name] = upstream.headers[name]

        from fastapi.responses import Response

        result = Response(
            content=upstream.content,
            status_code=upstream.status_code,
            headers=response_headers
        )

        await client.aclose()
        return result

    except HTTPException:
        raise
    except Exception:
        await client.aclose()
        raise HTTPException(502, "Audio streaming failed")

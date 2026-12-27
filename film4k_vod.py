"""
Film4k.pl VOD link extractor, APNG-unwrapping HLS proxy helpers, full-site crawler, and CLI.

Technical notes:
- Active domain is https://film4k.pl (film4k.net times out on SSL).
- Public JSON APIs: /api/home, /api/genres, /api/search/suggest, /api/watch/{slug}.
- Video/audio segments referenced by /api/hls/.../*.m3u8 are unencrypted fMP4 wrapped
  inside PNG/APNG containers:
    * If chunk type is `raWa` -> payload is raw media bytes (`pos+8 : pos+8+length`).
    * If chunk type is `IEND` -> raw media bytes follow immediately (`pos+12+length :`).
- Subtitle playlists reference plain WebVTT (/api/subs/*.vtt).
- When `genre` is passed to /api/home, Film4k ignores `type`, so we filter client-side.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import struct
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

try:
    from config import Config
except ImportError:  # pragma: no cover - fallback when run standalone outside repo root
    class Config:  # type: ignore
        API_KEY = os.getenv("API_KEY", "")
        FILM4K_BASE_URL = os.getenv("FILM4K_BASE_URL", "https://film4k.pl")
        FILM4K_COOKIE = os.getenv("FILM4K_COOKIE", "")

logger = logging.getLogger("film4k_vod")

DEFAULT_FILM4K_BASE_URL = "https://film4k.pl"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
CRAWL_OUTPUT_PATH = Path(__file__).resolve().parent / "temp_cache" / "film4k_all_videos.json"

# ------------------------------------------------------------------
# Base URL, Headers & Loop-safe Shared HTTP Client
# ------------------------------------------------------------------
_vod_client: Optional[httpx.AsyncClient] = None
_vod_client_loop: Optional[asyncio.AbstractEventLoop] = None
_vod_cache: Dict[str, Tuple[Any, float]] = {}
_last_vod_status: Dict[str, Any] = {"status": 0, "error": "", "url": ""}

HOME_CACHE_TTL = 180      # 3 minutes
GENRES_CACHE_TTL = 1800   # 30 minutes
WATCH_CACHE_TTL = 600     # 10 minutes
MAX_CACHE_ENTRIES = 1000


def get_film4k_vod_base_url() -> str:
    """Return active Film4k VOD base URL, mapping dead film4k.net -> https://film4k.pl."""
    raw = (
        os.getenv("FILM4K_VOD_BASE_URL", "").strip()
        or getattr(Config, "FILM4K_BASE_URL", "").strip()
    )
    if not raw or "film4k.net" in raw.lower():
        return DEFAULT_FILM4K_BASE_URL
    return raw.rstrip("/")


def get_vod_headers(include_cookie: bool = False) -> Dict[str, str]:
    base = get_film4k_vod_base_url()
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": f"{base}/",
        "Origin": base,
    }
    if include_cookie:
        cookie = _get_effective_cookie()
        if cookie:
            headers["Cookie"] = cookie
    return headers


def get_last_vod_status() -> Dict[str, Any]:
    return dict(_last_vod_status)


def get_vod_client() -> httpx.AsyncClient:
    """Loop-safe shared AsyncClient for Film4k VOD API and HLS/segment proxying."""
    global _vod_client, _vod_client_loop
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    if (
        _vod_client is None
        or _vod_client.is_closed
        or _vod_client_loop != current_loop
        or (current_loop is not None and current_loop.is_closed())
    ):
        _vod_client_loop = current_loop
        _vod_client = httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=8.0),
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=40, max_connections=80),
            headers=get_vod_headers(include_cookie=False),
        )
    return _vod_client


def _cache_get(key: str) -> Any:
    entry = _vod_cache.get(key)
    if not entry:
        return None
    val, exp = entry
    if time.time() < exp:
        return val
    _vod_cache.pop(key, None)
    return None


def _cache_set(key: str, val: Any, ttl: int) -> None:
    if len(_vod_cache) >= MAX_CACHE_ENTRIES:
        now = time.time()
        expired = [k for k, (_, exp) in _vod_cache.items() if now >= exp]
        for k in expired:
            _vod_cache.pop(k, None)
        if len(_vod_cache) >= MAX_CACHE_ENTRIES:
            _vod_cache.clear()
    _vod_cache[key] = (val, time.time() + ttl)


def clear_vod_cache() -> int:
    """Clear in-memory VOD API cache and return number of entries removed."""
    count = len(_vod_cache)
    _vod_cache.clear()
    return count


# ------------------------------------------------------------------
# PNG / APNG Segment Unwrapper (Sync + Stateful Streaming)
# ------------------------------------------------------------------
def unwrap_png_bytes(data: bytes) -> bytes:
    """Unwrap Film4k PNG/APNG-wrapped fMP4 segment bytes."""
    if len(data) < len(PNG_MAGIC) or data[: len(PNG_MAGIC)] != PNG_MAGIC:
        return data

    pos = len(PNG_MAGIC)
    total = len(data)
    while pos + 8 <= total:
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        if ctype == b"raWa":
            start = pos + 8
            end = start + length
            return data[start:end] if end <= total else data[start:]
        if pos + 12 > total:
            return data
        nxt = pos + 12 + length
        if nxt > total:
            return data
        if ctype == b"IEND":
            return data[nxt:]
        pos = nxt
    return data


class PngStreamUnwrapper:
    """
    Stateful streaming unwrapper for PNG/APNG-wrapped fMP4 segments.

    Buffers only until the 8-byte PNG signature and either a `raWa` chunk header
    or the end of an `IEND` chunk are observed, then yields raw media bytes directly.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self._resolved = False
        self._remaining_media: Optional[int] = None

    def push(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""

        if self._resolved:
            if self._remaining_media is None:
                return chunk
            if self._remaining_media <= 0:
                return b""
            if len(chunk) <= self._remaining_media:
                self._remaining_media -= len(chunk)
                return chunk
            out = chunk[: self._remaining_media]
            self._remaining_media = 0
            return out

        self._buf.extend(chunk)
        total = len(self._buf)
        if total < len(PNG_MAGIC):
            return b""

        if bytes(self._buf[: len(PNG_MAGIC)]) != PNG_MAGIC:
            self._resolved = True
            out = bytes(self._buf)
            self._buf.clear()
            return out

        pos = len(PNG_MAGIC)
        while pos + 8 <= total:
            length = struct.unpack(">I", self._buf[pos : pos + 4])[0]
            ctype = bytes(self._buf[pos + 4 : pos + 8])
            if ctype == b"raWa":
                start = pos + 8
                avail = total - start
                take = min(avail, length)
                out = bytes(self._buf[start : start + take]) if take > 0 else b""
                self._resolved = True
                self._remaining_media = length - take
                self._buf.clear()
                return out
            if pos + 12 > total:
                break
            nxt = pos + 12 + length
            if nxt > total:
                break
            if ctype == b"IEND":
                out = bytes(self._buf[nxt:])
                self._resolved = True
                self._remaining_media = None
                self._buf.clear()
                return out
            pos = nxt

        return b""

    def flush(self) -> bytes:
        if not self._buf:
            return b""
        raw = bytes(self._buf)
        self._buf.clear()
        self._resolved = True
        return unwrap_png_bytes(raw)


# ------------------------------------------------------------------
# Proxy URL Encoding, HMAC Signing, SSRF Guard & M3U8 Rewriter
# ------------------------------------------------------------------
def _proxy_signing_key() -> bytes:
    secret = (getattr(Config, "API_KEY", "") or os.getenv("API_KEY", "") or "stremio-film4k-proxy").strip()
    return f"film4k-vod:{secret}".encode("utf-8")


def encode_proxy_url(url: str) -> str:
    return base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")


def decode_proxy_url(token: str) -> str:
    if not token:
        return ""
    try:
        padded = token + "=" * (-len(token) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except Exception:
        return ""


def sign_proxy_token(token: str) -> str:
    mac = hmac.new(_proxy_signing_key(), token.encode("utf-8"), hashlib.sha256).hexdigest()
    return mac[:16]


def verify_proxy_token(token: str, sig: str) -> bool:
    if not token or not sig:
        return False
    expected = sign_proxy_token(token)
    return hmac.compare_digest(expected, sig.strip().lower())


def is_safe_public_url(url: str) -> bool:
    """Validate http/https URL and block localhost, .local, and private/reserved literal IPs."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
    except ValueError:
        # Hostname, not literal IP
        pass
    return True


def is_allowed_film4k_host(url: str) -> bool:
    """Allow only safe public URLs hosted on film4k.pl, film4k.net, or configured VOD base host."""
    if not is_safe_public_url(url):
        return False
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower().rstrip(".")
    except Exception:
        return False
    if not host:
        return False
    base_host = (urllib.parse.urlparse(get_film4k_vod_base_url()).hostname or "").strip().lower().rstrip(".")
    allowed_suffixes = ("film4k.pl", "film4k.net")
    for suffix in allowed_suffixes:
        if host == suffix or host.endswith(f".{suffix}"):
            return True
    if base_host and (host == base_host or host.endswith(f".{base_host}")):
        return True
    return False


def make_proxy_url(proxy_base: str, kind: str, target_url: str) -> str:
    base = proxy_base.rstrip("/")
    tok = encode_proxy_url(target_url)
    sig = sign_proxy_token(tok)
    ext_map = {
        "hls": "hls.m3u8",
        "seg": "seg.mp4",
        "sub": "sub.vtt",
    }
    endpoint = ext_map.get(kind, kind)
    return f"{base}/vod/{endpoint}?u={tok}&s={sig}"


def _classify_proxy_kind(abs_url: str) -> str:
    path = urllib.parse.urlparse(abs_url).path.lower()
    if path.endswith(".m3u8") or path.endswith(".m3u"):
        return "hls"
    if path.endswith(".vtt") or path.endswith(".srt") or "/api/subs/" in path:
        return "sub"
    return "seg"


_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')


def rewrite_m3u8(text: str, source_url: str, proxy_base: str) -> str:
    """Rewrite HLS playlist URLs through our APNG-unwrapping proxy and drop `# f4k` lines."""
    if not text:
        return text

    out_lines: List[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("# f4k"):
            continue
        if stripped.startswith("#"):
            if 'URI="' in raw_line:
                def _repl(match: re.Match[str]) -> str:
                    raw_uri = match.group(1).strip()
                    if not raw_uri or raw_uri.startswith("data:"):
                        return match.group(0)
                    abs_url = urllib.parse.urljoin(source_url, raw_uri)
                    kind = _classify_proxy_kind(abs_url)
                    return f'URI="{make_proxy_url(proxy_base, kind, abs_url)}"'

                out_lines.append(_URI_ATTR_RE.sub(_repl, raw_line))
            else:
                out_lines.append(raw_line)
        else:
            abs_url = urllib.parse.urljoin(source_url, stripped)
            kind = _classify_proxy_kind(abs_url)
            out_lines.append(make_proxy_url(proxy_base, kind, abs_url))

    return "\n".join(out_lines) + "\n"


# ------------------------------------------------------------------
# Helpers for Normalization & Slug Parsing
# ------------------------------------------------------------------
def pick_locale_value(val: Any, prefer: str = "vi") -> str:
    """Pick preferred locale string from Film4k `{vi, en}` dict or plain value."""
    if isinstance(val, dict):
        fallback = "en" if prefer == "vi" else "vi"
        chosen = val.get(prefer) or val.get(fallback) or next(iter(val.values()), "")
        return str(chosen).strip() if chosen is not None else ""
    if val is None:
        return ""
    return str(val).strip()


def extract_slug_from_input(raw: str) -> str:
    """Extract movie/series slug from a film4k URL (/watch/<slug>, /movie/<slug>, /adult/<slug>) or bare slug."""
    if not raw:
        return ""
    text = raw.strip()
    if text.startswith("http://") or text.startswith("https://"):
        parsed = urllib.parse.urlparse(text)
        path = urllib.parse.unquote(parsed.path).strip("/")
    else:
        path = urllib.parse.unquote(text).strip("/")
        if "?" in path:
            path = path.split("?", 1)[0].strip("/")
        if "#" in path:
            path = path.split("#", 1)[0].strip("/")

    for prefix in ("watch/", "movie/", "adult/", "download/", "api/watch/", "api/title/"):
        if path.lower().startswith(prefix):
            path = path[len(prefix) :]
            break

    # Take first path segment if trailing segments exist (e.g. slug/s1e1)
    slug = path.split("/", 1)[0].strip()
    slug = re.sub(r"[^a-zA-Z0-9._-]", "", slug)
    return slug


def normalize_media_type(val: Optional[str]) -> Optional[str]:
    if not val:
        return None
    v = val.strip().lower()
    if v in ("movie", "movies", "film"):
        return "movie"
    if v in ("tv", "series", "show"):
        return "tv"
    return None


def _abs_film4k_url(url: str) -> str:
    if not url:
        return ""
    if url.startswith("http://") or url.startswith("https://"):
        return url
    return urllib.parse.urljoin(get_film4k_vod_base_url() + "/", url.lstrip("/"))


def _genres_list(val: Any, prefer: str = "vi") -> List[str]:
    if isinstance(val, dict):
        items = val.get(prefer) or val.get("en") or []
    elif isinstance(val, list):
        items = val
    else:
        items = []
    return [str(x).strip() for x in items if x]


def _make_permalink_url(proxy_base: str, slug: str, media_type: str, season: Optional[int], episode: Optional[int], server_idx: int) -> str:
    if not proxy_base:
        return ""
    base = proxy_base.rstrip("/")
    enc_slug = urllib.parse.quote(slug, safe="")
    if media_type == "tv" and season is not None and episode is not None:
        url = f"{base}/vod/play/{enc_slug}/s{season}e{episode}.m3u8"
    else:
        url = f"{base}/vod/play/{enc_slug}.m3u8"
    if server_idx > 0:
        url += f"?server={server_idx}"
    return url


def _attach_dynamic_urls(video: Dict[str, Any], proxy_base: str) -> Dict[str, Any]:
    out = dict(video)
    raw_url = out.get("raw_url") or ""
    if proxy_base and raw_url:
        out["playable_url"] = make_proxy_url(proxy_base, "hls", raw_url)
        out["permalink_url"] = _make_permalink_url(
            proxy_base=proxy_base,
            slug=out.get("slug") or "",
            media_type=out.get("media_type") or "movie",
            season=out.get("season"),
            episode=out.get("episode"),
            server_idx=int(out.get("server_index") or 0),
        )
    else:
        out["playable_url"] = ""
        out["permalink_url"] = ""
    return out


# ------------------------------------------------------------------
# Film4k.pl Public API Fetchers
# ------------------------------------------------------------------
async def _get_json_with_retry(
    path: str,
    params: Optional[Dict[str, Any]] = None,
    include_cookie: bool = False,
    retries: int = 3,
) -> Tuple[int, Optional[Any]]:
    base = get_film4k_vod_base_url()
    url = path if path.startswith("http") else f"{base}{path}"
    client = get_vod_client()
    use_cookie = include_cookie
    headers = get_vod_headers(include_cookie=use_cookie)
    retried_with_cookie = False

    for attempt in range(retries):
        try:
            r = await client.get(url, params=params, headers=headers)
            if r.status_code == 200:
                _last_vod_status["status"] = 200
                _last_vod_status["error"] = ""
                _last_vod_status["url"] = str(r.url)
                return 200, r.json()
            snippet = (r.text or "")[:200].replace("\n", " ").strip()
            logger.warning("Film4k VOD HTTP %s for %s: %s", r.status_code, r.url, snippet)
            _last_vod_status["status"] = r.status_code
            _last_vod_status["error"] = snippet
            _last_vod_status["url"] = str(r.url)
            if r.status_code in (401, 403) and not use_cookie and not retried_with_cookie and _get_effective_cookie():
                retried_with_cookie = True
                use_cookie = True
                headers = get_vod_headers(include_cookie=True)
                logger.info("Film4k VOD retrying %s with FILM4K_COOKIE", url)
                continue
            if r.status_code in (401, 403, 404):
                return r.status_code, None
            if r.status_code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                await asyncio.sleep(0.5 * (2 ** attempt))
                continue
            return r.status_code, None
        except Exception as exc:
            _last_vod_status["status"] = 0
            _last_vod_status["error"] = str(exc)[:200]
            _last_vod_status["url"] = url
            if attempt < retries - 1:
                await asyncio.sleep(0.5 * (2 ** attempt))
                continue
            logger.warning("Film4k VOD request failed for %s: %s", url, exc)
            return 0, None
    return 0, None


async def fetch_vod_home(
    page: int = 1,
    media_type: Optional[str] = None,
    genre: Optional[str] = None,
    query: Optional[str] = None,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """Fetch catalog page from /api/home with client-side mediaType filter when genre is set."""
    norm_type = normalize_media_type(media_type)
    clean_genre = (genre or "").replace("+", " ").strip()
    if clean_genre.lower() in ("tất cả", "tat ca", "all", ""):
        clean_genre = ""
    clean_query = (query or "").strip()
    page_num = max(1, int(page or 1))

    params: Dict[str, Any] = {"page": page_num}
    if norm_type:
        params["type"] = norm_type
    if clean_genre:
        params["genre"] = clean_genre
    if clean_query:
        params["q"] = clean_query

    cache_key = f"home:{page_num}:{norm_type or ''}:{clean_genre}:{clean_query}"
    if use_cache:
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached

    status, data = await _get_json_with_retry("/api/home", params=params, retries=3)
    if status != 200 or not isinstance(data, dict):
        return {
            "list": [],
            "genres": [],
            "page": page_num,
            "total": 0,
            "more": False,
            "status": status,
        }

    items = list(data.get("list") or [])
    more = bool(data.get("more"))
    # Film4k backend ignores `type` when `genre` is supplied; filter client-side.
    if clean_genre and norm_type in ("movie", "tv"):
        items = [it for it in items if normalize_media_type(it.get("mediaType")) == norm_type]
        # If page yielded 0 matching items while more pages exist, scan up to 2 subsequent pages.
        next_page = page_num
        scans = 0
        while not items and more and scans < 2:
            next_page += 1
            scans += 1
            next_params = dict(params, page=next_page)
            n_status, n_data = await _get_json_with_retry("/api/home", params=next_params, retries=2)
            if n_status != 200 or not isinstance(n_data, dict):
                break
            n_items = [
                it for it in (n_data.get("list") or [])
                if normalize_media_type(it.get("mediaType")) == norm_type
            ]
            items.extend(n_items)
            more = bool(n_data.get("more"))

    result = {
        "list": items,
        "genres": data.get("genres") or [],
        "page": int(data.get("page") or page_num),
        "total": int(data.get("total") or len(items)),
        "more": more,
        "status": 200,
    }
    if use_cache:
        _cache_set(cache_key, result, HOME_CACHE_TTL)
    return result


async def fetch_vod_adult(page: int = 1) -> Dict[str, Any]:
    """Fetch 18+ catalog page from /api/adult (requires valid FILM4K_COOKIE)."""
    page_num = max(1, int(page or 1))
    status, data = await _get_json_with_retry(
        "/api/adult",
        params={"page": page_num},
        include_cookie=True,
        retries=2,
    )
    if status != 200 or not isinstance(data, dict):
        return {"list": [], "page": page_num, "total": 0, "more": False, "status": status}
    items = data.get("list") or data.get("items") or []
    return {
        "list": list(items),
        "page": int(data.get("page") or page_num),
        "total": int(data.get("total") or len(items)),
        "more": bool(data.get("more")),
        "status": 200,
    }


async def fetch_vod_genres(use_cache: bool = True) -> List[Dict[str, Any]]:
    cache_key = "genres"
    if use_cache:
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached

    status, data = await _get_json_with_retry("/api/genres", retries=2)
    genres: List[Dict[str, Any]] = []
    if status == 200 and isinstance(data, dict):
        raw = data.get("genres") or []
        if isinstance(raw, list):
            genres = [g for g in raw if isinstance(g, dict) and g.get("name")]

    if genres and use_cache:
        _cache_set(cache_key, genres, GENRES_CACHE_TTL)
    return genres


async def fetch_vod_suggest(query: str) -> List[Dict[str, Any]]:
    clean = (query or "").strip()
    if not clean:
        return []
    status, data = await _get_json_with_retry("/api/search/suggest", params={"q": clean}, retries=2)
    if status == 200 and isinstance(data, dict):
        return list(data.get("list") or [])
    return []


async def fetch_vod_watch(slug: str, use_cache: bool = True) -> Optional[Dict[str, Any]]:
    clean_slug = extract_slug_from_input(slug)
    if not clean_slug:
        return None
    cache_key = f"watch:{clean_slug}"
    if use_cache:
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached

    enc = urllib.parse.quote(clean_slug, safe="")
    status, data = await _get_json_with_retry(f"/api/watch/{enc}", retries=3)
    if status == 200 and isinstance(data, dict) and data.get("movie"):
        if use_cache:
            _cache_set(cache_key, data, WATCH_CACHE_TTL)
        return data
    return None


def build_title_links(watch_data: Dict[str, Any], proxy_base: str = "") -> Dict[str, Any]:
    """Normalize a /api/watch/{slug} payload into metadata + flat list of video links."""
    movie = watch_data.get("movie") or {}
    slug = str(movie.get("slug") or "").strip()
    title_vi = pick_locale_value(movie.get("title"), "vi")
    title_en = pick_locale_value(movie.get("title"), "en")
    title = title_vi or title_en or slug
    media_type = normalize_media_type(movie.get("mediaType")) or ("tv" if watch_data.get("episodes") else "movie")
    year = movie.get("year")
    score = movie.get("score")
    max_res = str(movie.get("maxRes") or (f"{movie.get('maxHeight')}p" if movie.get("maxHeight") else ""))
    vi_dub = bool(movie.get("viDub"))
    vi_subs = bool(movie.get("viSubs"))
    genres = _genres_list(movie.get("genres"), "vi")
    poster = pick_locale_value(movie.get("poster"), "vi")
    backdrop = str(movie.get("backdrop") or "")
    overview = pick_locale_value(movie.get("overview"), "vi")
    tmdb_id = movie.get("tmdbId")
    okru_id = str(movie.get("okruId") or "")
    country = pick_locale_value(movie.get("country"), "vi")

    videos: List[Dict[str, Any]] = []
    episodes = watch_data.get("episodes") or []

    if episodes:
        for ep in episodes:
            season = ep.get("season")
            episode = ep.get("episode")
            ep_title = str(ep.get("title") or "").strip()
            ep_sources = ep.get("sources") or []
            for idx, src in enumerate(ep_sources):
                raw_rel = str((src or {}).get("url") or "").strip()
                if not raw_rel:
                    continue
                raw_url = _abs_film4k_url(raw_rel)
                server_label = str((src or {}).get("label") or f"Server {idx + 1}")
                item = {
                    "slug": slug,
                    "title": title,
                    "title_en": title_en,
                    "media_type": media_type,
                    "year": year,
                    "max_res": max_res,
                    "vi_dub": vi_dub,
                    "vi_subs": vi_subs,
                    "genres": genres,
                    "poster": poster,
                    "season": season,
                    "episode": episode,
                    "episode_title": ep_title,
                    "server": server_label,
                    "server_index": idx,
                    "raw_url": raw_url,
                }
                videos.append(_attach_dynamic_urls(item, proxy_base))
    else:
        sources = list(watch_data.get("sources") or [])
        if not sources and movie.get("hlsUrl"):
            sources = [{"kind": "other", "url": movie["hlsUrl"], "label": "Server 1"}]
        for idx, src in enumerate(sources):
            raw_rel = str((src or {}).get("url") or "").strip()
            if not raw_rel:
                continue
            raw_url = _abs_film4k_url(raw_rel)
            server_label = str((src or {}).get("label") or f"Server {idx + 1}")
            item = {
                "slug": slug,
                "title": title,
                "title_en": title_en,
                "media_type": media_type,
                "year": year,
                "max_res": max_res,
                "vi_dub": vi_dub,
                "vi_subs": vi_subs,
                "genres": genres,
                "poster": poster,
                "season": None,
                "episode": None,
                "episode_title": "",
                "server": server_label,
                "server_index": idx,
                "raw_url": raw_url,
            }
            videos.append(_attach_dynamic_urls(item, proxy_base))

    return {
        "slug": slug,
        "title": title,
        "title_en": title_en,
        "media_type": media_type,
        "year": year,
        "score": score,
        "max_res": max_res,
        "vi_dub": vi_dub,
        "vi_subs": vi_subs,
        "genres": genres,
        "country": country,
        "poster": poster,
        "backdrop": backdrop,
        "overview": overview,
        "tmdb_id": tmdb_id,
        "okru_id": okru_id,
        "episode_count": len(episodes),
        "video_count": len(videos),
        "videos": videos,
    }


# ------------------------------------------------------------------
# Export Helpers
# ------------------------------------------------------------------
def _select_export_url(video: Dict[str, Any], proxy_base: str, mode: str) -> str:
    m = (mode or "playable").strip().lower()
    if m == "raw":
        return str(video.get("raw_url") or "")
    v = _attach_dynamic_urls(video, proxy_base) if proxy_base else video
    if m == "permalink":
        return str(v.get("permalink_url") or v.get("raw_url") or "")
    return str(v.get("playable_url") or v.get("raw_url") or "")


def _format_video_label(video: Dict[str, Any]) -> str:
    title = video.get("title") or video.get("slug") or "Untitled"
    year = video.get("year")
    label = f"{title} ({year})" if year else title
    if video.get("season") is not None and video.get("episode") is not None:
        s = int(video["season"])
        e = int(video["episode"])
        ep_t = video.get("episode_title") or ""
        label += f" - S{s:02d}E{e:02d}"
        if ep_t:
            label += f" {ep_t}"
    server = video.get("server") or ""
    if server and server != "Server 1":
        label += f" [{server}]"
    max_res = video.get("max_res") or ""
    if max_res:
        label += f" [{max_res}]"
    return label.replace("\n", " ").replace("\r", " ")


def export_m3u(titles: List[Dict[str, Any]], proxy_base: str = "", mode: str = "permalink") -> str:
    lines = [
        "#EXTM3U",
        "#PLAYLIST:Film4k.pl All Videos",
    ]
    for t in titles:
        videos = t.get("videos") or []
        group = "Phim Bộ (Series)" if t.get("media_type") == "tv" else "Phim Lẻ (Movie)"
        if t.get("genres"):
            group = f"{group} - {t['genres'][0]}"
        for v in videos:
            url = _select_export_url(v, proxy_base, mode)
            if not url:
                continue
            label = _format_video_label(v).replace('"', "'")
            logo = str(v.get("poster") or t.get("poster") or "")
            tvg_id = str(v.get("slug") or "")
            if v.get("season") is not None and v.get("episode") is not None:
                tvg_id += f"_s{int(v['season']):02d}e{int(v['episode']):02d}"
            lines.append(
                f'#EXTINF:-1 tvg-id="{tvg_id}" tvg-name="{label}" tvg-logo="{logo}" group-title="{group}",{label}'
            )
            lines.append(url)
    return "\n".join(lines) + "\n"


def export_txt(
    titles: List[Dict[str, Any]],
    proxy_base: str = "",
    mode: str = "playable",
    with_title: bool = False,
) -> str:
    lines: List[str] = []
    for t in titles:
        for v in t.get("videos") or []:
            url = _select_export_url(v, proxy_base, mode)
            if not url:
                continue
            if with_title:
                lines.append(f"{_format_video_label(v)}\t{url}")
            else:
                lines.append(url)
    return "\n".join(lines) + ("\n" if lines else "")


def export_ndjson(titles: List[Dict[str, Any]], proxy_base: str = "") -> str:
    lines: List[str] = []
    for t in titles:
        for v in t.get("videos") or []:
            item = _attach_dynamic_urls(v, proxy_base) if proxy_base else v
            lines.append(json.dumps(item, ensure_ascii=False))
    return "\n".join(lines) + ("\n" if lines else "")


def export_json_payload(titles: List[Dict[str, Any]], proxy_base: str = "") -> Dict[str, Any]:
    out_titles: List[Dict[str, Any]] = []
    total_videos = 0
    for t in titles:
        videos = [_attach_dynamic_urls(v, proxy_base) if proxy_base else v for v in (t.get("videos") or [])]
        total_videos += len(videos)
        t_copy = dict(t)
        t_copy["videos"] = videos
        t_copy["video_count"] = len(videos)
        out_titles.append(t_copy)
    return {
        "source": get_film4k_vod_base_url(),
        "total_titles": len(out_titles),
        "total_videos": total_videos,
        "generated_at": int(time.time()),
        "titles": out_titles,
    }


# ------------------------------------------------------------------
# Authenticated Session, Quota & Download Link Extraction
# ------------------------------------------------------------------
_CAM_RE = re.compile(
    r"\b(?:(?:19|20)\d{2}[._\- ]+(?:ts|tc|cam|hdts|hdcam|hdtc|camrip)\b|(?:ts|tc|cam|hdts|hdcam|hdtc|camrip)[._\- ]*\d{3,4}p\b)",
    re.IGNORECASE,
)
_RES_RE = re.compile(r"(\d{3,4}p)", re.IGNORECASE)


def normalize_film4k_cookie(raw: str) -> str:
    """Normalize a raw Film4k session cookie string (`session=...`)."""
    val = (raw or "").strip()
    if not val:
        return ""
    if val.lower().startswith("cookie:"):
        val = val[7:].strip()
    if "=" not in val:
        val = f"session={val}"
    return val


def _get_effective_cookie(cookie_override: str = "") -> str:
    if cookie_override and cookie_override.strip():
        return normalize_film4k_cookie(cookie_override)
    raw = (getattr(Config, "FILM4K_COOKIE", "") or os.getenv("FILM4K_COOKIE", "")).strip()
    return normalize_film4k_cookie(raw)


def _fallback_update_env_file(updates: Dict[str, str]) -> None:
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        env_path = Path(".env")
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines(keepends=True) if env_path.exists() else []
        updated_keys = set()
        new_lines: List[str] = []
        for line in lines:
            stripped = line.strip()
            matched_key = None
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k = stripped.split("=", 1)[0].strip()
                if k in updates:
                    matched_key = k
            if matched_key is not None:
                new_lines.append(f"{matched_key}={updates[matched_key]}\n")
                updated_keys.add(matched_key)
            else:
                new_lines.append(line)
        for k, v in updates.items():
            if k not in updated_keys:
                if new_lines and not new_lines[-1].endswith("\n"):
                    new_lines.append("\n")
                new_lines.append(f"{k}={v}\n")
        env_path.write_text("".join(new_lines), encoding="utf-8")
    except Exception as exc:
        logger.warning("Failed to persist FILM4K_COOKIE to .env: %s", exc)


def save_film4k_cookie(raw_cookie: str) -> str:
    """Normalize, activate in Config, clear VOD cache, and persist FILM4K_COOKIE to .env."""
    normalized = normalize_film4k_cookie(raw_cookie)
    Config.FILM4K_COOKIE = normalized
    os.environ["FILM4K_COOKIE"] = normalized
    clear_vod_cache()
    try:
        from dashboard_router import update_env_file

        update_env_file({"FILM4K_COOKIE": normalized})
    except Exception:
        _fallback_update_env_file({"FILM4K_COOKIE": normalized})
    return normalized


def _extract_session_cookie_from_response(resp: httpx.Response) -> str:
    """Extract `session=...` cookie value from httpx Response cookies or Set-Cookie headers."""
    sess = resp.cookies.get("session")
    if sess:
        return f"session={sess.strip()}"
    for header in resp.headers.get_list("set-cookie"):
        match = re.search(r"(?:^|;\s*|,\s*)session=([^;,\s]+)", header)
        if match:
            return f"session={match.group(1).strip()}"
    return ""


def _auth_headers(cookie_override: str = "", json_body: bool = False) -> Dict[str, str]:
    base = get_film4k_vod_base_url()
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": f"{base}/",
        "Origin": base,
    }
    cookie = _get_effective_cookie(cookie_override)
    if cookie:
        headers["Cookie"] = cookie
    if json_body:
        headers["Content-Type"] = "application/json"
    return headers


def _format_file_size(size_val: Any) -> str:
    if size_val is None:
        return ""
    if isinstance(size_val, str):
        s = size_val.strip()
        if not s:
            return ""
        try:
            num = float(s)
        except ValueError:
            return s
    else:
        try:
            num = float(size_val)
        except (TypeError, ValueError):
            return ""
    if num <= 0:
        return ""
    if num >= 1e9:
        return f"{num / 1e9:.2f} GB"
    if num >= 1e6:
        return f"{num / 1e6:.0f} MB"
    if num >= 1e3:
        return f"{num / 1e3:.0f} KB"
    return f"{int(num)} B"


def _extract_resolution(name: str) -> Tuple[str, bool]:
    text = name or ""
    is_cam = bool(_CAM_RE.search(text))
    m = _RES_RE.search(text)
    res_num = m.group(1) if m else ""
    if is_cam:
        return (f"CAM {res_num}" if res_num else "CAM"), True
    return res_num, False


def _extract_download_entries(obj: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw_list = obj.get("downloads")
    if isinstance(raw_list, list) and raw_list:
        return [d for d in raw_list if isinstance(d, dict)]
    single = obj.get("download")
    if isinstance(single, dict):
        return [single]
    return []


async def fetch_vod_auth_status(cookie_override: str = "") -> Dict[str, Any]:
    """Check current Film4k.pl login state and download quota (never exposes raw cookie)."""
    base = get_film4k_vod_base_url()
    headers = _auth_headers(cookie_override=cookie_override)
    client = get_vod_client()
    user: Optional[Dict[str, Any]] = None
    quota: Optional[Dict[str, Any]] = None
    try:
        r = await client.get(f"{base}/api/auth/me", headers=headers)
        if r.status_code == 200:
            data = r.json() if r.content else {}
            raw_user = data.get("user")
            if isinstance(raw_user, dict):
                user = {
                    "email": raw_user.get("email"),
                    "name": raw_user.get("name"),
                    "admin": bool(raw_user.get("admin")),
                    "premium": bool(raw_user.get("premium")),
                    "noAds": bool(raw_user.get("noAds")),
                    "directDownloads": bool(raw_user.get("directDownloads")),
                }
    except Exception as exc:
        logger.warning("Film4k auth check failed: %s", exc)

    if user:
        try:
            rq = await client.get(f"{base}/api/download/quota", headers=headers)
            if rq.status_code == 200:
                qdata = rq.json() if rq.content else {}
                if isinstance(qdata, dict):
                    quota = qdata
        except Exception as exc:
            logger.warning("Film4k quota check failed: %s", exc)

    return {
        "signed_in": user is not None,
        "user": user,
        "quota": quota,
        "base_url": base,
    }


async def signin_film4k(email: str, password: str) -> Dict[str, Any]:
    """Sign in to Film4k.pl via email/password and persist returned session cookie."""
    clean_email = (email or "").strip()
    if not clean_email or not password:
        return {"ok": False, "status": 400, "error": "Vui lòng nhập email và mật khẩu."}

    base = get_film4k_vod_base_url()
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": f"{base}/",
        "Origin": base,
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=8.0), follow_redirects=True) as tmp:
            r = await tmp.post(
                f"{base}/api/auth/signin",
                headers=headers,
                json={"email": clean_email, "password": password},
            )
            body: Dict[str, Any] = {}
            try:
                body = r.json() if r.content else {}
            except Exception:
                body = {}
            if r.status_code != 200:
                err = str(body.get("error") or body.get("message") or f"HTTP {r.status_code}")
                return {"ok": False, "status": r.status_code, "error": err}
            sess_cookie = _extract_session_cookie_from_response(r)
            if not sess_cookie:
                return {"ok": False, "status": 500, "error": "Không nhận được session cookie từ Film4k.pl."}
    except Exception as exc:
        logger.warning("Film4k signin request failed: %s", exc)
        return {"ok": False, "status": 502, "error": f"Lỗi kết nối tới {base}: {exc}"}

    save_film4k_cookie(sess_cookie)
    status = await fetch_vod_auth_status(cookie_override=sess_cookie)
    return {"ok": True, **status}


async def request_film4k_device_code() -> Dict[str, Any]:
    """Request a 6-char device pairing code for https://film4k.pl/pair."""
    base = get_film4k_vod_base_url()
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": f"{base}/",
        "Origin": base,
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=8.0), follow_redirects=True) as tmp:
            r = await tmp.post(f"{base}/api/auth/device/code", headers=headers, json={})
            body = r.json() if r.content else {}
            if r.status_code != 200 or not isinstance(body, dict) or not body.get("code"):
                err = str((body or {}).get("error") or f"HTTP {r.status_code}")
                return {"ok": False, "status": r.status_code, "error": err}
            return {
                "ok": True,
                "code": str(body["code"]).strip(),
                "expires_in": int(body.get("expiresIn") or 300),
                "pair_url": f"{base}/pair",
            }
    except Exception as exc:
        logger.warning("Film4k device code request failed: %s", exc)
        return {"ok": False, "status": 502, "error": f"Lỗi kết nối tới {base}: {exc}"}


async def poll_film4k_device_code(code: str) -> Dict[str, Any]:
    """Poll Film4k.pl device pairing code; saves session cookie once paired."""
    clean_code = (code or "").strip().upper()
    if not clean_code:
        return {"ok": False, "status": 400, "error": "Thiếu mã ghép đôi."}

    base = get_film4k_vod_base_url()
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": f"{base}/",
        "Origin": base,
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=8.0), follow_redirects=True) as tmp:
            r = await tmp.post(
                f"{base}/api/auth/device/poll",
                headers=headers,
                json={"code": clean_code},
            )
            body: Dict[str, Any] = {}
            try:
                body = r.json() if r.content else {}
            except Exception:
                body = {}
            if r.status_code == 404 or body.get("error") == "expired":
                return {"ok": False, "expired": True, "status": r.status_code, "error": "Mã đã hết hạn"}
            if r.status_code != 200:
                return {"ok": False, "status": r.status_code, "error": str(body.get("error") or f"HTTP {r.status_code}")}
            if body.get("ok"):
                sess_cookie = _extract_session_cookie_from_response(r)
                if not sess_cookie:
                    return {"ok": False, "status": 500, "error": "Ghép đôi thành công nhưng không nhận được session cookie."}
                save_film4k_cookie(sess_cookie)
                status = await fetch_vod_auth_status(cookie_override=sess_cookie)
                return {"ok": True, "paired": True, **status}
            return {"ok": True, "paired": False, "pending": True}
    except Exception as exc:
        logger.warning("Film4k device poll failed: %s", exc)
        return {"ok": False, "status": 502, "error": f"Lỗi kết nối tới {base}: {exc}"}


async def fetch_vod_title(slug: str, cookie_override: str = "") -> Optional[Dict[str, Any]]:
    """Fetch /api/title/{slug} with cookie so authenticated download entries are included."""
    clean_slug = extract_slug_from_input(slug)
    if not clean_slug:
        return None
    base = get_film4k_vod_base_url()
    enc = urllib.parse.quote(clean_slug, safe="")
    client = get_vod_client()
    headers = _auth_headers(cookie_override=cookie_override)
    for attempt in range(3):
        try:
            r = await client.get(f"{base}/api/title/{enc}", headers=headers)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("movie"):
                    return data
                return None
            if r.status_code in (401, 403, 404):
                return None
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                await asyncio.sleep(0.5 * (2 ** attempt))
                continue
            return None
        except Exception as exc:
            if attempt < 2:
                await asyncio.sleep(0.5 * (2 ** attempt))
                continue
            logger.warning("Film4k /api/title/%s failed: %s", clean_slug, exc)
            return None
    return None


def build_title_downloads(title_data: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize a /api/title/{slug} payload into downloadable file entries."""
    movie = title_data.get("movie") or {}
    slug = str(movie.get("slug") or "").strip()
    title_vi = pick_locale_value(movie.get("title"), "vi")
    title_en = pick_locale_value(movie.get("title"), "en")
    title = title_vi or title_en or slug
    episodes = title_data.get("episodes") or []
    media_type = normalize_media_type(movie.get("mediaType")) or ("tv" if episodes else "movie")
    year = movie.get("year")
    poster = pick_locale_value(movie.get("poster"), "vi")
    signed_in = bool(title_data.get("signedIn"))
    is_admin = bool(title_data.get("admin"))

    files: List[Dict[str, Any]] = []

    for idx, dl in enumerate(_extract_download_entries(movie)):
        name = str(dl.get("name") or "").strip()
        size_bytes = dl.get("size")
        res, is_cam = _extract_resolution(name)
        direct_url = str(dl.get("url") or "").strip() or None
        files.append({
            "id": f"movie-{idx}",
            "slug": slug,
            "index": idx,
            "name": name,
            "size_bytes": size_bytes,
            "size_text": _format_file_size(size_bytes),
            "resolution": res,
            "is_cam": is_cam,
            "season": None,
            "episode": None,
            "episode_title": "",
            "direct_url": direct_url,
        })

    for ep in episodes:
        if not isinstance(ep, dict):
            continue
        season = ep.get("season")
        episode = ep.get("episode")
        ep_title = str(ep.get("title") or "").strip()
        for idx, dl in enumerate(_extract_download_entries(ep)):
            name = str(dl.get("name") or "").strip()
            size_bytes = dl.get("size")
            res, is_cam = _extract_resolution(name)
            direct_url = str(dl.get("url") or "").strip() or None
            files.append({
                "id": f"s{season}e{episode}-{idx}",
                "slug": slug,
                "index": idx,
                "name": name,
                "size_bytes": size_bytes,
                "size_text": _format_file_size(size_bytes),
                "resolution": res,
                "is_cam": is_cam,
                "season": season,
                "episode": episode,
                "episode_title": ep_title,
                "direct_url": direct_url,
            })

    return {
        "slug": slug,
        "title": title,
        "title_en": title_en,
        "media_type": media_type,
        "year": year,
        "poster": poster,
        "signed_in": signed_in,
        "is_admin": is_admin,
        "file_count": len(files),
        "files": files,
    }


async def request_film4k_download_link(
    slug: str,
    index: int = 0,
    name: str = "",
    season: Optional[int] = None,
    episode: Optional[int] = None,
    cookie_override: str = "",
) -> Dict[str, Any]:
    """Call POST /api/download/link on Film4k.pl (never bypasses ad gate)."""
    clean_slug = extract_slug_from_input(slug)
    if not clean_slug:
        return {"ok": False, "status": 400, "error": "Thiếu slug hoặc URL phim.", "quota": None}

    payload: Dict[str, Any] = {
        "slug": clean_slug,
        "index": max(0, int(index or 0)),
    }
    if season is not None:
        payload["season"] = int(season)
    if episode is not None:
        payload["episode"] = int(episode)
    clean_name = (name or "").strip()
    if clean_name:
        payload["name"] = clean_name

    base = get_film4k_vod_base_url()
    client = get_vod_client()
    headers = _auth_headers(cookie_override=cookie_override, json_body=True)
    try:
        r = await client.post(f"{base}/api/download/link", headers=headers, json=payload)
        body: Dict[str, Any] = {}
        try:
            parsed = r.json() if r.content else {}
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            body = {}

        if r.status_code != 200:
            err = str(body.get("error") or body.get("message") or f"HTTP {r.status_code}")
            return {
                "ok": False,
                "status": r.status_code,
                "error": err,
                "quota": body.get("quota"),
            }

        dl_url = str(body.get("url") or "").strip()
        is_direct = bool(body.get("direct", True))
        gate_token = str(body.get("gateToken") or "").strip()
        quota = body.get("quota")

        if dl_url:
            return {
                "ok": True,
                "url": dl_url,
                "direct": is_direct,
                "gate_token": gate_token,
                "gate_url": "",
                "quota": quota,
            }
        if gate_token:
            return {
                "ok": True,
                "url": "",
                "direct": False,
                "gate_token": gate_token,
                "gate_url": f"{base}/download/go?token={urllib.parse.quote(gate_token, safe='')}",
                "quota": quota,
                "note": "Tài khoản cần mở trang gate trên trình duyệt để nhận link tải.",
            }
        return {
            "ok": False,
            "status": 200,
            "error": "Film4k.pl không trả về link tải hoặc mã gate.",
            "quota": quota,
        }
    except Exception as exc:
        logger.warning("Film4k /api/download/link failed for %s: %s", clean_slug, exc)
        return {"ok": False, "status": 502, "error": f"Lỗi kết nối tới {base}: {exc}", "quota": None}


# ------------------------------------------------------------------
# Full-Site Crawl Manager
# ------------------------------------------------------------------
class Film4kCrawlManager:
    """Manages background listing + resolving of all Film4k.pl VOD video links."""

    def __init__(self, output_path: Path = CRAWL_OUTPUT_PATH) -> None:
        self.output_path = Path(output_path)
        self._task: Optional[asyncio.Task[None]] = None
        self._cancel_requested = False
        self._loaded = False

        self.state: str = "idle"  # idle | listing | resolving | completed | cancelled | error
        self.phase_message: str = ""
        self.error: str = ""
        self.started_at: float = 0.0
        self.finished_at: float = 0.0

        self.current_page: int = 0
        self.total_listed: int = 0
        self.total_reported: int = 0
        self.resolved_titles: int = 0
        self.failed_titles: int = 0
        self.total_videos: int = 0
        self.params: Dict[str, Any] = {}

        self.titles: List[Dict[str, Any]] = []
        self._titles_by_slug: Dict[str, Dict[str, Any]] = {}

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.output_path.exists():
            return
        try:
            with self.output_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            loaded_titles = data.get("titles") or []
            if isinstance(loaded_titles, list):
                self.titles = loaded_titles
                self._titles_by_slug = {
                    t["slug"]: t for t in loaded_titles if isinstance(t, dict) and t.get("slug")
                }
                self.resolved_titles = len(self.titles)
                self.total_videos = sum(len(t.get("videos") or []) for t in self.titles)
                self.total_listed = len(self.titles)
                if self.state == "idle" and self.titles:
                    self.phase_message = f"Loaded {self.resolved_titles} titles ({self.total_videos} videos) from disk cache."
        except Exception as exc:
            logger.warning("Failed to load Film4k crawl cache %s: %s", self.output_path, exc)

    def _save_checkpoint(self) -> None:
        try:
            self.output_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "source": get_film4k_vod_base_url(),
                "total_titles": len(self.titles),
                "total_videos": self.total_videos,
                "saved_at": int(time.time()),
                "state": self.state,
                "params": self.params,
                "titles": self.titles,
            }
            tmp = self.output_path.with_suffix(".json.tmp")
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            tmp.replace(self.output_path)
        except Exception as exc:
            logger.warning("Failed to save Film4k crawl checkpoint: %s", exc)

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(
        self,
        media_type: str = "all",
        genre: str = "",
        query: str = "",
        page_from: int = 1,
        page_to: int = 0,
        max_titles: int = 0,
        concurrency: int = 8,
        include_adult: bool = False,
        proxy_base: str = "",
    ) -> Dict[str, Any]:
        self._ensure_loaded()
        if self.is_running():
            return {"started": False, "reason": "already_running", "status": self.get_status()}

        self._cancel_requested = False
        self.error = ""
        self.state = "listing"
        self.phase_message = "Đang quét danh sách phim từ Film4k.pl..."
        self.started_at = time.time()
        self.finished_at = 0.0
        self.current_page = 0
        self.total_listed = 0
        self.total_reported = 0
        self.resolved_titles = 0
        self.failed_titles = 0
        self.total_videos = 0
        self.titles = []
        self._titles_by_slug = {}

        norm_type = normalize_media_type(media_type)
        clean_conc = max(1, min(int(concurrency or 8), 16))
        clean_page_from = max(1, int(page_from or 1))
        clean_page_to = max(0, int(page_to or 0))
        clean_max = max(0, int(max_titles or 0))

        self.params = {
            "media_type": norm_type or "all",
            "genre": (genre or "").strip(),
            "query": (query or "").strip(),
            "page_from": clean_page_from,
            "page_to": clean_page_to,
            "max_titles": clean_max,
            "concurrency": clean_conc,
            "include_adult": bool(include_adult),
        }

        self._task = asyncio.create_task(self._run(proxy_base=proxy_base))
        return {"started": True, "status": self.get_status()}

    async def stop(self) -> Dict[str, Any]:
        self._cancel_requested = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if self.state in ("listing", "resolving"):
            self.state = "cancelled"
            self.finished_at = time.time()
            self.phase_message = f"Đã dừng. Đã lưu {self.resolved_titles} phim ({self.total_videos} video)."
            self._save_checkpoint()
        return self.get_status()

    async def wait_done(self) -> Dict[str, Any]:
        if self._task:
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        return self.get_status()

    async def _run(self, proxy_base: str = "") -> None:
        p = self.params
        norm_type = None if p["media_type"] == "all" else p["media_type"]
        genre = p["genre"]
        query = p["query"]
        page_from = p["page_from"]
        page_to = p["page_to"]
        max_titles = p["max_titles"]
        concurrency = p["concurrency"]
        include_adult = p["include_adult"]

        slugs_seen: set[str] = set()
        slug_queue: List[str] = []

        try:
            # Phase 1: Listing
            page = page_from
            while not self._cancel_requested:
                if page_to > 0 and page > page_to:
                    break
                if max_titles > 0 and len(slug_queue) >= max_titles:
                    break

                self.current_page = page
                self.phase_message = f"Đang lấy danh sách trang {page} ({len(slug_queue)} phim)..."
                data = await fetch_vod_home(
                    page=page,
                    media_type=norm_type,
                    genre=genre,
                    query=query,
                    use_cache=False,
                )
                if data.get("status") != 200:
                    if page == page_from:
                        logger.warning("Film4k listing page %d returned status %s", page, data.get("status"))
                    break

                if data.get("total"):
                    self.total_reported = int(data["total"])

                items = data.get("list") or []
                if not items and not data.get("more"):
                    break

                for it in items:
                    slug = str((it or {}).get("slug") or "").strip()
                    if not slug or slug in slugs_seen:
                        continue
                    slugs_seen.add(slug)
                    slug_queue.append(slug)
                    if max_titles > 0 and len(slug_queue) >= max_titles:
                        break

                self.total_listed = len(slug_queue)
                if not data.get("more"):
                    break
                page += 1

            # Optional 18+ listing (requires FILM4K_COOKIE)
            if include_adult and not self._cancel_requested and (max_titles == 0 or len(slug_queue) < max_titles):
                apage = 1
                while not self._cancel_requested:
                    if max_titles > 0 and len(slug_queue) >= max_titles:
                        break
                    self.phase_message = f"Đang lấy danh sách 18+ trang {apage}..."
                    adata = await fetch_vod_adult(page=apage)
                    if adata.get("status") != 200:
                        logger.info("Film4k adult catalog skipped (status %s).", adata.get("status"))
                        break
                    aitems = adata.get("list") or []
                    if not aitems:
                        break
                    for it in aitems:
                        slug = str((it or {}).get("slug") or "").strip()
                        if not slug or slug in slugs_seen:
                            continue
                        slugs_seen.add(slug)
                        slug_queue.append(slug)
                        if max_titles > 0 and len(slug_queue) >= max_titles:
                            break
                    self.total_listed = len(slug_queue)
                    if not adata.get("more"):
                        break
                    apage += 1

            if self._cancel_requested:
                self.state = "cancelled"
                self.finished_at = time.time()
                self._save_checkpoint()
                return

            # Phase 2: Resolving /api/watch/{slug}
            self.state = "resolving"
            self.total_listed = len(slug_queue)
            self.phase_message = f"Đang bóc tách link video cho {len(slug_queue)} phim..."
            sem = asyncio.Semaphore(concurrency)
            lock = asyncio.Lock()

            async def _worker(slug: str) -> None:
                if self._cancel_requested:
                    return
                async with sem:
                    if self._cancel_requested:
                        return
                    watch = await fetch_vod_watch(slug, use_cache=False)
                    async with lock:
                        if watch:
                            built = build_title_links(watch, proxy_base=proxy_base)
                            # Store without stale host-specific proxy URLs; regenerate on read/export
                            clean_videos = []
                            for v in built["videos"]:
                                cv = dict(v)
                                cv.pop("playable_url", None)
                                cv.pop("permalink_url", None)
                                clean_videos.append(cv)
                            built["videos"] = clean_videos
                            self.titles.append(built)
                            self._titles_by_slug[built["slug"]] = built
                            self.resolved_titles += 1
                            self.total_videos += len(clean_videos)
                        else:
                            self.failed_titles += 1

                        done = self.resolved_titles + self.failed_titles
                        self.phase_message = (
                            f"Đang bóc tách: {done}/{self.total_listed} phim "
                            f"({self.total_videos} video)"
                        )
                        if self.resolved_titles > 0 and self.resolved_titles % 50 == 0:
                            self._save_checkpoint()

            tasks = [asyncio.create_task(_worker(s)) for s in slug_queue]
            try:
                await asyncio.gather(*tasks)
            except asyncio.CancelledError:
                for tk in tasks:
                    tk.cancel()
                raise

            self.state = "cancelled" if self._cancel_requested else "completed"
            self.finished_at = time.time()
            self.phase_message = (
                f"Hoàn tất: {self.resolved_titles}/{self.total_listed} phim, "
                f"{self.total_videos} link video (lỗi: {self.failed_titles})."
            )
            self._save_checkpoint()
        except asyncio.CancelledError:
            self.state = "cancelled"
            self.finished_at = time.time()
            self.phase_message = f"Đã dừng. Đã lưu {self.resolved_titles} phim ({self.total_videos} video)."
            self._save_checkpoint()
            raise
        except Exception as exc:
            logger.exception("Film4k crawl failed")
            self.state = "error"
            self.error = str(exc)
            self.finished_at = time.time()
            self.phase_message = f"Lỗi: {exc}"
            self._save_checkpoint()

    def get_status(self) -> Dict[str, Any]:
        self._ensure_loaded()
        elapsed = 0.0
        if self.started_at > 0:
            end = self.finished_at if self.finished_at > 0 else time.time()
            elapsed = round(max(0.0, end - self.started_at), 1)
        return {
            "state": self.state,
            "running": self.is_running(),
            "phase_message": self.phase_message,
            "error": self.error,
            "current_page": self.current_page,
            "total_listed": self.total_listed,
            "total_reported": self.total_reported,
            "resolved_titles": self.resolved_titles,
            "failed_titles": self.failed_titles,
            "total_videos": self.total_videos,
            "elapsed_sec": elapsed,
            "params": self.params,
            "cache_file": str(self.output_path),
        }

    def get_results(
        self,
        offset: int = 0,
        limit: int = 100,
        query: str = "",
        media_type: str = "",
        proxy_base: str = "",
    ) -> Dict[str, Any]:
        self._ensure_loaded()
        q = (query or "").strip().lower()
        norm_type = normalize_media_type(media_type)

        matched_videos: List[Dict[str, Any]] = []
        matched_titles = 0
        for t in self.titles:
            if norm_type and normalize_media_type(t.get("media_type")) != norm_type:
                continue
            if q:
                hay = " ".join([
                    str(t.get("title") or ""),
                    str(t.get("title_en") or ""),
                    str(t.get("slug") or ""),
                    " ".join(t.get("genres") or []),
                ]).lower()
                if q not in hay:
                    continue
            matched_titles += 1
            for v in t.get("videos") or []:
                matched_videos.append(v)

        total = len(matched_videos)
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 100), 1000))
        page_slice = matched_videos[off : off + lim]
        items = [_attach_dynamic_urls(v, proxy_base) if proxy_base else dict(v) for v in page_slice]

        return {
            "total_titles": matched_titles,
            "total_videos": total,
            "offset": off,
            "limit": lim,
            "items": items,
        }


crawl_manager = Film4kCrawlManager()


# ------------------------------------------------------------------
# Standalone CLI
# ------------------------------------------------------------------
async def _cli_main(args: argparse.Namespace) -> int:
    proxy_base = (args.proxy_base or "").rstrip("/")
    formats = [f.strip().lower() for f in (args.format or "json").split(",") if f.strip()]
    out_prefix = Path(args.out) if args.out else None

    if args.slug and (args.downloads or args.resolve_downloads):
        slug = extract_slug_from_input(args.slug)
        if not slug:
            print(f"Invalid slug or URL: {args.slug}", file=sys.stderr)
            return 1
        title_data = await fetch_vod_title(slug, cookie_override=args.cookie)
        if not title_data:
            print(f"Title not found on {get_film4k_vod_base_url()}: {slug}", file=sys.stderr)
            return 1
        built_dl = build_title_downloads(title_data)
        auth_status = await fetch_vod_auth_status(cookie_override=args.cookie)
        built_dl["auth_signed_in"] = auth_status["signed_in"]
        built_dl["quota"] = auth_status["quota"]
        if args.resolve_downloads:
            for item in built_dl["files"]:
                res = await request_film4k_download_link(
                    slug=item["slug"],
                    index=item["index"],
                    name=item["name"],
                    season=item["season"],
                    episode=item["episode"],
                    cookie_override=args.cookie,
                )
                item["download_result"] = res
                if res.get("status") in (401, 429):
                    break
                await asyncio.sleep(0.4)
        print(json.dumps(built_dl, ensure_ascii=False, indent=2))
        return 0

    if args.slug:
        slug = extract_slug_from_input(args.slug)
        if not slug:
            print(f"Invalid slug or URL: {args.slug}", file=sys.stderr)
            return 1
        watch = await fetch_vod_watch(slug, use_cache=False)
        if not watch:
            print(f"Title not found on {get_film4k_vod_base_url()}: {slug}", file=sys.stderr)
            return 1
        built = build_title_links(watch, proxy_base=proxy_base)
        titles = [built]
        if out_prefix:
            _write_cli_outputs(titles, out_prefix, formats, proxy_base, args.mode, args.with_title)
        else:
            if "json" in formats:
                print(json.dumps(built, ensure_ascii=False, indent=2))
            if "m3u" in formats:
                print(export_m3u(titles, proxy_base=proxy_base, mode=args.mode))
            if "txt" in formats:
                print(export_txt(titles, proxy_base=proxy_base, mode=args.mode, with_title=args.with_title))
        return 0

    if args.all:
        mgr = Film4kCrawlManager(
            output_path=out_prefix.with_suffix(".json") if out_prefix else CRAWL_OUTPUT_PATH
        )
        await mgr.start(
            media_type=args.type,
            genre=args.genre,
            query=args.query,
            page_from=args.page_from,
            page_to=args.page_to,
            max_titles=args.max_titles,
            concurrency=args.concurrency,
            include_adult=args.include_adult,
            proxy_base=proxy_base,
        )
        status = await mgr.wait_done()
        print(json.dumps(status, ensure_ascii=False, indent=2), file=sys.stderr)
        prefix = out_prefix if out_prefix else CRAWL_OUTPUT_PATH.with_suffix("")
        _write_cli_outputs(mgr.titles, prefix, formats, proxy_base, args.mode, args.with_title)
        return 0

    print("Please pass --slug <url_or_slug> or --all", file=sys.stderr)
    return 1


def _write_cli_outputs(
    titles: List[Dict[str, Any]],
    out_prefix: Path,
    formats: List[str],
    proxy_base: str,
    mode: str,
    with_title: bool,
) -> None:
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    for fmt in formats:
        if fmt == "json":
            target = out_prefix.with_suffix(".json")
            target.write_text(
                json.dumps(export_json_payload(titles, proxy_base=proxy_base), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"Wrote {target}", file=sys.stderr)
        elif fmt == "ndjson":
            target = out_prefix.with_suffix(".ndjson")
            target.write_text(export_ndjson(titles, proxy_base=proxy_base), encoding="utf-8")
            print(f"Wrote {target}", file=sys.stderr)
        elif fmt == "m3u":
            target = out_prefix.with_suffix(".m3u")
            target.write_text(export_m3u(titles, proxy_base=proxy_base, mode=mode), encoding="utf-8")
            print(f"Wrote {target}", file=sys.stderr)
        elif fmt == "txt":
            target = out_prefix.with_suffix(".txt")
            target.write_text(
                export_txt(titles, proxy_base=proxy_base, mode=mode, with_title=with_title),
                encoding="utf-8",
            )
            print(f"Wrote {target}", file=sys.stderr)


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Extract video links from https://film4k.pl/")
    p.add_argument("--slug", default="", help="Single film4k.pl URL or slug")
    p.add_argument("--downloads", action="store_true", help="List downloadable files for --slug (needs login cookie)")
    p.add_argument(
        "--resolve-downloads",
        action="store_true",
        help="Resolve download links via /api/download/link for --slug (needs login cookie)",
    )
    p.add_argument("--cookie", default="", help="Optional Film4k session cookie override for CLI")
    p.add_argument("--all", action="store_true", help="Crawl entire catalog (or filtered range)")
    p.add_argument("--type", default="all", choices=["all", "movie", "tv"], help="Media type filter")
    p.add_argument("--genre", default="", help="Genre name filter (e.g. 'Phim Hành Động')")
    p.add_argument("--query", default="", help="Search keyword filter")
    p.add_argument("--page-from", type=int, default=1, help="Start page (1-indexed)")
    p.add_argument("--page-to", type=int, default=0, help="End page (0 = all pages)")
    p.add_argument("--max-titles", type=int, default=0, help="Limit total titles (0 = unlimited)")
    p.add_argument("--concurrency", type=int, default=8, help="Concurrent /api/watch requests (1-16)")
    p.add_argument("--include-adult", action="store_true", help="Include /api/adult (requires FILM4K_COOKIE)")
    p.add_argument(
        "--proxy-base",
        default="http://127.0.0.1:7860/film4k",
        help="Base URL of your running addon /film4k mount for playable proxy URLs",
    )
    p.add_argument("--format", default="json,m3u,txt", help="Comma-separated formats: json,ndjson,m3u,txt")
    p.add_argument(
        "--mode",
        default="playable",
        choices=["playable", "permalink", "raw"],
        help="URL type written into M3U/TXT exports",
    )
    p.add_argument("--with-title", action="store_true", help="Include title column in TXT export")
    p.add_argument("--out", default="", help="Output file path prefix (without extension)")
    return p


if __name__ == "__main__":
    parser = _build_arg_parser()
    parsed_args = parser.parse_args()
    raise SystemExit(asyncio.run(_cli_main(parsed_args)))

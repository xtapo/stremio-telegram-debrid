import asyncio
import json
import logging
import re
import shutil
import subprocess
import time
import unicodedata
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from config import Config
from film4k_vod import (
    DEFAULT_FILM4K_BASE_URL,
    PngStreamUnwrapper,
    build_title_downloads,
    build_title_links,
    crawl_manager,
    decode_proxy_url,
    export_json_payload,
    export_m3u,
    export_ndjson,
    export_txt,
    extract_slug_from_input,
    fetch_vod_auth_status,
    fetch_vod_genres,
    fetch_vod_home,
    fetch_vod_suggest,
    fetch_vod_title,
    fetch_vod_watch,
    get_film4k_vod_base_url,
    get_last_vod_status,
    get_vod_client,
    get_vod_headers,
    is_allowed_film4k_host,
    is_safe_public_url,
    make_proxy_url,
    normalize_film4k_cookie,
    normalize_media_type,
    pick_locale_value,
    poll_film4k_device_code,
    request_film4k_device_code,
    request_film4k_download_link,
    rewrite_m3u8,
    save_film4k_cookie,
    signin_film4k,
    verify_proxy_token,
)

logger = logging.getLogger(__name__)

film4k_router = APIRouter(prefix="", tags=["film4k"])

# ------------------------------------------------------------------
# Cache & Memory Management
# ------------------------------------------------------------------
_film4k_cache: Dict[str, Tuple[Any, float]] = {}
_channels_by_id: Dict[str, Dict[str, Any]] = {}
CHANNELS_CACHE_TTL = 3600   # 1 hour
EVENTS_CACHE_TTL = 180      # 3 minutes
STREAM_CACHE_TTL = 300      # 5 minutes for signed stream URLs (ensures fresh CDN tokens)


def convert_to_hls_url(url: str) -> str:
    """Convert CDN DASH (.mpd) stream URLs to native adaptive HLS (.m3u8) for smooth, lag-free playback."""
    if not url or not isinstance(url, str):
        return url
    if ".m3u8" in url:
        return url

    # Replacement rules for FPT / Film4k CDN
    replacements = [
        ("live247-dash-avc/index.mpd", "live247-hls-avc/index.m3u8"),
        ("live-dash-avc/index.mpd", "live-hls-avc/index.m3u8"),
        ("dash_avc/index.mpd", "hls_avc/index.m3u8"),
        ("stream.mpd", "master.m3u8"),
    ]
    for old, new in replacements:
        if old in url:
            return url.replace(old, new)
    return url

_film4k_client: Optional[httpx.AsyncClient] = None
_client_loop: Optional[asyncio.AbstractEventLoop] = None


def get_film4k_cookie() -> str:
    """Retrieve the current Film4k session cookie from Config or env."""
    cookie = getattr(Config, "FILM4K_COOKIE", "")
    if not cookie:
        cookie = (
            "session=eyJhbGciOiJIUzI1NiJ9.eyJlbWFpbCI6ImphbWlkMjA0QGdtYWlsLmNvbSIsIm5hbWUiOiJUaGkgVHJhbiIs"
            "ImltYWdlIjoiaHR0cHM6Ly9saDMuZ29vZ2xldXNlcmNvbnRlbnQuY29tL2EvQUNnOG9jSV9HWURzQ3JHaFV4WUN1NVRk"
            "NWxka3laRHUxcm5TSUJQVGU0dkJKZUFaalhWYW95aUc9czk2LWMiLCJzdWIiOiI2YTg4NDYyOGQ5MmQwNmI3OTRjNjQ2NzUi"
            "LCJpYXQiOjE3ODczMTU3NTIsImV4cCI6MTc4OTkwNzc1Mn0.nNwoSi3H9HwNkYCYVTj4PhS0IVKoAdus4racY3pOMBo"
        )
    return cookie.strip()


def get_film4k_base_url() -> str:
    raw = getattr(Config, "FILM4K_BASE_URL", DEFAULT_FILM4K_BASE_URL).strip()
    if not raw or "film4k.net" in raw.lower():
        return DEFAULT_FILM4K_BASE_URL
    return raw.rstrip("/")


def _get_film4k_proxy_base(request: Request, api_key: str = "") -> str:
    base_addon = getattr(Config, "ADDON_URL", "").rstrip("/")
    if not base_addon or base_addon.startswith("http://localhost") or base_addon.startswith("http://127.0.0.1"):
        scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or f"127.0.0.1:{Config.PORT}"
        base_addon = f"{scheme}://{host}"
    key_part = f"/{api_key}" if api_key else ""
    return f"{base_addon}{key_part}/film4k"


VOD_GENRE_OPTIONS = [
    "Tất cả",
    "Phim Chính Kịch",
    "Phim Hành Động",
    "Phim Phiêu Lưu",
    "Phim Giả Tượng",
    "Phim Khoa Học Viễn Tưởng",
    "Phim Hài",
    "Phim Kinh Dị",
    "Phim Hình Sự",
    "Phim Bí Ẩn",
    "Phim Lãng Mạn",
    "Phim Gia Đình",
    "Phim Hoạt Hình",
    "Phim Chiến Tranh",
    "Phim Lịch Sử",
    "Phim Tài Liệu",
    "Phim Gây Cấn",
    "Action & Adventure",
    "Sci-Fi & Fantasy",
    "Chương Trình Truyền Hình",
    "Kids",
]


def get_film4k_client() -> httpx.AsyncClient:
    global _film4k_client, _client_loop
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    if (
        _film4k_client is None
        or _film4k_client.is_closed
        or _client_loop != current_loop
        or (current_loop and current_loop.is_closed())
    ):
        _client_loop = current_loop
        _film4k_client = httpx.AsyncClient(
            timeout=httpx.Timeout(5.0, connect=2.5),
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=30, max_connections=60),
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Referer": f"{get_film4k_base_url()}/tv",
                "Origin": get_film4k_base_url(),
            },
        )
    return _film4k_client


# ------------------------------------------------------------------
# Channel Categorization & Genre Filters
# ------------------------------------------------------------------
GENRE_OPTIONS = [
    "Tất cả",
    "K+ Truyền Hình",
    "VTV",
    "HTV / HTVC",
    "Thể Thao",
    "Phim & Điện Ảnh",
    "Thiếu Nhi & Hoạt Hình",
    "Khoa Học & Khám Phá",
    "Tin Tức & Thời Sự",
    "Âm Nhạc & Giải Trí",
    "VTC",
    "Đài Địa Phương",
    "Kênh Quốc Tế & Tổng Hợp",
]


def normalize_text(text: str) -> str:
    """Normalize text for insensitive searching and diacritic removal."""
    if not text:
        return ""
    text = text.lower().strip()
    nfkd = unicodedata.normalize("NFD", text)
    stripped = "".join([c for c in nfkd if unicodedata.category(c) != "Mn"])
    return re.sub(r"[^a-z0-9]", "", stripped)


def categorize_channel(ch: Dict[str, Any]) -> str:
    name = (ch.get("name") or "").lower()
    ch_id = (ch.get("id") or "").lower()

    if any(k in name or k in ch_id for k in ["k+", "k-plus", "k plus"]):
        return "K+ Truyền Hình"
    if any(k in name or k in ch_id for k in ["vtv"]):
        return "VTV"
    if any(k in name or k in ch_id for k in ["htv", "htvc", "thuần việt", "phim hd"]):
        return "HTV / HTVC"
    if any(k in name or k in ch_id for k in ["vtc"]):
        return "VTC"
    if any(
        k in name or k in ch_id
        for k in [
            "sport", "thể thao", "football", "golf", "tennis", "nba", "uefa",
            "fifa", "fpt sport", "on sport", "red bull", "wwe"
        ]
    ):
        return "Thể Thao"
    if any(
        k in name or k in ch_id
        for k in [
            "hbo", "cinemax", "cinema", "phim", "movie", "hollywood", "action",
            "box", "warner", "axn", "galaxy", "kix", "dramas", "paramount"
        ]
    ):
        return "Phim & Điện Ảnh"
    if any(
        k in name or k in ch_id
        for k in [
            "cartoon", "disney", "anime", "kid", "thiếu nhi", "hoạt hình",
            "bibi", "dreamworks", "nick", "baby"
        ]
    ):
        return "Thiếu Nhi & Hoạt Hình"
    if any(
        k in name or k in ch_id
        for k in [
            "discovery", "nat geo", "national geographic", "animal", "khám phá",
            "history", "travel", "planet", "tlc", "food", "da vinci", "outdoor"
        ]
    ):
        return "Khoa Học & Khám Phá"
    if any(
        k in name or k in ch_id
        for k in [
            "cnn", "bbc", "news", "tin tức", "thời sự", "bloomberg", "nhk", "dw",
            "france 24", "cna", "tv5", "al jazeera", "arirang", "truyền hình quốc hội"
        ]
    ):
        return "Tin Tức & Thời Sự"
    if any(
        k in name or k in ch_id
        for k in ["music", "âm nhạc", "mnet", "mtv", "itv", "ca nhạc", "yan", "zing"]
    ):
        return "Âm Nhạc & Giải Trí"
    if any(
        k in name or k in ch_id
        for k in [
            "hà nội", "hanoitv", "thvl", "vĩnh long", "đà nẵng", "hải phòng",
            "cần thơ", "bình dương", "đồng nai", "quảng ninh", "huế", "ninh bình",
            "bình định", "thái nguyên", "khánh hòa", "tây ninh", "long an",
            "tiền giang", "bến tre", "an giang", "kiên giang", "cà mau",
            "bạc liêu", "sóc trăng", "trà vinh", "hậu giang", "vũng tàu",
            "lâm đồng", "đắk lắk", "gia lai", "kon tum", "đắk nông",
            "bình phước", "bình thuận", "ninh thuận", "phú yên", "quảng ngãi",
            "quảng nam", "quảng trị", "quảng bình", "hà tĩnh", "nghệ an",
            "thanh hóa", "nam định", "thái bình", "hải dương", "hưng yên",
            "bắc ninh", "bắc giang", "vĩnh phúc", "phú thọ", "hà giang",
            "tuyên quang", "cao bằng", "bắc kạn", "lạng sơn", "lào cai",
            "yên bái", "điện biên", "lai châu", "sơn la", "hòa bình"
        ]
    ):
        return "Đài Địa Phương"
    return "Kênh Quốc Tế & Tổng Hợp"


def _load_local_fallback_channels() -> List[Dict[str, Any]]:
    """Load bundled local channels database for instant 0ms startup."""
    import os
    candidates = [
        os.path.join(os.path.dirname(__file__), "scratch", "film4k_channels.json"),
        os.path.join(os.path.dirname(__file__), "film4k_channels.json"),
    ]
    for p in candidates:
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    raw = json.load(f).get("channels", [])
                    for ch in raw:
                        ch["category"] = categorize_channel(ch)
                        if ch.get("id"):
                            _channels_by_id[ch["id"]] = ch
                    return raw
            except Exception as e:
                logger.warning(f"Failed loading local fallback channels from {p}: {e}")
    return []


# ------------------------------------------------------------------
# Film4k API Fetchers
# ------------------------------------------------------------------
async def fetch_film4k_channels() -> List[Dict[str, Any]]:
    """Fetch and cache list of 200+ TV channels from Film4k with instant local fallback."""
    global _channels_by_id
    now = time.time()
    if "channels" in _film4k_cache:
        data, exp = _film4k_cache["channels"]
        if now < exp:
            return data

    base_url = get_film4k_base_url()
    cookie = get_film4k_cookie()
    client = get_film4k_client()

    headers = {"Cookie": cookie}
    try:
        r = await client.get(f"{base_url}/api/tv/channels", headers=headers)
        if r.status_code == 200:
            data = r.json().get("channels", [])
            for ch in data:
                ch["category"] = categorize_channel(ch)
                if ch.get("id"):
                    _channels_by_id[ch["id"]] = ch
            _film4k_cache["channels"] = (data, now + CHANNELS_CACHE_TTL)
            return data
        else:
            logger.warning(f"Film4k channels API returned status {r.status_code}: {r.text[:200]}")
    except Exception as e:
        logger.warning(f"Error fetching Film4k channels (using local/stale cache): {e}")

    # Fallback to in-memory stale cache or local file
    if "channels" in _film4k_cache:
        return _film4k_cache["channels"][0]

    local_data = _load_local_fallback_channels()
    if local_data:
        _film4k_cache["channels"] = (local_data, now + CHANNELS_CACHE_TTL)
        return local_data

    return []


async def fetch_film4k_events() -> List[Dict[str, Any]]:
    """Fetch and cache list of live sports / streaming events from Film4k."""
    now = time.time()
    if "events" in _film4k_cache:
        data, exp = _film4k_cache["events"]
        if now < exp:
            return data

    base_url = get_film4k_base_url()
    cookie = get_film4k_cookie()
    client = get_film4k_client()

    headers = {"Cookie": cookie}
    try:
        r = await client.get(f"{base_url}/api/tv/events", headers=headers)
        if r.status_code == 200:
            data = r.json().get("events", [])
            _film4k_cache["events"] = (data, now + EVENTS_CACHE_TTL)
            return data
        else:
            logger.warning(f"Film4k events API returned status {r.status_code}: {r.text[:200]}")
    except Exception as e:
        logger.warning(f"Error fetching Film4k events: {e}")

    if "events" in _film4k_cache:
        return _film4k_cache["events"][0]
    return []


async def resolve_film4k_stream(item_id: str) -> Optional[Dict[str, Any]]:
    """Resolve live HLS stream URL for a TV channel or event ID."""
    clean_id = item_id.replace("film4k:channel:", "").replace("film4k:event:", "").replace("film4k:", "")
    cache_key = f"stream:{clean_id}"
    now = time.time()

    if cache_key in _film4k_cache:
        data, exp = _film4k_cache[cache_key]
        if now < exp:
            return data

    base_url = get_film4k_base_url()
    cookie = get_film4k_cookie()
    client = get_film4k_client()

    headers = {"Cookie": cookie}
    try:
        r = await client.get(f"{base_url}/api/tv/{urllib.parse.quote(clean_id)}/stream", headers=headers)
        if r.status_code == 200:
            data = r.json()
            if data and data.get("url"):
                _film4k_cache[cache_key] = (data, now + STREAM_CACHE_TTL)
                return data
            logger.warning(f"Film4k stream response missing URL for {clean_id}: {data}")
        elif r.status_code == 401:
            logger.error(f"Film4k authorization failed (401). Please update FILM4K_COOKIE.")
        else:
            logger.warning(f"Film4k stream API returned {r.status_code} for {clean_id}: {r.text[:200]}")
    except Exception as e:
        logger.error(f"Error resolving Film4k stream for {clean_id}: {e}")

    return None


# ------------------------------------------------------------------
# Stremio Manifest
# ------------------------------------------------------------------
def get_film4k_manifest(api_key: str = "") -> Dict[str, Any]:
    show_on_board = getattr(Config, "ENABLE_BOARD_FILM4K_TV", True)
    main_req = not show_on_board
    base_url = get_film4k_base_url()

    return {
        "id": "com.stremio.film4k.tv",
        "version": "2.0.0",
        "name": "Film4k.pl - Phim 4K, Series & Live TV",
        "description": "Xem 5,200+ phim lẻ & series 4K/Full HD (tự động giải mã APNG HLS) cùng 200+ kênh truyền hình Việt Nam & sự kiện thể thao từ Film4k.pl",
        "logo": f"{base_url}/favicon-32.png",
        "resources": [
            "catalog",
            {
                "name": "meta",
                "types": ["movie", "series", "tv"],
                "idPrefixes": ["film4k:"]
            },
            {
                "name": "stream",
                "types": ["movie", "series", "tv"],
                "idPrefixes": ["film4k:", "tt"]
            }
        ],
        "types": ["movie", "series", "tv"],
        "catalogs": [
            {
                "type": "movie",
                "id": "film4k_movies",
                "name": "Film4k.pl - Phim Lẻ 4K / HD",
                "extra": [
                    {"name": "genre", "options": VOD_GENRE_OPTIONS, "isRequired": main_req},
                    {"name": "search", "isRequired": False},
                    {"name": "skip", "isRequired": False}
                ]
            },
            {
                "type": "series",
                "id": "film4k_series",
                "name": "Film4k.pl - Phim Bộ / Series",
                "extra": [
                    {"name": "genre", "options": VOD_GENRE_OPTIONS, "isRequired": main_req},
                    {"name": "search", "isRequired": False},
                    {"name": "skip", "isRequired": False}
                ]
            },
            {
                "type": "tv",
                "id": "film4k_tv_channels",
                "name": "Film4k - Kênh Truyền Hình (Live TV)",
                "extra": [
                    {"name": "genre", "options": GENRE_OPTIONS, "isRequired": main_req},
                    {"name": "search", "isRequired": False},
                    {"name": "skip", "isRequired": False}
                ]
            },
            {
                "type": "tv",
                "id": "film4k_tv_events",
                "name": "Film4k - Sự Kiện & Thể Thao Trực Tiếp",
                "extra": [
                    {"name": "search", "isRequired": False},
                    {"name": "skip", "isRequired": False}
                ]
            }
        ],
        "behaviorHints": {
            "configurable": False,
            "configurationRequired": False
        }
    }


# ------------------------------------------------------------------
# Manifest Endpoints
# ------------------------------------------------------------------
@film4k_router.get("/manifest.json")
@film4k_router.get("/film4k/manifest.json")
@film4k_router.get("/{api_key}/film4k/manifest.json")
async def manifest_endpoint(api_key: str = ""):
    if not getattr(Config, "ENABLE_SOURCE_FILM4K_TV", True):
        raise HTTPException(status_code=404, detail="Film4k Live TV is disabled")
    return JSONResponse(get_film4k_manifest(api_key))


# ------------------------------------------------------------------
# Catalog Endpoints
# ------------------------------------------------------------------
@film4k_router.get("/catalog/{type}/{id}.json")
@film4k_router.get("/catalog/{type}/{id}/{extra}.json")
@film4k_router.get("/film4k/catalog/{type}/{id}.json")
@film4k_router.get("/film4k/catalog/{type}/{id}/{extra}.json")
@film4k_router.get("/{api_key}/film4k/catalog/{type}/{id}.json")
@film4k_router.get("/{api_key}/film4k/catalog/{type}/{id}/{extra}.json")
async def catalog_endpoint(
    request: Request,
    type: str,
    id: str,
    extra: Optional[str] = None,
    api_key: str = ""
):
    if not getattr(Config, "ENABLE_SOURCE_FILM4K_TV", True):
        return JSONResponse({"metas": []})

    # Parse extra params
    genre_filter = None
    search_query = None
    skip_val = 0

    if extra:
        raw_extra = extra
        try:
            raw_path = request.scope.get("raw_path", b"").decode("utf-8", errors="ignore")
            marker = f"/{id}/"
            if marker in raw_path:
                tail = raw_path.split(marker, 1)[1]
                if tail.endswith(".json"):
                    raw_extra = tail[:-5]
        except Exception:
            raw_extra = extra
        for k, v in urllib.parse.parse_qsl(raw_extra, keep_blank_values=False):
            v = v.strip()
            if k == "genre":
                genre_filter = v
            elif k == "search":
                search_query = v
            elif k == "skip":
                try:
                    skip_val = int(v)
                except ValueError:
                    skip_val = 0

    metas = []
    base_url = get_film4k_base_url()
    default_logo = f"{base_url}/favicon-32.png"

    # 0. VOD Movies & Series Catalogs (Film4k.pl)
    if id in ("film4k_movies", "film4k_series") or type in ("movie", "series"):
        vod_type = "tv" if (id == "film4k_series" or type == "series") else "movie"
        stremio_type = "series" if vod_type == "tv" else "movie"
        page = max(1, (skip_val // 24) + 1)
        data = await fetch_vod_home(
            page=page,
            media_type=vod_type,
            genre=genre_filter,
            query=search_query,
        )
        if data.get("status") != 200:
            logger.warning(
                "Film4k VOD catalog %s returned upstream status %s (genre=%r, search=%r, page=%s)",
                id,
                data.get("status"),
                genre_filter,
                search_query,
                page,
            )
        for it in data.get("list") or []:
            slug = str(it.get("slug") or "").strip()
            if not slug:
                continue
            title = pick_locale_value(it.get("title"), "vi") or pick_locale_value(it.get("title"), "en") or slug
            poster = pick_locale_value(it.get("poster"), "vi") or default_logo
            backdrop = str(it.get("backdrop") or "") or poster
            overview = pick_locale_value(it.get("overview"), "vi")
            raw_genres = it.get("genres")
            if isinstance(raw_genres, dict):
                genres = [str(g) for g in (raw_genres.get("vi") or raw_genres.get("en") or [])]
            elif isinstance(raw_genres, list):
                genres = [str(g) for g in raw_genres]
            else:
                genres = []
            max_res = str(it.get("maxRes") or "")
            badges = []
            if max_res:
                badges.append(max_res)
            if it.get("viDub"):
                badges.append("Lồng tiếng")
            if it.get("viSubs"):
                badges.append("Vietsub")
            desc = overview
            if badges:
                desc = f"[{' • '.join(badges)}]\n{overview}".strip()

            meta_item: Dict[str, Any] = {
                "id": f"film4k:{stremio_type}:{slug}",
                "type": stremio_type,
                "name": title,
                "poster": poster,
                "background": backdrop,
                "description": desc,
                "genres": genres,
                "releaseInfo": str(it.get("year") or ""),
            }
            if it.get("score"):
                meta_item["imdbRating"] = str(it["score"])
            metas.append(meta_item)

        return JSONResponse({"metas": metas})

    # 1. Live Events Catalog
    if id == "film4k_tv_events":
        events = await fetch_film4k_events()
        for ev in events:
            ev_id = ev.get("id", "")
            title = ev.get("title") or "Sự kiện trực tiếp"
            image = ev.get("image") or default_logo
            status = ev.get("status") or "live"
            
            # Search filter
            if search_query:
                norm_q = normalize_text(search_query)
                norm_title = normalize_text(title)
                if norm_q not in norm_title:
                    continue

            status_badge = "🔴 LIVE NOW" if status == "live" else ("⏳ Sắp diễn ra" if status == "upcoming" else "⏹️ Đã kết thúc")
            desc = f"{status_badge}\nSự kiện thể thao & trực tiếp từ Film4k."
            if ev.get("begin"):
                try:
                    import datetime
                    t_str = datetime.datetime.fromtimestamp(ev["begin"]).strftime("%H:%M %d/%m/%Y")
                    desc += f"\nBắt đầu: {t_str}"
                except Exception:
                    pass

            metas.append({
                "id": f"film4k:event:{ev_id}",
                "type": "tv",
                "name": f"[{status.upper()}] {title}",
                "poster": image,
                "background": image,
                "logo": image,
                "description": desc,
                "genres": ["Thể Thao", "Trực Tiếp", "Sự Kiện"],
                "posterShape": "landscape",
            })

    # 2. TV Channels Catalog
    else:
        channels = await fetch_film4k_channels()
        for ch in channels:
            ch_id = ch.get("id", "")
            name = ch.get("name") or ch_id
            logo = ch.get("logo") or default_logo
            category = ch.get("category") or "Kênh Khác"
            number = ch.get("number")

            # Genre filter
            if genre_filter and genre_filter != "Tất cả":
                if genre_filter != category:
                    continue

            # Search filter
            if search_query:
                norm_q = normalize_text(search_query)
                norm_name = normalize_text(name)
                norm_id = normalize_text(ch_id)
                if norm_q not in norm_name and norm_q not in norm_id:
                    continue

            number_prefix = f"#{number} " if number else ""
            desc = f"Kênh {name} ({category})\nNguồn phát: Film4k.pl HLS Full HD / HD"

            metas.append({
                "id": f"film4k:channel:{ch_id}",
                "type": "tv",
                "name": f"{number_prefix}{name}",
                "poster": logo,
                "background": logo,
                "logo": logo,
                "description": desc,
                "genres": [category, "Truyền Hình"],
                "posterShape": "square",
            })

    # Apply pagination skip
    if skip_val > 0 and skip_val < len(metas):
        metas = metas[skip_val:]

    return JSONResponse({"metas": metas})


# ------------------------------------------------------------------
# Meta Endpoints
# ------------------------------------------------------------------
@film4k_router.get("/meta/{type}/{id}.json")
@film4k_router.get("/film4k/meta/{type}/{id}.json")
@film4k_router.get("/{api_key}/film4k/meta/{type}/{id}.json")
async def meta_endpoint(type: str, id: str, api_key: str = ""):
    if not getattr(Config, "ENABLE_SOURCE_FILM4K_TV", True):
        raise HTTPException(status_code=404, detail="Film4k Live TV is disabled")

    default_logo = f"{get_film4k_base_url()}/favicon-32.png"

    # VOD Movie / Series Meta
    if id.startswith("film4k:movie:") or id.startswith("film4k:series:"):
        parts = id.split(":")
        stremio_type = parts[1] if len(parts) > 1 else type
        slug = parts[2] if len(parts) > 2 else ""
        watch = await fetch_vod_watch(slug)
        if not watch:
            raise HTTPException(status_code=404, detail="Film4k title not found")
        built = build_title_links(watch)
        meta_obj: Dict[str, Any] = {
            "id": f"film4k:{stremio_type}:{built['slug']}",
            "type": stremio_type,
            "name": built["title"],
            "poster": built["poster"] or default_logo,
            "background": built["backdrop"] or built["poster"] or default_logo,
            "description": built["overview"],
            "genres": built["genres"],
            "releaseInfo": str(built["year"] or ""),
        }
        if built.get("country"):
            meta_obj["country"] = built["country"]
        if built.get("score"):
            meta_obj["imdbRating"] = str(built["score"])
        if stremio_type == "series":
            videos = []
            for ep in watch.get("episodes") or []:
                s_num = int(ep.get("season") or 1)
                e_num = int(ep.get("episode") or 1)
                ep_item: Dict[str, Any] = {
                    "id": f"film4k:series:{built['slug']}:{s_num}:{e_num}",
                    "season": s_num,
                    "episode": e_num,
                    "title": str(ep.get("title") or f"Tập {e_num}"),
                    "overview": str(ep.get("overview") or ""),
                    "thumbnail": str(ep.get("still") or built["backdrop"] or ""),
                }
                if ep.get("airDate"):
                    ep_item["released"] = str(ep["airDate"])
                videos.append(ep_item)
            meta_obj["videos"] = videos
        return JSONResponse({"meta": meta_obj})

    is_event = "event:" in id
    clean_id = id.replace("film4k:channel:", "").replace("film4k:event:", "").replace("film4k:", "")

    if is_event:
        events = await fetch_film4k_events()
        found = next((e for e in events if e.get("id") == clean_id), None)
        if not found:
            # Generate generic meta
            return JSONResponse({
                "meta": {
                    "id": id,
                    "type": "tv",
                    "name": f"Sự kiện {clean_id}",
                    "poster": default_logo,
                    "description": "Sự kiện trực tiếp Film4k",
                    "genres": ["Thể Thao", "Trực Tiếp"]
                }
            })
        
        title = found.get("title") or clean_id
        image = found.get("image") or default_logo
        status = found.get("status") or "live"
        return JSONResponse({
            "meta": {
                "id": id,
                "type": "tv",
                "name": title,
                "poster": image,
                "background": image,
                "logo": image,
                "description": f"🔴 Sự kiện trực tiếp: {title}\nTrạng thái: {status.upper()}",
                "genres": ["Thể Thao", "Trực Tiếp"],
                "posterShape": "landscape"
            }
        })
    else:
        channels = await fetch_film4k_channels()
        found = next((c for c in channels if c.get("id") == clean_id), None)
        name = found.get("name") if found else clean_id
        logo = found.get("logo") if found else default_logo
        category = found.get("category") if found else "Kênh Truyền Hình"
        number = found.get("number") if found else ""

        return JSONResponse({
            "meta": {
                "id": id,
                "type": "tv",
                "name": name,
                "poster": logo,
                "background": logo,
                "logo": logo,
                "description": f"Kênh truyền hình {name} (#{number})\nThể loại: {category}\nNguồn phát trực tiếp tốc độ cao Film4k",
                "genres": [category, "Truyền Hình"],
                "posterShape": "square"
            }
        })


# ------------------------------------------------------------------
# Stream Endpoints (Stremio & Direct)
# ------------------------------------------------------------------
async def _resolve_imdb_to_film4k_slug(imdb_id: str, media_type: str) -> Optional[str]:
    """Lookup Cinemeta metadata for an IMDb id and match it on Film4k.pl search suggest."""
    c_type = "series" if media_type == "series" else "movie"
    client = get_vod_client()
    try:
        r = await client.get(f"https://v3-cinemeta.strem.io/meta/{c_type}/{imdb_id}.json")
        if r.status_code != 200:
            return None
        meta = (r.json() or {}).get("meta") or {}
    except Exception as exc:
        logger.debug("Cinemeta lookup failed for %s: %s", imdb_id, exc)
        return None

    name = str(meta.get("name") or "").strip()
    if not name:
        return None
    year_str = str(meta.get("year") or meta.get("releaseInfo") or "")[:4]
    year_int = int(year_str) if year_str.isdigit() else None
    norm_target = normalize_text(name)
    want_type = "tv" if c_type == "series" else "movie"

    suggestions = await fetch_vod_suggest(name)
    best_slug = None
    best_score = -1
    for item in suggestions:
        s_slug = str(item.get("slug") or "").strip()
        if not s_slug:
            continue
        s_type = normalize_media_type(item.get("mediaType"))
        if s_type and s_type != want_type:
            continue
        t_en = normalize_text(pick_locale_value(item.get("title"), "en"))
        t_vi = normalize_text(pick_locale_value(item.get("title"), "vi"))
        score = 0
        if t_en == norm_target or t_vi == norm_target:
            score += 10
        elif norm_target and (norm_target in t_en or norm_target in t_vi):
            score += 5
        s_year = item.get("year")
        if year_int and s_year:
            try:
                if int(s_year) == year_int:
                    score += 5
                elif abs(int(s_year) - year_int) <= 1:
                    score += 2
            except Exception:
                pass
        if score > best_score and score >= 5:
            best_score = score
            best_slug = s_slug
    return best_slug


@film4k_router.get("/stream/{type}/{id}.json")
@film4k_router.get("/film4k/stream/{type}/{id}.json")
@film4k_router.get("/{api_key}/film4k/stream/{type}/{id}.json")
async def stream_endpoint(request: Request, type: str, id: str, api_key: str = ""):
    if not getattr(Config, "ENABLE_SOURCE_FILM4K_TV", True):
        return JSONResponse({"streams": []})

    proxy_base = _get_film4k_proxy_base(request, api_key)

    # VOD Movie / Series / IMDb stream resolution
    if id.startswith("film4k:movie:") or id.startswith("film4k:series:") or id.startswith("tt"):
        slug = ""
        season: Optional[int] = None
        episode: Optional[int] = None

        if id.startswith("film4k:movie:"):
            slug = id.split(":", 2)[2].strip()
        elif id.startswith("film4k:series:"):
            parts = id.split(":")
            slug = parts[2].strip() if len(parts) > 2 else ""
            if len(parts) > 4:
                try:
                    season = int(parts[3])
                    episode = int(parts[4])
                except ValueError:
                    season = None
                    episode = None
        elif id.startswith("tt"):
            parts = id.split(":")
            imdb_id = parts[0]
            if len(parts) >= 3:
                try:
                    season = int(parts[1])
                    episode = int(parts[2])
                except ValueError:
                    season = None
                    episode = None
            slug = await _resolve_imdb_to_film4k_slug(imdb_id, type) or ""

        if not slug:
            return JSONResponse({"streams": []})

        watch = await fetch_vod_watch(slug)
        if not watch:
            return JSONResponse({"streams": []})

        built = build_title_links(watch, proxy_base=proxy_base)
        candidates = built.get("videos") or []
        if season is not None and episode is not None:
            candidates = [
                v for v in candidates
                if v.get("season") == season and v.get("episode") == episode
            ]

        vod_streams: List[Dict[str, Any]] = []
        for v in candidates:
            badges = []
            if v.get("max_res"):
                badges.append(v["max_res"])
            if v.get("vi_dub"):
                badges.append("Lồng tiếng")
            if v.get("vi_subs"):
                badges.append("Vietsub")
            badge_str = " • ".join(badges) if badges else "HLS"
            ep_tag = f" S{int(v['season']):02d}E{int(v['episode']):02d}" if v.get("season") is not None and v.get("episode") is not None else ""
            title_line = f"{v['title']}{ep_tag}\n[{v['server']} • {badge_str} • APNG Proxy]"
            if v.get("playable_url"):
                vod_streams.append({
                    "name": f"Film4k.pl {v.get('max_res') or 'HD'}",
                    "title": title_line,
                    "url": v["playable_url"],
                    "behaviorHints": {"notWebReady": False},
                })
            if v.get("permalink_url"):
                vod_streams.append({
                    "name": f"Film4k.pl [Link cố định]",
                    "title": f"{v['title']}{ep_tag}\n[{v['server']} • Permalink M3U8]",
                    "url": v["permalink_url"],
                    "behaviorHints": {"notWebReady": False},
                })
        return JSONResponse({"streams": vod_streams})

    clean_id = id.replace("film4k:channel:", "").replace("film4k:event:", "").replace("film4k:", "")
    stream_data = await resolve_film4k_stream(clean_id)

    if not stream_data or not stream_data.get("url") or not str(stream_data["url"]).startswith("http"):
        return JSONResponse({"streams": []})

    stream_url = stream_data["url"]
    hls_url = convert_to_hls_url(stream_url)
    base_url = get_film4k_base_url()
    
    # Check if channel name is known
    ch = _channels_by_id.get(clean_id)
    ch_name = ch.get("name") if ch else clean_id

    clear_key = stream_data.get("clearKey")
    clear_keys = stream_data.get("clearKeys")

    # Format standard clearKeys dict { "<keyId>": "<key>" }
    formatted_clearkeys = {}
    if clear_key and isinstance(clear_key, dict) and clear_key.get("keyId") and clear_key.get("key"):
        formatted_clearkeys[clear_key["keyId"]] = clear_key["key"]
    elif clear_keys and isinstance(clear_keys, dict):
        formatted_clearkeys = clear_keys

    streams: List[Dict[str, Any]] = []

    # 1. Primary: Native HLS Stream (Adaptive Full HD / 720p / 480p, Anti-lag, Multi-Audio VN/EN)
    hls_stream: Dict[str, Any] = {
        "name": "Film4k Live [HLS • Siêu Mượt]",
        "title": f"⚡ {ch_name}\n[HLS Adaptive • Chống Giật Lag • Full HD/HD/SD • Bình luận VN]",
        "url": hls_url,
        "behaviorHints": {
            "notWebReady": False,
            "proxyHeaders": {
                "request": {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                    "Referer": f"{base_url}/tv"
                }
            }
        }
    }
    if formatted_clearkeys:
        hls_stream["behaviorHints"]["clearKeys"] = formatted_clearkeys
        if clear_key:
            hls_stream["behaviorHints"]["clearKey"] = clear_key
    streams.append(hls_stream)

    # 2. If channel has DRM ClearKey, add Server-Side Auto-Decrypted Stream (Fix Green Screen on Stremio Desktop / MPV!)
    if formatted_clearkeys:
        scheme = request.url.scheme
        host = request.headers.get("host") or f"127.0.0.1:{Config.PORT}"
        base_addon = f"{scheme}://{host}"
        key_part = f"/{api_key}" if api_key else ""
        decrypt_url = f"{base_addon}{key_part}/film4k/decrypt/{clean_id}.ts"

        streams.append({
            "name": "Film4k Live [Auto-Decrypted]",
            "title": f"🔓 {ch_name}\n[Đã tự động giải mã DRM • Fix màn hình xanh • Full HD]",
            "url": decrypt_url,
            "behaviorHints": {
                "notWebReady": False
            }
        })

    # 3. Direct DASH Stream (Original CDN source fallback)
    if hls_url != stream_url:
        direct_stream: Dict[str, Any] = {
            "name": "Film4k Live [DASH Gốc]",
            "title": f"📺 {ch_name}\n[Luồng trực tiếp DASH CDN]",
            "url": stream_url,
            "behaviorHints": {
                "notWebReady": False,
                "proxyHeaders": {
                    "request": {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                        "Referer": f"{base_url}/tv"
                    }
                }
            }
        }
        if formatted_clearkeys:
            direct_stream["behaviorHints"]["clearKeys"] = formatted_clearkeys
            if clear_key:
                direct_stream["behaviorHints"]["clearKey"] = clear_key
        streams.append(direct_stream)

    return JSONResponse({"streams": streams})


# ------------------------------------------------------------------
# Live On-The-Fly DRM Decryption Stream Endpoint (/film4k/decrypt/{id}.ts)
# ------------------------------------------------------------------
@film4k_router.get("/decrypt/{id}")
@film4k_router.get("/decrypt/{id}.ts")
@film4k_router.get("/film4k/decrypt/{id}")
@film4k_router.get("/film4k/decrypt/{id}.ts")
@film4k_router.get("/{api_key}/film4k/decrypt/{id}")
@film4k_router.get("/{api_key}/film4k/decrypt/{id}.ts")
async def decrypt_stream_endpoint(request: Request, id: str, api_key: str = ""):
    """Stream live decrypted video using ffmpeg on-the-fly (Fixes Green Screen in Stremio)."""
    clean_id = id.replace(".ts", "").replace("film4k:channel:", "").replace("film4k:event:", "").replace("film4k:", "")
    stream_data = await resolve_film4k_stream(clean_id)
    if not stream_data or not stream_data.get("url"):
        raise HTTPException(status_code=404, detail="Stream not found")

    url = convert_to_hls_url(stream_data["url"])
    clear_key = stream_data.get("clearKey") or {}
    key_hex = clear_key.get("key")
    if not key_hex and stream_data.get("clearKeys") and isinstance(stream_data["clearKeys"], dict):
        key_hex = list(stream_data["clearKeys"].values())[0]

    # If no encryption key found, redirect directly to original stream
    if not key_hex:
        return RedirectResponse(url=url, status_code=302)

    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel", "error",
        "-cenc_decryption_key", key_hex,
        "-i", url,
        "-c", "copy",
        "-f", "mpegts",
        "pipe:1"
    ]

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=65536
        )
    except Exception as e:
        logger.error(f"Failed to start ffmpeg decryption process: {e}")
        return RedirectResponse(url=url, status_code=302)

    async def stream_generator():
        loop = asyncio.get_running_loop()
        try:
            while True:
                chunk = await loop.run_in_executor(None, proc.stdout.read, 65536)
                if not chunk:
                    break
                yield chunk
        except (asyncio.CancelledError, GeneratorExit, Exception):
            pass
        finally:
            try:
                proc.terminate()
                proc.kill()
            except Exception:
                pass

    return StreamingResponse(
        stream_generator(),
        media_type="video/mp2t",
        headers={
            "Content-Type": "video/mp2t",
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
            "Accept-Ranges": "none",
            "Connection": "close"
        }
    )


# ------------------------------------------------------------------
# Dynamic Live Stream Redirector (/film4k/live/{id}.m3u8)
# ------------------------------------------------------------------
@film4k_router.get("/live/{id}.m3u8")
@film4k_router.get("/film4k/live/{id}.m3u8")
@film4k_router.get("/{api_key}/film4k/live/{id}.m3u8")
async def live_stream_redirect(id: str, api_key: str = ""):
    """Redirect to the freshest signed HLS stream on the fly."""
    clean_id = id.replace(".m3u8", "").replace("film4k:channel:", "").replace("film4k:event:", "").replace("film4k:", "")
    stream_data = await resolve_film4k_stream(clean_id)

    if not stream_data or not stream_data.get("url"):
        raise HTTPException(status_code=404, detail="Stream not found or expired token")

    hls_url = convert_to_hls_url(stream_data["url"])
    return RedirectResponse(url=hls_url, status_code=302)


# ------------------------------------------------------------------
# IPTV M3U Playlist Endpoint (/film4k/playlist.m3u)
# ------------------------------------------------------------------
@film4k_router.get("/playlist.m3u")
@film4k_router.get("/channels.m3u")
@film4k_router.get("/film4k/playlist.m3u")
@film4k_router.get("/film4k/channels.m3u")
@film4k_router.get("/{api_key}/film4k/playlist.m3u")
@film4k_router.get("/{api_key}/film4k/channels.m3u")
async def m3u_playlist_endpoint(request: Request, api_key: str = ""):
    """Generate standard M3U IPTV playlist for TiviMate, VLC, OTT Navigator, Kodi, etc."""
    if not getattr(Config, "ENABLE_SOURCE_FILM4K_TV", True):
        raise HTTPException(status_code=404, detail="Film4k Live TV is disabled")

    # Base host for stream redirect links
    base_addon = getattr(Config, "ADDON_URL", "").rstrip("/")
    if not base_addon or base_addon.startswith("http://localhost"):
        # Use Host header from incoming request
        scheme = request.url.scheme
        host = request.headers.get("host") or f"127.0.0.1:{Config.PORT}"
        base_addon = f"{scheme}://{host}"

    key_part = f"/{api_key}" if api_key else ""
    
    channels = await fetch_film4k_channels()
    events = await fetch_film4k_events()

    lines = [
        "#EXTM3U x-tvg-url=\"\"",
        "#PLAYLIST:Film4k Live TV & Sports (200+ Channels)",
    ]

    # Add Live Events
    for ev in events:
        ev_id = ev.get("id", "")
        title = ev.get("title") or "Sự kiện trực tiếp"
        logo = ev.get("image") or ""
        status = (ev.get("status") or "live").upper()
        stream_link = f"{base_addon}{key_part}/film4k/live/{ev_id}.m3u8"

        lines.append(
            f'#EXTINF:-1 tvg-id="{ev_id}" tvg-name="{title}" tvg-logo="{logo}" group-title="⚽ Sự Kiện Trực Tiếp",[{status}] {title}'
        )
        lines.append(stream_link)

    # Add Channels
    for ch in channels:
        ch_id = ch.get("id", "")
        name = ch.get("name") or ch_id
        logo = ch.get("logo") or ""
        number = ch.get("number") or ""
        category = ch.get("category") or "Kênh Khác"
        stream_link = f"{base_addon}{key_part}/film4k/live/{ch_id}.m3u8"

        lines.append(
            f'#EXTINF:-1 tvg-id="{ch_id}" tvg-name="{name}" tvg-logo="{logo}" tvg-chno="{number}" group-title="{category}",{name}'
        )
        lines.append(stream_link)

    m3u_content = "\n".join(lines)
    return Response(
        content=m3u_content,
        media_type="application/vnd.apple.mpegurl",
        headers={
            "Content-Disposition": 'inline; filename="film4k_tv.m3u"',
            "Access-Control-Allow-Origin": "*",
        }
    )


# ------------------------------------------------------------------
# Cookie Update & Status API
# ------------------------------------------------------------------
@film4k_router.get("/status")
@film4k_router.get("/film4k/status")
async def film4k_status():
    channels = await fetch_film4k_channels()
    events = await fetch_film4k_events()
    cookie = get_film4k_cookie()
    crawl_st = crawl_manager.get_status()
    vod_probe = await fetch_vod_home(page=1, media_type="movie")
    last_vod = get_last_vod_status()
    
    return JSONResponse({
        "status": "online" if (len(channels) > 0 or vod_probe.get("status") == 200) else "offline",
        "vod_base_url": get_film4k_vod_base_url(),
        "vod_catalog_status": vod_probe.get("status"),
        "vod_sample_count": len(vod_probe.get("list") or []),
        "vod_total_movies": vod_probe.get("total", 0),
        "vod_last_status": last_vod.get("status"),
        "vod_last_error": last_vod.get("error"),
        "channels_count": len(channels),
        "events_count": len(events),
        "cookie_configured": bool(cookie),
        "cookie_preview": cookie[:30] + "..." if cookie else "None",
        "cache_entries": len(_film4k_cache),
        "crawl_status": crawl_st["state"],
        "cached_crawl_titles": crawl_st["resolved_titles"],
        "cached_crawl_videos": crawl_st["total_videos"],
    })


# ------------------------------------------------------------------
# Web TV Player UI (/film4k/tv or /film4k/player)
# ------------------------------------------------------------------
@film4k_router.get("/tv", response_class=HTMLResponse)
@film4k_router.get("/player", response_class=HTMLResponse)
@film4k_router.get("/film4k/tv", response_class=HTMLResponse)
@film4k_router.get("/film4k/player", response_class=HTMLResponse)
async def web_tv_player():
    """Ultra-modern Web Live TV Player with HLS.js, Channel Switcher, and Search."""
    channels = await fetch_film4k_channels()
    events = await fetch_film4k_events()
    
    channels_json = json.dumps(channels, ensure_ascii=False)
    events_json = json.dumps(events, ensure_ascii=False)

    html = f"""<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Film4k Live TV - Xem 200+ Kênh Truyền Hình & Thể Thao</title>
  <link rel="icon" href="{get_film4k_base_url()}/favicon-32.png">
  <script src="https://cdnjs.cloudflare.com/ajax/libs/shaka-player/4.7.11/shaka-player.compiled.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/hls.js@latest"></script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">
  <style>
    :root {{
      --bg: #07080c;
      --card-bg: #0e111a;
      --card-hover: #171c2a;
      --primary: #3b82f6;
      --primary-glow: rgba(59, 130, 246, 0.5);
      --accent: #10b981;
      --danger: #ef4444;
      --text: #f3f4f6;
      --text-dim: #9ca3af;
      --border: rgba(255, 255, 255, 0.08);
      --radius: 12px;
    }}
    * {{ margin: 0; padding: 0; box-sizing: border-box; font-family: 'Plus Jakarta Sans', sans-serif; }}
    html, body {{ height: 100%; width: 100%; overflow: hidden; background: var(--bg); color: var(--text); }}
    
    /* Header */
    header {{
      height: 60px;
      background: rgba(14, 17, 26, 0.95);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--border);
      padding: 0 20px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      z-index: 100;
    }}
    .brand {{ display: flex; align-items: center; gap: 10px; font-weight: 800; font-size: 1.2rem; color: #fff; text-decoration: none; }}
    .brand img {{ width: 28px; height: 28px; border-radius: 6px; }}
    .badge-live {{ background: #ef4444; color: #fff; font-size: 0.68rem; font-weight: 800; padding: 2px 7px; border-radius: 20px; letter-spacing: 0.5px; animation: pulse 2s infinite; }}
    @keyframes pulse {{ 0%, 100% {{ opacity: 1; }} 50% {{ opacity: 0.5; }} }}

    /* Layout */
    .main-layout {{ display: grid; grid-template-columns: 1fr 400px; height: calc(100vh - 60px); width: 100%; overflow: hidden; }}
    
    /* Player Section */
    .player-section {{ display: flex; flex-direction: column; height: 100%; background: #000; position: relative; overflow: hidden; }}
    .video-wrapper {{ flex: 1; min-height: 0; position: relative; display: flex; align-items: center; justify-content: center; background: #000; overflow: hidden; }}
    video {{ width: 100%; height: 100%; object-fit: contain; background: #000; }}
    
    /* Channel Info Overlay & Unmute Banner */
    .top-left-overlay {{
      position: absolute; top: 16px; left: 16px; display: flex; align-items: center; gap: 10px;
      background: rgba(10, 12, 18, 0.75); backdrop-filter: blur(10px); padding: 8px 16px; border-radius: 30px; border: 1px solid var(--border);
      z-index: 20; transition: opacity 0.3s;
    }}
    .unmute-btn {{
      position: absolute; top: 16px; right: 16px; display: flex; align-items: center; gap: 8px;
      background: rgba(239, 68, 68, 0.9); color: #fff; font-weight: 700; font-size: 0.85rem; padding: 8px 16px; border-radius: 30px;
      border: 1px solid rgba(255,255,255,0.2); cursor: pointer; z-index: 20; box-shadow: 0 4px 15px rgba(239, 68, 68, 0.4);
      animation: bounce 1.5s infinite alternate;
    }}
    @keyframes bounce {{ from {{ transform: scale(1); }} to {{ transform: scale(1.05); }} }}

    /* Loading & Error States */
    .player-state-overlay {{
      position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center;
      background: rgba(7, 8, 12, 0.88); backdrop-filter: blur(6px); z-index: 15; text-align: center; padding: 20px;
    }}
    .spinner {{ width: 44px; height: 44px; border: 3px solid rgba(255,255,255,0.1); border-top-color: var(--primary); border-radius: 50%; animation: spin 0.8s linear infinite; margin-bottom: 16px; }}
    @keyframes spin {{ to {{ transform: rotate(360deg); }} }}

    /* Bottom Info Bar */
    .channel-info-bar {{
      height: 64px; flex-shrink: 0; background: var(--card-bg); border-top: 1px solid var(--border);
      padding: 0 20px; display: flex; justify-content: space-between; align-items: center; z-index: 20;
    }}
    .channel-title {{ font-size: 1.05rem; font-weight: 700; color: #fff; }}
    .channel-meta {{ font-size: 0.8rem; color: var(--text-dim); margin-top: 2px; }}

    /* Sidebar */
    .sidebar {{ background: var(--card-bg); border-left: 1px solid var(--border); display: flex; flex-direction: column; height: 100%; overflow: hidden; }}
    .sidebar-controls {{ padding: 12px 16px; border-bottom: 1px solid var(--border); display: flex; flex-direction: column; gap: 8px; flex-shrink: 0; }}
    .search-box {{
      width: 100%; background: #07080d; border: 1px solid var(--border); border-radius: 8px;
      padding: 9px 14px; color: #fff; font-size: 0.88rem; outline: none; transition: border-color 0.2s;
    }}
    .search-box:focus {{ border-color: var(--primary); }}
    
    .genre-scroll {{ display: flex; gap: 6px; overflow-x: auto; padding-bottom: 4px; scrollbar-width: none; }}
    .genre-scroll::-webkit-scrollbar {{ display: none; }}
    .genre-pill {{
      padding: 5px 12px; border-radius: 20px; background: rgba(255, 255, 255, 0.04); font-size: 0.72rem;
      font-weight: 600; color: var(--text-dim); cursor: pointer; white-space: nowrap; border: 1px solid transparent; transition: all 0.2s;
    }}
    .genre-pill:hover, .genre-pill.active {{ background: var(--primary); color: #fff; border-color: var(--primary-glow); }}

    .channel-list {{ flex: 1; overflow-y: auto; padding: 8px; display: flex; flex-direction: column; gap: 4px; }}
    .channel-item {{
      display: flex; align-items: center; gap: 12px; padding: 9px 12px; background: rgba(255, 255, 255, 0.02);
      border-radius: var(--radius); border: 1px solid transparent; cursor: pointer; transition: all 0.15s;
    }}
    .channel-item:hover {{ background: var(--card-hover); transform: translateY(-1px); }}
    .channel-item.active {{ background: rgba(59, 130, 246, 0.15); border-color: var(--primary); }}
    .channel-logo {{ width: 40px; height: 40px; border-radius: 8px; object-fit: contain; background: #000; padding: 3px; flex-shrink: 0; }}
    .channel-fallback {{ width: 40px; height: 40px; border-radius: 8px; background: #1e2230; display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: 0.75rem; color: #94a3b8; flex-shrink: 0; }}
    .channel-details {{ flex: 1; min-width: 0; }}
    .channel-name {{ font-size: 0.88rem; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
    .channel-cat {{ font-size: 0.72rem; color: var(--text-dim); margin-top: 2px; }}

    /* Equalizer animation for playing channel */
    .playing-eq {{ display: flex; align-items: flex-end; gap: 2px; height: 14px; width: 14px; margin-left: 6px; }}
    .playing-eq span {{ width: 3px; background: var(--primary); border-radius: 2px; animation: eq 1s ease-in-out infinite alternate; }}
    .playing-eq span:nth-child(1) {{ height: 60%; animation-delay: 0.2s; }}
    .playing-eq span:nth-child(2) {{ height: 100%; animation-delay: 0.4s; }}
    .playing-eq span:nth-child(3) {{ height: 40%; animation-delay: 0.1s; }}
    @keyframes eq {{ 0% {{ height: 20%; }} 100% {{ height: 100%; }} }}

    .btn {{
      padding: 6px 14px; border-radius: 8px; font-weight: 600; font-size: 0.78rem; text-decoration: none;
      display: inline-flex; align-items: center; gap: 6px; cursor: pointer; border: none; transition: 0.2s;
    }}
    .btn-primary {{ background: var(--primary); color: #fff; }}
    .btn-primary:hover {{ filter: brightness(1.1); }}
    .btn-outline {{ background: rgba(255,255,255,0.04); border: 1px solid var(--border); color: var(--text); }}
    .btn-outline:hover {{ background: rgba(255,255,255,0.09); border-color: rgba(255,255,255,0.2); }}

    @media (max-width: 900px) {{
      .main-layout {{ grid-template-columns: 1fr; height: calc(100vh - 60px); }}
      .player-section {{ height: 42vh; }}
      .sidebar {{ height: calc(58vh - 60px); }}
    }}
  </style>
</head>
<body>
  <header>
    <a href="/dashboard" class="brand">
      <img src="{get_film4k_base_url()}/favicon-32.png" alt="Film4k">
      <span>Film4k Live TV</span>
      <span class="badge-live">200+ CHANNELS</span>
    </a>
    <div style="display: flex; gap: 8px;">
      <a href="/film4k/videos" class="btn btn-outline" title="Lấy toàn bộ link phim & series Film4k.pl">
        <i class="fa-solid fa-film"></i> Lấy Link Video VOD
      </a>
      <a href="/film4k/playlist.m3u" class="btn btn-outline" title="Tải file M3U cho TiviMate / VLC">
        <i class="fa-solid fa-file-arrow-down"></i> Tải M3U Playlist
      </a>
      <a href="/dashboard" class="btn btn-primary">
        <i class="fa-solid fa-gauge-high"></i> Dashboard
      </a>
    </div>
  </header>

  <div class="main-layout">
    <div class="player-section">
      <div class="video-wrapper">
        <video id="video-player" controls autoplay playsinline></video>
        
        <!-- Top Left Info Badge -->
        <div id="video-overlay" class="top-left-overlay" style="display: none;">
          <img id="overlay-logo" src="" style="width: 22px; height: 22px; object-fit: contain;">
          <span id="overlay-title" style="font-size: 0.85rem; font-weight: 700;"></span>
          <span style="font-size: 0.7rem; color: #10b981; font-weight: 700; margin-left: 4px;">● LIVE</span>
        </div>

        <!-- Unmute prompt banner -->
        <button id="unmute-banner" class="unmute-btn" style="display: none;" onclick="unmuteAudio()">
          <i class="fa-solid fa-volume-xmark"></i> Bấm để bật âm thanh
        </button>

        <!-- Loading state overlay -->
        <div id="player-loading" class="player-state-overlay">
          <div class="spinner"></div>
          <div id="loading-title" style="font-weight: 700; font-size: 1rem; color: #fff;">Đang kết nối luồng phát...</div>
          <div style="font-size: 0.8rem; color: var(--text-dim); margin-top: 4px;">HLS Live Stream Full HD</div>
        </div>

        <!-- Error state overlay -->
        <div id="player-error" class="player-state-overlay" style="display: none;">
          <i class="fa-solid fa-triangle-exclamation" style="font-size: 2.2rem; color: #f87171; margin-bottom: 12px;"></i>
          <div id="error-message" style="font-weight: 700; font-size: 1rem; color: #f87171;">Không thể tải luồng phát</div>
          <div style="font-size: 0.8rem; color: var(--text-dim); margin-top: 6px; max-width: 320px;">Kênh này tạm thời gián đoạn hoặc yêu cầu làm mới Cookie Film4k.</div>
          <button class="btn btn-outline" style="margin-top: 14px;" onclick="retryPlayback()">
            <i class="fa-solid fa-rotate-right"></i> Thử lại
          </button>
        </div>
      </div>

      <div class="channel-info-bar">
        <div>
          <div id="current-title" class="channel-title">Chọn một kênh để bắt đầu xem</div>
          <div id="current-category" class="channel-meta">200+ Kênh Truyền Hình Trực Tiếp & Sự Kiện Thể Thao</div>
        </div>
        <div style="display: flex; gap: 8px;">
          <button class="btn btn-outline" onclick="retryPlayback()" title="Kết nối lại luồng phát">
            <i class="fa-solid fa-rotate"></i> Tải lại
          </button>
          <button id="btn-copy-stream" class="btn btn-outline" onclick="copyCurrentStreamUrl()">
            <i class="fa-solid fa-link"></i> Copy URL
          </button>
        </div>
      </div>
    </div>

    <div class="sidebar">
      <div class="sidebar-controls">
        <input type="text" id="search-input" class="search-box" placeholder="🔍 Tìm kiếm kênh (VTV, K+, HBO, Bóng đá...)..." oninput="renderChannels()">
        <div class="genre-scroll" id="genre-container"></div>
      </div>
      <div class="channel-list" id="channel-list-container"></div>
    </div>
  </div>

  <script>
    const CHANNELS = {channels_json};
    const EVENTS = {events_json};
    let currentGenre = "Tất cả";
    let activeItem = null;
    let shakaPlayer = null;
    let hlsPlayer = null;
    let currentStreamUrl = "";

    // Initialize Shaka polyfills once
    if (window.shaka) {{
      shaka.polyfill.installAll();
    }}

    const GENRES = [
      "Tất cả", "Sự Kiện Trực Tiếp", "VTV", "HTV / HTVC", "K+ Truyền Hình",
      "Thể Thao", "Phim & Điện Ảnh", "Thiếu Nhi & Hoạt Hình", "Khoa Học & Khám Phá",
      "Tin Tức & Thời Sự", "Âm Nhạc & Giải Trí", "VTC", "Đài Địa Phương", "Kênh Quốc Tế & Tổng Hợp"
    ];

    function initGenres() {{
      const container = document.getElementById("genre-container");
      container.innerHTML = "";
      GENRES.forEach(g => {{
        const pill = document.createElement("div");
        pill.className = `genre-pill ${{g === currentGenre ? "active" : ""}}`;
        pill.innerText = g;
        pill.onclick = () => {{
          currentGenre = g;
          document.querySelectorAll(".genre-pill").forEach(p => p.classList.remove("active"));
          pill.classList.add("active");
          renderChannels();
        }};
        container.appendChild(pill);
      }});
    }}

    function renderChannels() {{
      const query = document.getElementById("search-input").value.toLowerCase().trim();
      const container = document.getElementById("channel-list-container");
      container.innerHTML = "";

      let items = [];

      if (currentGenre === "Tất cả" || currentGenre === "Sự Kiện Trực Tiếp") {{
        EVENTS.forEach(ev => {{
          items.push({{
            id: ev.id,
            name: ev.title || "Sự kiện trực tiếp",
            logo: ev.image,
            category: "Sự Kiện Trực Tiếp",
            isEvent: true,
            status: ev.status || "live"
          }});
        }});
      }}

      if (currentGenre !== "Sự Kiện Trực Tiếp") {{
        CHANNELS.forEach(ch => {{
          if (currentGenre === "Tất cả" || ch.category === currentGenre) {{
            items.push(ch);
          }}
        }});
      }}

      if (query) {{
        items = items.filter(it => (it.name || "").toLowerCase().includes(query) || (it.id || "").toLowerCase().includes(query));
      }}

      items.forEach(it => {{
        const isSelected = activeItem && activeItem.id === it.id;
        const div = document.createElement("div");
        div.className = `channel-item ${{isSelected ? "active" : ""}}`;
        div.onclick = () => playItem(it);

        const logoHtml = it.logo
          ? `<img class="channel-logo" src="${{it.logo}}" alt="${{it.name}}" loading="lazy" onerror="this.outerHTML='<div class=\\'channel-fallback\\'>${{it.name.slice(0,3)}}</div>'">`
          : `<div class="channel-fallback">${{it.name.slice(0,3)}}</div>`;

        const badgeHtml = it.isEvent ? `<span style="color: #ef4444; font-weight: 700; font-size: 0.7rem;">[${{it.status.toUpperCase()}}]</span> ` : "";
        const eqHtml = isSelected ? `<div class="playing-eq"><span></span><span></span><span></span></div>` : "";

        div.innerHTML = `
          ${{logoHtml}}
          <div class="channel-details">
            <div class="channel-name" style="display: flex; align-items: center; justify-content: space-between;">
              <span>${{badgeHtml}}${{it.name}}</span>
              ${{eqHtml}}
            </div>
            <div class="channel-cat">${{it.category}}</div>
          </div>
        `;
        container.appendChild(div);
      }});
    }}

    function showLoading(title) {{
      document.getElementById("player-loading").style.display = "flex";
      document.getElementById("player-error").style.display = "none";
      document.getElementById("loading-title").innerText = "Đang kết nối " + (title || "kênh") + "...";
    }}

    function hideLoading() {{
      document.getElementById("player-loading").style.display = "none";
    }}

    function showError(msg) {{
      hideLoading();
      document.getElementById("player-error").style.display = "flex";
      document.getElementById("error-message").innerText = msg || "Không thể tải luồng phát";
    }}

    function checkMuted() {{
      const video = document.getElementById("video-player");
      const banner = document.getElementById("unmute-banner");
      if (video.muted) {{
        banner.style.display = "flex";
      }} else {{
        banner.style.display = "none";
      }}
    }}

    function unmuteAudio() {{
      const video = document.getElementById("video-player");
      video.muted = false;
      video.volume = 1.0;
      document.getElementById("unmute-banner").style.display = "none";
    }}

    async function destroyCurrentPlayer() {{
      if (shakaPlayer) {{
        try {{
          await shakaPlayer.destroy();
        }} catch (e) {{
          console.warn("Error destroying Shaka player:", e);
        }}
        shakaPlayer = null;
      }}
      if (hlsPlayer) {{
        try {{
          hlsPlayer.destroy();
        }} catch (e) {{
          console.warn("Error destroying HLS player:", e);
        }}
        hlsPlayer = null;
      }}
      const video = document.getElementById("video-player");
      video.removeAttribute("src");
      video.load();
    }}

    async function playItem(item) {{
      if (!item) return;
      activeItem = item;
      renderChannels();

      document.getElementById("current-title").innerText = item.name;
      document.getElementById("current-category").innerText = item.category;

      const video = document.getElementById("video-player");
      const overlay = document.getElementById("video-overlay");
      const overlayTitle = document.getElementById("overlay-title");
      const overlayLogo = document.getElementById("overlay-logo");

      overlayTitle.innerText = item.name;
      if (item.logo) {{
        overlayLogo.src = item.logo;
        overlayLogo.style.display = "block";
      }} else {{
        overlayLogo.style.display = "none";
      }}
      overlay.style.display = "flex";

      showLoading(item.name);
      await destroyCurrentPlayer();

      try {{
        const r = await fetch(`/film4k/stream/tv/${{encodeURIComponent(item.id)}}.json`);
        const data = await r.json();
        const stream = data.streams && data.streams[0];

        if (!stream || !stream.url || !stream.url.startsWith("http")) {{
          showError("Kênh tạm thời gián đoạn hoặc chưa có luồng phát.");
          return;
        }}

        currentStreamUrl = stream.url;
        console.log("Playing stream URL:", currentStreamUrl);

        const clearKey = stream.behaviorHints ? stream.behaviorHints.clearKey : null;
        const clearKeys = stream.behaviorHints ? stream.behaviorHints.clearKeys : null;
        const hasDrm = (clearKey && clearKey.key) || (clearKeys && Object.keys(clearKeys).length > 0);

        // 1. Native HLS.js Engine for .m3u8 (Zero lag, ultra smooth 50fps, adaptive bitrate)
        if (!hasDrm && window.Hls && Hls.isSupported() && !currentStreamUrl.includes(".mpd")) {{
          hlsPlayer = new Hls({{
            enableWorker: true,
            lowLatencyMode: false,
            backBufferLength: 30,
            maxBufferLength: 30,
            maxMaxBufferLength: 60,
            liveSyncDurationCount: 3,
            liveMaxLatencyDurationCount: 10,
            manifestLoadingTimeOut: 10000,
            manifestLoadingMaxRetry: 4,
            levelLoadingTimeOut: 10000,
            levelLoadingMaxRetry: 4,
            fragLoadingTimeOut: 15000,
            fragLoadingMaxRetry: 6
          }});
          hlsPlayer.loadSource(currentStreamUrl);
          hlsPlayer.attachMedia(video);
          hlsPlayer.on(Hls.Events.MANIFEST_PARSED, function() {{
            hideLoading();
            video.muted = true;
            video.play().then(() => checkMuted()).catch(e => console.log(e));
          }});
          hlsPlayer.on(Hls.Events.ERROR, function(event, data) {{
            console.warn("HLS Error:", data);
            if (data.fatal) {{
              switch (data.type) {{
                case Hls.ErrorTypes.NETWORK_ERROR:
                  hlsPlayer.startLoad();
                  break;
                case Hls.ErrorTypes.MEDIA_ERROR:
                  hlsPlayer.recoverMediaError();
                  break;
                default:
                  showError("Lỗi kết nối luồng phát HLS.");
                  break;
              }}
            }}
          }});
          return;
        }}

        // 2. Shaka Player Engine (For DASH .mpd or DRM ClearKey streams)
        if (window.shaka && shaka.Player.isBrowserSupported()) {{
          shakaPlayer = new shaka.Player(video);

          shakaPlayer.addEventListener("error", (event) => {{
            console.error("Shaka Player Error:", event.detail);
            showError("Lỗi phát luồng: " + (event.detail && event.detail.message ? event.detail.message : "Không thể tải kênh"));
          }});

          const drmConfig = {{}};
          if (clearKey && clearKey.keyId && clearKey.key) {{
            drmConfig.clearKeys = {{
              [clearKey.keyId]: clearKey.key
            }};
          }} else if (clearKeys && typeof clearKeys === "object") {{
            drmConfig.clearKeys = clearKeys;
          }}

          shakaPlayer.configure({{
            drm: drmConfig,
            streaming: {{
              lowLatencyMode: false,
              bufferingGoal: 15,
              rebufferingGoal: 4,
              bufferBehind: 30,
              retryParameters: {{
                maxAttempts: 5,
                baseDelay: 1000,
                backoffFactor: 2
              }}
            }}
          }});

          try {{
            await shakaPlayer.load(currentStreamUrl);
            hideLoading();
            video.muted = true;
            video.play().then(() => {{
              checkMuted();
            }}).catch(err => {{
              console.log("Autoplay waiting for user gesture:", err);
            }});
            return;
          }} catch (shakaErr) {{
            console.warn("Shaka load failed:", shakaErr);
          }}
        }}

        // 3. Fallback native
        video.src = currentStreamUrl;
        video.muted = true;
        video.play().then(() => {{
          hideLoading();
          checkMuted();
        }}).catch(e => console.log("Native play error:", e));

      }} catch (err) {{
        console.error("Error playing channel:", err);
        showError("Lỗi kết nối: " + err.message);
      }}
    }}

    function retryPlayback() {{
      if (activeItem) {{
        playItem(activeItem);
      }}
    }}

    function copyCurrentStreamUrl() {{
      if (!currentStreamUrl) {{
        alert("Chưa chọn kênh phát!");
        return;
      }}
      navigator.clipboard.writeText(currentStreamUrl);
      const btn = document.getElementById("btn-copy-stream");
      const old = btn.innerHTML;
      btn.innerHTML = '<i class="fa-solid fa-check"></i> Đã copy!';
      setTimeout(() => btn.innerHTML = old, 2000);
    }}

    // Video event listeners
    const videoElem = document.getElementById("video-player");
    videoElem.addEventListener("playing", () => {{
      hideLoading();
      checkMuted();
    }});
    videoElem.addEventListener("volumechange", checkMuted);

    // Initialize
    initGenres();
    renderChannels();
    // Default to VTV1 HD
    const vtv1 = CHANNELS.find(c => c.id === 'vtv1-hd') || CHANNELS[0];
    if (vtv1) {{
      playItem(vtv1);
    }}
  </script>
</body>
</html>
"""
    return HTMLResponse(content=html)



# ==================================================================
# Film4k.pl VOD HLS/APNG-Unwrapping Proxy Routes
# ==================================================================
def _validate_proxy_target(u: str, s: str, require_film4k_host_if_unsigned: bool = True) -> str:
    """Decode and validate a proxied target URL with HMAC + SSRF protection."""
    target_url = decode_proxy_url(u)
    if not target_url or not is_safe_public_url(target_url):
        raise HTTPException(status_code=403, detail="Forbidden proxy target URL")
    sig_ok = verify_proxy_token(u, s)
    if not sig_ok:
        if not require_film4k_host_if_unsigned or not is_allowed_film4k_host(target_url):
            raise HTTPException(status_code=403, detail="Invalid signature or disallowed host")
    return target_url


@film4k_router.get("/vod/hls")
@film4k_router.get("/vod/hls.m3u8")
@film4k_router.get("/film4k/vod/hls")
@film4k_router.get("/film4k/vod/hls.m3u8")
@film4k_router.get("/{api_key}/film4k/vod/hls")
@film4k_router.get("/{api_key}/film4k/vod/hls.m3u8")
async def vod_hls_proxy(request: Request, u: str = "", s: str = "", api_key: str = ""):
    """Fetch an upstream Film4k.pl HLS playlist and rewrite URLs through our APNG-unwrapping proxy."""
    target_url = _validate_proxy_target(u, s, require_film4k_host_if_unsigned=True)
    proxy_base = _get_film4k_proxy_base(request, api_key)
    client = get_vod_client()
    try:
        r = await client.get(target_url, headers=get_vod_headers(include_cookie=False))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Upstream HLS fetch failed: {exc}")

    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=f"Upstream HLS returned {r.status_code}")

    rewritten = rewrite_m3u8(r.text, str(r.url), proxy_base)
    return Response(
        content=rewritten,
        media_type="application/vnd.apple.mpegurl",
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers": "*",
            "Cache-Control": "private, max-age=300",
        },
    )


@film4k_router.get("/vod/seg")
@film4k_router.get("/vod/seg.mp4")
@film4k_router.get("/vod/seg.m4s")
@film4k_router.get("/film4k/vod/seg")
@film4k_router.get("/film4k/vod/seg.mp4")
@film4k_router.get("/film4k/vod/seg.m4s")
@film4k_router.get("/{api_key}/film4k/vod/seg")
@film4k_router.get("/{api_key}/film4k/vod/seg.mp4")
@film4k_router.get("/{api_key}/film4k/vod/seg.m4s")
async def vod_seg_proxy(u: str = "", s: str = "", api_key: str = ""):
    """Stream an upstream Film4k.pl segment while stripping its PNG/APNG wrapper on the fly."""
    target_url = _validate_proxy_target(u, s, require_film4k_host_if_unsigned=True)
    client = get_vod_client()
    headers = get_vod_headers(include_cookie=False)

    req = client.build_request("GET", target_url, headers=headers)
    try:
        resp = await client.send(req, stream=True)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Upstream segment fetch failed: {exc}")

    if resp.status_code != 200:
        status_code = resp.status_code
        await resp.aclose()
        raise HTTPException(status_code=status_code, detail=f"Upstream segment returned {status_code}")

    path_lower = urllib.parse.urlparse(target_url).path.lower()
    media_type = "video/mp2t" if path_lower.endswith(".ts") else "video/mp4"

    async def _stream_unwrapped():
        unwrapper = PngStreamUnwrapper()
        try:
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                out = unwrapper.push(chunk)
                if out:
                    yield out
            tail = unwrapper.flush()
            if tail:
                yield tail
        except (asyncio.CancelledError, GeneratorExit):
            pass
        finally:
            await resp.aclose()

    return StreamingResponse(
        _stream_unwrapped(),
        media_type=media_type,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers": "*",
            "Cache-Control": "public, max-age=3600",
        },
    )


@film4k_router.get("/vod/sub")
@film4k_router.get("/vod/sub.vtt")
@film4k_router.get("/film4k/vod/sub")
@film4k_router.get("/film4k/vod/sub.vtt")
@film4k_router.get("/{api_key}/film4k/vod/sub")
@film4k_router.get("/{api_key}/film4k/vod/sub.vtt")
async def vod_sub_proxy(u: str = "", s: str = "", api_key: str = ""):
    """Proxy plain WebVTT subtitle files from Film4k.pl with CORS headers."""
    target_url = _validate_proxy_target(u, s, require_film4k_host_if_unsigned=True)
    client = get_vod_client()
    try:
        r = await client.get(target_url, headers=get_vod_headers(include_cookie=False))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Upstream subtitle fetch failed: {exc}")

    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=f"Upstream subtitle returned {r.status_code}")

    return Response(
        content=r.content,
        media_type="text/vtt; charset=utf-8",
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers": "*",
            "Cache-Control": "public, max-age=3600",
        },
    )


async def _serve_permalink_playlist(
    request: Request,
    slug: str,
    season: Optional[int],
    episode: Optional[int],
    server: int,
    api_key: str,
) -> Response:
    watch = await fetch_vod_watch(slug)
    if not watch:
        raise HTTPException(status_code=404, detail="Film4k title not found")

    proxy_base = _get_film4k_proxy_base(request, api_key)
    built = build_title_links(watch, proxy_base=proxy_base)
    candidates = built.get("videos") or []
    if season is not None and episode is not None:
        candidates = [
            v for v in candidates
            if v.get("season") == season and v.get("episode") == episode
        ]
    if not candidates:
        raise HTTPException(status_code=404, detail="No stream found for this title/episode")

    idx = max(0, min(int(server or 0), len(candidates) - 1))
    raw_url = candidates[idx].get("raw_url") or ""
    if not raw_url or not is_allowed_film4k_host(raw_url):
        raise HTTPException(status_code=404, detail="Invalid upstream HLS URL")

    client = get_vod_client()
    try:
        r = await client.get(raw_url, headers=get_vod_headers(include_cookie=False))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Upstream master playlist fetch failed: {exc}")

    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=f"Upstream master playlist returned {r.status_code}")

    rewritten = rewrite_m3u8(r.text, str(r.url), proxy_base)
    return Response(
        content=rewritten,
        media_type="application/vnd.apple.mpegurl",
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers": "*",
            "Cache-Control": "private, max-age=120",
        },
    )


@film4k_router.get("/vod/play/{slug}/s{season}e{episode}.m3u8")
@film4k_router.get("/film4k/vod/play/{slug}/s{season}e{episode}.m3u8")
@film4k_router.get("/{api_key}/film4k/vod/play/{slug}/s{season}e{episode}.m3u8")
async def vod_play_episode(
    request: Request,
    slug: str,
    season: int,
    episode: int,
    server: int = 0,
    api_key: str = "",
):
    """Permalink HLS endpoint for a Film4k.pl series episode."""
    return await _serve_permalink_playlist(request, slug, season, episode, server, api_key)


@film4k_router.get("/vod/play/{slug}.m3u8")
@film4k_router.get("/film4k/vod/play/{slug}.m3u8")
@film4k_router.get("/{api_key}/film4k/vod/play/{slug}.m3u8")
async def vod_play_movie(
    request: Request,
    slug: str,
    server: int = 0,
    api_key: str = "",
):
    """Permalink HLS endpoint for a Film4k.pl movie."""
    return await _serve_permalink_playlist(request, slug, None, None, server, api_key)


# ==================================================================
# Film4k.pl VOD Extraction, Crawl & Export APIs
# ==================================================================
@film4k_router.get("/vod/genres")
@film4k_router.get("/film4k/vod/genres")
async def vod_genres_api():
    genres = await fetch_vod_genres()
    return JSONResponse({"genres": genres})


@film4k_router.get("/vod/browse")
@film4k_router.get("/film4k/vod/browse")
async def vod_browse_api(
    page: int = 1,
    type: str = "",
    genre: str = "",
    q: str = "",
):
    data = await fetch_vod_home(
        page=page,
        media_type=normalize_media_type(type),
        genre=genre,
        query=q,
    )
    items = []
    for it in data.get("list") or []:
        slug = str(it.get("slug") or "").strip()
        if not slug:
            continue
        items.append({
            "slug": slug,
            "title": pick_locale_value(it.get("title"), "vi") or pick_locale_value(it.get("title"), "en") or slug,
            "title_en": pick_locale_value(it.get("title"), "en"),
            "media_type": normalize_media_type(it.get("mediaType")) or "movie",
            "year": it.get("year"),
            "max_res": str(it.get("maxRes") or ""),
            "vi_dub": bool(it.get("viDub")),
            "vi_subs": bool(it.get("viSubs")),
            "score": it.get("score"),
            "poster": pick_locale_value(it.get("poster"), "vi"),
        })
    return JSONResponse({
        "page": data.get("page", page),
        "total": data.get("total", 0),
        "more": data.get("more", False),
        "items": items,
    })


@film4k_router.get("/vod/extract")
@film4k_router.get("/film4k/vod/extract")
async def vod_extract_api(request: Request, target: str = "", api_key: str = ""):
    slug = extract_slug_from_input(target)
    if not slug:
        raise HTTPException(status_code=400, detail="Missing or invalid Film4k.pl URL or slug")
    watch = await fetch_vod_watch(slug, use_cache=False)
    if not watch:
        raise HTTPException(status_code=404, detail=f"Title not found on {get_film4k_vod_base_url()}: {slug}")
    proxy_base = _get_film4k_proxy_base(request, api_key)
    built = build_title_links(watch, proxy_base=proxy_base)
    return JSONResponse(built)


@film4k_router.post("/vod/crawl/start")
@film4k_router.post("/film4k/vod/crawl/start")
async def vod_crawl_start_api(request: Request, api_key: str = ""):
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    proxy_base = _get_film4k_proxy_base(request, api_key)
    res = await crawl_manager.start(
        media_type=str(body.get("media_type") or "all"),
        genre=str(body.get("genre") or ""),
        query=str(body.get("query") or ""),
        page_from=int(body.get("page_from") or 1),
        page_to=int(body.get("page_to") or 0),
        max_titles=int(body.get("max_titles") or 0),
        concurrency=int(body.get("concurrency") or 8),
        include_adult=bool(body.get("include_adult", False)),
        proxy_base=proxy_base,
    )
    return JSONResponse(res)


@film4k_router.post("/vod/crawl/stop")
@film4k_router.post("/film4k/vod/crawl/stop")
async def vod_crawl_stop_api():
    status = await crawl_manager.stop()
    return JSONResponse(status)


@film4k_router.get("/vod/crawl/status")
@film4k_router.get("/film4k/vod/crawl/status")
async def vod_crawl_status_api():
    return JSONResponse(crawl_manager.get_status())


@film4k_router.get("/vod/crawl/results")
@film4k_router.get("/film4k/vod/crawl/results")
async def vod_crawl_results_api(
    request: Request,
    offset: int = 0,
    limit: int = 100,
    q: str = "",
    type: str = "",
    api_key: str = "",
):
    proxy_base = _get_film4k_proxy_base(request, api_key)
    return JSONResponse(
        crawl_manager.get_results(
            offset=offset,
            limit=limit,
            query=q,
            media_type=type,
            proxy_base=proxy_base,
        )
    )


@film4k_router.get("/vod/export")
@film4k_router.get("/film4k/vod/export")
async def vod_export_api(
    request: Request,
    format: str = "json",
    mode: str = "playable",
    with_title: int = 0,
    api_key: str = "",
):
    crawl_manager._ensure_loaded()
    proxy_base = _get_film4k_proxy_base(request, api_key)
    fmt = (format or "json").strip().lower()
    clean_mode = (mode or "playable").strip().lower()
    if clean_mode not in ("playable", "permalink", "raw"):
        clean_mode = "playable"

    titles = crawl_manager.titles
    if fmt == "m3u":
        content = export_m3u(titles, proxy_base=proxy_base, mode=clean_mode)
        return Response(
            content=content,
            media_type="application/vnd.apple.mpegurl; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="film4k_pl_{clean_mode}.m3u"',
                "Access-Control-Allow-Origin": "*",
            },
        )
    if fmt == "txt":
        content = export_txt(titles, proxy_base=proxy_base, mode=clean_mode, with_title=bool(with_title))
        return Response(
            content=content,
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="film4k_pl_{clean_mode}.txt"',
                "Access-Control-Allow-Origin": "*",
            },
        )
    if fmt == "ndjson":
        content = export_ndjson(titles, proxy_base=proxy_base)
        return Response(
            content=content,
            media_type="application/x-ndjson; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="film4k_pl_videos.ndjson"',
                "Access-Control-Allow-Origin": "*",
            },
        )
    payload = export_json_payload(titles, proxy_base=proxy_base)
    return Response(
        content=json.dumps(payload, ensure_ascii=False, indent=2),
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="film4k_pl_videos.json"',
            "Access-Control-Allow-Origin": "*",
        },
    )


# ==================================================================
# Film4k.pl Authenticated Session & Download Link APIs
# ==================================================================
@film4k_router.get("/vod/auth/me")
@film4k_router.get("/film4k/vod/auth/me")
async def vod_auth_me_api():
    """Return Film4k.pl auth status and download quota (never exposes raw cookie)."""
    return JSONResponse(await fetch_vod_auth_status())


@film4k_router.post("/vod/auth/cookie")
@film4k_router.post("/film4k/vod/auth/cookie")
async def vod_auth_cookie_api(request: Request):
    """Save a Film4k.pl session cookie to Config + .env and return auth status."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    raw_cookie = str((body or {}).get("cookie") or "").strip()
    if not raw_cookie:
        raise HTTPException(status_code=400, detail="Vui lòng dán cookie session=...")
    normalized = normalize_film4k_cookie(raw_cookie)
    if not normalized:
        raise HTTPException(status_code=400, detail="Cookie không hợp lệ.")
    save_film4k_cookie(normalized)
    status = await fetch_vod_auth_status(cookie_override=normalized)
    return JSONResponse({"ok": True, **status})


@film4k_router.post("/vod/auth/signin")
@film4k_router.post("/film4k/vod/auth/signin")
async def vod_auth_signin_api(request: Request):
    """Sign in to Film4k.pl via email + password (never logs/echoes credentials)."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    email = str((body or {}).get("email") or "").strip()
    password = str((body or {}).get("password") or "")
    res = await signin_film4k(email, password)
    status_code = 200 if res.get("ok") else int(res.get("status") or 400)
    if status_code < 100 or status_code > 599:
        status_code = 400
    return JSONResponse(res, status_code=status_code)


@film4k_router.post("/vod/auth/device/code")
@film4k_router.post("/film4k/vod/auth/device/code")
async def vod_auth_device_code_api():
    """Request a 6-char pairing code for https://film4k.pl/pair."""
    res = await request_film4k_device_code()
    status_code = 200 if res.get("ok") else int(res.get("status") or 502)
    return JSONResponse(res, status_code=status_code)


@film4k_router.post("/vod/auth/device/poll")
@film4k_router.post("/film4k/vod/auth/device/poll")
async def vod_auth_device_poll_api(request: Request):
    """Poll 6-char pairing code status; persists session cookie when paired."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    code = str((body or {}).get("code") or "").strip()
    res = await poll_film4k_device_code(code)
    return JSONResponse(res)


@film4k_router.get("/vod/downloads")
@film4k_router.get("/film4k/vod/downloads")
async def vod_downloads_api(target: str = ""):
    """List downloadable files for a Film4k.pl movie or series."""
    slug = extract_slug_from_input(target)
    if not slug:
        raise HTTPException(status_code=400, detail="Missing or invalid Film4k.pl URL or slug")
    title_data, auth_status = await asyncio.gather(
        fetch_vod_title(slug),
        fetch_vod_auth_status(),
    )
    if not title_data:
        raise HTTPException(status_code=404, detail=f"Title not found on {get_film4k_vod_base_url()}: {slug}")
    built = build_title_downloads(title_data)
    built["auth_signed_in"] = auth_status["signed_in"]
    built["quota"] = auth_status["quota"]
    return JSONResponse(built)


@film4k_router.post("/vod/download/link")
@film4k_router.post("/film4k/vod/download/link")
async def vod_download_link_api(request: Request):
    """Resolve a single download link via POST /api/download/link on Film4k.pl."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    slug = str(body.get("slug") or body.get("target") or "").strip()
    index = int(body.get("index") or 0)
    name = str(body.get("name") or "").strip()
    season_raw = body.get("season")
    episode_raw = body.get("episode")
    season = int(season_raw) if season_raw is not None and str(season_raw).strip() != "" else None
    episode = int(episode_raw) if episode_raw is not None and str(episode_raw).strip() != "" else None

    res = await request_film4k_download_link(
        slug=slug,
        index=index,
        name=name,
        season=season,
        episode=episode,
    )
    status_code = 200 if res.get("ok") else int(res.get("status") or 400)
    if status_code < 100 or status_code > 599:
        status_code = 400
    return JSONResponse(res, status_code=status_code)


# ==================================================================
# Dedicated Web UI: Film4k.pl All-Video Link Extractor (/film4k/videos)
# ==================================================================
@film4k_router.get("/videos", response_class=HTMLResponse)
@film4k_router.get("/extractor", response_class=HTMLResponse)
@film4k_router.get("/film4k/videos", response_class=HTMLResponse)
@film4k_router.get("/film4k/extractor", response_class=HTMLResponse)
async def film4k_videos_ui():
    base_url = get_film4k_base_url()
    html = f"""<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Film4k.pl Video Link Extractor — Lấy Toàn Bộ Link Phim & Series</title>
  <link rel="icon" href="{base_url}/favicon-32.png">
  <script src="https://cdn.jsdelivr.net/npm/hls.js@latest"></script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">
  <style>
    :root {{
      --bg: #07080c;
      --panel: #0e111a;
      --panel-2: #151a27;
      --primary: #3b82f6;
      --accent: #10b981;
      --warn: #f59e0b;
      --danger: #ef4444;
      --text: #f3f4f6;
      --muted: #9ca3af;
      --border: rgba(255, 255, 255, 0.08);
      --radius: 12px;
    }}
    * {{ margin: 0; padding: 0; box-sizing: border-box; font-family: 'Plus Jakarta Sans', sans-serif; }}
    body {{ background: var(--bg); color: var(--text); min-height: 100vh; }}
    header {{
      position: sticky; top: 0; z-index: 50; height: 62px; padding: 0 22px;
      background: rgba(14, 17, 26, 0.94); backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--border);
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
    }}
    .brand {{ display: flex; align-items: center; gap: 10px; color: #fff; text-decoration: none; font-weight: 800; font-size: 1.05rem; }}
    .brand img {{ width: 28px; height: 28px; border-radius: 6px; }}
    .badge {{ background: rgba(16, 185, 129, 0.18); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.35); font-size: 0.7rem; font-weight: 700; padding: 2px 8px; border-radius: 999px; }}
    .nav-links {{ display: flex; gap: 8px; flex-wrap: wrap; }}
    .btn {{
      border: 1px solid transparent; border-radius: 9px; padding: 8px 14px; font-size: 0.84rem;
      font-weight: 600; cursor: pointer; display: inline-flex; align-items: center; gap: 7px;
      text-decoration: none; transition: 0.15s ease; color: #fff; background: var(--panel-2);
    }}
    .btn:hover {{ filter: brightness(1.12); }}
    .btn:disabled {{ opacity: 0.45; cursor: not-allowed; }}
    .btn-primary {{ background: var(--primary); }}
    .btn-accent {{ background: var(--accent); }}
    .btn-danger {{ background: var(--danger); }}
    .btn-outline {{ background: transparent; border-color: var(--border); color: var(--text); }}
    .btn-sm {{ padding: 5px 10px; font-size: 0.76rem; border-radius: 7px; }}
    main {{ max-width: 1380px; margin: 0 auto; padding: 22px 20px 60px; }}
    .note {{
      background: rgba(59, 130, 246, 0.1); border: 1px solid rgba(59, 130, 246, 0.28);
      border-radius: var(--radius); padding: 12px 16px; font-size: 0.84rem; color: #cbd5e1;
      margin-bottom: 18px; line-height: 1.5;
    }}
    .tabs {{ display: flex; gap: 8px; margin-bottom: 18px; border-bottom: 1px solid var(--border); padding-bottom: 12px; }}
    .tab {{ background: var(--panel); border: 1px solid var(--border); color: var(--muted); padding: 9px 18px; border-radius: 10px; font-weight: 700; cursor: pointer; font-size: 0.88rem; }}
    .tab.active {{ background: var(--primary); border-color: var(--primary); color: #fff; }}
    .card {{ background: var(--panel); border: 1px solid var(--border); border-radius: var(--radius); padding: 18px; margin-bottom: 18px; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 12px; }}
    label {{ display: block; font-size: 0.76rem; color: var(--muted); margin-bottom: 5px; font-weight: 600; }}
    input, select {{
      width: 100%; background: var(--panel-2); border: 1px solid var(--border); color: var(--text);
      border-radius: 8px; padding: 9px 11px; font-size: 0.85rem; outline: none;
    }}
    input:focus, select:focus {{ border-color: var(--primary); }}
    .actions {{ display: flex; flex-wrap: wrap; gap: 9px; margin-top: 14px; align-items: center; }}
    .progress-wrap {{ background: #0a0d14; border: 1px solid var(--border); border-radius: 10px; height: 14px; overflow: hidden; margin: 12px 0 8px; }}
    .progress-bar {{ height: 100%; width: 0%; background: linear-gradient(90deg, #3b82f6, #10b981); transition: width 0.35s ease; }}
    .stats {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px; margin-top: 12px; }}
    .stat {{ background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }}
    .stat .k {{ font-size: 0.72rem; color: var(--muted); }}
    .stat .v {{ font-size: 1.2rem; font-weight: 800; margin-top: 2px; }}
    .table-wrap {{ overflow-x: auto; border: 1px solid var(--border); border-radius: 10px; margin-top: 12px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.82rem; }}
    th, td {{ padding: 10px 12px; text-align: left; border-bottom: 1px solid var(--border); vertical-align: middle; }}
    th {{ background: var(--panel-2); color: var(--muted); font-weight: 700; white-space: nowrap; }}
    tr:hover td {{ background: rgba(255, 255, 255, 0.025); }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.74rem; color: #93c5fd; word-break: break-all; max-width: 360px; }}
    .pill {{ display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 0.69rem; font-weight: 700; background: rgba(255,255,255,0.08); margin-right: 4px; }}
    .pill-4k {{ background: rgba(245, 158, 11, 0.2); color: #fbbf24; }}
    .pill-ok {{ background: rgba(16, 185, 129, 0.2); color: #34d399; }}
    .hidden {{ display: none !important; }}
    .search-results {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); gap: 12px; margin-top: 14px; }}
    .movie-card {{ background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; cursor: pointer; transition: 0.15s; }}
    .movie-card:hover {{ border-color: var(--primary); transform: translateY(-2px); }}
    .movie-card img {{ width: 100%; aspect-ratio: 2/3; object-fit: cover; background: #000; display: block; }}
    .movie-card .info {{ padding: 8px 10px; }}
    .movie-card .title {{ font-size: 0.82rem; font-weight: 700; line-height: 1.3; }}
    .movie-card .sub {{ font-size: 0.72rem; color: var(--muted); margin-top: 3px; }}
    .modal {{
      position: fixed; inset: 0; background: rgba(0, 0, 0, 0.82); backdrop-filter: blur(6px);
      display: flex; align-items: center; justify-content: center; z-index: 200; padding: 20px;
    }}
    .modal-box {{ background: var(--panel); border: 1px solid var(--border); border-radius: 14px; width: 100%; max-width: 960px; overflow: hidden; }}
    .modal-head {{ display: flex; align-items: center; justify-content: space-between; padding: 12px 16px; border-bottom: 1px solid var(--border); }}
    video {{ width: 100%; max-height: 70vh; background: #000; display: block; }}
    .toast {{
      position: fixed; bottom: 20px; right: 20px; background: #10b981; color: #052e16; font-weight: 700;
      padding: 10px 16px; border-radius: 10px; z-index: 300; font-size: 0.84rem;
    }}
  </style>
</head>
<body>
  <header>
    <a href="/dashboard" class="brand">
      <img src="{base_url}/favicon-32.png" alt="Film4k">
      <span>Film4k.pl Extractor</span>
      <span class="badge">5,200+ VOD • APNG PROXY</span>
    </a>
    <div class="nav-links">
      <a href="/film4k/tv" class="btn btn-outline"><i class="fa-solid fa-tv"></i> Live TV</a>
      <a href="/film4k/manifest.json" class="btn btn-outline" target="_blank"><i class="fa-solid fa-plug"></i> Stremio Manifest</a>
      <a href="/dashboard" class="btn btn-primary"><i class="fa-solid fa-gauge-high"></i> Dashboard</a>
    </div>
  </header>

  <main>
    <div class="note">
      <i class="fa-solid fa-circle-info" style="color:#60a5fa;"></i>
      Các phân đoạn video của <b>film4k.pl</b> được bọc trong gói <b>PNG/APNG</b> nên link gốc không phát trực tiếp được trên VLC/Stremio/ffmpeg.
      Công cụ này cung cấp cả <b>Link Playable Proxy</b> (tự động gỡ vỏ APNG theo thời gian thực), <b>Link Permalink M3U8</b> và <b>Link Gốc</b>.
    </div>

    <div class="tabs">
      <button class="tab active" id="tab-crawl-btn" onclick="switchTab('crawl')">
        <i class="fa-solid fa-database"></i> Lấy toàn bộ link trang Film4k.pl
      </button>
      <button class="tab" id="tab-quick-btn" onclick="switchTab('quick')">
        <i class="fa-solid fa-bolt"></i> Lấy link nhanh theo URL / Tìm kiếm
      </button>
      <button class="tab" id="tab-download-btn" onclick="switchTab('download')">
        <i class="fa-solid fa-download"></i> Tải Phim (Download Links)
      </button>
    </div>

    <!-- TAB 1: FULL SITE CRAWL -->
    <section id="tab-crawl">
      <div class="card">
        <div class="grid">
          <div>
            <label>Loại nội dung</label>
            <select id="c-type">
              <option value="all">Tất cả (Phim lẻ + Phim bộ)</option>
              <option value="movie">Chỉ Phim lẻ (Movie)</option>
              <option value="tv">Chỉ Phim bộ (Series)</option>
            </select>
          </div>
          <div>
            <label>Thể loại</label>
            <select id="c-genre">
              <option value="">Tất cả thể loại</option>
            </select>
          </div>
          <div>
            <label>Từ khóa (tùy chọn)</label>
            <input id="c-query" placeholder="VD: avatar, batman...">
          </div>
          <div>
            <label>Từ trang</label>
            <input id="c-from" type="number" min="1" value="1">
          </div>
          <div>
            <label>Đến trang (0 = toàn bộ)</label>
            <input id="c-to" type="number" min="0" value="0">
          </div>
          <div>
            <label>Giới hạn số phim (0 = không giới hạn)</label>
            <input id="c-max" type="number" min="0" value="0">
          </div>
          <div>
            <label>Số luồng đồng thời (1-16)</label>
            <input id="c-conc" type="number" min="1" max="16" value="8">
          </div>
          <div style="display:flex;align-items:flex-end;padding-bottom:8px;">
            <label style="display:flex;align-items:center;gap:8px;cursor:pointer;margin:0;">
              <input id="c-adult" type="checkbox" style="width:auto;">
              <span>Gồm mục 18+ (cần cookie)</span>
            </label>
          </div>
        </div>

        <div class="actions">
          <button class="btn btn-accent" id="btn-start" onclick="startCrawl()">
            <i class="fa-solid fa-play"></i> Bắt đầu quét
          </button>
          <button class="btn btn-danger" id="btn-stop" onclick="stopCrawl()" disabled>
            <i class="fa-solid fa-stop"></i> Dừng
          </button>
          <span id="c-phase" style="font-size:0.84rem;color:var(--muted);margin-left:6px;">Sẵn sàng</span>
        </div>

        <div class="progress-wrap"><div class="progress-bar" id="c-bar"></div></div>

        <div class="stats">
          <div class="stat"><div class="k">Trạng thái</div><div class="v" id="s-state">idle</div></div>
          <div class="stat"><div class="k">Trang đang quét</div><div class="v" id="s-page">0</div></div>
          <div class="stat"><div class="k">Phim đã thấy</div><div class="v" id="s-listed">0</div></div>
          <div class="stat"><div class="k">Phim đã bóc tách</div><div class="v" id="s-resolved">0</div></div>
          <div class="stat"><div class="k">Tổng link video</div><div class="v" id="s-videos" style="color:#34d399;">0</div></div>
          <div class="stat"><div class="k">Lỗi / Thời gian</div><div class="v" id="s-fail">0 / 0s</div></div>
        </div>

        <div class="actions" style="border-top:1px solid var(--border);padding-top:14px;">
          <a class="btn btn-primary btn-sm" href="/film4k/vod/export?format=json&mode=playable"><i class="fa-solid fa-file-code"></i> Tải JSON</a>
          <a class="btn btn-primary btn-sm" href="/film4k/vod/export?format=ndjson&mode=playable"><i class="fa-solid fa-bars-staggered"></i> Tải NDJSON</a>
          <a class="btn btn-accent btn-sm" href="/film4k/vod/export?format=m3u&mode=permalink"><i class="fa-solid fa-list"></i> M3U (Permalink VLC/IPTV)</a>
          <a class="btn btn-accent btn-sm" href="/film4k/vod/export?format=m3u&mode=playable"><i class="fa-solid fa-list-check"></i> M3U (Playable Proxy)</a>
          <a class="btn btn-outline btn-sm" href="/film4k/vod/export?format=txt&mode=playable"><i class="fa-solid fa-file-lines"></i> TXT Playable</a>
          <a class="btn btn-outline btn-sm" href="/film4k/vod/export?format=txt&mode=permalink"><i class="fa-solid fa-link"></i> TXT Permalink</a>
          <a class="btn btn-outline btn-sm" href="/film4k/vod/export?format=txt&mode=raw"><i class="fa-solid fa-globe"></i> TXT Link Gốc</a>
          <a class="btn btn-outline btn-sm" href="/film4k/vod/export?format=txt&mode=playable&with_title=1"><i class="fa-solid fa-table-columns"></i> TXT Kèm Tên</a>
        </div>
      </div>

      <div class="card">
        <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;justify-content:space-between;">
          <h3 style="font-size:0.96rem;">Danh sách link đã bóc tách (<span id="r-count">0</span>)</h3>
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
            <input id="r-q" placeholder="Lọc tên phim / slug / thể loại..." style="width:240px;" onkeydown="if(event.key==='Enter')loadResults(0)">
            <select id="r-type" style="width:140px;" onchange="loadResults(0)">
              <option value="">Tất cả</option>
              <option value="movie">Phim lẻ</option>
              <option value="tv">Phim bộ</option>
            </select>
            <button class="btn btn-primary btn-sm" onclick="loadResults(0)"><i class="fa-solid fa-search"></i> Lọc</button>
          </div>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Phim</th>
                <th>Tập / Server</th>
                <th>Chất lượng</th>
                <th>Playable Proxy URL</th>
                <th>Thao tác</th>
              </tr>
            </thead>
            <tbody id="r-body">
              <tr><td colspan="5" style="text-align:center;color:var(--muted);padding:24px;">Chưa có dữ liệu. Nhấn <b>Bắt đầu quét</b> ở trên.</td></tr>
            </tbody>
          </table>
        </div>
        <div class="actions" style="justify-content:space-between;">
          <button class="btn btn-outline btn-sm" id="p-prev" onclick="loadResults(Math.max(0, rOffset - 100))"><i class="fa-solid fa-chevron-left"></i> Trang trước</button>
          <span id="p-info" style="font-size:0.8rem;color:var(--muted);"></span>
          <button class="btn btn-outline btn-sm" id="p-next" onclick="loadResults(rOffset + 100)">Trang sau <i class="fa-solid fa-chevron-right"></i></button>
        </div>
      </div>
    </section>

    <!-- TAB 2: QUICK EXTRACT / SEARCH -->
    <section id="tab-quick" class="hidden">
      <div class="card">
        <div class="grid" style="grid-template-columns: 1fr auto;">
          <div>
            <label>Dán URL film4k.pl (/watch/..., /movie/...) hoặc slug</label>
            <input id="q-target" placeholder="https://film4k.pl/watch/titans" onkeydown="if(event.key==='Enter')quickExtract()">
          </div>
          <div style="display:flex;align-items:flex-end;">
            <button class="btn btn-accent" onclick="quickExtract()"><i class="fa-solid fa-wand-magic-sparkles"></i> Lấy link ngay</button>
          </div>
        </div>
        <div class="grid" style="grid-template-columns: 1fr auto; margin-top:14px;">
          <div>
            <label>Hoặc tìm kiếm theo tên phim / series trên Film4k.pl</label>
            <input id="q-search" placeholder="VD: avatar, titans, dao cua dan ngu cu..." onkeydown="if(event.key==='Enter')quickSearch()">
          </div>
          <div style="display:flex;align-items:flex-end;">
            <button class="btn btn-primary" onclick="quickSearch()"><i class="fa-solid fa-search"></i> Tìm phim</button>
          </div>
        </div>
        <div id="q-results" class="search-results"></div>
      </div>

      <div class="card hidden" id="q-detail">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
          <div>
            <h3 id="qd-title" style="font-size:1.1rem;"></h3>
            <p id="qd-meta" style="font-size:0.8rem;color:var(--muted);margin-top:4px;"></p>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn btn-primary btn-sm" onclick="jumpToDownloads()"><i class="fa-solid fa-download"></i> Xem file tải về</button>
            <button class="btn btn-accent btn-sm" onclick="copyQuickAll('playable')"><i class="fa-solid fa-copy"></i> Copy All Playable</button>
            <button class="btn btn-outline btn-sm" onclick="copyQuickAll('permalink')"><i class="fa-solid fa-link"></i> Copy All Permalink</button>
            <button class="btn btn-outline btn-sm" onclick="copyQuickAll('raw')"><i class="fa-solid fa-globe"></i> Copy All Raw</button>
            <button class="btn btn-primary btn-sm" onclick="downloadQuickM3u()"><i class="fa-solid fa-download"></i> Xuất M3U</button>
          </div>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Tập / Server</th>
                <th>Playable Proxy URL</th>
                <th>Permalink / Raw</th>
                <th>Thao tác</th>
              </tr>
            </thead>
            <tbody id="qd-body"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- TAB 3: AUTHENTICATED DOWNLOAD LINKS -->
    <section id="tab-download" class="hidden">
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
          <div>
            <h3 style="font-size:0.98rem;"><i class="fa-solid fa-user-shield" style="color:#60a5fa;"></i> Tài khoản Film4k.pl & Hạn mức tải</h3>
            <p id="dl-auth-status" style="font-size:0.82rem;color:var(--muted);margin-top:4px;">Đang kiểm tra trạng thái đăng nhập...</p>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn btn-outline btn-sm" onclick="loadAuthStatus()"><i class="fa-solid fa-rotate"></i> Làm mới</button>
            <button class="btn btn-primary btn-sm" onclick="toggleLoginBox()"><i class="fa-solid fa-key"></i> Đăng nhập / Đổi tài khoản</button>
          </div>
        </div>
        <div id="dl-quota-bar" style="margin-top:10px;font-size:0.8rem;color:#cbd5e1;" class="hidden"></div>

        <div id="dl-login-box" class="hidden" style="margin-top:14px;padding-top:14px;border-top:1px solid var(--border);">
          <div class="grid" style="grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap:16px;">
            <div style="background:var(--panel-2);border:1px solid var(--border);border-radius:10px;padding:14px;">
              <h4 style="font-size:0.86rem;margin-bottom:6px;"><i class="fa-solid fa-qrcode" style="color:#34d399;"></i> 1. Ghép đôi 6 ký tự (khuyên dùng cho Google/Telegram)</h4>
              <p style="font-size:0.76rem;color:var(--muted);margin-bottom:10px;">Lấy mã 6 ký tự rồi nhập tại <a href="{base_url}/pair" target="_blank" style="color:#60a5fa;">{base_url}/pair</a>.</p>
              <button class="btn btn-accent btn-sm" onclick="startDevicePair()" id="btn-pair"><i class="fa-solid fa-link"></i> Lấy mã ghép đôi</button>
              <div id="pair-result" class="hidden" style="margin-top:10px;">
                <div style="font-size:1.4rem;font-weight:800;letter-spacing:4px;color:#34d399;" id="pair-code"></div>
                <div style="font-size:0.76rem;color:var(--muted);margin-top:4px;" id="pair-msg"></div>
              </div>
            </div>

            <div style="background:var(--panel-2);border:1px solid var(--border);border-radius:10px;padding:14px;">
              <h4 style="font-size:0.86rem;margin-bottom:6px;"><i class="fa-solid fa-envelope" style="color:#60a5fa;"></i> 2. Email & Mật khẩu</h4>
              <label>Email</label>
              <input id="dl-email" type="email" placeholder="email@example.com" style="margin-bottom:8px;">
              <label>Mật khẩu</label>
              <input id="dl-pass" type="password" placeholder="••••••••" style="margin-bottom:10px;" onkeydown="if(event.key==='Enter')submitEmailLogin()">
              <button class="btn btn-primary btn-sm" onclick="submitEmailLogin()"><i class="fa-solid fa-right-to-bracket"></i> Đăng nhập</button>
            </div>

            <div style="background:var(--panel-2);border:1px solid var(--border);border-radius:10px;padding:14px;">
              <h4 style="font-size:0.86rem;margin-bottom:6px;"><i class="fa-solid fa-cookie-bite" style="color:#fbbf24;"></i> 3. Dán Cookie <code>session=...</code></h4>
              <p style="font-size:0.76rem;color:var(--muted);margin-bottom:8px;">Lấy từ F12 → Application → Cookies trên <b>film4k.pl</b>.</p>
              <input id="dl-cookie" type="password" placeholder="session=eyJ..." style="margin-bottom:10px;" onkeydown="if(event.key==='Enter')submitCookieLogin()">
              <button class="btn btn-outline btn-sm" onclick="submitCookieLogin()"><i class="fa-solid fa-floppy-disk"></i> Lưu Cookie</button>
            </div>
          </div>
          <div id="dl-login-msg" style="margin-top:10px;font-size:0.8rem;"></div>
        </div>
      </div>

      <div class="card">
        <div class="grid" style="grid-template-columns: 1fr auto;">
          <div>
            <label>Dán URL film4k.pl (/movie/..., /watch/..., /download/...) hoặc slug</label>
            <input id="dl-target" placeholder="https://film4k.pl/download/avatar" onkeydown="if(event.key==='Enter')loadDownloads()">
          </div>
          <div style="display:flex;align-items:flex-end;">
            <button class="btn btn-accent" onclick="loadDownloads()"><i class="fa-solid fa-file-arrow-down"></i> Lấy danh sách file tải</button>
          </div>
        </div>
        <div class="grid" style="grid-template-columns: 1fr auto; margin-top:14px;">
          <div>
            <label>Hoặc tìm kiếm phim / series để lấy link tải</label>
            <input id="dl-search" placeholder="VD: avatar, titans..." onkeydown="if(event.key==='Enter')searchForDownloads()">
          </div>
          <div style="display:flex;align-items:flex-end;">
            <button class="btn btn-primary" onclick="searchForDownloads()"><i class="fa-solid fa-search"></i> Tìm phim</button>
          </div>
        </div>
        <div id="dl-search-results" class="search-results"></div>
      </div>

      <div class="card hidden" id="dl-detail">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
          <div>
            <h3 id="dld-title" style="font-size:1.1rem;"></h3>
            <p id="dld-meta" style="font-size:0.8rem;color:var(--muted);margin-top:4px;"></p>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn btn-accent btn-sm" id="btn-dl-all" onclick="resolveAllDownloads()"><i class="fa-solid fa-bolt"></i> Lấy tất cả link</button>
            <button class="btn btn-primary btn-sm" onclick="copyAllResolvedDownloads()"><i class="fa-solid fa-copy"></i> Copy tất cả link</button>
            <button class="btn btn-outline btn-sm" onclick="exportDownloadsTxt()"><i class="fa-solid fa-file-lines"></i> Xuất TXT</button>
          </div>
        </div>
        <div id="dld-note" class="note hidden" style="margin-top:12px;margin-bottom:0;"></div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Tập / Chất lượng</th>
                <th>Tên file & Dung lượng</th>
                <th>Link tải / Trạng thái</th>
                <th>Thao tác</th>
              </tr>
            </thead>
            <tbody id="dld-body"></tbody>
          </table>
        </div>
      </div>
    </section>
  </main>

  <div id="player-modal" class="modal hidden" onclick="if(event.target===this)closePlayer()">
    <div class="modal-box">
      <div class="modal-head">
        <strong id="pm-title" style="font-size:0.92rem;">Test Player</strong>
        <button class="btn btn-danger btn-sm" onclick="closePlayer()"><i class="fa-solid fa-xmark"></i> Đóng</button>
      </div>
      <video id="pm-video" controls autoplay playsinline></video>
    </div>
  </div>
  <div id="toast" class="toast hidden"></div>

  <script>
    let rOffset = 0;
    let pollTimer = null;
    let hlsInstance = null;
    let quickData = null;
    let dlData = null;
    let dlResolved = {{}};
    let pairTimer = null;
    let authLoaded = false;

    function toast(msg) {{
      const el = document.getElementById('toast');
      el.textContent = msg;
      el.classList.remove('hidden');
      clearTimeout(el._t);
      el._t = setTimeout(() => el.classList.add('hidden'), 2000);
    }}

    function esc(s) {{
      return String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
    }}

    function copyText(txt, label) {{
      navigator.clipboard.writeText(txt).then(() => toast(label || 'Đã copy!')).catch(() => {{
        const ta = document.createElement('textarea');
        ta.value = txt; document.body.appendChild(ta); ta.select();
        document.execCommand('copy'); ta.remove();
        toast(label || 'Đã copy!');
      }});
    }}

    function switchTab(name) {{
      document.getElementById('tab-crawl').classList.toggle('hidden', name !== 'crawl');
      document.getElementById('tab-quick').classList.toggle('hidden', name !== 'quick');
      document.getElementById('tab-download').classList.toggle('hidden', name !== 'download');
      document.getElementById('tab-crawl-btn').classList.toggle('active', name === 'crawl');
      document.getElementById('tab-quick-btn').classList.toggle('active', name === 'quick');
      document.getElementById('tab-download-btn').classList.toggle('active', name === 'download');
      if (name === 'download' && !authLoaded) {{
        authLoaded = true;
        loadAuthStatus();
      }}
    }}

    function jumpToDownloads() {{
      if (!quickData || !quickData.slug) return;
      document.getElementById('dl-target').value = quickData.slug;
      switchTab('download');
      loadDownloads(quickData.slug);
    }}

    function toggleLoginBox(forceShow) {{
      const box = document.getElementById('dl-login-box');
      if (typeof forceShow === 'boolean') box.classList.toggle('hidden', !forceShow);
      else box.classList.toggle('hidden');
    }}

    function formatQuota(q) {{
      if (!q) return '';
      if (!q.direct) return 'Chế độ tải: Qua trang gate (cần mở trình duyệt để nhận link tải).';
      if (q.perDay) return `Hạn mức hôm nay: đã dùng ${{q.usedToday ?? 0}} / ${{q.perDay}} lượt tải trực tiếp.`;
      if (q.total) return `Tổng hạn mức: đã dùng ${{q.usedTotal ?? 0}} / ${{q.total}} lượt tải trực tiếp.`;
      return 'Tải trực tiếp không giới hạn lượt.';
    }}

    function renderAuthStatus(st) {{
      const el = document.getElementById('dl-auth-status');
      const qb = document.getElementById('dl-quota-bar');
      if (st && st.signed_in && st.user) {{
        const u = st.user;
        const badges = [];
        if (u.admin) badges.push('<span class="pill pill-4k">Admin</span>');
        if (u.premium) badges.push('<span class="pill pill-ok">Premium</span>');
        if (u.directDownloads) badges.push('<span class="pill pill-ok">Direct DL</span>');
        el.innerHTML = `<span style="color:#34d399;font-weight:700;">Đã đăng nhập:</span> ${{esc(u.name || '')}} (${{esc(u.email || '')}}) ${{badges.join('')}}`;
        const qText = formatQuota(st.quota);
        if (qText) {{
          qb.textContent = qText;
          qb.classList.remove('hidden');
        }} else {{
          qb.classList.add('hidden');
        }}
      }} else {{
        el.innerHTML = '<span style="color:#fbbf24;font-weight:700;">Chưa đăng nhập Film4k.pl (hoặc cookie đã hết hạn).</span> Vui lòng đăng nhập bên dưới để lấy link tải.';
        qb.classList.add('hidden');
        toggleLoginBox(true);
      }}
    }}

    async function loadAuthStatus() {{
      try {{
        const r = await fetch('/film4k/vod/auth/me');
        renderAuthStatus(await r.json());
      }} catch (e) {{
        document.getElementById('dl-auth-status').textContent = 'Không kiểm tra được trạng thái đăng nhập.';
      }}
    }}

    async function startDevicePair() {{
      if (pairTimer) {{ clearInterval(pairTimer); pairTimer = null; }}
      const resBox = document.getElementById('pair-result');
      const codeEl = document.getElementById('pair-code');
      const msgEl = document.getElementById('pair-msg');
      const btn = document.getElementById('btn-pair');
      btn.disabled = true;
      try {{
        const r = await fetch('/film4k/vod/auth/device/code', {{ method: 'POST' }});
        const d = await r.json();
        if (!d.ok || !d.code) {{
          toast(d.error || 'Không lấy được mã ghép đôi');
          return;
        }}
        resBox.classList.remove('hidden');
        codeEl.textContent = d.code;
        msgEl.innerHTML = `Nhập mã tại <a href="${{esc(d.pair_url)}}" target="_blank" style="color:#60a5fa;">${{esc(d.pair_url)}}</a>. Đang chờ xác nhận...`;
        pairTimer = setInterval(async () => {{
          try {{
            const pr = await fetch('/film4k/vod/auth/device/poll', {{
              method: 'POST',
              headers: {{ 'Content-Type': 'application/json' }},
              body: JSON.stringify({{ code: d.code }}),
            }});
            const pd = await pr.json();
            if (pd.paired) {{
              clearInterval(pairTimer); pairTimer = null;
              msgEl.innerHTML = '<span style="color:#34d399;font-weight:700;">Ghép đôi thành công!</span>';
              renderAuthStatus(pd);
              toggleLoginBox(false);
              toast('Đăng nhập Film4k.pl thành công!');
            }} else if (pd.expired || pd.ok === false) {{
              clearInterval(pairTimer); pairTimer = null;
              msgEl.innerHTML = `<span style="color:#f87171;">${{esc(pd.error || 'Mã đã hết hạn')}}</span>`;
            }}
          }} catch (e) {{}}
        }}, 2500);
      }} catch (e) {{
        toast('Lỗi lấy mã ghép đôi');
      }} finally {{
        btn.disabled = false;
      }}
    }}

    async function submitEmailLogin() {{
      const email = document.getElementById('dl-email').value.trim();
      const password = document.getElementById('dl-pass').value;
      const msg = document.getElementById('dl-login-msg');
      msg.textContent = 'Đang đăng nhập...';
      msg.style.color = '#9ca3af';
      try {{
        const r = await fetch('/film4k/vod/auth/signin', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ email, password }}),
        }});
        const d = await r.json();
        if (d.ok) {{
          document.getElementById('dl-pass').value = '';
          msg.textContent = 'Đăng nhập thành công!';
          msg.style.color = '#34d399';
          renderAuthStatus(d);
          toggleLoginBox(false);
        }} else {{
          msg.textContent = d.error || 'Đăng nhập thất bại.';
          msg.style.color = '#f87171';
        }}
      }} catch (e) {{
        msg.textContent = 'Lỗi kết nối.';
        msg.style.color = '#f87171';
      }}
    }}

    async function submitCookieLogin() {{
      const cookie = document.getElementById('dl-cookie').value.trim();
      const msg = document.getElementById('dl-login-msg');
      if (!cookie) return;
      msg.textContent = 'Đang lưu cookie...';
      msg.style.color = '#9ca3af';
      try {{
        const r = await fetch('/film4k/vod/auth/cookie', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ cookie }}),
        }});
        const d = await r.json();
        if (d.ok) {{
          document.getElementById('dl-cookie').value = '';
          renderAuthStatus(d);
          if (d.signed_in) {{
            msg.textContent = 'Cookie hợp lệ, đã lưu vào .env!';
            msg.style.color = '#34d399';
            toggleLoginBox(false);
          }} else {{
            msg.textContent = 'Đã lưu cookie nhưng Film4k.pl báo chưa đăng nhập (cookie hết hạn hoặc sai).';
            msg.style.color = '#fbbf24';
          }}
        }} else {{
          msg.textContent = d.detail || d.error || 'Không lưu được cookie.';
          msg.style.color = '#f87171';
        }}
      }} catch (e) {{
        msg.textContent = 'Lỗi kết nối.';
        msg.style.color = '#f87171';
      }}
    }}

    async function searchForDownloads() {{
      const q = document.getElementById('dl-search').value.trim();
      if (!q) return;
      const box = document.getElementById('dl-search-results');
      box.innerHTML = '<p style="color:var(--muted);font-size:0.84rem;">Đang tìm kiếm...</p>';
      const r = await fetch(`/film4k/vod/browse?page=1&q=${{encodeURIComponent(q)}}`);
      const d = await r.json();
      const items = d.items || [];
      if (!items.length) {{
        box.innerHTML = '<p style="color:var(--muted);font-size:0.84rem;">Không tìm thấy phim phù hợp.</p>';
        return;
      }}
      box.innerHTML = items.map(it => `
        <div class="movie-card" onclick='loadDownloads(${{JSON.stringify(it.slug)}})'>
          <img src="${{esc(it.poster)}}" alt="" loading="lazy">
          <div class="info">
            <div class="title">${{esc(it.title)}}</div>
            <div class="sub">${{it.media_type === 'tv' ? 'Series' : 'Movie'}} • ${{esc(it.year || '')}} ${{esc(it.max_res || '')}}</div>
          </div>
        </div>
      `).join('');
    }}

    async function loadDownloads(targetOverride) {{
      const target = (targetOverride || document.getElementById('dl-target').value).trim();
      if (!target) return;
      document.getElementById('dl-target').value = target;
      const r = await fetch(`/film4k/vod/downloads?target=${{encodeURIComponent(target)}}`);
      if (!r.ok) {{
        toast('Không tìm thấy phim!');
        return;
      }}
      dlData = await r.json();
      dlResolved = {{}};
      document.getElementById('dl-detail').classList.remove('hidden');
      document.getElementById('dld-title').textContent = `${{dlData.title}} (${{dlData.year || ''}})`;
      document.getElementById('dld-meta').textContent = `${{dlData.media_type === 'tv' ? 'Series' : 'Movie'}} • ${{dlData.file_count}} file tải về`;
      if (dlData.quota) {{
        const qb = document.getElementById('dl-quota-bar');
        qb.textContent = formatQuota(dlData.quota);
        qb.classList.remove('hidden');
      }}
      const note = document.getElementById('dld-note');
      if (!dlData.auth_signed_in) {{
        note.innerHTML = '<b>Chưa đăng nhập Film4k.pl</b> — danh sách file tải bị ẩn khi chưa có session hợp lệ. Hãy đăng nhập ở thẻ tài khoản phía trên rồi tải lại.';
        note.classList.remove('hidden');
      }} else if (!dlData.file_count) {{
        note.textContent = 'Phim này hiện chưa có file tải về trên Film4k.pl.';
        note.classList.remove('hidden');
      }} else {{
        note.classList.add('hidden');
      }}
      renderDownloadsTable();
      document.getElementById('dl-detail').scrollIntoView({{ behavior: 'smooth' }});
    }}

    function renderDownloadsTable() {{
      const tbody = document.getElementById('dld-body');
      const files = (dlData && dlData.files) || [];
      if (!files.length) {{
        tbody.innerHTML = '<tr><td colspan="4" style="text-align:center;color:var(--muted);padding:20px;">Không có file tải nào.</td></tr>';
        return;
      }}
      tbody.innerHTML = files.map((f, idx) => {{
        const ep = (f.season != null && f.episode != null) ? `S${{String(f.season).padStart(2,'0')}}E${{String(f.episode).padStart(2,'0')}} ${{f.episode_title || ''}}` : 'Movie';
        const resCls = f.is_cam ? '' : 'pill-ok';
        const res = dlResolved[idx];
        let statusHtml = '<span style="color:var(--muted);font-size:0.76rem;">Chưa lấy link</span>';
        if (res) {{
          if (res.ok && res.url) {{
            statusHtml = `<div class="mono">${{esc(res.url)}}</div>
              <div style="margin-top:5px;display:flex;gap:6px;flex-wrap:wrap;">
                <a class="btn btn-accent btn-sm" href="${{esc(res.url)}}" target="_blank" rel="noreferrer"><i class="fa-solid fa-download"></i> Tải ngay</a>
                <button class="btn btn-primary btn-sm" onclick='copyText(${{JSON.stringify(res.url)}}, "Đã copy link tải!")'>Copy</button>
              </div>`;
          }} else if (res.ok && res.gate_url) {{
            statusHtml = `<div style="color:#fbbf24;font-size:0.76rem;">${{esc(res.note || 'Cần mở trang gate trên trình duyệt.')}}</div>
              <div style="margin-top:5px;display:flex;gap:6px;flex-wrap:wrap;">
                <a class="btn btn-primary btn-sm" href="${{esc(res.gate_url)}}" target="_blank" rel="noreferrer"><i class="fa-solid fa-up-right-from-square"></i> Mở trang Gate</a>
                <button class="btn btn-outline btn-sm" onclick='copyText(${{JSON.stringify(res.gate_url)}}, "Đã copy link gate!")'>Copy Gate</button>
              </div>`;
          }} else {{
            statusHtml = `<span style="color:#f87171;font-size:0.78rem;">${{esc(res.error || 'Lỗi')}}</span>`;
          }}
        }} else if (f.direct_url) {{
          statusHtml = `<div class="mono">${{esc(f.direct_url)}}</div>`;
        }}
        return `<tr>
          <td><strong>${{esc(ep)}}</strong><div style="margin-top:3px;">${{f.resolution ? `<span class="pill ${{resCls}}">${{esc(f.resolution)}}</span>` : ''}}</div></td>
          <td><div style="word-break:break-word;">${{esc(f.name || 'Download')}}</div><div style="font-size:0.72rem;color:var(--muted);margin-top:2px;">${{esc(f.size_text || '')}}</div></td>
          <td>${{statusHtml}}</td>
          <td style="white-space:nowrap;">
            <button class="btn btn-accent btn-sm" onclick="resolveOneDownload(${{idx}})"><i class="fa-solid fa-link"></i> Lấy link tải</button>
          </td>
        </tr>`;
      }}).join('');
    }}

    async function resolveOneDownload(idx) {{
      if (!dlData || !dlData.files || !dlData.files[idx]) return null;
      const f = dlData.files[idx];
      const payload = {{ slug: f.slug, index: f.index }};
      if (f.name) payload.name = f.name;
      if (f.season != null) payload.season = f.season;
      if (f.episode != null) payload.episode = f.episode;
      const r = await fetch('/film4k/vod/download/link', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify(payload),
      }});
      const d = await r.json();
      dlResolved[idx] = d;
      if (d.quota) {{
        const qb = document.getElementById('dl-quota-bar');
        qb.textContent = formatQuota(d.quota);
        qb.classList.remove('hidden');
      }}
      renderDownloadsTable();
      return d;
    }}

    async function resolveAllDownloads() {{
      if (!dlData || !(dlData.files || []).length) return;
      const btn = document.getElementById('btn-dl-all');
      btn.disabled = true;
      try {{
        for (let i = 0; i < dlData.files.length; i++) {{
          const res = await resolveOneDownload(i);
          if (res && !res.ok && (res.status === 401 || res.status === 429)) {{
            toast(res.error || 'Đã dừng lấy link.');
            break;
          }}
          if (i < dlData.files.length - 1) {{
            await new Promise(r => setTimeout(r, 400));
          }}
        }}
      }} finally {{
        btn.disabled = false;
      }}
    }}

    function _collectResolvedDownloadLinks() {{
      const out = [];
      const files = (dlData && dlData.files) || [];
      for (let i = 0; i < files.length; i++) {{
        const res = dlResolved[i];
        const link = (res && (res.url || res.gate_url)) || files[i].direct_url || '';
        if (link) out.push(link);
      }}
      return out;
    }}

    function copyAllResolvedDownloads() {{
      const links = _collectResolvedDownloadLinks();
      if (!links.length) {{
        toast('Chưa có link tải nào được lấy.');
        return;
      }}
      copyText(links.join('\\n'), `Đã copy ${{links.length}} link tải!`);
    }}

    function exportDownloadsTxt() {{
      const links = _collectResolvedDownloadLinks();
      if (!links.length) {{
        toast('Chưa có link tải nào để xuất.');
        return;
      }}
      const blob = new Blob([links.join('\\n') + '\\n'], {{ type: 'text/plain;charset=utf-8' }});
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `${{(dlData && dlData.slug) || 'film4k'}}_downloads.txt`;
      a.click();
    }}

    function playUrl(url, title) {{
      const modal = document.getElementById('player-modal');
      const video = document.getElementById('pm-video');
      document.getElementById('pm-title').textContent = title || 'Test Player';
      modal.classList.remove('hidden');
      if (hlsInstance) {{ hlsInstance.destroy(); hlsInstance = null; }}
      if (window.Hls && Hls.isSupported()) {{
        hlsInstance = new Hls({{ enableWorker: true, maxBufferLength: 30 }});
        hlsInstance.loadSource(url);
        hlsInstance.attachMedia(video);
        hlsInstance.on(Hls.Events.MANIFEST_PARSED, () => video.play().catch(() => {{}}));
      }} else {{
        video.src = url;
        video.play().catch(() => {{}});
      }}
    }}

    function closePlayer() {{
      const modal = document.getElementById('player-modal');
      const video = document.getElementById('pm-video');
      video.pause();
      if (hlsInstance) {{ hlsInstance.destroy(); hlsInstance = null; }}
      video.removeAttribute('src');
      video.load();
      modal.classList.add('hidden');
    }}

    async function loadGenres() {{
      try {{
        const r = await fetch('/film4k/vod/genres');
        const d = await r.json();
        const sel = document.getElementById('c-genre');
        (d.genres || []).forEach(g => {{
          const opt = document.createElement('option');
          opt.value = g.name;
          opt.textContent = `${{g.name}} (${{g.count}})`;
          sel.appendChild(opt);
        }});
      }} catch (e) {{}}
    }}

    async function startCrawl() {{
      const body = {{
        media_type: document.getElementById('c-type').value,
        genre: document.getElementById('c-genre').value,
        query: document.getElementById('c-query').value.trim(),
        page_from: parseInt(document.getElementById('c-from').value || '1', 10),
        page_to: parseInt(document.getElementById('c-to').value || '0', 10),
        max_titles: parseInt(document.getElementById('c-max').value || '0', 10),
        concurrency: parseInt(document.getElementById('c-conc').value || '8', 10),
        include_adult: document.getElementById('c-adult').checked,
      }};
      const r = await fetch('/film4k/vod/crawl/start', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify(body),
      }});
      const d = await r.json();
      updateStatusUI(d.status || d);
      ensurePolling();
    }}

    async function stopCrawl() {{
      const r = await fetch('/film4k/vod/crawl/stop', {{ method: 'POST' }});
      updateStatusUI(await r.json());
      loadResults(0);
    }}

    function updateStatusUI(st) {{
      document.getElementById('s-state').textContent = st.state || 'idle';
      document.getElementById('s-page').textContent = st.current_page || 0;
      document.getElementById('s-listed').textContent = st.total_listed || 0;
      document.getElementById('s-resolved').textContent = st.resolved_titles || 0;
      document.getElementById('s-videos').textContent = st.total_videos || 0;
      document.getElementById('s-fail').textContent = `${{st.failed_titles || 0}} / ${{st.elapsed_sec || 0}}s`;
      document.getElementById('c-phase').textContent = st.phase_message || '';
      document.getElementById('btn-start').disabled = !!st.running;
      document.getElementById('btn-stop').disabled = !st.running;
      let pct = 0;
      if (st.state === 'completed') pct = 100;
      else if (st.state === 'resolving' && st.total_listed > 0) pct = Math.min(99, Math.round(((st.resolved_titles + st.failed_titles) / st.total_listed) * 100));
      else if (st.state === 'listing' && st.total_reported > 0) pct = Math.min(40, Math.round((st.total_listed / st.total_reported) * 40));
      document.getElementById('c-bar').style.width = pct + '%';
    }}

    function ensurePolling() {{
      if (pollTimer) return;
      pollTimer = setInterval(async () => {{
        try {{
          const r = await fetch('/film4k/vod/crawl/status');
          const st = await r.json();
          updateStatusUI(st);
          if (!st.running) {{
            clearInterval(pollTimer);
            pollTimer = null;
            loadResults(0);
          }} else if ((st.resolved_titles || 0) > 0 && st.resolved_titles % 10 === 0) {{
            loadResults(rOffset);
          }}
        }} catch (e) {{}}
      }}, 1500);
    }}

    async function loadResults(offset) {{
      rOffset = Math.max(0, offset || 0);
      const q = document.getElementById('r-q').value.trim();
      const t = document.getElementById('r-type').value;
      const r = await fetch(`/film4k/vod/crawl/results?offset=${{rOffset}}&limit=100&q=${{encodeURIComponent(q)}}&type=${{encodeURIComponent(t)}}`);
      const d = await r.json();
      document.getElementById('r-count').textContent = `${{d.total_videos}} video / ${{d.total_titles}} phim`;
      const tbody = document.getElementById('r-body');
      const items = d.items || [];
      if (!items.length) {{
        tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:var(--muted);padding:24px;">Không có kết quả nào.</td></tr>';
      }} else {{
        tbody.innerHTML = items.map(v => {{
          const ep = (v.season != null && v.episode != null) ? `S${{String(v.season).padStart(2,'0')}}E${{String(v.episode).padStart(2,'0')}}` : 'Full';
          const resCls = (v.max_res || '').toLowerCase().includes('4k') || (v.max_res || '').includes('2160') ? 'pill-4k' : 'pill-ok';
          const safeTitle = esc(`${{v.title}} ${{ep}}`);
          return `<tr>
            <td><strong>${{esc(v.title)}}</strong><div style="font-size:0.72rem;color:var(--muted);">${{esc(v.slug)}} ${{v.year ? '• ' + esc(v.year) : ''}}</div></td>
            <td><span class="pill">${{esc(ep)}}</span><div style="font-size:0.72rem;color:var(--muted);margin-top:3px;">${{esc(v.server)}}</div></td>
            <td><span class="pill ${{resCls}}">${{esc(v.max_res || 'HD')}}</span>${{v.vi_dub ? '<span class="pill">LT</span>' : ''}}${{v.vi_subs ? '<span class="pill">VS</span>' : ''}}</td>
            <td class="mono">${{esc(v.playable_url)}}</td>
            <td style="white-space:nowrap;">
              <button class="btn btn-accent btn-sm" onclick='playUrl(${{JSON.stringify(v.playable_url)}}, ${{JSON.stringify(v.title + " " + ep)}})'><i class="fa-solid fa-play"></i></button>
              <button class="btn btn-primary btn-sm" onclick='copyText(${{JSON.stringify(v.playable_url)}}, "Đã copy Playable!")'>Proxy</button>
              <button class="btn btn-outline btn-sm" onclick='copyText(${{JSON.stringify(v.permalink_url)}}, "Đã copy Permalink!")'>Perm</button>
              <button class="btn btn-outline btn-sm" onclick='copyText(${{JSON.stringify(v.raw_url)}}, "Đã copy Raw!")'>Raw</button>
            </td>
          </tr>`;
        }}).join('');
      }}
      document.getElementById('p-info').textContent = d.total_videos ? `Hiển thị ${{rOffset + 1}}–${{Math.min(rOffset + items.length, d.total_videos)}} / ${{d.total_videos}}` : '';
      document.getElementById('p-prev').disabled = rOffset <= 0;
      document.getElementById('p-next').disabled = (rOffset + 100) >= d.total_videos;
    }}

    async function quickSearch() {{
      const q = document.getElementById('q-search').value.trim();
      if (!q) return;
      const box = document.getElementById('q-results');
      box.innerHTML = '<p style="color:var(--muted);font-size:0.84rem;">Đang tìm kiếm...</p>';
      const r = await fetch(`/film4k/vod/browse?page=1&q=${{encodeURIComponent(q)}}`);
      const d = await r.json();
      const items = d.items || [];
      if (!items.length) {{
        box.innerHTML = '<p style="color:var(--muted);font-size:0.84rem;">Không tìm thấy phim phù hợp.</p>';
        return;
      }}
      box.innerHTML = items.map(it => `
        <div class="movie-card" onclick='extractSlug(${{JSON.stringify(it.slug)}})'>
          <img src="${{esc(it.poster)}}" alt="" loading="lazy">
          <div class="info">
            <div class="title">${{esc(it.title)}}</div>
            <div class="sub">${{it.media_type === 'tv' ? 'Series' : 'Movie'}} • ${{esc(it.year || '')}} ${{esc(it.max_res || '')}}</div>
          </div>
        </div>
      `).join('');
    }}

    async function quickExtract() {{
      const target = document.getElementById('q-target').value.trim();
      if (!target) return;
      await extractSlug(target);
    }}

    async function extractSlug(target) {{
      const r = await fetch(`/film4k/vod/extract?target=${{encodeURIComponent(target)}}`);
      if (!r.ok) {{
        toast('Không tìm thấy phim!');
        return;
      }}
      quickData = await r.json();
      document.getElementById('q-detail').classList.remove('hidden');
      document.getElementById('qd-title').textContent = `${{quickData.title}} (${{quickData.year || ''}})`;
      document.getElementById('qd-meta').textContent = `${{quickData.media_type === 'tv' ? 'Series' : 'Movie'}} • ${{quickData.video_count}} link video • ${{quickData.max_res || 'HD'}} • ${{(quickData.genres || []).join(', ')}}`;
      const tbody = document.getElementById('qd-body');
      tbody.innerHTML = (quickData.videos || []).map(v => {{
        const ep = (v.season != null && v.episode != null) ? `S${{String(v.season).padStart(2,'0')}}E${{String(v.episode).padStart(2,'0')}} ${{v.episode_title || ''}}` : 'Full Movie';
        return `<tr>
          <td><strong>${{esc(ep)}}</strong><div style="font-size:0.72rem;color:var(--muted);">${{esc(v.server)}}</div></td>
          <td class="mono">${{esc(v.playable_url)}}</td>
          <td>
            <div class="mono" style="color:#6ee7b7;">${{esc(v.permalink_url)}}</div>
            <div class="mono" style="color:#9ca3af;margin-top:4px;">${{esc(v.raw_url)}}</div>
          </td>
          <td style="white-space:nowrap;">
            <button class="btn btn-accent btn-sm" onclick='playUrl(${{JSON.stringify(v.playable_url)}}, ${{JSON.stringify(quickData.title + " " + ep)}})'><i class="fa-solid fa-play"></i></button>
            <button class="btn btn-primary btn-sm" onclick='copyText(${{JSON.stringify(v.playable_url)}}, "Đã copy Playable!")'>Proxy</button>
            <button class="btn btn-outline btn-sm" onclick='copyText(${{JSON.stringify(v.permalink_url)}}, "Đã copy Permalink!")'>Perm</button>
            <button class="btn btn-outline btn-sm" onclick='copyText(${{JSON.stringify(v.raw_url)}}, "Đã copy Raw!")'>Raw</button>
          </td>
        </tr>`;
      }}).join('');
      document.getElementById('q-detail').scrollIntoView({{ behavior: 'smooth' }});
    }}

    function copyQuickAll(mode) {{
      if (!quickData || !(quickData.videos || []).length) return;
      const key = mode === 'raw' ? 'raw_url' : (mode === 'permalink' ? 'permalink_url' : 'playable_url');
      const lines = quickData.videos.map(v => v[key]).filter(Boolean).join('\\n');
      copyText(lines, `Đã copy ${{quickData.videos.length}} link (${{mode}})!`);
    }}

    function downloadQuickM3u() {{
      if (!quickData || !(quickData.videos || []).length) return;
      const lines = ['#EXTM3U'];
      for (const v of quickData.videos) {{
        const ep = (v.season != null && v.episode != null) ? ` S${{String(v.season).padStart(2,'0')}}E${{String(v.episode).padStart(2,'0')}}` : '';
        lines.push(`#EXTINF:-1 tvg-logo="${{v.poster || ''}}",${{v.title}}${{ep}} [${{v.server}}]`);
        lines.push(v.permalink_url || v.playable_url || v.raw_url);
      }}
      const blob = new Blob([lines.join('\\n') + '\\n'], {{ type: 'application/vnd.apple.mpegurl' }});
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `${{quickData.slug || 'film4k'}}.m3u`;
      a.click();
    }}

    // Init
    loadGenres();
    fetch('/film4k/vod/crawl/status').then(r => r.json()).then(st => {{
      updateStatusUI(st);
      if (st.running) ensurePolling();
      loadResults(0);
    }});
  </script>
</body>
</html>
"""
    return HTMLResponse(content=html)

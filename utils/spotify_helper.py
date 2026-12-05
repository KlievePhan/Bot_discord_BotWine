from __future__ import annotations

import http.cookiejar
import json
import logging
import re
from typing import Any

import requests

from config import get_spotify_cookies_path

log = logging.getLogger("music_bot.spotify")

_SPOTIFY_URL_HINT = re.compile(
    r"^(?:https?://(?:open\.spotify\.com|spotify\.link|spoti\.fi)/|spotify:(?:track|playlist|album):)",
    re.IGNORECASE,
)
_SPOTIFY_CANONICAL_RE = re.compile(
    r"open\.spotify\.com/(?:intl-[a-z0-9-]+/)?(track|playlist|album)/([A-Za-z0-9]+)",
    re.IGNORECASE,
)
_SPOTIFY_URI_RE = re.compile(
    r"^spotify:(track|playlist|album):([A-Za-z0-9]+)$",
    re.IGNORECASE,
)
_NEXT_DATA_RE = re.compile(
    r'<script\s+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)

_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def is_spotify_url(query: str) -> bool:
    """Kiểm tra xem chuỗi người dùng nhập có phải link/URI Spotify không."""
    return bool(_SPOTIFY_URL_HINT.match(query.strip()))


def _clean_text(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def _build_session() -> requests.Session:
    """Tạo requests Session kèm nạp tự động spotify_cookies.txt (định dạng Netscape) nếu có."""
    session = requests.Session()
    session.headers.update(_HTTP_HEADERS)

    cookies_path = get_spotify_cookies_path()
    if cookies_path:
        jar = http.cookiejar.MozillaCookieJar()
        try:
            jar.load(cookies_path, ignore_discard=True, ignore_expires=True)
            session.cookies.update(jar)
            log.debug("Đã nạp Spotify cookies từ %s (%d mục)", cookies_path, len(jar))
        except Exception as exc:
            log.warning("Không thể đọc spotify_cookies.txt (%s): %s", cookies_path, exc)

    return session


def _parse_spotify_target(raw_url: str, session: requests.Session | None = None) -> tuple[str, str] | None:
    cleaned = raw_url.strip()

    uri_match = _SPOTIFY_URI_RE.match(cleaned)
    if uri_match:
        return uri_match.group(1).lower(), uri_match.group(2)

    direct_match = _SPOTIFY_CANONICAL_RE.search(cleaned)
    if direct_match:
        return direct_match.group(1).lower(), direct_match.group(2)

    # Xử lý link rút gọn (spotify.link / spoti.fi) bằng cách theo dõi chuyển hướng
    if "spotify.link" in cleaned.lower() or "spoti.fi" in cleaned.lower():
        client = session or _build_session()
        try:
            resp = client.get(cleaned, allow_redirects=True, timeout=12)
            resolved_match = _SPOTIFY_CANONICAL_RE.search(resp.url)
            if resolved_match:
                return resolved_match.group(1).lower(), resolved_match.group(2)
        except requests.RequestException as exc:
            raise ValueError(f"Không thể mở link rút gọn Spotify: {exc}") from exc

    return None


def _pick_thumbnail(entity: dict[str, Any]) -> str | None:
    candidates: list[dict[str, Any]] = []

    cover_art = entity.get("coverArt")
    if isinstance(cover_art, dict) and isinstance(cover_art.get("sources"), list):
        candidates.extend(c for c in cover_art["sources"] if isinstance(c, dict) and c.get("url"))

    vis = entity.get("visualIdentity")
    if isinstance(vis, dict) and isinstance(vis.get("image"), list):
        candidates.extend(c for c in vis["image"] if isinstance(c, dict) and c.get("url"))

    if not candidates:
        return None

    # Ưu tiên ảnh có kích thước lớn nhất
    candidates.sort(key=lambda item: int(item.get("maxWidth") or item.get("width") or 0), reverse=True)
    return str(candidates[0]["url"])


def _extract_embed_entity(kind: str, spotify_id: str, session: requests.Session) -> dict[str, Any]:
    embed_url = f"https://open.spotify.com/embed/{kind}/{spotify_id}"
    try:
        resp = session.get(embed_url, timeout=15)
    except requests.RequestException as exc:
        raise ValueError(f"Không thể kết nối tới Spotify: {exc}") from exc

    if resp.status_code == 404:
        raise ValueError(
            "Không tìm thấy bài hát hoặc playlist Spotify này (có thể link sai hoặc playlist đang để Riêng tư)."
        )
    if resp.status_code != 200:
        raise ValueError(f"Spotify trả về mã lỗi HTTP {resp.status_code}.")

    match = _NEXT_DATA_RE.search(resp.text)
    if not match:
        raise ValueError("Không thể đọc dữ liệu từ trang Spotify Embed (có thể playlist riêng tư).")

    try:
        payload = json.loads(match.group(1))
        entity = payload["props"]["pageProps"]["state"]["data"]["entity"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ValueError("Cấu trúc dữ liệu Spotify không hợp lệ hoặc playlist đang ở chế độ riêng tư.") from exc

    if not isinstance(entity, dict):
        raise ValueError("Không tìm thấy thông tin bài hát từ link Spotify.")
    return entity


def extract_spotify_items(url: str, max_items: int = 100) -> list[dict[str, Any]]:
    """
    Trích xuất metadata bài hát / playlist / album từ Spotify Embed (không cần API key).
    Mỗi phần tử trả về kèm `search_query` để yt-dlp tự tìm đúng luồng âm thanh trên YouTube khi phát.
    """
    session = _build_session()
    parsed = _parse_spotify_target(url, session=session)
    if not parsed:
        raise ValueError(
            "Link Spotify không được hỗ trợ. Bot hỗ trợ link **bài hát (track)**, **playlist** và **album**."
        )

    kind, spotify_id = parsed
    entity = _extract_embed_entity(kind, spotify_id, session=session)
    cover_thumb = _pick_thumbnail(entity)

    if kind == "track":
        title = _clean_text(entity.get("name") or entity.get("title"))
        if not title:
            raise ValueError("Không đọc được tên bài hát từ link Spotify.")

        raw_artists = entity.get("artists") or []
        artist_names = [
            _clean_text(a.get("name"))
            for a in raw_artists
            if isinstance(a, dict) and a.get("name")
        ]
        artists_str = ", ".join(artist_names)
        display_title = f"{artists_str} - {title}" if artists_str else title
        search_term = f"{artists_str} - {title} audio" if artists_str else f"{title} audio"

        duration_ms = entity.get("duration")
        duration = int(duration_ms // 1000) if isinstance(duration_ms, (int, float)) and duration_ms > 0 else None

        return [
            {
                "display_title": display_title,
                "uploader": f"Spotify • {artists_str}" if artists_str else "Spotify",
                "webpage_url": f"https://open.spotify.com/track/{spotify_id}",
                "duration": duration,
                "thumbnail": cover_thumb,
                "search_query": f"ytsearch1:{search_term}",
            }
        ]

    # Playlist hoặc Album
    track_list = entity.get("trackList") or []
    if not isinstance(track_list, list) or not track_list:
        raise ValueError("Playlist/Album Spotify này không có bài hát công khai nào.")

    items: list[dict[str, Any]] = []
    for entry in track_list:
        if len(items) >= max_items:
            break
        if not isinstance(entry, dict):
            continue

        title = _clean_text(entry.get("title") or entry.get("name"))
        if not title:
            continue

        artists_str = _clean_text(entry.get("subtitle"))
        display_title = f"{artists_str} - {title}" if artists_str else title
        search_term = f"{artists_str} - {title} audio" if artists_str else f"{title} audio"

        uri = str(entry.get("uri") or "")
        track_id = uri.rsplit(":", 1)[-1] if uri.startswith("spotify:track:") else ""
        webpage_url = (
            f"https://open.spotify.com/track/{track_id}"
            if track_id
            else f"https://open.spotify.com/{kind}/{spotify_id}"
        )

        duration_ms = entry.get("duration")
        duration = int(duration_ms // 1000) if isinstance(duration_ms, (int, float)) and duration_ms > 0 else None

        items.append(
            {
                "display_title": display_title,
                "uploader": f"Spotify • {artists_str}" if artists_str else "Spotify",
                "webpage_url": webpage_url,
                "duration": duration,
                "thumbnail": cover_thumb,
                "search_query": f"ytsearch1:{search_term}",
            }
        )

    if not items:
        raise ValueError("Không trích xuất được bài hát nào từ playlist/album Spotify này.")

    return items

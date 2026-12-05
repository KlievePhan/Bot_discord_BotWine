from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import shutil
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

import discord
import yt_dlp

from config import BASE_DIR, get_cookies_path
from utils.spotify_helper import extract_spotify_items, is_spotify_url

log = logging.getLogger("music_bot.extractor")

# ThreadPool riêng để tác vụ mạng của yt-dlp không làm nghẽn vòng lặp sự kiện Discord
_YTDLP_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ytdlp_worker")

# Cache gợi ý tìm kiếm Autocomplete trong 60 giây để phản hồi cực nhanh
_AUTOCOMPLETE_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_CACHE_TTL_SECONDS = 60.0
_STREAM_URL_TTL_SECONDS = 600.0  # Lấy lại link stream nếu chờ quá 10 phút trong Queue

_URL_REGEX = re.compile(r"^https?://", re.IGNORECASE)
_HAS_NODE_RUNTIME = shutil.which("node") is not None
_PREFER_AUTH_COOKIES = os.getenv("FORCE_COOKIES", "").strip().lower() in ("1", "true", "yes")


def _local_qjs_path() -> Path:
    return BASE_DIR / ".local" / "bin" / ("qjs.exe" if os.name == "nt" else "qjs")


def _detect_js_runtimes() -> dict[str, dict[str, Any]] | None:
    """Tự động phát hiện Deno, Node.js hoặc QuickJS-ng trên máy / container cho yt-dlp EJS."""
    if shutil.which("deno"):
        return {"deno": {}}
    if shutil.which("node"):
        return {"node": {}}
    qjs_sys = shutil.which("qjs")
    if qjs_sys:
        return {"quickjs": {"path": qjs_sys}}
    qjs_local = _local_qjs_path()
    if qjs_local.is_file():
        return {"quickjs": {"path": str(qjs_local)}}
    return None


def describe_js_runtime() -> str:
    """Mô tả ngắn JS Runtime đang hoạt động để hiển thị ở log khởi động."""
    rt = _detect_js_runtimes()
    if not rt:
        return "Không tìm thấy"
    name = next(iter(rt))
    info = rt[name]
    path = info.get("path")
    return f"{name} ({path})" if path else name


def ensure_js_runtime() -> str | None:
    """
    Đảm bảo luôn có JS Runtime cho yt-dlp-ejs giải mã chữ ký YouTube.
    Trên Linux Container (Pterodactyl) thiếu Node.js/Deno, tự tải QuickJS-ng (~2.5 MB)
    thẳng vào .local/bin/qjs (không dùng /tmp, không cần quyền root).
    """
    if _detect_js_runtimes():
        return describe_js_runtime()

    if not sys.platform.startswith("linux"):
        return None

    arch = platform.machine().lower()
    if arch in ("x86_64", "amd64"):
        asset = "qjs-linux-x86_64"
    elif arch in ("aarch64", "arm64"):
        asset = "qjs-linux-aarch64"
    elif arch in ("armv7l", "armv7"):
        asset = "qjs-linux-armv7"
    else:
        log.warning("Kiến trúc CPU '%s' chưa có sẵn bản QuickJS-ng tự tải.", arch)
        return None

    target = _local_qjs_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = target.with_suffix(".tmp")
    url = f"https://github.com/quickjs-ng/quickjs/releases/latest/download/{asset}"

    try:
        log.info("Không thấy Node.js/Deno -> đang tải QuickJS-ng (%s ~2.5MB) cho yt-dlp...", asset)
        req = Request(url, headers={"User-Agent": "BotWine/1.0"})
        with urlopen(req, timeout=30) as resp, tmp_file.open("wb") as out:
            shutil.copyfileobj(resp, out)
        os.chmod(tmp_file, os.stat(tmp_file).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(tmp_file, target)
        log.info("⚡ Đã cài đặt sẵn QuickJS-ng tại %s", target)
        return describe_js_runtime()
    except Exception as exc:
        log.warning("Không thể tự tải QuickJS-ng (%s): %s", url, exc)
        tmp_file.unlink(missing_ok=True)
        return None


def format_duration(seconds: int | float | None, is_live: bool = False) -> str:
    """Định dạng thời lượng giây sang chuỗi MM:SS hoặc HH:MM:SS."""
    if is_live:
        return "🔴 LIVE"
    if seconds is None or seconds <= 0:
        return "??:??"
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


@dataclass
class Track:
    title: str
    webpage_url: str
    requester_id: int
    requester_name: str
    duration: int | None = None
    is_live: bool = False
    thumbnail: str | None = None
    uploader: str = "YouTube"
    stream_url: str | None = None
    http_headers: dict[str, str] = field(default_factory=dict)
    fetched_at: float = 0.0
    search_query: str | None = None

    @property
    def duration_str(self) -> str:
        return format_duration(self.duration, self.is_live)

    def has_fresh_stream(self) -> bool:
        if not self.stream_url:
            return False
        return (time.monotonic() - self.fetched_at) < _STREAM_URL_TTL_SECONDS


def _is_youtube_mix_url(url: str) -> bool:
    """
    Kiểm tra link YouTube Radio/Mix tự động (list=RD...).
    Nhận diện Mix để áp dụng giới hạn riêng cho danh sách Radio động.
    """
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        list_ids = qs.get("list", [])
        has_video = "v" in qs or "youtu.be" in parsed.netloc.lower()
        return bool(has_video and list_ids and list_ids[0].startswith("RD"))
    except Exception:
        return False


def _build_ydl_options(
    *,
    noplaylist: bool = True,
    extract_flat: bool | str = False,
    playlistend: int | None = None,
) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "format": "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio/best",
        "noplaylist": noplaylist,
        "extract_flat": extract_flat,
        "quiet": True,
        "no_warnings": True,
        "default_search": "ytsearch",
        "source_address": "0.0.0.0",  # Tránh lỗi chặn dải IPv6
        "geo_bypass": True,
        "nocheckcertificate": True,
        "socket_timeout": 15,
        "extractor_args": {"youtube": {"player_client": ["visionos"]}},
    }

    if playlistend is not None:
        opts["playlistend"] = playlistend

    # Tận dụng Deno/Node.js (nếu có trên máy hoặc container) để giải mã chữ ký YouTube (EJS)
    js_runtimes = _detect_js_runtimes()
    if js_runtimes:
        opts["js_runtimes"] = js_runtimes

    provider_home = BASE_DIR / ".local" / "bgutil-ytdlp-pot-provider" / "server"
    if _HAS_NODE_RUNTIME and (provider_home / "build" / "generate_once.js").is_file():
        os.environ.setdefault("XDG_CACHE_HOME", str(BASE_DIR / ".local" / "cache"))
        opts["extractor_args"] = {
            "youtube": {"player_client": ["visionos"]},
            "youtubepot-bgutilhttp": {"base_url": ["http://127.0.0.1:4416"]},
            "youtubepot-bgutilscript": {"server_home": [str(provider_home)]},
        }

    # Trên IP Datacenter (VPS/Pterodactyl) từng bị YouTube yêu cầu xác minh bot,
    # ưu tiên nạp cookies.txt ngay từ đầu và để yt-dlp tự chọn chuỗi client chuẩn hỗ trợ cookies.
    if _PREFER_AUTH_COOKIES:
        cookies_path = get_cookies_path()
        if cookies_path:
            opts["cookiefile"] = cookies_path
            ext_args = dict(opts.get("extractor_args", {}))
            yt_args = dict(ext_args.get("youtube", {}))
            yt_args.pop("player_client", None)
            if yt_args:
                ext_args["youtube"] = yt_args
            else:
                ext_args.pop("youtube", None)
            if ext_args:
                opts["extractor_args"] = ext_args
            else:
                opts.pop("extractor_args", None)

    return opts


def _extract_info(ydl: yt_dlp.YoutubeDL, query: str) -> dict[str, Any] | None:
    """Keep public playback anonymous; authenticate with cookies.txt for age or bot checks."""
    global _PREFER_AUTH_COOKIES
    try:
        return ydl.extract_info(query, download=False)
    except yt_dlp.utils.DownloadError as exc:
        args = dict(ydl.params.get("extractor_args", {}))
        clients = args.get("youtube", {}).get("player_client")
        already_authed = bool(ydl.params.get("cookiefile"))
        message = str(exc).lower()

        age_required = any(text in message for text in (
            "sign in to confirm your age",
            "age-restricted",
            "inappropriate for some users",
        ))
        bot_check = any(text in message for text in (
            "not a bot",
            "sign in to confirm",
            "use --cookies",
        ))
        auth_required = age_required or bot_check
        format_missing = "requested format" in message

        if not auth_required and not format_missing:
            raise
        if auth_required and already_authed:
            # Đã gửi kèm cookies.txt nhưng YouTube vẫn từ chối (cookies đã hết hạn hoặc bị thu hồi)
            raise
        if not auth_required and clients not in (["visionos"], ["mweb"], None):
            raise

        cookies_path = get_cookies_path() if auth_required else None
        if auth_required and not cookies_path:
            raise
        if bot_check and cookies_path:
            _PREFER_AUTH_COOKIES = True

        # Chuẩn bị danh sách phương án dự phòng theo thứ tự ưu tiên ổn định nhất
        # (đặc biệt cho container Linux không có Node.js/Deno)
        fallback_attempts: list[tuple[str, dict[str, Any]]] = []

        if cookies_path:
            # 1. Dùng chuỗi client mặc định của yt-dlp kèm cookies.txt (tự chọn client không cần JS)
            fb_default = dict(ydl.params)
            fb_default["cookiefile"] = cookies_path
            fb_default["format"] = "bestaudio/best"
            ext_args = dict(args)
            yt_args = dict(ext_args.get("youtube", {}))
            yt_args.pop("player_client", None)
            if yt_args:
                ext_args["youtube"] = yt_args
            else:
                ext_args.pop("youtube", None)
            if ext_args:
                fb_default["extractor_args"] = ext_args
            else:
                fb_default.pop("extractor_args", None)
            fallback_attempts.append(("default+cookies", fb_default))

            # 2. Dự phòng web_safari/mweb (HLS m3u8 không cần PO Token) kèm cookies.txt
            fb_safari = dict(fb_default)
            fb_safari["extractor_args"] = {
                **ext_args,
                "youtube": {"player_client": ["web_safari", "mweb", "web"]},
            }
            fallback_attempts.append(("web_safari,mweb,web+cookies", fb_safari))

            # 3. Dự phòng cuối nếu container thiếu Node.js/Deno khiến các client web bị ẩn format
            if not age_required:
                fb_avr = dict(fb_default)
                fb_avr.pop("cookiefile", None)
                fb_avr["extractor_args"] = {
                    **ext_args,
                    "youtube": {"player_client": ["android_vr"]},
                }
                fallback_attempts.append(("android_vr", fb_avr))
        else:
            fb_avr = dict(ydl.params)
            fb_avr.pop("cookiefile", None)
            fb_avr["format"] = "bestaudio/best"
            fb_avr["extractor_args"] = {
                **args,
                "youtube": {"player_client": ["android_vr", "mweb"]},
            }
            fallback_attempts.append(("android_vr,mweb", fb_avr))

        reason = "bot_check" if bot_check else ("age" if age_required else "format")
        last_err: Exception = exc
        for label, fb_opts in fallback_attempts:
            log.info(
                "YouTube fallback: client=%s authenticated=%s reason=%s",
                label,
                bool(fb_opts.get("cookiefile")),
                reason,
            )
            try:
                with yt_dlp.YoutubeDL(fb_opts) as alternate:
                    return alternate.extract_info(query, download=False)
            except yt_dlp.utils.DownloadError as fb_exc:
                last_err = fb_exc
                fb_msg = str(fb_exc).lower()
                # Nếu lỗi format không khả dụng, tiếp tục thử phương án tiếp theo
                if "requested format" in fb_msg or "page needs to be reloaded" in fb_msg:
                    continue
                raise

        raise last_err


def _pick_thumbnail(entry: dict[str, Any]) -> str | None:
    if entry.get("thumbnail"):
        return entry["thumbnail"]
    thumbs = entry.get("thumbnails")
    if isinstance(thumbs, list) and thumbs:
        for item in reversed(thumbs):
            if isinstance(item, dict) and item.get("url"):
                return item["url"]
    vid_id = entry.get("id")
    if vid_id and isinstance(vid_id, str) and len(vid_id) == 11:
        return f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg"
    return None


def _entry_to_track(entry: dict[str, Any], requester: discord.abc.User, is_flat: bool) -> Track | None:
    vid_id = entry.get("id")
    webpage_url = entry.get("webpage_url") or entry.get("original_url")
    entry_url = entry.get("url")

    if is_flat:
        if not webpage_url:
            if entry_url and _URL_REGEX.match(str(entry_url)):
                webpage_url = str(entry_url)
            elif vid_id:
                webpage_url = f"https://www.youtube.com/watch?v={vid_id}"
        stream_url = None
        headers: dict[str, str] = {}
        fetched_at = 0.0
    else:
        stream_url = entry_url
        if not webpage_url:
            if vid_id:
                webpage_url = f"https://www.youtube.com/watch?v={vid_id}"
            else:
                webpage_url = stream_url
        headers = dict(entry.get("http_headers") or {})
        fetched_at = time.monotonic() if stream_url else 0.0

    if not webpage_url:
        return None

    title = (entry.get("title") or "").strip()
    if not title or title in ("[Deleted video]", "[Private video]"):
        return None

    is_live = bool(entry.get("is_live")) or entry.get("live_status") == "is_live"
    raw_duration = entry.get("duration")
    duration = int(raw_duration) if isinstance(raw_duration, (int, float)) and raw_duration > 0 else None

    uploader = (
        entry.get("uploader")
        or entry.get("channel")
        or entry.get("artist")
        or "YouTube"
    )

    return Track(
        title=title,
        webpage_url=webpage_url,
        requester_id=requester.id,
        requester_name=requester.display_name,
        duration=duration,
        is_live=is_live,
        thumbnail=_pick_thumbnail(entry),
        uploader=str(uploader),
        stream_url=stream_url,
        http_headers=headers,
        fetched_at=fetched_at,
    )


def _sync_extract_tracks(query: str, requester: discord.abc.User, max_playlist_items: int) -> list[Track]:
    cleaned = query.strip()

    # Hỗ trợ trực tiếp link bài hát / playlist / album Spotify (phát luồng âm thanh qua YouTube)
    if is_spotify_url(cleaned):
        spotify_items = extract_spotify_items(cleaned, max_items=max_playlist_items)
        return [
            Track(
                title=item["display_title"],
                webpage_url=item["webpage_url"],
                requester_id=requester.id,
                requester_name=requester.display_name,
                duration=item.get("duration"),
                is_live=False,
                thumbnail=item.get("thumbnail"),
                uploader=item.get("uploader", "Spotify"),
                search_query=item["search_query"],
            )
            for item in spotify_items
        ]

    is_url = bool(_URL_REGEX.match(cleaned))

    if not is_url:
        # Tìm kiếm theo từ khóa: lấy ngay kết quả phù hợp nhất kèm stream URL
        opts = _build_ydl_options(noplaylist=True, extract_flat=False)
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = _extract_info(ydl, f"ytsearch1:{cleaned}")
        entries = (info or {}).get("entries") or []
        for entry in entries:
            if entry:
                track = _entry_to_track(entry, requester, is_flat=False)
                if track:
                    return [track]
        return []

    # Mix is dynamic and potentially unbounded: load a finite snapshot.
    is_mix = _is_youtube_mix_url(cleaned)
    playlist_limit = min(max_playlist_items, 50) if is_mix else max_playlist_items
    opts = _build_ydl_options(
        noplaylist=False,
        extract_flat="in_playlist",
        playlistend=playlist_limit,
    )
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = _extract_info(ydl, cleaned)

    if not info:
        return []

    if "entries" in info:
        tracks: list[Track] = []
        seen: set[str] = set()
        for entry in info.get("entries") or []:
            if not entry:
                continue
            # Với extract_flat='in_playlist', các mục trong playlist chưa có direct stream URL
            is_flat_entry = entry.get("_type") in ("url", "url_transparent") or "formats" not in entry
            track = _entry_to_track(entry, requester, is_flat=is_flat_entry)
            if track:
                if is_mix and track.webpage_url in seen:
                    continue
                seen.add(track.webpage_url)
                tracks.append(track)
                if len(tracks) >= playlist_limit:
                    break
        return tracks

    single = _entry_to_track(info, requester, is_flat=False)
    return [single] if single else []


def _sync_populate_stream(track: Track, *, force_alternate_format: bool = False) -> Track:
    opts = _build_ydl_options(noplaylist=True, extract_flat=False)
    if force_alternate_format:
        # Khi FFmpeg gặp 403 trên định dạng webm/opus mặc định, thử định dạng m4a / HLS / mp4 dự phòng
        opts["format"] = "bestaudio[ext=m4a]/bestaudio[protocol*=m3u8]/18/best"
        ext_args = dict(opts.get("extractor_args", {}))
        ext_args["youtube"] = {"player_client": ["web_safari", "mweb", "web"]}
        opts["extractor_args"] = ext_args
        cookies_path = get_cookies_path()
        if cookies_path:
            opts["cookiefile"] = cookies_path

    target_query = track.search_query or track.webpage_url
    info: dict[str, Any] | None = None

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = _extract_info(ydl, target_query)
    except yt_dlp.utils.DownloadError as first_exc:
        # Nếu là bài từ Spotify (ytsearch1:...) mà video kết quả #1 trên YouTube bị 18+/lỗi,
        # tự động thử các kết quả #2..#5 (ví dụ bản Official Audio không bị giới hạn tuổi).
        if not track.search_query or not track.search_query.startswith("ytsearch1:"):
            raise
        raw_term = track.search_query[len("ytsearch1:"):].strip()
        log.info(
            "Kết quả YouTube #1 bị lỗi cho '%s', tự động thử các kết quả thay thế...",
            track.title,
        )
        flat_opts = _build_ydl_options(noplaylist=True, extract_flat=True)
        with yt_dlp.YoutubeDL(flat_opts) as flat_ydl:
            search_res = _extract_info(flat_ydl, f"ytsearch5:{raw_term}")

        entries = [e for e in ((search_res or {}).get("entries") or []) if e]
        last_exc: Exception = first_exc
        # Bỏ qua kết quả đầu (đã thử ở trên), thử lần lượt từ #2 đến #5
        for candidate in entries[1:]:
            vid_id = candidate.get("id")
            cand_url = candidate.get("url") or (f"https://www.youtube.com/watch?v={vid_id}" if vid_id else None)
            if not cand_url:
                continue
            if not _URL_REGEX.match(str(cand_url)) and vid_id:
                cand_url = f"https://www.youtube.com/watch?v={vid_id}"
            try:
                with yt_dlp.YoutubeDL(opts) as alt_ydl:
                    info = _extract_info(alt_ydl, str(cand_url))
                if info and info.get("url"):
                    break
            except yt_dlp.utils.DownloadError as alt_exc:
                last_exc = alt_exc
                continue
        if not info or not info.get("url"):
            raise last_exc

    if info and "entries" in info:
        entries = [e for e in (info.get("entries") or []) if e]
        info = entries[0] if entries else None

    if not info or not info.get("url"):
        raise yt_dlp.utils.DownloadError("Không thể trích xuất luồng âm thanh cho video này.")

    track.stream_url = info["url"]
    track.http_headers = dict(info.get("http_headers") or {})
    track.fetched_at = time.monotonic()

    # Với bài hát đến từ Spotify (có search_query), giữ nguyên tên bài & kênh Spotify gốc
    if not track.search_query:
        if info.get("title"):
            track.title = info["title"]
        uploader = info.get("uploader") or info.get("channel")
        if uploader:
            track.uploader = str(uploader)

    if info.get("duration") and not track.duration:
        track.duration = int(info["duration"])
    track.is_live = bool(info.get("is_live")) or info.get("live_status") == "is_live"
    if not track.thumbnail:
        thumb = _pick_thumbnail(info)
        if thumb:
            track.thumbnail = thumb

    return track


def _sync_autocomplete_search(query: str, limit: int) -> list[dict[str, Any]]:
    opts = _build_ydl_options(noplaylist=True, extract_flat=True)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = _extract_info(ydl, f"ytsearch{limit}:{query}")

    results: list[dict[str, Any]] = []
    for entry in (info or {}).get("entries") or []:
        if not entry:
            continue
        vid_id = entry.get("id")
        title = (entry.get("title") or "").strip()
        if not title:
            continue
        url = entry.get("url") or (f"https://www.youtube.com/watch?v={vid_id}" if vid_id else None)
        if not url:
            continue
        if not _URL_REGEX.match(str(url)) and vid_id:
            url = f"https://www.youtube.com/watch?v={vid_id}"

        duration_str = format_duration(
            entry.get("duration"),
            is_live=bool(entry.get("is_live")) or entry.get("live_status") == "is_live",
        )
        channel = entry.get("channel") or entry.get("uploader") or "YouTube"
        results.append(
            {
                "title": title,
                "url": str(url),
                "duration": duration_str,
                "channel": str(channel),
            }
        )
    return results


async def extract_tracks(
    query: str,
    requester: discord.abc.User,
    max_playlist_items: int = 100,
) -> list[Track]:
    """Trích xuất danh sách bài hát (1 bài hoặc cả Playlist) bất đồng bộ."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _YTDLP_EXECUTOR,
        _sync_extract_tracks,
        query,
        requester,
        max_playlist_items,
    )


async def ensure_stream_url(track: Track, *, force_alternate_format: bool = False) -> Track:
    """Đảm bảo Track luôn có Direct Audio Stream URL còn hạn trước khi đưa vào FFmpeg."""
    if not force_alternate_format and track.has_fresh_stream():
        return track
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _YTDLP_EXECUTOR,
        lambda: _sync_populate_stream(track, force_alternate_format=force_alternate_format),
    )


async def search_autocomplete(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Tìm nhanh top 5 gợi ý bài hát cho Slash Command Autocomplete."""
    cleaned = query.strip()
    if len(cleaned) < 2 or _URL_REGEX.match(cleaned) or is_spotify_url(cleaned):
        return []

    cache_key = cleaned.lower()
    now = time.monotonic()
    cached = _AUTOCOMPLETE_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _CACHE_TTL_SECONDS:
        return cached[1]

    loop = asyncio.get_running_loop()
    try:
        results = await asyncio.wait_for(
            loop.run_in_executor(_YTDLP_EXECUTOR, _sync_autocomplete_search, cleaned, limit),
            timeout=2.4,  # Đảm bảo kịp giới hạn 3 giây của Discord Autocomplete
        )
    except Exception:
        return []

    # Dọn bớt cache nếu quá 200 từ khóa
    if len(_AUTOCOMPLETE_CACHE) > 200:
        expired = [k for k, (ts, _) in _AUTOCOMPLETE_CACHE.items() if (now - ts) >= _CACHE_TTL_SECONDS]
        for k in expired:
            _AUTOCOMPLETE_CACHE.pop(k, None)

    _AUTOCOMPLETE_CACHE[cache_key] = (now, results)
    return results


def translate_ytdlp_error(exc: Exception) -> str:
    """Chuyển thông báo lỗi kỹ thuật của yt-dlp sang tiếng Việt dễ hiểu."""
    if isinstance(exc, ValueError):
        return str(exc)

    msg = str(exc)
    lower = msg.lower()

    if "sign in to confirm your age" in lower or "age-restricted" in lower or "inappropriate for some users" in lower:
        return (
            "Video này bị **giới hạn độ tuổi (18+)** trên YouTube. "
            "Bạn có thể xuất file `cookies.txt` từ trình duyệt và đặt vào thư mục bot để phát được video này."
        )
    if "sign in to confirm you’re not a bot" in lower or "not a bot" in lower:
        return (
            "YouTube đang yêu cầu xác minh chống bot trên địa chỉ IP hiện tại. "
            "Hãy thêm file `cookies.txt` vào thư mục bot để vượt qua ngay lập tức."
        )
    if "private video" in lower:
        return "Đây là **video riêng tư (Private)** nên không thể truy cập."
    if "members-only" in lower or "join this channel" in lower:
        return "Video này chỉ dành riêng cho **Hội viên kênh (Members-only)**."
    if "video unavailable" in lower or "has been removed" in lower:
        return "Video không tồn tại, đã bị xóa hoặc bị chặn tại quốc gia hiện tại."
    if "premieres in" in lower or "this live event will begin" in lower:
        return "Video/Livestream này chưa tới giờ công chiếu."

    # Rút gọn thông báo lỗi gốc nếu quá dài
    short = msg.splitlines()[-1] if msg.splitlines() else msg
    if len(short) > 220:
        short = short[:217] + "..."
    return f"Không thể tải luồng âm thanh: `{short}`"

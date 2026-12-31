"""
FastAPI APIRouter for YouTube Live Stream Earning & Chat Analytics
Can be plugged into ANY existing FastAPI app (e.g. kickcuttr main.py) with zero friction!
"""

from fastapi import APIRouter, HTTPException, BackgroundTasks, UploadFile, File, Depends, Response, Request
from pydantic import BaseModel
from typing import Optional, List
from collections import deque
import subprocess
import tempfile
import json
import os
import re
import hmac
import hashlib
import base64
import time
import threading
from pathlib import Path

from youtube_engine import (
    extract_video_id,
    extract_playlist_id,
    extract_comment_target,
    parse_chat_json_lines,
    parse_all_chat_messages,
    get_channel_streams,
    get_playlist_videos,
    get_cookie_arg,
    fetch_innertube_stream_data,
    fetch_video_comments,
    fetch_community_post_comments,
    fetch_video_transcript,
    get_video_metadata,
    get_channel_metadata,
    search_youtube_channels,
    get_socialblade_channel_analytics
)

def anti_cache_headers(response: Response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"

router = APIRouter(dependencies=[Depends(anti_cache_headers)])

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[str, deque] = {}


def _get_client_ip(request: Request) -> str:
    cf_ip = (request.headers.get("CF-Connecting-IP") or "").strip()
    if cf_ip:
        return cf_ip
    xff = (request.headers.get("X-Forwarded-For") or "").strip()
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _enforce_rate_limit(bucket_key: str, max_requests: int = 60, window_sec: int = 60):
    now = time.time()
    cutoff = now - window_sec
    with _RATE_LOCK:
        dq = _RATE_BUCKETS.get(bucket_key)
        if dq is None:
            dq = deque()
            _RATE_BUCKETS[bucket_key] = dq
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= max_requests:
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Please wait a few seconds and retry."
            )
        dq.append(now)
        if len(_RATE_BUCKETS) > 5000:
            stale = [k for k, v in _RATE_BUCKETS.items() if not v or v[-1] < cutoff]
            for k in stale[:1000]:
                _RATE_BUCKETS.pop(k, None)


def _b64url_decode(val: str) -> bytes:
    padded = val.replace("-", "+").replace("_", "/")
    pad_len = (-len(padded)) % 4
    if pad_len:
        padded += "=" * pad_len
    return base64.b64decode(padded)


def _verify_render_ticket(request: Request, allowed_scopes: tuple[str, ...]) -> Optional[dict]:
    secret = (os.environ.get("TUBEMETRIX_INTERNAL_SECRET") or "").strip()
    ip = _get_client_ip(request)
    is_extract_only = allowed_scopes == ("extract",)
    _enforce_rate_limit(
        f"{'extract' if is_extract_only else 'public'}:{ip}",
        max_requests=60 if is_extract_only else 45,
        window_sec=60,
    )

    if not secret:
        return None

    token = (request.headers.get("X-TubeMetrix-Token") or "").strip()
    if not token or "." not in token:
        raise HTTPException(status_code=401, detail="Authorization token required.")

    parts = token.split(".", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise HTTPException(status_code=401, detail="Invalid authorization token.")

    payload_b64, sig_b64 = parts
    try:
        expected_sig = hmac.new(
            secret.encode("utf-8"),
            payload_b64.encode("utf-8"),
            hashlib.sha256,
        ).digest()
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            raise HTTPException(status_code=401, detail="Invalid token signature.")
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Malformed authorization token.")

    exp = int(payload.get("exp") or 0)
    if exp + 30 < time.time():
        raise HTTPException(status_code=401, detail="Authorization token expired.")

    scope = str(payload.get("scope") or "")
    if scope not in allowed_scopes:
        raise HTTPException(status_code=403, detail="Insufficient token scope.")

    return payload


def require_extract_ticket(request: Request) -> Optional[dict]:
    return _verify_render_ticket(request, ("extract",))


def require_public_or_extract_ticket(request: Request) -> Optional[dict]:
    return _verify_render_ticket(request, ("extract", "public"))

# ─────────────────────────────────────────────
# REQUEST MODELS
# ─────────────────────────────────────────────

class AnalyzeStreamRequest(BaseModel):
    url: str

class FetchChatRequest(BaseModel):
    url: str
    max_messages: Optional[int] = None
    continuation_token: Optional[str] = None

class FetchCommentsRequest(BaseModel):
    url: str
    max_comments: Optional[int] = 300
    continuation_token: Optional[str] = None
    include_replies: Optional[bool] = False

class FetchTranscriptRequest(BaseModel):
    url: str
    language: Optional[str] = None
    translate_to: Optional[str] = None
    max_words: Optional[int] = None

class ChannelStreamsRequest(BaseModel):
    channel_url: str
    from_date: Optional[str] = None
    to_date: Optional[str] = None
    max_results: Optional[int] = None

class PlaylistVideosRequest(BaseModel):
    playlist_url: str
    max_results: Optional[int] = 200

class VideoMetadataRequest(BaseModel):
    url: str

class ChannelMetadataRequest(BaseModel):
    channel: str

class SearchChannelsRequest(BaseModel):
    query: str
    max_results: Optional[int] = 15

class ChannelAnalyticsRequest(BaseModel):
    channel: str

# ─────────────────────────────────────────────
# ENDPOINTS
# ─────────────────────────────────────────────

@router.get("/health")
def yt_analytics_health():
    return {
        "status": "healthy",
        "service": "YouTube Stream Analytics Engine",
        "version": "1.4.0"
    }

@router.post("/channel-streams")
def fetch_channel_streams_endpoint(
    req: ChannelStreamsRequest,
    ticket: Optional[dict] = Depends(require_extract_ticket),
):
    """
    Fetch all live streams for a channel, filtered by optional date range.
    """
    if not req.channel_url.strip():
        raise HTTPException(status_code=400, detail="Channel URL or handle is required.")
    
    streams = get_channel_streams(
        channel_url=req.channel_url,
        from_date=req.from_date,
        to_date=req.to_date,
        max_results=req.max_results
    )
    return {
        "success": True,
        "channel": req.channel_url,
        "count": len(streams),
        "streams": streams
    }


@router.post("/playlist-videos")
def fetch_playlist_videos_endpoint(
    req: PlaylistVideosRequest,
    ticket: Optional[dict] = Depends(require_public_or_extract_ticket),
):
    """
    Expand a public YouTube Playlist URL (?list=PL...) into individual video/stream IDs cleanly.
    """
    raw = (req.playlist_url or "").strip()
    if not raw or not extract_playlist_id(raw):
        raise HTTPException(status_code=400, detail="Valid YouTube Playlist URL or Playlist ID (?list=...) is required.")

    capped_max = min(max(1, req.max_results or 200), 200)
    res = get_playlist_videos(raw, max_results=capped_max)
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("error", "Could not read playlist videos."))
    return res

def frozen_ytdlp_analyze_stream(vid: str, stream_title: Optional[str] = None, include_all_chat: bool = False) -> dict:
    """
    [FROZEN ENGINE - PRESERVED AS PERMANENT AUTOMATIC FALLBACK]
    Downloads live chat replay via yt-dlp subprocess in isolated temp directory.
    Invoked automatically if direct InnerTube stream is blocked or unavailable.
    """
    if not stream_title:
        stream_title = f"Live Stream [{vid}]"
        title_cmd = ["yt-dlp"] + get_cookie_arg() + [
            "--ignore-no-formats-error",
            "--skip-download",
            "--print", "%(title)s",
            f"https://www.youtube.com/watch?v={vid}"
        ]
        try:
            t_res = subprocess.run(title_cmd, capture_output=True, text=True, timeout=8)
            if t_res.returncode == 0 and t_res.stdout.strip():
                stream_title = t_res.stdout.strip()
        except Exception:
            pass

    # Download live chat replay json in isolated temp dir
    with tempfile.TemporaryDirectory() as tmp_dir:
        chat_output_template = os.path.join(tmp_dir, f"{vid}.%(ext)s")
        cmd = ["yt-dlp"] + get_cookie_arg() + [
            "--ignore-no-formats-error",
            "--skip-download",
            "--write-sub",
            "--sub-langs", "live_chat",
            "-o", chat_output_template,
            f"https://www.youtube.com/watch?v={vid}"
        ]

        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=50)
        except subprocess.TimeoutExpired:
            return {
                "success": False,
                "error": "TIMEOUT",
                "title": stream_title,
                "message": f"Downloading chat for '{stream_title}' took longer than 50s on fallback. Please try again.",
                "video_id": vid,
                "engine": "frozen_ytdlp_fallback"
            }

        found_files = list(Path(tmp_dir).glob(f"*{vid}*.json"))
        
        if not found_files:
            err_lower = (p.stderr or "").lower() + " " + (p.stdout or "").lower()
            # Tight phrases only: broad "members"/"sponsors"/"join this
            # channel" matches fire on public streams of channels that merely
            # have memberships enabled, causing false MEMBERS_ONLY.
            if ("available to this channel's members" in err_lower or "join this channel to get access to members-only" in err_lower or "members-only content" in err_lower or "sponsors_only_video" in err_lower):
                return {
                    "success": False,
                    "error": "MEMBERS_ONLY",
                    "is_members_only": True,
                    "title": stream_title,
                    "message": f"Members-Only stream ('{stream_title}') - requires channel membership.",
                    "video_id": vid,
                    "engine": "frozen_ytdlp_fallback"
                }
            elif "private video" in err_lower or "this video is private" in err_lower or "video is private" in err_lower:
                return {
                    "success": False,
                    "error": "PRIVATE_STREAM",
                    "is_private": True,
                    "title": stream_title,
                    "message": f"Private stream ('{stream_title}') - restricted access.",
                    "video_id": vid,
                    "engine": "frozen_ytdlp_fallback"
                }
            elif ("video unavailable" in err_lower or "this video has been removed" in err_lower or "video has been removed" in err_lower or "this video is no longer available" in err_lower or "account associated with this video has been terminated" in err_lower):
                return {
                    "success": False,
                    "error": "VIDEO_NOT_FOUND",
                    "title": stream_title,
                    "message": "Video not found, deleted, private, or unavailable.",
                    "video_id": vid,
                    "engine": "frozen_ytdlp_fallback"
                }
            return {
                "success": False,
                "error": "NO_CHAT_AVAILABLE",
                "title": stream_title,
                "message": f"Live chat replay was not found or is disabled for '{stream_title}'.",
                "video_id": vid,
                "engine": "frozen_ytdlp_fallback"
            }

        chat_file = found_files[0]
        with open(chat_file, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()

        if include_all_chat:
            parsed_data = parse_all_chat_messages(lines, video_id=vid)
        else:
            parsed_data = parse_chat_json_lines(lines, video_id=vid)

        return {
            "success": True,
            "video_id": vid,
            "title": stream_title,
            "data": parsed_data,
            "engine": "frozen_ytdlp_fallback"
        }


@router.get("/debug-innertube/{video_id}")
def debug_innertube(
    video_id: str,
    ticket: Optional[dict] = Depends(require_extract_ticket),
):
    import requests, re, json
    # Clean session for Next API
    clean_session = requests.Session()
    clean_session.headers.update({
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept-Language': 'en-US,en;q=0.9',
        'Referer': 'https://www.youtube.com/',
        'Origin': 'https://www.youtube.com'
    })
    next_url = "https://www.youtube.com/youtubei/v1/next"
    next_payload = {
        "context": {"client": {"clientName": "WEB", "clientVersion": "2.20261106.00.00"}},
        "videoId": video_id
    }
    next_resp = clean_session.post(next_url, json=next_payload, timeout=12)
    next_status = next_resp.status_code
    next_json = next_resp.json() if next_status == 200 else {}
    next_text = json.dumps(next_json)
    mc = re.search(r'"liveChatRenderer":\s*\{.*?"continuation":\s*"([^"]+)"', next_text)
    if not mc:
        mc = re.search(r'"reloadContinuationData":\s*\{\s*"continuation":\s*"([^"]+)"', next_text)
    token = mc.group(1) if mc else None

    # Test get_live_chat_replay if token found
    replay_status = None
    replay_items = 0
    if token:
        api_url = "https://www.youtube.com/youtubei/v1/live_chat/get_live_chat_replay?key=AIzaSyAO_FJ2SlqAE4AqClSpNX8xydHGNeZaL0F"
        r_rep = clean_session.post(api_url, json={
            "context": {"client": {"clientName": "WEB", "clientVersion": "2.20261106.00.00"}},
            "continuation": token
        }, timeout=12)
        replay_status = r_rep.status_code
        if replay_status == 200:
            actions = r_rep.json().get('continuationContents', {}).get('liveChatContinuation', {}).get('actions', [])
            replay_items = len(actions)

    return {
        "next_status": next_status,
        "has_token": bool(token),
        "token": token[:30] if token else None,
        "replay_status": replay_status,
        "replay_items": replay_items,
        "next_error": next_json.get("error") if next_status != 200 else None
    }


@router.post("/analyze-stream")
def analyze_stream_endpoint(
    req: AnalyzeStreamRequest,
    ticket: Optional[dict] = Depends(require_extract_ticket),
):
    """
    Dual-Engine YouTube Live Stream Analyzer:
    1. Primary Engine: Ultra-Fast Direct InnerTube Replay Fetcher (100% in-memory, zero disk, 10-15s)
    2. Frozen Fallback Engine: yt-dlp Subprocess (100% preserved as automatic fallback)
    """
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="YouTube URL or Video ID is required.")

    vid = extract_video_id(url)
    if not vid:
        raise HTTPException(status_code=400, detail="Invalid YouTube URL or Video ID.")

    # 1. Primary Engine: Ultra-Fast Direct InnerTube Streaming (100% in-memory, zero disk footprint)
    try:
        innertube_res = fetch_innertube_stream_data(vid, include_all_chat=False)
        if innertube_res and innertube_res.get("success"):
            return innertube_res
        if innertube_res and innertube_res.get("error") in ("MEMBERS_ONLY", "PRIVATE_STREAM", "NO_CHAT_AVAILABLE", "VIDEO_NOT_FOUND"):
            return innertube_res
    except Exception as e:
        print(f"[InnerTube Engine Error] Video {vid}: {e}. Switching to frozen yt-dlp fallback...")

    # 2. Frozen Fallback Engine: yt-dlp Subprocess (100% Preserved)
    print(f"[Fallback] Running frozen yt-dlp engine for video {vid}...")
    return frozen_ytdlp_analyze_stream(vid, include_all_chat=False)


@router.post("/fetch-chat")
def fetch_chat_endpoint(
    req: FetchChatRequest,
    ticket: Optional[dict] = Depends(require_extract_ticket),
):
    """
    Downloads & extracts ALL live chat messages (normal chat, superchats, stickers, memberships, jewels)
    with usernames, timestamps, author badges, event highlights, and top chatters leaderboard.
    """
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="YouTube URL or Video ID is required.")

    vid = extract_video_id(url)
    if not vid:
        raise HTTPException(status_code=400, detail="Invalid YouTube URL or Video ID.")

    # 1. Primary Engine: Ultra-Fast Direct InnerTube Streaming (100% in-memory, zero disk)
    max_msgs = min(max(1, req.max_messages), 1000000) if req.max_messages and req.max_messages > 0 else None
    ticket_max = int(ticket.get("maxItems") or 0) if ticket else 0
    if ticket_max > 0:
        max_msgs = min(max_msgs, ticket_max) if max_msgs else ticket_max
    try:
        res = fetch_innertube_stream_data(
            vid,
            include_all_chat=True,
            max_messages=max_msgs,
            continuation_token=req.continuation_token,
        )
        if res and res.get("success"):
            return res
        if res and res.get("error") in ("MEMBERS_ONLY", "PRIVATE_STREAM", "NO_CHAT_AVAILABLE", "VIDEO_NOT_FOUND"):
            return res
    except Exception as e:
        print(f"[Fetch-Chat InnerTube Error] Video {vid}: {e}. Switching to frozen yt-dlp fallback...")

    if req.continuation_token:
        return {"success": False, "error": "Continuation cursor expired or unavailable."}

    # 2. Frozen Fallback Engine
    fallback_res = frozen_ytdlp_analyze_stream(vid, include_all_chat=True)
    if (
        max_msgs
        and isinstance(fallback_res, dict)
        and fallback_res.get("success")
        and isinstance(fallback_res.get("data"), dict)
    ):
        msgs = fallback_res["data"].get("messages") or []
        if len(msgs) > max_msgs:
            fallback_res["data"]["messages"] = msgs[:max_msgs]
            fallback_res["data"]["total_messages"] = max_msgs
            fallback_res["has_more"] = True
    return fallback_res


@router.post("/fetch-comments")
def fetch_comments_endpoint(
    req: FetchCommentsRequest,
    ticket: Optional[dict] = Depends(require_extract_ticket),
):
    """
    Directly extracts comments from a YouTube video, Shorts, or Community Post URL/ID.
    Extracts comment text, author name, avatar, relative date, likes, and reply counts.
    """
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="YouTube Video, Shorts, or Community Post URL is required.")

    target_id, target_kind = extract_comment_target(url)
    if target_kind == "channel_posts_tab":
        raise HTTPException(
            status_code=400,
            detail="Please paste a direct Community Post URL (e.g. youtube.com/post/Ugkx... or ?lb=Ugkx...). Click the post timestamp on YouTube to copy its direct post link."
        )
    if not target_id:
        raise HTTPException(status_code=400, detail="Invalid YouTube Video, Shorts, or Community Post URL / ID.")

    max_c = min(max(1, req.max_comments or 300), 100000)
    ticket_max = int(ticket.get("maxItems") or 0) if ticket else 0
    if ticket_max > 0:
        max_c = min(max_c, ticket_max)
    if target_kind == "community_post":
        return fetch_community_post_comments(
            target_id,
            max_comments=max_c,
            continuation_token=req.continuation_token,
            include_replies=bool(req.include_replies),
        )
    return fetch_video_comments(
        target_id,
        max_comments=max_c,
        continuation_token=req.continuation_token,
        include_replies=bool(req.include_replies),
    )


@router.post("/transcript-tracks")
def transcript_tracks_endpoint(
    req: VideoMetadataRequest,
    ticket: Optional[dict] = Depends(require_public_or_extract_ticket),
):
    """Lightweight free subtitle/transcript track discovery before word/credit extraction."""
    url = (req.url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="YouTube Video or Shorts URL is required.")
    vid = extract_video_id(url)
    if not vid or len(vid) != 11:
        raise HTTPException(status_code=400, detail="Invalid YouTube Video or Shorts URL / ID.")
    return fetch_video_transcript(vid, tracks_only=True)


@router.post("/fetch-transcript")
def fetch_transcript_endpoint(
    req: FetchTranscriptRequest,
    ticket: Optional[dict] = Depends(require_extract_ticket),
):
    """
    Metred YouTube Video & Shorts Transcript / Subtitles Extractor.
    Protected by signed extract ticket with optional word budget enforcement.
    """
    url = (req.url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="YouTube Video or Shorts URL is required.")
    vid = extract_video_id(url)
    if not vid or len(vid) != 11:
        raise HTTPException(status_code=400, detail="Invalid YouTube Video or Shorts URL / ID.")
    max_w = min(max(1, req.max_words), 500000) if req.max_words and req.max_words > 0 else None
    ticket_max = int(ticket.get("maxItems") or 0) if ticket else 0
    if ticket_max > 0:
        max_w = min(max_w, ticket_max) if max_w else ticket_max
    return fetch_video_transcript(
        vid,
        language=req.language,
        translate_to=req.translate_to,
        max_words=max_w,
    )


@router.post("/upload-json")
async def analyze_uploaded_json_endpoint(
    file: UploadFile = File(...),
    ticket: Optional[dict] = Depends(require_public_or_extract_ticket),
):
    """
    Upload a local .live_chat.json file directly to audit earnings instantly.
    """
    try:
        content = await file.read()
        lines = content.decode("utf-8", errors="ignore").splitlines()
        clean_name = file.filename.replace(".live_chat.json", "").replace(".json", "")
        parsed_data = parse_chat_json_lines(lines, video_id=clean_name)
        return {
            "success": True,
            "title": clean_name,
            "filename": file.filename,
            "data": parsed_data
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to parse uploaded JSON file: {str(e)}")


@router.post("/upload-chat-json")
async def analyze_uploaded_chat_json_endpoint(
    file: UploadFile = File(...),
    ticket: Optional[dict] = Depends(require_public_or_extract_ticket),
):
    """
    Upload a local .live_chat.json file to parse ALL chats and events instantly.
    """
    try:
        content = await file.read()
        lines = content.decode("utf-8", errors="ignore").splitlines()
        clean_name = file.filename.replace(".live_chat.json", "").replace(".json", "")
        parsed_data = parse_all_chat_messages(lines, video_id=clean_name)
        return {
            "success": True,
            "title": clean_name,
            "filename": file.filename,
            "data": parsed_data
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to parse uploaded JSON file: {str(e)}")


@router.post("/video-metadata")
def fetch_video_metadata_endpoint(
    req: VideoMetadataRequest,
    ticket: Optional[dict] = Depends(require_public_or_extract_ticket),
):
    """
    Extracts video duration, view count, format classification (Shorts vs Long-form),
    channel details, and auto-detects content niche for AdSense revenue calculation.
    """
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="YouTube video URL or Video ID is required.")
    
    meta = get_video_metadata(url)
    if not meta.get("success"):
        raise HTTPException(status_code=400, detail=meta.get("error", "Failed to fetch video metadata"))
    return meta


@router.post("/channel-metadata")
def fetch_channel_metadata_endpoint(
    req: ChannelMetadataRequest,
    ticket: Optional[dict] = Depends(require_public_or_extract_ticket),
):
    """
    Extracts channel subscribers, total lifetime views, total uploads, joined date,
    avatar, and auto-detects primary channel niche for AdSense revenue calculation.
    """
    channel = req.channel.strip()
    if not channel:
        raise HTTPException(status_code=400, detail="YouTube channel URL or @handle is required.")
    
    meta = get_channel_metadata(channel)
    if not meta.get("success"):
        raise HTTPException(status_code=400, detail=meta.get("error", "Failed to fetch channel metadata"))
    return meta


@router.get("/search-channels")
def search_channels_get(
    q: str = "",
    ticket: Optional[dict] = Depends(require_public_or_extract_ticket),
):
    """
    Live YouTube channel search: finds matching creators with avatar, subscriber count, and handle.
    """
    if not q.strip():
        return {"success": True, "channels": []}
    channels = search_youtube_channels(q, max_results=12)
    return {"success": True, "query": q, "count": len(channels), "channels": channels}


@router.post("/search-channels")
def search_channels_post(
    req: SearchChannelsRequest,
    ticket: Optional[dict] = Depends(require_public_or_extract_ticket),
):
    """
    Live YouTube channel search (POST body).
    """
    if not req.query.strip():
        return {"success": True, "channels": []}
    channels = search_youtube_channels(req.query, max_results=req.max_results or 15)
    return {"success": True, "query": req.query, "count": len(channels), "channels": channels}


@router.get("/channel-analytics")
def get_channel_analytics_get(
    channel: str = "",
    ticket: Optional[dict] = Depends(require_public_or_extract_ticket),
):
    """
    Extracts complete SocialBlade-grade channel analytics:
    - Profile, SB Grade, Global Ranks
    - 30-Day Growth Metrics ($0.25 - $4.00 CPM range)
    - 14-Day Daily Metrics Table
    - Monthly Growth Chart Data
    """
    if not channel.strip():
        raise HTTPException(status_code=400, detail="Channel query, URL, or @handle is required.")
    data = get_socialblade_channel_analytics(channel)
    if not data.get("success"):
        raise HTTPException(status_code=400, detail=data.get("error", "Channel not found"))
    return data


@router.post("/channel-analytics")
def get_channel_analytics_post(
    req: ChannelAnalyticsRequest,
    ticket: Optional[dict] = Depends(require_public_or_extract_ticket),
):
    """
    Extracts complete SocialBlade-grade channel analytics (POST body).
    """
    if not req.channel.strip():
        raise HTTPException(status_code=400, detail="Channel query, URL, or @handle is required.")
    data = get_socialblade_channel_analytics(req.channel)
    if not data.get("success"):
        raise HTTPException(status_code=400, detail=data.get("error", "Channel not found"))
    return data



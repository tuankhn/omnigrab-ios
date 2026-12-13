#!/usr/bin/env python3
import asyncio
import os
import plistlib
import re
import shutil
import struct
import subprocess
import tempfile
import time
import urllib.parse
import uuid
import zlib
from pathlib import Path
from typing import Dict, List, Optional

import httpx
import yt_dlp
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
STORAGE_ROOT = Path(tempfile.gettempdir()) / "omnigrab_ios_storage"
STORAGE_ROOT.mkdir(parents=True, exist_ok=True)
SHORTCUT_CACHE_DIR = STORAGE_ROOT / "shortcuts_cache"
SHORTCUT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
COOKIES_DIR = STORAGE_ROOT / "cookies"
COOKIES_DIR.mkdir(parents=True, exist_ok=True)


def resolve_ffmpeg_path() -> Optional[str]:
    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        return sys_ffmpeg
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


FFMPEG_BIN = resolve_ffmpeg_path()

URL_REGEX = re.compile(r"""https?://[^\s"'<>\]\)]+""", re.IGNORECASE)
TRAILING_PUNCT = ".,;!?)']}\""
TWEET_ID_RE = re.compile(r"(?:status|statuses)/(\d+)", re.IGNORECASE)
TWEET_VID_IDX_RE = re.compile(r"/video/(\d+)", re.IGNORECASE)
RES_IN_URL_RE = re.compile(r"/(\d+)x(\d+)/")


def extract_urls(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    found: List[str] = []
    for m in URL_REGEX.finditer(raw):
        u = m.group(0).strip()
        while u and u[-1] in TRAILING_PUNCT:
            u = u[:-1]
        if u.lower().startswith(("http://", "https://")) and u not in found:
            found.append(u)
    return found


def detect_platform(url: str) -> str:
    low = url.lower()
    if "tiktok.com" in low or "douyin.com" in low:
        return "TikTok"
    if "youtube.com" in low or "youtu.be" in low:
        return "YouTube"
    if "facebook.com" in low or "fb.watch" in low or "fb.com" in low:
        return "Facebook"
    if "instagram.com" in low or "instagr.am" in low:
        return "Instagram"
    if "twitter.com" in low or "x.com" in low or "t.co/" in low:
        return "X"
    if "reddit.com" in low or "redd.it" in low:
        return "Reddit"
    if "threads.net" in low or "threads.com" in low:
        return "Threads"
    return "Video"


def sanitize_filename(name: str, fallback: str = "OmniGrab_Video") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f%]', " ", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return (cleaned[:95] if cleaned else fallback)


def client_cookies_path(client_id: Optional[str]) -> Optional[Path]:
    if not client_id:
        return None
    safe_cid = re.sub(r"[^a-zA-Z0-9_-]", "", client_id)[:64]
    if not safe_cid:
        return None
    p = COOKIES_DIR / f"{safe_cid}.txt"
    return p if p.exists() and p.stat().st_size > 10 else None


# ---------------- Direct X (18+/NSFW capable) & TikTok Resolvers ---------------- #

async def resolve_x_direct(url: str, fmt: str) -> Optional[dict]:
    async with httpx.AsyncClient(follow_redirects=True, timeout=15.0, headers={"User-Agent": "OmniGrab/1.0"}) as client:
        expanded = url
        if "t.co/" in url.lower():
            try:
                r_head = await client.head(url)
                expanded = str(r_head.url)
            except Exception:
                pass

        m_id = TWEET_ID_RE.search(expanded)
        if not m_id:
            return None
        tweet_id = m_id.group(1)
        m_idx = TWEET_VID_IDX_RE.search(expanded)
        vid_idx = max(0, int(m_idx.group(1)) - 1) if m_idx else 0

        resp = await client.get(f"https://api.fxtwitter.com/i/status/{tweet_id}")
        if resp.status_code == 404:
            raise ValueError("Bài viết hoặc tài khoản X đã bị xoá/đình chỉ")
        if resp.status_code != 200:
            return None

        data = resp.json()
        tweet = data.get("tweet") or {}
        media = tweet.get("media") or (tweet.get("quote") or {}).get("media")
        if not media:
            raise ValueError("Bài đăng X này không chứa video")

        videos = list(media.get("videos") or [])
        if not videos:
            for item in (media.get("all") or []):
                if (item.get("type") or "").lower() in ("video", "gif"):
                    videos.append(item)

        if not videos:
            raise ValueError("Bài đăng X này chỉ có ảnh/chữ, không chứa video")

        chosen = videos[vid_idx] if vid_idx < len(videos) else videos[0]
        candidates = []
        for v in (chosen.get("variants") or chosen.get("formats") or []):
            v_url = v.get("url") or ""
            ctype = (v.get("content_type") or v.get("container") or "").lower()
            if v_url.startswith("http") and ("mp4" in ctype or ".mp4" in v_url.lower()):
                m_res = RES_IN_URL_RE.search(v_url)
                min_dim = min(int(m_res.group(1)), int(m_res.group(2))) if m_res else 9999
                candidates.append((int(v.get("bitrate") or 0), min_dim, v_url))

        candidates.sort(key=lambda x: x[0], reverse=True)
        mp4_url = None
        if candidates:
            if fmt == "video_720p":
                mp4_url = next((u for _, d, u in candidates if d <= 720), candidates[0][2])
            elif fmt == "video_1080p":
                mp4_url = next((u for _, d, u in candidates if d <= 1080), candidates[0][2])
            else:
                mp4_url = candidates[0][2]
        else:
            mp4_url = chosen.get("url")

        if not mp4_url:
            return None

        author = ((tweet.get("author") or {}).get("screen_name") or "").strip()
        text = re.sub(r"https?://\S+", "", tweet.get("text") or "")
        text = re.sub(r"\s+", " ", text).strip()
        title_parts = []
        if author:
            title_parts.append(f"@{author}")
        if text:
            title_parts.append(text[:65])
        title = " - ".join(title_parts) if title_parts else f"X_{tweet_id}"

        return {"url": mp4_url, "title": title, "is_audio": False}


async def resolve_tiktok_fallback(url: str, fmt: str) -> Optional[dict]:
    async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
        resp = await client.get("https://www.tikwm.com/api/", params={"url": url, "hd": "1"})
        if resp.status_code != 200:
            return None
        payload = resp.json()
        if payload.get("code") != 0 or not payload.get("data"):
            return None
        d = payload["data"]
        title = (d.get("title") or "").strip()[:70] or f"TikTok_{d.get('id', int(time.time()))}"
        if fmt == "audio_mp3" and (d.get("music") or "").startswith("http"):
            return {"url": d["music"], "title": title, "is_audio": True}
        play_url = (d.get("play") or d.get("hdplay")) if fmt == "video_720p" else (d.get("hdplay") or d.get("play"))
        if not play_url or not play_url.startswith("http"):
            return None
        return {"url": play_url, "title": title, "is_audio": False}


async def stream_direct_download(url: str, dest: Path, progress_cb=None) -> None:
    headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
    }
    async with httpx.AsyncClient(follow_redirects=True, timeout=60.0, headers=headers) as client:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("content-length") or 0)
            done = 0
            last_emit = 0.0
            with open(dest, "wb") as f:
                async for chunk in resp.aiter_bytes(65536):
                    f.write(chunk)
                    done += len(chunk)
                    now = time.monotonic()
                    if progress_cb and (now - last_emit > 0.2):
                        last_emit = now
                        pct = min(99.0, (done * 100.0 / total)) if total > 0 else 50.0
                        progress_cb(pct)


def run_ytdlp_blocking(
    target_url: str,
    fmt: str,
    out_dir: Path,
    forced_title: Optional[str],
    cookie_file: Optional[Path] = None,
    progress_cb=None,
) -> Path:
    out_tmpl = (
        str(out_dir / f"{sanitize_filename(forced_title)}.%(ext)s")
        if forced_title
        else str(out_dir / "%(title).90B.%(ext)s")
    )

    def hook(d):
        if not progress_cb:
            return
        st = d.get("status")
        if st == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            pct = (downloaded * 100.0 / total) if total > 0 else 25.0
            info = d.get("info_dict") or {}
            progress_cb("downloading", min(98.0, pct), info.get("title"))
        elif st == "finished":
            progress_cb("merging", 98.0, (d.get("info_dict") or {}).get("title"))

    base_opts = {
        "noplaylist": True,
        "outtmpl": out_tmpl,
        "windowsfilenames": True,
        "nocheckcertificate": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 4,
        "fragment_retries": 4,
        "progress_hooks": [hook],
    }
    if FFMPEG_BIN:
        base_opts["ffmpeg_location"] = FFMPEG_BIN
    if cookie_file and cookie_file.exists():
        base_opts["cookiefile"] = str(cookie_file)

    if fmt == "audio_mp3":
        base_opts["format"] = "bestaudio/best"
        base_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
    else:
        if fmt == "video_720p":
            base_opts["format"] = "bestvideo*[height<=720]+bestaudio/best[height<=720]/best"
        elif fmt == "video_1080p":
            base_opts["format"] = "bestvideo*[height<=1080]+bestaudio/best[height<=1080]/best"
        else:
            base_opts["format"] = "bestvideo*+bestaudio/best"

        # Critical for iPhone Photos compatibility: prefer H.264 + M4A and ensure AAC audio + faststart in MP4!
        base_opts["format_sort"] = ["proto:https", "vcodec:h264", "fps", "res", "acodec:m4a"]
        base_opts["merge_output_format"] = "mp4"
        base_opts["postprocessor_args"] = {
            "merger": ["-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart"]
        }

    is_youtube = detect_platform(target_url) == "YouTube"
    # On cloud datacenter IPs (Render), YouTube challenges default web client.
    # Try Innertube tv_embedded/android_vr/ios clients automatically when no custom cookies exist.
    client_strategies = (
        [["tv_embedded", "android_vr"], ["android_vr"], ["ios"], None]
        if (is_youtube and not cookie_file)
        else [None]
    )

    last_err: Optional[Exception] = None
    for clients in client_strategies:
        opts = dict(base_opts)
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([target_url])
            last_err = None
            break
        except Exception as e:
            last_err = e
            # Clean any partial files before retrying next client
            for p in out_dir.iterdir():
                if p.is_file():
                    p.unlink(missing_ok=True)
            continue

    if last_err is not None:
        raise last_err

    ignored = {".part", ".ytdl", ".tmp", ".temp", ".json", ".jpg", ".jpeg", ".png", ".webp", ".vtt", ".srt"}
    files = [p for p in out_dir.iterdir() if p.is_file() and p.stat().st_size > 0 and p.suffix.lower() not in ignored]
    if not files:
        raise RuntimeError("Không tìm thấy file sau khi tải")
    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    return files[0]


async def process_media_download(
    url: str,
    fmt: str,
    work_dir: Path,
    cookie_file: Optional[Path] = None,
    on_update=None,
) -> tuple[Path, str]:
    platform = detect_platform(url)

    # 1. X / Twitter fast-path (supports 18+/NSFW without cookies!)
    if platform == "X":
        if on_update:
            on_update("fetching", 5.0, None)
        resolved = await resolve_x_direct(url, fmt)
        if resolved:
            title = resolved["title"]
            if on_update:
                on_update("downloading", 8.0, title)
            if fmt != "audio_mp3":
                dest = work_dir / f"{sanitize_filename(title)}.mp4"
                await stream_direct_download(
                    resolved["url"],
                    dest,
                    progress_cb=lambda pct: on_update("downloading", pct, title) if on_update else None,
                )
                return dest, title
            else:
                out_file = await asyncio.to_thread(
                    run_ytdlp_blocking,
                    resolved["url"],
                    fmt,
                    work_dir,
                    title,
                    None,
                    lambda st, pct, t: on_update(st, pct, t or title) if on_update else None,
                )
                return out_file, title

    # 2. General yt-dlp + FFmpeg (with TikTok watermark-free fallback)
    try:
        detected_holder = {"title": None}

        def ytdlp_cb(st: str, pct: float, title: Optional[str]):
            if title:
                detected_holder["title"] = title
            if on_update:
                on_update(st, pct, detected_holder["title"])

        out_file = await asyncio.to_thread(
            run_ytdlp_blocking, url, fmt, work_dir, None, cookie_file, ytdlp_cb
        )
        final_title = detected_holder["title"] or out_file.stem
        return out_file, final_title
    except Exception as primary_err:
        if platform == "TikTok":
            tik = await resolve_tiktok_fallback(url, fmt)
            if tik:
                ext = "mp3" if fmt == "audio_mp3" else "mp4"
                dest = work_dir / f"{sanitize_filename(tik['title'])}.{ext}"
                await stream_direct_download(
                    tik["url"],
                    dest,
                    progress_cb=lambda pct: on_update("downloading", pct, tik["title"]) if on_update else None,
                )
                return dest, tik["title"]
        raise primary_err


def friendly_error(err: Exception) -> str:
    msg = str(err)
    low = msg.lower()
    if "xoá/đình chỉ" in low or "không chứa video" in low or "chỉ có ảnh" in low:
        return msg
    if "not a bot" in low or "sign in to confirm" in low:
        return "YouTube chặn IP Cloud — vào Tuỳ chỉnh dán Cookies hoặc dùng app Android"
    if "no video could be found" in low:
        return "Bài đăng này không chứa video"
    if "unsupported url" in low:
        return "Link này không chứa video hỗ trợ"
    if "private" in low or "login" in low or "sign in" in low:
        return "Video riêng tư — cần dán Cookies trong mục Tuỳ chỉnh"
    clean = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    for line in clean.splitlines():
        if "ERROR:" in line:
            return line.split("ERROR:", 1)[1].strip()[:100]
    return clean.strip()[:100] or "Lỗi tải video"


# ---------------- Background Multi-Link Queue Manager ---------------- #

class QueueTask:
    def __init__(self, client_id: str, url: str, fmt: str):
        self.id = uuid.uuid4().hex[:12]
        self.client_id = client_id
        self.url = url
        self.platform = detect_platform(url)
        self.format = fmt
        self.title = re.sub(r"^https?://(www\.)?", "", url)[:52]
        self.status = "queued"
        self.progress = 0.0
        self.error: Optional[str] = None
        self.file_path: Optional[Path] = None
        self.file_name: Optional[str] = None
        self.file_size: int = 0
        self.mime_type: str = "audio/mpeg" if fmt == "audio_mp3" else "video/mp4"
        self.created_at = time.time()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "url": self.url,
            "platform": self.platform,
            "format": self.format,
            "title": self.title,
            "status": self.status,
            "progress": round(self.progress, 1),
            "error": self.error,
            "file_name": self.file_name,
            "file_size": self.file_size,
            "mime_type": self.mime_type,
            "download_url": f"/api/file/{self.id}" if self.status == "completed" else None,
        }


TASKS: Dict[str, QueueTask] = {}
WORKER_SEMAPHORE = asyncio.Semaphore(3)


async def execute_queue_task(task: QueueTask) -> None:
    task_dir = STORAGE_ROOT / f"task_{task.id}"
    task_dir.mkdir(parents=True, exist_ok=True)
    async with WORKER_SEMAPHORE:
        if task.status == "canceled":
            return
        task.status = "fetching"
        task.progress = 3.0

        def on_update(st: str, pct: float, title: Optional[str]):
            task.status = st
            task.progress = max(task.progress, pct)
            if title:
                task.title = title

        try:
            cookie_file = client_cookies_path(task.client_id)
            out_file, final_title = await process_media_download(
                task.url, task.format, task_dir, cookie_file=cookie_file, on_update=on_update
            )
            task.title = final_title
            task.file_path = out_file
            task.file_name = out_file.name
            task.file_size = out_file.stat().st_size if out_file.exists() else 0
            task.mime_type = "audio/mpeg" if out_file.suffix.lower() == ".mp3" else "video/mp4"
            task.progress = 100.0
            task.status = "completed"
        except Exception as e:
            task.status = "failed"
            task.error = friendly_error(e)
            shutil.rmtree(task_dir, ignore_errors=True)


def cleanup_old_tasks() -> None:
    cutoff = time.time() - 2 * 3600
    expired = [tid for tid, t in TASKS.items() if t.created_at < cutoff]
    for tid in expired:
        t = TASKS.pop(tid, None)
        if t and t.file_path:
            shutil.rmtree(t.file_path.parent, ignore_errors=True)


# ---------------- Apple-Signed iOS Shortcut Generator ---------------- #

def build_signed_ios_shortcut(base_url: str) -> tuple[bytes, bool]:
    safe_key = re.sub(r"[^a-zA-Z0-9._-]", "_", base_url)
    cached_signed = SHORTCUT_CACHE_DIR / f"OmniGrab_{safe_key}_signed.shortcut"
    if cached_signed.exists():
        return cached_signed.read_bytes(), True

    u_if = str(uuid.uuid4()).upper()
    u_ask = str(uuid.uuid4()).upper()
    u_if_out = str(uuid.uuid4()).upper()
    u_urls = str(uuid.uuid4()).upper()
    u_rep = str(uuid.uuid4()).upper()
    u_enc = str(uuid.uuid4()).upper()
    u_dl = str(uuid.uuid4()).upper()

    dl_prefix = f"{base_url.rstrip('/')}/dl?q="
    attach_range = f"{{{len(dl_prefix)}, 1}}"

    actions = [
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": u_if,
                "WFControlFlowMode": 0,
                "WFCondition": 100,
                "WFInput": {
                    "Type": "Variable",
                    "Variable": {
                        "Value": {"Type": "ExtensionInput"},
                        "WFSerializationType": "WFTextTokenAttachment",
                    },
                },
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.gettext",
            "WFWorkflowActionParameters": {
                "WFTextActionText": {
                    "Value": {
                        "attachmentsByRange": {"{0, 1}": {"Type": "ExtensionInput"}},
                        "string": "\ufffc",
                    },
                    "WFSerializationType": "WFTextTokenString",
                }
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": u_if,
                "WFControlFlowMode": 1,
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.ask",
            "WFWorkflowActionParameters": {
                "UUID": u_ask,
                "WFAskActionPrompt": "Dán 1 hoặc nhiều link video",
                "WFInputType": "Text",
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": u_if,
                "WFControlFlowMode": 2,
                "UUID": u_if_out,
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.detect.link",
            "WFWorkflowActionParameters": {
                "UUID": u_urls,
                "WFInput": {
                    "Value": {
                        "attachmentsByRange": {"{0, 1}": {"OutputUUID": u_if_out, "Type": "ActionOutput"}},
                        "string": "\ufffc",
                    },
                    "WFSerializationType": "WFTextTokenString",
                },
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.each",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": u_rep,
                "WFControlFlowMode": 0,
                "WFInput": {
                    "Value": {"OutputUUID": u_urls, "Type": "ActionOutput"},
                    "WFSerializationType": "WFTextTokenAttachment",
                },
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.urlencode",
            "WFWorkflowActionParameters": {
                "UUID": u_enc,
                "WFInput": {
                    "Value": {
                        "attachmentsByRange": {"{0, 1}": {"Type": "Variable", "VariableName": "Repeat Item"}},
                        "string": "\ufffc",
                    },
                    "WFSerializationType": "WFTextTokenString",
                },
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.downloadurl",
            "WFWorkflowActionParameters": {
                "UUID": u_dl,
                "WFURL": {
                    "Value": {
                        "attachmentsByRange": {attach_range: {"OutputUUID": u_enc, "Type": "ActionOutput"}},
                        "string": f"{dl_prefix}\ufffc",
                    },
                    "WFSerializationType": "WFTextTokenString",
                },
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.savetocameraroll",
            "WFWorkflowActionParameters": {
                "WFInput": {
                    "Value": {"OutputUUID": u_dl, "Type": "ActionOutput"},
                    "WFSerializationType": "WFTextTokenAttachment",
                }
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.each",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": u_rep,
                "WFControlFlowMode": 2,
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.notification",
            "WFWorkflowActionParameters": {
                "WFNotificationActionTitle": "OmniGrab",
                "WFNotificationActionBody": "Đã lưu video vào Ảnh!",
            },
        },
    ]

    wf = {
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowIcon": {"WFWorkflowIconStartColor": 255, "WFWorkflowIconGlyphNumber": 59722},
        "WFWorkflowClientVersion": "2605.0.5",
        "WFWorkflowOutputContentItemClasses": [],
        "WFWorkflowHasOutputFallback": False,
        "WFWorkflowActions": actions,
        "WFWorkflowInputContentItemClasses": [
            "WFURLContentItem",
            "WFStringContentItem",
            "WFRichTextContentItem",
            "WFSafariWebPageContentItem",
        ],
        "WFWorkflowTypes": ["ActionExtension", "NCWidget"],
    }

    unsigned_path = SHORTCUT_CACHE_DIR / f"OmniGrab_{safe_key}_unsigned.shortcut"
    unsigned_bytes = plistlib.dumps(wf, fmt=plistlib.FMT_BINARY)
    unsigned_path.write_bytes(unsigned_bytes)

    if Path("/usr/bin/shortcuts").exists():
        res = subprocess.run(
            [
                "/usr/bin/shortcuts",
                "sign",
                "--mode",
                "anyone",
                "--input",
                str(unsigned_path),
                "--output",
                str(cached_signed),
            ],
            capture_output=True,
            timeout=20,
        )
        if res.returncode == 0 and cached_signed.exists():
            return cached_signed.read_bytes(), True

    return unsigned_bytes, False


def generate_icon_png(size: int) -> bytes:
    """Generates a crisp monochrome PNG icon at any size (180, 192, 512) for iOS & Android PWA install."""
    w = h = size
    bg = bytes((20, 20, 19, 255))
    fg = bytes((247, 246, 243, 255))
    cx = size / 2.0

    rows = []
    for y in range(h):
        ny = y / size
        row = bytearray([0])
        for x in range(w):
            nx = x / size
            dx = abs(nx - 0.5)
            draw = False
            # Vertical shaft
            if dx <= 0.045 and 0.24 <= ny <= 0.60:
                draw = True
            # Arrow head V
            if 0.46 <= ny <= 0.68:
                dist = 0.68 - ny
                if dx <= dist + 0.035 and dx >= max(0.0, dist - 0.068):
                    draw = True
            # Bottom bar
            if dx <= 0.18 and 0.72 <= ny <= 0.785:
                draw = True
            row.extend(fg if draw else bg)
        rows.append(bytes(row))

    raw_data = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw_data, 9)) + chunk(b"IEND", b"")


ICON_180_PNG = generate_icon_png(180)
ICON_192_PNG = generate_icon_png(192)
ICON_512_PNG = generate_icon_png(512)


# ---------------- FastAPI Application ---------------- #

app = FastAPI(title="OmniGrab iOS & Web")


class EnqueuePayload(BaseModel):
    client_id: str
    urls: List[str]
    format: str = "video_max"


class CookiesPayload(BaseModel):
    client_id: str
    cookies: str = ""


def resolve_public_base_url(request: Request) -> str:
    env_url = os.environ.get("PUBLIC_BASE_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"


@app.api_route("/health", methods=["GET", "HEAD"])
async def health_check():
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
async def index():
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/sw.js")
async def service_worker():
    return Response(
        content=(STATIC_DIR / "sw.js").read_text(encoding="utf-8"),
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@app.get("/apple-touch-icon.png")
async def apple_touch_icon():
    return Response(content=ICON_180_PNG, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/icon-192.png")
async def icon_192():
    return Response(content=ICON_192_PNG, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/icon-512.png")
async def icon_512():
    return Response(content=ICON_512_PNG, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/manifest.json")
async def pwa_manifest():
    return JSONResponse(
        {
            "id": "/",
            "name": "OmniGrab",
            "short_name": "OmniGrab",
            "description": "Tải video đa nền tảng không quảng cáo",
            "start_url": "/",
            "scope": "/",
            "display": "standalone",
            "orientation": "portrait",
            "background_color": "#F7F6F3",
            "theme_color": "#F7F6F3",
            "icons": [
                {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
            ],
        },
        media_type="application/manifest+json",
    )


@app.post("/api/cookies")
async def api_save_cookies(payload: CookiesPayload):
    safe_cid = re.sub(r"[^a-zA-Z0-9_-]", "", payload.client_id)[:64]
    if not safe_cid:
        raise HTTPException(status_code=400, detail="Thiếu client_id")
    p = COOKIES_DIR / f"{safe_cid}.txt"
    text = payload.cookies.strip()
    if not text:
        p.unlink(missing_ok=True)
        return {"ok": True, "enabled": False}
    p.write_text(text + "\n", encoding="utf-8")
    return {"ok": True, "enabled": True}


@app.get("/api/cookies")
async def api_has_cookies(client_id: str = Query(...)):
    return {"enabled": client_cookies_path(client_id) is not None}


@app.post("/api/enqueue")
async def api_enqueue(payload: EnqueuePayload):
    cleanup_old_tasks()
    extracted: List[str] = []
    for raw in payload.urls:
        for u in extract_urls(raw):
            if u not in extracted:
                extracted.append(u)

    if not extracted:
        raise HTTPException(status_code=400, detail="Không tìm thấy link hợp lệ")

    created = []
    for u in extracted[:25]:
        t = QueueTask(client_id=payload.client_id, url=u, fmt=payload.format)
        TASKS[t.id] = t
        created.append(t.to_dict())
        asyncio.create_task(execute_queue_task(t))

    return {"ok": True, "added": len(created), "tasks": created}


@app.get("/api/tasks")
async def api_list_tasks(client_id: str = Query(...)):
    items = [t for t in TASKS.values() if t.client_id == client_id]
    items.sort(key=lambda x: x.created_at, reverse=True)
    return {"tasks": [t.to_dict() for t in items]}


@app.post("/api/tasks/{task_id}/retry")
async def api_retry_task(task_id: str, client_id: str = Query(...)):
    t = TASKS.get(task_id)
    if not t or t.client_id != client_id:
        raise HTTPException(status_code=404, detail="Không tìm thấy mục tải")
    t.status = "queued"
    t.progress = 0.0
    t.error = None
    asyncio.create_task(execute_queue_task(t))
    return {"ok": True}


@app.delete("/api/tasks/{task_id}")
async def api_delete_task(task_id: str, client_id: str = Query(...)):
    t = TASKS.get(task_id)
    if t and t.client_id == client_id:
        t.status = "canceled"
        TASKS.pop(task_id, None)
        if t.file_path:
            shutil.rmtree(t.file_path.parent, ignore_errors=True)
    return {"ok": True}


@app.post("/api/tasks/clear")
async def api_clear_finished(client_id: str = Query(...)):
    to_delete = [
        tid
        for tid, t in TASKS.items()
        if t.client_id == client_id and t.status in ("completed", "failed", "canceled")
    ]
    for tid in to_delete:
        t = TASKS.pop(tid, None)
        if t and t.file_path:
            shutil.rmtree(t.file_path.parent, ignore_errors=True)
    return {"ok": True}


@app.api_route("/api/file/{task_id}", methods=["GET", "HEAD"])
async def api_download_file(task_id: str):
    t = TASKS.get(task_id)
    if not t or not t.file_path or not t.file_path.exists():
        raise HTTPException(status_code=404, detail="File đã hết hạn hoặc không tồn tại")

    ascii_fallback = "OmniGrab." + t.file_path.suffix.lstrip(".")
    utf8_name = urllib.parse.quote(t.file_name or ascii_fallback)
    headers = {
        "Content-Disposition": f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{utf8_name}",
        "Cache-Control": "no-store",
    }
    return FileResponse(path=t.file_path, media_type=t.mime_type, headers=headers)


@app.get("/dl")
async def instant_shortcut_download(q: str = Query(...), format: str = Query("video_max")):
    urls = extract_urls(q)
    target = urls[0] if urls else q.strip()
    if not target.lower().startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Không tìm thấy link video hợp lệ")

    work_dir = STORAGE_ROOT / f"instant_{uuid.uuid4().hex[:10]}"
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        out_file, _ = await process_media_download(target, format, work_dir, None, None)
        mime = "audio/mpeg" if out_file.suffix.lower() == ".mp3" else "video/mp4"
        ascii_name = "OmniGrab." + out_file.suffix.lstrip(".")
        utf8_name = urllib.parse.quote(out_file.name)

        return FileResponse(
            path=out_file,
            media_type=mime,
            headers={
                "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}",
            },
            background=BackgroundTask(shutil.rmtree, work_dir, True),
        )
    except Exception as e:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(status_code=422, detail=friendly_error(e))


@app.api_route("/OmniGrab.shortcut", methods=["GET", "HEAD"])
async def download_signed_shortcut(request: Request):
    prebuilt = BASE_DIR / "prebuilt_signed.shortcut"
    if prebuilt.exists() and not Path("/usr/bin/shortcuts").exists():
        return Response(
            content=prebuilt.read_bytes(),
            media_type="application/octet-stream",
            headers={"Content-Disposition": 'attachment; filename="OmniGrab.shortcut"'},
        )
    base_url = resolve_public_base_url(request)
    data, signed_ok = await asyncio.to_thread(build_signed_ios_shortcut, base_url)
    if not signed_ok and prebuilt.exists():
        data = prebuilt.read_bytes()
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="OmniGrab.shortcut"'},
    )


@app.get("/install-shortcut")
async def install_shortcut_redirect(request: Request):
    base_url = resolve_public_base_url(request)
    shortcut_url = urllib.parse.quote(f"{base_url}/OmniGrab.shortcut", safe="")
    name = urllib.parse.quote("Tải OmniGrab", safe="")
    return RedirectResponse(url=f"shortcuts://import-shortcut?url={shortcut_url}&name={name}")


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

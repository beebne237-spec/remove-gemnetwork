"""
url_proxy.py  —  Proxy server cho Sora Watermark Remover site
Chạy: python url_proxy.py
Cài:  pip install "fastapi[standard]" uvicorn httpx "yt-dlp[default]" curl-cffi

Port mặc định : 5345
Backend        : localhost:5344

─── Cách dùng với Sora ────────────────────────────────────────────
  Sora yêu cầu đăng nhập OpenAI. Có 2 cách cung cấp cookie:

  Cách 1 (khuyên dùng):
    - Cài extension "Get cookies.txt LOCALLY" trên Chrome/Edge
    - Vào https://sora.chatgpt.com/  (đảm bảo đã đăng nhập)
    - Click extension > Export cookies > lưu file thành cookies.txt
    - Đặt file cookies.txt vào cùng thư mục với url_proxy.py
    - Khởi động lại url_proxy.py

  Cách 2 (nhanh hơn):
    - Mở trang Sora trong Chrome
    - Chuột phải vào video > "Copy video address"
    - Dán link .mp4 trực tiếp vào ô nhập trên site
"""
import asyncio
import io
import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin

import httpx
import uvicorn
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware

# ── Config ──────────────────────────────────────────────────────────────
BACKEND_URL      = "http://localhost:5344/api/v1"
PROXY_PORT       = 5345
REQUEST_TIMEOUT  = 30
DOWNLOAD_TIMEOUT = 300

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

VIDEO_EXTS   = (".mp4", ".mov", ".avi", ".webm", ".mkv")
COOKIES_FILE = Path(__file__).parent / "cookies.txt"

_VIDEO_URL_RE = re.compile(
    r'https?://[^\s"\' <>]+(?:\.mp4|\.mov|\.webm|\.avi|/video|\.m3u8)[^\s"\' <>]*',
    re.IGNORECASE,
)

_executor = ThreadPoolExecutor(max_workers=2)
# ────────────────────────────────────────────────────────────────────────

app = FastAPI(title="SoraWM URL Proxy", version="1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

_INDEX_HTML = Path(__file__).parent / "index.html"

@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def serve_index():
    return HTMLResponse(_INDEX_HTML.read_text(encoding="utf-8"))


# ── Helpers ──────────────────────────────────────────────────────────────

def _make_filename(info: dict) -> str:
    title = re.sub(r'[^\w\-.]', '_', info.get('title', 'video'))[:60]
    ext   = info.get('ext', 'mp4') or 'mp4'
    return f"{title}.{ext}"


def _pick_url(info: dict) -> tuple:
    formats = info.get("formats") or []
    direct  = None
    for fmt in reversed(formats):
        if (
            fmt.get("ext") == "mp4"
            and fmt.get("url")
            and "+" not in (fmt.get("format_id") or "")
        ):
            direct = fmt["url"]
            break
    if not direct:
        direct = info.get("url") or (formats[-1].get("url") if formats else None)
    if not direct:
        raise ValueError("yt-dlp tìm được info nhưng không có direct URL")
    return direct, _make_filename(info)


def _sora_api_fetch_sync(post_id: str):
    """Fetch Sora video URLs via internal mobile API — blocking, run in executor."""
    try:
        from curl_cffi import requests as cffi_req
    except ImportError:
        raise ValueError("Chưa cài curl-cffi. Chạy: pip install curl-cffi")
    session = cffi_req.Session(impersonate="chrome124")
    resp = session.get(
        f"https://sora.chatgpt.com/backend/project_y/post/{post_id}",
        headers={
            "oai-package-name": "com.openai.sora",
            "oai-client-type":  "android",
            "user-agent":       "Sora/1.2025.311 (Android 6.0.1; SAMSUNG-SM-G900A; build 2531100)",
            "accept":           "*/*",
        },
        timeout=20,
    )
    if resp.status_code != 200:
        raise ValueError(f"Sora API trả về HTTP {resp.status_code}")
    data  = resp.json()
    post  = data.get("post") or data
    att   = (post.get("attachments") or [{}])[0]
    enc   = att.get("encodings") or {}
    cdn   = (enc.get("source") or {}).get("path") or att.get("url")
    wm    = (enc.get("source_wm") or {}).get("path") or cdn
    title = post.get("title") or att.get("title") or post_id
    if not cdn:
        raise ValueError("Không tìm thấy URL video trong phản hồi Sora API")
    return cdn, wm, title


def _ytdlp_extract(url: str) -> tuple:
    """Blocking yt-dlp extraction — run in thread executor."""
    try:
        import yt_dlp
    except ImportError:
        raise ValueError("Chưa cài yt-dlp. Chạy: pip install yt-dlp")

    # Check whether curl-cffi is available for real browser impersonation
    try:
        import curl_cffi  # noqa: F401
        has_curl_cffi = True
    except ImportError:
        has_curl_cffi = False

    errors = []

    # Build a list of option variants to try, from most to least capable
    attempts = []

    # Attempt 1: full browser impersonation via curl_cffi (bypasses Cloudflare)
    if has_curl_cffi:
        attempts.append({
            "quiet": True,
            "no_warnings": True,
            "format": "best[ext=mp4]/bestvideo[ext=mp4]+bestaudio/best",
            "noplaylist": True,
            "impersonate": "chrome",   # top-level option — uses curl_cffi
        })

    # Attempt 2: generic impersonate extractor-arg fallback
    attempts.append({
        "quiet": True,
        "no_warnings": True,
        "format": "best[ext=mp4]/bestvideo[ext=mp4]+bestaudio/best",
        "noplaylist": True,
        "http_headers": {"User-Agent": UA},
        "extractor_args": {"generic": {"impersonate": ["chrome-124"]}},
    })

    # Attempt 3: plain request with custom UA (works when no bot protection)
    attempts.append({
        "quiet": True,
        "no_warnings": True,
        "format": "best[ext=mp4]/bestvideo[ext=mp4]+bestaudio/best",
        "noplaylist": True,
        "http_headers": {"User-Agent": UA},
    })

    # Optionally add cookies.txt to every attempt if the file exists
    if COOKIES_FILE.exists():
        attempts = [{**o, "cookiefile": str(COOKIES_FILE)} for o in attempts]

    for i, opts in enumerate(attempts):
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if info:
                return _pick_url(info)
        except Exception as e:
            errors.append(f"attempt{i+1}: {e}")

    raise ValueError(" | ".join(errors) or "unknown error")


def _find_video_in_obj(obj, depth: int = 0):
    if depth > 25:
        return None
    if isinstance(obj, str):
        if obj.startswith("http") and any(e in obj.lower() for e in [".mp4", ".mov", ".webm", ".avi"]):
            return obj
        return None
    if isinstance(obj, dict):
        for v in obj.values():
            r = _find_video_in_obj(v, depth + 1)
            if r:
                return r
    if isinstance(obj, list):
        for item in obj:
            r = _find_video_in_obj(item, depth + 1)
            if r:
                return r
    return None


async def resolve_video_url(raw_url: str) -> tuple:
    headers = {"User-Agent": UA}
    loop = asyncio.get_event_loop()

    # 0. Sora share URL → internal mobile API (fastest, most reliable)
    if re.search(r'sora\.chatgpt\.com/p/s_', raw_url):
        m = re.search(r'sora\.chatgpt\.com/p/(s_[a-zA-Z0-9]+)', raw_url)
        if m:
            try:
                cdn, _wm, title = await loop.run_in_executor(
                    _executor, _sora_api_fetch_sync, m.group(1)
                )
                safe = re.sub(r'[^\w\-]', '_', title)[:60]
                return cdn, f"{safe}.mp4"
            except Exception as _e:
                pass  # fall through to other strategies

    # 1. Direct video by extension
    path = raw_url.split("?")[0].lower()
    if any(path.endswith(ext) for ext in VIDEO_EXTS):
        return raw_url, (raw_url.split("/")[-1].split("?")[0] or "video.mp4")

    # 1b. Pre-signed CDN / storage URLs (Azure SAS, etc.) — always direct download
    if "videos.openai.com" in raw_url or re.search(r'\?(se|sp)=.*&sv=', raw_url):
        return raw_url, "sora_video.mp4"

    # 2. yt-dlp (handles hundreds of sites)
    ytdlp_msg = "not tried"
    try:
        return await loop.run_in_executor(_executor, _ytdlp_extract, raw_url)
    except Exception as e:
        ytdlp_msg = str(e)

    # 3-6. HTML scraping fallback
    async with httpx.AsyncClient(
        follow_redirects=True, timeout=REQUEST_TIMEOUT, headers=headers
    ) as client:
        try:
            head = await client.head(raw_url)
            if "video" in head.headers.get("content-type", "").lower():
                fn = raw_url.split("/")[-1].split("?")[0] or "video.mp4"
                if not any(fn.endswith(e) for e in VIDEO_EXTS):
                    fn += ".mp4"
                return raw_url, fn
        except Exception:
            pass

        resp = await client.get(raw_url)
        html = resp.text

        # __NEXT_DATA__
        m = re.search(
            r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
            html, re.DOTALL | re.IGNORECASE,
        )
        if m:
            try:
                data = json.loads(m.group(1))
                vu   = _find_video_in_obj(data)
                if vu:
                    fn = vu.split("/")[-1].split("?")[0] or "sora_video.mp4"
                    if not any(fn.endswith(e) for e in VIDEO_EXTS):
                        fn += ".mp4"
                    return vu, fn
            except Exception:
                pass

        # og:video
        m = re.search(
            r'<meta[^>]+property=["\']og:video(?::url)?["\'][^>]+content=["\']([^"\']+)["\']',
            html, re.IGNORECASE,
        )
        if m:
            return m.group(1), (m.group(1).split("/")[-1].split("?")[0] or "video.mp4")

        # <video>/<source> tag
        m = re.search(r'<(?:video|source)[^>]+src=["\']([^"\']+)["\']', html, re.IGNORECASE)
        if m:
            vu = m.group(1)
            if not vu.startswith("http"):
                vu = urljoin(raw_url, vu)
            return vu, (vu.split("/")[-1].split("?")[0] or "video.mp4")

        # Raw regex scan
        for mu in _VIDEO_URL_RE.findall(html):
            if ".m3u8" not in mu.lower():
                fn = mu.split("/")[-1].split("?")[0] or "video.mp4"
                if not any(fn.endswith(e) for e in VIDEO_EXTS):
                    fn += ".mp4"
                return mu, fn

    raise HTTPException(
        status_code=400,
        detail=(
            f"Không tìm được video (yt-dlp: {ytdlp_msg[:180]}). "
            "Để dùng với Sora: cài extension 'Get cookies.txt LOCALLY' → "
            f"vào sora.chatgpt.com → Export → lưu thành {COOKIES_FILE} → "
            "khởi động lại proxy. Hoặc chuột phải vào video → 'Copy video address' "
            "và dán link .mp4 trực tiếp."
        ),
    )


# ── Routes ───────────────────────────────────────────────────────────────

@app.post("/submit_url")
async def submit_url(
    url:          str = Query(..., description="URL video"),
    cleaner_type: str = Query(default="lama", description="lama | e2fgvi_hq"),
):
    video_url, filename = await resolve_video_url(url)

    async with httpx.AsyncClient(
        follow_redirects=True, timeout=DOWNLOAD_TIMEOUT, headers={"User-Agent": UA},
    ) as client:
        dl = await client.get(video_url)
        if dl.is_error:
            raise HTTPException(400, f"Không tải được video (HTTP {dl.status_code}).")
        video_bytes = dl.content

    if len(video_bytes) < 1024:
        raise HTTPException(400, "File tải về quá nhỏ, có thể không phải video hợp lệ.")

    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            f"{BACKEND_URL}/submit_remove_task",
            params={"cleaner_type": cleaner_type},
            files={"video": (filename, io.BytesIO(video_bytes), "video/mp4")},
        )

    if resp.is_error:
        raise HTTPException(502, f"Backend lỗi: {resp.text[:300]}")

    return resp.json()


@app.post("/submit_blob")
async def submit_blob(
    video:        UploadFile = File(..., description="Raw video bytes from browser blob URL"),
    cleaner_type: str        = Query(default="lama", description="lama | e2fgvi_hq"),
):
    """
    Nhận video được upload trực tiếp từ bookmarklet chạy trên sora.chatgpt.com.
    Không cần server tải từ net — trình duyệt đã fetch blob và gửi thẳng.
    """
    video_bytes = await video.read()
    if len(video_bytes) < 1024:
        raise HTTPException(400, "Dữ liệu video quá nhỏ, thử lại.")

    filename = video.filename or f"sora_{id(video_bytes)}.mp4"

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(
            f"{BACKEND_URL}/submit_remove_task",
            params={"cleaner_type": cleaner_type},
            files={"video": (filename, io.BytesIO(video_bytes), "video/mp4")},
        )

    if resp.is_error:
        raise HTTPException(502, f"Backend lỗi: {resp.text[:300]}")

    return resp.json()


@app.get("/resolve_sora")
async def resolve_sora(url: str = Query(..., description="Sora share URL")):
    """Resolve a Sora share URL to direct CDN download URLs without downloading."""
    m = re.search(r'sora\.chatgpt\.com/p/(s_[a-zA-Z0-9]+)', url)
    if not m:
        raise HTTPException(400, "URL không hợp lệ. Cần dạng: sora.chatgpt.com/p/s_...")
    post_id = m.group(1)
    loop = asyncio.get_event_loop()
    try:
        cdn, wm, title = await loop.run_in_executor(_executor, _sora_api_fetch_sync, post_id)
    except Exception as e:
        raise HTTPException(400, f"Không lấy được link video: {e}")
    return {"cdn_url": cdn, "wm_url": wm, "title": title, "post_id": post_id}


_ALLOWED_CDN = (
    "videos.openai.com",
    ".blob.core.windows.net",
    ".oaiusercontent.com",
)


def _is_allowed_cdn(url: str) -> bool:
    from urllib.parse import urlparse
    host = urlparse(url).netloc.lower()
    return any(host == h or host.endswith(h) for h in _ALLOWED_CDN)


@app.get("/download_cdn")
async def download_cdn(
    url:      str = Query(..., description="CDN URL to proxy-download"),
    filename: str = Query(default="sora_video.mp4", description="Download filename"),
):
    """Proxy a CDN video URL as a browser download with Content-Disposition header."""
    if not _is_allowed_cdn(url):
        raise HTTPException(400, "Chỉ hỗ trợ CDN của OpenAI/Azure.")
    safe_name = re.sub(r'[^\w\-. ]', '_', filename)[:120] or "sora_video.mp4"
    if not safe_name.lower().endswith('.mp4'):
        safe_name += '.mp4'

    async def _stream():
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=DOWNLOAD_TIMEOUT, headers={"User-Agent": UA}
        ) as client:
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                async for chunk in resp.aiter_bytes(65536):
                    yield chunk

    return StreamingResponse(
        _stream(),
        media_type="video/mp4",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


# ── Backend proxy routes (avoids CORS issues from the browser) ─────────────
@app.get("/api/queue")
async def proxy_queue_status():
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as c:
        r = await c.get(f"{BACKEND_URL}/get_queue_status")
        return r.json()


@app.get("/api/results")
async def proxy_get_results(remove_task_id: str = Query(...)):
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as c:
        r = await c.get(f"{BACKEND_URL}/get_results", params={"remove_task_id": remove_task_id})
        return r.json()


@app.get("/api/download/{task_id}")
async def proxy_download(task_id: str):
    async def _stream():
        async with httpx.AsyncClient(follow_redirects=True, timeout=DOWNLOAD_TIMEOUT) as c:
            async with c.stream("GET", f"{BACKEND_URL}/download/{task_id}") as resp:
                resp.raise_for_status()
                async for chunk in resp.aiter_bytes(65536):
                    yield chunk
    return StreamingResponse(_stream(), media_type="video/mp4",
        headers={"Content-Disposition": f'attachment; filename="{task_id[:8]}_clean.mp4"'})


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "backend": BACKEND_URL,
        "cookies_file": str(COOKIES_FILE),
        "cookies_loaded": COOKIES_FILE.exists(),
    }


if __name__ == "__main__":
    print(f"[url_proxy] Starting on http://0.0.0.0:{PROXY_PORT}")
    print(f"[url_proxy] Backend: {BACKEND_URL}")
    if COOKIES_FILE.exists():
        print(f"[url_proxy] Cookie file: {COOKIES_FILE}  ✓")
    else:
        print(f"[url_proxy] WARNING: No cookies.txt at {COOKIES_FILE}")
        print("[url_proxy]   Sora links require login cookies — see docstring.")
    uvicorn.run(app, host="0.0.0.0", port=PROXY_PORT)

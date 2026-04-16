"""
sora_dl.py — Tải video từ Sora share link
Usage: python sora_dl.py <sora_url> [output_path]
Example: python sora_dl.py https://sora.chatgpt.com/p/s_69aaf7d1f7f48191baf35304c0e448c7
"""
import re
import sys
import uuid
from pathlib import Path

try:
    from curl_cffi import requests
    SESSION = requests.Session(impersonate="chrome124")
    print("[sora_dl] Using curl_cffi (Chrome impersonation)")
except ImportError:
    import requests as requests_plain
    class _Wrap:
        def get(self, url, **kw):  return requests_plain.get(url, **kw)
        def post(self, url, **kw): return requests_plain.post(url, **kw)
    SESSION = _Wrap()
    print("[sora_dl] WARNING: curl_cffi not found, using plain requests (may get 403)")


def extract_post_id(url: str) -> str:
    m = re.search(r"sora\.chatgpt\.com/p/(s_[a-zA-Z0-9]+)", url)
    if not m:
        # also accept bare post IDs
        m2 = re.fullmatch(r"s_[a-zA-Z0-9]+", url.strip())
        if m2:
            return url.strip()
        raise ValueError(f"Cannot parse post ID from: {url}")
    return m.group(1)


def fetch_video_url(post_id: str, auth_token: str = None) -> dict:
    """
    Call Sora internal API to get video metadata.
    Returns dict with keys: url_wm (watermarked), url_raw (no wm if authed), title
    """
    api_url = f"https://sora.chatgpt.com/backend/project_y/post/{post_id}"

    headers = {
        "accept": "*/*",
        "accept-language": "en-US,en;q=0.9",
        "oai-package-name": "com.openai.sora",
        "oai-client-type": "android",
        "oai-device-id": str(uuid.uuid4()),
        "user-agent": "Sora/1.2025.311 (Android 6.0.1; SAMSUNG-SM-G900A; build 2531100)",
    }
    if auth_token:
        headers["authorization"] = f"Bearer {auth_token}"

    resp = SESSION.get(api_url, headers=headers, timeout=20)
    print(f"[sora_dl] API status: {resp.status_code}")

    if resp.status_code == 403:
        raise RuntimeError(
            "403 Cloudflare — chạy script trong browser hoặc dùng bookmarklet.\n"
            "Hoặc cung cấp auth_token từ Sora app."
        )
    if resp.status_code != 200:
        raise RuntimeError(f"API trả về {resp.status_code}: {resp.text[:300]}")

    data = resp.json()
    post = data.get("post") or data

    attachments = post.get("attachments") or []
    if not attachments:
        raise RuntimeError("Không có attachments trong response")

    att = attachments[0]
    encodings = att.get("encodings") or {}

    url_raw = (encodings.get("source") or {}).get("path")
    url_wm  = (encodings.get("source_wm") or {}).get("path") or att.get("url") or att.get("downloadable_url")
    title   = post.get("title") or att.get("title") or post_id

    return {"url_raw": url_raw, "url_wm": url_wm, "title": title}


def download(url: str, dest: Path):
    print(f"[sora_dl] Downloading: {url[:80]}...")
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://sora.chatgpt.com/",
    }
    resp = SESSION.get(url, headers=headers, timeout=300, stream=True)
    if hasattr(resp, 'raise_for_status'):
        resp.raise_for_status()

    total = int(resp.headers.get("content-length", 0))
    done  = 0
    with open(dest, "wb") as f:
        for chunk in resp.iter_content(chunk_size=1024 * 256):
            if chunk:
                f.write(chunk)
                done += len(chunk)
                if total:
                    pct = done * 100 // total
                    print(f"\r  {pct}%  ({done/1024/1024:.1f} MB / {total/1024/1024:.1f} MB)", end="", flush=True)
    print(f"\n[sora_dl] Saved: {dest}")


def run(sora_url: str, output: str = None, token: str = None):
    post_id = extract_post_id(sora_url)
    print(f"[sora_dl] Post ID: {post_id}")

    info = fetch_video_url(post_id, auth_token=token)
    print(f"[sora_dl] Title    : {info['title']}")
    print(f"[sora_dl] Raw URL  : {(info['url_raw'] or 'N/A')[:80]}")
    print(f"[sora_dl] WM  URL  : {(info['url_wm']  or 'N/A')[:80]}")

    # Prefer raw (no watermark) if available, fall back to watermarked
    video_url = info["url_raw"] or info["url_wm"]
    if not video_url:
        raise RuntimeError("Không lấy được URL video từ API")

    # Determine output path
    if output:
        dest = Path(output)
    else:
        safe_title = re.sub(r'[^\w\-.]', '_', info['title'])[:60]
        suffix = "_nowm" if info["url_raw"] else "_wm"
        dest = Path(f"{safe_title or post_id}{suffix}.mp4")

    download(video_url, dest)
    return str(dest)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    url_arg    = sys.argv[1]
    output_arg = sys.argv[2] if len(sys.argv) > 2 else None
    token_arg  = sys.argv[3] if len(sys.argv) > 3 else None

    try:
        saved = run(url_arg, output=output_arg, token=token_arg)
        print(f"\n✅ Done: {saved}")
    except Exception as e:
        print(f"\n❌ Lỗi: {e}")
        sys.exit(1)

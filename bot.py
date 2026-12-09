import html
import http.cookiejar
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections import OrderedDict
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import telebot
import yt_dlp
from telebot import types

try:
    from yt_dlp.networking.impersonate import ImpersonateTarget

    IMPERSONATE_TARGET = ImpersonateTarget.from_str("chrome")
except Exception:
    IMPERSONATE_TARGET = None

# ================= CONFIGURATION =================
BOT_TOKEN = os.environ["BOT_TOKEN"]
BOT_NAME = os.environ.get("BOT_NAME", "AllVidAudioSaver")
MAX_MB = 48  # Telegram Bot API 50MB வரம்பு

START_TIME = time.time()
SHUTDOWN = False

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", threaded=True)
SEM = threading.Semaphore(2)
LOCK = threading.Lock()

active_users = set()
pending_links = OrderedDict()
stats = {"users": set(), "downloads": 0}

HAS_FFMPEG = bool(shutil.which("ffmpeg"))

VIDEO_QUALITIES = ("1080", "720", "480", "360")
AUDIO_QUALITIES = ("320", "192", "128")

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


def _on_sigterm(signum, frame):
    global SHUTDOWN
    SHUTDOWN = True
    try:
        bot.stop_polling()
    except Exception:
        pass


signal.signal(signal.SIGTERM, _on_sigterm)


# ================= OPTIONAL COOKIES (NOT REQUIRED) =================
def _write_cookie_file(env_name, path):
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return None
    if "\n" not in raw and "\\n" in raw:
        raw = raw.replace("\\n", "\n")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(raw + "\n")
        return path
    except Exception:
        return None


YT_COOKIE_FILE = _write_cookie_file("YT_COOKIES", "/tmp/yt_cookies.txt")
IG_COOKIE_FILE = _write_cookie_file("IG_COOKIES", "/tmp/ig_cookies.txt")
FB_COOKIE_FILE = _write_cookie_file("FB_COOKIES", "/tmp/fb_cookies.txt")


# ================= HEALTH SERVER (Render) =================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Video Audio Photo Downloader Bot OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, fmt, *args):
        pass


def run_health():
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()


# ================= HELPERS & KEYBOARDS =================
def detect_platform(url):
    u = url.lower()
    if "instagram.com" in u or "instagr.am" in u:
        return "Instagram"
    if "facebook.com" in u or "fb.watch" in u or "fb.com" in u:
        return "Facebook"
    if "youtube.com" in u or "youtu.be" in u:
        return "YouTube"
    return None


def clean_social_url(url):
    platform = detect_platform(url)
    if platform == "Instagram":
        return url.split("?")[0]
    return url


def extract_url(text):
    m = re.search(r"https?://\S+", text or "")
    if not m:
        return None
    url = m.group(0).strip("()[]<>.,")
    return clean_social_url(url) if detect_platform(url) else None


def save_pending_link(url):
    key = uuid.uuid4().hex[:10]
    with LOCK:
        pending_links[key] = url
        while len(pending_links) > 400:
            pending_links.popitem(last=False)
    return key


def main_bar_kb(link_key, platform=None):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("🎬 Video", callback_data=f"pick:v:{link_key}"),
        types.InlineKeyboardButton("🎵 Audio", callback_data=f"pick:a:{link_key}"),
    )
    if platform in ("Instagram", "Facebook"):
        kb.add(types.InlineKeyboardButton("🖼 Photo", callback_data=f"dl:p:hd:{link_key}"))
    return kb


def video_quality_kb(link_key):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("🎬 1080p Full HD", callback_data=f"dl:v:1080:{link_key}"),
        types.InlineKeyboardButton("🎬 720p HD", callback_data=f"dl:v:720:{link_key}"),
        types.InlineKeyboardButton("📱 480p SD", callback_data=f"dl:v:480:{link_key}"),
        types.InlineKeyboardButton("⚡ 360p Low", callback_data=f"dl:v:360:{link_key}"),
    )
    kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data=f"back:{link_key}"))
    return kb


def audio_quality_kb(link_key):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("🎵 320 kbps (HQ)", callback_data=f"dl:a:320:{link_key}"),
        types.InlineKeyboardButton("🎵 192 kbps", callback_data=f"dl:a:192:{link_key}"),
        types.InlineKeyboardButton("⚡ 128 kbps", callback_data=f"dl:a:128:{link_key}"),
    )
    kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data=f"back:{link_key}"))
    return kb


# ================= COOKIE-FREE HTTP & INSTAGRAM EXTRACTORS =================
def _unescape_url(u):
    u = html.unescape(u)
    u = u.replace("\\/", "/").replace("\\u0026", "&").replace("\\u003d", "=")
    return u.strip()


def _extract_ig_shortcode(url):
    m = re.search(r"instagram\.com/(?:[^/]+/)?(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", url)
    return m.group(1) if m else None


def _build_opener(cookie_file=None):
    handlers = []
    if cookie_file and os.path.exists(cookie_file):
        try:
            cj = http.cookiejar.MozillaCookieJar()
            cj.load(cookie_file, ignore_discard=True, ignore_expires=True)
            handlers.append(urllib.request.HTTPCookieProcessor(cj))
        except Exception:
            pass
    return urllib.request.build_opener(*handlers)


def _http_fetch_text(url, cookie_file=None, ua=DESKTOP_UA, extra_headers=None, data=None):
    opener = _build_opener(cookie_file)
    headers = {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers)
    with opener.open(req, timeout=15) as resp:
        final_url = resp.geturl()
        body = resp.read(3_000_000).decode("utf-8", errors="ignore")
        return final_url, body


def _find_instagram_video_no_cookies(url):
    code = _extract_ig_shortcode(url)
    if not code:
        return None, None

    # Method 1: Public Embed Captioned Page (works without login)
    for path_type in ("p", "reel"):
        embed_url = f"https://www.instagram.com/{path_type}/{code}/embed/captioned/"
        try:
            _, body = _http_fetch_text(
                embed_url,
                cookie_file=IG_COOKIE_FILE,
                extra_headers={
                    "Referer": "https://www.instagram.com/",
                    "Sec-Fetch-Dest": "iframe",
                    "Sec-Fetch-Mode": "navigate",
                },
            )
            for pat in (
                r'"video_url"\s*:\s*"(https?:\\?/\\?/[^"]+)"',
                r'<video[^>]+src="(https?://[^"]+)"',
                r'"contentUrl"\s*:\s*"(https?:\\?/\\?/[^"]+)"',
            ):
                m = re.search(pat, body)
                if m:
                    v_url = _unescape_url(m.group(1))
                    if v_url.startswith("http"):
                        title_m = re.search(r'"caption"\s*:\s*"([^"]{1,100})"', body)
                        title = title_m.group(1) if title_m else f"Instagram Reel ({code})"
                        return v_url, title
        except Exception:
            continue

    # Method 2: Public GraphQL endpoint (no session required for public reels)
    try:
        variables = json.dumps({"shortcode": code})
        payload = f"variables={urllib.parse.quote(variables)}&doc_id=24368985919464652".encode("utf-8")
        _, body = _http_fetch_text(
            "https://www.instagram.com/graphql/query",
            cookie_file=IG_COOKIE_FILE,
            data=payload,
            extra_headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-IG-App-ID": "936619743392459",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"https://www.instagram.com/reel/{code}/",
                "Origin": "https://www.instagram.com",
            },
        )
        m = re.search(r'"video_url"\s*:\s*"(https?:\\?/\\?/[^"]+)"', body)
        if m:
            v_url = _unescape_url(m.group(1))
            if v_url.startswith("http"):
                return v_url, f"Instagram Reel ({code})"
    except Exception:
        pass

    return None, None


def _download_ig_direct_fallback(url, fmt_type, quality, out_dir):
    v_url, title = _find_instagram_video_no_cookies(url)
    if not v_url:
        return None

    os.makedirs(out_dir, exist_ok=True)
    raw_mp4 = os.path.join(out_dir, "ig_raw.mp4")

    opener = _build_opener(IG_COOKIE_FILE)
    req = urllib.request.Request(
        v_url,
        headers={
            "User-Agent": DESKTOP_UA,
            "Referer": "https://www.instagram.com/",
        },
    )
    with opener.open(req, timeout=25) as resp, open(raw_mp4, "wb") as f:
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > 65 * 1024 * 1024:
                return None
            f.write(chunk)

    if not os.path.exists(raw_mp4) or os.path.getsize(raw_mp4) < 5000:
        return None

    is_audio = fmt_type == "a"
    final_path = raw_mp4
    actual_q = f"{quality}p"

    if is_audio:
        if HAS_FFMPEG:
            mp3_path = os.path.join(out_dir, "ig_audio.mp3")
            subprocess.run(
                ["ffmpeg", "-y", "-i", raw_mp4, "-vn", "-b:a", f"{quality}k", mp3_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 1000:
                final_path = mp3_path
                actual_q = f"{quality} kbps MP3"
            else:
                actual_q = "Original Audio"
        else:
            actual_q = "Original Audio"
    else:
        size_mb = os.path.getsize(raw_mp4) / (1024 * 1024)
        target_h = int(quality)
        if HAS_FFMPEG and (target_h <= 480 or size_mb > 48.0):
            scaled_mp4 = os.path.join(out_dir, "ig_scaled.mp4")
            h_val = min(target_h, 480) if size_mb > 48.0 else target_h
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    raw_mp4,
                    "-vf",
                    f"scale=-2:'min({h_val},ih)'",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "26",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    scaled_mp4,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if os.path.exists(scaled_mp4) and os.path.getsize(scaled_mp4) > 5000:
                final_path = scaled_mp4
                actual_q = f"{h_val}p"
        else:
            actual_q = "Original HD"

    size_mb = os.path.getsize(final_path) / (1024 * 1024)
    if size_mb > 49.5:
        return None

    return {
        "path": final_path,
        "title": (title or "Instagram Video")[:80],
        "duration": 0,
        "platform": "Instagram",
        "quality_label": actual_q,
        "size_mb": size_mb,
        "is_audio": is_audio,
    }


# ================= PHOTO DOWNLOAD ENGINE (Instagram & Facebook) =================
def _extract_og_images(page_html):
    found = []
    patterns = (
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
        r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
    )
    for pat in patterns:
        for m in re.findall(pat, page_html, re.I):
            found.append(_unescape_url(m))
    return found


def _dedupe_urls(urls, bad_substrings=()):
    seen = set()
    clean = []
    for u in urls:
        if not u or not u.startswith("http"):
            continue
        low = u.lower()
        if any(b in low for b in bad_substrings):
            continue
        key = u.split("?")[0]
        if key in seen:
            continue
        seen.add(key)
        clean.append(u)
    return clean


def _find_instagram_photos(url):
    candidates = []
    bad = ("s150x150", "p150x150", "profile_pic", "static.cdninstagram.com", "rsrc.php", "sprite")

    code = _extract_ig_shortcode(url)
    if code:
        embed_url = f"https://www.instagram.com/p/{code}/embed/captioned/"
        try:
            _, body = _http_fetch_text(embed_url, cookie_file=IG_COOKIE_FILE)
            for m in re.findall(r'"display_url"\s*:\s*"(https?:\\?/\\?/[^"]+)"', body):
                candidates.append(_unescape_url(m))
            for m in re.findall(
                r'<img[^>]+class="[^"]*EmbeddedMediaImage[^"]*"[^>]+src="([^"]+)"', body, re.I
            ):
                candidates.append(_unescape_url(m))
            if not candidates:
                for m in re.findall(
                    r'<img[^>]+src="(https://[^"]*cdninstagram\.com[^"]+)"', body, re.I
                ):
                    candidates.append(_unescape_url(m))
        except Exception:
            pass

    if not candidates:
        try:
            _, body = _http_fetch_text(url, cookie_file=IG_COOKIE_FILE)
            for m in re.findall(r'"display_url"\s*:\s*"(https?:\\?/\\?/[^"]+)"', body):
                candidates.append(_unescape_url(m))
            candidates.extend(_extract_og_images(body))
        except Exception:
            pass

    return _dedupe_urls(candidates, bad_substrings=bad)[:10]


def _find_facebook_photos(url):
    candidates = []
    bad = ("static.xx.fbcdn.net", "rsrc.php", "emoji.php", "/images/fb_icon", "facebook.com/images")

    for ua in (DESKTOP_UA, "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"):
        try:
            _, body = _http_fetch_text(url, cookie_file=FB_COOKIE_FILE, ua=ua)
            for pat in (
                r'"viewer_image"\s*:\s*\{"height":\d+,"width":\d+,"uri":"(https?:\\?/\\?/[^"]+)"',
                r'"photo_image"\s*:\s*\{[^}]*"uri"\s*:\s*"(https?:\\?/\\?/[^"]+)"',
                r'"image"\s*:\s*\{"uri"\s*:\s*"(https?:\\?/\\?/scontent[^"]+)"',
            ):
                for m in re.findall(pat, body):
                    candidates.append(_unescape_url(m))
            candidates.extend(_extract_og_images(body))
            if candidates:
                break
        except Exception:
            continue

    cleaned = _dedupe_urls(candidates, bad_substrings=bad)
    scontent = [u for u in cleaned if "scontent" in u.lower()]
    return (scontent or cleaned)[:10]


def _fallback_ytdlp_thumbnail(url, platform):
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}
    if IMPERSONATE_TARGET is not None:
        opts["impersonate"] = IMPERSONATE_TARGET
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                return []
            if "entries" in info and info["entries"]:
                return [e["thumbnail"] for e in info["entries"] if e and e.get("thumbnail")][:10]
            if info.get("thumbnail"):
                return [info["thumbnail"]]
    except Exception:
        pass
    return []


def _download_image_file(img_url, dest_path, cookie_file=None):
    opener = _build_opener(cookie_file)
    req = urllib.request.Request(img_url, headers={"User-Agent": DESKTOP_UA})
    with opener.open(req, timeout=15) as resp:
        data = resp.read(20 * 1024 * 1024)
        if len(data) < 2048:
            return None
        ctype = (resp.headers.get("Content-Type") or "").lower()
        is_img = (
            ctype.startswith("image/")
            or data.startswith(b"\xff\xd8")
            or data.startswith(b"\x89PNG")
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        )
        if not is_img:
            return None
        ext = ".png" if data.startswith(b"\x89PNG") else ".jpg"
        final_path = dest_path + ext
        with open(final_path, "wb") as f:
            f.write(data)
        return final_path


def download_photos(url, out_dir):
    platform = detect_platform(url)
    os.makedirs(out_dir, exist_ok=True)
    cookie_file = IG_COOKIE_FILE if platform == "Instagram" else FB_COOKIE_FILE

    if platform == "Instagram":
        img_urls = _find_instagram_photos(url)
    elif platform == "Facebook":
        img_urls = _find_facebook_photos(url)
    else:
        return None, "போட்டோ டவுன்லோட் Instagram மற்றும் Facebook-க்கு மட்டுமே."

    if not img_urls:
        img_urls = _fallback_ytdlp_thumbnail(url, platform)

    if not img_urls:
        return (
            None,
            f"❌ {platform} போட்டோவை எடுக்க முடியவில்லை. இது Private போஸ்டாக இருக்கலாம்; வேறு Public போஸ்ட் லிங்க் அனுப்பவும்.",
        )

    saved_paths = []
    for i, img_u in enumerate(img_urls):
        try:
            p = _download_image_file(img_u, os.path.join(out_dir, f"photo_{i}"), cookie_file)
            if p:
                saved_paths.append(p)
        except Exception:
            continue

    if not saved_paths:
        return None, f"❌ {platform} போட்டோ கோப்பைப் பதிவிறக்க முடியவில்லை. Public போஸ்ட் லிங்க் அனுப்பவும்."

    return {"paths": saved_paths, "platform": platform}, None


# ================= VIDEO & AUDIO DOWNLOAD ENGINE =================
def build_format_string(fmt_type, quality):
    if fmt_type == "a":
        return "bestaudio[ext=m4a]/bestaudio[filesize<48M]/bestaudio/best"

    h = int(quality)
    if HAS_FFMPEG:
        return (
            f"bestvideo[height<={h}][ext=mp4][filesize<44M]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={h}]+bestaudio/"
            f"best[height<={h}][ext=mp4][filesize<48M]/"
            f"best[height<={h}][ext=mp4]/best[height<={h}]/best"
        )
    return (
        f"best[height<={h}][ext=mp4][filesize<48M]/"
        f"best[height<={h}][ext=mp4]/"
        f"best[height<={h}]/18/best[ext=mp4]/best"
    )


def pick_output_file(out_dir, is_audio):
    files = [
        os.path.join(out_dir, f)
        for f in sorted(os.listdir(out_dir))
        if not f.endswith((".part", ".ytdl")) and os.path.isfile(os.path.join(out_dir, f))
    ]
    files = [f for f in files if os.path.getsize(f) > 0]
    if not files:
        return None
    preferred_ext = ".mp3" if is_audio else ".mp4"
    for f in files:
        if f.lower().endswith(preferred_ext):
            return f
    return files[0]


def _run_ytdlp(url, opts):
    if IMPERSONATE_TARGET is not None:
        opts_imp = dict(opts)
        opts_imp["impersonate"] = IMPERSONATE_TARGET
        try:
            with yt_dlp.YoutubeDL(opts_imp) as ydl:
                return ydl.extract_info(url, download=True)
        except Exception as e:
            if "impersonate" not in str(e).lower():
                raise
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=True)


def download_media(url, fmt_type, quality, out_dir):
    platform = detect_platform(url)
    os.makedirs(out_dir, exist_ok=True)
    is_audio = fmt_type == "a"

    opts = {
        "format": build_format_string(fmt_type, quality),
        "outtmpl": os.path.join(out_dir, "media.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": MAX_MB * 1024 * 1024,
        "socket_timeout": 20,
        "retries": 2,
        "http_headers": {"User-Agent": DESKTOP_UA},
    }

    if platform == "YouTube":
        opts["extractor_args"] = {"youtube": {"player_client": ["tv", "web_embedded", "web"]}}

    if HAS_FFMPEG:
        if is_audio:
            opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": str(quality),
                }
            ]
        else:
            opts["merge_output_format"] = "mp4"

    if platform == "YouTube" and YT_COOKIE_FILE:
        opts["cookiefile"] = YT_COOKIE_FILE
    elif platform == "Instagram" and IG_COOKIE_FILE:
        opts["cookiefile"] = IG_COOKIE_FILE
    elif platform == "Facebook" and FB_COOKIE_FILE:
        opts["cookiefile"] = FB_COOKIE_FILE

    try:
        info = _run_ytdlp(url, opts)
        if not info:
            raise RuntimeError("Empty info")
        if "entries" in info and info["entries"]:
            info = info["entries"][0]

        filepath = pick_output_file(out_dir, is_audio)
        if not filepath:
            raise RuntimeError("No output file")

        size_mb = os.path.getsize(filepath) / (1024 * 1024)
        if size_mb > 49.5:
            return (
                None,
                f"கோப்பு அளவு அதிகமாக உள்ளது ({size_mb:.1f} MB). 480p அல்லது 360p குவாலிட்டி முயற்சிக்கவும்.",
            )

        if is_audio:
            actual_q = f"{quality} kbps MP3" if HAS_FFMPEG else "Original Audio"
        else:
            actual_h = info.get("height")
            actual_q = f"{actual_h}p" if actual_h else f"{quality}p"

        return {
            "path": filepath,
            "title": (info.get("title") or platform or "Media")[:80],
            "duration": int(info.get("duration") or 0),
            "platform": platform,
            "quality_label": actual_q,
            "size_mb": size_mb,
            "is_audio": is_audio,
        }, None

    except Exception as e:
        # Cookie-free Instagram fallback when yt-dlp hits Instagram's anonymous wall
        if platform == "Instagram":
            fb_item = _download_ig_direct_fallback(url, fmt_type, quality, out_dir)
            if fb_item:
                return fb_item, None
        raise e


def classify_error(err_text, platform):
    low = str(err_text).lower()
    if "no video" in low or "no formats found" in low:
        return "🖼 இது போட்டோ போஸ்ட் போல் தெரிகிறது! லிங்க்கை அனுப்பி <b>🖼 Photo</b> பட்டனைத் தட்டவும்."
    if "private" in low or "unavailable" in low:
        return "❌ இது Private போஸ்ட் அல்லது நீக்கப்பட்ட லிங்க். Public லிங்க் அனுப்பவும்."
    if "larger than" in low or "max-filesize" in low:
        return "⚠️ இந்த குவாலிட்டியில் அளவு 50 MB-ஐ விடப் பெரியது. குறைந்த குவாலிட்டி (480p/360p) தேர்ந்தெடுக்கவும்."
    if "sign in" in low or "not a bot" in low or "login required" in low or "empty media" in low:
        return (
            f"⚠️ {platform} இந்த லிங்க்கைத் தற்காலிகமாகத் தடுக்கிறது.\n"
            "இது Private கணக்காக இருக்கலாம் அல்லது சில நிமிடங்கள் கழித்து மீண்டும் முயற்சிக்கவும்."
        )
    return "❌ டவுன்லோட் செய்ய முடியவில்லை. வேறு குவாலிட்டி அல்லது Public லிங்க் முயற்சிக்கவும்."


def worker(cid, mid, url, fmt_type, quality):
    platform = detect_platform(url)
    out_dir = f"/tmp/vid_{cid}_{mid}"

    try:
        if fmt_type == "p":
            try:
                bot.edit_message_text(f"⏳ <b>{platform} Photo 🖼</b> டவுன்லோட் ஆகிறது...", cid, mid)
            except Exception:
                pass

            with SEM:
                res, err = download_photos(url, out_dir)

            if err or not res:
                bot.edit_message_text(f"⚠️ {html.escape(err or 'Photo download failed')}", cid, mid)
                return

            try:
                bot.edit_message_text("📤 போட்டோ அனுப்புகிறது...", cid, mid)
            except Exception:
                pass

            paths = res["paths"]
            caption = f"🖼 <b>{res['platform']} Photo</b> ({len(paths)} image{'s' if len(paths) > 1 else ''})"

            if len(paths) == 1:
                with open(paths[0], "rb") as f:
                    bot.send_photo(cid, f, caption=caption)
            else:
                handles = []
                media = []
                try:
                    for idx, p in enumerate(paths[:10]):
                        fh = open(p, "rb")
                        handles.append(fh)
                        if idx == 0:
                            media.append(types.InputMediaPhoto(fh, caption=caption, parse_mode="HTML"))
                        else:
                            media.append(types.InputMediaPhoto(fh))
                    bot.send_media_group(cid, media)
                finally:
                    for fh in handles:
                        try:
                            fh.close()
                        except Exception:
                            pass

            with LOCK:
                stats["downloads"] += 1
            try:
                bot.delete_message(cid, mid)
            except Exception:
                pass
            return

        q_txt = f"{quality} kbps 🎵" if fmt_type == "a" else f"{quality}p 🎬"
        try:
            bot.edit_message_text(f"⏳ <b>{platform} ({q_txt})</b> டவுன்லோட் ஆகிறது...", cid, mid)
        except Exception:
            pass

        with SEM:
            item, err = download_media(url, fmt_type, quality, out_dir)

        if err or not item:
            bot.edit_message_text(f"⚠️ {html.escape(err or 'Download failed')}", cid, mid)
            return

        try:
            bot.edit_message_text("📤 அனுப்புகிறது...", cid, mid)
        except Exception:
            pass

        caption = (
            f"<b>{html.escape(item['title'])}</b>\n"
            f"📌 <i>{item['platform']}</i>  •  ⚙️ <b>{item['quality_label']}</b>  •  📦 {item['size_mb']:.1f} MB"
        )

        with open(item["path"], "rb") as f:
            if item["is_audio"]:
                bot.send_audio(
                    cid,
                    f,
                    duration=item["duration"] or None,
                    title=item["title"][:64],
                    caption=caption,
                )
            else:
                bot.send_video(
                    cid,
                    f,
                    duration=item["duration"] or None,
                    caption=caption,
                    supports_streaming=True,
                )

        with LOCK:
            stats["downloads"] += 1
        try:
            bot.delete_message(cid, mid)
        except Exception:
            pass

    except Exception as e:
        print(f"[dl err] ({platform} {fmt_type} {quality}) {e}")
        msg = classify_error(e, platform)
        try:
            bot.edit_message_text(msg, cid, mid)
        except Exception:
            bot.send_message(cid, msg)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)
        with LOCK:
            active_users.discard(cid)


# ================= HANDLERS =================
@bot.message_handler(commands=["start"])
def on_start(m):
    with LOCK:
        stats["users"].add(m.chat.id)
    name = html.escape(m.from_user.first_name or "Friend")
    bot.send_message(
        m.chat.id,
        f"👋 வணக்கம் <b>{name}</b>!\n\n"
        "📥 <b>Instagram, Facebook அல்லது YouTube</b> லிங்க்கை அனுப்புங்கள்.\n"
        "🎬 <b>Video</b>, 🎵 <b>Audio</b> (Quality தேர்வுடன்) மற்றும் 🖼 <b>IG / FB Photo</b> உடனே டவுன்லோட் செய்யலாம்.",
    )


@bot.message_handler(commands=["status"])
def on_status(m):
    up = str(timedelta(seconds=int(time.time() - START_TIME)))
    with LOCK:
        u, d = len(stats["users"]), stats["downloads"]
    bot.send_message(
        m.chat.id,
        f"📊 <b>{html.escape(BOT_NAME)}</b>\n"
        f"⏱ Uptime: <code>{up}</code>\n"
        f"👥 Users: {u}\n"
        f"📥 Downloads: {d}",
    )


@bot.message_handler(content_types=["text"])
def on_text(m):
    cid = m.chat.id
    url = extract_url(m.text)
    if not url:
        bot.reply_to(m, "🔗 சரியான <b>Instagram, Facebook அல்லது YouTube</b> லிங்க் அனுப்பவும்.")
        return

    with LOCK:
        stats["users"].add(cid)

    platform = detect_platform(url)
    key = save_pending_link(url)
    bot.reply_to(
        m,
        f"📥 <b>{platform}</b> — எது வேண்டும்?",
        reply_markup=main_bar_kb(key, platform),
    )


@bot.callback_query_handler(func=lambda c: True)
def on_callback(c):
    cid = c.message.chat.id
    mid = c.message.message_id
    data = c.data or ""

    if data.startswith("pick:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            return
        _, fmt_type, key = parts
        with LOCK:
            url = pending_links.get(key)
        if not url:
            bot.answer_callback_query(c.id, "லிங்க் காலாவதியாகிவிட்டது, மீண்டும் அனுப்பவும்.", show_alert=True)
            return

        platform = detect_platform(url)
        if fmt_type == "v":
            bot.edit_message_text(
                f"🎬 <b>{platform} — Video Quality தேர்ந்தெடுக்கவும்:</b>",
                cid,
                mid,
                reply_markup=video_quality_kb(key),
            )
        else:
            bot.edit_message_text(
                f"🎵 <b>{platform} — Audio Quality தேர்ந்தெடுக்கவும்:</b>",
                cid,
                mid,
                reply_markup=audio_quality_kb(key),
            )
        bot.answer_callback_query(c.id)
        return

    if data.startswith("back:"):
        key = data.split(":", 1)[1]
        with LOCK:
            url = pending_links.get(key)
        if not url:
            bot.answer_callback_query(c.id, "லிங்க் காலாவதியாகிவிட்டது, மீண்டும் அனுப்பவும்.", show_alert=True)
            return
        platform = detect_platform(url)
        bot.edit_message_text(
            f"📥 <b>{platform}</b> — எது வேண்டும்?",
            cid,
            mid,
            reply_markup=main_bar_kb(key, platform),
        )
        bot.answer_callback_query(c.id)
        return

    if data.startswith("dl:"):
        parts = data.split(":", 3)
        if len(parts) != 4:
            return
        _, fmt_type, quality, key = parts

        valid = (
            (fmt_type == "v" and quality in VIDEO_QUALITIES)
            or (fmt_type == "a" and quality in AUDIO_QUALITIES)
            or (fmt_type == "p" and quality == "hd")
        )
        if not valid:
            bot.answer_callback_query(c.id, "Invalid selection")
            return

        with LOCK:
            url = pending_links.get(key)
            if not url:
                bot.answer_callback_query(c.id, "லிங்க் காலாவதியாகிவிட்டது, மீண்டும் அனுப்பவும்.", show_alert=True)
                return
            if cid in active_users:
                bot.answer_callback_query(c.id, "⏳ ஏற்கனவே ஒன்று டவுன்லோட் ஆகிறது, சிறிது காத்திருக்கவும்.", show_alert=True)
                return
            active_users.add(cid)

        bot.answer_callback_query(c.id, "தொடங்குகிறது...")
        threading.Thread(target=worker, args=(cid, mid, url, fmt_type, quality), daemon=True).start()


if __name__ == "__main__":
    threading.Thread(target=run_health, daemon=True).start()
    print(f"{BOT_NAME} (Cookie-Free Video, Audio & Photo) started...")
    time.sleep(2)
    while not SHUTDOWN:
        try:
            bot.delete_webhook(drop_pending_updates=False)
            bot.infinity_polling(timeout=30, long_polling_timeout=25, skip_pending=False)
        except Exception as e:
            if SHUTDOWN:
                break
            if "409" in str(e):
                time.sleep(5)
            else:
                print(f"[poll err] {e}")
                time.sleep(4)

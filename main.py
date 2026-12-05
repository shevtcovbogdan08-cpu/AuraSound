import os
import re
import time
import threading
from urllib.parse import urlparse

import requests
from flask import Flask, Response, jsonify, render_template, request
from yt_dlp import YoutubeDL

app = Flask(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
ALLOWED_HOSTS = ("soundcloud.com", "youtube.com", "youtu.be")
CTYPES = {"mp3": "audio/mpeg", "m4a": "audio/mp4", "mp4": "audio/mp4", "aac": "audio/aac",
          "webm": "audio/webm", "opus": "audio/ogg", "ogg": "audio/ogg", "wav": "audio/wav",
          "flac": "audio/flac"}

_lock = threading.Lock()
_search_cache = {}   # query -> (expires, results)
_stream_cache = {}   # track url -> dict(direct, headers, ctype, exp)


# ----------------------------------------------------------------- helpers
def allowed_url(url):
    try:
        p = urlparse(url)
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    return p.scheme in ("http", "https") and any(host == d or host.endswith("." + d) for d in ALLOWED_HOSTS)


def cache_put(store, key, value, limit=300):
    with _lock:
        if len(store) >= limit:
            for k in sorted(store, key=lambda x: store[x][0] if isinstance(store[x], tuple) else store[x]["exp"])[:limit // 3]:
                store.pop(k, None)
        store[key] = value


def run_search(prefix, query):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
        "default_search": prefix,
        "socket_timeout": 15,
    }
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"{prefix}:{query}", download=False)
    return (info or {}).get("entries") or []


def normalize(entry, source):
    if not entry:
        return None
    url = entry.get("webpage_url") or entry.get("url") or ""
    if not url.startswith("http"):
        if source == "youtube" and entry.get("id"):
            url = f"https://www.youtube.com/watch?v={entry['id']}"
        else:
            return None
    duration = entry.get("duration")
    if source == "youtube" and duration and duration > 1200:
        return None  # отсекаем сборники и миксы
    art = entry.get("thumbnail") or ""
    if not art:
        thumbs = entry.get("thumbnails") or []
        art = (thumbs[-1].get("url") if thumbs else "") or ""
    if "sndcdn.com" in art:
        art = re.sub(r"-(?:large|crop|badge|small|tiny|original|t\d+x\d+)\.", "-t500x500.", art)
    artist = entry.get("uploader") or entry.get("channel") or entry.get("uploader_id") or ""
    artist = re.sub(r"\s*-\s*Topic\s*$", "", artist, flags=re.I)
    return {
        "id": str(entry.get("id") or url),
        "url": url,
        "title": entry.get("title") or "Без названия",
        "artist": artist or "Неизвестный исполнитель",
        "duration": int(duration) if duration else 0,
        "artwork": art,
        "source": source,
    }


# ------------------------------------------------------------------ routes
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/healthz")
def healthz():
    return {"status": "ok"}


@app.route("/api/search")
def api_search():
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify(results=[])
    key = q.lower()
    hit = _search_cache.get(key)
    if hit and hit[0] > time.time():
        return jsonify(results=hit[1])

    results, errors = [], 0
    try:
        for e in run_search("scsearch15", q):
            t = normalize(e, "soundcloud")
            if t:
                results.append(t)
    except Exception:
        errors += 1

    if len(results) < 3:  # запасной поиск
        try:
            seen = {t["url"] for t in results}
            for e in run_search("ytsearch15", q):
                t = normalize(e, "youtube")
                if t and t["url"] not in seen:
                    results.append(t)
        except Exception:
            errors += 1

    if not results and errors >= 2:
        return jsonify(results=[], error="search_failed"), 502
    cache_put(_search_cache, key, (time.time() + 600, results))
    return jsonify(results=results)


def resolve_stream(url, force=False):
    now = time.time()
    c = _stream_cache.get(url)
    if c and not force and c["exp"] > now:
        return c
    opts = {
        "format": "bestaudio[protocol^=http][protocol!*=m3u8][protocol!*=dash]/bestaudio[ext=mp3]/bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 15,
    }
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info and info.get("entries"):
        info = next((e for e in info["entries"] if e), None)
    if not info or not info.get("url"):
        raise RuntimeError("no direct url")
    proto = str(info.get("protocol") or "")
    if "m3u8" in proto or ".m3u8" in info["url"]:
        raise RuntimeError("hls only")
    c = {
        "direct": info["url"],
        "headers": dict(info.get("http_headers") or {}),
        "ctype": CTYPES.get(str(info.get("ext") or "").lower(), ""),
        "exp": now + 900,
    }
    cache_put(_stream_cache, url, c)
    return c


@app.route("/api/stream")
def api_stream():
    url = (request.args.get("url") or "").strip()
    if not allowed_url(url):
        return jsonify(error="bad_url"), 400
    client_range = request.headers.get("Range")
    up = None
    for attempt in (0, 1):
        try:
            c = resolve_stream(url, force=attempt == 1)
        except Exception as ex:
            return jsonify(error="resolve_failed", detail=str(ex)[:200]), 502
        h = dict(c["headers"])
        h.setdefault("User-Agent", UA)
        h["Accept-Encoding"] = "identity"
        if client_range:
            h["Range"] = client_range
        try:
            up = requests.get(c["direct"], headers=h, stream=True, timeout=(8, 30))
        except requests.RequestException:
            up = None
            if attempt == 0:
                continue
            return jsonify(error="upstream_unreachable"), 502
        if up.status_code in (403, 404, 410) and attempt == 0:
            up.close()
            up = None
            continue
        break
    if up is None or up.status_code >= 400:
        if up is not None:
            up.close()
        return jsonify(error="upstream_error"), 502

    ctype = up.headers.get("Content-Type", "")
    if not ctype.startswith("audio"):
        ctype = c["ctype"] or "audio/mpeg"
    headers = {
        "Content-Type": ctype,
        "Accept-Ranges": "bytes",
        "Access-Control-Allow-Origin": "*",
        "Cache-Control": "private, max-age=3600",
    }
    for k in ("Content-Length", "Content-Range"):
        if k in up.headers:
            headers[k] = up.headers[k]

    def generate():
        try:
            for chunk in up.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        finally:
            up.close()

    return Response(generate(), status=up.status_code, headers=headers, direct_passthrough=True)


# ----------------------------------------------------------------- lyrics
def clean_text(s):
    s = s or ""
    s = re.sub(r"\.(mp3|wav|flac|m4a|ogg)\s*$", "", s, flags=re.I)
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]|`[^`]*`", " ", s)
    s = re.sub(r"\b(?:feat|ft)\b\.?.*$", "", s, flags=re.I)
    s = re.sub(r"\bprod\b\.?.*$", "", s, flags=re.I)
    s = re.sub(r"\s*-\s*Topic\b", " ", s, flags=re.I)
    s = re.sub(r"\b(?:official|audio|video|lyrics?|hd|hq)\b", " ", s, flags=re.I)
    s = s.replace("_", " ")
    s = re.sub(r"\s+", " ", s).strip(" -–—|·")
    return s


def split_meta(title, artist):
    raw_title = re.sub(r"\.(mp3|wav|flac|m4a|ogg)\s*$", "", (title or "").strip(), flags=re.I)
    raw_title = re.sub(r"\s*-\s*Topic\s*$", "", raw_title, flags=re.I)
    raw_artist = re.sub(r"\s*-\s*Topic\s*$", "", (artist or "").strip(), flags=re.I)
    parts = re.split(r"\s[-–—]\s", raw_title, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        raw_artist, raw_title = parts
    a, t = clean_text(raw_artist), clean_text(raw_title)
    if not t:
        t = raw_title.strip()
    return a, t


def lrclib_search(q):
    if not q:
        return []
    try:
        r = requests.get("https://lrclib.net/api/search", params={"q": q},
                         headers={"User-Agent": "AuraSound/1.0"}, timeout=10)
        data = r.json() if r.ok else []
        return data if isinstance(data, list) else []
    except (requests.RequestException, ValueError):
        return []


@app.route("/api/lyrics")
def api_lyrics():
    artist, title = split_meta(request.args.get("title"), request.args.get("artist"))
    first_plain = None
    for q in (f"{artist} {title}".strip(), title):  # каскад: артист+название, затем только название
        results = lrclib_search(q)
        for item in results:
            if item.get("syncedLyrics"):
                return jsonify(found=True, synced=item["syncedLyrics"],
                               plain=item.get("plainLyrics") or "", artist=artist, title=title)
        if first_plain is None:
            first_plain = next((i for i in results if i.get("plainLyrics")), None)
    if first_plain:
        return jsonify(found=True, synced="", plain=first_plain["plainLyrics"], artist=artist, title=title)
    return jsonify(found=False, synced="", plain="", artist=artist, title=title)


@app.after_request
def add_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return resp


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, threaded=True)

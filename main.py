import os
import re
import time
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from urllib.parse import quote, urlparse

import requests
from flask import Flask, Response, jsonify, render_template, request
from yt_dlp import YoutubeDL

app = Flask(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
DIRECT_HOSTS = ("dzcdn.net", "deezer.com", "audius.co")   # отдают прямой звук без yt-dlp
YT_HOSTS = ("youtube.com", "youtu.be")                    # разбираются через yt-dlp
CTYPES = {"mp3": "audio/mpeg", "m4a": "audio/mp4", "mp4": "audio/mp4", "aac": "audio/aac",
          "webm": "audio/webm", "opus": "audio/ogg", "ogg": "audio/ogg", "wav": "audio/wav"}

_lock = threading.Lock()
_search_cache = {}   # query -> (expires, results)
_stream_cache = {}   # youtube url -> dict
_pool = ThreadPoolExecutor(max_workers=8)


# ----------------------------------------------------------------- helpers
def host_of(url):
    try:
        p = urlparse(url)
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    return p.hostname.lower()


def host_in(host, domains):
    return bool(host) and any(host == d or host.endswith("." + d) for d in domains)


def cache_put(store, key, value, limit=300):
    with _lock:
        if len(store) >= limit:
            def exp(k):
                v = store[k]
                return v[0] if isinstance(v, tuple) else v["exp"]
            for k in sorted(store, key=exp)[: limit // 3]:
                store.pop(k, None)
        store[key] = value


def proxied(url):
    return "/api/stream?url=" + quote(url, safe="")


# ------------------------------------------------------------ search: sources
def search_deezer(q, n=15):
    """Запасной источник: Deezer. Только 30-секундные превью из середины песни."""
    r = requests.get("https://api.deezer.com/search", params={"q": q, "limit": n},
                     headers={"User-Agent": UA}, timeout=8)
    out = []
    for t in (r.json().get("data") or []) if r.ok else []:
        if not t.get("preview"):
            continue
        album = t.get("album") or {}
        out.append({
            "id": "dz" + str(t.get("id")),
            "url": t["preview"],
            "src": proxied(t["preview"]),
            "title": t.get("title_short") or t.get("title") or "Без названия",
            "artist": (t.get("artist") or {}).get("name") or "Неизвестный исполнитель",
            "duration": 30,
            "artwork": album.get("cover_big") or album.get("cover_medium") or "",
            "source": "deezer",
            "preview": True,
        })
    return out


def search_audius(q, n=15):
    """Основной источник: Audius. Полные треки без DRM."""
    r = requests.get("https://api.audius.co/v1/tracks/search",
                     params={"query": q, "limit": n, "app_name": "AuraSound"},
                     headers={"User-Agent": UA}, timeout=8)
    out = []
    for t in (r.json().get("data") or []) if r.ok else []:
        if t.get("is_streamable") is False or not t.get("id"):
            continue
        stream = f"https://api.audius.co/v1/tracks/{t['id']}/stream?app_name=AuraSound"
        art = t.get("artwork") or {}
        out.append({
            "id": "au" + str(t["id"]),
            "url": stream,
            "src": proxied(stream),
            "title": t.get("title") or "Без названия",
            "artist": (t.get("user") or {}).get("name") or "Audius",
            "duration": int(t.get("duration") or 0),
            "artwork": art.get("480x480") or art.get("150x150") or "",
            "source": "audius",
            "preview": False,
        })
    return out


def search_youtube(q, n=15):
    """Основной источник: YouTube через yt-dlp (android/ios-клиенты). Полные треки с 0:00."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 10,
        "extractor_args": {"youtube": {"player_client": ["android", "ios"]}},
    }
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{n}:{q}", download=False)
    out = []
    for e in (info or {}).get("entries") or []:
        if not e:
            continue
        vid = e.get("id")
        url = e.get("webpage_url") or e.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else "")
        if not url.startswith("http"):
            continue
        dur = e.get("duration") or 0
        if dur > 1200:
            continue
        thumbs = [x for x in (e.get("thumbnails") or []) if x.get("url")]
        art = e.get("thumbnail") or (thumbs[-1]["url"] if thumbs else (f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else ""))
        artist = re.sub(r"\s*-\s*Topic\s*$", "", e.get("channel") or e.get("uploader") or "", flags=re.I)
        out.append({
            "id": "yt" + str(vid or url),
            "url": url,
            "src": proxied(url),
            "title": e.get("title") or "Без названия",
            "artist": artist or "YouTube",
            "duration": int(dur),
            "artwork": art,
            "source": "youtube",
            "preview": False,
        })
    return out


def interleave(a, b):
    out = []
    for i in range(max(len(a), len(b))):
        if i < len(a):
            out.append(a[i])
        if i < len(b):
            out.append(b[i])
    return out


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

    futures = {
        "youtube": _pool.submit(search_youtube, q),
        "audius": _pool.submit(search_audius, q),
        "deezer": _pool.submit(search_deezer, q),
    }

    def collect(name, timeout):
        try:
            return futures[name].result(timeout=timeout)
        except (FutureTimeout, Exception) as ex:
            app.logger.warning("%s search failed: %s", name, ex)
            return []

    # все три запроса идут параллельно; YouTube ждём дольше всех — это основной источник
    yt = collect("youtube", 14)
    au = collect("audius", 4)
    dz = collect("deezer", 4)

    # полные треки (YouTube + Audius) сверху, 30-секундные превью Deezer — в самом низу
    results = interleave(yt, au) + dz[:8]
    if results:
        cache_put(_search_cache, key, (time.time() + 600, results))
        return jsonify(results=results)
    return jsonify(results=[], error="search_failed"), 502


# ------------------------------------------------------------ stream proxy
def resolve_youtube(url, force=False):
    now = time.time()
    c = _stream_cache.get(url)
    if c and not force and c["exp"] > now:
        return c
    info, last_err = None, None
    for extractor_args in ({"youtube": {"player_client": ["android", "ios"]}}, {}):
        opts = {
            "format": "bestaudio[ext=m4a]/bestaudio",
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 15,
        }
        if extractor_args:
            opts["extractor_args"] = extractor_args
        try:
            with YoutubeDL(opts) as ydl:
                data = ydl.extract_info(url, download=False)
            if data and data.get("entries"):
                data = next((e for e in data["entries"] if e), None)
            if data and data.get("url") and "m3u8" not in str(data.get("protocol") or "") \
                    and ".m3u8" not in data["url"]:
                info = data
                break
            last_err = RuntimeError("no direct audio url")
        except Exception as ex:
            last_err = ex
    if info is None:
        raise last_err or RuntimeError("no stream")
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
    host = host_of(url)
    is_direct, is_yt = host_in(host, DIRECT_HOSTS), host_in(host, YT_HOSTS)
    if not (is_direct or is_yt):
        return jsonify(error="bad_url"), 400
    client_range = request.headers.get("Range")

    up, ctype = None, "audio/mpeg"
    for attempt in (0, 1):
        if is_direct:
            target, headers = url, {"User-Agent": UA}
        else:
            try:
                c = resolve_youtube(url, force=attempt == 1)
            except Exception as ex:
                return jsonify(error="resolve_failed", detail=str(ex)[:200]), 502
            target, headers, ctype = c["direct"], dict(c["headers"]), c["ctype"] or "audio/mp4"
            headers.setdefault("User-Agent", UA)
        headers["Accept-Encoding"] = "identity"
        if client_range:
            headers["Range"] = client_range
        try:
            up = requests.get(target, headers=headers, stream=True, timeout=(8, 30), allow_redirects=True)
        except requests.RequestException as ex:
            up = None
            if attempt == 0 and is_yt:
                continue
            return jsonify(error="upstream_unreachable", detail=str(ex)[:160]), 502
        if up.status_code in (403, 404, 410) and attempt == 0 and is_yt:
            up.close()
            up = None
            continue
        break
    if up is None or up.status_code >= 400:
        code = up.status_code if up is not None else 0
        if up is not None:
            up.close()
        return jsonify(error="upstream_error", status=code), 502

    up_type = up.headers.get("Content-Type", "")
    headers = {
        "Content-Type": up_type if up_type.startswith("audio") else ctype,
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

    return Response(generate(), status=up.status_code, headers=headers)


# ----------------------------------------------------------------- lyrics
EXT_RE = re.compile(r"\.(mp3|wav|flac|m4a|ogg)\s*$", re.I)


def clean_text(s):
    s = s or ""
    s = EXT_RE.sub("", s)
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]|`[^`]*`", " ", s)
    s = re.sub(r"\b(?:feat|ft)\b\.?.*$", "", s, flags=re.I)
    s = re.sub(r"\bprod\b\.?.*$", "", s, flags=re.I)
    s = re.sub(r"\s*-\s*Topic\b", " ", s, flags=re.I)
    s = re.sub(r"\b(?:official|audio|video|lyrics?|remix|hd|hq)\b", " ", s, flags=re.I)
    s = s.replace("_", " ")
    return re.sub(r"\s+", " ", s).strip(" -–—|·")


def split_meta(title, artist):
    raw_title = re.sub(r"\s*-\s*Topic\s*$", "", EXT_RE.sub("", (title or "").strip()), flags=re.I)
    raw_artist = re.sub(r"\s*-\s*Topic\s*$", "", (artist or "").strip(), flags=re.I)
    parts = re.split(r"\s[-–—]\s", raw_title, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        raw_artist, raw_title = parts
    a, t = clean_text(raw_artist), clean_text(raw_title)
    return a, (t or raw_title.strip())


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
    try:
        want = float(request.args.get("duration") or 0)
    except ValueError:
        want = 0.0

    def diff(item):
        try:
            return abs(float(item.get("duration") or 0) - want)
        except (TypeError, ValueError):
            return 9999.0

    synced, first_plain = [], None
    for q in (f"{artist} {title}".strip(), title):   # сначала artist + title, затем только title
        results = lrclib_search(q)
        synced += [i for i in results if i.get("syncedLyrics")]
        if first_plain is None:
            first_plain = next((i for i in results if i.get("plainLyrics")), None)
        # если известна длина трека — продолжаем, пока не найдём версию с близкой длительностью
        if synced and (want <= 0 or min(diff(i) for i in synced) <= 5):
            break
    if synced:
        best = min(synced, key=diff) if want > 0 else synced[0]
        return jsonify(found=True, synced=best["syncedLyrics"], plain=best.get("plainLyrics") or "",
                       artist=artist, title=title, lrc_duration=best.get("duration") or 0)
    if first_plain:
        return jsonify(found=True, synced="", plain=first_plain["plainLyrics"], artist=artist, title=title,
                       lrc_duration=first_plain.get("duration") or 0)
    return jsonify(found=False, synced="", plain="", artist=artist, title=title, lrc_duration=0)


@app.after_request
def add_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return resp


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, threaded=True)

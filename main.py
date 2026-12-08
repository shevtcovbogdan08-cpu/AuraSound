import os
import re
import time
import socket
import ipaddress
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FutureTimeout
from urllib.parse import quote, urlparse

import requests
from flask import Flask, Response, jsonify, redirect, render_template, request

app = Flask(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept": "application/json"}


def env_list(name, default):
    raw = os.environ.get(name)
    items = [x.strip().rstrip("/") for x in raw.split(",")] if raw else default
    return [x for x in items if x]


# Публичные инстансы YouTube-фронтендов. Они часто меняются: список можно
# переопределить переменными окружения PIPED_INSTANCES / INVIDIOUS_INSTANCES.
PIPED = env_list("PIPED_INSTANCES", [
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.adminforge.de",
    "https://api.piped.private.coffee",
    "https://pipedapi.leptons.xyz",
])
INVIDIOUS = env_list("INVIDIOUS_INSTANCES", [
    "https://inv.nadeko.net",
    "https://yewtu.be",
    "https://invidious.nerdvpn.de",
])

DIRECT_HOSTS = ("dzcdn.net", "deezer.com", "audius.co")   # источники с прямым звуком
VID_RE = re.compile(r"^[\w-]{11}$")

_lock = threading.Lock()
_search_cache = {}    # query -> (expires, results)
_stream_cache = {}    # video id -> (expires, candidates)
_pool = ThreadPoolExecutor(max_workers=8)        # верхний уровень: источники поиска
_inst_pool = ThreadPoolExecutor(max_workers=16)  # опрос инстансов Piped / Invidious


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


def public_url(url):
    """Защита от SSRF: адрес должен вести на публичный IP."""
    host = host_of(url)
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
        return all(ipaddress.ip_address(i[4][0]).is_global for i in infos)
    except (OSError, ValueError):
        return False


def cache_put(store, key, value, limit=300):
    with _lock:
        if len(store) >= limit:
            for k in sorted(store, key=lambda x: store[x][0])[: limit // 3]:
                store.pop(k, None)
        store[key] = value


def race(fns, timeout):
    """Запускает функции параллельно и возвращает первый непустой результат."""
    futs = [_inst_pool.submit(f) for f in fns]
    try:
        for f in as_completed(futs, timeout=timeout):
            try:
                res = f.result()
            except Exception:
                continue
            if res:
                for o in futs:
                    o.cancel()
                return res
    except FutureTimeout:
        pass
    return []


def make_track(tid, url, src, title, artist, duration, artwork, source, preview=False):
    return {"id": tid, "url": url, "src": src, "title": title or "Без названия",
            "artist": artist or "Неизвестный исполнитель", "duration": int(duration or 0),
            "artwork": artwork or "", "source": source, "preview": preview}


def interleave(a, b):
    out = []
    for i in range(max(len(a), len(b))):
        if i < len(a):
            out.append(a[i])
        if i < len(b):
            out.append(b[i])
    return out


def proxied(url):
    return "/api/stream?url=" + quote(url, safe="")


# ------------------------------------------------------------ search: sources
def search_audius(q, n=15):
    """Источник 1: Audius. Полные треки без DRM и без блокировок."""
    r = requests.get("https://api.audius.co/v1/tracks/search",
                     params={"query": q, "limit": n, "app_name": "AuraSound"},
                     headers=HEADERS, timeout=8)
    out = []
    for t in (r.json().get("data") or []) if r.ok else []:
        if t.get("is_streamable") is False or not t.get("id"):
            continue
        stream = f"https://api.audius.co/v1/tracks/{t['id']}/stream?app_name=AuraSound"
        art = t.get("artwork") or {}
        out.append(make_track("au" + str(t["id"]), stream, proxied(stream), t.get("title"),
                              (t.get("user") or {}).get("name") or "Audius", t.get("duration"),
                              art.get("480x480") or art.get("150x150"), "audius"))
    return out


def piped_search(base, q):
    r = requests.get(f"{base}/search", params={"q": q, "filter": "music_songs"}, headers=HEADERS, timeout=6)
    r.raise_for_status()
    out = []
    for it in r.json().get("items") or []:
        m = re.search(r"v=([\w-]{11})", it.get("url") or "")
        if not m:
            continue
        vid, dur = m.group(1), it.get("duration") or 0
        if dur and (dur < 45 or dur > 1200):
            continue
        out.append(make_track("yt" + vid, vid, "/api/stream?vid=" + vid, it.get("title"),
                              re.sub(r"\s*-\s*Topic\s*$", "", it.get("uploaderName") or "", flags=re.I),
                              dur, f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg", "youtube"))
    return out


def invidious_search(base, q):
    r = requests.get(f"{base}/api/v1/search", params={"q": q, "type": "video"}, headers=HEADERS, timeout=6)
    r.raise_for_status()
    out = []
    for it in r.json():
        vid, dur = it.get("videoId") or "", it.get("lengthSeconds") or 0
        if not VID_RE.match(vid) or (dur and (dur < 45 or dur > 1200)):
            continue
        out.append(make_track("yt" + vid, vid, "/api/stream?vid=" + vid, it.get("title"),
                              re.sub(r"\s*-\s*Topic\s*$", "", it.get("author") or "", flags=re.I),
                              dur, f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg", "youtube"))
    return out


def search_youtube(q):
    """Источник 2: полные треки YouTube через публичные Piped/Invidious (без yt-dlp)."""
    fns = [lambda b=b: piped_search(b, q) for b in PIPED] + [lambda b=b: invidious_search(b, q) for b in INVIDIOUS]
    return race(fns, timeout=9)


def search_deezer(q, n=15):
    """Источник 3 (запасной): Deezer. Только 30-секундные превью из середины песни."""
    r = requests.get("https://api.deezer.com/search", params={"q": q, "limit": n}, headers=HEADERS, timeout=8)
    out = []
    for t in (r.json().get("data") or []) if r.ok else []:
        if not t.get("preview"):
            continue
        album = t.get("album") or {}
        out.append(make_track("dz" + str(t.get("id")), t["preview"], proxied(t["preview"]),
                              t.get("title_short") or t.get("title"), (t.get("artist") or {}).get("name"),
                              30, album.get("cover_big") or album.get("cover_medium"), "deezer", True))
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

    futures = {"audius": _pool.submit(search_audius, q),
               "youtube": _pool.submit(search_youtube, q),
               "deezer": _pool.submit(search_deezer, q)}

    def collect(name, timeout):
        try:
            return futures[name].result(timeout=timeout)
        except (FutureTimeout, Exception) as ex:
            app.logger.warning("%s search failed: %s", name, ex)
            return []

    au, yt, dz = collect("audius", 9), collect("youtube", 11), collect("deezer", 6)
    full = interleave(au, yt)
    # Deezer — только запасной канал, когда полных треков мало
    results = full + (dz[:8] if len(full) < 8 else [])
    if results:
        cache_put(_search_cache, key, (time.time() + 600, results))
        return jsonify(results=results)
    return jsonify(results=[], error="search_failed"), 502


# ------------------------------------------------------------ stream proxy
def piped_candidates(base, vid):
    r = requests.get(f"{base}/streams/{vid}", headers=HEADERS, timeout=8)
    r.raise_for_status()
    out = []
    for s in r.json().get("audioStreams") or []:
        if s.get("videoOnly") or not s.get("url"):
            continue
        out.append({"url": s["url"], "mime": (s.get("mimeType") or "").split(";")[0], "bitrate": s.get("bitrate") or 0})
    return out


def invidious_candidates(base, vid):
    r = requests.get(f"{base}/api/v1/videos/{vid}", params={"local": "true"}, headers=HEADERS, timeout=8)
    r.raise_for_status()
    out = []
    for f in r.json().get("adaptiveFormats") or []:
        typ = str(f.get("type") or "")
        url = f.get("url") or ""
        if not typ.startswith("audio/") or not url:
            continue
        if url.startswith("/"):
            url = base + url
        out.append({"url": url, "mime": typ.split(";")[0], "bitrate": int(f.get("bitrate") or 0)})
    return out


def resolve_vid(vid, force=False):
    c = _stream_cache.get(vid)
    if c and not force and c[0] > time.time():
        return c[1]
    fns = [lambda b=b: piped_candidates(b, vid) for b in PIPED] + \
          [lambda b=b: invidious_candidates(b, vid) for b in INVIDIOUS]
    cands = race(fns, timeout=10)
    cands.sort(key=lambda x: (x["mime"] != "audio/mp4", -x["bitrate"]))   # m4a в приоритете
    if cands:
        cache_put(_stream_cache, vid, (time.time() + 600, cands))
    return cands


def open_upstream(url, rng):
    headers = {"User-Agent": UA, "Accept-Encoding": "identity"}
    if rng:
        headers["Range"] = rng
    try:
        up = requests.get(url, headers=headers, stream=True, timeout=(8, 30), allow_redirects=True)
    except requests.RequestException:
        return None
    if up.status_code >= 400:
        up.close()
        return None
    return up


def respond(up, default_ctype):
    ctype = up.headers.get("Content-Type", "")
    headers = {
        "Content-Type": ctype if ctype.startswith("audio") else default_ctype,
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


@app.route("/api/stream")
def api_stream():
    rng = request.headers.get("Range")
    vid = (request.args.get("vid") or "").strip()
    url = (request.args.get("url") or "").strip()

    if vid:  # YouTube через Piped / Invidious
        if not VID_RE.match(vid):
            return jsonify(error="bad_id"), 400
        cands = []
        for attempt in (0, 1):
            cands = [c for c in resolve_vid(vid, force=attempt == 1) if public_url(c["url"])]
            for c in cands[:4]:
                up = open_upstream(c["url"], rng)
                if up:
                    return respond(up, c["mime"] or "audio/mp4")
        if cands:  # сервер не смог забрать звук — отдаём браузеру прямую ссылку
            return redirect(cands[0]["url"], code=302)
        return jsonify(error="no_stream"), 502

    if host_in(host_of(url), DIRECT_HOSTS):  # Audius / Deezer
        up = open_upstream(url, rng)
        if up:
            return respond(up, "audio/mpeg")
        return jsonify(error="upstream_error"), 502
    return jsonify(error="bad_url"), 400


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

import os
import re
import time
import socket
import ipaddress
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from urllib.parse import quote, urlparse

import requests
from flask import Flask, Response, jsonify, render_template, request

app = Flask(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept": "application/json"}
AUDIUS_BOOT = "https://api.audius.co"
AUDIUS_APP = "AuraSound"

_lock = threading.Lock()
_search_cache = {}                       # query -> (expires, results)
_audius = {"exp": 0, "hosts": []}        # живые узлы Audius
_pool = ThreadPoolExecutor(max_workers=8)       # источники поиска
_files_pool = ThreadPoolExecutor(max_workers=16)  # метаданные Internet Archive


# ----------------------------------------------------------------- helpers
def host_of(url):
    try:
        p = urlparse(url)
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    return p.hostname.lower()


def public_url(url):
    """Защита от SSRF: адрес должен вести на публичный IP."""
    host = host_of(url)
    if not host:
        return False
    try:
        return all(ipaddress.ip_address(i[4][0]).is_global for i in socket.getaddrinfo(host, None))
    except (OSError, ValueError):
        return False


def cache_put(key, value, limit=300):
    with _lock:
        if len(_search_cache) >= limit:
            for k in sorted(_search_cache, key=lambda x: _search_cache[x][0])[: limit // 3]:
                _search_cache.pop(k, None)
        _search_cache[key] = value


def make_track(tid, url, alt, title, artist, duration, artwork, source):
    return {"id": tid, "src": url, "alt": alt, "title": title or "Без названия",
            "artist": artist or "Неизвестный исполнитель", "duration": int(duration or 0),
            "artwork": artwork or "", "source": source}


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


def to_seconds(v):
    try:
        if isinstance(v, str) and ":" in v:
            sec = 0.0
            for part in v.split(":"):
                sec = sec * 60 + float(part)
            return sec
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# --------------------------------------------------------------- Audius
def audius_hosts():
    """Берём живые узлы Audius динамически (первый URL из data)."""
    now = time.time()
    if _audius["hosts"] and _audius["exp"] > now:
        return _audius["hosts"]
    hosts = []
    try:
        data = requests.get(AUDIUS_BOOT, headers=HEADERS, timeout=5).json().get("data") or []
        hosts = [h.rstrip("/") for h in data if isinstance(h, str) and h.startswith("http")]
    except (requests.RequestException, ValueError):
        pass
    if not hosts:
        hosts = [AUDIUS_BOOT]
    _audius.update(exp=now + 600, hosts=hosts)
    return hosts


def search_audius(q, n=20):
    last = None
    for host in audius_hosts()[:3]:
        try:
            r = requests.get(f"{host}/v1/tracks/search",
                             params={"query": q, "limit": n, "app_name": AUDIUS_APP},
                             headers=HEADERS, timeout=7)
            r.raise_for_status()
            out = []
            for t in r.json().get("data") or []:
                if t.get("is_streamable") is False or not t.get("id"):
                    continue
                if t.get("duration") and t["duration"] < 60:   # только полные треки
                    continue
                art = t.get("artwork") or {}
                stable = f"{AUDIUS_BOOT}/v1/tracks/{t['id']}/stream?app_name={AUDIUS_APP}"
                out.append(make_track(
                    "au" + str(t["id"]),
                    f"{host}/v1/tracks/{t['id']}/stream?app_name={AUDIUS_APP}",
                    proxied(stable), t.get("title"), (t.get("user") or {}).get("name") or "Audius",
                    t.get("duration"), art.get("480x480") or art.get("150x150"), "audius"))
            if out:
                return out
        except (requests.RequestException, ValueError) as ex:
            last = ex
    if last:
        app.logger.warning("audius search failed: %s", last)
    return []


# ---------------------------------------------------------- Internet Archive
def archive_pick(doc):
    ident = doc.get("identifier")
    if not ident:
        return None
    try:
        r = requests.get(f"https://archive.org/metadata/{ident}/files", headers=HEADERS, timeout=6)
        files = r.json().get("result") or []
    except (requests.RequestException, ValueError):
        return None
    mp3 = [f for f in files if str(f.get("name", "")).lower().endswith(".mp3") and "MP3" in str(f.get("format", "")).upper()]
    if not mp3:
        return None
    full = [f for f in mp3 if to_seconds(f.get("length")) >= 90]
    f = (full or mp3)[0]
    length = to_seconds(f.get("length"))
    if length and length < 60:
        return None
    creator = doc.get("creator")
    if isinstance(creator, list):
        creator = ", ".join(creator[:2])
    title = doc.get("title")
    if isinstance(title, list):
        title = title[0]
    url = f"https://archive.org/download/{ident}/{quote(f['name'])}"
    return make_track("ia" + ident, url, proxied(url), f.get("title") or title,
                      f.get("artist") or creator or "Internet Archive", length,
                      f"https://archive.org/services/img/{ident}", "archive")


def search_archive(q, n=15):
    r = requests.get("https://archive.org/advancedsearch.php", params={
        "q": f"({q}) AND mediatype:audio",
        "fl[]": ["identifier", "title", "creator"],
        "sort[]": "downloads desc",
        "rows": n, "page": 1, "output": "json",
    }, headers=HEADERS, timeout=8)
    docs = (r.json().get("response") or {}).get("docs") or []
    futs = [_files_pool.submit(archive_pick, d) for d in docs]
    out = []
    deadline = time.time() + 8
    for f in futs:
        try:
            t = f.result(timeout=max(0.1, deadline - time.time()))
        except (FutureTimeout, Exception):
            continue
        if t:
            out.append(t)
    return out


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

    futures = {"audius": _pool.submit(search_audius, q), "archive": _pool.submit(search_archive, q)}
    got = {}
    for name, timeout in (("audius", 10), ("archive", 14)):
        try:
            got[name] = futures[name].result(timeout=timeout)
        except (FutureTimeout, Exception) as ex:
            app.logger.warning("%s search failed: %s", name, ex)
            got[name] = []
    results = interleave(got["audius"], got["archive"])
    if results:
        cache_put(key, (time.time() + 600, results))
        return jsonify(results=results)
    return jsonify(results=[], error="search_failed"), 502


# ---------------------------------------------------- резервный прокси звука
def stream_allowed(url):
    host = host_of(url)
    if not host:
        return False
    if host == "archive.org" or host.endswith(".archive.org"):
        return True
    if host == "audius.co" or host.endswith(".audius.co"):
        return True
    return any(host == host_of(h) for h in audius_hosts()) and "/v1/tracks/" in url


@app.route("/api/stream")
def api_stream():
    url = (request.args.get("url") or "").strip()
    if not stream_allowed(url):
        return jsonify(error="bad_url"), 400
    headers = {"User-Agent": UA, "Accept-Encoding": "identity"}
    if request.headers.get("Range"):
        headers["Range"] = request.headers["Range"]
    try:
        up = requests.get(url, headers=headers, stream=True, timeout=(8, 30), allow_redirects=True)
    except requests.RequestException:
        return jsonify(error="upstream_unreachable"), 502
    if up.status_code >= 400:
        up.close()
        return jsonify(error="upstream_error", status=up.status_code), 502

    ctype = up.headers.get("Content-Type", "")
    out = {"Content-Type": ctype if ctype.startswith("audio") else "audio/mpeg",
           "Accept-Ranges": "bytes", "Cache-Control": "private, max-age=3600"}
    for k in ("Content-Length", "Content-Range"):
        if k in up.headers:
            out[k] = up.headers[k]

    def generate():
        try:
            for chunk in up.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        finally:
            up.close()

    return Response(generate(), status=up.status_code, headers=out)


@app.route("/api/img")
def api_img():
    """Обложки для карточки-цитаты: отдаём с нашего домена, чтобы canvas не «пачкался»."""
    url = (request.args.get("url") or "").strip()
    if not public_url(url):
        return jsonify(error="bad_url"), 400
    try:
        up = requests.get(url, headers={"User-Agent": UA}, stream=True, timeout=8)
        ctype = up.headers.get("Content-Type", "")
        if up.status_code >= 400 or not ctype.startswith("image/"):
            up.close()
            return jsonify(error="not_image"), 502
        body, size = [], 0
        for chunk in up.iter_content(65536):
            size += len(chunk)
            if size > 6 * 1024 * 1024:
                up.close()
                return jsonify(error="too_large"), 502
            body.append(chunk)
        up.close()
    except requests.RequestException:
        return jsonify(error="upstream_unreachable"), 502
    return Response(b"".join(body), headers={"Content-Type": ctype, "Cache-Control": "public, max-age=86400"})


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

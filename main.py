import os
import re
import requests
from flask import Flask, render_template, request, jsonify, redirect

app = Flask(__name__)

PIPED_INSTANCES = [
    "https://pipedapi." + "kavin.rocks",
    "https://pipedapi." + "adminforge.de",
    "https://api.piped." + "private.coffee",
    "https://pipedapi." + "drgns.space"
]

def clean_metadata(artist, title):
    text = f"{artist} {title}" if artist else title
    text = re.sub(r'\.(mp3|wav|ogg|flac|m4a)$', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\(.*?\)|\[.*?\]', '', text)
    text = re.sub(r'\b(official|audio|video|lyrics|lyric|mv|hd|4k|prod\.?|feat\.?|ft\.?|remix|slowed|reverb|topic)\b', '', text, flags=re.IGNORECASE)
    text = re.sub(r'[-–—|]+', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/search')
def search():
    query = request.args.get('q', '').strip()
    if not query:
        return jsonify({"results": []})

    results = []

    # 1. Полные треки YouTube через открытые зеркала Piped API
    for instance in PIPED_INSTANCES:
        try:
            r = requests.get(
                f"{instance}/search",
                params={"q": query, "filter": "music_songs"},
                timeout=4
            )
            if r.status_code == 200:
                items = r.json().get("items", [])
                for item in items[:15]:
                    url_part = item.get("url", "")
                    if "v=" in url_part:
                        vid_id = url_part.split("v=")[-1].split("&")[0]
                    else:
                        continue
                    results.append({
                        "id": vid_id,
                        "src": f"/api/stream?url=piped:{vid_id}",
                        "title": item.get("title", "Без названия"),
                        "artist": item.get("uploaderName", "Исполнитель").replace(" - Topic", ""),
                        "duration": item.get("duration", 0),
                        "artwork": item.get("thumbnail", ""),
                        "source": "youtube",
                        "preview": False
                    })
                if results:
                    break
        except Exception:
            continue

    # 2. Полные треки из Audius API
    try:
        audius_search = "https://api.audius." + "co/v1/tracks/search"
        r = requests.get(
            audius_search,
            params={"query": query, "limit": 10, "app_name": "AuraSound"},
            timeout=4
        )
        if r.status_code == 200:
            for item in r.json().get("data", []):
                tid = item.get("id")
                if not tid:
                    continue
                artwork = ""
                if isinstance(item.get("artwork"), dict):
                    artwork = item["artwork"].get("480x480") or item["artwork"].get("150x150") or ""
                stream_link = "https://api.audius." + f"co/v1/tracks/{tid}/stream?app_name=AuraSound"
                results.append({
                    "id": str(tid),
                    "src": stream_link,
                    "title": item.get("title", "Трек"),
                    "artist": item.get("user", {}).get("name", "Исполнитель"),
                    "duration": item.get("duration", 0),
                    "artwork": artwork,
                    "source": "audius",
                    "preview": False
                })
    except Exception:
        pass

    # 3. Запасной каталог Deezer API (30-секундные превью)
    if len(results) < 5:
        try:
            deezer_search = "https://api.deezer." + "com/search"
            r = requests.get(
                deezer_search,
                params={"q": query, "limit": 15},
                timeout=4
            )
            if r.status_code == 200:
                for item in r.json().get("data", []):
                    preview = item.get("preview")
                    if not preview:
                        continue
                    results.append({
                        "id": str(item.get("id")),
                        "src": preview,
                        "title": item.get("title", "Трек"),
                        "artist": item.get("artist", {}).get("name", "Исполнитель"),
                        "duration": 30,
                        "artwork": item.get("album", {}).get("cover_big", ""),
                        "source": "deezer",
                        "preview": True
                    })
        except Exception:
            pass

    # 4. Запасной каталог iTunes API
    if len(results) == 0:
        try:
            itunes_search = "https://itunes.apple." + "com/search"
            r = requests.get(
                itunes_search,
                params={"term": query, "media": "music", "country": "RU", "limit": 15},
                timeout=4
            )
            if r.status_code == 200:
                for item in r.json().get("results", []):
                    preview = item.get("previewUrl")
                    if not preview:
                        continue
                    art = item.get("artworkUrl100", "").replace("100x100", "400x400")
                    results.append({
                        "id": str(item.get("trackId")),
                        "src": preview,
                        "title": item.get("trackName", "Трек"),
                        "artist": item.get("artistName", "Исполнитель"),
                        "duration": 30,
                        "artwork": art,
                        "source": "itunes",
                        "preview": True
                    })
        except Exception:
            pass

    return jsonify({"results": results})

@app.route('/api/stream')
def stream():
    track_url = request.args.get('url', '').strip()
    if not track_url:
        return "No URL", 400

    if track_url.startswith("piped:") or "youtube.com" in track_url or "youtu.be" in track_url:
        vid_id = track_url.replace("piped:", "")
        if "v=" in vid_id:
            vid_id = vid_id.split("v=")[-1].split("&")[0]

        for instance in PIPED_INSTANCES:
            try:
                r = requests.get(f"{instance}/streams/{vid_id}", timeout=5)
                if r.status_code == 200:
                    streams = r.json().get("audioStreams", [])
                    best = sorted(streams, key=lambda x: x.get("bitrate", 0), reverse=True)
                    if best and best[0].get("url"):
                        return redirect(best[0]["url"], code=302)
            except Exception:
                continue

        return "Stream unavailable", 502

    return redirect(track_url, code=302)

@app.route('/api/lyrics')
def lyrics():
    title = request.args.get('title', '').strip()
    artist = request.args.get('artist', '').strip()

    if ' - ' in title and (not artist or artist.lower() in ['исполнитель', 'unknown']):
        parts = title.split(' - ', 1)
        artist, title = parts[0].strip(), parts[1].strip()

    clean_q = clean_metadata(artist, title)
    clean_t = clean_metadata('', title)
    lrclib_url = "https://lrclib." + "net/api/search"

    for query in [clean_q, clean_t]:
        if not query:
            continue
        try:
            r = requests.get(lrclib_url, params={"q": query}, timeout=5)
            if r.status_code == 200:
                items = r.json()
                for item in items:
                    if item.get('syncedLyrics'):
                        return jsonify({'synced': item['syncedLyrics'], 'plain': item.get('plainLyrics', '')})
                for item in items:
                    if item.get('plainLyrics'):
                        return jsonify({'synced': '', 'plain': item['plainLyrics']})
        except Exception:
            continue

    return jsonify({'synced': '', 'plain': ''})

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)

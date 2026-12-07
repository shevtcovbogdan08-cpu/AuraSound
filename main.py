import os
import re
import requests
from flask import Flask, render_template, request, jsonify

app = Flask(__name__)

# Список рабочих открытых зеркал Piped API (отдают полные потоки YouTube без блокировки Render)
PIPED_INSTANCES = [
    "https://kavin.rocks",
    "https://adminforge.de",
    "https://private.coffee",
    "https://drgns.space"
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
        return jsonify([])

    results = []

    # 1. Ищем полные треки YouTube через открытые зеркала Piped API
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
                        "url": f"piped:{vid_id}",
                        "title": item.get("title", "Без названия"),
                        "artist": item.get("uploaderName", "Исполнитель").replace(" - Topic", ""),
                        "duration": item.get("duration", 0),
                        "artwork": item.get("thumbnail", ""),
                        "source": "Full"
                    })
                if results:
                    break
        except Exception:
            continue

    # 2. Добавляем полные треки из Audius API (не блокируется, без DRM)
    try:
        r = requests.get(
            "https://audius.co",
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
                results.append({
                    "id": str(tid),
                    "url": f"https://audius.co{tid}/stream?app_name=AuraSound",
                    "stream_url": f"https://audius.co{tid}/stream?app_name=AuraSound",
                    "title": item.get("title", "Трек"),
                    "artist": item.get("user", {}).get("name", "Исполнитель"),
                    "duration": item.get("duration", 0),
                    "artwork": artwork,
                    "source": "Full"
                })
    except Exception:
        pass

    # 3. Запасной канал: Deezer API (30-секундные превью, работают всегда)
    if len(results) < 5:
        try:
            r = requests.get(
                "https://deezer.com",
                params={"q": query, "limit": 10},
                timeout=4
            )
            if r.status_code == 200:
                for item in r.json().get("data", []):
                    preview = item.get("preview")
                    if not preview:
                        continue
                    results.append({
                        "id": str(item.get("id")),
                        "url": preview,
                        "stream_url": preview,
                        "title": item.get("title", "Трек"),
                        "artist": item.get("artist", {}).get("name", "Исполнитель"),
                        "duration": 30,
                        "artwork": item.get("album", {}).get("cover_big", ""),
                        "source": "30s Preview"
                    })
        except Exception:
            pass

    return jsonify(results)

@app.route('/api/stream')
def stream():
    track_url = request.args.get('url', '').strip()
    if not track_url:
        return jsonify({"error": "No URL"}), 400

    # Если это YouTube-трек через зеркала Piped
    if track_url.startswith("piped:") or "youtube.com" in track_url or "youtu.be" in track_url:
        vid_id = track_url.replace("piped:", "")
        if "v=" in vid_id:
            vid_id = vid_id.split("v=")[-1].split("&")[0]

        for instance in PIPED_INSTANCES:
            try:
                r = requests.get(f"{instance}/streams/{vid_id}", timeout=5)
                if r.status_code == 200:
                    streams = r.json().get("audioStreams", [])
                    # Выбираем лучший аудиопоток (m4a или webm)
                    best = sorted(streams, key=lambda x: x.get("bitrate", 0), reverse=True)
                    if best and best[0].get("url"):
                        from flask import redirect
                        return redirect(best[0]["url"], code=302)
            except Exception:
                continue

        return "Stream unavailable", 502

    # Если это прямая ссылка (Audius / Deezer)
    from flask import redirect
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

    for query in [clean_q, clean_t]:
        if not query:
            continue
        try:
            r = requests.get(f"https://lrclib.net", params={"q": query}, timeout=5)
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

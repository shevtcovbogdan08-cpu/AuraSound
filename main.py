"""
app.py — Flask-сервер музыкального плеера "Aurora".
Готов к деплою на Render.com: слушает порт из переменной окружения PORT.
"""

import os

from flask import Flask, jsonify, render_template

app = Flask(__name__)

# Не кешируем HTML, чтобы при обновлении фронтенда изменения применялись сразу.
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0


@app.route("/")
def index():
    """Отдаём единственную страницу приложения (весь фронтенд в одном файле)."""
    return render_template("index.html")


@app.route("/healthz")
def healthz():
    """Health-check для Render / любого мониторинга."""
    return jsonify(status="ok", service="aurora-player")


@app.errorhandler(404)
def not_found(_error):
    return jsonify(error="Not found"), 404


if __name__ == "__main__":
    # Render передаёт порт через переменную окружения PORT.
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
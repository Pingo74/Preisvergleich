from flask import Flask, request, jsonify, send_from_directory, Response, stream_with_context
from flask_cors import CORS
from scraper import scrape_url
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
import concurrent.futures
import os
import json
import uuid
import time
from datetime import datetime, timezone

app = Flask(__name__, static_folder="static")
CORS(app)

DATA_FILE = os.path.join(os.path.dirname(__file__), "data.json")

DEFAULT_SCHEDULER_CONFIG = {
    "enabled": False,
    "time": "08:00",
    "frequency": "daily",
    "skip_days": [],
    "last_refresh": None,
    "next_refresh": None,
}


def load_data():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"objects": []}


def get_scheduler_config(data):
    cfg = data.get("scheduler", {})
    return {**DEFAULT_SCHEDULER_CONFIG, **cfg}


def save_data(data):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


@app.route("/")
def index():
    return send_from_directory("static", "index.html")


# --- Object CRUD ---

@app.route("/objects", methods=["GET"])
def get_objects():
    data = load_data()
    return jsonify(data["objects"])


@app.route("/objects", methods=["POST"])
def create_object():
    body = request.get_json()
    name = (body.get("name") or "").strip()
    category = (body.get("category") or "").strip()
    if not name:
        return jsonify({"error": "Name ist erforderlich"}), 400

    data = load_data()
    obj = {
        "id": str(uuid.uuid4()),
        "name": name,
        "category": category,
        "urls": [],
    }
    data["objects"].append(obj)
    save_data(data)
    return jsonify(obj), 201


@app.route("/objects/<obj_id>", methods=["PUT"])
def update_object(obj_id):
    body = request.get_json()
    data = load_data()
    for obj in data["objects"]:
        if obj["id"] == obj_id:
            if "name" in body:
                obj["name"] = (body["name"] or "").strip()
            if "category" in body:
                obj["category"] = (body["category"] or "").strip()
            if "urls" in body:
                obj["urls"] = [u.strip() for u in body["urls"] if u and u.strip()]
            save_data(data)
            return jsonify(obj)
    return jsonify({"error": "Nicht gefunden"}), 404


@app.route("/objects/<obj_id>", methods=["DELETE"])
def delete_object(obj_id):
    data = load_data()
    before = len(data["objects"])
    data["objects"] = [o for o in data["objects"] if o["id"] != obj_id]
    if len(data["objects"]) == before:
        return jsonify({"error": "Nicht gefunden"}), 404
    save_data(data)
    return jsonify({"ok": True})


# --- Price compare ---

@app.route("/compare", methods=["POST"])
def compare():
    body = request.get_json()
    urls = body.get("urls", [])
    urls = [u.strip() for u in urls if u and u.strip()]

    if not urls:
        return jsonify({"error": "Keine URLs angegeben"}), 400
    if len(urls) > 6:
        return jsonify({"error": "Maximal 6 URLs erlaubt"}), 400

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        futures = {executor.submit(scrape_url, url): url for url in urls}
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())

    valid = sorted(
        [r for r in results if r["price_value"] is not None],
        key=lambda x: x["price_value"]
    )
    invalid = [r for r in results if r["price_value"] is None]
    sorted_results = valid + invalid

    if len(valid) >= 2:
        sorted_results[0]["badge"] = "cheapest"
        most_expensive = max(valid, key=lambda x: x["price_value"])
        for r in sorted_results:
            if r["url"] == most_expensive["url"] and r.get("badge") != "cheapest":
                r["badge"] = "expensive"

    return jsonify({"results": sorted_results})


# --- Bulk refresh (SSE) ---

def _bulk_refresh_generator():
    data = load_data()
    objects = data["objects"]
    total = len(objects)

    def sse(payload: dict) -> str:
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    yield sse({"type": "start", "total": total})

    for idx, obj in enumerate(objects):
        urls = obj.get("urls", [])
        results = []

        for url in urls:
            results.append(scrape_url(url))
            time.sleep(0.5)

        valid = [r for r in results if r["price_value"] is not None]
        if valid:
            cheapest = min(valid, key=lambda r: r["price_value"])
            obj["cheapestPrice"]        = cheapest["price_value"]
            obj["cheapestPriceDisplay"] = cheapest["price_display"]
            obj["cheapestShop"]         = cheapest["shop"]
        else:
            obj["cheapestPrice"]        = None
            obj["cheapestPriceDisplay"] = None
            obj["cheapestShop"]         = None

        obj["lastScrape"] = datetime.now(timezone.utc).isoformat()

        if obj["cheapestPrice"] is not None:
            history = obj.setdefault("history", [])
            history.append({
                "date":         obj["lastScrape"][:10],   # YYYY-MM-DD
                "price":        obj["cheapestPrice"],
                "priceDisplay": obj["cheapestPriceDisplay"],
            })
            obj["history"] = history[-30:]  # keep max 30 entries

        save_data(data)

        yield sse({
            "type":               "progress",
            "index":              idx + 1,
            "total":              total,
            "name":               obj.get("name", ""),
            "id":                 obj["id"],
            "cheapestPrice":        obj["cheapestPrice"],
            "cheapestPriceDisplay": obj["cheapestPriceDisplay"],
            "cheapestShop":         obj["cheapestShop"],
            "lastScrape":           obj["lastScrape"],
        })

    yield sse({"type": "done", "total": total})


@app.route("/bulk-refresh", methods=["GET"])
def bulk_refresh():
    return Response(
        stream_with_context(_bulk_refresh_generator()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- Scheduler ---

bg_scheduler = BackgroundScheduler(timezone="Europe/Zurich")


def run_scheduled_refresh():
    data = load_data()
    cfg = get_scheduler_config(data)

    today = datetime.now().strftime("%A").lower()
    if today in cfg.get("skip_days", []):
        return

    objects = data["objects"]
    for obj in objects:
        urls = obj.get("urls", [])
        results = []
        for url in urls:
            results.append(scrape_url(url))
            time.sleep(0.5)

        valid = [r for r in results if r["price_value"] is not None]
        if valid:
            cheapest = min(valid, key=lambda r: r["price_value"])
            obj["cheapestPrice"]        = cheapest["price_value"]
            obj["cheapestPriceDisplay"] = cheapest["price_display"]
            obj["cheapestShop"]         = cheapest["shop"]
        else:
            obj["cheapestPrice"]        = None
            obj["cheapestPriceDisplay"] = None
            obj["cheapestShop"]         = None

        obj["lastScrape"] = datetime.now(timezone.utc).isoformat()

        if obj["cheapestPrice"] is not None:
            history = obj.setdefault("history", [])
            history.append({
                "date":         obj["lastScrape"][:10],
                "price":        obj["cheapestPrice"],
                "priceDisplay": obj["cheapestPriceDisplay"],
            })
            obj["history"] = history[-30:]

    data.setdefault("scheduler", {})["last_refresh"] = datetime.now(timezone.utc).isoformat()
    _write_next_refresh(data)
    save_data(data)


def _write_next_refresh(data):
    jobs = bg_scheduler.get_jobs()
    auto_jobs = [j for j in jobs if j.id.startswith("auto_refresh")]
    if auto_jobs:
        next_times = [j.next_run_time for j in auto_jobs if j.next_run_time]
        if next_times:
            data["scheduler"]["next_refresh"] = min(next_times).isoformat()
            return
    data["scheduler"]["next_refresh"] = None


def reschedule():
    for job in bg_scheduler.get_jobs():
        if job.id.startswith("auto_refresh"):
            job.remove()

    data = load_data()
    cfg = get_scheduler_config(data)

    if not cfg["enabled"]:
        data.setdefault("scheduler", {})["next_refresh"] = None
        save_data(data)
        return

    try:
        h, m = [int(x) for x in cfg["time"].split(":")]
    except (ValueError, AttributeError):
        h, m = 8, 0

    freq = cfg.get("frequency", "daily")

    if freq == "daily":
        bg_scheduler.add_job(
            run_scheduled_refresh, CronTrigger(hour=h, minute=m),
            id="auto_refresh_1", replace_existing=True
        )
    elif freq == "twice_daily":
        bg_scheduler.add_job(
            run_scheduled_refresh, CronTrigger(hour=h, minute=m),
            id="auto_refresh_1", replace_existing=True
        )
        bg_scheduler.add_job(
            run_scheduled_refresh, CronTrigger(hour=(h + 12) % 24, minute=m),
            id="auto_refresh_2", replace_existing=True
        )
    elif freq == "hourly":
        bg_scheduler.add_job(
            run_scheduled_refresh, CronTrigger(minute=m),
            id="auto_refresh_1", replace_existing=True
        )

    data.setdefault("scheduler", {})
    _write_next_refresh(data)
    save_data(data)


@app.route("/scheduler-config", methods=["GET"])
def get_scheduler_config_route():
    data = load_data()
    return jsonify(get_scheduler_config(data))


@app.route("/scheduler-config", methods=["POST"])
def set_scheduler_config():
    body = request.get_json()
    allowed_freqs = {"daily", "twice_daily", "hourly"}
    allowed_days = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"}

    data = load_data()
    cfg = get_scheduler_config(data)

    if "enabled" in body:
        cfg["enabled"] = bool(body["enabled"])
    if "time" in body:
        t = str(body["time"])
        parts = t.split(":")
        if len(parts) == 2 and all(p.isdigit() for p in parts):
            cfg["time"] = t
    if "frequency" in body and body["frequency"] in allowed_freqs:
        cfg["frequency"] = body["frequency"]
    if "skip_days" in body:
        cfg["skip_days"] = [d for d in body["skip_days"] if d in allowed_days]

    data["scheduler"] = cfg
    save_data(data)
    reschedule()

    data = load_data()
    return jsonify(get_scheduler_config(data))


bg_scheduler.start()
reschedule()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5050))
    print(f"Server läuft auf http://localhost:{port}")
    app.run(debug=True, port=port, use_reloader=False)

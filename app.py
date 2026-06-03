from flask import Flask, request, jsonify, send_from_directory, Response, stream_with_context, session, redirect, url_for
from flask_cors import CORS
from scraper import scrape_url
import concurrent.futures
import os
import json
import uuid
import hashlib
from datetime import datetime, timezone
from functools import wraps

app = Flask(__name__, static_folder="static")
CORS(app)

# Session secret — change this to any random string you want
app.secret_key = os.environ.get("SECRET_KEY", "px9#mK2!vL8qRn5@")

DATA_FILE   = os.path.join(os.path.dirname(__file__), "data.json")
REPORT_FILE = os.path.join(os.path.dirname(__file__), "sc_schweiz_report.html")

# ── Auth ──
def _pw_hash(pw: str) -> str:
    return hashlib.sha256(pw.encode()).hexdigest()

# Password is read from env variable APP_PW, fallback is stored as hash below
_FALLBACK_HASH = "2c6a83534f2afa58e7379dc916d04ba6fc03883c3c60580f3919c03c9129a3a8"

def _check_pw(pw: str) -> bool:
    env_pw = os.environ.get("APP_PW")
    if env_pw:
        return _pw_hash(pw) == _pw_hash(env_pw)
    return _pw_hash(pw) == _FALLBACK_HASH

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("auth"):
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)
    return decorated


def load_data():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"objects": []}


def save_data(data):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


@app.route("/login", methods=["GET"])
def login_page():
    if session.get("auth"):
        return redirect(url_for("index"))
    return send_from_directory("static", "login.html")

@app.route("/login", methods=["POST"])
def login_post():
    pw = request.get_json(silent=True) or {}
    if _check_pw(pw.get("password", "")):
        session["auth"] = True
        return jsonify({"ok": True})
    return jsonify({"error": "Falsches Passwort"}), 401

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login_page"))

@app.route("/")
@login_required
def index():
    return send_from_directory("static", "index.html")


# --- Object CRUD ---

@app.route("/objects", methods=["GET"])
@login_required
def get_objects():
    data = load_data()
    return jsonify(data["objects"])


@app.route("/objects", methods=["POST"])
@login_required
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
@login_required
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
@login_required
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
@login_required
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


# --- sc-schweiz.ch Report ---

def _write_sc_report(rows, timestamp, path):
    if rows:
        rows = sorted(rows, key=lambda r: r["diff"], reverse=True)

        over50  = sum(1 for r in rows if r["diff"] >= 50)
        over20  = sum(1 for r in rows if 20 <= r["diff"] < 50)
        under20 = sum(1 for r in rows if 0 < r["diff"] < 20)
        cheaper = sum(1 for r in rows if r["diff"] <= 0)

        rows_html = ""
        for row in rows:
            diff = row["diff"]
            if diff >= 50:
                diff_str   = "+CHF " + f"{diff:,.2f}".replace(",", "'")
                diff_class = "diff-high"
                row_class  = "row-high"
            elif diff >= 20:
                diff_str   = "+CHF " + f"{diff:,.2f}".replace(",", "'")
                diff_class = "diff-mid"
                row_class  = "row-mid"
            elif diff > 0:
                diff_str   = "+CHF " + f"{diff:,.2f}".replace(",", "'")
                diff_class = "diff-low"
                row_class  = ""
            elif diff < 0:
                diff_str   = "−CHF " + f"{abs(diff):,.2f}".replace(",", "'")
                diff_class = "diff-good"
                row_class  = ""
            else:
                diff_str   = "Gleich"
                diff_class = "diff-even"
                row_class  = ""

            sc_class = "price-bad" if diff > 0 else "price-good"
            obj_id   = row.get("id", "")
            name_cell = (
                f'<a class="compare-link" href="/?compare={obj_id}" title="Direkt vergleichen">{row["name"]}</a>'
                if obj_id else row["name"]
            )
            rows_html += f"""
      <tr class="{row_class}">
        <td>{name_cell}</td>
        <td class="{sc_class}">{row['sc_price']}</td>
        <td class="price-good">{row['other_price']}</td>
        <td>{row['other_shop']}</td>
        <td class="{diff_class}">{diff_str}</td>
      </tr>"""

        body = f"""<p class="meta">{len(rows)} Produkte verglichen — Stand: {timestamp}</p>
    <div class="stats-bar">
      <div class="stat-card red-card"><div class="stat-val">{over50}</div><div class="stat-lbl">Über +50 CHF teurer</div></div>
      <div class="stat-card orange-card"><div class="stat-val">{over20}</div><div class="stat-lbl">+20 bis +50 CHF</div></div>
      <div class="stat-card yellow-card"><div class="stat-val">{under20}</div><div class="stat-lbl">+1 bis +20 CHF</div></div>
      <div class="stat-card green-card"><div class="stat-val">{cheaper}</div><div class="stat-lbl">Günstigster / gleich</div></div>
    </div>
    <div class="table-wrap">
      <table>
        <thead><tr>
          <th>Produkt</th><th>sc-schweiz.ch</th><th>Günstigster Marktpreis</th>
          <th>Shop</th><th>Differenz</th>
        </tr></thead>
        <tbody>{rows_html}</tbody>
      </table>
    </div>"""
    else:
        body = f'<p class="meta none">Keine Produkte mit sc-schweiz.ch Preis gefunden. Stand: {timestamp}</p>'

    html = f"""<!DOCTYPE html>
<html lang="de">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>sc-schweiz.ch Report</title>
  <script src="https://cdnjs.cloudflare.com/ajax/libs/html2pdf.js/0.10.1/html2pdf.bundle.min.js"></script>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    :root {{
      --bg: #0f1117; --surface: #1a1d27; --border: #2e3450;
      --accent2: #818cf8; --text: #e2e8f0; --muted: #64748b;
      --green: #22c55e; --red: #ef4444; --orange: #f97316; --yellow: #f59e0b;
    }}
    body {{ background: var(--bg); color: var(--text);
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            padding: 2rem 1rem; }}
    .container {{ max-width: 960px; margin: 0 auto; }}
    h1 {{ font-size: 1.5rem; font-weight: 700; margin-bottom: 0.4rem;
          background: linear-gradient(135deg, var(--accent2), #a78bfa);
          -webkit-background-clip: text; -webkit-text-fill-color: transparent;
          background-clip: text; }}
    .meta {{ font-size: 0.85rem; color: var(--muted); margin-bottom: 1rem; }}
    .none {{ padding: 1.5rem 0; font-size: 0.95rem; }}
    .stats-bar {{ display: flex; gap: 0.75rem; flex-wrap: wrap; margin-bottom: 1.5rem; }}
    .stat-card {{
      flex: 1; min-width: 120px; border-radius: 12px; padding: 0.9rem 1.1rem;
      border: 1px solid var(--border); background: var(--surface);
    }}
    .stat-val {{ font-size: 1.6rem; font-weight: 700; line-height: 1; margin-bottom: 0.25rem; }}
    .stat-lbl {{ font-size: 0.72rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }}
    .red-card    .stat-val {{ color: var(--red); }}
    .orange-card .stat-val {{ color: var(--orange); }}
    .yellow-card .stat-val {{ color: var(--yellow); }}
    .green-card  .stat-val {{ color: var(--green); }}
    .table-wrap {{ background: var(--surface); border: 1px solid var(--border);
                   border-radius: 14px; overflow: hidden; overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; }}
    thead th {{ background: #21263a; padding: 0.85rem 1rem; text-align: left;
                font-size: 0.72rem; font-weight: 600; text-transform: uppercase;
                letter-spacing: 0.05em; color: var(--muted);
                border-bottom: 1px solid var(--border); white-space: nowrap; }}
    tbody tr {{ border-bottom: 1px solid var(--border); }}
    tbody tr:last-child {{ border-bottom: none; }}
    tbody tr:hover {{ background: #21263a; }}
    tr.row-high {{ background: rgba(239,68,68,0.06); }}
    tr.row-mid  {{ background: rgba(249,115,22,0.05); }}
    td {{ padding: 0.9rem 1rem; vertical-align: middle; }}
    .price-bad  {{ color: var(--red);   font-weight: 700; }}
    .price-good {{ color: var(--green); font-weight: 700; }}
    .diff-high  {{ color: var(--red);    font-weight: 700; }}
    .diff-mid   {{ color: var(--orange); font-weight: 600; }}
    .diff-low   {{ color: var(--yellow); font-weight: 600; }}
    .diff-good  {{ color: var(--green);  font-weight: 600; }}
    .diff-even  {{ color: var(--muted);  font-weight: 500; }}
    a.back {{ display: inline-block; font-size: 0.85rem; color: var(--accent2); text-decoration: none; }}
    a.back:hover {{ text-decoration: underline; }}
    a.compare-link {{ color: var(--text); text-decoration: none; font-weight: 500; }}
    a.compare-link:hover {{ color: var(--accent2); text-decoration: underline; }}
    .top-bar {{ display: flex; align-items: center; justify-content: space-between; margin-bottom: 1.25rem; }}
    .btn-pdf {{
      padding: 0.5rem 1.1rem; border: none; border-radius: 9px;
      background: linear-gradient(135deg, #6366f1, #7c3aed);
      color: #fff; font-size: 0.85rem; font-weight: 600;
      cursor: pointer; transition: opacity 0.2s; white-space: nowrap;
    }}
    .btn-pdf:hover {{ opacity: 0.85; }}
    .btn-pdf:disabled {{ opacity: 0.5; cursor: not-allowed; }}
    @media print {{
      .top-bar, .btn-pdf {{ display: none !important; }}
    }}
  </style>
</head>
<body>
<div class="container">
  <div class="top-bar">
    <a class="back" href="/">← Zurück zur App</a>
    <button class="btn-pdf" id="btnPdf" onclick="downloadPdf()">⬇ PDF herunterladen</button>
  </div>
  <h1>sc-schweiz.ch Preisvergleich-Report</h1>
  {body}
</div>
<script>
  function downloadPdf() {{
    const btn = document.getElementById("btnPdf");
    btn.disabled = true;
    btn.textContent = "Wird erstellt…";

    const el = document.querySelector(".container");
    const now = new Date();
    const stamp = now.getFullYear() + "-"
      + String(now.getMonth()+1).padStart(2,"0") + "-"
      + String(now.getDate()).padStart(2,"0");
    const filename = "sc-schweiz-report-" + stamp + ".pdf";

    html2pdf().set({{
      margin: [12, 10, 12, 10],
      filename: filename,
      image: {{ type: "jpeg", quality: 0.97 }},
      html2canvas: {{ scale: 2, useCORS: true, backgroundColor: "#0f1117" }},
      jsPDF: {{ unit: "mm", format: "a4", orientation: "landscape" }},
      pagebreak: {{ mode: ["avoid-all"] }},
    }}).from(el).save().then(() => {{
      btn.disabled = false;
      btn.textContent = "⬇ PDF herunterladen";
    }});
  }}
</script>
</body>
</html>"""

    with open(path, "w", encoding="utf-8") as f:
        f.write(html)


# --- Bulk refresh (SSE) ---

def _bulk_refresh_generator():
    data = load_data()
    objects = data["objects"]
    total = len(objects)

    def sse(payload: dict) -> str:
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    yield sse({"type": "start", "total": total})

    all_rows = []
    report_timestamp = datetime.now().strftime("%d.%m.%Y, %H:%M Uhr")

    for idx, obj in enumerate(objects):
        urls = obj.get("urls", [])
        results = []

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            futures = {executor.submit(scrape_url, url): url for url in urls}
            for future in concurrent.futures.as_completed(futures):
                results.append(future.result())

        # sc-schweiz.ch price comparison
        sc_result = next((r for r in results if r.get("shop") == "sc-schweiz.ch" and r["price_value"] is not None), None)
        others = [r for r in results if r.get("shop") != "sc-schweiz.ch" and r["price_value"] is not None]
        sc_diff = None
        if sc_result:
            obj["scPrice"]        = sc_result["price_value"]
            obj["scPriceDisplay"] = sc_result["price_display"]
        else:
            obj["scPrice"]        = None
            obj["scPriceDisplay"] = None
        if sc_result and others:
            cheapest_other = min(others, key=lambda r: r["price_value"])
            diff = sc_result["price_value"] - cheapest_other["price_value"]
            sc_diff = round(diff, 2)
            all_rows.append({
                "id":          obj["id"],
                "name":        obj.get("name", ""),
                "sc_price":    sc_result["price_display"],
                "other_price": cheapest_other["price_display"],
                "other_shop":  cheapest_other["shop"],
                "diff":        diff,
            })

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
                "shops": {
                    r["shop"]: {"price": r["price_value"], "priceDisplay": r["price_display"]}
                    for r in results if r["price_value"] is not None and r.get("shop")
                },
            })
            obj["history"] = history[-30:]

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
            "scDiff":               sc_diff,
            "scPrice":              obj["scPrice"],
            "scPriceDisplay":       obj["scPriceDisplay"],
        })

    yield sse({"type": "done", "total": total})
    _write_sc_report(all_rows, report_timestamp, REPORT_FILE)


@app.route("/report")
@login_required
def report():
    if not os.path.exists(REPORT_FILE):
        return "<p style='font-family:sans-serif;padding:2rem;color:#ef4444'>Noch kein Report vorhanden. Bitte zuerst einen Bulk-Refresh durchführen.</p>", 404
    return send_from_directory(os.path.dirname(__file__), "sc_schweiz_report.html")


@app.route("/bulk-refresh", methods=["GET"])
@login_required
def bulk_refresh():
    return Response(
        stream_with_context(_bulk_refresh_generator()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5050))
    print(f"Server läuft auf http://localhost:{port}")
    app.run(debug=True, port=port, use_reloader=False)

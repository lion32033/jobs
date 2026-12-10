#!/usr/bin/env python3
import csv
import json
import math
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "data" / "seen.json"
OUTPUT_DIR = BASE_DIR / "output"

API_URL = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs"
API_KEY = "jobboerse-jobsuche"
DETAIL_URL = "https://www.arbeitsagentur.de/jobsuche/jobdetail/"

CENTER = "Sulzbach (Taunus)"
RADIUS_KM = 40
KEYWORDS = [
    "Grafikdesigner",
    "Mediengestalter",
    "Art Director",
    "Kommunikationsdesigner",
"Grafiker",
  "kommissionierung"
    "Küchenhilfe",
    "Lagerhelfer",
    "Lagermitarbeiter",
]
MAX_PAGES = 6
PAGE_SIZE = 50
HOMEOFFICE_NOTE = "Homeoffice möglich"
RELEVANCE = re.compile(
    r"grafik|mediengestalter|art\s*[\-\s]?director|kommunikationsdesign|"
    r"webdesign|screendesign|dtp|illustrat|\bdesign|medienoperator",
    re.IGNORECASE,
)

SULZBACH = (50.1316395, 8.5246426)


def http_json(url, retries=3):
    headers = {
        "X-API-Key": API_KEY,
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (grafik-jobs-agent)",
    }
    last = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=40) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"API request failed after {retries} tries: {url} ({last})")


def fetch_keyword(keyword):
    jobs = []
    for page in range(1, MAX_PAGES + 1):
        params = {
            "was": keyword,
            "wo": CENTER,
            "umkreis": RADIUS_KM,
            "angebotsart": 1,
            "size": PAGE_SIZE,
            "page": page,
            "sort": "veroeffentlicht",
        }
        data = http_json(f"{API_URL}?{urllib.parse.urlencode(params)}")
        batch = data.get("ergebnisliste") or []
        jobs.extend(batch)
        total = data.get("maxErgebnisse") or 0
        if not batch or len(jobs) >= total:
            break
        time.sleep(1)
    return jobs


def haversine_km(lat, lon):
    lat1, lon1, lat2, lon2 = map(math.radians, [SULZBACH[0], SULZBACH[1], lat, lon])
    a = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(a))


def normalize(raw):
    loc = (raw.get("stellenlokationen") or [{}])[0]
    addr = loc.get("adresse") or {}
    city = addr.get("ort") or "unbekannt"
    plz = addr.get("plz") or ""
    lat, lon = loc.get("breite"), loc.get("laenge")
    dist = raw.get("entfernung")
    if dist is None and lat is not None and lon is not None:
        dist = round(haversine_km(lat, lon))
    ref = raw.get("referenznummer") or ""
    title = (raw.get("stellenangebotsTitel") or raw.get("hauptberuf") or "Ohne Titel").strip()
    company = (raw.get("firma") or "Keine Angabe").strip()
    if not RELEVANCE.search(title):
        return None
    published = (raw.get("datumErsteVeroeffentlichung") or "")[:10]
    professions = raw.get("alleBerufe") or []
    extras = []
    if raw.get("homeoffice") or raw.get("homeofficeMoeglich"):
        extras.append(HOMEOFFICE_NOTE)
    if raw.get("arbeitszeitVollzeit"):
        extras.append("Vollzeit")
    if raw.get("arbeitszeitTeilzeit"):
        extras.append("Teilzeit")
    if raw.get("arbeitszeitMiniJob") or raw.get("istGeringfuegigeBeschaeftigung"):
        extras.append("Minijob")
    if raw.get("quereinstiegGeeignet"):
        extras.append("Quereinstieg möglich")
    if not ref:
        return None
    return {
        "id": ref,
        "titel": title,
        "firma": company,
        "ort": city,
        "plz": plz,
        "km": int(dist) if dist is not None else None,
        "published": published,
        "beruf": raw.get("hauptberuf") or "",
        "berufe": professions,
        "extras": extras,
        "url": DETAIL_URL + urllib.parse.quote(ref, safe=""),
    }


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"jobs": {}, "runs": []}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def run():
    today = date.today().isoformat()
    state = load_state()
    known = state["jobs"]

    collected = {}
    for kw in KEYWORDS:
        try:
            raw_jobs = fetch_keyword(kw)
        except RuntimeError as e:
            print(f"WARN: keyword '{kw}' failed: {e}", file=sys.stderr)
            continue
        for raw in raw_jobs:
            job = normalize(raw)
            if job and job["id"] not in collected:
                job["keyword"] = kw
                collected[job["id"]] = job
        time.sleep(1)

    active_ids = set(collected)
    new_ids = []
    for jid, job in collected.items():
        info = known.get(jid)
        if info is None:
            known[jid] = {"first_seen": today, "last_seen": today, "titel": job["titel"]}
            new_ids.append(jid)
        else:
            info["last_seen"] = today

    new_jobs = [collected[i] for i in new_ids]
    active_jobs = sorted(
        collected.values(),
        key=lambda j: (j["km"] if j["km"] is not None else 999, j["ort"], j["titel"].lower()),
    )
    new_jobs.sort(key=lambda j: (j["km"] if j["km"] is not None else 999, j["ort"]))

    stale = [jid for jid, info in known.items() if jid not in active_ids and info.get("last_seen", today) < (date.today() - timedelta(days=60)).isoformat()]
    for jid in stale:
        del known[jid]

    state["runs"].append({"date": today, "found": len(active_jobs), "new": len(new_jobs)})
    state["runs"] = state["runs"][-90:]
    save_state(state)

    write_html(today, new_jobs, active_jobs, len(known))
    write_markdown(today, new_jobs, active_jobs)
    write_csv(active_jobs)

    print(f"OK {today}: {len(active_jobs)} aktive Stellen, {len(new_jobs)} neu")
    for j in new_jobs:
        print(f"  NEU: {j['titel']} – {j['firma']} ({j['ort']}, {j['km']} km)")


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def write_html(today, new_jobs, active_jobs, known_count):
    cities = sorted({j["ort"] for j in active_jobs})
    first_run = known_count == len(new_jobs) and len(active_jobs) == len(new_jobs)

    def rows(jobs, mark_new=False):
        out = []
        for j in jobs:
            km = f'{j["km"]} km' if j["km"] is not None else "?"
            extras = "".join(f'<span class="tag">{esc(e)}</span>' for e in j["extras"])
            badge = '<span class="badge">NEU</span>' if mark_new else ""
            out.append(
                f'<tr data-city="{esc(j["ort"])}" data-text="{esc((j["titel"] + " " + j["firma"] + " " + j["ort"] + " " + " ".join(j["berufe"])).lower())}">'
                f'<td class="t"><a href="{esc(j["url"])}" target="_blank" rel="noopener">{esc(j["titel"])}</a> {badge}<div class="sub">{esc(j["beruf"])}</div>{extras}</td>'
                f'<td>{esc(j["firma"])}</td>'
                f'<td>{esc(j["plz"])} {esc(j["ort"])}</td>'
                f'<td class="km">{km}</td>'
                f'<td class="pub">{esc(j["published"])}</td>'
                f"</tr>"
            )
        return "\n".join(out)

    new_section = ""
    if first_run:
        new_section = (
            '<p class="note">Erster Lauf: alle aktuell gefundenen Stellen werden angezeigt. '
            "Ab dem nächsten Tageslauf erscheinen hier nur noch die wirklich neuen Stellen.</p>"
        )
    elif new_jobs:
        new_section = f'<table class="jobs"><thead><tr><th>Titel</th><th>Firma</th><th>Ort</th><th>Entfernung</th><th>Veröffentlicht</th></tr></thead><tbody>{rows(new_jobs, True)}</tbody></table>'
    else:
        new_section = '<p class="note">Heute keine neuen Stellen in deinem Suchradius. Die aktiven Stellen siehst du unten.</p>'

    city_options = '<option value="">Alle Orte</option>' + "".join(f'<option value="{esc(c)}">{esc(c)}</option>' for c in cities)

    html = f"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Grafik-Jobs Radar – Sulzbach am Taunus (30 km)</title>
<style>
:root {{ --ink:#1c2430; --muted:#5b6673; --line:#e3e7ec; --accent:#0b62d6; --new:#0a7d4f; --bg:#f6f8fa; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; font-family:"Segoe UI",system-ui,-apple-system,sans-serif; color:var(--ink); background:var(--bg); }}
header {{ background:#10233c; color:#fff; padding:24px 16px 20px; }}
.wrap {{ max-width:1100px; margin:0 auto; }}
h1 {{ margin:0 0 4px; font-size:1.45rem; }}
.meta {{ color:#b9c6d8; font-size:.92rem; }}
.stats {{ display:flex; gap:20px; flex-wrap:wrap; margin-top:10px; font-size:1rem; }}
.stats b {{ font-size:1.25rem; display:block; }}
.controls {{ max-width:1100px; margin:18px auto 0; padding:0 16px; display:flex; gap:10px; flex-wrap:wrap; }}
.controls input,.controls select {{ padding:9px 12px; border:1px solid var(--line); border-radius:8px; font-size:.95rem; background:#fff; }}
.controls input {{ flex:1; min-width:220px; }}
main {{ max-width:1100px; margin:0 auto; padding:16px; }}
h2 {{ font-size:1.05rem; margin:26px 0 8px; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; }}
table.jobs {{ width:100%; border-collapse:collapse; background:#fff; border-radius:10px; overflow:hidden; box-shadow:0 1px 3px rgba(16,35,60,.08); }}
.jobs th {{ text-align:left; font-size:.8rem; color:var(--muted); padding:10px 12px; border-bottom:2px solid var(--line); white-space:nowrap; }}
.jobs td {{ padding:12px; border-bottom:1px solid var(--line); vertical-align:top; font-size:.95rem; }}
.jobs tr:last-child td {{ border-bottom:none; }}
.jobs .t a {{ color:var(--accent); font-weight:600; text-decoration:none; }}
.jobs .t a:hover {{ text-decoration:underline; }}
.jobs .sub {{ color:var(--muted); font-size:.82rem; margin-top:2px; }}
.jobs .km {{ white-space:nowrap; font-weight:600; }}
.jobs .pub {{ white-space:nowrap; color:var(--muted); font-size:.85rem; }}
.badge {{ background:var(--new); color:#fff; font-size:.7rem; font-weight:700; padding:2px 7px; border-radius:20px; margin-left:6px; vertical-align:middle; }}
.tag {{ display:inline-block; background:#eef3f9; color:#41506b; border-radius:5px; font-size:.72rem; padding:1px 6px; margin:4px 4px 0 0; }}
.note {{ background:#fff8e1; border:1px solid #f0e0a0; padding:12px 14px; border-radius:8px; }}
.count {{ color:var(--muted); font-size:.85rem; margin:6px 0; }}
footer {{ max-width:1100px; margin:26px auto 30px; padding:0 16px; color:var(--muted); font-size:.8rem; }}
@media (max-width:700px) {{ .jobs .pub {{ display:none; }} .jobs th:last-child {{ display:none; }} }}
</style>
</head>
<body>
<header><div class="wrap">
<h1>🎨 Grafik-Jobs Radar</h1>
<div class="meta">Grafikdesigner · Mediengestalter · Art Director · Kommunikationsdesigner · Grafiker — 30 km um Sulzbach am Taunus (inkl. Frankfurt am Main, Eschborn, Wiesbaden, Darmstadt-Rand)</div>
<div class="stats">
<div><b>{len(new_jobs)}</b>neu heute</div>
<div><b>{len(active_jobs)}</b>aktive Stellen</div>
<div><b>{len(cities)}</b>Orte</div>
</div>
</div></header>
<div class="controls">
<input id="q" type="search" placeholder="🔍 Suchen (Titel, Firma, Beruf …)">
<select id="city">{city_options}</select>
</div>
<main>
<h2>Neu heute ({today})</h2>
{new_section}
<h2>Alle aktiven Stellen</h2>
<p class="count" id="count"></p>
<table class="jobs" id="all">
<thead><tr><th>Titel</th><th>Firma</th><th>Ort</th><th>Entfernung von Sulzbach ↑</th><th>Veröffentlicht</th></tr></thead>
<tbody>{rows(active_jobs)}</tbody>
</table>
</main>
<footer>Quelle: Bundesagentur für Arbeit (Jobbörse) · Entfernung = Luftlinie vom Suchzentrum Sulzbach (Taunus) · Datenstand {today} · Eine Stelle ausblenden oder melden: direkt über den Job-Link.</footer>
<script>
const q=document.getElementById('q'),c=document.getElementById('city'),rows=[...document.querySelectorAll('#all tbody tr')],cnt=document.getElementById('count');
function apply(){{const t=q.value.trim().toLowerCase();let n=0;for(const r of rows){{const ok=(!t||r.dataset.text.includes(t))&&(!c.value||r.dataset.city===c.value);r.style.display=ok?'':'none';if(ok)n++;}}cnt.textContent=n+' von '+rows.length+' Stellen angezeigt';}}
q.addEventListener('input',apply);c.addEventListener('change',apply);apply();
</script>
</body>
</html>"""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "index.html").write_text(html, encoding="utf-8")


def write_markdown(today, new_jobs, active_jobs):
    lines = [f"# Grafik-Jobs Radar – {today}", "", f"**{len(new_jobs)} neu · {len(active_jobs)} aktiv** · 30 km um Sulzbach am Taunus", ""]
    if new_jobs:
        lines += ["## Neu heute", "", "| Titel | Firma | Ort | Entfernung | Veröffentlicht |", "|---|---|---|---|---|"]
        for j in new_jobs:
            km = f'{j["km"]} km' if j["km"] is not None else "?"
            lines.append(f'| [{j["titel"]}]({j["url"]}) | {j["firma"]} | {j["ort"]} | {km} | {j["published"]} |')
        lines.append("")
    lines += ["## Alle aktiven Stellen", "", "| Titel | Firma | Ort | Entfernung | Veröffentlicht |", "|---|---|---|---|---|"]
    for j in active_jobs:
        km = f'{j["km"]} km' if j["km"] is not None else "?"
        lines.append(f'| [{j["titel"]}]({j["url"]}) | {j["firma"]} | {j["ort"]} | {km} | {j["published"]} |')
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "jobs.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_csv(active_jobs):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with (OUTPUT_DIR / "jobs.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["veroeffentlicht", "titel", "firma", "plz", "ort", "km_von_sulzbach", "beruf", "url"])
        for j in active_jobs:
            w.writerow([j["published"], j["titel"], j["firma"], j["plz"], j["ort"], j["km"], j["beruf"], j["url"]])


if __name__ == "__main__":
    run()

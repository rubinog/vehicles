import os, sqlite3, uuid, io, zipfile, subprocess
from datetime import datetime
from flask import Flask, jsonify, request, send_from_directory, send_file
from werkzeug.utils import secure_filename

DB = os.environ.get("DB_PATH", "/data/vehicles.db")
FILES = os.path.join(os.path.dirname(DB), "files")
ALLOWED = {"pdf", "jpg", "jpeg", "png", "webp"}
app = Flask(__name__, static_folder="static")
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # 100MB per consentire backup completi
T = {
    "vehicles": ["name", "plate", "notes", "purchase_date", "sale_date"],
    "deadlines": ["vehicle_id", "type", "due_date", "repeat_months", "notes", "place_id"],
    "records": ["vehicle_id", "date", "type", "description", "cost", "km", "place_id"],
    "places": ["name", "kind", "notes"],
}

def get_git_version():
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], stderr=subprocess.DEVNULL).decode().strip()
    except Exception:
        try:
            head_path = os.path.join(os.path.dirname(__file__), ".git", "HEAD")
            with open(head_path, "r") as f:
                ref = f.read().strip()
            if ref.startswith("ref:"):
                ref_path = os.path.join(os.path.dirname(__file__), ".git", ref.split(" ")[1])
                with open(ref_path, "r") as f:
                    return f.read().strip()[:7]
            return ref[:7]
        except Exception:
            return "dev"

APP_VERSION = get_git_version()

def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode = WAL")
    return c

def init_db():
    """Crea o aggiorna lo schema e migra i dati. Idempotente: gira all'avvio e dopo un ripristino."""
    with db() as c:
        for t, cols in T.items():
            c.execute(f"create table if not exists {t}(id integer primary key autoincrement,{','.join(cols)})")
            have = {r[1] for r in c.execute(f"pragma table_info({t})")}
            for k in cols:
                if k not in have:
                    c.execute(f"alter table {t} add column {k}")
        c.execute("create table if not exists settings(key text primary key, value text)")
        c.execute("create table if not exists attachments(id integer primary key autoincrement,kind,ref_id,name,stored)")
        # Tipo di luogo «Meccanico» rinominato in «Officina»
        c.execute("update places set kind='Officina' where kind='Meccanico'")
        # Spese e scadenze usano un'unica lista di categorie (il «cosa»); il «chi» sta nel luogo
        for old, new in {"Officina": "Manutenzione", "Meccanico": "Manutenzione", "Tagliando": "Manutenzione",
                         "Carrozziere": "Carrozzeria", "Gommista": "Gomme"}.items():
            for t in ("records", "deadlines"):
                c.execute(f"update {t} set type=? where type=?", (new, old))

os.makedirs(os.path.dirname(DB), exist_ok=True)
init_db()

def drop_files(c, where, args):
    for r in c.execute(f"select stored from attachments where {where}", args).fetchall():
        try: os.remove(os.path.join(FILES, r[0]))
        except OSError: pass
    c.execute(f"delete from attachments where {where}", args)

@app.get("/")
def index():
    return send_from_directory("static", "index.html")

@app.get("/manifest.json")
def manifest():
    return send_from_directory("static", "manifest.json", mimetype="application/manifest+json")

@app.get("/sw.js")
def service_worker():
    return send_from_directory("static", "sw.js", mimetype="application/javascript")

@app.get("/api/version")
def version():
    return jsonify(version=APP_VERSION)

# --- Backup & Restore ---
@app.get("/api/backup")
def get_backup():
    with db() as c:
        c.execute("PRAGMA wal_checkpoint(FULL)")
    
    mem_file = io.BytesIO()
    with zipfile.ZipFile(mem_file, "w", zipfile.ZIP_DEFLATED) as zf:
        if os.path.exists(DB):
            zf.write(DB, arcname="vehicles.db")
        if os.path.exists(FILES):
            for root, _, files in os.walk(FILES):
                for file in files:
                    full_p = os.path.join(root, file)
                    rel_p = os.path.relpath(full_p, os.path.dirname(DB))
                    zf.write(full_p, arcname=rel_p)
    mem_file.seek(0)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return send_file(mem_file, download_name=f"vehicles_backup_{ts}.zip", as_attachment=True, mimetype="application/zip")

@app.post("/api/restore")
def restore_backup():
    f = request.files.get("backup")
    if not f or not f.filename.endswith(".zip"):
        return jsonify(error="Seleziona un archivio .zip valido"), 400
    try:
        data_dir = os.path.dirname(DB)
        with zipfile.ZipFile(f.stream, "r") as zf:
            if "vehicles.db" not in zf.namelist():
                return jsonify(error="Backup non valido: vehicles.db mancante"), 400
            zf.extractall(data_dir)
        init_db()  # un backup vecchio può avere schema o valori da aggiornare
        return jsonify(ok=1)
    except Exception as e:
        return jsonify(error=str(e)), 500

@app.get("/api/attachments")
def alist():
    return jsonify([dict(r) for r in db().execute("select id,kind,ref_id,name from attachments")])

@app.post("/api/attachments")
def aadd():
    f, kind = request.files.get("file"), request.form.get("kind")
    if not f or kind not in ("records", "deadlines"):
        return jsonify(error="richiesta non valida"), 400
    name = secure_filename(f.filename or "")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ALLOWED:
        return jsonify(error="formato non supportato"), 400
    stored = uuid.uuid4().hex + "." + ext
    os.makedirs(FILES, exist_ok=True)
    f.save(os.path.join(FILES, stored))
    with db() as c:
        cur = c.execute("insert into attachments(kind,ref_id,name,stored) values(?,?,?,?)",
                        (kind, int(request.form["ref_id"]), name, stored))
        return jsonify(id=cur.lastrowid)

@app.delete("/api/attachments/<int:i>")
def adel(i):
    with db() as c:
        drop_files(c, "id=?", (i,))
    return jsonify(ok=1)

@app.get("/files/<int:i>")
def afile(i):
    r = db().execute("select name,stored from attachments where id=?", (i,)).fetchone()
    if not r: return "", 404
    return send_from_directory(FILES, r["stored"], download_name=r["name"])

@app.get("/api/settings")
def sget():
    return jsonify({r[0]: r[1] for r in db().execute("select key,value from settings")})

@app.put("/api/settings")
def sput():
    with db() as c:
        for k, v in (request.json or {}).items():
            c.execute("insert into settings(key,value) values(?,?) on conflict(key) do update set value=excluded.value", (str(k), str(v)))
    return jsonify(ok=1)

@app.get("/api/<t>")
def lst(t):
    if t not in T: return "", 404
    return jsonify([dict(r) for r in db().execute(f"select * from {t}")])

@app.post("/api/<t>")
def add(t):
    if t not in T: return "", 404
    b = request.json or {}
    ks = [k for k in T[t] if k in b]
    with db() as c:
        cur = c.execute(f"insert into {t}({','.join(ks)}) values({','.join('?'*len(ks))})", [b[k] for k in ks])
        return jsonify(id=cur.lastrowid)

@app.put("/api/<t>/<int:i>")
def upd(t, i):
    if t not in T: return "", 404
    b = request.json or {}
    ks = [k for k in T[t] if k in b]
    with db() as c:
        c.execute(f"update {t} set {','.join(k+'=?' for k in ks)} where id=?", [b[k] for k in ks] + [i])
    return jsonify(ok=1)

@app.delete("/api/<t>/<int:i>")
def rm(t, i):
    if t not in T: return "", 404
    with db() as c:
        if t == "vehicles":
            for k in ("records", "deadlines"):
                drop_files(c, f"kind=? and ref_id in (select id from {k} where vehicle_id=?)", (k, i))
            c.execute("delete from deadlines where vehicle_id=?", (i,))
            c.execute("delete from records where vehicle_id=?", (i,))
        elif t == "places":
            c.execute("update records set place_id=null where place_id=?", (i,))
            c.execute("update deadlines set place_id=null where place_id=?", (i,))
        else:
            drop_files(c, "kind=? and ref_id=?", (t, i))
        c.execute(f"delete from {t} where id=?", (i,))
    return jsonify(ok=1)
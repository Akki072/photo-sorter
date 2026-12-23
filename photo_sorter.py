"""Photo Sorter: a local web app that sorts photos into year/month folders and sets duplicates aside.

Nothing is ever deleted. Scanning changes nothing; files move only after you press Apply,
and every move is logged so it can be undone.

Run:  python photo_sorter.py        (optional: pip install pillow, for camera dates)
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from PIL import Image
except ImportError:
    Image = None

PHOTO = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".heic", ".heif", ".dng", ".cr2", ".nef", ".arw"}
VIDEO = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp"}
SORTED, DUPES, LOGS = "Sorted", "_Duplicates", "_photo-sorter-logs"
TOKEN = secrets.token_urlsafe(24)
LOCK = threading.Lock()
PLANS = {}


def check_folder(text):
    root = Path(text.strip().strip('"')).expanduser().resolve()
    if not root.is_dir():
        raise ValueError("That folder doesn't exist.")
    if root == Path(root.anchor) or root == Path.home().resolve():
        raise ValueError("Pick a specific photo folder, not a whole drive or your home folder.")
    for var in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        base = os.environ.get(var)
        if base and root.is_relative_to(Path(base).resolve()):
            raise ValueError("That's a system folder.")
    return root


def find_files(root):
    for folder, dirs, names in os.walk(root, followlinks=False):
        if Path(folder) == root:
            dirs[:] = [d for d in dirs if d not in (SORTED, DUPES, LOGS)]
        dirs[:] = [d for d in dirs if not Path(folder, d).is_symlink()]
        for name in names:
            p = Path(folder, name)
            if p.suffix.lower() in PHOTO | VIDEO and not p.is_symlink():
                yield p


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def taken(path, stat):
    """Best date for a file: camera date, then a date in the name, then modified time."""
    if Image and path.suffix.lower() in PHOTO:
        try:
            with Image.open(path) as im:
                exif = im.getexif()
                raw = exif.get_ifd(0x8769).get(0x9003) or exif.get(0x0132)
            if raw:
                return datetime.strptime(str(raw)[:19], "%Y:%m:%d %H:%M:%S"), "camera"
        except Exception:
            pass
    m = re.search(r"(?<!\d)(19[89]\d|20\d\d)[-_]?(0[1-9]|1[0-2])[-_]?(0[1-9]|[12]\d|3[01])(?!\d)", path.stem)
    if m:
        try:
            return datetime(*map(int, m.groups())), "file name"
        except ValueError:
            pass
    return datetime.fromtimestamp(stat.st_mtime), "modified date"


def free_name(target, used):
    n, candidate = 1, target
    while candidate.exists() or str(candidate).lower() in used:
        candidate = target.with_name(f"{target.stem} ({n}){target.suffix}")
        n += 1
    used.add(str(candidate).lower())
    return candidate


def scan(root):
    files, errors, by_size = [], [], {}
    for p in find_files(root):
        try:
            st = p.stat()
            item = {"path": p, "size": st.st_size, "mtime": st.st_mtime_ns, "hash": None}
            item["date"], item["source"] = taken(p, st)
            files.append(item)
            by_size.setdefault(st.st_size, []).append(item)
        except OSError as e:
            errors.append(f"{p.name}: {e.strerror}")
    groups = {}
    for same in by_size.values():
        if len(same) < 2 or same[0]["size"] == 0:
            continue
        for item in same:  # only files of equal size can be identical
            try:
                item["hash"] = sha(item["path"])
                groups.setdefault(item["hash"], []).append(item)
            except OSError as e:
                errors.append(f"{item['path'].name}: {e.strerror}")
    keeper = {}
    for group in groups.values():
        # keep the plainest name: "IMG_1.jpg" over "IMG_1 (1).jpg"
        group.sort(key=lambda i: (bool(re.search(r"copy|\(\d+\)$", i["path"].stem, re.I)), len(i["path"].name), len(str(i["path"])), str(i["path"])))
        for dupe in group[1:]:
            keeper[dupe["path"]] = group[0]["path"]
    used, moves = set(), []
    for item in files:
        p = item["path"]
        if p in keeper:
            target = root / DUPES / p.relative_to(root)
        else:
            target = root / SORTED / f"{item['date']:%Y}" / f"{item['date']:%Y-%m}" / p.name
        moves.append({**item, "to": free_name(target, used), "keeper": keeper.get(p)})
    return {"root": root, "moves": moves, "errors": errors, "at": time.time()}


def summary(plan_id, plan):
    root, moves = plan["root"], plan["moves"]
    dupes = [m for m in moves if m["keeper"]]
    rel = lambda p: str(p.relative_to(root))
    months = {}
    for m in moves:
        if not m["keeper"]:
            key = f"{m['date']:%Y-%m}"
            months[key] = months.get(key, 0) + 1
    return {
        "plan": plan_id, "root": str(root), "files": len(moves), "dupes": len(dupes),
        "bytes": sum(m["size"] for m in moves), "dupeBytes": sum(m["size"] for m in dupes),
        "months": sorted(months.items()), "errors": plan["errors"][:50], "pillow": Image is not None,
        "moves": [{"from": rel(m["path"]), "to": rel(m["to"]), "date": m["source"],
                   "keeper": rel(m["keeper"]) if m["keeper"] else None} for m in moves[:500]],
    }


def write_log(path, data):
    path.parent.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(path)


def apply(plan):
    root, done, skipped = plan["root"], [], []
    log = root / LOGS / f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}.json"
    where = {}  # original path -> new path, so a moved keeper can still be checked
    # keepers go first; duplicates are set aside only while their keeper is really there
    for m in sorted(plan["moves"], key=lambda m: m["keeper"] is not None):
        src, dst = m["path"], m["to"]
        try:
            st = src.stat()
            if (st.st_size, st.st_mtime_ns) != (m["size"], m["mtime"]):
                raise ValueError("changed since the scan")
            if m["keeper"]:
                kept = where.get(m["keeper"], m["keeper"])
                if not kept.is_file() or sha(kept) != m["hash"] or sha(src) != m["hash"]:
                    raise ValueError("its matching original is no longer identical")
            if dst.exists():
                raise ValueError("target already exists")
            dst.parent.mkdir(parents=True, exist_ok=True)
            # the whole plan is logged before the first move, so a crash midway can still be undone
            done.append({"from": str(src.relative_to(root)), "to": str(dst.relative_to(root))})
            if not log.exists():
                write_log(log, {"moves": [
                    {"from": str(x["path"].relative_to(root)), "to": str(x["to"].relative_to(root))}
                    for x in plan["moves"]], "complete": False})
            try:
                shutil.move(src, dst)
            except OSError:
                done.pop()
                raise
            where[src] = dst
        except (OSError, ValueError) as e:
            skipped.append(f"{src.name}: {e}")
    if done:
        write_log(log, {"moves": done, "complete": True})
    elif log.exists():
        log.unlink()
    return {"moved": len(done), "skipped": skipped}


def undo(root):
    logs = sorted((root / LOGS).glob("*.json"))
    if not logs:
        raise ValueError("There's nothing to undo in this folder.")
    restored, skipped = 0, []
    for m in reversed(json.loads(logs[-1].read_text(encoding="utf-8"))["moves"]):
        src, dst = (root / m["to"]).resolve(), (root / m["from"]).resolve()
        if not (src.is_relative_to(root) and dst.is_relative_to(root)):
            skipped.append(f"{m['to']}: outside the folder")
        elif not src.exists():
            if not dst.exists():
                skipped.append(f"{m['to']}: not found")
        elif dst.exists():
            skipped.append(f"{m['from']}: something is already there")
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(src, dst)
            restored += 1
    if not skipped:
        logs[-1].replace(logs[-1].with_suffix(".undone"))
    for top in (root / SORTED, root / DUPES):  # tidy up folders left empty; rmdir refuses full ones
        for folder, _, _ in os.walk(top, topdown=False):
            try:
                os.rmdir(folder)
            except OSError:
                pass
    return {"moved": restored, "skipped": skipped}


PAGE = """<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>Photo Sorter</title><style>
:root{color-scheme:light dark;--line:#8884;--go:#176b4d}body{font:16px/1.5 system-ui;max-width:860px;margin:40px auto;padding:0 20px}
h1{margin:0}form{display:flex;gap:8px;margin:20px 0;flex-wrap:wrap}input{flex:1;min-width:240px;font:inherit;padding:10px;border:1px solid var(--line);border-radius:8px}
button{font:inherit;padding:10px 16px;border:1px solid var(--line);border-radius:8px;cursor:pointer}button.go{background:var(--go);color:#fff;border:0}button:disabled{opacity:.5}
dl{display:flex;gap:36px;flex-wrap:wrap}dt{font-size:14px;opacity:.75}dd{margin:0;font-size:26px;font-weight:600}
.box{max-height:360px;overflow:auto;border:1px solid var(--line);border-radius:8px}table{width:100%;border-collapse:collapse;font-size:14px}td,th{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
#msg{min-height:1.5em;font-weight:600}</style>
<h1>Photo Sorter</h1><p>Scanning only shows a plan. Files move when you press Apply, and nothing is ever deleted.</p>
<form id=f><input id=path aria-label="Photo folder" placeholder="C:\\Users\\you\\Pictures\\Camera" required><button class=go>Scan</button><button type=button id=undo>Undo last sort</button></form>
<p id=msg role=status></p><div id=out></div><script>
const $=i=>document.getElementById(i),T="__TOKEN__";let plan;
const size=b=>{let u=["B","KB","MB","GB","TB"],i=0;while(b>=1024&&i<4){b/=1024;i++}return b.toFixed(i?1:0)+" "+u[i]};
const el=(t,x)=>{const e=document.createElement(t);if(x!=null)e.textContent=x;return e};
async function call(p,b){document.querySelectorAll("button").forEach(x=>x.disabled=true);try{const r=await fetch(p,{method:"POST",headers:{"Content-Type":"application/json","X-Token":T},body:JSON.stringify(b)});const j=await r.json();if(!r.ok)throw Error(j.error);return j}finally{document.querySelectorAll("button").forEach(x=>x.disabled=false)}}
const fail=e=>{$("msg").textContent=e.message};
function result(r,verb){$("out").replaceChildren();$("msg").textContent=`${verb} ${r.moved} files.`+(r.skipped.length?` Skipped ${r.skipped.length}:`:"");if(r.skipped.length){const u=el("ul");r.skipped.slice(0,100).forEach(s=>u.append(el("li",s)));$("out").append(u)}}
$("f").onsubmit=async e=>{e.preventDefault();$("msg").textContent="Scanning. Large folders can take a while.";$("out").replaceChildren();try{const r=await call("/scan",{path:$("path").value});plan=r.plan;$("msg").textContent=r.files?"Here's the plan. Nothing has moved yet.":"No photos or videos found there.";if(!r.files)return;
const d=el("dl");[["Files",r.files],["Total size",size(r.bytes)],["Duplicates",r.dupes],["Space you can free",size(r.dupeBytes)]].forEach(([k,v])=>{const x=el("div");x.append(el("dt",k),el("dd",v));d.append(x)});$("out").append(d);
if(r.dupes)$("out").append(el("p","Exact duplicates go to _Duplicates. The space is freed once you check that folder and delete it yourself."));
if(!r.pillow)$("out").append(el("p","Camera dates are off. To use them, run: pip install pillow"));
if(r.errors.length)$("out").append(el("p","Couldn't read: "+r.errors.join("; ")));
const b=el("button",`Apply: move ${r.files} files`);b.className="go";b.onclick=async()=>{$("msg").textContent="Moving files.";try{result(await call("/apply",{plan}),"Moved")}catch(e){fail(e)}};const p=el("p");p.append(b);$("out").append(p);
const w=el("div");w.className="box";const t=el("table"),h=el("tr");["From","To","Why"].forEach(x=>h.append(el("th",x)));t.append(h);r.moves.forEach(m=>{const q=el("tr");q.append(el("td",m.from),el("td",m.to),el("td",m.keeper?"Same as "+m.keeper:"By "+m.date));t.append(q)});w.append(t);$("out").append(w);if(r.files>r.moves.length)$("out").append(el("p",`Showing the first ${r.moves.length}.`))}catch(e){fail(e)}};
$("undo").onclick=async()=>{if(!$("path").value){$("msg").textContent="Enter the folder first.";return}try{result(await call("/undo",{path:$("path").value}),"Put back")}catch(e){fail(e)}};
</script></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body, kind="application/json"):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def local(self):  # stops other websites reaching the app through DNS tricks
        port = self.server.server_address[1]
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def do_GET(self):
        if self.local() and self.path == "/":
            self.reply(200, PAGE.replace("__TOKEN__", TOKEN), "text/html")
        else:
            self.reply(404, "{}")

    def do_POST(self):
        if not self.local() or not secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN):
            return self.reply(403, '{"error":"Reload the page."}')
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 65536)))
            with LOCK:
                if self.path == "/scan":
                    plan_id, plan = secrets.token_hex(8), scan(check_folder(body["path"]))
                    PLANS.clear()
                    PLANS[plan_id] = plan
                    out = summary(plan_id, plan)
                elif self.path == "/apply":
                    plan = PLANS.pop(body.get("plan"), None)
                    if not plan:
                        raise ValueError("That plan is out of date. Scan again.")
                    out = apply(plan)
                elif self.path == "/undo":
                    PLANS.clear()
                    out = undo(check_folder(body["path"]))
                else:
                    return self.reply(404, "{}")
            self.reply(200, json.dumps(out))
        except (ValueError, KeyError, OSError) as e:
            self.reply(400, json.dumps({"error": str(e)}))


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"Photo Sorter is running at {url}\nPress Ctrl+C to stop.")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass

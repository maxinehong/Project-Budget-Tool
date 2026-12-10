#!/usr/bin/env python3
"""Budget Estimator server.

Serves the estimator page and keeps everyone's profiles (name, schools and
estimate history) in profiles.json next to this file. Uses only Python's
standard library, so there is nothing to install.

    python3 server.py            # http://localhost:8000
    python3 server.py 8080       # pick another port

Anyone who can reach this computer on the network can open the address it
prints. Stop it with Ctrl+C.
"""
import json
import os
import socket
import sys
import threading
import time
import uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "profiles.json")
INV_DB = os.path.join(HERE, "invoices.json")   # invoices added or deleted on the website
LOCK = threading.Lock()

# Only these files are served. The data spreadsheet and this script are not.
PUBLIC = {"index.html", "Project Budget Estimator.html"} | {
    f"{base}.{ext}" for base in ("hcdsb-logo", "logo") for ext in ("png", "jpg", "jpeg", "webp", "svg")
}
MAX_NAME, MAX_SCHOOLS, MAX_HISTORY = 80, 200, 2000


def load():
    try:
        with open(DB, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("profiles"), list):
            return data
    except FileNotFoundError:
        pass
    except (ValueError, OSError) as e:
        # Keep a copy of a damaged file rather than overwriting it.
        if os.path.exists(DB):
            os.replace(DB, DB + f".damaged-{int(time.time())}")
        print("profiles.json could not be read, started fresh:", e)
    return {"profiles": []}


def save(data):
    tmp = DB + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(tmp, DB)


def load_inv():
    try:
        with open(INV_DB, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            return {"adds": d.get("adds") or [], "dels": d.get("dels") or [], "types": d.get("types") or [],
                    "ops": d.get("ops") or [], "settings": d.get("settings")}
    except FileNotFoundError:
        pass
    except (ValueError, OSError) as e:
        if os.path.exists(INV_DB):
            os.replace(INV_DB, INV_DB + f".damaged-{int(time.time())}")
        print("invoices.json could not be read, started fresh:", e)
    return {"adds": [], "dels": [], "types": [], "ops": [], "settings": None}


def save_inv(d):
    tmp = INV_DB + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1, ensure_ascii=False)
    os.replace(tmp, INV_DB)


def clean_invoice(x):
    """Keep only the known invoice fields, with sensible types. Returns None if unusable."""
    if not isinstance(x, dict):
        return None
    try:
        inv = {
            "id": clean(x.get("id"), 60), "category": clean(x.get("category"), 60), "type": clean(x.get("type"), 120),
            "year": int(x.get("year")), "units": max(1, float(x.get("units"))), "total": float(x.get("total")),
            "asbestos": "Y" if str(x.get("asbestos")).upper() == "Y" else "N",
            "school": clean(x.get("school"), 120), "vendor": clean(x.get("vendor"), 120),
            "notes": clean(x.get("notes"), 500), "addedOn": clean(x.get("addedOn"), 20),
        }
    except (TypeError, ValueError):
        return None
    if inv["units"] == int(inv["units"]):
        inv["units"] = int(inv["units"])
    if not inv["id"] or not inv["type"] or not inv["category"] or inv["total"] <= 0:
        return None
    return inv


def clean_op(o):
    """A rename, move or delete of a category or project type. Returns None if unusable."""
    if not isinstance(o, dict):
        return None
    kind = o.get("op")
    if kind == "renameCat":
        op = {"op": kind, "from": clean(o.get("from"), 60), "to": clean(o.get("to"), 60)}
    elif kind == "renameType":
        op = {"op": kind, "from": clean(o.get("from"), 120), "to": clean(o.get("to"), 120)}
    elif kind == "moveType":
        op = {"op": kind, "type": clean(o.get("type"), 120), "to": clean(o.get("to"), 60)}
    elif kind == "delType":
        op = {"op": kind, "type": clean(o.get("type"), 120)}
    elif kind == "delCat":
        op = {"op": kind, "cat": clean(o.get("cat"), 60)}
    else:
        return None
    return op if all(v for v in op.values()) else None


def apply_op(d, o):
    """Apply an op to the invoices and project types added on the website.
    (The client applies the full list of ops to its built-in data.)"""
    k = o["op"]
    for x in d["adds"] + d["types"]:
        if k == "renameCat" and x.get("category") == o["from"]:
            x["category"] = o["to"]
        elif k == "renameType" and x.get("type") == o["from"]:
            x["type"] = o["to"]
        elif k == "moveType" and x.get("type") == o["type"]:
            x["category"] = o["to"]
    if k == "delType":
        d["adds"] = [a for a in d["adds"] if a.get("type") != o["type"]]
        d["types"] = [t for t in d["types"] if t.get("type") != o["type"]]
    elif k == "delCat":
        d["adds"] = [a for a in d["adds"] if a.get("category") != o["cat"]]
        d["types"] = [t for t in d["types"] if t.get("category") != o["cat"]]


def clean(s, n=MAX_NAME):
    return " ".join(str(s or "").split())[:n]


def find(data, pid):
    return next((p for p in data["profiles"] if p["id"] == pid), None)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=HERE, **kw)

    def log_message(self, fmt, *args):  # quieter console
        if not self.path.startswith("/api/"):
            return
        sys.stderr.write("%s  %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    # ---- helpers ----
    def reply(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 200_000:
            raise ValueError("too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def parts(self):
        return [unquote(p) for p in urlparse(self.path).path.strip("/").split("/")]

    # ---- static files ----
    def do_GET(self):
        p = self.parts()
        if p[:2] == ["api", "profiles"] and len(p) == 2:
            with LOCK:
                return self.reply(200, load())
        if p == ["api", "invoices"]:
            with LOCK:
                return self.reply(200, load_inv())
        name = "/".join(p) or "index.html"
        if name not in PUBLIC:
            return self.send_error(404)
        self.path = "/" + name
        return super().do_GET()

    def do_HEAD(self):
        self.do_GET()

    # ---- API ----
    def do_POST(self):
        self.api("POST")

    def do_PUT(self):
        self.api("PUT")

    def do_DELETE(self):
        self.api("DELETE")

    def api(self, method):
        p = self.parts()
        if p == ["api", "invoices"] and method == "POST":
            return self.invoices()
        if p[:2] != ["api", "profiles"]:
            return self.reply(404, {"error": "not found"})
        try:
            body = self.body() if method in ("POST", "PUT") else {}
        except ValueError:
            return self.reply(400, {"error": "bad request"})
        with LOCK:
            data = load()
            out = self.route(method, p[2:], body, data)
            if out[0] < 300:
                save(data)
        return self.reply(*out)

    def invoices(self):
        """POST /api/invoices {adds, dels, types, ops, settings}: apply one person's changes, return everything."""
        try:
            body = self.body()
        except ValueError:
            return self.reply(400, {"error": "bad request"})
        with LOCK:
            d = load_inv()
            ids = {a["id"] for a in d["adds"]}
            added = 0
            for x in (body.get("adds") or [])[:5000]:
                inv = clean_invoice(x)
                if inv and inv["id"] not in ids:
                    d["adds"].append(inv); ids.add(inv["id"]); added += 1
            for i in (body.get("dels") or [])[:5000]:
                i = clean(i, 60)
                if i in ids:  # an invoice added on the website: just remove it
                    d["adds"] = [a for a in d["adds"] if a["id"] != i]; ids.discard(i)
                elif i and i not in d["dels"]:
                    d["dels"].append(i)
            names = {t["type"].lower() for t in d["types"]}
            for t in (body.get("types") or [])[:500]:
                if isinstance(t, dict) and clean(t.get("type"), 120) and clean(t.get("type"), 120).lower() not in names:
                    d["types"].append({"category": clean(t.get("category"), 60), "type": clean(t.get("type"), 120)})
                    names.add(t["type"].lower())
            for o in (body.get("ops") or [])[:200]:
                o = clean_op(o)
                if o:
                    apply_op(d, o)
                    d["ops"].append(o)
            st = body.get("settings")
            if isinstance(st, dict):
                try:
                    d["settings"] = {"inflation": max(0.0, min(0.25, float(st["inflation"]))), "asbestos": max(0.0, min(2.0, float(st["asbestos"])))}
                except (KeyError, TypeError, ValueError):
                    pass
            save_inv(d)
        return self.reply(200, d)

    def route(self, method, p, body, data):
        # POST /api/profiles {name}
        if method == "POST" and not p:
            name = clean(body.get("name"))
            if not name:
                return 400, {"error": "Please type a name."}
            same = next((x for x in data["profiles"] if x["name"].lower() == name.lower()), None)
            if same:
                return 409, {"error": f"There's already a profile called {same['name']}.", "profile": same}
            prof = {"id": uuid.uuid4().hex[:12], "name": name, "schools": [], "history": [],
                    "created": time.strftime("%Y-%m-%dT%H:%M:%S")}
            data["profiles"].append(prof)
            return 201, prof
        prof = find(data, p[0]) if p else None
        if not prof:
            return 404, {"error": "That profile no longer exists."}
        rest = p[1:]
        # PUT /api/profiles/<id> {name?, schools?}
        if method == "PUT" and not rest:
            if "name" in body:
                name = clean(body["name"])
                if not name:
                    return 400, {"error": "Please type a name."}
                if any(x is not prof and x["name"].lower() == name.lower() for x in data["profiles"]):
                    return 409, {"error": f"There's already a profile called {name}."}
                prof["name"] = name
            if "schools" in body and isinstance(body["schools"], list):
                seen, schools = set(), []
                for s in body["schools"]:
                    s = clean(s, 120)
                    if s and s.lower() not in seen:
                        seen.add(s.lower())
                        schools.append(s)
                prof["schools"] = schools[:MAX_SCHOOLS]
            return 200, prof
        # DELETE /api/profiles/<id>
        if method == "DELETE" and not rest:
            data["profiles"].remove(prof)
            return 200, {"ok": True}
        # POST /api/profiles/<id>/history {entry}
        if method == "POST" and rest == ["history"]:
            e = body if isinstance(body, dict) else {}
            entry = {k: e.get(k) for k in ("school", "cat", "type", "units", "asb", "total", "lo", "hi", "perUnit", "n", "conf")}
            entry["id"] = uuid.uuid4().hex[:12]
            entry["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            for k in ("school", "cat", "type", "conf"):
                entry[k] = clean(entry[k], 120)
            prof["history"].insert(0, entry)
            del prof["history"][MAX_HISTORY:]
            return 201, prof
        # DELETE /api/profiles/<id>/history/<entry id>
        if method == "DELETE" and len(rest) == 2 and rest[0] == "history":
            prof["history"] = [h for h in prof["history"] if h.get("id") != rest[1]]
            return 200, prof
        return 404, {"error": "not found"}


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    ip = lan_ip()
    print("\n  Budget Estimator is running.\n")
    print(f"  On this computer:     http://localhost:{port}")
    if ip:
        print(f"  For others on the network: http://{ip}:{port}")
    print(f"\n  Profiles are saved in {DB}")
    print(f"  Invoices added on the website are saved in {INV_DB}")
    print("  Keep this window open. Press Ctrl+C to stop.\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")

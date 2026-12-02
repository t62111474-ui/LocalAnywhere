#!/usr/bin/env python3
"""LocalAnywhere - a small local, PythonAnywhere-style platform.

Standard library only (no pip installs needed). Features:
  * password login
  * file manager + editor (sandboxed to ./workspace)
  * consoles (run commands / python scripts with live output)
  * web apps (any WSGI app, started/stopped on its own port)
  * scheduled tasks (every N minutes or daily at HH:MM)
  * SQLite browser
  * services panel (XAMPP MySQL, Ollama status)
"""
import codecs
import json
import hashlib
import hmac
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
TOOLS_ROOT = os.path.dirname(BASE)  # e.g. E:\ST_PORTABLE_TOOLS when placed inside it
DATA = os.path.join(BASE, "data")
WORK = os.path.join(BASE, "workspace")
LOGS = os.path.join(DATA, "logs")
STATIC = os.path.join(BASE, "static")
for _d in (DATA, WORK, LOGS):
    os.makedirs(_d, exist_ok=True)

IS_WIN = os.name == "nt"
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WIN else 0

# ----------------------------------------------------------------- config
CONFIG_FILE = os.path.join(DATA, "config.json")
DEFAULTS = {"host": "127.0.0.1", "port": 8765, "app_port_start": 8100, "app_port_end": 8199}


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(DEFAULTS, f, indent=2)
    except Exception as e:  # noqa
        print("config error, using defaults:", e)
    return cfg


CFG = load_config()

# --------------------------------------------------------------------- db
DB_FILE = os.path.join(DATA, "localanywhere.db")


def q(sql, args=(), one=False):
    con = sqlite3.connect(DB_FILE, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        cur = con.execute(sql, args)
        rows = cur.fetchall()
        con.commit()
        last = cur.lastrowid
    finally:
        con.close()
    if sql.lstrip().lower().startswith("insert"):
        return last
    if one:
        return rows[0] if rows else None
    return rows


def init_db():
    con = sqlite3.connect(DB_FILE)
    con.executescript(
        """
        create table if not exists settings(key text primary key, value text);
        create table if not exists sessions(token text primary key, expires real);
        create table if not exists webapps(id integer primary key autoincrement,
            name text, folder text, entry text, port integer, autostart integer default 0);
        create table if not exists tasks(id integer primary key autoincrement,
            name text, command text, cwd text, kind text, value text,
            enabled integer default 1, last_run text, last_status text);
        """
    )
    con.commit()
    con.close()


def get_setting(k):
    r = q("select value from settings where key=?", (k,), one=True)
    return r["value"] if r else None


def set_setting(k, v):
    q("insert or replace into settings values(?,?)", (k, v))


# ------------------------------------------------------------------- auth
def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200000).hex()
    return salt + "$" + h


def check_pw(pw, stored):
    salt, _, h = stored.partition("$")
    return hmac.compare_digest(hash_pw(pw, salt).split("$")[1], h)


def new_session():
    t = secrets.token_urlsafe(32)
    q("delete from sessions where expires<?", (time.time(),))
    q("insert into sessions values(?,?)", (t, time.time() + 7 * 86400))
    return t


def valid_session(t):
    if not t:
        return False
    r = q("select expires from sessions where token=?", (t,), one=True)
    return bool(r and r["expires"] > time.time())


# ------------------------------------------------------------------ paths
def safe(rel):
    rel = (rel or "").replace("\\", "/").strip("/")
    p = os.path.normpath(os.path.join(WORK, rel))
    try:
        ok = os.path.commonpath([p, WORK]) == WORK
    except ValueError:
        ok = False
    if not ok:
        raise ValueError("path is outside the workspace")
    return p


def child_env():
    env = os.environ.copy()
    py = os.path.dirname(sys.executable)
    extra = [py, os.path.join(py, "Scripts")]
    for parts in (("ffmpeg", "bin"), ("ffmpeg",), ("ollama",)):
        d = os.path.join(TOOLS_ROOT, *parts)
        if os.path.isdir(d):
            extra.append(d)
    env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def kill_tree(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, creationflags=NOWIN)
        else:
            import signal
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def port_free(p):
    s = socket.socket()
    s.settimeout(0.3)
    try:
        s.connect(("127.0.0.1", int(p)))
        return False
    except OSError:
        return True
    finally:
        s.close()


# ------------------------------------------------------------------- jobs
JOBS = {}
JOBS_LOCK = threading.Lock()


class Job:
    MAX = 2_000_000

    def __init__(self, command, cwd, logfile=None, on_done=None):
        self.id = secrets.token_hex(6)
        self.command = command
        self.out = ""
        self.done = False
        self.rc = None
        self.logfile = logfile
        self.on_done = on_done
        self.lock = threading.Lock()
        self.proc = subprocess.Popen(
            command, shell=True, cwd=cwd, env=child_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            bufsize=0, creationflags=NOWIN, start_new_session=not IS_WIN)
        with JOBS_LOCK:
            JOBS[self.id] = self
            finished = [k for k, j in JOBS.items() if j.done]
            for k in finished[:-20]:
                JOBS.pop(k, None)
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        lf = open(self.logfile, "w", encoding="utf-8") if self.logfile else None
        try:
            while True:
                chunk = self.proc.stdout.read(4096)
                if not chunk:
                    break
                text = dec.decode(chunk)
                with self.lock:
                    if len(self.out) < self.MAX:
                        self.out += text
                if lf:
                    lf.write(text)
                    lf.flush()
        finally:
            self.rc = self.proc.wait()
            if lf:
                lf.close()
            self.done = True
            if self.on_done:
                try:
                    self.on_done(self.rc)
                except Exception:
                    pass

    def read(self, since):
        with self.lock:
            return self.out[since:], len(self.out)

    def send(self, text):
        try:
            self.proc.stdin.write(text.encode("utf-8"))
            self.proc.stdin.flush()
        except Exception as e:
            raise ValueError("cannot write to process: %s" % e)


# --------------------------------------------------------------- web apps
APP_PROCS = {}  # id -> (Popen, logfile handle)


def pick_port():
    used = {r["port"] for r in q("select port from webapps")}
    for p in range(int(CFG["app_port_start"]), int(CFG["app_port_end"]) + 1):
        if p not in used and port_free(p):
            return p
    raise RuntimeError("no free port left in the app port range")


def app_running(i):
    t = APP_PROCS.get(i)
    return bool(t and t[0].poll() is None)


def app_start(i):
    a = q("select * from webapps where id=?", (i,), one=True)
    if not a:
        raise ValueError("unknown web app")
    if app_running(i):
        return
    folder = safe(a["folder"])
    if not os.path.isdir(folder):
        raise ValueError("folder not found: %s" % a["folder"])
    if not port_free(a["port"]):
        raise ValueError("port %s is already in use" % a["port"])
    log = open(os.path.join(LOGS, "app_%s.log" % i), "ab")
    log.write(("\n--- start %s ---\n" % datetime.now().isoformat(timespec="seconds")).encode())
    log.flush()
    p = subprocess.Popen(
        [sys.executable, os.path.join(BASE, "runner.py"), folder, a["entry"], str(a["port"])],
        cwd=folder, env=child_env(), stdout=log, stderr=subprocess.STDOUT,
        creationflags=NOWIN, start_new_session=not IS_WIN)
    APP_PROCS[i] = (p, log)
    time.sleep(0.8)
    if p.poll() is not None:
        raise ValueError("app exited right away - check its log")


def app_stop(i):
    t = APP_PROCS.pop(i, None)
    if t:
        kill_tree(t[0])
        try:
            t[1].close()
        except Exception:
            pass


def tail(path, n=20000):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read().decode("utf-8", "replace")
    except FileNotFoundError:
        return ""


# ------------------------------------------------------------------ tasks
RUNNING_TASKS = set()


def run_task(tid):
    t = q("select * from tasks where id=?", (tid,), one=True)
    if not t:
        raise ValueError("unknown task")
    if tid in RUNNING_TASKS:
        raise ValueError("task is already running")
    cwd = safe(t["cwd"])
    if not os.path.isdir(cwd):
        raise ValueError("task folder not found")
    RUNNING_TASKS.add(tid)
    q("update tasks set last_run=?, last_status='running' where id=?",
      (datetime.now().isoformat(timespec="seconds"), tid))

    def done(rc):
        RUNNING_TASKS.discard(tid)
        q("update tasks set last_status=? where id=?", ("ok" if rc == 0 else "exit %s" % rc, tid))

    try:
        Job(t["command"], cwd, logfile=os.path.join(LOGS, "task_%s.log" % tid), on_done=done)
    except Exception:
        RUNNING_TASKS.discard(tid)
        raise


def task_due(t, now):
    last = datetime.fromisoformat(t["last_run"]) if t["last_run"] else None
    if t["kind"] == "interval":
        mins = max(1, int(t["value"] or 60))
        return last is None or (now - last).total_seconds() >= mins * 60
    if t["kind"] == "daily":
        hh, mm = [int(x) for x in (t["value"] or "00:00").split(":")]
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return now >= target and (last is None or last < target)
    return False


def scheduler_loop():
    while True:
        time.sleep(15)
        try:
            now = datetime.now()
            for t in q("select * from tasks where enabled=1"):
                if t["id"] not in RUNNING_TASKS and task_due(t, now):
                    try:
                        run_task(t["id"])
                    except Exception as e:
                        q("update tasks set last_status=? where id=?", ("error: %s" % e, t["id"]))
        except Exception:
            pass


# --------------------------------------------------------------- services
SVC_PROCS = {}


def svc_defs():
    xm = os.path.join(TOOLS_ROOT, "xampp", "mysql", "bin")
    return {
        "mysql": {"label": "MySQL (XAMPP portable)", "port": 3306,
                  "exe": os.path.join(xm, "mysqld.exe"),
                  "args": ["--defaults-file=" + os.path.join(xm, "my.ini"), "--standalone"],
                  "cwd": xm},
        "ollama": {"label": "Ollama (managed by the Ollama app)", "port": 11434, "exe": None},
    }


def svc_list():
    out = []
    for k, d in svc_defs().items():
        running = not port_free(d["port"])
        out.append({"name": k, "label": d["label"], "port": d["port"], "running": running,
                    "controllable": bool(d["exe"] and os.path.isfile(d["exe"])),
                    "started_here": k in SVC_PROCS and SVC_PROCS[k].poll() is None})
    return out


def svc_start(name):
    d = svc_defs().get(name)
    if not d or not d["exe"]:
        raise ValueError("this service cannot be started from here")
    if not os.path.isfile(d["exe"]):
        raise ValueError("executable not found: %s" % d["exe"])
    if not port_free(d["port"]):
        raise ValueError("port %s is already in use (already running?)" % d["port"])
    SVC_PROCS[name] = subprocess.Popen(
        [d["exe"]] + d["args"], cwd=d["cwd"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=NOWIN, start_new_session=not IS_WIN)


def svc_stop(name):
    p = SVC_PROCS.pop(name, None)
    if not p:
        raise ValueError("only services started from this panel can be stopped here")
    kill_tree(p)


# -------------------------------------------------------------------- info
def info():
    tools = []
    for label, cands in (
        ("ffmpeg", [("ffmpeg", "bin", "ffmpeg.exe"), ("ffmpeg", "ffmpeg.exe")]),
        ("ffprobe", [("ffmpeg", "bin", "ffprobe.exe"), ("ffmpeg", "ffprobe.exe")]),
        ("ollama", [("ollama", "ollama.exe")]),
        ("whisper folder", [("whisper",)]),
        ("XAMPP MySQL", [("xampp", "mysql", "bin", "mysqld.exe")]),
    ):
        found = ""
        for c in cands:
            p = os.path.join(TOOLS_ROOT, *c)
            if os.path.exists(p):
                found = p
                break
        tools.append({"name": label, "found": bool(found), "path": found})
    apps = q("select id from webapps")
    return {
        "python": sys.version.split()[0] + " (sqlite %s)" % sqlite3.sqlite_version,
        "python_path": sys.executable,
        "workspace": WORK,
        "tools_root": TOOLS_ROOT,
        "apps_total": len(apps),
        "apps_running": sum(1 for a in apps if app_running(a["id"])),
        "tasks_enabled": len(q("select id from tasks where enabled=1")),
        "tools": tools,
    }


# ------------------------------------------------------------------ handler
class Handler(BaseHTTPRequestHandler):
    server_version = "LocalAnywhere/1.0"

    def log_message(self, *a):
        pass

    # helpers
    def send_json(self, obj, code=200, headers=None):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def err(self, code, msg):
        self.send_json({"error": msg}, code)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        return json.loads(raw.decode("utf-8")) if raw else {}

    def token(self):
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return c["la_session"].value if "la_session" in c else None

    def authed(self):
        return valid_session(self.token())

    def origin_ok(self):
        o = self.headers.get("Origin")
        return (not o) or urlparse(o).netloc == self.headers.get("Host")

    def session_headers(self, tok):
        return {"Set-Cookie": "la_session=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=604800" % tok}

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def static(self, path):
        if path in ("/", "/index.html"):
            with open(os.path.join(STATIC, "index.html"), "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.err(404, "not found")

    # router
    def route(self, method):
        u = urlparse(self.path)
        path = u.path
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if not path.startswith("/api/"):
                return self.static(path)
            if method == "POST" and not self.origin_ok():
                return self.err(403, "bad origin")

            if path == "/api/status":
                return self.send_json({"configured": bool(get_setting("pw")), "authed": self.authed()})
            if path == "/api/setup" and method == "POST":
                if get_setting("pw"):
                    return self.err(400, "already configured")
                pw = str(self.body().get("password", ""))
                if len(pw) < 4:
                    return self.err(400, "password must be at least 4 characters")
                set_setting("pw", hash_pw(pw))
                return self.send_json({"ok": True}, headers=self.session_headers(new_session()))
            if path == "/api/login" and method == "POST":
                pw = str(self.body().get("password", ""))
                stored = get_setting("pw")
                if stored and check_pw(pw, stored):
                    return self.send_json({"ok": True}, headers=self.session_headers(new_session()))
                time.sleep(1)
                return self.err(401, "wrong password")

            if not self.authed():
                return self.err(401, "login required")

            if path == "/api/logout" and method == "POST":
                q("delete from sessions where token=?", (self.token(),))
                return self.send_json({"ok": True})
            if path == "/api/info":
                return self.send_json(info())

            # ---- files
            if path == "/api/files":
                d = safe(qs.get("path", ""))
                entries = []
                for name in os.listdir(d):
                    fp = os.path.join(d, name)
                    st = os.stat(fp)
                    entries.append({"name": name, "dir": os.path.isdir(fp), "size": st.st_size,
                                    "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")})
                entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
                return self.send_json({"entries": entries})
            if path == "/api/file" and method == "GET":
                fp = safe(qs.get("path", ""))
                if os.path.getsize(fp) > 2_000_000:
                    raise ValueError("file is larger than 2 MB - download it instead")
                with open(fp, "rb") as f:
                    raw = f.read()
                if b"\x00" in raw:
                    raise ValueError("binary file - download it instead")
                return self.send_json({"content": raw.decode("utf-8", "replace")})
            if path == "/api/file" and method == "POST":
                b = self.body()
                fp = safe(b["path"])
                os.makedirs(os.path.dirname(fp), exist_ok=True)
                with open(fp, "w", encoding="utf-8", newline="") as f:
                    f.write(b.get("content", ""))
                return self.send_json({"ok": True})
            if path == "/api/mkdir" and method == "POST":
                os.makedirs(safe(self.body()["path"]), exist_ok=True)
                return self.send_json({"ok": True})
            if path == "/api/delete" and method == "POST":
                import shutil
                fp = safe(self.body()["path"])
                if fp == WORK:
                    raise ValueError("cannot delete the workspace root")
                shutil.rmtree(fp) if os.path.isdir(fp) else os.remove(fp)
                return self.send_json({"ok": True})
            if path == "/api/rename" and method == "POST":
                b = self.body()
                os.replace(safe(b["path"]), safe(b["new"]))
                return self.send_json({"ok": True})
            if path == "/api/upload" and method == "POST":
                d = safe(qs.get("path", ""))
                name = os.path.basename(qs.get("name", "").replace("\\", "/"))
                if not name:
                    raise ValueError("missing file name")
                n = int(self.headers.get("Content-Length") or 0)
                with open(os.path.join(d, name), "wb") as f:
                    left = n
                    while left > 0:
                        chunk = self.rfile.read(min(1 << 20, left))
                        if not chunk:
                            break
                        f.write(chunk)
                        left -= len(chunk)
                return self.send_json({"ok": True})
            if path == "/api/download":
                fp = safe(qs.get("path", ""))
                size = os.path.getsize(fp)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", 'attachment; filename="%s"' % os.path.basename(fp).replace('"', ""))
                self.end_headers()
                with open(fp, "rb") as f:
                    while True:
                        chunk = f.read(1 << 20)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                return
            if path == "/api/dbfiles":
                found = []
                for root, dirs, files in os.walk(WORK):
                    dirs[:] = [x for x in dirs if x not in ("__pycache__", ".git", "node_modules")]
                    for fn in files:
                        if fn.lower().endswith((".db", ".sqlite", ".sqlite3")):
                            found.append(os.path.relpath(os.path.join(root, fn), WORK).replace("\\", "/"))
                return self.send_json({"files": sorted(found)})

            # ---- sql
            if path == "/api/sql" and method == "POST":
                b = self.body()
                fp = safe(b["db"])
                con = sqlite3.connect(fp)
                try:
                    cur = con.execute(b["sql"])
                    cols = [c[0] for c in cur.description] if cur.description else []
                    rows = cur.fetchmany(500) if cols else []
                    con.commit()
                    rows = [[(v if isinstance(v, (int, float, str, type(None))) else repr(v)) for v in r] for r in rows]
                    return self.send_json({"columns": cols, "rows": rows, "changed": cur.rowcount})
                finally:
                    con.close()

            # ---- console jobs
            if path == "/api/run" and method == "POST":
                b = self.body()
                cmd = str(b.get("command", "")).strip()
                if not cmd:
                    raise ValueError("empty command")
                cwd = safe(b.get("cwd", ""))
                if not os.path.isdir(cwd):
                    raise ValueError("folder not found")
                return self.send_json({"id": Job(cmd, cwd).id})
            if path == "/api/job":
                j = JOBS.get(qs.get("id", ""))
                if not j:
                    raise ValueError("unknown job")
                out, nxt = j.read(int(qs.get("since", 0)))
                return self.send_json({"output": out, "next": nxt, "done": j.done, "rc": j.rc})
            if path == "/api/job/input" and method == "POST":
                b = self.body()
                j = JOBS.get(b.get("id", ""))
                if not j or j.done:
                    raise ValueError("job is not running")
                j.send(str(b.get("text", "")) + "\n")
                return self.send_json({"ok": True})
            if path == "/api/job/kill" and method == "POST":
                j = JOBS.get(self.body().get("id", ""))
                if j:
                    kill_tree(j.proc)
                return self.send_json({"ok": True})

            # ---- web apps
            if path == "/api/webapps" and method == "GET":
                rows = q("select * from webapps order by id")
                return self.send_json({"apps": [dict(r, running=app_running(r["id"]),
                                                      url="http://127.0.0.1:%s/" % r["port"]) for r in rows]})
            if path == "/api/webapps" and method == "POST":
                b = self.body()
                name = str(b.get("name", "")).strip() or "my-app"
                folder = str(b.get("folder", "")).strip().strip("/")
                entry = str(b.get("entry", "")).strip() or "app:application"
                if not re.match(r"^[A-Za-z_][\w.]*(:[A-Za-z_]\w*)?$", entry):
                    raise ValueError("entry must look like module:object, e.g. app:application")
                if not os.path.isdir(safe(folder)):
                    raise ValueError("folder not found in workspace: %s" % folder)
                i = q("insert into webapps(name,folder,entry,port,autostart) values(?,?,?,?,?)",
                      (name, folder, entry, pick_port(), 1 if b.get("autostart") else 0))
                return self.send_json({"ok": True, "id": i})
            m = re.match(r"^/api/webapps/(\d+)/(start|stop|delete|log)$", path)
            if m:
                i, act = int(m.group(1)), m.group(2)
                if act == "start":
                    app_start(i)
                elif act == "stop":
                    app_stop(i)
                elif act == "delete":
                    app_stop(i)
                    q("delete from webapps where id=?", (i,))
                elif act == "log":
                    return self.send_json({"log": tail(os.path.join(LOGS, "app_%s.log" % i))})
                return self.send_json({"ok": True})

            # ---- tasks
            if path == "/api/tasks" and method == "GET":
                rows = q("select * from tasks order by id")
                return self.send_json({"tasks": [dict(r, running=r["id"] in RUNNING_TASKS) for r in rows]})
            if path == "/api/tasks" and method == "POST":
                b = self.body()
                kind = b.get("kind", "interval")
                value = str(b.get("value", "")).strip()
                if kind == "interval":
                    if not value.isdigit() or int(value) < 1:
                        raise ValueError("interval must be a number of minutes")
                elif kind == "daily":
                    if not re.match(r"^\d{1,2}:\d{2}$", value):
                        raise ValueError("daily time must look like 03:30")
                else:
                    raise ValueError("bad schedule type")
                if not str(b.get("command", "")).strip():
                    raise ValueError("command is required")
                if not os.path.isdir(safe(b.get("cwd", ""))):
                    raise ValueError("folder not found in workspace")
                i = q("insert into tasks(name,command,cwd,kind,value,enabled,last_run,last_status) values(?,?,?,?,?,1,?,?)",
                      (str(b.get("name", "")).strip() or "task", b["command"], str(b.get("cwd", "")).strip("/"),
                       kind, value, datetime.now().isoformat(timespec="seconds"), "scheduled"))
                return self.send_json({"ok": True, "id": i})
            m = re.match(r"^/api/tasks/(\d+)/(run|delete|toggle|log)$", path)
            if m:
                i, act = int(m.group(1)), m.group(2)
                if act == "run":
                    run_task(i)
                elif act == "delete":
                    q("delete from tasks where id=?", (i,))
                elif act == "toggle":
                    q("update tasks set enabled=1-enabled where id=?", (i,))
                elif act == "log":
                    return self.send_json({"log": tail(os.path.join(LOGS, "task_%s.log" % i))})
                return self.send_json({"ok": True})

            # ---- services
            if path == "/api/services":
                return self.send_json({"services": svc_list()})
            m = re.match(r"^/api/services/(\w+)/(start|stop)$", path)
            if m and method == "POST":
                (svc_start if m.group(2) == "start" else svc_stop)(m.group(1))
                time.sleep(1.0)
                return self.send_json({"ok": True})

            return self.err(404, "unknown endpoint")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (ValueError, KeyError, OSError, RuntimeError, sqlite3.Error, json.JSONDecodeError) as e:
            try:
                self.err(400, str(e))
            except Exception:
                pass
        except Exception as e:  # noqa
            try:
                self.err(500, repr(e))
            except Exception:
                pass


# --------------------------------------------------------------------- main
def seed():
    sample = os.path.join(WORK, "hello_app")
    if os.path.isdir(sample) and not q("select id from webapps"):
        q("insert into webapps(name,folder,entry,port,autostart) values(?,?,?,?,0)",
          ("hello_app (sample)", "hello_app", "app:application", pick_port()))


def shutdown():
    for i in list(APP_PROCS):
        app_stop(i)
    for p in list(SVC_PROCS.values()):
        pass  # services started here keep running on purpose (e.g. MySQL)


def main():
    init_db()
    seed()
    for a in q("select id from webapps where autostart=1"):
        try:
            app_start(a["id"])
        except Exception as e:
            print("autostart failed for app %s: %s" % (a["id"], e))
    threading.Thread(target=scheduler_loop, daemon=True).start()
    srv = ThreadingHTTPServer((CFG["host"], int(CFG["port"])), Handler)
    srv.daemon_threads = True
    print("=" * 60)
    print(" LocalAnywhere is running")
    print(" Open:       http://%s:%s/" % (CFG["host"], CFG["port"]))
    print(" Python:     %s" % sys.executable)
    print(" Workspace:  %s" % WORK)
    print(" Stop with Ctrl+C")
    print("=" * 60)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutdown()


if __name__ == "__main__":
    main()

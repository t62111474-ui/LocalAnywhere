import os
import sqlite3
from datetime import datetime

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hello.db")


def application(environ, start_response):
    con = sqlite3.connect(DB)
    con.execute("create table if not exists hits(t text)")
    con.execute("insert into hits values(?)", (datetime.now().isoformat(timespec="seconds"),))
    con.commit()
    n = con.execute("select count(*) from hits").fetchone()[0]
    con.close()
    body = (
        "<!doctype html><meta charset=utf-8><title>Hello</title>"
        "<body style='font-family:sans-serif;max-width:560px;margin:60px auto'>"
        "<h1>Hello from LocalAnywhere</h1>"
        "<p>This is a plain WSGI app running on your own PC.</p>"
        "<p>Page visits so far: <b>%d</b></p>"
        "<p>Edit <code>workspace/hello_app/app.py</code>, then Stop and Start the app to see changes.</p>"
        "</body>" % n
    ).encode("utf-8")
    start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                              ("Content-Length", str(len(body)))])
    return [body]

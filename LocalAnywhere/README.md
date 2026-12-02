# LocalAnywhere

A small, local, PythonAnywhere-style platform for your own PC. It uses only the
Python standard library, so it runs on your portable Python with no pip installs.

## Start (Windows)

1. Copy this whole `LocalAnywhere` folder into `E:\ST_PORTABLE_TOOLS\`
   (so it sits next to `ffmpeg`, `ollama`, `xampp`, `python`).
2. Double-click `run.bat`. It uses `python\PythonPortable\python.exe` (Python 3.11.8).
3. Open http://127.0.0.1:8765/ and choose a password on first run.

## What is inside

| Tab | What it does |
|-----|--------------|
| Dashboard | Python version, workspace path, which portable tools were found |
| Files | Browse, create, edit, upload, download, rename, delete inside `workspace/` |
| Console | Run any command or `python script.py` with live output; send input to it |
| Web apps | Register a folder with a WSGI app, start/stop it on its own port (8100-8199) |
| Tasks | Run a command every N minutes or daily at HH:MM |
| Database | Run SQL against any `.db` file in the workspace |
| Services | Start/stop portable XAMPP MySQL (port 3306); Ollama is shown as status only |

Every command and web app gets the portable Python, `ffmpeg`, `ffmpeg\bin` and
`ollama` folders added to PATH automatically.

## Hosting your own web project

1. Put your project in `workspace/myproject/` (Files tab).
2. Web apps tab, Add: folder `myproject`, entry `app:application` (plain WSGI)
   or `app:app` for Flask.
3. Press start, then open.

Flask / Django etc. are not installed yet. In the Console tab run
`pip install flask` (your PC needs internet for that).

## Notes

- Binds to 127.0.0.1 only, so it is reachable only from this PC. Change `host`
  in `data/config.json` only if you understand the risk: the Console tab can run
  any command.
- Ports used: 8765 (dashboard), 8100-8199 (apps). Both were free in your audit.
- Data (password hash, apps, tasks, logs) lives in `data/`. Delete
  `data/localanywhere.db` to reset everything.
- `workspace/hello_app` and `workspace/scripts/hello.py` are samples.

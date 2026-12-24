# DupMusic

Windows desktop tool (Python + tkinter) that finds duplicate music files. Reply in Thai.

- `app.py`: user interface. `engine.py`: scanning and matching.
- Run: `DupMusic.bat` (needs Python 3.11+ and numpy 2+).
- There is no test suite. Check changes at least with `python -m py_compile app.py engine.py`.

## Git

When a task is finished and its checks pass, commit with a clear message and push to `origin`.
Do not push unfinished or broken work. Never commit secrets, `cache.db` or logs, and never force-push.

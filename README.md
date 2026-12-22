# SDC Time Tracker — hosted demo

This branch is a **hosted preview** of the SDC Time Tracker. It uses fictional staff only, starts every demo account on PIN `1234`, then asks each person to choose a new PIN, and never sends email.

Do not merge this branch into `main`. The production roster and SMTP settings stay on `main`.

## Demo accounts

| Name | Role | PIN |
|------|------|-----|
| Alex Harper | Manager | `1234` |
| Samira Quinn | Supervisor | `1234` |
| Jordan Hale | Employee | `1234` |
| Casey Nguyen | Employee | `1234` |
| Riley Okonkwo | Employee | `1234` |
| Morgan Ellis | Employee | `1234` |

The first sign-in uses `1234`. After that, each person must set a new 4-digit PIN before using the rest of the app.

## What this demo changes

- Dummy roster in `app/live_roster.py`. Real staff names from the production roster are not seeded or shown.
- SMTP and IMAP are hard-off. Check-in, reports, team email, and inbox actions skip sending and show a short notice instead of failing.
- HTTP only. The process binds `0.0.0.0` and reads `PORT` (default `8888`).
- First boot creates SQLite (`sdc_time.db`) and seeds the dummy roster automatically.

## Run locally

```bash
pip install -r requirements.txt
python run.py --no-ssl
```

App: [http://localhost:8888](http://localhost:8888)

Health check: [http://localhost:8888/health](http://localhost:8888/health)

## Grok Build hosting

Publish from the **workspace root**. The app is a standard FastAPI service:

- Install: `pip install -r requirements.txt` (or `uv sync`)
- Start: `python run.py --no-ssl` or `python main.py` or `uvicorn main:app --host 0.0.0.0 --port $PORT`
- `Procfile` and `runtime.txt` are included for platforms that read them

SQLite lives on the app filesystem. Punches persist across process restarts on the same disk, but a fresh hosted deploy or wiped filesystem recreates an empty database and reseeds the dummy accounts.

## Typical demo flow

1. Open the login page and pick **Jordan Hale**, PIN `1234`, then set a new PIN
2. Check in, then check out from the dashboard
3. Request leave
4. Sign in as **Alex Harper** to open Admin, timesheet, leave approvals, and Reports
5. Email buttons stay on the page and report that mail is disabled

## License

MIT — see `LICENSE`.

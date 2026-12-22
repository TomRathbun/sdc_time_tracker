"""Grok Build / uvicorn entrypoint.

Hosting can start the app as:
  python main.py
  uvicorn main:app --host 0.0.0.0 --port $PORT
"""

from app.main import app

__all__ = ["app"]


if __name__ == "__main__":
    from run import main
    main()

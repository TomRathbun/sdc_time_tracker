"""Grok Build / uvicorn entrypoint.

Hosting can start the app as:
  python main.py
  uvicorn main:app --host 0.0.0.0 --port $PORT
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.main import app

__all__ = ["app"]


if __name__ == "__main__":
    from run import main
    main()

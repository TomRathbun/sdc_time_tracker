"""Entry point — HTTP server for local runs and Grok Build hosting.

  python run.py
  python run.py --no-ssl
  PORT=8080 python run.py

The hosted demo always speaks HTTP. TLS is left to the platform proxy.
"""

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> None:
    parser = argparse.ArgumentParser(description="SDC Time Tracker server")
    parser.add_argument(
        "--ssl", dest="ssl", action="store_true", default=False,
        help="Force HTTPS (requires certs in certs/). Off by default for hosting.",
    )
    parser.add_argument(
        "--no-ssl", dest="ssl", action="store_false",
        help="Force HTTP (no SSL). This is the default.",
    )
    parser.add_argument(
        "--reload", dest="reload", action="store_true", default=False,
        help="Reload on code changes (local development only).",
    )
    args = parser.parse_args()

    from app.config import HOST, PORT

    host = os.environ.get("HOST", HOST)
    port = int(os.environ.get("PORT", str(PORT)))

    kwargs = {
        "app": "app.main:app",
        "host": host,
        "port": port,
        "reload": args.reload,
        "proxy_headers": True,
        "forwarded_allow_ips": "*",
    }

    if args.ssl:
        ssl_keyfile = str(ROOT / "certs" / "key.pem")
        ssl_certfile = str(ROOT / "certs" / "cert.pem")
        if not (os.path.exists(ssl_certfile) and os.path.exists(ssl_keyfile)):
            print("SSL requested but certs not found.")
            print("Run 'python gen_cert.py' to generate them.")
            raise SystemExit(1)
        kwargs["ssl_keyfile"] = ssl_keyfile
        kwargs["ssl_certfile"] = ssl_certfile
        print(f"Starting HTTPS server on https://{host}:{port}")
    else:
        print(f"Starting HTTP server on http://{host}:{port}")

    import uvicorn
    uvicorn.run(**kwargs)


if __name__ == "__main__":
    main()

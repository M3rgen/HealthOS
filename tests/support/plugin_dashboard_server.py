"""Serve the built dashboard with its normal headers and WebSocket for the fixture browser."""

import socket
import sys
from pathlib import Path

import uvicorn

from app.main import create_app

if __name__ == "__main__":
    static = Path(sys.argv[1]).resolve(strict=True)
    if not (static / "index.html").is_file():
        raise SystemExit("build the frontend before the dashboard policy check")
    with socket.create_server(("127.0.0.1", 0)) as listener:
        print(listener.getsockname()[1], flush=True)
        uvicorn.run(
            create_app(static_root=static),
            fd=listener.fileno(),
            lifespan="off",
            log_level="error",
            access_log=False,
        )

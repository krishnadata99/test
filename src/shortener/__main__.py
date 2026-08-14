"""Run the service: ``python -m shortener``."""

from __future__ import annotations

import os

import uvicorn

from .app import create_app
from .config import Settings


def main() -> None:
    settings = Settings.from_env()
    uvicorn.run(
        create_app(settings),
        host=os.environ.get("SHORTENER_HOST", "127.0.0.1"),
        port=int(os.environ.get("SHORTENER_PORT", "8000")),
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()

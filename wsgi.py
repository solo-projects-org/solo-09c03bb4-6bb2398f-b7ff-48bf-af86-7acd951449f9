"""Gunicorn / `python wsgi.py` entry point.

Docker Compose runs:  gunicorn -b 0.0.0.0:8000 wsgi:app
Local development:    PYTHONPATH=. python wsgi.py
"""
from __future__ import annotations

import os

from app import create_app

app = create_app()


if __name__ == "__main__":
    app.run(
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
        debug=os.environ.get("FLASK_DEBUG", "0") == "1",
    )

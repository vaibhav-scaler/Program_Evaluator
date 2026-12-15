"""Vercel entry point: exposes the FastAPI app as `app`. Locally, run_app.py is still the launcher."""
from src.server import app  # noqa: F401

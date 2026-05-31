"""Ollive.ai AI Assistant Evaluation Platform — Application Entry Point.

Launch with:
    python app.py

Environment variables are loaded from .env if present.
"""

from __future__ import annotations

import logging
import os
import sys

from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(name)-20s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("ollive")


def main() -> None:
    """Initialise and launch the Gradio application."""
    # Ensure data directory exists
    data_dir = os.environ.get("DATA_DIR", "data")
    os.makedirs(data_dir, exist_ok=True)

    logger.info("Starting Ollive.ai AI Assistant Evaluation Platform")
    logger.info("Data directory: %s", os.path.abspath(data_dir))

    # Import and create the UI (imports trigger model loading for OSS)
    from app.ui import create_ui

    app, theme, css = create_ui()

    # Launch
    host = os.environ.get("SERVER_HOST", "127.0.0.1")
    port = int(os.environ.get("SERVER_PORT", "7860"))

    # Pre-initialise the OSS backend to trigger Ollama setup during server boot
    # rather than waiting for the first user query, reducing initial latency.
    try:
        from app.ui import _get_or_create_runner
        logger.info("Pre-initialising OSS model backend (Ollama setup)...")
        _get_or_create_runner("oss")
    except Exception as exc:
        logger.warning("Failed to pre-initialise OSS model backend: %s", exc)

    logger.info("Launching Gradio on %s:%d", host, port)
    
    # Optional basic authentication
    auth = None
    app_user = os.environ.get("APP_USERNAME")
    app_pass = os.environ.get("APP_PASSWORD")
    if app_user and app_pass:
        auth = (app_user, app_pass)
        logger.info("Basic authentication enabled.")

    app.launch(
        server_name=host,
        server_port=port,
        share=False,
        show_error=True,
        theme=theme,
        css=css,
        auth=auth,
    )


if __name__ == "__main__":
    main()

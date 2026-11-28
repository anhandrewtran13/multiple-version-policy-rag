"""Serve the Change Tracker UI and unified Ask API (FastAPI).

Prefer this entry point for the browser app. Same process also exposes
``/v1/ask``, ``/v1/search``, and ``/health`` used by the HTTP API.
"""

from document_rag.api import main as api_main


def main():
    # Keep the familiar Change Tracker port unless PORT is already set.
    api_main(default_port=8765)


if __name__ == "__main__":
    main()

"""Worker entry point; the dashboard is served separately by Gunicorn."""

from bot.runtime import main

if __name__ == "__main__":
    raise SystemExit(main())

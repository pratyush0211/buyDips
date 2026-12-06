"""Production entry point: `gunicorn wsgi:app`."""
import logging
import threading

from buydips.web import create_app

app = create_app()


def _warm() -> None:
    """Load the big price tables once, in the background, as the server starts: the first visitor after a sleep then does not wait for them (a few seconds)."""
    try:
        from buydips import fundstats, tracker
        tracker.load()
        fundstats.load()
    except Exception as exc:  # noqa: BLE001  (a warm-up only: the first request will load them as before)
        logging.getLogger("buydips").warning("warm-up skipped: %s", exc)


threading.Thread(target=_warm, daemon=True, name="warm-up").start()

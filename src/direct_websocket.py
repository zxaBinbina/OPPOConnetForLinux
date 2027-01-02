"""Single-endpoint WebSockets for the remote receiver and Next pairing."""
import logging
from pathlib import Path
import sys


def direct_connection(url, **options):
    # Keep the dependency optional on desktops that don't use these services.
    vendor = str(Path(__file__).resolve().parents[1] / "work/remote-python")
    if vendor not in sys.path:
        sys.path.insert(0, vendor)
    from websockets.asyncio.client import connect

    class Direct(connect):
        # The URL and the headers may both contain account material. Never
        # follow an HTTP redirect, even to another path on the same origin.
        def process_redirect(self, exc):
            return exc

    log = logging.Logger("oppo-direct", level=logging.CRITICAL + 1)
    log.disabled = True
    options.update(proxy=None, logger=log)
    return Direct(url, **options)

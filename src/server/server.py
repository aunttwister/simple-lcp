"""Server factory — creates and configures the ThreadingHTTPServer."""

from http.server import ThreadingHTTPServer

from ..api.logging_config import get_logger
from .handler import LCPHandler

logger = get_logger("lcp.server")


def create_server(config, engine, port=8734):
    """Create and configure the HTTP server.

    The key manager and credential store are owned by the component runtime
    (Phase D): ``main.py`` builds the runtime before calling this, so the
    handler's ``get_*()`` facades resolve the runtime-owned instances. No
    legacy force-init here.
    """

    class ConfiguredHandler(LCPHandler):
        pass

    ConfiguredHandler.config = config
    ConfiguredHandler.engine = engine

    # Two ``ThreadingHTTPServer`` defaults cost this app real time and both must
    # be set on the CLASS before ``__init__`` runs (it binds and listens there):
    #
    # * ``request_queue_size`` is 5, so a page that fires ~15 parallel fetches
    #   overflows the accept backlog and the browser retries the dropped SYNs;
    # * ``daemon_threads`` is False, so a shutdown waits on every in-flight
    #   long-poll instead of letting them be reaped.
    #
    # Set through the module-level name so the boot tests' patch of
    # ``ThreadingHTTPServer`` still intercepts construction.
    server_cls = ThreadingHTTPServer
    server_cls.daemon_threads = True
    server_cls.request_queue_size = 128

    server = server_cls(("0.0.0.0", port), ConfiguredHandler)
    logger.info("server_created", port=port, profiles=list(config.profiles.keys()))
    return server

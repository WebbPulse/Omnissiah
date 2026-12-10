"""Bind `omnissiah ui` to a loopback address and serve the application with uvicorn."""

import asyncio
import socket
from typing import Final

import uvicorn
from fastapi import FastAPI

from omnissiah.local.http.security import SESSION_PATH, SESSION_QUERY

LOOPBACK_HOSTS: Final = ("127.0.0.1", "::1")


class NotLoopbackError(ValueError):
    """A host other than a loopback address was asked for."""

    def __init__(self, host: str) -> None:
        """Create the error.

        Args:
            host: The host asked for.
        """
        super().__init__(f"omnissiah ui binds only {' or '.join(LOOPBACK_HOSTS)}, not {host}")


def bind_loopback(host: str, port: int) -> socket.socket:
    """Bind a listening socket on a loopback address.

    Args:
        host: `127.0.0.1` or `::1`.
        port: The port, or 0 for any free one.

    Returns:
        The bound socket.

    Raises:
        NotLoopbackError: If `host` is not a loopback address.
        OSError: If the port cannot be bound.
    """
    if host not in LOOPBACK_HOSTS:
        raise NotLoopbackError(host)
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    return sock


def session_url(host: str, port: int, token: str) -> str:
    """Build the URL that starts a session in the browser.

    Args:
        host: The loopback address the server listens on.
        port: The port it listens on.
        token: The session token.

    Returns:
        The URL, carrying the token as a query parameter.
    """
    netloc = f"[{host}]" if ":" in host else host
    return f"http://{netloc}:{port}{SESSION_PATH}?{SESSION_QUERY}={token}"


def serve(app: FastAPI, sock: socket.socket) -> None:
    """Serve the application on a bound socket until interrupted.

    The access log is off, so the session URL a browser requests is never logged.

    Args:
        app: The application.
        sock: The bound socket.
    """
    config = uvicorn.Config(app, access_log=False, log_level="warning", lifespan="off")
    asyncio.run(uvicorn.Server(config).serve(sockets=[sock]))

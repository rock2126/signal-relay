"""Shared HTTP client factory — cached singleton per name."""

import httpx
from typing import Optional

_clients: dict[str, httpx.AsyncClient] = {}


def get_http_client(
    name: str = "default",
    max_connections: int = 10,
    max_keepalive: int = 5,
    timeout: int = 10,
) -> httpx.AsyncClient:
    """Get or create a named HTTP client with connection pooling."""
    if name not in _clients or _clients[name].is_closed:
        _clients[name] = httpx.AsyncClient(
            limits=httpx.Limits(
                max_connections=max_connections,
                max_keepalive_connections=max_keepalive,
            ),
            timeout=timeout,
        )
    return _clients[name]


async def close_http_client(name: str = "default") -> None:
    """Close and remove a named HTTP client."""
    client = _clients.pop(name, None)
    if client and not client.is_closed:
        await client.aclose()


async def close_all_http_clients() -> None:
    """Close all cached HTTP clients."""
    for client in list(_clients.values()):
        if not client.is_closed:
            await client.aclose()
    _clients.clear()

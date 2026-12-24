"""Begrenztes Einlesen von JSON-Antworten."""

from __future__ import annotations

import json
from typing import Any

from aiohttp import ClientResponse


async def async_read_json(response: ClientResponse, *, max_bytes: int) -> Any:
    """Liest eine unkomprimierte JSON-Antwort bis zur angegebenen Größe."""
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise ValueError("Komprimierte JSON-Antwort wird nicht unterstützt")

    content_length = response.content_length
    if content_length is not None and content_length > max_bytes:
        raise ValueError("JSON-Antwort ist zu groß")

    body = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        if len(body) + len(chunk) > max_bytes:
            raise ValueError("JSON-Antwort ist zu groß")
        body.extend(chunk)

    try:
        return json.loads(body)
    except RecursionError as err:
        raise ValueError("JSON-Antwort ist zu tief verschachtelt") from err

"""Begrenztes Einlesen von HTTP-Antworten."""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import Any

from aiohttp import ClientResponse


async def async_read_body(response: ClientResponse, *, max_bytes: int) -> bytearray:
    """Liest eine unkomprimierte HTTP-Antwort bis zur angegebenen Größe."""
    if response.status != HTTPStatus.OK:
        raise ValueError(f"Unerwarteter HTTP-Status {response.status}")
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise ValueError("Komprimierte HTTP-Antwort wird nicht unterstützt")

    content_length = response.content_length
    if content_length is not None and content_length > max_bytes:
        raise ValueError("HTTP-Antwort ist zu groß")

    body = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        if len(body) + len(chunk) > max_bytes:
            raise ValueError("HTTP-Antwort ist zu groß")
        body.extend(chunk)
    return body


async def async_read_json(response: ClientResponse, *, max_bytes: int) -> Any:
    """Liest und dekodiert eine begrenzte JSON-Antwort."""
    body = await async_read_body(response, max_bytes=max_bytes)
    try:
        return json.loads(body)
    except RecursionError as err:
        raise ValueError("JSON-Antwort ist zu tief verschachtelt") from err

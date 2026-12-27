"""GET /studio/catalog payload: timeframes, blocks and presets."""
from __future__ import annotations

from functools import lru_cache

from .blocks import BLOCKS, TIMEFRAMES
from .presets import presets


@lru_cache(maxsize=1)
def catalog() -> dict:
    return {"timeframes": list(TIMEFRAMES), "blocks": [b.public() for b in BLOCKS.values()],
            "presets": presets()}

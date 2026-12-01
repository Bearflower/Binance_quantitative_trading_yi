"""Process-wide exchange cooldown, keyed by actual HTTP host (never API key).

The exchange enforces IP limits across containers too; this guard deliberately
makes no claim to coordinate other processes. No exchange data is cached.
"""
import math
import re
import time
from urllib.parse import urlsplit

COOLDOWNS = {}


def remaining(url):
    return max(0.0, COOLDOWNS.get(urlsplit(url).netloc, 0.0) - time.monotonic())


def record(url, status, headers, message):
    # Missing/malformed Retry-After must not enable immediate retries.
    seconds = 120.0 if status == 418 else 60.0
    try:
        value = float(headers.get('Retry-After', ''))
        if math.isfinite(value) and value > 0:
            seconds = max(seconds, value)
    except (ValueError, TypeError):
        pass
    banned = re.search(r'banned until (\d{13})', str(message))
    if banned:
        seconds = max(seconds, int(banned[1]) / 1000 - time.time())
    host = urlsplit(url).netloc
    COOLDOWNS[host] = max(COOLDOWNS.get(host, 0.0), time.monotonic() + seconds)
    return seconds

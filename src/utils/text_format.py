"""Shared text formatting helpers (pure, Qt-free).

Single canonical home for size formatting so UI and headless callers
share one implementation (KiB units).
"""


def format_size(size_bytes):
    if not size_bytes:
        return "0.00 B"
    try:
        bytes_val = int(size_bytes)
        if bytes_val <= 0:
            return "0.00 B"
        for unit in ["B", "KiB", "MiB", "GiB", "TiB"]:
            if bytes_val < 1024.0:
                return f"{bytes_val:.2f} {unit}"
            bytes_val /= 1024.0
        return f"{bytes_val:.2f} PiB"
    except Exception:
        return "Unknown"

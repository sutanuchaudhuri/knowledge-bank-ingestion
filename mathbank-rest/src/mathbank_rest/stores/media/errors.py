"""Domain error of the attempt-media context; both stores raise it and the router maps it to ``{"code": ...}``."""
from __future__ import annotations


class MediaError(Exception):
    def __init__(self, status: int, code: str):
        self.status_code, self.code = status, code
        super().__init__(code)

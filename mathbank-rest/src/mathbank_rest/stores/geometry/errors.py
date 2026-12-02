"""Storage failure shared by both geometry backends (re-exported from ``geometry_storage`` for existing imports)."""
from __future__ import annotations

from geometry_scene.errors import GeometryError


class GeometryStorageError(GeometryError):
    code = "GEOMETRY_STORAGE_UNAVAILABLE"
    status_code = 503

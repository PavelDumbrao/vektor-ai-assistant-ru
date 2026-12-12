"""Compatibility alias for director.schemas."""
try:  # installed profile: <plugin>/director/schemas.py
    from .director_assets.schemas import *  # noqa: F401, F403
except ImportError:  # dev tree: <module>/director/schemas.py
    from director.schemas import *  # noqa: F401, F403

"""The brain's storage layer. Use open_store(settings) everywhere."""
from .base import Store, StoreError
from .supabase import open_store

__all__ = ["Store", "StoreError", "open_store"]

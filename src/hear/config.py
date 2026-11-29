from __future__ import annotations

import importlib.resources
import logging
import sqlite3
import threading
from pathlib import Path

import yaml
from pydantic import ValidationError

from hear.db import HearDB
from hear.models.config import AppConfig

logger = logging.getLogger(__name__)


def _load_bundled_default_config() -> AppConfig:
    """Load default_config.yaml bundled inside the hear package."""
    try:
        raw = (
            importlib.resources.files("hear")
            .joinpath("default_config.yaml")
            .read_text(encoding="utf-8")
        )
        loaded = yaml.safe_load(raw)
        return AppConfig.model_validate(loaded) if isinstance(loaded, dict) else AppConfig()
    except (OSError, FileNotFoundError, yaml.YAMLError, ValidationError) as exc:
        logger.warning("Failed to load bundled default_config.yaml: %s", exc)
        return AppConfig()


class ConfigManager:
    """Read-only hot-reloading loader for config.yaml overrides with bundled package defaults."""

    def __init__(self, path: Path | None = None, store: HearDB | None = None) -> None:
        self.path = path
        self._store = store
        self._lock = threading.RLock()
        self._cache: AppConfig | None = None
        self._mtime: float = 0.0

    def _safe_mtime(self) -> float:
        if self.path is None:
            return 0.0
        try:
            return self.path.stat().st_mtime
        except OSError:
            return 0.0

    def _load_file_config(self) -> tuple[AppConfig, float]:
        if self.path is None or not self.path.exists():
            return AppConfig(), 0.0
        mtime = self.path.stat().st_mtime
        with open(self.path, encoding="utf-8") as f:
            loaded = yaml.safe_load(f)
            cfg = AppConfig.model_validate(loaded) if isinstance(loaded, dict) else AppConfig()
        return cfg, mtime

    def get_default(self) -> AppConfig:
        """Return the deploy-time server default configuration."""
        with self._lock:
            if self.path is None:
                if self._cache is None:
                    self._cache = _load_bundled_default_config()
                return self._cache

            file_mtime = self._safe_mtime()
            if file_mtime == 0.0 and not self.path.exists():
                if self._cache is None:
                    logger.warning(
                        "config.yaml not found at %s; using empty AppConfig defaults", self.path
                    )
                    self._cache = AppConfig()
                return self._cache

            try:
                if file_mtime != self._mtime or self._cache is None:
                    self._cache, self._mtime = self._load_file_config()
            except (OSError, yaml.YAMLError, ValidationError) as exc:
                logger.warning("Failed to reload config.yaml, keeping previous default: %s", exc)
                if self._cache is None:
                    self._cache = AppConfig()
            return self._cache

    def get_with_meta(self, profile_id: str | None = None) -> tuple[AppConfig, bool]:
        """Return (effective_config, has_custom_config) for an optional profile."""
        if profile_id and self._store is not None:
            try:
                custom = self._store.load_profile_config(profile_id)
                if custom is not None:
                    return custom, True
            except (ValidationError, OSError, sqlite3.Error) as exc:
                logger.warning(
                    "Failed to load custom config for profile '%s', falling back to default: %s",
                    profile_id,
                    exc,
                )
        return self.get_default(), False

    def get(self, profile_id: str | None = None) -> AppConfig:
        """Return the effective AppConfig for a profile (or server default if None)."""
        cfg, _ = self.get_with_meta(profile_id)
        return cfg

    def save_for_profile(self, profile_id: str, new_config: AppConfig) -> AppConfig:
        """Persist a custom AppConfig snapshot for an explicit profile in SQLite."""
        if self._store is None:
            raise RuntimeError("ConfigManager requires a HearDB store to save profile configs.")
        self._store.save_profile_config(profile_id, new_config)
        return new_config

    def reset_for_profile(self, profile_id: str) -> AppConfig:
        """Clear a profile's custom config so it inherits the server default again."""
        if self._store is None:
            raise RuntimeError("ConfigManager requires a HearDB store to reset profile configs.")
        self._store.reset_profile_config(profile_id)
        return self.get_default()

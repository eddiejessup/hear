from __future__ import annotations

import importlib.resources
import sqlite3
import threading
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from hear.db import HearDB
from hear.logging_utils import get_logger
from hear.models.config import AppConfig

logger = get_logger(__name__)


def _diff_config_dicts(
    default_map: dict[str, Any],
    updated_map: dict[str, Any],
) -> dict[str, Any]:
    """Return a sparse dict containing only keys in `updated_map` that differ from `default_map`."""
    diff: dict[str, Any] = {}
    for key, new_val in updated_map.items():
        def_val = default_map.get(key)
        if isinstance(def_val, dict) and isinstance(new_val, dict):
            nested = _diff_config_dicts(def_val, new_val)
            if nested:
                diff[key] = nested
        elif new_val != def_val:
            diff[key] = new_val
    return diff


def _merge_config_dicts(
    base_map: dict[str, Any],
    overrides_map: dict[str, Any],
) -> dict[str, Any]:
    """Deep-merge sparse `overrides_map` onto `base_map` without mutating either input."""
    merged = dict(base_map)
    for key, override_val in overrides_map.items():
        base_val = merged.get(key)
        if isinstance(base_val, dict) and isinstance(override_val, dict):
            merged[key] = _merge_config_dicts(base_val, override_val)
        else:
            merged[key] = override_val
    return merged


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
        logger.warning("default_config_load_failed", error=str(exc))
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
            return _load_bundled_default_config(), 0.0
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
                    logger.warning("config_file_missing", path=str(self.path))
                    self._cache = _load_bundled_default_config()
                return self._cache

            try:
                if file_mtime != self._mtime or self._cache is None:
                    self._cache, self._mtime = self._load_file_config()
            except (OSError, yaml.YAMLError, ValidationError) as exc:
                logger.warning("config_reload_failed", path=str(self.path), error=str(exc))
                if self._cache is None:
                    self._cache = _load_bundled_default_config()
            return self._cache

    def get_with_meta(self, profile_id: str | None = None) -> tuple[AppConfig, bool]:
        """Return (effective_config, has_custom_config) for an optional profile."""
        default_cfg = self.get_default()
        if profile_id and self._store is not None:
            try:
                overrides = self._store.load_profile_config_overrides(profile_id)
                if overrides:
                    merged = _merge_config_dicts(default_cfg.model_dump(), overrides)
                    return AppConfig.model_validate(merged), True
            except (ValidationError, OSError, sqlite3.Error) as exc:
                logger.warning(
                    "profile_config_load_failed",
                    profile_id=profile_id,
                    error=str(exc),
                )
        return default_cfg, False

    def get(self, profile_id: str | None = None) -> AppConfig:
        """Return the effective AppConfig for a profile (or server default if None)."""
        cfg, _ = self.get_with_meta(profile_id)
        return cfg

    def save_for_profile(self, profile_id: str, new_config: AppConfig) -> AppConfig:
        """Persist only fields differing from the server default for a profile in SQLite."""
        if self._store is None:
            raise RuntimeError("ConfigManager requires a HearDB store to save profile configs.")
        default_cfg = self.get_default()
        diff = _diff_config_dicts(default_cfg.model_dump(), new_config.model_dump())
        self._store.save_profile_config_overrides(profile_id, diff or None)
        return new_config

    def reset_for_profile(self, profile_id: str) -> AppConfig:
        """Clear a profile's custom config so it inherits the server default again."""
        if self._store is None:
            raise RuntimeError("ConfigManager requires a HearDB store to reset profile configs.")
        self._store.reset_profile_config(profile_id)
        return self.get_default()

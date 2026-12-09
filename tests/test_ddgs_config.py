"""Tests for the DDGS provider configuration (``DdgsConfig``).

Configuration sources are exercised directly (no application startup):
YAML blocks via ``raw_yaml_search`` and environment overrides via
``SCRAPER_SEARCH_DDGS_*``.
"""

import pytest

from app.core.config import Settings
from app.search.providers.ddgs.config import DdgsConfig


def _settings_with_search_block(search_block: dict | None) -> Settings:
    settings = Settings(api_key="test-key", server_api_key_required=False)
    object.__setattr__(settings, "raw_yaml_search", search_block)
    return settings


class TestDefaults:
    def test_disabled_by_default(self):
        assert DdgsConfig().enabled is False

    def test_proxy_defaults_none(self):
        assert DdgsConfig().proxy is None

    def test_defaults(self):
        config = DdgsConfig()
        assert config.timeout_seconds == 10.0
        assert config.default_region == "us-en"
        assert config.default_backend == "auto"
        assert config.max_results == 25
        assert config.verify is True
        assert config.max_concurrent_searches == 4


class TestConstruction:
    def test_full_configuration(self):
        config = DdgsConfig(
            enabled=True,
            timeout_seconds=20,
            proxy="http://proxy.example:8030",
            default_region="UK-en",
            default_backend="duckduckgo, brave",
            max_results=50,
            verify=False,
            max_concurrent_searches=8,
        )
        assert config.enabled is True
        assert config.timeout_seconds == 20
        assert config.proxy == "http://proxy.example:8030"
        assert config.default_region == "uk-en"  # lower-cased
        assert config.default_backend == "duckduckgo, brave"
        assert config.max_results == 50
        assert config.verify is False
        assert config.max_concurrent_searches == 8

    def test_invalid_region_rejected(self):
        with pytest.raises(ValueError, match="default_region"):
            DdgsConfig(default_region="english")
        with pytest.raises(ValueError, match="default_region"):
            DdgsConfig(default_region="us")

    def test_region_normalized(self):
        assert DdgsConfig(default_region="ES-es").default_region == "es-es"

    def test_timeout_bounds(self):
        with pytest.raises(ValueError):
            DdgsConfig(timeout_seconds=0)
        with pytest.raises(ValueError):
            DdgsConfig(timeout_seconds=1000)

    def test_max_results_bounds(self):
        with pytest.raises(ValueError):
            DdgsConfig(max_results=0)
        with pytest.raises(ValueError):
            DdgsConfig(max_results=101)

    def test_concurrency_bounds(self):
        with pytest.raises(ValueError):
            DdgsConfig(max_concurrent_searches=0)
        with pytest.raises(ValueError):
            DdgsConfig(max_concurrent_searches=100)

    def test_empty_backend_becomes_auto(self):
        assert DdgsConfig(default_backend="  ").default_backend == "auto"

    def test_empty_proxy_becomes_none(self):
        assert DdgsConfig(proxy="   ").proxy is None

    def test_unexpanded_env_placeholder_proxy_becomes_none(self):
        assert DdgsConfig(proxy="${SCRAPER_DDGS_PROXY}").proxy is None

    def test_extra_keys_rejected(self):
        with pytest.raises(ValueError):
            DdgsConfig(**{"unknown_key": 1})


class TestSecretHandling:
    def test_proxy_excluded_from_dump(self):
        config = DdgsConfig(enabled=True, proxy="http://user:secret@proxy.example:8030")
        assert "proxy" not in config.model_dump()

    def test_proxy_masked_in_repr(self):
        config = DdgsConfig(enabled=True, proxy="http://user:secret@proxy.example:8030")
        assert "secret" not in repr(config)
        assert "********" in repr(config)

    def test_proxy_absent_from_repr_when_unset(self):
        assert "proxy=None" in repr(DdgsConfig())


class TestFromSettings:
    def test_no_search_block_gives_defaults(self):
        config = DdgsConfig.from_settings(_settings_with_search_block(None))
        assert config.enabled is False
        assert config.default_region == "us-en"

    def test_yaml_block(self):
        settings = _settings_with_search_block(
            {
                "providers": {
                    "ddgs": {
                        "enabled": True,
                        "timeout_seconds": 20,
                        "default_region": "es-es",
                        "default_backend": "duckduckgo",
                        "max_results": 40,
                        "verify": False,
                        "max_concurrent_searches": 2,
                    }
                }
            }
        )
        config = DdgsConfig.from_settings(settings)
        assert config.enabled is True
        assert config.timeout_seconds == 20
        assert config.default_region == "es-es"
        assert config.default_backend == "duckduckgo"
        assert config.max_results == 40
        assert config.verify is False
        assert config.max_concurrent_searches == 2

    def test_env_overrides_yaml(self, monkeypatch):
        settings = _settings_with_search_block(
            {
                "providers": {
                    "ddgs": {
                        "enabled": False,
                        "default_region": "us-en",
                        "default_backend": "auto",
                    }
                }
            }
        )
        monkeypatch.setenv("SCRAPER_SEARCH_DDGS_ENABLED", "true")
        monkeypatch.setenv("SCRAPER_SEARCH_DDGS_DEFAULT_REGION", "uk-en")
        monkeypatch.setenv("SCRAPER_SEARCH_DDGS_DEFAULT_BACKEND", "brave")
        config = DdgsConfig.from_settings(settings)
        assert config.enabled is True
        assert config.default_region == "uk-en"
        assert config.default_backend == "brave"

    def test_env_proxy(self, monkeypatch):
        monkeypatch.setenv("SCRAPER_SEARCH_DDGS_ENABLED", "true")
        monkeypatch.setenv("SCRAPER_SEARCH_DDGS_PROXY", "http://user:secret@proxy.example:8030")
        config = DdgsConfig.from_settings(_settings_with_search_block(None))
        assert config.proxy == "http://user:secret@proxy.example:8030"

    def test_non_mapping_block_rejected(self):
        settings = _settings_with_search_block({"providers": {"ddgs": "nope"}})
        with pytest.raises(ValueError, match="must be a mapping"):
            DdgsConfig.from_settings(settings)

"""Validation tests for the structured-extraction request schemas (ticket #182).

Covers the "exactly one locator per field" rule for ``ExtractField``
(``selector`` / ``xpath`` / ``text_contains`` / ``text_regex``) plus the
regex / XPath length caps that guard against ReDoS and resource exhaustion.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.schemas.scrape import MAX_REGEX_LENGTH, MAX_XPATH_LENGTH, ExtractConfig, ExtractField


class TestExtractFieldLocatorValidation:
    def test_no_locator_is_rejected(self):
        with pytest.raises(ValidationError, match="Exactly one locator"):
            ExtractField.model_validate({"type": "text"})

    def test_single_css_selector_is_valid(self):
        field = ExtractField.model_validate({"selector": "p"})
        assert field.selector == "p"

    def test_single_xpath_is_valid(self):
        field = ExtractField.model_validate({"xpath": "//p[@class='x']"})
        assert field.xpath == "//p[@class='x']"

    def test_single_text_contains_is_valid(self):
        field = ExtractField.model_validate({"text_contains": "hello"})
        assert field.text_contains == "hello"

    def test_single_text_regex_is_valid(self):
        field = ExtractField.model_validate({"text_regex": r"\d+"})
        assert field.text_regex == r"\d+"

    def test_selector_plus_xpath_is_rejected(self):
        with pytest.raises(ValidationError, match="selector, xpath"):
            ExtractField.model_validate({"selector": "p", "xpath": "//p"})

    def test_selector_plus_text_contains_is_rejected(self):
        with pytest.raises(ValidationError, match="selector, text_contains"):
            ExtractField.model_validate({"selector": "p", "text_contains": "x"})

    def test_all_locators_rejected_lists_all(self):
        with pytest.raises(ValidationError) as exc_info:
            ExtractField.model_validate(
                {
                    "selector": "p",
                    "xpath": "//p",
                    "text_contains": "x",
                    "text_regex": "y",
                }
            )
        message = str(exc_info.value)
        for name in ("selector", "xpath", "text_contains", "text_regex"):
            assert name in message

    def test_regex_alone_is_not_a_locator(self):
        # ``regex`` is a post-extraction transform, not a locator; without a
        # locator field there is nothing to apply it to.
        with pytest.raises(ValidationError, match="Exactly one locator"):
            ExtractField.model_validate({"regex": r"\d+", "regex_group": 1})

    def test_regex_with_selector_is_valid(self):
        field = ExtractField.model_validate(
            {"selector": "p", "regex": r"(\w+) (\w+)", "regex_group": 1}
        )
        assert field.regex_group == 1

    def test_regex_group_without_regex_is_rejected(self):
        with pytest.raises(ValidationError, match="regex_group"):
            ExtractField.model_validate({"selector": "p", "regex_group": 1})


class TestExtractFieldLengthCaps:
    def test_oversized_text_regex_is_rejected(self):
        with pytest.raises(ValidationError):
            ExtractField.model_validate({"text_regex": "a" * (MAX_REGEX_LENGTH + 1)})

    def test_oversized_regex_is_rejected(self):
        with pytest.raises(ValidationError):
            ExtractField.model_validate({"selector": "p", "regex": "a" * (MAX_REGEX_LENGTH + 1)})

    def test_oversized_xpath_is_rejected(self):
        with pytest.raises(ValidationError):
            ExtractField.model_validate({"xpath": "//p" + "x" * MAX_XPATH_LENGTH})

    def test_max_length_values_are_accepted(self):
        field = ExtractField.model_validate({"selector": "p", "regex": "a" * MAX_REGEX_LENGTH})
        assert field.regex is not None
        field = ExtractField.model_validate({"xpath": "//p" + "x" * (MAX_XPATH_LENGTH - 3)})
        assert field.xpath is not None


class TestExtractConfigIntegration:
    def test_config_validates_nested_fields(self):
        config = ExtractConfig.model_validate(
            {
                "enabled": True,
                "fields": {
                    "items": {
                        "xpath": "//li",
                        "type": "object",
                        "multiple": True,
                        "fields": {
                            "price": {"text_regex": r"\$[\d.]+", "type": "text"},
                            "link": {"text_contains": "View", "type": "attr", "attribute": "href"},
                        },
                    },
                },
            }
        )
        assert config.enabled is True
        assert config.fields["items"].fields["link"].attribute == "href"

    def test_config_rejects_ambiguous_locator_in_nested_field(self):
        with pytest.raises(ValidationError, match="Exactly one locator"):
            ExtractConfig.model_validate(
                {
                    "enabled": True,
                    "fields": {
                        "item": {
                            "type": "object",
                            "fields": {
                                "bad": {"selector": "p", "xpath": "//p", "type": "text"},
                            },
                        },
                    },
                }
            )

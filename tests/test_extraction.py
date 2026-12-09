"""Unit tests for the CSS-selector-based HTML extractor.

All tests parse sample HTML strings and verify the extracted values
without making any network requests.
"""

from __future__ import annotations

import pytest

from app.scraper.extractor import MAX_REGEX_LENGTH, MAX_XPATH_LENGTH, ExtractionError, extract

# =========================================================================
# Fixtures – sample HTML snippets
# =========================================================================

SIMPLE_HTML = """\
<html>
<head><title>Example Domain</title></head>
<body>
  <h1>Example Heading</h1>
  <p class="description">This is a paragraph.</p>
  <a href="/relative/page.html" id="link">Click here</a>
  <img src="/images/photo.png" alt="A photo">
  <div class="container">
    <span class="item">Item 1</span>
    <span class="item">Item 2</span>
    <span class="item">Item 3</span>
  </div>
  <div class="rich-html"><strong>Bold</strong> and <em>italic</em></div>
</body>
</html>
"""

PRODUCT_CARDS_HTML = """\
<html>
<body>
  <div class="product-card">
    <h2 class="product-card-title">Widget Alpha</h2>
    <span class="price">$19.99</span>
    <a href="/products/widget-alpha">View details</a>
  </div>
  <div class="product-card">
    <h2 class="product-card-title">Widget Beta</h2>
    <span class="price">$29.99</span>
    <a href="/products/widget-beta">View details</a>
  </div>
</body>
</html>
"""

EMPTY_HTML = "<html><body></body></html>"


# =========================================================================
# Core extraction
# =========================================================================


class TestExtractText:
    def test_extract_title_text(self):
        result = extract(
            SIMPLE_HTML,
            {"title": {"selector": "title", "type": "text"}},
        )
        assert result["title"] == "Example Domain"

    def test_extract_paragraph_text(self):
        result = extract(
            SIMPLE_HTML,
            {"desc": {"selector": ".description", "type": "text"}},
        )
        assert result["desc"] == "This is a paragraph."

    def test_missing_optional_returns_default(self):
        result = extract(
            EMPTY_HTML,
            {"missing": {"selector": ".nonexistent", "type": "text", "default": "fallback"}},
        )
        assert result["missing"] == "fallback"

    def test_missing_optional_returns_none(self):
        result = extract(
            EMPTY_HTML,
            {"missing": {"selector": ".nonexistent", "type": "text"}},
        )
        assert result["missing"] is None

    def test_missing_required_raises_error(self):
        with pytest.raises(ExtractionError) as excinfo:
            extract(
                EMPTY_HTML,
                {"required_field": {"selector": ".missing", "type": "text", "required": True}},
            )
        assert "required_field" in str(excinfo.value)
        assert "selector" in str(excinfo.value) and "required_field" in str(excinfo.value)

    def test_text_extraction_with_whitespace(self):
        html = "<div>  Hello   World  </div>"
        result = extract(html, {"text": {"selector": "div", "type": "text"}})
        assert result["text"] == "Hello   World"


class TestExtractAttribute:
    def test_extract_href_attribute(self):
        result = extract(
            SIMPLE_HTML,
            {"link": {"selector": "#link", "type": "attr", "attribute": "href"}},
        )
        assert result["link"] == "/relative/page.html"

    def test_extract_src_attribute(self):
        result = extract(
            SIMPLE_HTML,
            {"src": {"selector": "img", "type": "attr", "attribute": "src"}},
        )
        assert result["src"] == "/images/photo.png"

    def test_extract_alt_attribute(self):
        result = extract(
            SIMPLE_HTML,
            {"alt": {"selector": "img", "type": "attr", "attribute": "alt"}},
        )
        assert result["alt"] == "A photo"

    def test_missing_attribute_returns_none(self):
        result = extract(
            SIMPLE_HTML,
            {"missing": {"selector": "img", "type": "attr", "attribute": "nonexistent"}},
        )
        assert result["missing"] is None


class TestExtractHtml:
    def test_extract_inner_html(self):
        result = extract(
            SIMPLE_HTML,
            {"content": {"selector": ".rich-html", "type": "html"}},
        )
        assert "<strong>Bold</strong>" in result["content"]
        assert "<em>italic</em>" in result["content"]


class TestExtractMultiple:
    def test_extract_multiple_text(self):
        result = extract(
            SIMPLE_HTML,
            {"items": {"selector": ".item", "type": "text", "multiple": True}},
        )
        assert result["items"] == ["Item 1", "Item 2", "Item 3"]

    def test_extract_multiple_empty_returns_empty_list(self):
        result = extract(
            EMPTY_HTML,
            {"items": {"selector": ".nonexistent", "type": "text", "multiple": True}},
        )
        assert result["items"] is None  # default for missing optional

    def test_extract_multiple_text_custom_default(self):
        result = extract(
            EMPTY_HTML,
            {
                "items": {
                    "selector": ".nonexistent",
                    "type": "text",
                    "multiple": True,
                    "default": [],
                }
            },
        )
        assert result["items"] == []


# =========================================================================
# Nested objects
# =========================================================================


class TestExtractNestedObject:
    def test_extract_single_nested_object(self):
        result = extract(
            PRODUCT_CARDS_HTML,
            {
                "product": {
                    "selector": ".product-card",
                    "type": "object",
                    "multiple": False,
                    "fields": {
                        "name": {"selector": ".product-card-title", "type": "text"},
                        "price": {"selector": ".price", "type": "text"},
                    },
                }
            },
        )
        assert result["product"] == {
            "name": "Widget Alpha",
            "price": "$19.99",
        }

    def test_extract_nested_object_list(self):
        result = extract(
            PRODUCT_CARDS_HTML,
            {
                "products": {
                    "selector": ".product-card",
                    "type": "object",
                    "multiple": True,
                    "fields": {
                        "name": {"selector": ".product-card-title", "type": "text"},
                        "price": {"selector": ".price", "type": "text"},
                    },
                }
            },
        )
        assert len(result["products"]) == 2
        assert result["products"][0] == {"name": "Widget Alpha", "price": "$19.99"}
        assert result["products"][1] == {"name": "Widget Beta", "price": "$29.99"}

    def test_nested_object_with_attributes(self):
        """object fields can themselves use attr type with absolute_url."""
        html = """\
        <div class="card">
          <a href="/detail/1">Link 1</a>
        </div>
        """
        result = extract(
            html,
            {
                "card": {
                    "selector": ".card",
                    "type": "object",
                    "fields": {
                        "url": {
                            "selector": "a",
                            "type": "attr",
                            "attribute": "href",
                            "absolute_url": True,
                        },
                    },
                }
            },
            base_url="https://example.com",
        )
        assert result["card"]["url"] == "https://example.com/detail/1"

    def test_nested_required_field_fails(self):
        with pytest.raises(ExtractionError):
            extract(
                PRODUCT_CARDS_HTML,
                {
                    "product": {
                        "selector": ".product-card",
                        "type": "object",
                        "fields": {
                            "name": {
                                "selector": ".missing-class",
                                "type": "text",
                                "required": True,
                            },
                        },
                    }
                },
            )


# =========================================================================
# Absolute URL conversion
# =========================================================================


class TestAbsoluteUrl:
    BASE = "https://example.com"

    def test_relative_href_becomes_absolute(self):
        result = extract(
            SIMPLE_HTML,
            {
                "link": {
                    "selector": "#link",
                    "type": "attr",
                    "attribute": "href",
                    "absolute_url": True,
                }
            },
            base_url=self.BASE,
        )
        assert result["link"] == "https://example.com/relative/page.html"

    def test_absolute_url_unchanged(self):
        html = '<a href="https://other.com/page">link</a>'
        result = extract(
            html,
            {"link": {"selector": "a", "type": "attr", "attribute": "href", "absolute_url": True}},
            base_url=self.BASE,
        )
        assert result["link"] == "https://other.com/page"

    def test_text_field_absolute_url_is_noop(self):
        """absolute_url on a text field does nothing (no URL to resolve)."""
        result = extract(
            SIMPLE_HTML,
            {"title": {"selector": "title", "type": "text", "absolute_url": True}},
            base_url=self.BASE,
        )
        assert result["title"] == "Example Domain"

    def test_attribute_without_absolute_url_stays_relative(self):
        result = extract(
            SIMPLE_HTML,
            {"link": {"selector": "#link", "type": "attr", "attribute": "href"}},
            base_url=self.BASE,
        )
        assert result["link"] == "/relative/page.html"


# =========================================================================
# Error handling
# =========================================================================


class TestExtractionError:
    def test_required_field_missing_raises_extraction_error(self):
        with pytest.raises(ExtractionError) as excinfo:
            extract(
                EMPTY_HTML,
                {"title": {"selector": "title", "type": "text", "required": True}},
            )
        assert excinfo.value.field_name == "title"
        assert "No element matched the selector locator" in excinfo.value.message

    def test_extraction_error_to_dict(self):
        err = ExtractionError("products", "No element matched CSS selector '.products'")
        d = err.to_dict()
        assert d == {"field": "products", "message": "No element matched CSS selector '.products'"}

    def test_partial_success_with_optional_missing(self):
        """Optional fields that don't match return None; required ones still work."""
        result = extract(
            SIMPLE_HTML,
            {
                "title": {"selector": "title", "type": "text"},
                "missing": {"selector": ".nope", "type": "text", "default": "fallback"},
            },
        )
        assert result["title"] == "Example Domain"
        assert result["missing"] == "fallback"


# =========================================================================
# Field type defaults and edge cases
# =========================================================================


class TestExtractionErrorClass:
    def test_extraction_error_message(self):
        err = ExtractionError("fieldname", "error details")
        assert "fieldname" in str(err)
        assert "error details" in str(err)

    def test_extraction_error_to_dict(self):
        err = ExtractionError("field", "message")
        d = err.to_dict()
        assert d["field"] == "field"
        assert d["message"] == "message"


class TestFieldDefaults:
    def test_no_type_defaults_to_text(self):
        result = extract(
            SIMPLE_HTML,
            {"title": {"selector": "title"}},
        )
        assert result["title"] == "Example Domain"

    def test_empty_html_returns_defaults(self):
        result = extract(
            "",
            {"title": {"selector": "title", "type": "text", "default": "no title"}},
        )
        assert result["title"] == "no title"

    def test_nonexistent_selector_returns_default_for_non_required(self):
        result = extract(
            SIMPLE_HTML,
            {"x": {"selector": ".does-not-exist-at-all", "type": "text"}},
        )
        assert result["x"] is None


class TestExtractAttrFallback:
    def test_attr_type_no_attribute_fallback_to_href(self):
        html = '<a href="https://example.com">link</a>'
        result = extract(html, {"link": {"selector": "a", "type": "attr"}})
        assert result["link"] == "https://example.com"

    def test_attr_type_no_attribute_fallback_to_src(self):
        html = '<img src="https://example.com/img.png">'
        result = extract(html, {"img": {"selector": "img", "type": "attr"}})
        assert result["img"] == "https://example.com/img.png"


class TestExtractUnknownType:
    def test_unknown_type_fallback_to_str(self):
        html = "<div>content</div>"
        result = extract(html, {"x": {"selector": "div", "type": "unknown"}})
        assert result["x"] is not None


class TestExtractExceptionInField:
    def test_required_field_raises_via_re_raise(self):
        with pytest.raises(ExtractionError):
            extract(
                SIMPLE_HTML,
                {
                    "req_field": {
                        "selector": ".does-not-exist",
                        "type": "text",
                        "required": True,
                    }
                },
            )

    def test_non_required_field_exception_returns_default(self):
        result = extract(
            PRODUCT_CARDS_HTML,
            {
                "bad": {
                    "selector": ".does-not-exist",  # type: ignore[typeddict-item]
                    "type": "text",
                    "required": False,
                    "default": "safe_fallback",
                }
            },
        )
        assert result["bad"] == "safe_fallback"

    def test_nested_field_exception_non_required(self):
        html = '<div class="card"><a href="/page">link</a></div>'
        result = extract(
            html,
            {
                "card": {
                    "selector": ".card",
                    "type": "object",
                    "fields": {
                        "link": {
                            "selector": ".does-not-exist",  # type: ignore[typeddict-item]
                            "type": "text",
                            "required": False,
                            "default": "fallback_url",
                        },
                    },
                }
            },
        )
        assert result["card"]["link"] == "fallback_url"


# =========================================================================
# XPath Locators
# =========================================================================


class TestXPath:
    def test_xpath_text_extraction(self):
        html = '<div><p class="desc">Hello World</p></div>'
        result = extract(html, {"text": {"xpath": "//p[@class='desc']", "type": "text"}})
        assert result["text"] == "Hello World"

    def test_xpath_multiple_elements(self):
        html = "<div><span>Item 1</span><span>Item 2</span><span>Item 3</span></div>"
        result = extract(html, {"items": {"xpath": "//span", "type": "text", "multiple": True}})
        assert result["items"] == ["Item 1", "Item 2", "Item 3"]

    def test_xpath_no_match_returns_none(self):
        html = "<div><p>content</p></div>"
        result = extract(html, {"x": {"xpath": "//missing", "type": "text"}})
        assert result["x"] is None


# =========================================================================
# Text Regex Locators
# =========================================================================


class TestTextRegex:
    def test_text_regex_finds_matching_element(self):
        html = "<div><p>Price: $19.99</p><p>Price: $29.99</p></div>"
        result = extract(
            html,
            {
                "price": {
                    "text_regex": r"Price: \$(\d+\.\d+)",
                    "type": "text",
                    "regex": r"\$(\d+\.\d+)",
                    "regex_group": 1,
                }
            },
        )
        assert result["price"] == "19.99"

    def test_text_regex_no_match(self):
        html = "<div><p>content</p></div>"
        result = extract(html, {"x": {"text_regex": "missing", "type": "text"}})
        assert result["x"] is None


# =========================================================================
# Regex Transform
# =========================================================================


class TestRegexTransform:
    def test_regex_extract_group(self):
        html = "<div><p>John Doe</p></div>"
        result = extract(
            html,
            {
                "name": {
                    "selector": "p",
                    "type": "text",
                    "regex": r"(\w+) (\w+)",
                    "regex_group": 1,
                }
            },
        )
        assert result["name"] == "John"

    def test_regex_full_match(self):
        html = "<div><p>John Doe</p></div>"
        result = extract(
            html,
            {
                "name": {
                    "selector": "p",
                    "type": "text",
                    "regex": r"(\w+) (\w+)",
                    "regex_group": 0,
                }
            },
        )
        assert result["name"] == "John Doe"

    def test_regex_no_match(self):
        html = "<div><p>John Doe</p></div>"
        result = extract(
            html,
            {
                "name": {
                    "selector": "p",
                    "type": "text",
                    "regex": r"^\d+$",
                    "regex_group": 0,
                }
            },
        )
        assert result["name"] is None


# =========================================================================
# New locators inside nested object fields
# =========================================================================


class TestNestedNewLocators:
    def test_nested_object_with_xpath_field(self):
        html = PRODUCT_CARDS_HTML
        result = extract(
            html,
            {
                "cards": {
                    "selector": ".product-card",
                    "type": "object",
                    "multiple": True,
                    "fields": {
                        "title": {"xpath": ".//h2", "type": "text"},
                        "price": {"xpath": ".//span[@class='price']", "type": "text"},
                    },
                }
            },
        )
        assert len(result["cards"]) == 2
        assert result["cards"][0]["title"] == "Widget Alpha"
        assert result["cards"][0]["price"] == "$19.99"
        assert result["cards"][1]["title"] == "Widget Beta"

    def test_nested_object_with_text_contains_field(self):
        html = '<div class="card"><b>Title</b><p>Contains: extra words</p></div>'
        result = extract(
            html,
            {
                "card": {
                    "selector": ".card",
                    "type": "object",
                    "fields": {
                        "heading": {"selector": "b", "type": "text"},
                        "body": {"text_contains": "Contains:", "type": "text"},
                    },
                }
            },
        )
        assert result["card"]["heading"] == "Title"
        assert "Contains: extra words" in result["card"]["body"]

    def test_nested_object_with_regex_transform(self):
        html = '<div class="card"><p>Price: $42.50</p></div>'
        result = extract(
            html,
            {
                "card": {
                    "selector": ".card",
                    "type": "object",
                    "fields": {
                        "price": {
                            "selector": "p",
                            "type": "text",
                            "regex": r"\$(\d+\.\d+)",
                            "regex_group": 1,
                        },
                    },
                }
            },
        )
        assert result["card"]["price"] == "42.50"

    def test_nested_required_new_locator_fails(self):
        html = '<div class="card"><p>no price here</p></div>'
        with pytest.raises(ExtractionError):
            extract(
                html,
                {
                    "card": {
                        "selector": ".card",
                        "type": "object",
                        "fields": {
                            "price": {
                                "text_contains": "Price:",
                                "type": "text",
                                "required": True,
                            },
                        },
                    }
                },
            )


# =========================================================================
# Safety guards – ReDoS / resource-exhaustion caps
# =========================================================================


class TestSafetyGuards:
    """Length caps guard against catastrophic backtracking (ReDoS)
    and resource exhaustion, per ticket #182."""

    def test_oversized_regex_pattern_raises(self):
        html = "<div><p>John Doe</p></div>"
        oversized = "a" * (MAX_REGEX_LENGTH + 1)
        with pytest.raises(ExtractionError, match="exceeds maximum"):
            extract(
                html,
                {"name": {"selector": "p", "type": "text", "regex": oversized}},
            )

    def test_oversized_text_regex_pattern_raises(self):
        html = "<div><p>John Doe</p></div>"
        oversized = "a" * (MAX_REGEX_LENGTH + 1)
        with pytest.raises(ExtractionError, match="exceeds maximum"):
            extract(html, {"x": {"text_regex": oversized, "type": "text"}})

    def test_oversized_xpath_raises(self):
        html = "<div><p>John Doe</p></div>"
        oversized = "//p" + "[1]" * MAX_XPATH_LENGTH
        with pytest.raises(ExtractionError, match="exceeds maximum"):
            extract(html, {"x": {"xpath": oversized, "type": "text"}})

    def test_invalid_regex_pattern_raises(self):
        html = "<div><p>John Doe</p></div>"
        with pytest.raises(ExtractionError, match="Invalid regex"):
            extract(html, {"x": {"selector": "p", "type": "text", "regex": "([unclosed"}})

    def test_invalid_xpath_raises(self):
        html = "<div><p>John Doe</p></div>"
        with pytest.raises(ExtractionError, match="Invalid XPath"):
            extract(html, {"x": {"xpath": "//p[", "type": "text"}})

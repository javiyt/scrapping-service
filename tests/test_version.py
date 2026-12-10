"""The service version must have a single source of truth (``app.version``).

These tests guard against the historical bug where the version was hardcoded
as ``"1.0.0"`` in multiple places (startup log, FastAPI app metadata,
``/health`` and ``/ready`` responses) and drifted from the git tag.
"""

from __future__ import annotations

import pathlib
import tomllib

from fastapi.testclient import TestClient

from app.main import app
from app.schemas.health import HealthResponse
from app.version import _FALLBACK_VERSION, __version__


class TestServiceVersion:
    def test_version_is_populated(self):
        assert __version__
        assert __version__ != "unknown"

    def test_fallback_version_matches_pyproject(self):
        """The fallback constant must never drift from ``pyproject.toml``.

        The release workflow bumps all three version files together; this
        test fails if any of them drifts apart.
        """
        pyproject_path = pathlib.Path(__file__).resolve().parents[1] / "pyproject.toml"
        data = tomllib.loads(pyproject_path.read_text())
        assert data["project"]["version"] == _FALLBACK_VERSION

    def test_health_response_default_matches_single_source(self):
        assert HealthResponse().version == __version__

    def test_health_endpoint_reports_package_version(self):
        response = TestClient(app).get("/health")
        assert response.status_code == 200
        assert response.json()["version"] == __version__

    def test_openapi_metadata_reports_package_version(self):
        assert app.openapi()["info"]["version"] == __version__

"""Router error tests: 404 and 405 answers use the documented error shape.

The router raises starlette.exceptions.HTTPException, the parent of the
fastapi class, so the handler must be registered on the starlette class.
A 405 keeps its Allow header.
"""

from fastapi.testclient import TestClient

from leashbyte.config import Settings
from leashbyte.main import create_app


def make_settings(**overrides) -> Settings:
    values = {
        "api_key": "test-only-key",
        "respect_robots": False,
        "fetch_min_host_interval_seconds": 0,
    }
    values.update(overrides)
    return Settings(**values)


def assert_error_shape(body: dict) -> None:
    error = body["error"]
    assert set(error) == {"code", "message", "request_id"}
    assert error["code"] == "http_error"
    assert error["request_id"]


def test_unknown_path_answers_the_error_shape() -> None:
    client = TestClient(create_app(make_settings()))
    response = client.get("/nope")
    assert response.status_code == 404
    assert_error_shape(response.json())


def test_wrong_method_answers_the_error_shape_and_keeps_allow() -> None:
    client = TestClient(create_app(make_settings()))
    response = client.post("/healthz")
    assert response.status_code == 405
    assert_error_shape(response.json())
    allowed = [method.strip() for method in response.headers["allow"].split(",")]
    assert "GET" in allowed, f"the 405 answer lost its Allow header: {allowed}"

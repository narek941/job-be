from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from jobfox import ratelimit


def setup_function() -> None:
    ratelimit.reset()


def test_hit_allows_up_to_limit_then_blocks() -> None:
    assert all(ratelimit.hit("b", "ip", 3, 60, now=0) for _ in range(3))
    assert not ratelimit.hit("b", "ip", 3, 60, now=1)


def test_window_slides() -> None:
    for _ in range(2):
        assert ratelimit.hit("b", "ip", 2, 10, now=0)
    assert not ratelimit.hit("b", "ip", 2, 10, now=5)
    assert ratelimit.hit("b", "ip", 2, 10, now=10)


def test_keys_and_buckets_are_independent() -> None:
    assert ratelimit.hit("b", "a", 1, 60, now=0)
    assert ratelimit.hit("b", "c", 1, 60, now=0)
    assert ratelimit.hit("other", "a", 1, 60, now=0)
    assert not ratelimit.hit("b", "a", 1, 60, now=0)


def test_dependency_returns_429_with_forwarded_ip() -> None:
    app = FastAPI()

    @app.get("/x", dependencies=[Depends(ratelimit.limit("x", 2, 60))])
    def x() -> dict:
        return {}

    c = TestClient(app)
    h = {"X-Forwarded-For": "1.2.3.4, 10.0.0.1"}
    assert c.get("/x", headers=h).status_code == 200
    assert c.get("/x", headers=h).status_code == 200
    r = c.get("/x", headers=h)
    assert r.status_code == 429
    assert r.headers["retry-after"] == "60"
    # A different client is unaffected.
    assert c.get("/x", headers={"X-Forwarded-For": "5.6.7.8"}).status_code == 200

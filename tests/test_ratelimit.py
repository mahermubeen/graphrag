import fakeredis
import pytest

from graphrag.ratelimit import RateLimiter


@pytest.fixture
def r() -> fakeredis.FakeRedis:
    return fakeredis.FakeRedis()


def test_allows_limit_then_denies(r: fakeredis.FakeRedis) -> None:
    rl = RateLimiter(r, 3, 60_000)
    results = [rl.allow("ws1") for _ in range(4)]
    assert [d.allowed for d in results] == [True, True, True, False]
    assert results[2].remaining == 0
    assert results[3].retry_after_ms > 0


def test_keys_are_independent_and_braces_escaped(r: fakeredis.FakeRedis) -> None:
    rl = RateLimiter(r, 1, 60_000)
    assert rl.allow("a").allowed and rl.allow("b").allowed
    rl.allow("x}{y")
    assert any((k.decode() if isinstance(k, bytes) else k).endswith("{x)(y}") for k in r.keys("*"))


def test_rejects_bad_config(r: fakeredis.FakeRedis) -> None:
    with pytest.raises(ValueError):
        RateLimiter(r, 0, 1000)

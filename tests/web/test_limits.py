"""Token buckets and the non-blocking global lock."""
import threading

from mirweb import limits


def test_bucket_takes_rate_then_refuses(monkeypatch):
    t = [0.0]
    monkeypatch.setattr(limits, "now", lambda: t[0])
    b = limits.Bucket(3, 60)
    assert [b.take("u") for _ in range(4)] == [True, True, True, False]
    assert b.take("other")  # per key
    t[0] += 20  # one token back (3 per 60 s)
    assert b.take("u") and not b.take("u")
    t[0] += 1000  # never more than `rate` stored
    assert [b.take("u") for _ in range(4)] == [True, True, True, False]


def test_bucket_peek_does_not_take(monkeypatch):
    monkeypatch.setattr(limits, "now", lambda: 0.0)
    b = limits.Bucket(1, 60)
    assert b.peek("u") and b.peek("u")
    assert b.take("u")
    assert not b.peek("u")


def test_bucket_thread_safe(monkeypatch):
    monkeypatch.setattr(limits, "now", lambda: 0.0)
    b = limits.Bucket(100, 3600)
    got = []
    threads = [threading.Thread(target=lambda: got.extend(b.take("u") for _ in range(50)))
               for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert got.count(True) == 100


def test_lock_is_non_blocking_and_names_owner():
    lock = limits.Lock("lab")
    assert lock.name == "lab" and lock.owner is None
    assert lock.acquire("job-1")
    assert not lock.acquire("job-2")  # returns at once
    assert lock.owner == "job-1"
    lock.release()
    assert lock.owner is None
    assert lock.acquire("job-2") and lock.owner == "job-2"

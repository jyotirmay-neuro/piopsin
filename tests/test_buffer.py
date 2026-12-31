import json
import threading
import time

import pytest
from helpers import wait_for

from piopsin import protocol
from piopsin.protocol import FrameMeta, Kind
from piopsin.server import buffer
from piopsin.server.buffer import FrameStore, Limits, recover

KB = 1024
STREAM = "0123456789ab"


def rec(seq: int, size: int = 10 * KB) -> bytes:
    return protocol.encode_frame(FrameMeta(seq, seq, seq, 1, size), bytes([seq % 251]) * size)


def limits(**kw):
    return Limits(**{"ram_bytes": 200 * KB, "spill_bytes": 0, "reserve_bytes": 0, "segment_bytes": 100 * KB, **kw})


def test_ram_only_refuses_when_full_and_recovers_after_ack():
    s = FrameStore(limits())
    n = 0
    while s.put(n + 1, rec(n + 1)):
        n += 1
    assert n == 19
    assert s.stats().rejected == 1
    s.ack(5)
    assert s.put(n + 1, rec(n + 1))
    assert s.get(5, 0) is None, "confirmed records are gone"
    assert s.get(6, 0) == rec(6)
    s.close()


def test_storage_is_not_touched_while_ram_suffices(tmp_path):
    s = FrameStore(limits(spill_bytes=10_000 * KB), tmp_path / "a")
    for i in range(1, 200):
        assert s.put(i, rec(i))
        s.ack(i)
    time.sleep(0.1)
    assert s.stats().spilled_total == 0
    assert not (tmp_path / "a").exists()
    s.close()


def put_all(s, first, last):
    for i in range(first, last + 1):
        deadline = time.monotonic() + 10
        while not s.put(i, rec(i)):
            assert time.monotonic() < deadline
            time.sleep(0.002)


def test_spill_keeps_order_and_content_and_cleans_up(tmp_path):
    s = FrameStore(limits(spill_bytes=10_000 * KB), tmp_path / "a", {"x": 1})
    put_all(s, 1, 300)
    assert s.stats().spilled_total > 200
    for i in range(1, 301):
        assert s.get(i, 1) == rec(i)
        s.ack(i)
    s.put(301, rec(301))
    s.ack(301)
    wait_for(lambda: not list((tmp_path / "a").glob("*.seg")), what="segments to be deleted")
    assert s.stats().spill_used == 0
    s.close()


def test_producer_and_consumer_at_once(tmp_path):
    s = FrameStore(limits(spill_bytes=10_000 * KB), tmp_path / "a")
    t = threading.Thread(target=put_all, args=(s, 1, 1500))
    t.start()
    for i in range(1, 1501):
        assert s.get(i, 10) == rec(i)
        if i % 7 == 0:
            s.ack(i)
    t.join()
    s.close()


def test_storage_limit_then_refusal(tmp_path):
    s = FrameStore(limits(spill_bytes=300 * KB), tmp_path / "a")
    stored = 0
    for i in range(1, 1000):
        if not s.put(i, rec(i)):
            time.sleep(0.3)
            if not s.put(i, rec(i)):
                break
        stored = i
    assert 40 <= stored <= 50, "about RAM + storage"
    for i in range(1, stored + 1):
        assert s.get(i, 1) == rec(i)
    s.close()


def test_storage_failure_falls_back_to_ram(tmp_path, monkeypatch):
    s = FrameStore(limits(spill_bytes=10_000 * KB), tmp_path / "a")

    def broken(_fh):
        raise OSError("I/O error")

    monkeypatch.setattr(FrameStore, "_sync", staticmethod(broken))
    n = 0
    while s.put(n + 1, rec(n + 1)):
        n += 1
        time.sleep(0.002)
    assert s.stats().spill_error == "I/O error"
    for i in range(1, n + 1):
        assert s.get(i, 0) == rec(i)
    monkeypatch.undo()
    s.close()


@pytest.mark.parametrize("damage", ["none", "torn", "zeros", "garbage"])
def test_recover_after_power_cut(tmp_path, damage):
    s = FrameStore(limits(spill_bytes=10_000 * KB), tmp_path / STREAM, {"note": "hello"})
    put_all(s, 1, 60)
    assert s.persist(10)
    s.ack(12)
    s.close(discard=False)
    last = sorted((tmp_path / STREAM).glob("*.seg"))[-1]
    in_last = [q for q, _o, _s in buffer.read_segment(last)]
    data = last.read_bytes()
    if damage == "torn":
        last.write_bytes(data[:-100])
    elif damage == "zeros":
        last.write_bytes(data[:-5000] + bytes(5000))
    elif damage == "garbage":
        last.write_bytes(data + b"\x55" * 777)
    lost = {60} if damage in ("torn", "zeros") else set()
    [r] = recover(tmp_path)
    assert r.manifest == {"note": "hello"}
    assert r.last == 60 - len(lost)
    assert r.first <= 13, "everything unconfirmed is there"
    assert set(in_last) - set(r.index) == lost
    for q in r.index:
        assert r.get(q) == rec(q)
    r.discard()
    assert recover(tmp_path) == []


def test_recover_ignores_empty_folders(tmp_path):
    (tmp_path / STREAM).mkdir()
    (tmp_path / STREAM / "0000000000000001.seg").write_bytes(b"")
    (tmp_path / "lost+found").mkdir()
    assert recover(tmp_path) == []
    assert not (tmp_path / STREAM).exists()
    assert (tmp_path / "lost+found").exists(), "belongs to the file system"


def test_end_record_always_fits():
    s = FrameStore(limits())
    n = 0
    while s.put(n + 1, rec(n + 1)):
        n += 1
    end = protocol.encode_json(Kind.END, {"seq": n + 1})
    assert s.put(n + 1, end, force=True)
    assert json.loads(bytes(protocol.decode(s.get(n + 1)).meta))["seq"] == n + 1
    s.close()

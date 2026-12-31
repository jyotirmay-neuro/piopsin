from contextlib import contextmanager

import pytest

from piopsin import durable
from piopsin.durable import TwoCopyStore


def test_save_and_load(tmp_path):
    store = TwoCopyStore(tmp_path, "settings")
    assert store.load() is None
    for i in range(5):
        store.save({"n": i})
        assert TwoCopyStore(tmp_path, "settings").load() == {"n": i}


@pytest.mark.parametrize("damage", ["truncate", "zero", "flip", "delete"])
def test_a_damaged_newest_copy_falls_back(tmp_path, damage):
    store = TwoCopyStore(tmp_path, "settings")
    store.save({"n": 1})
    store.save({"n": 2})
    newest = next(p for p in store.paths if b'"n": 2' in p.read_bytes())
    data = newest.read_bytes()
    if damage == "delete":
        newest.unlink()
    else:
        newest.write_bytes({"truncate": data[:len(data) // 2], "zero": bytes(len(data)),
                            "flip": data.replace(b'"n": 2', b'"n": 9')}[damage])
    assert store.load() == {"n": 1}
    store.save({"n": 3})
    assert store.load() == {"n": 3}


def test_power_cut_at_any_step_of_a_save(tmp_path, monkeypatch):
    """Stop dead at each file operation of a save: loading gives the old or the new settings, never neither."""

    class PowerCut(BaseException):
        pass

    steps = ["open", "fsync", "replace", "fsync_dir"]
    for step in steps:
        folder = tmp_path / step
        store = TwoCopyStore(folder, "settings")
        store.save({"n": 1})
        store.save({"n": 2})
        with monkeypatch.context() as m:
            def cut(*_a, **_k):
                raise PowerCut
            if step == "open":
                def torn(path, data):
                    path.with_name(path.name + ".tmp").write_bytes(data[:10])
                    raise PowerCut
                m.setattr(durable, "atomic_write", torn)
            elif step == "fsync_dir":
                m.setattr(durable, "fsync_dir", cut)
            else:
                m.setattr(durable.os, step, cut)
            with pytest.raises(PowerCut):
                store.save({"n": 3})
        assert TwoCopyStore(folder, "settings").load() in ({"n": 2}, {"n": 3}), step
        store.save({"n": 4})
        assert store.load() == {"n": 4}


def test_writable_is_entered_only_for_writes(tmp_path):
    log = []

    @contextmanager
    def writable():
        log.append("rw")
        yield
        log.append("ro")

    store = TwoCopyStore(tmp_path, "s", writable)
    store.load()
    assert log == []
    store.save({"a": 1})
    assert log == ["rw", "ro"]

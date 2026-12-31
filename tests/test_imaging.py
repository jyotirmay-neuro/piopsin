import numpy as np
import pytest

from piopsin import sensors
from piopsin.server import board, imaging

IMX708 = [
    {"size": (1536, 864), "bit_depth": 10, "fps": 120.13, "crop_limits": (768, 432, 3072, 1728)},
    {"size": (2304, 1296), "bit_depth": 10, "fps": 56.03, "crop_limits": (0, 0, 4608, 2592)},
    {"size": (4608, 2592), "bit_depth": 10, "fps": 14.35, "crop_limits": (0, 0, 4608, 2592)},
]
OV9281 = [
    {"size": (640, 400), "bit_depth": 8, "fps": 309.0, "crop_limits": (0, 0, 1280, 800)},
    {"size": (1280, 800), "bit_depth": 8, "fps": 144.0, "crop_limits": (0, 0, 1280, 800)},
    {"size": (1280, 800), "bit_depth": 10, "fps": 116.0, "crop_limits": (0, 0, 1280, 800)},
]


@pytest.mark.parametrize("modes, base, binning, fps, bits, size, depth", [
    (IMX708, (2304, 1296), 1, 30, 8, (2304, 1296), 10),
    (IMX708, (2304, 1296), 1, 120, 8, (2304, 1296), 10),        # never a faster mode that shows less
    (IMX708, (2304, 1296), 2, 120, 8, (2304, 1296), 10),
    (OV9281, (1280, 800), 1, 60, 8, (1280, 800), 10),
    (OV9281, (1280, 800), 1, 140, 8, (1280, 800), 8),
    (OV9281, (1280, 800), 1, 140, 10, (1280, 800), 10),
    (OV9281, (1280, 800), 2, 200, 8, (640, 400), 8),
])
def test_choose_mode(modes, base, binning, fps, bits, size, depth):
    m = imaging.choose_mode(modes, base, binning, fps, bits)
    assert (m["size"], m["bit_depth"]) == (size, depth)


@pytest.mark.parametrize("roi, binning, size, crop", [
    (None, 1, (2304, 1296), (0, 0, 4608, 2592)),
    (None, 2, (1152, 648), (0, 0, 4608, 2592)),
    ((100, 50, 640, 480), 1, (640, 480), (200, 100, 1280, 960)),
    ((100, 50, 640, 480), 2, (640, 480), (400, 200, 2560, 1920)),
    ((2300, 1290, 640, 480), 1, (640, 480), (3328, 1632, 1280, 960)),       # pushed back inside
    ((0, 0, 10, 10), 1, (64, 64), (0, 0, 128, 128)),
    ((1, 3, 101, 101), 1, (100, 100), (0, 4, 200, 200)),
])
def test_geometry(roi, binning, size, crop):
    g = imaging.geometry((2304, 1296), (0, 0, 4608, 2592), roi, binning)
    assert (g.size, g.crop) == (size, crop)
    assert g.roi[2:] == size


def test_neutral_tuning_leaves_only_linear_steps():
    stock = {"version": 2.0, "algorithms": [
        {"rpi.black_level": {"black_level": 3840}}, {"rpi.agc": {"x": 1}}, {"rpi.alsc": {}}, {"rpi.sharpen": {}},
        {"rpi.contrast": {"ce_enable": 1, "gamma_curve": [0, 0, 1024, 5040, 65535, 65535]}}]}
    out = imaging.neutral_tuning(stock)
    names = [next(iter(a)) for a in out["algorithms"]]
    assert names == ["rpi.black_level", "rpi.agc", "rpi.contrast", "rpi.dpc"]
    assert out["algorithms"][2]["rpi.contrast"] == {"ce_enable": 0, "gamma_curve": [0, 0, 65535, 65535]}
    assert stock["algorithms"][4]["rpi.contrast"]["ce_enable"] == 1, "the original is untouched"


def test_frame_counter_sees_losses_by_sequence_and_by_time():
    c = imaging.FrameCounter(period_ns=10e6)
    assert [c.next(5, 0), c.next(6, 10_000_000)] == [0, 1]
    assert c.next(9, 40_100_000) == 4, "sequence and time agree: two missing"
    assert c.next(10, 70_000_000) == 7, "the sequence missed two, the clock did not"
    assert c.next(None, 80_200_000) == 8
    triggered = imaging.FrameCounter(None)
    assert [triggered.next(1, 0), triggered.next(2, 10**10), triggered.next(4, 10**11)] == [0, 1, 3]


@pytest.mark.parametrize("x, w", [(0, 64), (2, 60), (6, 50), (4, 8)])
def test_unpack_raw_layouts_agree(x, w):
    rng = np.random.default_rng(1)
    v = rng.integers(0, 1024, (20, 64)).astype("<u2")
    g = v.reshape(20, -1, 4)
    packed = np.concatenate([g >> 2, ((g & 3) << np.array([0, 2, 4, 6])).sum(2, keepdims=True)], 2).astype(np.uint8)
    csi2 = np.zeros((20, 96), np.uint8)
    csi2[:, :80] = packed.reshape(20, -1)
    want = v[3:13, x:x + w]
    args = (x, 3, w, 10)
    assert np.array_equal(imaging.unpack_raw(csi2.reshape(-1), "R10_CSI2P", 96, *args), want)
    assert np.array_equal(imaging.unpack_raw(v.view(np.uint8).reshape(-1), "R10", 128, *args), want)
    assert np.array_equal(imaging.unpack_raw((v << 6).view(np.uint8).reshape(-1), "R16", 128, *args), want)
    with pytest.raises(ValueError):
        imaging.unpack_raw(csi2.reshape(-1), "PISP_COMP1", 96, *args)


def test_every_profile_is_complete():
    profiles = sensors.load_all()
    assert {p.model for p in profiles} >= {"IMX296", "OV9281", "OV7251", "OV5647", "IMX219", "IMX708"}
    for p in profiles:
        assert p.shutter in ("global", "rolling") and p.base_size and p.title
        if p.trigger:
            assert p.shutter == "global" and p.trigger["method"] in ("module", "overlay")
            assert p.trigger["exposure"] in ("pulse", "setting") and p.trigger["input"] and p.trigger["source"]
    assert sensors.find("imx708_wide_noir").model == "IMX708"
    assert sensors.find("ov9282").model == "OV9281"
    assert sensors.find("abc123_x").model == "ABC123" and not sensors.find("abc123").trigger


@pytest.mark.parametrize("text, code", [
    ("Raspberry Pi 3 Model B Plus Rev 1.3", "Pi3B+"), ("Raspberry Pi 3 Model B Rev 1.2", "Pi3B"),
    ("Raspberry Pi 4 Model B Rev 1.5", "Pi4"), ("Raspberry Pi 5 Model B Rev 1.0", "Pi5"),
    ("Raspberry Pi Zero 2 W Rev 1.0", "PiZero2"), ("Raspberry Pi Compute Module 4 Rev 1.0", "CM4"),
    ("Raspberry Pi Compute Module 3 Plus Rev 1.0", "CM3+"), ("Some Other Board", "Linux")])
def test_board_codes(text, code):
    assert board.board_code(text) == code


def test_serial_comes_from_the_board(tmp_path):
    (tmp_path / "serial-number").write_bytes(b"100000004f2a9c1b\0")
    assert board.serial(tmp_path) == "4F2A9C1B"
    (tmp_path / "serial-number").write_bytes(b"0000000000000000\0")
    (tmp_path / "machine-id").write_text("abc\n")
    s = board.serial(tmp_path, tmp_path / "machine-id")
    assert len(s) == 8 and s == board.serial(tmp_path / "none", tmp_path / "machine-id")

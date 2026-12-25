"""Keep Chapter 1's echo loop and its queue arithmetic true to ``LocalTransport``."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from easycat.audio.format import PCM16_MONO_24K, AudioChunk
from easycat.transports import LocalTransportConfig
from easycat.transports.local import LocalTransport
from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "01-echo"
CHUNK = AudioChunk(data=b"\x01\x01" * 480, format=PCM16_MONO_24K)  # 20 ms


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"teaching_ch01_{name}", CHAPTER / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FakeTransport:
    def __init__(self, frames, answers) -> None:
        self.frames = frames
        self.answers = iter(answers)
        self.sent: list[object] = []

    async def receive_audio(self):
        for frame in self.frames:
            yield frame

    async def send_audio(self, frame) -> bool:
        self.sent.append(frame)
        return next(self.answers)


@pytest.mark.asyncio
async def test_echo_counts_transport_acceptance() -> None:
    transport = FakeTransport(("first", "rejected", "last"), (True, False, True))

    assert await _load("main").echo(transport) == (2, 1)
    assert transport.sent == ["first", "rejected", "last"]


@pytest.mark.asyncio
async def test_echo_delay_holds_back_exactly_that_much_audio() -> None:
    frames = [
        AudioChunk(data=bytes([index, 0]) * 480, format=PCM16_MONO_24K) for index in range(10)
    ]
    transport = FakeTransport(frames, [True] * 10)

    # 100 ms is five chunks: the first one leaves when the sixth arrives.
    assert await _load("main").echo(transport, delay_ms=100) == (5, 0)
    assert transport.sent == frames[:5]


def test_buffer_probe_is_device_free_and_executable() -> None:
    completed = script_runner.run(
        [sys.executable, str(CHAPTER / "buffer_probe.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(completed.stdout)

    waits = result["wait_before_first_sound"]
    assert {name: row["gaps"] for name, row in waits.items()} == {
        "1_chunks": 2,
        "2_chunks": 1,
        "3_chunks": 0,
        "6_chunks": 0,
    }
    # The gaps cost as much delay as waiting up front would have.
    assert {name: row["delay_at_end_ms"] for name, row in waits.items()} == {
        "1_chunks": 50,
        "2_chunks": 50,
        "3_chunks": 50,
        "6_chunks": 110,
    }
    assert result["send_a_12_s_reply_at_once"] == {"sent_s": 12, "in_line_s": 10, "dropped_s": 2}
    assert result["block_the_event_loop"] == {
        "for_1_s": {"microphone_audio_lost_s": 0, "echo_late_from_then_on_s": 1},
        "for_5_s": {"microphone_audio_lost_s": 1, "echo_late_from_then_on_s": 4},
    }


FAKE_SOUNDDEVICE = """
import asyncio, os
import numpy as np

class InputStream:
    def __init__(self, *, blocksize, channels, callback, **_):
        self.block, self.callback = np.zeros((blocksize, channels), dtype=np.float32), callback
    def start(self):  # five seconds of microphone audio that nobody has had time to read
        for _ in range(250):
            self.callback(self.block, len(self.block), None, None)
        asyncio.get_running_loop().call_soon(os._exit, 0)  # once the queue has seen them all
    def stop(self): ...
    close = stop

class OutputStream:
    def __init__(self, **_): ...
    def start(self): ...
    stop = close = start
"""


def test_echo_script_shows_the_queue_warning_the_chapter_quotes(tmp_path: Path) -> None:
    pytest.importorskip("numpy")
    (tmp_path / "sounddevice.py").write_text(FAKE_SOUNDDEVICE, encoding="utf-8")
    warning = "Inbound mic audio queue full — dropping frame"
    assert warning in (CHAPTER / "README.md").read_text(encoding="utf-8")

    completed = subprocess.run(  # a process of its own: the fake microphone ends it
        [sys.executable, str(CHAPTER / "main.py")],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(tmp_path), "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )

    assert completed.stderr.count(warning) == 50


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_for", [1, 2, 3, 6])
async def test_probe_speaker_behaves_like_the_real_local_transport(wait_for: int) -> None:
    np = pytest.importorskip("numpy")
    probe = _load("buffer_probe")
    transport = LocalTransport(LocalTransportConfig(output_preroll_frames=wait_for))
    transport._connected = True  # the device callbacks are driven by hand below
    arrivals = probe.arrival_times()
    expected = probe.play(wait_for)["speaker"]

    strip = ""
    for tick in range(len(expected)):
        now = probe.CHUNK_MS // 2 + tick * probe.CHUNK_MS
        while arrivals and arrivals[0] <= now:
            arrivals.pop(0)
            assert await transport.send_audio(CHUNK)
        speaker = np.zeros((480, 1), dtype=np.float32)
        transport._output_callback(np, speaker, 480, None, None)
        strip += "#" if speaker.any() else ("_" if "#" in strip else ".")

    assert strip == expected


@pytest.mark.asyncio
async def test_probe_queue_limits_match_the_real_local_transport() -> None:
    probe = _load("buffer_probe")

    transport = LocalTransport()
    transport._connected = True
    answers = [await transport.send_audio(CHUNK) for _ in range(12_000 // 20)]
    assert answers.count(False) * 20 / 1000 == probe.send_all_at_once(12)["dropped_s"]
    assert transport.pending_playout_ms() / 1000 == probe.send_all_at_once(12)["in_line_s"]

    # Five seconds of microphone chunks arrive while nothing is reading them.
    for _ in range(5_000 // 20):
        transport._enqueue_input_chunk(CHUNK, stream_generation=transport._stream_generation)
    blocked = probe.block_the_loop(5)
    assert transport._in_queue.qsize() * 20 / 1000 == blocked["echo_late_from_then_on_s"]

"""Cross-platform microphone capture (GStreamer) and local replay for speaking practice."""

from __future__ import annotations

import array
import io
import logging
import math
import os
import sys
import tempfile
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path

from gi.repository import GLib, GObject, Gst

from ..i18n import _
from .player import AudioPlayer

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
SAMPLE_BYTES = 2
MAX_SECONDS = 120.0
MIN_SPEECH_SECONDS = 0.35
MIN_SPEECH_RMS = 0.008


@dataclass(frozen=True)
class RecordedClip:
    wav_bytes: bytes
    duration: float
    peak_rms: float
    has_speech: bool


def _audio_source_candidates() -> list[str]:
    override = (os.environ.get("PODFLOW_AUDIO_SRC") or "").strip()
    if override:
        return [override]
    if sys.platform == "darwin":
        return ["osxaudiosrc", "autoaudiosrc"]
    return ["autoaudiosrc", "pipewiresrc", "pulsesrc", "alsasrc"]


def _pcm_to_wav(pcm: bytes) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setparams((1, SAMPLE_BYTES, SAMPLE_RATE, 0, "NONE", ""))
        wav.writeframesraw(pcm)
    return out.getvalue()


def _pcm_rms(pcm: bytes) -> float:
    count = len(pcm) // SAMPLE_BYTES
    if count <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm[:count * SAMPLE_BYTES])
    if sys.byteorder != "little":
        samples.byteswap()
    # Sample every 4th frame when long so UI stop stays instant.
    step = 1 if count <= SAMPLE_RATE * 10 else 4
    total = 0.0
    seen = 0
    for idx in range(0, count, step):
        value = samples[idx] / 32768.0
        total += value * value
        seen += 1
    return math.sqrt(total / seen) if seen else 0.0


def _peak_db_to_level(db: float) -> float:
    if not math.isfinite(db):
        return 0.0
    # Map [-50 dB, 0 dB] -> [0.0, 1.0]
    return max(0.0, min(1.0, (db + 50.0) / 50.0))


class VoiceRecorder(GObject.Object):
    """Records 16 kHz mono PCM from the default microphone using GStreamer."""

    __gtype_name__ = "PodFlowVoiceRecorder"

    __gsignals__ = {
        "state-changed": (GObject.SignalFlags.RUN_FIRST, None, (bool,)),
        "level": (GObject.SignalFlags.RUN_FIRST, None, (float,)),
        "error": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
    }

    def __init__(self, max_seconds: float = MAX_SECONDS):
        super().__init__()
        self._max_bytes = int(max(1.0, max_seconds) * SAMPLE_RATE * SAMPLE_BYTES)
        self._pipeline: Gst.Pipeline | None = None
        self._bus: Gst.Bus | None = None
        self._bus_watch = 0
        self._lock = threading.Lock()
        self._pcm = bytearray()
        self._peak_rms = 0.0
        self._recording = False
        self._started_at = 0.0
        self._using_override = bool((os.environ.get("PODFLOW_AUDIO_SRC") or "").strip())

    @property
    def is_recording(self) -> bool:
        return self._recording

    @property
    def elapsed(self) -> float:
        if not self._recording:
            return 0.0
        return max(0.0, time.monotonic() - self._started_at)

    def start(self) -> bool:
        if self._recording:
            return True
        if not Gst.is_initialized():
            Gst.init(None)

        pipeline = self._build_pipeline()
        if pipeline is None:
            self.emit("error", _("Nenhum microfone disponível neste dispositivo."))
            return False

        with self._lock:
            self._pcm.clear()
            self._peak_rms = 0.0

        bus = pipeline.get_bus()
        bus.add_signal_watch()
        self._bus_watch = bus.connect("message", self._on_bus_message)
        self._bus = bus
        self._pipeline = pipeline

        ret = pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            self._teardown()
            self.emit("error", _("Não foi possível iniciar a gravação do microfone."))
            return False

        self._recording = True
        self._started_at = time.monotonic()
        self.emit("state-changed", True)
        return True

    def stop(self) -> RecordedClip | None:
        if not self._recording:
            return None
        self._recording = False
        self._teardown()
        with self._lock:
            pcm = bytes(self._pcm)
            peak_rms = self._peak_rms
            self._pcm.clear()
        self.emit("level", 0.0)
        self.emit("state-changed", False)
        if not pcm:
            return None
        duration = len(pcm) / (SAMPLE_RATE * SAMPLE_BYTES)
        rms = max(peak_rms, _pcm_rms(pcm))
        has_speech = self._using_override or (duration >= MIN_SPEECH_SECONDS and rms >= MIN_SPEECH_RMS)
        return RecordedClip(
            wav_bytes=_pcm_to_wav(pcm),
            duration=duration,
            peak_rms=rms,
            has_speech=has_speech,
        )

    def cancel(self) -> None:
        if not self._recording and self._pipeline is None:
            return
        self._recording = False
        self._teardown()
        with self._lock:
            self._pcm.clear()
            self._peak_rms = 0.0
        self.emit("level", 0.0)
        self.emit("state-changed", False)

    def _build_pipeline(self) -> Gst.Pipeline | None:
        for src_name in _audio_source_candidates():
            src = Gst.ElementFactory.make(src_name, "src")
            if src is None:
                continue
            pipeline = Gst.Pipeline.new("podflow-voice-recorder")
            convert = Gst.ElementFactory.make("audioconvert", "convert")
            resample = Gst.ElementFactory.make("audioresample", "resample")
            level = Gst.ElementFactory.make("level", "level")
            capsfilter = Gst.ElementFactory.make("capsfilter", "caps")
            sink = Gst.ElementFactory.make("appsink", "sink")
            if not all((pipeline, convert, resample, capsfilter, sink)):
                return None

            caps = Gst.Caps.from_string(
                f"audio/x-raw,format=S16LE,channels=1,rate={SAMPLE_RATE}")
            capsfilter.set_property("caps", caps)
            sink.set_property("emit-signals", True)
            sink.set_property("sync", False)
            sink.set_property("drop", False)
            sink.set_property("max-buffers", 64)
            sink.connect("new-sample", self._on_new_sample)

            elements = [src, convert, resample]
            if level is not None:
                level.set_property("interval", 60_000_000)
                level.set_property("post-messages", True)
                elements.append(level)
            elements.extend((capsfilter, sink))

            for el in elements:
                pipeline.add(el)
            ok = True
            for first, second in zip(elements, elements[1:]):
                if not first.link(second):
                    ok = False
                    break
            if ok:
                return pipeline
            pipeline.set_state(Gst.State.NULL)
        return None

    def _on_new_sample(self, sink: Gst.Element) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        if buf is None:
            return Gst.FlowReturn.OK
        data = buf.extract_dup(0, buf.get_size())
        if not data:
            return Gst.FlowReturn.OK
        with self._lock:
            remaining = self._max_bytes - len(self._pcm)
            if remaining <= 0:
                return Gst.FlowReturn.EOS
            chunk = data[:remaining]
            self._pcm.extend(chunk)
        return Gst.FlowReturn.OK

    def _on_bus_message(self, _bus: Gst.Bus, message: Gst.Message) -> None:
        mtype = message.type
        if mtype == Gst.MessageType.ELEMENT:
            struct = message.get_structure()
            if struct is not None and struct.get_name() == "level":
                rms_list = struct.get_value("rms")
                if rms_list:
                    db = float(max(rms_list))
                    linear = 10.0 ** (db / 20.0) if math.isfinite(db) else 0.0
                    with self._lock:
                        if linear > self._peak_rms:
                            self._peak_rms = linear
                    self.emit("level", _peak_db_to_level(db))
        elif mtype == Gst.MessageType.ERROR:
            err, _dbg = message.parse_error()
            log.warning("Erro na gravação de áudio: %s", err.message)
            self._recording = False
            self._teardown()
            self.emit("level", 0.0)
            self.emit("state-changed", False)
            self.emit("error", err.message)

    def _teardown(self) -> None:
        bus, watch = self._bus, self._bus_watch
        self._bus, self._bus_watch = None, 0
        if bus is not None:
            if watch:
                bus.disconnect(watch)
            bus.remove_signal_watch()
        pipeline = self._pipeline
        self._pipeline = None
        if pipeline is not None:
            pipeline.set_state(Gst.State.NULL)


class RecordingPlayer:
    """Plays back a recorded WAV clip in memory without touching the podcast queue."""

    def __init__(self, playback=None):
        self.playback = playback
        self._player: AudioPlayer | None = None
        self._file = None
        self._finished = None

    @property
    def is_playing(self) -> bool:
        return self._player is not None

    def play(self, wav_bytes: bytes, finished=None) -> None:
        self.stop()
        if not wav_bytes:
            if finished:
                finished(True)
            return
        self._finished = finished
        try:
            self._file = tempfile.NamedTemporaryFile(suffix=".wav")
            self._file.write(wav_bytes)
            self._file.flush()
            self._player = AudioPlayer()
            self._player.connect("eos", lambda *_: self.stop())
            self._player.connect("error", lambda *_: self.stop(failed=True))
            if self.playback is not None:
                self._player.set_volume(self.playback.volume)
                self.playback.set_speaking(True)
            self._player.load(Path(self._file.name).as_uri())
        except Exception:
            self.stop(failed=True)

    def stop(self, failed: bool = False) -> None:
        if self._player is not None:
            self._player.shutdown()
            self._player = None
            if self.playback is not None:
                self.playback.set_speaking(False)
        if self._file is not None:
            self._file.close()
            self._file = None
        if self._finished is not None:
            cb, self._finished = self._finished, None
            cb(failed)

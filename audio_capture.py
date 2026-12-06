import queue

import numpy as np
import sounddevice as sd

TARGET_SAMPLE_RATE = 16000
BLOCK_DURATION_S = 0.1  # 100ms chunks for Gemini Transcribe Live


def list_input_devices():
    for idx, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0:
            print(f"[{idx}] {d['name']}  (in={d['max_input_channels']}, sr={d['default_samplerate']:.0f})")


def find_input_device(name_hint="BlackHole"):
    for idx, d in enumerate(sd.query_devices()):
        if name_hint.lower() in d["name"].lower() and d["max_input_channels"] > 0:
            return idx, d
    return None, None


def _resample_to_16k(mono_f32, orig_sr):
    if orig_sr == TARGET_SAMPLE_RATE:
        return mono_f32
    duration = len(mono_f32) / orig_sr
    target_len = max(1, int(round(duration * TARGET_SAMPLE_RATE)))
    src_idx = np.arange(len(mono_f32))
    dst_idx = np.linspace(0, len(mono_f32) - 1, num=target_len)
    return np.interp(dst_idx, src_idx, mono_f32)


class AudioCapture:
    """Captures audio from a chosen input device and hands out 16kHz mono PCM16 chunks."""

    def __init__(self, device_index):
        self.device_index = device_index
        device_info = sd.query_devices(device_index)
        self.orig_sr = int(device_info["default_samplerate"])
        self.channels = min(2, device_info["max_input_channels"])
        self._chunk_queue = queue.Queue(maxsize=30)
        self._stream = None

    def _callback(self, indata, frames, time_info, status):
        # Occasional overflow/underflow (status != 0) is normal for a virtual
        # loopback device and does not indicate a real problem here.
        mono = indata.mean(axis=1) if indata.shape[1] > 1 else indata[:, 0]
        try:
            self._chunk_queue.put_nowait(mono.copy())
        except queue.Full:
            # Favor current audio during reconnects, and bound memory usage.
            try:
                self._chunk_queue.get_nowait()
            except queue.Empty:
                pass
            self._chunk_queue.put_nowait(mono.copy())

    def start(self):
        blocksize = int(self.orig_sr * BLOCK_DURATION_S)
        self._stream = sd.InputStream(
            device=self.device_index,
            channels=self.channels,
            samplerate=self.orig_sr,
            blocksize=blocksize,
            dtype="float32",
            callback=self._callback,
        )
        self._stream.start()

    def stop(self):
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()

    def get_pcm16_chunk(self, timeout=1.0):
        """Blocking call, safe to run in a worker thread/executor."""
        try:
            mono_f32 = self._chunk_queue.get(timeout=timeout)
        except queue.Empty:
            return None
        resampled = _resample_to_16k(mono_f32, self.orig_sr)
        pcm16 = np.clip(resampled * 32767.0, -32768, 32767).astype(np.int16)
        return pcm16.tobytes()

    def discard_pending(self):
        while True:
            try:
                self._chunk_queue.get_nowait()
            except queue.Empty:
                return

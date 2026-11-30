"""Audio encoding for listeners. Opus via a tiny ctypes binding to libopus (no Python
package needed, just `libopus0`), with raw 16-bit PCM as a fallback."""
import ctypes
import ctypes.util

import numpy as np

OPUS_APPLICATION_AUDIO = 2049
OPUS_SET_BITRATE_REQUEST = 4002
OPUS_SET_COMPLEXITY_REQUEST = 4010


def _load():
    name = ctypes.util.find_library("opus")
    for cand in filter(None, [name, "libopus.so.0", "libopus.so", "libopus.dll", "libopus-0.dll", "opus.dll"]):
        try:
            return ctypes.CDLL(cand)
        except OSError:
            continue
    return None


_lib = _load()


class OpusEncoder:
    FRAME = 960  # 20 ms at 48 kHz

    def __init__(self, rate=48000, channels=2, bitrate=96000):
        if _lib is None:
            raise RuntimeError("libopus not found")
        err = ctypes.c_int()
        _lib.opus_encoder_create.restype = ctypes.c_void_p
        self.enc = _lib.opus_encoder_create(rate, channels, OPUS_APPLICATION_AUDIO, ctypes.byref(err))
        if err.value != 0 or not self.enc:
            raise RuntimeError(f"opus_encoder_create failed ({err.value})")
        _lib.opus_encoder_ctl(ctypes.c_void_p(self.enc), OPUS_SET_BITRATE_REQUEST, ctypes.c_int(int(bitrate)))
        _lib.opus_encoder_ctl(ctypes.c_void_p(self.enc), OPUS_SET_COMPLEXITY_REQUEST, ctypes.c_int(5))
        _lib.opus_encode.restype = ctypes.c_int
        self.ch = channels
        self.out = ctypes.create_string_buffer(4000)
        self.pending = np.zeros(0, np.int16)

    def encode(self, interleaved_i16):
        """Feed interleaved int16 samples; returns a list of Opus packets (20 ms each)."""
        self.pending = np.concatenate((self.pending, interleaved_i16))
        step = self.FRAME * self.ch
        packets = []
        while len(self.pending) >= step:
            frame = np.ascontiguousarray(self.pending[:step])
            self.pending = self.pending[step:]
            n = _lib.opus_encode(ctypes.c_void_p(self.enc),
                                 frame.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
                                 self.FRAME, self.out, len(self.out))
            if n > 0:
                packets.append(self.out.raw[:n])
        return packets

    def __del__(self):
        try:
            if _lib is not None and self.enc:
                _lib.opus_encoder_destroy(ctypes.c_void_p(self.enc))
        except Exception:
            pass


def opus_available():
    return _lib is not None


def to_i16(st, gain=0.8):
    return np.clip(st * (gain * 32767.0), -32767, 32767).astype(np.int16)

"""Noise reduction for Guitar Monitor takes.

Learns the noise (hiss, 60 Hz hum, buzz) from the quietest moments of the take, then turns each
frequency band down only while it holds nothing louder than that noise (a spectral gate).
The original file is never changed: a new "<name>_denoised.wav" is written next to it.

Run on its own:  py denoise.py take.wav [out.wav] [reduction_db]
"""
import os
import sys
import wave

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

N = 2048                 # FFT size (46 ms at 44.1 kHz)
HOP = N // 4             # 75 % overlap
PAD = N - HOP            # virtual silence before the file, so the first samples get full overlap too
CTX = 3                  # frames of look-around when smoothing the gate (~35 ms each side)
BATCH = 256              # frames per batch (~3 s of audio), keeps memory small for long takes
SPREAD = 1.2             # gate threshold = noise level + 1.2 x its spread ...
MIN_MARGIN = 4.0         # ... but at least 4 dB above it (steady hum has almost no spread)
KNEE = 6.0               # the gate opens gradually over this many dB above the threshold
# sqrt-Hann for analysis and synthesis: their product is a Hann window, which sums to 2 at 75 % overlap.
WIN = np.sqrt(0.5 - 0.5 * np.cos(2 * np.pi * np.arange(N) / N)).astype(np.float32)


class _Reader:
    def __init__(self, w):
        self.w, self.n, self.ch = w, w.getnframes(), w.getnchannels()

    def read(self, start, count):
        """Samples [start, start + count) as float32 (count, ch); zeros outside the file."""
        out = np.zeros((count, self.ch), np.float32)
        a, b = max(0, start), min(self.n, start + count)
        if b > a:
            self.w.setpos(a)
            data = np.frombuffer(self.w.readframes(b - a), "<i2").reshape(-1, self.ch)
            out[a - start:a - start + len(data)] = data / 32768.0
        return out


def _box(a, r, axis):
    """Moving average of width 2r+1 along one axis (edges padded with the edge value)."""
    if r <= 0:
        return a
    a = np.moveaxis(a, axis, 0)
    p = np.concatenate([np.repeat(a[:1], r, 0), a, np.repeat(a[-1:], r, 0)], 0)
    c = np.concatenate([np.zeros_like(p[:1], dtype=np.float64), np.cumsum(p, 0, dtype=np.float64)], 0)
    out = (c[2 * r + 1:] - c[:-2 * r - 1]) / (2 * r + 1)
    return np.moveaxis(out.astype(np.float32), 0, axis)


def _level_db(frames):
    """frames (F, ch, N) -> spectra (F, ch, B) and their channel-averaged magnitude in dB (F, B)."""
    X = np.fft.rfft(frames * WIN, axis=-1)
    return X, 20 * np.log10(np.abs(X).mean(axis=1) + 1e-9)


def _noise_threshold(rd):
    """Per-frequency gate threshold (dB) learned from the quietest ~10 % of the take."""
    n = rd.n
    nb = n // HOP
    if nb < 12:
        raise ValueError("This take is too short to denoise.")
    be = np.zeros(nb)
    step = HOP * 2048
    for s in range(0, nb * HOP, step):
        x = rd.read(s, min(step, nb * HOP - s)).mean(axis=1)
        be[s // HOP:s // HOP + len(x) // HOP] = (x.reshape(-1, HOP) ** 2).sum(axis=1)
    energy = np.convolve(be, np.ones(4), "valid")          # one value per full N-sample frame
    starts = np.nonzero(energy > N * 1e-10)[0]               # skip pure digital silence
    if len(starts) < 8:
        raise ValueError("This take is silent, so there's nothing to denoise.")
    k = int(np.clip(0.1 * len(starts), 8, 300))
    quiet = starts[np.argpartition(energy[starts], k - 1)[:k]]
    frames = np.stack([rd.read(int(i) * HOP, N).T for i in quiet])  # (k, ch, N)
    _, db = _level_db(frames)
    return db.mean(axis=0) + np.maximum(SPREAD * db.std(axis=0), MIN_MARGIN)


def denoise_file(src, dst, reduction_db=24.0, progress=None):
    with wave.open(src, "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError("Only 16-bit WAV takes can be denoised.")
        rd = _Reader(w)
        sr, ch, n = w.getframerate(), rd.ch, rd.n
        thresh = _noise_threshold(rd)
        floor = 10 ** (-reduction_db / 20)
        rumble = np.fft.rfftfreq(N, 1 / sr) < 40              # below the lowest guitar note: always cut
        total = -(-(PAD + n) // HOP)                          # frames needed to cover the whole file
        tmp = dst + ".part"
        with wave.open(tmp, "wb") as out:
            out.setnchannels(ch)
            out.setsampwidth(2)
            out.setframerate(sr)
            carry = np.zeros((3, HOP, ch), np.float32)
            written = 0
            for j0 in range(0, total, BATCH):
                f = min(total, j0 + BATCH) - j0
                seg = rd.read((j0 - CTX) * HOP - PAD, (f + 2 * CTX - 1) * HOP + N)
                frames = sliding_window_view(seg, N, axis=0)[::HOP]       # (f + 2*CTX, ch, N)
                X, db = _level_db(frames)
                gate = np.clip((db - thresh) / KNEE, 0.0, 1.0)            # soft knee above the threshold
                gate = _box(_box(gate, CTX, 0), 1, 1)[CTX:CTX + f]       # smooth in time and frequency
                gain = floor + (1.0 - floor) * gate
                gain[:, rumble] = floor
                y = np.fft.irfft(X[CTX:CTX + f] * gain[:, None, :], n=N, axis=-1) * WIN  # (f, ch, N)
                y = y.transpose(0, 2, 1).reshape(f, 4, HOP, ch)
                blocks = np.zeros((f + 3, HOP, ch), np.float32)
                for q in range(4):                                       # overlap-add
                    blocks[q:q + f] += y[:, q]
                blocks[:3] += carry
                carry = blocks[f:f + 3].copy()
                pcm = blocks[max(0, 3 - j0):f].reshape(-1, ch)[:n - written] * 0.5
                out.writeframes(np.clip(np.round(pcm * 32768.0), -32768, 32767).astype("<i2").tobytes())
                written += len(pcm)
                if progress:
                    progress((j0 + f) / total)
    os.replace(tmp, dst)
    return dst


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    source = sys.argv[1]
    target = sys.argv[2] if len(sys.argv) > 2 else os.path.splitext(source)[0] + "_denoised.wav"
    amount = float(sys.argv[3]) if len(sys.argv) > 3 else 24.0
    try:
        denoise_file(source, target, amount, progress=lambda p: print(f"progress {p:.3f}", flush=True))
    except Exception as e:  # reported to the web page by guitar_web.py
        print(f"error {e}", flush=True)
        sys.exit(1)
    print("done", flush=True)

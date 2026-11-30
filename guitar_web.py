"""Guitar Monitor - web interface.

Starts the live guitar monitor and serves a control page at http://127.0.0.1:8765
(Guitar Monitor.bat runs this and opens the page). Recordings are saved in ./recordings:
a WAV per take, plus an MP4 video when the camera is switched on.

    py guitar_web.py [--port 8765] [--no-browser]
"""
import argparse
import ctypes
import datetime
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import wave
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import numpy as np
import sounddevice as sd

import camera as cam
import pocket_monitor as pm

HERE = os.path.dirname(os.path.abspath(__file__))
REC_DIR = os.path.join(HERE, "recordings")
UI_FILE = os.path.join(HERE, "guitar_monitor_ui.html")
DENOISE_SCRIPT = os.path.join(HERE, "denoise.py")
SETTINGS_FILE = os.path.join(HERE, "settings.json")  # volume, mode and devices, remembered between runs
DEFAULT_PORT = 8765

# "low": straight to the drivers (~8 ms, other PC sound is paused while it runs).
# "shared": through the Windows mixer (~55 ms, YouTube etc. still play).
MODES = {"low": ("wdm-ks", "wasapi", "mme"), "shared": ("wasapi", "mme")}
SKIP_IN = ("stereo mix", "sound mapper", "primary sound capture", "what u hear")
SKIP_OUT = ("sound mapper", "primary sound driver")
SAFE_NAME = re.compile(r"^[\w\-. ()]+\.(wav|mp4)$", re.IGNORECASE)
TYPES = {".wav": "audio/wav", ".mp4": "video/mp4"}


# --------------------------------------------------------------------------- devices
def devices_for(api_name):
    api = pm.hostapi_index(api_name)
    if api is None:
        return [], []
    devs = sd.query_devices()
    ins = [i for i, d in enumerate(devs) if d["hostapi"] == api and d["max_input_channels"] > 0
           and not any(s in d["name"].lower() for s in SKIP_IN)]
    outs = [i for i, d in enumerate(devs) if d["hostapi"] == api and d["max_output_channels"] > 0
            and not any(s in d["name"].lower() for s in SKIP_OUT)]
    return ins, outs


def auto_input(api_name):
    ins, _ = devices_for(api_name)
    devs = sd.query_devices()
    for kw in pm.KEYWORDS:  # the analog Line In (blue jack)
        for i in ins:
            if kw in devs[i]["name"].lower():
                return i
    return None


def auto_output(api_name, in_dev):
    try:
        return pm.pick_output(None, pm.hostapi_index(api_name), in_dev)
    except SystemExit as e:  # pick_output reports problems with SystemExit for the CLI
        raise RuntimeError(str(e))


def by_name(indices, name):
    devs = sd.query_devices()
    return next((i for i in indices if devs[i]["name"] == name), None)


class _IoCounters(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes", "OtherBytes")]


class _BasicLimits(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32), ("SchedulingClass", ctypes.c_uint32)]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [("Basic", _BasicLimits), ("Io", _IoCounters), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


_child_job = None


def tie_to_us(proc):
    """Put a child process in a Windows job that is killed when Guitar Monitor exits in any way
    (page closed, Quit, console window closed, crash), so nothing is left running in the background."""
    global _child_job
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = ctypes.c_void_p
        k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        if _child_job is None:
            job = k32.CreateJobObjectW(None, None)
            info = _ExtendedLimits()
            info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not job or not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                return False
            _child_job = job
        return bool(k32.AssignProcessToJobObject(_child_job, int(proc._handle)))
    except Exception:
        return False


def recycle(path):
    """Move a file to the Recycle Bin (so a deleted take can be restored)."""
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]

    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
    op = SHFILEOPSTRUCTW(None, FO_DELETE, os.path.abspath(path) + "\0", None,
                         FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI, False, None, None)
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc != 0 or op.fAnyOperationsAborted:
        raise OSError(f"Windows could not move it to the Recycle Bin (code {rc})")


# --------------------------------------------------------------------------- tuner + metronome sound
def detect_pitch(x, sr, fmin=63.0, fmax=1400.0, threshold=0.15):
    """YIN pitch detection on a mono block. Returns Hz, or None if there's no clear single note.
    fmin 63 Hz covers drop-C (65 Hz) but stays above 60 Hz mains hum."""
    x = x.astype(np.float64) - float(np.mean(x))
    n = len(x)
    tau_max = min(int(sr / fmin) + 2, n // 2)
    tau_min = max(2, int(sr / fmax))
    w = n - tau_max
    taus = np.arange(tau_max + 1)
    cs = np.concatenate(([0.0], np.cumsum(x * x)))
    energy = cs[w] + (cs[taus + w] - cs[taus])
    size = 1 << int(np.ceil(np.log2(n + w)))
    acf = np.fft.irfft(np.fft.rfft(x, size) * np.conj(np.fft.rfft(x[:w], size)), size)[:tau_max + 1]
    d = energy - 2.0 * acf
    d[0] = 0.0
    cmnd = np.ones(tau_max + 1)
    cmnd[1:] = d[1:] * taus[1:] / np.maximum(np.cumsum(d[1:]), 1e-12)
    below = np.nonzero(cmnd[tau_min:tau_max] < threshold)[0]
    if len(below) == 0:
        return None
    tau = int(below[0]) + tau_min
    while tau + 1 < tau_max and cmnd[tau + 1] < cmnd[tau]:
        tau += 1
    a, b, c = cmnd[tau - 1], cmnd[tau], cmnd[tau + 1]
    denom = a - 2.0 * b + c
    shift = 0.5 * (a - c) / denom if abs(denom) > 1e-12 else 0.0
    return sr / (tau + shift)


_HUM_FIT = {}


def remove_hum(x, sr, mains=60.0, harmonics=4):
    """Subtract the best-fitting 60/120/180/240 Hz hum (the pedal's ground-loop buzz) from a block.
    Without this, a string that has rung down below the hum level reads as a wrong low note."""
    key = (len(x), sr, mains, harmonics)
    if key not in _HUM_FIT:
        if len(_HUM_FIT) > 8:
            _HUM_FIT.clear()
        t = np.arange(len(x)) / sr
        m = np.column_stack([f(2 * np.pi * mains * h * t) for h in range(1, harmonics + 1) for f in (np.sin, np.cos)])
        _HUM_FIT[key] = (m, np.linalg.pinv(m))
    m, pinv = _HUM_FIT[key]
    x = x.astype(np.float64) - float(np.mean(x))
    return x - m @ (pinv @ x)


def make_click(sr, freq, dur=0.04):
    t = np.arange(int(sr * dur)) / sr
    env = np.exp(-t / 0.006) * np.minimum(1.0, t / 0.0005)
    return (0.5 * np.sin(2 * np.pi * freq * t) * env).astype(np.float32)  # ~ -11 dBFS at 60 % volume


# --------------------------------------------------------------------------- audio engine
class Engine:
    def __init__(self):
        self.lock = threading.RLock()
        self.stream = None
        self.info = None
        self.error = None
        self.notice = None
        self.mode = "low"
        self.want_in = "auto"
        self.want_out = "auto"
        self.gain = 1.0
        self.muted = False
        self.recorder = None
        self.play = None
        self.xruns = 0
        self.level = 0.0
        self.clip_at = 0.0
        self.last_active = time.time()  # last time the guitar was audible (for the idle auto-quit)
        self.last_saved = None
        self.denoise_job = None   # take being cleaned up right now
        self.denoise_done = None  # result of the last clean-up, for the page's message
        # Camera (optional): while it's on, every take also gets an MP4 with picture and sound.
        self.cam = cam.Camera(tie_to_us)
        self.camera_on = False
        self.video_jobs = {}      # MP4s being put together after a take: name -> thread
        self.video_done = None    # result of the last one, for the page's message
        self._acc = 0.0
        self._map = [0, 1]
        # Metronome: clicks are mixed into the output stream, so they also work in low-latency
        # mode (where the browser can't reach the speakers) and are never recorded.
        self.metro_on = False
        self.bpm = 100
        self.beats = 4
        self.metro_vol = 0.6
        self.metro_accent = False  # louder, higher click on beat 1 (optional)
        self.metro_beat = 0
        self.metro_count = 0
        self._sr = 44100
        self._m_next = 0.0
        self._m_beat = 0
        self._m_wave = None
        self._m_wpos = 0
        self._clicks = (make_click(44100, 1760), make_click(44100, 1175) * 0.7)
        # Tuner: the audio thread hands mono blocks to a separate pitch-detection thread.
        self.tuner_on = False
        self.tuner_freq = None
        self._tq = deque(maxlen=96)
        self._load_settings()
        threading.Thread(target=self._meter_loop, daemon=True).start()
        threading.Thread(target=self._tuner_loop, daemon=True).start()

    def _load_settings(self):
        try:
            with open(SETTINGS_FILE, encoding="utf-8") as f:
                s = json.load(f)
            self.gain = max(0.0, min(4.0, float(s.get("gain", self.gain))))
            self.mode = s.get("mode") if s.get("mode") in MODES else self.mode
            self.want_in = str(s.get("input", self.want_in))
            self.want_out = str(s.get("output", self.want_out))
            self.bpm = max(30, min(250, int(s.get("bpm", self.bpm))))
            self.beats = int(s.get("beats", self.beats)) if int(s.get("beats", self.beats)) in range(1, 13) else 4
            self.metro_vol = max(0.0, min(3.0, float(s.get("click_volume", self.metro_vol))))
            self.metro_accent = bool(s.get("accent", self.metro_accent))
            self.camera_on = bool(s.get("camera", self.camera_on))
            self.cam.want = str(s.get("camera_device", self.cam.want))
        except (OSError, ValueError, TypeError):
            pass

    def save_settings(self):
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump({"gain": self.gain, "mode": self.mode, "input": self.want_in, "output": self.want_out,
                           "bpm": self.bpm, "beats": self.beats, "click_volume": self.metro_vol,
                           "accent": self.metro_accent, "camera": self.camera_on,
                           "camera_device": self.cam.want}, f, indent=2)
        except OSError:
            pass

    # ---- audio thread
    def _callback(self, indata, outdata, frames, time_info, status):
        if status:
            self.xruns += 1
        pk = float(np.abs(indata).max())
        if pk > self._acc:
            self._acc = pk
        if self.tuner_on:
            self._tq.append(indata.mean(axis=1))
        out = indata[:, self._map] * (0.0 if self.muted else self.gain)
        pb = self.play
        if pb is not None:
            n = min(frames, len(pb.data) - pb.pos)
            if n > 0:  # takes follow the volume slider too (but not mute), so they match the live level
                out[:n] += pb.data[pb.pos:pb.pos + n] * self.gain
                pb.pos += n
            if pb.pos >= len(pb.data):
                self.play = None
        if self.metro_on:
            out += self._render_metro(frames)[:, None] * self.metro_vol
        np.clip(out, -1.0, 1.0, out=out)
        outdata[:] = out
        rec = self.recorder
        if rec is not None and rec.active:
            rec.push(indata)

    def _render_metro(self, frames):
        """Clicks for one audio block (mono). Timing is counted in samples, so it doesn't drift."""
        buf = np.zeros(frames, np.float32)
        if self._m_wave is not None:  # finish a click that started near the end of the last block
            w, p = self._m_wave, self._m_wpos
            n = min(frames, len(w) - p)
            buf[:n] += w[p:p + n]
            self._m_wave, self._m_wpos = (w, p + n) if p + n < len(w) else (None, 0)
        period = 60.0 / self.bpm * self._sr
        t = self._m_next
        while t < frames:
            i = int(t)
            w = self._clicks[0] if (self.metro_accent and self._m_beat == 0 and self.beats > 1) else self._clicks[1]
            n = min(frames - i, len(w))
            buf[i:i + n] += w[:n]
            if n < len(w):
                self._m_wave, self._m_wpos = w, n
            self.metro_beat = self._m_beat
            self.metro_count += 1
            self._m_beat = (self._m_beat + 1) % max(1, self.beats)
            t += period
        self._m_next = t - frames
        return buf

    def set_metronome(self, on=None, bpm=None, beats=None, volume=None, accent=None):
        if bpm is not None:
            self.bpm = max(30, min(250, int(round(float(bpm)))))
        if beats is not None and int(beats) in range(1, 13):
            self.beats = int(beats)
            if self._m_beat >= self.beats:
                self._m_beat = 0
        if volume is not None:
            self.metro_vol = max(0.0, min(3.0, float(volume)))  # 300 %: about where the plain click reaches full scale
        if accent is not None:
            self.metro_accent = bool(accent)
        if on is not None:
            if on and not self.metro_on:  # start on the downbeat, right away
                self._m_next, self._m_beat, self._m_wave = 0.0, 0, None
            self.metro_on = bool(on)
        self.save_settings()

    def _tuner_loop(self):
        recent = deque(maxlen=3)
        floor = 1.0
        last_hit = 0.0
        while True:
            time.sleep(0.08)
            if not self.tuner_on or self.stream is None:
                self.tuner_freq = None
                recent.clear()
                continue
            blocks = list(self._tq)
            if not blocks:
                continue
            x = np.concatenate(blocks)[-4096:]
            if len(x) < 2048:
                continue
            x = remove_hum(x, self._sr)
            rms = float(np.sqrt(np.mean(x * x)))
            floor = min(floor * 1.004, max(rms, 1e-6))  # noise floor: follows quiet moments, rises slowly
            f = detect_pitch(x, self._sr) if rms > max(0.0015, floor * 2.0) else None
            now = time.time()
            if f:
                recent.append(f)
                self.tuner_freq = float(np.median(recent))
                last_hit = now
            elif now - last_hit > 0.4:
                self.tuner_freq = None
                recent.clear()

    def _meter_loop(self):
        while True:
            time.sleep(0.05)
            lvl, self._acc = self._acc, 0.0
            self.level = lvl
            if lvl > 0.016:  # about -36 dBFS: clearly playing, well above hum and hiss
                self.last_active = time.time()
            if lvl >= 0.98:
                self.clip_at = time.time()

    # ---- control
    def start(self, mode=None, inp=None, out=None):
        with self.lock:
            self._close()
            if self.error and "no Line In" in self.error:
                sd._terminate()   # the cable may have been plugged in since the last try: look at the devices again
                sd._initialize()
            if mode in MODES:
                self.mode = mode
            if inp is not None:
                self.want_in = inp
            if out is not None:
                self.want_out = out
            if mode is not None or inp is not None or out is not None:
                self.save_settings()
            self.error = self.notice = None
            self.xruns = 0
            apis = MODES[self.mode]
            problems = []
            for api_name in apis:
                if pm.hostapi_index(api_name) is None:
                    continue
                primary = api_name == apis[0]
                try:
                    ins, outs = devices_for(api_name)
                    in_dev = by_name(ins, self.want_in) if primary and self.want_in != "auto" else None
                    if in_dev is None:
                        in_dev = auto_input(api_name)
                    if in_dev is None:
                        problems.append("no Line In input found")
                        break
                    out_dev = by_name(outs, self.want_out) if primary and self.want_out != "auto" else None
                    if out_dev is None:
                        out_dev = auto_output(api_name, in_dev)
                    args = SimpleNamespace(samplerate=None, latency=None, blocksize=0)
                    stream, in_ch, out_ch, sr = pm.open_stream(in_dev, out_dev, api_name, args, self._callback)
                    self._map = [min(c, in_ch - 1) for c in range(out_ch)]
                    self._sr = sr
                    self._clicks = (make_click(sr, 1760), make_click(sr, 1175) * 0.7)
                    self._m_next, self._m_beat, self._m_wave = 0.0, 0, None
                    self._tq.clear()
                    stream.start()
                    devs = sd.query_devices()
                    self.stream = stream
                    self.info = {
                        "api": api_name, "input": devs[in_dev]["name"], "output": devs[out_dev]["name"],
                        "sr": int(sr), "in_ch": in_ch, "out_ch": out_ch,
                        "latency_ms": round((stream.latency[0] + stream.latency[1]) * 1000),
                    }
                    if not primary:
                        why = f" (Windows said: {problems[0].split(': ', 1)[-1]})" if problems else ""
                        self.notice = ("Low-latency mode couldn't get the speakers, so it's running in play-along "
                                       "mode" + why + ". Another app has them open, even if it's paused: "
                                       "Media Player, a YouTube tab, Spotify or Discord are the usual ones. "
                                       "Close it, then click Low latency to try again.")
                    return True
                except Exception as e:
                    problems.append(f"{api_name}: {str(e).split(' [')[0]}")
            self.error = "Couldn't start the audio: " + "; ".join(problems or ["no audio API available"])
            if any("no Line In" in p for p in problems):
                self.error += ". Is the cable in the blue jack and set to Line In? You can also pick an input below."
            return False

    def _close(self):
        self.stop_recording()
        self.play = None
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
        self.stream = None
        self.info = None

    def stop(self):
        with self.lock:
            self._close()
            self.notice = None

    def refresh_devices(self):
        with self.lock:
            was_running = self.stream is not None
            self._close()
            sd._terminate()
            sd._initialize()
            if was_running:
                self.start()

    def start_recording(self):
        with self.lock:
            if self.stream is None:
                raise RuntimeError("Start the monitor first.")
            if self.recorder is None or not self.recorder.active:
                rec = pm.Recorder(REC_DIR, self.info["sr"], self.info["in_ch"])
                rec.start()
                rec.video = False
                if self.camera_on and self.cam.state == "on":
                    sr = rec.samplerate
                    rec.video = self.cam.start_video(rec.path[:-4] + ".video.part", lambda: rec.frames / sr)
                self.recorder = rec
            return os.path.basename(self.recorder.path)

    def stop_recording(self):
        with self.lock:
            if self.recorder is not None and self.recorder.active:
                rec = self.recorder
                path = rec.stop()
                self.last_saved = os.path.basename(path)
                v = self.cam.stop_video(rec.frames / rec.samplerate)
                if v is not None:
                    name = self.last_saved[:-4] + ".mp4"
                    t = threading.Thread(target=self._finish_video, args=(v, path, name), daemon=True)
                    self.video_jobs[name] = t
                    t.start()
                return self.last_saved
            return None

    def restart_recording(self):
        """Throw the take being recorded away (WAV to the Recycle Bin, unfinished video deleted)
        and start a new one right away."""
        with self.lock:
            rec = self.recorder
            if rec is None or not rec.active:
                raise RuntimeError("Nothing is being recorded.")
            rec.stop()
            v = self.cam.stop_video(0)
            if v is not None:
                try:
                    v.proc.kill()
                except OSError:
                    pass
                v.thread.join()
                try:
                    os.remove(v.path)
                except OSError:
                    pass
            # before the new take starts: within the same second it gets the same file name
            recycle(rec.path)
            return self.start_recording()

    def _finish_video(self, v, wav, name):
        """After a take: wait for the last video frames, then join picture and sound into the MP4."""
        err = None
        try:
            v.thread.join()
            if v.error:
                raise RuntimeError(v.error)
            if v.written == 0:
                raise RuntimeError("the camera sent no picture")
            cam.mux(v.path, wav, os.path.join(REC_DIR, name))
        except Exception as e:
            err = str(e)
        finally:
            try:
                os.remove(v.path)
            except OSError:
                pass
        self.video_done = {"name": name, "error": err, "at": time.time()}
        self.video_jobs.pop(name, None)

    def wait_for_videos(self, timeout=120):
        end = time.time() + timeout
        for t in list(self.video_jobs.values()):
            t.join(max(0.1, end - time.time()))

    def set_camera(self, on=None, device=None):
        if self.cam.video is not None:
            raise RuntimeError("Stop recording before changing the camera.")
        if on and cam.ffmpeg_exe() is None:
            raise RuntimeError(cam.INSTALL_HINT)
        changed = device is not None and str(device) != self.cam.want
        if device is not None:
            self.cam.want = str(device)
        if on is not None:
            self.camera_on = bool(on)
        if not self.camera_on:
            self.cam.close()
        elif on or changed or self.cam.state in ("off", "error"):
            self.cam.open()
        self.save_settings()

    def play_take(self, name):
        with self.lock:
            if self.stream is None:
                raise RuntimeError("Monitor is stopped; the page plays it directly instead.")
            path = take_path(name)
            if not path.lower().endswith(".wav"):
                raise RuntimeError("Videos play on the page.")
            with wave.open(path, "rb") as w:
                if w.getsampwidth() != 2:
                    raise RuntimeError("Only 16-bit WAV files can be played here.")
                ch, rate = w.getnchannels(), w.getframerate()
                raw = w.readframes(w.getnframes())
            data = np.frombuffer(raw, dtype="<i2").astype(np.float32).reshape(-1, ch) / 32768.0
            sr, out_ch = self.info["sr"], self.info["out_ch"]
            if rate != sr and len(data):
                n = int(len(data) * sr / rate)
                x_old, x_new = np.arange(len(data)) / rate, np.arange(n) / sr
                data = np.stack([np.interp(x_new, x_old, data[:, c]) for c in range(ch)], axis=1).astype(np.float32)
            data = np.ascontiguousarray(data[:, [min(c, ch - 1) for c in range(out_ch)]])
            self.play = SimpleNamespace(name=name, data=data, pos=0)

    def stop_play(self):
        self.play = None

    def start_denoise(self, name):
        """Write "<take>_denoised.wav" next to the take. Runs as a separate low-priority process,
        so the number crunching can never cause dropouts in the live monitor."""
        src = take_path(name)
        if re.search(r"_denoised\.(wav|mp4)$", name, re.IGNORECASE):
            raise RuntimeError("This take is already denoised.")
        video = None
        if src.lower().endswith(".mp4"):  # clean the take's WAV, then put it under the same picture
            video, src = src, src[:-4] + ".wav"
            if not os.path.isfile(src):
                raise RuntimeError("This video's sound file (.wav) is gone, so it can't be denoised.")
        rec = self.recorder
        if rec is not None and rec.active and os.path.samefile(src, rec.path):
            raise RuntimeError("Stop recording before denoising this take.")
        if self.denoise_job is not None:
            raise RuntimeError("Already denoising a take. One at a time.")
        dst = src[:-4] + "_denoised.wav"
        out = video[:-4] + "_denoised.mp4" if video else dst
        job = SimpleNamespace(name=name, out=os.path.basename(out), dst=dst, progress=0.0, proc=None)
        self.denoise_job = job
        threading.Thread(target=self._denoise_run, args=(job, src, dst, video), daemon=True).start()

    def _denoise_run(self, job, src, dst, video=None):
        err = None
        try:
            flags = 0x00004000 | 0x08000000  # BELOW_NORMAL_PRIORITY_CLASS | CREATE_NO_WINDOW
            job.proc = subprocess.Popen([sys.executable, DENOISE_SCRIPT, src, dst], cwd=HERE, creationflags=flags,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
            tie_to_us(job.proc)
            last = ""
            for line in job.proc.stdout:
                line = line.strip()
                if line.startswith("progress "):
                    job.progress = float(line.split()[1])
                elif line:
                    last = line
            if job.proc.wait() != 0:
                err = last[6:] if last.startswith("error ") else (last or "Denoising failed.")
            else:
                orig = os.stat(src).st_mtime
                os.utime(dst, (time.time(), orig + 1))  # list it right above the original take
                if video:
                    out = os.path.join(REC_DIR, job.out)
                    cam.mux(video, dst, out)
                    os.utime(out, (time.time(), os.stat(video).st_mtime + 1))
        except Exception as e:
            err = str(e)
        self.denoise_done = {"name": job.out, "source": job.name, "error": err, "at": time.time()}
        self.denoise_job = None

    def snapshot(self):
        rec, pb, info = self.recorder, self.play, self.info
        sr = info["sr"] if info else 44100
        return {
            "running": self.stream is not None,
            "mode": self.mode,
            "info": info,
            "error": self.error,
            "notice": self.notice,
            "level": self.level,
            "clip": time.time() - self.clip_at < 1.5,
            "gain": self.gain,
            "muted": self.muted,
            "xruns": self.xruns,
            "rec": ({"name": os.path.basename(rec.path), "seconds": rec.frames / sr,
                     "video": bool(getattr(rec, "video", False))}
                    if rec is not None and rec.active else None),
            "play": ({"name": pb.name, "pos": pb.pos / sr, "total": len(pb.data) / sr} if pb is not None else None),
            "want_in": self.want_in,
            "want_out": self.want_out,
            "rec_dir": REC_DIR,
            "last_saved": self.last_saved,
            "metro": {"on": self.metro_on, "bpm": self.bpm, "beats": self.beats, "volume": self.metro_vol,
                      "beat": self.metro_beat, "count": self.metro_count, "accent": self.metro_accent},
            "tuner": {"on": self.tuner_on, "freq": self.tuner_freq},
            "denoise": ({"name": self.denoise_job.name, "progress": self.denoise_job.progress}
                        if self.denoise_job is not None else None),
            "denoise_done": self.denoise_done,
            "camera": dict(self.cam.snapshot(), on=self.camera_on),
            "video_busy": sorted(self.video_jobs),
            "video_done": self.video_done,
        }


def take_path(name):
    if not name or not SAFE_NAME.match(name) or os.path.basename(name) != name:
        raise ValueError("Bad file name")
    path = os.path.join(REC_DIR, name)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"{name} isn't in the recordings folder any more.")
    return path


def list_takes():
    takes = []
    if os.path.isdir(REC_DIR):
        active = engine.recorder.path if engine.recorder is not None and engine.recorder.active else None
        names = os.listdir(REC_DIR)
        for fn in names:
            p = os.path.join(REC_DIR, fn)
            ext = os.path.splitext(fn)[1].lower()
            if ext not in TYPES or not os.path.isfile(p):
                continue
            st = os.stat(p)
            try:  # a video lasts as long as its take's WAV
                with wave.open(p if ext == ".wav" else p[:-4] + ".wav", "rb") as w:
                    seconds = w.getnframes() / w.getframerate()
            except Exception:
                seconds = None
            takes.append({"name": fn, "size": st.st_size, "mtime": st.st_mtime, "seconds": seconds,
                          "video": ext == ".mp4",
                          "recording": active is not None and ext == ".wav" and os.path.samefile(p, active)})
    takes.sort(key=lambda t: t["mtime"], reverse=True)
    return takes


engine = Engine()


# --------------------------------------------------------------------------- quit when the page is closed
# Every open page keeps a live event stream and has a random tab id. When a page is closed it says
# goodbye; if no page is open a few seconds later (a reload reconnects well within that), we quit.
# A stream that just drops without a goodbye (browser put the tab to sleep, PC slept) does NOT quit,
# so the sound never cuts out while you play with the page in the background.
CLOSE_GRACE = 5.0
ORPHAN_QUIT = 600.0  # backstop if the browser crashed or was killed: no page AND no guitar for 10 minutes
TAB_ID = re.compile(r"^[0-9a-f]{8,64}$")
pages_lock = threading.Lock()
pages_open = {}     # tab id -> open event streams
pages_bye = {}      # tab id -> when it said goodbye
last_gone = None    # (tab id, time) of the most recent stream to close


def page_watchdog():
    while True:
        time.sleep(0.5)
        with pages_lock:
            if pages_open or last_gone is None:
                continue
            key, t_gone = last_gone
            # pages loaded before this feature have no id and can't say goodbye: their stream closing counts
            t_bye = t_gone if key.startswith("old-") else pages_bye.get(key)
            now = time.time()
            closed = t_bye is not None and now - max(t_gone, t_bye) >= CLOSE_GRACE
            busy = ((engine.recorder is not None and engine.recorder.active) or engine.denoise_job is not None
                    or bool(engine.video_jobs))
            orphaned = now - t_gone >= ORPHAN_QUIT and now - engine.last_active >= ORPHAN_QUIT and not busy
            if not (closed or orphaned):
                continue
        print("Page closed - shutting down.")
        shutdown()
        return


# --------------------------------------------------------------------------- web server
class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows reuse would let two copies share the port
    daemon_threads = True
    stopping = False


class Handler(BaseHTTPRequestHandler):
    server_version = "GuitarMonitor/1.0"

    def log_message(self, fmt, *args):
        pass

    def _local_host(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        return host in ("127.0.0.1", "localhost")

    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._local_host():
            return self.send_error(403)
        url = urllib.parse.urlparse(self.path)
        path, query = url.path, urllib.parse.parse_qs(url.query)
        if path in ("/", "/index.html"):
            with open(UI_FILE, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/state":
            self._send_json(engine.snapshot())
        elif path == "/api/events":
            tab = query.get("tab", [""])[0]
            self._events(tab if TAB_ID.match(tab) else None)
        elif path == "/api/devices":
            mode = query.get("mode", [engine.mode])[0]
            api_name = MODES.get(mode, MODES["low"])[0]
            devs = sd.query_devices()
            ins, outs = devices_for(api_name)
            a_in = auto_input(api_name)
            try:
                a_out = devs[auto_output(api_name, a_in)]["name"] if a_in is not None else None
            except Exception:
                a_out = None
            self._send_json({"mode": mode, "inputs": [devs[i]["name"] for i in ins],
                             "outputs": [devs[i]["name"] for i in outs],
                             "auto_in": devs[a_in]["name"] if a_in is not None else None, "auto_out": a_out})
        elif path == "/api/recordings":
            self._send_json({"takes": list_takes(), "folder": REC_DIR})
        elif path == "/api/cameras":
            self._send_json({"cameras": [{"id": i, "name": n} for i, n in cam.list_cameras()],
                             "available": cam.ffmpeg_exe() is not None})
        elif path == "/api/camera.mjpg":
            self._camera_stream()
        elif path.startswith("/recordings/"):
            try:
                self._send_file(take_path(urllib.parse.unquote(path[len("/recordings/"):])))
            except (ValueError, FileNotFoundError):
                self.send_error(404)
        else:
            self.send_error(404)

    def do_POST(self):
        # Custom header = only this page can call the API (blocks cross-site requests).
        # Except the goodbye: a closing page's beacon can't carry headers, and a goodbye only counts
        # for the random id of the page whose live stream just ended, which no other site can know.
        bye = urllib.parse.urlparse(self.path).path == "/api/bye"
        if not self._local_host() or (self.headers.get("X-Guitar-Monitor") != "1" and not bye):
            return self.send_error(403)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        except json.JSONDecodeError:
            body = {}
        path = urllib.parse.urlparse(self.path).path
        result = {}
        try:
            if path == "/api/start":
                engine.start(body.get("mode"), body.get("input"), body.get("output"))
            elif path == "/api/stop":
                engine.stop()
            elif path == "/api/settings":
                if "gain" in body:
                    engine.gain = max(0.0, min(4.0, float(body["gain"])))
                    engine.save_settings()
                if "muted" in body:
                    engine.muted = bool(body["muted"])
            elif path == "/api/record":
                action = body.get("action", "toggle")
                active = engine.recorder is not None and engine.recorder.active
                if action == "restart":
                    result["started"] = engine.restart_recording()
                elif action == "start" or (action == "toggle" and not active):
                    result["started"] = engine.start_recording()
                else:
                    result["saved"] = engine.stop_recording()
            elif path == "/api/metronome":
                engine.set_metronome(body.get("on"), body.get("bpm"), body.get("beats"), body.get("volume"), body.get("accent"))
            elif path == "/api/tuner":
                engine.tuner_on = bool(body.get("on"))
            elif path == "/api/camera":
                engine.set_camera(body.get("on"), body.get("device"))
            elif path == "/api/denoise":
                engine.start_denoise(body.get("name"))
            elif path == "/api/play":
                if body.get("stop"):
                    engine.stop_play()
                else:
                    engine.play_take(body.get("name"))
            elif path == "/api/delete":
                p = take_path(body.get("name"))
                if engine.recorder is not None and engine.recorder.active and os.path.samefile(p, engine.recorder.path):
                    raise RuntimeError("Stop recording before deleting this take.")
                if engine.denoise_job is not None and body.get("name") in (engine.denoise_job.name, engine.denoise_job.out):
                    raise RuntimeError("Wait until denoising has finished.")
                if engine.play is not None and engine.play.name == body.get("name"):
                    engine.stop_play()
                recycle(p)
            elif path == "/api/open-folder":
                os.makedirs(REC_DIR, exist_ok=True)
                os.startfile(REC_DIR)
            elif path == "/api/refresh-devices":
                engine.refresh_devices()
            elif path == "/api/bye":
                tab = str(body.get("tab", ""))
                if TAB_ID.match(tab):
                    with pages_lock:
                        pages_bye[tab] = time.time()
                return self._send_json({"ok": True})
            elif path == "/api/quit":
                self._send_json({"ok": True})
                threading.Thread(target=shutdown, daemon=True).start()
                return
            else:
                return self.send_error(404)
        except Exception as e:
            result["error"] = str(e)
        result["state"] = engine.snapshot()
        self._send_json(result)

    def _events(self, tab):
        global last_gone
        key = tab or f"old-{id(self)}"
        with pages_lock:
            pages_open[key] = pages_open.get(key, 0) + 1
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while not self.server.stopping:
                self.wfile.write(b"data: " + json.dumps(engine.snapshot()).encode() + b"\n\n")
                self.wfile.flush()
                time.sleep(0.06)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            with pages_lock:
                pages_open[key] -= 1
                if pages_open[key] <= 0:
                    del pages_open[key]
                last_gone = (key, time.time())

    def _camera_stream(self):
        """Live camera preview as an MJPEG stream (an <img> on the page shows it)."""
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        n = -1
        try:
            while not self.server.stopping and engine.cam.state in ("on", "starting"):
                n, jpg = engine.cam.wait_frame(n)
                if jpg is None:
                    continue
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _send_file(self, path):
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range") or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            code = 206
        if start > end:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return
        self.send_response(code)
        self.send_header("Content-Type", TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream"))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)


httpd = None


def shutdown():
    time.sleep(0.2)
    job = engine.denoise_job
    if job is not None and job.proc is not None:
        job.proc.kill()
        try:
            job.proc.wait(timeout=3)
            os.remove(job.dst + ".part")
        except Exception:
            pass
    engine.stop()  # also stops and saves a recording that is still running
    engine.wait_for_videos()  # let its MP4 be finished
    engine.cam.close()
    if httpd is not None:
        httpd.stopping = True
        httpd.shutdown()


def main():
    global httpd
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-browser", action="store_true", help="don't open the page automatically")
    args = ap.parse_args()
    url = f"http://127.0.0.1:{args.port}/"

    try:
        httpd = Server(("127.0.0.1", args.port), Handler)
    except OSError:
        print(f"Guitar Monitor is already running - opening {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return

    os.makedirs(REC_DIR, exist_ok=True)
    engine.start()
    if engine.camera_on:  # it was on last time
        try:
            engine.set_camera(on=True)
        except RuntimeError as e:
            print("  Camera:", e)
    print("=" * 60)
    print("  GUITAR MONITOR")
    print(f"  Page:        {url}")
    print(f"  Recordings:  {REC_DIR}")
    if engine.info:
        i = engine.info
        print(f"  Input:       {i['input']}")
        print(f"  Output:      {i['output']}  (~{i['latency_ms']} ms)")
    else:
        print(f"  Audio:       {engine.error}")
    print("  Closing the page (or this window) stops Guitar Monitor.")
    print("=" * 60)
    threading.Thread(target=page_watchdog, daemon=True).start()
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        httpd.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.stopping = True
        engine.stop()
        engine.wait_for_videos()
        engine.cam.close()
        httpd.server_close()
        print("Stopped.")


if __name__ == "__main__":
    main()

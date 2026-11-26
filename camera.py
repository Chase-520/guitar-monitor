"""Optional webcam for Guitar Monitor: a live preview on the page, and an MP4 video (picture + the
guitar recording) for every take while the camera is switched on.

All camera work is done by ffmpeg, using the copy that ships inside the imageio-ffmpeg package
(py -m pip install imageio-ffmpeg). Without it the camera switch just says what to install; the
audio side never depends on anything in here.

How a video stays in sync with the guitar: the camera delivers frames at whatever rate it manages
(often 15 fps in a dim room), while the video is always written at a fixed FPS. The number of
frames written follows the number of audio samples recorded so far, repeating or skipping camera
frames as needed, so the picture can't drift away from the sound however long the take is.
"""
import os
import re
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace

try:
    import imageio_ffmpeg
except ImportError:  # camera is optional
    imageio_ffmpeg = None

FPS = 30                # frame rate of the saved videos
VIDEO_DELAY = 0.10      # seconds a webcam picture lags behind the sound; the video is shifted to match
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: no console window flashes up for ffmpeg
BELOW_NORMAL = 0x00004000
# What to ask the camera for, best first. Most webcams only manage 720p at 30 fps as MJPEG.
CAPTURE_OPTIONS = (
    ["-vcodec", "mjpeg", "-video_size", "1280x720", "-framerate", "30"],
    ["-video_size", "1280x720"],
    ["-video_size", "640x480"],
    [],
)
INSTALL_HINT = "The camera needs the imageio-ffmpeg package: py -m pip install imageio-ffmpeg"


_ffmpeg = []


def ffmpeg_exe():
    """Path of ffmpeg.exe, or None if imageio-ffmpeg isn't installed."""
    if not _ffmpeg:
        try:
            _ffmpeg.append(imageio_ffmpeg.get_ffmpeg_exe() if imageio_ffmpeg else None)
        except Exception:
            _ffmpeg.append(None)
    return _ffmpeg[0]


def list_cameras():
    """The PC's cameras as [(id, name)], in Windows' order. The id is the device's unique path,
    so two identical webcams can still be told apart."""
    ff = ffmpeg_exe()
    if ff is None:
        return []
    try:
        out = subprocess.run([ff, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=15, creationflags=NO_WINDOW).stderr
    except (OSError, subprocess.TimeoutExpired):
        return []
    cams, name = [], None
    for line in out.splitlines():
        m = re.search(r'"(.*)" \((video|audio|none)\)', line)  # "none": e.g. OBS's virtual camera while OBS is closed
        if m:
            name = m.group(1) if m.group(2) != "audio" else None
            continue
        m = re.search(r'Alternative name "(.*)"', line)
        if m and name:
            cams.append((m.group(1), name))
            name = None
    return cams


def mux(video, audio, dst):
    """Join a video file and a WAV into an MP4 (picture copied as is, sound as AAC)."""
    ff = ffmpeg_exe()
    part = dst + ".part"
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-y", "-i", video, "-i", audio,
           "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
           "-shortest", "-movflags", "+faststart", "-f", "mp4", part]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       creationflags=NO_WINDOW | BELOW_NORMAL)
    if r.returncode != 0 or not os.path.isfile(part):
        try:
            os.remove(part)
        except OSError:
            pass
        raise RuntimeError("ffmpeg couldn't make the MP4: " + (r.stderr.strip().splitlines() or ["unknown error"])[-1])
    os.replace(part, dst)


class Camera:
    """One webcam, opened by an ffmpeg process that streams JPEG frames to us."""

    def __init__(self, tie=None):
        self.tie = tie or (lambda proc: None)  # puts child processes in the kill-on-exit job
        self.lock = threading.Lock()
        self.cond = threading.Condition()
        self.state = "off"   # off | starting | on | error
        self.error = None
        self.device = None   # (id, name) in use
        self.want = "auto"   # device id picked on the page, or "auto"
        self.frame = None    # latest JPEG
        self.frame_no = 0
        self.size = None
        self.fps = 0.0
        self.proc = None
        self.video = None    # the video being recorded
        self._gen = 0        # bumps on every open/close, so a stale reader thread stops quietly

    # ---- camera on / off
    def open(self, want=None):
        """Switch the camera on (in the background; watch .state)."""
        if want is not None:
            self.want = want
        with self.lock:
            self._stop_proc()
            self._gen += 1
            gen = self._gen
            self.state, self.error, self.frame, self.fps, self.size = "starting", None, None, 0.0, None
        threading.Thread(target=self._open_run, args=(gen,), daemon=True).start()

    def close(self):
        with self.lock:
            self._gen += 1
            self._stop_proc()
            self.state, self.error, self.frame, self.fps, self.size, self.device = "off", None, None, 0.0, None, None
        with self.cond:
            self.cond.notify_all()

    def _stop_proc(self):
        p, self.proc = self.proc, None
        if p is not None:
            try:
                p.kill()
                p.wait(timeout=3)
            except Exception:
                pass

    def _fail(self, gen, text):
        with self.lock:
            if gen == self._gen:
                self._stop_proc()
                self.state, self.error, self.frame = "error", text, None
        with self.cond:
            self.cond.notify_all()

    def _open_run(self, gen):
        ff = ffmpeg_exe()
        if ff is None:
            return self._fail(gen, INSTALL_HINT)
        cams = list_cameras()
        if not cams:
            return self._fail(gen, "No camera found. Plug one in, then switch the camera off and on again.")
        dev = next((c for c in cams if c[0] == self.want), None)
        if dev is None:  # "auto": the first real camera rather than a virtual one
            dev = next((c for c in cams if "virtual" not in c[1].lower()), cams[0])
        last_err = ""
        for opts in CAPTURE_OPTIONS:
            if gen != self._gen:
                return
            errf = tempfile.TemporaryFile()
            cmd = [ff, "-hide_banner", "-loglevel", "error", "-f", "dshow", "-rtbufsize", "64M", *opts,
                   "-i", "video=" + dev[0], "-an", "-c:v", "mjpeg", "-q:v", "5", "-f", "mjpeg", "-"]
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errf,
                                        creationflags=NO_WINDOW, bufsize=0)
            except OSError as e:
                return self._fail(gen, f"Couldn't start ffmpeg: {e}")
            self.tie(proc)
            with self.lock:
                if gen != self._gen:
                    proc.kill()
                    return
                self.proc, self.device = proc, dev
            first = self.frame_no
            # a camera that opens but never sends a picture would otherwise keep us waiting forever
            timer = threading.Timer(12.0, lambda: self.frame_no == first and proc.kill())
            timer.daemon = True
            timer.start()
            got = self._read(proc, gen)  # returns after the camera stops sending
            timer.cancel()
            errf.seek(0)
            err = errf.read().decode("utf-8", "replace").strip()
            errf.close()
            if gen != self._gen:
                return
            if got:  # it was working and then stopped: unplugged, or taken by another app
                return self._fail(gen, f"The camera stopped ({dev[1]}). Switch it off and on to try again.")
            last_err = (err.splitlines() or [""])[-1]
        busy = "another app" if re.search(r"run graph|I/O error|busy|in use", last_err, re.I) else ""
        self._fail(gen, f"Couldn't open {dev[1]}"
                   + (" - is another app (Zoom, Teams, the Camera app, OBS) using it?" if busy or not last_err
                      else f": {last_err}"))

    def _read(self, proc, gen):
        """Split ffmpeg's MJPEG stream into single JPEGs. Returns True if any frame arrived."""
        buf = bytearray()
        got = False
        times = []
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk or gen != self._gen:
                break
            buf += chunk
            while True:
                end = buf.find(b"\xff\xd9")  # end-of-image marker; can't occur inside ffmpeg's JPEG data
                if end < 0:
                    break
                start = buf.find(b"\xff\xd8")
                jpg = bytes(buf[start:end + 2]) if 0 <= start < end else None
                del buf[:end + 2]
                if jpg is None:
                    continue
                now = time.time()
                times.append(now)
                if len(times) > 31:
                    times.pop(0)
                with self.lock:
                    if gen != self._gen:
                        return got
                    self.frame = jpg
                    self.frame_no += 1
                    if not got:
                        self.state, self.size = "on", jpeg_size(jpg)
                    if len(times) > 5:
                        self.fps = (len(times) - 1) / (times[-1] - times[0])
                got = True
                with self.cond:
                    self.cond.notify_all()
        return got

    def wait_frame(self, after, timeout=1.0):
        """Block until there's a frame newer than frame number `after`. Returns (frame_no, jpeg)."""
        with self.cond:
            self.cond.wait_for(lambda: self.frame_no != after or self.state in ("off", "error"), timeout)
        return self.frame_no, self.frame

    # ---- video for a recording
    def start_video(self, path, audio_seconds):
        """Start writing a video file (H.264 in Matroska) for a take. audio_seconds() tells how much
        guitar has been recorded so far; it is the clock the video follows."""
        ff = ffmpeg_exe()
        if ff is None or self.state != "on" or self.frame is None:
            return False
        errf = tempfile.TemporaryFile()
        cmd = [ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "image2pipe", "-c:v", "mjpeg",
               "-framerate", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
               "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2:out_range=tv,format=yuv420p", "-color_range", "tv",
               "-f", "matroska", path]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errf,
                                creationflags=NO_WINDOW | BELOW_NORMAL)
        self.tie(proc)
        v = SimpleNamespace(path=path, proc=proc, errf=errf, clock=audio_seconds, written=0,
                            end=None, error=None, thread=None)
        v.thread = threading.Thread(target=self._video_run, args=(v,), daemon=True)
        self.video = v
        v.thread.start()
        return True

    def _video_run(self, v):
        frame = self.frame
        try:
            while True:
                end = v.end
                # frames needed so far; the picture runs VIDEO_DELAY behind real time, so wait that long
                target = int(round(end * FPS)) if end is not None else int((v.clock() - VIDEO_DELAY) * FPS)
                frame = self.frame or frame  # if the camera drops out, hold the last picture
                while v.written < target and frame is not None:
                    v.proc.stdin.write(frame)
                    v.written += 1
                if end is not None:
                    break
                time.sleep(0.5 / FPS)
            v.proc.stdin.close()
            if v.proc.wait() != 0:
                v.errf.seek(0)
                v.error = (v.errf.read().decode("utf-8", "replace").strip().splitlines() or ["ffmpeg failed"])[-1]
        except Exception as e:  # e.g. ffmpeg died
            v.error = str(e)
            try:
                v.proc.kill()
            except Exception:
                pass
        finally:
            v.errf.close()

    def stop_video(self, audio_seconds):
        """Tell the video to end at audio_seconds (so it lasts exactly as long as the sound).
        Returns it; v.thread finishes once the last frames are encoded. None if there was no video."""
        v, self.video = self.video, None
        if v is not None:
            v.end = audio_seconds
        return v

    def snapshot(self):
        d = self.device
        return {"available": ffmpeg_exe() is not None, "state": self.state, "error": self.error,
                "name": d[1] if d else None, "want": self.want, "fps": round(self.fps, 1),
                "size": f"{self.size[0]}x{self.size[1]}" if self.size else None,
                "recording": self.video is not None}


def jpeg_size(jpg):
    """(width, height) from a JPEG's frame header, without decoding it."""
    i = 2
    while i + 9 < len(jpg):
        if jpg[i] != 0xFF:
            i += 1
            continue
        marker = jpg[i + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(jpg[i + 7:i + 9], "big"), int.from_bytes(jpg[i + 5:i + 7], "big")
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        i += 2 + int.from_bytes(jpg[i + 2:i + 4], "big")
    return None

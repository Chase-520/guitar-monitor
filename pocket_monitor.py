"""Live guitar monitor + recorder, command-line version (the web page uses the same code).

    guitar -> pedal / multi-effects -> its headphone or line out -> 3.5 mm cable
           -> the PC's blue Line In jack -> this script -> PC speakers / headphones

Run:    py pocket_monitor.py            (auto-finds the Line In)
        py pocket_monitor.py --list     (show every audio device)
        py pocket_monitor.py --in 12 --out "Speakers"

Keys while running:  R = start/stop recording   M = mute   + / - = volume   Q = quit
Recordings go to ./recordings as 16-bit WAV files (the dry signal from the pedal).
"""
import argparse
import datetime
import os
import queue
import struct
import sys
import threading
import time

import numpy as np
import sounddevice as sd

try:
    import msvcrt  # Windows single-key input
except ImportError:  # pragma: no cover
    msvcrt = None

# What Windows calls the PC's analog Line In (the blue 3.5 mm jack), e.g. "Line In (Realtek(R) Audio)".
# Only this input is picked automatically; anything else can still be chosen by hand.
KEYWORDS = ("line in", "line-in", "line (")
# Names a pedal can have if it shows up as a USB sound card: never send the monitor back into it.
PEDAL_KEYWORDS = ("pocket master", "pocketmaster", "sonicake", "qme", "pocket")
# WDM-KS talks to the drivers directly (~10-15 ms round trip on this PC).
# WASAPI shared goes through the Windows mixer (~50 ms) but lets other apps play at the same time.
API_ORDER = ("wdm-ks", "wasapi", "mme")
DEFAULT_LATENCY = {"wdm-ks": 0.003, "wasapi": "low", "mme": "low"}


# --------------------------------------------------------------------------- devices
def hostapi_index(name):
    for i, h in enumerate(sd.query_hostapis()):
        if name.lower() in h["name"].lower():
            return i
    return None


def tag_of(name):
    """'Microphone (Pocket Master)' -> 'pocket master'; used to spot the same hardware."""
    if "(" in name and ")" in name:
        return name[name.index("(") + 1: name.rindex(")")].strip().lower()
    return name.strip().lower()


def find_inputs(spec):
    """Return candidate input device indices, best first."""
    devs = sd.query_devices()
    if spec is not None and spec.isdigit():
        return [int(spec)]
    ins = [(i, d) for i, d in enumerate(devs) if d["max_input_channels"] > 0]
    if spec is not None:
        return [i for i, d in ins if spec.lower() in d["name"].lower()]
    out = []
    for kw in KEYWORDS:
        out += [i for i, d in ins if kw in d["name"].lower() and i not in out]
    return out


def same_device_on_api(dev_index, api_index):
    """The same physical input, but as seen through another host API."""
    devs = sd.query_devices()
    tag = tag_of(devs[dev_index]["name"])[:28]  # MME truncates names to ~31 chars
    for i, d in enumerate(devs):
        if d["hostapi"] == api_index and d["max_input_channels"] > 0 and tag in d["name"].lower():
            return i
    return None


def pick_output(spec, api_index, input_index):
    devs = sd.query_devices()
    outs = [(i, d) for i, d in enumerate(devs) if d["hostapi"] == api_index and d["max_output_channels"] > 0]
    if spec is not None:
        if spec.isdigit():
            return int(spec)
        for i, d in outs:
            if spec.lower() in d["name"].lower():
                return i
        raise SystemExit(f"No output device matching '{spec}' on this host API. Try --list.")
    # Default output, unless Windows made the USB pedal itself the default speaker:
    # then we'd send the guitar back into the pedal instead of the PC speakers.
    # (An onboard Line In shares its name with the onboard speakers, so only avoid USB devices.)
    in_name = devs[input_index]["name"].lower()
    avoid = list(PEDAL_KEYWORDS)
    if any(k in in_name for k in PEDAL_KEYWORDS + ("usb audio",)):
        avoid.append(tag_of(in_name))

    def usable(i):
        return i >= 0 and not any(a in devs[i]["name"].lower() for a in avoid)

    default = sd.query_hostapis(api_index)["default_output_device"]
    if usable(default):
        return default
    for i, d in outs:
        if usable(i):
            return i
    raise SystemExit("Could not find a PC output device other than the pedal. Use --out.")


# --------------------------------------------------------------------------- recording
class WavWriter:
    """16-bit PCM WAV whose header is kept up to date while recording,
    so the file stays playable even if the program is closed mid-take."""

    def __init__(self, path, samplerate, channels):
        self.f = open(path, "wb")
        self.sr, self.ch, self.data_bytes = int(samplerate), channels, 0
        self.update_header()

    def update_header(self):
        ba = self.ch * 2
        hdr = (b"RIFF" + struct.pack("<I", 36 + self.data_bytes) + b"WAVE"
               + b"fmt " + struct.pack("<IHHIIHH", 16, 1, self.ch, self.sr, self.sr * ba, ba, 16)
               + b"data" + struct.pack("<I", self.data_bytes))
        self.f.seek(0)
        self.f.write(hdr)
        self.f.seek(0, 2)
        self.f.flush()

    def write(self, pcm_bytes):
        self.f.write(pcm_bytes)
        self.data_bytes += len(pcm_bytes)

    def close(self):
        self.update_header()
        self.f.close()


class Recorder:
    def __init__(self, folder, samplerate, channels):
        self.folder, self.samplerate, self.channels = folder, int(samplerate), channels
        self.active = False
        self.path = None
        self.frames = 0
        self._q = None
        self._thread = None

    def start(self):
        os.makedirs(self.folder, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        self.path = os.path.join(self.folder, f"guitar_{stamp}.wav")
        wf = WavWriter(self.path, self.samplerate, self.channels)
        self.frames = 0
        self._q = queue.Queue()
        self._thread = threading.Thread(target=self._run, args=(wf, self._q), daemon=True)
        self._thread.start()
        self.active = True

    def push(self, block):  # called from the audio callback
        if self.active:
            self._q.put(block.copy())

    def _run(self, wf, q):
        last = time.time()
        while True:
            try:
                block = q.get(timeout=0.5)
            except queue.Empty:
                block = False
            if block is None:
                break
            if block is not False:
                pcm = (np.clip(block, -1.0, 1.0) * 32767.0).astype("<i2")
                wf.write(pcm.tobytes())
                self.frames += len(block)
            if time.time() - last >= 0.5:
                wf.update_header()
                last = time.time()
        wf.close()

    def stop(self):
        if not self.active:
            return None
        self.active = False
        self._q.put(None)
        self._thread.join()
        return self.path


# --------------------------------------------------------------------------- main
def open_stream(in_dev, out_dev, api_name, args, callback):
    devs = sd.query_devices()
    in_ch = min(2, devs[in_dev]["max_input_channels"])
    out_ch = min(2, devs[out_dev]["max_output_channels"])
    latency = args.latency if args.latency is not None else DEFAULT_LATENCY[api_name]
    extra = None
    if api_name == "wasapi":
        # auto_convert lets Windows resample (e.g. pedal at 44.1 kHz, speakers at 96 kHz).
        extra = (sd.WasapiSettings(auto_convert=True),) * 2
    # WDM-KS has no resampler, so both ends must agree on a rate the hardware supports.
    rates = [args.samplerate] if args.samplerate else [devs[in_dev]["default_samplerate"], 48000.0, 44100.0]
    last_err = None
    for sr in dict.fromkeys(rates):
        try:
            stream = sd.Stream(device=(in_dev, out_dev), samplerate=sr, channels=(in_ch, out_ch),
                               dtype="float32", latency=latency, blocksize=args.blocksize,
                               extra_settings=extra, callback=callback)
            return stream, in_ch, out_ch, sr
        except Exception as e:
            last_err = e
    raise last_err


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--list", action="store_true", help="list audio devices and exit")
    p.add_argument("--in", dest="inp", help="input device index or part of its name (default: auto-find the Line In)")
    p.add_argument("--out", help="output device index or part of its name (default: Windows default speakers)")
    p.add_argument("--api", choices=API_ORDER,
                   help="force a Windows audio API (default: wdm-ks, lowest latency; use wasapi to "
                        "play along with YouTube/backing tracks at the cost of more delay)")
    p.add_argument("--gain", type=float, default=1.0, help="monitor volume, 1.0 = unchanged (default 1.0)")
    p.add_argument("--latency", help="'low', 'high' or seconds, e.g. 0.005 (default: 0.003 for wdm-ks, else low)")
    p.add_argument("--blocksize", type=int, default=0, help="frames per callback, 0 = let the driver pick")
    p.add_argument("--samplerate", type=float, help="force a sample rate (default: the input's own)")
    p.add_argument("--record", action="store_true", help="start recording immediately")
    p.add_argument("--outdir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "recordings"))
    p.add_argument("--seconds", type=float, help="stop automatically after this many seconds")
    args = p.parse_args()
    if args.latency is not None:
        try:
            args.latency = float(args.latency)
        except ValueError:
            pass

    if args.list:
        print(sd.query_devices())
        return

    candidates = find_inputs(args.inp)
    if not candidates:
        print("No Line In found as an audio input.\n")
        print("Windows currently has these devices:")
        print(sd.query_devices())
        print("\nCheck: the 3.5 mm cable is in the PC's blue jack (rear panel), and if Windows or the")
        print("Realtek Audio Console asks what you plugged in, choose Line In.")
        print("Then run again, or pick the input with --in <number>.")
        sys.exit(1)

    apis = [args.api] if args.api else list(API_ORDER)
    state = {"gain": args.gain, "muted": False, "peak": 0.0, "xruns": 0}
    recorder = None
    route = None
    stream = None
    errors = []

    for api_name in apis:
        api = hostapi_index(api_name)
        if api is None:
            continue
        in_dev = next((c for c in candidates if sd.query_devices(c)["hostapi"] == api), None)
        if in_dev is None:
            in_dev = same_device_on_api(candidates[0], api)
        if in_dev is None:
            continue
        try:
            out_dev = pick_output(args.out, api, in_dev)
            holder = {}

            def callback(indata, outdata, frames, time_info, status):
                if status:
                    state["xruns"] += 1
                state["peak"] = max(state["peak"], float(np.abs(indata).max()))
                g = 0.0 if state["muted"] else state["gain"]
                outdata[:] = indata[:, holder["map"]] * g
                if recorder is not None:
                    recorder.push(indata)

            stream, in_ch, out_ch, sr = open_stream(in_dev, out_dev, api_name, args, callback)
            holder["map"] = [min(c, in_ch - 1) for c in range(out_ch)]  # mono pedal -> both speakers
            route = (in_dev, out_dev, api_name, in_ch, out_ch, sr)
            break
        except Exception as e:  # try the next Windows audio API
            errors.append(f"{api_name}: {e}")
            stream = None

    if stream is None:
        print("Could not open the audio stream:\n  " + "\n  ".join(errors))
        sys.exit(1)

    in_dev, out_dev, api_name, in_ch, out_ch, sr = route
    devs = sd.query_devices()
    recorder = Recorder(args.outdir, sr, in_ch)
    print(f"Input : [{in_dev}] {devs[in_dev]['name']}  ({in_ch} ch)")
    print(f"Output: [{out_dev}] {devs[out_dev]['name']}  ({out_ch} ch)")
    with stream:
        lat_ms = (stream.latency[0] + stream.latency[1]) * 1000
        print(f"API   : {api_name.upper()}  {int(sr)} Hz  ~{lat_ms:.0f} ms round trip")
        if errors:
            print("        (lower-latency modes failed: " + "; ".join(errors) + ")")
        print("Keys  : R record   M mute   +/- volume   Q quit\n")
        if args.record:
            recorder.start()
            print(f"Recording -> {recorder.path}")

        interactive = sys.stdout.isatty()
        started = time.time()
        overall_peak = 0.0
        try:
            while True:
                time.sleep(0.08)
                peak, state["peak"] = state["peak"], 0.0
                overall_peak = max(overall_peak, peak)
                if msvcrt is not None and interactive:
                    while msvcrt.kbhit():
                        k = msvcrt.getwch().lower()
                        if k == "q":
                            raise KeyboardInterrupt
                        if k == "m":
                            state["muted"] = not state["muted"]
                        if k in "+=":
                            state["gain"] = min(state["gain"] + 0.1, 4.0)
                        if k in "-_":
                            state["gain"] = max(state["gain"] - 0.1, 0.0)
                        if k == "r":
                            if recorder.active:
                                print(f"\nSaved {recorder.stop()}")
                            else:
                                recorder.start()
                                print(f"\nRecording -> {recorder.path}")
                if interactive:
                    db = 20 * np.log10(max(peak, 1e-6))
                    bars = int(max(0.0, min(1.0, (db + 60) / 60)) * 30)
                    meter = "#" * bars + "-" * (30 - bars)
                    clip = " CLIP" if peak >= 0.99 else "     "
                    rec = f" REC {recorder.frames / sr:5.1f}s" if recorder.active else "            "
                    vol = "MUTED " if state["muted"] else f"vol {state['gain']:.1f}"
                    print(f"\r[{meter}] {db:6.1f} dB{clip} {vol}{rec}  dropouts {state['xruns']}  ",
                          end="", flush=True)
                if args.seconds and time.time() - started >= args.seconds:
                    break
        except KeyboardInterrupt:
            pass
        if recorder.active:
            print(f"\nSaved {recorder.stop()}")
    print(f"\nStopped. Peak input {20 * np.log10(max(overall_peak, 1e-6)):.1f} dBFS, dropouts {state['xruns']}.")


if __name__ == "__main__":
    main()

# Guitar Monitor

Hear your guitar pedal through your PC's speakers in real time, and record what you play.
It also has a tuner, a metronome, one-click noise reduction, and can film your takes with a webcam.
Everything runs on your own PC, in a page in your browser.

> [!IMPORTANT]
> **For the PC's 3.5 mm Line In only (Windows).**
> Guitar Monitor is made for a pedal or multi-effects unit whose **headphone / line output** is plugged
> into the **light-blue 3.5 mm Line In jack** on the back of a Windows desktop PC.
>
> It is **not** made for USB audio interfaces, USB pedals that show up as a sound card, the pink mic jack,
> or a laptop's combo headset jack. A guitar plugged straight into the PC won't work well either:
> it needs a pedal or preamp in between.

![How to connect: guitar to the pedal, the pedal's headphone output to the PC's blue Line In, speakers on the green jack, optional USB webcam](docs/connections.svg)

![Which jack: the light-blue Line In on the back of the PC. Front panels and laptop combo jacks have no Line In](docs/pc-jacks.svg)

![The Guitar Monitor page: input level, record button, setup, tuner, metronome, camera and recordings](docs/screenshot.png)

## What it does

- **Live monitoring.** About 8 ms of delay in *Low latency* mode, or about 55 ms in *Play-along* mode,
  which lets other PC sound (YouTube, backing tracks) keep playing.
- **Recording.** Each take is saved as a WAV file in the `recordings` folder next to the app.
  Play it back, download it or delete it from the page (deleted takes go to the Recycle Bin).
- **Camera (optional).** Switch the camera on, and each take is also saved as an MP4 video with your guitar sound.
  The WAV is still saved too.
- **Denoise.** One click removes hiss, hum and buzz from a take.
  The original is kept, and a `_denoised` copy is written next to it.
- **Tuner** for standard tuning, with A = 440 Hz.
- **Metronome** from 30 to 250 BPM, with tap tempo. All beats sound the same; you can turn on an accent for beat 1.
- **Closes itself.** When you close the page, Guitar Monitor stops and frees the audio devices and the camera.
  No background process is left running.

Tested with a **Sonicake Pocket Master**, but any pedal or modeller with a headphone or line output works the same way.
(This project is not affiliated with Sonicake.)

## What you need

| | |
|---|---|
| **PC** | A Windows 10 or 11 **desktop** with built-in sound (Realtek or similar) that has a **light-blue Line In** jack on the back |
| **Pedal** | Any pedal or multi-effects unit with a headphone or line output (it must make its own sound level, like a headphone amp) |
| **Cable** | ¼″ (6.35 mm) TRS to 3.5 mm stereo cable. If your pedal already has a 3.5 mm headphone jack, a 3.5 mm to 3.5 mm stereo cable |
| **Python** | Python 3.9 or newer from [python.org](https://www.python.org/downloads/). Tick *Add python.exe to PATH* while installing |
| **Webcam** | Optional. Any USB webcam that Windows sees |

## Plug in

1. Guitar → the pedal's **input**, with a normal guitar cable.
2. The pedal's **headphone / line out** → the PC's **light-blue Line In** on the back.
3. Speakers or headphones → the PC's **green** jack, or any other output you like.
4. If Windows or the Realtek Audio Console asks *"Which device did you plug in?"*, choose **Line In**.
5. Turn the pedal's volume down before you start, then bring it up while you play.

## Install and start

1. Download this repository: **Code → Download ZIP**, then unzip it. Or use `git clone`.
2. Double-click **`Guitar Monitor.bat`**.

The first start installs what it needs (`sounddevice`, `numpy`, and `imageio-ffmpeg` for the camera) with pip.
After that, the page opens in your browser at <http://127.0.0.1:8765>.

To start it by hand instead:

```powershell
py -m pip install -r requirements.txt
py guitar_web.py
```

Use `py guitar_web.py --port 9000` to use a different port, or `--no-browser` to not open the page.

## Using it

- **Level.** Set how loud the guitar is with the **pedal's volume**. If the meter shows *CLIP*, turn the pedal down.
  You don't need to change the Windows Line In level. The slider on the page only changes what you hear and record.
- **Low latency / Play-along.** *Low latency* talks to the sound drivers directly for the shortest delay,
  but other sound on the PC is paused while it runs. *Play-along* shares the speakers, so you can play along with videos.
- **Input / Output.** *Auto* picks the Line In and your default speakers. Pick another output to use headphones or a USB headset.
- **Record.** Press **Record**, or the R key. Press it again to stop.
- **Start over.** Messed up? While recording, **Start over** throws the take away (to the Recycle Bin, video included) and starts a new one right away.
- **Recordings.** The list shows every take. The sparkle button (✦) next to a take makes a denoised copy.
  *Open folder* opens the `recordings` folder.
- **Keys.** R records, M mutes, T taps the tempo, and Space plays or stops the last take.
- **Quit.** Close the page, or click *Quit Guitar Monitor*.

### Camera

Switch on the **Camera** card and pick your webcam. The preview appears on the page.
While the camera is on, each take gives you two files:

- `guitar_<date>_<time>.wav`, the guitar sound
- `guitar_<date>_<time>.mp4`, the video with the same guitar sound (H.264 and AAC, plays almost anywhere)

Some notes:

- The video timing follows the audio clock, so picture and sound stay in sync even in long takes.
- The camera's own microphone is **not** used.
- If another app (Zoom, Teams, OBS, the Windows Camera app) is using the webcam, close that app and switch the camera off and on again.
- The video is finished a moment after you stop recording. The page shows *saving the video…* until it's ready.
- If the picture looks a little early or late against the sound on your camera, change `VIDEO_DELAY` at the top of `camera.py` (in seconds).

## Troubleshooting

| Problem | What to try |
|---|---|
| **No sound** | Check that the cable is in the **blue** jack on the **back**, not the pink mic jack or the front panel. In Windows *Sound settings → Input*, the device should be called *Line In*. If it's called *Microphone*, open the Realtek Audio Console and change that jack to *Line In*. |
| **"no Line In input found"** | Your PC has no Line In, or it's turned off. Open *Sound settings → More sound settings → Recording*, right-click and choose *Show disabled devices*, then enable *Line In*. Laptops usually have no Line In. |
| **Hum or buzz** | Unplug the pedal's USB charger and run the pedal on its battery. A charger and the PC together can cause a ground loop. You can also use **Denoise** on a take afterwards. |
| **Sound is distorted** | Turn the pedal's volume down until *CLIP* stays off. |
| **YouTube stops while it runs** | That's *Low latency* mode. Switch to *Play-along*. |
| **Crackles or dropouts** | Switch to *Play-along*, or close heavy programs. The *Dropouts* counter on the page shows how many happened. |
| **Camera says it's busy** | Another app is using the webcam. Close it, then switch the camera off and on again. |
| **Camera says it needs imageio-ffmpeg** | Run `py -m pip install imageio-ffmpeg`, then restart Guitar Monitor. |
| **`Guitar Monitor.bat` says it needs Python** | Install Python 3.9 or newer from [python.org](https://www.python.org/downloads/) with *Add python.exe to PATH* ticked. |

## Command-line tools

These are optional, and work without the page.

```powershell
py pocket_monitor.py --list                  # list audio devices
py pocket_monitor.py                         # monitor the Line In in the terminal (Ctrl+C to stop)
py pocket_monitor.py --record --seconds 60   # monitor and record a 60-second take
py denoise.py recordings\take.wav            # write take_denoised.wav
```

## How it works

```mermaid
flowchart LR
  G[Guitar] -->|"¼″ cable"| P[Pedal]
  P -->|"headphone out → 3.5 mm"| L["PC blue Line In"]
  L --> M["Guitar Monitor (Python)"]
  C["USB webcam (optional)"] -.-> M
  M --> S["Speakers / headphones"]
  M --> W["WAV per take"]
  M -.-> V["MP4: video + guitar"]
  M <--> B["Page in your browser<br/>127.0.0.1:8765"]
```

| File | What it is |
|---|---|
| `guitar_web.py` | The app: audio engine, recorder, tuner, metronome, and the local web server for the page |
| `guitar_monitor_ui.html` | The page |
| `pocket_monitor.py` | Finds the Line In and runs the low-latency audio stream (also usable on its own) |
| `camera.py` | Optional webcam preview and MP4 recording, using the ffmpeg that comes with `imageio-ffmpeg` |
| `denoise.py` | The noise reduction (a spectral gate in NumPy) |
| `Guitar Monitor.bat` | Starter: finds Python, installs what's needed the first time, runs the app |

## Privacy

- The page is only served on `127.0.0.1`, so other computers on your network can't open it.
- Nothing is uploaded anywhere. Recordings and `settings.json` stay in the app's folder on your PC.

## License

[MIT](LICENSE)

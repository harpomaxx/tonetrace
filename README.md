# ToneTrace

**Audio-to-MIDI transcription for Linux / free software.**

ToneTrace analyzes an audio sample, visualizes pitch salience as a piano-roll
heatmap, extracts candidate MIDI notes, and lets you compare the original audio
against the generated MIDI — then edit and export the result.

> ⚠️ **Work in progress.** This is an early Linux/free-software spike inspired by
> noteGRABBER-style workflows. It currently ships a CLI and a native standalone
> GUI. There is **no VST / LV2 / CLAP plugin yet** — that is future work. Expect
> rough edges.
>
> The Python package and CLI are still named `notegrabber`; **ToneTrace** is the
> product name of the native GUI.

![ToneTrace GUI](docs/screenshot.png)

## Motivation

Transcribing a recorded phrase — a bass line, a vocal melody, a synth lead —
into editable MIDI usually means reaching for closed, Windows/macOS-first tools.
ToneTrace is an attempt to build that workflow on **Linux with free software and
open Python tooling**: load a sample, *see* the pitch content as a heatmap,
audition the original against the transcription, correct the notes by hand, and
export MIDI — all locally, no cloud, no proprietary plugin host required.

It is deliberately scoped as a spike: get the analyze → visualize → compare →
edit → export loop feeling good first, and move toward a real audio plugin later.

## Backends

Three transcription backends, selectable per run:

| Backend       | What it is | Best for |
|---------------|------------|----------|
| `basic-pitch` | [Spotify Basic Pitch](https://github.com/spotify/basic-pitch) / ONNX ML transcription | **Default and best for real audio.** Strong polyphonic note detection. |
| `cqt`         | [librosa](https://librosa.org/) Constant-Q Transform heatmap + heuristic extraction | Music-aligned heatmaps; supports instant in-GUI threshold retuning without rerunning a model. |
| `simple`      | Deterministic stdlib DSP baseline | Synthetic test fixtures; no ML/DSP dependencies. |

Tuning knobs (note sensitivity, split sensitivity, CQT threshold, minimum note
duration) are exposed on both the CLI and the GUI.

## Requirements

- **Linux** (primary), also usable on **Windows / macOS**
- **Python ≥ 3.10**
- MIDI audio previews work out of the box with a built-in pure-Python synth (no
  external tools). Optionally, install **TiMidity++** for a nicer sampled sound
  (`sudo apt install timidity` on Debian/Ubuntu) and opt in with
  `NOTEGRABBER_MIDI_SYNTH=timidity` — see [MIDI preview sound](#midi-preview-sound).

## Quick start

Install the desktop app straight from GitHub and launch it — no source checkout
needed:

```bash
python3 -m venv ~/.venvs/tonetrace && source ~/.venvs/tonetrace/bin/activate
pip install 'notegrabber[gui] @ git+https://github.com/harpomaxx/tonetrace.git'
notegrabber-gui                       # opens the app; File → open an audio file
```

Prefer the command line? Transcribe a file to MIDI in one step:

```bash
notegrabber analyze song.wav --out song.mid --backend basic-pitch
```

Want per-instrument stems too? Add the `separate` extra (see
[Stem separation](#stem-separation)):

```bash
pip install 'notegrabber[gui,separate] @ git+https://github.com/harpomaxx/tonetrace.git'
```

## Installation

Using a virtual environment is recommended. **For the desktop app, `.[gui]` is
the extra to use** — it is a complete, ready-to-run GUI (audio decoding,
overview, and all backends included). Add `,separate` (e.g. `.[gui,separate]`)
if you also want stem separation.

### Install from anywhere (no source checkout needed)

You can install straight from the Git repo into any environment, then run
`notegrabber-gui` from any directory:

```bash
python3 -m venv ~/.venvs/tonetrace && source ~/.venvs/tonetrace/bin/activate

# Install the GUI directly from GitHub:
pip install 'notegrabber[gui] @ git+https://github.com/harpomaxx/tonetrace.git'

notegrabber-gui          # launches from anywhere
```

Or build a wheel once and install that copy elsewhere (or on another machine):

```bash
git clone https://github.com/harpomaxx/tonetrace.git && cd tonetrace
python3 -m pip install build && python3 -m build      # writes dist/*.whl
# then, in any environment / on any machine:
pip install '/path/to/notegrabber-0.1.0-py3-none-any.whl[gui]'
```

### Editable install (for development)

```bash
git clone https://github.com/harpomaxx/tonetrace.git && cd tonetrace
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[gui]'
```

### Choosing extras

Any install command above accepts a narrower extra in place of `gui`, and extras
can be combined by comma — e.g. `.[gui,separate]` or
`'notegrabber[cqt,separate] @ git+…'`:

```
[gui]           # complete desktop app (GUI + audio decode + all backends)
[standalone]    # same set as [gui]; kept for scripts
[ml]            # CQT + Basic Pitch backends, no GUI
[basic-pitch]   # Basic Pitch backend only
[cqt]           # CQT backend only (librosa + numpy + soundfile)
[separate]      # stem separation (HT-Demucs ONNX, no PyTorch); combine with any above
(no extra)      # base package (simple backend, PCM WAV only)
```

## Usage

### Native GUI (ToneTrace)

```bash
notegrabber-gui                 # launch empty
notegrabber-gui input.mp3       # launch and open a file
notegrabber gui                 # equivalent via the CLI
```

Open an audio file, optionally drag a range on the waveform to analyze just a
section (handy for long files), pick a backend, and click **Analyze**. Then:

- Compare **Both** / **Audio** / **MIDI** playback with a synchronized playhead.
- Inspect the heatmap and MIDI note overlay; zoom (Ctrl+wheel time, Shift+wheel
  pitch) and scroll. Toggle **Notes only** to hide the heatmap and focus on the
  extracted notes.
- Read the stats strip under the waveform (note count, duration, estimated
  tempo, and detected key), which updates as you edit.
- Select, drag, resize, retune, and delete notes; edits re-render the MIDI
  preview. Select several at once (shift-click, or drag a rubber band over
  empty space) and move, nudge, copy, mute or delete them together — every
  edit is one undo step. Double-click empty space to add a note, and click any
  note to hear it on its own.
- **Keyboard**: `Space` play/pause, `1`/`2`/`3` to switch Audio/MIDI/Both,
  arrows to nudge the selection, `M` to mute non-destructively, `Ctrl+C`/`V` to
  copy and paste a phrase (paste lands at the mouse pointer, transposed to the
  row under it). See the [shortcuts cheatsheet](docs/shortcuts.md) for the full
  list.
- **Export** the edited notes as a Standard MIDI File, or as rendered audio
  (WAV / MP3 / FLAC / OGG). Audio is synthesized with the built-in synth and
  encoded via `soundfile`; MP3/FLAC/OGG need a libsndfile build with that codec
  (libsndfile ≥ 1.1 for MP3), otherwise the export reports which format failed.
  The save dialog starts with `<source>.tonetrace.mid` beside the source audio
  and remembers the last export directory after the first save.
- **Switch themes** from **Appearance → Theme** in the left panel. The default
  *Midnight* look ships alongside *Amber Rack* (a warm dark synth-rack skin) and
  *ReBirth RB-338* (silver brushed-metal chrome with the TB-303's maroon red and
  amber LED displays, after the 1996 Propellerhead program). The choice reskins
  the whole app (chrome, knobs, waveform, heatmap, notes) and is remembered
  across launches. New themes are added by registering a palette in
  `gui/theme.py`.

#### MIDI preview sound

To *hear* the transcription, the app renders the MIDI notes to audio and plays
that. There are two backends:

- **`native`** (default) — a built-in pure-Python synth (numpy sine + envelope).
  No external tools, no soundfont; identical on Windows, Linux, and macOS. Sounds
  like a synth, which is plenty for checking notes and timing.
- **`timidity`** — renders with [TiMidity++](https://timidity.sourceforge.net/)
  for a nicer sampled sound. Opt in by setting an environment variable; if
  TiMidity++ is not on `PATH`, it transparently falls back to the native synth:

  ```bash
  NOTEGRABBER_MIDI_SYNTH=timidity notegrabber-gui
  ```

### CLI

```bash
# Analyze to a MIDI file (+ optional heatmap JSON):
notegrabber analyze input.wav --out output.mid
notegrabber analyze input.wav --out output.mid --heatmap heatmap.json --backend basic-pitch
```

### Stem separation

Split a mix into per-instrument stems, then transcribe the one you want.
Everything runs on ONNX (pure numpy + onnxruntime, **no PyTorch**), and models
auto-download on first use. There are two pipelines:

- **`demucs`** (default): one HT-Demucs model (~166 MB) produces every stem,
  vocals included.
- **`vocals-first`**: two models run in sequence, the workflow Ultimate Vocal
  Remover users run.
  1. The MDX-Net model **Kim_Vocal_2** (~67 MB) splits the mix into vocals and
     "band".
  2. HT-Demucs (**htdemucs_6s** by default) splits only the band into drums,
     bass, guitar, piano and other.

  Kim_Vocal_2 gives cleaner vocals than Demucs, and Demucs separates the
  instruments better once the voice is gone. It takes longer (see below).

```bash
pip install 'notegrabber[separate]'   # opt-in extra (not in [gui])

# Split into vocals / drums / bass / other:
notegrabber separate song.mp3 --out-dir stems/

# Vocals-first: vocals, drums, bass, guitar, piano, other:
notegrabber separate song.mp3 --out-dir stems/ --pipeline vocals-first

# Only the stems you need, then transcribe one:
notegrabber separate song.mp3 --out-dir stems/ --stems bass,vocals
notegrabber analyze stems/bass.wav --out bass.mid --backend basic-pitch
```

`--model htdemucs_6s` adds `guitar` and `piano` stems to the `demucs` pipeline
(heavier; the piano stem is weaker). With `--pipeline vocals-first`:

- `--model` picks the Demucs model used on the band.
- `--stems vocals` (or `vocals,band`) runs only the vocal model.
- Add `band` to `--stems` to keep the vocal-free mix itself.

The Kim_Vocal_2 model is cached in `~/.cache/notegrabber/models/`. Set
`NOTEGRABBER_MODEL_DIR` to put it elsewhere.

**Empty-stem check.** A stem for an instrument the song doesn't have is not
silent: it holds low-level bleed. After separating, each stem's loud passages
are compared with the mix's.

- **What counts as empty:** a stem more than 30 dB below the mix, or below
  -60 dBFS.
- **What happens to it:** it's reported and removed. The summary shows each
  stem's level, e.g. `bass  (-3 dB vs mix)`.
- **Flags:** `--keep-empty` keeps every stem; `--empty-threshold-db 40` makes
  the check stricter.
- **Parts that play only briefly** (a solo, a single section) still count as
  content, because the check uses the loud passages, not the average.

Separation is high quality but not fast. Expect roughly real time on CPU for
`demucs`, so a 4-minute song takes a few minutes. The Kim_Vocal_2 stage of
`vocals-first` takes about as long again: on a 4-core laptop a 59 s song took
126 s for vocals and 150 s for the band split. The vocal stage peaks at about
1.5 GB of RAM. A **live spinner with an elapsed timer, the current stage and a
rough ETA** (on stderr) shows it is working (e.g.
`separating song.mp3 · vocals (Kim_Vocal_2) 3/15   12.3s / ~150s`), followed
by a tidy per-stem summary; the
stem file paths are printed on stdout (one per line) for scripting. The ETA is an
estimate from the audio length — it over-predicts on a GPU. Pass `--quiet` to
suppress the progress display. A GPU (`pip install onnxruntime-gpu`) makes it
dramatically faster.

Long files are separated **in segments** (default ~39 s) and streamed to disk so
peak memory stays bounded — a full song does not have to fit in RAM at once. On a
low-memory machine use a smaller `--segment` (e.g. `--segment 20`); `--segment 0`
forces a single whole-file pass.

Common tuning flags on `analyze`:

- `--threshold` — CQT heatmap-to-note activation threshold
- `--onset-threshold` / `--frame-threshold` — Basic Pitch thresholds
- `--min-duration` — minimum note length (seconds)

## Development

```bash
pip install -r requirements-dev.txt
pip install -e '.[standalone]'

# Run the test suite (GUI tests run offscreen when PySide6 is installed):
NOTEGRABBER_BIN=notegrabber python3 -m pytest -q
```

See [`AGENTS.md`](AGENTS.md) for the architecture and contribution notes,
[`FEATURES.md`](FEATURES.md) for the current feature list, and the
[GitHub issues](https://github.com/harpomaxx/tonetrace/issues) for the tracked
performance backlog.

## Status & roadmap

Implemented: CLI transcription, CLI stem separation, and a native PySide6 GUI
with background analysis, waveform/heatmap views, playback comparison, note
editing with undo/redo, MIDI export, and a transcription stats strip (note
count, duration, estimated tempo, and detected key/scale).

Not yet: VST/LV2/CLAP plugin formats and project save/load. The near-term focus
is UI polish, speed/responsiveness, and playback/zoom refinement. (An earlier
browser viewer / upload server has been removed in favor of the native GUI.)

## License

Released under the [MIT License](LICENSE).

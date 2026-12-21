# 🎸 Pista Libre

**Pista Libre** is your personal, at-home rehearsal space.

It is a local web app built for musicians, vocalists, and students who want to practice along with their favorite songs as if playing with a full band. Simply upload any track from your computer, and the AI will automatically split it into **4 separate stems** (**Vocals, Drums, Bass, and Other**). From there, step into an interactive practice room where you can mute your own instrument to play along, solo a specific track to catch every detail, or export the separated stems directly to your machine.

---

## ✨ Features

- **Split Any Song:** Upload an audio file (`.mp3`, `.wav`, `.flac`, `.m4a`, `.ogg`, `.aac`) and get 4 clean stems in just a few minutes.
- **Practice Your Way:** Mute your instrument's track to sit in with the band, or solo a specific bassline, vocal run, or drum groove to study it up close.
- **Real-Time Mixing:** Fine-tune the volume of each individual stem with seamless playback sync right in your browser.
- **Export Stems:** Save any separated track directly to your computer as an MP3.
- **Instant Cache:** Re-uploading a song you've processed before? The app recognizes it instantly, skipping the wait.

---

## 🚀 Local Setup & Installation

### 1. Prerequisites
- **Python 3.10 or higher** installed on your system.
- **FFmpeg** installed and accessible via your system PATH (required by Demucs for audio processing).

### 2. Clone & Install Dependencies

Open a terminal in the project directory and run:

```powershell
# 1. Create a virtual environment
python -m venv .venv

# 2. Activate the virtual environment (Windows PowerShell)
.\.venv\Scripts\Activate.ps1
# (Linux / macOS: source .venv/bin/activate)

# 3. Install required packages
pip install -r requirements.txt
```

### 3. GPU (optional) and performance

With `DEMUCS_DEVICE=auto` (the default) Pista Libre uses an NVIDIA GPU **if PyTorch can see it**, and the
CPU otherwise; `DEMUCS_DEVICE=cpu` or `DEMUCS_DEVICE=cuda` force one or the other.
If `cuda` is requested but no GPU is visible, the app falls back to the CPU and logs a warning.

`pip install -r requirements.txt` installs the CPU-only PyTorch build on Windows. To use an NVIDIA GPU,
replace it with a CUDA build: pick your OS, *Pip* and your CUDA version in the selector at
<https://pytorch.org/get-started/locally/> and run the command it prints, which has the form:

```bash
pip install torch --index-url https://download.pytorch.org/whl/<cuda-tag>
```

Check it with `python -c "import torch; print(torch.cuda.is_available())"` (it must print `True`).

**Low VRAM.** Demucs needs at least 3 GB of GPU memory (about 7 GB with its defaults). With less, lower
the `segment` of the *Fast* profile in `backend/config.py` (for example to 8). Transformer models
(`htdemucs`, `htdemucs_ft`) always use their own 7.8 s segment. Setting `PYTORCH_NO_CUDA_MEMORY_CACHING=1` also helps with about 2 GB, at the cost of speed.

**Quality profiles.** Before separating, the home page offers three profiles, each with an estimated
time for the chosen song:

| Profile | Model | Overlap | MP3 | Time on a 4-core laptop CPU |
|---|---|---|---|---|
| Fast (default) | `hdemucs_mmi` | 0.02 | 192 kbps | about half the song's length (RTF 0.5) |
| Balanced | `htdemucs` | 0.1 | 256 kbps | about the song's length (RTF 1.1) |
| Maximum | `htdemucs_ft` | 0.25 | 320 kbps | about 4.6 times the song's length |

The estimate uses the median speed of the last 5 separations of each profile on this machine, so it
adapts to the hardware. `DEMUCS_PROFILE=fast|balanced|max` sets the default. A song separated with
two profiles is kept as two projects; in the practice room, the quality button next to the title
separates the song again in another profile. The first separation with a profile whose model is not on
disk downloads it from Hugging Face (*Maximum*: four models, about 336 MB); the page says so while it
downloads. At most two models stay in memory: the default one and the last one used.

**CPU threads.** The app picks PyTorch's thread count from the CPU at startup: one per *physical* core
(extra Hyper-Threading/SMT threads do not speed up inference), leaving one core free for the web server
and MP3 encoding on CPUs with more than 4 physical cores, and at most 16. Set `DEMUCS_TORCH_THREADS` to
force a number. The choice and its reason are logged when the model loads. The rules live in
`backend/cpu_threads.py`.

**Measuring.** `python scripts/bench.py path/to/song.mp3` times model load, decoding, inference and MP3
encoding on this machine and prints the RTF (processing seconds per second of audio) for each model ×
overlap × CPU-thread combination. Every separation also logs the same breakdown.

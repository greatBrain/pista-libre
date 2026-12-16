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
`demucs_segment` in `backend/config.py` (for example to 8). The app applies it to the default model,
`hdemucs_mmi`; Transformer models such as `htdemucs` keep their own 7.8 s segment. Setting `PYTORCH_NO_CUDA_MEMORY_CACHING=1` also helps with about 2 GB, at the cost of speed.

**Measuring.** `python scripts/bench.py path/to/song.mp3` times model load, decoding, inference and MP3
encoding on this machine and prints the RTF (processing seconds per second of audio) for each model ×
overlap × CPU-thread combination. Every separation also logs the same breakdown.

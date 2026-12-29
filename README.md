# 🎸 Pista Libre

A local rehearsal space for musicians. Upload a song (or paste a link) and the AI splits it into
**4 stems: vocals, drums, bass and other**. Then practice in a multitrack room: mute your instrument
and play along, solo a part to study it, set each volume, and download the stems as MP3.

The separation runs on your own computer.

## Features

- **Split any song:** `.mp3`, `.wav`, `.flac`, `.m4a`, `.ogg` or `.aac`, up to 15 minutes and 150 MB.
- **Or paste a link:** YouTube, SoundCloud, Bandcamp or a direct audio file URL.
- **Three quality profiles,** each with a time estimate that adapts to your machine.
- **Practice room:** synced playback, mute/solo, per-track volume and waveforms.
- **Download** each stem or all four in a ZIP.
- **No repeated work:** a song already separated with the same quality opens instantly.

## Requirements

- **Python 3.11+**
- **FFmpeg** on the `PATH`
- *Optional, for YouTube links:* **Deno** or **Node.js** on the `PATH`

## Install and run

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1        # Linux/macOS: source .venv/bin/activate
pip install -r requirements-dev.txt  # the app plus tests and the CSS build tool

python -m backend.main               # then open http://localhost:8000
```

The app works offline: Tailwind's CSS is precompiled and Alpine.js, Howler.js and the Inter font are
served from `frontend/assets/vendor`. Only link downloads and the first use of each model need internet.

### Development and production

Same code, two environments, chosen with `PISTA_ENV`:

| | `development` (default) | `production` |
|---|---|---|
| Reload on code changes | yes | no |
| API docs at `/docs` | yes | no |
| Install with | `requirements-dev.txt` | `requirements.lock` (exact tested versions) |

Both listen only on `127.0.0.1`, accept only the hosts in `PISTA_ALLOWED_HOSTS`, refuse changes requested
from other websites, and log the app's own messages. Run production with:

```powershell
pip install -r requirements.lock
$env:PISTA_ENV = "production"; python -m backend.main
```

Keep a single process: separation queues, progress and the loaded model live in memory, so do not run
several uvicorn workers.

The first separation with each profile downloads its model from Hugging Face (*Maximum* is about 336 MB).

## Quality profiles

| Profile | Model | MP3 | Time on a 4-core laptop CPU |
|---|---|---|---|
| Fast (default) | `hdemucs_mmi` | 192 kbps | ≈ 0.5 × the song's length |
| Balanced | `htdemucs` | 256 kbps | ≈ 1.1 × |
| Maximum | `htdemucs_ft` | 320 kbps | ≈ 4.6 × |

## Configuration

Optional, in a `.env` file (see `.env.example`):

| Variable | Default | Purpose |
|---|---|---|
| `PISTA_ENV` | `development` | `development` or `production` (see above) |
| `PISTA_HOST` / `PISTA_PORT` | `127.0.0.1` / `8000` | Where the server listens. `0.0.0.0` opens it to your local network |
| `PISTA_ALLOWED_HOSTS` | `localhost,127.0.0.1` | Host names the app answers to. Add your LAN IP or domain when opening it up |
| `PISTA_DATA_DIR` | your account's data folder (below) | Folder for projects (`storage/`) and the database (`data/`) |
| `DEMUCS_PROFILE` | `fast` | Default profile: `fast`, `balanced` or `max` |
| `DEMUCS_DEVICE` | `auto` | `auto` uses an NVIDIA GPU if PyTorch sees one; `cpu` or `cuda` force it |
| `DEMUCS_TORCH_THREADS` | automatic | PyTorch threads (chosen from the physical CPU cores) |
| `MAX_DURATION_SECONDS` | `900` | Longest song accepted |
| `MOCK_DEMUCS` | `false` | Instant fake separation, for UI work |

**NVIDIA GPU.** On Windows, `requirements.txt` installs the CPU build of PyTorch. For CUDA, install the
build that the selector at <https://pytorch.org/get-started/locally/> gives you, then check it with
`python -c "import torch; print(torch.cuda.is_available())"`.

### Where your data lives

Projects and the database are kept outside the code, in your account's data folder:

| System | Folder |
|---|---|
| Windows | `%LOCALAPPDATA%\Pista Libre` |
| macOS | `~/Library/Application Support/Pista Libre` |
| Linux | `~/.local/share/pista-libre` (`$XDG_DATA_HOME` if set) |

A server sets `PISTA_DATA_DIR` instead (for example `/var/lib/pista-libre`); the data then stays on the
server, and users keep a copy only of the tracks they download. Earlier versions stored everything in
`backend/storage` and `backend/data`; the server warns at startup if it finds data there. Stop it and run
`python scripts/move_data.py` once to move it.

## Link download

Uses [yt-dlp](https://github.com/yt-dlp/yt-dlp). Sites change often, so keep it updated:
`pip install -U "yt-dlp[default]"`. Playlists, live streams, DRM services (Spotify, Apple Music) and
private content are rejected before anything is downloaded. Use it only for content you have the
right to download.

## Development

```powershell
python -m pytest -q                          # test suite
python scripts/build_css.py                  # rebuild frontend/css/tailwind.css (--watch while editing)
python scripts/bench.py path/to/song.mp3     # speed of each model on this machine
```

After adding or changing Tailwind classes in the templates or in `app.js`, rebuild the CSS; a test fails
if the committed CSS is out of date. The first build downloads Tailwind's standalone CLI (no Node needed).

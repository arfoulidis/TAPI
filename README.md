# Local Image Optimizer for RunCloud / WordPress

Batch-resizes and compresses `.jpg`, `.jpeg`, and `.png` images locally on a Linux server with TinyPNG-equivalent output—no external API keys, no monthly quotas, and no third-party uploads.

## Compression Pipeline

- **Resize & EXIF orientation (`Pillow`)**: Fixes EXIF rotation before stripping metadata and resizes images larger than `2048px` on the longest side (configurable via `--max-dimension`).
- **JPEG (`MozJPEG` preferred, `jpegoptim` fallback)**: Uses [MozJPEG](https://github.com/mozilla/mozjpeg) (`cjpeg` with trellis quantization and optimized progressive scans, or `jpegtran` for `--lossless`) automatically when installed—typically 5–15% smaller than `jpegoptim` at equal visual quality—while preserving ICC color profiles and stripping EXIF/IPTC/comments. Falls back cleanly to `jpegoptim` if MozJPEG is not installed (or for CMYK JPEGs in `auto` mode).
- **PNG (`pngquant` + `oxipng`)**: Perceptual palette quantization (`--quality=65-85`, TinyPNG's core technique) followed by lossless optimization with [`oxipng`](https://github.com/oxipng/oxipng) (`-o 2 --strip safe --threads 1`).
- **Safe live-server writes**: Writes to a temp file in the same directory and commits via atomic `os.replace()`, preserving file permissions (and `uid:gid` if run as `root`). Skips replacement if the file is not smaller (unless resized or rotated) or if the file was modified while compressing.
- **Resumable tracking (`SQLite` WAL)**: Tracks `(path, mtime_ns, size)` so unchanged images are skipped on future runs while overwritten images are re-compressed automatically. Legacy `processed_files.db` and `processed_files.log` files are migrated automatically.

---

## 1. Push Updates to GitHub (from your local machine)

Before downloading on the server, push your updated `compress_images.py` and `README.md` to GitHub. If upgrading from the old TinyPNG version, remove `api.txt` and rotate any exposed keys.

```bash
git rm api.txt   # optional: remove unused exposed keys
git add compress_images.py README.md
git commit -m "Use local compression tools (jpegoptim, pngquant, oxipng)"
git push origin main
```

---

## 2. Install Dependencies on the RunCloud Server

Installing system packages requires `sudo` / `root` once. After installation, you do **not** need `root` to run the script.

### Install Pillow, `jpegoptim`, and `pngquant`

```bash
sudo apt-get update && sudo apt-get install -y python3-pil jpegoptim pngquant curl
```

### Install `oxipng`

**Option A — Ubuntu 24.04+ (via `apt`)**:

```bash
sudo apt-get install -y oxipng
```

**Option B — Any Ubuntu version (20.04 / 22.04 / 24.04) via official static GitHub release (latest version)**:

Auto-detects `x86_64` or `aarch64` (ARM64) and installs to `/usr/local/bin/oxipng` for all users:

```bash
ARCH=$(uname -m)
OXIPNG_VER=$(curl -fsSL https://api.github.com/repos/oxipng/oxipng/releases/latest | grep -Po '"tag_name": "v\K[0-9.]+')
curl -fsSL "https://github.com/oxipng/oxipng/releases/download/v${OXIPNG_VER}/oxipng-${OXIPNG_VER}-${ARCH}-unknown-linux-musl.tar.gz" -o /tmp/oxipng.tar.gz
mkdir -p /tmp/oxipng-extract
tar -xzf /tmp/oxipng.tar.gz --strip-components=1 -C /tmp/oxipng-extract
sudo install -m 0755 /tmp/oxipng-extract/oxipng /usr/local/bin/oxipng
rm -rf /tmp/oxipng.tar.gz /tmp/oxipng-extract
```

> **Installing `oxipng` without `sudo`**: replace the `sudo install ...` line with:
> ```bash
> mkdir -p ~/.local/bin
> install -m 0755 /tmp/oxipng-extract/oxipng ~/.local/bin/oxipng
> export PATH="$HOME/.local/bin:$PATH"
> ```

### Install MozJPEG (Recommended for Best JPEG Compression)

MozJPEG is not in standard Ubuntu `apt` repositories, so build static `cjpeg` and `jpegtran` binaries once into `/opt/mozjpeg/bin` (~30 seconds on multi-core servers; zero shared-library conflict with system `libjpeg` or PHP). `compress_images.py` detects `/opt/mozjpeg/bin/cjpeg` automatically; `jpegoptim` stays installed as a fallback (and handles CMYK JPEGs cleanly).

```bash
sudo apt-get update && sudo apt-get install -y build-essential cmake nasm git
git clone --depth 1 https://github.com/mozilla/mozjpeg.git /tmp/mozjpeg
cmake -S /tmp/mozjpeg -B /tmp/mozjpeg/build -DCMAKE_BUILD_TYPE=Release -DENABLE_SHARED=OFF -DPNG_SUPPORTED=OFF
cmake --build /tmp/mozjpeg/build -j "$(nproc)" --target cjpeg-static jpegtran-static
sudo mkdir -p /opt/mozjpeg/bin
sudo install -m 0755 /tmp/mozjpeg/build/cjpeg-static /opt/mozjpeg/bin/cjpeg
sudo install -m 0755 /tmp/mozjpeg/build/jpegtran-static /opt/mozjpeg/bin/jpegtran
rm -rf /tmp/mozjpeg
```

### Verify all tools are available

```bash
python3 -c "import PIL; print('Pillow', PIL.__version__)" && /opt/mozjpeg/bin/cjpeg -version && jpegoptim --version && pngquant --version && oxipng --version
```

---

## 3. Download the Script from GitHub

**Option A — Clone the repository (recommended for easy updates via `git pull`)**:

```bash
git clone https://github.com/arfoulidis/TAPI.git ~/TAPI
cd ~/TAPI
chmod +x compress_images.py
```

Update later:

```bash
git -C ~/TAPI pull
```

**Option B — Download only `compress_images.py` via `curl`**:

```bash
mkdir -p ~/image-optimizer && cd ~/image-optimizer
curl -fsSL https://raw.githubusercontent.com/arfoulidis/TAPI/main/compress_images.py -o compress_images.py
chmod +x compress_images.py
```

---

## 4. Running on RunCloud: Non-Root vs Root

**Recommended: do not run as `root`.**

- **All WordPress sites owned by one RunCloud user (e.g. `runcloud`)**:
  SSH in as that RunCloud user and run the script directly against all your sites in one command. Ownership and permissions stay native to that user with least privilege.
- **WordPress sites split across separate RunCloud system users (e.g. `site1user`, `site2user`)**:
  A non-root user cannot modify files owned by another system user. Put `compress_images.py` in a shared readable location (e.g. `/usr/local/bin/compress_images.py`) and run it per site using `sudo -u <site-user>` with a per-user database (`--db`). This avoids running image decoders as `root`.
- **Running as `root` (optional)**:
  Only needed if you strongly prefer passing multiple different users' directories in a single command. The script preserves each file's `uid:gid` and mode before replacing, though running as the app user is still safer.

---

## 5. How to Run on WordPress Sites

### Step 1: Dry-run first (preview savings, zero changes)

```bash
python3 compress_images.py --dry-run \
  /home/<runcloud-user>/webapps/<wp-site>/wp-content/uploads
```

### Step 2: Run on a single WordPress site

Use `nice -n 19 ionice -c 3` so compression yields CPU and disk I/O to live web traffic:

```bash
nice -n 19 ionice -c 3 python3 compress_images.py \
  /home/<runcloud-user>/webapps/<wp-site>/wp-content/uploads
```

### Step 3: Run on multiple WordPress sites

**If owned by the same RunCloud user** (one command, shared SQLite database):

```bash
nice -n 19 ionice -c 3 python3 compress_images.py \
  /home/runcloud/webapps/site1/wp-content/uploads \
  /home/runcloud/webapps/site2/wp-content/uploads \
  /home/runcloud/webapps/site3/wp-content/uploads \
  --exclude cache --exclude updraft
```

**If owned by different RunCloud system users** (non-root, safest):

Install the script once where all users can read it:

```bash
sudo install -m 0755 ~/TAPI/compress_images.py /usr/local/bin/compress_images.py
```

Then run per site as each site's owner:

```bash
sudo -u site1user nice -n 19 ionice -c 3 python3 /usr/local/bin/compress_images.py \
  --db /home/site1user/processed_files.db \
  /home/site1user/webapps/site1/wp-content/uploads \
  --exclude cache --exclude updraft

sudo -u site2user nice -n 19 ionice -c 3 python3 /usr/local/bin/compress_images.py \
  --db /home/site2user/processed_files.db \
  /home/site2user/webapps/site2/wp-content/uploads \
  --exclude cache --exclude updraft
```

### Long Runs Over SSH (`tmux`)

For large media libraries, run inside `tmux` so an SSH disconnect does not abort the session:

```bash
tmux new -s imgopt
# run your compress_images.py command here
# detach: press Ctrl+B then D
# reattach later:
tmux attach -t imgopt
```

Pressing `Ctrl+C` finishes any in-flight files, commits progress to SQLite, and exits cleanly. Re-running resumes where it left off.

---

## 6. CLI Options

| Flag | Default | Description |
| --- | --- | --- |
| `directories` | *(required)* | One or more directories to scan recursively |
| `--max-dimension` | `2048` | Resize images wider/taller than this in pixels (`0` disables resizing) |
| `--jpeg-quality` | `82` | JPEG quality for MozJPEG `cjpeg` / `jpegoptim --max` (`1`–`100`) |
| `--jpeg-encoder` | `auto` | `auto` (prefers MozJPEG, falls back to `jpegoptim`), `mozjpeg`, or `jpegoptim` |
| `--png-quality` | `65-85` | `pngquant` quality range (`MIN-MAX`) |
| `--png-speed` | `3` | `pngquant` speed `1` (slowest/smallest) to `11` (fastest) |
| `--lossless` | `false` | Lossless only (skips `pngquant` and `jpegoptim --max`) |
| `--workers` | `min(4, max(1, cpus - 1))` | Parallel worker threads (use `--workers 1` or `2` on 1–2 vCPU VPS) |
| `--db` | `<script_dir>/processed_files.db` | Path to SQLite tracking database |
| `--exclude` | *(none)* | Directory name to skip (repeatable, e.g. `--exclude cache --exclude updraft`) |
| `--timeout` | `120` | Per-tool timeout in seconds |
| `--dry-run` | `false` | Measure potential savings without overwriting files or updating SQLite |
| `--force` | `false` | Ignore SQLite history and re-evaluate all discovered images |
| `--no-lock` | `false` | Disable exclusive process lock file |
| `--quiet` | `false` | Only log warnings, errors, and the final summary |

---

## WordPress / RunCloud Tips

- **Back up first**: Take a snapshot or backup before your first large run.
- **Clear caches**: If you use RunCloud Hub, Nginx FastCGI cache, OpenLiteSpeed cache, or Cloudflare, purge image/CDN caches afterward so visitors receive the newly compressed files.
- **CPU control on busy servers**: Each worker caps child tools to 1 thread (`OMP_NUM_THREADS=1`, `OMP_WAIT_POLICY=PASSIVE`, `oxipng --threads 1`), so total CPU usage stays bounded to at most `--workers` cores. For an OS-level hard cap without `root`, pin cores with `taskset -c 0,1` (or use `--workers 1`):
  ```bash
  taskset -c 0,1 nice -n 19 ionice -c 3 python3 compress_images.py --workers 2 /home/<user>/webapps/<site>/wp-content/uploads
  ```
- **Re-running after new uploads**: Simply run the same command again—unchanged files are skipped immediately via SQLite, and only new or replaced uploads are processed.

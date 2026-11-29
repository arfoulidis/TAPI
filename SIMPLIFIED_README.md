# Local Image Optimizer for RunCloud / WordPress

Batch-resizes and compresses `.jpg`, `.jpeg`, and `.png` images locally on Ubuntu 22.04 with TinyPNG-equivalent output—no external API keys or quotas.

* **Pipeline**: Resizes images $>2048\text{px}$ and fixes EXIF orientation (`Pillow`), compresses progressive JPEGs (`MozJPEG` / `jpegoptim --max=82`), quantizes and losslessly optimizes PNGs (`pngquant` + `oxipng`), and tracks processed files in SQLite (`processed_files.db`).

## 1. Install Dependencies (Ubuntu 22.04)

Run once as `root`:

### Base Tools (`Pillow`, `jpegoptim`, `pngquant`)

```bash
apt-get update && apt-get install -y python3-pil jpegoptim pngquant curl build-essential cmake nasm git
```

### `oxipng` (Static Binary)

```bash
ARCH=$(uname -m)
OXIPNG_VER=$(curl -fsSL https://api.github.com/repos/oxipng/oxipng/releases/latest | grep -Po '"tag_name": "v\K[0-9.]+')
curl -fsSL "https://github.com/oxipng/oxipng/releases/download/v${OXIPNG_VER}/oxipng-${OXIPNG_VER}-${ARCH}-unknown-linux-musl.tar.gz" -o /tmp/oxipng.tar.gz
mkdir -p /tmp/oxipng-extract
tar -xzf /tmp/oxipng.tar.gz --strip-components=1 -C /tmp/oxipng-extract
install -m 0755 /tmp/oxipng-extract/oxipng /usr/local/bin/oxipng
rm -rf /tmp/oxipng.tar.gz /tmp/oxipng-extract
```

### `MozJPEG` (`cjpeg` & `jpegtran` Static Build)

```bash
rm -rf /tmp/mozjpeg
git clone --depth 1 https://github.com/mozilla/mozjpeg.git /tmp/mozjpeg
cmake -S /tmp/mozjpeg -B /tmp/mozjpeg/build \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_INSTALL_PREFIX=/opt/mozjpeg \
  -DBUILD_SHARED_LIBS=OFF \
  -DPNG_SUPPORTED=OFF
cmake --build /tmp/mozjpeg/build -j "$(nproc)"
cmake --install /tmp/mozjpeg/build
ln -sf /opt/mozjpeg/bin/cjpeg /usr/local/bin/cjpeg
ln -sf /opt/mozjpeg/bin/jpegtran /usr/local/bin/jpegtran
rm -rf /tmp/mozjpeg
```

### Verify All Tools

```bash
python3 -c "import PIL; print('Pillow', PIL.__version__)" && jpegoptim --version && pngquant --version && oxipng --version && /opt/mozjpeg/bin/cjpeg -version
```

## 2. Install the Script Globally

Clone the repository and install `compress_images.py` to `/usr/local/bin` so all RunCloud system users can execute it without needing `root`:

```bash
git clone https://github.com/arfoulidis/TAPI.git /root/TAPI
install -m 0755 /root/TAPI/compress_images.py /usr/local/bin/compress_images.py
```

To update later:

```bash
git -C /root/TAPI pull && install -m 0755 /root/TAPI/compress_images.py /usr/local/bin/compress_images.py
```

## 3. Run per RunCloud User (Recommended)

Always run as each site's RunCloud system user with its own `--db` path so file ownership (`user:user`) stays intact. Use `--workers 8` (or `10` off-peak) on a 12-core server.

### User: `exelixi` (`/home/exelixi/webapps/new-exelixi`)

1. Switch to `exelixi` and open a `tmux` session:

   ```bash
   su - exelixi
   tmux new -s imgopt
   ```

2. Dry-run (optional preview, zero changes):

   ```bash
   python3 /usr/local/bin/compress_images.py --dry-run \
     --db /home/exelixi/processed_files.db \
     /home/exelixi/webapps/new-exelixi/wp-content/uploads \
     --exclude cache --exclude updraft --exclude wp_sir_backups
   ```

3. Compress with low CPU/disk priority:

   ```bash
   nice -n 19 ionice -c 3 python3 /usr/local/bin/compress_images.py \
     --workers 8 \
     --db /home/exelixi/processed_files.db \
     /home/exelixi/webapps/new-exelixi/wp-content/uploads \
     --exclude cache --exclude updraft --exclude wp_sir_backups
   ```

### User: `powerpc` (`/home/powerpc/webapps/powerpcv3`)

1. Switch to `powerpc` and open a `tmux` session:

   ```bash
   su - powerpc
   tmux new -s imgopt
   ```

2. Dry-run (optional preview, zero changes):

   ```bash
   python3 /usr/local/bin/compress_images.py --dry-run \
     --db /home/powerpc/processed_files.db \
     /home/powerpc/webapps/powerpcv3/wp-content/uploads \
     --exclude cache --exclude updraft --exclude wp_sir_backups
   ```

3. Compress with low CPU/disk priority:

   ```bash
   nice -n 19 ionice -c 3 python3 /usr/local/bin/compress_images.py \
     --workers 8 \
     --db /home/powerpc/processed_files.db \
     /home/powerpc/webapps/powerpcv3/wp-content/uploads \
     --exclude cache --exclude updraft --exclude wp_sir_backups
   ```

## 4. `tmux` Quick Reference

* **Detach without stopping the script**: Press `Ctrl+B`, release, then press `d` (or run `tmux detach-client -s imgopt` from a second terminal tab).
* **Reattach to check progress/summary**: `tmux attach -t imgopt`
* **Close finished session**: `tmux kill-session -t imgopt`

## 5. Automated Nightly Cron Jobs

SQLite skips already-processed files in milliseconds, making nightly incremental runs fast. Add via `crontab -e` under each user:

**For `exelixi` (`su - exelixi` -> `crontab -e`):**

```cron
0 3 * * * nice -n 19 ionice -c 3 /usr/bin/python3 /usr/local/bin/compress_images.py --workers 4 --quiet --db /home/exelixi/processed_files.db /home/exelixi/webapps/new-exelixi/wp-content/uploads --exclude cache --exclude updraft --exclude wp_sir_backups
```

**For `powerpc` (`su - powerpc` -> `crontab -e`):**

```cron
30 3 * * * nice -n 19 ionice -c 3 /usr/bin/python3 /usr/local/bin/compress_images.py --workers 4 --quiet --db /home/powerpc/processed_files.db /home/powerpc/webapps/powerpcv3/wp-content/uploads --exclude cache --exclude updraft --exclude wp_sir_backups
```

> **Note**: Clear RunCloud Hub / Nginx FastCGI and CDN caches after large initial runs so visitors receive the newly compressed images.
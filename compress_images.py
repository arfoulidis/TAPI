#!/usr/bin/env python3
"""
Local batch image resizer and compressor for Linux/RunCloud web servers.

Matches TinyPNG-style compression locally using:
- Pillow: EXIF-aware orientation fix and max-dimension resizing
- MozJPEG (cjpeg/jpegtran) or jpegoptim fallback: progressive JPEG compression (keeps ICC)
- pngquant + oxipng: palette quantization + lossless PNG optimization
"""

from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import fcntl
import logging
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Dict, Iterable, List, Optional, Set, Tuple

try:
    from PIL import Image, ImageOps, UnidentifiedImageError
except ImportError:
    print(
        "Error: Pillow is not installed.\n"
        "Install on Ubuntu/Debian: sudo apt-get update && sudo apt-get install -y python3-pil",
        file=sys.stderr,
    )
    sys.exit(1)

LANCZOS = getattr(getattr(Image, "Resampling", Image), "LANCZOS")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB_FILE = os.path.join(SCRIPT_DIR, "processed_files.db")
LEGACY_LOG_FILE = "processed_files.log"
SUPPORTED_EXTENSIONS = (".png", ".jpg", ".jpeg")
TEMP_PREFIX = ".compress_tmp_"
DEFAULT_MAX_DIMENSION = 2048
DEFAULT_JPEG_QUALITY = 82
DEFAULT_PNG_QUALITY = "65-85"
DEFAULT_PNG_SPEED = 3
DEFAULT_TOOL_TIMEOUT = 120
EXIF_ORIENTATION_TAG = 274


@dataclasses.dataclass(frozen=True)
class Tools:
    mozjpeg_cjpeg: Optional[str]
    mozjpeg_cjpeg_supports_icc: bool
    mozjpeg_jpegtran: Optional[str]
    mozjpeg_jpegtran_copy_icc: bool
    jpegoptim: Optional[str]
    pngquant: Optional[str]
    oxipng: Optional[str]


@dataclasses.dataclass(frozen=True)
class Config:
    max_dimension: int
    jpeg_quality: int
    jpeg_encoder: str  # "auto", "mozjpeg", "jpegoptim"
    png_quality: str
    png_speed: int
    lossless: bool
    tool_timeout: int
    dry_run: bool


@dataclasses.dataclass
class ProcessResult:
    path: str
    status: str  # "compressed", "unchanged", "skipped", "error", "aborted"
    orig_size: int = 0
    new_size: int = 0
    resized_from: Optional[Tuple[int, int]] = None
    resized_to: Optional[Tuple[int, int]] = None
    new_mtime_ns: Optional[int] = None
    message: str = ""


def format_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(value) < 1024.0 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def probe_command_output(cmd: List[str], timeout: int = 5) -> str:
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (
        proc.stdout.decode("utf-8", errors="replace")
        + "\n"
        + proc.stderr.decode("utf-8", errors="replace")
    )


def find_mozjpeg_binary(name: str, extra_names: Tuple[str, ...]) -> Optional[str]:
    candidates: List[str] = [
        f"/opt/mozjpeg/bin/{name}",
        f"/opt/mozjpeg/bin/{name}-static",
        f"/usr/local/bin/mozjpeg-{name}",
    ]
    for extra in extra_names:
        found = shutil.which(extra)
        if found:
            candidates.append(found)

    seen: Set[str] = set()
    for candidate in candidates:
        if not candidate or not os.path.isfile(candidate) or not os.access(candidate, os.X_OK):
            continue
        resolved = os.path.realpath(candidate)
        if resolved in seen:
            continue
        seen.add(resolved)
        version_out = probe_command_output([candidate, "-version"])
        if "mozjpeg" in version_out.lower():
            return candidate
    return None


def detect_tools(lossless: bool, jpeg_encoder: str) -> Tools:
    mozjpeg_cjpeg: Optional[str] = None
    mozjpeg_cjpeg_supports_icc = False
    mozjpeg_jpegtran: Optional[str] = None
    mozjpeg_jpegtran_copy_icc = False

    if jpeg_encoder != "jpegoptim":
        mozjpeg_cjpeg = find_mozjpeg_binary("cjpeg", ("mozjpeg-cjpeg", "mozcjpeg", "cjpeg"))
        if mozjpeg_cjpeg:
            help_out = probe_command_output([mozjpeg_cjpeg, "-help"])
            mozjpeg_cjpeg_supports_icc = "-icc" in help_out

        mozjpeg_jpegtran = find_mozjpeg_binary(
            "jpegtran", ("mozjpeg-jpegtran", "mozjpegtran", "jpegtran")
        )
        if mozjpeg_jpegtran:
            help_out = probe_command_output([mozjpeg_jpegtran, "-help"])
            mozjpeg_jpegtran_copy_icc = "-copy icc" in help_out

    jpegoptim = shutil.which("jpegoptim") if jpeg_encoder != "mozjpeg" else None
    pngquant = shutil.which("pngquant")
    oxipng = shutil.which("oxipng")

    tools = Tools(
        mozjpeg_cjpeg=mozjpeg_cjpeg,
        mozjpeg_cjpeg_supports_icc=mozjpeg_cjpeg_supports_icc,
        mozjpeg_jpegtran=mozjpeg_jpegtran,
        mozjpeg_jpegtran_copy_icc=mozjpeg_jpegtran_copy_icc,
        jpegoptim=jpegoptim,
        pngquant=pngquant,
        oxipng=oxipng,
    )

    missing_apt: List[str] = []
    missing_mozjpeg = False

    if jpeg_encoder == "mozjpeg":
        if lossless and not tools.mozjpeg_jpegtran:
            missing_mozjpeg = True
        elif not lossless and not tools.mozjpeg_cjpeg:
            missing_mozjpeg = True
    elif jpeg_encoder == "jpegoptim":
        if not tools.jpegoptim:
            missing_apt.append("jpegoptim")
    else:  # auto
        has_jpeg = bool(tools.mozjpeg_jpegtran or tools.jpegoptim) if lossless else bool(
            tools.mozjpeg_cjpeg or tools.jpegoptim
        )
        if not has_jpeg:
            missing_apt.append("jpegoptim")

    if not lossless and not tools.pngquant:
        missing_apt.append("pngquant")

    missing_any = list(missing_apt)
    if missing_mozjpeg:
        missing_any.append("mozjpeg (cjpeg/jpegtran)")
    if not tools.oxipng:
        missing_any.append("oxipng")

    if missing_any:
        logging.error("Missing required local compression tools: %s", ", ".join(missing_any))
        if missing_apt:
            logging.error(
                "Install via apt: sudo apt-get update && sudo apt-get install -y %s",
                " ".join(missing_apt),
            )
        if missing_mozjpeg:
            logging.error(
                "Build/install MozJPEG into /opt/mozjpeg (see README.md) or pass --jpeg-encoder jpegoptim"
            )
        if not tools.oxipng:
            logging.error(
                "Install oxipng: sudo apt-get install -y oxipng (Ubuntu 24.04+) "
                "or download a release from https://github.com/oxipng/oxipng/releases (see README.md)"
            )
        sys.exit(1)

    return tools


def open_database(db_path: str) -> sqlite3.Connection:
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)

    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS processed_files (
            path TEXT PRIMARY KEY,
            mtime_ns INTEGER,
            size INTEGER
        )
        """
    )

    # Migrate legacy schema that only stored (path)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(processed_files)").fetchall()}
    if "mtime_ns" not in columns:
        conn.execute("ALTER TABLE processed_files ADD COLUMN mtime_ns INTEGER")
    if "size" not in columns:
        conn.execute("ALTER TABLE processed_files ADD COLUMN size INTEGER")
    conn.commit()

    import_legacy_log(conn, db_path)
    return conn


def import_legacy_log(conn: sqlite3.Connection, db_path: str) -> None:
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(db_path)), LEGACY_LOG_FILE),
        os.path.abspath(LEGACY_LOG_FILE),
    ]
    seen: Set[str] = set()
    for log_path in candidates:
        if log_path in seen or not os.path.isfile(log_path):
            continue
        seen.add(log_path)
        imported = 0
        with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                entry = line.strip()
                if entry:
                    conn.execute(
                        "INSERT OR IGNORE INTO processed_files (path, mtime_ns, size) VALUES (?, NULL, NULL)",
                        (os.path.realpath(entry) if os.path.exists(entry) else entry,),
                    )
                    imported += 1
        conn.commit()
        os.replace(log_path, log_path + ".imported")
        logging.info("Imported %d legacy entries from %s", imported, log_path)


def load_processed_index(conn: sqlite3.Connection) -> Dict[str, Tuple[Optional[int], Optional[int]]]:
    rows = conn.execute("SELECT path, mtime_ns, size FROM processed_files").fetchall()
    return {row[0]: (row[1], row[2]) for row in rows}


def is_already_processed(
    processed: Dict[str, Tuple[Optional[int], Optional[int]]],
    real_path: str,
    raw_path: str,
    st: os.stat_result,
) -> bool:
    entry = processed.get(real_path)
    if entry is None and raw_path != real_path:
        entry = processed.get(raw_path)
    if entry is None:
        return False

    stored_mtime_ns, stored_size = entry
    if stored_mtime_ns is None and stored_size is None:
        # Legacy DB entry from previous TinyPNG runs: skip to avoid double compression
        return True
    return stored_mtime_ns == st.st_mtime_ns and stored_size == st.st_size


def discover_images(
    directories: Iterable[str],
    exclude_dirs: Set[str],
    processed: Dict[str, Tuple[Optional[int], Optional[int]]],
    force: bool,
) -> Tuple[List[str], int]:
    to_process: List[str] = []
    seen_real_paths: Set[str] = set()
    skipped_db = 0

    for directory in directories:
        abs_root = os.path.abspath(directory)
        for root, dirnames, filenames in os.walk(abs_root, followlinks=False):
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and d not in exclude_dirs
            )
            for filename in sorted(filenames):
                if filename.startswith(TEMP_PREFIX):
                    continue
                if not filename.lower().endswith(SUPPORTED_EXTENSIONS):
                    continue

                raw_path = os.path.join(root, filename)
                if os.path.islink(raw_path):
                    continue

                real_path = os.path.realpath(raw_path)
                if real_path in seen_real_paths:
                    continue
                seen_real_paths.add(real_path)

                try:
                    st = os.stat(real_path)
                except OSError as exc:
                    logging.warning("Cannot stat %s: %s", real_path, exc)
                    continue

                if not stat.S_ISREG(st.st_mode):
                    continue

                if not force and is_already_processed(processed, real_path, raw_path, st):
                    skipped_db += 1
                    continue

                to_process.append(real_path)

    return to_process, skipped_db


def create_temp_file(parent_dir: str, suffix: str) -> str:
    fd, path = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix=suffix, dir=parent_dir)
    os.close(fd)
    return path


def build_tool_env() -> Dict[str, str]:
    env = os.environ.copy()
    # Prevent OpenMP (pngquant/libgomp) and Rayon (oxipng) from spawning
    # threads across every CPU core per worker.
    env["OMP_NUM_THREADS"] = "1"
    env["OMP_WAIT_POLICY"] = "PASSIVE"
    env["RAYON_NUM_THREADS"] = "1"
    return env


def run_tool(cmd: List[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        env=build_tool_env(),
        check=False,
    )


def atomic_replace_preserving_meta(
    candidate_tmp: str,
    target_path: str,
    orig_stat: os.stat_result,
) -> Tuple[bool, Optional[os.stat_result]]:
    os.chmod(candidate_tmp, stat.S_IMODE(orig_stat.st_mode))
    if os.geteuid() == 0:
        os.chown(candidate_tmp, orig_stat.st_uid, orig_stat.st_gid)

    # Guard against overwriting a file modified concurrently while compressing
    current_stat = os.stat(target_path)
    if (
        current_stat.st_mtime_ns != orig_stat.st_mtime_ns
        or current_stat.st_size != orig_stat.st_size
    ):
        return False, None

    os.replace(candidate_tmp, target_path)
    return True, os.stat(target_path)


def process_single_image(
    image_path: str,
    tools: Tools,
    config: Config,
    stop_event: threading.Event,
) -> ProcessResult:
    if stop_event.is_set():
        return ProcessResult(path=image_path, status="aborted")

    temp_files: List[str] = []
    try:
        orig_stat = os.stat(image_path)
        orig_size = orig_stat.st_size
        if orig_size == 0:
            return ProcessResult(
                path=image_path,
                status="skipped",
                orig_size=0,
                new_size=0,
                new_mtime_ns=orig_stat.st_mtime_ns,
                message="empty file",
            )

        parent_dir = os.path.dirname(image_path)

        with Image.open(image_path) as img:
            img_format = img.format
            if img_format not in ("JPEG", "PNG"):
                return ProcessResult(
                    path=image_path,
                    status="skipped",
                    orig_size=orig_size,
                    new_size=orig_size,
                    new_mtime_ns=orig_stat.st_mtime_ns,
                    message=f"unsupported actual format: {img_format}",
                )

            if img_format == "PNG" and getattr(img, "is_animated", False):
                return ProcessResult(
                    path=image_path,
                    status="skipped",
                    orig_size=orig_size,
                    new_size=orig_size,
                    new_mtime_ns=orig_stat.st_mtime_ns,
                    message="animated PNG skipped",
                )

            orig_dims = img.size
            img_mode = img.mode
            icc_profile = img.info.get("icc_profile")
            try:
                orientation = img.getexif().get(EXIF_ORIENTATION_TAG)
            except Exception:
                orientation = None
            needs_transpose = orientation is not None and orientation != 1
            needs_resize = (
                config.max_dimension > 0 and max(orig_dims) > config.max_dimension
            )

            use_mozjpeg = False
            if img_format == "JPEG":
                if config.lossless:
                    use_mozjpeg = (
                        config.jpeg_encoder == "mozjpeg"
                        or (config.jpeg_encoder == "auto" and tools.mozjpeg_jpegtran is not None)
                    )
                else:
                    use_mozjpeg = (
                        config.jpeg_encoder == "mozjpeg"
                        or (config.jpeg_encoder == "auto" and tools.mozjpeg_cjpeg is not None)
                    )
                    # Prefer jpegoptim on CMYK JPEGs in auto mode to avoid CMYK-to-RGB color shift
                    if use_mozjpeg and img_mode == "CMYK" and config.jpeg_encoder == "auto" and tools.jpegoptim:
                        use_mozjpeg = False

            needs_cmyk_convert = (
                img_format == "JPEG"
                and not config.lossless
                and use_mozjpeg
                and img_mode == "CMYK"
            )

            resized_tmp: Optional[str] = None
            new_dims: Optional[Tuple[int, int]] = None

            if needs_resize or needs_transpose or needs_cmyk_convert:
                img.load()
                working_img = ImageOps.exif_transpose(img) if needs_transpose else img
                if needs_resize:
                    working_img = working_img.copy()
                    working_img.thumbnail(
                        (config.max_dimension, config.max_dimension), LANCZOS
                    )
                    new_dims = working_img.size

                if img_format == "JPEG" and use_mozjpeg and not config.lossless:
                    # Feed lossless PPM directly to MozJPEG cjpeg to avoid double JPEG encoding
                    if working_img.mode == "CMYK":
                        icc_profile = None
                    if working_img.mode not in ("RGB", "L"):
                        working_img = working_img.convert("RGB")
                    resized_tmp = create_temp_file(parent_dir, ".ppm")
                    temp_files.append(resized_tmp)
                    working_img.save(resized_tmp, format="PPM")
                else:
                    suffix = ".jpg" if img_format == "JPEG" else ".png"
                    resized_tmp = create_temp_file(parent_dir, suffix)
                    temp_files.append(resized_tmp)

                    save_kwargs = {}
                    if icc_profile:
                        save_kwargs["icc_profile"] = icc_profile

                    if img_format == "JPEG":
                        if working_img.mode not in ("L", "RGB", "CMYK"):
                            working_img = working_img.convert("RGB")
                        # High quality intermediate JPEG before jpegoptim/jpegtran runs
                        working_img.save(
                            resized_tmp,
                            format="JPEG",
                            quality=95,
                            subsampling=0,
                            **save_kwargs,
                        )
                    else:
                        working_img.save(resized_tmp, format="PNG", **save_kwargs)

        source_for_tools = resized_tmp if resized_tmp else image_path

        if img_format == "JPEG":
            work_tmp = create_temp_file(parent_dir, ".jpg")
            temp_files.append(work_tmp)

            if use_mozjpeg and not config.lossless:
                cmd = [
                    tools.mozjpeg_cjpeg,
                    "-quality",
                    str(config.jpeg_quality),
                    "-progressive",
                    "-optimize",
                ]
                if icc_profile and tools.mozjpeg_cjpeg_supports_icc:
                    icc_tmp = create_temp_file(parent_dir, ".icc")
                    temp_files.append(icc_tmp)
                    with open(icc_tmp, "wb") as icc_handle:
                        icc_handle.write(icc_profile)
                    cmd.extend(["-icc", icc_tmp])
                cmd.extend(["-outfile", work_tmp, source_for_tools])

                proc = run_tool(cmd, config.tool_timeout)
                if proc.returncode != 0:
                    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
                    raise RuntimeError(f"mozjpeg cjpeg failed ({proc.returncode}): {stderr}")

            elif use_mozjpeg and config.lossless:
                copy_mode = "icc" if tools.mozjpeg_jpegtran_copy_icc else "none"
                cmd = [
                    tools.mozjpeg_jpegtran,
                    "-copy",
                    copy_mode,
                    "-optimize",
                    "-progressive",
                    "-outfile",
                    work_tmp,
                    source_for_tools,
                ]
                proc = run_tool(cmd, config.tool_timeout)
                if proc.returncode != 0:
                    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
                    raise RuntimeError(f"mozjpeg jpegtran failed ({proc.returncode}): {stderr}")

            else:
                shutil.copyfile(source_for_tools, work_tmp)
                cmd = [
                    tools.jpegoptim,
                    "--all-progressive",
                    "--strip-com",
                    "--strip-exif",
                    "--strip-iptc",
                    "--quiet",
                ]
                if not config.lossless:
                    cmd.append(f"--max={config.jpeg_quality}")
                cmd.extend(["--", work_tmp])

                proc = run_tool(cmd, config.tool_timeout)
                if proc.returncode != 0:
                    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
                    raise RuntimeError(f"jpegoptim failed ({proc.returncode}): {stderr}")
            candidate_tmp = work_tmp

        else:
            current_input = source_for_tools
            quant_tmp: Optional[str] = None

            if not config.lossless and tools.pngquant:
                quant_tmp = create_temp_file(parent_dir, ".png")
                temp_files.append(quant_tmp)
                pq_cmd = [
                    tools.pngquant,
                    f"--quality={config.png_quality}",
                    f"--speed={config.png_speed}",
                    "--strip",
                    "--skip-if-larger",
                    "--force",
                    "--output",
                    quant_tmp,
                    "--",
                    current_input,
                ]
                pq_proc = run_tool(pq_cmd, config.tool_timeout)
                if (
                    pq_proc.returncode == 0
                    and os.path.exists(quant_tmp)
                    and os.path.getsize(quant_tmp) > 0
                ):
                    current_input = quant_tmp
                elif pq_proc.returncode not in (98, 99):
                    stderr = pq_proc.stderr.decode("utf-8", errors="replace").strip()
                    logging.warning(
                        "pngquant warning on %s (code %d): %s",
                        image_path,
                        pq_proc.returncode,
                        stderr,
                    )

            if current_input == quant_tmp:
                work_tmp = quant_tmp
            else:
                work_tmp = create_temp_file(parent_dir, ".png")
                temp_files.append(work_tmp)
                shutil.copyfile(current_input, work_tmp)

            opt_cmd = [
                tools.oxipng,
                "-o",
                "2",
                "--strip",
                "safe",
                "--threads",
                "1",
                "--quiet",
                "--",
                work_tmp,
            ]

            opt_proc = run_tool(opt_cmd, config.tool_timeout)
            if opt_proc.returncode != 0:
                stderr = opt_proc.stderr.decode("utf-8", errors="replace").strip()
                if current_input == quant_tmp:
                    logging.warning(
                        "oxipng warning on %s (code %d): %s",
                        image_path,
                        opt_proc.returncode,
                        stderr,
                    )
                else:
                    raise RuntimeError(
                        f"oxipng failed ({opt_proc.returncode}): {stderr}"
                    )
            candidate_tmp = work_tmp

        new_size = os.path.getsize(candidate_tmp)
        if new_size == 0:
            raise RuntimeError("optimizer produced empty output file")

        must_replace = needs_resize or needs_transpose
        should_replace = must_replace or (new_size < orig_size)

        if not should_replace:
            return ProcessResult(
                path=image_path,
                status="unchanged",
                orig_size=orig_size,
                new_size=orig_size,
                new_mtime_ns=orig_stat.st_mtime_ns,
                message="already optimal",
            )

        if config.dry_run:
            return ProcessResult(
                path=image_path,
                status="compressed",
                orig_size=orig_size,
                new_size=new_size,
                resized_from=orig_dims if needs_resize else None,
                resized_to=new_dims,
                new_mtime_ns=orig_stat.st_mtime_ns,
                message="dry-run",
            )

        replaced, new_stat = atomic_replace_preserving_meta(
            candidate_tmp, image_path, orig_stat
        )
        if not replaced or new_stat is None:
            return ProcessResult(
                path=image_path,
                status="skipped",
                orig_size=orig_size,
                new_size=orig_size,
                message="file changed during processing, skipped replace",
            )

        # candidate_tmp was renamed to image_path; remove from cleanup list
        if candidate_tmp in temp_files:
            temp_files.remove(candidate_tmp)

        return ProcessResult(
            path=image_path,
            status="compressed",
            orig_size=orig_size,
            new_size=new_stat.st_size,
            resized_from=orig_dims if needs_resize else None,
            resized_to=new_dims,
            new_mtime_ns=new_stat.st_mtime_ns,
        )

    except (UnidentifiedImageError, OSError, subprocess.TimeoutExpired, Exception) as exc:
        return ProcessResult(
            path=image_path,
            status="error",
            message=str(exc),
        )
    finally:
        for tmp in temp_files:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass


def acquire_lock(lock_path: str):
    parent = os.path.dirname(os.path.abspath(lock_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    handle = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        logging.error("Another instance is already running (lock: %s).", lock_path)
        sys.exit(1)
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def validate_args(args: argparse.Namespace) -> None:
    if args.max_dimension < 0:
        sys.exit("Error: --max-dimension must be >= 0")
    if not (1 <= args.jpeg_quality <= 100):
        sys.exit("Error: --jpeg-quality must be between 1 and 100")
    if not (1 <= args.png_speed <= 11):
        sys.exit("Error: --png-speed must be between 1 and 11")
    if args.workers < 1:
        sys.exit("Error: --workers must be >= 1")

    parts = args.png_quality.split("-")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        sys.exit("Error: --png-quality must be in MIN-MAX format (e.g. 65-85)")
    q_min, q_max = int(parts[0]), int(parts[1])
    if not (0 <= q_min <= q_max <= 100):
        sys.exit("Error: --png-quality values must satisfy 0 <= MIN <= MAX <= 100")

    for directory in args.directories:
        if not os.path.isdir(directory):
            sys.exit(f"Error: Directory not found: '{directory}'")


def parse_args() -> argparse.Namespace:
    default_workers = min(4, max(1, (os.cpu_count() or 2) - 1))
    parser = argparse.ArgumentParser(
        description="Resize and compress PNG/JPG images locally (TinyPNG-equivalent) with SQLite tracking."
    )
    parser.add_argument(
        "directories",
        nargs="+",
        help="One or more directories to scan recursively (e.g. WordPress wp-content/uploads paths).",
    )
    parser.add_argument(
        "--max-dimension",
        type=int,
        default=DEFAULT_MAX_DIMENSION,
        help=f"Resize images wider/taller than this in pixels (0 to disable). Default: {DEFAULT_MAX_DIMENSION}.",
    )
    parser.add_argument(
        "--jpeg-quality",
        type=int,
        default=DEFAULT_JPEG_QUALITY,
        help=f"JPEG quality for MozJPEG cjpeg / jpegoptim --max (1-100). Default: {DEFAULT_JPEG_QUALITY}.",
    )
    parser.add_argument(
        "--jpeg-encoder",
        choices=("auto", "mozjpeg", "jpegoptim"),
        default="auto",
        help="JPEG encoder: auto (prefers MozJPEG, falls back to jpegoptim), mozjpeg, or jpegoptim. Default: auto.",
    )
    parser.add_argument(
        "--png-quality",
        default=DEFAULT_PNG_QUALITY,
        help=f"Quality range for pngquant (MIN-MAX). Default: {DEFAULT_PNG_QUALITY}.",
    )
    parser.add_argument(
        "--png-speed",
        type=int,
        default=DEFAULT_PNG_SPEED,
        help=f"pngquant speed 1 (slowest/smallest) to 11 (fastest). Default: {DEFAULT_PNG_SPEED}.",
    )
    parser.add_argument(
        "--lossless",
        action="store_true",
        help="Lossless optimization only (skips pngquant and jpegoptim --max).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=default_workers,
        help=f"Parallel worker threads. Default: {default_workers}.",
    )
    parser.add_argument(
        "--db",
        default=DEFAULT_DB_FILE,
        help=f"Path to SQLite tracking database. Default: {DEFAULT_DB_FILE}.",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Directory name to skip (repeatable, e.g. --exclude cache --exclude updraft).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TOOL_TIMEOUT,
        help=f"Per-tool timeout in seconds. Default: {DEFAULT_TOOL_TIMEOUT}.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Measure potential savings without overwriting files or updating the database.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignore SQLite history and re-evaluate all discovered images.",
    )
    parser.add_argument(
        "--no-lock",
        action="store_true",
        help="Disable exclusive process lock file.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Only log warnings, errors, and final summary.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    validate_args(args)

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )

    tools = detect_tools(args.lossless, args.jpeg_encoder)
    if args.lossless:
        jpeg_desc = (
            f"mozjpeg ({tools.mozjpeg_jpegtran})"
            if (args.jpeg_encoder == "mozjpeg" or (args.jpeg_encoder == "auto" and tools.mozjpeg_jpegtran))
            else f"jpegoptim ({tools.jpegoptim})"
        )
    else:
        jpeg_desc = (
            f"mozjpeg ({tools.mozjpeg_cjpeg})"
            if (args.jpeg_encoder == "mozjpeg" or (args.jpeg_encoder == "auto" and tools.mozjpeg_cjpeg))
            else f"jpegoptim ({tools.jpegoptim})"
        )
    logging.info(
        "Tools ready: jpeg=%s, pngquant=%s, oxipng=%s",
        jpeg_desc,
        tools.pngquant if not args.lossless else "disabled (--lossless)",
        tools.oxipng,
    )

    lock_handle = None
    if not args.no_lock:
        lock_handle = acquire_lock(args.db + ".lock")

    stop_event = threading.Event()

    def handle_signal(signum, _frame):
        if not stop_event.is_set():
            logging.warning("Signal %d received; finishing in-flight images and stopping...", signum)
            stop_event.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    start_time = time.monotonic()
    conn = open_database(args.db)

    try:
        processed_index = load_processed_index(conn)
        exclude_dirs = set(args.exclude)
        images, skipped_db = discover_images(
            args.directories, exclude_dirs, processed_index, args.force
        )

        total = len(images)
        logging.info(
            "Found %d images to process (%d already tracked in %s). Workers: %d%s",
            total,
            skipped_db,
            args.db,
            args.workers,
            " [DRY RUN]" if args.dry_run else "",
        )

        if total == 0:
            return 0

        config = Config(
            max_dimension=args.max_dimension,
            jpeg_quality=args.jpeg_quality,
            jpeg_encoder=args.jpeg_encoder,
            png_quality=args.png_quality,
            png_speed=args.png_speed,
            lossless=args.lossless,
            tool_timeout=args.timeout,
            dry_run=args.dry_run,
        )

        compressed_count = 0
        unchanged_count = 0
        skipped_count = 0
        resized_count = 0
        error_count = 0
        total_orig_bytes = 0
        total_new_bytes = 0
        pending_db_writes = 0
        completed = 0

        image_iter = iter(images)
        max_in_flight = args.workers * 4

        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
            in_flight: Set[concurrent.futures.Future] = set()

            def submit_more() -> None:
                while len(in_flight) < max_in_flight and not stop_event.is_set():
                    try:
                        next_path = next(image_iter)
                    except StopIteration:
                        break
                    in_flight.add(
                        executor.submit(
                            process_single_image, next_path, tools, config, stop_event
                        )
                    )

            submit_more()

            while in_flight:
                done, in_flight = concurrent.futures.wait(
                    in_flight, return_when=concurrent.futures.FIRST_COMPLETED
                )

                for future in done:
                    res: ProcessResult = future.result()
                    if res.status == "aborted":
                        continue

                    completed += 1
                    if res.status == "compressed":
                        compressed_count += 1
                        total_orig_bytes += res.orig_size
                        total_new_bytes += res.new_size
                        saved = res.orig_size - res.new_size
                        pct = (saved / res.orig_size * 100.0) if res.orig_size > 0 else 0.0
                        resize_note = ""
                        if res.resized_from and res.resized_to:
                            resized_count += 1
                            resize_note = (
                                f", resized {res.resized_from[0]}x{res.resized_from[1]}"
                                f" to {res.resized_to[0]}x{res.resized_to[1]}"
                            )
                        logging.info(
                            "[%d/%d] %s: %s to %s (%+.1f%%%s)%s",
                            completed,
                            total,
                            res.path,
                            format_bytes(res.orig_size),
                            format_bytes(res.new_size),
                            -pct,
                            resize_note,
                            " [dry-run]" if args.dry_run else "",
                        )
                    elif res.status == "unchanged":
                        unchanged_count += 1
                        total_orig_bytes += res.orig_size
                        total_new_bytes += res.new_size
                        logging.info(
                            "[%d/%d] %s: unchanged (%s)",
                            completed,
                            total,
                            res.path,
                            format_bytes(res.orig_size),
                        )
                    elif res.status == "skipped":
                        skipped_count += 1
                        logging.warning(
                            "[%d/%d] Skipped %s (%s)",
                            completed,
                            total,
                            res.path,
                            res.message,
                        )
                    elif res.status == "error":
                        error_count += 1
                        logging.error(
                            "[%d/%d] Error on %s: %s",
                            completed,
                            total,
                            res.path,
                            res.message,
                        )

                    if (
                        not args.dry_run
                        and res.status in ("compressed", "unchanged")
                        and res.new_mtime_ns is not None
                    ):
                        conn.execute(
                            """
                            INSERT INTO processed_files (path, mtime_ns, size)
                            VALUES (?, ?, ?)
                            ON CONFLICT(path) DO UPDATE SET
                                mtime_ns = excluded.mtime_ns,
                                size = excluded.size
                            """,
                            (res.path, res.new_mtime_ns, res.new_size),
                        )
                        pending_db_writes += 1
                        if pending_db_writes >= 25:
                            conn.commit()
                            pending_db_writes = 0

                submit_more()

        if pending_db_writes > 0:
            conn.commit()

        elapsed = time.monotonic() - start_time
        saved_bytes = total_orig_bytes - total_new_bytes
        saved_pct = (saved_bytes / total_orig_bytes * 100.0) if total_orig_bytes > 0 else 0.0

        # Always print summary even with --quiet
        summary = (
            f"Done in {elapsed:.1f}s | compressed: {compressed_count} "
            f"(resized: {resized_count}), unchanged: {unchanged_count}, "
            f"skipped: {skipped_count}, already tracked: {skipped_db}, errors: {error_count} | "
            f"size: {format_bytes(total_orig_bytes)} to {format_bytes(total_new_bytes)} "
            f"(saved {format_bytes(saved_bytes)}, {saved_pct:.1f}%)"
        )
        print(summary, flush=True)
        return 1 if error_count > 0 else 0

    finally:
        conn.commit()
        conn.close()
        if lock_handle is not None:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_handle.close()


if __name__ == "__main__":
    sys.exit(main())

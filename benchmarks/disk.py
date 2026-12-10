from __future__ import annotations

import os
import random
import shutil
import sys
import tempfile
import time
from typing import List

from .runner import BenchmarkResult, TimedRunner

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None

# macOS fcntl commands (not exposed by Python's fcntl module on every version)
_F_NOCACHE = getattr(fcntl, "F_NOCACHE", 48)
_F_FULLFSYNC = getattr(fcntl, "F_FULLFSYNC", 51)
_IS_MAC = sys.platform == "darwin"


def _get_tmpdir() -> str:
    return tempfile.mkdtemp(prefix=f"serverbench_{os.getpid()}_disk_")


def _open_uncached(path: str, flags: int) -> int:
    """Open a file so that, where the OS allows it, its data bypasses the page cache.

    macOS: F_NOCACHE on the descriptor (reads and writes skip the unified buffer cache).
    Linux: nothing here; see _drop_cache(), which evicts the file after writing it.
    """
    fd = os.open(path, flags, 0o644)
    if _IS_MAC and fcntl is not None:
        try:
            fcntl.fcntl(fd, _F_NOCACHE, 1)
        except OSError:
            pass
    return fd


def _full_sync(fd: int) -> None:
    """Make written data durable on the device.

    On macOS os.fsync() only hands the data to the drive, which may keep it in its
    own cache; F_FULLFSYNC asks the drive to flush too.
    """
    if _IS_MAC and fcntl is not None:
        try:
            fcntl.fcntl(fd, _F_FULLFSYNC)
            return
        except OSError:
            pass
    os.fsync(fd)


def _drop_cache(fd: int) -> None:
    """Evict a file's (already synced, clean) pages from the page cache so the next
    read hits the device. Linux and other systems with posix_fadvise; no root needed."""
    if hasattr(os, "posix_fadvise"):
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


def _write_test_file(path: str, size_mb: int) -> None:
    """Write size_mb of random data, sync it and keep it out of the page cache."""
    chunk = os.urandom(1024 * 1024)
    fd = _open_uncached(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    try:
        for _ in range(size_mb):
            os.write(fd, chunk)
        _full_sync(fd)
        _drop_cache(fd)
    finally:
        os.close(fd)


def bench_seq_write(quick: bool = False) -> BenchmarkResult:
    size_mb = 64 if quick else 512
    chunk_mb = 1
    chunk = os.urandom(chunk_mb * 1024 * 1024)
    runner = TimedRunner("disk.seq_write", "disk", "MB/s", quick)

    def _run():
        tmpdir = _get_tmpdir()
        path = os.path.join(tmpdir, "seq_write.bin")
        try:
            fd = _open_uncached(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
            try:
                t0 = time.perf_counter()
                for _ in range(size_mb // chunk_mb):
                    os.write(fd, chunk)
                _full_sync(fd)
                elapsed = time.perf_counter() - t0
            finally:
                os.close(fd)
            return size_mb / elapsed, {"size_mb": size_mb}
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    return runner.run(_run)


def bench_seq_read(quick: bool = False) -> BenchmarkResult:
    size_mb = 64 if quick else 512
    chunk_size = 1024 * 1024
    runner = TimedRunner("disk.seq_read", "disk", "MB/s", quick)

    def _run():
        tmpdir = _get_tmpdir()
        path = os.path.join(tmpdir, "seq_read.bin")
        try:
            _write_test_file(path, size_mb)

            fd = _open_uncached(path, os.O_RDONLY)
            try:
                _drop_cache(fd)
                t0 = time.perf_counter()
                while os.read(fd, chunk_size):
                    pass
                elapsed = time.perf_counter() - t0
            finally:
                os.close(fd)
            return size_mb / elapsed, {"size_mb": size_mb}
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    return runner.run(_run)


def bench_random_read(quick: bool = False) -> BenchmarkResult:
    file_mb = 64 if quick else 512
    n_reads = 100 if quick else 1000
    block_size = 4096
    runner = TimedRunner("disk.random_read", "disk", "IOPS", quick)

    def _run():
        tmpdir = _get_tmpdir()
        path = os.path.join(tmpdir, "rand_read.bin")
        try:
            _write_test_file(path, file_mb)

            n_blocks = file_mb * 1024 * 1024 // block_size
            offsets = [random.randrange(n_blocks) * block_size for _ in range(n_reads)]

            fd = _open_uncached(path, os.O_RDONLY)
            try:
                # No readahead: each read should be a separate device access.
                if hasattr(os, "posix_fadvise"):
                    try:
                        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_RANDOM)
                    except OSError:
                        pass
                _drop_cache(fd)
                t0 = time.perf_counter()
                for offset in offsets:
                    os.pread(fd, block_size, offset)
                elapsed = time.perf_counter() - t0
            finally:
                os.close(fd)
            iops = n_reads / elapsed
            return iops, {"n_reads": n_reads, "block_size_kb": 4}
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    return runner.run(_run)


def bench_small_files_write(quick: bool = False) -> BenchmarkResult:
    n_files = 100 if quick else 1000
    file_size = 1024
    runner = TimedRunner("disk.small_write", "disk", "ops/s", quick)

    def _run():
        tmpdir = _get_tmpdir()
        try:
            data = os.urandom(file_size)
            t0 = time.perf_counter()
            for i in range(n_files):
                path = os.path.join(tmpdir, f"small_{i}.dat")
                with open(path, "wb") as f:
                    f.write(data)
            elapsed = time.perf_counter() - t0
            return n_files / elapsed, {"n_files": n_files, "file_size_kb": 1}
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    return runner.run(_run)


def bench_small_files_delete(quick: bool = False) -> BenchmarkResult:
    n_files = 100 if quick else 1000
    file_size = 1024
    runner = TimedRunner("disk.small_delete", "disk", "ops/s", quick)

    def _run():
        tmpdir = _get_tmpdir()
        try:
            data = os.urandom(file_size)
            paths = []
            for i in range(n_files):
                path = os.path.join(tmpdir, f"small_{i}.dat")
                with open(path, "wb") as f:
                    f.write(data)
                paths.append(path)

            t0 = time.perf_counter()
            for path in paths:
                os.unlink(path)
            elapsed = time.perf_counter() - t0
            return n_files / elapsed, {"n_files": n_files}
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    return runner.run(_run)


def run_all(quick: bool = False) -> List[BenchmarkResult]:
    return [
        bench_seq_write(quick),
        bench_seq_read(quick),
        bench_random_read(quick),
        bench_small_files_write(quick),
        bench_small_files_delete(quick),
    ]

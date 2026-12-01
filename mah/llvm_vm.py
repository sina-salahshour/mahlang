"""Finding and invoking the standalone LLVM runtime, `mah-llvm`."""

from __future__ import annotations

import gzip
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

_PACKAGE_PARENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOT_FOUND_MESSAGE = (
    "error: the LLVM runtime (mah-llvm) isn't built -- run 'make llvm' in the mah repo, "
    "or set MAH_LLVM to the mah-llvm binary"
)


class LlvmVmNotFound(Exception):
    pass


def vm_info(vm: str) -> tuple[str, str]:
    try:
        out = subprocess.run([vm, "--version"], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        raise LlvmVmNotFound(f"error: couldn't read the LLVM runtime version from {vm}: {e}") from e
    match = re.fullmatch(r"mah-llvm (\S+) \(LLVM [^,]+, ([^)]+)\)", out)
    if match is None:
        raise LlvmVmNotFound(f"error: unexpected 'mah-llvm --version' output: {out!r}")
    return match.group(1), match.group(2)


def _shared_libraries(vm: str) -> dict[str, str]:
    try:
        result = subprocess.run(["ldd", vm], capture_output=True, text=True)
    except OSError as e:
        raise LlvmVmNotFound(f"error: couldn't inspect shared libraries for {vm}: {e}") from e
    if result.returncode:
        raise LlvmVmNotFound(f"error: couldn't inspect shared libraries for {vm}: {result.stderr.strip()}")
    if "not found" in result.stdout:
        raise LlvmVmNotFound(f"error: {vm} has a shared-library dependency that isn't installed")
    libraries: dict[str, str] = {}
    for line in result.stdout.splitlines():
        match = re.match(r"\s*(\S+)\s+=>\s+(/.+?)\s+\(", line)
        if match is None:
            continue
        name, path = match.groups()
        if os.path.basename(name).startswith("ld-linux"):
            continue
        if "/" in name:
            raise LlvmVmNotFound(f"error: {vm} requires a library at a fixed path: {name}")
        if name.startswith(("libc.so", "libm.so", "libdl.so", "libpthread.so", "librt.so")):
            continue
        resolved = os.path.realpath(path)
        if not os.path.isfile(resolved):
            raise LlvmVmNotFound(f"error: shared library {path} for {vm} wasn't found")
        libraries[name] = resolved
    return libraries


def bundle_payload(vm: str, fallback_vm: str) -> bytes:
    """Pack both runtimes and their non-core dynamic libraries."""
    libraries = _shared_libraries(vm)
    for name, path in _shared_libraries(fallback_vm).items():
        if name in libraries and not os.path.samefile(libraries[name], path):
            raise LlvmVmNotFound(f"error: the runtimes require different copies of {name}")
        libraries[name] = path
    archive = io.BytesIO()
    with gzip.GzipFile(fileobj=archive, mode="wb", compresslevel=6, mtime=0) as stream, \
            tarfile.open(fileobj=stream, mode="w|") as tar:
        _add_file(tar, vm, "bin/mah-llvm", 0o755)
        _add_file(tar, fallback_vm, "bin/mah-vm", 0o755)
        for name, path in sorted(libraries.items()):
            _add_file(tar, path, f"lib/{name}", 0o644)
    return archive.getvalue()


def _add_file(tar: tarfile.TarFile, source: str, name: str, mode: int) -> None:
    info = tarfile.TarInfo(name)
    info.mode = mode
    with open(source, "rb") as f:
        info.size = os.fstat(f.fileno()).st_size
        tar.addfile(info, f)


def _environment() -> dict[str, str]:
    env = os.environ.copy()
    if "MAH_VM_FALLBACK" not in env:
        candidates = ([env["MAH_VM"]] if env.get("MAH_VM") else []) + [
            os.path.join(_PACKAGE_PARENT, "mah-vm"),
            os.path.join(_PACKAGE_PARENT, "runtime", "target", "release", "mah-vm"),
        ]
        for candidate in candidates:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                env["MAH_VM_FALLBACK"] = candidate
                break
    return env


def find_vm() -> str:
    override = os.environ.get("MAH_LLVM")
    if override:
        if not os.path.isfile(override) or not os.access(override, os.X_OK):
            raise LlvmVmNotFound(f"error: MAH_LLVM points to '{override}', which isn't an executable file")
        return override
    for candidate in (
        os.path.join(_PACKAGE_PARENT, "mah-llvm"),
        os.path.join(_PACKAGE_PARENT, "runtime-llvm", "target", "release", "mah-llvm"),
        os.path.join(_PACKAGE_PARENT, "runtime-llvm", "target", "debug", "mah-llvm"),
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    on_path = shutil.which("mah-llvm")
    if on_path:
        return on_path
    raise LlvmVmNotFound(NOT_FOUND_MESSAGE)


def run_file(path: str, args=()) -> int:
    vm = find_vm()
    sys.stdout.flush()
    sys.stderr.flush()
    return subprocess.run([vm, "run", path, *args], env=_environment()).returncode


def run_bytes(data: bytes, args=()) -> int:
    fd, path = tempfile.mkstemp(suffix=".mahc", prefix="mah-llvm-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return run_file(path, args)
    finally:
        os.unlink(path)


def run_test(path: str, index: int, timeout: float | None = None):
    return subprocess.run(
        [find_vm(), "test", path, str(index)],
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        env=_environment(),
    )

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


def find_aot_runner() -> str:
    for candidate in (
        os.path.join(_PACKAGE_PARENT, "mah-llvm-aot"),
        os.path.join(_PACKAGE_PARENT, "runtime-llvm", "target", "aot", "release", "mah-llvm"),
        shutil.which("mah-llvm-aot"),
    ):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise LlvmVmNotFound("error: the LLVM bundle launcher is missing; run 'make llvm' and reinstall mah")


def bundle_payload(vm: str, fallback_vm: str, runner: str, bytecode: bytes) -> bytes:
    """Compile the selected bytecode and pack its native code with both launchers."""
    with tempfile.TemporaryDirectory(prefix="mah-aot-") as work:
        source = os.path.join(work, "program.mahc")
        obj = os.path.join(work, "program.o")
        image = os.path.join(work, "program.so")
        with open(source, "wb") as f:
            f.write(bytecode)
        try:
            subprocess.run([vm, "emit-bundle-object", source, obj], check=True, capture_output=True, text=True)
            if os.path.isfile(obj):
                subprocess.run(
                    ["cc", "-shared", "-nostdlib", "-Wl,--no-undefined", "-o", image, obj],
                    check=True, capture_output=True, text=True,
                )
        except subprocess.CalledProcessError as e:
            raise LlvmVmNotFound(f"error: LLVM bundle compilation failed: {e.stderr.strip()}") from e
        except OSError as e:
            raise LlvmVmNotFound(f"error: LLVM bundle compilation failed: {e}") from e
        archive = io.BytesIO()
        with (
            gzip.GzipFile(fileobj=archive, mode="wb", compresslevel=6, mtime=0) as stream,
            tarfile.open(fileobj=stream, mode="w|") as tar,
        ):
            _add_file(tar, fallback_vm, "bin/mah-vm", 0o755)
            if os.path.isfile(image):
                _add_file(tar, runner, "bin/mah-llvm", 0o755)
                _add_file(tar, image, "bin/program.so", 0o644)
            else:
                tar.addfile(tarfile.TarInfo("bin/fallback-only"))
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

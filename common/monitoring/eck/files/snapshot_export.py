"""Lets a server outside the cluster pull the copy of the snapshot repository (README, "Off-site
copy"). Standard library only.

Commands:
- serve: runs in the pod <release>-snapshot-export-0, which the server starts by scaling the
  StatefulSet to 1. Waits until a copy exists and no copy or stage job runs, takes their locks,
  and writes the ready file with a new epoch: while that file exists, the copy does not change.
  After WINDOW_MINUTES it removes the file and releases the locks, also when the server never
  scales the StatefulSet back to 0.
- ready: the readiness probe.
- list: prints "epoch\t<epoch>" and "key\t<key id>", then "<size>\t<path>" for each file of the
  copy, relative to /copy/<repository>, with the size it has when sent.
- send <epoch>: reads paths from list on standard input, one per line, and writes these files
  as a tar stream to standard output. Exits with 3 when the window of that epoch ends, also in
  the middle of the transfer, so a transfer that ends with 0 was read in one window.

The server runs list and send with kubectl exec. An admission policy allows it no other command
(base/mip-infrastructure/rbac/eck-snapshot-export-rbac.yaml).

send encrypts every file but `current`, with the key in KEY_FILE (32 bytes, base64), so that the
server holds no readable log. The key stays in the cluster. A file is sent as:

  "ECK1" | key id (8 bytes) | IV (16) | ciphertext | tag (32)

- From the key K: encryption key = HMAC-SHA256(K, "eck-export encryption"), authentication key
  = HMAC-SHA256(K, "eck-export authentication"), IV key = HMAC-SHA256(K, "eck-export iv"), key
  id = the first 8 bytes of HMAC-SHA256(K, "eck-export key id").
- IV: the first 16 bytes of HMAC-SHA256(IV key, path | 0x00 | SHA-256 of the file). The same
  file always gives the same bytes, so the server can compare what it fetches again.
- Ciphertext: AES-256-CTR of the file, from libcrypto, the OpenSSL library of Python.
- Tag: HMAC-SHA256(authentication key, header | length of the path (2 bytes) | path |
  ciphertext). It binds the content to the path.
scripts/eck-pull-copy.py decrypts with the same rules.
"""

import base64
import ctypes
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import signal
import stat
import sys
import tarfile
import time
from pathlib import Path

COPY_ROOT = Path("/copy")
READY_FILE = Path("/run/export/ready")
# serve is PID 1 of its container. The ready file holds the start time of the serve that wrote
# it, so a file left by an earlier container of the pod (the emptyDir keeps it) is not taken.
SELF_STAT = Path("/proc/self/stat")
PID1_STAT = Path("/proc/1/stat")
LOCK = ".lock"
PARTIAL = ".part"
CURRENT = "current"
EPOCH = re.compile(r"[0-9a-f]{32}")
RETRY_SECONDS = 30
# Within a large file, send checks the window again after this many bytes.
CHECK_BYTES = 64 * 1024 * 1024
WINDOW_ENDED = 3
KEY_FILE = Path("/etc/export-key/key")
MAGIC = b"ECK1"
HEADER = 4 + 8 + 16
TAG = 32
OVERHEAD = HEADER + TAG
CHUNK = 1024 * 1024


class WindowEnded(Exception):
    pass


def libcrypto() -> ctypes.CDLL:
    """The OpenSSL library that Python uses for hashlib."""
    import _hashlib  # noqa: F401  (maps the library into the process)

    paths = []
    try:
        with open("/proc/self/maps") as maps:
            for line in maps:
                path = line.split()[-1]
                if path.startswith("/") and "libcrypto" in path and path not in paths:
                    paths.append(path)
    except OSError:
        pass
    paths += [
        "libcrypto.so.3",
        "libcrypto.so.1.1",
        "/opt/homebrew/opt/openssl@3/lib/libcrypto.3.dylib",
        "/usr/local/opt/openssl@3/lib/libcrypto.3.dylib",
    ]
    for path in paths:
        try:
            library = ctypes.CDLL(path)
        except OSError:
            continue
        if hasattr(library, "EVP_aes_256_ctr"):
            library.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
            library.EVP_CIPHER_CTX_new.argtypes = []
            library.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
            library.EVP_aes_256_ctr.restype = ctypes.c_void_p
            library.EVP_aes_256_ctr.argtypes = []
            library.EVP_EncryptInit_ex.restype = ctypes.c_int
            library.EVP_EncryptInit_ex.argtypes = [ctypes.c_void_p] * 3 + [
                ctypes.c_char_p
            ] * 2
            library.EVP_EncryptUpdate.restype = ctypes.c_int
            library.EVP_EncryptUpdate.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.POINTER(ctypes.c_int),
                ctypes.c_char_p,
                ctypes.c_int,
            ]
            return library
    raise OSError("no OpenSSL library with AES-256-CTR")


class Ctr:
    """AES-256-CTR. Encryption and decryption are the same operation."""

    library = None

    def __init__(self, key: bytes, iv: bytes):
        Ctr.library = Ctr.library or libcrypto()
        self.context = Ctr.library.EVP_CIPHER_CTX_new()
        cipher = Ctr.library.EVP_aes_256_ctr()
        if (
            not self.context
            or Ctr.library.EVP_EncryptInit_ex(self.context, cipher, None, key, iv) != 1
        ):
            raise OSError("AES-256-CTR could not start")

    def update(self, data: bytes) -> bytes:
        out = ctypes.create_string_buffer(len(data) + 16)
        length = ctypes.c_int(0)
        if (
            Ctr.library.EVP_EncryptUpdate(
                self.context, out, ctypes.byref(length), data, len(data)
            )
            != 1
        ):
            raise OSError("AES-256-CTR failed")
        return out.raw[: length.value]

    def __del__(self):
        if getattr(self, "context", None):
            Ctr.library.EVP_CIPHER_CTX_free(self.context)


class Keys:
    def __init__(self, key: bytes):
        self.encryption = hmac.digest(key, b"eck-export encryption", "sha256")
        self.authentication = hmac.digest(key, b"eck-export authentication", "sha256")
        self.iv = hmac.digest(key, b"eck-export iv", "sha256")
        self.id = hmac.digest(key, b"eck-export key id", "sha256")[:8]


def read_keys() -> Keys:
    key = base64.b64decode(KEY_FILE.read_text().strip(), validate=True)
    if len(key) != 32:
        raise ValueError("the key is not 32 bytes")
    return Keys(key)


def try_lock(path: Path) -> int | None:
    """An exclusive lock on a file or directory, read-only. None when it is held elsewhere."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    return descriptor


def lock_all(base: Path, deadline: float) -> list[int] | None:
    """The locks that the copy and stage jobs take (snapshot_copy.staging), waiting for a
    running job to end. None at the deadline."""
    while True:
        if (base / LOCK).exists():
            descriptors = []
            for path in (COPY_ROOT, base / LOCK):
                descriptor = try_lock(path)
                if descriptor is None:
                    break
                descriptors.append(descriptor)
            else:
                return descriptors
            for descriptor in descriptors:
                os.close(descriptor)
            message = "A copy or stage job uses the copy volume: waiting"
        else:
            # The copy job creates the lock when it first runs. Without it, a copy job can
            # start writing while the export holds only the lock of the copy volume.
            message = "No copy yet: waiting"
        if time.monotonic() > deadline:
            return None
        print(message, flush=True)
        time.sleep(RETRY_SECONDS)


def process_start(stat_file: Path) -> str:
    """The start time of a process: field 22 of /proc/<pid>/stat."""
    return stat_file.read_text().rsplit(")", 1)[1].split()[19]


def ready_state(epoch: str | None = None) -> dict | None:
    """The ready file, when the serve of this container wrote it, with this epoch if given."""
    try:
        state = json.loads(READY_FILE.read_text())
        start = process_start(PID1_STAT)
    except (OSError, ValueError, IndexError):
        return None
    if not isinstance(state, dict) or state.get("start") != start:
        return None
    if epoch is not None and state.get("epoch") != epoch:
        return None
    return state


def check(epoch: str) -> None:
    if ready_state(epoch) is None:
        raise WindowEnded


def serve(base: Path) -> int:
    # Scaling the StatefulSet to 0 is the normal end.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    READY_FILE.unlink(missing_ok=True)
    window = int(os.environ["WINDOW_MINUTES"]) * 60
    deadline = time.monotonic() + window
    descriptors = lock_all(base, deadline)
    if descriptors is None:
        print(
            "No copy, or the copy volume in use, for the whole window", file=sys.stderr
        )
    else:
        try:
            state = {"epoch": secrets.token_hex(16), "start": process_start(SELF_STAT)}
            partial = READY_FILE.with_name(READY_FILE.name + PARTIAL)
            partial.write_text(json.dumps(state))
            os.replace(partial, READY_FILE)
            remaining = max(0.0, deadline - time.monotonic())
            print(
                f"Ready: the copy does not change for {remaining / 60:.0f} minutes",
                flush=True,
            )
            time.sleep(remaining)
        finally:
            # The file first: list and send stop before the copy can change.
            READY_FILE.unlink(missing_ok=True)
            for descriptor in descriptors:
                os.close(descriptor)
        print("The window is over: locks released, not ready", flush=True)
    # Not ready until the StatefulSet is scaled to 0. Exiting would restart the container and
    # take the locks again.
    while True:
        time.sleep(3600)


def exported(relative: Path) -> bool:
    return relative.name != LOCK and not relative.name.endswith(PARTIAL)


def list_files(base: Path) -> int:
    state = ready_state()
    if state is None:
        print(
            "Not ready: scale the StatefulSet to 1 and wait for the pod",
            file=sys.stderr,
        )
        return 1
    if not base.is_dir():
        print(f"{base} does not exist: no copy yet", file=sys.stderr)
        return 1
    try:
        keys = read_keys()
    except (OSError, ValueError) as error:
        print(f"No valid key in {KEY_FILE}: {error}", file=sys.stderr)
        return 1

    def fail(error: OSError) -> None:
        raise error

    lines = []
    for directory, _, names in os.walk(base, onerror=fail):
        for name in names:
            path = Path(directory) / name
            relative = path.relative_to(base)
            info = path.lstat()
            # Regular files only, as send accepts.
            if exported(relative) and stat.S_ISREG(info.st_mode):
                size = info.st_size + (0 if str(relative) == CURRENT else OVERHEAD)
                lines.append(f"{size}\t{relative}")
    if ready_state(state["epoch"]) is None:
        print("The window ended during the list", file=sys.stderr)
        return WINDOW_ENDED
    header = f"epoch\t{state['epoch']}\nkey\t{keys.id.hex()}\n"
    sys.stdout.write(header + "".join(f"{line}\n" for line in sorted(lines)))
    return 0


def checked(base: Path, line: str) -> Path | None:
    """The file of a requested path, or None when the path is not a file of the copy."""
    relative = Path(line)
    if (
        not line
        or relative.is_absolute()
        or ".." in relative.parts
        or "\t" in line
        or not exported(relative)
    ):
        return None
    path = base / relative
    try:
        mode = path.lstat().st_mode
    except OSError:
        return None
    # No symbolic link: the copy job writes regular files only.
    return path if stat.S_ISREG(mode) else None


class Checked:
    """A file that checks the window while it is read."""

    def __init__(self, file, epoch: str):
        self.file = file
        self.epoch = epoch
        self.unchecked = 0

    def read(self, size: int = -1) -> bytes:
        data = self.file.read(size)
        self.unchecked += len(data)
        if self.unchecked >= CHECK_BYTES:
            self.unchecked = 0
            check(self.epoch)
        return data


class Encrypted:
    """A file of the copy as it is sent: header, ciphertext and tag. Checks the window while it
    is read. tarfile reads exactly the size that list gave."""

    def __init__(self, path: Path, name: str, keys: Keys, epoch: str):
        self.epoch = epoch
        self.unchecked = 0
        digest = hashlib.sha256()
        with open(path, "rb") as file:
            for chunk in iter(lambda: file.read(CHUNK), b""):
                digest.update(chunk)
                self.count(len(chunk))
        encoded = name.encode()
        iv = hmac.digest(keys.iv, encoded + b"\0" + digest.digest(), "sha256")[:16]
        header = MAGIC + keys.id + iv
        length = len(encoded).to_bytes(2, "big")
        self.mac = hmac.new(keys.authentication, header + length + encoded, "sha256")
        self.cipher = Ctr(keys.encryption, iv)
        self.file = open(path, "rb")
        self.buffer = bytearray(header)
        self.ended = False

    def count(self, size: int) -> None:
        self.unchecked += size
        if self.unchecked >= CHECK_BYTES:
            self.unchecked = 0
            check(self.epoch)

    def read(self, size: int = -1) -> bytes:
        while (size < 0 or len(self.buffer) < size) and not self.ended:
            chunk = self.file.read(CHUNK)
            if chunk:
                encrypted = self.cipher.update(chunk)
                self.mac.update(encrypted)
                self.buffer += encrypted
                self.count(len(chunk))
            else:
                self.buffer += self.mac.digest()
                self.ended = True
                self.file.close()
        if size < 0:
            size = len(self.buffer)
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data


def send(base: Path, epoch: str) -> int:
    if ready_state(epoch) is None:
        print("Not ready, or the window of another list: list again", file=sys.stderr)
        return 1
    try:
        keys = read_keys()
    except (OSError, ValueError) as error:
        print(f"No valid key in {KEY_FILE}: {error}", file=sys.stderr)
        return 1
    requested = [line.rstrip("\n") for line in sys.stdin if line.strip()]
    files = []
    for line in requested:
        path = checked(base, line)
        if path is None:
            print(f"Not a file of the copy: {line!r}", file=sys.stderr)
            return 2
        files.append((path, line))
    try:
        with tarfile.open(
            fileobj=sys.stdout.buffer, mode="w|", format=tarfile.PAX_FORMAT
        ) as tar:
            for path, name in files:
                check(epoch)
                info = tar.gettarinfo(path, arcname=name)
                if name == CURRENT:
                    with open(path, "rb") as file:
                        tar.addfile(info, Checked(file, epoch))
                else:
                    info.size += OVERHEAD
                    tar.addfile(info, Encrypted(path, name, keys, epoch))
            # The window is still open, so every file was read in it. If it is not, the
            # stream gets no end marker.
            check(epoch)
    except WindowEnded:
        print("The window ended during the transfer", file=sys.stderr)
        return WINDOW_ENDED
    return 0


def main() -> int:
    # As PID 1 the container gets no default SIGTERM handling.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    base = COPY_ROOT / os.environ["REPOSITORY"]
    command = sys.argv[1:]
    if command == ["serve"]:
        return serve(base)
    if command == ["ready"]:
        return 0 if ready_state() else 1
    if command == ["list"]:
        return list_files(base)
    if len(command) == 2 and command[0] == "send" and EPOCH.fullmatch(command[1]):
        return send(base, command[1])
    print("usage: snapshot_export.py serve|ready|list|send <epoch>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())

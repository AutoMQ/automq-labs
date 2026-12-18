"""Local-only EC2 key preparation. Also shipped for independent operators."""
import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys


def require(value):
    if not value:
        raise ValueError("Console key binding could not be verified")


def read_owned(path, private=False):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
            and info.st_size <= 16384 and not info.st_mode & (0o077 if private else 0o022))
    return path.read_bytes()


def write_new(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(fd)


def location(stage):
    ordinary = json.loads(read_owned(stage / "ordinary.auto.tfvars.json"))["ordinary"]
    name = ordinary["key_name"]
    require(ordinary["generated_key"] is True and re.fullmatch(r"automq-console-[a-f0-9]{16}", name))
    home = Path.home().resolve()
    folder = home / ".automq-console-keys" / name
    require(stage.resolve().parents[1] not in folder.parents)
    return folder / "id_ed25519", stage / (name + ".pub")


def public_value(path):
    raw = read_owned(path).strip()
    require(re.fullmatch(rb"ssh-ed25519 [A-Za-z0-9+/=]+", raw))
    data = base64.b64decode(raw.split()[1], validate=True)
    require(len(data) == 51 and data.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20"))
    return raw.decode("ascii")


def prepare(stage, *, create=False):
    """Never adopt an existing key. Only resume this exact deployment's receipt."""
    key, public = location(stage)
    folder = key.parent
    receipt = folder / "binding.json"
    package = sha256(read_owned(stage / "manifest.json")).hexdigest()
    for directory in (folder.parent, folder):
        require(not os.path.lexists(directory / ".git"))
        if directory == folder.parent and create:
            directory.mkdir(mode=0o700, exist_ok=True)
        if directory == folder and not os.path.lexists(folder):
            require(create and not os.path.lexists(public) and not os.path.lexists(stage / "terraform.tfstate")
                    and not os.path.lexists(stage / "terraform.tfstate.backup")
                    and not os.path.lexists(stage / ".automq-native-lifecycle" / "journal.json"))
            keygen = shutil.which("ssh-keygen")
            require(keygen)
            # Exclusive reservation. A partial or competing generation must never replace a key.
            folder.mkdir(mode=0o700)
            write_new(folder / ".gitignore", b"*\n")
            subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(key)],
                           stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15, umask=0o077)
            binding = dict(package=package, private_sha256=sha256(read_owned(key, True)).hexdigest(),
                           public=public_value(key.with_suffix(".pub")))
            write_new(receipt, json.dumps(binding).encode())
        info = directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)
    original = read_owned(receipt, True)
    binding = json.loads(original)
    if binding["package"] != package:
        # Only the local, explicitly approved upgrade may extend the receipt.
        # Never accept an alias from a downloaded bundle or change the old key.
        approval = folder / ("upgrade-" + package + ".sha256")
        require(read_owned(approval, True) == sha256(original).hexdigest().encode())
    require(binding["public"] == public_value(key.with_suffix(".pub"))
            and binding["private_sha256"] == sha256(read_owned(key, True)).hexdigest())
    if create and not os.path.lexists(public):
        write_new(public, (binding["public"] + "\n").encode())
    require(public_value(public) == binding["public"])
    return key


if __name__ == "__main__":
    try:
        stage = Path(__file__).resolve().parent
        metadata = json.loads(read_owned(stage / "manifest.json"))
        require(metadata["operator_key"] == "ed25519-v1")
        for name in ("main.tf.json", "ordinary.auto.tfvars.json", "prepare-console-key.py"):
            require(sha256((stage / name).read_bytes()).hexdigest() == metadata["file_sha256"][name])
        print("Back up this private key securely:", prepare(stage, create=True))
    except (ValueError, KeyError, OSError, TypeError, subprocess.SubprocessError):
        sys.exit("Cannot verify the dedicated Console key. Check ssh-keygen and restore the original key directory and public file. Do not replace a key.")

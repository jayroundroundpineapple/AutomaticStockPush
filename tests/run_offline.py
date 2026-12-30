"""Run unit tests in a disposable copy with file-only Git and loopback-only Python sockets."""
import argparse
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
BASE = "33eca36"


def run_suite():
    import contextlib
    import socket
    import unittest
    original = socket.socket.connect

    def connect(sock, address):
        if sock.family != socket.AF_UNIX and address[0] not in {"127.0.0.1", "::1", "localhost"}:
            raise RuntimeError("external socket disabled during tests")
        return original(sock, address)

    socket.socket.connect = connect
    sys.path.insert(0, str(Path.cwd()))
    runner = unittest.TextTestRunner(stream=sys.stderr, verbosity=0)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        result = runner.run(unittest.defaultTestLoader.discover("tests"))
    print(f"total={result.testsRun} errors={len(result.errors)} failures={len(result.failures)} skipped={len(result.skipped)}")
    return int(not result.wasSuccessful())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("baseline", "original-tests", "candidate"), default="candidate")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="autopush-check-") as tmp:
        out = Path(tmp)
        folders = ["config", "state", "reports", "scripts", "src", "tests", ".github"]
        raw = subprocess.check_output(["git", "archive", BASE, *folders], cwd=ROOT)
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            archive.extractall(out, filter="data")
        if args.suite != "baseline":
            local = ["src", "scripts", ".github", "config"]
            if args.suite == "candidate":
                local.append("tests")
            for name in local:
                shutil.rmtree(out/name)
            names = subprocess.check_output(["git", "ls-files", "-co", "--exclude-standard", "-z", "--", *local],
                                            cwd=ROOT).decode().split("\0")
            for name in names:
                path = ROOT/name
                if not name or not path.is_file() or path.is_symlink() or path.name.startswith(".env"):
                    continue
                dst = out/name
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dst)
        env = {"HOME": tmp, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath + ":/usr/sbin:/sbin",
               "LANG":"en_US.UTF-8", "GIT_ALLOW_PROTOCOL":"file", "GIT_CONFIG_NOSYSTEM":"1",
               "GIT_CONFIG_GLOBAL":os.devnull, "PYTHONDONTWRITEBYTECODE":"1"}
        return subprocess.call([sys.executable, "-B", str(Path(__file__).resolve()), "--worker"], cwd=out, env=env)


if __name__ == "__main__":
    raise SystemExit(run_suite() if sys.argv[1:] == ["--worker"] else main())

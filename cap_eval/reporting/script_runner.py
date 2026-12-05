"""Run the generated report script within the offline Docker phase."""

import resource
import subprocess
import sys
import tempfile


def main():
    limit = 384 * 1024
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024**2, 256 * 1024**2))
    resource.setrlimit(resource.RLIMIT_CPU, (20, 20))
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        result = subprocess.run(
            [sys.executable, "-I", "-S", *sys.argv[1:]], cwd="/tmp",
            env={"PATH": "/usr/bin:/bin", "HOME": "/tmp", "LANG": "C.UTF-8"},
            stdout=stdout, stderr=stderr, check=False,
        )
        if result.returncode != 0:
            # The script has seen the real data. Its stdout and stderr stay out of model feedback.
            return 1
        stdout.seek(0)
        sys.stdout.buffer.write(stdout.read(limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

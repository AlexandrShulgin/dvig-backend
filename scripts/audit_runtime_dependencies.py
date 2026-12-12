from pathlib import Path
from tempfile import TemporaryDirectory
from subprocess import run, DEVNULL


if __name__ == '__main__':
    with TemporaryDirectory() as directory:
        requirements = Path(directory) / 'requirements.txt'
        run(
            ['uv', 'export', '--locked', '--no-dev', '--no-emit-project', '--no-hashes', '-o', str(requirements)],
            stdout=DEVNULL,
            check=True,
        )
        result = run(['pip-audit', '--no-deps', '--disable-pip', '-r', str(requirements)], check=False)
        raise SystemExit(result.returncode)

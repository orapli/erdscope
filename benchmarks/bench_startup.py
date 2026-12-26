#!/usr/bin/env python3
"""Compare how fast different builds of erdscope start and generate.

    python3 benchmarks/bench_startup.py \\
        --build "script=python erd.py" --build "binary=dist/erdscope"

Each build runs `--version` and then generates a diagram from the synthetic
schemas of gen_schema.py. Prints a Markdown table of the first run (cold: the
operating system has not seen the file yet) and the median of the later runs,
in milliseconds. Exits non-zero if any build fails to run.
"""
import argparse
import shlex
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen_schema  # noqa: E402  (benchmarks/gen_schema.py, same directory)


def time_runs(command, runs):
    """Milliseconds for each run, the first one included."""
    samples = []
    for _ in range(runs + 1):
        start = time.perf_counter()
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
        samples.append((time.perf_counter() - start) * 1000)
    return samples


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--build', action='append', required=True, metavar='NAME=COMMAND',
                   help='A build to measure (repeatable); use / in paths')
    p.add_argument('--tables', default='100,1000',
                   help='Comma-separated table counts (default: 100,1000)')
    p.add_argument('--runs', type=int, default=5,
                   help='Runs after the first one (default: 5)')
    args = p.parse_args()
    sizes = [int(n) for n in args.tables.split(',')]

    print('| Build | First start | Start | '
          + ' | '.join(f'{n} tables' for n in sizes) + ' |')
    print('|---|' + '---:|' * (len(sizes) + 2))
    with tempfile.TemporaryDirectory() as tmp:
        for n in sizes:
            gen_schema.generate(n, Path(tmp) / f'{n}.db')
        for build in args.build:
            name, _, command = build.partition('=')
            command = shlex.split(command)
            start = time_runs(command + ['--version'], args.runs)
            cells = [start[0], statistics.median(start[1:])]
            for n in sizes:
                url = 'sqlite:///' + (Path(tmp) / f'{n}.db').as_posix()
                out = str(Path(tmp) / 'out.html')
                cells.append(statistics.median(
                    time_runs(command + [url, '-o', out], args.runs)[1:]))
            print(f'| {name} | ' + ' | '.join(f'{ms:.0f}' for ms in cells) + ' |',
                  flush=True)


if __name__ == '__main__':
    main()

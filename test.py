#!/usr/bin/env python3
# -----------------------------------------------------------------------------
# Copyright (C) 2026 Iliyas Jorio.
# This file is part of GitFourchette, distributed under the GNU GPL v3.
# For full terms, see the included LICENSE file.
# -----------------------------------------------------------------------------

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

import pytest

WINDOWS = sys.platform == "win32"

MUTATION_BASELINE = Path("test/mutmut-baseline.json")
MUTATION_THRESHOLD = 70.0  # percent
MUTATION_DETECTED = {"killed", "timeout", "segfault", "caught by type check"}
MUTATION_UNDETECTED = {"survived"}


def die(message: str):
    print(message, file=sys.stderr)
    sys.exit(1)


def mutationScores() -> tuple[dict[str, tuple[int, int]], Counter]:
    """ Return {module: (detected, testedTotal)} and a tally of all mutant statuses. """
    output = subprocess.run([sys.executable, "-m", "mutmut", "results", "--all", "true"],
                            capture_output=True, text=True, check=True).stdout
    tally = Counter()
    scores = defaultdict(lambda: [0, 0])
    for line in output.splitlines():
        mutant, sep, status = line.strip().rpartition(": ")
        if not sep:
            continue
        tally[status] += 1
        module = mutant.rpartition(".")[0]
        if status in MUTATION_DETECTED:
            scores[module][0] += 1
            scores[module][1] += 1
        elif status in MUTATION_UNDETECTED:
            scores[module][1] += 1
    return {m: (d, n) for m, (d, n) in sorted(scores.items()) if n}, tally


def checkMutationScores(updateBaseline: bool) -> bool:
    """
    Ratchet: the overall mutation score must reach MUTATION_THRESHOLD, modules new to the
    baseline must reach MUTATION_THRESHOLD too (unless updateBaseline records them as they are),
    and no module may drop below its baseline.
    Mutants that no test reaches ("no tests") don't count towards the score.
    """
    scores, tally = mutationScores()
    if not scores:
        print("*** No mutation results. Did mutmut run?")
        return False
    if tally["not checked"]:
        print(f"*** {tally['not checked']} mutants weren't checked. Was the mutmut run interrupted?")
        return False

    baseline = json.loads(MUTATION_BASELINE.read_text()) if MUTATION_BASELINE.exists() else {}
    ok = True

    print(f"\n{'Module':45} {'Score':>7} {'Baseline':>8}")
    for module, (detected, total) in scores.items():
        score = 100 * detected / total
        # Allow one mutant's worth of slack for flaky tests
        slackScore = 100 * min(detected + 1, total) / total
        if module in baseline:
            required = baseline[module]
            verdict = "" if score >= MUTATION_THRESHOLD else "(below target)"
        elif updateBaseline:
            required = 0.0
            verdict = "(new)" if score >= MUTATION_THRESHOLD else "(new, below target)"
        else:
            required = MUTATION_THRESHOLD
            verdict = "(new)"
        if slackScore < required:
            verdict = "FAIL"
            ok = False
        baselineText = f"{baseline[module]:.1f}%" if module in baseline else "-"
        print(f"{module:45} {score:6.1f}% {baselineText:>8} {verdict}")

    detected = sum(d for d, _ in scores.values())
    total = sum(n for _, n in scores.values())
    overall = 100 * detected / total
    overallOk = overall >= MUTATION_THRESHOLD
    ok &= overallOk
    print(f"{'OVERALL':45} {overall:6.1f}% {MUTATION_THRESHOLD:7.1f}% {'' if overallOk else 'FAIL'}")
    print(f"({detected} detected, {total - detected} survived, {tally['no tests']} not reached by any test)")

    if updateBaseline:
        # Only ever raise the bar. Modules that left the scope drop out of the baseline.
        newBaseline = {}
        for module, (d, n) in scores.items():
            score = int(1000 * d / n) / 10  # round down to 0.1%
            newBaseline[module] = max(score, baseline.get(module, 0.0))
        MUTATION_BASELINE.write_text(json.dumps(newBaseline, indent=4) + "\n")
        print(f"Updated {MUTATION_BASELINE}")
    elif not ok:
        print(f"*** Mutation score check failed. Strengthen the tests so they catch the surviving mutants "
              f"(see: mutmut results), or lower the module's baseline in {MUTATION_BASELINE} if that's justified.")
    return ok


def runMutationTests(qt: str, updateBaseline: bool):
    if not importlib.util.find_spec("mutmut"):
        die("*** mutmut isn't installed. Run: pip install -e .[test]")
    env = dict(os.environ, CI="1", QT_QPA_PLATFORM="offscreen", PYTEST_QT_API=qt)
    exitCode = subprocess.run([sys.executable, "-m", "mutmut", "run"], env=env, check=False).returncode
    if exitCode != 0:
        die(f"*** mutmut run failed (exit code {exitCode})")
    sys.exit(0 if checkMutationScores(updateBaseline) else 1)


def run():
    thisFile = Path(__file__)
    os.chdir(thisFile.parent)

    parser = argparse.ArgumentParser(description="Kick off GitFourchette test suite",
                                     epilog="Additional arguments are forwarded to pytest (see: pytest --help).")
    parser.add_argument("--cov", action="store_true", help="produce coverage report")
    parser.add_argument("--visual", action="store_true", help="run tests visually (takes MUCH longer than offscreen!)")
    parser.add_argument("--qt", default="pyqt6", choices=["pyqt6", "pyside6", "pyqt5"], help="Qt bindings to use (pyqt6 by default)")
    parser.add_argument("-1", dest="single", action="store_true", help="run a single test at a time (don't use python-xdist)")
    parser.add_argument("--with-network", action="store_true", help="run tests that require network access")
    parser.add_argument("--with-fuse", action="store_true", help="run tests that require FUSE")
    parser.add_argument("-g", "--live-logging", action="store_true", help="enable live logging (recommended with -1)")
    parser.add_argument("--mutate", action="store_true", help="run mutation tests (mutmut) and check the scores against the baseline")
    parser.add_argument("--mutate-update-baseline", action="store_true", help="like --mutate, then raise the baseline to the current scores")
    if WINDOWS:
        parser.add_argument("--bash", help="where to find bash.exe to run shell scripts")

    args, forwardArgs = parser.parse_known_args()
    extraArgs = []

    if args.mutate or args.mutate_update_baseline:
        if forwardArgs:
            die("*** --mutate doesn't forward arguments to pytest; configure [tool.mutmut] in pyproject.toml instead.")
        runMutationTests(args.qt, args.mutate_update_baseline)

    hasXdist = bool(importlib.util.find_spec("xdist"))

    if args.visual:
        args.single = True
    else:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"

    if args.with_network:
        os.environ["TESTNET"] = "1"

    if args.with_fuse:
        os.environ["TESTFUSE"] = "1"

    if WINDOWS:
        if not args.bash:  # Detect bash.exe
            try:
                bash = subprocess.run(["cygpath", "-aw", "/usr/bin/bash"], capture_output=True, text=True, check=True).stdout
                args.bash = bash.strip()
            except OSError:
                die("*** Please run test.py under Git Bash, or pass `--bash=<path to bash.exe>`")
        os.environ["TESTWINDOWSBASH"] = args.bash

    if args.single:
        pass
    elif hasXdist:
        extraArgs.extend(["-n", "auto"])
    else:
        print("*** NOTE: pytest-xdist is not installed. Tests will not be parallelized.")

    if args.live_logging:
        extraArgs.extend(["--log-cli-level=0"])
        if not args.single and hasXdist:
            die("*** Live logging won't work with parallel tests. Please pass -1 or drop -g.")

    if args.cov:
        extraArgs.extend(["--cov=gitfourchette", "--cov-report=term", "--cov-report=html"])

    os.environ["PYTEST_QT_API"] = args.qt
    exitCode = pytest.main(extraArgs + forwardArgs)
    sys.exit(exitCode)


if __name__ == '__main__':
    run()

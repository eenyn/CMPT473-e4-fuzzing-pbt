#!/usr/bin/env python3
"""Sort saved failing inputs by symptom, check fixes, and tabulate time to bug.

    scripts/time_to_bug.py symptoms [--trials trials] [--repro PATH] [--out symptoms.tsv]
    scripts/time_to_bug.py minimize INPUT [--out min.sheet] [--repro PATH]
    scripts/time_to_bug.py compare symptoms.tsv symptoms-fixed.tsv
    scripts/time_to_bug.py table bugs.toml [--symptoms symptoms.tsv]

symptoms  replays every input in TRIALS/CONFIG/trial-K/artifacts/ with
          sheet-repro and writes a row per input with its configuration,
          trial, the time it was saved (from artifacts.csv), its file, exit
          code and symptom. The symptom names the check that failed and
          where. For a standard-library hardening check or a sanitizer error
          it gives the first stack frame in src/. For UBSan it gives the
          message, for a failed invariant the invariant, and an input still
          running after the timeout is a "hang". It then prints each symptom
          with a count and an example.

minimize  shrinks INPUT while keeping its symptom, by delta debugging. It
          tries removing chunks of lines and then of characters, and keeps a
          removal only if sheet-repro still reports exactly the same symptom.
          libFuzzer's -minimize_crash keeps *any* crash, so it often slides
          from the bug you are studying to an easier one.

compare   is for fix-and-replay. Replay the same inputs with a sheet-repro
          built from a patched copy of the source (symptoms --repro ... --out
          symptoms-fixed.tsv), then compare the two files. For each original
          symptom it counts the inputs the patch stopped from failing, those
          still failing the same way, and those now failing differently.

table     labels each input with a bug from bugs.toml. It prints the first
          time each bug was found in each trial, and for each configuration
          how many trials found it and the median time they took.

bugs.toml names your bugs and the symptoms that belong to each one. A symptom
pattern is a regular expression, searched for in the symptom text.

    [[bug]]
    name = "short-name"
    symptoms = ["heap-use-after-free in Widget::grow", "invariant violated at src/x\\.cpp:12"]

Every input must match exactly one bug. Inputs that match none, or more than
one, are listed so you can fix the patterns. The median ranks "not found"
after every time, so it is "not found" unless more than half of the trials
found the bug.
"""

import argparse
import csv
import dataclasses
import os
import re
import statistics
import subprocess
import sys
import tempfile
import tomllib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple, Self

# Seconds a replay may run before the input counts as a hang. This is longer
# than the fuzzers' 2-second limit, so slow but finite inputs are not
# mistaken for hangs.
REPLAY_TIMEOUT_S = 5

# While minimizing anything but a hang, a candidate that runs this long has
# turned into a different failure, usually a hang, so it is rejected early.
CANDIDATE_TIMEOUT_S = 1

# The symptom of an input that sheet-repro accepts or rejects normally.
NO_FAILURE = "no failure"

NOT_FOUND = "not found"

# Patterns for the reports that sheet-repro's checks print.
INVARIANT = re.compile(r"invariant violated at \S*?(src/\S+?): (.*)")
SANITIZER = re.compile(r"ERROR: (\w+Sanitizer): ([\w-]+)")
HARDENING = re.compile(r"Assertion '(.+?)' failed")  # libstdc++ _GLIBCXX_ASSERTIONS
UBSAN = re.compile(r"\S*?(src/[^:\s]+:\d+):\d+: runtime error: (.*)")
# A stack frame in the program, such as "#3 0x... in FUNCTION /path/src/file.cpp:290:14"
PROGRAM_FRAME = re.compile(r"#\d+ 0x[0-9a-f]+ in (.+?) \S*?(src/[^:\s]+(?::\d+)?)", re.MULTILINE)


class Replay(NamedTuple):
    """How sheet-repro ended on one input."""

    exit: int
    symptom: str


@dataclass(frozen=True, slots=True)
class Replayed:
    """One saved input and its symptom, as a row of symptoms.tsv."""

    config: str
    trial: int
    time_s: float  # seconds into the trial, or -1 if artifacts.csv does not list it
    file: str  # the path from the current directory
    exit: int
    symptom: str

    @classmethod
    def from_row(cls, row: dict[str, str]) -> Self:
        return cls(
            config=row["config"],
            trial=int(row["trial"]),
            time_s=float(row["time_s"]),
            file=row["file"],
            exit=int(row["exit"]),
            symptom=row["symptom"],
        )


FIELDS = tuple(f.name for f in dataclasses.fields(Replayed))


# --- Replaying inputs ------------------------------------------------------------


def replay_one(repro: Path, path: Path, timeout: float = REPLAY_TIMEOUT_S) -> Replay:
    """Runs sheet-repro on one input and names its symptom."""
    try:
        result = subprocess.run(
            [str(repro), str(path)],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return Replay(124, f"hang (still running after {REPLAY_TIMEOUT_S} s)")
    if symptom := describe(result.stderr + result.stdout):
        return Replay(result.returncode, symptom)
    if result.returncode in (0, 1):  # the input was accepted, or rejected with a diagnostic
        return Replay(result.returncode, NO_FAILURE)
    return Replay(result.returncode, f"exit {result.returncode}, no report")


def describe(report: str) -> str | None:
    """Names the check that failed and where, in a form that survives rebuilds."""
    if found := INVARIANT.search(report):
        return f"invariant violated at {found.group(1)}: {found.group(2).strip()}"
    if found := HARDENING.search(report):
        return f"hardening: '{found.group(1)}' failed{where(report, found.end())}"
    if found := SANITIZER.search(report):
        detector, kind = found.groups()
        return f"{detector} {kind}{where(report, found.end())}"
    if found := UBSAN.search(report):
        return f"UBSan: {found.group(2).strip()} ({found.group(1)})"
    return None


def where(report: str, start: int) -> str:
    """The first stack frame in the program after `start`, or "" if there is none."""
    frame = PROGRAM_FRAME.search(report, start)
    return f" in {short_function(frame.group(1))} ({frame.group(2)})" if frame else ""


def short_function(name: str) -> str:
    """Shortens sheet::detail::(anonymous namespace)::Resolver::run() to Resolver::run."""
    name = name.replace("(anonymous namespace)::", "").split("(", 1)[0]
    return name.removeprefix("sheet::").removeprefix("detail::")


def saved_times(trial_dir: Path) -> dict[str, float]:
    """When each artifact was saved, in seconds into the trial, from artifacts.csv."""
    index = trial_dir / "artifacts.csv"
    if not index.exists():
        return {}
    with index.open(newline="") as handle:
        return {row["file"]: float(row["time_s"]) for row in csv.DictReader(handle)}


def replay_all(trials: Path, repro: Path) -> list[Replayed]:
    """Replays every saved input under `trials`, using half the machine's cores."""
    saved: list[tuple[str, int, float, Path]] = []
    for trial_dir in sorted(trials.glob("*/trial-*")):
        times = saved_times(trial_dir)
        trial = int(trial_dir.name.removeprefix("trial-"))
        for path in sorted((trial_dir / "artifacts").glob("*")):
            if path.is_file():
                saved.append((trial_dir.parent.name, trial, times.get(path.name, -1.0), path))
    workers = max(1, (os.cpu_count() or 2) // 2)
    with ThreadPoolExecutor(workers) as pool:
        replays = list(pool.map(lambda item: replay_one(repro, item[3]), saved))
    return [
        Replayed(config, trial, time_s, str(path), replay.exit, replay.symptom)
        for (config, trial, time_s, path), replay in zip(saved, replays, strict=True)
    ]


def write_tsv(replayed: Iterable[Replayed], out: Path) -> None:
    with out.open("w", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(FIELDS)
        writer.writerows(dataclasses.astuple(r) for r in replayed)


def read_tsv(path: Path) -> list[Replayed]:
    with path.open(newline="") as handle:
        return [Replayed.from_row(row) for row in csv.DictReader(handle, delimiter="\t")]


def command_symptoms(args: argparse.Namespace) -> int:
    if not os.access(args.repro, os.X_OK):
        print(f"error: {args.repro} is not built (see the repro preset)", file=sys.stderr)
        return 1
    replayed = replay_all(args.trials, args.repro)
    write_tsv(replayed, args.out)
    counts = Counter(r.symptom for r in replayed)
    example = {r.symptom: r.file for r in reversed(replayed)}  # the first input with each
    print(f"{len(replayed)} inputs replayed; {len(counts)} symptoms; written to {args.out}\n")
    for symptom, count in counts.most_common():
        print(f"{count:5d}  {symptom}\n       e.g. {example[symptom]}")
    return 0


# --- Minimizing ------------------------------------------------------------------


def ddmin(items: list[str], keeps_symptom: Callable[[list[str]], bool]) -> list[str]:
    """Zeller's delta debugging. Returns a 1-minimal sublist that keeps the symptom."""
    n = 2
    while len(items) >= 2:
        size = -(-len(items) // n)  # ceiling division
        chunks = [items[i : i + size] for i in range(0, len(items), size)]
        for i in range(len(chunks)):
            if keeps_symptom(chunks[i]):
                items, n = chunks[i], 2
                break
            complement = [x for j, chunk in enumerate(chunks) if j != i for x in chunk]
            if len(chunks) > 2 and keeps_symptom(complement):
                items, n = complement, max(n - 1, 2)
                break
        else:
            if n >= len(items):
                break
            n = min(n * 2, len(items))
    return items


@dataclass(slots=True)
class Minimizer:
    """Tests whether candidate texts keep a symptom, within a budget of runs."""

    repro: Path
    target: str
    candidate: Path  # where each candidate is written for sheet-repro to read
    max_runs: int
    runs: int = 0
    _seen: dict[str, bool] = field(default_factory=dict)

    @property
    def out_of_runs(self) -> bool:
        return self.runs >= self.max_runs

    def keeps(self, parts: Sequence[str]) -> bool:
        text = "".join(parts)
        if text not in self._seen:
            if self.out_of_runs:
                return False  # keep what has been found so far
            self.runs += 1
            self.candidate.write_text(text, errors="surrogateescape")
            timeout = REPLAY_TIMEOUT_S if self.target.startswith("hang") else CANDIDATE_TIMEOUT_S
            self._seen[text] = (
                replay_one(self.repro, self.candidate, timeout).symptom == self.target
            )
        return self._seen[text]

    def minimize(self, text: str) -> str:
        lines = ddmin(text.splitlines(keepends=True), self.keeps)
        return "".join(ddmin(list("".join(lines)), self.keeps))


def command_minimize(args: argparse.Namespace) -> int:
    original = args.input.read_text(errors="surrogateescape")
    target = replay_one(args.repro, args.input).symptom
    if target == NO_FAILURE:
        print(f"error: {args.input} does not fail", file=sys.stderr)
        return 1
    print(f"keeping: {target}")
    with tempfile.TemporaryDirectory() as scratch:
        minimizer = Minimizer(args.repro, target, Path(scratch) / "candidate.sheet", args.max_runs)
        result = minimizer.minimize(original)
    args.out.write_text(result, errors="surrogateescape")
    print(
        f"{len(original)} -> {len(result)} bytes after {minimizer.runs} runs; written to {args.out}"
    )
    if minimizer.out_of_runs:
        print(f"stopped at --max-runs {args.max_runs}; run minimize again on {args.out} to go on")
    return 0


# --- Comparing replays ------------------------------------------------------------


class Change(StrEnum):
    """What a patch did to one input that failed before it."""

    FIXED = "fixed"
    SAME = "unchanged"
    DIFFERENT = "different"
    MISSING = "not replayed"


def command_compare(args: argparse.Namespace) -> int:
    after = {r.file: r for r in read_tsv(args.fixed)}
    changes: dict[str, Counter[Change]] = defaultdict(Counter)  # by symptom before the patch
    now: dict[str, Counter[str]] = defaultdict(Counter)  # symptoms of DIFFERENT inputs
    for old in {r.file: r for r in read_tsv(args.original)}.values():
        new = after.get(old.file)
        if new is None:
            change = Change.MISSING
        elif new.symptom == NO_FAILURE:
            change = Change.FIXED
        elif new.symptom == old.symptom:
            change = Change.SAME
        else:
            change = Change.DIFFERENT
            now[old.symptom][new.symptom] += 1
        changes[old.symptom][change] += 1

    print("fixed  same  different  symptom before the patch")
    for symptom, counts in sorted(changes.items(), key=lambda item: -item[1][Change.FIXED]):
        print(
            f"{counts[Change.FIXED]:5d} {counts[Change.SAME]:5d} "
            f"{counts[Change.DIFFERENT]:10d}  {symptom}"
        )
        for new_symptom, n in now[symptom].most_common():
            print(f"{'':23}-> {n} now: {new_symptom}")
        if counts[Change.MISSING]:
            print(f"{'':23}({counts[Change.MISSING]} missing from the second file)")
    return 0


# --- Tabulating time to bug --------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Bug:
    name: str
    patterns: tuple[re.Pattern[str], ...]

    def matches(self, symptom: str) -> bool:
        return any(pattern.search(symptom) for pattern in self.patterns)


def load_bugs(path: Path) -> list[Bug]:
    raw = tomllib.loads(path.read_text())
    bugs = [
        Bug(str(entry["name"]), tuple(re.compile(p) for p in entry.get("symptoms", [])))
        for entry in raw.get("bug", [])
    ]
    if not bugs:
        raise ValueError(f"{path}: no [[bug]] entries")
    return bugs


@dataclass(slots=True)
class TimeToBug:
    """When each bug was first found in each trial, and the symptoms no bug claimed."""

    trials: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    first: dict[tuple[str, str, int], float] = field(default_factory=dict)  # (bug, config, trial)
    unmatched: Counter[str] = field(default_factory=Counter)
    ambiguous: Counter[str] = field(default_factory=Counter)

    @classmethod
    def tabulate(cls, bugs: Sequence[Bug], replayed: Iterable[Replayed], trials: Path) -> Self:
        table = cls()
        # Trials with no saved inputs still count as trials that found nothing.
        for trial_dir in sorted(trials.glob("*/trial-*")):
            table.trials[trial_dir.parent.name].add(int(trial_dir.name.removeprefix("trial-")))
        for r in replayed:
            table.trials[r.config].add(r.trial)
            if r.symptom == NO_FAILURE:
                continue
            names = [bug.name for bug in bugs if bug.matches(r.symptom)]
            if len(names) != 1:
                (table.ambiguous if names else table.unmatched)[r.symptom] += 1
                continue
            key = (names[0], r.config, r.trial)
            if r.time_s >= 0 and (key not in table.first or r.time_s < table.first[key]):
                table.first[key] = r.time_s
        return table

    @property
    def configs(self) -> list[str]:
        return sorted(self.trials)

    @property
    def unlabelled(self) -> bool:
        return bool(self.unmatched or self.ambiguous)

    def times(self, bug: str, config: str) -> list[float | None]:
        """The first-found time in each of the configuration's trials, None if not found."""
        return [self.first.get((bug, config, k)) for k in sorted(self.trials[config])]


def median_time(times: Sequence[float | None]) -> str:
    """The median, ranking "not found" (None) after every time."""
    ranked = sorted(times, key=lambda t: (t is None, t or 0.0))
    if not ranked:
        return NOT_FOUND
    n = len(ranked)
    middle = ranked[(n - 1) // 2 : n // 2 + 1]
    if any(t is None for t in middle):
        return NOT_FOUND
    return f"{statistics.mean(t for t in middle if t is not None):.0f}"


def print_per_trial(table: TimeToBug, bugs: Sequence[Bug]) -> None:
    width = max((max(t) for t in table.trials.values() if t), default=0)
    print("## First found (seconds into the trial), per trial\n")
    print("| Bug | Config | " + " | ".join(f"Trial {k}" for k in range(1, width + 1)) + " |")
    print("| --- | --- |" + " --- |" * width)
    for bug in bugs:
        for config in table.configs:
            cells = []
            for k in range(1, width + 1):
                if k not in table.trials[config]:
                    cells.append("")
                elif (bug.name, config, k) in table.first:
                    cells.append(f"{table.first[(bug.name, config, k)]:.0f}")
                else:
                    cells.append(NOT_FOUND)
            print(f"| {bug.name} | {config} | " + " | ".join(cells) + " |")


def print_summary(table: TimeToBug, bugs: Sequence[Bug]) -> None:
    print("\n## Summary: trials that found the bug, and median time to find it (s)\n")
    print("| Bug | " + " | ".join(table.configs) + " |")
    print("| --- |" + " --- |" * len(table.configs))
    for bug in bugs:
        cells = []
        for config in table.configs:
            times = table.times(bug.name, config)
            found = sum(t is not None for t in times)
            cells.append(f"{found}/{len(times)}, {median_time(times)}")
        print(f"| {bug.name} | " + " | ".join(cells) + " |")


def print_unlabelled(table: TimeToBug) -> None:
    for title, counter in (
        ("match no bug in bugs.toml", table.unmatched),
        ("match more than one bug", table.ambiguous),
    ):
        if counter:
            print(f"\nInputs whose symptoms {title} (not counted above):")
            for symptom, n in counter.most_common():
                print(f"  {n:5d}  {symptom}")


def command_table(args: argparse.Namespace) -> int:
    bugs = load_bugs(args.bugs)
    table = TimeToBug.tabulate(bugs, read_tsv(args.symptoms), args.trials)
    print_per_trial(table, bugs)
    print_summary(table, bugs)
    print_unlabelled(table)
    return 1 if table.unlabelled else 0


# --- Command line -----------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    repro = Path("build/repro/sheet-repro")

    symptoms = sub.add_parser("symptoms", help="replay saved inputs and sort them by symptom")
    symptoms.add_argument("--trials", type=Path, default=Path("trials"))
    symptoms.add_argument("--repro", type=Path, default=repro)
    symptoms.add_argument("--out", type=Path, default=Path("symptoms.tsv"))
    symptoms.set_defaults(run=command_symptoms)

    minimize = sub.add_parser("minimize", help="shrink an input, keeping its symptom")
    minimize.add_argument("input", type=Path)
    minimize.add_argument("--out", type=Path, default=Path("min.sheet"))
    minimize.add_argument("--repro", type=Path, default=repro)
    minimize.add_argument("--max-runs", type=int, default=10000)
    minimize.set_defaults(run=command_minimize)

    compare = sub.add_parser("compare", help="compare replays before and after a patch")
    compare.add_argument("original", type=Path)
    compare.add_argument("fixed", type=Path)
    compare.set_defaults(run=command_compare)

    table = sub.add_parser("table", help="tabulate time to bug from a bugs.toml")
    table.add_argument("bugs", type=Path)
    table.add_argument("--symptoms", type=Path, default=Path("symptoms.tsv"))
    table.add_argument("--trials", type=Path, default=Path("trials"))
    table.set_defaults(run=command_table)

    args = parser.parse_args()
    result: int = args.run(args)
    return result


if __name__ == "__main__":
    sys.exit(main())

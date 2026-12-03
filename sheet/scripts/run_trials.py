#!/usr/bin/env python3
"""Run repeated fuzzing trials of one configuration and trace their coverage.

    scripts/run_trials.py configs/B0.toml [--trials N] [--duration SECONDS] [--out DIR]

Each trial runs in its own directory, OUT/NAME/trial-K, which ends up with

    corpus/        inputs kept because they added coverage
    artifacts/     inputs that crashed, hung or ran out of memory
    fuzz.log       the output of the fuzzer or generator
    trial.json     the settings as run, the trial number, the start time and
                   how long fuzzing ran, written once the trial is complete
                   (graders check it against the configuration files)
    covtrace.csv   coverage over time, traced from the corpus afterwards
    artifacts.csv  when each failing input was saved

A configuration is a TOML file with these keys.

    name        the configuration's name, such as "B0"
    kind        "libfuzzer" or "generator"
    trials      how many trials to run (default 5)
    duration_s  seconds of fuzzing per trial (default 1800)
    fuzzer      the libFuzzer binary (default build/fuzz/fuzz_sheet)
    covtrace    the covtrace binary (default build/covtrace/covtrace)
    seeds       the seed corpus, for libfuzzer configurations (default seeds)
    extra_args  extra libFuzzer arguments, such as ["-dict=sheet.dict"]
    generator   for generator configurations, the generator command without
                --count, --seed or --out
    batch_size  inputs per generated batch (default 100)

Trial K uses random seed K, so each configuration's trials can be repeated.

Every program this script starts has a deadline, and stopping a program
also stops the processes it started. A trial can run at most a minute past
its duration. Temporary files go in the trial's directory rather than the
shared /tmp, and are deleted when the trial ends. Progress lines on standard
output show what is running, so a slow step can be told apart from a stuck
one.
"""

import argparse
import contextlib
import csv
import dataclasses
import io
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Literal, Self, get_args

# Time limits, in seconds.

# An input that runs longer than this counts as a hang. Normal inputs finish
# in milliseconds. Every configuration uses the same limit, so a hang costs
# libFuzzer and generator trials the same time.
HANG_TIMEOUT_S = 2

# libFuzzer's fork mode checks -max_total_time only between jobs, and its jobs
# grow to five minutes, so it can overrun. It is stopped this long after the
# trial's duration, keeping every input it has merged into the corpus.
LIBFUZZER_GRACE_S = 60

# How long the merge of a generator trial's last batch may run past the end
# of the trial.
MERGE_GRACE_S = 30

# A correct generator writes a batch in about a second. A batch that takes
# longer than this is skipped, and this many skipped in a row stop the run.
GENERATOR_TIMEOUT_S = 120
GENERATOR_MAX_TIMEOUTS = 3

# Replaying inputs with covtrace is allowed a fixed time plus a time per input.
REPLAY_BASE_S = 120
REPLAY_PER_INPUT_S = HANG_TIMEOUT_S + 1

# How often to report a step that is still running.
HEARTBEAT_S = 300

# How long a stopped process may take to exit before it is killed.
STOP_GRACE_S = 10

# libFuzzer flags shared by every trial. Fork mode keeps fuzzing after
# crashes, hangs and running out of memory. With -reduce_inputs=0 the corpus
# keeps every input it added, so covtrace can rebuild the coverage curve.
LIBFUZZER_FLAGS = (
    "-fork=1",
    "-ignore_crashes=1",
    "-ignore_timeouts=1",
    "-ignore_ooms=1",
    "-reduce_inputs=0",
    f"-timeout={HANG_TIMEOUT_S}",
)

# Text in a merge's output showing that an input in the batch crashed or hung.
MERGE_FAILURE = re.compile(
    r"ERROR: AddressSanitizer|ERROR: libFuzzer|deadly signal|runtime error"
    r"|invariant violated|ALARM: working on the last Unit"
)

# A generator that keeps producing the same crash would flood artifacts/.
# Saving the first few failing inputs of each kind in each batch is enough
# for time-to-bug tables, and a common crash cannot hide a rarer one.
MAX_SAVED_PER_STATUS = 5

type Kind = Literal["libfuzzer", "generator"]


class TrialError(Exception):
    """A trial cannot be completed, for a reason the user can act on."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Config:
    """One configuration file's settings, with defaults filled in."""

    name: str
    kind: Kind
    trials: int = 5
    duration_s: int = 1800
    fuzzer: Path = Path("build/fuzz/fuzz_sheet")
    covtrace: Path = Path("build/covtrace/covtrace")
    seeds: Path = Path("seeds")
    extra_args: tuple[str, ...] = ()
    generator: tuple[str, ...] = ()
    batch_size: int = 100

    @classmethod
    def load(cls, path: Path) -> Self:
        """Reads a configuration file, raising ValueError if it is not valid."""
        raw = tomllib.loads(path.read_text())
        known = {f.name for f in dataclasses.fields(cls)}
        if unknown := sorted(raw.keys() - known):
            raise ValueError(f"{path} has unknown keys {', '.join(unknown)}")
        for key in ("fuzzer", "covtrace", "seeds"):
            if key in raw:
                raw[key] = Path(raw[key])
        for key in ("extra_args", "generator"):
            if key in raw:
                if not isinstance(raw[key], list):
                    raise ValueError(f"in {path}, {key} must be a list of strings")
                raw[key] = tuple(str(arg) for arg in raw[key])
        if raw.get("kind") not in get_args(Kind.__value__):
            raise ValueError(f'in {path}, kind must be "libfuzzer" or "generator"')
        config = cls(**raw)
        if config.kind == "generator" and not config.generator:
            raise ValueError(f"{path} is a generator configuration without a generator command")
        return config

    def settings(self) -> dict[str, object]:
        """The settings as trial.json records them."""
        return {
            name: str(value) if isinstance(value, Path) else value
            for name, value in dataclasses.asdict(self).items()
        }


@dataclass(frozen=True, slots=True)
class TrialPaths:
    """Where a trial keeps its files."""

    root: Path

    @property
    def corpus(self) -> Path:
        return self.root / "corpus"

    @property
    def artifacts(self) -> Path:
        return self.root / "artifacts"

    @property
    def fuzz_log(self) -> Path:
        return self.root / "fuzz.log"

    @property
    def record(self) -> Path:
        return self.root / "trial.json"

    @property
    def coverage(self) -> Path:
        return self.root / "covtrace.csv"

    @property
    def artifact_index(self) -> Path:
        return self.root / "artifacts.csv"

    @property
    def batch(self) -> Path:
        """The generator's current batch."""
        return self.tmp / "batch"

    @property
    def merge_scratch(self) -> Path:
        """Crash files written by merges, which save_failures replaces."""
        return self.tmp / "merge"

    @property
    def tmp(self) -> Path:
        """Temporary files, deleted when the trial ends."""
        return self.root / "tmp"

    def create(self) -> None:
        for directory in (self.root, self.tmp, self.corpus, self.artifacts, self.merge_scratch):
            directory.mkdir(parents=True)


@dataclass(frozen=True, slots=True)
class Completed:
    """How a program run by Trial.run ended."""

    returncode: int | None  # None when the program was stopped at its deadline
    output: str  # what it printed, when Trial.run captured it
    elapsed_s: float

    @property
    def timed_out(self) -> bool:
        return self.returncode is None


@dataclass(slots=True)
class Trial:
    """One trial in progress, with what happened to it so far."""

    config: Config
    number: int
    paths: TrialPaths
    started_at: int = field(default_factory=lambda: int(time.time()))
    began: float = field(default_factory=time.monotonic)
    cut_off: bool = False
    batches_skipped: int = 0
    trace_s: float | None = None

    @property
    def elapsed_s(self) -> float:
        return time.monotonic() - self.began

    @property
    def remaining_s(self) -> float:
        return self.config.duration_s - self.elapsed_s

    def say(self, message: str) -> None:
        """Prints a progress line."""
        print(
            f"[{self.config.name}] trial {self.number} at {self.elapsed_s:5.0f} s, {message}",
            flush=True,
        )

    def run(
        self,
        command: Sequence[str],
        *,
        what: str,
        deadline_s: float,
        output: IO[str] | None = None,
        keep_stderr: bool = True,
    ) -> Completed:
        """Runs a program, stopping it and its children after deadline_s seconds.

        The program's output goes to `output`, or is captured and returned if
        `output` is None. With keep_stderr false, its error output is dropped.
        It reads from /dev/null, so a run in the background is never stopped
        by the terminal. It runs in its own process group, which is how it is
        stopped together with any processes it started. Its temporary files go
        in the trial's directory.
        """
        started = time.monotonic()
        with contextlib.ExitStack() as stack:
            sink = output or stack.enter_context(
                (self.paths.tmp / "capture.txt").open("w+", errors="replace")
            )
            with subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=subprocess.STDOUT if keep_stderr else subprocess.DEVNULL,
                text=True,
                env={**os.environ, "TMPDIR": str(self.paths.tmp)},
                start_new_session=True,
            ) as process:
                returncode = self._wait(process, what, deadline_s)
                # Processes the program started and left running are stopped too.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            captured = ""
            if output is None:
                sink.seek(0)
                captured = sink.read()
        return Completed(returncode, captured, time.monotonic() - started)

    def _wait(self, process: subprocess.Popen[str], what: str, deadline_s: float) -> int | None:
        """Waits for the process, reporting progress, and stops it at the deadline."""
        started = time.monotonic()
        while (remaining := deadline_s - (time.monotonic() - started)) > 0:
            try:
                return process.wait(timeout=min(remaining, HEARTBEAT_S))
            except subprocess.TimeoutExpired:
                running_s = time.monotonic() - started
                if running_s < deadline_s:
                    self.say(f"{what} has been running for {running_s:.0f} s")
        self.say(f"{what} was still running after {deadline_s:.0f} s, so it was stopped")
        stop_group(process)
        return None

    def write_record(self, fuzzing_s: float, config_file: Path) -> None:
        """Writes trial.json, which graders check against the configuration files."""
        record: dict[str, object] = {
            "config_file": str(config_file),
            "settings": self.config.settings(),
            "trial": self.number,
            "started_at": self.started_at,
            "fuzzing_s": fuzzing_s,
        }
        if self.cut_off:
            record["cut_off"] = True
        if self.batches_skipped:
            record["generator_batches_skipped"] = self.batches_skipped
        if self.trace_s is not None:
            record["trace_s"] = self.trace_s
        self.paths.record.write_text(json.dumps(record, indent=2) + "\n")


def stop_group(process: subprocess.Popen[str]) -> None:
    """Asks a process group to stop, and kills it if it has not after STOP_GRACE_S."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=STOP_GRACE_S)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def log_line(log: IO[str], text: str) -> None:
    """Adds a line to a log that child processes also write to."""
    print(text, file=log, flush=True)


# --- libFuzzer trials -------------------------------------------------------------


def fuzz_with_libfuzzer(trial: Trial) -> None:
    config, paths = trial.config, trial.paths
    for seed in sorted(config.seeds.iterdir()):
        if seed.is_file():
            shutil.copy(seed, paths.corpus / seed.name)
    command = [
        str(config.fuzzer),
        str(paths.corpus),
        *LIBFUZZER_FLAGS,
        f"-max_total_time={config.duration_s}",
        f"-seed={trial.number}",
        f"-artifact_prefix={paths.artifacts}/",
        *config.extra_args,
    ]
    # Append mode, so this script's lines and libFuzzer's stay in order.
    with paths.fuzz_log.open("a") as log:
        log_line(log, "$ " + " ".join(command))
        fuzzed = trial.run(
            command, what="libFuzzer", deadline_s=config.duration_s + LIBFUZZER_GRACE_S, output=log
        )
        if fuzzed.timed_out:
            trial.cut_off = True
            log_line(log, f"# stopped {LIBFUZZER_GRACE_S} s after the trial's duration")


# --- Generator trials -------------------------------------------------------------


def fuzz_with_generator(trial: Trial) -> None:
    """Generates batches of inputs and merges each into the corpus.

    libFuzzer's -merge=1 runs every input in a batch, survives crashes and keeps
    only the inputs that add coverage, so generator corpora can be compared with
    libFuzzer corpora. Small batches keep the corpus's timestamps fine-grained.
    """
    timeouts_in_a_row = 0
    with trial.paths.fuzz_log.open("a") as log:
        for batch in itertools.count():
            if trial.remaining_s <= 0:
                break
            shutil.rmtree(trial.paths.batch, ignore_errors=True)
            command = generator_command(trial, batch)
            log_line(log, "$ " + " ".join(command))
            made = trial.run(
                command,
                what=f"the generator (batch {batch})",
                deadline_s=GENERATOR_TIMEOUT_S,
                output=log,
            )
            if made.timed_out:
                trial.batches_skipped += 1
                timeouts_in_a_row += 1
                log_line(log, f"# batch {batch} took over {GENERATOR_TIMEOUT_S} s and was skipped")
                if timeouts_in_a_row >= GENERATOR_MAX_TIMEOUTS:
                    raise TrialError(
                        f"the generator took over {GENERATOR_TIMEOUT_S} s on {timeouts_in_a_row} "
                        f"batches in a row. Try it by hand with {' '.join(command)}"
                    )
                continue
            timeouts_in_a_row = 0
            if made.returncode != 0:
                raise TrialError(
                    f"the generator failed with exit code {made.returncode} on batch {batch}. "
                    f"Its output is in {trial.paths.fuzz_log}"
                )
            if not merge_batch(trial, batch, log):
                break


def generator_command(trial: Trial, batch: int) -> list[str]:
    # fmt: off
    return [
        *trial.config.generator,
        "--count", str(trial.config.batch_size),
        "--seed", str(trial.number * 1_000_000 + batch),
        "--out", str(trial.paths.batch),
    ]
    # fmt: on


def merge_batch(trial: Trial, batch: int, log: IO[str]) -> bool:
    """Merges the batch into the corpus. Returns False if the trial is over."""
    paths = trial.paths
    command = [
        str(trial.config.fuzzer),
        "-merge=1",
        f"-timeout={HANG_TIMEOUT_S}",
        f"-artifact_prefix={paths.merge_scratch}/",
        str(paths.corpus),
        str(paths.batch),
    ]
    merged = trial.run(
        command,
        what=f"the merge of batch {batch}",
        deadline_s=max(trial.remaining_s, 0) + MERGE_GRACE_S,
    )
    log_line(log, merged.output.rstrip("\n"))
    if merged.timed_out:
        log_line(log, "# the last batch was cut off at the end of the trial")
        return False
    if MERGE_FAILURE.search(merged.output):
        save_failures(trial, batch)
    return True


def save_failures(trial: Trial, batch: int) -> None:
    """Saves the batch's failing inputs to artifacts/, up to MAX_SAVED_PER_STATUS of each kind.

    A merge runs the whole batch in one process, so its output cannot say which
    inputs failed. covtrace replays them one process at a time to find out.
    """
    batch_dir = trial.paths.batch
    inputs = sum(1 for path in batch_dir.iterdir() if path.is_file())
    replay = trial.run(
        [str(trial.config.covtrace), "--timeout", str(HANG_TIMEOUT_S), str(batch_dir)],
        what=f"the replay of batch {batch}",
        deadline_s=REPLAY_BASE_S + inputs * REPLAY_PER_INPUT_S,
        keep_stderr=False,
    )
    saved: Counter[str] = Counter()
    for row in csv.DictReader(io.StringIO(replay.output)):
        status = row.get("status", "ok")
        if status == "ok" or saved[status] >= MAX_SAVED_PER_STATUS:
            continue
        saved[status] += 1
        source = batch_dir / row["file"]
        if source.exists():
            prefix = "timeout" if status == "timeout" else "crash"
            shutil.copy(source, trial.paths.artifacts / f"{prefix}-b{batch}-{row['file']}")


# --- After fuzzing ----------------------------------------------------------------


def trace_coverage(trial: Trial) -> None:
    """Writes covtrace.csv, the coverage of the corpus over time."""
    corpus = trial.paths.corpus
    inputs = sum(1 for path in corpus.iterdir() if path.is_file())
    trial.say(f"tracing the coverage of {inputs} corpus inputs")
    command = [
        str(trial.config.covtrace),
        "--start",
        str(trial.started_at),
        "--timeout",
        str(REPLAY_PER_INPUT_S),
        str(corpus),
    ]
    with trial.paths.coverage.open("w") as output:
        traced = trial.run(
            command,
            what="covtrace",
            deadline_s=REPLAY_BASE_S + inputs * REPLAY_PER_INPUT_S,
            output=output,
        )
    if traced.returncode != 0:
        raise TrialError(f"covtrace did not finish tracing {corpus}. See {trial.paths.coverage}")
    trial.trace_s = round(traced.elapsed_s, 1)


def index_artifacts(trial: Trial) -> None:
    """Writes artifacts.csv, the time each failing input was saved."""
    saved = sorted(
        (path.stat().st_mtime - trial.started_at, path.name)
        for path in trial.paths.artifacts.iterdir()
        if path.is_file()
    )
    with trial.paths.artifact_index.open("w", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(["time_s", "file"])
        writer.writerows((f"{seconds:.3f}", name) for seconds, name in saved)


# --- Running trials ---------------------------------------------------------------


def run_trial(config: Config, number: int, root: Path, config_file: Path) -> None:
    paths = TrialPaths(root)
    paths.create()
    trial = Trial(config, number, paths)
    trial.say(f"started, {config.duration_s} s of fuzzing and then tracing")
    try:
        match config.kind:
            case "libfuzzer":
                fuzz_with_libfuzzer(trial)
            case "generator":
                fuzz_with_generator(trial)
        fuzzing_s = round(trial.elapsed_s, 1)
        trial.say("fuzzing was stopped at the deadline" if trial.cut_off else "fuzzing finished")
        trace_coverage(trial)
        index_artifacts(trial)
        trial.write_record(fuzzing_s, config_file)
    finally:
        shutil.rmtree(paths.tmp, ignore_errors=True)
    trial.say(f"done, tracing took {trial.trace_s} s")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("config", type=Path)
    parser.add_argument("--trials", type=int, help="override the configuration's trial count")
    parser.add_argument("--duration", type=int, help="override the seconds per trial")
    parser.add_argument("--out", type=Path, default=Path("trials"))
    args = parser.parse_args()

    # libFuzzer's fork mode and covtrace wait for processes they start, which
    # fails if this script was started with SIGCHLD ignored.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)

    try:
        config = Config.load(args.config)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    if args.duration:
        config = dataclasses.replace(config, duration_s=args.duration)
    for tool in (config.fuzzer, config.covtrace):
        if not os.access(tool, os.X_OK):
            print(
                f"error: {tool} is not built. See the fuzz and covtrace presets.", file=sys.stderr
            )
            return 1

    for number in range(1, (args.trials or config.trials) + 1):
        root = args.out / config.name / f"trial-{number}"
        if root.exists():
            print(f"error: {root} exists. Remove it or choose another --out.", file=sys.stderr)
            return 1
        try:
            run_trial(config, number, root, args.config)
        except TrialError as error:
            print(f"error: [{config.name}] trial {number}, {error}", file=sys.stderr)
            print(f"error: {root} is incomplete. Delete it before running again.", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""The lab's command line, started by the script `lab/lab`."""
import os
import sys
from pathlib import Path

USAGE = """\
lab: judging a recorded flight is the only command so far:
  lab judge FOLDER
Exit codes: 0 PASS, 1 FAIL, 3 INVALID, 2 nothing was judged.
"""
EXIT_CODES = {"PASS": 0, "FAIL": 1, "INVALID": 3}


def main(arguments):
    if len(arguments) != 2 or arguments[0] != "judge" or not arguments[1]:
        say(sys.stderr, USAGE)
        return 2
    try:
        # Here and not at the top, so that the lines above also work without PyYAML.
        from skyrelay_lab.judge import CannotJudge, judge
    except ImportError as problem:
        return nothing_judged(f"{problem.name} is missing; install what lab/requirements.txt lists")
    except Exception as problem:  # a Python that is too old to read the code
        return nothing_judged(f"the judge does not start: {type(problem).__name__}: {problem}")
    try:
        verdict = judge(Path(arguments[1]))
    except CannotJudge as problem:
        return nothing_judged(problem)
    except Exception as problem:
        return nothing_judged(f"the judge itself broke: {type(problem).__name__}: {problem}")
    reason = f" {verdict.reason}" if verdict.reason else ""
    prediction = " (as predicted)" if verdict.as_expected else " (not as predicted)"
    if verdict.verdict == "INVALID":
        prediction = ""  # it says nothing about the prediction
    say(sys.stdout, f"{verdict.verdict}{reason}: {verdict.detail}{prediction}\n")
    return EXIT_CODES[verdict.verdict]


def nothing_judged(why):
    say(sys.stderr, f"lab judge: {' '.join(str(why).split())}\n")
    return 2


def say(stream, text):
    """Python ends with 1 when it cannot write, and here 1 means that a drone failed."""
    if stream is None:  # closed by whoever started the lab
        return
    try:
        # A name in the evidence can hold letters that this terminal cannot show.
        letters = text.encode(stream.encoding, "backslashreplace")
        # Not with stream.write: what cannot be written stays in Python's buffer, and Python tries it
        # again when it ends. That fails too, and then it ends with 120 and not with the code from here.
        os.write(stream.fileno(), letters)
    except OSError:
        pass  # nobody can read it, and the verdict is in the folder all the same


sys.exit(main(sys.argv[1:]))

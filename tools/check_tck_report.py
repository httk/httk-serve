"""Cross-check the Eclipse TCK console summary against the number of selected scenarios.

``DspTck.java`` already counts a missing, disabled, aborted or failed scenario as
failed and rejects a duplicate selection; this check rejects a failed, empty,
incomplete or miscounted summary, whatever the launcher's exit code.

Usage: ``check_tck_report.py <validator.log> <number of selected scenarios>``.
"""

import re
import sys
from pathlib import Path


def check_report(report: str, selected: int) -> bool:
    """Return whether Eclipse reported a completed run in which every selected scenario passed.

    :param report: Validator console output; ANSI colour codes are ignored.
    :param selected: Number of selected scenarios, which must be positive.
    :return: Whether exactly one summary reports ``selected`` passed tests and no failures.
    """
    report = re.sub(r"\x1b\[[0-9;]*m", "", report)
    passed = re.findall(r"Passed tests:\s*(\d+)", report)
    failed = re.findall(r"Failed tests:\s*(\d+)", report)
    return (
        selected > 0
        and len(passed) == len(failed) == 1
        and int(passed[0]) == selected
        and int(failed[0]) == 0
        and "All tests passed" in report
        and "Test run complete" in report
        and "Failures:" not in report
    )


if __name__ == "__main__":
    if len(sys.argv) != 3 or not sys.argv[2].isdecimal():
        sys.exit("usage: check_tck_report.py <validator.log> <number of selected scenarios>")
    if not check_report(Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace"), int(sys.argv[2])):
        sys.exit(
            f"TCK did not report a completed run with all {sys.argv[2]} selected scenarios passed; see validator.log."
        )

#!/usr/bin/env python3
"""Fail CI when tests were skipped or integration tests did not run.

The Java integration tests use `@Testcontainers(disabledWithoutDocker = true)` and the Python
PostgreSQL tests use `pytest.mark.skipif(no Docker)`: without Docker they are skipped and the build
would still be green. This script reads the JUnit XML reports (Maven Surefire or pytest --junitxml)
and fails when:

  * any test was skipped or disabled,
  * no test was found at all,
  * a required test class/module executed fewer tests than expected (`--expect NAME=COUNT`).

NAME matches a testcase classname exactly or by its last dotted segment, e.g.
`InvestigationIntegrationTest` or `tests.test_persistence`.

Usage:
  check_test_reports.py [--expect NAME=COUNT ...] REPORT.xml [REPORT.xml ...]

Standard library only; runs on any Python >= 3.9.
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path


def parse_expectations(values: list[str]) -> dict[str, int]:
    expectations: dict[str, int] = {}
    for value in values:
        name, sep, count = value.partition("=")
        if not sep or not name or not count.isdigit():
            raise SystemExit(f"invalid --expect {value!r}; use NAME=COUNT")
        expectations[name] = int(count)
    return expectations


def matches(classname: str, name: str) -> bool:
    return classname == name or classname.endswith("." + name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--expect", action="append", default=[], metavar="NAME=COUNT",
                        help="minimum number of executed (not skipped) tests for a class/module")
    parser.add_argument("reports", nargs="+", type=Path)
    args = parser.parse_args(argv)
    expectations = parse_expectations(args.expect)

    executed: Counter[str] = Counter()
    skipped: list[str] = []
    failed: list[str] = []
    total = 0

    for report in args.reports:
        if not report.is_file():
            print(f"::error::test report not found: {report}")
            return 1
        for case in ET.parse(report).getroot().iter("testcase"):
            total += 1
            test_id = f"{case.get('classname', '?')}::{case.get('name', '?')}"
            if case.find("skipped") is not None:
                skipped.append(test_id)
            elif case.find("failure") is not None or case.find("error") is not None:
                failed.append(test_id)
            else:
                executed[case.get("classname", "")] += 1

    print(f"{len(args.reports)} report(s): {total} tests, {sum(executed.values())} passed, "
          f"{len(failed)} failed, {len(skipped)} skipped")

    problems: list[str] = []
    if total == 0:
        problems.append("no tests found in the reports")
    problems += [f"skipped (integration tests must run in CI): {test_id}" for test_id in skipped]
    problems += [f"failed: {test_id}" for test_id in failed]
    for name, minimum in sorted(expectations.items()):
        ran = sum(count for classname, count in executed.items() if matches(classname, name))
        status = "OK" if ran >= minimum else "TOO FEW"
        print(f"  {name}: {ran} executed (expected >= {minimum}) {status}")
        if ran < minimum:
            problems.append(f"{name}: expected at least {minimum} executed tests, found {ran}")

    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

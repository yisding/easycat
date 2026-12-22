"""Exact-SHA JUnit evidence for the extras-matrix cells of the nightly workflow."""

from __future__ import annotations

import argparse
import json
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def junit_counts(path: Path) -> dict[str, int]:
    """Return aggregate pytest JUnit counts without depending on pytest internals."""
    root = ET.parse(path).getroot()
    suites = [root] if root.tag.rsplit("}", 1)[-1] == "testsuite" else list(root)
    counts = {name: 0 for name in ("tests", "failures", "errors", "skipped")}
    for suite in suites:
        if suite.tag.rsplit("}", 1)[-1] != "testsuite":
            continue
        for name in counts:
            counts[name] += int(suite.attrib.get(name, "0"))
    return counts


def _checkout_sha() -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@dataclass(frozen=True)
class EvidenceSuite:
    """One family of extras and the pytest node that proves each of them."""

    name: str
    description: str
    nodes: Mapping[str, str]

    def contract_node(self, extra: str) -> str | None:
        """Return the exact pytest node exercised by *extra*, if any."""
        return self.nodes.get(extra)

    def build_evidence(
        self,
        *,
        extra: str,
        expected_sha: str,
        checkout_sha: str,
        junit_path: Path,
    ) -> tuple[dict[str, Any], list[str]]:
        """Build an evidence record and return any contract-blocking problems."""
        node = self.contract_node(extra)
        if node is None:
            raise ValueError(f"{extra!r} is not a {self.name} extra")

        problems: list[str] = []
        if checkout_sha != expected_sha:
            problems.append(
                f"checkout SHA {checkout_sha!r} does not match candidate SHA {expected_sha!r}"
            )

        try:
            counts = junit_counts(junit_path)
        except (OSError, ET.ParseError, ValueError) as exc:
            counts = {name: 0 for name in ("tests", "failures", "errors", "skipped")}
            problems.append(f"cannot read JUnit evidence: {exc}")
        else:
            if counts["tests"] == 0:
                problems.append(f"the exact {self.name} tests collected zero tests")
            for name in ("failures", "errors", "skipped"):
                if counts[name]:
                    problems.append(f"the exact {self.name} tests reported {counts[name]} {name}")

        evidence = {
            "schema_version": 1,
            "status": "passed" if not problems else "failed",
            "extra": extra,
            "contract_node": node,
            "candidate_sha": expected_sha,
            "checkout_sha": checkout_sha,
            "exact_candidate_checkout": checkout_sha == expected_sha,
            "junit": counts,
        }
        return evidence, problems

    def _write_report(self, args: argparse.Namespace) -> int:
        evidence, problems = self.build_evidence(
            extra=args.extra,
            expected_sha=args.expected_sha,
            checkout_sha=_checkout_sha(),
            junit_path=args.junit,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        if problems:
            for problem in problems:
                print(f"{self.name} extras evidence: FAIL: {problem}")
            return 1
        print(
            f"{self.name} extras evidence: PASS: "
            f"{args.extra} at {evidence['checkout_sha']} ({evidence['junit']['tests']} tests)"
        )
        return 0

    def main(self, argv: Sequence[str] | None = None) -> int:
        """Run the ``node`` or ``report`` command."""
        parser = argparse.ArgumentParser(description=self.description)
        subparsers = parser.add_subparsers(dest="command", required=True)

        node_parser = subparsers.add_parser("node", help="Emit the GitHub output for one extra.")
        node_parser.add_argument("extra")

        report_parser = subparsers.add_parser("report", help="Write exact-SHA JUnit evidence.")
        report_parser.add_argument("--extra", required=True)
        report_parser.add_argument("--expected-sha", required=True)
        report_parser.add_argument("--junit", required=True, type=Path)
        report_parser.add_argument("--output", required=True, type=Path)

        args = parser.parse_args(argv)
        if args.command == "node":
            print(f"node={self.contract_node(args.extra) or ''}")
            return 0
        return self._write_report(args)

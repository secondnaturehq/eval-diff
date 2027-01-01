"""Exercise the packaged Action without a registry or a GitHub token."""

import io
import json
import os
import runpy
import subprocess
import unittest
from contextlib import redirect_stderr
from http.client import HTTPMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError

REPORT = runpy.run_path(str(Path(__file__).with_name("report.py")))


class ReportTest(unittest.TestCase):
    def test_compare(self) -> None:
        inputs = {
            "TRACEHARE_ACTION_BASELINE": "before.jsonl",
            "TRACEHARE_ACTION_CANDIDATE": "after.jsonl",
            "TRACEHARE_ACTION_FAIL_ON": "worse",
            "TRACEHARE_ACTION_TOKEN": "fixture",
            "TRACEHARE_ACTION_KEY": "fixture",
            "TRACEHARE_KEY": "fixture",
        }
        with (
            TemporaryDirectory() as tmp,
            patch.dict(os.environ, inputs, clear=True),
            patch("subprocess.run") as run,
        ):
            REPORT["_compare"](Path(tmp))
        self.assertEqual(
            run.call_args.args[0],
            [
                "uvx",
                "--no-cache",
                "--from",
                "tracehare-lite==0.1.0",
                "tracehare-lite",
                "eval",
                "diff",
                "--format",
                "markdown",
                "--fail-on",
                "worse",
                "--",
                "before.jsonl",
                "after.jsonl",
            ],
        )
        for key in ("TRACEHARE_ACTION_TOKEN", "TRACEHARE_ACTION_KEY", "TRACEHARE_KEY"):
            self.assertNotIn(key, run.call_args.kwargs["env"])

    def test_github_failure(self) -> None:
        main = REPORT["main"]
        head = {"repo": {"full_name": "demo/app"}, "sha": "abc"}
        with TemporaryDirectory() as tmp:
            event = Path(tmp) / "event.json"
            event.write_text(json.dumps({"pull_request": {"number": 1, "head": head}}))
            summary = Path(tmp) / "summary"
            env = {
                "GITHUB_STEP_SUMMARY": str(summary),
                "GITHUB_EVENT_PATH": str(event),
                "GITHUB_REPOSITORY": "demo/app",
                "GITHUB_EVENT_NAME": "pull_request",
            }
            for code in (0, 1):
                denied = HTTPError("https://api.example.test", 403, "denied", HTTPMessage(), None)
                current = {"head": head}
                existing = {
                    "id": 7,
                    "user": {"login": REPORT["BOT"]},
                    "body": REPORT["LEGACY_MARKER"] + "\nold",
                }
                for responses in (
                    [denied],
                    [current, [], denied],
                    [current, [existing], denied],
                    [TimeoutError()],
                    [current, TimeoutError()],
                    [current, [], TimeoutError()],
                    [current, [existing], TimeoutError()],
                ):
                    summary.write_text("")
                    result = subprocess.CompletedProcess([], code, "report", "")
                    with (
                        patch.dict(os.environ, env, clear=True),
                        patch.dict(main.__globals__, _compare=lambda _: result),
                        patch.dict(
                            main.__globals__,
                            _request=unittest.mock.Mock(side_effect=responses),
                        ),
                        redirect_stderr(io.StringIO()) as stderr,
                    ):
                        self.assertEqual(main(), code)
                    self.assertEqual(summary.read_text(), "report\n")
                    self.assertIn("::warning::", stderr.getvalue())
                    if responses[-1] is denied:
                        self.assertIn("pull-requests: write", stderr.getvalue())

    def test_invalid_baseline(self) -> None:
        with self.assertRaisesRegex(ValueError, "git:"):
            REPORT["_baseline"]("git:main", Path.cwd())

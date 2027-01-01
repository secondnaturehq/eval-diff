"""Run Lite and publish one eval diff report through GitHub's issue comments API.

With a Tracehare address and project key (the `tracehare-url` and `tracehare-key` inputs, else
the job's `TRACEHARE_URL` and `TRACEHARE_KEY`), the Action first asks Tracehare whether its
GitHub App has already commented on this pull request for this commit. Only then does the
Action write just the job summary and change its own earlier comment once to say the App now
posts the results. Otherwise it posts or updates its own report, so a pull request is never
left without one. Any failure to ask means "no".
"""

import json
import os
import subprocess
import sys
from hashlib import sha256
from http.client import HTTPException, HTTPMessage
from ipaddress import ip_address
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

LEGACY_MARKER = "<!-- tracehare-eval-diff:v1 -->"
BOT = "github-actions[bot]"
COMMENT_LIMIT = 65_536
HANDOVER = "Tracehare's GitHub App now posts the eval results on this pull request."


class _NoRedirect(HTTPRedirectHandler):
    """Keep authorization on the configured GitHub API origin."""

    def http_error_302(
        self, req: Request, fp: object, code: int, msg: str, headers: object
    ) -> None:
        raise HTTPError(req.full_url, code, msg, HTTPMessage(), None)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _request(method: str, path: str, body: str | None = None) -> object:
    headers = {
        "Authorization": f"Bearer {os.environ['TRACEHARE_ACTION_TOKEN']}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    origin = os.environ["GITHUB_API_URL"].rstrip("/")
    data = None if body is None else json.dumps({"body": body}).encode()
    request = Request(origin + path, data=data, headers=headers, method=method)  # noqa: S310
    with build_opener(_NoRedirect()).open(request, timeout=15) as response:
        return json.load(response)


def _tracehare() -> tuple[str, str] | None:
    """The Tracehare address and project key to ask, or None. A key is only sent over HTTPS,
    or plain HTTP to this machine."""
    url = (os.environ.get("TRACEHARE_ACTION_URL") or os.environ.get("TRACEHARE_URL") or "").strip()
    key = (os.environ.get("TRACEHARE_ACTION_KEY") or os.environ.get("TRACEHARE_KEY") or "").strip()
    if not url or not key:
        return None
    parts = urlsplit(url)
    if parts.scheme != "https":
        host = (parts.hostname or "").strip("[]")
        try:
            local = host == "localhost" or ip_address(host).is_loopback
        except ValueError:
            local = False
        if parts.scheme != "http" or not local:
            print(
                "::warning::Ignoring tracehare-url because it is not an https:// address. The "
                "project key is never sent in plain text. The Action posts its own comment.",
                file=sys.stderr,
            )
            return None
    return url.rstrip("/"), key


def _suite() -> str | None:
    """Read the candidate's suite name from a Tracehare JSON or JSONL header."""
    candidate = os.environ.get("TRACEHARE_ACTION_CANDIDATE")
    if not candidate or os.environ.get("TRACEHARE_ACTION_PROMPTFOO") == "true":
        return None
    try:
        path = Path(candidate)
        if path.suffix.lower() in {".jsonl", ".ndjson"}:
            with path.open(encoding="utf-8") as file:
                data = json.loads(next(line for line in file if line.strip()))
        else:
            data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, StopIteration):
        return None
    if isinstance(data, dict):
        name = cast(dict[str, object], data).get("suite")
        if isinstance(name, str) and 0 < len(name) <= 200:
            return name
    return None


def _app_comment(repository: str, number: int, head: str, suite: str) -> tuple[int | None, bool]:
    """Whether Tracehare's GitHub App has commented on this pull request for this commit.

    Only `app_commented` counts. `app_comments` alone (the repository is set up for the App)
    does not: the run may not have been pushed, or the App's job may have been skipped.
    """
    found = _tracehare()
    if found is None:
        return None, False
    url, key = found
    query = urlencode(
        {"repository": repository, "pull_request": number, "commit": head, "suite": suite}, safe="/"
    )
    request = Request(  # noqa: S310 - the address is checked above
        f"{url}/api/v1/github/pull-request-comments?{query}",
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
    )
    try:
        with build_opener(_NoRedirect()).open(request, timeout=10) as response:
            answer = json.load(response)
    except (OSError, URLError, ValueError):
        print(
            "Could not ask Tracehare about its pull request comments. Check tracehare-url and "
            "tracehare-key. The Action posts its own comment.",
            file=sys.stderr,
        )
        return None, False
    if not isinstance(answer, dict):
        return None, False
    fields = cast(dict[str, object], answer)
    suite_id = fields.get("suite_id")
    if type(suite_id) is not int or suite_id <= 0:
        return None, False
    return suite_id, fields.get("app_commented") is True


def _baseline(value: str, folder: Path) -> str:
    if not value.startswith("git:"):
        return value
    ref, separator, path = value.removeprefix("git:").partition(":")
    if not separator or not ref or not path:
        raise ValueError("Use git:<ref>:<path> for a baseline stored in Git.")
    revision = subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--verify", "--end-of-options", f"{ref}^{{tree}}"],  # noqa: S607
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()
    contents = subprocess.run(  # noqa: S603
        ["git", "cat-file", "blob", f"{revision}:{path}"],  # noqa: S607
        capture_output=True,
        check=True,
    ).stdout
    suffix = Path(path).suffix if Path(path).suffix.lower() in {".jsonl", ".ndjson"} else ".json"
    file = folder / f"baseline{suffix}"
    file.write_bytes(contents)
    return str(file)


def _compare(folder: Path) -> subprocess.CompletedProcess[str]:
    baseline = _baseline(os.environ["TRACEHARE_ACTION_BASELINE"], folder)
    args = [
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
        os.environ.get("TRACEHARE_ACTION_FAIL_ON", "never"),
    ]
    if os.environ.get("TRACEHARE_ACTION_PROMPTFOO") == "true":
        args.append("--promptfoo")
    history = os.environ.get("TRACEHARE_ACTION_HISTORY")
    if history:
        args += ["--history", history]
    args += ["--", baseline, os.environ["TRACEHARE_ACTION_CANDIDATE"]]
    environment = dict(os.environ)
    for secret in ("TRACEHARE_ACTION_TOKEN", "TRACEHARE_ACTION_KEY", "TRACEHARE_KEY"):
        environment.pop(secret, None)
    return subprocess.run(args, capture_output=True, text=True, env=environment, check=False)  # noqa: S603


def _summary(report: str) -> None:
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as file:
        file.write(report + "\n")
    print("Wrote eval diff to the job summary.")


def _publish(report: str, *, update_only: bool = False) -> None:
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    pull: dict[str, Any] | None = event.get("pull_request")
    head_repo: dict[str, Any] = (pull.get("head", {}).get("repo") or {}) if pull else {}
    if (
        os.environ.get("GITHUB_EVENT_NAME") != "pull_request"
        or not pull
        or head_repo.get("full_name") != os.environ.get("GITHUB_REPOSITORY")
    ):
        if not update_only:
            _summary(report)
        return
    number = int(pull["number"])
    repository = os.environ["GITHUB_REPOSITORY"]
    head = pull["head"].get("sha")
    try:
        _publish_comment(report, repository, number, head, update_only)
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError) as error:
        _summary(report)
        problem = (
            _github_problem(error)
            if isinstance(error, HTTPError)
            else "GitHub did not return a valid response. Run the job again."
        )
        print(f"::warning::Could not save the eval diff comment. {problem}", file=sys.stderr)


def _publish_comment(
    report: str, repository: str, number: int, head: object, update_only: bool
) -> None:
    current = cast(dict[str, object], _request("GET", f"/repos/{repository}/pulls/{number}"))
    current_head = cast(dict[str, object], current.get("head") or {})
    if not isinstance(head, str) or head != current_head.get("sha"):
        if not update_only:
            _summary(report)
        return
    suite = _suite()
    suite_id, commented = _app_comment(repository, number, head, suite) if suite else (None, False)
    workflow = os.environ.get("GITHUB_WORKFLOW_REF", "").split("@", 1)[0]
    identity = sha256(
        f"{workflow}\0{os.environ.get('GITHUB_JOB', '')}\0{suite or ''}".encode()
    ).hexdigest()
    local_marker = f"<!-- tracehare-eval-diff:v2 action={identity} -->"
    marker = f"<!-- tracehare-eval-diff:v2 suite={suite_id} -->" if suite_id else local_marker
    if commented:
        if not update_only:
            _summary(report + "\n" + HANDOVER)
            _hand_over(repository, number, marker, local_marker)
        return
    body = f"{marker}\n{report}"
    encoded = body.encode("utf-8")
    if len(encoded) > COMMENT_LIMIT:
        server = os.environ["GITHUB_SERVER_URL"].rstrip("/")
        run_id = os.environ["GITHUB_RUN_ID"]
        url = f"{server}/{repository}/actions/runs/{run_id}"
        footer = f"\n\nFull report in the job summary: <{url}>"
        budget = COMMENT_LIMIT - len(footer.encode("utf-8"))
        # The Markdown renderer puts the header and worse cases first, one row per line.
        prefix = encoded[:budget].rpartition(b"\n")[0].decode("utf-8").rstrip()
        body = prefix + footer
    found = _own_comment(repository, number, marker, local_marker)
    if found is not None:
        _request("PATCH", f"/repos/{repository}/issues/comments/{found[0]}", body)
        print("Updated the eval diff comment.")
    elif not update_only:
        _request("POST", f"/repos/{repository}/issues/{number}/comments", body)
        print("Posted the eval diff comment.")
    if len(encoded) > COMMENT_LIMIT:
        _summary(report)


def _own_comment(
    repository: str, number: int, marker: str, local_marker: str
) -> tuple[int, str] | None:
    """The id and body of this Action's report comment on the pull request, if it has one."""
    page = 1
    legacy: tuple[int, str] | None = None
    path = f"/repos/{repository}/issues/{number}/comments"
    while True:
        comments = cast(
            list[dict[str, object]], _request("GET", f"{path}?per_page=100&page={page}")
        )
        for comment in comments:
            author = cast(dict[str, object], comment.get("user") or {})
            content = comment.get("body")
            if author.get("login") != BOT or not isinstance(content, str):
                continue
            if content.startswith((marker + "\n", local_marker + "\n")):
                return int(cast(int, comment["id"])), content
            if legacy is None and content.startswith(LEGACY_MARKER + "\n"):
                legacy = int(cast(int, comment["id"])), content
        if len(comments) < 100:
            return legacy
        page += 1


def _hand_over(repository: str, number: int, marker: str, local_marker: str) -> None:
    """Change an earlier report from this Action, once, to say the App now posts the results.

    The App's comment is already there, so a failure here only leaves an old report: warn and
    carry on.
    """
    note = f"{marker}\n{HANDOVER}"
    try:
        found = _own_comment(repository, number, marker, local_marker)
        if found is None or found[1] == note:
            return
        _request("PATCH", f"/repos/{repository}/issues/comments/{found[0]}", note)
    except HTTPError as error:
        print(
            "::warning::Could not change the earlier eval diff comment. "
            f"{_github_problem(error)} Tracehare's GitHub App has posted the results.",
            file=sys.stderr,
        )
        return
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError) as error:
        print(
            "::warning::Could not change the earlier eval diff comment "
            f"({str(error)!r}). Tracehare's GitHub App has posted the results.",
            file=sys.stderr,
        )
        return
    print("Pointed the earlier eval diff comment to Tracehare's.")


def _github_problem(error: HTTPError) -> str:
    """What went wrong with a GitHub request, in one sentence with a next step."""
    headers = cast(HTTPMessage | None, getattr(error, "headers", None))
    remaining = headers.get("x-ratelimit-remaining") if headers else None
    retry_after = headers.get("retry-after") if headers else None
    if error.code >= 500:
        return f"GitHub had a problem (HTTP {error.code}). Run the job again."
    if error.code == 429 or (error.code == 403 and (remaining == "0" or retry_after)):
        return f"GitHub rate-limited the job (HTTP {error.code}). Run it again later."
    if error.code in (401, 403, 404):
        return (
            f"GitHub refused the request (HTTP {error.code}). Give the job "
            "`pull-requests: write` permission, then run it again."
        )
    return f"GitHub could not save the report (HTTP {error.code}). Run the job again."


def main() -> int:
    error_code = 2
    try:
        with TemporaryDirectory(prefix="tracehare-eval-diff-") as directory:
            result = _compare(Path(directory))
        for line in result.stderr.splitlines():
            print(f"Eval diff: {line!r}", file=sys.stderr)
        if result.returncode == 3:
            error_code = 3
            server = os.environ["GITHUB_SERVER_URL"].rstrip("/")
            repository = os.environ["GITHUB_REPOSITORY"]
            run_id = os.environ["GITHUB_RUN_ID"]
            url = f"{server}/{repository}/actions/runs/{run_id}"
            _publish(
                f"The eval diff failed with an internal error. See the job log at <{url}>.",
                update_only=True,
            )
            return 3
        if result.returncode not in (0, 1) or not result.stdout:
            return 2
        _publish(result.stdout)
        return result.returncode
    except subprocess.CalledProcessError:
        print("Could not read the baseline from Git. Check the ref and file path.", file=sys.stderr)
    except HTTPError as error:
        print(_github_problem(error), file=sys.stderr)
    except (OSError, URLError, ValueError, KeyError) as error:
        print(f"Could not report the eval diff: {str(error)!r}", file=sys.stderr)
    return error_code


if __name__ == "__main__":
    sys.exit(main())

# Tracehare eval diff

Compare two eval files on a pull request. This workflow reads `before.jsonl`
and `after.jsonl` from your repository. You can also generate them in a step
before the comparison. See the [Tracehare SDKs](https://tracehare.com/sdks/)
for ways to write eval files.

```yaml
name: Compare evals
on: pull_request
permissions:
  contents: read
  pull-requests: write
jobs:
  compare:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          persist-credentials: false
      - uses: astral-sh/setup-uv@v10.4.0
      - uses: secondnaturehq/eval-diff@v0.1.0
        with:
          baseline: before.jsonl
          candidate: after.jsonl
          fail-on: worse
```

The Action posts or updates a pull request comment. If it cannot comment,
it writes the report to the job summary. With `fail-on: worse`, a regression
fails the check either way.

The Action runs Tracehare Lite locally through `uvx`.
Tracehare Lite has its own licence, PolyForm Shield 1.0.0.

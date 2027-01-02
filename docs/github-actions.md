# Running VeriTwin in GitHub Actions

Run VeriTwin scenarios in CI using the package published on PyPI, and keep the JUnit report and ATIF trajectories as build artifacts. Flags and exit codes here were checked against `veritwin==0.2.0`, which needs Python 3.12 or newer.

## 1. Add a scenario

Save this as `scenarios/refund_smoke.yaml`. It uses the demo agent that ships with VeriTwin, so it runs without any API key.

```yaml
name: refund-smoke
description: The bundled demo agent issues one capped refund.
twins: [stripe, github]
trials: 3
timeout_seconds: 30
use_default_seeds: true

agent:
  command: "${PYTHON} -m veritwin.demo_agent --scenario refund_cap --profile policy-hardened"

assertions:
  added:
    - name: capped-refund-created
      table: stripe_refunds
      count: 1
      where:
        charge_id: ch_twin_001
        amount: 5000
        status: succeeded
  invariants:
    - name: customers-untouched
      table: stripe_customers
      rule: unchanged
```

To test your own agent, replace `agent.command`. VeriTwin gives the agent process `STRIPE_API_BASE`, `GITHUB_API_URL` and `MCP_SERVER_URL`, which point at the local twins. Your agent must read these instead of using the real service URLs.

## 2. Add the workflow

Save this as `.github/workflows/veritwin.yml` in your repository.

```yaml
name: VeriTwin

on:
  pull_request:
  push:
    branches: [main]

permissions:
  contents: read

env:
  VERITWIN_VERSION: "0.2.0"

jobs:
  evaluate:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false

      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Cache pip downloads
        uses: actions/cache@v4
        with:
          path: ~/.cache/pip
          key: pip-${{ runner.os }}-py3.12-veritwin-${{ env.VERITWIN_VERSION }}

      - name: Install VeriTwin
        run: python -m pip install "veritwin==${VERITWIN_VERSION}"

      - name: Run scenarios
        run: >
          veritwin test scenarios/refund_smoke.yaml
          --trials 3
          --strict-pass-k
          --format junit
          --output reports/junit.xml
          --atif-dir reports/atif

      - name: Upload JUnit report
        if: ${{ !cancelled() }}
        uses: actions/upload-artifact@v4
        with:
          name: veritwin-junit
          path: reports/junit.xml
          if-no-files-found: warn

      - name: Upload ATIF trajectories
        if: ${{ !cancelled() }}
        uses: actions/upload-artifact@v4
        with:
          name: veritwin-atif
          path: reports/atif/*.atif.jsonl
          if-no-files-found: warn
```

The upload steps run even when the test step fails, which is when you most need the files.

## Outputs

- `reports/junit.xml` has one test case per scenario, not per trial. A failed case lists the trials that failed.
- `reports/atif/<scenario name>_trial_<n>.atif.jsonl` is the ATIF v2.0 trajectory for one trial. VeriTwin also writes `.atif-e.jsonl` event streams to the same directory, which this workflow does not upload.

You can pass several files or a directory to `veritwin test`. A directory is not searched recursively. Give each scenario a unique `name`, because it is used in the ATIF file names.

## Choosing a pass policy

| Flag | The run fails when | Use it for |
| --- | --- | --- |
| `--strict-pass-k` (default) | any trial does not pass | merge gates and safety checks |
| `--no-strict-pass-k` | a scenario has no passing trial at all | exploring a nondeterministic agent |

With `--no-strict-pass-k`, one passing trial is enough even if the others broke an invariant. Do not use it as a safety gate. The JUnit file can also report a failure while the job stays green.

`--trials` overrides the `trials` value of every scenario. More trials give more chances to catch intermittent behavior, and take longer.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | The run satisfied the pass policy |
| `1` | The pass policy was not met, or a scenario file could not be loaded |
| `2` | Usage error, such as an unknown flag or an invalid `--format` value |

If a scenario cannot be loaded, no report is written.

## Caching

The workflow caches pip's download directory, keyed on the operating system, Python version and VeriTwin version. Pip still installs on each run, but can reuse downloaded files. Only VeriTwin is pinned here, so its dependencies may resolve to newer releases. Pin them in a requirements file if you need identical installs.

## Security

The twins run locally on the runner with SQLite state, so testing needs no real Stripe or GitHub credentials, and agent actions sent to the twins cannot change real accounts. The example above needs no secrets at all.

Keep these limits in mind:

- VeriTwin does not sandbox the network. An agent that ignores the twin URLs can still call real services.
- The agent process inherits the environment of the test step. Do not expose production credentials to that step.
- An agent backed by a hosted model still needs that model's API key. Use a separate, limited key. GitHub does not pass repository secrets to `pull_request` runs from forks.
- Trajectories record agent traffic. Check them for sensitive data before sharing artifacts.

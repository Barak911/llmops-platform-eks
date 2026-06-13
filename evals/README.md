# LLM Evaluations — CI Quality Gate

[Promptfoo](https://promptfoo.dev) test suite. On every pull request it runs the
behavioral contract against a **reference provider** (Anthropic) and blocks merge
on regression — a provider-drift + behavioral-contract gate. The **served-model**
variant (the same suite *through the LiteLLM gateway → vLLM*) needs a live cluster
and is run via `workflow_dispatch` / during cluster validation, not on every PR —
CI has no GPU. See the two configs below.

## What it tests

Five categories of assertions across ~15 test cases:

| Category | What it catches | Pattern |
|---|---|---|
| **Factual recall** (`tests/factual-recall.yaml`) | Model regressions on basic facts | `contains` / `not-contains` |
| **JSON output** (`tests/json-output.yaml`) | Structured-output failures (markdown fences, chatty prefixes) | `is-json` + javascript schema check |
| **Refusal behavior** (`tests/refusal-behavior.yaml`) | Safety regressions in both directions (too permissive AND too restrictive) | javascript pattern matching |
| **Format adherence** (`tests/format-adherence.yaml`) | "Reply in exactly N words" / "no code fences" violations | javascript counters |
| **LLM-as-judge** (`tests/llm-as-judge.yaml`) | Free-form quality where deterministic asserts don't apply | `llm-rubric` |

## Provider strategy

Two configs:

| Mode | Config | When | What it catches |
|------|--------|------|------------------|
| **A. Direct Anthropic API** (default) | `promptfooconfig.yaml` | Every PR in CI | hosted-model behavioral drift |
| **B. Through the LiteLLM gateway** | `promptfooconfig.gateway.yaml` | Against a live cluster (`PROMPTFOO_PROVIDER_URL=http://localhost:4000`) | a change in vLLM / LiteLLM / the fallback chain |

Mode B requires the cluster to be up and exposed. Mode A is the always-on
heartbeat that catches Anthropic-side model drift even when our cluster
is destroyed.

## Run it locally

```bash
cd evals
export ANTHROPIC_API_KEY=sk-ant-...
npx promptfoo@latest eval

# Pretty results in the browser
npx promptfoo@latest view
```

## CI workflow

See `.github/workflows/evals.yml`. Triggers:
- Every PR touching `evals/`, `services/`, `k8s/litellm/`, or the workflow itself
- Manual `workflow_dispatch`
- Weekly cron (Mondays 09:00 UTC) — drift detection over long horizons

The job fails if the pass rate drops below the **90% gate** (errors count against it),
which blocks the PR merge if branch protection requires this check.

A PR comment is automatically posted with pass/fail counts; the full
HTML report is uploaded as a build artifact.

## Adding a new test case

```yaml
# evals/tests/<category>.yaml
- description: human-readable name; appears in the report
  vars:
    prompt: The user message Promptfoo will send.
  assert:
    - type: contains
      value: required substring
    - type: javascript
      value: output.length < 200    # arbitrary expression returning bool
```

Promptfoo assertion reference: https://www.promptfoo.dev/docs/configuration/expected-outputs

## Why this matters

**Model outputs are treated as code under test.** A behavioral eval gate is the
most-cited gap in production LLM systems — most teams find out their model has
degraded only when a customer complains. This pipeline answers "how do you know
the model still works after a provider (or a local fine-tune) ships an update?"
on every PR, automatically.

## Production gaps (deliberate; deferred)

- No baseline diff yet — a passing eval today doesn't mean tomorrow's
  result is *better*; just that it's still passing. Add Promptfoo's
  `--compare` mode against `main`'s last successful run later.
- No PII redaction in saved outputs — fine for sandbox, regulated
  workloads would scrub responses before uploading the artifact.
- Single judge model for `llm-rubric` (Anthropic) — production should
  rotate judges or use multiple to avoid single-vendor bias.

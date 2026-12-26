# DebateEngine

> **Structured Multi-Agent Critique & Consensus Engine**

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![CI](https://img.shields.io/github/actions/workflow/status/1235357/debate-engine/ci.yml?branch=main)](https://github.com/1235357/debate-engine/actions)

[Open the review demo](https://1235357.github.io/debate-engine/) · [Inspect the package](src/debate_engine/) · [Read the API routes](src/debate_engine/api/server.py)

DebateEngine asks three reviewer roles to examine the same input. Each critique can name a target, describe a defect, cite evidence and suggest a fix. The judge receives a summary with replacement role labels. The result can include rejected positions, unresolved disagreements and minority opinions. A reader can check each finding against the original input.

## Which review runs?

| Entry point | Behavior |
| --- | --- |
| [Pages demo](demo/index.html) | Change one reply locally to see when a judge can proceed. For a live review, an explicit choice sends the text and task to `/api/quick-critique`. “Let the service choose” sends the message and requested model to `/api/chat`. Preview the request before sending a public example. |
| [QuickCritiqueEngine](src/debate_engine/orchestration/quick_critique.py) or `POST /v1/quick-critique` | Runs three concurrent roles. The devil's advocate is enabled by default and can be disabled. Check `partial_return` and the termination reason before using the conclusion. |
| `POST /v1/debate` | Submits a job for one or two rounds. Poll `GET /v1/debate/{job_id}` with the returned job ID. |

The [quorum check](src/debate_engine/orchestration/base.py) counts both `SUCCESS` and `PARSE_FAILED` statuses toward its threshold of two. Two qualifying calls can therefore include a parse failure. Inspect the returned critiques before interpreting confidence. Role labels are replaced, but the devil's advocate flag remains visible. Several roles may use the same model.

### What the two counts mean

In [the local replay](https://1235357.github.io/debate-engine/?reply=unreadable#replay), C times out and B returns text the parser cannot use. A still supplies one suggestion. Now [make both replies unreadable](https://1235357.github.io/debate-engine/?reply=neither#replay). The call count holds at two while the last piece of evidence disappears.

| Final review round | Calls counted | Readable critiques | Next step |
| --- | ---: | ---: | --- |
| A and B return structured critiques | 2 | 2 | Ask the judge to weigh both. |
| Only B's reply fails to parse | 2 | 1 | Show A's critique and tell the judge what is missing. |
| Neither reply parses | 2 | 0 | Skip judgment and return `NO_READABLE_CRITIQUES`. |
| A replies and both others time out | 1 | 1 | Return A's critique with `QUORUM_FAILED`. |

Read `debate_metadata.qualifying_reviews` alongside `readable_critiques`. Both refer to the final round. Earlier records may omit these fields. If the judge fails after two calls qualify, the result retains the counts and comments, with `JUDGE_FAILED`, zero confidence and the legacy `quorum_achieved` flag set to false. `partial_return` indicates whether a stopped run has any usable critiques to show. Check `termination_reason` even when that flag is false.

[Trace the decision in Python](src/debate_engine/orchestration/evidence.py) · [Try the provider parsing cases](tests/test_review_inputs.py) · [Follow a two-round run through storage](tests/test_round_evidence.py). The tests use local stand-ins for external completions and storage. Hosted services may run a different revision.

## Quick Start

### Install from a checkout with Python 3.11 or newer

```bash
python -m pip install -e .
```

With MCP support:

```bash
python -m pip install -e ".[mcp]"
```

### Configure a provider

[ProviderConfig.from_env](src/debate_engine/providers/config.py) constructs a provider list from available keys in this priority order.

| Environment variable | Configured provider |
| --- | --- |
| `NVIDIA_API_KEY` | NVIDIA NIM |
| `GOOGLE_API_KEY` | Google AI Studio |
| `GROQ_API_KEY` | Groq |

Supply credentials through your environment. The default mode is `stable`. The other modes are `balanced` and `diverse`. Check model access, prices and quotas with the selected provider. Each request can produce several provider calls.

### Python API

```python
import asyncio
from debate_engine import QuickCritiqueEngine
from debate_engine.schemas import CritiqueConfigSchema, TaskType

async def main():
    engine = QuickCritiqueEngine()

    config = CritiqueConfigSchema(
        content='''def login(username, password):
    query = f"SELECT * FROM users WHERE name='{username}' AND pass='{password}'"
    return db.execute(query)''',
        task_type=TaskType.CODE_REVIEW,
    )

    consensus = await engine.critique(config)
    print(consensus.partial_return, consensus.debate_metadata.termination_reason)
    print(consensus.final_conclusion)
    print(f"Confidence: {consensus.consensus_confidence}")
    for critique in consensus.critiques_summary:
        print(f"  [{critique.severity.value}] {critique.target_area}: {critique.evidence[:100]}")

asyncio.run(main())
```

### REST API

```bash
# Start the server
debate-engine serve --host 127.0.0.1

# Quick critique
curl -X POST http://localhost:8765/v1/quick-critique \
  -H "Content-Type: application/json" \
  -d '{"content": "Your code or proposal here...", "task_type": "CODE_REVIEW"}'

# Submit async debate
curl -X POST http://localhost:8765/v1/debate \
  -H "Content-Type: application/json" \
  -d '{"content": "Your proposal...", "max_rounds": 2}'
```

Run the curl examples in a second terminal. If the server has `DEBATE_ENGINE_API_KEYS` configured, the two POST requests also require an `X-API-Key` header. A successful `GET /v1/health` checks the web service only.

### MCP (Claude Code / Cursor)

Add to your MCP settings:

```json
{
  "mcpServers": {
    "debate-engine": {
      "command": "debate-engine",
      "args": ["mcp"]
    }
  }
}
```

Available tools: `debate_quick_critique`, `debate_full`, `debate_eval_score`

The [MCP server](src/debate_engine/mcp_server/server.py) accepts `content` and `task_type` for either review tool. The full review also accepts `max_rounds`. The scoring tool accepts `consensus_json` and a comma-separated list of metrics.

## Pull request review

The [workflow](.github/workflows/debate-review.yml) checks changed source files and invokes the review engine. Review the workflow permissions, provider secrets and code-sharing policy before enabling it for another repository.

## SARIF Output

DebateEngine can output results in [SARIF format](https://sarif-web.azurewebsites.net/) for integration with GitHub Code Scanning and other security tools:

```python
import json
from debate_engine import consensus_to_sarif

sarif = consensus_to_sarif(consensus)

with open("results.sarif", "w") as f:
    json.dump(sarif, f, indent=2)
```

The SARIF output maps DebateEngine findings to standard SARIF rules:
- **CRITICAL** -> `error` level
- **MAJOR** -> `warning` level
- **MINOR** -> `note` level

Each finding includes the defect type, target area, evidence, and suggested fix.

## How to read a score

The [metrics module](src/debate_engine/eval/metrics.py) implements seven measures. One of them, Conformity Impact Score (CIS), uses keyword overlap to detect changed claims. It matches critiques by round and target role. If four claims changed and three had an adopted major or critical critique, the score is `1 - 3/4 = 0.25`. An empty revision history also returns zero, so check the number of changes before interpreting the value. This heuristic cannot establish why a model changed its answer.

## Local checks

```bash
python -m pip install -e ".[dev]"
python -m pytest -q tests/test_schemas.py tests/test_eval.py
```

The [schema tests](tests/test_schemas.py) and [evaluation tests](tests/test_eval.py) cover local contracts. The hosted demo also depends on its API service, provider credentials and model availability.

## License

MIT License -- see [LICENSE](LICENSE) for details.

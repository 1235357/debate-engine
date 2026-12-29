# DebateEngine

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![CI](https://img.shields.io/github/actions/workflow/status/1235357/debate-engine/ci.yml?branch=main)](https://github.com/1235357/debate-engine/actions)

[Interactive quorum lab](https://1235357.github.io/debate-engine/) · [Case study](https://1235357.github.io/projects/debate-engine.html) · [Package source](src/debate_engine/) · [API routes](src/debate_engine/api/server.py)

DebateEngine runs three concurrent reviewer roles (including a devil's advocate by default) against the same code, RAG answer, or design, validates each reply against a Pydantic v2 `CritiqueSchema`, anonymizes role labels before the judge, and preserves minority dissent alongside a SARIF 2.1.0 export.

## Why two completed calls can still skip the judge

The [quorum gate](src/debate_engine/orchestration/base.py) counts both `SUCCESS` and `PARSE_FAILED` replies toward its call threshold of `2`, while the [judge gate](src/debate_engine/orchestration/evidence.py) separately requires at least `1` schema-parsed critique. Try all four branches offline in the [browser replay](https://1235357.github.io/debate-engine/?reply=unreadable#replay):

![Why two completed model calls can still skip the judge](docs/figures/quorum-vs-readable-gate.svg)

*Editable diagram: [`docs/figures/quorum-vs-readable-gate.drawio`](docs/figures/quorum-vs-readable-gate.drawio).*

| Final round replies (C timed out) | `qualifying_reviews` | `readable_critiques` | Engine outcome |
| --- | ---: | ---: | --- |
| A and B parse cleanly | `2` | `2` | Judge synthesizes both critiques |
| A parses; B fails JSON parsing | `2` | `1` | Judge weighs A and notes 1 missing reply |
| Both A and B fail JSON parsing | `2` | `0` | Skip judge → `NO_READABLE_CRITIQUES` |
| A parses; B also times out | `1` | `1` | Return A's finding with `QUORUM_FAILED` |

Always read `debate_metadata.qualifying_reviews`, `readable_critiques`, `partial_return`, and `termination_reason` together. If the judge fails after quorum (`JUDGE_FAILED`), surviving critiques stay attached with `consensus_confidence = 0` and `quorum_achieved = false`.

## Quick Start

```bash
python -m pip install -e .          # core package (Python 3.11+)
python -m pip install -e ".[mcp]"   # include 3-tool stdio MCP server
```

`ProviderConfig.from_env` (`src/debate_engine/providers/config.py`) resolves keys in priority order: `NVIDIA_API_KEY` (NIM) → `GOOGLE_API_KEY` (AI Studio) → `GROQ_API_KEY` (Groq). Modes: `stable` (default), `balanced`, `diverse`.

### Python API & SARIF Export

```python
import asyncio, json
from debate_engine import QuickCritiqueEngine, consensus_to_sarif
from debate_engine.schemas import CritiqueConfigSchema, TaskType

async def main():
    engine = QuickCritiqueEngine()
    res = await engine.critique(CritiqueConfigSchema(
        content="query = f\"SELECT * FROM users WHERE name='{user}'\"",
        task_type=TaskType.CODE_REVIEW,
    ))
    print(res.partial_return, res.debate_metadata.termination_reason, res.consensus_confidence)
    with open("results.sarif", "w") as f:
        json.dump(consensus_to_sarif(res), f, indent=2)  # CRITICAL->error, MAJOR->warning, MINOR->note

asyncio.run(main())
```

### REST API & MCP Server

```bash
debate-engine serve --host 127.0.0.1
curl -X POST http://127.0.0.1:8765/v1/quick-critique \
  -H "Content-Type: application/json" \
  -d '{"content": "def f(x): return 1/x", "task_type": "CODE_REVIEW"}'
```

- **Async multi-round route:** `POST /v1/debate` (`max_rounds`: `1` or `2`) → poll `GET /v1/debate/{job_id}`. When `DEBATE_ENGINE_API_KEYS` is set, pass `X-API-Key`.
- **MCP (`debate-engine mcp`):** Exposes `debate_quick_critique`, `debate_full`, and `debate_eval_score`.
- **PR workflow:** See [`.github/workflows/debate-review.yml`](.github/workflows/debate-review.yml); review repository secret and code-sharing policy before enabling on private code.

## Conformity Impact Score (CIS) & Local Verification

`src/debate_engine/eval/metrics.py` computes seven evaluation metrics. **CIS** measures unprompted conformity across rounds: if 4 claims changed and 3 matched an adopted `MAJOR`/`CRITICAL` critique, `CIS = 1 - 3/4 = 0.25` (inspect total claim changes alongside `0.0`, since an unchanged round also reports `0.0`).

```bash
python -m pytest -q                  # Python orchestration, schema, and API contract tests
node --test tests/demo.test.cjs      # Offline JSDOM verification of all 4 quorum replay branches
```

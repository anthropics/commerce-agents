# Deployment platforms

The code calls the Anthropic API by default. Each runtime path has one place where a
deployment points it at GCP Vertex AI, AWS Bedrock, Microsoft Foundry, or an in-house
gateway instead. Everything here applies to both roles; the examples use the shopping
names, and `MerchantAgent`, `merchant_agent_sdk`, and `merchant-agent/managed-agents/`
substitute one for one.

## Support matrix

| Path | Anthropic API | GCP Vertex AI | AWS Bedrock | Microsoft Foundry | In-house gateway |
|---|---|---|---|---|---|
| Messages API runtimes | Yes | Yes | Yes | Yes | Yes |
| Agent SDK runtimes | Yes | Yes | Yes | Yes | Yes |
| Managed Agents | Yes | No | No¹ | No | Yes² |
| Merchant analysis, hosted code execution | Yes | No | No | Yes³ | No |
| Merchant analysis, `execute_analysis_query` | Yes | Yes | Yes | Yes | Yes |

How each path selects the platform:

| Path | Where set | Anthropic API | GCP Vertex AI | AWS Bedrock | Microsoft Foundry | In-house gateway |
|---|---|---|---|---|---|---|
| Messages API runtimes | `client=` on the agent | default | `AsyncAnthropicVertex` | `AsyncAnthropicBedrockMantle` or `AsyncAnthropicBedrock` | `AsyncAnthropicFoundry` | `AsyncAnthropic(base_url=..., auth_token=...)` |
| Agent SDK runtimes | `options.env` | default | `CLAUDE_CODE_USE_VERTEX=1` | `CLAUDE_CODE_USE_BEDROCK=1` or `CLAUDE_CODE_USE_MANTLE=1` | `CLAUDE_CODE_USE_FOUNDRY=1` | `ANTHROPIC_BASE_URL` |
| Managed Agents | `ANTHROPIC_API_URL` for the deploy script | default | — | — | — | `ANTHROPIC_API_URL` |

¹ See the AWS note below. ² Through a pass-through proxy for the deploy script and session endpoints; see
"Managed Agents: the endpoint". ³ Foundry deployments hosted on Anthropic
only.

The two analysis rows apply to merchant deployments with `enable_analysis` on. Hosted code
execution (`analysis_use_code_execution`) mounts the `code_execution_20260120` server tool,
which the Anthropic API serves; a Foundry deployment hosted on Anthropic also serves it.
`MerchantBackend.execute_analysis_query` runs in your infrastructure and returns an
ordinary tool result, so it works everywhere. The retail example uses the query method and
mounts the sandbox only when `MERCHANT_ANALYSIS_CODE_EXECUTION=1` is set.

AWS note: Managed Agents runs on Anthropic-operated infrastructure, so it has no Vertex,
Bedrock, or Foundry variant. On AWS it is available through
[Claude Platform on AWS](https://platform.claude.com/docs/en/build-with-claude/claude-platform-on-aws),
which serves the same `/v1` endpoints with AWS authentication, an `anthropic-workspace-id`
header, and first-party model ids. The deploy script sends neither; follow the platform
guide for that route.

## Models

The model is a string in the config. Each role config has `model` and `memory_model`; the
merchant config adds `analysis_model`. The SDK runtimes copy the model into their options,
and the manifests set it as `model.id` in `agent.yaml`. The runtimes read only the Claude
version out of it ("Earlier models", below), so a platform move is a config change. Id
grammar differs by platform; confirm against your platform's catalog.

| Field | Repo default | Anthropic API, gateways | GCP Vertex AI | AWS Bedrock (Mantle) | AWS Bedrock (Invoke API) | Microsoft Foundry |
|---|---|---|---|---|---|---|
| Shopping `model` | `claude-sonnet-5-5` | `claude-sonnet-5-5` | `claude-sonnet-5-5` | `anthropic.<SERVED_MODEL>` | `<INFERENCE_PROFILE_ID>` | `claude-sonnet-5-5` |
| Merchant `model` | `claude-opus-5-5` | `claude-opus-5-5` | `claude-opus-5-5` | `anthropic.<SERVED_MODEL>` | `<INFERENCE_PROFILE_ID>` | `claude-opus-5-5` |
| `memory_model` | `claude-haiku-4-5-20251001` | `claude-haiku-4-5-20251001` | `claude-haiku-4-5@20251001` | `anthropic.<SERVED_MODEL>` | `<INFERENCE_PROFILE_ID>` | `claude-haiku-4-5` |

- Vertex writes dated snapshots with `@`.
- Bedrock has two endpoints. Mantle speaks the Messages API and takes dateless
  `anthropic.` ids from its own lineup; the Invoke API takes inference-profile ids from your
  account's catalog (region-prefixed; older ones are dated and end in `-v1:0`).
- Foundry takes the name of a deployment in your resource; the values above are the
  defaults, which match the dateless first-party ids.
- Managed Agents takes first-party ids.
- All three model fields go through the same client, so all three must exist on the
  platform it targets.

Every call on `model`, and the merchant's analysis delegate on `analysis_model`, sends
thinking in `thinking_mode` at the role config's `thinking_effort`. Every model from 4.6 on
accepts `adaptive`, the default mode; only the models that document it accept
`between_tools`. A `thinking_effort` of `None` turns thinking off, which a model older than
4.6 needs; the 5.5 models always think and run at `low` instead. The Agent SDK runtimes pass
the effort as `options.effort`, and the manifests carry it as `model.effort`, since a bare
id runs at the platform's default.

### Earlier models

Models after Claude 5.0 sign their thinking over the conversation before it, refuse a forced
`tool_choice`, and return text written beside a tool call as a hidden thinking block. The
config's `append_only_history` is true for them, and it picks the turn loop:

| | 5.5 models | Earlier models |
|---|---|---|
| Per-request context | A system message kept in the stored conversation | A second system block |
| Grounding gates, the merchant's staging reminder | Off | On |
| The reply's text | After the components, in a round of its own | Ahead of the components; the chips end the turn (`close_on_presentation`) |
| Long sessions | `clear_tool_results_above_tokens` | `compact_history_above_tokens` |

A stored conversation continues on either side. A `model` that holds no Claude id (a Bedrock
profile ARN, a gateway alias) counts as an earlier model; set `underlying_model` to the id
behind it, such as `claude-sonnet-5-5`, when it is a later one. An `analysis_model` is read
from its own id.

### Long sessions

On the 5.5 models the Messages API runtimes keep the stored conversation append-only and
never trim it, so a session runs on the model's context window; a turn that reaches it
ends with a notice to start a new conversation, and the API refuses a longer one. For
sessions that run long, `clear_tool_results_above_tokens` turns on the API's server-side
context editing: once a request passes that many input tokens, the server clears the
oldest tool results from its own copy of the conversation before the model reads it,
keeping the most recent three (the API's default). The stored history, its signed thinking
blocks, and the gates' session state are untouched, and a call on which the server cleared
something logs one more line with the counts. The field defaults to 0 (off) because the
feature is in beta on every platform; the API's own default trigger, 100,000, is the value
to use, since every clearing re-reads the messages after the cleared results instead of
taking them from cache. On requests that carry the field the runtimes pass the beta name
`context-management-2025-06-27` through the SDK's `betas` parameter, which becomes the
`anthropic-beta` header (and, on the Bedrock Invoke API, the body's `anthropic_beta` list
as well); a gateway in front of the API has to let that header through. The Agent SDK and
Managed Agents compact long sessions themselves and need nothing here.

The signed thinking also covers the system prompt and the tool list. When a release changes
either, or an earlier model compacted a conversation that returns to a 5.5 one, start a new
session or drop the stored `thinking` blocks; the API can refuse them otherwise.

## Messages API runtimes: the `client` argument

`ShoppingAgent` and `MerchantAgent` take an optional `client`. Without one they construct
`AsyncAnthropic`, which reads `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, and
`ANTHROPIC_BASE_URL` from the environment; exporting the last two points the example APIs
at a gateway. With one, every call uses it: the turn loop (`messages.stream`, or
`beta.messages.stream` when server-side clearing is on), memory extraction, and the
analysis delegate (`messages.create`). Any async client in the
`anthropic` package fits. The parameter is annotated `AsyncAnthropic`, so a type checker
needs a `cast` for the platform classes.

```python
from pathlib import Path

from anthropic import (
    AsyncAnthropic,
    AsyncAnthropicBedrockMantle,
    AsyncAnthropicFoundry,
    AsyncAnthropicVertex,
)
from shopping_agent import ShoppingAgentConfig
from shopping_agent_runtime import ShoppingAgent

common = dict(backend=your_backend, skills_dir=Path("shopping-agent/skills"))

# GCP Vertex AI: pip install "anthropic[vertex]"; Application Default Credentials.
agent = ShoppingAgent(
    **common,
    config=ShoppingAgentConfig(memory_model="claude-haiku-4-5@20251001"),
    client=AsyncAnthropicVertex(project_id="your-project", region="global"),
)

# AWS Bedrock, Mantle endpoint: the standard AWS credential chain.
agent = ShoppingAgent(
    **common,
    config=ShoppingAgentConfig(
        model="anthropic.your-served-model", memory_model="anthropic.claude-haiku-4-5"
    ),
    client=AsyncAnthropicBedrockMantle(aws_region="us-east-1"),
)

# Microsoft Foundry: an Azure API key, or azure_ad_token_provider= for Entra ID.
agent = ShoppingAgent(
    **common,
    config=ShoppingAgentConfig(memory_model="claude-haiku-4-5"),
    client=AsyncAnthropicFoundry(resource="your-resource", api_key="your-azure-key"),
)

# In-house gateway: it must serve /v1/messages with SSE streaming.
agent = ShoppingAgent(
    **common,
    client=AsyncAnthropic(base_url="https://llm-gateway.internal.example", auth_token="your-token"),
)
```

The packages declare `anthropic>=0.91`, the release that adds `AsyncAnthropicBedrockMantle`,
the newest of the client classes above.

## Agent SDK runtimes: the CLI environment

The SDK runtimes construct no HTTP client. `claude-agent-sdk` starts the Claude Code CLI,
and the CLI selects the platform from its environment. `make_options()` returns
`(options, toolset)`; add the platform variables to `options.env` before opening the client.
The SDK overlays `env` on the inherited environment, so only the platform variables need
listing.

```python
from claude_agent_sdk import ClaudeSDKClient
from shopping_agent_sdk import make_options

options, toolset = make_options()
options.env.update({"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "us-east-1"})
options.model = "us.anthropic.claude-sonnet-5-5"
async with ClaudeSDKClient(options=options) as client:
    ...
```

| Target | Required | Credentials | Model ids | Optional |
|---|---|---|---|---|
| AWS Bedrock, Invoke API | `CLAUDE_CODE_USE_BEDROCK=1` | AWS standard chain | inference-profile ids | `ANTHROPIC_BEDROCK_BASE_URL` |
| AWS Bedrock, Mantle | `CLAUDE_CODE_USE_MANTLE=1` | AWS standard chain | `anthropic.` ids | `ANTHROPIC_BEDROCK_MANTLE_BASE_URL`, `CLAUDE_CODE_SKIP_MANTLE_AUTH`⁴ |
| GCP Vertex AI | `CLAUDE_CODE_USE_VERTEX=1`, `ANTHROPIC_VERTEX_PROJECT_ID`, `CLOUD_ML_REGION` | Application Default Credentials | first-party ids, with `@` before a date | `ANTHROPIC_VERTEX_BASE_URL` |
| Microsoft Foundry | `CLAUDE_CODE_USE_FOUNDRY=1`, `ANTHROPIC_FOUNDRY_RESOURCE` or `ANTHROPIC_FOUNDRY_BASE_URL` | `ANTHROPIC_FOUNDRY_API_KEY`, or Entra ID via the Azure default chain | deployment names | `ANTHROPIC_DEFAULT_SONNET_MODEL`, `ANTHROPIC_DEFAULT_OPUS_MODEL`⁵ |
| In-house gateway | `ANTHROPIC_BASE_URL` | `ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_API_KEY` | first-party ids | `ANTHROPIC_CUSTOM_HEADERS` |

⁴ Set to `1` when a gateway signs the requests. ⁵ Pin the deployment names the CLI uses
for its Sonnet and Opus calls.

Set `ANTHROPIC_DEFAULT_HAIKU_MODEL` when the platform needs its own id for the CLI's
small-model calls. These variables belong to Claude Code; its documentation is the
reference.

## Managed Agents: the endpoint

`scripts/deploy_managed_agent.sh` reads `ANTHROPIC_API_KEY` and posts to `ANTHROPIC_API_URL`
(default `https://api.anthropic.com`; the other two paths read `ANTHROPIC_BASE_URL`). A gateway at that address must proxy `/v1/skills` (multipart),
`/v1/agents`, and, for your host application, `/v1/environments`, `/v1/sessions`, and the
session event stream, with the `anthropic-beta` headers intact. A gateway that fronts only
`/v1/messages` does not serve this path.

```bash
# Dry run against a gateway (the default); add --live to deploy.
ANTHROPIC_API_URL=https://llm-gateway.internal.example \
  scripts/deploy_managed_agent.sh shopping-agent/managed-agents/shopping-agent
```

## What the tests cover

`tests/test_platform_seams.py` constructs each platform client with placeholder credentials
and checks that both Messages API runtimes bind it, and that each environment above reaches
`ClaudeAgentOptions` in both SDK runtimes. `scripts/verify_all.py` runs both deploy dry
runs. No test holds cloud credentials, so no live platform conversation runs here; run one
on your platform before relying on it. To drive either agent with no credentials at all,
script the model with `commerce_common.testing.FakeClient`.

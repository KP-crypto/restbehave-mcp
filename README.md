# RESTBehave MCP

<!-- mcp-name: io.github.KP-crypto/restbehave-mcp -->

**REST API testing and Python Behave BDD automation using natural-language prompts.**

Version 0.3.1 | Author: Ketan Puranik | MIT License

Generate and execute API tests from OpenAPI, Swagger or your own requirements. Use traditional Given/When/Then feature files, reusable Python steps, request chaining, datasets and JSON, HTML or Excel reports.

## Getting started with VS Code

### 1. Install prerequisites

Install Python 3.10+, [uv](https://docs.astral.sh/uv/getting-started/installation/), VS Code and GitHub Copilot with custom agent support.

### 2. Create a project

Open a terminal:

```sh
mkdir my-api-automation
cd my-api-automation
code .
```

### 3. Install RESTBehave

For the production PyPI release, run in your project terminal:

```sh
uvx --from restbehave-mcp@latest restbehave-install --apply
```

Install from the official Python Package Index (PyPI).

The installer preserves existing MCP entries and customized agents. Omit `--apply` to preview changes.

### 4. Check your project structure

For a new workspace, installation creates:

```text
my-api-automation/
├── .vscode/
│   └── mcp.json
└── .github/
    └── agents/
        ├── behave-framework-developer.agent.md
        └── failure-analysis.agent.md
```

### 5. Configure and start the MCP server

Open .vscode/mcp.json. The production configuration is:

```json
{
  "servers": {
    "restbehave": {
      "type": "stdio",
      "command": "uvx",
      "args": ["restbehave-mcp@latest"],
      "env": {
        "RESTBEHAVE_WORKSPACE": "${workspaceFolder}",
        "RESTBEHAVE_ALLOWED_ORIGINS": "https://api.example.com"
      }
    }
  }
}
```

The installer sets the workspace automatically; add your approved API origins yourself (comma-separated, without paths). Replace the illustrative origin with your actual approved test origin. Start the server using VS Code's MCP controls.

### 6. Select your agent

Open GitHub Copilot Chat. In the agent dropdown, select **Behave Framework Developer**.

### 7. Attach your API documentation

Attach an OpenAPI 3.x or Swagger 2.0 JSON/YAML file in Copilot Chat, or give the agent the document URL or local file path (preferred for large or multi-file specifications — see "Document sources" below). Alternatively, provide the endpoint, request body and expected outcomes in your prompt. Use approved, non-sensitive documentation only.

### 8. Enter a prompt

> Analyze the attached API specification. Generate positive, negative and boundary test scenarios. Create a traditional Python Behave framework with feature files and reusable step definitions. Ask me to confirm missing test data and expected outcomes.

Press Enter. Review the proposed scenarios, fixtures and expected statuses before approving generation. Do not assume undocumented outcomes.

### 9. Review the generated project

A generated framework may look like this (feature names and step files depend on your request):

```text
my-api-automation/
├── .vscode/
│   └── mcp.json
├── .github/
│   └── agents/
│       ├── behave-framework-developer.agent.md
│       └── failure-analysis.agent.md
├── features/
│   ├── customer_api.feature
│   ├── environment.py
│   └── steps/
│       ├── api_steps.py
│       └── detailed_api_steps.py
├── config/
├── utils/
├── test_data/
├── reports/
├── .env.example
├── .gitignore
├── behave.ini
├── requirements.txt
└── README.md
```

Example feature:

```gherkin
Feature: Customer API
  Scenario: Read customer
    Given the request URL is "https://api.example.com/customers/1001"
    When I send a GET request
    Then the response status code should be 200
    And the JSON field "/id" should equal 1001
```

Generated tests do not require a runtime JSON test plan or an LLM to execute.

### 10. Configure and execute tests

The generator creates the supporting directories and a local project README. The feature names and step modules depend on the selected generation workflow; initialize the framework before creating scenarios. Empty supporting directories contain .gitkeep files.

| Path | Purpose |
|---|---|
| features/environment.py | Loads local environment variables before Behave execution |
| features/steps/ | Reusable Python step definitions |
| config/ | Optional customer environment configuration |
| utils/ | Optional reusable helpers |
| test_data/ | Optional non-sensitive test fixtures |
| reports/ | Suggested location for execution reports |
| .env.example | Safe configuration template |
| .env | Customer-created local settings and credentials |
| .gitignore | Excludes local secrets and generated files |
| requirements.txt | Version-matched runtime dependencies |
| behave.ini | Behave configuration |
| README.md | Local project execution guide |

Create a virtual environment:

```sh
python -m venv .venv
```

Activate it using `.venv\Scripts\activate.bat` on Windows CMD or `source .venv/bin/activate` on macOS/Linux. Install dependencies:

```sh
python -m pip install -r requirements.txt
```

Copy .env.example to .env using `copy .env.example .env` on Windows CMD or `cp .env.example .env` on macOS/Linux. Edit .env locally:

```dotenv
RESTBEHAVE_ALLOWED_ORIGINS=https://api.example.com
RESTBEHAVE_ALLOW_MUTATIONS=1
# Corporate proxy (optional): set one of these only if your network requires it
# RESTBEHAVE_PROXY=http://proxy.example.com:8080
# RESTBEHAVE_TRUST_ENV=1
# RESTBEHAVE_CA_BUNDLE=/path/to/corporate-ca.pem
API_USERNAME=
API_TOKEN=
```

Replace the illustrative origin with approved API origins. Set credentials locally only when needed. The generated before_all hook loads .env from the project root using python-dotenv, without overriding existing process environment variables or interpolating values. Detailed scenarios reference environment variable names (for example auth_type=bearer and secret_env=API_TOKEN), never credential values. Basic authentication also uses username_env. The MCP server itself uses the environment configured in mcp.json; .env is loaded by the generated Behave hook, not by MCP startup. Configure MCP credentials through your trusted client environment.

Never commit .env or share its contents with an agent. Existing customer files, including hooks, requirements and ignore rules, are preserved; review them and merge missing settings manually. In particular, ensure .env is ignored before entering credentials. The optional directories are not automatically populated with customer-specific data or utilities.

Run a dry run, then execute only after approving the target and requests:

```sh
python -m behave --dry-run features
python -m behave features
```



> Dry-run the generated Behave scenarios first. After my approval, execute them against my approved test environment and generate an HTML execution report.

Review the dry run and approve live execution. Mutating requests (POST/PUT/PATCH/DELETE) are allowed by default: `allow_mutations` defaults to true on run_behave and the other tools, and RESTBEHAVE_ALLOW_MUTATIONS defaults to on. To block mutations, pass allow_mutations=false for a run, or set RESTBEHAVE_ALLOW_MUTATIONS=0 (false/no/off also accepted) in .env — an explicit opt-out is never silently overridden. For independent terminal execution, create and activate a virtual environment, then run `python -m pip install -r requirements.txt`. The generated manifest pins RESTBehave to the generator version and declares Behave; RESTBehave installs its transitive dependencies. Existing manifests are preserved and must be reviewed for missing or conflicting dependencies. Configure approved origins and workspace, then run `python -m behave features`.

### 11. Analyze failures

Select **Failure Analysis** from the Copilot agent dropdown. Provide sanitized execution results and enter:

> Analyze the failed scenarios, distinguish confirmed causes from hypotheses, and recommend corrective actions.

This agent analyzes evidence; it does not automatically change application code.

## Supported platforms — version 0.3.1

| Platform | MCP server | Bundled custom agents |
|---|---|---|
| GitHub Copilot in VS Code | Designed for this integration | Yes |
| Claude Code, OpenAI Codex, other MCP clients | Requires compatible stdio configuration; not validated | No |

Custom agents are provided exclusively for GitHub Copilot in VS Code. The MCP server and generated Behave tests are not inherently dependent on Copilot. Manual Copilot QA was approved by the project owner on December 16, 2026.

## Scope and architecture

The stdio MCP server exposes 25 HTTP, validation, specification planning, review-sheet, Behave generation, execution and reporting tools. Generated Behave tests use the Python package independently of an LLM. Request and response payloads may be JSON, XML (including SOAP), raw text, URL-encoded forms, or multipart form data with file uploads; empty responses support status checks. OpenAPI 3.x and Swagger 2.0 documents may be JSON or YAML.

## Media types: JSON, XML/SOAP, text, forms, uploads

Every request tool and plan step accepts `body_type`: `json` (default), `xml`, `text`, `form`, `multipart`, or `raw`.

- **JSON** — `body` is any JSON value; responses parse to `body` with `body_format: "json"`.
- **XML / SOAP** — `body` is an XML string. For SOAP, pass `Content-Type: application/soap+xml` and a `SOAPAction` header yourself. XML responses parse to a nested dict (`body_format: "xml"`, raw text in `body_text`); namespaces are stripped to local names, repeated elements become lists, attributes sit under `@attrs`. DOCTYPE/ENTITY declarations are rejected (XXE-safe). Assert with JSON Pointer on the parsed dict or `validate_xml_value` with a path like `/Envelope/Body/Price`.
- **Text** — `body` is a string; `text/*` responses return `body_format: "text"`. Check with `validate_text_value` (`contains` / `equals`).
- **Form** — `body_type: "form"` with `form_fields` (scalar mapping), sent as `application/x-www-form-urlencoded`.
- **Multipart upload** — `body_type: "multipart"` with `form_fields` plus `files`: a list of `{field, filename, content, content_type}` where `content` is text. Field names and filenames are validated; payloads are capped at 2 MB.

SOAP example (direct request):

```json
{"method": "POST", "url": "https://api.example.com/soap",
 "headers": {"Content-Type": "application/soap+xml", "SOAPAction": "urn:GetPrice"},
 "body_type": "xml",
 "body": "<soap:Envelope xmlns:soap=\"urn:x\"><soap:Body><GetPrice><Id>1</Id></GetPrice></soap:Body></soap:Envelope>",
 "dry_run": false, "allow_mutations": true}
```

File upload example (plan step):

```json
{"name": "upload", "method": "POST", "url": "https://api.example.com/upload",
 "body_type": "multipart", "form_fields": {"note": "hello"},
 "files": [{"field": "file", "filename": "a.txt", "content": "hello",
            "content_type": "text/plain"}],
 "expected_status": 200}
```

## Document sources: content, URL or local file

Every document tool (`inspect_api_document`, `plan_api_document`, `create_review_sheet`, `generate_straightforward_features`, `generate_from_review_sheet`, `create_catalog_feature`) accepts exactly one source:

- `content` — the document text inline (up to 20 MB);
- `document_url` — an http/https URL fetched by the server (size-capped while streaming, honouring `RESTBEHAVE_PROXY` / `RESTBEHAVE_TRUST_ENV` / `RESTBEHAVE_CA_BUNDLE` like API requests);
- `document_path` — a local file path.

Prefer `document_url` or `document_path` for large specifications and for **multi-file** specifications: external `$ref` values (for example `./paths/users.yaml#/get` or `../schemas.yaml#/User`) resolve relative to the URL or file. Files referenced from `paths` (and, transitively, from those files) are fetched in parallel with pooled connections, up to 5,000 external files and 64 MB in total; each file is individually capped at 20 MB, and URL files are cached for five minutes in the server process so inspect → plan → generate does not re-fetch a multi-file specification each time (the root document is always fetched fresh). YAML anchors and aliases are supported, with expansion and recursion guards. Local references are confined to the root document's directory tree. Inline `content` has no base, so external references in it are reported as one clear issue telling you to pass a URL or path instead of hundreds of cryptic failures.

`inspect_api_document` and `plan_api_document` return a **summary by default** (`detail="summary"`): operations with method, path, parameters, status codes and media types, and scenarios without embedded schemas (schema scenarios carry a shallow `schema_summary`). Expanded schemas from a large specification repeat shared sub-schemas at every occurrence — tens of megabytes, enough to exhaust memory — so the full inventory/catalog is opt-in via `detail="full"` and should be used only when you really need every resolved schema. For the same reason, a response schema embedded in a generated feature file is capped at 64 KB serialised; a larger schema is reduced to a shallow schema asserting the top-level type, property names/types and required fields, marked `x-restbehave-schema-trimmed` in the feature.

## Straightforward scenarios run directly; review sheet adds the extra cases

Declared **2xx positive and 2xx schema** scenarios are straightforward: the document itself declares the expected outcome, so RESTBehave writes them into feature files, executes them, and reports pass/fail with no review needed. Call `generate_straightforward_features`, then run them (dry-run first, live with approval). Required query parameters, path parameters (by example, enum, type and format — `/user/{username}` becomes `/user/testuser`, an integer id becomes `1`, values are URL-quoted) and required `formData` fields are synthesised into the generated steps.

**Auto data chaining:** when a straightforward GET/PUT/PATCH/DELETE (or a POST on a sub-resource) needs a path identifier and the document declares a POST that creates that resource, the generated feature first creates the resource, extracts the returned identifier (for example `chained_petId` from `/id`), and feeds it into the target request instead of a fixed sample ID. The same applies where response/request fields safely feed later query parameters (login username/password, `?petId=...`, form-style name/status) or a PUT/PATCH body identifier, and nested resources chain recursively. Inference is conservative — exact collection-prefix creators, matching field names/types, documented 2xx creator responses, auth fixtures where required — and anything else falls back to sample fixtures, noted in the generation result (`chained` count and `chain_fallbacks`). Approved review-sheet rows chain the same way. Setup creates are mutations, so they are generated by default; with `allow_mutations=false` they are skipped and sample fixtures are used instead.

Two kinds of declared scenarios wait in the review sheet instead, because generating them directly would assert an outcome the API will not produce:

- **Auth-required operations** (a non-empty `security` requirement with no anonymous alternative) are straightforward only when you supply an auth fixture: pass `auth_env` naming the environment variable that holds the credential, plus `auth_type` (`bearer` by default, or `api_key`, `custom`, `basic`), `auth_header` for header schemes and `username_env` for basic auth. Only the variable names are written into feature files, never secret values. Without `auth_env`, those rows appear in the review sheet marked as requiring authentication.
- **Error response schemas** (4xx/5xx, or any non-2xx status) describe error shapes; they go to the review sheet for confirmation before being asserted. Media types are de-duplicated preferring `application/json`.

The review sheet also holds the **extra** test cases beyond the document — boundary and negative scenarios (type, required, optional, enum, boundary, auth, status) where the document does not say what the API should do. Negative expected statuses are never invented:

1. Call `create_review_sheet` — writes `review/restbehave-review.md` + `.json` containing only those extra scenarios, grouped by operation with proposed fixtures and clearly labelled proposed statuses.
2. If you want any of them covered, tick the approve box and confirm or update the expected result (or add a group line such as `approve: required=400, type=400`).
3. Call `generate_from_review_sheet` — approved rows are added to the feature files; skipped and invalid rows are reported. The spec hash must match, and an existing sheet is never overwritten without `overwrite=true`.

## Optional: publish your API health on a Grafana dashboard

Optionally, you can publish your API health — pass rate, run duration,
slowest operations, status codes — on a Grafana dashboard, and this
section explains how. Monitoring is **opt-in and off by default**: the
installer writes no monitoring variables into `.vscode/mcp.json`,
nothing is pushed anywhere, and no metrics file is generated unless you
configure it yourself. Each user who wants a dashboard brings their own
Grafana Cloud account; your runs only ever go to your own dashboard.

When configured, after every non-dry-run `run_behave` RESTBehave pushes
a Prometheus snapshot directly to Grafana Cloud over HTTPS (no node
exporter or extra component needed) and also writes the same snapshot to
`reports/metrics.prom` as a readable local record: scenario counts, pass
ratio, run duration, and per-operation average/max latency and request
counts by status code. Operation paths are templated
(`/api/v1/Books/{id}`), and no bodies, headers or credentials are
included. `generate_report` also accepts `format="prometheus"`.

### What to change in the framework

Assuming you already have a Grafana Cloud account, only these changes
are needed in your workspace:

1. Store your Grafana token (with the `metrics:write` scope) in an
   environment variable on your machine, for example
   `GRAFANA_CLOUD_TOKEN`. Never put the token itself in any file.
2. Add these variables to the `env` block of `.vscode/mcp.json`
   yourself — the installer deliberately does not write them. Use your
   own remote-write URL and instance ID from your Grafana Cloud
   Prometheus details, and only the token's variable *name*:

   ```jsonc
   "RESTBEHAVE_METRICS_API": "my-api",
   "RESTBEHAVE_GRAFANA_REMOTE_WRITE_URL": "https://prometheus-prod-….grafana.net/api/prom/push",
   "RESTBEHAVE_GRAFANA_INSTANCE_ID": "1234567",
   "RESTBEHAVE_GRAFANA_TOKEN_ENV": "GRAFANA_CLOUD_TOKEN"
   ```

   `RESTBEHAVE_METRICS_API` labels this API on the dashboard; use a
   different value per API you test.
3. Restart the MCP server in VS Code and run your tests. A successful
   push shows as `metrics_push: {attempted: true, ok: true}` in the
   `run_behave` result.
4. Import `docs/grafana-dashboard.json` in Grafana (Dashboards →
   Import) and select your Prometheus datasource.

To turn monitoring off, remove those variables and restart the server;
nothing will be written or pushed.

Nothing is written or pushed unless the remote-write URL is set, and a
push failure is reported as a warning (`metrics_push`) — it never fails
the test run. A dashboard can be shared publicly (Share → Public dashboard)
so anyone with the link can view it; only do that for dashboards whose
operation names you are happy for the world to see — for work APIs,
keep it login-only.

## Example prompts

- Send a GET request and validate status 200 and a JSON field.
- Capture the customer ID from a POST response and reuse it in a GET request.
- Generate a Scenario Outline with reviewed positive and negative datasets.
- Analyze my sanitized failed Behave results.

## Tool catalog

Required parameters are shown first; optional parameters follow in parentheses.

| Tool | Parameters |
|---|---|
| send_request | method, url (headers, params, body, auth_type, username_env, secret_env, auth_header, timeout, dry_run, allow_mutations, body_type, form_fields, files) |
| get_request | url (headers, params, dry_run) |
| post_request, put_request, patch_request | url (body, headers, dry_run, allow_mutations, body_type, form_fields, files) |
| delete_request | url (headers, dry_run, allow_mutations) |
| validate_status_code | actual, expected |
| validate_json_value | body, pointer, expected |
| extract_response_value | body, pointer |
| validate_json_schema | body, schema |
| validate_xml_value | body, path, expected |
| validate_text_value | body (contains, equals) |
| initialize_framework | workspace |
| create_scenario | workspace, filename, feature, scenario, method, url, status, assertions |
| run_behave | workspace (tags, dry_run, timeout, allow_mutations) |
| generate_report | results (format) |
| run_api_plan | steps (variables, dry_run, allow_mutations) |
| run_api_dataset | steps, cases (dry_run, allow_mutations) |
| inspect_api_document, plan_api_document | (content, document_url, document_path — exactly one; detail=summary\|full) |
| create_plan_feature | workspace, name, steps (variables, allow_mutations, cases) |
| create_catalog_feature | workspace, scenario_id, name, steps (content/document_url/document_path, variables, allow_mutations) |
| generate_straightforward_features | workspace (content/document_url/document_path, base_url, allow_mutations, auth_env, auth_type, auth_header, username_env) |
| create_review_sheet | workspace (content/document_url/document_path, name, overwrite, auth_env, auth_type, auth_header, username_env) |
| generate_from_review_sheet | workspace (content/document_url/document_path, sheet, allow_mutations, base_url, auth_env, auth_type, auth_header, username_env) |

For example, validate_json_value with body {"id":1001}, pointer "/id", expected 1001 checks a numeric value. generate_report accepts explicit named test outcomes and renders JSON, HTML or base64 XLSX. Use non-sensitive names.

## Workflows

Provide an approved specification to inspect_api_document and plan_api_document (inline content, document_url or document_path — exactly one), then generate_straightforward_features for straightforward 2xx scenarios (pass auth_env for auth-required operations), run them, and create_review_sheet for the remaining scenarios, approving rows in the sheet before generate_from_review_sheet with the same document source (or supply explicit fixtures and expected statuses before create_catalog_feature). For custom requirements, ask the developer agent to construct a reviewed ordered plan, with explicit extraction mappings using JSON Pointer and variables for later steps. Use run_api_plan or run_api_dataset in dry-run mode first; datasets use independent variable mappings. Use create_plan_feature for standalone execution. Generated feature files contain executable Given/When/Then steps and reusable Python step definitions; no runtime JSON plan file is required. For a Scenario Outline, supply cases such as [{"name":"valid","variables":{"id":1001},"statuses":[200]}], with one status per step and no separate variables argument. Literal custom headers are supported by direct requests but are not persisted in generated detailed features. Do not infer missing assertions. Mutations are allowed by default; pass allow_mutations=false when they must be blocked.

A simple generated feature:

```gherkin
Feature: Customer API
  Scenario: Read customer
    Given the request URL is "https://api.example.com/customers/1001"
    When I send a GET request
    Then the response status code should be 200
    And the JSON field "/id" should equal 1001
```

The reusable generated step pattern:

```python
from behave import then
from restbehave.validation import json_pointer, check
import json

@then('the JSON field "{pointer}" should equal {expected}')
def value_step(context, pointer, expected):
    assert context.response.get("body_format", "json") == "json"
    assert check(json_pointer(context.response["body"], pointer),
                 json.loads(expected))["passed"]
```

For independent execution, install dependencies with `python -m pip install -r requirements.txt` and run `python -m behave features` after configuring authorized targets. The example URL is illustrative, not a live test target.

## Authentication and safety

Use auth_type none, basic, bearer, api_key or custom; supply environment variable names through username_env and secret_env, not credential values. Custom headers use auth_header. For generated straightforward/review features, auth_env (with auth_type, auth_header and username_env for basic auth) names the credential variable the same way. Query parameters use params; generated features synthesise required query/path/form fixtures from the specification, and reviewed plans supply path values in the URL. Dry runs do not send requests. Set RESTBEHAVE_ALLOWED_ORIGINS to a comma-separated list of approved origins (for example https://api.example.com, without paths). Set RESTBEHAVE_WORKSPACE to the exact approved workspace root. Live mutations are allowed by default (allow_mutations defaults to true on run_behave and the request/plan/generation tools; RESTBEHAVE_ALLOW_MUTATIONS defaults to on). Pass allow_mutations=false to block them for a call, or set RESTBEHAVE_ALLOW_MUTATIONS=0/false/no/off in the environment to disable them by policy. Safety note: because mutations run by default, point RESTBehave only at approved test environments, keep RESTBEHAVE_ALLOWED_ORIGINS tight, and disable mutations for read-only or production-adjacent targets. TLS verification is enabled, redirects disabled, response reads bounded to 2 MB. Ambient proxy and netrc configuration are not used by default. If your network requires a proxy, set RESTBEHAVE_PROXY to the proxy URL, or set RESTBEHAVE_TRUST_ENV=1 to honour HTTP_PROXY, HTTPS_PROXY and NO_PROXY from the environment; RESTBEHAVE_NO_PROXY lists hosts that bypass an explicit proxy. If the proxy re-signs TLS with an internal CA, set RESTBEHAVE_CA_BUNDLE to that CA bundle (or REQUESTS_CA_BUNDLE with RESTBEHAVE_TRUST_ENV=1); TLS verification itself always stays enabled. Proxy credentials, if any, belong only in your local environment, never in committed files. Redaction is not a guarantee of confidentiality; only use approved test data and trusted workspace code. Never commit credentials.



## Troubleshooting and upgrades

Check Python, uvx, package availability, workspace permissions and approved origins if startup or execution fails. Restart the MCP server after configuration changes. Installer reruns preserve customized agents and existing server entries; review upgrades manually.

## License

MIT License. Copyright (c) 2026 Ketan Puranik. See [LICENSE](LICENSE).

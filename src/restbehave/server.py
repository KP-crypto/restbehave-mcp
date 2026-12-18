from typing import Any
from mcp.server.fastmcp import FastMCP
from .http import request, validate_request_target, validate_request_payload
from .authorization import SAFE_METHODS
from .redaction import redact_response
from .validation import check, json_pointer, check_schema
from . import __version__

mcp = FastMCP("RESTBehave")

# FastMCP does not expose a version argument in the supported MCP SDK
# versions. Without this, the low-level server falls back to reporting the
# SDK's own version in the MCP initialize response. Set it explicitly so
# clients see the restbehave-mcp package version.
_low_level_server = getattr(mcp, "_mcp_server", None)
if _low_level_server is not None and hasattr(_low_level_server, "version"):
    _low_level_server.version = __version__

def _direct_request(method, url, headers=None, params=None, body=None,
                    auth_type="none", username_env=None, secret_env=None,
                    auth_header="Authorization", timeout=30,
                    dry_run=True, allow_mutations=False, body_type="json",
                    form_fields=None, files=None):
    method = validate_request_target(method, url, timeout)
    validate_request_payload(headers, body, auth_type, username_env, secret_env,
                             auth_header, body_type, form_fields, files)
    if dry_run:
        return {"dry_run": True, "method": method,
                "requires_mutation_approval": method not in SAFE_METHODS}
    if method not in SAFE_METHODS and not allow_mutations:
        raise ValueError("Explicit mutation approval required")
    try:
        response = request(method, url, headers, params, body, auth_type,
                           username_env, secret_env, auth_header, timeout,
                           body_type, form_fields, files)
    except Exception as exc:
        return {"error_type": type(exc).__name__, "dry_run": False}
    return redact_response(response)


@mcp.tool()
def send_request(method: str, url: str, headers: dict[str, str] | None = None,
                 params: dict[str, Any] | None = None, body: Any = None,
                 auth_type: str = "none", username_env: str | None = None,
                 secret_env: str | None = None, auth_header: str = "Authorization",
                 timeout: float = 30, dry_run: bool = True,
                 allow_mutations: bool = False, body_type: str = "json",
                 form_fields: dict[str, Any] | None = None,
                 files: list[dict[str, Any]] | None = None) -> dict:
    """Preview an authorized REST request; set dry_run=False only after approval.
    body_type: json (default), xml (incl. SOAP via Content-Type/SOAPAction
    headers), text, form (form_fields), multipart (form_fields + files of
    {field, filename, content, content_type}), or raw.
    Authentication secrets are read from environment variables only for live calls.
    Mutations also require allow_mutations=True and operator opt-in.
    Sensitive-looking response keys are redacted and unstructured bodies omitted.
    Other fields may still contain sensitive data; use approved test data only."""
    return _direct_request(method, url, headers, params, body, auth_type,
                           username_env, secret_env, auth_header, timeout,
                           dry_run, allow_mutations, body_type, form_fields, files)


@mcp.tool()
def get_request(url: str, headers: dict[str, str] | None = None,
                params: dict[str, Any] | None = None, dry_run: bool = True) -> dict:
    """Preview GET; set dry_run=False only after approval."""
    return _direct_request("GET", url, headers, params, dry_run=dry_run)


@mcp.tool()
def post_request(url: str, body: Any = None, headers: dict[str, str] | None = None,
                 dry_run: bool = True, allow_mutations: bool = False,
                 body_type: str = "json",
                 form_fields: dict[str, Any] | None = None,
                 files: list[dict[str, Any]] | None = None) -> dict:
    """Preview POST; live mutation requires explicit approval.
    body_type json|xml|text|form|multipart|raw; see send_request."""
    return _direct_request("POST", url, headers, body=body, dry_run=dry_run,
                           allow_mutations=allow_mutations, body_type=body_type,
                           form_fields=form_fields, files=files)


@mcp.tool()
def put_request(url: str, body: Any = None, headers: dict[str, str] | None = None,
                dry_run: bool = True, allow_mutations: bool = False) -> dict:
    """Preview PUT; live mutation requires explicit approval."""
    return _direct_request("PUT", url, headers, body=body, dry_run=dry_run,
                           allow_mutations=allow_mutations)


@mcp.tool()
def patch_request(url: str, body: Any = None, headers: dict[str, str] | None = None,
                  dry_run: bool = True, allow_mutations: bool = False) -> dict:
    """Preview PATCH; live mutation requires explicit approval."""
    return _direct_request("PATCH", url, headers, body=body, dry_run=dry_run,
                           allow_mutations=allow_mutations)


@mcp.tool()
def delete_request(url: str, headers: dict[str, str] | None = None,
                   dry_run: bool = True, allow_mutations: bool = False) -> dict:
    """Preview DELETE; live mutation requires explicit approval."""
    return _direct_request("DELETE", url, headers, dry_run=dry_run,
                           allow_mutations=allow_mutations)

@mcp.tool()
def validate_status_code(actual: int, expected: int) -> dict:
    """Compare HTTP status codes."""
    return check(actual, expected)

@mcp.tool()
def validate_json_value(body: Any, pointer: str, expected: Any) -> dict:
    """Compare a JSON value using JSON Pointer."""
    return check(json_pointer(body, pointer), expected)

@mcp.tool()
def extract_response_value(body: Any, pointer: str) -> Any:
    """Extract a JSON value using JSON Pointer."""
    return json_pointer(body, pointer)

@mcp.tool()
def validate_json_schema(body: Any, schema: dict) -> dict:
    """Validate a response against a JSON schema."""
    return check_schema(body, schema)

@mcp.tool()
def validate_xml_value(body: Any, path: str, expected: Any) -> dict:
    """Compare an XML value by path like /Envelope/Body/Price.
    Body may be raw XML text or the parsed dict from an XML response.
    Element text compares as string; use expected as string for text nodes."""
    from .xmlutil import xml_value
    actual = xml_value(body, path)
    if isinstance(actual, dict) and set(actual) <= {"@attrs", "#text"}:
        actual = actual.get("#text")
    return check(actual, expected)

@mcp.tool()
def validate_text_value(body: str, contains: str | None = None,
                        equals: str | None = None) -> dict:
    """Check a text response body contains and/or equals expected text."""
    if not isinstance(body, str):
        raise ValueError("body must be text")
    if contains is None and equals is None:
        raise ValueError("Provide contains and/or equals")
    passed = True
    if contains is not None:
        passed = contains in body and passed
    if equals is not None:
        passed = body == equals and passed
    return {"passed": passed}

from .bdd import initialize_framework as scaffold, create_scenario as generate
from .workspace import approved_workspace, check_feature_tree

@mcp.tool()
def initialize_framework(workspace: str) -> dict:
    """Create reusable Behave steps and environment in an approved local workspace."""
    return scaffold(str(approved_workspace(workspace)))

@mcp.tool()
def create_scenario(workspace: str, filename: str, feature: str, scenario: str,
                    method: str, url: str, status: int, assertions: dict[str, Any]) -> dict:
    """Create a new Gherkin feature with status and JSON Pointer assertions; never overwrite."""
    return generate(str(approved_workspace(workspace)), filename, feature, scenario, method.upper(), url, status, assertions)

from .execution import run_behave as execute_behave

@mcp.tool()
def run_behave(workspace: str, tags: str | None = None, dry_run: bool = True,
               timeout: int = 120, allow_mutations: bool | None = None) -> dict:
    """Run trusted Behave tests in an approved workspace; test code executes locally.
    Set allow_mutations=true (after user approval) to enable POST/PUT/PATCH/DELETE
    for this run instead of editing RESTBEHAVE_ALLOW_MUTATIONS in .env."""
    root = approved_workspace(workspace)
    check_feature_tree(root)
    return execute_behave(str(root), tags, dry_run, timeout, allow_mutations)

from .reporting import render_report as render_test_report

@mcp.tool()
def generate_report(results: list[dict[str, Any]], format: str = "json") -> str:
    """Render explicit named test outcomes as JSON, HTML or base64 XLSX; omit secrets from names."""
    return render_test_report(results, format)

from .plans import run_plan as execute_plan

@mcp.tool()
def run_api_plan(steps: list[dict[str, Any]], variables: dict[str, Any] | None = None,
                 dry_run: bool = True, allow_mutations: bool = False) -> dict:
    """Run explicit ordered API steps with JSON Pointer extraction. Dry run first;
    only use authorized endpoints. Mutating methods require explicit permission."""
    return execute_plan(steps, variables, dry_run, allow_mutations)

from .openapi import inspect_document

@mcp.tool()
def inspect_api_document(content: str) -> dict:
    """Inventory client-supplied OpenAPI 3.x or Swagger 2.0 JSON/YAML; no network access."""
    return inspect_document(content)

from .planning import plan_document

@mcp.tool()
def plan_api_document(content: str) -> dict:
    """Build a deterministic review-only scenario catalog from OpenAPI or Swagger."""
    return plan_document(content)


from .plans import run_dataset

@mcp.tool()
def run_api_dataset(steps: list[dict[str, Any]], cases: list[dict[str, Any]],
                    dry_run: bool = True, allow_mutations: bool = False) -> dict:
    """Run one explicit plan against independent named variable mappings.
    Dry run first; use authorized targets and non-sensitive case/step names."""
    return run_dataset(steps, cases, dry_run, allow_mutations)

from .plan_features import generate_plan_feature

@mcp.tool()
def create_plan_feature(workspace: str, name: str, steps: list[dict[str, Any]],
                        variables: dict[str, Any] | None = None,
                        allow_mutations: bool = False,
                        cases: list[dict[str, Any]] | None = None) -> dict:
    """Generate a standalone Behave feature from a reviewed API plan.
    Mutations require explicit generation approval and runtime operator opt-in.
    Use non-sensitive fixtures only; authentication uses environment references.
    Optional cases generate a Scenario Outline; each case has name, variables and statuses (one per step).
    Does not execute requests or infer expected statuses."""
    return generate_plan_feature(str(approved_workspace(workspace)), name, steps, variables, allow_mutations, cases=cases)


@mcp.tool()
def create_catalog_feature(workspace: str, content: str, scenario_id: str,
                           name: str, steps: list[dict[str, Any]],
                           variables: dict[str, Any] | None = None,
                           allow_mutations: bool = False) -> dict:
    """Generate a feature for one catalog scenario using a reviewed fixture.
    The final step must target the reviewed operation; verify its URL and data.
    Unknown expected statuses must be supplied explicitly by the reviewer."""
    from .plan_features import generate_catalog_feature
    return generate_catalog_feature(str(approved_workspace(workspace)), content,
                                    scenario_id, name, steps, variables,
                                    allow_mutations)


from .review import create_review_sheet as _create_review_sheet
from .review import generate_from_review_sheet as _generate_from_review_sheet
from .review import generate_straightforward_features as _generate_straightforward

@mcp.tool()
def create_review_sheet(workspace: str, content: str,
                        name: str = "restbehave-review",
                        overwrite: bool = False) -> dict:
    """Write review/<name>.md + .json for unknown-outcome scenarios only.
    Straightforward scenarios (positive, JSON schema) are excluded — use
    generate_straightforward_features for those. Proposed statuses are
    labelled proposals for the user to approve in the Markdown checkboxes.
    Never overwrites an existing sheet unless overwrite=True."""
    return _create_review_sheet(str(approved_workspace(workspace)), content,
                                name, overwrite)

@mcp.tool()
def generate_from_review_sheet(workspace: str, content: str,
                               sheet: str = "review/restbehave-review.json",
                               allow_mutations: bool = False,
                               base_url: str | None = None) -> dict:
    """Generate Behave features only for rows approved in the review sheet.
    Markdown checkboxes (plus group-approval lines) are the source of truth;
    the spec hash must match the supplied document."""
    return _generate_from_review_sheet(str(approved_workspace(workspace)),
                                       content, sheet, allow_mutations, base_url)


@mcp.tool()
def generate_straightforward_features(workspace: str, content: str,
                                      base_url: str | None = None,
                                      allow_mutations: bool = False) -> dict:
    """Generate Behave features for straightforward scenarios directly.
    Positive and application/json schema scenarios declare their expected
    outcome in the specification, so no review sheet is needed; the user
    decides afterwards whether to keep the generated features.
    Mutations require allow_mutations=True and operator opt-in at runtime."""
    return _generate_straightforward(str(approved_workspace(workspace)),
                                     content, base_url, allow_mutations)


def main():
    mcp.run(transport="stdio")

if __name__ == "__main__":
    main()

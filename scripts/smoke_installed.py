"""Installed-wheel MCP and independent Behave smoke test; loopback only."""
import asyncio
import base64
import json
import hashlib
import yaml
import os
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import Thread
from time import sleep
import socket
from urllib.parse import urlsplit, parse_qs

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from openpyxl import load_workbook
from restbehave.execution import run_behave
from restbehave.reporting import render_report


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, payload=None):
        body = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def payload(self):
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

    def do_POST(self):
        if self.path == "/validate":
            body = self.payload()
            age = body.get("age")
            valid = type(age) is int and 18 <= age <= 65 and body.get("tier") in ("standard", "premium")
            self.reply(200 if valid else 400, {"valid": valid})
            return
        assert self.path == "/lifecycle"
        assert self.server.customer is None
        self.server.customer = {**self.payload(), "id": 789}
        self.reply(201, self.server.customer)

    def do_PUT(self):
        assert self.path == "/lifecycle/789" and self.server.customer is not None
        self.server.customer = {**self.payload(), "id": 789}
        self.reply(200, self.server.customer)

    def do_PATCH(self):
        assert self.path == "/lifecycle/789" and self.server.customer is not None
        self.server.customer.update(self.payload())
        self.reply(200, self.server.customer)

    def do_DELETE(self):
        assert self.path == "/lifecycle/789" and self.server.customer is not None
        self.server.customer = None
        self.reply(204)

    def do_GET(self):
        if self.path in ("/malformed", "/unsupported", "/empty", "/slow"):
            if self.path == "/empty":
                self.reply(204)
                return
            if self.path == "/slow":
                sleep(0.3)
                try:
                    self.reply(200, {"ok": True})
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            body = b'{"broken":' if self.path == "/malformed" else b"<xml/>"
            self.send_response(200)
            self.send_header("Content-Type", "application/json" if self.path == "/malformed" else "application/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        parsed = urlsplit(self.path)
        if parsed.path.startswith("/auth/"):
            mode = parsed.path.rsplit("/", 1)[1]
            secret = os.environ["SMOKE_AUTH_SECRET"]
            expected = {
                "basic": ("Authorization", "Basic " + base64.b64encode(("smoke-user:" + secret).encode()).decode()),
                "bearer": ("Authorization", "Bearer " + secret),
                "api_key": ("X-API-Key", secret),
                "custom": ("X-Custom-Auth", secret),
            }
            header, value = expected[mode]
            if self.headers.get(header) != value:
                self.reply(401, {"error": "unauthorized"})
                return
            self.reply(200, {"authenticated": True, "query": parse_qs(parsed.query),
                             "custom_header": self.headers.get("X-Smoke-Trace"),
                             "access_token": secret, "nested": {"password": secret}})
            return
        if self.path == "/lifecycle/789":
            customer = self.server.customer
            self.reply(200 if customer is not None else 404, customer or {"error": "not found"})
            return
        body = b'{"id":123}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


async def generate(root, url):
    executable = Path(sys.executable).with_name("restbehave-mcp")
    params = StdioServerParameters(command=str(executable), env=dict(os.environ))
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            expected = set("send_request get_request post_request put_request patch_request delete_request validate_status_code validate_json_value extract_response_value validate_json_schema initialize_framework create_scenario run_behave generate_report run_api_plan inspect_api_document plan_api_document run_api_dataset create_plan_feature create_catalog_feature".split())
            assert expected == set(tools), set(tools) ^ expected
            assert all(tool.description and tool.inputSchema for tool in tools.values())

            async def call(name, args):
                result = await session.call_tool(name, args)
                assert not result.isError, (name, result.content)
                if result.structuredContent is not None:
                    return result.structuredContent
                return json.loads(result.content[0].text)

            from importlib.resources import files
            templates = files("restbehave").joinpath("agent_templates")
            developer = yaml.safe_load(templates.joinpath("behave-framework-developer.agent.md").read_text().split("---", 2)[1])
            analyst = yaml.safe_load(templates.joinpath("failure-analysis.agent.md").read_text().split("---", 2)[1])
            assert developer["tools"] == ["restbehave/*"]
            analysis_tools = {"validate_status_code", "validate_json_value", "validate_json_schema", "generate_report"}
            assert set(analyst["tools"]) == {"restbehave/" + name for name in analysis_tools}
            assert analysis_tools <= set(tools)
            preview = await call("get_request", {"url": url})
            assert preview["dry_run"] is True
            response = await call("get_request", {"url": url, "dry_run": False})
            assert response["status_code"] == 200 and response["body"]["id"] == 123
            denied = await session.call_tool("get_request", {"url": "http://127.0.0.1:1", "dry_run": False})
            assert denied.isError
            origin = url.removesuffix("/customers/123")
            for path, status, fmt in (("/malformed", 200, "invalid_json"),
                                      ("/unsupported", 200, "unsupported"),
                                      ("/empty", 204, "empty")):
                result = await call("get_request", {"url": origin + path, "dry_run": False})
                assert result["status_code"] == status and result["body_format"] == fmt
                assert result["body"] is None
            timed = await call("send_request", {"method": "GET", "url": origin + "/slow",
                                               "timeout": 0.05, "dry_run": False})
            assert timed["error_type"] in ("ReadTimeout", "ConnectionError")
            denied_mutation = await session.call_tool("post_request", {
                "url": origin + "/lifecycle", "body": {"name": "blocked"}, "dry_run": False})
            assert denied_mutation.isError
            invalid_media = await session.call_tool("post_request", {
                "url": origin + "/lifecycle", "body": {"name": "blocked"},
                "headers": {"Content-Type": "application/xml"}, "dry_run": False, "allow_mutations": True})
            assert invalid_media.isError
            missing_env = await call("send_request", {"method": "GET", "url": origin + "/auth/bearer",
                "auth_type": "bearer", "secret_env": "SMOKE_NONEXISTENT_CREDENTIAL", "dry_run": False})
            assert missing_env["error_type"] == "KeyError"
            # A bound but non-listening socket reserves the port without accepting connections.
            with socket.socket() as unavailable:
                unavailable.bind(("127.0.0.1", 0))
                dead_origin = f"http://127.0.0.1:{unavailable.getsockname()[1]}"
                dead_params = StdioServerParameters(command=str(executable),
                    env={**os.environ, "RESTBEHAVE_ALLOWED_ORIGINS": dead_origin})
                async with stdio_client(dead_params) as (dead_reader, dead_writer):
                    async with ClientSession(dead_reader, dead_writer) as dead_session:
                        await dead_session.initialize()
                        failure = await dead_session.call_tool("send_request", {
                            "method": "GET", "url": dead_origin, "timeout": 1, "dry_run": False})
                        assert not failure.isError
                        result = failure.structuredContent or json.loads(failure.content[0].text)
                        assert result["error_type"] == "ConnectionError"
            print("Malformed JSON, unsupported media, empty body, timeout, connection failure and security guards verified.")
            await call("initialize_framework", {"workspace": str(root)})
            from importlib.metadata import version
            manifest = root / "requirements.txt"
            assert f"restbehave-mcp=={version('restbehave-mcp')}" in manifest.read_text()
            assert "behave>=1.2.6,<2" in manifest.read_text()
            subprocess.run([sys.executable, "-m", "pip", "install", "--no-index", "-r", str(manifest)], check=True)
            await call("create_scenario", {
                "workspace": str(root), "filename": "smoke.feature",
                "feature": "Loopback API", "scenario": "Read customer",
                "method": "GET", "url": url, "status": 200,
                "assertions": {"/id": 123},
            })

            # Explicit reviewed fixture representing a custom natural-language request:
            # GET the customer endpoint, expect HTTP 200 and integer id 123.
            # No specification or LLM is used in this deterministic integration test.
            custom_steps = [{"name": "read", "method": "GET", "url": url,
                             "expected_status": 200, "assertions": {"/id": 123}}]
            preview = await call("run_api_plan", {"steps": custom_steps})
            assert preview["dry_run"] is True
            await call("create_plan_feature", {"workspace": str(root), "name": "CustomRequirement",
                                              "steps": custom_steps})
            custom = root / "features/CustomRequirement.feature"
            assert "When I execute the API GET request" in custom.read_text()
            assert not (root / "features/plans").exists()
            preview = await call("run_behave", {"workspace": str(root)})
            assert preview["passed"] and not preview["results_complete"] and preview["results"] == []
            live = await call("run_behave", {"workspace": str(root), "dry_run": False})
            assert live["passed"] and live["results_complete"]
            assert any(row["name"] == "Execute CustomRequirement" and row["status"] == "passed" for row in live["results"])
            original = custom.read_text()
            custom.write_text(original.replace('["/id", 123]', '["/id", 999]'))
            try:
                failure = await call("run_behave", {"workspace": str(root), "dry_run": False})
                assert not failure["passed"] and failure["results_complete"]
                assert any(row["name"] == "Execute CustomRequirement" and row["status"] == "failed" for row in failure["results"])
                status = await call("validate_status_code", {"actual": 200, "expected": 200})
                mismatch = await call("validate_json_value", {"body": {"id": 123}, "pointer": "/id", "expected": 999})
                assert status["passed"] and not mismatch["passed"]
                invalid_schema = await session.call_tool("validate_json_schema", {"body": {"id": 123},
                    "schema": {"type": "object", "properties": {"id": {"type": "string"}}}})
                assert invalid_schema.isError
                # Report tool returns a string, wrapped by MCP structured output.
                report_result = await session.call_tool("generate_report", {"results": failure["results"], "format": "json"})
                assert not report_result.isError
                report_value = report_result.structuredContent
                if isinstance(report_value, dict):
                    report_value = report_value["result"]
                if report_value is None:
                    report_value = report_result.content[0].text
                report = json.loads(report_value)
                assert report["failed"] == 1 and report["passed"] == 1
            finally:
                custom.write_text(original)
            print("Custom reviewed requirement and both agent tool workflows verified; deliberate assertion failure diagnosed with validation tools.")

            schema = {"type": "object", "required": ["id"],
                      "properties": {"id": {"type": "integer"}}}
            parameter = {"name": "limit", "in": "query", "required": False}
            path = "/customers/123"
            specs = {
                "OpenAPI": json.dumps({
                    "openapi": "3.0.3", "info": {"title": "Smoke", "version": "1"},
                    "servers": [{"url": url.removesuffix(path)}],
                    "paths": {path: {"get": {"operationId": "readCustomer",
                        "parameters": [{**parameter, "schema": {"type": "integer", "minimum": 1, "maximum": 10}}],
                        "responses": {"200": {"description": "OK", "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Customer"}}}},
                            "400": {"description": "Invalid"}}}}},
                    "components": {"schemas": {"Customer": schema}},
                }),
                "Swagger": yaml.safe_dump({
                    "swagger": "2.0", "info": {"title": "Smoke", "version": "1"},
                    "host": url.split("/")[2], "schemes": ["http"], "basePath": "/",
                    "produces": ["application/json"],
                    "paths": {path: {"get": {"operationId": "readCustomer",
                        "parameters": [{**parameter, "type": "integer", "minimum": 1, "maximum": 10}],
                        "responses": {"200": {"description": "OK", "schema": {"$ref": "#/definitions/Customer"}},
                                      "400": {"description": "Invalid"}}}}},
                    "definitions": {"Customer": schema},
                }),
            }
            for label, content in specs.items():
                inventory = await call("inspect_api_document", {"content": content})
                assert not inventory["issues"] and len(inventory["operations"]) == 1, inventory
                catalog = await call("plan_api_document", {"content": content})
                assert catalog["operation_count"] == 1 and not catalog["executable"]
                scenarios = catalog["scenarios"]
                assert {"positive", "status", "schema", "optional", "type", "boundary"} <= {x["category"] for x in scenarios}
                assert all(x["expected_status"] is None for x in scenarios if x["category"] == "boundary")
                selected = next(x for x in scenarios if x["category"] == "schema" and x["expected_status"] == 200)
                assert selected["change"]["schema"] == schema
                name = label + "_schema"
                args = {"workspace": str(root), "content": content, "scenario_id": selected["id"],
                        "name": name, "steps": [{"name": "read", "method": "GET", "url": url,
                            "expected_status": 200, "assertions": {"/id": 123}, "response_schema": schema}]}
                await call("create_catalog_feature", args)
                feature = (root / "features" / (name + ".feature")).read_text()
                assert not (root / "features/plans").exists()
                assert "When I execute the API GET request" in feature
                assert "Then the API response status should be 200" in feature
                assert "And the API response schema is " in feature
                assert selected["id"] in feature
                assert hashlib.sha256(content.encode()).hexdigest() in feature
                print(f"{label}: {len(scenarios)} catalog scenarios; reviewed schema feature generated")

            base = url.removesuffix("/customers/123") + "/lifecycle"
            target = base + "/${customer_id}"
            steps = [
                {"name": "create", "method": "POST", "url": base, "body": {"name": "Rahul", "age": 30}, "expected_status": 201, "extract": {"customer_id": "/id"}},
                {"name": "read", "method": "GET", "url": target, "expected_status": 200, "assertions": {"/name": "Rahul", "/age": 30}},
                {"name": "replace", "method": "PUT", "url": target, "body": {"name": "Ketan", "age": 31}, "expected_status": 200, "assertions": {"/name": "Ketan"}},
                {"name": "modify", "method": "PATCH", "url": target, "body": {"age": 32}, "expected_status": 200, "assertions": {"/age": 32}},
                {"name": "verify", "method": "GET", "url": target, "expected_status": 200, "assertions": {"/name": "Ketan", "/age": 32}},
                {"name": "delete", "method": "DELETE", "url": target, "expected_status": 204},
                {"name": "missing", "method": "GET", "url": target, "expected_status": 404, "assertions": {"/error": "not found"}},
            ]
            await call("create_plan_feature", {"workspace": str(root), "name": "CustomerLifecycle", "steps": steps, "allow_mutations": True})
            feature = (root / "features/CustomerLifecycle.feature").read_text()
            assert not (root / "features/plans").exists()
            for method in ("POST", "GET", "PUT", "PATCH", "DELETE"):
                assert f"When I execute the API {method} request" in feature
            assert "I capture API response value" in feature

            auth_base = url.removesuffix("/customers/123") + "/auth/"
            auth_steps = []
            for mode in ("basic", "bearer", "api_key", "custom"):
                auth = {"auth_type": mode, "secret_env": "SMOKE_AUTH_SECRET"}
                if mode == "basic":
                    auth["username_env"] = "SMOKE_AUTH_USER"
                if mode in ("api_key", "custom"):
                    auth["auth_header"] = "X-API-Key" if mode == "api_key" else "X-Custom-Auth"
                endpoint = auth_base + mode
                query = {"search": "a b&c", "limit": 2}
                result = await call("send_request", {"method": "GET", "url": endpoint,
                    **auth, "params": query, "headers": {"X-Smoke-Trace": "trace-123"}, "dry_run": False})
                assert result["status_code"] == 200
                assert result["body"]["authenticated"] is True
                assert result["body"]["query"] == {"search": ["a b&c"], "limit": ["2"]}
                assert result["body"]["custom_header"] == "trace-123"
                assert result["body"]["access_token"] == "[REDACTED]"
                assert result["body"]["nested"]["password"] == "[REDACTED]"
                assert os.environ["SMOKE_AUTH_SECRET"] not in json.dumps(result)
                invalid = {**auth, "secret_env": "SMOKE_AUTH_INVALID"}
                rejected = await call("send_request", {"method": "GET", "url": endpoint,
                    **invalid, "dry_run": False})
                assert rejected["status_code"] == 401
                missing = await call("get_request", {"url": endpoint, "dry_run": False})
                assert missing["status_code"] == 401
                auth_steps.extend([
                    {"name": mode + "_valid", "method": "GET", "url": endpoint, **auth,
                     "params": query, "expected_status": 200,
                     "assertions": {"/authenticated": True, "/query/search/0": "a b&c", "/query/limit/0": "2"}},
                    {"name": mode + "_invalid", "method": "GET", "url": endpoint, **invalid,
                     "expected_status": 401, "assertions": {"/error": "unauthorized"}},
                    {"name": mode + "_missing", "method": "GET", "url": endpoint,
                     "expected_status": 401},
                ])
            await call("create_plan_feature", {"workspace": str(root), "name": "Authentication", "steps": auth_steps})
            feature = (root / "features/Authentication.feature").read_text()
            assert "SMOKE_AUTH_SECRET" in feature
            assert os.environ["SMOKE_AUTH_SECRET"] not in feature
            assert os.environ["SMOKE_AUTH_INVALID"] not in feature
            assert not (root / "features/plans").exists()
            print("Direct MCP authentication, custom headers, query encoding, 401 and sensitive-key redaction verified.")

            endpoint = url.removesuffix("/customers/123") + "/validate"
            fixtures = [
                ("minimum", {"age": 18, "tier": "standard"}, 200),
                ("maximum", {"age": 65, "tier": "premium"}, 200),
                ("below", {"age": 17, "tier": "standard"}, 400),
                ("above", {"age": 66, "tier": "standard"}, 400),
                ("missing", {"tier": "standard"}, 400),
                ("wrong_type", {"age": "18", "tier": "standard"}, 400),
                ("bad_enum", {"age": 30, "tier": "unknown"}, 400),
                ("normal", {"age": 30, "tier": "standard"}, 200),
            ]
            steps = [{"name": "validate", "method": "POST", "url": endpoint,
                      "body": "${payload}", "expected_status": 200,
                      "assertions": {"/valid": "${valid}"}}]
            cases = [{"name": name, "variables": {"payload": body, "valid": status == 200},
                      "statuses": [status]} for name, body, status in fixtures]
            await call("create_plan_feature", {"workspace": str(root), "name": "BoundaryDataset",
                       "steps": steps, "cases": cases, "allow_mutations": True})
            feature = (root / "features/BoundaryDataset.feature").read_text()
            assert "Scenario Outline:" in feature and "Examples:" in feature
            assert not (root / "features/plans").exists()
            dataset = [{"name": name, "variables": {"payload": body, "valid": True}}
                       for name, body, status in fixtures]
            args = {"steps": steps, "cases": dataset, "allow_mutations": True}
            preview = await call("run_api_dataset", args)
            assert preview["planned_cases"] == 8 and preview["planned_steps"] == 8
            result = await call("run_api_dataset", {**args, "dry_run": False})
            assert not result["passed"]
            assert {row["name"]: row["status"] for row in result["results"]} == {
                name + " / validate": "passed" if status == 200 else "failed"
                for name, body, status in fixtures}
            print("Dataset execution and independent mixed outcomes verified.")


def smoke_installer():
    from importlib.resources import files
    executable = Path(sys.executable).with_name("restbehave-install")
    names = ("behave-framework-developer.agent.md", "failure-analysis.agent.md")
    resources = files("restbehave").joinpath("agent_templates")

    def run(root, *args, success=True):
        result = subprocess.run([str(executable), "--workspace", str(root), *args],
                                capture_output=True, text=True, timeout=20)
        assert (result.returncode == 0) == success, result.stderr
        return result.stdout

    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        fresh = base / "fresh"
        fresh.mkdir()
        assert "Preview" in run(fresh)
        assert not list(fresh.iterdir())
        run(fresh, "--apply")
        config = fresh / ".vscode/mcp.json"
        expected = {"type": "stdio", "command": "uvx",
                    "args": ["restbehave-mcp@latest"],
                    "env": {"RESTBEHAVE_WORKSPACE": "${workspaceFolder}"}}
        assert json.loads(config.read_text()) == {"servers": {"restbehave": expected}}
        agents = fresh / ".github/agents"
        assert {p.name for p in agents.iterdir()} == set(names)
        for name in names:
            assert (agents / name).read_bytes() == resources.joinpath(name).read_bytes()
        snapshot = {p: (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in (config, *(agents / name for name in names))}
        assert "no changes" in run(fresh, "--apply")
        assert all((p.read_bytes(), p.stat().st_mtime_ns) == value for p, value in snapshot.items())

        existing = base / "existing"
        existing_config = existing / ".vscode/mcp.json"
        existing_config.parent.mkdir(parents=True)
        original = {"servers": {"other": {"type": "stdio", "command": "example"}},
                    "inputs": [{"id": "fixture", "type": "promptString", "description": "Fixture"}]}
        existing_config.write_text(json.dumps(original))
        original_bytes = existing_config.read_bytes()
        existing_agents = existing / ".github/agents"
        existing_agents.mkdir(parents=True)
        custom = existing_agents / names[0]
        custom.write_text("# Customized agent")
        unrelated = existing_agents / "unrelated.agent.md"
        unrelated.write_text("# Unrelated agent")
        run(existing, "--apply")
        assert json.loads(existing_config.read_text()) == {
            **original, "servers": {**original["servers"], "restbehave": expected}}
        backup = existing_config.with_name("mcp.json.restbehave.bak")
        assert backup.read_bytes() == original_bytes
        assert custom.read_text() == "# Customized agent"
        assert unrelated.read_text() == "# Unrelated agent"
        assert (existing_agents / names[1]).read_bytes() == resources.joinpath(names[1]).read_bytes()
        # Simulate a previously installed, pinned and customized workspace.
        customized = json.loads(existing_config.read_text())
        customized["servers"]["restbehave"]["args"] = ["restbehave-mcp@0.1.0"]
        customized["servers"]["restbehave"]["env"]["RESTBEHAVE_ALLOWED_ORIGINS"] = "http://127.0.0.1:12345"
        existing_config.write_text(json.dumps(customized))
        before = existing_config.read_bytes()
        (existing_agents / names[1]).unlink()
        run(existing, "--apply")
        assert existing_config.read_bytes() == before
        assert backup.read_bytes() == original_bytes
        assert custom.read_text() == "# Customized agent"
        assert (existing_agents / names[1]).read_bytes() == resources.joinpath(names[1]).read_bytes()
        assert "no changes" in run(existing, "--apply")

        invalid = base / "invalid"
        bad = invalid / ".vscode/mcp.json"
        bad.parent.mkdir(parents=True)
        bad.write_text("{broken")
        run(invalid, "--apply", success=False)
        assert bad.read_text() == "{broken" and not (invalid / ".github").exists()
        linked = base / "linked"
        linked.mkdir()
        (linked / ".vscode").symlink_to(existing_config.parent, target_is_directory=True)
        run(linked, "--apply", success=False)
        assert existing_config.read_bytes() == before
        print("Installed CLI preview, fresh installation, both agents, config merge/backup, idempotence, customized workspace repair and unsafe path refusal verified.")


def main():
    smoke_installer()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.customer = None
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            origin = f"http://127.0.0.1:{server.server_port}"
            os.environ.update(RESTBEHAVE_WORKSPACE=str(root),
                              RESTBEHAVE_ALLOWED_ORIGINS=origin,
                              RESTBEHAVE_ALLOW_MUTATIONS="1",
                              SMOKE_AUTH_USER="smoke-user",
                              SMOKE_AUTH_SECRET="fixture-secret-" + os.urandom(16).hex(),
                              SMOKE_AUTH_INVALID="invalid-" + os.urandom(16).hex())
            os.environ.pop("SMOKE_NONEXISTENT_CREDENTIAL", None)
            asyncio.run(asyncio.wait_for(generate(root, origin + "/customers/123"), 60))
            # MCP session is closed; Behave runs independently.
            outcome = run_behave(str(root))
            assert outcome["passed"] and outcome["results_complete"], outcome
            assert {row["name"]: row["status"] for row in outcome["results"] if not row["name"].startswith("Execute BoundaryDataset ")} == {"Read customer": "passed", "Execute OpenAPI_schema": "passed", "Execute Swagger_schema": "passed", "Execute CustomerLifecycle": "passed", "Execute Authentication": "passed", "Execute CustomRequirement": "passed"}
            outline_rows = [row for row in outcome["results"] if row["name"].startswith("Execute BoundaryDataset ")]
            assert len(outline_rows) == 8 and all(row["status"] == "passed" for row in outline_rows)
            feature = root / "features/smoke.feature"
            feature.write_text(feature.read_text().replace("equal 123", "equal 999"))
            failed = run_behave(str(root))
            assert not failed["passed"] and failed["exit_code"] != 0 and failed["results_complete"], failed
            assert {row["name"]: row["status"] for row in failed["results"] if not row["name"].startswith("Execute BoundaryDataset ")} == {"Read customer": "failed", "Execute OpenAPI_schema": "passed", "Execute Swagger_schema": "passed", "Execute CustomerLifecycle": "passed", "Execute Authentication": "passed", "Execute CustomRequirement": "passed"}
            assert len([row for row in failed["results"] if row["name"].startswith("Execute BoundaryDataset ") and row["status"] == "passed"]) == 8
            print("Standalone Behave outline: eight positive, negative and boundary examples verified.")
            print("Standalone Behave authentication and query parameter scenarios verified.")
            assert server.customer is None
            print("Customer lifecycle POST/GET/PUT/PATCH/GET/DELETE/GET-404 verified via standalone Behave.")
            rows = outcome["results"] + failed["results"]
            report = json.loads(render_report(rows, "json"))
            assert report["passed"] == 27 and report["failed"] == 1
            html = render_report(rows, "html")
            assert "Passed: 27" in html and "Failed: 1" in html
            workbook = load_workbook(BytesIO(base64.b64decode(render_report(rows, "xlsx"))))
            assert list(workbook["Results"].values)[1:] == [(row["name"], row["status"]) for row in rows]
            workbook.close()
            print("MCP handshake, tool discovery, loopback GET, generated Behave pass/fail and reports verified.")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


if __name__ == "__main__":
    main()

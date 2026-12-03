"""Credential boundaries for the workflows that run the course pipeline.

Install test/requirements.txt before running these tests. GitHub's private
approval classifier is verified with real workflow runs, not simulated here.
"""

import os
from pathlib import Path
import re
import unittest
from unittest.mock import patch

import yaml

from src.runtime.config import MODEL_PROVIDERS, resolve_model_providers


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ("check.yml", "single_run.yml")
SECRET_REFERENCE = re.compile(r"\$\{\{\s*secrets\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def pipeline_step(filename):
    workflow = yaml.load(
        (ROOT / ".github" / "workflows" / filename).read_text(),
        Loader=yaml.BaseLoader,
    )
    return next(
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == "Run"
    )


class WorkflowCredentialTests(unittest.TestCase):
    def test_configured_provider_variables_have_explicit_bindings(self):
        for filename in WORKFLOWS:
            env = pipeline_step(filename)["env"]
            for provider in MODEL_PROVIDERS:
                for field in ("api_key_env", "base_url_env"):
                    name = provider.get(field)
                    if not name:
                        continue
                    with self.subTest(workflow=filename, variable=name):
                        match = SECRET_REFERENCE.fullmatch(env.get(name, ""))
                        self.assertIsNotNone(match, f"Explicit secret binding missing: {name}")
                        self.assertEqual(match.group(1), name.upper())

    def test_workflows_never_collect_the_complete_secrets_context(self):
        for path in (ROOT / ".github" / "workflows").glob("*.yml"):
            with self.subTest(workflow=path.name):
                content = path.read_text()
                self.assertIsNone(
                    re.search(r"(?i)tojson\s*\(\s*secrets\s*\)", content),
                    f"{path.name} must not serialize every repository secret",
                )
                self.assertFalse("SECRETS_CONTEXT" in content, path.name)
        for filename in WORKFLOWS:
            with self.subTest(workflow=filename):
                self.assertNotRegex(pipeline_step(filename)["run"], r"\beval\b")

    def test_deepseek_binding_preserves_literal_values_and_optional_defaults(self):
        key = "synthetic-'quoted'-$(not-a-command)-`literal`"
        for filename in WORKFLOWS:
            for custom_url in ("", "https://provider.example.test/v1"):
                secrets = {
                    "DEEPSEEK_API_KEY": key,
                    "DEEPSEEK_BASE_URL": custom_url,
                    "UNRELATED_SECRET": "must-not-be-injected",
                }
                # Resolve the actual named bindings, just as Actions supplies
                # them to the process. No real credential or network is used.
                env = {}
                for name, expression in pipeline_step(filename)["env"].items():
                    match = SECRET_REFERENCE.fullmatch(expression)
                    if match:
                        env[name] = secrets.get(match.group(1), "")
                with self.subTest(workflow=filename, custom_url=bool(custom_url)):
                    self.assertNotIn("UNRELATED_SECRET", env)
                    with patch.dict(os.environ, env, clear=True):
                        providers = resolve_model_providers()
                    self.assertEqual(len(providers), 1)
                    self.assertEqual(providers[0]["name"], "deepseek")
                    self.assertEqual(providers[0]["api_key"], key)
                    self.assertEqual(
                        providers[0]["base_url"],
                        custom_url or "https://api.deepseek.com/v1",
                    )


if __name__ == "__main__":
    unittest.main()

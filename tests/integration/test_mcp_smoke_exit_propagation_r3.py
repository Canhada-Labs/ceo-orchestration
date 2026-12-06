"""Regression coverage for the MCP smoke workflow's retry and exit handling."""

import os
import re
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[2]
_HOOKS_PATH = str(_REPO_ROOT / ".claude" / "hooks")
if _HOOKS_PATH not in sys.path:
    sys.path.insert(0, _HOOKS_PATH)
_SCRIPTS_TESTS_PATH = str(_REPO_ROOT / ".claude" / "scripts" / "tests")
if _SCRIPTS_TESTS_PATH not in sys.path:
    sys.path.insert(0, _SCRIPTS_TESTS_PATH)

from _lib.testing import TestEnvContext  # noqa: E402
from _subprocess_helpers import run_in_process_group  # noqa: E402


_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "mcp-smoke.yml"
_FIRST_ATTEMPT = re.compile(r"^(?P<indent> *)# First attempt\.(?:[ \t].*)?$", re.MULTILINE)
_AUDIT_STEP = re.compile(r"^ *- name:[ \t]+Audit-log\b", re.MULTILINE)

_MOCK_SMOKE = """\
smoke_codes=("$@")
smoke_calls=0
run_smoke() {
    smoke_calls=$((smoke_calls + 1))
    printf '%s\\n' "$smoke_calls" >> "$MCP_SMOKE_CALLS_FILE"
    return "${smoke_codes[smoke_calls - 1]:-99}"
}
"""


class TestMcpSmokeExitPropagationR3(TestEnvContext):
    def _workflow_retry_block(self) -> str:
        workflow = _WORKFLOW.read_text(encoding="utf-8")
        first = _FIRST_ATTEMPT.search(workflow)
        if first is None:
            self.fail("Missing '# First attempt.' marker in mcp-smoke.yml")
        audit = _AUDIT_STEP.search(workflow, first.end())
        if audit is None:
            self.fail("Missing Audit-log step after the smoke retry block")

        candidate = workflow[first.start():audit.start()]
        indent = re.escape(first.group("indent"))
        closing_lines = list(re.finditer(rf"^{indent}fi[ \t]*(?:#.*)?$", candidate, re.MULTILINE))
        if not closing_lines:
            self.fail("Missing closing 'fi' before the Audit-log step")
        return textwrap.dedent(candidate[:closing_lines[-1].end()])

    def _assert_shell_result(
        self, block: str, codes: list[int], expected_exit: int, expected_calls: int
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls_file = Path(tmp) / "calls"
            calls_file.touch()
            env = {
                **os.environ,
                "BASH_ENV": "",
                "MCP_SMOKE_RETRY_SLEEP": "0",
                "MCP_SMOKE_CALLS_FILE": str(calls_file),
            }
            result = run_in_process_group(
                [
                    "bash", "-euo", "pipefail", "-c", f"{_MOCK_SMOKE}\n{block}\n",
                    "mcp-smoke-test", *map(str, codes),
                ],
                env=env,
                timeout=15,
            )
            calls = calls_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            (result.returncode, len(calls)),
            (expected_exit, expected_calls),
            f"run_smoke statuses: {codes}; call log: {calls}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )

    def test_workflow_retry_and_exit_propagation(self) -> None:
        block = self._workflow_retry_block()
        for codes, expected_exit, expected_calls in (
            ([0], 0, 1),
            ([1], 1, 1),
            ([2], 2, 1),
            ([75, 0], 0, 2),
            ([75, 75], 75, 2),
            ([75, 1], 1, 2),
        ):
            with self.subTest(codes=codes):
                self._assert_shell_result(block, codes, expected_exit, expected_calls)

    def test_old_if_pattern_masks_exit_one_as_success(self) -> None:
        buggy_block = """\
if run_smoke; then
    echo 'Smoke pass on first attempt.'
    exit 0
fi
rc=$?
exit "$rc"
"""
        self._assert_shell_result(buggy_block, [1], expected_exit=0, expected_calls=1)


if __name__ == "__main__":
    unittest.main()
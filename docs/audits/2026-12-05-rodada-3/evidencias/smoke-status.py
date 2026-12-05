"""Validação local dos códigos do passo de integração, com quatro resultados sintéticos."""
import json
from pathlib import Path
import subprocess
import sys
import textwrap

workflow = (Path(sys.argv[1]) / ".github/workflows/mcp-smoke.yml").read_text()
control = textwrap.dedent(workflow.split("          # First attempt.\n", 1)[1].split("\n      - name: Audit-log integrity check", 1)[0])
results = []
for status in (0, 1, 2, 75):
    stub = f"set -euo pipefail\nrun_smoke() {{ echo invoked; return {status}; }}\n"
    run = subprocess.run(["bash"], input=stub + control, text=True, capture_output=True)
    results.append({"input": status, "exit": run.returncode, "invocations": run.stdout.count("invoked")})
print(json.dumps(results, indent=2))

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from harness.app import HTML


def test_ticket_log_ui_selection_replay_and_stale_requests(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for browser interaction tests")
    script = HTML.split("<script>", 1)[1].split("</script>", 1)[0]
    script = script.split("// ── Init", 1)[0]
    path = tmp_path / "dashboard.js"
    path.write_text(script)
    result = subprocess.run(
        [node, "--test", str(Path(__file__).with_name("run_log_ui.test.cjs"))],
        env={**os.environ, "OVERTIME_LOG_UI_SCRIPT": str(path)},
        text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr

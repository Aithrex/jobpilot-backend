"""Exercise the actual web publisher with a local deploy/web remote."""
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest


@pytest.mark.skipif(not shutil.which("rsync") or os.name != "posix", reason="Linux publisher")
def test_active_assets_survive_cleanup_and_missing_files_are_repaired(tmp_path):
    remote, checkout, web, state = [tmp_path / name for name in ("remote", "checkout", "web", "state")]
    remote.mkdir()
    web.mkdir()

    def git(*args, cwd=remote):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    def commit():
        git("add", "-A")
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "build")

    git("init", "-b", "deploy/web")
    assets = remote / "assets" / "v2"
    assets.mkdir(parents=True)
    (assets / "shared.js").write_text("export default 1")
    (assets / "retiring.js").write_text("export default 2")
    (remote / "index.html").write_text("first")
    commit()
    git("clone", "-q", str(remote), str(checkout))
    source = Path(__file__).resolve().parents[1] / "infra/compose/pull-web.sh"
    script = source.read_text().replace("/opt/jobpilot/web-src", str(checkout))
    script = script.replace("/srv/jobpilot/web", str(web)).replace("/var/lib/jobpilot/web-sha", str(state))

    def publish():
        subprocess.run(["bash", "-eu", "-c", script], cwd=tmp_path, check=True, capture_output=True)

    publish()
    old = time.time() - 40 * 86400
    live = web / "assets" / "v2"
    expired = live / "expired.js"
    expired.write_text("obsolete")
    for path in [*live.iterdir(), *(checkout / "assets" / "v2").iterdir()]:
        os.utime(path, (old, old))

    (assets / "retiring.js").unlink()
    (remote / "index.html").write_text("second")
    commit()
    publish()
    assert (web / "index.html").read_text() == "second"
    assert (live / "shared.js").is_file()
    assert (live / "retiring.js").is_file()  # previously open tab
    assert not expired.exists()

    (live / "shared.js").unlink()
    publish()  # unchanged SHA
    assert (live / "shared.js").read_text() == "export default 1"

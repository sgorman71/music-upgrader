"""Check the active single-image build inputs."""
from pathlib import Path
import re
ROOT = Path(__file__).resolve().parents[1]
def main():
    dockerfile = (ROOT / "Dockerfile").read_text()
    bases = re.findall(r"^FROM (\S+)", dockerfile, re.M)
    assert bases == ["python:3.15.3-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a"]
    assert "ffmpeg=7:7.1.6-0+deb13u1" in dockerfile
    assert "--require-hashes" in dockerfile
    discovery = (ROOT / "Dockerfile.v2").read_text()
    assert re.findall(r"^FROM (\S+)", discovery, re.M) == bases
    assert "--require-hashes" in discovery and "ffmpeg" not in discovery
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert re.findall(r"^\s*image:\s*(\S+)", ci, re.M) == bases
    assert "packages: write" not in ci and "build-push-action" not in ci
    assert "persist-credentials: false" in ci
    print("Single-image build pins passed")
if __name__ == "__main__": main()

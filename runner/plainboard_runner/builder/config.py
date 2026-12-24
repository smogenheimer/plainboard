import os
from pathlib import Path

ROOT = Path(os.environ.get("PLAINBOARD_BUILDER_ROOT", "/var/lib/plainboard-builder"))
TOKEN = os.environ.get("PLAINBOARD_BUILDER_TOKEN", "").strip()
DOCKER_SOCKET = os.environ.get("PLAINBOARD_DOCKER_SOCKET", "/var/run/docker.sock")
CONNECT_PATH = "/api/build-servers/connect"

BUILD_UID = 1000  # "agent" in PlainBoard's image; builds are never root
HOME = "/home/agent"
AS_ROOT = os.geteuid() == 0  # it is in its container; tests run it as somebody

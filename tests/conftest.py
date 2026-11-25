import os
import re
from pathlib import Path

# Load .env variables so test sessions match the active release configuration
env_file = Path(__file__).resolve().parent.parent / ".env"
if env_file.is_file():
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        # Strip a trailing inline comment the same way run.py does; .env keeps
        # `DSO_PLAYER_LEVEL_CAP=55   # ...` on one line.
        os.environ.setdefault(k.strip(), re.split(r"\s+#", v, maxsplit=1)[0].strip())

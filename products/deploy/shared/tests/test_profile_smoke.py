"""The container smoke must check every directed session crossing and reject setup placeholders."""
import importlib.util
from pathlib import Path

import pytest


def smoke_module():
    spec = importlib.util.spec_from_file_location("profile_smoke", Path(__file__).with_name("profile-smoke.py"))
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


@pytest.mark.parametrize("broken", [None, "accepted_crossing", "placeholder"])
def test_twenty_real_sessions_check_all_crossings(broken):
    seen = set()

    class Client:
        container = "synthetic-smoke"

        def initialize(self, token):
            return 200, ("woow-mcp-setup-" if broken == "placeholder" else "session-") + token

        def request(self, path, payload, *, headers):
            target = int(path.removeprefix("/private_").removesuffix("/mcp"))
            owner = int(headers["Mcp-Session-Id"].removeprefix("session-"))
            assert owner != target
            assert (owner, target) not in seen
            seen.add((owner, target))
            return (200 if broken == "accepted_crossing" and (owner, target) == (19, 18) else 404), {}, b""

    entries = [{"id": str(i), "token": str(i)} for i in range(20)]
    if broken:
        with pytest.raises(AssertionError):
            smoke_module().session_matrix(Client(), entries)
    else:
        smoke_module().session_matrix(Client(), entries)
        assert seen == {(i, j) for i in range(20) for j in range(20) if i != j}

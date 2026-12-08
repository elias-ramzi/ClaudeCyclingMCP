"""Suite-wide safety net for the one rule a test must never break.

Every test that touches the database points `CLAUDE_CYCLING_DB` at a `tmp_path`
of its own. This fixture is the floor under the ones that forget: it points the
whole session at a scratch path before any test runs, so a test with no
database fixture of its own — or a stdio server it spawns, which inherits
`os.environ` — resolves a throwaway file rather than the author's real
`~/.claude-cycling/coach.db`. A test's own `monkeypatch.setenv` still wins, and
`monkeypatch.delenv` (the default-location test) still sees the real default.
"""

from __future__ import annotations

import pytest

from cycling_mcp.store import ENV_DB_PATH


@pytest.fixture(scope="session", autouse=True)
def _never_the_real_database(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(ENV_DB_PATH, str(tmp_path_factory.mktemp("session-db") / "coach.db"))
        yield

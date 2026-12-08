"""Retire only the configured workspace grants before rolling back the gateway."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from remote_mcp_server.simdorei_mcp.workspace_policy import WorkspaceAccess


def retire_workspace_grants(database: Path, policy: WorkspaceAccess) -> int:
    """Run with the gateway stopped against its existing SQLite database."""
    if policy.enabled or not policy.clients:
        raise ValueError(
            "Keep workspace client IDs configured and disable the feature before retirement."
        )
    if not database.is_file():
        raise ValueError("Expected the existing OAuth database.")
    with (
        closing(
            sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True)
        ) as db,
        db,
    ):
        db.execute("BEGIN IMMEDIATE")
        known = policy.legacy_client_ids.union(policy.clients)
        issued = db.execute("SELECT DISTINCT client_id FROM oauth_tokens")
        if any(client_id not in known for (client_id,) in issued):
            raise ValueError(
                "Unclassified OAuth grants exist. Classify their client IDs before downgrade."
            )
        for client_id in policy.clients:
            db.execute(
                "DELETE FROM oauth_refresh_history WHERE family_id IN "
                "(SELECT family_id FROM oauth_tokens WHERE client_id=?)",
                (client_id,),
            )
            db.execute("DELETE FROM oauth_tokens WHERE client_id=?", (client_id,))
            db.execute("DELETE FROM oauth_clients WHERE client_id=?", (client_id,))
    return len(policy.clients)


def main() -> None:
    policy = WorkspaceAccess.model_validate_json(
        os.environ["SIMDOREI_MCP_WORKSPACE_ACCESS"]
    )
    database = Path(
        os.environ.get("SIMDOREI_MCP_OAUTH_DATABASE_PATH", "/data/oauth.sqlite3")
    )
    count = retire_workspace_grants(database, policy)
    print(
        f"Retired workspace registrations and grants for {count} configured client(s)."
    )


if __name__ == "__main__":
    main()

"""Shared operation-time identity and legacy standalone attribution."""

from services.owner_context import current_owner_id, current_tenant_id

LEGACY_OWNER = "default"
LEGACY_TENANT = "default"


def store_identity() -> tuple[str, str]:
    return current_owner_id(), current_tenant_id()


def belongs_to_current_identity(doc: dict) -> bool:
    owner, tenant = store_identity()
    return (
        doc.get("ownerId", LEGACY_OWNER) == owner and doc.get("tenantId", LEGACY_TENANT) == tenant
    )


def migrate_catalog_table(conn, table: str, schema: str) -> None:
    """Rebuild a legacy single-key catalog atomically, preserving all columns."""
    columns = conn.execute(f"PRAGMA table_info({table})").fetchall()
    if {row[1] for row in columns if row[5]} == {"owner_id", "tenant_id", "key"}:
        return
    names = [row[1] for row in columns]
    start = schema.index(f"CREATE TABLE IF NOT EXISTS {table} (")
    end = schema.index(";", start)
    create_sql = schema[start:end].replace("IF NOT EXISTS ", "")
    conn.execute(f"ALTER TABLE {table} RENAME TO {table}_unowned")
    conn.execute(create_sql)
    column_list = ", ".join(names)
    conn.execute(
        f"INSERT INTO {table} ({column_list}, owner_id, tenant_id) "
        f"SELECT {column_list}, ?, ? FROM {table}_unowned",
        (LEGACY_OWNER, LEGACY_TENANT),
    )
    conn.execute(f"DROP TABLE {table}_unowned")


COSMOS_TENANT_FILTER = (
    "(c.tenantId = @tenant OR (@tenant = 'default' AND NOT IS_DEFINED(c.tenantId)))"
)


def tenant_parameter() -> dict:
    return {"name": "@tenant", "value": current_tenant_id()}

"""Immutable evidence, separate from the inbox, in SQLite or the existing Cosmos partition."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from core.persistence_policy import require_cosmos_store, select_backend

MAX_EVIDENCE_BYTES = 24_000_000
CHUNK_BYTES = 220_000


def encode(document):
    payload = json.dumps(document, ensure_ascii=True, allow_nan=False)
    if len(payload.encode("utf-8")) > MAX_EVIDENCE_BYTES:
        raise ValueError("evidence_size_limit")
    return payload


class SqliteEvidenceStore:
    def __init__(self, path):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS finops_evidence "
                               "(owner TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, "
                               "PRIMARY KEY(owner, id))")

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=30)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def create(self, document):
        payload = encode(document)
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO finops_evidence(owner,id,payload) VALUES(?,?,?)",
                (document["ownerId"], document["id"], payload),
            )
            if not cursor.rowcount:
                existing = connection.execute(
                    "SELECT payload FROM finops_evidence WHERE owner=? AND id=?",
                    (document["ownerId"], document["id"]),
                ).fetchone()
                if existing[0] != payload:
                    raise ValueError("evidence_content_conflict")
            return cursor.rowcount == 1

    def get(self, evidence_id, owner_id):
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM finops_evidence WHERE owner=? AND id=?",
                (owner_id, evidence_id),
            ).fetchone()
        document = json.loads(row[0]) if row else None
        return document if document and document.get("docType") == "finops_evidence" and document.get("ownerId") == owner_id else None


class CosmosEvidenceStore:
    def __init__(self, container):
        self._container = container

    def create(self, document):
        payload = encode(document)
        if len(payload) > CHUNK_BYTES:
            parts = [payload[index:index + CHUNK_BYTES] for index in range(0, len(payload), CHUNK_BYTES)]
            for index, part in enumerate(parts):
                self._create({"id": f"{document['id']}-part-{index}",
                              "ownerId": document["ownerId"], "docType": "finops_evidence_chunk",
                              "payload": part})
            # Publish the manifest last. Incomplete writes cannot be consumed.
            return self._create({"id": document["id"], "ownerId": document["ownerId"],
                                 "docType": "finops_evidence_manifest", "parts": len(parts)})
        return self._create(document)

    def _create(self, document):
        try:
            self._container.create_item(body=document)
            return True
        except Exception as exc:
            if getattr(exc, "status_code", None) == 409:
                existing = self._container.read_item(item=document["id"], partition_key=document["ownerId"])
                if {key: value for key, value in existing.items() if not key.startswith("_")} != document:
                    raise ValueError("evidence_content_conflict") from None
                return False
            raise

    def get(self, evidence_id, owner_id):
        try:
            document = self._container.read_item(item=evidence_id, partition_key=owner_id)
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise
        if document.get("docType") == "finops_evidence_manifest":
            parts = int(document["parts"])
            if not 1 <= parts <= 110:
                raise ValueError("invalid_evidence_manifest")
            payload = "".join(self._container.read_item(
                item=f"{evidence_id}-part-{index}", partition_key=owner_id,
            )["payload"] for index in range(parts))
            document = json.loads(payload)
        return document if document.get("docType") == "finops_evidence" and document.get("ownerId") == owner_id else None


def get_evidence_store(run_store):
    select_backend("HARIS_JOB_RUNS_BACKEND", default="file")
    require_cosmos_store(run_store, "HARIS_JOB_RUNS_BACKEND")
    # Reuse the existing client/container and /ownerId partition. No new resources.
    if hasattr(run_store, "_container"):
        return CosmosEvidenceStore(run_store._container)
    path = os.getenv("HARIS_FINOPS_EVIDENCE_DB")
    return SqliteEvidenceStore(path or run_store.path.with_suffix(".evidence.sqlite3"))

"""Provision the trusted OIDC subject and approved library destinations from a reviewed manifest."""

import argparse
import asyncio
import os
from pathlib import Path
from typing import Literal

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from app.policy import runtime
from app.policy.storage import TENANT, digest, one, transaction


class Employee(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1)
    name: str = Field(min_length=1)
    groups: list[str]
    active: bool = True
    publisher: bool = False
    manages_memberships: bool = False


class Library(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=36)
    name: str
    group: str
    embedding: list[str]
    answer: list[str] = []
    evaluation: list[str] = []


class Service(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str
    secret_variable: str
    scopes: list[Literal["retrieve", "eval", "import"]]


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    services: list[Service] = []
    libraries: list[Library]
    employees: list[Employee]


async def apply(manifest):
    runtime.check_config()
    if runtime.demo():
        raise RuntimeError("Enterprise access manifest requires enterprise profile")
    from app.policy.privacy import activate

    activate()
    async with transaction() as db:
        await runtime.verify_database(db)
        await db.execute("SELECT pg_advisory_xact_lock(8539636)")
        await db.execute(
            "INSERT INTO tenants(id,name,status,created_at) VALUES(%s,'Enterprise','active',now()) ON CONFLICT DO NOTHING",
            (TENANT,),
        )
        for lib in manifest.libraries:
            if await one(
                db, "SELECT 1 FROM knowledge_bases WHERE id=%s AND tenant_id<>%s", (lib.id, TENANT)
            ):
                raise ValueError("Library owner conflict")
            dest = {k: getattr(lib, k) for k in ("embedding", "answer", "evaluation")}
            for urls in dest.values():
                for url in urls:
                    runtime.https_endpoint(url)
            await db.execute(
                "INSERT INTO knowledge_bases(id,tenant_id,name,settings,active_index_version,created_at,updated_at) VALUES(%s,%s,%s,'{}','v1',now(),now()) ON CONFLICT(id) DO UPDATE SET name=excluded.name",
                (lib.id, TENANT, lib.name),
            )
            await db.execute(
                "INSERT INTO policy.library(kb_id,group_name,destinations) VALUES(%s,%s,%s) ON CONFLICT(kb_id) DO UPDATE SET group_name=excluded.group_name,destinations=excluded.destinations",
                (
                    lib.id,
                    lib.group,
                    Jsonb(dest),
                ),
            )
        for person in manifest.employees:
            if (
                person.subject.startswith("34000000-0000-4000-8000-")
                or person.subject == "fixture-catalog-owner"
            ):
                raise ValueError("Synthetic identity")
            await db.execute(
                "INSERT INTO policy.employee(subject,display_name,active,publisher,manages_memberships) VALUES(%s,%s,%s,%s,%s) ON CONFLICT(subject) DO UPDATE SET display_name=excluded.display_name,active=excluded.active,publisher=excluded.publisher,manages_memberships=excluded.manages_memberships",
                (
                    person.subject,
                    person.name,
                    person.active,
                    person.publisher,
                    person.manages_memberships,
                ),
            )
            await db.execute("DELETE FROM policy.membership WHERE subject=%s", (person.subject,))
            for group in sorted(set(person.groups)):
                await db.execute(
                    "INSERT INTO policy.membership VALUES(%s,%s)", (person.subject, group)
                )
        for service in manifest.services:
            secret = os.environ.get(service.secret_variable, "")
            if len(secret) < 32:
                raise ValueError("Missing high entropy service credential")
            await db.execute("DELETE FROM policy.service_key WHERE subject=%s", (service.subject,))
            if service.scopes:
                await db.execute(
                    "INSERT INTO policy.service_key VALUES(%s,%s,%s)",
                    (digest(secret), service.subject, sorted(set(service.scopes))),
                )

    from app.providers.keyword_search.elasticsearch import ElasticsearchKeywordSearchProvider

    await ElasticsearchKeywordSearchProvider().ensure_index()


async def reproject():
    from app.policy.catalog import project_one
    from app.policy.privacy import activate
    from app.providers.keyword_search.elasticsearch import ElasticsearchKeywordSearchProvider

    activate()
    runtime.check_config()
    if runtime.demo():
        raise RuntimeError("Use enterprise deployment")
    async with transaction() as db:
        await runtime.verify_database(db)
        await db.execute(
            "UPDATE policy.revision SET projected_at=NULL,projection_requested_at=now()"
        )
    await ElasticsearchKeywordSearchProvider().ensure_index()
    while await project_one():
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("manifest", nargs="?", type=Path)
    inputs.add_argument("--reproject", action="store_true")
    args = parser.parse_args()
    asyncio.run(
        reproject()
        if args.reproject
        else apply(Manifest.model_validate_json(args.manifest.read_text()))
    )

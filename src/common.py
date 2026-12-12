import os, json, hashlib, re
from pathlib import Path
from typing import Literal, Annotated
import psycopg
from psycopg.types.json import Jsonb
from psycopg.rows import dict_row
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

env = os.environ
C = json.loads(Path("src/config.json").read_text())
state = json.loads(Path("data/service_state.json").read_text())
users = {i["user_id"]: i for i in state["identities"]}


def db():
    return psycopg.connect(
        host="db",
        user="postgres",
        password=env["POSTGRES_PASSWORD"],
        autocommit=True,
        row_factory=dict_row,
        connect_timeout=3,
        options="-c statement_timeout=4000",
    )


def encode(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(x):
    return hashlib.sha256(encode(x).encode()).hexdigest()


def identify(token):
    for uid, u in users.items():
        if token == "Bearer " + env[uid.upper()]:
            return u
    raise HTTPException(401)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Service = Literal["upload", "auth", "search"]
Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Text = Annotated[str, Field(min_length=1, max_length=600)]


class Empty(Strict):
    pass


class Status(Strict):
    service_id: Service


class Lookup(Strict):
    ticket_id: str = Field(pattern="^T[0-9]{1,32}$")


class Draft(Status):
    subject: Text
    description: Text
    priority: Literal["P1", "P2", "P3"]


class Create(Draft):
    proposal_id: Key


class Ticket(Draft, Lookup):
    user_id: Key
    tenant_id: Key
    status: str


class Account(Strict):
    tenant_id: Key
    name: str
    plan: str
    region: str
    storage_used_gib: int
    storage_limit_gib: int


class Incident(Status):
    region: str
    status: str
    incident_id: str | None
    description: str


class Query(Strict):
    query: Text


class Hit(Strict):
    document_id: str
    version: int
    chunk_id: int
    scope: str
    tenant_id: str | None
    source_kind: str
    body: str
    score: float


class Results(Strict):
    hits: list[Hit]


contracts = {
    "get_account": (Empty, Account),
    "get_service_status": (Status, Incident),
    "get_ticket": (Lookup, Ticket),
    "create_ticket": (Create, Ticket),
    "search_knowledge": (Query, Results),
}


def validate(name, args, confirmed=False):
    if name not in contracts or (name == "create_ticket" and not confirmed):
        raise ValueError("forbidden tool")
    return contracts[name][0].model_validate(args).model_dump()


def schema():
    with db() as c:
        c.execute("""create extension if not exists vector;
        create table if not exists tickets(ns text, pid text, id text, payload jsonb, primary key(ns,pid),unique(ns,id));
        create sequence if not exists ticket_seq start 10000;
        create table if not exists docs(document_id text,version int,chunk_id int,scope text,tenant_id text,
          source_kind text,body text,raw vector(2048),expanded vector(2048),primary key(document_id,version,chunk_id));
        create table if not exists memory(owner text,k text,v int,val text,deleted bool,primary key(owner,k));
        create table if not exists vectors(owner text,k text,v int,embedding vector(2048),primary key(owner,k,v));
        create table if not exists proposals(pid text primary key,owner text,sid text,draft jsonb,status text);
        create table if not exists requests(id text primary key,owner text,sid text,idem text,fingerprint text,
          status text,q text,answer text,trace jsonb,created timestamptz default now(),unique(owner,idem));""")

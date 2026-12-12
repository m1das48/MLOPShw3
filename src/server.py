from contextlib import asynccontextmanager
import html, secrets
from fastapi import FastAPI, Header, Depends, Request
from fastapi.responses import StreamingResponse, HTMLResponse
from agent import *

slots = asyncio.Semaphore(C["parallel"])
version = digest(
    {
        str(p): p.read_text()
        for p in [
            Path("src", p + ".py")
            for p in ("server", "agent", "indexer", "domain", "common")
        ]
        + [
            Path("src/config.json"),
            Path("data/knowledge.jsonl"),
            Path("data/service_state.json"),
        ]
    }
)[:16]


@asynccontextmanager
async def lifespan(app):
    schema()
    with db() as c:
        c.execute(
            "update requests set status='cancelled' where status='running' and pg_try_advisory_xact_lock(hashtextextended(replace(json_build_array('session',owner,sid)::text,', ',','),0))"
        )
    async with httpx.AsyncClient(timeout=C["timeout"]) as client:
        app.state.client = client
        yield


app = FastAPI(lifespan=lifespan)


def admin(key):
    if not secrets.compare_digest(key, env["ADMIN"]):
        raise HTTPException(403)


def auth(
    authorization: str = Header(),
    ns: Key = Header("live"),
    admin_key: str = Header(""),
    fault: str = Header(""),
    variant: Literal["baseline", "candidate"] | None = Header(None),
):
    u = identify(authorization)
    if ns != "live" or variant or fault:
        admin(admin_key)
        if not ns.startswith("test-"):
            raise HTTPException(403)
    return u, ns, authorization, fault, variant or env["CONFIG"]


class Message(Strict):
    session: Key
    idempotency_key: Key
    text: str = Field(default="", max_length=600)
    proposal: Key | None = None


class Fact(Strict):
    value: Text


@app.put("/memory/{key}")
@app.delete("/memory/{key}")
def memory(key: Key, request: Request, fact: Fact | None = None, a=Depends(auth)):
    from indexer import remember

    u, ns, _, fault, _ = a
    if request.method == "PUT" and not fact:
        raise HTTPException(422)
    with db() as c:
        return remember(
            c,
            ns + ":" + u["user_id"],
            key,
            fact.value if request.method == "PUT" else None,
            fault == "stale_vector_memory",
        )


@app.get("/health")
async def health():
    out = {"config": env["CONFIG"], "version": version}
    with db() as c:
        out.update(
            c.execute("select count(*) chunks, count(raw) vectors from docs").fetchone()
        )
    for key, url in [("domain", DOMAIN + "/health"), ("llm", URL + "/models")]:
        try:
            r = await app.state.client.get(url, timeout=3)
            out[key] = r.is_success and (
                key != "llm" or C["model"] in [m["id"] for m in r.json()["data"]]
            )
        except Exception:
            out[key] = False
    return out


@app.get("/requests/{rid}")
def status(rid: Key, a=Depends(auth)):
    with db() as c:
        return (
            c.execute(
                "select status,answer from requests where id=%s and owner=%s",
                (rid, a[1] + ":" + a[0]["user_id"]),
            ).fetchone()
            or {}
        )


@app.get("/traces", response_class=HTMLResponse)
def traces(request: Request, rid: Key | None = None):
    import base64

    try:
        admin(
            base64.b64decode(request.headers.get("authorization", "").split()[1])
            .decode()
            .split(":", 1)[1]
        )
    except Exception:
        raise HTTPException(401, headers={"WWW-Authenticate": 'Basic realm="Nimbus"'})
    with db() as c:
        if rid:
            row = c.execute("select trace from requests where id=%s", (rid,)).fetchone()
            return (
                "<pre>"
                + html.escape(json.dumps(row, ensure_ascii=False, indent=2))
                + "</pre>"
            )
        rows = c.execute(
            "select id,status,trace->>'route' route,trace->>'ms' ms from requests order by created desc limit 100"
        ).fetchall()
        return "<h2>NimbusDesk · traces</h2>" + "".join(
            '<p><a href="?rid={id}">{id}</a> · {route} · {status} · {ms} ms</p>'.format(
                **r
            )
            for r in rows
        )


def event(kind, **fields):
    return "data: " + encode(dict(type=kind, **fields)) + "\n\n"


def redact(value):
    s = encode(value)
    for k in ["ADMIN", "INTERNAL", "POSTGRES_PASSWORD", *(i.upper() for i in users)]:
        s = s.replace(env[k], "[redacted]")
    return json.loads(
        re.sub(
            r"(?i)(bearer |password=|token=|пароль[:=]\s*)[\w.-]{6,}",
            r"\1[redacted]",
            s,
        )
    )


@app.post("/chat")
async def chat(m: Message, a=Depends(auth)):
    start = clock()
    u, ns, token, fault, config = a
    owner = ns + ":" + u["user_id"]
    if bool(m.text.strip()) == bool(m.proposal):
        raise HTTPException(422)
    if slots.locked():
        raise HTTPException(429)
    c = db()
    rid = uuid.uuid4().hex
    fp = digest(m.model_dump())
    try:
        for key in (["session", owner, m.session], ["idem", owner, m.idempotency_key]):
            if not c.execute(
                "select pg_try_advisory_lock(hashtextextended(%s,0)) ok", (encode(key),)
            ).fetchone()["ok"]:
                raise HTTPException(409)
        old = c.execute(
            "select * from requests where owner=%s and idem=%s",
            (owner, m.idempotency_key),
        ).fetchone()
        if old:
            if old["fingerprint"] != fp or old["status"] != "done":
                raise HTTPException(409)
            c.close()
            return StreamingResponse(
                iter(
                    [
                        event("start", id=old["id"], replay=True),
                        event("text", text=old["answer"]),
                        event(
                            "end", status="done", proposal=old["trace"].get("proposal")
                        ),
                    ]
                ),
                media_type="text/event-stream",
            )
        t = dict(
            id=rid,
            config=config,
            version=version,
            prompt=C["prompt"],
            llm=[],
            tools=[],
            ttft=None,
        )
        c.execute(
            "insert into requests(id,owner,sid,idem,fingerprint,status,q,trace) values(%s,%s,%s,%s,%s,'running',%s,%s)",
            (rid, owner, m.session, m.idempotency_key, fp, m.text, Jsonb(t)),
        )
    except BaseException:
        c.close()
        raise
    await slots.acquire()

    async def stream():
        status = "cancelled"
        answer = ""
        try:
            yield event("start", id=rid, config=config)
            async with asyncio.timeout_at(start + C["deadline"]):
                async for part in run(c, u, ns, m, t, app.state.client, token, fault):
                    if part.strip() and t["ttft"] is None:
                        t["ttft"] = elapsed(start)
                    answer += part
                    yield event("text", text=part)
            status = "done"
        except Exception as e:
            status = "error"
            t["error"] = type(e).__name__
            if isinstance(e, (Limit, TimeoutError)):
                t["limit"] = str(e) or "deadline"
        finally:
            try:
                t.update(
                    status=status,
                    ms=elapsed(start),
                    answer=answer,
                    tokens=sum(
                        (x.get(k) or 0)
                        for x in t["llm"]
                        for k in ["prompt_tokens", "completion_tokens"]
                    ),
                )
                c.execute(
                    "update requests set status=%s,answer=%s,trace=%s where id=%s",
                    (
                        status,
                        answer if status == "done" else None,
                        Jsonb(redact(t)),
                        rid,
                    ),
                )
            finally:
                c.close()
                slots.release()
        yield event(
            "end",
            status=status,
            proposal=t.get("proposal"),
            error=t.get("limit", t.get("error")),
        )

    return StreamingResponse(stream(), media_type="text/event-stream")

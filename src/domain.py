from common import *
from fastapi import FastAPI, Header
from fastapi.responses import StreamingResponse
import secrets

app = FastAPI()


@app.get("/health")
def health():
    with db() as c:
        return c.execute("select count(*) n from tickets").fetchone()


@app.post("/{name}")
def tool(
    name: str,
    args: dict,
    authorization: str = Header(),
    internal: str = Header(),
    ns: Key = Header(),
    loss: bool = Header(False),
):
    if not secrets.compare_digest(internal, env["INTERNAL"]):
        raise HTTPException(403)
    u = identify(authorization)
    tenant = u["tenant_id"]
    try:
        a = validate(name, args, True)
    except ValueError:
        raise HTTPException(422)
    account = next(x for x in state["accounts"] if x["tenant_id"] == tenant)
    if name == "get_account":
        return Account(**account)
    if name == "get_service_status":
        return Incident(
            **next(
                s
                for s in state["service_statuses"]
                if s["region"] == account["region"]
                and s["service_id"] == a["service_id"]
            )
        )
    with db() as c:
        if name == "get_ticket":
            row = c.execute(
                "select payload from tickets where ns in ('seed',%s) and id=%s",
                (ns, a["ticket_id"]),
            ).fetchone()
            if row:
                t = row["payload"]
                if t["tenant_id"] == tenant and (
                    t["user_id"] == u["user_id"] or u["role"] == "operator"
                ):
                    return Ticket(**t)
            raise HTTPException(403)
        if name != "create_ticket":
            raise HTTPException(422)
        pid = a.pop("proposal_id")
        ticket = Ticket(
            **a,
            tenant_id=tenant,
            user_id=u["user_id"],
            status="open",
            ticket_id="T"
            + str(c.execute("select nextval('ticket_seq') n").fetchone()["n"]),
        ).model_dump()
        saved = c.execute(
            "insert into tickets values(%s,%s,%s,%s) on conflict(ns,pid) do nothing returning id",
            (ns, pid, ticket["ticket_id"], Jsonb(ticket)),
        ).fetchone()
        if not saved:
            prior = c.execute(
                "select payload from tickets where ns=%s and pid=%s", (ns, pid)
            ).fetchone()["payload"]
            if prior != {**ticket, "ticket_id": prior["ticket_id"]}:
                raise HTTPException(409)
            return prior
        if loss:
            return StreamingResponse(iter([]), headers={"Content-Length": "1"})
        return ticket

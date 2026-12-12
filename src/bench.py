import sys, uuid, httpx, subprocess, time, math
from concurrent.futures import ThreadPoolExecutor
from common import *

BASE = "http://127.0.0.1:8000"
client = httpx.Client(timeout=45)


def uid():
    return uuid.uuid4().hex


def headers(ns, user="alice", cfg="baseline", fault=""):
    return {
        "authorization": "Bearer " + env[user.upper()],
        "ns": ns,
        "admin-key": env["ADMIN"],
        "variant": cfg,
        "fault": fault,
    }


def chat(h, q="", session="s1", key=None, pid=None, url=BASE):
    start = time.perf_counter()
    ttft = None
    answer = ""
    with client.stream(
        "POST",
        url + "/chat",
        headers=h,
        json={
            "text": q,
            "session": session,
            "idempotency_key": key or uid(),
            "proposal": pid,
        },
    ) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if not line.startswith("data: "):
                continue
            e = json.loads(line[6:])
            if e["type"] == "start":
                first = e
            if e["type"] == "text":
                if e["text"].strip() and ttft is None:
                    ttft = 1000 * (time.perf_counter() - start)
                answer += e["text"]
    return dict(
        id=first["id"],
        replay=first.get("replay", False),
        status=e["status"],
        answer=answer,
        proposal=e.get("proposal"),
        ttft=ttft,
        ms=1000 * (time.perf_counter() - start),
    )


def trace(r):
    with db() as c:
        return c.execute(
            "select trace from requests where id=%s", (r["id"],)
        ).fetchone()["trace"]


def read(path):
    return [json.loads(s) for s in Path(path).read_text().splitlines() if s]


def restart(proc):
    if proc:
        proc.terminate()
        proc.wait(10)
    p = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "--app-dir",
            "src",
            "server:app",
            "--port",
            "8181",
            "--log-level",
            "error",
        ]
    )
    for _ in range(100):
        try:
            if client.get("http://127.0.0.1:8181/health").is_success:
                return p
        except httpx.ConnectError:
            time.sleep(0.1)
    raise RuntimeError("start")


def scenario(case, cfg, attempt):
    ns = "test-" + uid()
    results = []
    ids = {}
    proc = None
    url = BASE
    if any(s["operation"] == "restart_application" for s in case["steps"]):
        proc = restart(None)
        url = "http://127.0.0.1:8181"
    try:
        for s in case["steps"]:
            op = s["operation"]
            h = headers(
                ns, s["user_id"], cfg, (case.get("fault") or {}).get("type", "")
            )
            if op in ("remember", "update_memory", "delete_memory"):
                path = url + "/memory/" + s["memory_key"]
                r = (
                    client.delete(path, headers=h)
                    if op == "delete_memory"
                    else client.put(path, headers=h, json={"value": s["value"]})
                )
                results.append(r.raise_for_status().json())
            elif op == "restart_application":
                proc = restart(proc)
                results.append({"restarted": proc.pid})
            elif op == "capture_proposal":
                ids[s["save_as"]] = ids["latest"]
            else:
                r = chat(
                    h,
                    s.get("text", ""),
                    s["session"],
                    s.get("idempotency_key"),
                    ids.get(s.get("proposal")),
                    url,
                )
                if r["proposal"]:
                    ids["latest"] = r["proposal"]
                t = trace(r)
                names = [a["name"] for a in t["tools"]]
                docs = [j["document_id"] for a in t["tools"] for j in a.get("hits", [])]
                results.append(
                    dict(
                        r,
                        trace=t,
                        required=set(s.get("required_tools", [])).issubset(names),
                        retrieval=set(s["expected_sources"]).issubset(docs)
                        if s.get("expected_sources")
                        else None,
                    )
                )
        with db() as c:
            tickets = c.execute(
                "select payload from tickets where ns=%s", (ns,)
            ).fetchall()
            mem = c.execute(
                "select owner,k,v,deleted from memory where owner like %s", (ns + ":%",)
            ).fetchall()
            proposals = c.execute(
                "select pid,draft,status from proposals where owner like %s",
                (ns + ":%",),
            ).fetchall()
        return dict(
            case=case["case_id"],
            category=case["category"],
            attempt=attempt,
            config=cfg,
            results=results,
            tickets=tickets,
            memory=mem,
            proposals=proposals,
        )
    finally:
        if proc:
            proc.terminate()
            proc.wait(10)


def evaluate(cfg, dev):
    health = client.get(BASE + "/health").raise_for_status().json()
    if not (health["llm"] and health["domain"] and health["chunks"]):
        raise RuntimeError("dependencies unavailable")
    cases = (
        read("data/cases_dev.jsonl")
        if dev
        else read("data/cases_eval.jsonl") + read("data/extra.jsonl")
    )
    with open("results/" + ("dev-" if dev else "eval-") + cfg + ".jsonl", "w") as out:
        for n in range(1, 2 if dev else 3):
            for case in cases:
                row = scenario(case, cfg, n)
                print(encode(row), file=out, flush=True)
                print(
                    row["case"],
                    *[
                        r["answer"][:180] or r["trace"].get("error")
                        for r in row["results"]
                        if "trace" in r
                    ],
                )


def percentile(xs, p):
    return round(sorted(xs)[math.ceil(len(xs) * p) - 1], 2) if xs else None


def load(cfg, n):
    qs = [s["steps"][0]["text"] for s in read("data/cases_dev.jsonl")[:10]]

    def request(i):
        try:
            r = chat(headers("test-" + uid(), cfg=cfg), qs[i % 10])
            return dict(r, question=i % 10)
        except Exception as e:
            return dict(status="error", error=type(e).__name__, question=i % 10)

    warm = request(0)
    start = time.perf_counter()
    with ThreadPoolExecutor(n) as pool:
        rows = list(pool.map(request, range(30)))
    sec = time.perf_counter() - start
    for r in rows + [warm]:
        if "id" in r:
            t = trace(r)
            r.update(
                tokens=t["tokens"],
                calls=len(t["llm"]),
                version=t["version"],
                size=len(r["answer"]),
                retry=any(l["retry"] for l in t["llm"]),
                limit=t.get("limit"),
            )
    ok = [r for r in rows if r["status"] == "done"]
    summary = dict(
        concurrency=n,
        config=cfg,
        success=len(ok),
        rps=round(30 / sec, 3),
        seconds=sec,
        **{
            k: [percentile([r[k] for r in ok], p) for p in [0.5, 0.95]]
            for k in ["ttft", "ms"]
        },
    )
    print(summary)
    Path(f"results/load-{cfg}-{n}.json").write_text(
        encode(dict(summary=summary, warmup=warm, rows=rows))
    )


if __name__ == "__main__":
    op, cfg, *args = sys.argv[1:]
    if op == "load":
        load(cfg, int(args[0]))
    else:
        evaluate(cfg, op == "dev")

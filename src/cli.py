from bench import BASE, client, uid, env, sys, time, json
import argparse

parser = argparse.ArgumentParser()
parser.add_argument(
    "op", choices=["health", "ask", "confirm", "remember", "forget", "status"]
)
parser.add_argument("value", nargs="?")
parser.add_argument("--user", default="alice")
parser.add_argument("--session", default="demo")
parser.add_argument("--key", default=None)
a = parser.parse_args()
h = {"authorization": "Bearer " + env[a.user.upper()]}
if a.op == "health":
    for i in range(20):
        try:
            data = client.get(BASE + "/health").raise_for_status().json()
            print(data)
            sys.exit(0 if data["chunks"] and data["vectors"] and data["domain"] else 1)
        except Exception:
            time.sleep(0.5)
    sys.exit("API unavailable")
elif a.op == "status":
    print(
        client.get(BASE + "/requests/" + a.value, headers=h).raise_for_status().json()
    )
elif a.op in ("remember", "forget"):
    if not a.key:
        parser.error("--key required")
    path = BASE + "/memory/" + a.key
    print(
        (
            client.put(path, headers=h, json={"value": a.value})
            if a.op == "remember"
            else client.delete(path, headers=h)
        )
        .raise_for_status()
        .json()
    )
else:
    body = {"session": a.session, "idempotency_key": a.key or uid()}
    body["text" if a.op == "ask" else "proposal"] = a.value
    with client.stream("POST", BASE + "/chat", headers=h, json=body) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line.startswith("data: "):
                e = json.loads(line[6:])
                if e["type"] == "text":
                    print(e["text"], end="", flush=True)
                else:
                    print("\n", e)

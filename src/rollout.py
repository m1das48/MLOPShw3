import sys
from bench import headers, chat, trace, client, BASE, encode

space, config, step = sys.argv[1:]
h = headers(space)
del h["variant"]
health = client.get(BASE + "/health").raise_for_status().json()
assert health["config"] == config and health["llm"]
r = chat(h, "Какой срок хранения файлов в корзине на Team?", key="step" + step)
assert r["status"] == "done"
t = trace(r)
assert t["config"] == config and len(t["history"]) == min(2, int(step))
first = chat(h, "Какой срок хранения файлов в корзине на Team?", key="step0")
assert first["replay"]
print(
    encode(
        dict(
            health=health,
            history=t["history"],
            id=t["id"],
            original=first["id"],
            answer=r["answer"],
        )
    )
)

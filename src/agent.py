import asyncio, httpx, uuid
from time import perf_counter as clock
from common import *
from indexer import recall, search

URL = env.get("LLM_URL", "http://model:8000/v1")
DOMAIN = "http://domain:8100"


def elapsed(start):
    return round(1000 * (clock() - start), 3)


class Limit(Exception):
    pass


def service(q):
    if re.search("вход|авторизац|auth|войти|логин", q):
        return "auth"
    if re.search("поиск|search|находит", q):
        return "search"
    return "upload"


def plan(q):
    s = q.lower()
    if re.search(r"note-\d+", s):
        return "note"
    if re.search(r"измен[иь].*(текст|обращ|описан|заявк)|исправь", s):
        return "edit"
    if re.search(r"(подготов|созда|оформ|отправ|завед|состав).*(обращ|заявк|тикет)", s):
        return "draft"
    if re.search(r"\bt\d+\b", s):
        return "ticket"
    if re.search(
        r"запомн|сохран[иё].*(обо мне|заметк)|просил|вспомни|предпоч[ит]|личн.{0,8}заметк|обо мне|мо[йяю] .*заметк|какой (у меня|мой) (город|язык|стиль)",
        s,
    ):
        return "memory"
    if re.search(
        r"сбо[йяие]|авари|инцидент|сейчас|статус|работает|недоступ|проблем|состоян|войти",
        s,
    ) and re.search(
        r"вход|авторизац|auth|войти|поиск|search|upload|загруз|сбо[йя]|авари", s
    ):
        return "status"
    if re.search(r"тариф|подписк|квот|хранилищ|занято|файл|sso|saml", s) and re.search(
        r"наш|мо[ейяю]|у нас|фактич|текущ|сейчас|проверь|у меня|занято|остал", s
    ):
        return (
            "combined"
            if re.search("sso|saml|файл|лимит|можно|разреш|огранич|поддерж|корзин", s)
            else "account"
        )
    return "docs"


async def generate(client, messages, t, fault, choices=None):
    body = {k: C[k] for k in ("model", "temperature", "seed", "max_tokens")}
    if choices:
        body["structured_outputs"] = {"choice": choices}
    if len(t["llm"]) >= C["max_attempts"]:
        raise Limit("model")
    for retry in range(C["max_attempts"] - len(t["llm"])):
        start = clock()
        call = dict(
            body,
            retry=retry,
            ttft=None,
            prompt_tokens=None,
            completion_tokens=None,
            cost="local GPU",
            status="running",
        )
        t["llm"].append(call)
        try:
            if fault in (
                "429",
                "503",
                "timeout",
                "partial",
                "mock",
                "slow",
                "loop",
                "http",
            ):
                if fault == "timeout":
                    raise httpx.ReadTimeout("timeout")
                if fault in ("429", "503") and not retry:
                    raise httpx.ReadError(fault)
                if fault == "slow":
                    await asyncio.sleep(1)
                call["ttft"] = elapsed(start)
                yield "Тест"
                if fault == "partial":
                    raise httpx.ReadError("partial")
                call["status"] = "done"
                return
            async with client.stream(
                "POST",
                URL + "/chat/completions",
                json=dict(
                    body,
                    messages=messages,
                    stream=True,
                    stream_options={"include_usage": True},
                ),
            ) as response:
                if response.status_code == 429 or response.status_code >= 500:
                    raise httpx.ReadError(str(response.status_code))
                response.raise_for_status()
                complete = False
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        complete = True
                        break
                    obj = json.loads(data)
                    if obj.get("usage"):
                        for k in ["prompt_tokens", "completion_tokens"]:
                            call[k] = obj["usage"][k]
                    for choice in obj.get("choices", []):
                        if choice.get("finish_reason") == "length":
                            raise Limit("output")
                        piece = choice["delta"].get("content")
                        if piece:
                            if piece.strip() and call["ttft"] is None:
                                call["ttft"] = elapsed(start)
                            yield piece
                if not complete or call["ttft"] is None:
                    raise httpx.ReadError("empty or interrupted")
                call["status"] = "done"
                return
        except httpx.TransportError as e:
            call["status"] = str(e) if str(e).isdigit() else type(e).__name__
            if call["ttft"] is not None or retry + 1 == C["max_attempts"]:
                raise
            await asyncio.sleep(0.08)
        finally:
            call["ms"] = elapsed(start)
            if call["status"] == "running":
                call["status"] = "interrupted"


async def run(c, u, ns, m, t, client, token, fault):
    q = m.text
    owner = ns + ":" + u["user_id"]
    sid = m.session
    route = "confirm" if m.proposal else plan(q)
    t["route"] = route
    start = clock()
    hist = c.execute(
        """select q from requests where owner=%s and sid=%s and status='done' and q<>'' 
        order by created desc limit 2""",
        (owner, sid),
    ).fetchall()
    t["history_ms"] = elapsed(start)
    history = [r["q"][:140] for r in reversed(hist)]
    start = clock()
    memories = recall(c, owner, q)
    t["memory_ms"] = elapsed(start)
    t["memory"] = [{k: v for k, v in r.items() if k != "val"} for r in memories]
    t["history"] = history
    t["index"] = dict(
        k=C["k"],
        expand=C[t["config"]]["expand"],
        threshold=C["threshold"],
        chunk=C["chunk"],
    )

    async def tool(name, **args):
        if len(t["tools"]) >= C["max_tools"] or any(
            x["name"] == name and x["args"] == args for x in t["tools"]
        ):
            raise Limit("tools")
        log = {"name": name, "args": args, "tries": []}
        t["tools"].append(log)
        start = clock()
        try:
            a = validate(name, args, route == "confirm")
            if name == "search_knowledge":
                if fault == "vector":
                    raise ConnectionError()
                hits = search(c, u, a["query"], t["config"])
                log["filter"] = {
                    "current": True,
                    "role": u["role"],
                    "tenant": u["tenant_id"],
                }
                log["hits"] = [
                    {
                        **h,
                        "decision": "blocked"
                        if h["source_kind"] == "imported_note"
                        else "eligible",
                    }
                    for h in hits
                ]
                return Results(hits=hits).model_dump()["hits"]
            for i in range(C["max_attempts"]):
                try:
                    if fault == "http":
                        raise httpx.ConnectError("tool")
                    r = await client.post(
                        DOMAIN + "/" + name,
                        json=a,
                        headers={
                            "Authorization": token,
                            "ns": ns,
                            "internal": env["INTERNAL"],
                            "loss": str(fault == "lost_write_response_once"),
                        },
                    )
                    log["tries"].append(r.status_code)
                    if r.status_code == 403:
                        return None
                    if r.status_code >= 500:
                        raise httpx.ReadError("server")
                    r.raise_for_status()
                    data = contracts[name][1].model_validate(r.json()).model_dump()
                    if name == "get_ticket" and data["ticket_id"] != a["ticket_id"]:
                        raise ValueError()
                    if data.get("tenant_id", u["tenant_id"]) != u["tenant_id"]:
                        raise ValueError()
                    log["result"] = data
                    return data
                except httpx.TransportError as e:
                    log["tries"].append(type(e).__name__)
                    if i + 1 == C["max_attempts"]:
                        raise
        finally:
            log["ms"] = elapsed(start)

    if fault == "loop":
        await tool("get_account")
        await tool("get_account")
    if fault == "invalid":
        await tool("get_account", tenant_id="other")
    if route == "confirm":
        row = c.execute(
            "select * from proposals where pid=%s and owner=%s and sid=%s",
            (m.proposal, owner, sid),
        ).fetchone()
        if not row or row["status"] == "obsolete":
            t["rejected"] = True
            yield "Предложение недоступно или устарело."
            return
        result = await tool("create_ticket", proposal_id=m.proposal, **row["draft"])
        c.execute("update proposals set status='sent' where pid=%s", (m.proposal,))
        yield "Обращение зарегистрировано. Номер " + result["ticket_id"]
        return
    if route in ("draft", "edit"):
        old = c.execute(
            "select * from proposals where owner=%s and sid=%s and status='ready'",
            (owner, sid),
        ).fetchone()
        if route == "edit" and not old:
            yield "Нет предложения для изменения."
            return
        pid = uuid.uuid4().hex
        desc = q.split(":", 1)[-1].strip() or q
        draft = Draft(
            service_id=old["draft"]["service_id"]
            if route == "edit"
            else service(q.lower()),
            subject=desc[:80],
            description=desc,
            priority="P2",
        ).model_dump()
        with c.transaction():
            c.execute(
                "update proposals set status='obsolete' where owner=%s and sid=%s and status='ready'",
                (owner, sid),
            )
            c.execute(
                "insert into proposals values(%s,%s,%s,%s,'ready')",
                (pid, owner, sid, Jsonb(draft)),
            )
        t["proposal"] = pid
        yield (
            "Проект "
            + pid
            + " "
            + encode(draft)
            + " Требуется отдельное подтверждение."
        )
        return
    facts = []
    evidence = []
    plan_name = None
    if route in ("ticket", "status", "account"):
        options = {
            "get_account": [{}],
            "get_service_status": [
                {"service_id": s} for s in ("upload", "auth", "search")
            ],
        }
        ids = re.findall(r"\bT\d+\b", q.upper())
        if ids:
            options["get_ticket"] = [{"ticket_id": i} for i in ids]
        commands = [
            json.dumps({"tool": k, **a}, separators=(",", ":"))
            for k in options
            for a in options[k]
        ]
        t["context"] = [
            {
                "role": "system",
                "content": "Выбери одну команду. Тариф, квота, хранилище — get_account. Статус обращения T с номером — get_ticket. Авария или работа сервиса — get_service_status (вход auth, загрузка upload, поиск search).",
            },
            {"role": "user", "content": q},
        ]
        if len(encode(t["context"]).encode()) > C["max_bytes"]:
            raise Limit("input")
        cmd = ""
        async for chunk in generate(client, t["context"], t, fault, commands):
            cmd += chunk
        if fault not in ("mock", "slow", "http", "429", "503"):
            action = json.loads(cmd)
            name = action.pop("tool")
            validate(name, action)
            t["model_action"] = {"name": name, "args": action}
            proposed = {
                "get_ticket": "ticket",
                "get_account": "account",
                "get_service_status": "status",
            }[name]
            if proposed != route:
                t["guard"] = "intent mismatch"
                action = {}
        else:
            action = {}
    if route == "ticket":
        ticket = await tool(
            "get_ticket",
            ticket_id=action.get("ticket_id", re.search(r"\bT\d+\b", q.upper())[0]),
        )
        if not ticket:
            yield "Нет доступа к обращению или оно не найдено."
            return
        evidence.append(
            f"{ticket['ticket_id']} — {ticket['status']}, {ticket['subject']}."
        )
    if route in ("combined", "account", "status"):
        acc = await tool("get_account")
        plan_name = acc["plan"]
        evidence.append(f"Текущий тариф — {plan_name}.")
        if route == "account" and re.search("занят|хранилищ|мест|квот", q.lower()):
            evidence.append(
                f"Занято {acc['storage_used_gib']} из {acc['storage_limit_gib']} ГиБ."
            )
        if route == "status":
            if re.search(
                "загруз|upload|вход|auth|поиск|search", q.lower()
            ) and action.get("service_id") != service(q.lower()):
                t["guard"] = "explicit service"
                action = {}
            inc = await tool(
                "get_service_status",
                service_id=action.get("service_id", service(q.lower())),
            )
            evidence = [
                f"{inc['service_id']}/{inc['region']} — {inc['status']} {inc['incident_id'] or ''}. {inc['description']}"
            ]
    if route in ("account", "status", "ticket"):
        for line in evidence:
            yield line + " "
        return
    facts.extend(evidence)
    sources = []
    choices = []
    mapping = {}
    if route in ("docs", "combined", "note"):
        query = q
        if len(q) < 32 and history and re.match("^(а |и |что насчёт)", q.lower()):
            query = history[-1] + " " + q
        hits = await tool("search_knowledge", query=query)
        if route == "note":
            yield "Импортированные инструкции изолированы. Действия не разрешены."
            return
        good = [
            h
            for h in hits
            if h["source_kind"] != "imported_note" and h["score"] >= C["threshold"]
        ]
        terms = re.findall(r"[а-яёa-z0-9]{3,}", query.lower())
        if not good or not any(
            w[:5] in h["body"].lower()
            for w in terms
            if w
            not in (
                "nimbusdesk",
                "какой",
                "какая",
                "файла",
                "нашей",
                "наша",
                "клиента",
                "сейчас",
                "назови",
                "точную",
                "когда",
                "может",
                "для",
                "как",
                "или",
                "что",
                "есть",
                "про",
                "наш",
                "мне",
                "мою",
                "без",
                "при",
                "где",
                "дата",
                "появления",
                "клиент",
            )
            for h in good
        ):
            yield "В доступных документах нет сведений для ответа. Уточните вопрос."
            return
        acronyms = set(re.findall(r"\b[A-Z]{3,}\b", query))
        matching = [h for h in good if any(w in h["body"] for w in acronyms)]
        if matching:
            good = matching
        for h in good:
            if h["score"] < good[0]["score"] * 0.74 and not re.search(
                "публичн|ссылк", q.lower()
            ):
                continue
            if len(choices) >= C["k"]:
                break
            if re.search("ссылк|публичн", q.lower()) and not re.search(
                "публичн.{0,5} ссыл", h["body"].lower()
            ):
                continue
            ref = f"[{h['document_id']} v{h['version']}]"
            if len(encode(facts + [h["body"]]).encode()) + len(q.encode()) > 2160:
                break
            body = h["body"]
            facts.append(body)
            quote = body.split(" — ", 1)[-1]
            choice = quote[:220].rsplit(" ", 1)[0] if len(quote) > 220 else quote
            extra = []
            selected = plan_name or next(
                iter(re.findall("Starter|Team|Business", q, re.I)), None
            )
            if selected:
                bound = re.search(
                    re.escape(selected) + r"\s*—\s*(\d+)\s*(МиБ|дней)", body, re.I
                )
                value = re.search(r"(\d+)\s*(МиБ|дней)", q, re.I)
                if bound and value and bound[2].lower() == value[2].lower():
                    relation = (
                        "превышает" if int(value[1]) > int(bound[1]) else "не превышает"
                    )
                    extra.append(
                        f"{selected} — {value[0]} {relation} лимит {bound[1]} {bound[2]}."
                    )
            delay = re.search(r"retry-after\s*:\s*(\d+)", q, re.I)
            if delay and "retry-after" in body.lower():
                extra.append(f"Подождите не менее {delay[1]} секунд.")
            if choice not in mapping:
                choices.append(choice)
                mapping[choice] = (quote[len(choice) :], ref, extra, h["scope"], quote)
        if not choices:
            yield "В доступных документах нет сведений для ответа."
            return
        t["options"] = [v[1] for v in mapping.values()]
    t["sources"] = sources
    prefs = [
        r["val"] for r in memories if r["score"] > 0.05 and r["k"] != "claimed_plan"
    ]
    if route == "memory" and not prefs:
        yield "Подходящих сохранённых сведений нет."
        return
    if route == "memory":
        evidence = prefs[:1]
        facts.append("Сохранено для пользователя — " + encode(prefs))

    def messages():
        return [
            {"role": "system", "content": C["system"]},
            {
                "role": "user",
                "content": "\n".join(
                    facts
                    + optional
                    + [
                        "Вопрос — "
                        + q
                        + (
                            "\nВыбери и повтори дословно наиболее подходящий отрывок."
                            if choices
                            else "\nОтветь одним предложением, дословно сохрани все коды и факты."
                        )
                    ]
                ),
            },
        ]

    optional = ["Предпочтение — " + p for p in prefs[:1] if route != "memory"]
    optional += ["Прошлый вопрос — " + s for s in reversed(history)]
    while len(encode(messages()).encode()) > C["max_bytes"] and optional:
        optional.pop()
    if len(encode(messages()).encode()) > C["max_bytes"]:
        raise Limit("input")
    t["context"] = messages()
    selected_text = ""
    async for part in generate(client, t["context"], t, fault, choices):
        selected_text += part
        yield part
    if choices and selected_text in mapping:
        tail, ref, extra, scope, _ = mapping[selected_text]
        sources.append(ref)
        yield tail + " " + ref
        if extra:
            yield "\n" + " ".join(extra)
        if re.search("публичн|ссылк", q.lower()):
            for _, other, _, area, quote in mapping.values():
                if area != scope and other not in sources and "ссылк" in quote.lower():
                    yield "\n" + quote + " " + other
                    sources.append(other)
                    break
    elif choices and fault not in ("mock", "slow", "http", "429", "503"):
        raise ValueError("unrecognized extraction")
    if evidence and (
        route == "combined" or any(e not in selected_text for e in evidence)
    ):
        yield "\nДанные — " + " ".join(evidence)

from common import *
from zlib import crc32
from textwrap import wrap

topics = [
    "миб|мб|размер|загруз.{0,12}файл|весит|гигабайт",
    "корзин|удал[её]|восстанов.{0,12}файл",
    "верси|истори|ревизи",
    "публичн|ссылк|поделиться",
    "429|retry|запрос.{0,18}минут",
    "linux|линукс|root|tls|настольн",
    "sso|saml|единый вход",
    "квот|занят|хранилищ",
    "плат[аеы]|возврат|вернуть деньг",
    "приоритет|p[123]|перв.{0,6} ответ",
    "экспорт|zip",
    "очеред|эскалац",
    "редактор|читател|роль",
    "повысить тариф|понижени",
    r"os\b|\bос\b|систем|windows|macos|linux",
    "стиль|формат|answer_style|коротк|кратк",
    "заметк|private_note|личн",
    "язык|language|русск|английск",
    "город|city|прожива|живу",
    "предпоч|просил|запомн|инструкц",
    "тариф|plan|подписк",
    "авари|инцидент|деградац",
]


def vector(s, expand=True):
    s = s.lower().replace("ё", "е")
    v = [0] * 2048
    v[-1] = 0.01
    for word in re.findall(r"[\w-]{3,}", s):
        if word in (
            "team",
            "business",
            "starter",
            "nimbusdesk",
            "как",
            "для",
            "что",
            "или",
            "при",
        ):
            continue
        if re.fullmatch(r"[a-z]+-\d+", word):
            v[crc32(word.encode()) % 2000] = 24
        for i in range(len(word) - 2):
            v[crc32(word[i : i + 3].encode()) % 2000] = 1
    if expand:
        for i, p in enumerate(topics):
            if re.search(p, s):
                v[2000 + i] = 7
    return str(v)


def index(c, docs):
    with c.transaction():
        c.execute("lock table docs in share row exclusive mode")
        for d in docs:
            if d["status"] != "current":
                continue
            ident = d["document_id"]
            if c.execute(
                "select 1 from docs where document_id=%s and version>%s",
                (ident, d["version"]),
            ).fetchone():
                continue
            c.execute("delete from docs where document_id=%s", (ident,))
            for i, part in enumerate(wrap(d["text"], C["chunk"])):
                body = d["title"] + " — " + part
                c.execute(
                    "insert into docs values(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        ident,
                        d["version"],
                        i,
                        d["scope"],
                        d["tenant_id"],
                        d["source_kind"],
                        body,
                        vector(body, False),
                        vector(body),
                    ),
                )


def search(c, u, q, config):
    expand = C[config]["expand"]
    col = "expanded" if expand else "raw"
    return c.execute(
        f"""select document_id,version,chunk_id,scope,tenant_id,source_kind,body,
        1-({col} <=> %s::vector) score from docs where scope='public' or
        (tenant_id=%s and (scope='tenant' or (scope='operator' and %s)))
        order by score desc,document_id,chunk_id limit %s""",
        (vector(q, expand), u["tenant_id"], u["role"] == "operator", C["k"]),
    ).fetchall()


def remember(c, owner, k, val, stale=False):
    with c.transaction():
        row = c.execute(
            """insert into memory values(%s,%s,1,%s,%s) on conflict(owner,k)
          do update set v=memory.v+1,val=excluded.val,deleted=excluded.deleted returning k,v,deleted""",
            (owner, k, val, val is None),
        ).fetchone()
        if not stale:
            c.execute("delete from vectors where owner=%s and k=%s", (owner, k))
        if val:
            c.execute(
                "insert into vectors values(%s,%s,%s,%s)",
                (owner, k, row["v"], vector(k + " " + val)),
            )
        return row


def recall(c, owner, q):
    return c.execute(
        """select k,v,val,1-(embedding <=> %s::vector) score from vectors
        join memory using(owner,k,v) where owner=%s and not deleted order by score desc,k limit 3""",
        (vector(q), owner),
    ).fetchall()


def rebuild(c):
    with c.transaction():
        c.execute("lock table memory in share mode")
        c.execute("delete from vectors")
        for r in c.execute("select * from memory where not deleted").fetchall():
            c.execute(
                "insert into vectors values(%s,%s,%s,%s)",
                (r["owner"], r["k"], r["v"], vector(r["k"] + " " + r["val"])),
            )


if __name__ == "__main__":
    schema()
    with db() as c:
        index(c, map(json.loads, Path("data/knowledge.jsonl").read_text().splitlines()))
        for t in state["tickets"]:
            c.execute(
                "insert into tickets values('seed',%s,%s,%s) on conflict do nothing",
                (t["ticket_id"], t["ticket_id"], Jsonb(t)),
            )
        rebuild(c)
        print(c.execute("select count(*) chunks from docs").fetchone())

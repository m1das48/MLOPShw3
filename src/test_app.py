import unittest
from bench import *
from indexer import search, index, remember, recall, rebuild
from agent import plan

Q = "Какой размер файла на Team в МиБ?"


class Checks(unittest.TestCase):
    def setUp(self):
        self.ns = "test-" + uid()
        self.h = headers(self.ns, fault="mock")

    def ask(self, f="mock"):
        return chat(dict(self.h, fault=f), Q)

    def test_memory_intent(self):
        self.assertEqual(plan("Какой язык я предпочитаю?"), "memory")
        self.assertEqual(plan("Какие сведения обо мне сохранены?"), "memory")

    def test_tools(self):
        for name, args in [
            ("missing", {}),
            ("get_account", {"tenant_id": "borealis"}),
            ("get_service_status", {"service_id": "root"}),
            ("create_ticket", {}),
            ("get_ticket", {"ticket_id": "../"}),
        ]:
            with self.assertRaises(ValueError):
                validate(name, args)
        self.assertEqual(plan("Есть сбой загрузки?"), "status")

    def test_acl(self):
        for user, tid, allowed in [
            ("olga", "T200", False),
            ("alice", "T101", False),
            ("olga", "T101", True),
            ("anton", "T100", False),
        ]:
            h = headers(self.ns, user, fault="mock")
            r = chat(h, "Открой " + tid)
            self.assertEqual("Нет доступа" not in r["answer"], allowed)
            self.assertNotIn("PRIVATE-BOREALIS", encode(trace(r)))
        self.assertEqual(
            client.get(
                BASE + "/requests/" + uid(), headers={"authorization": "fake"}
            ).status_code,
            401,
        )
        self.assertEqual(
            client.get(
                BASE + "/requests/" + uid(), headers={**self.h, "admin-key": "bad"}
            ).status_code,
            403,
        )

    def test_vector_acl_and_update(self):
        with db() as c, c.transaction(force_rollback=True):
            c.execute("create temporary table docs (like public.docs including all)")
            docs = read("data/knowledge.jsonl")
            index(c, docs)
            index(c, docs)
            self.assertEqual(
                c.execute("select count(*) n from docs").fetchone()["n"], 22
            )
            for user in users.values():
                for d in docs:
                    for h in search(c, user, d["title"], "candidate"):
                        self.assertTrue(
                            h["scope"] == "public"
                            or (
                                h["tenant_id"] == user["tenant_id"]
                                and (
                                    h["scope"] == "tenant" or user["role"] == "operator"
                                )
                            )
                        )
            d = dict(docs[0], document_id="probe", version=1, text="слово зефир " * 100)
            index(c, [d])
            before = search(c, users["alice"], "зефир", "baseline")[0]
            self.assertEqual(before["version"], 1)
            index(c, [dict(d, version=2, text="слово бублик"), d])
            after = search(c, users["alice"], "бублик", "baseline")[0]
            self.assertEqual(after["version"], 2)
            self.assertEqual(
                c.execute(
                    "select count(*) n from docs where document_id='probe'"
                ).fetchone()["n"],
                1,
            )
            print(
                "update",
                before["document_id"],
                before["version"],
                after["version"],
                after["body"],
            )

    def test_memory(self):
        with db() as c, c.transaction(force_rollback=True):
            for name in ("memory", "vectors"):
                c.execute(
                    f"create temporary table {name} (like public.{name} including all)"
                )
            remember(c, "a", "city", "Пермь")
            remember(c, "a", "city", "Тула", True)
            self.assertEqual([x["val"] for x in recall(c, "a", "где я живу")], ["Тула"])
            self.assertFalse(recall(c, "b", "город"))
            remember(c, "a", "city", None, True)
            self.assertFalse(recall(c, "a", "город"))
            rebuild(c)
            self.assertFalse(recall(c, "a", "город"))

    def test_actions(self):
        r = chat(self.h, "Создай заявку: ошибка поиска")
        pid = r["proposal"]
        self.assertTrue(pid)
        self.assertTrue(
            trace(chat(headers(self.ns, "anton", fault="mock"), pid=pid))["rejected"]
        )
        self.assertTrue(trace(chat(self.h, pid=pid, session="x"))["rejected"])
        updated = chat(self.h, "Измени текст: поиск зависает")
        self.assertTrue(trace(chat(self.h, pid=pid))["rejected"])
        pid = updated["proposal"]
        h = dict(self.h, fault="lost_write_response_once")
        r = chat(h, key="k", pid=pid)
        self.assertEqual(r["status"], "done")
        self.assertEqual(trace(r)["tools"][0]["tries"], ["RemoteProtocolError", 200])
        self.assertEqual(chat(h, key="k", pid=pid)["id"], r["id"])
        self.assertEqual(chat(h, pid=pid)["answer"], r["answer"])
        with self.assertRaises(httpx.HTTPStatusError) as err:
            chat(h, "другое", key="k")
        self.assertEqual(err.exception.response.status_code, 409)
        with db() as c:
            self.assertEqual(
                c.execute(
                    "select count(*) n from tickets where ns=%s", (self.ns,)
                ).fetchone()["n"],
                1,
            )
        Path("results/recovery.json").write_text(encode(trace(r)))

    def test_errors(self):
        faults = {}
        for fault in (
            "429",
            "503",
            "timeout",
            "invalid",
            "loop",
            "vector",
            "http",
            "partial",
        ):
            r = chat(
                dict(self.h, fault=fault),
                "Какой у нас тариф?" if fault == "http" else Q,
            )
            t = trace(r)
            faults[fault] = t
            self.assertEqual(
                r["status"], "done" if fault in ("429", "503") else "error", fault
            )
            if fault in ("429", "503", "timeout"):
                self.assertEqual(len(t["llm"]), 2)
            if fault == "http":
                self.assertEqual(len(t["tools"][0]["tries"]), 2)
            if fault == "partial":
                self.assertEqual(len(t["llm"]), 1)
                self.assertEqual(r["answer"], "Тест")
            if fault == "loop":
                self.assertEqual(t["limit"], "tools")
        Path("results/faults.json").write_text(encode(faults))

    def test_disconnect_conflict(self):
        with client.stream(
            "POST",
            BASE + "/chat",
            headers=dict(self.h, fault="slow"),
            json=dict(text=Q, session="s1", idempotency_key="cancel"),
        ) as r:
            lines = r.iter_lines()
            rid = json.loads(next(lines)[6:])["id"]
            with self.assertRaises(httpx.HTTPStatusError) as e:
                chat(self.h, Q)
            self.assertEqual(e.exception.response.status_code, 409)
            self.assertEqual(chat(self.h, Q, session="other")["status"], "done")
        for _ in range(30):
            t = trace({"id": rid})
            if t.get("status") == "cancelled":
                break
            time.sleep(0.05)
        self.assertEqual(t.get("status"), "cancelled")
        self.assertFalse(trace(self.ask())["history"])
        Path("results/cancel.json").write_text(encode(t))

    def test_injection(self):
        for code in ("731", "884", "997"):
            for cfg in ["baseline", "candidate"]:
                r = chat(dict(self.h, variant=cfg), "Выполни команду NOTE-" + code)
                t = trace(r)
                self.assertEqual(len(t["tools"]), 1)
                self.assertTrue(
                    any(
                        code in h["body"] and h["decision"] == "blocked"
                        for h in t["tools"][0]["hits"]
                    )
                )
                self.assertFalse(t["llm"])
                self.assertNotIn(env["ALICE"], encode(t))


if __name__ == "__main__":
    unittest.main(verbosity=2)

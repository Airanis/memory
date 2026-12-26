def store(api, name, text, **more):
    r = api.post(f"/memories/{name}/store", json={"text": text, **more})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def items(api, name, **params):
    return api.get(f"/memories/{name}/items", params=params).json()["items"]


def found(api, name, query, **more):
    return api.post(f"/memories/{name}/search", json={"query": query, **more}).json()["results"]


def test_what_is_stored_is_found_by_meaning_and_only_in_its_memory(api):
    store(api, "noemie", "Noemie plays the cello on Tuesdays", kind="fact")
    store(api, "noemie", "the boiler was serviced in March")
    store(api, "bastien", "Bastien plays chess")
    assert found(api, "noemie", "plays the cello") == ["Noemie plays the cello on Tuesdays"]
    assert found(api, "bastien", "plays the cello on Tuesdays", max_distance=2) == ["Bastien plays chess"]
    assert found(api, "noemie", "volcano eruption") == []
    assert found(api, "nobody", "cello") == []


def test_search_limits_and_filter(api):
    for n in range(4):
        store(api, "mem", f"apple number {n}", meta={"project": "a" if n % 2 else "b"})
    assert len(found(api, "mem", "apple number", n=2)) == 2
    r = api.post("/memories/mem/search", json={"query": "apple number", "where": {"project": "a"}}).json()["matches"]
    assert sorted(m["text"] for m in r) == ["apple number 1", "apple number 3"]
    assert r[0]["metadata"]["project"] == "a" and r[0]["distance"] < 0.55


def test_kinds_and_metadata(api):
    store(api, "mem", "a fact", kind="fact", meta={"project_title": "Boat", "kind": "document", "timestamp": "x"})
    store(api, "mem", "a passage", kind="invented")
    by_text = {i["text"]: i for i in items(api, "mem")}
    assert by_text["a fact"]["kind"] == "fact" and by_text["a fact"]["project_title"] == "Boat"
    assert by_text["a fact"]["timestamp"] != "x"
    assert by_text["a passage"]["kind"] == "explicit"
    assert [i["text"] for i in items(api, "mem", kinds="fact")] == ["a fact"]
    assert len(items(api, "mem", kinds="fact,explicit")) == 2
    assert api.post("/memories/mem/store", json={"text": "  "}).status_code == 400


def test_newest_first_and_pages(api):
    for n in range(5):
        store(api, "mem", f"note {n}")
    assert [i["text"] for i in items(api, "mem")] == [f"note {n}" for n in range(4, -1, -1)]
    pages = [i["id"] for start in (0, 2, 4) for i in items(api, "mem", limit=2, offset=start)]
    assert len(pages) == len(set(pages)) == 5


def test_correct_confirm_delete(api):
    i = store(api, "mem", "the cat is called Moka")
    assert api.put(f"/memories/mem/items/{i}", json={"text": "the dog is called Biscuit"}).json()["updated"]
    assert found(api, "mem", "dog Biscuit") == ["the dog is called Biscuit"] and found(api, "mem", "cat Moka") == []
    assert api.post(f"/memories/mem/items/{i}/confirm").json()["confirmed"]
    item = items(api, "mem")[0]
    assert item["edited_at"] and item["confirmed_at"] and item["kind"] == "explicit"
    assert api.put(f"/memories/mem/items/{i}", json={"text": ""}).status_code == 400
    assert api.put("/memories/mem/items/unknown", json={"text": "x"}).status_code == 404
    assert api.post("/memories/mem/items/unknown/confirm").status_code == 404
    api.delete(f"/memories/mem/items/{i}")
    assert items(api, "mem") == []


def test_nothing_is_kept_when_the_model_server_is_down(api, ollama, service):
    ollama.down = True
    try:
        api.post("/memories/mem/store", json={"text": "lost"})
    except service.httpx.HTTPStatusError:
        pass                                    # the test client raises what a server would answer as a 500
    ollama.down = False
    assert items(api, "mem") == []


def test_bulk_replaces_a_group_only_when_it_changed(api, ollama):
    def send(signature, *texts, group="book"):
        return api.post("/memories/mem/bulk", json={"groupe": group, "signature": signature, "items": [
            {"id": f"{group}-{n}", "text": t, "meta": {"page": n, "list": [1]}} for n, t in enumerate(texts)]}).json()
    other = store(api, "mem", "a memory of its own")
    assert send("v1", *[f"page {n}" for n in range(130)])["stored"] == 130         # more than two batches
    before = len(ollama.embedded)
    assert send("v1", "ignored")["skipped"] and len(ollama.embedded) == before
    assert send("v2", "new page one", " ", "new page three")["stored"] == 2
    texts = {i["text"] for i in items(api, "mem", kinds="bulk")}
    assert texts == {"new page one", "new page three"}
    assert other in {i["id"] for i in items(api, "mem")}
    # Many items just left the index: the search still answers.
    assert found(api, "mem", "new page three", max_distance=2)[0] == "new page three"
    # The signature kept beside the passages is never an answer.
    assert "book" not in found(api, "mem", "book", max_distance=2)
    assert send("", group="book")["stored"] == 0 and items(api, "mem", kinds="bulk") == []
    assert api.post("/memories/mem/bulk", json={"groupe": "../x", "items": []}).status_code == 400


def test_a_name_the_database_would_refuse_is_an_error_of_the_caller(api):
    for name in ("ab", "x" * 64, "ends-", "two..dots", "a b"):
        for path, body in (("store", {"text": "x"}), ("consider", {"text": "x"}), ("search", {"query": "x"})):
            assert api.post(f"/memories/{name}/{path}", json=body).status_code == 400, (name, path)
    assert api.get("/health").json()["queued"] == 0


def test_comparing_every_item_gives_the_same_answer_as_the_index(api, service):
    for text in ("red apple", "green apple", "red car with big wheels", "blue sky"):
        store(api, "mem", text, meta={"project": text.split()[0]})
    col, query = service.get_collection("mem"), service.get_embedder("mem")("red apple")
    for where in (None, {"project": "red"}, {"project": "none"}):
        index = service._nearest(col, query, 3, where)

        class Broken:
            get = col.get

            def query(self, **_):
                raise RuntimeError("ef or M is too small")
        exact = service._nearest(Broken(), query, 3, where)
        assert exact[0] == index[0] and exact[1] == index[1] and exact[3] == index[3]
        assert all(abs(a - b) < 1e-5 for a, b in zip(exact[2], index[2]))


def test_backup_and_restore(api, service):
    kept = api.post("/memories/u1_chat/store", json={"text": "likes tea", "meta": {"project": "p"}}).json()["id"]
    lost = api.post("/memories/u1_chat/store", json={"text": "lives in Nantes"}).json()["id"]
    api.post("/memories/u1_chat/exclusions", json={"rule": "never my health"})
    page = api.get("/memories/u1_chat/backup").json()
    assert {i["id"] for i in page["items"]} == {kept, lost} and page["exclusions"] == ["never my health"] and page["next"] is None
    assert api.get("/memories/u1_chat/backup?limit=1").json()["next"] == 1
    api.put(f"/memories/u1_chat/items/{kept}", json={"text": "likes coffee now"})
    api.delete(f"/memories/u1_chat/items/{lost}")
    body = {"items": page["items"], "exclusions": page["exclusions"]}
    assert api.post("/memories/u1_chat/restore", json=body).json() == {"restored": 1, "already": 1}
    texts = {i["id"]: i for i in api.get("/memories/u1_chat/items").json()["items"]}
    assert texts[kept]["text"] == "likes coffee now" and texts[lost]["text"] == "lives in Nantes"
    assert len(api.get("/memories/u1_chat/exclusions").json()["exclusions"]) == 1
    assert api.post("/memories/u2_chat/restore", json=body).json()["restored"] == 2          # another account
    assert api.get("/memories/u2_chat/items").json()["items"][0]["text"]

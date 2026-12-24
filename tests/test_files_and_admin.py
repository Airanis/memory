import base64

PNG = b"\x89PNG not really"


def document(api, name="mem", data=PNG, **more):
    return api.post(f"/memories/{name}/documents", json={"text": "plan of the garden shed", "mime": "image/png",
                    "file_base64": base64.b64encode(data).decode(), "file_name": "shed.png", **more})


def test_a_document_is_found_and_read_back(api, tmp_path):
    i = document(api, title="Shed", fields={"width": "3 m"}).json()["id"]
    match = api.post("/memories/mem/search", json={"query": "garden shed plan"}).json()["matches"][0]
    assert match["id"] == i and match["title"] == "Shed" and match["fields"] == {"width": "3 m"}
    r = api.get(f"/memories/mem/items/{i}/file")
    assert r.content == PNG and r.headers["content-type"] == "image/png" and "shed.png" in r.headers["content-disposition"]
    assert api.get(f"/memories/other/items/{i}/file").status_code == 404
    assert api.delete(f"/memories/mem/items/{i}").json()["file_deleted"] is True
    assert api.get(f"/memories/mem/items/{i}/file").status_code == 404
    assert not any((tmp_path / "files" / "mem").iterdir())


def test_documents_that_are_refused(api, ollama, service, tmp_path):
    assert document(api, mime="text/html").status_code == 415
    assert document(api, data=b"x" * 1001).status_code == 413
    assert document(api, data=b"").status_code == 400
    assert document(api, text=" ").status_code == 400
    assert document(api, file_base64="***").status_code == 400
    assert document(api, name="a b").status_code == 400
    ollama.down = True
    try:
        document(api)
    except service.httpx.HTTPStatusError:
        pass
    assert not list((tmp_path / "files").rglob("*.png"))          # no file without its memory


def test_a_file_outside_the_memory_is_never_read(api, tmp_path):
    (tmp_path / "files" / "mem").mkdir(parents=True)
    (tmp_path / "files" / "secret.png").write_bytes(b"secret")
    for i in ("..%2Fsecret", "secret", "*"):
        assert api.get(f"/memories/mem/items/{i}/file").status_code == 404


def test_forgetting_a_conversation(api, ollama, service, decided):
    ollama.decisions = [{"store": True, "summary": "from the chat", "reason": ""}]
    decided("mem", "a", source_conversation_id="c1")
    document(api, source_conversation_id="c1")
    api.post("/memories/mem/store", json={"text": "on its own"})
    service._claim_job = lambda: None                              # what follows waits in the queue
    api.post("/memories/mem/consider", json={"text": "b", "source_conversation_id": "c1"})
    api.post("/memories/mem/consider", json={"text": "c", "source_conversation_id": "c2"})
    assert api.delete("/memories/mem/conversations/c1").json() == {"deleted": 2, "files_deleted": 1, "jobs_deleted": 2}    # judged or not
    assert [i["text"] for i in api.get("/memories/mem/items").json()["items"]] == ["on its own"]
    assert api.delete("/memories/never/conversations/c1").json()["deleted"] == 0
    assert "never" not in api.get("/memories").json()["memories"]


def test_renaming_keeps_everything(api, ollama):
    i = document(api, name="old").json()["id"]
    api.post("/memories/old/exclusions", json={"rule": "health"})
    api.post("/memories/taken/store", json={"text": "x"})
    asked = len(ollama.embedded)
    assert api.post("/admin/renommer?ancien=old&nouveau=taken").status_code == 409
    assert api.post("/admin/renommer?ancien=none&nouveau=new").status_code == 404
    assert api.post("/admin/renommer?ancien=old&nouveau=a/b").status_code == 400
    assert api.post("/admin/renommer?ancien=old&nouveau=new").json() == {"renommee": True, "souvenirs": 1}
    assert len(ollama.embedded) == asked                            # the embeddings move, they are not made again
    assert sorted(api.get("/memories").json()["memories"]) == ["new", "taken"]
    assert api.get(f"/memories/new/items/{i}/file").content == PNG
    assert api.post("/memories/new/search", json={"query": "garden shed plan"}).json()["results"]
    assert api.get("/memories/new/exclusions").json()["exclusions"][0]["rule"] == "health"


def test_moving_some_memories(api):
    a, b = (api.post("/memories/main/store", json={"text": t}).json()["id"] for t in ("first", "second"))
    assert api.post("/admin/deplacer", json={"de": "main", "vers": "docs", "ids": [a, "unknown"]}).json() == {"deplaces": 1}
    assert [i["id"] for i in api.get("/memories/main/items").json()["items"]] == [b]
    assert [i["id"] for i in api.get("/memories/docs/items").json()["items"]] == [a]
    d = document(api, name="main").json()["id"]
    assert api.post("/admin/deplacer", json={"de": "main", "vers": "docs", "ids": [d]}).status_code == 400


def test_erasing_everything_must_be_asked_for_in_full(api, tmp_path):
    document(api)
    api.post("/memories/other/store", json={"text": "x"})
    assert api.delete("/memories?name=n").status_code == 400
    assert len(api.get("/memories").json()["memories"]) == 2
    assert api.delete("/memories?confirm=EFFACER-TOUTES-LES-MEMOIRES").json()["total"] == 2
    assert api.get("/memories").json()["memories"] == [] and not (tmp_path / "files").exists()

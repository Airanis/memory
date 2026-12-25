import json
import sqlite3
import time

from fastapi.testclient import TestClient


def keep(summary):
    return {"store": True, "summary": summary, "reason": "lasting"}


def test_a_message_worth_keeping_is_summarised_and_stored(api, ollama, decided):
    ollama.decisions = [keep("Noemie is allergic to nuts")]
    d = decided("mem", "User: by the way I'm allergic to nuts", source_conversation_id="c1", source_message_index=4)
    item = api.get("/memories/mem/items").json()["items"][0]
    assert item["id"] == d["item_id"] and item["text"] == "Noemie is allergic to nuts" and item["kind"] == "llm"
    assert item["raw_text"] == "User: by the way I'm allergic to nuts"
    assert item["source_conversation_id"] == "c1" and item["source_message_index"] == 4
    assert "allergic to nuts" in ollama.prompts[0]


def test_the_rest_is_forgotten(api, decided):
    assert decided("mem", "hello!")["store"] is False
    assert api.get("/memories/mem/items").json()["items"] == []
    assert api.post("/memories/mem/consider", json={"text": " "}).status_code == 400


def test_the_model_sees_this_memory_and_its_exclusions_only(api, ollama, decided):
    ollama.decisions = [keep("Noemie has a cat"), keep("Bastien has a boat")]
    decided("noemie", "cat"), decided("bastien", "boat")
    rule = api.post("/memories/noemie/exclusions", json={"rule": "health"}).json()
    decided("noemie", "third message", criteria="only pets")
    assert "Noemie has a cat" in ollama.prompts[-1] and "Bastien" not in ollama.prompts[-1]
    assert "- health" in ollama.prompts[-1] and "only pets" in ollama.prompts[-1]
    decided("bastien", "fourth message")
    assert "- health" not in ollama.prompts[-1]
    # Another memory's name does not remove it.
    api.delete(f"/memories/bastien/exclusions/{rule['id']}")
    assert [e["rule"] for e in api.get("/memories/noemie/exclusions").json()["exclusions"]] == ["health"]
    api.delete(f"/memories/noemie/exclusions/{rule['id']}")
    assert api.get("/memories/noemie/exclusions").json()["exclusions"] == []
    assert api.post("/memories/noemie/exclusions", json={"rule": " "}).status_code == 400


def test_a_failed_decision_is_tried_again(api, ollama, service):
    for bad in (500, {"store": "yes", "summary": "x", "reason": ""}, {"store": True, "summary": " ", "reason": ""}):
        ollama.decisions = [bad]
        job = api.post("/memories/mem/consider", json={"text": "something"}).json()["job_id"]
        for _ in range(200):
            state = api.get(f"/memories/mem/jobs/{job}").json()
            if state["attempts"]:
                break
            time.sleep(0.05)
        assert state == {"status": "pending", "attempts": 1, "decision": None}
        # Its next try is due now rather than in a few seconds.
        with sqlite3.connect(service.QUEUE_PATH) as db:
            db.execute("UPDATE memory_jobs SET next_attempt_at=0")
        service._queue_wakeup.set()
        for _ in range(200):
            if api.get(f"/memories/mem/jobs/{job}").json()["status"] == "done":
                break
            time.sleep(0.05)
        assert api.get(f"/memories/mem/jobs/{job}").json()["status"] == "done"
    assert api.get("/memories/mem/items").json()["items"] == []


def test_what_was_being_judged_when_the_service_stopped_is_taken_up_again(service, ollama):
    service._init_queue()
    job = service._enqueue("mem", service.ConsiderRequest(text="before the restart"))
    assert service._claim_job()["id"] == job and service._claim_job() is None
    with TestClient(service.app, headers={"Authorization": f"Bearer {service.TOKEN}"}) as api:
        for _ in range(200):
            if api.get(f"/memories/mem/jobs/{job}").json()["status"] == "done":
                break
            time.sleep(0.05)
        assert api.get("/health").json()["queued"] == 0
    assert "before the restart" in ollama.prompts[0]


def test_a_job_is_only_seen_from_its_memory(api, decided):
    job = api.post("/memories/noemie/consider", json={"text": "x"}).json()["job_id"]
    assert api.get(f"/memories/bastien/jobs/{job}").status_code == 404


def test_texts_can_be_replaced_and_every_language_is_complete(tmp_path):
    from texts import SHIPPED, Texts, _flatten
    import tomllib
    keys = {f.stem: set(_flatten(tomllib.loads(f.read_text()))) for f in SHIPPED.glob("*.toml")}
    assert keys["fr"] <= keys["en"]
    (tmp_path / "fr.toml").write_text('criteria = "my own"\n')
    t = Texts("fr", [str(tmp_path)])
    assert t("criteria") == "my own" and "$criteria" not in t("judge.prompt", criteria="C")
    assert json.dumps(t("judge.no_memories"))

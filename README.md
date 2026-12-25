# Airanis Memory

Self-hosted semantic memory service for personal AI assistants. Part of **Airanis**, an AI that runs on your
own hardware: your data never leaves home.

Airanis Memory stores what an assistant should remember about the people it serves (facts, preferences,
documents) in named memories, and finds them again by meaning. It runs next to a local model server (Ollama or
any Ollama-compatible gateway) and needs no cloud service.

## Features

- **Named memories**: one ChromaDB collection per memory (per user, per family, per project…), isolated from
  each other.
- **Semantic search** with local embeddings (default `bge-m3`, multilingual).
- **Automatic triage**: `/consider` asks a local model whether a message contains something worth remembering,
  summarises it and stores it. Decisions are queued in SQLite and processed in the background, so the
  assistant's visible answer is never slowed down.
- **User control**: list, correct, confirm ("still true") and delete memories; exclusions ("never remember
  this").
- **Documents**: store files (plans, manuals, notes) as searchable memories and download them back.
- Bulk import, memory renaming, and a guarded "delete everything" endpoint.
- **Nothing leaves the machine**: ChromaDB telemetry is disabled; the only outbound calls go to your model server.

## Quick start

Ready-made image: `ghcr.io/airanis/memory:0.3` (amd64, arm64). To build it yourself:

```bash
export AIRANIS_MEMORY_TOKEN=$(openssl rand -hex 32)   # keep it: the gateway and the harness need the same
docker build -t airanis-memory .
sudo mkdir -p /srv/airanis/memory/chroma /srv/airanis/memory/files
sudo chown -R 10001:10001 /srv/airanis/memory         # the container runs without root, as user 10001
docker run -d --name airanis-memory --network host \
  -e AIRANIS_MEMORY_TOKEN \
  -e OLLAMA_URL=http://127.0.0.1:11434 \
  -v /srv/airanis/memory/chroma:/data/chroma \
  -v /srv/airanis/memory/files:/data/files \
  airanis-memory
curl http://127.0.0.1:8750/health
```

Coming from an image that ran as root (0.2 and before)? Run the `chown` once, the service stopped.

Pull the models first: `ollama pull bge-m3` (embeddings) and the model set in `FILTER_MODEL` (triage). See
[`docker-compose.example.yml`](docker-compose.example.yml) for a compose setup.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `AIRANIS_MEMORY_TOKEN` | | **Required**, 24 characters at least: the service does not start without it. Every request but `/health` must carry `Authorization: Bearer <token>`. |
| `BIND_HOST` | `127.0.0.1` | Listen address. The service refuses to start on anything but this machine's own address, unless the next variable allows it. |
| `AIRANIS_MEMORY_ALLOW_REMOTE` | | `1` to listen on another address (`0.0.0.0` in a container with its own network, for instance). The token travels in clear: private network only. |
| `PORT` | `8750` | Listen port. |
| `OLLAMA_URL` | `http://localhost:11434` | Ollama, or an Ollama-compatible gateway. |
| `EMBED_MODEL` | `bge-m3` | Embedding model. Changing it requires re-embedding existing memories. |
| `FILTER_MODEL` | `gemma4:26b` | Model that decides what is worth remembering. |
| `CHROMA_PATH` | `/data/chroma` | ChromaDB storage. |
| `QUEUE_PATH` | `$CHROMA_PATH/memory-queue.sqlite3` | Queue of pending triage decisions. |
| `FILES_PATH` | `/data/files` | Stored documents. |
| `MAX_DOCUMENT_BYTES` | 20 MiB | Largest accepted document. |
| `SEARCH_MAX_RESULTS` | `12` | Maximum results per search. |
| `SEARCH_MAX_DISTANCE` | `0.55` | Cosine distance cut-off, calibrated for `bge-m3`. |
| `AIRANIS_LANG` | `en` | Language of the texts sent to the triage model (`texts/en.toml`, `texts/fr.toml`). |
| `AIRANIS_TEXTS_DIRS` | | Folders holding your own `<lang>.toml`, stronger than the shipped texts. |
| `MEMORY_RESTRICTED_EXEMPT` | | Comma-separated fragments of memory names exempt from the optional `judge.restricted` rule (none by default). |

### Texts sent to the model

The triage prompt, the default keeping criteria, the exclusions block and the optional `restricted` rule (empty by default: add your own, applied to every memory not exempted) are in
`texts/<lang>.toml`, not in the code. To change one, copy its key into your own `<lang>.toml` in a folder of
`AIRANIS_TEXTS_DIRS`.

## API overview

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness (the only path without the token). |
| GET | `/memories` | List memories. |
| POST | `/memories/{name}/consider` | Let the model decide whether to remember a message (asynchronous, returns a job). |
| GET | `/memories/{name}/jobs/{job_id}` | Status of a `/consider` decision. |
| POST | `/memories/{name}/store` | Store a text directly. |
| POST | `/memories/{name}/search` | Semantic search. |
| POST | `/memories/{name}/bulk` | Bulk import. |
| GET | `/memories/{name}/items` | List stored items, newest first. |
| PUT / DELETE | `/memories/{name}/items/{id}` | Correct or delete an item. |
| POST | `/memories/{name}/items/{id}/confirm` | Mark an item as still true. |
| GET / POST / DELETE | `/memories/{name}/exclusions[/{id}]` | Things never to remember. |
| POST | `/memories/{name}/documents` | Store a document. |
| GET | `/memories/{name}/items/{id}/file` | Download a stored document. |
| POST | `/admin/renommer?ancien=&nouveau=` | Rename a memory (local administration). |
| DELETE | `/memories?confirm=EFFACER-TOUTES-LES-MEMOIRES` | Delete all memories. |

FastAPI serves the full interactive documentation at `/docs`.

Prompts and code comments are currently in French; translations are welcome.

## Security

- **Never expose this service.** Whoever holds its token reads and erases every memory: the token belongs to the gateway
  and the harness only, which decide who may read what. The service listens on `127.0.0.1` and refuses any other address
  without `AIRANIS_MEMORY_ALLOW_REMOTE=1`.
- **Coming from 0.2 or earlier**: put one `AIRANIS_MEMORY_TOKEN` in the environment of the memory, the gateway and the
  harness, and `token_env = "AIRANIS_MEMORY_TOKEN"` in the gateway's `[routes.memory]`. Update the harness first or at the
  same time: an older one does not send the token.
- **Never run or expose a ChromaDB server.** Airanis Memory uses ChromaDB as an embedded library
  (`PersistentClient`): no ChromaDB port is opened, and none is needed. The version used (0.6.3) has published
  vulnerabilities without a fix: CVE-2026-45833 (critical, code injection), CVE-2026-45830 and CVE-2026-45831 (high,
  access control); all three are in its server. Do not start `chroma run` on the storage folder, and keep that folder readable by this service only.
- `orjson` 3.13.0, installed with ChromaDB, also has published vulnerabilities without a fix (CVE-2026-120506,
  critical; CVE-2026-111182, CVE-2026-111186, CVE-2026-111189). Rebuild the image when fixed versions come out.

## Development

```sh
pip install -r requirements.txt pytest
python -m pytest
```

The tests run the real service (ChromaDB, queue, files) in a temporary folder, with a small stand-in for Ollama: no
model needed.

## Changelog

The changes of all the services: [CHANGELOG.md](https://github.com/Airanis/harness/blob/main/CHANGELOG.md) in harness.

## Disclaimer

Airanis is free software made by an individual, provided "as is", without warranty of any kind, as its
[license](LICENSE) states (sections 7 and 8). You run it, and you are responsible for how you use it.

- **An AI can be wrong.** Check important information, above all medical, legal or financial. Never rely on it in an
  emergency.
- **Third-party APIs.** With one, your messages go to that provider, under its terms and at your expense, with your own
  API key. Anonymization reduces what is sent; it is not infallible. The `child` profile is refused when the model is a
  third-party API.
- **Not affiliated.** Names such as Claude, Anthropic, OpenAI, Google or Android belong to their owners and are cited
  only to describe compatibility. Airanis is neither affiliated with nor endorsed by them.

Privacy: <https://airanis.org/legal.html#app-privacy>.

## License

Copyright 2026 Vincent (airanis.org).

Licensed under the [Apache License, Version 2.0](LICENSE). You may use, modify and redistribute this software,
including in commercial or closed-source products, provided you keep the license, the copyright notice and the
[`NOTICE`](NOTICE) file (which credits the original author) in any redistributed version.

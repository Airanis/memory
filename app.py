"""Service de mémoire sémantique mutualisé — plusieurs mémoires nommées, chacune une collection
ChromaDB séparée, embeddings via Ollama (bge-m3). Service HTTP
réutilisable par tous les clients (applications, passerelles, services).

Un seul socle technique pour toutes les mémoires (Chroma + bge-m3) : get_embedder() et
get_collection() sont les deux points d'indirection qui permettraient un jour un backend différent
par mémoire (autre modèle d'embedding, autre store) sans changer l'API HTTP.
"""
import asyncio
import base64
import binascii
import hmac
import ipaddress
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import chromadb
import chromadb.config
import httpx
import numpy as np                      # installed with chromadb
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from texts import T

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("memory-service")
# Télémétrie désactivée (voir get_client) : ChromaDB appelle quand même son client PostHog, qui plante sans rien
# envoyer avec les versions récentes de posthog. On fait taire ces erreurs sans conséquence.
logging.getLogger("chromadb.telemetry.product.posthog").setLevel(logging.CRITICAL)

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
# bge-m3 (multilingue) : nomic-embed-text ne séparait pas pertinent et hors sujet en français
# (écart de 0,003 sur un cas réel).
EMBED_MODEL = os.getenv("EMBED_MODEL", "bge-m3")
FILTER_MODEL = os.getenv("FILTER_MODEL", "gemma4:26b")
CHROMA_PATH = Path(os.getenv("CHROMA_PATH", "/data/chroma"))
QUEUE_PATH = Path(os.getenv("QUEUE_PATH", str(CHROMA_PATH / "memory-queue.sqlite3")))
# Documents en mémoire : fichier (image, PDF) rattaché à un souvenir de type « document ».
# Plans, licences, notices… : pas de documents sensibles, donc ni chiffrement ni date d'expiration.
FILES_PATH = Path(os.getenv("FILES_PATH", "/data/files"))
MAX_DOCUMENT_BYTES = int(os.getenv("MAX_DOCUMENT_BYTES", str(20 * 1024 * 1024)))
DOCUMENT_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
                  "application/pdf": ".pdf"}
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,180}$")
SEARCH_MAX_RESULTS = int(os.getenv("SEARCH_MAX_RESULTS", "12"))
SEARCH_MAX_DISTANCE = float(os.getenv("SEARCH_MAX_DISTANCE", "0.55"))  # calibré pour bge-m3

# Texts sent to the model (criteria, decision prompt) live in texts/<lang>.toml.
DEFAULT_CRITERIA = T("criteria")
# Memories whose name contains one of these fragments are exempt from the "restricted" rule of the texts file.
RESTRICTED_EXEMPT = [x.strip().lower() for x in os.getenv("MEMORY_RESTRICTED_EXEMPT", "").split(",") if x.strip()]

# The service's own lock: whoever reaches it could otherwise read and erase every memory. Shared with the gateway and
# the harness, the only ones meant to call it.
TOKEN = os.getenv("AIRANIS_MEMORY_TOKEN", "").strip()
MIN_TOKEN = 24


def token_problem(token: str) -> str:
    """Why the service must not start with this token; empty when it may."""
    if len(token) < MIN_TOKEN:
        return (f"AIRANIS_MEMORY_TOKEN is missing or shorter than {MIN_TOKEN} characters: set it to a long random value, "
                "shared with the gateway and the harness, e.g. openssl rand -hex 32")
    return ""


def host_problem(host: str, allow_remote: bool) -> str:
    """Why the service must not listen on this address; empty when it may."""
    try:
        local = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:                       # a name, or empty (every address)
        local = False
    if local or allow_remote:
        return ""
    return (f"BIND_HOST={host!r} is not this machine only: keep 127.0.0.1, or set AIRANIS_MEMORY_ALLOW_REMOTE=1 if other "
            "machines or containers must reach the memory (the token then travels in clear: private network only)")


_client: Optional[chromadb.ClientAPI] = None
_queue_lock = threading.Lock()
_queue_wakeup: Optional[asyncio.Event] = None
_worker_task: Optional[asyncio.Task] = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _queue_wakeup, _worker_task
    if problem := token_problem(TOKEN):      # also when started by uvicorn itself
        raise RuntimeError(problem)
    _init_queue()
    _queue_wakeup = asyncio.Event()
    _worker_task = asyncio.create_task(_queue_worker(), name="memory-queue-worker")
    try:
        yield
    finally:
        if _worker_task:
            _worker_task.cancel()
            with suppress(asyncio.CancelledError):
                await _worker_task


app = FastAPI(title="memory-service", lifespan=lifespan)


@app.middleware("http")
async def require_token(request: Request, call_next):
    """Everything but /health needs the token, the documentation pages too."""
    if request.url.path != "/health":
        scheme, _, given = request.headers.get("authorization", "").partition(" ")
        if not TOKEN or scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), TOKEN.encode()):
            return JSONResponse({"detail": "service token required"}, 401, headers={"WWW-Authenticate": "Bearer"})
    return await call_next(request)


def get_client() -> chromadb.ClientAPI:
    global _client
    if _client is None:
        CHROMA_PATH.mkdir(parents=True, exist_ok=True)
        # Aucune télémétrie : ChromaDB envoie par défaut des événements anonymes à PostHog. Rien ne doit sortir de la
        # machine (principe d'Airanis).
        _client = chromadb.PersistentClient(path=str(CHROMA_PATH), settings=chromadb.config.Settings(anonymized_telemetry=False))
        logger.info("ChromaDB pret (%s)", CHROMA_PATH)
    return _client


# What ChromaDB takes as a collection name (two dots in a row are refused too).
_MEMORY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,61}[A-Za-z0-9]")


def _check_name(name: str) -> None:
    """A name ChromaDB would refuse is the caller's mistake (400), not a failure to try again later."""
    if not _MEMORY_NAME.fullmatch(name) or ".." in name:
        raise HTTPException(400, "invalid memory name")


def get_collection(name: str):
    """Point d'indirection : une seule DB (Chroma) pour l'instant, mais c'est ici qu'un backend
    different par nom de memoire serait branche plus tard."""
    _check_name(name)
    return get_client().get_or_create_collection(name=name, metadata={"hnsw:space": "cosine"})


def get_embedder(name: str):
    """Point d'indirection equivalent pour le modele d'embedding (ignore `name` pour l'instant,
    toujours EMBED_MODEL via Ollama)."""
    def _embed(text: str) -> list[float]:
        resp = httpx.post(
            f"{OLLAMA_URL}/api/embeddings",
            json={"model": EMBED_MODEL, "prompt": text},
            timeout=15.0,
        )
        resp.raise_for_status()
        return resp.json()["embedding"]
    return _embed


def _queue_connection() -> sqlite3.Connection:
    QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(QUEUE_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def _init_queue() -> None:
    with _queue_lock, _queue_connection() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS memory_jobs (
                id TEXT PRIMARY KEY,
                memory_name TEXT NOT NULL,
                text TEXT NOT NULL,
                criteria TEXT NOT NULL,
                source_url TEXT NOT NULL DEFAULT '',
                source_conversation_id TEXT NOT NULL DEFAULT '',
                source_message_index INTEGER,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                decision TEXT,
                error TEXT
            )
        """)
        # Règles « ne plus mémoriser ce type d'information », par mémoire, injectées dans le filtre.
        db.execute("""
            CREATE TABLE IF NOT EXISTS memory_exclusions (
                id TEXT PRIMARY KEY,
                memory_name TEXT NOT NULL,
                rule TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        db.execute("UPDATE memory_jobs SET status='pending' WHERE status='processing'")


def _enqueue(name: str, body: "ConsiderRequest") -> str:
    job_id = str(uuid.uuid4())
    with _queue_lock, _queue_connection() as db:
        db.execute(
            """INSERT INTO memory_jobs
               (id, memory_name, text, criteria, source_url, source_conversation_id,
                source_message_index, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (job_id, name, body.text, body.criteria or DEFAULT_CRITERIA, body.source_url or "",
             body.source_conversation_id or "", body.source_message_index,
             datetime.now(timezone.utc).isoformat()),
        )
    if _queue_wakeup:
        _queue_wakeup.set()
    return job_id


def _claim_job():
    with _queue_lock, _queue_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT * FROM memory_jobs
               WHERE status='pending' AND next_attempt_at <= ?
               ORDER BY created_at LIMIT 1""",
            (datetime.now(timezone.utc).timestamp(),),
        ).fetchone()
        if row:
            db.execute("UPDATE memory_jobs SET status='processing' WHERE id=?", (row["id"],))
        db.commit()
        return dict(row) if row else None


def _finish_job(job_id: str, decision: str) -> None:
    with _queue_lock, _queue_connection() as db:
        db.execute(
            """UPDATE memory_jobs SET status='done', decision=?, completed_at=?, error=NULL
               WHERE id=?""",
            (decision, datetime.now(timezone.utc).isoformat(), job_id),
        )


def _retry_job(job: dict, exc: Exception) -> None:
    attempts = int(job["attempts"]) + 1
    delay = min(300, 5 * (2 ** min(attempts - 1, 6)))
    with _queue_lock, _queue_connection() as db:
        db.execute(
            """UPDATE memory_jobs SET status='pending', attempts=?, next_attempt_at=?, error=?
               WHERE id=?""",
            (attempts, datetime.now(timezone.utc).timestamp() + delay, str(exc)[:1000], job["id"]),
        )
    logger.warning("Memoire %s : tache %s reprogrammee dans %ss (%s)",
                   job["memory_name"], job["id"], delay, exc)


def _exclusions(name: str) -> list[dict]:
    with _queue_lock, _queue_connection() as db:
        rows = db.execute(
            "SELECT id, rule, created_at FROM memory_exclusions WHERE memory_name=? ORDER BY created_at",
            (name,),
        ).fetchall()
    return [dict(row) for row in rows]


def _generated_summaries(name: str) -> list[str]:
    col = get_collection(name)
    if col.count() == 0:
        return []
    result = col.get(include=["documents", "metadatas"])
    docs = result.get("documents") or []
    metas = result.get("metadatas") or []
    return [docs[i] for i in range(len(docs))
            if i < len(metas) and (metas[i] or {}).get("kind") == "llm"]


async def _judge_and_summarize(job: dict) -> dict:
    existing = await asyncio.to_thread(_generated_summaries, job["memory_name"])
    memory_block = "\n".join(f"- {item}" for item in existing) or T("judge.no_memories")
    exclusions = await asyncio.to_thread(_exclusions, job["memory_name"])
    exclusion_block = T("judge.exclusions", rules="\n".join(f"- {e['rule']}" for e in exclusions)) if exclusions else ""
    exempt = any(m in job["memory_name"].lower() for m in RESTRICTED_EXEMPT)
    restricted_block = "" if exempt else T("judge.restricted")
    prompt = T("judge.prompt", criteria=job["criteria"], exclusions=exclusion_block, restricted=restricted_block,
               memories=memory_block, exchange=job["text"][:12000])
    schema = {
        "type": "object",
        "properties": {
            "store": {"type": "boolean"},
            "summary": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": ["store", "summary", "reason"],
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(7200.0, connect=10.0)) as client:
        response = await client.post(
            f"{OLLAMA_URL}/api/generate",
            json={
                "model": FILTER_MODEL, "prompt": prompt, "stream": False, "think": False,
                "format": schema, "keep_alive": "1h",
                "options": {"num_ctx": 24576, "num_predict": 500, "temperature": 0},
            },
        )
    response.raise_for_status()
    decision = json.loads(response.json().get("response", ""))
    if not isinstance(decision.get("store"), bool):
        raise ValueError("decision LLM sans booleen store")
    decision["summary"] = str(decision.get("summary", "")).strip()
    if decision["store"] and not decision["summary"]:
        raise ValueError("decision LLM positive sans resume")
    return decision


async def _process_job(job: dict) -> None:
    decision = await _judge_and_summarize(job)
    if decision["store"]:
        # L'id du souvenir créé est gardé dans la décision : le client l'affiche (« Ajouté à la
        # mémoire ») et peut ensuite le corriger ou le supprimer.
        decision["item_id"] = await asyncio.to_thread(
            _store, job["memory_name"], job["text"], summary=decision["summary"], kind="llm",
            source_url=job["source_url"],
            source_conversation_id=job["source_conversation_id"],
            source_message_index=job["source_message_index"],
        )
    await asyncio.to_thread(_finish_job, job["id"], json.dumps(decision, ensure_ascii=False))


async def _queue_worker() -> None:
    while True:
        job = await asyncio.to_thread(_claim_job)
        if job:
            try:
                await _process_job(job)
            except asyncio.CancelledError:
                await asyncio.to_thread(_retry_job, job, RuntimeError("service redemarre"))
                raise
            except Exception as exc:
                await asyncio.to_thread(_retry_job, job, exc)
            continue
        if _queue_wakeup:
            _queue_wakeup.clear()
            try:
                await asyncio.wait_for(_queue_wakeup.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass


class ConsiderRequest(BaseModel):
    text: str
    criteria: Optional[str] = None
    source_url: Optional[str] = None
    source_conversation_id: Optional[str] = None
    source_message_index: Optional[int] = None


class StoreRequest(BaseModel):
    text: str
    # « explicit » : extrait de document de la bibliothèque (défaut, historique) ; « fact » : souvenir
    # dicté ou tapé par l'utilisateur (capture rapide), classé avec les souvenirs.
    kind: str = "explicit"
    # « synthesis » : ce qu'une synthèse des mémoires de projets retient pour la mémoire principale ;
    # meta : quelques métadonnées courtes en plus (le projet d'où vient le souvenir).
    meta: dict = {}


class MoveRequest(BaseModel):
    de: str
    vers: str
    ids: list[str]


class SearchRequest(BaseModel):
    query: str
    n: int = SEARCH_MAX_RESULTS
    max_distance: Optional[float] = None
    where: Optional[dict] = None          # filtre Chroma sur les métadonnées (index de livres)


class BulkItem(BaseModel):
    id: str
    text: str
    meta: dict = {}


class BulkRequest(BaseModel):
    """Index en masse (par exemple des livres découpés par un MCP) : passages déjà découpés, avec leurs métadonnées.
    `groupe` + `signature` : si la signature enregistrée pour ce groupe est la même, rien n'est recalculé ;
    sinon les éléments du groupe (métadonnée `groupe`) sont remplacés."""
    items: list[BulkItem]
    groupe: str
    signature: str = ""


@app.post("/admin/renommer")
def renommer(ancien: str, nouveau: str):
    """Renomme une mémoire : souvenirs avec leurs
    embeddings et métadonnées, fichiers des documents, exclusions et tâches en attente. Hors de /memories : la
    gateway ne relaie que /memories/…, cette route reste aux services locaux. Refusé si la cible a déjà du contenu."""
    if not _SAFE_NAME.fullmatch(ancien) or not _SAFE_NAME.fullmatch(nouveau) or ancien == nouveau:
        raise HTTPException(400, "nom de mémoire invalide")
    noms = {c if isinstance(c, str) else c.name for c in get_client().list_collections()}
    if ancien not in noms:
        raise HTTPException(404, "mémoire inconnue")
    cible = get_collection(nouveau)
    if cible.count():
        raise HTTPException(409, "la mémoire cible n'est pas vide")
    source = get_client().get_collection(name=ancien)
    data = source.get(include=["embeddings", "documents", "metadatas"])
    ids = data.get("ids") or []
    for i in range(0, len(ids), 200):
        cible.add(ids=ids[i:i + 200], embeddings=[[float(x) for x in e] for e in data["embeddings"][i:i + 200]],
                  documents=list(data["documents"][i:i + 200]), metadatas=list(data["metadatas"][i:i + 200]))
    if (FILES_PATH / ancien).is_dir():
        (FILES_PATH / ancien).rename(FILES_PATH / nouveau)
    with _queue_lock, _queue_connection() as db:
        db.execute("UPDATE memory_exclusions SET memory_name=? WHERE memory_name=?", (nouveau, ancien))
        db.execute("UPDATE memory_jobs SET memory_name=? WHERE memory_name=?", (nouveau, ancien))
    get_client().delete_collection(name=ancien)
    logger.info("Memoire %r renommee en %r (%d souvenirs)", ancien, nouveau, len(ids))
    return {"renommee": True, "souvenirs": len(ids)}


@app.post("/admin/deplacer")
def deplacer(body: MoveRequest):
    """Déplace des souvenirs d'une mémoire à une autre, avec leurs embeddings et métadonnées (les
    extraits de documents sortis de la mémoire principale). Hors de /memories, comme /admin/renommer : la gateway ne
    le relaie pas. Les fichiers des documents ne suivent pas : réservé aux extraits et souvenirs sans fichier."""
    if not _SAFE_NAME.fullmatch(body.de) or not _SAFE_NAME.fullmatch(body.vers) or body.de == body.vers:
        raise HTTPException(400, "nom de mémoire invalide")
    source = get_collection(body.de)
    data = source.get(ids=list(body.ids), include=["embeddings", "documents", "metadatas"])
    ids = data.get("ids") or []
    if any((m or {}).get("kind") == "document" for m in data.get("metadatas") or []):
        raise HTTPException(400, "un document avec fichier ne se déplace pas ainsi")
    cible = get_collection(body.vers)
    for i in range(0, len(ids), 200):
        cible.upsert(ids=ids[i:i + 200], embeddings=[[float(x) for x in e] for e in data["embeddings"][i:i + 200]],
                     documents=list(data["documents"][i:i + 200]), metadatas=list(data["metadatas"][i:i + 200]))
    if ids:
        source.delete(ids=ids)
    logger.info("Memoire %r -> %r : %d souvenirs deplaces", body.de, body.vers, len(ids))
    return {"deplaces": len(ids)}


@app.get("/health")
def health():
    with _queue_lock, _queue_connection() as db:
        queued = db.execute("SELECT COUNT(*) FROM memory_jobs WHERE status != 'done'").fetchone()[0]
    return {"ok": True, "queued": queued, "filter_model": FILTER_MODEL, "version": os.getenv("AIRANIS_VERSION", "")}


@app.get("/memories")
def list_memories():
    # Depuis Chroma v0.6, list_collections() renvoie directement les noms (plus des objets
    # Collection avec .name) — cf. https://docs.trychroma.com/deployment/migration
    return {"memories": get_client().list_collections()}


@app.delete("/memories")
def clear_memories(confirm: str = ""):
    """Efface TOUTES les mémoires de tous les utilisateurs. Exige ?confirm=EFFACER-TOUTES-LES-MEMOIRES
    un appel `DELETE /memories?name=…` pris pour la suppression d'une seule
    mémoire effacerait tout."""
    if confirm != "EFFACER-TOUTES-LES-MEMOIRES":
        raise HTTPException(400, "Efface toutes les mémoires : ajoute ?confirm=EFFACER-TOUTES-LES-MEMOIRES. "
                                 "Pour une seule mémoire, supprime ses souvenirs un par un.")
    names = list(get_client().list_collections())
    counts = {}
    for name in names:
        col = get_client().get_collection(name=name)
        counts[name] = col.count()
        get_client().delete_collection(name=name)
    with _queue_lock, _queue_connection() as db:
        db.execute("DELETE FROM memory_jobs")
    if FILES_PATH.is_dir():
        shutil.rmtree(FILES_PATH, ignore_errors=True)
    return {"deleted": counts, "total": sum(counts.values())}


@app.post("/memories/{name}/consider")
async def consider(name: str, body: ConsiderRequest):
    if not body.text.strip():
        raise HTTPException(400, "text vide")
    _check_name(name)                     # the queue would try it again for ever
    job_id = await asyncio.to_thread(_enqueue, name, body)
    return {"queued": True, "job_id": job_id}


@app.post("/memories/{name}/store")
def store(name: str, body: StoreRequest):
    if not body.text.strip():
        raise HTTPException(400, "text vide")
    extra = {str(k)[:40]: str(v)[:200] for k, v in (body.meta or {}).items() if str(k) not in ("timestamp", "kind")}
    item_id = _store(name, body.text, kind=body.kind if body.kind in ("explicit", "fact", "synthesis") else "explicit",
                     extra=dict(list(extra.items())[:8]))
    return {"stored": True, "id": item_id}


def _store(name: str, text: str, *, summary: Optional[str] = None, kind: str = "explicit",
           source_url: str = "", source_conversation_id: str = "",
           source_message_index: Optional[int] = None, extra: Optional[dict] = None,
           item_id: Optional[str] = None) -> str:
    col = get_collection(name)
    embed = get_embedder(name)
    timestamp = datetime.now(timezone.utc).isoformat()
    item_id = item_id or str(uuid.uuid4())
    document = summary or text
    metadata = {"timestamp": timestamp, "kind": kind}
    # Le document explicite (bibliotheque) contient deja le texte integral. Seul un souvenir LLM
    # remplace son document par le resume et a donc besoin de conserver la source separement.
    if summary is not None:
        metadata["raw_text"] = text
    if source_url:
        metadata["source_url"] = source_url
    if source_conversation_id:
        metadata["source_conversation_id"] = source_conversation_id
    if source_message_index is not None:
        metadata["source_message_index"] = int(source_message_index)
    metadata.update(extra or {})
    col.add(
        ids=[item_id],
        embeddings=[embed(document)],
        documents=[document],
        metadatas=[metadata],
    )
    logger.info("Memoire %r : stocke %r", name, document[:80])
    return item_id


def _nearest(col, vector: list[float], n: int, where: Optional[dict]):
    """The n nearest items: ids, texts, cosine distances, metadata."""
    filtered = {"where": where} if where else {}
    try:
        found = col.query(query_embeddings=[vector], n_results=n, include=["documents", "distances", "metadatas"], **filtered)
        return found["ids"][0], found["documents"][0], found["distances"][0], found["metadatas"][0]
    except RuntimeError as exc:
        # The index (hnswlib) gives up when many items were just deleted, a book indexed again for instance: every
        # item is compared instead, slower and exact.
        logger.warning("Index search failed, comparing every item: %s", exc)
    data = col.get(include=["embeddings", "documents", "metadatas"], **filtered)
    if not data["ids"]:
        return [], [], [], []
    vectors, query = np.asarray(data["embeddings"], dtype=np.float32), np.asarray(vector, dtype=np.float32)
    norms = np.linalg.norm(vectors, axis=1) * np.linalg.norm(query)
    distances = 1 - (vectors @ query) / np.where(norms == 0, 1, norms)
    order = np.argsort(distances, kind="stable")[:n]
    return ([data["ids"][i] for i in order], [data["documents"][i] for i in order], [float(distances[i]) for i in order],
            [data["metadatas"][i] for i in order])


@app.post("/memories/{name}/search")
def search(name: str, body: SearchRequest):
    col = get_collection(name)
    total = col.count()
    if total == 0:
        return {"results": []}
    embed = get_embedder(name)
    candidate_count = min(max(1, body.n), total, SEARCH_MAX_RESULTS)
    ids, docs, distances, metas = _nearest(col, embed(body.query), candidate_count, body.where)
    threshold = body.max_distance if body.max_distance is not None else SEARCH_MAX_DISTANCE
    matches = [{
                "id": ids[i],
                "text": docs[i],
                "distance": distances[i],
                "kind": (metas[i] or {}).get("kind", "legacy"),
                "timestamp": (metas[i] or {}).get("timestamp"),
                "source_url": (metas[i] or {}).get("source_url", ""),
                "source_conversation_id": (metas[i] or {}).get("source_conversation_id", ""),
                "source_message_index": (metas[i] or {}).get("source_message_index"),
                **_document_fields(metas[i]),
                "metadata": metas[i] or {},
                }
               for i in range(len(docs)) if distances[i] <= threshold and (metas[i] or {}).get("kind") != "signature"]
    return {"results": [match["text"] for match in matches], "matches": matches}


BULK_LOT = 61


@app.post("/memories/{name}/bulk")
def bulk(name: str, body: BulkRequest):
    if not _SAFE_NAME.match(body.groupe):
        raise HTTPException(400, "groupe invalide")
    col = get_collection(name)
    sig_id = f"__signature__{body.groupe}"
    if body.signature:
        old = col.get(ids=[sig_id], include=["metadatas"])
        if old["ids"] and (old["metadatas"][0] or {}).get("signature") == body.signature:
            return {"skipped": True, "groupe": body.groupe}
    col.delete(where={"groupe": body.groupe})
    items = [i for i in body.items if i.text.strip()]
    for k in range(0, len(items), BULK_LOT):
        lot = items[k:k + BULK_LOT]
        resp = httpx.post(f"{OLLAMA_URL}/api/embed", json={"model": EMBED_MODEL, "input": [i.text for i in lot]},
                          timeout=300.0)
        resp.raise_for_status()
        metas = [{**{key: v for key, v in i.meta.items() if isinstance(v, (str, int, float, bool))},
                  "groupe": body.groupe, "kind": "bulk"} for i in lot]
        col.upsert(ids=[i.id for i in lot], embeddings=resp.json()["embeddings"],
                   documents=[i.text for i in lot], metadatas=metas)
    if body.signature:
        col.upsert(ids=[sig_id], embeddings=[get_embedder(name)(body.groupe)], documents=[body.groupe],
                   metadatas=[{"groupe": f"__signature__", "signature": body.signature, "kind": "signature"}])
    logger.info("Memoire %r : groupe %r indexe (%d passages)", name, body.groupe, len(items))
    return {"stored": len(items), "groupe": body.groupe}


@app.get("/memories/{name}/jobs/{job_id}")
def job_status(name: str, job_id: str):
    """État d'une décision /consider : pending/processing, puis done avec store/summary/item_id."""
    with _queue_lock, _queue_connection() as db:
        row = db.execute(
            "SELECT status, decision, attempts FROM memory_jobs WHERE id=? AND memory_name=?",
            (job_id, name),
        ).fetchone()
    if not row:
        raise HTTPException(404, "tache inconnue")
    decision = json.loads(row["decision"]) if row["decision"] else None
    return {"status": row["status"], "attempts": row["attempts"], "decision": decision}


class UpdateItemRequest(BaseModel):
    text: str


@app.put("/memories/{name}/items/{item_id}")
def update_item(name: str, item_id: str, body: UpdateItemRequest):
    """Correction d'un souvenir par l'utilisateur : nouveau texte et nouvel embedding."""
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "text vide")
    col = get_collection(name)
    existing = col.get(ids=[item_id], include=["metadatas"])
    if not existing.get("ids"):
        raise HTTPException(404, "souvenir inconnu")
    metadata = dict((existing.get("metadatas") or [{}])[0] or {})
    metadata["edited_at"] = datetime.now(timezone.utc).isoformat()
    col.update(ids=[item_id], documents=[text], embeddings=[get_embedder(name)(text)], metadatas=[metadata])
    return {"updated": True, "id": item_id}


@app.post("/memories/{name}/items/{item_id}/confirm")
def confirm_item(name: str, item_id: str):
    """« Toujours vrai » : l'utilisateur confirme un souvenir (métadonnée confirmed_at, texte et
    embedding inchangés). Il ne sera plus proposé à la revalidation avant un moment."""
    col = get_collection(name)
    existing = col.get(ids=[item_id], include=["metadatas"])
    if not existing.get("ids"):
        raise HTTPException(404, "souvenir inconnu")
    metadata = dict((existing.get("metadatas") or [{}])[0] or {})
    metadata["confirmed_at"] = datetime.now(timezone.utc).isoformat()
    col.update(ids=[item_id], metadatas=[metadata])
    return {"confirmed": True, "id": item_id, "confirmed_at": metadata["confirmed_at"]}


class ExclusionRequest(BaseModel):
    rule: str


@app.get("/memories/{name}/exclusions")
def list_exclusions(name: str):
    return {"exclusions": _exclusions(name)}


@app.post("/memories/{name}/exclusions")
def add_exclusion(name: str, body: ExclusionRequest):
    rule = body.rule.strip()[:500]
    if not rule:
        raise HTTPException(400, "regle vide")
    exclusion_id = str(uuid.uuid4())
    with _queue_lock, _queue_connection() as db:
        db.execute(
            "INSERT INTO memory_exclusions (id, memory_name, rule, created_at) VALUES (?, ?, ?, ?)",
            (exclusion_id, name, rule, datetime.now(timezone.utc).isoformat()),
        )
    return {"id": exclusion_id, "rule": rule}


@app.delete("/memories/{name}/exclusions/{exclusion_id}")
def delete_exclusion(name: str, exclusion_id: str):
    with _queue_lock, _queue_connection() as db:
        db.execute("DELETE FROM memory_exclusions WHERE id=? AND memory_name=?", (exclusion_id, name))
    return {"deleted": True}


@app.get("/memories/{name}/items")
def list_items(name: str, limit: int = 200, offset: int = 0, kinds: str = ""):
    """Contenu brut d'une memoire, pour l'afficher (ex. depuis une app) — pas de recherche
    semantique ici, juste tout ce qui est stocke, le plus recent en premier (dans la page).
    offset : pages suivantes ; kinds : « llm,fact,explicit » pour ne lister que ces sortes."""
    col = get_collection(name)
    total = col.count()
    if total == 0:
        return {"items": []}
    wanted = [k for k in kinds.split(",") if k.strip()]
    where = ({"kind": wanted[0]} if len(wanted) == 1 else {"kind": {"$in": wanted}}) if wanted else None
    result = col.get(limit=max(1, min(limit, 1000)), offset=max(0, offset), where=where,
                     include=["documents", "metadatas"])
    ids = result.get("ids") or []
    docs = result.get("documents") or []
    metas = result.get("metadatas") or []
    items = [
        {
            "id": ids[i],
            "text": docs[i] if i < len(docs) else "",
            "timestamp": (metas[i] or {}).get("timestamp") if i < len(metas) else None,
            "kind": (metas[i] or {}).get("kind", "legacy") if i < len(metas) else "legacy",
            "raw_text": (metas[i] or {}).get("raw_text", "") if i < len(metas) else "",
            "source_url": (metas[i] or {}).get("source_url", "") if i < len(metas) else "",
            "source_conversation_id": (metas[i] or {}).get("source_conversation_id", "") if i < len(metas) else "",
            "source_message_index": (metas[i] or {}).get("source_message_index") if i < len(metas) else None,
            # Mémoire visible : dernière correction et dernière confirmation par
            # l'utilisateur, pour proposer de revalider les souvenirs anciens.
            "edited_at": (metas[i] or {}).get("edited_at") if i < len(metas) else None,
            "confirmed_at": (metas[i] or {}).get("confirmed_at") if i < len(metas) else None,
            "project": (metas[i] or {}).get("project", "") if i < len(metas) else "",
            "groupe": (metas[i] or {}).get("groupe", "") if i < len(metas) else "",
            "signature": (metas[i] or {}).get("signature", "") if i < len(metas) else "",
            "project_title": (metas[i] or {}).get("project_title", "") if i < len(metas) else "",
            **_document_fields(metas[i] if i < len(metas) else None),
        }
        for i in range(len(ids))
    ]
    items.sort(key=lambda it: it["timestamp"] or it["id"], reverse=True)
    return {"items": items}


@app.get("/memories/{name}/backup")
def backup(name: str, limit: int = 500, offset: int = 0):
    """Une page de la mémoire telle quelle (textes et métadonnées, sans les vecteurs : /restore les recalcule), pour la
    sauvegarde d'un compte. Les règles d'oubli viennent avec la première page ; le fichier d'un document, par /items/{id}/file."""
    limit, offset = max(1, min(limit, 1000)), max(0, offset)
    page = get_collection(name).get(limit=limit, offset=offset, include=["documents", "metadatas"])
    items = [{"id": i, "text": d or "", "meta": m or {}} for i, d, m in zip(page["ids"], page["documents"], page["metadatas"])]
    return {"items": items, "exclusions": [e["rule"] for e in _exclusions(name)] if offset == 0 else [],
            "next": offset + limit if len(items) == limit else None}


class RestoreItem(BaseModel):
    id: str
    text: str
    meta: dict = {}
    file_base64: str = ""


class RestoreRequest(BaseModel):
    items: list[RestoreItem] = []
    exclusions: list[str] = []


@app.post("/memories/{name}/restore")
def restore(name: str, body: RestoreRequest):
    """Remet ce qui manque d'une sauvegarde ; un souvenir encore là, peut-être corrigé depuis, n'est pas touché."""
    if len(body.items) > 1000:
        raise HTTPException(413, "1000 souvenirs au plus par envoi")
    col = get_collection(name)
    wanted = {i.id: i for i in body.items if _SAFE_NAME.match(i.id) or re.fullmatch(r"[\w.:#/-]{1,200}", i.id)}
    here = set(col.get(ids=list(wanted), include=[])["ids"]) if wanted else set()
    missing = [i for k, i in wanted.items() if k not in here and i.text.strip()]
    for k in range(0, len(missing), BULK_LOT):
        lot = missing[k:k + BULK_LOT]
        resp = httpx.post(f"{OLLAMA_URL}/api/embed", json={"model": EMBED_MODEL, "input": [i.text for i in lot]}, timeout=300.0)
        resp.raise_for_status()
        for i in lot:
            ext = DOCUMENT_TYPES.get(str(i.meta.get("file_mime", "")))
            if i.file_base64 and ext and re.fullmatch(r"[0-9a-f-]{36}", i.id):
                try:
                    data = base64.b64decode(i.file_base64, validate=True)
                except (binascii.Error, ValueError):
                    raise HTTPException(400, "file_base64 invalide")
                if len(data) <= MAX_DOCUMENT_BYTES:
                    _document_dir(name).mkdir(parents=True, exist_ok=True)
                    (_document_dir(name) / f"{i.id}{ext}").write_bytes(data)
        metas = [{str(k)[:80]: v for k, v in i.meta.items() if isinstance(v, (str, int, float, bool))} or {"kind": "legacy"} for i in lot]
        col.upsert(ids=[i.id for i in lot], embeddings=resp.json()["embeddings"], documents=[i.text for i in lot], metadatas=metas)
    known = {e["rule"] for e in _exclusions(name)}
    for rule in body.exclusions[:500]:
        if rule.strip() and rule.strip()[:500] not in known:
            add_exclusion(name, ExclusionRequest(rule=rule))
    return {"restored": len(missing), "already": len(here)}


@app.delete("/memories/{name}/items/{item_id}")
def delete_item(name: str, item_id: str):
    get_collection(name).delete(ids=[item_id])
    removed = _delete_document_file(name, item_id)
    return {"deleted": True, "file_deleted": removed}


@app.delete("/memories/{name}/conversations/{conversation_id}")
def forget_conversation(name: str, conversation_id: str):
    """Forgets a conversation erased by the person: the exchanges of it still waiting to be judged, the
    memories drawn from it and the files of the documents kept from it. What came from it without saying so (a fact
    stored by the "memory" tool, a weekly synthesis) stays."""
    if not _SAFE_NAME.fullmatch(name) or not conversation_id or len(conversation_id) > 200:
        raise HTTPException(400, "invalid name or conversation")
    with _queue_lock, _queue_connection() as db:
        jobs = db.execute("DELETE FROM memory_jobs WHERE memory_name = ? AND source_conversation_id = ?",
                          (name, conversation_id)).rowcount
    if name not in get_client().list_collections():      # never made (nothing to forget): not created now
        return {"deleted": 0, "files_deleted": 0, "jobs_deleted": jobs}
    col = get_collection(name)
    ids = col.get(where={"source_conversation_id": conversation_id}, include=[]).get("ids") or []
    if ids:
        col.delete(ids=ids)
    files = sum(_delete_document_file(name, i) for i in ids)
    return {"deleted": len(ids), "files_deleted": files, "jobs_deleted": jobs}


# --- Documents ------------------------------------------------------------------
# Un souvenir « document » = texte descriptif cherchable par le sens (rédigé par le harness à
# partir de l'image) + fichier original rangé dans FILES_PATH/<mémoire>/<id><ext>. Tout le reste
# (recherche, correction, confirmation, oubli, exclusions) est celui des souvenirs ordinaires.

def _document_fields(meta) -> dict:
    meta = meta or {}
    if meta.get("kind") != "document":
        return {}
    try:
        fields = json.loads(meta.get("fields") or "{}")
    except ValueError:
        fields = {}
    return {"title": meta.get("title", ""), "file_mime": meta.get("file_mime", ""),
            "file_name": meta.get("file_name", ""), "file_size": meta.get("file_size"),
            "fields": fields}


def _document_dir(name: str) -> Path:
    if not _SAFE_NAME.fullmatch(name):
        raise HTTPException(400, "nom de mémoire invalide")
    return FILES_PATH / name


def _document_path(name: str, item_id: str) -> Optional[Path]:
    try:
        uuid.UUID(item_id)
    except ValueError:
        return None
    folder = _document_dir(name)
    return next(iter(sorted(folder.glob(f"{item_id}.*"))), None) if folder.is_dir() else None


def _delete_document_file(name: str, item_id: str) -> bool:
    path = _document_path(name, item_id)
    if path and path.is_file():
        path.unlink()
        return True
    return False


class DocumentRequest(BaseModel):
    text: str                      # phrase descriptive, cherchée par le sens
    file_base64: str
    mime: str = "image/jpeg"
    file_name: str = ""
    title: str = ""
    fields: dict = {}              # champs lus sur le document (numéro, niveau, dimensions…)
    source_conversation_id: str = ""


@app.post("/memories/{name}/documents")
def store_document(name: str, body: DocumentRequest):
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "text vide")
    mime = body.mime.split(";")[0].strip().lower()
    if mime == "image/jpg":
        mime = "image/jpeg"
    ext = DOCUMENT_TYPES.get(mime)
    if not ext:
        raise HTTPException(415, f"type non pris en charge : {mime}")
    try:
        data = base64.b64decode(body.file_base64.split(",", 1)[-1], validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "file_base64 invalide")
    if not data:
        raise HTTPException(400, "fichier vide")
    if len(data) > MAX_DOCUMENT_BYTES:
        raise HTTPException(413, f"fichier trop gros (max {MAX_DOCUMENT_BYTES // (1024 * 1024)} Mo)")
    folder = _document_dir(name)
    folder.mkdir(parents=True, exist_ok=True)
    item_id = str(uuid.uuid4())
    path = folder / f"{item_id}{ext}"
    path.write_bytes(data)
    extra = {"title": body.title.strip()[:200], "file_mime": mime, "file_name": body.file_name.strip()[:200],
             "file_size": len(data), "fields": json.dumps(body.fields or {}, ensure_ascii=False)[:4000]}
    try:
        _store(name, text, kind="document", source_conversation_id=body.source_conversation_id,
               extra=extra, item_id=item_id)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return {"stored": True, "id": item_id, "file_size": len(data), "mime": mime}


@app.get("/memories/{name}/items/{item_id}/file")
def document_file(name: str, item_id: str):
    path = _document_path(name, item_id)
    if not path or not path.is_file():
        raise HTTPException(404, "fichier inconnu")
    meta = (get_collection(name).get(ids=[item_id], include=["metadatas"]).get("metadatas") or [{}])[0] or {}
    mime = meta.get("file_mime") or next((m for m, e in DOCUMENT_TYPES.items() if e == path.suffix), "application/octet-stream")
    filename = meta.get("file_name") or f"document{path.suffix}"
    return FileResponse(path, media_type=mime, filename=filename, content_disposition_type="inline",
                        headers={"Cache-Control": "private, max-age=86400"})


if __name__ == "__main__":
    import uvicorn
    bind = os.getenv("BIND_HOST", "127.0.0.1").strip()
    remote = os.getenv("AIRANIS_MEMORY_ALLOW_REMOTE", "").strip().lower() in ("1", "true", "yes")
    if problem := token_problem(TOKEN) or host_problem(bind, remote):
        raise SystemExit(f"airanis-memory: {problem}")
    uvicorn.run(app, host=bind, port=int(os.getenv("PORT", "8750")))

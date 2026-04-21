"""CLI workflow for importing study PDFs into NotebookLM."""

from __future__ import annotations

import argparse
import asyncio
import html
import hashlib
import json
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.error import URLError
from urllib.request import Request, urlopen

DEFAULT_INBOX = Path("incoming")
DEFAULT_PROCESSED = Path("processed")
DEFAULT_FAILED = Path("failed")
DEFAULT_STATE = Path(".workflow/state.json")
DESIRED_ARTIFACT_TYPES = ("mind-map", "quiz", "video")
ACTIVE_ARTIFACT_STATUSES = {"pending", "in_progress"}
ANKI_ACTIVE_STATUSES = {"pending", "in_progress"}
PROMPTS_ARTICLE_URL = "https://andymatuschak.org/prompts/"
PROMPTS_ARTICLE_TITLE = (
    "How to write good prompts: using spaced repetition to create understanding"
)
PROMPTS_ARTICLE_SOURCE_TITLE = "Andy Matuschak - How to write good prompts"
ANKI_DECK_PARENT = "NotebookLM"
ANKI_NOTE_MODEL = "Basic"
ANKI_PROMPT_VERSION = "2026-04-19-v1"
ANKI_CARD_COUNT = 20
ANKI_MANIFEST_CONCURRENCY = 2
ANKI_CONNECT_URL = "http://127.0.0.1:8765"


@dataclass
class PdfGroup:
    """A batch of PDFs that should become one NotebookLM notebook."""

    name: str
    source_path: Path
    pdf_paths: List[Path]
    source_kind: str


@dataclass
class WorkflowPaths:
    """Filesystem locations used by the workflow."""

    inbox: Path
    processed: Path
    failed: Path
    state: Path


class StateStore:
    """Simple JSON state store used for dedupe and traceability."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data = self._load()

    def _load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "processed_files": {}, "runs": []}
        with self.path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        payload.setdefault("version", 1)
        payload.setdefault("processed_files", {})
        payload.setdefault("runs", [])
        return payload

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("w", encoding="utf-8") as handle:
            json.dump(self.data, handle, indent=2, sort_keys=True)

    def get_processed(self, file_hash: str) -> Optional[Dict[str, Any]]:
        return self.data["processed_files"].get(file_hash)

    def mark_processed(
        self,
        file_hash: str,
        *,
        file_name: str,
        notebook_id: str,
        notebook_title: str,
        notebook_url: str,
        archived_path: Optional[str],
        original_path: str,
        source_id: Optional[str],
    ) -> None:
        self.data["processed_files"][file_hash] = {
            "file_name": file_name,
            "processed_at": utc_now(),
            "notebook_id": notebook_id,
            "notebook_title": notebook_title,
            "notebook_url": notebook_url,
            "archived_path": archived_path,
            "original_path": original_path,
            "source_id": source_id,
        }

    def record_run(self, record: Dict[str, Any]) -> None:
        self.data["runs"].append(record)
        self.data["runs"] = self.data["runs"][-100:]


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class _ArticleTextExtractor(HTMLParser):
    """Best-effort HTML to text extractor for article fallback imports."""

    def __init__(self) -> None:
        super().__init__()
        self._chunks: List[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self._skip_depth += 1
        elif tag in {"p", "div", "section", "article", "li", "h1", "h2", "h3"}:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag in {"p", "div", "section", "article", "li", "h1", "h2", "h3"}:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        content = html.unescape("".join(self._chunks))
        content = re.sub(r"\r", "\n", content)
        content = re.sub(r"\n\s*\n\s*\n+", "\n\n", content)
        content = re.sub(r"[ \t]+", " ", content)
        return content.strip()


def require_notebooklm() -> Any:
    try:
        from notebooklm import NotebookLMClient
    except ImportError as exc:
        raise SystemExit(
            "Missing dependency 'notebooklm-py'. Install the project first, "
            "for example with: pip install -e ."
        ) from exc
    return NotebookLMClient


def build_client_kwargs(
    storage_path: Optional[Path], profile: Optional[str]
) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {}
    if storage_path is not None:
        kwargs["path"] = str(storage_path)
    if profile:
        kwargs["profile"] = profile
    return kwargs


def ensure_directories(paths: WorkflowPaths) -> None:
    paths.inbox.mkdir(parents=True, exist_ok=True)
    paths.processed.mkdir(parents=True, exist_ok=True)
    paths.failed.mkdir(parents=True, exist_ok=True)
    paths.state.parent.mkdir(parents=True, exist_ok=True)


def slugify(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-").lower()
    return slug or "notebook"


def humanize_name(value: str) -> str:
    normalized = re.sub(r"[_-]+", " ", value).strip()
    return normalized or "Study Notebook"


def folder_notebook_name(path: Path) -> str:
    """Use the folder name itself as the NotebookLM title."""

    normalized = path.name.strip()
    return normalized or "Study Notebook"


def discover_groups(inbox: Path) -> List[PdfGroup]:
    groups: List[PdfGroup] = []
    if not inbox.exists():
        return groups

    for child in sorted(inbox.iterdir(), key=lambda item: item.name.lower()):
        if child.is_dir():
            pdfs = sorted(
                [
                    path
                    for path in child.rglob("*")
                    if path.is_file() and path.suffix.lower() == ".pdf"
                ],
                key=lambda item: str(item).lower(),
            )
            if pdfs:
                groups.append(
                    PdfGroup(
                        name=folder_notebook_name(child),
                        source_path=child,
                        pdf_paths=pdfs,
                        source_kind="directory",
                    )
                )
        elif child.is_file() and child.suffix.lower() == ".pdf":
            groups.append(
                PdfGroup(
                    name=humanize_name(child.stem),
                    source_path=child,
                    pdf_paths=[child],
                    source_kind="file",
                )
            )
    return groups


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def split_duplicates(
    state: StateStore, pdf_paths: Iterable[Path]
) -> Tuple[List[Tuple[Path, str]], List[Tuple[Path, str, Dict[str, Any]]]]:
    new_files: List[Tuple[Path, str]] = []
    duplicates: List[Tuple[Path, str, Dict[str, Any]]] = []
    for pdf_path in pdf_paths:
        file_hash = sha256_file(pdf_path)
        existing = state.get_processed(file_hash)
        if existing is None:
            new_files.append((pdf_path, file_hash))
        else:
            duplicates.append((pdf_path, file_hash, existing))
    return new_files, duplicates


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for index in range(2, 1000):
        candidate = path.with_name("{0}-{1}".format(path.name, index))
        if not candidate.exists():
            return candidate
    raise RuntimeError("Could not allocate a unique path for {0}".format(path))


def archive_group(group: PdfGroup, target_root: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = unique_path(target_root / "{0}-{1}".format(stamp, slugify(group.name)))
    if group.source_kind == "directory":
        shutil.move(str(group.source_path), str(target))
        return target

    target.mkdir(parents=True, exist_ok=False)
    shutil.move(str(group.source_path), str(target / group.source_path.name))
    return target


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)


def read_json(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def build_artifact_record(
    *,
    artifact_type: str,
    status: str,
    artifact_id: Optional[str] = None,
    title: Optional[str] = None,
    url: Optional[str] = None,
    error: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "type": artifact_type,
        "status": status,
    }
    if artifact_id is not None:
        payload["id"] = artifact_id
    if title is not None:
        payload["title"] = title
    if url is not None:
        payload["url"] = url
    if error is not None:
        payload["error"] = error
    if metadata:
        payload["metadata"] = metadata
    return payload


def artifact_type_from_kind(kind: Any) -> Optional[str]:
    mapping = {
        "mind_map": "mind-map",
        "quiz": "quiz",
        "video": "video",
    }
    return mapping.get(str(kind))


def select_latest_artifact_by_type(artifacts: Iterable[Any]) -> Dict[str, Any]:
    latest: Dict[str, Any] = {}
    for artifact in artifacts:
        artifact_type = artifact_type_from_kind(artifact.kind)
        if artifact_type is None:
            continue
        current = latest.get(artifact_type)
        current_created = getattr(current, "created_at", None) if current else None
        artifact_created = getattr(artifact, "created_at", None)
        if current is None or (
            artifact_created is not None
            and (current_created is None or artifact_created >= current_created)
        ):
            latest[artifact_type] = artifact
    return latest


def artifact_records_by_type(records: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {
        record["type"]: record
        for record in records
        if isinstance(record, dict) and "type" in record
    }


def build_record_from_remote_artifact(artifact: Any) -> Dict[str, Any]:
    artifact_type = artifact_type_from_kind(artifact.kind)
    if artifact_type is None:
        raise ValueError("Unsupported artifact kind: {0}".format(artifact.kind))
    return build_artifact_record(
        artifact_type=artifact_type,
        status=artifact.status_str,
        artifact_id=artifact.id,
        title=artifact.title,
        url=artifact.url,
    )


def build_learning_source_record(
    *,
    source_id: str,
    source_title: Optional[str],
    source_type: str,
    status: str,
    url: Optional[str] = None,
    added_at: Optional[str] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "source_id": source_id,
        "source_type": source_type,
        "status": status,
        "added_at": added_at or utc_now(),
    }
    if source_title:
        payload["title"] = source_title
    if url:
        payload["url"] = url
    return payload


def build_anki_card_uid(notebook_id: str, front: str, back: str) -> str:
    digest = hashlib.sha256(
        "{0}\n{1}\n{2}".format(notebook_id.strip(), front.strip(), back.strip()).encode(
            "utf-8"
        )
    ).hexdigest()
    return digest[:24]


def sanitize_deck_component(value: str) -> str:
    normalized = value.replace("::", " - ").replace('"', "'")
    normalized = re.sub(r"[\r\n\t]+", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized or "Study Notebook"


def build_notebook_deck_name(notebook_title: str) -> str:
    return "{0}::{1}".format(
        ANKI_DECK_PARENT,
        sanitize_deck_component(notebook_title),
    )


def classify_retryable_error(message: str) -> bool:
    lowered = message.lower()
    retry_patterns = [
        "connection refused",
        "connection reset",
        "temporarily unavailable",
        "timed out",
        "timeout",
        "try again",
        "network is unreachable",
        "name or service not known",
        "nodename nor servname provided",
        "failed to establish a new connection",
        "anki connect",
        "ankiconnect",
        "authentication",
        "csrf",
    ]
    return any(pattern in lowered for pattern in retry_patterns)


def manifest_has_required_artifacts(manifest: Dict[str, Any]) -> bool:
    notebook = manifest.get("notebook")
    if not isinstance(notebook, dict) or not notebook.get("id"):
        return False

    existing = artifact_records_by_type(notebook.get("artifacts", []))
    return all(existing.get(artifact_type) is not None for artifact_type in DESIRED_ARTIFACT_TYPES)


def manifest_has_pending_anki(manifest: Dict[str, Any], retry_failed: bool = False) -> bool:
    if not manifest_has_required_artifacts(manifest):
        return False

    notebook = manifest.get("notebook", {})
    anki_state = notebook.get("anki")
    if not isinstance(anki_state, dict):
        return True

    status = anki_state.get("status")
    cards = anki_state.get("cards", [])
    imported = [
        item
        for item in cards
        if isinstance(item, dict) and item.get("note_id")
    ]
    card_count = anki_state.get("card_count") or len(cards)

    if status == "failed":
        return retry_failed
    if status in ANKI_ACTIVE_STATUSES:
        return True
    if not cards:
        return True
    if card_count != len(cards):
        return True
    if len(imported) < len(cards):
        return True
    return status != "completed"


def discover_pending_anki_manifest_paths(
    processed_root: Path,
    *,
    notebook_id: Optional[str] = None,
    retry_failed: bool = False,
) -> List[Path]:
    manifests: List[Path] = []
    if not processed_root.exists():
        return manifests

    for manifest_path in sorted(processed_root.rglob("notebooklm-manifest.json")):
        try:
            manifest = read_json(manifest_path)
        except (OSError, json.JSONDecodeError):
            continue
        notebook = manifest.get("notebook", {})
        if notebook_id is not None and notebook.get("id") != notebook_id:
            continue
        if manifest_has_pending_anki(manifest, retry_failed=retry_failed):
            manifests.append(manifest_path)
    return manifests


def extract_json_object_from_text(text: str) -> Dict[str, Any]:
    stripped = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", stripped, flags=re.DOTALL)
    if fenced:
        stripped = fenced.group(1).strip()
    else:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start != -1 and end != -1 and end > start:
            stripped = stripped[start : end + 1]

    payload = json.loads(stripped)
    if not isinstance(payload, dict):
        raise ValueError("NotebookLM did not return a JSON object.")
    return payload


def normalize_anki_cards(payload: Dict[str, Any], notebook_id: str) -> List[Dict[str, Any]]:
    cards = payload.get("cards")
    if not isinstance(cards, list):
        raise ValueError("NotebookLM response does not contain a cards list.")
    if len(cards) != ANKI_CARD_COUNT:
        raise ValueError(
            "NotebookLM returned {0} cards, expected {1}.".format(
                len(cards),
                ANKI_CARD_COUNT,
            )
        )

    normalized_cards: List[Dict[str, Any]] = []
    for index, item in enumerate(cards, start=1):
        if not isinstance(item, dict):
            raise ValueError("Card {0} is not a JSON object.".format(index))
        front = str(item.get("front", "")).strip()
        back = str(item.get("back", "")).strip()
        rationale = str(item.get("rationale", "")).strip()
        source_focus = str(item.get("source_focus", "")).strip()
        if not front or not back:
            raise ValueError("Card {0} is missing front or back text.".format(index))
        normalized_cards.append(
            {
                "uid": build_anki_card_uid(notebook_id, front, back),
                "front": front,
                "back": back,
                "rationale": rationale,
                "source_focus": source_focus,
                "note_id": None,
            }
        )
    return normalized_cards


def merge_cards_with_existing_note_ids(
    cards: List[Dict[str, Any]],
    existing_cards: Iterable[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    existing_by_uid = {
        item.get("uid"): item
        for item in existing_cards
        if isinstance(item, dict) and item.get("uid")
    }
    merged: List[Dict[str, Any]] = []
    for card in cards:
        combined = dict(card)
        existing = existing_by_uid.get(card["uid"])
        if existing and existing.get("note_id"):
            combined["note_id"] = existing["note_id"]
        merged.append(combined)
    return merged


def build_anki_prompt(notebook_title: str) -> str:
    return """You are creating Anki cards for the notebook "{0}".

Use the uploaded PDF sources as the subject matter.
Use the Andy Matuschak article only as a quality rubric for writing effective spaced-repetition prompts.
Do not create trivia. Do not create multi-part questions. Do not create vague or overly broad cards.
Each card must be atomic, precise, answerable with one short response, and effortful in the Matuschak sense.
Create exactly {1} Basic Q/A cards in the dominant language of the notebook's study sources.
Do not translate the source material unless the source itself is translated.

Return only valid JSON with this schema:
{{
  "cards": [
    {{
      "front": "question text",
      "back": "short answer text",
      "rationale": "one brief sentence explaining why this card is effective",
      "source_focus": "very short topic label"
    }}
  ]
}}

Rules:
- Exactly {1} cards
- No Markdown code fences unless absolutely necessary
- No prose before or after the JSON
- No duplicate concepts
- No references to Andy Matuschak in the card fronts or backs
- Favor conceptual understanding, key distinctions, procedures, definitions, causal relations, and important constraints
""".format(
        notebook_title,
        ANKI_CARD_COUNT,
    )


def fetch_prompts_article_text() -> str:
    request = Request(
        PROMPTS_ARTICLE_URL,
        headers={
            "User-Agent": "notebooklm-study-workflow/0.1 (+https://andymatuschak.org/prompts/)"
        },
    )
    with urlopen(request, timeout=20) as response:
        raw_html = response.read().decode("utf-8", errors="replace")
    parser = _ArticleTextExtractor()
    parser.feed(raw_html)
    content = parser.get_text()
    if len(content) < 5000:
        raise ValueError("Fetched article text is unexpectedly short.")
    return content


def invoke_ankiconnect(action: str, **params: Any) -> Any:
    payload = json.dumps(
        {
            "action": action,
            "version": 6,
            "params": params,
        }
    ).encode("utf-8")
    request = Request(
        ANKI_CONNECT_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=10) as response:
            raw_response = response.read().decode("utf-8")
    except URLError as exc:
        raise RuntimeError("AnkiConnect request failed: {0}".format(exc)) from exc

    parsed = json.loads(raw_response)
    if not isinstance(parsed, dict) or "error" not in parsed or "result" not in parsed:
        raise RuntimeError("AnkiConnect returned an invalid response payload.")
    if parsed["error"] is not None:
        raise RuntimeError(str(parsed["error"]))
    return parsed["result"]


async def invoke_ankiconnect_async(action: str, **params: Any) -> Any:
    return await asyncio.to_thread(invoke_ankiconnect, action, **params)


def manifest_has_pending_artifacts(manifest: Dict[str, Any], retry_failed: bool = False) -> bool:
    notebook = manifest.get("notebook")
    if not isinstance(notebook, dict) or not notebook.get("id"):
        return False

    existing = artifact_records_by_type(notebook.get("artifacts", []))
    for artifact_type in DESIRED_ARTIFACT_TYPES:
        record = existing.get(artifact_type)
        if record is None:
            return True
        status = record.get("status")
        if status in ACTIVE_ARTIFACT_STATUSES:
            return True
        if retry_failed and status in {"failed", "timeout"}:
            return True
    return False


def discover_pending_manifest_paths(
    processed_root: Path,
    *,
    notebook_id: Optional[str] = None,
    retry_failed: bool = False,
) -> List[Path]:
    manifests: List[Path] = []
    if not processed_root.exists():
        return manifests

    for manifest_path in sorted(processed_root.rglob("notebooklm-manifest.json")):
        try:
            manifest = read_json(manifest_path)
        except (OSError, json.JSONDecodeError):
            continue
        notebook = manifest.get("notebook", {})
        if notebook_id is not None and notebook.get("id") != notebook_id:
            continue
        if manifest_has_pending_artifacts(manifest, retry_failed=retry_failed):
            manifests.append(manifest_path)
    return manifests


async def start_missing_artifacts_for_manifest(
    client: Any,
    *,
    manifest: Dict[str, Any],
    retry_failed: bool = False,
) -> Dict[str, Any]:
    notebook = manifest.get("notebook", {})
    notebook_id = notebook.get("id")
    if not notebook_id:
        raise ValueError("Manifest does not contain a notebook ID.")

    existing_records = artifact_records_by_type(notebook.get("artifacts", []))
    remote_artifacts = await client.artifacts.list(notebook_id)
    remote_by_type = select_latest_artifact_by_type(remote_artifacts)
    updated_records: Dict[str, Dict[str, Any]] = {}

    for artifact_type in DESIRED_ARTIFACT_TYPES:
        remote = remote_by_type.get(artifact_type)
        stored = existing_records.get(artifact_type)

        if remote is not None:
            updated_records[artifact_type] = build_record_from_remote_artifact(remote)
            continue

        if stored is not None and not (
            retry_failed and stored.get("status") in {"failed", "timeout"}
        ):
            updated_records[artifact_type] = stored

    async def generate_missing_artifact(artifact_type: str) -> Dict[str, Any]:
        try:
            if artifact_type == "mind-map":
                mind_map = await client.artifacts.generate_mind_map(notebook_id)
                return build_artifact_record(
                    artifact_type="mind-map",
                    status="completed" if mind_map.get("note_id") else "failed",
                    artifact_id=mind_map.get("note_id"),
                    title="Mind Map",
                    metadata={"mind_map": mind_map.get("mind_map")},
                    error=(
                        None
                        if mind_map.get("note_id")
                        else "Mind map could not be saved."
                    ),
                )

            if artifact_type == "quiz":
                quiz_status = await client.artifacts.generate_quiz(notebook_id)
                return build_artifact_record(
                    artifact_type="quiz",
                    status=quiz_status.status,
                    artifact_id=quiz_status.task_id,
                    url=quiz_status.url,
                    error=quiz_status.error,
                    metadata=quiz_status.metadata,
                )

            if artifact_type == "video":
                video_status = await client.artifacts.generate_video(notebook_id)
                return build_artifact_record(
                    artifact_type="video",
                    status=video_status.status,
                    artifact_id=video_status.task_id,
                    url=video_status.url,
                    error=video_status.error,
                    metadata=video_status.metadata,
                )

            raise ValueError("Unsupported artifact type: {0}".format(artifact_type))
        except Exception as exc:
            return build_artifact_record(
                artifact_type=artifact_type,
                status="failed",
                error=str(exc),
            )

    missing_artifact_types = [
        artifact_type
        for artifact_type in DESIRED_ARTIFACT_TYPES
        if artifact_type not in updated_records
    ]
    if missing_artifact_types:
        # Kick off every missing artifact immediately; later runs only refresh status.
        generated_records = await asyncio.gather(
            *[generate_missing_artifact(item) for item in missing_artifact_types]
        )
        for record in generated_records:
            updated_records[record["type"]] = record

    notebook["artifacts"] = [updated_records[item] for item in DESIRED_ARTIFACT_TYPES]
    manifest["notebook"] = notebook
    manifest["updated_at"] = utc_now()
    return manifest


async def create_notebook_from_files(
    pdf_files: List[Tuple[Path, str]],
    *,
    title: str,
    storage_path: Optional[Path],
    profile: Optional[str],
    wait_timeout: float,
) -> Dict[str, Any]:
    NotebookLMClient = require_notebooklm()
    client_kwargs = build_client_kwargs(storage_path, profile)

    async with await NotebookLMClient.from_storage(**client_kwargs) as client:
        notebook = await client.notebooks.create(title)
        uploaded_sources = []
        for pdf_path, file_hash in pdf_files:
            source = await client.sources.add_file(
                notebook.id,
                pdf_path,
                wait=False,
            )
            uploaded_sources.append(
                {
                    "path": pdf_path,
                    "hash": file_hash,
                    "source_id": source.id,
                }
            )

        await client.sources.wait_for_sources(
            notebook.id,
            [item["source_id"] for item in uploaded_sources],
            timeout=wait_timeout,
        )

        summary: Optional[str] = None
        suggested_topics: List[str] = []
        try:
            description = await client.notebooks.get_description(notebook.id)
            summary = description.summary or None
            suggested_topics = [
                topic.question for topic in description.suggested_topics if topic.question
            ]
        except Exception:
            summary = None
            suggested_topics = []

        return {
            "notebook_id": notebook.id,
            "notebook_title": notebook.title,
            "notebook_url": "https://notebooklm.google.com/notebook/{0}".format(
                notebook.id
            ),
            "summary": summary,
            "suggested_topics": suggested_topics,
            "sources": uploaded_sources,
            "artifacts": [],
        }


def build_manifest(
    *,
    group: PdfGroup,
    result: Optional[Dict[str, Any]],
    duplicates: List[Tuple[Path, str, Dict[str, Any]]],
    uploaded_files: List[Tuple[Path, str]],
    error: Optional[str] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "created_at": utc_now(),
        "group_name": group.name,
        "group_kind": group.source_kind,
        "source_path": str(group.source_path.resolve()),
        "uploaded_files": [
            {"name": path.name, "path": str(path.resolve()), "sha256": file_hash}
            for path, file_hash in uploaded_files
        ],
        "duplicate_files": [
            {
                "name": path.name,
                "path": str(path.resolve()),
                "sha256": file_hash,
                "existing_notebook_id": existing.get("notebook_id"),
                "existing_notebook_title": existing.get("notebook_title"),
                "existing_notebook_url": existing.get("notebook_url"),
            }
            for path, file_hash, existing in duplicates
        ],
    }
    if result is not None:
        payload["notebook"] = {
            "id": result["notebook_id"],
            "title": result["notebook_title"],
            "url": result["notebook_url"],
            "summary": result["summary"],
            "suggested_topics": result["suggested_topics"],
            "artifacts": result.get("artifacts", []),
        }
    if error is not None:
        payload["error"] = error
    return payload


def record_processed_files(
    state: StateStore,
    *,
    group: Optional[PdfGroup],
    uploaded_files: List[Tuple[Path, str]],
    created_notebook: Dict[str, Any],
    archive_dir: Optional[Path],
) -> None:
    source_ids = {
        str(Path(entry["path"]).resolve()): entry["source_id"]
        for entry in created_notebook["sources"]
    }

    for pdf_path, file_hash in uploaded_files:
        archived_path = None
        if archive_dir is not None:
            if group is not None and group.source_kind == "directory":
                relative_path = pdf_path.relative_to(group.source_path)
                archived_path = str((archive_dir / relative_path).resolve())
            else:
                archived_path = str((archive_dir / pdf_path.name).resolve())

        state.mark_processed(
            file_hash,
            file_name=pdf_path.name,
            notebook_id=created_notebook["notebook_id"],
            notebook_title=created_notebook["notebook_title"],
            notebook_url=created_notebook["notebook_url"],
            archived_path=archived_path,
            original_path=str(pdf_path.resolve()),
            source_id=source_ids.get(str(pdf_path.resolve())),
        )


async def run_auth_check(storage_path: Optional[Path], profile: Optional[str]) -> int:
    NotebookLMClient = require_notebooklm()
    client_kwargs = build_client_kwargs(storage_path, profile)
    async with await NotebookLMClient.from_storage(**client_kwargs) as client:
        notebooks = await client.notebooks.list()
    print(
        "Authentication looks good. Found {0} NotebookLM notebooks.".format(
            len(notebooks)
        )
    )
    return 0


async def run_create_command(args: argparse.Namespace) -> int:
    pdf_paths = [Path(item).expanduser().resolve() for item in args.pdfs]
    missing = [str(path) for path in pdf_paths if not path.exists()]
    if missing:
        raise SystemExit("PDF not found: {0}".format(", ".join(missing)))

    invalid = [str(path) for path in pdf_paths if path.suffix.lower() != ".pdf"]
    if invalid:
        raise SystemExit("Only PDF files are supported: {0}".format(", ".join(invalid)))

    state = StateStore(args.state)
    uploaded_files = [(path, sha256_file(path)) for path in pdf_paths]
    title = args.title or humanize_name(pdf_paths[0].stem)
    result = await create_notebook_from_files(
        uploaded_files,
        title=title,
        storage_path=args.storage,
        profile=args.profile,
        wait_timeout=args.wait_timeout,
    )
    record_processed_files(
        state,
        group=None,
        uploaded_files=uploaded_files,
        created_notebook=result,
        archive_dir=None,
    )
    state.record_run(
        {
            "created_at": utc_now(),
            "mode": "create",
            "notebook_id": result["notebook_id"],
            "notebook_title": result["notebook_title"],
            "file_count": len(uploaded_files),
        }
    )
    state.save()

    print("Created notebook: {0}".format(result["notebook_title"]))
    print("Notebook ID: {0}".format(result["notebook_id"]))
    print("Notebook URL: {0}".format(result["notebook_url"]))
    if result["summary"]:
        print("Summary: {0}".format(result["summary"]))
    for artifact in result.get("artifacts", []):
        label = artifact["type"]
        status = artifact["status"]
        artifact_title = artifact.get("title")
        print(
            "Artifact {0}: {1}{2}".format(
                label,
                status,
                " ({0})".format(artifact_title) if artifact_title else "",
            )
        )
        if artifact.get("url"):
            print("  URL: {0}".format(artifact["url"]))
        if artifact.get("error"):
            print("  Error: {0}".format(artifact["error"]))
    return 0


async def process_group(
    *,
    group: PdfGroup,
    args: argparse.Namespace,
    state: StateStore,
) -> Dict[str, Any]:
    new_files, duplicates = split_duplicates(state, group.pdf_paths)
    manifest: Dict[str, Any]

    if getattr(args, "dry_run", False):
        return {
            "group": group.name,
            "status": "dry-run",
            "new_files": len(new_files),
            "duplicates": len(duplicates),
        }

    if not new_files:
        archive_dir = archive_group(group, args.processed)
        manifest = build_manifest(
            group=group,
            result=None,
            duplicates=duplicates,
            uploaded_files=[],
        )
        manifest["status"] = "skipped-all-duplicates"
        write_json(archive_dir / "notebooklm-manifest.json", manifest)
        state.record_run(
            {
                "created_at": utc_now(),
                "mode": "process-inbox",
                "group": group.name,
                "status": "skipped-all-duplicates",
                "duplicate_count": len(duplicates),
            }
        )
        return {
            "group": group.name,
            "status": "skipped-all-duplicates",
            "new_files": 0,
            "duplicates": len(duplicates),
        }

    try:
        result = await create_notebook_from_files(
            new_files,
            title=group.name,
            storage_path=args.storage,
            profile=args.profile,
            wait_timeout=args.wait_timeout,
        )
    except Exception as exc:
        failure_dir = archive_group(group, args.failed)
        manifest = build_manifest(
            group=group,
            result=None,
            duplicates=duplicates,
            uploaded_files=new_files,
            error=str(exc),
        )
        manifest["status"] = "failed"
        write_json(failure_dir / "notebooklm-manifest.json", manifest)
        state.record_run(
            {
                "created_at": utc_now(),
                "mode": "process-inbox",
                "group": group.name,
                "status": "failed",
                "error": str(exc),
            }
        )
        return {
            "group": group.name,
            "status": "failed",
            "new_files": len(new_files),
            "duplicates": len(duplicates),
            "error": str(exc),
        }

    archive_dir = archive_group(group, args.processed)
    manifest = build_manifest(
        group=group,
        result=result,
        duplicates=duplicates,
        uploaded_files=new_files,
    )
    manifest["status"] = "created"
    write_json(archive_dir / "notebooklm-manifest.json", manifest)
    record_processed_files(
        state,
        group=group,
        uploaded_files=new_files,
        created_notebook=result,
        archive_dir=archive_dir,
    )
    state.record_run(
        {
            "created_at": utc_now(),
            "mode": "process-inbox",
            "group": group.name,
            "status": "created",
            "notebook_id": result["notebook_id"],
            "notebook_title": result["notebook_title"],
            "file_count": len(new_files),
            "duplicate_count": len(duplicates),
        }
    )
    return {
        "group": group.name,
        "status": "created",
        "new_files": len(new_files),
        "duplicates": len(duplicates),
        "notebook_id": result["notebook_id"],
        "notebook_title": result["notebook_title"],
        "notebook_url": result["notebook_url"],
        "artifacts": result.get("artifacts", []),
    }


async def run_process_inbox(args: argparse.Namespace) -> int:
    paths = WorkflowPaths(
        inbox=args.inbox,
        processed=args.processed,
        failed=args.failed,
        state=args.state,
    )
    ensure_directories(paths)
    groups = discover_groups(paths.inbox)
    if not groups:
        print("No PDFs found in {0}".format(paths.inbox))
        return 0

    state = StateStore(paths.state)
    for group in groups:
        result = await process_group(group=group, args=args, state=state)
        state.save()
        print(
            "{0}: {1} ({2} new, {3} duplicates)".format(
                result["group"],
                result["status"],
                result["new_files"],
                result["duplicates"],
            )
        )
        if result.get("notebook_url"):
            print("  {0}".format(result["notebook_url"]))
        for artifact in result.get("artifacts", []):
            line = "  artifact {0}: {1}".format(
                artifact["type"],
                artifact["status"],
            )
            if artifact.get("title"):
                line += " ({0})".format(artifact["title"])
            print(line)
            if artifact.get("url"):
                print("    {0}".format(artifact["url"]))
            if artifact.get("error"):
                print("    Error: {0}".format(artifact["error"]))
        if result.get("error"):
            print("  Error: {0}".format(result["error"]))
    return 0


def persist_anki_state(
    manifest: Dict[str, Any],
    *,
    manifest_path: Path,
    anki_state: Dict[str, Any],
) -> None:
    anki_state["updated_at"] = utc_now()
    notebook = manifest.setdefault("notebook", {})
    notebook["anki"] = anki_state
    manifest["updated_at"] = utc_now()
    write_json(manifest_path, manifest)


async def ensure_prompts_article_source(
    client: Any,
    *,
    notebook_id: str,
    manifest: Dict[str, Any],
) -> Dict[str, Any]:
    notebook = manifest.setdefault("notebook", {})
    learning_sources = notebook.setdefault("learning_sources", {})
    stored = learning_sources.get("prompts_article")

    remote_sources = await client.sources.list(notebook_id)
    remote_by_id = {source.id: source for source in remote_sources}

    if isinstance(stored, dict):
        source_id = stored.get("source_id")
        if source_id and source_id in remote_by_id:
            source = remote_by_id[source_id]
            if not source.is_ready:
                source = await client.sources.wait_until_ready(notebook_id, source.id, timeout=180.0)
            record = build_learning_source_record(
                source_id=source.id,
                source_title=source.title or PROMPTS_ARTICLE_SOURCE_TITLE,
                source_type=str(source.kind),
                status="ready",
                url=source.url or stored.get("url") or PROMPTS_ARTICLE_URL,
                added_at=stored.get("added_at"),
            )
            learning_sources["prompts_article"] = record
            return record

    for source in remote_sources:
        source_title = (source.title or "").strip().lower()
        source_url = (source.url or "").strip()
        if source_url == PROMPTS_ARTICLE_URL or source_title in {
            PROMPTS_ARTICLE_TITLE.lower(),
            PROMPTS_ARTICLE_SOURCE_TITLE.lower(),
        }:
            if not source.is_ready:
                source = await client.sources.wait_until_ready(notebook_id, source.id, timeout=180.0)
            record = build_learning_source_record(
                source_id=source.id,
                source_title=source.title or PROMPTS_ARTICLE_SOURCE_TITLE,
                source_type=str(source.kind),
                status="ready",
                url=source.url or PROMPTS_ARTICLE_URL,
                added_at=(stored or {}).get("added_at"),
            )
            learning_sources["prompts_article"] = record
            return record

    try:
        source = await client.sources.add_url(
            notebook_id,
            PROMPTS_ARTICLE_URL,
            wait=True,
            wait_timeout=180.0,
        )
        record = build_learning_source_record(
            source_id=source.id,
            source_title=source.title or PROMPTS_ARTICLE_SOURCE_TITLE,
            source_type=str(source.kind),
            status="ready",
            url=source.url or PROMPTS_ARTICLE_URL,
        )
        learning_sources["prompts_article"] = record
        return record
    except Exception as url_exc:
        try:
            article_text = await asyncio.to_thread(fetch_prompts_article_text)
            source = await client.sources.add_text(
                notebook_id,
                PROMPTS_ARTICLE_SOURCE_TITLE,
                article_text,
                wait=True,
                wait_timeout=180.0,
            )
            record = build_learning_source_record(
                source_id=source.id,
                source_title=source.title or PROMPTS_ARTICLE_SOURCE_TITLE,
                source_type=str(source.kind),
                status="ready",
                url=PROMPTS_ARTICLE_URL,
            )
            learning_sources["prompts_article"] = record
            return record
        except Exception as text_exc:
            raise RuntimeError(
                "Could not add prompts article source. URL import failed with: {0}. "
                "Text fallback failed with: {1}.".format(
                    url_exc,
                    text_exc,
                )
            ) from text_exc


async def ensure_generated_anki_cards(
    client: Any,
    *,
    manifest: Dict[str, Any],
    manifest_path: Path,
    anki_state: Dict[str, Any],
) -> List[Dict[str, Any]]:
    notebook = manifest["notebook"]
    notebook_id = notebook["id"]
    notebook_title = notebook.get("title") or "Study Notebook"
    cards_path = manifest_path.parent / "anki-cards.json"
    raw_response_path = manifest_path.parent / "anki-chat-response.txt"

    existing_cards = anki_state.get("cards", [])
    if cards_path.exists():
        try:
            persisted_payload = read_json(cards_path)
            persisted_cards = persisted_payload.get("cards", [])
            if isinstance(persisted_cards, list) and persisted_cards:
                cards = merge_cards_with_existing_note_ids(persisted_cards, existing_cards)
                anki_state["cards"] = cards
                anki_state["cards_path"] = str(cards_path.resolve())
                anki_state["card_count"] = len(cards)
                anki_state["raw_response_path"] = str(raw_response_path.resolve())
                return cards
        except (OSError, json.JSONDecodeError):
            pass

    prompt = build_anki_prompt(notebook_title)
    ask_result = await client.chat.ask(notebook_id, prompt)
    answer_text = ask_result.answer.strip()

    try:
        payload = extract_json_object_from_text(answer_text)
        cards = normalize_anki_cards(payload, notebook_id)
    except Exception as exc:
        raw_response_path.write_text(answer_text, encoding="utf-8")
        raise RuntimeError(
            "NotebookLM returned invalid Anki card JSON: {0}".format(exc)
        ) from exc

    cards = merge_cards_with_existing_note_ids(cards, existing_cards)
    cards_payload = {
        "notebook_id": notebook_id,
        "notebook_title": notebook_title,
        "prompt_version": ANKI_PROMPT_VERSION,
        "generated_at": utc_now(),
        "cards": cards,
    }
    write_json(cards_path, cards_payload)
    raw_response_path.write_text(answer_text, encoding="utf-8")

    anki_state["cards"] = cards
    anki_state["cards_path"] = str(cards_path.resolve())
    anki_state["raw_response_path"] = str(raw_response_path.resolve())
    anki_state["card_count"] = len(cards)
    anki_state["prompt_version"] = ANKI_PROMPT_VERSION
    anki_state["conversation_id"] = ask_result.conversation_id
    return cards


async def import_cards_to_anki(
    *,
    manifest: Dict[str, Any],
    manifest_path: Path,
    anki_state: Dict[str, Any],
) -> None:
    notebook = manifest["notebook"]
    notebook_title = notebook.get("title") or "Study Notebook"
    deck_name = build_notebook_deck_name(notebook_title)
    cards = anki_state.get("cards", [])
    cards_to_import = [
        card
        for card in cards
        if isinstance(card, dict) and not card.get("note_id")
    ]
    anki_state["deck_name"] = deck_name
    anki_state["card_count"] = len(cards)

    if not cards_to_import:
        anki_state["imported_note_ids"] = [
            card["note_id"] for card in cards if isinstance(card, dict) and card.get("note_id")
        ]
        anki_state["status"] = "completed"
        anki_state["last_error"] = None
        persist_anki_state(manifest, manifest_path=manifest_path, anki_state=anki_state)
        return

    await invoke_ankiconnect_async("version")
    await invoke_ankiconnect_async("createDeck", deck=deck_name)

    notebook_slug = slugify(notebook_title)
    for card in cards_to_import:
        note_id = await invoke_ankiconnect_async(
            "addNote",
            note={
                "deckName": deck_name,
                "modelName": ANKI_NOTE_MODEL,
                "fields": {
                    "Front": card["front"],
                    "Back": card["back"],
                },
                "options": {
                    "allowDuplicate": False,
                },
                "tags": [
                    "notebooklm",
                    "notebooklm::auto",
                    "notebook::{0}".format(notebook_slug),
                ],
            },
        )
        card["note_id"] = note_id
        anki_state["imported_note_ids"] = [
            item["note_id"] for item in cards if isinstance(item, dict) and item.get("note_id")
        ]
        anki_state["status"] = "in_progress"
        anki_state["last_error"] = None
        persist_anki_state(manifest, manifest_path=manifest_path, anki_state=anki_state)

    anki_state["status"] = "completed"
    anki_state["last_error"] = None
    persist_anki_state(manifest, manifest_path=manifest_path, anki_state=anki_state)


async def process_anki_manifest_path(
    client: Any,
    *,
    manifest_path: Path,
) -> None:
    manifest = read_json(manifest_path)
    notebook = manifest.get("notebook", {})
    notebook_id = notebook.get("id")
    notebook_title = notebook.get("title", "Unknown notebook")
    if not notebook_id:
        print("{0}: missing notebook ID".format(notebook_title))
        return

    anki_state = notebook.setdefault("anki", {})
    anki_state.setdefault("status", "pending")
    anki_state.setdefault("imported_note_ids", [])
    anki_state.setdefault("prompt_version", ANKI_PROMPT_VERSION)
    persist_anki_state(manifest, manifest_path=manifest_path, anki_state=anki_state)

    try:
        article_source = await ensure_prompts_article_source(
            client,
            notebook_id=notebook_id,
            manifest=manifest,
        )
        notebook = manifest.setdefault("notebook", {})
        learning_sources = notebook.setdefault("learning_sources", {})
        learning_sources["prompts_article"] = article_source
        anki_state["article_source"] = article_source
        anki_state["status"] = "in_progress"
        anki_state["last_error"] = None
        persist_anki_state(manifest, manifest_path=manifest_path, anki_state=anki_state)

        cards = await ensure_generated_anki_cards(
            client,
            manifest=manifest,
            manifest_path=manifest_path,
            anki_state=anki_state,
        )
        anki_state["cards"] = cards
        anki_state["status"] = "in_progress"
        anki_state["last_error"] = None
        persist_anki_state(manifest, manifest_path=manifest_path, anki_state=anki_state)

        await import_cards_to_anki(
            manifest=manifest,
            manifest_path=manifest_path,
            anki_state=anki_state,
        )

        print("{0}: anki import completed ({1} cards)".format(notebook_title, len(cards)))
        print("  Deck: {0}".format(anki_state.get("deck_name")))
    except Exception as exc:
        status = "pending" if classify_retryable_error(str(exc)) else "failed"
        anki_state["status"] = status
        anki_state["last_error"] = str(exc)
        persist_anki_state(manifest, manifest_path=manifest_path, anki_state=anki_state)
        print("{0}: anki processing {1}".format(notebook_title, status))
        print("  Error: {0}".format(exc))


async def run_process_artifacts(args: argparse.Namespace) -> int:
    manifest_paths = discover_pending_manifest_paths(
        args.processed,
        notebook_id=args.notebook_id,
        retry_failed=args.retry_failed,
    )
    if args.limit is not None:
        manifest_paths = manifest_paths[: args.limit]

    if not manifest_paths:
        print("No pending artifact jobs found in {0}".format(args.processed))
        return 0

    NotebookLMClient = require_notebooklm()
    client_kwargs = build_client_kwargs(args.storage, args.profile)

    try:
        async with await NotebookLMClient.from_storage(**client_kwargs) as client:
            async def process_manifest_path(manifest_path: Path) -> None:
                manifest = read_json(manifest_path)
                notebook = manifest.get("notebook", {})
                notebook_title = notebook.get("title", "Unknown notebook")
                notebook_id = notebook.get("id", "")

                try:
                    updated_manifest = await start_missing_artifacts_for_manifest(
                        client,
                        manifest=manifest,
                        retry_failed=args.retry_failed,
                    )
                except Exception as exc:
                    print(
                        "{0}: artifact processing failed".format(notebook_title)
                    )
                    print("  Error: {0}".format(exc))
                    return

                write_json(manifest_path, updated_manifest)
                artifact_records = updated_manifest.get("notebook", {}).get("artifacts", [])

                print(
                    "{0}: artifact sync updated ({1})".format(
                        notebook_title,
                        notebook_id,
                    )
                )
                for artifact in artifact_records:
                    line = "  artifact {0}: {1}".format(
                        artifact["type"],
                        artifact["status"],
                    )
                    if artifact.get("title"):
                        line += " ({0})".format(artifact["title"])
                    print(line)
                    if artifact.get("url"):
                        print("    {0}".format(artifact["url"]))
                    if artifact.get("error"):
                        print("    Error: {0}".format(artifact["error"]))

            await asyncio.gather(*[process_manifest_path(path) for path in manifest_paths])
    except Exception as exc:
        print("Artifact processing failed: {0}".format(exc))
        return 1

    return 0


async def run_process_anki(args: argparse.Namespace) -> int:
    manifest_paths = discover_pending_anki_manifest_paths(
        args.processed,
        notebook_id=args.notebook_id,
        retry_failed=args.retry_failed,
    )
    if args.limit is not None:
        manifest_paths = manifest_paths[: args.limit]

    if not manifest_paths:
        print("No pending Anki jobs found in {0}".format(args.processed))
        return 0

    NotebookLMClient = require_notebooklm()
    client_kwargs = build_client_kwargs(args.storage, args.profile)
    semaphore = asyncio.Semaphore(ANKI_MANIFEST_CONCURRENCY)

    try:
        async with await NotebookLMClient.from_storage(**client_kwargs) as client:
            async def process_path(path: Path) -> None:
                async with semaphore:
                    await process_anki_manifest_path(
                        client,
                        manifest_path=path,
                    )

            await asyncio.gather(*[process_path(path) for path in manifest_paths])
    except Exception as exc:
        print("Anki processing failed: {0}".format(exc))
        return 1

    return 0


async def run_watch(args: argparse.Namespace) -> int:
    paths = WorkflowPaths(
        inbox=args.inbox,
        processed=args.processed,
        failed=args.failed,
        state=args.state,
    )
    ensure_directories(paths)
    print(
        "Watching {0} every {1} seconds. Press Ctrl+C to stop.".format(
            paths.inbox, args.interval
        )
    )

    while True:
        try:
            await run_process_inbox(args)
            artifact_args = argparse.Namespace(
                processed=args.processed,
                notebook_id=None,
                limit=None,
                retry_failed=False,
                storage=args.storage,
                profile=args.profile,
            )
            await run_process_artifacts(artifact_args)
            anki_args = argparse.Namespace(
                processed=args.processed,
                notebook_id=None,
                limit=None,
                retry_failed=False,
                storage=args.storage,
                profile=args.profile,
            )
            await run_process_anki(anki_args)
            await asyncio.sleep(args.interval)
        except KeyboardInterrupt:
            print("Watcher stopped.")
            return 0


def add_auth_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--storage",
        type=Path,
        default=None,
        help="Path to notebooklm storage_state.json. Optional if default profile is used.",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="NotebookLM profile name, for example 'default' or 'work'.",
    )


def add_workflow_path_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--inbox", type=Path, default=DEFAULT_INBOX)
    parser.add_argument("--processed", type=Path, default=DEFAULT_PROCESSED)
    parser.add_argument("--failed", type=Path, default=DEFAULT_FAILED)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="study-notebooklm",
        description="Turn study PDFs into NotebookLM notebooks.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    auth_parser = subparsers.add_parser(
        "auth-check", help="Check whether NotebookLM authentication is working."
    )
    add_auth_options(auth_parser)

    create_parser = subparsers.add_parser(
        "create", help="Create a NotebookLM notebook from explicit PDF paths."
    )
    create_parser.add_argument("pdfs", nargs="+", help="One or more PDF files.")
    create_parser.add_argument("--title", default=None, help="Notebook title override.")
    create_parser.add_argument(
        "--wait-timeout",
        type=float,
        default=300.0,
        help="Seconds to wait for uploaded PDFs to finish processing.",
    )
    create_parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    add_auth_options(create_parser)

    process_parser = subparsers.add_parser(
        "process-inbox",
        help="Create notebooks for PDFs found in the inbox folder.",
    )
    process_parser.add_argument(
        "--wait-timeout",
        type=float,
        default=300.0,
        help="Seconds to wait for uploaded PDFs to finish processing.",
    )
    process_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be processed without creating notebooks or moving files.",
    )
    add_workflow_path_options(process_parser)
    add_auth_options(process_parser)

    artifacts_parser = subparsers.add_parser(
        "process-artifacts",
        help="Start or refresh missing mind map, quiz, and video artifacts for created notebooks.",
    )
    artifacts_parser.add_argument(
        "--notebook-id",
        default=None,
        help="Only process artifacts for one specific notebook ID.",
    )
    artifacts_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Process at most this many pending notebooks in one run.",
    )
    artifacts_parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="Retry artifacts that previously failed or timed out.",
    )
    artifacts_parser.add_argument("--processed", type=Path, default=DEFAULT_PROCESSED)
    add_auth_options(artifacts_parser)

    anki_parser = subparsers.add_parser(
        "process-anki",
        help="Add the prompts article, generate Anki cards, and import them via AnkiConnect.",
    )
    anki_parser.add_argument(
        "--notebook-id",
        default=None,
        help="Only process Anki cards for one specific notebook ID.",
    )
    anki_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Process at most this many pending notebooks in one run.",
    )
    anki_parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="Retry notebooks whose Anki step previously failed.",
    )
    anki_parser.add_argument("--processed", type=Path, default=DEFAULT_PROCESSED)
    add_auth_options(anki_parser)

    watch_parser = subparsers.add_parser(
        "watch",
        help="Poll the inbox folder and process PDFs automatically.",
    )
    watch_parser.add_argument(
        "--interval",
        type=int,
        default=30,
        help="Seconds between inbox checks.",
    )
    watch_parser.add_argument(
        "--wait-timeout",
        type=float,
        default=300.0,
        help="Seconds to wait for uploaded PDFs to finish processing.",
    )
    add_workflow_path_options(watch_parser)
    add_auth_options(watch_parser)

    return parser


async def dispatch(args: argparse.Namespace) -> int:
    if args.command == "auth-check":
        return await run_auth_check(args.storage, args.profile)
    if args.command == "create":
        return await run_create_command(args)
    if args.command == "process-inbox":
        return await run_process_inbox(args)
    if args.command == "process-artifacts":
        return await run_process_artifacts(args)
    if args.command == "process-anki":
        return await run_process_anki(args)
    if args.command == "watch":
        return await run_watch(args)
    raise SystemExit("Unknown command: {0}".format(args.command))


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        raise SystemExit(asyncio.run(dispatch(args)))
    except KeyboardInterrupt:
        raise SystemExit(130)


if __name__ == "__main__":
    main()

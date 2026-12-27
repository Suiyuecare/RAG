"""Mirror only the current, reviewed ERP corpus. Never trust a raw checkout."""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import contextlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from load_library import RAG_DIR, signed_headers

REPO = "Suiyuecare/RAG"
REPO_ID = 1471526149
API = "https://api.github.com"
REPOS = "/repos/" + REPO
SYNC = "https://udtlppnrugmtzhigdsxo.supabase.co/functions/v1/knowledge-sync"
SIGNING_ENV_NAME = "KNOWLEDGE_SYNC_SECRET"


class Pause(Exception):
    """Only these fixed codes can go to the ERP or the service log."""


def require(condition, code="conflict"):
    if not condition:
        raise Pause(code)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # Authorization headers and proposal bodies must not follow a moved repo.
    def redirect_request(self, *args, **kwargs):
        return None


def request(url, headers, body=None, method="GET"):
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=35) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if url.startswith(API + "/"):
            if exc.code in (401, 403, 404):
                raise Pause("github_access") from None
            raise Pause("github_retry") from None
        raise Pause("erp_retry") from None
    except (OSError, ValueError):
        raise Pause("network_retry") from None


def erp(payload):
    key = os.environ.get(SIGNING_ENV_NAME, "")
    require(len(key.strip()) >= 32 and key != os.environ.get("LIBRARY_PUBLISH_SECRET"), "sync_config")
    body = json.dumps(payload, ensure_ascii=False).encode()
    headers = signed_headers(key, body)
    headers["X-Core-Module"] = "knowledgesync"
    return request(SYNC, headers, body, "POST")


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def app_jwt():
    key = Path(os.environ.get("RAG_APP_KEY_FILE", ""))
    issuer = os.environ.get("RAG_APP_CLIENT_ID")
    require(issuer and key.is_absolute() and key.is_file() and
            not key.stat().st_mode & 0o077 and not key.resolve().is_relative_to(RAG_DIR), "app_config")
    now = int(time.time())
    claims = json.dumps({"iat": now - 60, "exp": now + 480, "iss": issuer}).encode()
    data = b64url(b'{"alg":"RS256","typ":"JWT"}') + b"." + b64url(claims)
    signed = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key)],
                            input=data, capture_output=True, timeout=10)
    require(signed.returncode == 0, "app_config")
    return (data + b"." + b64url(signed.stdout)).decode("ascii")


def github(path, token, payload=None, method="GET"):
    return request(API + path, {"Accept": "application/vnd.github+json",
                                "Authorization": "Bearer " + token,
                                "Content-Type": "application/json",
                                "User-Agent": "suiyue-knowledge-sync"},
                   json.dumps(payload).encode() if payload is not None else None, method)


def installation_token():
    installation = os.environ.get("RAG_APP_INSTALLATION_ID", "")
    require(re.fullmatch("[0-9]+", installation), "app_config")
    return github(f"/app/installations/{installation}/access_tokens", app_jwt(),
                  {"repository_ids": [REPO_ID], "permissions": {"contents": "write"}}, "POST")["token"]


def private_repo(token):
    repo = github(REPOS, token)
    require(repo.get("id") == REPO_ID and repo.get("full_name") == REPO
            and repo.get("private") is True and repo.get("visibility") == "private"
            and repo.get("default_branch") == "main" and not repo.get("archived"), "repo_not_private")


def configure(path):
    """Literal KEY=value entries only. Do not evaluate a shell or expand secrets."""
    require(path.is_absolute() and path.is_file() and not path.stat().st_mode & 0o077
            and not path.resolve().is_relative_to(RAG_DIR), "sync_config")
    allowed = {SIGNING_ENV_NAME, "RAG_APP_CLIENT_ID", "RAG_APP_INSTALLATION_ID",
               "RAG_APP_KEY_FILE", "ANTHROPIC_API_KEY", "RAG_PRIVATE_MIRROR"}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        require(key in allowed and sep and value.strip(), "sync_config")
        os.environ[key] = value.strip()


ROOT = RAG_DIR / "rag_storage" / "governed"


def snapshot():
    value = erp({"action": "snapshot"})
    require(isinstance(value, dict) and value.get("schema") == 1, "invalid_snapshot")
    docs = value.get("documents")
    require(isinstance(docs, list), "invalid_snapshot")
    seen = set()
    for d in docs:
        require(isinstance(d, dict) and set(d) == {"id","basis","revision","kind","citation","markdown"},
                "invalid_snapshot")
        for attr in ("id", "basis", "revision"):
            require(isinstance(d[attr], str) and re.fullmatch(
                r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", d[attr]), "invalid_snapshot")
        require(d["id"] not in seen and d["kind"] in ("law","policy","culture")
                and isinstance(d["citation"], str) and d["citation"].strip()
                and isinstance(d["markdown"], str) and d["markdown"].strip(), "invalid_snapshot")
        seen.add(d["id"])
    return sorted(docs, key=lambda d: d["id"])


def canonical(docs):
    return json.dumps(docs, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def version(docs):
    return hashlib.sha256(canonical(docs)).hexdigest()


def directory(docs):
    return ROOT / version(docs)


def source(d):
    return (f"【知識 {d['id']}】\n{d['citation']}\n\n{d['markdown']}\n").encode()


def verified_index(docs):
    """Old mixed corpora, failed builds, changed sources and missing manifests are never used."""
    if not docs:
        return False
    folder = directory(docs)
    try:
        if (folder / "ready").read_text() != version(docs):
            return False
        manifest = json.loads((folder / "store/ingested.json").read_text())
        if not isinstance(manifest, dict) or len(manifest) != len(docs):
            return False
        for doc in docs:
            p = folder / "sources" / (doc["id"] + ".md")
            name = p.relative_to(RAG_DIR.parent).as_posix()
            data = source(doc)
            if p.read_bytes() != data or manifest[name]["sha256"] != hashlib.sha256(data).hexdigest():
                return False
        return True
    except (OSError, KeyError, TypeError, ValueError):
        return False


def current_index():
    docs = snapshot()
    require(verified_index(docs), "no_current_index")
    return docs


@contextlib.contextmanager
def locked():
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (ROOT / "build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def build(build_fn):
    with locked():
        docs = snapshot()
        if not docs or verified_index(docs):
            return
        folder = directory(docs)
        # A partial build is isolated. Never merge a revoked version into a new graph.
        if folder.exists():
            folder.rename(ROOT / ("incomplete-" + str(uuid.uuid4())))
        (folder / "sources").mkdir(parents=True)
        files = []
        for d in docs:
            path = folder / "sources" / (d["id"] + ".md")
            data = source(d)
            path.write_bytes(data)
            files.append((path, hashlib.sha256(data).hexdigest()))
        os.environ.update(WORKING_DIR=str(folder / "store"), OUTPUT_DIR=str(folder / "parsed"))
        build_fn(files)
        require(snapshot() == docs, "revision_changed")
        (folder / "ready").write_text(version(docs))
        require(verified_index(docs), "index_incomplete")


def mirror(docs):
    # Optional second copy. Public repositories never receive a title, body or metadata.
    token = installation_token()
    private_repo(token)
    path = REPOS + "/contents/approved.json"
    head = github(REPOS + "/git/ref/heads/main", token)["object"]["sha"]
    require(re.fullmatch("[a-f0-9]{40}", head), "github_retry")
    entries = github(REPOS + "/contents?ref=" + head, token)
    require(isinstance(entries, list) and len(entries) < 1000, "directory_limit")
    existing = next((e for e in entries if e["name"] == "approved.json"), None)
    data = canonical(docs)
    payload = {"branch":"main", "message":"更新已核准知識快照", "content":base64.b64encode(data).decode()}
    if existing:
        require(existing["type"] == "file" and re.fullmatch("[a-f0-9]{40}", existing["sha"]), "github_retry")
        payload["sha"] = existing["sha"]
        blob = github(REPOS + "/git/blobs/" + existing["sha"], token)
        if base64.b64decode(blob["content"]) == data:
            return
    require(snapshot() == docs, "revision_changed")
    private_repo(token)
    github(path, token, payload, "PUT")


def step():
    docs = snapshot()
    if docs and not verified_index(docs):
        env = {k: v for k, v in os.environ.items() if not k.startswith("RAG_APP_")}
        proc = subprocess.run([sys.executable, "ingest.py"], cwd=RAG_DIR, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        require(proc.returncode == 0, "index_retry")
        docs = current_index()
    if os.getenv("RAG_PRIVATE_MIRROR") == "1":
        mirror(docs)
    print(f"current: {len(docs)} approved documents", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--check", action="store_true", help="check ERP connection only")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.config:
        configure(args.config)
    if args.check:
        docs = snapshot()
        print("approved:", len(docs), "current index:", verified_index(docs))
        if os.getenv("RAG_PRIVATE_MIRROR") == "1":
            private_repo(installation_token())
        return
    if args.once:
        step()
        return
    while True:
        try:
            step()
        except Pause as exc:
            print(str(exc), file=sys.stderr, flush=True)
        time.sleep(60)


if __name__ == "__main__":
    try:
        main()
    except Pause as err:
        sys.exit(str(err))

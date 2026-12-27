"""Build an allowlisted worker bundle and stage launchd jobs without loading them."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import pwd
import stat
import subprocess
import sys
import tempfile

ROOT = Path("/opt/suiyue")
REPO = Path(__file__).resolve().parents[1]
JOBS = {"sync": ("knowledge-sync", "knowledge_sync.py", "knowledge.env"),
        "law": ("knowledge-law-watch", "law_watch.py", "law-watch.env")}
COMMON = ("load_library.py", "ops/host_jobs.py")
INDEX = ("ingest.py", "query.py", "claude_rag.py", "requirements.txt")
REGION = "Asia/Taipei"


def label(job):
    return "com.suiyue." + JOBS[job][0]


def files(job):
    return COMMON + (JOBS[job][1], "ops/" + label(job) + ".plist") + (INDEX if job == "sync" else ())


def bundle(dest):
    """Never copy the checkout, Git history, documents, .env, logs or indexes."""
    if not dest.is_absolute() or dest.resolve().is_relative_to(REPO) or dest.exists():
        raise ValueError("new_directory_outside_checkout_required")
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        rag = Path(tmp) / "RAG"
        (rag / "ops").mkdir(parents=True, mode=0o700)
        manifest = {}
        for name in sorted(set(files("sync") + files("law"))):
            src = REPO / name
            if src.resolve() != src or not src.is_file():
                raise ValueError("unexpected_source")
            data = src.read_bytes()
            if name.endswith(".py"):
                compile(data, name, "exec")
            if name.endswith(".plist"):
                plistlib.loads(data)
            (rag / name).write_bytes(data)
            manifest[name] = hashlib.sha256(data).hexdigest()
        (rag / "ops/worker-files.json").write_text(json.dumps(manifest, indent=2) + "\n")
        # Exclusive creation avoids overwriting a previous release or an active job.
        dest.mkdir(mode=0o700)
        rag.rename(dest / "RAG")
    return {"files": len(manifest), "staged": False}


def safe(path, uid, *, folder=False, mode=None):
    try:
        info = path.lstat()
        return (path.resolve() == path and info.st_uid == uid and
                (stat.S_ISDIR if folder else stat.S_ISREG)(info.st_mode) and
                (stat.S_IMODE(info.st_mode) == mode if mode else not info.st_mode & 0o022))
    except OSError:
        return False


def audit(job):
    """Offline. Check file metadata only for credentials. Never invoke a worker here."""
    uid = os.geteuid()
    root = ROOT
    rag = root / "RAG"
    secret = root / "secrets" / JOBS[job][2]
    problems = []
    if not safe(root, uid, folder=True) and not safe(root, 0, folder=True):
        problems.append("worker_root_or_owner")
    if not uid:
        problems.append("run_as_dedicated_non_root_account")
    if not str(Path("/etc/localtime").resolve()).endswith("/" + REGION):
        problems.append("timezone_not_Asia_Taipei")
    if not safe(rag, uid, folder=True) or not safe(rag / "ops", uid, folder=True):
        problems.append("worker_directory_or_owner")
    if (rag / ".env").exists() or (rag / ".env").is_symlink():
        problems.append("checkout_env_forbidden")
    if not safe(root / "logs", uid, folder=True, mode=0o700):
        problems.append("private_logs_directory")
    if not safe(root / "secrets", uid, folder=True, mode=0o700):
        problems.append("private_secrets_directory")
    if not safe(secret, uid, mode=0o600) or not 1 <= secret.stat().st_size <= 2048 or secret.stat().st_nlink != 1:
        problems.append("missing_or_unsafe_" + secret.name)
    python = rag / ".venv/bin/python"
    if not safe(rag / ".venv", uid, folder=True) or not python.is_file() or not os.access(python, os.X_OK):
        problems.append("missing_virtual_environment")
    if job == "sync" and not safe(rag / "rag_storage", uid, folder=True, mode=0o700):
        problems.append("private_index_directory")
    manifest = rag / "ops/worker-files.json"
    if not safe(manifest, uid):
        problems.append("missing_release_manifest")
    else:
        digests = json.loads(manifest.read_text())
        if any(not safe(rag / name, uid) or hashlib.sha256((rag / name).read_bytes()).hexdigest()
               != digests.get(name) for name in files(job)):
            problems.append("release_differs_from_bundle")
    return problems


def loaded(domain, job):
    # Discard all details. launchctl print can contain sensitive environment values.
    status = subprocess.run(["/bin/launchctl", "print", domain + "/" + label(job)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10).returncode
    return {0: True, 113: False}.get(status)


def template(job, account):
    config = plistlib.loads((ROOT / "RAG/ops" / (label(job) + ".plist")).read_bytes())
    expected = {"Label", "WorkingDirectory", "ProgramArguments", "StandardOutPath", "StandardErrorPath"}
    expected |= {"StartCalendarInterval"} if job == "law" else {"KeepAlive", "ThrottleInterval"}
    if (set(config) != expected or config["Label"] != label(job) or
            config["WorkingDirectory"] != str(ROOT / "RAG") or
            (job == "law" and config["StartCalendarInterval"] != {"Hour": 6, "Minute": 20}) or
            (job == "sync" and (config["KeepAlive"] is not True or config["ThrottleInterval"] != 60))):
        raise ValueError("unexpected_template")
    for key in ("StandardOutPath", "StandardErrorPath"):
        path = Path(config[key])
        if path.parent != ROOT / "logs" or path.is_symlink() or (path.exists() and
                (not safe(path, account.pw_uid, mode=0o600) or path.stat().st_nlink != 1)):
            raise ValueError("unsafe_log")
    if account.pw_uid == 0:
        raise ValueError("dedicated_account_required")
    config.update(UserName=account.pw_name, Umask=0o077,
                  EnvironmentVariables={"HOME": account.pw_dir, "HF_HUB_OFFLINE": "1", "PYTHONNOUSERSITE": "1"},
                  ProgramArguments=[str(ROOT / "RAG/.venv/bin/python"), "-I", "-B", "-u",
                                    str(ROOT / "RAG/ops/host_jobs.py"), "run", job])
    return config


def runtime(job, probe=False):
    """Only called on the managed host, never from audit or bundle."""
    if (sys.version_info[:2] != (3, 12) or REPO != ROOT / "RAG" or
            Path(sys.prefix) != REPO / ".venv" or audit(job)):
        raise ValueError("host_not_ready")
    os.umask(0o077)
    os.chdir(REPO)
    os.environ.clear()
    os.environ.update(HOME=pwd.getpwuid(os.geteuid()).pw_dir, PATH="/usr/bin:/bin",
                      PYTHONNOUSERSITE="1", HF_HUB_OFFLINE="1")
    sys.path.insert(0, str(REPO))
    cfg = ROOT / "secrets" / JOBS[job][2]
    # Probe and startup both require valid format. No key on command lines or in output.
    expected = {"KNOWLEDGE_LAW_WATCH_SECRET"} if job == "law" else {"KNOWLEDGE_SYNC_SECRET", "ANTHROPIC_API_KEY"}
    values = {}
    for line in cfg.read_text().splitlines():
        key, sep, value = line.partition("=")
        if (key not in expected or key in values or not sep or not value or value != value.strip()
                or value[0] in (chr(34), chr(39), '$')):
            raise ValueError("bad_config")
        values[key] = value
    if set(values) != expected or any(len(v) < 32 for k, v in values.items() if k.endswith("_SECRET")):
        raise ValueError("bad_config")
    if probe:
        if job == "law":
            import law_watch
            result = law_watch.rpc(values[law_watch.SIGNING_ENV_NAME], {"action": "list", "after": None})
            if not isinstance(result.get("items"), list):
                raise ValueError("bad_response")
        else:
            from importlib.metadata import version
            for item in (REPO / "requirements.txt").read_text().splitlines():
                if item.strip() and not item.startswith("#"):
                    name, pin = item.split("==")
                    if version(name) != pin:
                        raise ValueError("dependency_version")
            import knowledge_sync
            knowledge_sync.configure(cfg)
            from sentence_transformers import SentenceTransformer
            import claude_rag
            SentenceTransformer(claude_rag.EMBEDDING_MODEL, local_files_only=True)
            knowledge_sync.snapshot()
        return
    os.execv(sys.executable, [sys.executable, "-B", "-u", JOBS[job][1], "--config", str(cfg)])


def stage(job, dest):
    problems = audit(job)
    if problems or REPO != ROOT / "RAG":
        raise ValueError("check_host_first")
    if not safe(dest, os.geteuid(), folder=True, mode=0o700) or dest.is_relative_to(REPO):
        raise ValueError("use_private_staging_directory")
    if loaded("system", job) is not False or loaded("gui/" + str(os.geteuid()), job) is True:
        raise ValueError("job_present_or_unknown")
    plan = template(job, pwd.getpwuid(os.geteuid()))
    out = dest / (label(job) + ".plist")
    if out.exists() or (Path("/Library/LaunchDaemons") / out.name).exists():
        raise ValueError("existing_job")
    # Explicit stage probes authentication. It never calls the law report or builds an index.
    cmd = plan["ProgramArguments"][:-2] + ["probe", job]
    subprocess.run(cmd, timeout=180, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if audit(job):
        raise ValueError("worker_changed_during_probe")
    with out.open("xb") as fp:
        plistlib.dump(plan, fp)
    return {"job": label(job), "staged": True, "loaded": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("bundle").add_argument("destination", type=Path)
    actions.add_parser("audit")
    for action in ("stage", "run", "probe"):
        sub = actions.add_parser(action)
        sub.add_argument("job", choices=JOBS)
        if action == "stage":
            sub.add_argument("destination", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "audit":
            report = {j: {"problems": audit(j), "system_loaded": loaded("system", j),
                          "user_loaded": loaded("gui/" + str(os.geteuid()), j)} for j in JOBS}
            print(json.dumps(report, indent=2))
            return int(any(r["problems"] or r["system_loaded"] is None for r in report.values()))
        if args.action == "bundle":
            print(json.dumps(bundle(args.destination)))
        elif args.action == "stage":
            print(json.dumps(stage(args.job, args.destination)))
        else:
            runtime(args.job, args.action == "probe")
        return 0
    except Exception:
        print("Operation stopped. Check the offline audit, release, dependencies and ERP connection.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

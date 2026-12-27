"""Server-side policy circulation. No content writes, network listener or scheduler.

Only the EDOC service receives a writer. Bind scope, identity, current approvals
and roster on the server, never from request fields. Use one dedicated SQLite
connection per worker. The calling service owns connection and file permissions.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from uuid import UUID

TAIPEI = dt.timezone(dt.timedelta(hours=8))
EVENT = "knowledge.policy.effective.v1"
LEASE_SECONDS = 120
ACK = ("accepted", "duplicate")
HEADER = {"event_id", "producer", "event_type", "occurred_at", "idempotency_key", "payload"}
FIELDS = {"legal_entity_id", "org_unit_id", "source_id", "policy_id",
          "revision", "effective_on", "training_required"}


class Rejected(ValueError):
    """Only stable failure codes may cross the service boundary."""


def require(condition, reason="invalid_event"):
    if not condition:
        raise Rejected(reason)


def uuid(value):
    try:
        require(isinstance(value, str) and len(value) == 36)
        parsed = UUID(value)
    except ValueError:
        raise Rejected("invalid_uuid") from None
    require(parsed.int and str(parsed) == value, "invalid_uuid")
    return value


def date(value):
    try:
        parsed = dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        raise Rejected("invalid_date") from None
    require(parsed.isoformat() == value, "invalid_date")
    return parsed


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def validate(event, now):
    require(type(event) is dict and event.keys() == HEADER)
    require(event["producer"] == "edoc" and event["event_type"] == EVENT, "wrong_source")
    uuid(event["event_id"])
    key = event["idempotency_key"]
    require(isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,200}", key))
    timestamp = event["occurred_at"]
    require(isinstance(timestamp, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-5][0-9])", timestamp))
    try:
        occurred = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        raise Rejected("invalid_time") from None
    require(occurred <= now, "future_event")
    p = event["payload"]
    require(type(p) is dict and p.keys() == FIELDS)
    for key in ("legal_entity_id", "org_unit_id", "source_id", "policy_id"):
        uuid(p[key])
    require(type(p["revision"]) is int and 0 < p["revision"] <= 2147483647)
    require(type(p["training_required"]) is bool)
    require(date(p["effective_on"]) <= now.date(), "not_effective")
    return p


@dataclass(frozen=True)
class Release:
    """Trusted crosswalk of the current EDOC approval and ERP knowledge review.

    payload is reconstructed from the approved record, not echoed from an event.
    The integer edition and the knowledge proposal UUID are different identifiers.
    """
    payload: dict
    status: str
    document_id: str
    proposal_id: str
    basis_id: str
    readers: frozenset[str]
    valid_until: str | None = None


def approved_snapshot():
    """Opt-in integration with the governed worker. Never read the checkout."""
    from knowledge_sync import snapshot
    return snapshot()


SCHEMA = """
create table if not exists policy_editions (
    event_id text primary key, delivery_key text not null unique,
    entity text not null, unit text not null, policy text not null,
    rev integer not null, envelope text not null, fingerprint text not null,
    status text not null check(status in ('active','superseded','revoked')),
    delivery text not null check(delivery in ('pending','accepted','duplicate','cancelled')),
    created_at text not null, ended_at text, sent_at text, invalidated_at text,
    attempts integer not null default 0, last_attempt text, last_result text, lease_until integer,
    unique(entity,unit,policy,rev)
);
create unique index if not exists one_current_policy
    on policy_editions(entity,unit,policy) where status='active';
"""


class PolicyDispatch:
    """One trusted source binding and one legal entity/unit per instance."""

    def __init__(self, db, *, legal_entity_id, org_unit_id, lookup, identity, authorize_event,
                 documents=approved_snapshot, clock=lambda: dt.datetime.now(TAIPEI),
                 enabled=False):
        self.scope = (uuid(legal_entity_id), uuid(org_unit_id))
        self.lookup, self.identity, self.documents = lookup, identity, documents
        self.authorize_event = authorize_event
        self.enabled, self.clock = enabled, clock
        self.db = db
        if enabled is True:
            require(not db.in_transaction, "dedicated_connection_required")
            db.row_factory = sqlite3.Row
            db.executescript(SCHEMA)

    def _now(self):
        require(self.enabled is True, "disabled")
        moment = self.clock()
        require(moment.utcoffset() is not None, "invalid_clock")
        return moment.astimezone(TAIPEI)

    def _source(self, event):
        # Compare the complete envelope to EDOC's server-side outbox and approval.
        # A payload match alone cannot prove who issued this event or that it is live.
        try:
            authorized = self.authorize_event(event)
        except Exception:
            raise Rejected("approval_unavailable") from None
        require(authorized is True, "source_not_authorized")

    def _release(self, policy):
        uuid(policy)
        try:
            record = self.lookup(*self.scope, policy)
        except Exception:
            raise Rejected("approval_unavailable") from None
        require(isinstance(record, Release), "unknown_policy")
        p = record.payload
        require(type(p) is dict and p.keys() == FIELDS, "invalid_mapping")
        require((p["legal_entity_id"], p["org_unit_id"], p["policy_id"])
                == (*self.scope, policy), "wrong_scope")
        return record

    def _evidence(self, p, now, actor=None, documents=None):
        release = self._release(p["policy_id"])
        require(release.status == "approved" and canonical(release.payload) == canonical(p),
                "not_current")
        require(release.valid_until is None or date(release.valid_until) >= now.date(), "expired")
        require(isinstance(release.readers, frozenset), "invalid_roster")
        require(release.readers, "empty_roster")
        for person in release.readers:
            uuid(person)
        if actor is not None:
            require(actor in release.readers, "forbidden")
        ids = (uuid(release.document_id), uuid(release.proposal_id), uuid(release.basis_id))
        try:
            corpus = self.documents() if documents is None else documents
            docs = [d for d in corpus if d["id"] == ids[0]]
        except Exception:
            raise Rejected("snapshot_unavailable") from None
        require(len(docs) == 1, "not_published")
        doc = docs[0]
        require(doc.get("kind") == "policy" and (doc.get("revision"), doc.get("basis")) == ids[1:]
                and all(isinstance(doc.get(f), str) and doc[f].strip() for f in ("citation", "markdown")),
                "unverified_policy")
        fingerprint = hashlib.sha256(canonical(doc).encode()).hexdigest()
        # A snapshot request may straddle revocation, transfer or Taipei midnight.
        # Recheck the independent authority before exposing content or dispatching.
        fresh = self._release(p["policy_id"])
        require(fresh == release and canonical(fresh.payload) == canonical(p), "not_current")
        require(fresh.valid_until is None or date(fresh.valid_until) >= self._now().date(), "expired")
        if actor is not None:
            require(actor == self._person() and actor in fresh.readers, "forbidden")
        return doc, fingerprint

    def _latest(self, policy):
        return self.db.execute(
            "select * from policy_editions where entity=? and unit=? and policy=? "
            "order by rev desc limit 1", (*self.scope, policy)).fetchone()

    def _previous(self, event):
        p = event["payload"]
        latest = self._latest(p["policy_id"])
        same = latest is not None and latest["rev"] == p["revision"]
        if latest:
            require(p["revision"] >= latest["rev"], "stale_revision")
            if same:
                require(latest["status"] == "active", "revoked")
                require(json.loads(latest["envelope"])["payload"] == p, "revision_conflict")
        seen = self.db.execute(
            "select event_id from policy_editions where event_id=? or delivery_key=?",
            (event["event_id"], event["idempotency_key"])).fetchall()
        require(not seen or (same and all(r[0] == latest["event_id"] for r in seen)),
                "delivery_conflict")
        return latest, same

    def receive(self, event, *, authenticated_producer):
        """Only call from the authenticated EDOC consumer, not a public RPC."""
        now = self._now()
        require(authenticated_producer == "edoc", "forbidden")
        p = validate(event, now)
        require((p["legal_entity_id"], p["org_unit_id"]) == self.scope, "wrong_scope")
        policy, rev = p["policy_id"], p["revision"]
        envelope = canonical(event)
        self._source(event)
        self._previous(event)
        # Never hold a writer lock while reading the remote approval or snapshot.
        _, fingerprint = self._evidence(p, now)
        self._source(event)
        require(canonical(event) == envelope, "revision_conflict")
        with self.db:
            self.db.execute("begin immediate")
            latest, same = self._previous(event)
            if same:
                require(latest["fingerprint"] == fingerprint, "revision_conflict")
                return {"status": "duplicate"}
            if latest and latest["status"] == "active":
                self._end(latest, "superseded", now)
            self.db.execute(
                "insert into policy_editions(event_id,delivery_key,entity,unit,policy,rev,"
                "envelope,fingerprint,status,delivery,created_at) values(?,?,?,?,?,?,?,?,'active',?,?)",
                (event["event_id"], event["idempotency_key"], *self.scope, policy, rev,
                 envelope, fingerprint, "pending", now.isoformat()))
        return {"status": "accepted"}

    def _end(self, row, status, now):
        self.db.execute("update policy_editions set status=?, ended_at=?, lease_until=null, "
                        "delivery=case when delivery='pending' then 'cancelled' else delivery end "
                        "where event_id=? and status='active'", (status, now.isoformat(), row["event_id"]))

    def reconcile(self, policy):
        """A missed lookup is not a revocation. Require an explicit authoritative decision."""
        now = self._now()
        row = self._latest(uuid(policy))
        require(row is not None, "unknown_policy")
        if row["status"] != "active":
            return row["status"]
        release = self._release(policy)
        require(canonical(release.payload) == canonical(json.loads(row["envelope"])["payload"]),
                "not_current")
        if release.status == "revoked" or (release.valid_until is not None
                                            and date(release.valid_until) < now.date()):
            with self.db:
                self.db.execute("begin immediate")
                self._still_active(row)
                self._end(row, "revoked", now)
            return "revoked"
        self._checked(policy, row["rev"], now)
        return "active"

    def _still_active(self, row):
        fresh = self._latest(row["policy"])
        require(fresh and fresh["event_id"] == row["event_id"] and fresh["status"] == "active",
                "not_current")
        return fresh

    def _checked(self, policy, rev, now, actor=None, documents=None):
        row = self._latest(uuid(policy))
        require(row and row["status"] == "active" and type(rev) is int and row["rev"] == rev,
                "not_current")
        event = json.loads(row["envelope"])
        p = validate(event, now)
        require((event["event_id"], event["idempotency_key"]) ==
                (row["event_id"], row["delivery_key"]), "invalid_mapping")
        require((p["legal_entity_id"], p["org_unit_id"], p["policy_id"], p["revision"])
                == (*self.scope, policy, rev), "invalid_mapping")
        doc, fingerprint = self._evidence(p, now, actor, documents)
        self._source(event)
        require(fingerprint == row["fingerprint"], "revision_conflict")
        return self._still_active(row), event, doc

    def current(self, policy, revision):
        """Server-only version check for downstream consumers. No article or people."""
        row, event, _ = self._checked(policy, revision, self._now())
        return dict(event["payload"], event_id=row["event_id"])

    def _person(self):
        try:
            return uuid(self.identity(*self.scope))
        except Exception:
            raise Rejected("forbidden") from None

    def open_policy(self, policy, revision):
        """Read the approved text for the signed-in employee. This never acknowledges it."""
        now = self._now()
        _, _, doc = self._checked(policy, revision, now, self._person())
        return {"policy_id": policy, "revision": revision, "citation": doc["citation"],
                "markdown": doc["markdown"]}

    def pending(self):
        """Freshness check the worklist and recheck immediately before each delivery."""
        now = self._now()
        rows = self.db.execute(
            "select policy,rev from policy_editions where entity=? and unit=? "
            "and status='active' and delivery='pending' and (lease_until is null or lease_until<=?) "
            "order by created_at,policy", (*self.scope, now.timestamp())).fetchall()
        if not rows:
            return []
        try:
            corpus = list(self.documents())
        except Exception:
            raise Rejected("snapshot_unavailable") from None
        result = []
        for row in rows:
            try:
                self._checked(row["policy"], row["rev"], now, documents=corpus)
            except Rejected as exc:
                if str(exc) in ("approval_unavailable", "snapshot_unavailable"):
                    raise
                continue
            result.append({"policy_id": row["policy"], "revision": row["rev"]})
        return result

    def dispatch(self, policy, revision, send):
        """Forward to Academy. It owns both reading and conditional course tasks.

        Persist attempts before crossing the process boundary. A lost reply can
        be retried with the original EDOC key. The receiver must deduplicate it
        and enforce current status again when opening/completing any task.
        """
        checked, event, _ = self._checked(policy, revision, self._now())
        now = self._now()
        with self.db:
            self.db.execute("begin immediate")
            row = self._still_active(checked)
            if row["delivery"] != "pending":
                return {"status": "duplicate"}
            require(not row["lease_until"] or row["lease_until"] <= now.timestamp(),
                    "delivery_in_progress")
            self.db.execute("update policy_editions set attempts=attempts+1,last_attempt=?,"
                            "last_result='unconfirmed', lease_until=? where event_id=?",
                            (now.isoformat(), int(now.timestamp()) + LEASE_SECONDS, row["event_id"]))

        # A crashed worker relinquishes its claim at expiry. Only the same attempt
        # may release the lease or record success, even if an old response arrives.
        attempt = (row["event_id"], row["attempts"] + 1)
        try:
            try:
                reply = send(event)
            except Exception:
                raise Rejected("delivery_retry") from None
            require(isinstance(reply, dict) and reply.get("status") in ACK,
                    "delivery_retry")
            status = reply["status"]
            self._checked(policy, revision, self._now())
        except Rejected:
            with self.db:
                self.db.execute("update policy_editions set lease_until=null "
                                "where event_id=? and attempts=?", attempt)
            raise
        with self.db:
            self.db.execute("begin immediate")
            self._still_active(row)
            update = self.db.execute(
                "update policy_editions set delivery=?, last_result=?, sent_at=?, lease_until=null "
                "where event_id=? and attempts=? and delivery='pending'",
                (status, status, self._now().isoformat(), *attempt))
            require(update.rowcount == 1, "attempt_superseded")
        return {"status": status}

    def cycle(self, academy, query):
        """One explicit server pass with Academy's knowledge_relay adapter.

        A previous delivery still needs a fresh proof. Never use pending() as a
        filter for renewals: a missing basis must invalidate the remote receipt.
        A failure on one policy must not prevent rechecking other policies.
        """
        now = self._now()
        rows = self.db.execute(
            "select policy,rev,event_id,status,delivery from policy_editions e "
            "where entity=? and unit=? and ((status='active' and (lease_until is null or lease_until<=?)) "
            "or (status='revoked' and attempts>0 and invalidated_at is null "
            "and not exists (select 1 from policy_editions newer where newer.entity=e.entity "
            "and newer.unit=e.unit and newer.policy=e.policy and newer.rev>e.rev))) "
            "order by created_at,policy", (*self.scope, now.timestamp())).fetchall()
        results = []
        for row in rows:
            policy, rev = row["policy"], row["rev"]
            try:
                if row["status"] == "revoked":
                    # Reconcile may have closed the edition before the next renewal.
                    # Invalidate even if the original acceptance reply was lost.
                    result = query("select academy_private.verify_policy(%s, %s, %s::jsonb)",
                                   (policy, rev, None))
                    require(result.get("active") is False, "withdrawal_unconfirmed")
                    with self.db:
                        self.db.execute("update policy_editions set invalidated_at=? "
                                        "where event_id=? and status='revoked'",
                                        (self._now().isoformat(), row["event_id"]))
                    status = "revoked"
                elif row["delivery"] == "pending":
                    status = academy.relay(self, policy, rev, query)["status"]
                    require(status in ACK, "delivery_retry")
                else:
                    proof = academy.renew(self, policy, rev, query)
                    status = "verified" if proof.get("active") is True else "held"
            except Rejected:
                status = "held"
            except Exception:
                status = "retry"
            results.append({"policy_id": policy, "revision": rev, "status": status})
        return results

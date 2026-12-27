"""Isolated policy tests: no ERP, GitHub, AI, user data or network."""
from __future__ import annotations

import copy
import datetime as dt
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from policy_dispatch import EVENT, PolicyDispatch, Release, Rejected, TAIPEI


def uid(number):
    return f"14000000-0000-4000-8000-{number:012}"


ENTITY, UNIT, SOURCE, POLICY, ANA, BO = map(uid, range(1, 7))


def issue(rev, training=None):
    day = "2026-12-25" if rev == 1 else "2026-12-26"
    return {
        "event_id": uid(100 + rev), "event_type": EVENT, "producer": "edoc",
        "occurred_at": day + "T00:00:00+08:00",
        "idempotency_key": f"policy:{POLICY}:{rev}",
        "payload": {"legal_entity_id": ENTITY, "org_unit_id": UNIT, "source_id": SOURCE,
                    "revision": rev, "policy_id": POLICY, "effective_on": day,
                    "training_required": (rev == 2) if training is None else training},
    }


class Registry:
    """Independent server fixtures. Never create this mapping from received data."""
    now = dt.datetime(2026, 12, 26, 0, 0, tzinfo=TAIPEI)
    person = ANA

    def __init__(self):
        self.approve(1)

    def approve(self, rev):
        self.record = Release(issue(rev)["payload"], "approved", uid(10), uid(20 + rev),
                              uid(30 + rev), frozenset({ANA, BO}))
        self.docs = [{"id": uid(10), "revision": uid(20 + rev), "basis": uid(30 + rev),
                      "kind": "policy", "citation": f"Fixture §{rev}", "markdown": f"Example {rev}"}]

    def service(self, db, **opts):
        def lookup(entity, unit, policy):
            if (entity, unit, policy) == (ENTITY, UNIT, POLICY):
                return self.record

        kw = dict(legal_entity_id=ENTITY, org_unit_id=UNIT, enabled=True,
                  identity=lambda *_: self.person, lookup=lookup,
                  authorize_event=lambda event: True,  # trusted transport test double
                  clock=lambda: self.now, documents=lambda: self.docs)
        return PolicyDispatch(db, **{**kw, **opts})


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.reg = Registry()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.service = self.reg.service(self.db)

    def receive(self, e, producer="edoc"):
        return self.service.receive(e, authenticated_producer=producer)["status"]

    def denied(self, code=".*"):
        return self.assertRaisesRegex(Rejected, code)

    def count(self):
        return self.db.execute("select count(*) from policy_editions").fetchone()[0]

    def test_off_creates_nothing_and_calls_nobody(self):
        with sqlite3.connect(":memory:") as db:
            off = self.reg.service(db, enabled=False, documents=lambda: self.fail("offline"))
            for action in (lambda: off.receive(issue(1), authenticated_producer="edoc"),
                           off.pending, lambda: off.current(POLICY, 1)):
                with self.denied("disabled"):
                    action()
            self.assertIsNone(db.execute("select name from sqlite_master").fetchone())
        db.close()

    def test_edition_one_dispatches_only_reading_and_no_double_assignment(self):
        self.assertEqual(self.receive(issue(1)), "accepted")
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.service.pending(), [{"policy_id": POLICY, "revision": 1}])
        self.assertEqual(self.service.open_policy(POLICY, 1)["markdown"], "Example 1")
        messages = []
        def academy(event):
            messages.append(event)
            return {"status": "accepted"}
        for result in ("accepted", "duplicate"):
            self.assertEqual(self.service.dispatch(POLICY, 1, academy)["status"], result)
        self.assertEqual(self.service.pending(), [])
        self.assertEqual(messages, [issue(1)])
        self.assertFalse(messages[0]["payload"]["training_required"])

    def test_correction_supersedes_pending_delivery_and_preserves_original_result(self):
        self.receive(issue(1))
        self.service.dispatch(POLICY, 1, lambda _: {"status": "accepted"})
        self.reg.approve(2)
        with self.denied("not_current"):
            self.service.open_policy(POLICY, 1)
        self.assertEqual(self.receive(issue(2)), "accepted")
        self.assertEqual(self.service.current(POLICY, 2)["event_id"], uid(102))
        self.assertEqual(self.service.pending(), [{"policy_id": POLICY, "revision": 2}])
        with self.denied("not_current"):
            self.service.current(POLICY, 1)
        with self.denied("stale_revision"):
            self.receive(issue(1))
        self.reg.approve(3)
        self.receive(issue(3))
        self.assertEqual(self.service.pending(), [{"policy_id": POLICY, "revision": 3}])
        with self.denied("not_current"):
            self.service.dispatch(POLICY, 2, self.fail)
        states = self.db.execute("select status,delivery from policy_editions order by rev")
        self.assertEqual(list(map(tuple, states)), [
            ("superseded", "accepted"), ("superseded", "cancelled"), ("active", "pending")])

    def test_replay_cannot_duplicate_even_when_resent_in_new_envelope(self):
        e = issue(1)
        self.receive(e)
        self.assertEqual(self.receive(e), "duplicate")
        self.assertEqual(self.receive(dict(e, event_id=uid(777), idempotency_key="different")), "duplicate")
        self.assertEqual(self.count(), 1)
        with self.denied("revision_conflict"):
            self.receive(issue(1, True))
        self.reg.approve(2)
        for key in ("event_id", "idempotency_key"):
            with self.denied("delivery_conflict"):
                self.receive({**issue(2), key: e[key]})
        self.assertEqual(self.count(), 1)

    def test_source_envelope_and_current_decision_must_be_verified(self):
        approved = issue(1)
        self.service = self.reg.service(self.db, authorize_event=lambda event: approved == event)
        with self.denied("source_not_authorized"):
            self.receive(dict(issue(1), event_id=uid(888)))
        self.assertEqual(self.count(), 0)
        self.receive(issue(1))
        approved = None
        with self.denied("source_not_authorized"):
            self.service.current(POLICY, 1)
        with self.denied("source_not_authorized"):
            self.service.open_policy(POLICY, 1)
        self.assertEqual(self.service.pending(), [])

    def test_forged_sender_or_scope_binding(self):
        for sender in ("", None, "academy", "island", "hr"):
            with self.denied("forbidden"):
                self.receive(issue(1), sender)
        for field in ("legal_entity_id", "org_unit_id", "source_id", "policy_id"):
            e = issue(1)
            e["payload"][field] = uid(700)
            with self.denied():
                self.receive(e)
        e = issue(1)
        self.reg.record.payload["org_unit_id"] = uid(720)
        with self.denied("wrong_scope"):
            self.receive(e)
        self.assertEqual(self.count(), 0)

    def test_bad_envelope_never_persists_extra_fields(self):
        for key, value in (("event_id", "not-uuid"), ("idempotency_key", "a b"),
                           ("producer", "island"), ("event_type", "work.item.changed.v1"),
                           ("occurred_at", "2026-12-25T00:00:00"), ("body", "canary")):
            with self.denied():
                self.receive({**issue(1), key: value})
        for k, value in (("revision", True), ("revision", 0), ("revision", 2**62),
                         ("revision", 1.0), ("training_required", 1), ("approved", True),
                         ("title", "canary"), ("effective_on", "2026-02-29"),
                         ("effective_on", "2026-12-28")):
            e = issue(1)
            e["payload"][k] = value
            with self.denied():
                self.receive(e)
        self.assertNotIn("canary", str(list(self.db.iterdump())))
        self.assertEqual(self.count(), 0)

    def test_taipei_boundary_and_expiry(self):
        self.reg.approve(2)
        self.reg.now = dt.datetime(2026, 12, 25, 15, 59, 59, tzinfo=dt.timezone.utc)
        with self.denied():
            self.receive(issue(2))
        self.reg.now += dt.timedelta(seconds=1)
        self.reg.record = replace(self.reg.record, valid_until="2026-12-26")
        self.receive(issue(2))
        self.reg.now += dt.timedelta(days=1)
        self.assertEqual(self.service.pending(), [])
        with self.denied("expired"):
            self.service.open_policy(POLICY, 2)
        self.assertEqual(self.service.reconcile(POLICY), "revoked")

    def test_only_published_policy_with_exact_approval_and_basis(self):
        saved = copy.deepcopy(self.reg.docs)
        for status in ("pending", "rejected", "revoked"):
            self.reg.record = replace(self.reg.record, status=status)
            with self.denied("not_current"):
                self.receive(issue(1))
        self.reg.approve(1)
        for key, value in (("id", uid(999)), ("revision", uid(1)), ("basis", uid(55)),
                           ("kind", "culture"), ("citation", ""), ("markdown", "")):
            self.reg.docs = [{**saved[0], key: value}]
            with self.denied():
                self.receive(issue(1))
        for docs in ([], saved * 2):
            self.reg.docs = docs
            with self.denied():
                self.receive(issue(1))
        self.assertEqual(self.count(), 0)
        self.reg.docs = saved
        self.receive(issue(1))
        self.reg.docs[0]["markdown"] = "silent overwrite"
        with self.denied("revision_conflict"):
            self.service.open_policy(POLICY, 1)
        with self.denied("revision_conflict"):
            self.receive(issue(1))

    def test_membership_is_fresh_and_session_is_bound(self):
        self.receive(issue(1))
        self.service.open_policy(POLICY, 1)
        self.reg.record = replace(self.reg.record, readers=frozenset({BO, uid(909)}))
        with self.denied("forbidden"):
            self.service.open_policy(POLICY, 1)
        self.reg.person = BO
        self.assertEqual(self.service.open_policy(POLICY, 1)["citation"], "Fixture §1")
        self.reg.person = None
        with self.denied("forbidden"):
            self.service.open_policy(POLICY, 1)

    def test_revoke_prevents_replay_and_cancel_pending_training(self):
        self.reg.approve(2)
        self.receive(issue(2))
        self.reg.record = replace(self.reg.record, status="revoked")
        self.assertEqual(self.service.pending(), [])
        with self.denied("not_current"):
            self.service.dispatch(POLICY, 2, self.fail)
        self.assertEqual(self.service.reconcile(POLICY), "revoked")
        self.assertEqual(self.service.reconcile(POLICY), "revoked")
        self.reg.approve(2)
        with self.denied("revoked"):
            self.receive(issue(2))
        self.assertEqual(self.service.pending(), [])
        self.assertEqual(self.service.pending(), [])

    def test_changed_basis_is_not_current_even_in_reconciliation_or_queue(self):
        self.reg.approve(2)
        self.receive(issue(2))
        self.reg.docs = []
        self.assertEqual(self.service.pending(), [])
        with self.denied("not_published"):
            self.service.reconcile(POLICY)

    def test_lookup_outage_is_not_a_revocation_or_a_success(self):
        self.receive(issue(1))
        def down(*_):
            raise OSError("private canary")
        with self.denied("^approval_unavailable$"):
            self.reg.service(self.db, lookup=down).reconcile(POLICY)
        with self.denied("^snapshot_unavailable$"):
            self.reg.service(self.db, documents=down).open_policy(POLICY, 1)
        self.assertTrue(self.service.pending())
        self.assertNotIn("Example", str(list(self.db.iterdump())))

    def test_failed_next_version_is_atomic(self):
        self.receive(issue(1))
        self.reg.approve(2)
        self.reg.record = replace(self.reg.record, readers=frozenset())
        with self.denied("empty_roster"):
            self.receive(issue(2))
        self.reg.approve(1)
        self.assertTrue(self.service.pending())
        self.assertEqual(self.count(), 1)

    def test_restart_and_academy_lost_response_reuse_same_key(self):
        self.reg.approve(2)
        events = []
        def academy(e):
            events.append(e)
            if len(events) == 1:
                raise TimeoutError("private canary")
            return {"status": "duplicate"}
        with tempfile.TemporaryDirectory() as tmp:
            db = sqlite3.connect(str(Path(tmp) / "deliveries.sqlite"))
            svc = self.reg.service(db)
            svc.receive(issue(2), authenticated_producer="edoc")
            with self.denied("^delivery_retry$"):
                svc.dispatch(POLICY, 2, academy)
            db.close()
            db = sqlite3.connect(str(Path(tmp) / "deliveries.sqlite"))
            self.addCleanup(db.close)
            svc = self.reg.service(db)
            self.assertEqual(svc.dispatch(POLICY, 2, academy)["status"], "duplicate")
            self.assertEqual(svc.dispatch(POLICY, 2, self.fail)["status"], "duplicate")
            self.assertEqual(events, [issue(2), issue(2)])
            self.assertEqual(svc.pending(), [])
            row = db.execute("select delivery,attempts from policy_editions").fetchone()
            self.assertEqual(tuple(row), ("duplicate", 2))

    def test_concurrent_dispatch_excludes_second_sender(self):
        self.receive(issue(1))
        hits = []
        def nested(event):
            hits.append(event)
            self.assertEqual(self.service.pending(), [])
            with self.denied("delivery_in_progress"):
                self.service.dispatch(POLICY, 1, lambda event: hits.append(event))
            return {"status": "accepted"}
        self.assertEqual(self.service.dispatch(POLICY, 1, nested)["status"], "accepted")
        self.assertEqual(hits, [issue(1)])

    def test_crashed_worker_recovers_only_after_lease(self):
        self.receive(issue(1))
        def interrupted(event):
            raise SystemExit(1)
        with self.assertRaises(SystemExit):
            self.service.dispatch(POLICY, 1, interrupted)
        self.assertEqual(self.service.pending(), [])
        self.reg.now += dt.timedelta(minutes=5)
        self.assertEqual(len(self.service.pending()), 1)
        self.service.dispatch(POLICY, 1, lambda event: {"status":"accepted"})
        self.assertEqual(self.service.pending(), [])

    def test_bad_ack_is_retryable_and_safe(self):
        self.receive(issue(1))
        for response in (None, False, {"status": "unauthorized", "error": "private canary"}):
            with self.denied("^delivery_retry$"):
                self.service.dispatch(POLICY, 1, lambda _: response)
        row = self.db.execute("select delivery,attempts from policy_editions").fetchone()
        self.assertEqual(tuple(row), ("pending", 3))
        self.assertNotIn("canary", str(list(self.db.iterdump())))

    def test_approval_calls_do_not_hold_the_database_write_lock(self):
        seen = []
        def snapshot():
            seen.append(self.db.in_transaction)
            return self.reg.docs
        svc = self.reg.service(self.db, documents=snapshot)
        svc.receive(issue(1), authenticated_producer="edoc")
        svc.reconcile(POLICY)
        svc.dispatch(POLICY, 1, lambda _: {"status": "accepted"})
        self.assertGreaterEqual(len(seen), 4)
        self.assertFalse(any(seen))

    def test_revocation_during_dispatch_cannot_confirm_stale_result(self):
        self.receive(issue(1))
        def withdraw(event):
            self.reg.record = replace(self.reg.record, status="revoked")
            self.service.reconcile(POLICY)
            return {"status":"accepted"}
        with self.denied("not_current"):
            self.service.dispatch(POLICY, 1, withdraw)
        row = self.db.execute("select status,delivery,sent_at from policy_editions").fetchone()
        self.assertEqual(tuple(row), ("revoked", "cancelled", None))

    def test_document_replaced_during_lookup_fails_closed(self):
        self.receive(issue(1))
        def replace_edition():
            docs = self.reg.docs
            self.reg.approve(2)
            self.receive(issue(2))
            return docs
        with self.denied("not_current"):
            self.reg.service(self.db, documents=replace_edition).open_policy(POLICY, 1)

    def test_state_change_does_not_break_other_tenant(self):
        self.receive(issue(1))
        other = self.reg.service(self.db, org_unit_id=uid(999))
        self.assertEqual(other.pending(), [])
        with self.denied("not_current"):
            other.current(POLICY, 1)
        with self.denied("wrong_scope"):
            other.receive(issue(1), authenticated_producer="edoc")
        self.assertTrue(self.service.pending())

    def test_cycle_renews_current_edition_without_resending(self):
        from unittest.mock import Mock
        self.receive(issue(1))
        academy = Mock()
        query = Mock()
        def relay(service, policy, revision, run):
            return service.dispatch(policy, revision, lambda event: run(event))
        academy.relay.side_effect = relay
        query.return_value = {"status": "accepted"}
        academy.renew.return_value = {"active": True}
        self.assertEqual(self.service.cycle(academy, query)[0]["status"], "accepted")
        self.assertEqual(self.service.cycle(academy, query)[0]["status"], "verified")
        academy.relay.assert_called_once()
        academy.renew.assert_called_once_with(self.service, POLICY, 1, query)
        query.assert_called_once_with(issue(1))
        academy.renew.side_effect = OSError("private canary")
        self.assertEqual(self.service.cycle(academy, query),
                         [{"policy_id": POLICY, "revision": 1, "status": "retry"}])
        off = self.reg.service(self.db, enabled=False)
        with self.denied("disabled"):
            off.cycle(academy, query)
        self.assertEqual(academy.renew.call_count, 2)

    def test_new_worker_wins_over_late_response(self):
        self.receive(issue(1))
        def stalled(_):
            self.reg.now += dt.timedelta(minutes=5)
            self.service.dispatch(POLICY, 1, lambda _: {"status": "duplicate"})
            return {"status": "accepted"}
        with self.denied("attempt_superseded"):
            self.service.dispatch(POLICY, 1, stalled)
        row = self.db.execute("select delivery,attempts from policy_editions").fetchone()
        self.assertEqual(tuple(row), ("duplicate", 2))

    def test_parallel_connections_claim_once(self):
        import concurrent.futures
        import threading
        self.reg.approve(2)
        with tempfile.TemporaryDirectory() as tmp:
            file = str(Path(tmp) / "state.sqlite")
            db = sqlite3.connect(file)
            svc = self.reg.service(db)
            svc.receive(issue(2), authenticated_producer="edoc")
            db.close()
            ready = threading.Barrier(2)
            sent = []
            def worker():
                db = sqlite3.connect(file)
                try:
                    current = self.reg.service(db)
                    ready.wait(timeout=5)
                    return current.dispatch(POLICY, 2, lambda e: sent.append(e) or
                                            {"status": "accepted"})["status"]
                except Rejected as err:
                    return str(err)
                finally:
                    db.close()
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                outcomes = list(pool.map(lambda _:worker(), range(2)))
            self.assertEqual(outcomes.count("accepted"), 1)
            self.assertTrue(set(outcomes) <= {"accepted","duplicate","delivery_in_progress"})
            self.assertEqual(sent, [issue(2)])

    def test_permission_change_mid_fetch_hides_text(self):
        self.receive(issue(1))
        def lose_membership():
            self.reg.record = replace(self.reg.record, readers=frozenset({BO}))
            return self.reg.docs
        with self.denied("forbidden|not_current"):
            self.reg.service(self.db, documents=lose_membership).open_policy(POLICY, 1)
        self.reg.approve(1)
        def lose_session():
            self.reg.person = BO
            return self.reg.docs
        with self.denied("forbidden"):
            self.reg.service(self.db, documents=lose_session).open_policy(POLICY, 1)

    def test_approval_withdrawn_mid_fetch_blocks_send(self):
        self.receive(issue(1))
        sent = []
        def withdraw():
            self.reg.record = replace(self.reg.record, status="revoked")
            return self.reg.docs
        with self.denied("not_current"):
            self.reg.service(self.db, documents=withdraw).dispatch(POLICY, 1, sent.append)
        self.assertEqual(sent, [])

    def test_midnight_expiry_while_awaiting_snapshot(self):
        self.reg.record = replace(self.reg.record, valid_until="2026-12-26")
        self.receive(issue(1))
        def tomorrow():
            self.reg.now += dt.timedelta(days=1)
            return self.reg.docs
        with self.denied("expired"):
            self.reg.service(self.db, documents=tomorrow).open_policy(POLICY, 1)

    def test_revoked_receipt_retried_until_academy_confirms_and_then_stops(self):
        from unittest.mock import Mock
        self.receive(issue(1))
        self.service.dispatch(POLICY, 1, lambda _: {"status": "accepted"})
        self.reg.record = replace(self.reg.record, status="revoked")
        self.service.reconcile(POLICY)
        query = Mock(side_effect=[TimeoutError(), {"active": True}, {"active": False}])
        for status in ("retry", "held", "revoked"):
            result = self.service.cycle(None, query)
            self.assertEqual(result[0]["status"], status)
        self.assertEqual(self.service.cycle(None, query), [])
        self.assertEqual(query.call_count, 3)
        self.assertEqual(query.call_args.args[1], (POLICY, 1, None))

    def test_never_dispatched_revocation_needs_no_external_notice(self):
        self.receive(issue(1))
        self.reg.record = replace(self.reg.record, status="revoked")
        self.service.reconcile(POLICY)
        self.assertEqual(self.service.cycle(None, self.fail), [])


if __name__ == "__main__":
    unittest.main()

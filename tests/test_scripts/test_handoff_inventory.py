"""交接盘点仅使用合成的离线证据。"""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.ops import handoff_inventory as inventory


class InventoryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = datetime.now(timezone.utc)
        self.files = []
        self.rows = []
        for scope, digest in (("main", "a"), ("grid", "b")):
            for age in (10, 5):
                row = dict(account=scope, account_id="private_" + scope,
                           exchange_uid_sha256=digest * 64, mode="pm",
                           observed_at=self.at(age), positions=[], account_positions=[],
                           ordinary_orders=[], algo_orders=[])
                if scope == "main":
                    row.update(claims=[], entry_intents=[])
                self.rows.append(row)
                self.files.append(Path(directory.name) / f"private_{scope}_{age}")

    def at(self, age):
        return (self.now - timedelta(seconds=age)).isoformat()

    def write(self):
        for file, row in zip(self.files, self.rows):
            file.write_text("private log\n" + json.dumps(row) + "\n", encoding="utf-8")

    def check(self, reason=None, *, rewrite=True):
        if rewrite:
            self.write()
        result = inventory.inspect(self.files[:2], self.files[2:], now=self.now)
        self.assertIs(result["writers_may_stop"], False)
        self.assertIs(result["inventory_clear"], reason is None)
        self.assertNotIn("private", json.dumps(result))
        if reason:
            self.assertIn(reason, result["blockers"])
        return result

    def test_time(self):
        for age, reason in [(120, None), (120.000001, "expired"), (9.999999, "interval"),
                            (1, "interval"), (86400, "expired")]:
            self.rows[0]["observed_at"] = self.at(age)
            self.check(reason)
        self.rows[0]["observed_at"] = self.at(10)
        self.rows[3]["observed_at"] = self.at(-1)
        self.check("future")

    def test_invalid(self):
        for key, value in [("observed_at", "2026-12-12T00:00:00"),
                           ("observed_at", "bad"), ("mode", "other"), ("account", "main"),
                           ("account_id", " "), ("exchange_uid_sha256", "bad"),
                           ("positions", {}), ("ordinary_orders", [None])]:
            with self.subTest(key=key):
                previous = self.rows[2][key]
                self.rows[2][key] = value
                self.check("invalid")
                self.rows[2][key] = previous
        del self.rows[1]["claims"]
        self.check("invalid")

    def test_identity(self):
        for key, value in [("account_id", "private_other"), ("mode", "classic"),
                           ("exchange_uid_sha256", "c" * 64)]:
            previous = self.rows[1][key]
            self.rows[1][key] = value
            self.check("identity")
            self.rows[1][key] = previous
        for key in ("account_id", "exchange_uid_sha256"):
            previous = self.rows[2][key]
            self.rows[2][key] = self.rows[3][key] = self.rows[0][key]
            self.check("identity")
            self.rows[2][key] = self.rows[3][key] = previous

    def test_json(self):
        self.write()
        path = self.files[0]
        original = path.read_bytes()
        for data in (original + b"bad", b" " * (2**21) + original, b"\xff", b"[]",
                     original.replace(b'"pm"', b'"pm","mode":"pm"'),
                     original.replace(b'"pm"', b'"pm","extra":NaN'),
                     original.replace(b'"pm"', b'"pm","extra":Infinity')):
            path.write_bytes(data)
            self.check("invalid", rewrite=False)

    def test_nonempty(self):
        for key in ("ordinary_orders", "algo_orders", "claims", "entry_intents"):
            self.rows[0][key] = [{"orderId": "private_order"}]
            self.check("nonempty")
            self.rows[0][key] = []

    def test_positions(self):
        row = self.rows[3]
        pos = dict(symbol="private", positionSide="BOTH", positionAmt="1.000", entryPrice=10)
        row.update(positions=[pos], account_positions=[dict(pos, positionAmt=1)])
        self.check("protection_unverified")
        row["algo_orders"] = [dict(symbol="private", side="SELL", type="STOP_MARKET",
                                   stopPrice=9.5, closePosition=True, algoId="private_order")]
        self.assertEqual(self.check("nonempty")["blockers"], ["nonempty"])
        for key in ("positions", "account_positions"):
            row[key].append(pos)
            self.check("invalid")
            row[key].pop()
        for change in (dict(positionAmt="1.00000000000000000000001"),
                       dict(positionSide="LONG"), dict(symbol="other")):
            row["account_positions"] = [dict(pos, **change)]
            self.check("position_mismatch")
        for amount in ("NaN", "Infinity", True, "0"):
            row["positions"] = row["account_positions"] = [dict(pos, positionAmt=amount)]
            self.check("invalid")

    def test_cli_invalid_arguments(self):
        result = subprocess.run([sys.executable, "-B", inventory.__file__,
                                 "--main", *self.files[:2], "--grid", *self.files[2:],
                                 "private_filename"], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("private", result.stdout + result.stderr)
        self.assertFalse(json.loads(result.stdout)["writers_may_stop"])

    def test_cli(self):
        self.write()
        for expected in (0, 1):
            result = subprocess.run([sys.executable, "-B", inventory.__file__,
                                     "--main", *self.files[:2], "--grid", *self.files[2:]],
                                    capture_output=True, text=True)
            self.assertEqual(result.stderr, "")
            self.assertEqual(result.returncode, expected)
            self.assertNotIn("private", result.stdout)
            self.assertFalse(json.loads(result.stdout)["writers_may_stop"])
            self.files[0].unlink(missing_ok=True)

    def maintenance(self):
        self.write()
        manifest = dict(schema_version=1)
        rounds = [dict(schema_version=1), dict(schema_version=1)]
        for i, row in enumerate(self.rows):
            scope = row["account"]
            generation = 1 if scope == "main" else 2
            roster = {"strategy": "private_epoch", "timer": "private_timer"}
            manifest[scope] = dict(account_id=row["account_id"], mode=row["mode"],
                                   exchange_uid_sha256=row["exchange_uid_sha256"],
                                   writers=roster, generation=generation, persisted_at=self.at(130))
            age = (10, 5)[i % 2]
            rounds[i % 2][scope] = dict(
                inventory_sha256=hashlib.sha256(json.dumps(row).encode()).hexdigest(),
                state="MAINTENANCE", generation=generation, observed_at=self.at(age - 1),
                writers={name: dict(runtime=runtime, generation=generation,
                                    acknowledged_at=self.at(age + 1), deny_new_risk=True,
                                    restart_fail_closed=True) for name, runtime in roster.items()},
                ledger=dict(all_symbols=True, cursor_complete=True, positions=0, open_orders=0,
                            claims=0, entry_intents=0, unknown_submissions=0,
                            fill_watermark_sha256="c" * 64))
        return [manifest, *rounds]

    def evaluate(self, docs, reason=None):
        paths = [self.files[0].parent / str(i) for i in range(3)]
        for path, doc in zip(paths, docs):
            path.write_text(json.dumps(doc))
        result = inventory.inspect(self.files[:2], self.files[2:], manifest=paths[0],
                                   receipts=paths[1:], now=self.now)
        self.assertFalse(result["writers_may_stop"])
        self.assertNotIn("private", json.dumps(result))
        self.assertIs(result["maintenance_consistent"], reason is None)
        if reason:
            self.assertIn(reason, result["blockers"])
        return paths

    def test_two_rounds_required(self):
        self.assertFalse(self.check()["maintenance_consistent"])
        paths = self.evaluate(self.maintenance())
        args = [sys.executable, "-B", inventory.__file__, "--main", *self.files[:2],
                "--grid", *self.files[2:], "--manifest", paths[0]]
        for extra, expected in ((["--receipts", *paths[1:]], 0), ([], 1)):
            result = subprocess.run(args + extra, capture_output=True, text=True)
            self.assertEqual(result.returncode, expected)
            self.assertFalse(json.loads(result.stdout)["writers_may_stop"])
            self.assertNotIn("private", result.stdout + result.stderr)

    def test_maintenance_changes(self):
        for i, path, value, blocker in [
                (0, "account_id", "unrelated", "maintenance_identity"),
                (0, "writers", {}, "invalid"),
                (0, "generation", True, "invalid"),
                (1, "generation", True, "maintenance_generation"),
                (2, "generation", 2, "maintenance_generation"),
                (2, "state", "ACTIVE", "maintenance_generation"),
                (2, "inventory_sha256", "a" * 64, "maintenance_binding"),
                (2, "observed_at", self.at(-1), "future"),
                (2, "writers", {}, "maintenance_writers"),
                (2, "writers.timer.runtime", "restarted", "maintenance_writer_ack"),
                (1, "writers.timer.generation", 2, "maintenance_writer_ack"),
                (1, "writers.strategy.deny_new_risk", 1, "maintenance_writer_ack"),
                (2, "writers.strategy.restart_fail_closed", False, "maintenance_writer_ack"),
                (1, "writers.timer.acknowledged_at", self.at(121), "expired"),
                (2, "writers.timer.acknowledged_at", self.at(11), "maintenance_time"),
                (2, "ledger.unknown_submissions", 1, "maintenance_ledger"),
                (1, "ledger.open_orders", False, "maintenance_ledger"),
                (2, "ledger.all_symbols", False, "maintenance_ledger"),
                (1, "ledger.cursor_complete", False, "maintenance_ledger"),
                (2, "ledger.fill_watermark_sha256", "e" * 64, "maintenance_fills")]:
            with self.subTest(path=path):
                docs = self.maintenance()
                target = docs[i]["main"]
                *keys, last = path.split(".")
                for key in keys:
                    target = target[key]
                target[last] = value
                self.evaluate(docs, blocker)
        docs = self.maintenance()
        del docs[1]["grid"]["writers"]["strategy"]
        self.evaluate(docs, "maintenance_writers")
        docs[1] = docs[2]
        self.evaluate(docs, "maintenance_binding")

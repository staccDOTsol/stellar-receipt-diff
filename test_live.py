"""Real mainnet integration checks. No test RPC, synthetic payment or signing."""
import concurrent.futures
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from receipt import Unavailable, compare, inspect_credit, remember, units

ROOT = Path(__file__).parent
USDC = "8d9c8d57528e8c62b8d2884a760030e6de31acfd03b4eaa4be2880645a81ab5f"
SOROBAN = "977342e43eb30c3530590b078655ab42f24a973d0c722bd755b70896b59a2eba"
MEMO = "b6a6a6c9d8406138ad1aeeba544c436d7be75ba3320c81ec3bc5abacd9915451"
MINT = "489bb77723cfc33ddc8277de59b2c91b162b09f6085cecd17cc4c9aef4d18ccc"
SELF_PATH = "28bd016df41a595f037c820d9a61577240c97dc7020b24cae35f98f0d7b36089"


CLASSIC_ONLY = "86ac70dbf30ce128e3d3e6f9da1ae6429851021d2b82bfdab867eadbe794d52a"
MUXED = "5ecb7ba3541a2b332dc09e46c224cc3e3e120c5cc73c80869bc10656f1fed323"
BATCH = "ba59f00707492afed0d7c1b3d510583827a9305ad47612f841bca7256e73cffc"


class PublicLedger(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.observed = json.loads((ROOT / "observed-usdc.json").read_text())
        result = subprocess.run([sys.executable, str(ROOT / "receipt.py"), USDC, "--expect",
                                 str(ROOT / "observed-usdc.json"), "--json"],
                                text=True, capture_output=True, check=False)
        if result.returncode:
            raise RuntimeError(result.stderr or result.stdout)
        cls.report = json.loads(result.stdout)

    def test_live_user_entry_fee_bump(self):
        r = self.report
        self.assertTrue(r["fee_bump"])
        self.assertEqual(r["ledger"], 66229203)
        self.assertEqual(r["match"], USDC + ":0:0")
        self.assertEqual([c["amount"] for c in r["credits"]], ["2.4100000", "0.0300000"])
        self.assertEqual(r["comparison"][1]["differences"], ["amount", "to"])

    def test_live_archive_ledger_cross_check(self):
        archived = inspect_credit(USDC, archive=True)
        self.assertEqual(archived["ledger_hash"], "7eacfef64c2f08516104fba326dcc53d9d92e7d48bc41829a0524b0e0dbfec0a")
        self.assertEqual(archived["credits"], self.report["credits"])

    def test_live_soroban_withdrawal(self):
        r = inspect_credit(SOROBAN)
        self.assertEqual(r["ledger"], 66229210)
        self.assertEqual(len(r["credits"]), 1)
        c = r["credits"][0]
        self.assertEqual((c["type"], c["delta_units"]), ("invoke_host_function", "383900000"))
        self.assertEqual(c["contract"], "CCKCKCPHYVXQD4NECBFJTFSCU2AMSJGCNG4O6K4JVRE2BLPR7WNDBQIQ")
        self.assertFalse(compare(r, self.observed)["match"])

    def test_live_native_text_memo(self):
        c, = inspect_credit(MEMO)["credits"]
        self.assertEqual((c["asset"], c["amount"], c["route"]), ("native", "0.0010000", "text:undefined"))

    def test_live_classic_asset_with_no_catalog_contract_id(self):
        r = inspect_credit(CLASSIC_ONLY)
        self.assertEqual(len(r["credits"]), 5)
        self.assertEqual(r["credits"][0]["contract"], "CC6ND3DVRKSSYAZVNRF63XPZUDMPCQPHCMQSTY6FHNM6ZIAAMDOLRENJ")
        self.assertEqual(r["credits"][0]["delta_units"], "24433")

    def test_live_muxed_id(self):
        c, = inspect_credit(MUXED)["credits"]
        self.assertEqual((c["route"], c["asset"], c["amount"]), ("muxed:3749", "native", "0.1000000"))

    def test_live_repeated_recipient_excluded(self):
        report = inspect_credit(BATCH)
        # Independent grouping of all 46 Horizon operations by (recipient, asset).
        self.assertEqual([c["operation"] for c in report["credits"]],
                         [0, 1, 3, 6, 7, 10, 11, 12, 14, 15, 17, 19, 20, 25, 28, 30, 32, 34, 35, 36, 39, 42])
        self.assertEqual(len(report["excluded"]), 24)
        self.assertTrue(all(x["reason"].startswith("Other operations") for x in report["excluded"]))

    def test_live_return_hash_memo(self):
        c, = inspect_credit("abf7419d1e18b7e9de5ccf87120f541f414e173acd61b9685a800c1272872e90")["credits"]
        self.assertEqual(c["route"], "return:15f78780981e38630081c7dd13a872d5577e611c1afe81d03e3d7b7390967645")

    def test_live_mint_excluded(self):
        self.assertEqual(inspect_credit(MINT)["credits"], [])

    def test_live_self_path_excluded(self):
        self.assertEqual(inspect_credit(SELF_PATH)["credits"], [])

    def test_exclusive_close_and_required_route(self):
        closed = self.report["closed"]
        self.assertFalse(compare(self.report, dict(self.observed, end=closed))["match"])
        self.assertTrue(compare(self.report, dict(self.observed, start=closed))["match"])
        with self.assertRaises(Unavailable):
            compare(self.report, {k: v for k, v in self.observed.items() if k != "route"})

    def test_amount_boundaries(self):
        self.assertEqual(units("0.0000001"), 1)
        self.assertEqual(units("922337203685.4775807"), 2**63 - 1)
        for bad in ["0", 2.41, "0.00000001", "922337203685.4775808", "1e3", "-1"]:
            with self.assertRaises(Unavailable):
                units(bad)

    def test_two_credit_ids_and_atomic_local_replay(self):
        first, second = (c["id"] for c in self.report["credits"])
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "replay.sqlite")
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                pending = [pool.submit(remember, path, first, first) for _ in range(2)]
                self.assertEqual(sorted(job.result() for job in pending), ["recorded", "unchanged"])
            with self.assertRaises(Unavailable):
                remember(path, second, first)
            with self.assertRaises(Unavailable):
                remember(path, first, second)
            self.assertEqual(remember(path, second, second), "recorded")


if __name__ == "__main__":
    unittest.main(verbosity=2)

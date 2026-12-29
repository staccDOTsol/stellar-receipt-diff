"""Read-only reconciliation of Stellar mainnet credits. Python 3.11+, no packages."""
from __future__ import annotations

import argparse
import base64
import binascii
import concurrent.futures
import datetime as dt
import hashlib
import json
import re
import sqlite3
import struct
import sys
import urllib.error
import urllib.request

HORIZON = "https://horizon.stellar.org"
RPC = "https://rpc.lightsail.network/"
ARCHIVE = "https://archive-rpc.lightsail.network/"
PUBLIC = "Public Global Stellar Network ; September 2015"
TX = re.compile(r"[0-9a-f]{64}")
BASE = re.compile(r"G[A-Z2-7]{55}")
TOKEN = re.compile(r"[a-zA-Z0-9]{1,12}:G[A-Z2-7]{55}")
UNIT = 10**7


class Unavailable(Exception):
    """The chain evidence does not support a reliable decision."""


class Excluded(Unavailable):
    """A known unsupported transfer type or ambiguous destination."""


def supported(condition: bool, message: str):
    if not condition:
        raise Excluded(message)


def require(condition: bool, message: str):
    if not condition:
        raise Unavailable(message)


def units(value: str) -> int:
    require(isinstance(value, str) and re.fullmatch(r"(0|[1-9][0-9]{0,11})(?:[.][0-9]{1,7})?", value),
            "Expected a decimal string, up to seven fractional digits")
    whole, _, fraction = value.partition(".")
    n = int(whole) * UNIT + int(fraction.ljust(7, "0"))
    require(0 < n < 2**63, "Amount outside positive int64 range")
    return n


def display(n: int) -> str:
    return f"{n // UNIT}.{n % UNIT:07d}"


def read(url: str, data: dict | None = None) -> dict:
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data else None,
                                 headers={"Content-Type": "application/json", "User-Agent": "StellarReceiptDiff/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            require(response.url == url, "Unexpected upstream redirect")
            body = response.read(16_000_001)
        require(len(body) <= 16_000_000, "Oversized response")
        result = json.loads(body)
        require(isinstance(result, dict), "Expected a response object")
        return result
    except urllib.error.HTTPError as exc:
        raise Unavailable(f"{req.host} HTTP {exc.code}") from exc
    except (OSError, ValueError) as exc:
        raise Unavailable(f"{req.host} request failed ({type(exc).__name__})") from exc


def rpc(method: str, *, archive: bool = False, **params) -> dict:
    require(method in {"getNetwork", "getTransaction", "getLedgers"}, "Read-only methods only")
    obj = read(ARCHIVE if archive else RPC, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    require(obj.get("id") == 1 and isinstance(obj.get("result"), dict) and "error" not in obj,
            f"RPC {method} unavailable")
    return obj["result"]


def latest() -> str:
    """Select one real recent payment. Never substitute a cached payment on failure."""
    page = read(HORIZON + "/payments?order=desc&limit=100")
    records = page["_embedded"]["records"]
    counts = {}
    for item in records:
        key = item["transaction_hash"]
        counts[key] = counts.get(key, 0) + 1
    for op in records:
        if (counts[op["transaction_hash"]] == 1 and op["transaction_successful"] is True
                and op["type"] == "payment" and (len(records) < 100 or op is not records[-1])
                and op["from"] != op["to"] and op.get("asset_issuer") not in (op["from"], op["to"])):
            return op["transaction_hash"]
    raise Unavailable("No direct payment in this window. Specify a hash.")


def asset(line: dict) -> str:
    if line["asset_type"] == "native":
        return "native"
    value = line["asset_code"] + ":" + line["asset_issuer"]
    require(TOKEN.fullmatch(value), "Invalid issued asset")
    return value


def strkey(tag: int, payload: bytes) -> str:
    """SEP-23 public identifiers. No wallet or signing keys."""
    raw = bytes([tag << 3]) + payload
    return base64.b32encode(raw + struct.pack("<H", binascii.crc_hqx(raw, 0))).decode().rstrip("=")


def contract(token: str) -> str:
    """Derive the SAC identifier even for a classic asset with no deployed wrapper."""
    if token == "native":
        asset_xdr = struct.pack(">I", 0)
    else:
        require(TOKEN.fullmatch(token), "Malformed asset")
        code, issuer = token.split(":")
        public_id = base64.b32decode(issuer)[1:-2]
        require(strkey(6, public_id) == issuer, "Invalid issuer address")
        # AssetType and fixed opaque code, followed by PublicKeyType and AccountID.
        kind, width = (1, 4) if len(code) <= 4 else (2, 12)
        asset_xdr = struct.pack(f">I{width}sI32s", kind, code.encode("ascii"), 0, public_id)
    # CAP-46-02 / Stellar-transaction.x, HashIDPreimage, CONTRACT_ID and FROM_ASSET.
    network = hashlib.sha256(PUBLIC.encode()).digest()
    body = struct.pack(">I32sI", 8, network, 1) + asset_xdr
    return strkey(2, hashlib.sha256(body).digest())


def movements(ops: list[dict], account: str, token: str) -> list[int]:
    """Observe per-operation deltas for one existing balance, excluding network fees."""
    deltas = []
    for op in ops:
        before, after = [], []
        for change in op["changes"]:
            kind, row = next(iter(change.items()))
            # A removed entry carries a LedgerKey, not a LedgerEntry.
            info = row.get("data", row)
            if token == "native":
                entry = info.get("account", {})
            else:
                entry = info.get("trustline", {})
                if entry.get("account_id") != account:
                    continue
                code = next(iter(entry["asset"].values()))
                if not isinstance(code, dict) or f"{code.get('asset_code')}:{code.get('issuer')}" != token:
                    continue
            if entry.get("account_id") != account:
                continue
            supported(kind in {"state", "updated"}, "Credit line created or removed in this transaction")
            (before if kind == "state" else after).append(int(entry["balance"]))
        require(len(before) == len(after) <= 1, "Incomplete or ambiguous balance history")
        deltas.append(after[0] - before[0] if before else 0)
    return deltas


def tag_of(op: dict, line: dict, tx: dict) -> tuple[str, dict | None]:
    """Keep true muxed IDs distinct from transaction memos forwarded by CAP-67."""
    via_contract = op["type"] == "invoke_host_function"
    muxed = line.get("destination_muxed_id" if via_contract else "to_muxed_id")
    if muxed is not None:
        return f"muxed:{muxed}", {"u64": str(muxed)}
    kind = tx["memo_type"]
    if kind == "none" or via_contract:
        return "none", None
    if kind == "id":
        return f"id:{tx['memo']}", {"u64": tx["memo"]}
    if kind == "text":
        memo = base64.b64decode(tx["memo_bytes"], validate=True).decode("utf-8")
        return "text:" + memo, {"string": memo}
    if kind in ("hash", "return"):
        digest = base64.b64decode(tx["memo"], validate=True)
        require(len(digest) == 32, "Unexpected memo length")
        return f"{kind}:{digest.hex()}", {"bytes": digest.hex()}
    raise Excluded("Unsupported memo type")


def audit_line(op: dict, line: dict, tx: dict, meta: list[dict], index: int) -> dict:
    source, destination = line["from"], line["to"]
    supported(BASE.fullmatch(destination), "Only classic recipient balances are supported")
    supported(source != destination, "Self transfer")
    require(re.fullmatch(r"[GC][A-Z2-7]{55}", source), "Unsupported source address")
    token = asset(line)
    amount = units(line["amount"])
    addr = contract(token)
    route, expected_tag = tag_of(op, line, tx)
    if op["type"] == "invoke_host_function":
        touching = [c for c in op["asset_balance_changes"] if destination in (c.get("to"), c.get("from"))
                    and asset(c) == token]
        supported(len(touching) == 1, "Multiple contract movements for one recipient balance")
    topics = [{"symbol": "transfer"}, {"address": source}, {"address": destination}, {"string": token}]
    matches = []
    for ev, event in enumerate(meta[index]["events"]):
        if event.get("type") != "contract" or event.get("contract_id") != addr:
            continue
        body = event["body"]["v0"]
        if body["topics"] != topics:
            continue
        payload = body["data"]
        tag = None
        if "map" in payload:
            mapping = {p["key"]["symbol"]: p["val"] for p in payload["map"]}
            require(len(mapping) == len(payload["map"]) and set(mapping) <= {"amount", "to_muxed_id"},
                    "Unrecognized transfer map")
            tag, payload = mapping.get("to_muxed_id"), mapping["amount"]
        if int(payload["i128"]) == amount and tag == expected_tag:
            matches.append(ev)
    supported(len(matches) == 1, "No unique matching Stellar Asset Contract transfer event")
    deltas = movements(meta, destination, token)
    supported(deltas[index] == amount, "Recipient balance change differs from transfer")
    supported(all(v == 0 for i, v in enumerate(deltas) if i != index),
            "Other operations changed this recipient balance")
    return {"id": f"{tx['hash']}:{index}:{matches[0]}", "operation": index,
            "event": matches[0], "type": op["type"], "from": source, "to": destination,
            "asset": token, "contract": addr, "amount": display(amount), "route": route,
            "delta_units": str(deltas[index])}


def archived(h: dict) -> dict:
    """Recover a real transaction from one closed ledger after RPC retention expires."""
    seq = h["ledger"]
    require(type(seq) is int and seq > 0, "Invalid ledger sequence")
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        network = pool.submit(rpc, "getNetwork", archive=True)
        header = pool.submit(read, HORIZON + "/ledgers/" + str(seq))
        page = rpc("getLedgers", archive=True, startLedger=seq, pagination={"limit": 1}, xdrFormat="json")
        require(network.result()["passphrase"] == PUBLIC, "Archive is not on mainnet")
        ledger, = page["ledgers"]
        head = header.result()
    require(ledger["sequence"] == seq == head["sequence"] and ledger["hash"] == head["hash"],
            "Ledger mismatch")
    meta = ledger["metadataJson"]["v2"]
    rows = [tx for tx in meta["tx_processing"] if tx["result"]["transaction_hash"] == h["hash"]]
    require(len(rows) == 1, "No unique archive transaction")
    row = rows[0]
    result = row["result"]["result"]["result"]
    is_bump = "tx_fee_bump_inner_success" in result
    if is_bump:
        result = result["tx_fee_bump_inner_success"]["result"]["result"]
    require("tx_success" in result, "Archive transaction did not succeed")
    return {"txHash": row["result"]["transaction_hash"], "ledger": seq,
            "createdAt": ledger["ledgerCloseTime"], "resultMetaJson": row["tx_apply_processing"],
            "feeBump": is_bump, "status": "SUCCESS", "ledgerHash": ledger["hash"]}


def inspect_credit(tx_hash: str, *, archive: bool = False) -> dict:
    require(TX.fullmatch(tx_hash), "Expected a lowercase, 64-digit transaction hash")
    url = HORIZON + "/transactions/" + tx_hash
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        horizon_net = pool.submit(read, HORIZON + "/")
        if not archive:
            net = pool.submit(rpc, "getNetwork")
            record = pool.submit(rpc, "getTransaction", hash=tx_hash, xdrFormat="json")
        transaction = pool.submit(read, url)
        operations = pool.submit(read, url + "/operations?order=asc&limit=200")
        require(horizon_net.result()["network_passphrase"] == PUBLIC, "Unexpected Horizon network")
        h = transaction.result()
        require(h["hash"] == tx_hash and h["successful"] is True, "Horizon success unconfirmed")
        ops = operations.result()["_embedded"]["records"]
        if not archive:
            require(net.result()["passphrase"] == PUBLIC, "Unexpected RPC network")
            r = record.result()
            archive = r["status"] == "NOT_FOUND" and h["ledger"] < r["oldestLedger"]
    if archive:
        r = archived(h)
    require(r["status"] == "SUCCESS" and h["successful"] is True, "Success unconfirmed")
    require(r["txHash"] == h["hash"] == tx_hash and h["ledger"] == r["ledger"], "Transaction mismatch")
    require(r["feeBump"] == ("fee_bump_transaction" in h), "Fee source type mismatch")
    closed = dt.datetime.fromisoformat(h["created_at"])
    require(int(closed.timestamp()) == int(r["createdAt"]), "Close time mismatch")
    meta = r["resultMetaJson"]["v4"]["operations"]
    require(0 < len(ops) == h["operation_count"] == len(meta), "Incomplete operation history")
    op_ids = [int(op["id"]) for op in ops]
    require(op_ids == sorted(set(op_ids)), "Unordered or duplicate operations")
    credits, excluded = [], []
    for index, op in enumerate(ops):
        require(op["transaction_successful"] is True and op["transaction_hash"] == tx_hash,
                "Operation belongs to a different transaction")
        if op["type"] == "payment":
            lines = [op]
        elif op["type"] == "invoke_host_function":
            lines = [c for c in (op.get("asset_balance_changes") or []) if c["type"] == "transfer"]
        else:
            lines = []
        if not lines:
            excluded.append({"operation": index, "type": op["type"], "reason": "No supported transfer"})
        for line in lines:
            try:
                credits.append(audit_line(op, line, h, meta, index))
            except Excluded as e:
                excluded.append({"operation": index, "type": op["type"], "reason": str(e)})
    ids = [credit["id"] for credit in credits]
    require(len(ids) == len(set(ids)), "Duplicate transfer reference")
    return {"network": "Stellar mainnet", "hash": tx_hash, "ledger": h["ledger"], "closed": h["created_at"],
            "fee_bump": r["feeBump"], "fee_stroops": str(h["fee_charged"]), "fee_account": h["fee_account"],
            "horizon": url, "rpc": ARCHIVE if archive else RPC, "ledger_hash": r.get("ledgerHash"),
            "credits": credits, "excluded": excluded,
            "checked_utc": dt.datetime.now(dt.timezone.utc).isoformat()}


def compare(report: dict, expected: dict) -> dict:
    """Match every field, including the issuer and routing type. No wildcard matching."""
    required = {"from", "to", "asset", "amount", "route"}
    require(isinstance(expected, dict) and required <= set(expected) <= required | {"start", "end"} and
            all(isinstance(v, str) for v in expected.values()), "Expected from, to, asset, amount, route strings and optional start/end")
    fields = {key: expected[key] for key in required}
    fields["amount"] = display(units(expected["amount"]))
    closed = dt.datetime.fromisoformat(report["closed"])
    times = {k: dt.datetime.fromisoformat(expected[k]) for k in ("start", "end") if k in expected}
    require(all(v.tzinfo for v in times.values()), "Time bounds require a UTC offset")
    require(len(times) != 2 or times["start"] < times["end"], "Invalid time window")
    late = "end" in times and closed >= times["end"]
    early = "start" in times and closed < times["start"]
    rows = []
    for credit in report["credits"]:
        differences = sorted(k for k in fields if fields[k] != credit[k])
        if early or late:
            differences.append("start" if early else "end")
        rows.append({"id": credit["id"], "differences": differences})
    match = [r["id"] for r in rows if not r["differences"]]
    require(len(match) <= 1, "Multiple matching credits")
    return {"match": match[0] if match else None, "comparison": rows}


def remember(book: str, reference: str, identity: str) -> str:
    """Atomically associate one local order with exactly one observed credit."""
    require(bool(reference.strip()), "Missing order reference")
    require(bool(book.strip()) and book != ":memory:", "Persistent book path required")
    db = sqlite3.connect(book, timeout=5, isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS receipts (ref TEXT PRIMARY KEY, event TEXT UNIQUE NOT NULL)")
        previous = db.execute("SELECT ref, event FROM receipts WHERE ref=? OR event=?",
                              (reference, identity)).fetchall()
        require(not previous or previous == [(reference, identity)], "Credit or order already used")
        if not previous:
            db.execute("INSERT INTO receipts VALUES (?,?)", (reference, identity))
        db.commit()
        return "unchanged" if previous else "recorded"
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("hash", nargs="?", help="transaction hash (default: recent mainnet payment)")
    parser.add_argument("--expect", type=argparse.FileType("r", encoding="utf-8"), help="local comparison JSON")
    parser.add_argument("--book", help="persistent local SQLite file for duplicate protection")
    parser.add_argument("--ref", help="local order reference, only with --book")
    parser.add_argument("--archive", action="store_true", help="cross-check the closed ledger by hash")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args()
    local_write = args.book is not None or args.ref is not None
    if (local_write and not (args.book and args.ref and args.expect)) or (args.expect and not args.hash):
        parser.error("--book and --ref require each other, --expect and an explicit transaction hash")
    try:
        report = inspect_credit(args.hash if args.hash is not None else latest(), archive=args.archive)
        if args.expect:
            report.update(compare(report, json.load(args.expect)))
            if args.book and report["match"]:
                report["record"] = remember(args.book, args.ref, report["match"])
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            count = len(report["credits"])
            print(f"{count} confirmed credit{'s' if count != 1 else ''}  ·  Stellar mainnet  ·  ledger {report['ledger']}")
            print(report["horizon"])
            for row in report["credits"]:
                print(f"  +{row['amount']} {row['asset']}   op {row['operation']} / event {row['event']}")
                print(f"  {row['from']} → {row['to']}   {ascii(row['route'])}")
            print(f"{report['closed']}  ·  fee {report['fee_stroops']} stroops  ·  mainnet read only")
            for item in report["excluded"]:
                print(f"  op {item['operation']} excluded  ·  {item['reason']}")
            if args.expect:
                print("MATCH" if report["match"] else "NO MATCH", report.get("record", ""))
        return 0 if report.get("match", report["credits"]) else 1
    except (Unavailable, KeyError, TypeError, ValueError, IndexError, AttributeError, OSError, sqlite3.Error) as exc:
        error = str(exc) if isinstance(exc, Unavailable) else f"Input, schema or local storage error ({type(exc).__name__})"
        print(json.dumps({"error": error}) if args.json else f"UNVERIFIED  ·  {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

> **Support independent research (one-time or monthly):** [Sponsor on GitHub Sponsors](https://github.com/sponsors/staccDOTsol)

# Stellar Receipt Diff

**One hash can pay two recipients.** Match a classic or Soroban Stellar payment to its actual recipient balance change, even when several recipients share a fee-bumped transaction hash or two issuers share an asset code.

- **Zero dependencies:** Python 3.11+ stdlib (`urllib`, `sqlite3`, `json`), no wallet, no API keys, no signing.
- **Dual-source verification:** Cross-checks [SDF Horizon](https://developers.stellar.org/docs/data/apis/horizon) against [Lightsail mainnet RPC](https://developers.stellar.org/docs/data/apis/rpc/providers) (`getTransaction` for recent ledgers, `getLedgers` for archived ledgers with ledger-hash validation).
- **Exact replay protection:** Optional local SQLite `--book` atomically enforces unique 1:1 pairing between a local order `--ref` and a three-part credit ID (`tx_hash:op_index:event_index`).

## Quickstart (Judge Demo)

Requires Python 3.11+ and outbound HTTPS. From the repository root:

```sh
python3 receipt.py 8d9c8d57528e8c62b8d2884a760030e6de31acfd03b4eaa4be2880645a81ab5f --archive --expect observed-usdc.json --json
python3 receipt.py 977342e43eb30c3530590b078655ab42f24a973d0c722bd755b70896b59a2eba --json
python3 -B test_live.py
```

### Verified mainnet outputs (2026-12-29T00:33Z)

1. **Fee-bumped multi-recipient USDC transfer (ledger `66229203`, archive hash verified):**
   - Transaction: [`8d9c8d57...5a81ab5f`](https://horizon.stellar.org/transactions/8d9c8d57528e8c62b8d2884a760030e6de31acfd03b4eaa4be2880645a81ab5f)
   - Derived SAC: `CCW67TSZV3SSS2HXMBQ5JFGCKJNXKZM7UQUWUZPUTHXSTZLEO7SJMI75`
   - Ledger hash: `7eacfef64c2f08516104fba326dcc53d9d92e7d48bc41829a0524b0e0dbfec0a`
   - Credits found: `2.4100000 USDC` (`:0:0`, matches `observed-usdc.json`, `differences: []`) and `0.0300000 USDC` (`:1:0`, `differences: ["amount", "to"]`). Exit code `0`.

2. **Soroban contract SHX transfer (ledger `66229210`):**
   - Transaction: [`977342e4...b59a2eba`](https://horizon.stellar.org/transactions/977342e43eb30c3530590b078655ab42f24a973d0c722bd755b70896b59a2eba)
   - Derived SAC: `CCKCKCPHYVXQD4NECBFJTFSCU2AMSJGCNG4O6K4JVRE2BLPR7WNDBQIQ`
   - Credit found: `38.3900000 SHX` (`:0:0`, `invoke_host_function`, `delta_units: "383900000"`). Exit code `0`.

3. **Live integration suite (`test_live.py`):** `Ran 13 tests in 4.651s ... OK` (covers archive ledger cross-check, undeployed classic asset SAC derivation, mint exclusion, muxed IDs, text and return-hash memos, repeated-recipient exclusion, self-path exclusion, Soroban withdrawal, fee-bump, amount boundaries, exclusive close/route, and atomic SQLite replay).

Both transactions are existing third-party public records read from Stellar mainnet. This project did not originate either transaction or deploy those contracts.

## Compare a payment

Run `python3 receipt.py` with no hash to inspect a recent direct public payment from Horizon, or pass an explicit transaction hash with `--expect <file.json>` (`-` for stdin). Set expected fields from an independent local source such as an order record.

| Field | Required format |
|---|---|
| `from` | Base sender or sending contract in the transfer event. The fee sponsor can differ. |
| `to` | Recipient's base G address |
| `amount` | Positive decimal string with at most seven fractional digits |
| `asset` | `native` for XLM, otherwise full case-sensitive `CODE:ISSUER` |
| `route` | `none`, `muxed:<id>`, or classic memo prefixed by `id:`, `text:`, `hash:`, or `return:` (lowercase hex for hashes) |
| `start`, `end` | Optional ISO-8601 timestamp strings with offsets (`[start, end)` window) |

Comparisons use integer stroop/token units and exact field matching. An explicit muxed destination takes precedence over a transaction memo. For Soroban transfers, the route uses the transfer event's own muxed ID if present, ignoring unrelated transaction-level memos.

Add `--book <path.sqlite> --ref <order-id>` to record verified matches atomically. Repeating the exact same `(ref, credit_id)` pair returns `unchanged`; reusing either side for a different payment exits `2`.

| Exit | Interpretation |
|---|---|
| `0` | At least one supported credit (inspection mode), or exactly one match (comparison mode) |
| `1` | No supported credit or no match. Check `excluded` for exact reasons. |
| `2` | Service unavailable, invalid input, conflicting local association, or storage error |

## How it works

1. Reads the mainnet passphrase, successful transaction, and ordered operations from [SDF Horizon](https://developers.stellar.org/docs/data/apis/horizon), then verifies hash, ledger, close time, fee-bump status, and operation count against [Lightsail Stellar RPC](https://developers.stellar.org/docs/data/apis/rpc/api-reference/methods/getTransaction). Uses [getLedgers](https://developers.stellar.org/docs/data/apis/rpc/api-reference/methods/getLedgers) when a transaction is outside the recent RPC window; `--archive` fetches the full closed ledger and validates its hash against Horizon.
2. Derives the network-specific Stellar Asset Contract (SAC) ID per [CAP-46-02](https://github.com/stellar/stellar-protocol/blob/master/core/cap-0046-02.md) and [SEP-23](https://github.com/stellar/stellar-protocol/blob/master/ecosystem/sep-0023.md), even when Horizon omits a deployed contract ID for a classic asset.
3. Requires a unique [CAP-67 transfer event](https://github.com/stellar/stellar-protocol/blob/master/core/cap-0067.md) matching sender, recipient, asset (including issuer), amount, and route, and cross-checks the recipient's operation-level balance delta. Excludes ambiguous multi-movement updates to the same balance.
4. Outputs structured JSON evidence with zero-based `operation` and `event` indices plus explicit exclusion reasons.

## Limits

This is a read-only reconciliation tool relying on HTTPS responses from Horizon and Lightsail (it does not run consensus verification). It does not prove invoice authorization, wallet ownership, or absence of later clawbacks. Only existing G-account balances are supported; contract recipients, path payments, mints, burns, self-transfers, ambiguous repeated movements, and custom non-SAC tokens are excluded. Historical queries depend on provider retention (Horizon retains limited history). The parser expects transaction meta v4 and archive ledger format v2, with a 16 MB response cap.

## Disclosure

Built with AI assistance (OpenAI Codex for implementation, tests, and initial documentation; reviewed, live-verified, and packaged for Stellar Hacks: Full Orbit by Jarett Dunn / `staccDOTsol` / `@staccoverflow`). No wallet connection, deployment transaction, signature, user acquisition, revenue, or third-party endorsement is claimed.

## License

MIT License. See [LICENSE](LICENSE).

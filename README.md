# LedgerField

P2P global accounting engine — privacy-first, offline-capable, knitweb-integrated.

## What it is
- Double-entry bookkeeping with national chart-of-accounts standards (RGS/NEN4400 for NL, FRS 102 for UK, US GAAP, SKR03 for DE, PCG for FR)
- Global tax engine: CID-addressed rulesets gossipable via knitweb P2P network
- Multi-year tax rules: NL 2022–2025 (VPB, IB Box1/2/3, Loonheffing, WBSO, Innovatiebox, WKR, KIA, EIA, NEN4400)
- Payroll/loonstrook generation per jurisdiction
- SAF-T XML + JSON filing export
- AES-GCM encrypted local vault — PII never leaves device unless user opts in
- Fully offline: runs in browser (file://) — no server required

## Tax Metadata

Tax rulesets and parameter files include provenance metadata with official tax
authority URLs, currency, effective date range, assumptions, limitations, and a
`last_reviewed` date. LedgerField calculations remain estimates until the
source metadata, local filing rules, entity-specific elections, regional taxes,
deductions, reliefs, and current official forms are validated for the concrete
filing context. The package is not legal, tax, accounting, or filing advice.

## Knitweb records

Rulesets and market packages can travel as signed, CID-addressed records
(`ledgerfield.p2p.records`, install `ledgerfield[p2p]`). A record carries the
canonical JSON body, an Ed25519 `did:key` signature and a `prev` link to the
version it replaces. Its CID is computed exactly as knitweb/pulse computes it
(dag-cbor CIDv1); `tests/p2p/canonical_vectors.json` pins byte-equality with
pulse. `ledgerfield.p2p.exchange` publishes and fetches records over a
pluggable transport and re-verifies everything it receives.

`ledgerfield.p2p.relay` carries records over the Knitweb/pulse mailbox relay
(`api/relay/send` and `fetch`), with failover over several relay URLs. Every
frame is decoded strictly: re-encoding must give the received bytes back.
`LedgerNode` publishes a signed record when a ruleset or market package is
updated, serves it from its own mailbox (`pump()`), and `sync_rulesets()`
fetches and verifies the newest rulesets of a pinned publisher. Configure it
with environment variables:

| Variable | Meaning |
|---|---|
| `LEDGERFIELD_RELAYS` | Comma-separated relay URLs, e.g. `https://5mart.ml`; one is enough |
| `LEDGERFIELD_MAILBOX` | This node's mailbox; set it on a node that serves records |
| `LEDGERFIELD_PEER` | Mailbox of the node to fetch records from |
| `LEDGERFIELD_PUBLISHER` | `did:key` whose rulesets are accepted |

## Layout
```
src/ledgerfield/
  schemas/NL/   RGS NEN4400 (128 accounts)
  schemas/UK/   FRS 102
  schemas/US/   US GAAP
  schemas/DE/   SKR03
  tax/NL/       VPB + IB + Loonheffing + WBSO + WKR + KIA 2022-2025
  tax/UK/       Corporation Tax + Income Tax + NIC
  tax/US/       Federal CIT + Income Tax + Payroll
  payroll/NL/   Loonstrook met alle inhoudingen
  filing/NL/    VPB/IB aangifte, SAF-T export
  p2p/          knitweb CID-node, ruleset gossip, secure vault
  static/       ledgerfield.html — 7-tab offline GUI
rulesets/       NL_2022..2025, US_2025, UK_2025, EU_VAT_2025 (JSON)
tests/          property tests per jurisdiction
```

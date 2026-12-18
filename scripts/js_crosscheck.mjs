// Cross-check ledgerfield's golden vectors with pulse's browser light node.
//
// knitweb/pulse web/lightnode.js (Apache-2.0) has its own canonical CBOR, CID
// and record verifier. CI fetches it pinned by commit and sha256, then this
// script checks that it encodes every vector in tests/p2p/canonical_vectors.json
// to the same bytes and CID, and that it accepts ledgerfield's signed records.
//
//   node scripts/js_crosscheck.mjs path/to/lightnode.js [tests/p2p/canonical_vectors.json]
//
// Needs Node 21+ (JSON.parse reviver source text, for integers past 2^53).
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

const [lightnodePath, vectorsPath = 'tests/p2p/canonical_vectors.json'] = process.argv.slice(2);
if (!lightnodePath) throw new Error('usage: node scripts/js_crosscheck.mjs path/to/lightnode.js [vectors.json]');
const ln = await import(pathToFileURL(lightnodePath).href);

// Exact integers: a JSON integer past 2^53 becomes a BigInt.
const golden = JSON.parse(readFileSync(vectorsPath, 'utf8'), (key, value, ctx) => {
  if (typeof value !== 'number' || Number.isSafeInteger(value)) return value;
  if (!ctx || typeof ctx.source !== 'string') throw new Error('this Node cannot read exact integers; use Node 21+');
  if (/[.eE]/.test(ctx.source)) return value;
  return BigInt(ctx.source);
});

const untag = v => {
  if (Array.isArray(v)) return v.map(untag);
  if (v && typeof v === 'object' && typeof v !== 'bigint') {
    const keys = Object.keys(v);
    if (keys.length === 1 && keys[0] === '$bytes') return ln.unhex(v.$bytes);
    return Object.fromEntries(keys.map(k => [k, untag(v[k])]));
  }
  return v;
};

let failures = 0;
const check = (ok, what) => { if (!ok) { failures++; console.error('FAIL', what); } };

for (const vector of golden.vectors) {
  const value = untag(vector.value);
  check(ln.hex(ln.encode(value)) === vector.hex, `${vector.name}: encode`);
  check(await ln.cid(value) === vector.cid, `${vector.name}: cid`);
  check(ln.hex(ln.encode(ln.decode(ln.unhex(vector.hex)))) === vector.hex, `${vector.name}: strict decode`);
}

let prev = null;
for (const [i, link] of golden.record.chain.entries()) {
  const record = untag(link.record);
  check(ln.hex(ln.encode(record)) === link.hex, `record ${i}: encode`);
  check(await ln.cid(record) === link.cid, `record ${i}: cid`);
  check(record.prev === prev, `record ${i}: prev link`);
  const verdict = await ln.verifyNodeRecord(record);
  check(verdict.ok === true, `record ${i}: verifyNodeRecord ${verdict.reason || ''}`);
  const forged = { ...record, created_at: record.created_at + 1 };
  check((await ln.verifyNodeRecord(forged)).ok === false, `record ${i}: forged record rejected`);
  prev = link.cid;
}

const total = golden.vectors.length * 3 + golden.record.chain.length * 5;
if (failures) {
  console.error(`${failures} of ${total} checks failed against lightnode.js`);
  process.exit(1);
}
console.log(`lightnode.js agrees with ledgerfield on all ${total} checks (pulse ${golden.pulse_commit.slice(0, 7)})`);

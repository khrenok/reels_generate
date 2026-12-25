#!/usr/bin/env bash
# phasekit: mechanically deliver phases 1-2.5 from a byte-exact git bundle and
# force-push feature/orchestrator so remote == local head exactly (transit commits vanish).
set -euo pipefail

echo "== [1/5] assemble bundle from b64 chunks =="
cat .phasekit/bundle.b64.* | tr -d '\r\n ' | base64 -d > /tmp/phasekit.bundle
python3 - <<'PY'
import hashlib, json
data = open('/tmp/phasekit.bundle', 'rb').read()
m = json.load(open('.phasekit/manifest.json'))
assert len(data) == m['bundle_bytes'], f"size mismatch: {len(data)} != {m['bundle_bytes']}"
sha = hashlib.sha256(data).hexdigest()
assert sha == m['bundle_sha256'], f"sha256 mismatch: {sha} != {m['bundle_sha256']}"
print(f"bundle OK: {len(data)} bytes, sha256={sha[:16]}...")
PY

echo "== [2/5] git bundle verify =="
git bundle verify /tmp/phasekit.bundle

echo "== [3/5] fetch from bundle =="
git fetch /tmp/phasekit.bundle feature/orchestrator

echo "== [4/5] parity checks =="
python3 - <<'PY'
import json, subprocess
m = json.load(open('.phasekit/manifest.json'))
def rev(spec):
    return subprocess.check_output(['git', 'rev-parse', spec]).decode().strip()
head = m['head']
assert rev('FETCH_HEAD') == head, f"head mismatch: {rev('FETCH_HEAD')} != {head}"
assert rev('FETCH_HEAD^{tree}') == m['head_tree'], 'tree mismatch'
bad = [p for p, meta in m['files'].items() if rev(f'FETCH_HEAD:{p}') != meta['sha']]
assert not bad, f"blob mismatch: {bad}"
print(f"parity OK: head={head[:12]}, tree OK, {len(m['files'])} blobs OK")
PY

echo "== [5/5] force-push + cleanup =="
git push origin FETCH_HEAD:refs/heads/feature/orchestrator --force
git push origin --delete tmp/mcp-write-probe 2>/dev/null || echo "(no probe branch to delete)"
HEAD_SHA=$(python3 -c 'import json; print(json.load(open(".phasekit/manifest.json"))["head"])')
echo "DONE: refs/heads/feature/orchestrator = $HEAD_SHA"

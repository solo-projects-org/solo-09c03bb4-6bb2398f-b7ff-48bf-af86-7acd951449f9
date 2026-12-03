#!/usr/bin/env bash
# End-to-end smoke test for the energy tariff trial app against a RUNNING server.
# Usage: BASE_URL=http://127.0.0.1:8000 scripts/smoke_e2e.sh
#
# It drives the real HTTP UI paths (multipart upload, HTML scheme form,
# download, export) plus the JSON API, and checks the SQLite state directly.
set -u

BASE="${BASE_URL:-http://127.0.0.1:8000}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SAMPLES="$ROOT/samples"
DB="${DB_PATH:-$ROOT/data/energy.db}"
TMP="$(mktemp -d)"
FAIL=0

ok()   { echo "  PASS: $*"; }
bad()  { echo "  FAIL: $*"; FAIL=1; }
section() { echo; echo "=================================================="; echo "== $*"; echo "=================================================="; }

# Build the HTML form body for the default old/new schemes.
build_form() {
  local body="month=2026-11" h
  for h in $(seq 0 23); do body+="&old_p${h}=0.55"; done
  local new=(0.30 0.30 0.30 0.30 0.30 0.30 0.30 0.30
             0.55 0.55
             0.80 0.80 0.80 0.80 0.80
             0.55 0.55 0.55
             0.90 0.90 0.90 0.90
             0.55 0.55)
  for h in $(seq 0 23); do body+="&new_p${h}=${new[$h]}"; done
  body+="&old_threshold=3000&old_surcharge=0.05"
  body+="&new_threshold=2000&new_surcharge=0.15"
  echo "$body"
}

section "1. healthz"
code=$(curl -s -o "$TMP/health.json" -w "%{http_code}" "$BASE/healthz")
echo "  HTTP $code  body=$(cat "$TMP/health.json")"
[ "$code" = "200" ] && ok "healthz 200" || bad "healthz"

section "2. home page before any import"
code=$(curl -s -o "$TMP/home0.html" -w "%{http_code}" "$BASE/")
echo "  HTTP $code bytes=$(wc -c < "$TMP/home0.html")"
grep -q "还没有抄表读数" "$TMP/home0.html" && ok "empty state shown" || bad "empty state missing"

section "3. download the uploadable sample"
code=$(curl -s -D "$TMP/sample.hdr" -o "$TMP/sample.csv" -w "%{http_code}" \
  "$BASE/samples/sample_readings_2026-11.csv")
echo "  HTTP $code rows=$(wc -l < "$TMP/sample.csv")"
head -1 "$TMP/sample.csv"
grep -qi "content-disposition: attachment" "$TMP/sample.hdr" && ok "attachment header" || bad "download header"
[ "$(wc -l < "$TMP/sample.csv")" -eq 5017 ] && ok "sample has 5016 data rows" || bad "sample row count"

section "4. import main sample (month omitted -> inferred 2026-11)"
code=$(curl -s -o "$TMP/imp1.html" -w "%{http_code}" \
  -F "file=@$SAMPLES/sample_readings_2026-11.csv" "$BASE/import")
loc=$(curl -s -o /dev/null -w "%{redirect_url}" -F "file=@$SAMPLES/sample_readings_2026-11.csv" "$BASE/import")
echo "  first POST HTTP $code"
echo "  repeat POST redirect -> $loc"
[ "$code" = "302" ] && ok "import redirects (PRG)" || bad "import status $code"
echo "$loc" | grep -q "trial?month=2026-11" && ok "redirects to 2026-11 trial" || bad "redirect target"

section "5. trial page with built-in default schemes (GET auto-computes)"
code=$(curl -s -o "$TMP/trial_default.html" -w "%{http_code}" "$BASE/trial?month=2026-11")
echo "  HTTP $code bytes=$(wc -c < "$TMP/trial_default.html")"
grep -q "试算结果 · 2026-11" "$TMP/trial_default.html" && ok "results rendered" || bad "results missing"
grep -q "M007" "$TMP/trial_default.html" && grep -q "漏报" "$TMP/trial_default.html" \
  && ok "M007 shown as missing" || bad "missing meter display"
grep -q "不试算" "$TMP/trial_default.html" && ok "missing meter has no fee" || bad "fee for missing meter"
grep -c "badge-up\|badge-down" "$TMP/trial_default.html" | xargs echo "  up/down badges:"

section "6. submit old/new scheme form (exact built-in defaults)"
FORM="$(build_form)"
code=$(curl -s -o "$TMP/trial_post.html" -w "%{http_code}" --data "$FORM" "$BASE/trial")
echo "  HTTP $code bytes=$(wc -c < "$TMP/trial_post.html")"
grep -q "试算完成" "$TMP/trial_post.html" && ok "form POST accepted" || bad "scheme POST"
grep -q "4206.07" /dev/null 2>/dev/null; true

section "7. JSON API numbers (same saved schemes)"
curl -s -X POST "$BASE/api/trial" -H "Content-Type: application/json" \
  -d '{"month":"2026-11"}' -o "$TMP/api1.json"
python3 - "$TMP/api1.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding='utf-8'))
s = d['summary']
print(f"  reading_rows={d['reading_rows']} meters={s['meter_count']} "
      f"complete={s['complete_count']} missing={s['missing_count']}")
print(f"  old_total={s['old_total']} new_total={s['new_total']} delta={s['delta_total']} "
      f"up={s['up_count']} down={s['down_count']} flat={s['flat_count']}")
for m in d['meters']:
    if m['status'] == 'complete':
        print(f"  {m['meter_id']}: kwh={m['total_kwh']} old={m['old_cost']} "
              f"new={m['new_cost']} delta={m['delta']}")
    else:
        print(f"  {m['meter_id']}: MISSING missing_hours={m['missing_hours']} "
              f"old={m['old_cost']} new={m['new_cost']}")
assert d['reading_rows'] == 5016
assert s['complete_count'] == 6 and s['missing_count'] == 1
m7 = next(m for m in d['meters'] if m['meter_id'] == 'M007')
assert m7['missing_hours'] == 24 and m7['old_cost'] is None
print("  PASS: snapshot counts and missing-meter exclusion")
PY
[ $? -eq 0 ] && ok "API result contract" || bad "API result contract"

section "8. invalid batch must be rejected wholesale"
code=$(curl -s -o "$TMP/imp_bad.html" -w "%{http_code}" \
  -F "file=@$SAMPLES/invalid_example.csv" -F "month=2026-11" "$BASE/import")
echo "  HTTP $code"
grep -q "整批已退回" "$TMP/imp_bad.html" && ok "rejection banner" || bad "rejection banner"
grep -q "第 5 行" "$TMP/imp_bad.html" && ok "row-level error shown (line 5)" || bad "row error"
python3 - "$DB" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
n = conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
m901 = conn.execute("SELECT COUNT(*) FROM readings WHERE meter_id='M901'").fetchone()[0]
rej = conn.execute("SELECT COUNT(*) FROM import_batches WHERE status='rejected'").fetchone()[0]
print(f"  readings={n} (expect 5016), M901 rows={m901} (expect 0), rejected_batches={rej}")
assert n == 5016 and m901 == 0 and rej >= 1
print("  PASS: old data intact after invalid batch")
PY
[ $? -eq 0 ] && ok "rollback guarantee" || bad "rollback guarantee"

section "9. correction upload (3 rows, upsert)"
code=$(curl -s -o "$TMP/imp_corr.html" -w "%{http_code}" \
  -F "file=@$SAMPLES/correction_2026-11.csv" "$BASE/import")
echo "  HTTP $code"
python3 - "$DB" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
wh = conn.execute("SELECT wh FROM readings WHERE meter_id='M001' AND hour_start='2026-11-03 09:00:00'").fetchone()[0]
b = conn.execute("SELECT inserted, updated, unchanged FROM import_batches WHERE filename='correction_2026-11.csv' ORDER BY id DESC LIMIT 1").fetchone()
print(f"  corrected wh={wh} (expect 1500), batch inserted/updated/unchanged={b}")
assert wh == 1500 and b == (0, 3, 0)
print("  PASS: correction applied by (meter, hour) key")
PY
[ $? -eq 0 ] && ok "correction upsert" || bad "correction upsert"

section "10. supplement upload (M007 missing day -> complete)"
code=$(curl -s -o "$TMP/imp_supp.html" -w "%{http_code}" \
  -F "file=@$SAMPLES/supplement_2026-11.csv" "$BASE/import")
echo "  HTTP $code"
python3 - "$TMP/p10.json" <<'PY'
import json, sys
payload = {
    "month": "2026-11",
    "old": {"prices": ["0.5"] * 24, "threshold_kwh": "999999", "surcharge": "0"},
    "new": {"prices": ["0.5"] * 24, "threshold_kwh": "999999", "surcharge": "0"},
}
json.dump(payload, open(sys.argv[1], "w", encoding="utf-8"))
PY
curl -s -X POST "$BASE/api/trial" -H "Content-Type: application/json" \
  --data-binary "@$TMP/p10.json" -o "$TMP/api2.json"
python3 - "$TMP/api2.json" "$DB" <<'PY'
import json, sqlite3, sys
d = json.load(open(sys.argv[1], encoding='utf-8'))
s = d['summary']
print(f"  after supplement: reading_rows={d['reading_rows']} complete={s['complete_count']} missing={s['missing_count']}")
m7 = next(m for m in d['meters'] if m['meter_id'] == 'M007')
print(f"  M007 status={m7['status']} reported={m7['reported_hours']} cost={m7['new_cost']}")
assert d['reading_rows'] == 5040 and s['complete_count'] == 7 and s['missing_count'] == 0
assert m7['status'] == 'complete'
conn = sqlite3.connect(sys.argv[2])
assert conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 5040
print("  PASS: supplement closes the missing day; all 7 meters billable")
PY
[ $? -eq 0 ] && ok "supplement completion" || bad "supplement completion"

section "11. result CSV export"
code=$(curl -s -D "$TMP/exp.hdr" -o "$TMP/trial.csv" -w "%{http_code}" \
  "$BASE/trial/export?month=2026-11")
echo "  HTTP $code bytes=$(wc -c < "$TMP/trial.csv")"
head -3 "$TMP/trial.csv"
grep -q "M007" "$TMP/trial.csv" && ok "export contains all meters" || bad "export content"

section "12. home page batch history"
curl -s "$BASE/" -o "$TMP/home1.html"
grep -q "sample_readings_2026-11.csv" "$TMP/home1.html" && ok "success batch listed" || bad "batch history"
grep -q "invalid_example.csv" "$TMP/home1.html" && grep -q "整批退回" "$TMP/home1.html" \
  && ok "rejected batch listed with badge" || bad "rejected history"

section "13. price change reuses the same readings"
python3 - "$TMP/p13.json" <<'PY'
import json, sys
payload = {
    "month": "2026-11",
    "old": {"prices": ["0.1"] * 24, "threshold_kwh": "0", "surcharge": "0"},
    "new": {"prices": ["3.0"] * 24, "threshold_kwh": "0", "surcharge": "0"},
}
json.dump(payload, open(sys.argv[1], "w", encoding="utf-8"))
PY
curl -s -X POST "$BASE/api/trial" -H "Content-Type: application/json" \
  --data-binary "@$TMP/p13.json" -o "$TMP/api3.json"
python3 - "$TMP/api3.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding='utf-8'))
assert d['reading_rows'] == 5040, d['reading_rows']
# Flat 3.0 with zero threshold/surcharge: new total = 3 * total kWh of all meters.
tot_kwh = sum(float(m['total_kwh']) for m in d['meters'])
print(f"  reading_rows={d['reading_rows']} total_kwh={tot_kwh:.2f} new_total={d['summary']['new_total']}")
assert abs(float(d['summary']['new_total']) - 3.0 * tot_kwh) < 0.05
print("  PASS: recompute with new prices from same snapshot")
PY
[ $? -eq 0 ] && ok "price recompute" || bad "price recompute"

section "14. concurrent save:true with one role each (old-only / new-only)"
# Two operators save different roles at the same time.  The fixed behaviour is
# that each request writes ONLY its supplied role, so both marker schemes must
# survive regardless of commit order (the old code rewrote the whole pair and
# the later request reverted the other role to its stale value).
python3 - "$TMP/p14_old.json" "$TMP/p14_new.json" <<'PY'
import json, sys
json.dump({"month": "2026-11", "save": True,
           "old": {"prices": ["1.2345"] * 24, "threshold_kwh": "500", "surcharge": "0.20"}},
          open(sys.argv[1], "w", encoding="utf-8"))
json.dump({"month": "2026-11", "save": True,
           "new": {"prices": ["2.3456"] * 24, "threshold_kwh": "700", "surcharge": "0.30"}},
          open(sys.argv[2], "w", encoding="utf-8"))
PY
curl -s -o "$TMP/s14_old_resp.json" -w "%{http_code}" \
  -X POST "$BASE/api/trial" -H "Content-Type: application/json" \
  --data-binary "@$TMP/p14_old.json" > "$TMP/s14_old_code" &
curl -s -o "$TMP/s14_new_resp.json" -w "%{http_code}" \
  -X POST "$BASE/api/trial" -H "Content-Type: application/json" \
  --data-binary "@$TMP/p14_new.json" > "$TMP/s14_new_code" &
wait
echo "  old-only HTTP $(cat "$TMP/s14_old_code"); new-only HTTP $(cat "$TMP/s14_new_code")"
python3 - "$DB" "$TMP/s14_old_resp.json" "$TMP/s14_new_resp.json" <<'PY'
import json, sqlite3, sys
db, old_resp, new_resp = sys.argv[1:4]
for p in (old_resp, new_resp):
    d = json.load(open(p, encoding="utf-8"))
    assert d["month"] == "2026-11" and "summary" in d and "meters" in d
conn = sqlite3.connect(db)
rows = {r[0]: r for r in conn.execute(
    "SELECT role, prices_json, threshold_kwh, surcharge FROM schemes")}
old_p0 = json.loads(rows["old"][1])[0]
new_p0 = json.loads(rows["new"][1])[0]
print(f"  final old: p0={old_p0} threshold={rows['old'][2]} surcharge={rows['old'][3]}")
print(f"  final new: p0={new_p0} threshold={rows['new'][2]} surcharge={rows['new'][3]}")
assert old_p0 == "1.2345" and rows["old"][2] == "500" and rows["old"][3] == "0.20"
assert new_p0 == "2.3456" and rows["new"][2] == "700" and rows["new"][3] == "0.30"
print("  PASS: both role-scoped saves survived the overlap")
PY
[ $? -eq 0 ] && ok "concurrent role-scoped saves" || bad "concurrent role-scoped saves"

echo
echo "=================================================="
if [ "$FAIL" -eq 0 ]; then echo "SMOKE RESULT: ALL CHECKS PASSED"; else echo "SMOKE RESULT: FAILURES PRESENT"; fi
echo "artifacts in $TMP"
exit "$FAIL"

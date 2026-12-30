"""Static definition check. No imports from research engines or quote data."""
import ast
import csv
import hashlib
import json
from pathlib import Path

prior = Path("交易思路/回测报告/2026-12-30-继续探索45/BTC")
root = prior.parent.parent / "2026-12-30-继续探索47/商品入场"
out = Path("reports/pools747/cm_entry")
source = Path("scripts/pools74/offshore/panels.py")
account = prior / "训练账户.csv"
lock = prior / "训练输入锁.json"
files = [Path("scripts/pools" + p + ".py") for p in (
    "745/btc/train", "723/confirm/study", "718/joint/engine",
    "75/shared/model", "714/btcclose/model", "715/btcgap/model",
    "74/early/challenge", "74/offshore/execution", "74/offshore/portfolio",
)]
def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()

def write(p, obj):
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n")

frozen = json.loads(lock.read_text())
matched = [str(p) for p in files if str(p) in frozen]
assert len(matched) >= 5 and all(sha(Path(p)) == frozen[p] for p in matched)
params = {s.targets[0].id: ast.literal_eval(s.value) for s in ast.parse(source.read_text()).body
          if isinstance(s, ast.Assign) and isinstance(s.targets[0], ast.Name)
          and s.targets[0].id in ("TRIGGERS", "TREND", "EXIT", "FIXED")}
rows = [{k:r[k] for k in ("start","end","case","plan","choice","cost","fees","funding","CM01_opens")}
        for r in csv.DictReader(account.open()) if r["policy"] == "control"]
assert len(rows) == 4 and {(r["plan"], r["cost"]) for r in rows} == {
    (j, c) for j in ("JW","JF") for c in ("1","2")}
assert all((r["start"], r["end"], r["choice"], r["case"]) ==
           ("2012-01-01","2016-12-31","P301",params["FIXED"]) for r in rows)
assert params["FIXED"] == "U1C1B0BF"
config = {f"C{i}": {k: params[k][1][i] for k in ("TRIGGERS","TREND","EXIT")} for i in (1,2)}
assert config["C1"]["TRIGGERS"] == "b30" and config["C2"]["TRIGGERS"] == "b55"
write(root/"训练输入锁.json", {str(p):sha(p) for p in [*files, source, account, lock, Path("scripts/pools747/cm_entry/audit.py")]})
result = out/"audit.json"
write(result, dict(status="STOP_BASELINE_MISMATCH", candidates_run=0,
                   config=config, controls=rows, matched_745=matched))
write(root/"核查输出锁.json", {str(p):sha(p) for p in [root/"训练输入锁.json",result,root/"README.md"]})

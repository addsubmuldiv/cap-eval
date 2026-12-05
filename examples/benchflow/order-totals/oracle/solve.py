import csv
from collections import defaultdict
from pathlib import Path
import sys


workspace = Path(sys.argv[1])
totals: dict[str, int] = defaultdict(int)
with (workspace / "data" / "orders.csv").open(encoding="utf-8", newline="") as stream:
    for order in csv.DictReader(stream):
        totals[order["sku"]] += int(order["quantity"])

output = workspace / "output" / "totals.tsv"
output.parent.mkdir(exist_ok=True)
with output.open("w", encoding="utf-8", newline="") as stream:
    table = csv.writer(stream, delimiter="\t", lineterminator="\n")
    table.writerow(("sku", "quantity"))
    table.writerows(sorted(totals.items()))

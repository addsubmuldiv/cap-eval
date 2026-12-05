from pathlib import Path
import sys


EXPECTED = "sku\tquantity\nA17\t9\nB03\t11\nC24\t5\n"

try:
    with Path(sys.argv[1]).open(encoding="utf-8") as stream:
        actual = stream.read(len(EXPECTED) + 1)
except (FileNotFoundError, IsADirectoryError, UnicodeError):
    print("output/totals.tsv is missing or is not UTF-8 text", file=sys.stderr)
    sys.exit(3)

if actual not in (EXPECTED, EXPECTED.removesuffix("\n")):
    print("output/totals.tsv has the wrong columns, order, or totals", file=sys.stderr)
    sys.exit(3)
print("output/totals.tsv contains the expected SKU totals")

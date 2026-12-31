"""核对固定案例是否配对，分别汇总通过率、返工与成本。"""
import csv
import math
import statistics
import sys

FIELDS = ("passed", "first_pass", "reworks", "cost", "seconds")


def summarize(rows):
    groups = {"old": {}, "new": {}}
    cases = {f"A{i}" for i in range(1, 9)}
    for row in rows:
        group = groups[row["version"]]
        case = row["case"]
        values = tuple(float(row[k]) for k in FIELDS)
        passed, first, count, *_ = values
        if (case in group or case not in cases or not count.is_integer()
                or passed not in (0, 1) or first not in (0, 1) or first > passed
                or (first and count) or not all(math.isfinite(x) and x >= 0 for x in values)):
            raise ValueError(f"重复或无效记录 {row}")
        group[case] = values
    if any(group.keys() != cases for group in groups.values()):
        raise ValueError("每版必须包含 A1 至 A8 各一次")
    return {version: dict(zip(FIELDS, map(statistics.fmean, zip(*group.values()))))
            for version, group in groups.items()}


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8-sig", newline="") as source:
        for name, means in summarize(csv.DictReader(source)).items():
            print(name, means)

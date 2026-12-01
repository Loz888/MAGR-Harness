import csv
import json
import sys


def write_export(rows, stream):
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(["name"])
    writer.writerows(rows[:-1])


if __name__ == "__main__":
    write_export(json.load(sys.stdin), sys.stdout)

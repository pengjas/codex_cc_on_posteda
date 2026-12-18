# KLayout script: write the DRC error list of report databases as text, in the
# format of the benchmark's prompts (drc_error_collection.py), with every error.
#
#   klayout -b -r render_drc_report.py -rd jobs=<jobs.json> [-rd limit=N]
#
# jobs.json is a list of [report file, output text file] pairs. limit=N lists at
# most N errors per rule and cell, as the benchmark's own prompts do (for checking
# that this script reproduces them).
import json

import pya

LINE = "=" * 39
max_per_group = int(globals().get("limit", "0") or 0)

for rpt, out in json.load(open(jobs)):
    db = pya.ReportDatabase()
    db.load(rpt)
    grouped = {}
    for item in db.each_item():
        cat = db.category_by_id(item.category_id())
        cell = db.cell_by_id(item.cell_id())
        error = {
            "category": cat.name(),
            "description": cat.description,
            "values": [v.to_s() for v in item.each_value()],
            "cell_name": cell.name(),
            "parent": None,
            "trans": None,
        }
        for ref in cell.each_reference():
            error["parent"] = db.cell_by_id(ref.parent_cell_id).name()
            error["trans"] = ref.trans.to_s()
        grouped.setdefault((error["category"], error["cell_name"]), []).append(error)

    if not grouped:
        lines = ["Congrats! No DRC errors found. So make a brief summary and end."]
    else:
        lines = [f"Description: {db.description}", LINE, f"Top Cell: {db.top_cell_name}", LINE]
        for (cat, cell), errors in sorted(grouped.items()):
            lines.append(f"--- {cat}  |  cell: {cell} ---")
            for i, error in enumerate(errors):
                if max_per_group and i >= max_per_group:
                    lines.append(f"... Only first {max_per_group} errors shown; "
                                 f"{len(errors) - max_per_group} more not displayed.")
                    break
                lines.append(f"[{i}] {error}")
            lines.append(LINE)
    with open(out, "w") as f:
        f.write("\n".join(lines) + "\n")

"""Findings rendering: findings file, severity counting."""

from .seat import FINDING_SEVERITIES

SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}


def render_findings(records, path):
    """Write one seat's findings file, ordered by severity then path:line."""
    ordered = sorted(
        records,
        key=lambda record: (
            SEVERITY_RANK.get(record.get("severity"), len(SEVERITY_RANK)),
            str(record.get("file", "")),
            record.get("line", 0) if isinstance(record.get("line"), int) else 0,
        ),
    )
    lines = ["# Findings", ""]
    if not ordered:
        lines.append("(no findings)")
    for index, record in enumerate(ordered, start=1):
        lines.append(
            "## %d. [%s] %s:%s — %s"
            % (
                index,
                record["severity"],
                record["file"],
                record["line"],
                record["title"],
            )
        )
        lines.append("")
        lines.append("- **Evidence:** %s" % record["evidence"])
        lines.append("- **Recommendation:** %s" % record["recommendation"])
        lines.append("")
    path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")


def _count_severities(records):
    counts = {severity: 0 for severity in FINDING_SEVERITIES}
    for record in records:
        severity = record.get("severity")
        if severity in counts:
            counts[severity] += 1
    return counts
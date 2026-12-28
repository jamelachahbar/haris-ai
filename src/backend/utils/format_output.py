def format_markdown_table(data: list[dict]) -> str:
    """
    Takes a non-empty list of dicts and returns a Markdown table string.
    Flattens nested 'row' dict without prefixing keys.
    Formats floats to 2 decimal places.
    """
    if not data:
        return ""

    # Merge outer fields with inner 'row' dict (no prefix)
    flat_data = []
    for entry in data:
        merged = dict(entry)
        if isinstance(entry.get("row"), dict):
            merged.update(entry["row"])
            merged.pop("row", None)
        flat_data.append(merged)

    keys = sorted({key for row in flat_data for key in row})

    # Build Markdown table
    md = "| " + " | ".join(keys) + " |\n"
    md += "| " + " | ".join("---" for _ in keys) + " |\n"

    for row in flat_data:
        cells = []
        for k in keys:
            value = row.get(k, "")
            if isinstance(value, float):
                cells.append(f"{value:.2f}")
            else:
                cells.append(str(value))
        md += "| " + " | ".join(cells) + " |\n"

    return md

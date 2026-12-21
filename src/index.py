import difflib
import json
import logging
import os
import sys
from datetime import UTC, datetime

from scraper import parse_grades_overview, parse_result_details, scrape_grades

try:
    from dotenv import load_dotenv

    load_dotenv(override=True)
except ImportError:
    pass

__all__ = [
    "build_readable_change_summary",
    "lambda_handler",
    "main",
    "parse_grades_overview",
    "parse_result_details",
    "scrape_grades",
]

logger = logging.getLogger(__name__)
if not logger.handlers:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))

_MISSING = object()
_IMPORTANT_CHANGE_PATHS = (".grade:", ".status:", ".credits:", ".partial_results", "gpa.")
_SNS_MAX_BYTES = 240_000
_DIFF_TRUNCATION_SUFFIX = "\n... [Rohdiff gekürzt, um SNS-Größenlimit einzuhalten]"
_MESSAGE_TRUNCATION_SUFFIX = "\n... [Nachricht gekürzt, um SNS-Größenlimit einzuhalten]"


def _get_ssm_parameter(name: str, ssm_client=None) -> str:
    if ssm_client is None:
        import boto3

        ssm_client = boto3.client("ssm")
    response = ssm_client.get_parameter(Name=name, WithDecryption=True)
    return response["Parameter"]["Value"]


def _resolve_credentials(ssm_client=None) -> tuple[str, str]:
    username_param = os.environ.get("SCRAPER_USERNAME_SSM_PARAM")
    password_param = os.environ.get("SCRAPER_PASSWORD_SSM_PARAM")

    if (username_param or password_param) and ssm_client is None:
        import boto3

        ssm_client = boto3.client("ssm")

    username = (
        _get_ssm_parameter(username_param, ssm_client=ssm_client)
        if username_param
        else os.environ.get("SCRAPER_USERNAME")
    )
    password = (
        _get_ssm_parameter(password_param, ssm_client=ssm_client)
        if password_param
        else os.environ.get("SCRAPER_PASSWORD")
    )

    if not username or not password:
        raise ValueError(
            "Scraper credentials are not configured. Set SCRAPER_USERNAME/SCRAPER_PASSWORD "
            "or SCRAPER_USERNAME_SSM_PARAM/SCRAPER_PASSWORD_SSM_PARAM."
        )

    return username, password


def _is_empty_equivalent(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, dict)):
        return len(value) == 0
    return False


def _normalize_for_comparison(value):
    if isinstance(value, dict):
        normalized = {}
        for key, val in value.items():
            norm_val = _normalize_for_comparison(val)
            if not _is_empty_equivalent(norm_val):
                normalized[key] = norm_val
        return normalized
    if isinstance(value, list):
        return [_normalize_for_comparison(item) for item in value]
    if isinstance(value, str):
        return value.strip()
    return value


def _build_list_key_maps(previous: list, current: list):
    """Return (prev_map, curr_map) when list elements can be matched stably by identity."""
    combined = previous + current
    if not combined or not all(isinstance(item, dict) for item in combined):
        return None, None

    # Case 1: Modules or other records with unique non-empty string "id"
    if all(isinstance(item.get("id"), str) and item["id"].strip() for item in combined):
        prev_keys = [item["id"].strip() for item in previous]
        curr_keys = [item["id"].strip() for item in current]
        if len(prev_keys) == len(set(prev_keys)) and len(curr_keys) == len(set(curr_keys)):

            def _format_id_label(item_id: str, item: dict) -> str:
                name = item.get("name")
                if isinstance(name, str) and name.strip():
                    return f"{item_id} ({name.strip()})"
                return item_id

            prev_map = {
                item["id"].strip(): (_format_id_label(item["id"].strip(), item), item)
                for item in previous
            }
            curr_map = {
                item["id"].strip(): (_format_id_label(item["id"].strip(), item), item)
                for item in current
            }
            return prev_map, curr_map

    # Case 2: Partial exam results with unique (attempt, unit, exam, semester) identity
    identity_fields = ("attempt", "unit", "exam", "semester")
    if all(any(field in item for field in ("exam", "unit", "attempt")) for item in combined):

        def _partial_key(item: dict) -> tuple[str, ...]:
            return tuple(
                item[field].strip() if isinstance(item.get(field), str) else str(item.get(field) or "")
                for field in identity_fields
            )

        prev_keys = [_partial_key(item) for item in previous]
        curr_keys = [_partial_key(item) for item in current]
        if (
            all(any(key) for key in prev_keys + curr_keys)
            and len(prev_keys) == len(set(prev_keys))
            and len(curr_keys) == len(set(curr_keys))
        ):

            def _format_partial_label(key: tuple[str, ...], item: dict) -> str:
                exam = item.get("exam")
                if isinstance(exam, str) and exam.strip():
                    return exam.strip()
                unit = item.get("unit")
                if isinstance(unit, str) and unit.strip():
                    return unit.strip()
                return " | ".join(part for part in key if part)

            prev_map = {key: (_format_partial_label(key, item), item) for key, item in zip(prev_keys, previous)}
            curr_map = {key: (_format_partial_label(key, item), item) for key, item in zip(curr_keys, current)}
            return prev_map, curr_map

    return None, None


def _summarize_json_changes(previous, current, path="") -> list[str]:
    if isinstance(previous, dict) and isinstance(current, dict):
        changes = []
        for key in sorted(set(previous.keys()) | set(current.keys())):
            prev_val = previous.get(key, _MISSING)
            curr_val = current.get(key, _MISSING)
            child_path = f"{path}.{key}" if path else key
            changes.extend(_summarize_json_changes(prev_val, curr_val, child_path))
        return changes

    if isinstance(previous, list) and isinstance(current, list):
        changes = []
        prev_map, curr_map = _build_list_key_maps(previous, current)
        if prev_map is not None and curr_map is not None:
            for key in sorted(set(prev_map.keys()) | set(curr_map.keys())):
                prev_entry = prev_map.get(key)
                curr_entry = curr_map.get(key)
                label = curr_entry[0] if curr_entry is not None else prev_entry[0]
                prev_val = prev_entry[1] if prev_entry is not None else _MISSING
                curr_val = curr_entry[1] if curr_entry is not None else _MISSING
                child_path = f"{path}[{label}]"
                changes.extend(_summarize_json_changes(prev_val, curr_val, child_path))
            return changes

        max_len = max(len(previous), len(current))
        for idx in range(max_len):
            prev_val = previous[idx] if idx < len(previous) else _MISSING
            curr_val = current[idx] if idx < len(current) else _MISSING
            child_path = f"{path}[{idx}]"
            changes.extend(_summarize_json_changes(prev_val, curr_val, child_path))
        return changes

    prev_norm = previous.strip() if isinstance(previous, str) else previous
    curr_norm = current.strip() if isinstance(current, str) else current

    if prev_norm == curr_norm:
        return []

    if (previous is _MISSING and _is_empty_equivalent(current)) or (
        current is _MISSING and _is_empty_equivalent(previous)
    ):
        return []

    prev_display = "∅" if previous is _MISSING else json.dumps(previous, ensure_ascii=False, sort_keys=True)
    curr_display = "∅" if current is _MISSING else json.dumps(current, ensure_ascii=False, sort_keys=True)
    return [f"- {path}: {prev_display} → {curr_display}"]


def build_readable_change_summary(previous_json: str, current_json: str, max_lines: int = 40) -> str:
    try:
        previous_data = json.loads(previous_json)
        current_data = json.loads(current_json)
    except json.JSONDecodeError:
        return ""

    summary_lines = _summarize_json_changes(previous_data, current_data)
    if not summary_lines:
        return ""

    if len(summary_lines) > max_lines:
        remaining = len(summary_lines) - max_lines
        important_lines = []
        other_lines = []
        for line in summary_lines:
            if any(path_marker in line for path_marker in _IMPORTANT_CHANGE_PATHS):
                important_lines.append(line)
            else:
                other_lines.append(line)
        prioritized = important_lines + other_lines
        summary_lines = prioritized[:max_lines] + [f"- … {remaining} weitere Änderung(en)"]

    return "Lesbare Zusammenfassung der JSON-Änderungen:\n" + "\n".join(summary_lines)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _format_sns_message(readable_summary: str, diff_text: str, max_bytes: int = _SNS_MAX_BYTES) -> str:
    header = "Eine Änderung in den Dualis-Noten wurde festgestellt:\n\n"
    if readable_summary:
        prefix = f"{header}{readable_summary}\n\nRohdiff:\n"
    else:
        prefix = header

    full_message = prefix + diff_text
    if len(full_message.encode("utf-8")) <= max_bytes:
        return full_message

    prefix_bytes = len(prefix.encode("utf-8"))
    diff_suffix_bytes = len(_DIFF_TRUNCATION_SUFFIX.encode("utf-8"))
    available_for_diff = max_bytes - prefix_bytes - diff_suffix_bytes

    if available_for_diff > 0:
        return prefix + _truncate_utf8(diff_text, available_for_diff) + _DIFF_TRUNCATION_SUFFIX

    # Fallback when even the readable summary exceeds the SNS payload limit
    msg_suffix_bytes = len(_MESSAGE_TRUNCATION_SUFFIX.encode("utf-8"))
    return _truncate_utf8(full_message, max(0, max_bytes - msg_suffix_bytes)) + _MESSAGE_TRUNCATION_SUFFIX


def lambda_handler(
    event=None,
    context=None,
    *,
    dynamodb_table=None,
    sns_client=None,
    ssm_client=None,
    scraper_fn=None,
) -> str:
    if dynamodb_table is None:
        table_name = os.environ.get("TABLE_NAME")
        if not table_name:
            raise ValueError("TABLE_NAME environment variable is not set.")
        import boto3

        dynamodb = boto3.resource("dynamodb")
        dynamodb_table = dynamodb.Table(table_name)

    topic_arn = os.environ.get("SNS_TOPIC_ARN")

    # 1. Scrape current data
    if scraper_fn is not None:
        scraped_data = scraper_fn()
    else:
        username, password = _resolve_credentials(ssm_client=ssm_client)
        scraped_data = scrape_grades(username=username, password=password)

    current_json = json.dumps(scraped_data, indent=2, sort_keys=True, ensure_ascii=False)
    module_count = len(scraped_data.get("modules", [])) if isinstance(scraped_data, dict) else 0
    logger.info("Scraped %d modules successfully.", module_count)

    # 2. Retrieve previous state from DynamoDB
    response = dynamodb_table.get_item(Key={"id": "latest_report"})
    item = response.get("Item")

    now_iso = datetime.now(UTC).isoformat()

    # Case 1: First run - record initial state
    if not item or "report" not in item:
        dynamodb_table.put_item(Item={
            "id": "latest_report",
            "report": current_json,
            "updated_at": now_iso,
        })
        logger.info("Initial report recorded in DynamoDB.")
        return "initial_run_recorded"

    previous_json = item["report"]

    # Case 2: Identical content (raw or semantic) - unchanged
    if previous_json == current_json:
        logger.info("Report unchanged (exact match).")
        return "unchanged"

    try:
        previous_data = json.loads(previous_json)
    except json.JSONDecodeError:
        previous_data = None

    if previous_data is not None and _normalize_for_comparison(previous_data) == _normalize_for_comparison(scraped_data):
        logger.info("Report unchanged (only empty-equivalent or whitespace differences).")
        return "unchanged"

    # Case 3: Diff detected - compute unified diff and readable summary
    diff_text = "".join(
        difflib.unified_diff(
            previous_json.splitlines(keepends=True),
            current_json.splitlines(keepends=True),
            fromfile="previous_report",
            tofile="current_report",
        )
    )

    readable_summary = build_readable_change_summary(previous_json, current_json)
    message = _format_sns_message(readable_summary, diff_text)

    # Publish diff to SNS before updating state so failed notifications are not lost
    if topic_arn:
        if sns_client is None:
            import boto3

            sns_client = boto3.client("sns")
        sns_client.publish(
            TopicArn=topic_arn,
            Subject="Dualis Notenänderung erkannt!",
            Message=message,
        )
        logger.info("Published grade change notification to SNS.")
    else:
        logger.warning("SNS_TOPIC_ARN is not set; skipping notification for detected diff.")

    # Save updated report to DynamoDB
    dynamodb_table.put_item(Item={
        "id": "latest_report",
        "report": current_json,
        "updated_at": now_iso,
    })
    logger.info("Updated report saved to DynamoDB.")

    return "diff_detected"


def main():
    try:
        if "TABLE_NAME" in os.environ:
            print(lambda_handler())
        else:
            data = scrape_grades()
            print(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False))
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"error": str(e)}, indent=2), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

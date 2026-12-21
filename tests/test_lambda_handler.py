import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

import index


class FakeTable:
    def __init__(self, initial_report=None):
        self.item = {"id": "latest_report", "report": initial_report} if initial_report is not None else None
        self.put_calls = []

    def get_item(self, Key):
        if self.item is None:
            return {}
        return {"Item": dict(self.item)}

    def put_item(self, Item):
        self.item = dict(Item)
        self.put_calls.append(dict(Item))


class LambdaHandlerTests(unittest.TestCase):
    def test_initial_run_records_state_without_sns(self):
        table = FakeTable()
        sns = MagicMock()
        data = {"credits": {}, "gpa": {"gesamt": "1,7"}, "modules": [{"id": "T100", "name": "Math", "grade": "1,7"}]}

        with patch.dict(os.environ, {"SNS_TOPIC_ARN": "arn:aws:sns:eu-central-1:123456789012:alerts"}, clear=True):
            result = index.lambda_handler(dynamodb_table=table, sns_client=sns, scraper_fn=lambda: data)

        self.assertEqual(result, "initial_run_recorded")
        self.assertEqual(len(table.put_calls), 1)
        sns.publish.assert_not_called()

    def test_identical_run_returns_unchanged(self):
        data = {"credits": {}, "gpa": {"gesamt": "1,7"}, "modules": [{"id": "T100", "name": "Math", "grade": "1,7"}]}
        previous_json = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False)
        table = FakeTable(initial_report=previous_json)
        sns = MagicMock()

        with patch.dict(os.environ, {"SNS_TOPIC_ARN": "arn:aws:sns:eu-central-1:123456789012:alerts"}, clear=True):
            result = index.lambda_handler(dynamodb_table=table, sns_client=sns, scraper_fn=lambda: data)

        self.assertEqual(result, "unchanged")
        self.assertEqual(len(table.put_calls), 0)
        sns.publish.assert_not_called()

    def test_empty_equivalent_and_whitespace_diff_returns_unchanged(self):
        prev_data = {"credits": {}, "gpa": {"gesamt": "1,7"}, "modules": [{"id": "T100", "name": "Math", "status": ""}]}
        curr_data = {"credits": {}, "gpa": {"gesamt": "1,7 "}, "modules": [{"id": "T100", "name": "Math"}]}
        previous_json = json.dumps(prev_data, indent=2, sort_keys=True, ensure_ascii=False)
        table = FakeTable(initial_report=previous_json)
        sns = MagicMock()

        with patch.dict(os.environ, {"SNS_TOPIC_ARN": "arn:aws:sns:eu-central-1:123456789012:alerts"}, clear=True):
            result = index.lambda_handler(dynamodb_table=table, sns_client=sns, scraper_fn=lambda: curr_data)

        self.assertEqual(result, "unchanged")
        self.assertEqual(len(table.put_calls), 0)
        sns.publish.assert_not_called()

    def test_real_change_publishes_summary_and_updates_table(self):
        prev_data = {"credits": {}, "gpa": {"gesamt": "1,7"}, "modules": [{"id": "T100", "name": "Math", "grade": "1,7"}]}
        curr_data = {"credits": {}, "gpa": {"gesamt": "1,3"}, "modules": [{"id": "T100", "name": "Math", "grade": "1,3"}]}
        previous_json = json.dumps(prev_data, indent=2, sort_keys=True, ensure_ascii=False)
        table = FakeTable(initial_report=previous_json)
        sns = MagicMock()

        with patch.dict(os.environ, {"SNS_TOPIC_ARN": "arn:aws:sns:eu-central-1:123456789012:alerts"}, clear=True):
            result = index.lambda_handler(dynamodb_table=table, sns_client=sns, scraper_fn=lambda: curr_data)

        self.assertEqual(result, "diff_detected")
        sns.publish.assert_called_once()
        message = sns.publish.call_args.kwargs["Message"]
        self.assertIn("modules[T100 (Math)].grade", message)
        self.assertIn('"1,7" → "1,3"', message)
        self.assertIn("Rohdiff:", message)
        self.assertEqual(len(table.put_calls), 1)

    def test_oversized_raw_diff_is_truncated_under_sns_limit(self):
        prev_data = {"modules": [{"id": "T100", "name": "Big", "note": "a" * 300_000}]}
        curr_data = {"modules": [{"id": "T100", "name": "Big", "note": "b" * 300_000}]}
        previous_json = json.dumps(prev_data, indent=2, sort_keys=True, ensure_ascii=False)
        table = FakeTable(initial_report=previous_json)
        sns = MagicMock()

        with patch.dict(os.environ, {"SNS_TOPIC_ARN": "arn:aws:sns:eu-central-1:123456789012:alerts"}, clear=True):
            result = index.lambda_handler(dynamodb_table=table, sns_client=sns, scraper_fn=lambda: curr_data)

        self.assertEqual(result, "diff_detected")
        message = sns.publish.call_args.kwargs["Message"]
        self.assertLessEqual(len(message.encode("utf-8")), index._SNS_MAX_BYTES)
        self.assertIn("gekürzt", message)

    def test_resolve_credentials_from_ssm(self):
        ssm = MagicMock()
        ssm.get_parameter.side_effect = [
            {"Parameter": {"Value": "ssm-user"}},
            {"Parameter": {"Value": "ssm-pass"}},
        ]
        env = {
            "SCRAPER_USERNAME_SSM_PARAM": "/json-change-monitor/dualis_username",
            "SCRAPER_PASSWORD_SSM_PARAM": "/json-change-monitor/dualis_password",
        }
        with patch.dict(os.environ, env, clear=True):
            username, password = index._resolve_credentials(ssm_client=ssm)

        self.assertEqual((username, password), ("ssm-user", "ssm-pass"))
        self.assertEqual(ssm.get_parameter.call_count, 2)
        ssm.get_parameter.assert_any_call(Name="/json-change-monitor/dualis_username", WithDecryption=True)
        ssm.get_parameter.assert_any_call(Name="/json-change-monitor/dualis_password", WithDecryption=True)


if __name__ == "__main__":
    unittest.main()

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from index import build_readable_change_summary


class ChangeSummaryTests(unittest.TestCase):
    def test_ignores_missing_vs_empty_string(self):
        previous_json = json.dumps({"status": ""}, ensure_ascii=False)
        current_json = json.dumps({}, ensure_ascii=False)
        summary = build_readable_change_summary(previous_json, current_json)
        self.assertEqual(summary, "")

    def test_reports_real_value_change_with_module_id_and_name(self):
        previous_json = json.dumps(
            {"modules": [{"id": "T1000", "name": "Mathematik I", "grade": "1,7"}]},
            ensure_ascii=False,
        )
        current_json = json.dumps(
            {"modules": [{"id": "T1000", "name": "Mathematik I", "grade": "1,3"}]},
            ensure_ascii=False,
        )
        summary = build_readable_change_summary(previous_json, current_json)
        self.assertIn("modules[T1000 (Mathematik I)].grade", summary)
        self.assertIn('"1,7" → "1,3"', summary)

    def test_reports_grade_deletion_scenario(self):
        previous_json = json.dumps(
            {
                "modules": [
                    {
                        "category": "2024 T-INF Kernmodule",
                        "credits": "5,0",
                        "date": "",
                        "grade": "1,7",
                        "id": "T4INF1002",
                        "name": "Theoretische Informatik I",
                        "partial_results": [
                            {
                                "attempt": "Versuch 1",
                                "date": "16.06.2025",
                                "exam": "Klausur (100%)",
                                "grade": "1,7",
                                "semester": "SoSe 2025",
                                "unit": "Modulabschlussleistungen",
                            }
                        ],
                        "status": "Bestanden",
                    }
                ]
            },
            ensure_ascii=False,
        )
        current_json = json.dumps(
            {
                "modules": [
                    {
                        "category": "2024 T-INF Kernmodule",
                        "credits": "",
                        "date": "",
                        "grade": "",
                        "id": "T4INF1002",
                        "name": "Theoretische Informatik I",
                        "partial_results": [],
                        "status": "Offen",
                    }
                ]
            },
            ensure_ascii=False,
        )

        summary = build_readable_change_summary(previous_json, current_json)
        self.assertIn('modules[T4INF1002 (Theoretische Informatik I)].grade: "1,7" → ""', summary)
        self.assertIn('modules[T4INF1002 (Theoretische Informatik I)].status: "Bestanden" → "Offen"', summary)

    def test_inserting_module_at_start_does_not_cascade_diffs(self):
        previous_json = json.dumps(
            {
                "modules": [
                    {"id": "T1001", "name": "Algorithmen", "grade": "1,3", "status": "Bestanden"},
                    {"id": "T1002", "name": "Datenbanken", "grade": "2,0", "status": "Bestanden"},
                ]
            },
            ensure_ascii=False,
        )
        current_json = json.dumps(
            {
                "modules": [
                    {"id": "T1000", "name": "Einführung", "grade": "", "status": "Offen"},
                    {"id": "T1001", "name": "Algorithmen", "grade": "1,3", "status": "Bestanden"},
                    {"id": "T1002", "name": "Datenbanken", "grade": "2,0", "status": "Bestanden"},
                ]
            },
            ensure_ascii=False,
        )
        summary = build_readable_change_summary(previous_json, current_json)
        self.assertIn("modules[T1000 (Einführung)]", summary)
        self.assertNotIn("T1001", summary)
        self.assertNotIn("T1002", summary)

    def test_partial_results_matched_by_identity(self):
        previous_json = json.dumps(
            {
                "modules": [
                    {
                        "id": "T1001",
                        "name": "Software Engineering",
                        "partial_results": [
                            {
                                "attempt": "Versuch 1",
                                "unit": "Praxis",
                                "exam": "Projektarbeit (50%)",
                                "semester": "SoSe 2025",
                                "date": "10.07.2025",
                                "grade": "1,3",
                            }
                        ],
                    }
                ]
            },
            ensure_ascii=False,
        )
        current_json = json.dumps(
            {
                "modules": [
                    {
                        "id": "T1001",
                        "name": "Software Engineering",
                        "partial_results": [
                            {
                                "attempt": "Versuch 1",
                                "unit": "Theorie",
                                "exam": "Klausur (50%)",
                                "semester": "SoSe 2025",
                                "date": "20.07.2025",
                                "grade": "2,0",
                            },
                            {
                                "attempt": "Versuch 1",
                                "unit": "Praxis",
                                "exam": "Projektarbeit (50%)",
                                "semester": "SoSe 2025",
                                "date": "10.07.2025",
                                "grade": "1,3",
                            },
                        ],
                    }
                ]
            },
            ensure_ascii=False,
        )
        summary = build_readable_change_summary(previous_json, current_json)
        self.assertIn("partial_results[Klausur (50%)]", summary)
        self.assertNotIn("Projektarbeit (50%)", summary)

    def test_prioritizes_important_changes_and_truncates(self):
        prev_modules = [
            {"id": f"M{i:03d}", "name": f"Module {i}", "date": "01.01.2025", "grade": ""}
            for i in range(5)
        ]
        curr_modules = [
            {
                "id": f"M{i:03d}",
                "name": f"Module {i}",
                "date": "02.01.2025",
                "grade": "1,0" if i == 4 else "",
            }
            for i in range(5)
        ]
        previous_json = json.dumps({"gpa": {"gesamt": "2,0"}, "modules": prev_modules}, ensure_ascii=False)
        current_json = json.dumps({"gpa": {"gesamt": "1,8"}, "modules": curr_modules}, ensure_ascii=False)

        summary = build_readable_change_summary(previous_json, current_json, max_lines=2)
        lines = summary.splitlines()
        # Header + 2 prioritized lines + truncation line
        self.assertEqual(len(lines), 4)
        self.assertIn("gpa.gesamt", lines[1])
        self.assertIn("modules[M004 (Module 4)].grade", lines[2])
        self.assertIn("5 weitere Änderung(en)", lines[3])


if __name__ == "__main__":
    unittest.main()

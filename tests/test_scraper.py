import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

import scraper

OVERVIEW_HTML = """
<html>
<body>
  <table>
    <tr><th class="tbsubhead">GPA Gesamt</th><th class="tbsubhead">1,6</th></tr>
    <tr><th class="tbsubhead">GPA Hauptfach</th><th class="tbsubhead">1,5</th></tr>
    <tr><td>2024 T-INF Kernmodule</td><td></td><td></td><td></td><td></td><td></td></tr>
    <tr>
      <td>T4INF1001</td>
      <td><a onclick="dl_popUp('/scripts/mgrqispi.dll?PRGNAME=RESULTDETAILS&amp;id=1')">Algorithmen</a></td>
      <td>SoSe 2025</td>
      <td>5,0</td>
      <td>1,3</td>
      <td><img alt="Bestanden" src="ok.gif" /></td>
    </tr>
    <tr>
      <td>T4INF1001</td>
      <td><a onclick="dl_popUp('/scripts/mgrqispi.dll?PRGNAME=RESULTDETAILS&amp;id=2')">Algorithmen (Wh.)</a></td>
      <td>WiSe 2025</td>
      <td>5,0</td>
      <td></td>
      <td>Offen</td>
    </tr>
  </table>
  <p>Erforderliche Credits: 210,0</p>
</body>
</html>
"""

DETAILS_HTML = """
<html>
<body>
  <table class="tb">
    <tr><td class="level01">Versuch  1</td></tr>
    <tr><td class="level02">Modulabschlussleistungen</td></tr>
    <tr>
      <td class="tbdata">SoSe 2025</td>
      <td class="tbdata">Klausur (100%)</td>
      <td class="tbdata">15.07.2025</td>
      <td class="tbdata">1,3</td>
      <td class="tbdata"><img title="Bestanden" src="ok.gif" /></td>
    </tr>
    <tr><td class="level02">Gesamt</td></tr>
    <tr><td class="level01">Versuch 2</td></tr>
    <tr><td class="level02">Wiederholungsprüfung</td></tr>
    <tr>
      <td class="tbdata">WiSe 2025</td>
      <td class="tbdata">Mündliche Prüfung</td>
      <td class="tbdata"></td>
      <td class="tbdata"></td>
      <td class="tbdata">Offen</td>
    </tr>
  </table>
</body>
</html>
"""


class ScraperTests(unittest.TestCase):
    def test_parse_result_details_handles_attempts_units_and_statuses(self):
        results = scraper.parse_result_details(DETAILS_HTML)
        self.assertEqual(len(results), 2)
        self.assertEqual(
            results[0],
            {
                "attempt": "Versuch 1",
                "unit": "Modulabschlussleistungen",
                "exam": "Klausur (100%)",
                "semester": "SoSe 2025",
                "date": "15.07.2025",
                "grade": "1,3",
                "status": "Bestanden",
            },
        )
        self.assertEqual(results[1]["attempt"], "Versuch 2")
        self.assertEqual(results[1]["unit"], "Wiederholungsprüfung")
        self.assertEqual(results[1]["status"], "Offen")

    def test_parse_result_details_detects_expired_session(self):
        with self.assertRaises(RuntimeError):
            scraper.parse_result_details("<html><form action='LOGINCHECK'></form></html>")

    def test_parse_grades_overview_preserves_duplicate_mod_ids(self):
        modules, detail_links, gpa, credits_info = scraper.parse_grades_overview(OVERVIEW_HTML)
        self.assertEqual(len(modules), 2)
        self.assertEqual(modules[0]["category"], "2024 T-INF Kernmodule")
        self.assertEqual(modules[0]["status"], "Bestanden")
        self.assertEqual(modules[1]["status"], "Offen")
        self.assertEqual(len(detail_links), 2)
        self.assertEqual(detail_links[0][0], 0)
        self.assertEqual(detail_links[1][0], 1)
        self.assertIn("id=1", detail_links[0][1])
        self.assertIn("id=2", detail_links[1][1])
        self.assertEqual(gpa, {"gesamt": "1,6", "hauptfach": "1,5"})
        self.assertEqual(credits_info, {"required": "210,0"})

    def test_parse_grades_overview_raises_when_empty(self):
        with self.assertRaises(RuntimeError):
            scraper.parse_grades_overview("<html><body>Wartungsarbeiten</body></html>")

    def test_scrape_grades_ignores_os_user_env_var(self):
        env = {"USER": "some-os-user", "PASS": "some-legacy-pass"}
        with patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError):
            scraper.scrape_grades()

    def test_scrape_grades_raises_on_failed_login(self):
        mock_session = MagicMock()
        mock_session.__enter__.return_value = mock_session
        login_resp = MagicMock(status_code=200, headers={})
        login_resp.raise_for_status.return_value = None
        mock_session.post.return_value = login_resp

        with (
            patch.object(scraper, "_build_session", return_value=mock_session),
            self.assertRaisesRegex(RuntimeError, "Login failed"),
        ):
            scraper.scrape_grades(username="s123", password="wrong")

    def test_scrape_grades_raises_on_http_error(self):
        mock_session = MagicMock()
        mock_session.__enter__.return_value = mock_session
        login_resp = MagicMock(status_code=500, headers={})
        login_resp.raise_for_status.side_effect = scraper.requests.HTTPError("500 Server Error")
        mock_session.post.return_value = login_resp

        with (
            patch.object(scraper, "_build_session", return_value=mock_session),
            self.assertRaises(scraper.requests.HTTPError),
        ):
            scraper.scrape_grades(username="s123", password="secret")

    def test_scrape_grades_fails_fast_when_detail_fetch_fails(self):
        main_session = MagicMock()
        main_session.__enter__.return_value = main_session
        main_session.cookies = []

        login_resp = MagicMock(status_code=200, headers={"REFRESH": "0; URL=x?ARGUMENTS=SESSION123,foo"})
        login_resp.raise_for_status.return_value = None
        mls_resp = MagicMock(status_code=200)
        mls_resp.raise_for_status.return_value = None
        grades_resp = MagicMock(status_code=200, text=OVERVIEW_HTML)
        grades_resp.raise_for_status.return_value = None

        main_session.post.return_value = login_resp
        main_session.get.side_effect = [mls_resp, grades_resp]

        detail_session = MagicMock()
        detail_session.__enter__.return_value = detail_session
        detail_session.get.side_effect = scraper.requests.Timeout("read timed out")

        with (
            patch.object(scraper, "_build_session", side_effect=[main_session, detail_session, detail_session]),
            self.assertRaisesRegex(RuntimeError, "Failed to fetch result details for module T4INF1001"),
        ):
            scraper.scrape_grades(username="s123", password="secret")


if __name__ == "__main__":
    unittest.main()

import copy
import json
import logging
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from http.cookiejar import CookieJar

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    from dotenv import load_dotenv

    load_dotenv(override=True)
except ImportError:
    pass

logger = logging.getLogger(__name__)

BASE_URL = "https://dualis.dhbw.de/scripts/mgrqispi.dll"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36 Edg/154.0.0.0"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
    ),
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8,en-US;q=0.7",
    "Origin": "https://dualis.dhbw.de",
    "Referer": "https://dualis.dhbw.de/",
}

# Network timeouts: (connect timeout, read timeout)
REQUEST_TIMEOUT = (5, 15)
MAX_WORKERS = 4


def _build_session(cookies: CookieJar | None = None) -> requests.Session:
    """Create a requests.Session with retries on transient GET failures."""
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)

    if cookies is not None:
        for cookie in cookies:
            session.cookies.set_cookie(copy.copy(cookie))

    return session


def parse_result_details(html: str) -> list[dict]:
    """Extrahiert Teilleistungen/Prüfungsergebnisse aus der RESULTDETAILS-Popup-Seite."""
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table", class_="tb")
    if not table:
        if "LOGINCHECK" in html:
            raise RuntimeError("Session expired while fetching result details.")
        return []

    partial_results = []
    current_attempt = ""
    current_unit = ""

    for tr in table.find_all("tr"):
        # Versuch-Ebene (z.B. Versuch 1, Versuch 2)
        td_lvl1 = tr.find("td", class_="level01")
        if td_lvl1 and "Versuch" in td_lvl1.get_text():
            current_attempt = " ".join(td_lvl1.get_text().split())
            continue

        # Untereinheit oder Modulabschlussleistung (level02)
        td_lvl2 = tr.find("td", class_="level02")
        if td_lvl2:
            txt = " ".join(td_lvl2.get_text().split())
            if "Gesamt" not in txt and txt:
                current_unit = txt
            continue

        # Datenzeile mit Teilleistung
        tbdata_tds = tr.find_all("td", class_="tbdata")
        if len(tbdata_tds) >= 4:
            semester = tbdata_tds[0].get_text(strip=True)
            exam_name = tbdata_tds[1].get_text(strip=True)
            date = tbdata_tds[2].get_text(strip=True)
            grade = tbdata_tds[3].get_text(strip=True)

            status = ""
            for extra_td in tbdata_tds[4:]:
                img = extra_td.find("img")
                if img:
                    status = img.get("alt") or img.get("title") or ""
                    if status:
                        break
                elif extra_td.get_text(strip=True):
                    status = extra_td.get_text(strip=True)
                    break

            if exam_name or grade:
                entry = {
                    "attempt": current_attempt,
                    "unit": current_unit,
                    "exam": exam_name,
                    "semester": semester,
                    "date": date,
                    "grade": grade,
                }
                if status:
                    entry["status"] = status
                partial_results.append(entry)

    return partial_results


def parse_grades_overview(html: str) -> tuple[list[dict], list[tuple[int, str]], dict, dict]:
    """Extrahiert Module, Detail-Links, GPA und erforderliche Credits aus STUDENT_RESULT."""
    soup = BeautifulSoup(html, "html.parser")

    modules = []
    detail_links: list[tuple[int, str]] = []
    current_category = ""

    for row in soup.find_all("tr"):
        tds = row.find_all("td")
        cells = [td.get_text(strip=True) for td in tds]
        if not cells:
            continue

        # Kategorie-Überschrift
        if cells[0] and all(c == "" for c in cells[1:]):
            current_category = cells[0]
        # Modulzeile
        elif len(cells) >= 5 and re.match(r"^[A-Z0-9_-]{3,}$", cells[0]):
            mod_id = cells[0]
            td_name = tds[1]
            mod_index = len(modules)

            # Popup-URL für Teilleistungen suchen
            link = td_name.find("a")
            if link:
                onclick = link.get("onclick", "")
                match = re.search(r"dl_popUp\('([^']+)'", onclick)
                if match:
                    detail_links.append((mod_index, "https://dualis.dhbw.de" + match.group(1)))

            # Status auslesen: bevorzugt img alt/title (z.B. 'Bestanden', 'Offen'), sonst Text
            status = ""
            if len(tds) > 5:
                status_img = tds[5].find("img")
                if status_img:
                    status = status_img.get("alt") or status_img.get("title") or ""
                if not status:
                    status = tds[5].get_text(strip=True)

            if not status:
                for td in tds[4:]:
                    img = td.find("img")
                    if img:
                        status = img.get("alt") or img.get("title") or ""
                        if status:
                            break

            modules.append({
                "id": mod_id,
                "name": cells[1],
                "category": current_category,
                "date": cells[2] if len(cells) > 2 else "",
                "credits": cells[3] if len(cells) > 3 else "",
                "grade": cells[4] if len(cells) > 4 else "",
                "status": status,
                "partial_results": [],
            })

    if not modules:
        raise RuntimeError(
            "No modules found on STUDENT_RESULT page. Dualis may be under maintenance or the session expired."
        )

    # GPA auslesen
    gpa = {}
    for th in soup.find_all("th", class_="tbsubhead"):
        text = th.get_text(strip=True)
        if "GPA" in text:
            next_th = th.find_next_sibling("th")
            if next_th:
                key = "gesamt" if "Gesamt" in text else "hauptfach"
                gpa[key] = next_th.get_text(strip=True)

    # Credits auslesen
    credits_info = {}
    page_text = soup.get_text()
    req_match = re.search(r"Erforderliche Credits[^\d]+([\d,]+)", page_text)
    if req_match:
        credits_info["required"] = req_match.group(1)

    return modules, detail_links, gpa, credits_info


def scrape_grades(username: str | None = None, password: str | None = None) -> dict:
    username = username if username is not None else os.environ.get("SCRAPER_USERNAME")
    password = password if password is not None else os.environ.get("SCRAPER_PASSWORD")

    if not username or not password:
        raise ValueError("SCRAPER_USERNAME and SCRAPER_PASSWORD environment variables must be set.")

    payload = {
        "usrname": username,
        "pass": password,
        "APPNAME": "CampusNet",
        "PRGNAME": "LOGINCHECK",
        "ARGUMENTS": "clino,usrname,pass,menuno,menu_type,browser,platform",
        "clino": "000000000000001",
        "menuno": "000324",
        "menu_type": "classic",
        "browser": "",
        "platform": "",
    }

    with _build_session() as session:
        # 1. Login
        login_response = session.post(
            BASE_URL,
            headers=HEADERS,
            data=payload,
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )
        login_response.raise_for_status()

        refresh_header = login_response.headers.get("REFRESH") or login_response.headers.get("refresh", "")
        match = re.search(r"ARGUMENTS=([^,]+)", refresh_header)
        if not match:
            raise RuntimeError(f"Login failed (HTTP {login_response.status_code}). Check your credentials.")

        session_arg = match.group(1)

        # 2. MLSSTART
        mls_url = f"{BASE_URL}?APPNAME=CampusNet&PRGNAME=MLSSTART&ARGUMENTS={session_arg},-N000019,"
        mls_response = session.get(mls_url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        mls_response.raise_for_status()

        # 3. STUDENT_RESULT (Leistungsübersicht)
        grades_url = (
            f"{BASE_URL}?APPNAME=CampusNet&PRGNAME=STUDENT_RESULT"
            f"&ARGUMENTS={session_arg},-N000310,-N0,-N000000000000000,-N000000000000000,-N000000000000000,-N0,-N000000000000000"
        )
        grades_response = session.get(grades_url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        grades_response.raise_for_status()
        grades_response.encoding = "utf-8"

        # 4. Parse Module und Detail-Links
        modules, detail_links, gpa, credits_info = parse_grades_overview(grades_response.text)
        session_cookies = [copy.copy(cookie) for cookie in session.cookies]

    logger.info("Parsed %d modules and %d detail links.", len(modules), len(detail_links))

    # 5. Teilleistungen parallel abrufen (eigene Session pro Thread, keine stillen Fehler)
    def fetch_detail(item: tuple[int, str]) -> tuple[int, list[dict]]:
        mod_index, url = item
        mod_id = modules[mod_index]["id"]
        try:
            with _build_session(cookies=session_cookies) as detail_session:
                res = detail_session.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
                res.raise_for_status()
                res.encoding = "utf-8"
                return mod_index, parse_result_details(res.text)
        except Exception as exc:
            raise RuntimeError(f"Failed to fetch result details for module {mod_id}: {exc}") from exc

    if detail_links:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            for mod_index, partial_results in executor.map(fetch_detail, detail_links):
                modules[mod_index]["partial_results"] = partial_results

    return {
        "credits": credits_info,
        "gpa": gpa,
        "modules": modules,
    }


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    try:
        data = scrape_grades()
        print(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False))
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"error": str(e)}, indent=2), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

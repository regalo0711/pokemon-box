"""Small Sheets REST adapter. No writes occur until update_values is called."""
import json
import re
import urllib.error
import urllib.parse
import urllib.request


class SheetsClient:
    def __init__(self, spreadsheet_id: str, access_token: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet_id):
            raise ValueError("spreadsheet_id must be an ID, not a URL")
        if not access_token:
            raise ValueError("access_token is required")
        self.spreadsheet_id = spreadsheet_id
        self.access_token = access_token

    def update_values(self, range_a1: str, values: list[list[object]]) -> dict:
        if not values or not all(isinstance(row, list) for row in values):
            raise ValueError("non-empty rows are required")
        encoded_range = urllib.parse.quote(range_a1, safe="")
        url = (f"https://sheets.googleapis.com/v4/spreadsheets/"
               f"{self.spreadsheet_id}/values/{encoded_range}?valueInputOption=RAW")
        request = urllib.request.Request(
            url, data=json.dumps({"values": values}).encode("utf-8"), method="PUT",
            headers={"Authorization": f"Bearer {self.access_token}",
                     "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Sheets API HTTP {error.code}: {detail}") from error


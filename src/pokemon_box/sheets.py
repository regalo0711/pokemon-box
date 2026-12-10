"""Small Sheets REST adapter. All writes are explicit."""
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

    def _request(self, path: str, *, method: str = "GET", payload: dict | None = None) -> dict:
        url = f"https://sheets.googleapis.com/v4/spreadsheets/{self.spreadsheet_id}{path}"
        request = urllib.request.Request(
            url, method=method,
            data=json.dumps(payload).encode("utf-8") if payload is not None else None,
            headers={"Authorization": f"Bearer {self.access_token}",
                     "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Sheets API HTTP {error.code}: {detail}") from error

    def metadata(self) -> dict:
        return self._request("?fields=spreadsheetId,properties(title),sheets(properties)")

    def get_values(self, range_a1: str) -> list[list[object]]:
        encoded = urllib.parse.quote(range_a1, safe="")
        result = self._request(f"/values/{encoded}?valueRenderOption=UNFORMATTED_VALUE")
        return result.get("values", [])

    def batch_update_values(self, data: list[dict]) -> dict:
        if not data:
            raise ValueError("non-empty update data is required")
        return self._request("/values:batchUpdate", method="POST", payload={
            "valueInputOption": "RAW", "data": data,
        })

    def resize_columns(self, sheet_id: int, column_count: int) -> dict:
        return self._request(":batchUpdate", method="POST", payload={
            "requests": [{"updateSheetProperties": {
                "properties": {"sheetId": sheet_id, "gridProperties": {
                    "columnCount": column_count}},
                "fields": "gridProperties.columnCount",
            }}],
        })

    def format_number_columns(self, sheet_id: int, columns: list[int],
                              row_count: int) -> dict:
        """Keep numeric display after whole-row value updates and reordering."""
        if not columns or row_count < 2:
            raise ValueError("price columns and data rows are required")
        return self._request(":batchUpdate", method="POST", payload={
            "requests": [{"repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": 1,
                          "endRowIndex": row_count,
                          "startColumnIndex": column,
                          "endColumnIndex": column + 1},
                "cell": {"userEnteredFormat": {"numberFormat": {
                    "type": "NUMBER", "pattern": "#,##0"}}},
                "fields": "userEnteredFormat.numberFormat",
            }} for column in columns],
        })

    def batch_update(self, requests: list[dict]) -> dict:
        """Structural requests (insert columns/rows, hide, formatting)."""
        if not requests:
            raise ValueError("non-empty requests are required")
        return self._request(":batchUpdate", method="POST",
                             payload={"requests": requests})

    def update_values(self, range_a1: str, values: list[list[object]]) -> dict:
        if not values or not all(isinstance(row, list) for row in values):
            raise ValueError("non-empty rows are required")
        encoded_range = urllib.parse.quote(range_a1, safe="")
        return self._request(f"/values/{encoded_range}?valueInputOption=RAW",
                             method="PUT", payload={"values": values})


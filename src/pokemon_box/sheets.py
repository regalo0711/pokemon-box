"""Small Sheets REST adapter. All writes are explicit."""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request


class SheetsClient:
    # Sheets allows 60 read and 60 write requests per minute.  A 429 means the
    # request was not carried out, so it is sent again after a wait that lets
    # the per-minute window pass.  Other errors are raised at once.
    RATE_LIMIT_WAITS = (15, 30, 60)
    sleep = staticmethod(time.sleep)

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
        for wait in (*self.RATE_LIMIT_WAITS, None):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                detail = error.read().decode("utf-8", errors="replace")
                if error.code == 429 and wait is not None:
                    print(f"::notice::Sheets API の毎分上限に達したため {wait}秒待って再送します")
                    self.sleep(wait)
                    continue
                raise RuntimeError(f"Sheets API HTTP {error.code}: {detail}") from error

    def metadata(self) -> dict:
        return self._request("?fields=spreadsheetId,properties(title),sheets(properties)")

    def get_values(self, range_a1: str, render: str = "UNFORMATTED_VALUE") -> list[list[object]]:
        """``render``: UNFORMATTED_VALUE (default) or FORMULA."""
        if render not in ("UNFORMATTED_VALUE", "FORMULA"):
            raise ValueError("unsupported value render option")
        encoded = urllib.parse.quote(range_a1, safe="")
        result = self._request(f"/values/{encoded}?valueRenderOption={render}")
        return result.get("values", [])

    def batch_get_values(self, ranges: list[str],
                         render: str = "UNFORMATTED_VALUE") -> list[list[list[object]]]:
        """Read several ranges in one request (values:batchGet); one value
        list per range, in the order given."""
        if not ranges:
            raise ValueError("non-empty ranges are required")
        if render not in ("UNFORMATTED_VALUE", "FORMULA"):
            raise ValueError("unsupported value render option")
        query = urllib.parse.urlencode([("ranges", r) for r in ranges]
                                       + [("valueRenderOption", render)],
                                       quote_via=urllib.parse.quote, safe="")
        result = self._request(f"/values:batchGet?{query}")
        found = result.get("valueRanges", [])
        if len(found) != len(ranges):
            raise RuntimeError(f"values:batchGet returned {len(found)} of {len(ranges)} ranges")
        return [item.get("values", []) for item in found]

    STRUCTURE_FIELDS = ("properties.title,sheets(properties,conditionalFormats,"
                        "protectedRanges,merges,data(columnMetadata(hiddenByUser,pixelSize),"
                        "rowMetadata(hiddenByUser,pixelSize),rowData.values.dataValidation))")

    def get_structure(self, titles: list[str]) -> dict:
        """Read-only: layout, formats, validation and protection of the tabs."""
        query = [("includeGridData", "true"), ("fields", self.STRUCTURE_FIELDS)]
        query += [("ranges", f"'{title}'") for title in titles]
        return self._request("?" + urllib.parse.urlencode(query))

    def batch_update_values(self, data: list[dict], input_option: str = "RAW") -> dict:
        """RAW for prices/text; USER_ENTERED only to restore backed-up formulas."""
        if not data:
            raise ValueError("non-empty update data is required")
        if input_option not in ("RAW", "USER_ENTERED"):
            raise ValueError("unsupported value input option")
        return self._request("/values:batchUpdate", method="POST", payload={
            "valueInputOption": input_option, "data": data,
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
                              row_count: int, date_columns: tuple[int, ...] = ()) -> dict:
        """Keep numeric and date display after whole-row value updates and
        reordering (only the number format is set; nothing else changes)."""
        if not columns or row_count < 2:
            raise ValueError("price columns and data rows are required")
        formats = [(column, {"type": "NUMBER", "pattern": "#,##0"}) for column in columns]
        formats += [(column, {"type": "DATE", "pattern": "yyyy/mm/dd"}) for column in date_columns]
        return self._request(":batchUpdate", method="POST", payload={
            "requests": [{"repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": 1,
                          "endRowIndex": row_count,
                          "startColumnIndex": column,
                          "endColumnIndex": column + 1},
                "cell": {"userEnteredFormat": {"numberFormat": number_format}},
                "fields": "userEnteredFormat.numberFormat",
            }} for column, number_format in formats],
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

    def append_values(self, range_a1: str, values: list[list[object]],
                      insert: str = "INSERT_ROWS") -> dict:
        """Add rows after the last row of the table.  INSERT_ROWS: new rows
        are inserted (the sheet grows by exactly these rows); OVERWRITE: the
        blank rows right after the table are used (the grid size stays)."""
        if not values or not all(isinstance(row, list) for row in values):
            raise ValueError("non-empty rows are required")
        if insert not in ("INSERT_ROWS", "OVERWRITE"):
            raise ValueError(f"unknown insertDataOption: {insert}")
        encoded_range = urllib.parse.quote(range_a1, safe="")
        return self._request(f"/values/{encoded_range}:append?valueInputOption=RAW"
                             f"&insertDataOption={insert}",
                             method="POST", payload={"values": values})


def get_many(client, ranges: list[str]) -> list[list[list[object]]]:
    """Several ranges in one read request when the client supports
    values:batchGet; simple stand-ins are read range by range."""
    batch = getattr(client, "batch_get_values", None)
    if batch is not None:
        return batch(list(ranges))
    return [client.get_values(r) for r in ranges]

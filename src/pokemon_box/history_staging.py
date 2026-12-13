"""Hand history rows made on a local machine to the import job without the
public repository: a one-column "staging" file in the operator's Google Drive.

The repository is public and the runner has no other private channel, but its
Sheets token can read any spreadsheet shared with the service account.  So:

1. ``encode`` (local): history/ folders (``local-…`` runs only) → a CSV with
   one cell per line, ``PBH1:<base64url(JSON)>``.  The cells are opaque text,
   so converting the CSV to a Google spreadsheet cannot turn a price, a time
   or an ID into a number or a date.  The first line is a manifest with the
   row counts and a SHA-256 of all row lines.
2. The operator uploads it to Drive as a spreadsheet (access 制限付き) and
   shares it with the service account (閲覧者).
3. The job reads column A (``read``), checks the manifest, and the rows go
   through history_bulk like an artifact: only missing keys are written, the
   same store fetch under another run ID is skipped, everything is read back.

Nothing here prints row contents (job logs of a public repo are public).
"""
import argparse
import base64
import csv
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from . import history

ROW, MANIFEST = "PBH1:", "PBH1M:"
VERSION = 1


class StagingError(ValueError):
    """The staging file is incomplete, altered or not for this purpose."""


def _pack(obj) -> str:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _unpack(text: str):
    return json.loads(base64.urlsafe_b64decode(text.encode("ascii")).decode("utf-8"))


def encode(folders: list[Path]) -> list[str]:
    """Lines of the staging CSV (manifest first) for these history/ folders."""
    lines, obs_count, run_count = [], 0, 0
    for folder in folders:
        observations, runs = history.load_csv(folder)
        for row in observations + runs:
            if not str(row["run_id"]).startswith("local-"):
                raise StagingError(f"{folder}: 実行ID {row['run_id']} はローカル取得ではありません")
        for kind, columns, rows in (("o", history.OBS_COLUMNS, observations),
                                    ("r", history.RUN_COLUMNS, runs)):
            for row in rows:
                lines.append(ROW + _pack({"t": kind, "v": [row.get(k, "") for k, _ in columns]}))
        obs_count += len(observations)
        run_count += len(runs)
    digest = hashlib.sha256("\n".join(lines).encode("ascii")).hexdigest()
    manifest = MANIFEST + _pack({"version": VERSION, "observations": obs_count,
                                 "store_runs": run_count, "sha256": digest})
    return [manifest] + lines


def decode(cells: list[str]) -> tuple[list[dict], list[dict]]:
    """Rows from column A as read back; raises StagingError on any doubt."""
    cells = [str(c).strip() for c in cells if str(c).strip()]
    if not cells or not cells[0].startswith(MANIFEST):
        raise StagingError("1行目に管理行（PBH1M:）がありません")
    try:
        manifest = _unpack(cells[0][len(MANIFEST):])
    except ValueError as exc:
        raise StagingError(f"管理行を読めません：{exc}") from exc
    lines = cells[1:]
    if manifest.get("version") != VERSION:
        raise StagingError(f"形式の版が違います：{manifest.get('version')}")
    if hashlib.sha256("\n".join(lines).encode("ascii", "replace")).hexdigest() != manifest.get("sha256"):
        raise StagingError(f"内容が作成時と一致しません（行数 {len(lines)}、"
                           f"予定 {manifest.get('observations', 0) + manifest.get('store_runs', 0)}）")
    observations, runs = [], []
    for line in lines:
        if not line.startswith(ROW):
            raise StagingError("PBH1: で始まらない行があります")
        item = _unpack(line[len(ROW):])
        columns, out = ((history.OBS_COLUMNS, observations) if item["t"] == "o"
                        else (history.RUN_COLUMNS, runs))
        if len(item["v"]) != len(columns):
            raise StagingError("列数が履歴の列と違う行があります")
        out.append(dict(zip([k for k, _ in columns], item["v"])))
    if (len(observations), len(runs)) != (manifest.get("observations"), manifest.get("store_runs")):
        raise StagingError("観測・実行記録の行数が管理行と違います")
    for row in observations + runs:
        if not str(row["run_id"]).startswith("local-"):
            raise StagingError(f"ローカル取得以外の実行ID {row['run_id']} があります")
    return observations, runs


def read(client) -> tuple[list[dict], list[dict]]:
    """Column A of the first sheet of the staging spreadsheet (2 reads)."""
    sheets = client.metadata().get("sheets") or []
    if not sheets:
        raise StagingError("シートがありません")
    title = sheets[0]["properties"]["title"]
    values = client.get_values(f"'{title}'!A1:A")
    return decode([row[0] if row else "" for row in values])


def by_run(observations: list[dict], runs: list[dict]) -> list[tuple[list[dict], list[dict]]]:
    """Rows grouped per (実行ID, 試行番号), in first-seen order."""
    groups: dict[tuple, tuple[list, list]] = defaultdict(lambda: ([], []))
    for row in observations:
        groups[(str(row["run_id"]), str(row["run_attempt"]))][0].append(row)
    for row in runs:
        groups[(str(row["run_id"]), str(row["run_attempt"]))][1].append(row)
    return list(groups.values())


def main() -> int:
    parser = argparse.ArgumentParser(description="Write the staging CSV of local history rows")
    parser.add_argument("folders", type=Path, nargs="+", help="history/ folders of local- runs")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    lines = encode(args.folders)
    with args.out.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        for line in lines:
            writer.writerow([line])
    manifest = _unpack(lines[0][len(MANIFEST):])
    print(json.dumps({"file": str(args.out), "lines": len(lines), **manifest}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

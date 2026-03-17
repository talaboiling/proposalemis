"""
google_sheets.py – thin wrapper around the Sheets API.

Sheets layout
─────────────
Sheet "Proposals"  – one row per submission
Sheet "Scores"     – one row per expert score
Sheet "Summary"    – final commission outcomes
"""

import logging
import os
from datetime import datetime
from typing import Optional

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

# ── Column headers ────────────────────────────────────────────────────────────
PROPOSALS_HEADERS = [
    "ID", "Дата подачи", "Telegram ID", "Username",
    "ФИО", "Должность", "Название предложения",
    "Риски", "Результаты", "Сроки", "Расходы",
    "Статус", "Комментарий ревьюера",
]

SCORES_HEADERS = [
    "Proposal ID", "Эксперт ID", "Эксперт username",
    "Актуальность", "Реализуемость", "Экономический эффект",
    "Инновационность", "Риски", "Качество описания",
    "Средний балл", "Дата оценки",
]

SUMMARY_HEADERS = [
    "Proposal ID", "Название предложения", "ФИО",
    "Кол-во экспертов", "Средний балл", "Решение", "Дата итога",
]

SHEET_NAMES = {
    "proposals": "Proposals",
    "scores": "Scores",
    "summary": "Summary",
}

# Status constants (used across the bot)
STATUS_NEW = "Новая"
STATUS_REVIEW = "На проверке"
STATUS_EXPERTISE = "На экспертизе"
STATUS_APPROVED = "Одобрено"
STATUS_REJECTED = "Отклонено"
STATUS_PENDING = "Ожидает итога"


class SheetsClient:
    def __init__(self, credentials_file: str, spreadsheet_id: str):
        self.spreadsheet_id = spreadsheet_id
        creds = Credentials.from_service_account_file(credentials_file, scopes=SCOPES)
        self.service = build("sheets", "v4", credentials=creds)
        self.sheets = self.service.spreadsheets()

    # ── Internal helpers ─────────────────────────────────────────────────────

    def _get_sheet_ids(self) -> dict[str, int]:
        meta = self.sheets.get(spreadsheetId=self.spreadsheet_id).execute()
        return {s["properties"]["title"]: s["properties"]["sheetId"]
                for s in meta.get("sheets", [])}

    def _ensure_sheet(self, name: str, headers: list[str]):
        """Create sheet with headers if it doesn't exist yet."""
        existing = self._get_sheet_ids()
        if name not in existing:
            body = {"requests": [{"addSheet": {"properties": {"title": name}}}]}
            self.sheets.batchUpdate(spreadsheetId=self.spreadsheet_id, body=body).execute()
            logger.info(f"Created sheet: {name}")
        # Write headers to row 1 (idempotent – overwrite is fine)
        self._write_row(name, 1, headers)

    def _write_row(self, sheet: str, row: int, values: list):
        range_ = f"{sheet}!A{row}"
        body = {"values": [values]}
        self.sheets.values().update(
            spreadsheetId=self.spreadsheet_id,
            range=range_,
            valueInputOption="USER_ENTERED",
            body=body,
        ).execute()

    def _append_row(self, sheet: str, values: list):
        range_ = f"{sheet}!A1"
        body = {"values": [values]}
        self.sheets.values().append(
            spreadsheetId=self.spreadsheet_id,
            range=range_,
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body=body,
        ).execute()

    def _read_all(self, sheet: str) -> list[list]:
        try:
            result = self.sheets.values().get(
                spreadsheetId=self.spreadsheet_id, range=sheet
            ).execute()
            return result.get("values", [])
        except HttpError:
            return []

    def _find_row_by_id(self, sheet: str, proposal_id: str) -> Optional[int]:
        """Return 1-based row index of the row whose first column == proposal_id."""
        rows = self._read_all(sheet)
        for i, row in enumerate(rows):
            if row and str(row[0]) == str(proposal_id):
                return i + 1
        return None

    def _update_cell(self, sheet: str, row: int, col: int, value):
        """col is 1-based."""
        col_letter = chr(ord("A") + col - 1)
        range_ = f"{sheet}!{col_letter}{row}"
        body = {"values": [[value]]}
        self.sheets.values().update(
            spreadsheetId=self.spreadsheet_id,
            range=range_,
            valueInputOption="USER_ENTERED",
            body=body,
        ).execute()

    # ── Public API ────────────────────────────────────────────────────────────

    def setup_sheets(self):
        """Ensure all three sheets exist with correct headers."""
        self._ensure_sheet(SHEET_NAMES["proposals"], PROPOSALS_HEADERS)
        self._ensure_sheet(SHEET_NAMES["scores"], SCORES_HEADERS)
        self._ensure_sheet(SHEET_NAMES["summary"], SUMMARY_HEADERS)
        logger.info("All sheets initialised")

    # ── Proposals ─────────────────────────────────────────────────────────────

    def add_proposal(self, proposal: dict) -> str:
        """Append a new proposal row. Returns the generated proposal ID."""
        proposal_id = datetime.now().strftime("%Y%m%d%H%M%S") + str(proposal["user_id"])[-4:]
        row = [
            proposal_id,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            proposal["user_id"],
            proposal.get("username", ""),
            proposal["full_name"],
            proposal["position"],
            proposal["title"],
            proposal["risks"],
            proposal["results"],
            proposal["deadlines"],
            proposal.get("expenses", "—"),
            STATUS_NEW,
            "",
        ]
        self._append_row(SHEET_NAMES["proposals"], row)
        logger.info(f"Proposal added: {proposal_id}")
        return proposal_id

    def get_proposals_by_status(self, status: str) -> list[dict]:
        rows = self._read_all(SHEET_NAMES["proposals"])
        if not rows:
            return []
        headers = rows[0]
        result = []
        for row in rows[1:]:
            padded = row + [""] * (len(headers) - len(row))
            rec = dict(zip(headers, padded))
            if rec.get("Статус") == status:
                result.append(rec)
        return result

    def get_proposal(self, proposal_id: str) -> Optional[dict]:
        rows = self._read_all(SHEET_NAMES["proposals"])
        if not rows:
            return None
        headers = rows[0]
        for row in rows[1:]:
            padded = row + [""] * (len(headers) - len(row))
            rec = dict(zip(headers, padded))
            if str(rec.get("ID")) == str(proposal_id):
                return rec
        return None

    def update_proposal_status(self, proposal_id: str, status: str, comment: str = ""):
        row_num = self._find_row_by_id(SHEET_NAMES["proposals"], proposal_id)
        if row_num is None:
            logger.warning(f"Proposal {proposal_id} not found")
            return
        # Status = col 12 (L), Comment = col 13 (M)  [1-based]
        self._update_cell(SHEET_NAMES["proposals"], row_num, 12, status)
        if comment:
            self._update_cell(SHEET_NAMES["proposals"], row_num, 13, comment)
        logger.info(f"Proposal {proposal_id} → {status}")

    # ── Scores ────────────────────────────────────────────────────────────────

    def has_expert_scored(self, proposal_id: str, expert_id: int) -> bool:
        rows = self._read_all(SHEET_NAMES["scores"])
        for row in rows[1:]:
            if len(row) >= 2 and str(row[0]) == str(proposal_id) and str(row[1]) == str(expert_id):
                return True
        return False

    def add_score(self, proposal_id: str, expert_id: int, expert_username: str,
                  scores: dict[str, int]):
        """
        scores keys: актуальность, реализуемость, эффект, инновационность,
                     риски, качество
        """
        vals = [
            scores.get("актуальность", 0),
            scores.get("реализуемость", 0),
            scores.get("эффект", 0),
            scores.get("инновационность", 0),
            scores.get("риски", 0),
            scores.get("качество", 0),
        ]
        avg = round(sum(vals) / len(vals), 2)
        row = [
            proposal_id, expert_id, expert_username,
            *vals, avg,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        ]
        self._append_row(SHEET_NAMES["scores"], row)
        logger.info(f"Score added: proposal={proposal_id} expert={expert_id} avg={avg}")
        return avg

    def get_scores_for_proposal(self, proposal_id: str) -> list[dict]:
        rows = self._read_all(SHEET_NAMES["scores"])
        if not rows:
            return []
        headers = rows[0]
        result = []
        for row in rows[1:]:
            padded = row + [""] * (len(headers) - len(row))
            rec = dict(zip(headers, padded))
            if str(rec.get("Proposal ID")) == str(proposal_id):
                result.append(rec)
        return result

    # ── Summary ───────────────────────────────────────────────────────────────

    def add_summary(self, proposal_id: str, title: str, author: str,
                    num_experts: int, avg_score: float, decision: str):
        row = [
            proposal_id, title, author, num_experts, avg_score, decision,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        ]
        self._append_row(SHEET_NAMES["summary"], row)
        logger.info(f"Summary: {proposal_id} → {decision} ({avg_score})")

    # ── Debug ─────────────────────────────────────────────────────────────────

    def debug_info(self) -> str:
        lines = [f"Spreadsheet ID: {self.spreadsheet_id}"]
        for key, name in SHEET_NAMES.items():
            rows = self._read_all(name)
            lines.append(f"  {name}: {max(0, len(rows)-1)} data rows")
        return "\n".join(lines)
import unittest
from unittest.mock import patch

import services.microsoft as ms


class _Resp:
    def __init__(self, payload=None, ok=True, status_code=200):
        self._payload = payload or {}
        self.ok = ok
        self.status_code = status_code
        self.text = ""

    def json(self):
        return self._payload

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError("request failed")


class _FakeSession:
    def __init__(self, header_row, match_index=5):
        self.header_row = header_row
        self.match_index = match_index
        self.patches = {}

    def post(self, url, headers=None, json=None, timeout=None):
        if url.endswith("createSession"):
            return _Resp({"id": "sess-1"})
        if url.endswith("/match"):
            return _Resp({"value": self.match_index})
        return _Resp({})

    def get(self, url, headers=None, timeout=None):
        return _Resp({"values": [self.header_row]})

    def patch(self, url, headers=None, json=None, timeout=None):
        self.patches[url] = json["values"][0][0]
        return _Resp({})


def _pv_header_row():
    row = [""] * 33
    row[19] = "TANGGAL PERBAIKAN"   # T
    row[20] = "LINK DOKUMENTASI"    # U
    row[23] = "METODE PERBAIKAN"    # X
    row[29] = "Team"                # AD
    row[30] = "Panjang_Realisasi"   # AE
    row[31] = "Lebar_Realisasi"     # AF
    row[32] = "Tebal_Realisasi"     # AG
    return row


class ExcelTeamColumnTests(unittest.TestCase):
    def _run(self, sheet_name, team):
        session = _FakeSession(_pv_header_row())
        with patch.object(ms, "get_ms_token", return_value="token"), patch.object(
            ms, "get_retry_session", return_value=session
        ), patch.object(ms, "_resolve_share_drive_item", return_value=("drive", "item")):
            ms.update_excel_row(
                share_url="https://example.sharepoint.com/:x:/s/x",
                sheet_name=sheet_name,
                kode="261126PV009",
                tanggal="=DATE(2026,11,27)",
                link="https://onedrive/photo.jpg",
                metode="CnP",
                panjang="8.6",
                lebar="0.9",
                tebal="0.088",
                team=team,
            )
        return session.patches

    def test_team_written_to_column_ad_for_pv(self):
        patches = self._run("PV", "Mustika Infra Jaya")
        team_patches = {url: val for url, val in patches.items() if val == "Mustika Infra Jaya"}
        self.assertEqual(len(team_patches), 1)
        self.assertIn("'AD5'", next(iter(team_patches)))

    def test_team_skipped_for_non_pv_sheet(self):
        patches = self._run("GR", "Mustika Infra Jaya")
        self.assertNotIn("Mustika Infra Jaya", patches.values())

    def test_empty_team_makes_no_call(self):
        patches = self._run("PV", "")
        self.assertNotIn("", patches.values())


if __name__ == "__main__":
    unittest.main()

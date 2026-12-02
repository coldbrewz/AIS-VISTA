import base64
import datetime
import io
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import openpyxl
from fastapi.testclient import TestClient
from PIL import Image

import main
from config import settings
from services.opname_catalog import PV_ITEMS
from services.opname_web import make_opname_token
from services.opname_xlsx import parse_standard_opname_xlsx
from tests.test_tagihan_generator import _build_synthetic_mc_template_bytes, _build_synthetic_vista_silo_bytes


def _make_sample_pdf_bytes() -> bytes:
    im = Image.new("RGB", (400, 300), "white")
    buf = io.BytesIO()
    im.save(buf, format="PDF")
    return buf.getvalue()


def _make_sample_pv_xlsx_with_dims() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "NOV"
    ws.cell(7, 2, "Wilayah:")
    ws.cell(7, 4, "W1")
    ws.cell(7, 5, "Vendor:")
    ws.cell(7, 6, "MIJ")
    headers = [
        "No.", "Tanggal", "Minggu", "Kode Temuan",
        "STA / KM", "Jalur", "Lajur", "KODE", "Item / Keyword RAB",
        "P", "L", "T", "Jml", "Vol. Vendor", "Vol. Opname", "Satuan",
        "Baik", "Tdk Baik", "Keterangan",
    ]
    for i, h in enumerate(headers):
        ws.cell(10, 2 + i, h)
    ws.cell(11, 2, 1)
    ws.cell(11, 3, datetime.date(2026, 11, 10))
    ws.cell(11, 4, "M1")
    ws.cell(11, 5, "101126PV001")
    ws.cell(11, 6, "KM 45+200")
    ws.cell(11, 7, "A")
    ws.cell(11, 8, "L1")
    ws.cell(11, 10, "Permanen")
    ws.cell(11, 11, 4.0)
    ws.cell(11, 12, 1.0)
    ws.cell(11, 13, 0.05)
    ws.cell(11, 14, 1.0)
    ws.cell(11, 15, 0.2)
    ws.cell(11, 16, 0.2)
    ws.cell(11, 18, 1)
    ws.cell(11, 20, "Awal lapangan")
    ws.cell(12, 2, "TOTAL PEMERIKSAAN")

    ws_boq = wb.create_sheet("DAFTAR_BOQ")
    for idx_b, it in enumerate(PV_ITEMS, start=2):
        ws_boq.cell(idx_b, 1, it.keyword)
        ws_boq.cell(idx_b, 2, it.item_key)
        ws_boq.cell(idx_b, 3, it.uraian)
        ws_boq.cell(idx_b, 4, it.satuan)
    ws_boq.cell(1, 7, "PV")
    ws_boq.cell(2, 7, "W1")
    ws_boq.cell(3, 7, "MIJ")

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class OpnameWebTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_opname_web.db")
        self.orig_db = settings.DB_URL
        self.orig_opname_link = settings.OPNAME_EXCEL_SHARE_LINK
        self.orig_pub_url = settings.PUBLIC_BASE_URL
        self.orig_secret = settings.OPNAME_WEB_SECRET
        self.orig_web_user = settings.OPNAME_WEB_USERNAME
        self.orig_web_pass = settings.OPNAME_WEB_PASSWORD
        settings.DB_URL = self.db_path
        settings.OPNAME_EXCEL_SHARE_LINK = "https://1drv.ms/x/s!TEST_OPNAME_LINK"
        settings.PUBLIC_BASE_URL = "http://ais-vista.duckdns.org:5001"
        settings.OPNAME_WEB_SECRET = "unit-test-secret"
        settings.OPNAME_WEB_USERNAME = "pic"
        settings.OPNAME_WEB_PASSWORD = ""
        main.session_ready_at = 0
        main.init_db()
        self.client = TestClient(main.app)

    def tearDown(self):
        settings.DB_URL = self.orig_db
        settings.OPNAME_EXCEL_SHARE_LINK = self.orig_opname_link
        settings.PUBLIC_BASE_URL = self.orig_pub_url
        settings.OPNAME_WEB_SECRET = self.orig_secret
        settings.OPNAME_WEB_USERNAME = self.orig_web_user
        settings.OPNAME_WEB_PASSWORD = self.orig_web_pass
        self.tmpdir.cleanup()

    def test_auth_guard_rejects_missing_or_invalid_tokens(self):
        dash_tok = make_opname_token("DASHBOARD")
        scan_tok = make_opname_token("SCAN-261126-ABCD")

        self.assertEqual(self.client.get("/opname").status_code, 403)
        self.assertEqual(self.client.get("/opname?token=wrong").status_code, 403)
        self.assertEqual(self.client.get("/api/opname/slots?token=wrong").status_code, 403)
        self.assertEqual(self.client.get("/review/SCAN-261126-ABCD").status_code, 403)
        self.assertEqual(self.client.get("/api/opname/review/SCAN-261126-ABCD?token=wrong").status_code, 403)
        self.assertEqual(self.client.get("/api/opname/media/SCAN-261126-ABCD?token=wrong").status_code, 403)
        self.assertEqual(
            self.client.post("/api/opname/review/SCAN-261126-ABCD/save?token=wrong", json={}).status_code,
            403,
        )

        # Valid dashboard token opens /opname and /api/opname/slots; record token rejected for /opname
        self.assertEqual(self.client.get(f"/opname?token={scan_tok}").status_code, 403)
        self.assertEqual(self.client.get(f"/opname?token={dash_tok}").status_code, 200)
        self.assertEqual(self.client.get(f"/api/opname/slots?token={dash_tok}").status_code, 200)

    @patch("main.download_file_from_onedrive")
    @patch("main.upload_file_to_onedrive")
    @patch("main.replace_opname_slot_rows", return_value=(0, 2))
    @patch("main.ensure_monthly_opname_workbook", return_value=("DRV1", "ITM_NOV", "https://1drv.ms/x/NOV"))
    @patch("main.extract_opname_form_ocr")
    @patch("main.send_whatsapp_document")
    @patch("main.send_whatsapp_message")
    def test_scan_to_web_review_edit_save_updates_excel_and_notifies_whatsapp(
        self,
        mock_send,
        mock_send_doc,
        mock_ocr,
        mock_ensure,
        mock_replace,
        mock_upload_arc,
        mock_dl_onedrive,
    ):
        pdf_bytes = _make_sample_pdf_bytes()
        mock_dl_onedrive.return_value = pdf_bytes
        mock_upload_arc.side_effect = [
            ("OD_SCAN_PDF", "https://1drv.ms/u/SCAN_PDF"),
            ("OD_OCR_XLS", "https://1drv.ms/u/OCR_XLS"),
            ("OD_EDITED_XLS", "https://1drv.ms/u/EDITED_XLS"),
        ]
        mock_ocr.return_value = (
            {
                "aset": "PV",
                "vendor": "MIJ",
                "wilayah": "W1",
                "minggu": "M3",
                "rows": [
                    {
                        "tanggal": "2026-11-18",
                        "kode_temuan": "181126PV001",
                        "wilayah": "W1",
                        "vendor": "MIJ",
                        "lokasi": "KM 45+200",
                        "jalur": "A",
                        "lajur": "L1",
                        "raw_item": "Permanen",
                        "p": 4.5,
                        "l": 1.2,
                        "t": 0.05,
                        "jml": None,
                        "vol_vendor": 0.27,
                        "vol_opname": 0.25,
                        "keterangan": "Revisi 0.25",
                        "handwritten_edited": True,
                    },
                    {
                        "tanggal": "2026-11-18",
                        "kode_temuan": "181126PV002",
                        "wilayah": "W1",
                        "vendor": "MIJ",
                        "lokasi": "KM 45+200",
                        "jalur": "A",
                        "lajur": "L1",
                        "raw_item": "Marka Putih",
                        "vol_vendor": 18.0,
                        "vol_opname": 18.0,
                        "handwritten_edited": False,
                    },
                ],
            },
            "",
        )

        with patch("main._extract_image_bytes_from_message", return_value=pdf_bytes):
            main.process_message(
                {
                    "id": {"_serialized": "false_628111@c.us_WEBSCAN1"},
                    "from": "628111@c.us",
                    "hasMedia": True,
                    "body": "Scan Opname PV M3",
                    "media": {"filename": "opname_signed.pdf", "mimetype": "application/pdf"},
                    "_session": "default",
                }
            )

        mock_replace.assert_not_called()
        preview_text = mock_send.call_args[0][1]
        scan_id = "SCAN-" + preview_text.split("SCAN-")[1].split("`")[0]
        scan_tok = make_opname_token(scan_id)
        expected_url = f"http://ais-vista.duckdns.org:5001/review/{scan_id}?token={scan_tok}"
        self.assertIn(expected_url, preview_text)

        # Render HTML page and verify anti-slop / responsive markers + row filter controls
        html_resp = self.client.get(f"/review/{scan_id}?token={scan_tok}")
        self.assertEqual(html_resp.status_code, 200)
        self.assertNotIn("\u2014", html_resp.text)
        self.assertIn('name="viewport"', html_resp.text)
        self.assertIn("Simpan ke DATA UNTUK VOL", html_resp.text)
        self.assertIn('id="rowFilterBar"', html_resp.text)
        self.assertIn('id="rowSearchInput"', html_resp.text)
        self.assertIn('id="rowItemFilter"', html_resp.text)
        self.assertIn('id="rowDateFilter"', html_resp.text)

        # JSON review endpoint returns OCR entries, catalog, and media URL
        api_resp = self.client.get(f"/api/opname/review/{scan_id}?token={scan_tok}")
        self.assertEqual(api_resp.status_code, 200)
        api_data = api_resp.json()
        self.assertEqual(api_data["aset"], "PV")
        self.assertEqual(api_data["minggu"], "M3")
        self.assertEqual(len(api_data["entries"]), 2)
        self.assertTrue(api_data["has_media"])
        self.assertTrue(len(api_data["boq_options"]) >= len(PV_ITEMS))

        # Media endpoint streams PDF page 0 as JPEG
        media_resp = self.client.get(f"/api/opname/media/{scan_id}?token={scan_tok}&page=0")
        self.assertEqual(media_resp.status_code, 200)
        self.assertEqual(media_resp.headers.get("X-PDF-Pages"), "1")
        self.assertEqual(media_resp.headers.get("content-type"), "image/jpeg")
        self.assertTrue(media_resp.content.startswith(b"\xff\xd8"))

        # Validation failure (zero volume + KM/Wilayah conflict) returns 422 without touching OneDrive
        bad_save = self.client.post(
            f"/api/opname/review/{scan_id}/save?token={scan_tok}",
            json={
                "aset": "PV",
                "wilayah": "W1",
                "vendor": "MIJ",
                "minggu": "M3",
                "entries": [
                    {
                        "tanggal": "2026-11-18",
                        "lokasi": "KM 72+500",
                        "item_key": api_data["entries"][0]["item_key"],
                        "volume": 0,
                    }
                ],
            },
        )
        self.assertEqual(bad_save.status_code, 422)
        self.assertGreaterEqual(len(bad_save.json()["errors"]), 2)
        mock_replace.assert_not_called()

        # Edit row 1 volume (0.25 -> 0.40), delete row 2, add Hotmix row (0.85) -> save
        mock_send.reset_mock()
        uploaded_blobs = []
        orig_side_effect = ("OD_EDITED_XLS", "https://1drv.ms/u/EDITED_XLS")

        def _capture_upload(data_bytes, filename, folder_path, content_type=""):
            uploaded_blobs.append((filename, data_bytes))
            return orig_side_effect

        with patch("main.upload_file_to_onedrive", side_effect=_capture_upload):
            save_resp = self.client.post(
                f"/api/opname/review/{scan_id}/save?token={scan_tok}",
                json={
                    "aset": "PV",
                    "wilayah": "W1",
                    "vendor": "MIJ",
                    "minggu": "M3",
                    "entries": [
                        {
                            "tanggal": "2026-11-18",
                            "kode_temuan": "181126PV001",
                            "lokasi": "KM 45+200",
                            "jalur": "A",
                            "lajur": "L1",
                            "item_key": api_data["entries"][0]["item_key"],
                            "p": 4.0,
                            "l": 2.0,
                            "t": 0.05,
                            "volume": 0.40,
                            "keterangan": "Revisi via Web",
                        },
                        {
                            "tanggal": "2026-11-18",
                            "kode_temuan": "181126PV003",
                            "lokasi": "KM 46+100",
                            "jalur": "B",
                            "lajur": "L2",
                            "item_key": "Hotmix",
                            "volume": 0.85,
                            "keterangan": "Tambahan baris web",
                        },
                    ],
                },
            )

        self.assertEqual(save_resp.status_code, 200)
        save_body = save_resp.json()
        self.assertTrue(save_body["ok"])
        self.assertTrue(save_body["whatsapp_notified"])

        # Regenerated .xlsx uploaded to OneDrive matches edited volumes
        self.assertEqual(len(uploaded_blobs), 1)
        parsed_regen = parse_standard_opname_xlsx(uploaded_blobs[0][1], filename=uploaded_blobs[0][0])
        self.assertTrue(parsed_regen.is_standard_form)
        self.assertEqual(len(parsed_regen.slots[0].entries), 2)
        self.assertAlmostEqual(parsed_regen.slots[0].entries[0]["volume"], 0.40)
        self.assertAlmostEqual(parsed_regen.slots[0].entries[1]["volume"], 0.85)

        # replace_opname_slot_rows committed edited rows to XLS-2611-PV-W1-MIJ-M3
        mock_replace.assert_called_once()
        self.assertEqual(mock_replace.call_args[0][2], "XLS-2611-PV-W1-MIJ-M3")
        excel_rows = mock_replace.call_args[0][3]
        self.assertEqual(len(excel_rows), 2)
        self.assertAlmostEqual(excel_rows[1][15], 0.85)

        # Pending marked CONFIRMED and WhatsApp notified
        conn = sqlite3.connect(self.db_path)
        pend_status = conn.execute(
            "SELECT status FROM opname_pending WHERE pending_id = ?", (scan_id,)
        ).fetchone()[0]
        slot_status = conn.execute(
            "SELECT status, minggu FROM opname_slots WHERE slot_id = ?", ("XLS-2611-PV-W1-MIJ-M3",)
        ).fetchone()
        conn.close()
        self.assertEqual(pend_status, "CONFIRMED")
        self.assertEqual(slot_status, ("ACTIVE", "M3"))
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][0], "628111@c.us")
        self.assertIn("Web Editor", mock_send.call_args[0][1])

    @patch("main.delete_opname_rows_by_id", return_value=1)
    @patch("main.upload_file_to_onedrive", return_value=("OD_XLS_NEW", "https://1drv.ms/u/XLS_NEW"))
    @patch("main.replace_opname_slot_rows", return_value=(0, 1))
    @patch("main.ensure_monthly_opname_workbook", return_value=("DRV1", "ITM_NOV", "https://1drv.ms/x/NOV"))
    @patch("main.send_whatsapp_message")
    def test_slot_list_reopen_lossless_edit_rename_and_undo(
        self,
        mock_send,
        mock_ensure,
        mock_replace,
        mock_upload_arc,
        mock_delete_rows,
    ):
        xlsx_bytes = _make_sample_pv_xlsx_with_dims()
        with patch("main._extract_image_bytes_from_message", return_value=xlsx_bytes):
            main.process_message(
                {
                    "id": {"_serialized": "false_628111@c.us_WEBDROP1"},
                    "from": "628111@c.us",
                    "hasMedia": True,
                    "body": "Opname",
                    "media": {"filename": "PV_W1_MIJ.xlsx", "mimetype": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
                    "_session": "default",
                }
            )

        dash_tok = make_opname_token("DASHBOARD")
        list_resp = self.client.get(f"/api/opname/slots?token={dash_tok}&cycle=2026-11")
        self.assertEqual(list_resp.status_code, 200)
        list_data = list_resp.json()
        self.assertEqual(list_data["roster_progress"]["total"], 21)
        self.assertEqual(list_data["roster_progress"]["done"], 1)
        self.assertEqual(len(list_data["slots"]), 1)
        slot_id_m1 = "XLS-2611-PV-W1-MIJ-M1"
        self.assertEqual(list_data["slots"][0]["slot_id"], slot_id_m1)

        # Reopen M1 slot in web editor -> lossless dims and jalur_lajur preserved
        slot_tok = make_opname_token(slot_id_m1)
        rev_resp = self.client.get(f"/api/opname/review/{slot_id_m1}?token={slot_tok}")
        self.assertEqual(rev_resp.status_code, 200)
        rev_data = rev_resp.json()
        self.assertEqual(rev_data["record_type"], "SLOT")
        ent0 = rev_data["entries"][0]
        self.assertEqual(ent0["p"], 4.0)
        self.assertEqual(ent0["jalur_lajur"], "A L1")

        # Rename minggu from M1 -> M2 when saving -> deletes old M1 slot & creates M2 slot
        mock_replace.reset_mock()
        rename_resp = self.client.post(
            f"/api/opname/review/{slot_id_m1}/save?token={slot_tok}",
            json={
                "aset": "PV",
                "wilayah": "W1",
                "vendor": "MIJ",
                "minggu": "M2",
                "entries": [
                    {
                        "tanggal": "2026-11-10",
                        "kode_temuan": "101126PV001",
                        "lokasi": "KM 45+200",
                        "jalur": "A",
                        "lajur": "L1",
                        "item_key": ent0["item_key"],
                        "p": 5.0,
                        "l": 1.0,
                        "t": 0.05,
                        "jml": 1.0,
                        "volume": 0.25,
                    }
                ],
            },
        )
        self.assertEqual(rename_resp.status_code, 200)
        mock_delete_rows.assert_called_once_with(
            settings.OPNAME_EXCEL_SHARE_LINK,
            "TBL_LOG_PV",
            slot_id_m1,
            target_drive_item=("DRV1", "ITM_NOV"),
        )
        slot_id_m2 = "XLS-2611-PV-W1-MIJ-M2"
        self.assertEqual(mock_replace.call_args[0][2], slot_id_m2)

        conn = sqlite3.connect(self.db_path)
        m1_st = conn.execute("SELECT status FROM opname_slots WHERE slot_id = ?", (slot_id_m1,)).fetchone()[0]
        m2_st = conn.execute("SELECT status FROM opname_slots WHERE slot_id = ?", (slot_id_m2,)).fetchone()[0]
        conn.close()
        self.assertEqual(m1_st, "REPLACED")
        self.assertEqual(m2_st, "ACTIVE")

        # /undo on M2 voids both opname_entries and opname_slots and removes it from active list
        main.process_message(
            {"id": {"_serialized": "false_628111@c.us_UNDOWEB"}, "from": "628111@c.us", "hasMedia": False, "body": f"/undo {slot_id_m2}", "_session": "default"}
        )
        after_undo = self.client.get(f"/api/opname/slots?token={dash_tok}&cycle=2026-11").json()
        self.assertEqual(after_undo["slots"], [])
        self.assertEqual(after_undo["roster_progress"]["done"], 0)

    def test_console_root_and_guide_render_real_stats_without_aislop(self):
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO opname_pending (pending_id, kind, aset, payload_json, xlsx_path, source_path, warnings_text, status, created_at) VALUES (?, 'SCAN_OCR', 'PV', '[]', '{}', '{}', '', 'PENDING', ?)",
            ("SCAN-261126-HERO", today_str),
        )
        conn.execute(
            "INSERT INTO opname_slots (slot_id, cycle_key, aset, wilayah, vendor, minggu, payload_json, status, updated_at) VALUES (?, '2026-11', 'PV', 'W1', 'MIJ', 'M1', '{}', 'ACTIVE', ?)",
            ("XLS-2611-PV-W1-MIJ-M1", today_str),
        )
        conn.execute("INSERT INTO daily_updates (kode, date) VALUES (?, ?)", ("181126PV001", today_str))
        conn.execute("INSERT INTO daily_updates (kode, date) VALUES (?, ?)", ("181126DR002", today_str))
        conn.commit()
        conn.close()

        dash_tok = make_opname_token("DASHBOARD")
        root_resp = self.client.get("/")
        self.assertEqual(root_resp.status_code, 200)
        self.assertIn(f"/opname?token={dash_tok}", root_resp.text)
        self.assertIn("1 form", root_resp.text)
        self.assertIn("1 / 21", root_resp.text)
        self.assertIn("2 kode", root_resp.text)
        for slop_marker in ("#1e1b4b", "#4f46e5", "#7c3aed", "backdrop-filter", "\u2014", "outline: none"):
            self.assertNotIn(slop_marker, root_resp.text)

        guide_resp = self.client.get("/guide")
        self.assertEqual(guide_resp.status_code, 200)
        self.assertIn("docker compose -f docker-compose.arm.yml", guide_resp.text)
        self.assertIn("Scan Opname", guide_resp.text)
        for slop_marker in ("linear-gradient", "radial-gradient", "backdrop-filter", "\u2014", "outline: none"):
            self.assertNotIn(slop_marker, guide_resp.text)

    @patch("main.upload_file_to_onedrive", return_value=("OD_EDITED_AR", "https://1drv.ms/u/EDITED_AR"))
    @patch("main.replace_opname_slot_rows", return_value=(0, 2))
    @patch("main.ensure_monthly_opname_workbook", return_value=("DRV1", "ITM_NOV", "https://1drv.ms/x/NOV"))
    def test_review_ui_renders_ocr_banner_diffs_restore_and_save_excludes_removed(
        self,
        mock_ensure,
        mock_replace,
        mock_upload_arc,
    ):
        scan_id = "SCAN-261127-WEB1"
        slots_payload = [
            {
                "slot_id": "XLS-2611-PV-W1-MIJ-M3",
                "cycle_key": "2026-11",
                "cycle_month": 11,
                "cycle_year": 2026,
                "aset": "PV",
                "wilayah": "W1",
                "vendor": "MIJ",
                "minggu": "M3",
                "table_name": "TBL_LOG_PV",
                "entries": [
                    {
                        "tanggal": "2026-11-18",
                        "kode_temuan": "181126PV001",
                        "wilayah": "W1",
                        "vendor": "MIJ",
                        "lokasi": "KM 45+200",
                        "jalur_lajur": "A L1",
                        "item_key": "II.1",
                        "keyword": "Permanen",
                        "satuan": "m3",
                        "p": 5.4,
                        "l": 2.4,
                        "t": 0.07,
                        "vol_vendor": 1.025,
                        "vendor_p": 6.1,
                        "volume": 0.907,
                        "handwritten_edited": True,
                        "row_action": "",
                    },
                    {
                        "tanggal": "2026-11-18",
                        "kode_temuan": "181126PV002",
                        "wilayah": "W1",
                        "vendor": "MIJ",
                        "lokasi": "KM 45+300",
                        "jalur_lajur": "A L1",
                        "item_key": "II.2",
                        "keyword": "Salob",
                        "satuan": "m3",
                        "vol_vendor": 0.2,
                        "volume": 0.0,
                        "handwritten_edited": True,
                        "row_action": "REMOVED",
                    },
                    {
                        "tanggal": "2026-11-18",
                        "kode_temuan": "-",
                        "wilayah": "W1",
                        "vendor": "MIJ",
                        "lokasi": "KM 46+100",
                        "jalur_lajur": "B L1",
                        "item_key": "II.6",
                        "keyword": "Hotmix",
                        "satuan": "Ton",
                        "jml": 2.5,
                        "volume": 2.5,
                        "handwritten_edited": True,
                        "row_action": "ADDED",
                    },
                ],
            }
        ]
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO opname_pending (pending_id, kind, aset, payload_json, xlsx_path, source_path, warnings_text, status, created_at) VALUES (?, 'SCAN_OCR', 'PV', ?, '{}', '{}', '', 'PENDING', ?)",
            (scan_id, main.json.dumps(slots_payload), datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        conn.close()

        tok = make_opname_token(scan_id)
        html_resp = self.client.get(f"/review/{scan_id}?token={tok}")
        self.assertEqual(html_resp.status_code, 200)
        for marker in ('id="ocrReviewBanner"', "Revisi Tangan OCR", "Pulihkan Baris", "tag-added", "tag-removed", "diff-strip"):
            self.assertIn(marker, html_resp.text)

        all_removed_resp = self.client.post(
            f"/api/opname/review/{scan_id}/save?token={tok}",
            json={
                "aset": "PV",
                "wilayah": "W1",
                "vendor": "MIJ",
                "minggu": "M3",
                "entries": [
                    {
                        "tanggal": "2026-11-18",
                        "lokasi": "KM 45+300",
                        "item_key": "II.2",
                        "volume": 0,
                        "row_action": "REMOVED",
                    }
                ],
            },
        )
        self.assertEqual(all_removed_resp.status_code, 422)

        save_resp = self.client.post(
            f"/api/opname/review/{scan_id}/save?token={tok}",
            json={
                "aset": "PV",
                "wilayah": "W1",
                "vendor": "MIJ",
                "minggu": "M3",
                "entries": slots_payload[0]["entries"],
            },
        )
        self.assertEqual(save_resp.status_code, 200)
        mock_replace.assert_called_once()
        excel_rows = mock_replace.call_args[0][3]
        self.assertEqual(len(excel_rows), 2)
        self.assertEqual([r[8] for r in excel_rows], ["II.1", "II.6"])

        self.assertIn("Item ", html_resp.text)
        self.assertIn("vendor_keyword", html_resp.text)

    def test_web_tagihan_auth_guard_html_baseline_generate_and_download(self):
        dash_tok = make_opname_token("DASHBOARD")
        self.assertEqual(self.client.get("/api/opname/tagihan/status?token=wrong").status_code, 403)
        self.assertEqual(self.client.post("/api/opname/tagihan/baseline?token=wrong", json={}).status_code, 403)
        self.assertEqual(self.client.post("/api/opname/tagihan/generate?token=wrong", json={}).status_code, 403)
        self.assertEqual(self.client.get("/api/opname/tagihan/download/1?token=wrong").status_code, 403)

        opn_html = self.client.get(f"/opname?token={dash_tok}")
        self.assertEqual(opn_html.status_code, 200)
        for marker in ('id="tabTagihanBtn"', 'id="panelTagihan"', 'id="tgGenerateBtn"', 'id="tgBaseSubmitBtn"'):
            self.assertIn(marker, opn_html.text)
        for slop_marker in ("linear-gradient", "radial-gradient", "backdrop-filter", "\u2014", "outline: none"):
            self.assertNotIn(slop_marker, opn_html.text)

        base_mc9_bytes = _build_synthetic_mc_template_bytes()
        silo_oct_bytes = _build_synthetic_vista_silo_bytes()
        uploaded = []

        def fake_upload(data_bytes, filename, folder_path, content_type="application/octet-stream"):
            itm_id = f"WEBTAG_{len(uploaded) + 1}"
            uploaded.append((itm_id, filename, folder_path, data_bytes))
            return itm_id, f"https://1drv.ms/x/{itm_id}"

        def fake_download(item_id, drive_id=""):
            if item_id == "SILO_OCT_WEB":
                return silo_oct_bytes
            for u_id, _fn, _fld, data in uploaded:
                if u_id == item_id:
                    return data
            raise KeyError(item_id)

        with patch("main.ensure_monthly_opname_workbook", return_value=("DRV1", "SILO_OCT_WEB", "https://1drv.ms/x/silo_oct")), \
             patch("main.download_file_from_onedrive", side_effect=fake_download), \
             patch("main.upload_file_to_onedrive", side_effect=fake_upload):
            base_resp = self.client.post(
                f"/api/opname/tagihan/baseline?token={dash_tok}",
                json={
                    "cycle": "2026-09",
                    "filename": "MC-9 MENCARI VOLUME 2026.xlsx",
                    "file_b64": base64.b64encode(base_mc9_bytes).decode("ascii"),
                },
            )
            self.assertEqual(base_resp.status_code, 200)
            base_data = base_resp.json()
            self.assertTrue(base_data["ok"])
            self.assertEqual(base_data["baseline"]["cycle_key"], "2026-09")

            st_resp = self.client.get(f"/api/opname/tagihan/status?token={dash_tok}&cycle=2026-10")
            self.assertEqual(st_resp.status_code, 200)
            st_data = st_resp.json()
            self.assertEqual(st_data["cycle_key"], "2026-10")
            self.assertEqual(st_data["prev_baseline"]["cycle_key"], "2026-09")

            gen_resp = self.client.post(
                f"/api/opname/tagihan/generate?token={dash_tok}",
                json={"cycle": "2026-10"},
            )
            self.assertEqual(gen_resp.status_code, 200)
            gen_data = gen_resp.json()
            self.assertTrue(gen_data["ok"])
            self.assertTrue(gen_data["rollover_applied"])
            self.assertAlmostEqual(gen_data["total_grand"], 610500.0, places=2)
            self.assertTrue(gen_data["download_url"].startswith("/api/opname/tagihan/download/"))

            dl_resp = self.client.get(gen_data["download_url"])
            self.assertEqual(dl_resp.status_code, 200)
            wb_oct = openpyxl.load_workbook(io.BytesIO(dl_resp.content), data_only=True)
            self.assertEqual(wb_oct["PML PV W1"]["K12"].value, 7)
            self.assertEqual(wb_oct["PML PV W1"]["Q12"].value, 4)
            wb_oct.close()

    @patch("main.upload_file_to_onedrive", return_value=("OD_REV6_XLS", "https://1drv.ms/u/REV6_XLS"))
    @patch("main.replace_opname_slot_rows", return_value=(0, 2))
    @patch("main.ensure_monthly_opname_workbook", return_value=("DRV1", "ITM_AGT", "https://1drv.ms/x/AGT"))
    def test_review_ui_renders_opname_ke_lokasi_diff_disposal_and_saves_deferral(
        self,
        mock_ensure,
        mock_replace,
        mock_upload_arc,
    ):
        scan_id = "SCAN-261127-REV6"
        slots_payload = [
            {
                "slot_id": "XLS-2608-PV-W1-MIJ-OP1",
                "cycle_key": "2026-08",
                "cycle_month": 8,
                "cycle_year": 2026,
                "aset": "PV",
                "wilayah": "W1",
                "vendor": "MIJ",
                "minggu": "OP1",
                "table_name": "TBL_LOG_PV",
                "entries": [
                    {
                        "tanggal": "2026-08-14",
                        "kode_temuan": "2026-08-01",
                        "tanggal_temuan": "2026-08-01",
                        "wilayah": "W1",
                        "vendor": "MIJ",
                        "lokasi": "IC Cikupa",
                        "vendor_lokasi": "Gorda",
                        "lokasi_edited": True,
                        "jalur_lajur": "A L1",
                        "item_key": "II.1",
                        "keyword": "Permanen",
                        "satuan": "m3",
                        "vol_vendor": 1.0,
                        "volume": 1.0,
                        "hasil_baik": True,
                        "handwritten_edited": True,
                        "row_action": "",
                    },
                    {
                        "tanggal": "2026-08-14",
                        "kode_temuan": "2026-08-02",
                        "tanggal_temuan": "2026-08-02",
                        "wilayah": "W1",
                        "vendor": "MIJ",
                        "lokasi": "KM 48+100",
                        "jalur_lajur": "B L1",
                        "item_key": "II.2",
                        "keyword": "Salob",
                        "satuan": "m3",
                        "vol_vendor": 0.4,
                        "volume": 0.0,
                        "handwritten_edited": True,
                        "row_action": "REMOVED",
                        "removal_reason": "DISPOSAL",
                        "keterangan": "disposal",
                    },
                    {
                        "tanggal": "2026-08-15",
                        "kode_temuan": "-",
                        "wilayah": "W1",
                        "vendor": "MIJ",
                        "lokasi": "KM 46+100",
                        "jalur_lajur": "B L1",
                        "item_key": "II.6",
                        "keyword": "Hotmix",
                        "satuan": "Ton",
                        "jml": 2.5,
                        "volume": 2.5,
                        "hasil_baik": False,
                        "handwritten_edited": True,
                        "row_action": "ADDED",
                    },
                ],
            }
        ]
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO opname_pending (pending_id, kind, aset, payload_json, xlsx_path, source_path, warnings_text, status, created_at) VALUES (?, 'SCAN_OCR', 'PV', ?, '{}', '{}', '', 'PENDING', ?)",
            (scan_id, main.json.dumps(slots_payload), datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        conn.close()

        tok = make_opname_token(scan_id)
        dash_tok = make_opname_token("DASHBOARD")
        rev_html = self.client.get(f"/review/{scan_id}?token={tok}")
        self.assertEqual(rev_html.status_code, 200)
        for marker in ("Opname Ke-", "Tanggal Pekerjaan", "Tanggal Temuan", "TUNDA / DISPOSAL", "TDK BAIK", "BAIK", "vendor_lokasi", "Lokasi "):
            self.assertIn(marker, rev_html.text)

        opn_html = self.client.get(f"/opname?token={dash_tok}")
        self.assertEqual(opn_html.status_code, 200)
        self.assertIn("<th>Opname Ke-</th>", opn_html.text)

        save_resp = self.client.post(
            f"/api/opname/review/{scan_id}/save?token={tok}",
            json={
                "aset": "PV",
                "wilayah": "W1",
                "vendor": "MIJ",
                "minggu": "OP1",
                "entries": slots_payload[0]["entries"],
            },
        )
        self.assertEqual(save_resp.status_code, 200)
        self.assertEqual(mock_replace.call_args[0][2], "XLS-2608-PV-W1-MIJ-OP1")
        self.assertEqual([r[8] for r in mock_replace.call_args[0][3]], ["II.1", "II.6"])

        conn = sqlite3.connect(self.db_path)
        defer_rows = conn.execute(
            "SELECT source_slot_id, item_key, lokasi, status FROM opname_deferred_disposal"
        ).fetchall()
        conn.close()
        self.assertEqual(defer_rows, [("XLS-2608-PV-W1-MIJ-OP1", "II.2", "KM 48+100", "PENDING")])

    def test_review_page_hides_dashboard_token_for_record_token(self):
        scan_id = "SCAN-261130-SEC1"
        dash_tok = make_opname_token("DASHBOARD")
        scan_tok = make_opname_token(scan_id)

        rec_resp = self.client.get(f"/review/{scan_id}?token={scan_tok}")
        self.assertEqual(rec_resp.status_code, 200)
        self.assertNotIn(dash_tok, rec_resp.text)
        self.assertNotIn("/opname?token=", rec_resp.text)

        dash_resp = self.client.get(f"/review/{scan_id}?token={dash_tok}")
        self.assertEqual(dash_resp.status_code, 200)
        self.assertIn(f"/opname?token={dash_tok}", dash_resp.text)

    @patch("main.upload_file_to_onedrive", return_value=("OD_SEC_XLS", "https://1drv.ms/u/SEC_XLS"))
    @patch("main.replace_opname_slot_rows", return_value=(0, 1))
    @patch("main.ensure_monthly_opname_workbook", return_value=("DRV1", "ITM_NOV", "https://1drv.ms/x/NOV"))
    @patch("main.send_whatsapp_message")
    def test_save_review_rejects_scope_override_sibling_slot_confirmed_pending_and_nonfinite(
        self,
        mock_send,
        mock_ensure,
        mock_replace,
        mock_upload_arc,
    ):
        slot_m1 = "XLS-2611-PV-W1-MIJ-M1"
        slot_m2 = "XLS-2611-PV-W1-MIJ-M2"
        scan_conf = "SCAN-261130-CONF1"
        now_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        base_entry = {
            "tanggal": "2026-11-10",
            "kode_temuan": "101126PV001",
            "lokasi": "KM 45+200",
            "jalur": "A",
            "lajur": "L1",
            "item_key": "II.1",
            "volume": 0.25,
        }
        conn = sqlite3.connect(self.db_path)
        for sid, wk in ((slot_m1, "M1"), (slot_m2, "M2")):
            sl_obj = {
                "slot_id": sid,
                "cycle_key": "2026-11",
                "aset": "PV",
                "wilayah": "W1",
                "vendor": "MIJ",
                "minggu": wk,
                "entries": [dict(base_entry, wilayah="W1", vendor="MIJ", minggu=wk, keyword="Permanen", satuan="m3")],
            }
            conn.execute(
                "INSERT INTO opname_slots (slot_id, cycle_key, aset, wilayah, vendor, minggu, payload_json, status, updated_at) VALUES (?, '2026-11', 'PV', 'W1', 'MIJ', ?, ?, 'ACTIVE', ?)",
                (sid, wk, main.json.dumps(sl_obj), now_s),
            )
        conn.execute(
            "INSERT INTO opname_pending (pending_id, kind, aset, payload_json, xlsx_path, source_path, warnings_text, status, created_at) VALUES (?, 'SCAN_OCR', 'PV', ?, '{}', '{}', '', 'CONFIRMED', ?)",
            (scan_conf, main.json.dumps([{"slot_id": slot_m2, "wilayah": "W1", "vendor": "MIJ", "cycle_key": "2026-11", "minggu": "M2", "entries": [dict(base_entry)]}]), now_s),
        )
        conn.commit()
        conn.close()

        tok_m1 = make_opname_token(slot_m1)
        tok_conf = make_opname_token(scan_conf)

        # Reject non-finite float values before any write
        nan_resp = self.client.post(
            f"/api/opname/review/{slot_m1}/save?token={tok_m1}",
            json={
                "aset": "PV",
                "wilayah": "W1",
                "vendor": "MIJ",
                "minggu": "M1",
                "entries": [dict(base_entry, vol_vendor="NaN")],
            },
        )
        self.assertEqual(nan_resp.status_code, 422)

        # Reject cross-asset / cross-vendor scope change from a single-slot token
        scope_resp = self.client.post(
            f"/api/opname/review/{slot_m1}/save?token={tok_m1}",
            json={
                "aset": "GR",
                "wilayah": "W2",
                "vendor": "ATLA",
                "minggu": "M1",
                "entries": [dict(base_entry, lokasi="KM 70+000")],
            },
        )
        self.assertEqual(scope_resp.status_code, 403)

        # Reject overwriting another already-ACTIVE slot via single-slot token
        sibling_resp = self.client.post(
            f"/api/opname/review/{slot_m1}/save?token={tok_m1}",
            json={
                "aset": "PV",
                "wilayah": "W1",
                "vendor": "MIJ",
                "minggu": "M2",
                "entries": [base_entry],
            },
        )
        self.assertEqual(sibling_resp.status_code, 409)

        # Reject re-saving a CONFIRMED pending scan
        conf_resp = self.client.post(
            f"/api/opname/review/{scan_conf}/save?token={tok_conf}",
            json={
                "aset": "PV",
                "wilayah": "W1",
                "vendor": "MIJ",
                "minggu": "M2",
                "entries": [base_entry],
            },
        )
        self.assertEqual(conf_resp.status_code, 409)
        mock_replace.assert_not_called()

    def test_logs_endpoint_requires_dashboard_token_and_positive_lines(self):
        dash_tok = make_opname_token("DASHBOARD")
        scan_tok = make_opname_token("SCAN-261130-LOGS")

        self.assertEqual(self.client.get("/logs").status_code, 403)
        self.assertEqual(self.client.get("/logs?token=wrong").status_code, 403)
        self.assertEqual(self.client.get(f"/logs?token={scan_tok}").status_code, 403)
        self.assertEqual(self.client.get(f"/logs?token={dash_tok}&lines=0").status_code, 422)

        orig_cwd = os.getcwd()
        try:
            os.chdir(self.tmpdir.name)
            with open("vista_bot.log", "w", encoding="utf-8") as fh:
                fh.write("line1\nline2\n")
            ok_resp = self.client.get(f"/logs?token={dash_tok}&lines=1")
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(ok_resp.text, "line2\n")
        finally:
            os.chdir(orig_cwd)

    @patch("main.delete_opname_rows_by_id", return_value=2)
    def test_web_dashboard_delete_pending_slot_and_tagihan_archive(self, mock_del_rows):
        dash_tok = make_opname_token("DASHBOARD")
        slot_id = "XLS-2611-PV-W1-MIJ-M1"
        pend_id = "SCAN-261202-DEL1"
        slot_tok = make_opname_token(slot_id)

        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            INSERT INTO opname_pending (pending_id, kind, aset, payload_json, warnings_text, status, created_at)
            VALUES (?, 'SCAN_OCR', 'PV', '[{"slot_id": "XLS-2611-PV-W1-MIJ-M2", "entries": []}]', '', 'PENDING', '2026-12-02 10:00:00')
            """,
            (pend_id,),
        )
        conn.execute(
            """
            INSERT INTO opname_slots (slot_id, cycle_key, aset, wilayah, vendor, minggu, payload_json, status, updated_at)
            VALUES (?, '2026-11', 'PV', 'W1', 'MIJ', 'M1', '{"entries": [{"tanggal": "2026-11-10"}]}', 'ACTIVE', '2026-12-02 10:00:00')
            """,
            (slot_id,),
        )
        conn.execute(
            """
            INSERT INTO opname_entries (opname_id, aset, wilayah, tanggal, lokasi, vendor, item_key, volume, satuan, table_name, drive_id, item_id, status, created_at)
            VALUES (?, 'PV', 'W1', '2026-11-10', 'KM 45+200', 'MIJ', 'PERMANEN', 0.2, 'm3', 'TBL_LOG_PV', 'DRV-1', 'ITM-1', 'ACTIVE', '2026-12-02 10:00:00')
            """,
            (slot_id,),
        )
        conn.execute(
            """
            INSERT INTO opname_deferred_disposal (source_slot_id, cycle_key, aset, wilayah, vendor, tanggal, lokasi, item_key, keyword, volume, satuan, keterangan, status, created_at)
            VALUES (?, '2026-11', 'PV', 'W1', 'MIJ', '2026-11-10', 'KM 45+200', 'SALOB', 'Salob', 0.03, 'm3', 'disposal', 'PENDING', '2026-12-02 10:00:00')
            """,
            (slot_id,),
        )
        cur = conn.execute(
            """
            INSERT INTO opname_archives (slot_id, cycle_key, aset, wilayah, vendor, minggu, source_type, file_path, item_id, web_url, row_count, created_at)
            VALUES ('TAGIHAN-2026-11', '2026-11', 'ALL', 'ALL', 'ALL', 'MC', 'TAGIHAN_OUTPUT', 'TAGIHAN_MC_TEST.xlsx', 'ITM-TG1', 'https://1drv.ms/x/tg', 9, '2026-12-02 10:00:00')
            """
        )
        arc_id = cur.lastrowid
        conn.commit()
        conn.close()

        # Non-dashboard tokens must be rejected (403)
        self.assertEqual(self.client.post(f"/api/opname/pending/{pend_id}/delete?token={slot_tok}").status_code, 403)
        self.assertEqual(self.client.post(f"/api/opname/slots/{slot_id}/delete?token={slot_tok}").status_code, 403)
        self.assertEqual(self.client.post(f"/api/opname/tagihan/archive/{arc_id}/delete?token={slot_tok}").status_code, 403)

        # Delete pending draft
        r_pend = self.client.post(f"/api/opname/pending/{pend_id}/delete?token={dash_tok}")
        self.assertEqual(r_pend.status_code, 200)
        self.assertEqual(r_pend.json()["record_id"], pend_id)
        self.assertEqual(self.client.post(f"/api/opname/pending/{pend_id}/delete?token={dash_tok}").status_code, 404)

        # Delete active slot -> removes Excel rows + voids DB tables
        r_slot = self.client.post(f"/api/opname/slots/{slot_id}/delete?token={dash_tok}")
        self.assertEqual(r_slot.status_code, 200)
        self.assertEqual(r_slot.json()["deleted_excel_rows"], 2)
        mock_del_rows.assert_called_once()

        # Delete Tagihan archive
        r_arc = self.client.post(f"/api/opname/tagihan/archive/{arc_id}/delete?token={dash_tok}")
        self.assertEqual(r_arc.status_code, 200)
        self.assertEqual(r_arc.json()["archive_id"], arc_id)

        # Dashboard HTML renders Hapus buttons and list endpoint now returns 0 pending / 0 slots
        html_resp = self.client.get(f"/opname?token={dash_tok}")
        self.assertEqual(html_resp.status_code, 200)
        self.assertIn("data-del-slot", html_resp.text)
        self.assertIn("data-del-pending", html_resp.text)
        self.assertIn("data-del-archive", html_resp.text)

        list_resp = self.client.get(f"/api/opname/slots?token={dash_tok}&cycle=2026-11")
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(list_resp.json()["pending"], [])
        self.assertEqual(list_resp.json()["slots"], [])

        conn = sqlite3.connect(self.db_path)
        def_status = conn.execute("SELECT status FROM opname_deferred_disposal WHERE source_slot_id = ?", (slot_id,)).fetchone()[0]
        conn.close()
        self.assertEqual(def_status, "VOID")

    def test_single_account_web_login_cookie_session_and_logout(self):
        settings.OPNAME_WEB_USERNAME = "picmms"
        settings.OPNAME_WEB_PASSWORD = "rahasia-pic-2026"

        # Unauthenticated pages redirect cleanly to /login; API returns 403
        r_root = self.client.get("/", follow_redirects=False)
        self.assertEqual(r_root.status_code, 302)
        self.assertEqual(r_root.headers["location"], "/login?next=/")

        r_opn = self.client.get("/opname", follow_redirects=False)
        self.assertEqual(r_opn.status_code, 302)
        self.assertEqual(r_opn.headers["location"], "/login?next=/opname")

        r_guide = self.client.get("/guide", follow_redirects=False)
        self.assertEqual(r_guide.status_code, 302)
        self.assertEqual(r_guide.headers["location"], "/login?next=/guide")

        self.assertEqual(self.client.get("/api/opname/slots").status_code, 403)

        # WhatsApp per-record magic link still works directly without password
        rec_id = "SCAN-261202-MAGIC"
        rec_tok = make_opname_token(rec_id)
        self.assertEqual(self.client.get(f"/review/{rec_id}?token={rec_tok}").status_code, 200)

        # Wrong password rejected (401)
        r_bad = self.client.post(
            "/login",
            data={"username": "picmms", "password": "wrong", "next": "/opname"},
            follow_redirects=False,
        )
        self.assertEqual(r_bad.status_code, 401)
        self.assertIn("Username atau password salah", r_bad.text)

        # Valid login with open-redirect attempt sanitizes `next` back to /opname and sets HttpOnly cookie
        r_ok = self.client.post(
            "/login",
            data={"username": "PICMMS", "password": "rahasia-pic-2026", "next": "//evil.example/phish"},
            follow_redirects=False,
        )
        self.assertEqual(r_ok.status_code, 303)
        self.assertEqual(r_ok.headers["location"], "/opname")
        self.assertIn("vista_session=", r_ok.headers.get("set-cookie", ""))
        self.assertIn("httponly", r_ok.headers.get("set-cookie", "").lower())

        # With session cookie, dashboard, root, guide, and all APIs work without ?token=
        dash_tok = make_opname_token("DASHBOARD")
        r_root_in = self.client.get("/")
        self.assertEqual(r_root_in.status_code, 200)
        self.assertNotIn(dash_tok, r_root_in.text)

        r_opn_in = self.client.get("/opname")
        self.assertEqual(r_opn_in.status_code, 200)
        self.assertIn("Keluar", r_opn_in.text)

        self.assertEqual(self.client.get("/api/opname/slots").status_code, 200)
        self.assertEqual(self.client.get("/api/opname/roster").status_code, 200)
        self.assertEqual(self.client.get("/api/opname/tagihan/status").status_code, 200)

        # Changing OPNAME_WEB_PASSWORD immediately invalidates existing cookie
        settings.OPNAME_WEB_PASSWORD = "password-baru-2026"
        self.assertEqual(self.client.get("/api/opname/slots").status_code, 403)
        settings.OPNAME_WEB_PASSWORD = "rahasia-pic-2026"
        self.assertEqual(self.client.get("/api/opname/slots").status_code, 200)

        # Logout clears cookie and revokes access
        r_out = self.client.post("/logout", follow_redirects=False)
        self.assertEqual(r_out.status_code, 303)
        self.assertEqual(r_out.headers["location"], "/login")
        self.assertEqual(self.client.get("/api/opname/slots").status_code, 403)

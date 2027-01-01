import base64
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
import zipfile
from unittest.mock import patch

from docx import Document
from docx.shared import Inches
from fastapi.testclient import TestClient

from api import main
from ghostwriter import billing, document_jobs


class DocumentRewriteApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_paths = billing.DATA_DIR, billing.DB_PATH, billing.SESSION_SECRET_PATH
        billing.DATA_DIR = Path(self.temp_dir.name) / "data"
        billing.DB_PATH = billing.DATA_DIR / "billing.sqlite3"
        billing.SESSION_SECRET_PATH = billing.DATA_DIR / "session.secret"
        self.env = patch.dict(os.environ, {
            "WORDPI_DATABASE_URL": "",
            "WORDPI_BILLING_ENABLED": "false",
            "KORAPAY_SECRET_KEY": "",
            "WORDPI_FREEMODEL_API_KEY": "",
            "WORDPI_TEST_REFILL_ENABLED": "false",
        }, clear=False)
        self.env.start()
        self.client = TestClient(main.app)
        self.client.__enter__()
        self.rewrite_patch = patch.object(
            main, "_rewrite_document_part",
            side_effect=lambda text, _prompt, _examples, _feedback="", _user_id=None: text.replace(
                "Original wording", "Rephrased wording"
            ),
        )
        self.rewrite_patch.start()

    def tearDown(self):
        self.rewrite_patch.stop()
        self.client.__exit__(None, None, None)
        self.env.stop()
        billing.DATA_DIR, billing.DB_PATH, billing.SESSION_SECRET_PATH = self.old_paths
        self.temp_dir.cleanup()

    def test_whole_document_job_saves_each_part_and_preserves_docx_media(self):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l1sAAAAASUVORK5CYII="
        )
        document = Document()
        heading = document.add_paragraph("Introduction")
        heading.style = "Heading 1"
        paragraph = document.add_paragraph()
        paragraph.add_run("Original wording is preserved around an image. ").bold = True
        document.add_picture(io.BytesIO(png), width=Inches(0.1))
        source = io.BytesIO()
        document.save(source)
        sections = [{
            "title": "Introduction",
            "heading": True,
            "source": "Original wording is preserved around an image.",
            "blocks": [{"docx_index": 1}],
        }]
        response = self.client.post(
            "/document-rewrites",
            headers={"Origin": "http://testserver"},
            data={"sections_json": json.dumps(sections)},
            files={"file": ("sample.docx", source.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        self.assertEqual(response.status_code, 202, response.text)
        job_id = response.json()["job_id"]

        deadline = time.time() + 5
        while time.time() < deadline:
            status = self.client.get("/document-rewrites/" + job_id)
            self.assertEqual(status.status_code, 200, status.text)
            if status.json()["status"] in ("completed", "failed"):
                break
            time.sleep(0.025)
        self.assertEqual(status.json()["status"], "completed", status.json())
        self.assertEqual(status.json()["completed_parts"], 1)
        self.assertEqual(status.json()["parts"][0]["status"], "completed")

        exported = self.client.get("/document-rewrites/" + job_id + "/download")
        self.assertEqual(exported.status_code, 200, exported.text)
        result = Document(io.BytesIO(exported.content))
        self.assertEqual(result.paragraphs[0].text, "Introduction")
        self.assertEqual(result.paragraphs[1].text, "Rephrased wording is preserved around an image.")
        self.assertTrue(result.paragraphs[1].runs[0].bold)
        with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
            self.assertTrue(any(name.startswith("word/media/") for name in archive.namelist()))
        listed = self.client.get("/document-rewrites")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json()["jobs"][0]["job_id"], job_id)
        removed = self.client.delete(
            "/document-rewrites/" + job_id,
            headers={"Origin": "http://testserver"},
        )
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(self.client.get("/document-rewrites/" + job_id).status_code, 404)

    def test_resume_requeues_only_failed_parts(self):
        # Startup maintenance periodically schedules queued jobs. Keep this
        # storage-level lifecycle test independent of that background worker.
        with patch.object(main, "_schedule_document_job"):
            job_id = document_jobs.create_job(
                owner_id="user", filename="sample.txt", file_format="txt", source_bytes=b"text",
                system_prompt="voice", model="gemini-3.8-flash", sections=[
                    {"title": "One", "source": "Original wording one.", "blocks": []},
                    {"title": "Two", "source": "Original wording two.", "blocks": []},
                ],
            )
            self.assertTrue(document_jobs.claim_job(job_id, "test-worker"))
            document_jobs.begin_part(job_id, 0, "test-worker")
            document_jobs.complete_part(job_id, 0, "Rephrased wording one.", 0.1, "test-worker")
            document_jobs.begin_part(job_id, 1, "test-worker")
            document_jobs.fail_job(job_id, 1, "temporary provider error", "test-worker")
            self.assertTrue(document_jobs.resume_job(job_id))
            pending = document_jobs.next_pending_part(job_id)
            self.assertEqual(pending["part_index"], 1)
            self.assertEqual(document_jobs.get_job(job_id)["sections"][0]["status"], "completed")
            document_jobs.pause_job(job_id)
            document_jobs.delete_job(job_id)

    def test_partial_docx_export_keeps_unfinished_paragraphs_original(self):
        from ghostwriter.document_export import export_document

        document = Document()
        document.add_paragraph("Original wording in the first part.")
        document.add_paragraph("Original wording in the second part.")
        source = io.BytesIO()
        document.save(source)
        job = {
            "file_format": "docx", "source_bytes": source.getvalue(), "status": "failed",
            "sections": [
                {"part_index": 0, "status": "completed", "title": "First", "block_indexes": [0],
                 "blocks": [{"docx_index": 0, "source_text": "Original wording in the first part."}],
                 "rewritten_text": "Rephrased wording in the first part."},
                {"part_index": 1, "status": "pending", "title": "Second", "block_indexes": [1],
                 "blocks": [{"docx_index": 1, "source_text": "Original wording in the second part."}],
                 "source_text": "Original wording in the second part."},
            ],
        }
        output, _media_type, _extension = export_document(job, partial=True)
        result = Document(io.BytesIO(output))
        self.assertEqual(result.paragraphs[0].text, "Rephrased wording in the first part.")
        self.assertEqual(result.paragraphs[1].text, "Original wording in the second part.")

        long_paragraph_doc = Document()
        long_paragraph_doc.add_paragraph("Original first phrase. Original second phrase.")
        long_source = io.BytesIO()
        long_paragraph_doc.save(long_source)
        split_job = {
            "file_format": "docx", "source_bytes": long_source.getvalue(), "status": "failed",
            "sections": [
                {"part_index": 0, "status": "completed", "blocks": [
                    {"docx_index": 0, "source_text": "Original first phrase."}
                ], "rewritten_text": "Rephrased first phrase."},
                {"part_index": 1, "status": "pending", "blocks": [
                    {"docx_index": 0, "source_text": "Original second phrase."}
                ], "source_text": "Original second phrase."},
            ],
        }
        split_output, _media_type, _extension = export_document(split_job, partial=True)
        split_result = Document(io.BytesIO(split_output))
        self.assertEqual(split_result.paragraphs[0].text, "Rephrased first phrase. Original second phrase.")

    def test_recovery_waits_for_the_worker_lease_then_requeues_inflight_part(self):
        with patch.object(main, "_schedule_document_job"):
            job_id = document_jobs.create_job(
                owner_id="lease-user", filename="lease.txt", file_format="txt", source_bytes=b"text",
                system_prompt="voice", model="gemini-3.8-flash", sections=[
                    {"title": "One", "source": "Original wording one.", "blocks": []},
                ],
            )
            self.assertTrue(document_jobs.claim_job(job_id, "active-worker", lease_seconds=600))
            self.assertTrue(document_jobs.begin_part(job_id, 0, "active-worker"))
            document_jobs.recover_interrupted_jobs()
            self.assertEqual(document_jobs.get_job(job_id)["status"], "running")
            with billing._connect() as connection:
                connection.execute(
                    "UPDATE document_rewrite_jobs SET lease_expires_at=? WHERE job_id=?",
                    (time.time() - 1, job_id),
                )
            document_jobs.recover_interrupted_jobs()
            recovered = document_jobs.get_job(job_id)
            self.assertEqual(recovered["status"], "queued")
            self.assertEqual(recovered["sections"][0]["status"], "pending")
            document_jobs.pause_job(job_id)
            document_jobs.delete_job(job_id)


if __name__ == "__main__":
    unittest.main()

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PIL import Image

from coscene.db import DB
from coscene.indexer import Indexer
from coscene.search import local_search
from coscene.text_compute import MODEL


class PhotoTextTests(unittest.TestCase):
    def test_existing_photo_gets_searchable_text_and_reindex_invalidates_it(self):
        with tempfile.TemporaryDirectory() as directory:
            db = DB(Path(directory) / "index.db")
            try:
                pid = db.upsert_photo("sample.png", 1, 10, 1, 100, 100, None, [])
                query = np.zeros(512, dtype=np.float32)
                query[0] = 1
                self.assertEqual(local_search(db, keywords=["注意力"]), [])
                pending, = db.pending_text(MODEL)
                self.assertTrue(db.set_photo_text(pending, MODEL, "五大注意力（FocusedAttention）", query))
                self.assertEqual(local_search(db, keywords=["注意力"])[0]["photo_id"], pid)
                self.assertEqual(local_search(db, keywords=["Focused Attention"])[0]["photo_id"], pid)
                self.assertEqual(local_search(db, text_vec=query, text_model=MODEL)[0]["photo_id"], pid)
                self.assertEqual(local_search(db, text_vec=query, text_model="another-model"), [])
                self.assertEqual(db.pending_text(MODEL), [])
                self.assertEqual(db.upsert_photo("sample.png", 2, 20, 2, 100, 100, None, []), pid)
                self.assertFalse(db.set_photo_text(pending, MODEL, "stale", query))
                self.assertEqual(local_search(db, keywords=["注意力"]), [])
                self.assertEqual(local_search(db)[0]["photo_id"], pid)
            finally:
                db.conn.close()

    def test_library_progress_backfills_text_and_retries_failed_photo(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "media"
            media.mkdir()
            (root / "thumbs").mkdir()
            existing, blank, broken = (media / name for name in ("existing.png", "blank.png", "broken.png"))
            for path, color in ((existing, "white"), (blank, "black"), (broken, "red")):
                Image.new("RGB", (32, 32), color).save(path)
            cfg = SimpleNamespace(media=[media, media], data_dir=root, batch_size=2, offload="never")
            vec = np.eye(1, 512, dtype=np.float32)[0]
            text_compute = SimpleNamespace(model=MODEL, from_image=lambda raw: ("", None)
                                           if raw == blank.read_bytes() else ("文字", vec))
            db = DB(root / "index.db")
            try:
                st = existing.stat()
                pid = db.upsert_photo(str(existing), st.st_mtime, st.st_size, 1, 32, 32, None, [])
                st = broken.stat()
                error_pid = db.upsert_photo(str(broken), st.st_mtime, st.st_size, 1, 32, 32, None, [], error="failed")
                indexer = Indexer(cfg, db, None, None, text_compute)
                with patch.object(indexer, "_process_batch", wraps=indexer._process_batch) as process:
                    indexer._scan_once()
                    self.assertEqual(indexer.snapshot()["library"],
                                     {"enabled": True, "total": 3, "done": 2, "phase": None})
                    self.assertEqual([Path(item[0]) for item in process.call_args.args[0]], [blank])
                    self.assertEqual(db.photo_ocr(pid), "文字")
                    self.assertIsNone(db.photo_ocr(error_pid))

                    indexer.rescan()
                    self.assertTrue(indexer.snapshot()["rescan_pending"])
                    process.reset_mock()
                    indexer._scan_once(retry_errors=True)
                    self.assertEqual([Path(item[0]) for item in process.call_args.args[0]], [broken])
                    self.assertEqual(indexer.snapshot()["library"]["done"], 3)
                    self.assertEqual(db.photo_ocr(error_pid), "文字")
                    self.assertEqual(db.pending_text(MODEL), [])
            finally:
                db.conn.close()

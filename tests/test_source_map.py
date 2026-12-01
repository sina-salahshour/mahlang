import tempfile
import unittest
from pathlib import Path

from mah.preprocessor import preprocess


class SourceMapTests(unittest.TestCase):
    def test_import_mangling_and_synthetic_segment_boundaries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "lib.mh").write_text("export fn answer() { 42 }\n", encoding="utf-8")
            path = str(root / "main.mh")
            source = 'import lib from "lib.mh"\nprint("é", lib.answer(), 0..1)\n'
            pp = preprocess(path, source)

        self.assertEqual(pp.errors, [])
        self.assertTrue(any(segment.root_import is not None for segment in pp.segments))
        self.assertTrue(any(segment.src_length == 0 for segment in pp.segments))
        offsets = {-1, len(pp.text), len(pp.text) + 1}
        for segment in pp.segments:
            offsets.update((segment.start - 1, segment.start, segment.start + segment.length - 1))

        last = pp.segments[-1]
        for offset in sorted(offsets):
            segment = next((s for s in pp.segments if s.start <= offset < s.start + s.length), None)
            if segment is None:
                location = (last.path, last.src_offset + last.src_length)
            else:
                delta = min(offset - segment.start, segment.src_length - 1) if segment.src_length else 0
                location = (segment.path, segment.src_offset + delta)
            self.assertEqual(pp.map_to_source(offset), location, offset)
            self.assertIs(pp.root_import_for(offset), segment.root_import if segment else None, offset)

    def test_empty_source_map(self):
        pp = preprocess(None, "")
        self.assertEqual(pp.map_to_source(0), (pp.entry_path, 0))
        self.assertIsNone(pp.root_import_for(0))

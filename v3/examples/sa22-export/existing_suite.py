import io
import unittest

from export_rows import write_export


class ExportTests(unittest.TestCase):
    def test_empty_export_includes_header(self):
        stream = io.StringIO()
        write_export([], stream)
        self.assertEqual(stream.getvalue(), "name\n")

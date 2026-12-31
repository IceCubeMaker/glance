import unittest

from glance import repair


class RepairError(unittest.TestCase):
    def test_python_traceback(self):
        text = '''Traceback (most recent call last):
  File "a.py", line 5, in f
    boom()
NameError: name 'boom' is not defined'''
        e = repair.extract_error(text)
        self.assertEqual(e["file"], "a.py")
        self.assertEqual(e["line"], 5)
        self.assertEqual(e["kind"], "NameError")

    def test_file_line_message(self):
        e = repair.extract_error("src/main.rs:10:5: error[E0382]: borrow of moved value")
        self.assertEqual(e["file"], "src/main.rs")
        self.assertEqual(e["line"], 10)

    def test_signature_stable(self):
        a = repair.extract_error_signature("a.py:1: boom")
        b = repair.extract_error_signature("a.py:1: boom")
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()

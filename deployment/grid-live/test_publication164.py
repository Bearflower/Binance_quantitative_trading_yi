import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from ledger163 import publication_time
import unittest
class Cases(unittest.TestCase):
    def test_valid(self):
        for delay in [0,1,127,10000]:
            self.assertEqual(publication_time(100,100+delay,100,99,10100),100+delay)
    def test_reject(self):
        for row in [(100,99,100,90,200),(100,201,100,90,200),(100,10101,100,90,20000),
                    (100,101,101,90,200),(100,101,100,100,200),(100,101,100,102,200),
                    (100,101,100.,90,200),(100,True,100,90,200)]:
            with self.subTest(row=row),self.assertRaises(ValueError):publication_time(*row)
if __name__=='__main__':unittest.main()

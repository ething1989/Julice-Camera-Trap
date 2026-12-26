import unittest
from cadence import admit

class Cadence(unittest.TestCase):
    def test_jitter(self):
        for age in (592, 598.7, 599.999, 600, 603):
            ticks=[20+age]
            result=admit(20, lambda:ticks[-1],lambda d:ticks.append(ticks[-1]+d))
            self.assertEqual(result,max(620,20+age))

    def test_duplicate(self):
        for age in (0, 20, 300, 591):
            self.assertIsNone(admit(20,lambda:20+age,self.fail))
        self.assertIsNone(admit(20,lambda:619,lambda _:None))

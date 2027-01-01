import unittest
from adb_ramoops import summarize


class ResumeTrace(unittest.TestCase):
    def test_second_sleep_without_return(self):
        start = "R1PM 1 suspend begin state=3\nR1PM 2 armed irq=9 disabled=0 name=power\nR1PM 3 platform enter\n"
        clock = "R1PM 4 clock before cpccr=9a494410 cpcsr=f8000000\n"
        first = start + clock + clock.replace("before", "wake") + "R1PM 6 wake irq=9\nR1PM 7 suspend exit rc=0\n"
        result = summarize(first + first + start.replace("disabled=0", "disabled=1") + clock)
        self.assertNotIn("Cycle 1:", result)
        self.assertIn("Cycle 2: exit recorded", result)
        self.assertIn("Cycle 3: no exit recorded", result)
        self.assertIn("Wake IRQ configuration changed", result)
        self.assertIn("No return from low power recorded", result)

    def test_partial_log_and_old_format(self):
        self.assertIn("No R1PM", summarize("reboot"))
        self.assertIn("exit recorded", summarize("R1PM 1 suspend exit rc=0"))
        self.assertIn("No matching return", summarize("R1PM 1 suspend begin\nR1EV 1 + irq 5"))

    def test_pll_fields_and_source(self):
        log = ("R1PM 1 clock initial cpccr=9a494410 cpcsr=f8000000\n"
               "R1PM 2 pll initial apll=12345678 mpll=abcdef01\n"
               "R1PM 3 pll before apll=12345679 mpll=abcdef01\n"
               "R1PM 4 clock wake cpccr=aa494410 cpcsr=f8000000\n"
               "R1PM 5 pll wake apll=12355679 mpll=abcdef01\n")
        report = summarize(log)
        self.assertIn('initial APLL /1/2', report)
        self.assertIn('wake MPLL', report)
        self.assertNotIn('changed at before', report)
        self.assertIn('PLL parameters changed at wake', report)

import unittest
from adb_ramoops import summarize, timeline


class ResumeTrace(unittest.TestCase):
    def test_release_delays_and_charge(self):
        log = "".join(f"R1MIN ms={ms} {msg}\n" for ms, msg in [
            (20, "charge cw=1 attached=1"), (40, "charge vbus=0"),
            (100, "resume"), (110, "touch wait=1990"), (200, "sd wait=1900"),
            (350, "touch cancelled"), (2120, "sd released"),
            (4000, "resume"), (4100, "touch wait=1900")])
        report = summarize(log)
        self.assertIn("cw=charging", report)
        self.assertIn("touch cancelled after 240 ms", report)
        self.assertIn("sd released after 1920 ms", report)
        self.assertNotIn("touch released", report)
        self.assertNotIn("No R1PM", report)

    def test_device_isolation_evidence(self):
        log = ("R1PM 1 suspend begin state=3\nR1PM 2 + rails suspend dc=0f ldo=04\n"
               "R1HW boot_ms=100 isolation touch=1 sd=1 delay_ms=2000\n"
               "R1HW boot_ms=200 touch deferred ms=1900\n"
               "R1HW boot_ms=2100 touch released\n"
               "R1HW boot_ms=2101 + sd vmmc on\n")
        report = summarize(log)
        self.assertIn("PMIC: suspend dc=0f", report)
        self.assertIn("touch deferred at 200 ms", report)
        self.assertIn("sd: no deferral recorded", report)
        self.assertNotIn("sd: no deferral recorded", summarize(log.replace("sd=1", "sd=0")))

    def test_poll_window_excludes_idle_after_unblank(self):
        log = "".join(f"R1HW boot_ms={i} {msg}\n" for i, msg in enumerate([
            "idle-test mode=1", "+ display 0", "sleep arm tid=5", "+ poll tick_off=0",
            "+ ost irq=1", "- ost irq=1", "sleep expire tid=5", "idle-test end ost=1/1", "+ idle"]))
        report = summarize(log)
        self.assertIn("mode=1 poll_entries=1 idle_entries=0", report)
        self.assertIn("Timer IRQ: 4 + ost irq=1 | 5 - ost irq=1", report)
        self.assertIn("Display sleep: 2 sleep arm tid=5 | 6 sleep expire tid=5", report)

    def test_display_step_survives_idle_noise(self):
        log = "".join(f"R1HW boot_ms={i} {msg}\n" for i, msg in enumerate([
            "+ display 0", "panel reset low", "led red breathing brightness=12",
            "+ pwm apply ch=1", "+ idle tick_off=1 next_us=100", "- idle resched=1",
            "+ irq 1", "- irq 1", "switch a -> b"]))
        report = summarize(log)
        for expected in ["Unblank: no return recorded", "panel reset low", "LED: 2 led red",
                         "PWM: 3 + pwm apply", "Idle: 4 + idle"]:
            self.assertIn(expected, report)
        self.assertIn("returned after 90 ms", summarize(log + "R1HW boot_ms=90 - display 0 rc=0\n"))

    def test_post_exit_clock_does_not_hide_resume(self):
        log = ("R1PM 1 suspend begin state=3\nR1PM 2 suspend exit rc=0\n"
               "R1PM 3 mux switch target=100\nR1BOOT rsr=16\n")
        report = summarize(log)
        self.assertIn("exit recorded", report)
        self.assertIn("Current boot RSR: 00000010", report)

    def test_shared_time_and_blocked_task(self):
        log = ("R1HW boot_ms=12 blocked tid=5 audio\n"
               "R1WAKE boot_ms=10 input KEY_POWER\n"
               "R1WAKE boot_ms=13 main display sequence finished in 2ms\n")
        self.assertEqual([x[0] for x in timeline(log)], [10, 12, 13])
        self.assertIn("blocked tid=5", summarize(log))
        self.assertNotIn("no display completion", summarize(log))

    def test_player_cycles_are_independent_of_kernel_cycles(self):
        log = "R1PM 1 suspend begin state=3\nR1PM 2 suspend exit rc=0\n"
        log += "".join(f"R1WAKE main enter at unix {n}\nR1WAKE input key {n}\n" for n in range(3))
        result = summarize(log)
        self.assertIn("exit recorded", result)
        self.assertNotIn("key 0", result)
        self.assertIn("key 1", result)
        self.assertIn("key 2", result)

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

"""Prompt policy tests; never show dialogs or install startup entries."""

import unittest
from unittest.mock import Mock

from usb_prompt import PlugPrompt, is_hubx_interface


class UsbPromptTests(unittest.TestCase):
    def test_filters_known_usb_id(self):
        self.assertTrue(is_hubx_interface(r"\\?\USB#VID_C019&PID_B300&MI_00#unit"))
        self.assertFalse(is_hubx_interface(r"\\?\USB#VID_C019&PID_B100&MI_00#unit"))
        self.assertFalse(is_hubx_interface("USB keyboard"))

    def test_existing_monitor_does_not_prompt_or_start_duplicate(self):
        ask, start = Mock(), Mock()
        prompt = PlugPrompt(lambda: True, ask, start)
        self.assertEqual(prompt.arrived(["COM3"]), "already running")
        ask.assert_not_called()
        start.assert_not_called()

    def test_decline_is_remembered_until_reconnection(self):
        ask, start = Mock(side_effect=[False, True]), Mock()
        prompt = PlugPrompt(lambda: False, ask, start)
        self.assertEqual(prompt.arrived(["COM3"]), "declined")
        self.assertEqual(prompt.arrived(["COM3"]), "ignored")
        start.assert_not_called()
        prompt.removed()
        self.assertEqual(prompt.arrived(["COM3"]), "started")
        start.assert_called_once_with("COM3")

    def test_multiple_devices_require_explicit_manual_choice(self):
        ask, start = Mock(), Mock()
        prompt = PlugPrompt(lambda: False, ask, start)
        self.assertIn("multiple", prompt.arrived(["COM3", "COM4"]))
        ask.assert_not_called()
        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()

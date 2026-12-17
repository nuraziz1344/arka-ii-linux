# SPDX-License-Identifier: GPL-3.0-or-later
import tempfile
import unittest
from pathlib import Path

import arka_ctl


class TestArkaCtl(unittest.TestCase):
    def test_battery_packet(self):
        pkt = arka_ctl.build_battery_packet()
        self.assertEqual(len(pkt), 33)
        self.assertEqual(pkt[:5], bytes([0x05, 0x24, 0xFA, 0x48, 0x00]))
        self.assertTrue(all(b == 0 for b in pkt[5:]))

    def test_battery_decode_live_sample(self):
        resp = bytes.fromhex(
            "05 6f fa 48 c4 03 00 00 01 fb 05 00 00 00 00 00 "
            "00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00"
        )
        info = arka_ctl.decode_battery(resp)
        self.assertFalse(info["sleeping"])
        self.assertFalse(info["charging"])
        self.assertEqual(info["voltage_mv"], 3976)
        self.assertEqual(info["percentage"], 70)

    def test_battery_decode_sleeping_and_charging(self):
        sleep_resp = bytes([0x05, 0x00, 0xFA, 0x48, 0x00, 0x00, 0x00, 0x00])
        self.assertTrue(arka_ctl.decode_battery(sleep_resp)["sleeping"])

        chg_resp = bytes([0x05, 0x00, 0xFA, 0x48, 0xFF, 0x03, 0x01, 0x00])
        chg_info = arka_ctl.decode_battery(chg_resp)
        self.assertTrue(chg_info["charging"])
        self.assertEqual(chg_info["percentage"], 100)

    def test_decode_status_event_0x49(self):
        # rx[7] uses 1-based LED slot (3 = breathing)
        resp = bytes([0x05, 0x00, 0xFA, 0x49, 0x00, 0x01, 0x03, 0x03]) + bytes(25)
        ev = arka_ctl.decode_status_event(resp)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["profile"], 0)
        self.assertEqual(ev["dpi_stage"], 1)
        self.assertEqual(ev["poll_rate_hz"], 1000)
        self.assertEqual(ev["led_mode"], "breathing")
        # Non-0x49 packet returns None
        self.assertIsNone(arka_ctl.decode_status_event(bytes([0x05, 0x00, 0xFA, 0x48, 0, 0, 0, 0])))

    def test_encode_dpi_33252_factory_and_high_range(self):
        # Factory stages: 400, 800, 1200, 1600, 2400, 3600 (hi=0x00)
        expected = {
            100: (0x02, 0x00),
            400: (0x08, 0x00),
            800: (0x12, 0x00),
            1200: (0x1B, 0x00),
            1600: (0x24, 0x00),
            2400: (0x37, 0x00),
            3600: (0x53, 0x00),
            5000: (0x73, 0x00),
            # High range (5200..10000, 200-DPI step, hi=0x01)
            5200: (0x3B, 0x01),
            10000: (0x73, 0x01),
        }
        for dpi, pair in expected.items():
            self.assertEqual(arka_ctl.encode_dpi_33252(dpi), pair, f"Mismatch for {dpi} DPI")
        # Snapping and clamping
        self.assertEqual(arka_ctl.snap_dpi(50), 100)
        self.assertEqual(arka_ctl.snap_dpi(5250), 5200)
        self.assertEqual(arka_ctl.snap_dpi(5350), 5400)
        self.assertEqual(arka_ctl.snap_dpi(16000), 10000)

    def test_button_map_packets_preserve_scroll(self):
        pkts = arka_ctl.build_button_map_packets()
        self.assertEqual(len(pkts), 7)
        # Header chunk: offset 0x00, len 2, tag D1, payload [0x0A, 0x00]
        self.assertEqual(pkts[0][2:10], bytes([0xFA, 0x03, 0x00, 0x00, 0x02, 0xD1, 0x0A, 0x00]))
        # Chunk 1 (offset 0x02): buttons 0..5 (Left/Right/Mid/Back/Fwd/SideBack)
        self.assertEqual(pkts[1][2:8], bytes([0xFA, 0x03, 0x02, 0x00, 0x18, 0xD2]))
        self.assertEqual(pkts[1][8:12], bytes([0x81, 0x00, 0x00, 0x00]))
        self.assertEqual(pkts[1][12:16], bytes([0x82, 0x00, 0x00, 0x00]))
        self.assertEqual(pkts[1][16:20], bytes([0x83, 0x00, 0x00, 0x00]))
        # Chunk 2 (offset 0x1A): slot 6 (0x84) + slot 7 DPI Loop (0x9F)
        self.assertEqual(pkts[2][2:8], bytes([0xFA, 0x03, 0x1A, 0x00, 0x18, 0xD2]))
        self.assertEqual(pkts[2][8:16], bytes([0x84, 0x00, 0x00, 0x00, 0x9F, 0x00, 0x00, 0x00]))
        # Chunk 4 (offset 0x4A): ends with slot 0x16 (Scroll Up 0x8B) & slot 0x17 (Scroll Down 0x8C)
        self.assertEqual(pkts[4][2:8], bytes([0xFA, 0x03, 0x4A, 0x00, 0x18, 0xD2]))
        self.assertEqual(pkts[4][24:32], bytes([0x8B, 0x00, 0x00, 0x00, 0x8C, 0x00, 0x00, 0x00]))
        # Trailer 0x62 FF FF FF FF and end 0x7F D3 1A
        self.assertEqual(pkts[5][2:12], bytes([0xFA, 0x03, 0x62, 0x00, 0x04, 0xD2, 0xFF, 0xFF, 0xFF, 0xFF]))
        self.assertEqual(pkts[6][2:9], bytes([0xFA, 0x03, 0x7F, 0x00, 0x01, 0xD3, 0x1A]))

    def test_commit_packets(self):
        pkts = arka_ctl.build_commit_packets()
        self.assertEqual(len(pkts), 5)
        self.assertEqual([p[5] for p in pkts], [0x04, 0x01, 0x02, 0x08, 0x10])
        for pkt, mask in zip(pkts, (0x04, 0x01, 0x02, 0x08, 0x10)):
            expected_chk = (0xFA + 0x40 + 0xF3 + mask) & 0xFF ^ 0x66
            self.assertEqual(pkt[:6], bytes([0x05, expected_chk, 0xFA, 0x40, 0xF3, mask]))

    def test_full_sync_sequence_structure_and_checksums(self):
        pkts = arka_ctl.build_full_sync_packets()
        # 1 (46 00) + 2 (01) + 7 (03) + 8 (02) + 5 (04) + 5 (40 F3) + 1 (46 01) = 29 packets
        self.assertEqual(len(pkts), 29)
        for pkt in pkts:
            self.assertEqual(len(pkt), 33)
            self.assertEqual(pkt[0], 0x05)
            self.assertEqual(pkt[2], 0xFA)
            expected_chk = (sum(pkt[2:8]) & 0xFF) ^ 0x66
            self.assertEqual(pkt[1], expected_chk)

        self.assertEqual(pkts[0][3:5], bytes([0x46, 0x00]))
        self.assertEqual([p[3] for p in pkts[1:3]], [0x01, 0x01])
        self.assertEqual([p[3] for p in pkts[3:10]], [0x03] * 7)
        self.assertEqual([p[3] for p in pkts[10:18]], [0x02] * 8)
        self.assertEqual([p[3] for p in pkts[18:23]], [0x04] * 5)
        self.assertEqual([p[3] for p in pkts[23:28]], [0x40] * 5)
        self.assertEqual([p[5] for p in pkts[23:28]], [0x04, 0x01, 0x02, 0x08, 0x10])
        self.assertEqual(pkts[28][3:5], bytes([0x46, 0x01]))

        # Verify default general config: active DPI stage 1 (800), poll 1000Hz (0x03), LED slot 3 (breathing)
        gen = pkts[1]
        self.assertEqual(gen[8:13], bytes([1, 1, 1, 1, 1]))
        self.assertEqual(gen[19:24], bytes([3, 3, 3, 3, 3]))
        self.assertEqual(gen[24:27], bytes([0x1F, 0x01, 0x03]))

        # Verify default 6 DPI stages encoded for 33252: 400, 800, 1200, 1600, 2400, 3600
        expected_lo = [0x08, 0x12, 0x1B, 0x24, 0x37, 0x53]
        expected_offsets = [0x01, 0x06, 0x0B, 0x10, 0x15, 0x1A]
        for pkt, offset, lo in zip(pkts[11:17], expected_offsets, expected_lo):
            self.assertEqual(pkt[4], offset)
            self.assertEqual(pkt[8:13], bytes([0x01, lo, 0x00, lo, 0x00]))

    def test_active_stage_only_changes_stage_bytes(self):
        base = arka_ctl.build_full_sync_packets()[1]
        for stage in range(6):
            gen = arka_ctl.build_full_sync_packets(active_dpi_stage=stage)[1]
            self.assertEqual(gen[8:13], bytes([stage] * 5))
            self.assertEqual(gen[13], 0x00)  # payload[5] must stay 0x00
            self.assertEqual(gen[25], stage)
            self.assertEqual(gen[1], (sum(gen[2:8]) & 0xFF) ^ 0x66)
            # everything except stage bytes matches the default packet
            keep = [i for i in range(33) if i not in (1, 8, 9, 10, 11, 12, 25)]
            self.assertEqual([gen[i] for i in keep], [base[i] for i in keep])

    def test_default_general_payload_head_locked(self):
        gen = arka_ctl.build_full_sync_packets()[1]
        self.assertEqual(gen[8:14], bytes([1, 1, 1, 1, 1, 0]))

    def test_single_command_builders_emit_full_safe_session(self):
        dpi_pkts = arka_ctl.build_dpi_packets(5200, stage=2)
        self.assertEqual(len(dpi_pkts), 29)
        # Stage 2 is pkts[13] -> 5200 DPI = (0x3B, 0x01)
        self.assertEqual(dpi_pkts[13][8:13], bytes([0x01, 0x3B, 0x01, 0x3B, 0x01]))

        led_pkts = arka_ctl.build_led_packets("steady", (0x11, 0x22, 0x33), brightness=4, speed=5)
        self.assertEqual(len(led_pkts), 29)
        # Slot 2 (steady) inside LED chunk 0 (pkts[18]) at offset 8 -> pkt[16:24]
        self.assertEqual(led_pkts[18][16:24], bytes([0x80, 0x11, 0x22, 0x33, 0x01, 0x00, 0x02, 0x04]))

        poll_pkts = arka_ctl.build_pollrate_packets(500)
        self.assertEqual(len(poll_pkts), 29)
        self.assertEqual(poll_pkts[1][19:24], bytes([0x02, 0x02, 0x02, 0x02, 0x02]))

    def test_config_store_factory_defaults_and_roundtrip(self):
        import arka_gui

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "settings.json"
            store = arka_gui.ConfigStore(cfg_path)
            self.assertEqual(store.data["active_profile"], 0)
            self.assertEqual(store.data["poll_rate"], 1000)
            prof0 = store.get_profile(0)
            self.assertEqual(prof0["dpi_stages"], [400, 800, 1200, 1600, 2400, 3600])
            self.assertEqual(prof0["active_dpi_stage"], 1)
            self.assertEqual(prof0["led"]["mode"], "breathing")

            store.data["active_profile"] = 2
            store.data["poll_rate"] = 500
            store.get_profile(2)["dpi_stages"] = [400, 800, 1600, 2400, 5200, 10000]
            store.get_profile(2)["active_dpi_stage"] = 4
            store.save()

            reloaded = arka_gui.ConfigStore(cfg_path)
            self.assertEqual(reloaded.data["active_profile"], 2)
            self.assertEqual(reloaded.data["poll_rate"], 500)
            self.assertEqual(reloaded.get_profile(2)["dpi_stages"], [400, 800, 1600, 2400, 5200, 10000])
            self.assertEqual(reloaded.get_profile(2)["active_dpi_stage"], 4)

            cfg_path.write_text("{corrupt json", encoding="utf-8")
            fallback = arka_gui.ConfigStore(cfg_path)
            self.assertEqual(fallback.data["active_profile"], 0)
            self.assertEqual(fallback.get_profile(0)["dpi_stages"], [400, 800, 1200, 1600, 2400, 3600])


if __name__ == "__main__":
    unittest.main()

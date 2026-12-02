import struct
import unittest

from tools.verify_avc_playback_input import MOVIE_CLOCK_POINTS, PlayerBatch, movie_clock_report, movie_lcd_samples, scaled_plane


class PlayerBatchTests(unittest.TestCase):
    def test_movie_clock_requires_the_original_notification_before_the_player_resumes(self):
        notify, complete, resume = MOVIE_CLOCK_POINTS
        tick = (notify, 0x43040403)
        report = movie_clock_report([tick, tick, (complete, 1), (resume, 0)])
        self.assertEqual(report['notifications'], 2)
        for events in ([(notify, 0), (complete, 1), (resume, 0)],
                       [(complete, 1), tick, (resume, 0)], [tick, (complete, 1)]):
            with self.assertRaises(ValueError):
                movie_clock_report(events)

    def test_lcd_samples_use_video_rows_and_interleaved_chroma(self):
        y_size = 720 * 400
        frame = bytearray([16]) * y_size + bytearray([128]) * (y_size // 2)
        frame[24 * 720] = 235
        frame[y_size + 12 * 720 + 4:y_size + 12 * 720 + 6] = bytes([255, 128])
        samples = movie_lcd_samples(frame)
        self.assertEqual(samples[:6], bytes([255, 255, 255, 0, 0, 255]))
        self.assertEqual(samples[6:], bytes(14400 * 3 - 6))

    def test_scaled_plane_uses_pixel_centres_and_skips_stride_padding(self):
        class Plane(bytearray):
            width, height, line_size = 6, 4, 8

        plane = Plane(range(32))
        self.assertEqual(scaled_plane(plane, 2, 2), bytes([9, 12, 25, 28]))

    def test_native_record_reuse_and_order(self):
        batch = PlayerBatch()
        record = 0x5000
        size = 1920 * 1088 * 3 // 2
        addresses = [0xa3398000, 0xa3695000, 0xa3992000]
        frames = [dict(address=hex(addr), frame=i) for i, addr in enumerate(addresses, 1)]
        memory = {0xc1811058: b'\x02'}

        class Remote:
            def memory(self, addr, count):
                value = memory[addr]
                assert len(value) == count
                return value

        remote = Remote()
        for luma in addresses:
            memory[0x1004] = struct.pack('<3I', size, luma, luma + 1920 * 1088)
            batch.observe(remote, dict(r15=hex(batch.store), r2='1000', r3=hex(record)))
            memory[record + 0x30] = struct.pack('<I', luma)
            memory[record + 0x34] = struct.pack('<I', size)
            batch.observe(remote, dict(r15=hex(batch.stored), r2=hex(record)))
        batch.observe(remote, dict(r15=hex(batch.finished), r6='3'))
        self.assertEqual([f['frame'] for f in batch.verify(frames)], [1, 2, 3])
        with self.assertRaisesRegex(ValueError, 'incorrect picture'):
            batch.verify(frames[::-1])

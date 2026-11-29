"""Exercise the capture tool's return-to-body sequence without opening a device."""
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

TOOLS = Path(__file__).resolve().parents[1] / 'tools'
sys.path.insert(0, str(TOOLS))
spec = importlib.util.spec_from_file_location('live_capture_test_subject', TOOLS / 'verify_live_capture_usb.py')
capture = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, ptp_timing=Mock()):
    spec.loader.exec_module(capture)


class ReturnToBodyTest(unittest.TestCase):
    def test_wait_for_body_transitions_before_releasing_control(self):
        state = dict(selector=0, live=0, remote=False, application=False, recorded=False)
        pending = {}
        busy_replies = []

        def request(dev, op, params=(), read=True):
            if op == 0x1014:
                key, = params
                name = {capture.SELECTOR: 'selector', capture.LIVE: 'live',
                        capture.MOVIE_BLOCK: 'blocked'}[key]
                if name == 'live' and pending.get(name) == 0 and not busy_replies:
                    busy_replies.append(key)
                    return capture.BUSY, b'', 0
                value = state.get(name, 0 if state['application'] else 1 << 14)
                # A successful command acknowledgement can precede readback.
                if name in pending:
                    state[name] = pending.pop(name)
                data = dict(property=hex(key), current=value, writable=state['remote'], allowed=[0, 1])
            elif op == 0x90c2:
                if not params[0]:
                    self.assertEqual(state['selector'], 0)
                    self.assertNotIn('selector', pending)
                state['remote'] = bool(params[0])
                data = None
            elif op == 0x9435:
                if not params[0]:
                    self.assertEqual(state['live'], 0)
                    self.assertNotIn('live', pending)
                state['application'] = bool(params[0])
                data = None
            elif op in (0x9201, 0x9202):
                pending['live'] = int(op == 0x9201)
                data = None
            elif op == 0x920b:
                state['recorded'] = True
                data = None
            else:
                data = {0x1001: None, 0x1004: [1], 0x1007: [7] if state['recorded'] else [],
                        0x920a: None, 0x1008: (0, 4, 'DSC_0001.MOV'), 0x1009: b'clip'}[op]
            return capture.OK, data, 0

        identity = dict(model='Z 30', firmware='V1.20', operations=['0x9435'])
        with patch.object(capture, 'device_info', return_value=identity), \
                patch.object(capture, 'scalar_descriptor', side_effect=lambda value: value), \
                patch.object(capture.ptp, 'handles', side_effect=list), \
                patch.object(capture.ptp, 'object_info', side_effect=lambda value: value), \
                patch.object(capture.ptp, 'mtp', side_effect=request), \
                patch.object(capture, 'set_selector', side_effect=lambda dev, value: pending.update(selector=value)), \
                patch.object(capture.time, 'sleep'):
            report = {}
            self.assertEqual(capture.verify(None, report), ('DSC_0001.MOV', '.mov', b'clip'))
            self.assertEqual(report['cleanup_errors'], [])
            self.assertEqual(busy_replies, [capture.LIVE])
            self.assertFalse(state['remote'])

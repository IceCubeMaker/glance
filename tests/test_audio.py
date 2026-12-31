import tempfile
import wave
import unittest
from pathlib import Path

from glance import audio


def make_wav(path, samples, rate=44100, nch=1, sw=2):
    with wave.open(str(path), 'wb') as wf:
        wf.setnchannels(nch)
        wf.setsampwidth(sw)
        wf.setframerate(rate)
        import struct
        fmt = {1:'b',2:'h',4:'i'}[sw]
        data = struct.pack('<' + fmt*len(samples), *samples)
        wf.writeframes(data)


class Audio(unittest.TestCase):
    def test_edge_click_detected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)/'a.wav'
            # loud start/end
            make_wav(p, [20000, 100, 0, 0, 100, 20000])
            r = audio.analyze_wav(p)
            self.assertFalse(r['ok'])
            self.assertTrue(any(x['kind']=='audio-edge-click' for x in r['problems']))

    def test_clean_wav_ok(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)/'a.wav'
            make_wav(p, [0, 0, 100, 200, 100, 0, 0])
            r = audio.analyze_wav(p)
            # may warn about leading silence depending, but not edge click
            self.assertFalse(any(x['kind']=='audio-edge-click' for x in r['problems']))


if __name__ == '__main__':
    unittest.main()

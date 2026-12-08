"""Exercise the production C estimator with synthetic loads and interference."""
import ctypes as c
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import numpy as np


class Frame(c.Structure):
    _fields_ = [('timestamp_us', c.c_uint64), ('channel', c.c_int32 * 8)]


class Quality(c.Structure):
    _fields_ = [('nominal', c.c_double * 8), ('voltage', c.c_double * 8),
                ('valid', c.c_uint8), ('clipped', c.c_uint8), ('reasons', c.c_uint16 * 8),
                ('stability', c.c_double * 8), ('uncertainty', c.c_double * 8),
                ('noise', c.c_double * 8), ('frequency', c.c_double), ('mains', c.c_double)]


@unittest.skipUnless(shutil.which('gcc'), 'gcc required')
class ImpedanceQualityMathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        root = Path(__file__).resolve().parents[1]
        target = Path(cls.folder.name) / 'impedance.dll'
        subprocess.run(['gcc', '-O2', '-std=c11', '-Wall', '-Wextra', '-Werror', '-shared',
                        '-I'+str(root/'components/eeg_acq/include'),
                        str(root/'components/eeg_acq/eeg_impedance_math.c'), '-lm', '-o', str(target)],
                       check=True, capture_output=True)
        cls.dll = c.CDLL(str(target))
        cls.fn = cls.dll.eeg_impedance_analyze
        cls.fn.argtypes = [c.POINTER(Frame), c.c_uint16, c.POINTER(Frame), c.c_uint16,
                           c.c_uint8, c.c_double, c.POINTER(Quality)]
        cls.fn.restype = c.c_bool

    @classmethod
    def tearDownClass(cls):
        import _ctypes
        _ctypes.FreeLibrary(cls.dll._handle)
        cls.folder.cleanup()

    def samples(self, contact=10000., mains=50., noise=0., phase=.3, period=1000.,
                current=24., excite=True, contamination=0., jitter=False, unstable=False):
        omega = 2*np.pi*(1e6/(period*32))
        nominal = 1/np.hypot(1/(contact+4990), omega/(2*np.pi)*2*np.pi*4.7e-9)
        result = []
        for count, start, on in ((640, 0, False), (1280, 960, excite)):
            indices = np.arange(count)
            t = (indices+start)*period/1e6
            signal = .05+.02*t+.003*t*t
            signal += noise*np.sin(2*np.pi*mains*t+phase)
            for harmonic, ratio in ((2,.5),(3,.03),(4,.06),(6,.02),(8,.01)):
                signal += noise*ratio*np.sin(2*np.pi*mains*harmonic*t+phase*harmonic+.1)
            signal += contamination*np.cos(omega*t+.2)
            if on:
                injected = current*1e-9*4/np.pi*nominal*np.cos(omega*t-.19)
                if unstable: injected[320:640] *= -1
                signal += injected
            codes = np.rint(signal/(4.5/(12*8388607))).clip(-8388608,8388607).astype(np.int32)
            data = (Frame*count)()
            offsets = np.rint(12*np.sin(indices*1.7)).astype(int) if jitter else np.zeros(count,dtype=int)
            for n in range(count):
                data[n].timestamp_us = 1000000+int(round((n+start)*period))+int(offsets[n])
                data[n].channel[:] = [int(codes[n])]*8
            result.append(data)
        return result,nominal

    def analyze(self, arrays, mask=0xff, current=24.):
        result = Quality()
        self.assertTrue(self.fn(arrays[0],640,arrays[1],1280,mask,current,c.byref(result)))
        return result

    def test_known_loads_and_mains_frequency_phase(self):
        for contact in (10000.,30000.,47000.,100000.):
            for mains, phase in ((49.,.2),(49.96,1.1),(50.,2.7),(50.4,4.4),(51.,5.5)):
                with self.subTest(contact=contact,mains=mains,phase=phase):
                    arrays,expected = self.samples(contact,mains,.01,phase)
                    r = self.analyze(arrays)
                    self.assertEqual(r.valid,0xff, (list(r.reasons),list(r.uncertainty),r.mains))
                    self.assertLess(abs(r.nominal[0]/expected-1),.05)

    def test_no_noise_clock_offset_jitter_and_low_current(self):
        for current in (6.,24.):
            arrays, expected = self.samples(current=current,period=1002.,jitter=True)
            r = self.analyze(arrays,current=current)
            self.assertEqual(r.valid,0xff,list(r.reasons))
            self.assertLess(abs(r.nominal[0]/expected-1),.01)
            self.assertAlmostEqual(r.frequency,1e6/(1002*32),delta=.001)

    def test_nondriven_channel_response_against_localized_injection(self):
        (bg, driven), expected = self.samples(noise=.001, mains=49.95)
        (_, quiet), _ = self.samples(noise=.001, mains=49.95, excite=False)
        # CH3 driven, CH2 receives a coupled copy; six quiet witnesses retain mains only.
        for sample, bare in zip(driven, quiet):
            for ch in (0,3,4,5,6,7): sample.channel[ch]=bare.channel[ch]
        fit=self.dll.eeg_impedance_analyze_observed
        fit.argtypes=[c.POINTER(Frame),c.c_uint16,c.POINTER(Frame),c.c_uint16,c.c_uint8,c.c_uint8,c.c_double,c.POINTER(Quality)]
        fit.restype=c.c_bool
        r=Quality(); self.assertTrue(fit(bg,640,driven,1280,255,1,24.,c.byref(r)))
        self.assertEqual(r.valid,0x06,list(r.reasons))
        self.assertAlmostEqual(r.nominal[2]/expected,1.,delta=.015)
        self.assertAlmostEqual(r.voltage[1]/r.voltage[2],1.,delta=.01)

    def test_current_tolerance_is_not_mistaken_for_absolute_calibration(self):
        import sys
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
        from tools.p300_impedance import ImpedanceCalibration
        calibration=ImpedanceCalibration.default()
        for actual in (19.2,28.8):
            arrays,expected=self.samples(contact=30000.,current=actual)
            r=self.analyze(arrays,current=24.)
            self.assertEqual(r.valid,0xff)
            self.assertAlmostEqual(r.nominal[0]/expected,actual/24.,delta=.001)
            lo=calibration.estimate(0,r.nominal[0]/1.2).display_ohm
            hi=calibration.estimate(0,r.nominal[0]/.8).display_ohm
            self.assertLessEqual(lo,30001.)
            self.assertGreaterEqual(hi,29999.)
        self.assertFalse(any(ch.calibrated for ch in calibration.channels))

    def test_per_channel_saturation_and_untested_channel_isolation(self):
        arrays,_ = self.samples(noise=.01)
        for frames in arrays:
            for frame in frames: frame.channel[7] = 8388607
        r = self.analyze(arrays)
        self.assertEqual(r.valid,0x7f)
        self.assertEqual(r.clipped,0x80)
        self.assertTrue(r.reasons[7]&2)
        r = self.analyze(arrays,mask=0x3f)
        self.assertEqual(r.valid,0x3f)
        self.assertEqual(r.clipped,0)

    def test_rejects_missing_signal_same_frequency_background_and_instability(self):
        for arguments, reason in ((dict(excite=False),4), (dict(contamination=.005),16), (dict(unstable=True),8)):
            arrays,_ = self.samples(**arguments)
            r=self.analyze(arrays)
            self.assertEqual(r.valid,0)
            self.assertTrue(r.reasons[0]&reason,list(r.reasons))

    def test_gap_cannot_be_accepted_as_low_impedance(self):
        arrays,_ = self.samples()
        for n in range(500,1280): arrays[1][n].timestamp_us += 1000
        r=self.analyze(arrays)
        self.assertEqual(r.valid,0)
        self.assertEqual(r.reasons[0],32)


if __name__ == '__main__':
    unittest.main()

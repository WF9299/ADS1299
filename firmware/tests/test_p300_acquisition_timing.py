"""Exercise production acquisition C with a simulated blocking UART clock.

Checks runtime side effects and counter/recovery behavior, not board timing.
"""
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from test_p300_bias_hardware import function_body

ROOT = Path(__file__).resolve().parents[1]

CASES = r'''
int main(void) {
    s_first_frame_logged=false; /* same startup reset as eeg_acq_start */
    if (setjmp(done)==0) acq_task(NULL);
    eeg_acq_stats_t stats;
    eeg_acq_get_stats(&stats);
    assert(stats.acquired_count==pushed && stats.drdy_count==s_drdy_isr_count);
    assert(pushed>0 && s_next_seq==pushed && stats.buffered==0);
    assert(health_resets==1);
    if (HOST_EXPECT_DIAGNOSTICS) {
        assert(first_logs==1 && periodic_logs>=6 && health_reads>=3);
        assert(max_sample_interval>=12000 && stats.missed_drdy>0);
    } else {
        assert(periodic_logs==0 && first_logs==0 && health_reads==0);
        if (HOST_CASE==0) {
            assert(pushed==21*HOST_RATE && stats.missed_drdy==0);
            assert(max_sample_interval==1000000/HOST_RATE);
        }
    }
    if (HOST_CASE==1) assert(stats.spi_fail==1 && s_bad_status_frames==1 && warnings==1);
    if (HOST_CASE==2) assert(stats.spi_fail==1 && s_bad_status_frames==0);
    if (HOST_CASE==3) assert(restarts==1 && stats.reinit_count==1);
    if (HOST_CASE==4) {
        assert(stats.torn_frames==1 && stats.spi_fail==1 && stats.missed_drdy==1);
        assert(stats.low_level_recovery==0 && warnings==0 && pending_notifications==0);
        assert(s_drdy_isr_count - pushed == 2U);
    }
    if (HOST_CASE==5) {
        assert(stats.torn_frames==1 && stats.spi_fail==1 && stats.missed_drdy==0);
        assert(stats.low_level_recovery==1 && warnings==0 && pending_notifications==0);
        assert(s_drdy_isr_count - pushed == 1U);
    }
    printf("PASS rate=%d diag=%d case=%d samples=%u max_interval_us=%u missed=%u\n",
           HOST_RATE,P300_LOG_ACQ_STATS,HOST_CASE,pushed,(unsigned)max_sample_interval,stats.missed_drdy);
    return 0;
}
'''


@unittest.skipUnless(shutil.which("gcc"), "Host GCC required")
class AcquisitionTimingTests(unittest.TestCase):
    def compile_run(self, *, rate=1000, diagnostics=None, case=0, config="app_config.h"):
        header = ROOT / "components/app_config/include" / config
        if not header.exists():
            header = header.with_name("app_config.example.h")
        if diagnostics is None:
            match = re.search(r'^#define\s+P300_LOG_ACQ_STATS\s+(\d+)\s*$',
                              header.read_text(encoding="utf8"), re.M)
            self.assertIsNotNone(match)
            diagnostics = int(match[1])
        acquire = (ROOT / "components/eeg_acq/eeg_acq.c").read_text(encoding="utf8")
        code = (ROOT / "tests/fixtures/acquisition_timing.c").read_text(encoding="utf8")
        for name in ("eeg_acq_get_stats", "reset_drdy_health_window", "log_drdy_health",
                     "capture_sample", "acq_task"):
            code += "\n" + function_body(acquire, name)
        code += CASES
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "esp_err.h").write_text(
                '#pragma once\ntypedef int esp_err_t;\n#define ESP_OK 0\n#define ESP_FAIL -1\n', encoding="utf8")
            (folder / "driver").mkdir()
            (folder / "driver/gpio.h").write_text('#pragma once\ntypedef int gpio_num_t;\n', encoding="utf8")
            source = folder / "timing.c"
            source.write_text(code, encoding="utf8")
            binary = folder / "timing.exe"
            command = ["gcc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-Wno-unused-function",
                       f"-DP300_LOG_ACQ_STATS={diagnostics}", f"-DHOST_RATE={rate}",
                       f"-DHOST_EXPECT_DIAGNOSTICS={int(diagnostics == 1 and config == 'explicit')}",
                       f"-DHOST_CASE={case}", "-I" + str(folder)]
            command += ["-I" + str(ROOT / path) for path in (
                "components/ads1299/include", "components/board_config/include", "components/eeg_acq/include")]
            command += [str(source), str(ROOT / "components/eeg_acq/eeg_drdy_health.c"), "-o", str(binary)]
            built = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("PASS rate=", result.stdout)

    def test_production_and_example_defaults_keep_sampling_across_5s_boundaries(self):
        for config in ("app_config.h", "app_config.example.h"):
            for rate in (250, 500, 1000):
                with self.subTest(config=config, rate=rate):
                    self.compile_run(config=config, rate=rate)

    def test_explicit_diagnostics_negative_control_reproduces_blocking(self):
        self.compile_run(diagnostics=1, config="explicit")

    def test_bad_frame_warning_and_failure_counter_remain(self):
        self.compile_run(case=1)

    def test_spi_failure_counter_remains(self):
        self.compile_run(case=2)

    def test_missing_drdy_still_restarts_stream(self):
        self.compile_run(case=3)

    def test_mid_transfer_drdy_torn_frame_is_dropped_and_stale_notify_cleared(self):
        self.compile_run(case=4)

    def test_post_sclk_drdy_edge_drops_suspect_frame_and_reads_fresh_frame(self):
        self.compile_run(case=5)

"""Cold boot regressions: unchanged production C with simulated GPIO/SPI/RTOS.

These verify sequencing, recovery and ownership; they cannot measure real rails.
"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from test_p300_bias_hardware import function_body

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures"
SDK_HEADERS = ("driver/gpio.h", "driver/spi_master.h", "esp_check.h", "esp_err.h",
               "esp_log.h", "esp_rom_sys.h", "freertos/FreeRTOS.h", "freertos/task.h", "app_config.h")

DRIVER_CASES = r"""
int main(int argc,char **argv) {
    assert(argc==2);int which=atoi(argv[1]);
    board_config_t board=board_default_config();ads1299_config_t cfg=ads1299_default_config(&board);
    if(which==0) {assert(cfg.spi_clock_hz==3000000);assert(ads1299_init(&cfg)==ESP_OK);assert(now_us>=522000);}
    if(which==1) {
        for(unsigned kind=1;kind<=3;kind++) {id_kind=kind;
            for(unsigned i=0;i<30;i++) {assert(ads1299_init(&cfg)==ESP_ERR_INVALID_RESPONSE);assert(!s_initialized);}
        }
        id_kind=0;assert(ads1299_init(&cfg)==ESP_OK);
        assert(bus_calls==1 && add_calls==1 && devices==1);
    }
    if(which==2) {
        const unsigned faults[]={F_GPIO,F_BUS,F_ADD,F_TRANSFER};
        fault=faults[HOST_FAULT];budget=1;
        assert(ads1299_init(&cfg)!=ESP_OK && !s_initialized);
        assert(ads1299_init(&cfg)==ESP_OK && s_initialized);
        assert(devices==1 && bus_calls<=2 && add_calls<=2);
    }
    if(which==3) {
        foreign_bus=true;assert(ads1299_init(&cfg)==ESP_ERR_INVALID_STATE);
        assert(!s_spi_bus_owned && !s_spi && add_calls==0);
        foreign_bus=false;assert(ads1299_init(&cfg)==ESP_OK);
        assert(devices==1);
    }
    if(which==4) {
        fault=F_ADD;budget=1;assert(ads1299_init(&cfg)!=ESP_OK);
        ads1299_config_t changed=cfg;changed.board.ads_cs=11;
        assert(ads1299_init(&changed)==ESP_ERR_INVALID_STATE);
        assert(ads1299_init(&cfg)==ESP_OK && devices==1);
    }
    puts("PASS startup driver");return 0;
}
"""

ACQUISITION_CASES = r"""
static void assert_failed_start(void) {
    assert(!s_running && !s_gain_verified && !s_normal_bias_verified && !s_task);
    assert(tasks==0 && isrs==0 && monitors==0 && !converting);
}
static void assert_ready(void) {
    assert(s_running && s_gain_verified && s_normal_bias_verified);
    assert(tasks==1 && isrs==1 && monitors==1 && frames>=2);
    assert(s_next_seq==0 && s_write_index==0 && s_stats.acquired_count==0);
    assert(s_normal_rate==1000 && s_normal_channel_mask==255 && s_normal_gain==12);
}
static void waiting_observer(void) {
    assert(manager_calls==1 && streams==0);assert_failed_start();
}
int main(int argc,char **argv) {
    assert(argc==2);int which=atoi(argv[1]);
    board_config_t board=board_default_config();ads1299_config_t cfg=ads1299_default_config(&board);
    if(which==0) {
        device_available_us=4000000;delay_observer=waiting_observer;app_main();
        assert_ready();assert(manager_calls==1 && streams==1 && resets==4);
        assert(retry_count==3 && retry_ms[0]>=1000 && retry_ms[0]<1100);
        assert(retry_ms[1]>=1000 && retry_ms[1]<1100 && retry_ms[2]>=5000 && retry_ms[2]<5100);
        assert(devices==1 && add_calls==1 && allocations==1);
        assert(eeg_acq_start(&board)==ESP_OK && tasks==1 && task_calls==1);
    }
    if(which==1) {
        id_kind=1;max_retries=8;delay_observer=waiting_observer;
        if(setjmp(retry_escape)==0) {app_main();assert(!"must stay retrying");}
        assert(retry_count==8 && devices==1 && add_calls==1 && manager_calls==1 && streams==0);
        for(unsigned i=2;i<retry_count;i++)assert(retry_ms[i]>=5000);
        assert_failed_start();
    }
    if(which==2) {
        const unsigned faults[]={F_READBACK,F_NO_DRDY,F_LOW_DRDY,F_BAD_FRAME,F_TASK,F_ISR,F_INTR,F_HEAP,F_RDATAC};
        fault=faults[HOST_FAULT];
        for(unsigned i=0;i<12;i++) {
            budget=2; /* both fallback allocations fail in F_HEAP */
            assert(ads1299_init(&cfg)==ESP_OK);
            assert(eeg_acq_start(&board)!=ESP_OK);assert_failed_start();
        }
        assert(devices==1 && add_calls==1 && allocations<=1);
        fault=F_NONE;budget=0;
        assert(ads1299_init(&cfg)==ESP_OK);assert(eeg_acq_start(&board)==ESP_OK);
        assert_ready();assert(allocations==1);
    }
    puts("PASS startup acquisition");return 0;
}
"""

@unittest.skipUnless(shutil.which("gcc"), "host GCC required")
class ColdStartTests(unittest.TestCase):
    def compile_run(self, cases, scenario, *, acq=False, tick=1000, fault=0, driver=None):
        source = (FIXTURE/"startup_hardware.c").read_text(encoding="utf8")
        source += "\n" + (driver or (ROOT/"components/ads1299/ads1299.c").read_text(encoding="utf8"))
        if acq:
            source += "\n" + (FIXTURE/"startup_acquisition_state.h").read_text(encoding="utf8")
            text = (ROOT/"components/eeg_acq/eeg_acq.c").read_text(encoding="utf8")
            for name in ("apply_normal_config", "apply_diagnostic_config", "apply_ads1299_capture_config",
                         "allocate_ring_buffer", "verify_startup_data", "eeg_acq_start"):
                source += function_body(text, name)
            main = (ROOT/"main/main.c").read_text(encoding="utf8")
            source += function_body(main,"start_acquisition_with_retry") + function_body(main,"app_main")
        source += cases
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            shutil.copy2(FIXTURE/"startup_sdk.h",folder/"startup_sdk.h")
            for header in SDK_HEADERS:
                path=folder/header;path.parent.mkdir(parents=True,exist_ok=True)
                path.write_text('#include "startup_sdk.h"\n',encoding="utf8")
            path=folder/"startup.c";path.write_text(source,encoding="utf8")
            binary=folder/"startup.exe"
            command=["gcc","-std=c11","-Wall","-Wextra","-Werror","-Wno-unused-function",
                     "-Wno-unused-variable","-Wno-unused-but-set-variable",
                     f"-DHOST_TICK_RATE={tick}",f"-DHOST_FAULT={fault}","-I"+str(folder)]
            command += ["-I"+str(ROOT/p) for p in ("components/ads1299/include",
                        "components/board_config/include","components/eeg_acq/include")]
            built=subprocess.run(command+[str(path),"-o",str(binary)],capture_output=True,text=True)
            self.assertEqual(built.returncode,0,built.stdout+built.stderr)
            result=subprocess.run([str(binary),str(scenario)],capture_output=True,text=True,timeout=15)
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            self.assertIn("PASS startup",result.stdout)

    def test_powerup_reset_waits_round_up_at_both_tick_rates(self):
        for tick in (100,1000):
            with self.subTest(tick=tick):self.compile_run(DRIVER_CASES,0,tick=tick)

    def test_invalid_unstable_ids_reuse_one_spi_device_and_recover(self):
        self.compile_run(DRIVER_CASES,1)

    def test_gpio_bus_device_and_command_errors_clear_ready_and_retry(self):
        for fault in range(4):
            with self.subTest(fault=fault):self.compile_run(DRIVER_CASES,2,fault=fault)

    def test_foreign_spi_bus_is_not_misreported_as_owned(self):
        self.compile_run(DRIVER_CASES,3)

    def test_failed_spi_add_keeps_original_bus_pin_ownership(self):
        self.compile_run(DRIVER_CASES,4)

    def test_delayed_device_recovers_without_restarting_management(self):
        for tick in (100,1000):
            with self.subTest(tick=tick):self.compile_run(ACQUISITION_CASES,0,acq=True,tick=tick)

    def test_permanent_failure_keeps_retrying_without_resource_growth(self):
        self.compile_run(ACQUISITION_CASES,1,acq=True)

    def test_partial_start_failures_cleanup_and_recover(self):
        for fault in range(9):
            with self.subTest(fault=fault):self.compile_run(ACQUISITION_CASES,2,acq=True,fault=fault)

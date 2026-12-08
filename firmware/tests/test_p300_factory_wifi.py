"""Run the production network configuration loader against NVS snapshots."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("gcc"), "host GCC required")
class FactoryWifiTests(unittest.TestCase):
    def test_boot_priority_migration_and_explicit_clear(self):
        headers = {
            "esp_err.h": """#pragma once
typedef int esp_err_t;
#define ESP_OK 0
#define ESP_ERR_NO_MEM 1
#define ESP_ERR_INVALID_ARG 2
#define ESP_ERR_NVS_NOT_FOUND 3
""",
            "app_config.h": """#define P300_TCP_PORT 1234U
#define P300_FACTORY_WIFI_SSID "factory-test"
#define P300_FACTORY_WIFI_PASSWORD "test-password"
""",
            "freertos/FreeRTOS.h": "#define portMAX_DELAY 0\n",
            "freertos/semphr.h": """typedef int SemaphoreHandle_t;
#define xSemaphoreCreateMutex() 1
#define xSemaphoreTake(lock,time) ((void)(lock))
#define xSemaphoreGive(lock) ((void)(lock))
""",
            "nvs.h": """#include <stddef.h>
#include "esp_err.h"
typedef int nvs_handle_t;
#define NVS_READONLY 0
#define NVS_READWRITE 1
esp_err_t nvs_open(const char *, int, nvs_handle_t *);
esp_err_t nvs_get_blob(nvs_handle_t, const char *, void *, size_t *);
esp_err_t nvs_set_blob(nvs_handle_t, const char *, const void *, size_t);
esp_err_t nvs_commit(nvs_handle_t);
void nvs_close(nvs_handle_t);
size_t strlcpy(char *, const char *, size_t);
""",
        }
        harness = """#include <assert.h>
#include <stddef.h>
#include <string.h>
#include "nvs.h"
#include "runtime_config.h"
static int blob_exists, namespace_exists;
static runtime_config_t blob;

esp_err_t nvs_open(const char *name, int mode, nvs_handle_t *handle) {
    assert(!strcmp(name, "p300_network"));
    if (!namespace_exists && mode == NVS_READONLY) return ESP_ERR_NVS_NOT_FOUND;
    namespace_exists = 1;
    *handle = 1;
    return ESP_OK;
}
esp_err_t nvs_get_blob(nvs_handle_t h, const char *key, void *out, size_t *len) {
    assert(h == 1 && !strcmp(key, "config") && *len == sizeof(blob));
    if (!blob_exists) return ESP_ERR_NVS_NOT_FOUND;
    memcpy(out, &blob, sizeof(blob));
    return ESP_OK;
}
esp_err_t nvs_set_blob(nvs_handle_t h, const char *key, const void *in, size_t len) {
    assert(h == 1 && !strcmp(key, "config") && len == sizeof(blob));
    memcpy(&blob, in, sizeof(blob));
    blob_exists = 1;
    return ESP_OK;
}
esp_err_t nvs_commit(nvs_handle_t h) { assert(h == 1); return ESP_OK; }
void nvs_close(nvs_handle_t h) { assert(h == 1); }
size_t strlcpy(char *dst, const char *src, size_t n) {
    size_t len = strlen(src);
    if (n) { const size_t copy = len < n ? len : n - 1; memcpy(dst, src, copy); dst[copy] = 0; }
    return len;
}

static runtime_config_t boot(const char *ssid, const char *password) {
    runtime_config_t current;
    assert(runtime_config_init() == ESP_OK);
    runtime_config_get(&current);
    assert(!strcmp(current.ssid, ssid) && !strcmp(current.password, password));
    assert(runtime_config_wifi_mode() == (ssid[0] != 0));
    assert(current.wifi_mode == (ssid[0] != 0) && current.version == 2);
    return current;
}
int main(void) {
    _Static_assert(offsetof(runtime_config_t, factory_wifi_disabled) == 251, "v1 tail");
    boot("factory-test", "test-password");
    assert(!blob_exists);
    namespace_exists = 1;
    boot("factory-test", "test-password");

    blob_exists = 1;
    blob = (runtime_config_t){.version=1, .port=4321, .wifi_mode=0, .factory_wifi_disabled=255};
    strcpy(blob.monitor_id, "paired-monitor");
    strcpy(blob.host, "192.0.2.1");
    runtime_config_t saved = boot("factory-test", "test-password");
    assert(!strcmp(saved.monitor_id, "paired-monitor") && !strcmp(saved.host, "192.0.2.1"));
    assert(saved.port == 4321 && !saved.factory_wifi_disabled);
    strcpy(blob.ssid, "monitor-network"); strcpy(blob.password, "monitor-password");
    saved = boot("monitor-network", "monitor-password");

    strcpy(saved.ssid, "new-network"); strcpy(saved.password, "new-password");
    saved.wifi_mode = 0;  /* set_network verifies and leaves live transport on USB */
    assert(runtime_config_save(&saved) == ESP_OK);
    saved = boot("new-network", "new-password");

    memset(saved.ssid, 0, sizeof(saved.ssid));
    memset(saved.password, 0, sizeof(saved.password));
    saved.wifi_mode = 0;
    saved.factory_wifi_disabled = 1;
    assert(runtime_config_save(&saved) == ESP_OK);
    saved = boot("", "");
    assert(saved.factory_wifi_disabled && saved.port == 4321);

    strcpy(saved.ssid, "reconfigured"); strcpy(saved.password, "new-password");
    saved.factory_wifi_disabled = 0;
    assert(runtime_config_save(&saved) == ESP_OK);
    boot("reconfigured", "new-password");
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            for name, content in headers.items():
                path = tmp / name
                path.parent.mkdir(exist_ok=True)
                path.write_text(content, encoding="utf8")
            (tmp / "harness.c").write_text(harness, encoding="utf8")
            component = ROOT / "components/runtime_config"
            binary = tmp / "network_config.exe"
            subprocess.run(
                ["gcc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                 "-I", str(tmp), "-I", str(component / "include"),
                 str(component / "runtime_config.c"), str(tmp / "harness.c"),
                 "-o", str(binary)], check=True, capture_output=True
            )
            subprocess.run([str(binary)], check=True, capture_output=True)

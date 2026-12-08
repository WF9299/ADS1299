"""Fault injection against the production Wi-Fi recovery timer and event handler."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
STUBS = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
typedef int esp_err_t;
typedef int esp_event_base_t;
typedef int portMUX_TYPE;
typedef int SemaphoreHandle_t;
typedef int esp_netif_t;
typedef struct {uint32_t addr;} esp_ip4_addr_t;
typedef struct {esp_ip4_addr_t ip;} esp_netif_ip_info_t;
typedef struct {esp_netif_t *esp_netif; esp_netif_ip_info_t ip_info;} ip_event_got_ip_t;
typedef struct {int reason;} wifi_event_sta_disconnected_t;

enum {ESP_OK, ESP_ERR_WIFI_NOT_CONNECT, ESP_ERR_ESP_NETIF_DHCP_ALREADY_STOPPED,
      ESP_ERR_ESP_NETIF_DHCP_ALREADY_STARTED};
enum {WIFI_EVENT=1, IP_EVENT, WIFI_EVENT_STA_CONNECTED, WIFI_EVENT_STA_DISCONNECTED,
      IP_EVENT_STA_GOT_IP, IP_EVENT_STA_LOST_IP};
#define portMUX_INITIALIZER_UNLOCKED 0
#define pdTRUE 1
#define portENTER_CRITICAL(lock) ((void)(lock))
#define portEXIT_CRITICAL(lock) ((void)(lock))
#define ESP_LOGW(tag, ...) ((void)(tag))
#define ESP_LOGI(tag, ...) ((void)(tag))

static int64_t now;
static int connects, disconnects, dhcp_stops, dhcp_starts;
static bool operation_busy;
static uint32_t leased_ip;
static esp_err_t disconnect_result;
static int64_t esp_timer_get_time(void) { return now; }
static int xSemaphoreTake(SemaphoreHandle_t lock, int timeout) {
    (void)lock; (void)timeout; return !operation_busy;
}
static void xSemaphoreGive(SemaphoreHandle_t lock) { (void)lock; }
static esp_err_t esp_wifi_connect(void) { ++connects; return ESP_OK; }
static esp_err_t esp_wifi_disconnect(void) { ++disconnects; return disconnect_result; }
static esp_err_t esp_netif_get_ip_info(esp_netif_t *netif, esp_netif_ip_info_t *out) {
    (void)netif; out->ip.addr = leased_ip; return ESP_OK;
}
static esp_err_t esp_netif_dhcpc_stop(esp_netif_t *netif) { (void)netif; ++dhcp_stops; return ESP_OK; }
static esp_err_t esp_netif_dhcpc_start(esp_netif_t *netif) { (void)netif; ++dhcp_starts; return ESP_OK; }
static esp_err_t esp_netif_tcpip_exec(esp_err_t (*fn)(void *), void *arg) { return fn(arg); }
"""
HARNESS = r"""
static void step(int64_t at) { now = at; connect_retry(NULL); }
static void associate(void) { wifi_event_handler(NULL, WIFI_EVENT, WIFI_EVENT_STA_CONNECTED, NULL); }
static void disconnect_event(void) {
    wifi_event_sta_disconnected_t e = {.reason=8};
    wifi_event_handler(NULL, WIFI_EVENT, WIFI_EVENT_STA_DISCONNECTED, &e);
}
static void got_ip(uint32_t addr) {
    leased_ip = addr;
    ip_event_got_ip_t e = {.esp_netif=s_netif,.ip_info.ip.addr=addr};
    wifi_event_handler(NULL, IP_EVENT, IP_EVENT_STA_GOT_IP, &e);
}

int main(void) {
    s_enabled = true;
    s_has_ssid = true;
    step(0);
    assert(s_phase == WIFI_ASSOCIATING && connects == 1);
    associate();
    assert(s_phase == WIFI_WAIT_IPV4);
    step(WIFI_DHCP_TIMEOUT_US - 1);
    assert(dhcp_starts == 0);

    operation_busy = true;
    step(WIFI_DHCP_TIMEOUT_US);
    assert(dhcp_starts == 0);                   /* No recovery during provisioning/scan. */
    operation_busy = false;
    step(WIFI_DHCP_TIMEOUT_US);
    assert(dhcp_stops == 1 && dhcp_starts == 1 && disconnects == 0);
    step(2 * WIFI_DHCP_TIMEOUT_US);
    assert(dhcp_stops == 2 && dhcp_starts == 2);
    step(3 * WIFI_DHCP_TIMEOUT_US);
    assert(disconnects == 1 && s_phase == WIFI_DISCONNECTING);
    step(now + WIFI_POLL_US);
    assert(connects == 1 && disconnects == 1); /* Wait for the driver's disconnect event. */
    disconnect_event();
    step(now + WIFI_POLL_US);
    assert(connects == 2);
    associate();
    assert(s_dhcp_retries == 0);               /* Restart the budget for the new association. */
    leased_ip = 0x1234;
    step(now + WIFI_DHCP_TIMEOUT_US);
    assert(dhcp_stops == 2);                   /* A lease arrived before the event. */
    got_ip(0x1234);
    assert(s_phase == WIFI_READY);
    const uint32_t epoch = s_link_epoch;
    got_ip(0x1234);
    assert(s_link_epoch == epoch);
    got_ip(0x1235);
    assert(s_link_epoch == epoch + 1);
    step(now + 10 * WIFI_DHCP_TIMEOUT_US);
    assert(dhcp_starts == 2 && disconnects == 1);
    leased_ip = 0;
    wifi_event_handler(NULL, IP_EVENT, IP_EVENT_STA_LOST_IP, NULL);
    assert(s_phase == WIFI_WAIT_IPV4 && s_link_epoch == epoch + 2);
    step(now + WIFI_DHCP_TIMEOUT_US);
    assert(dhcp_starts == 3);
    got_ip(0x1236);
    assert(s_phase == WIFI_READY && s_reason == 0);

    disconnect_event();
    leased_ip = 0;
    step(now + WIFI_POLL_US);
    assert(connects == 3);
    disconnect_result = ESP_ERR_WIFI_NOT_CONNECT;
    step(now + WIFI_ASSOC_TIMEOUT_US);
    assert(s_phase == WIFI_IDLE);
    step(now + WIFI_POLL_US);
    assert(connects == 4);                     /* Lost association completion cannot stall forever. */
    s_enabled = false;
    step(now + 10 * WIFI_ASSOC_TIMEOUT_US);
    assert(disconnects == 2 && dhcp_starts == 3);
    return 0;
}
"""


@unittest.skipUnless(shutil.which("gcc"), "host GCC required")
class WifiIpv4RecoveryTests(unittest.TestCase):
    def test_retry_without_disrupting_healthy_lease(self):
        source = (ROOT / "components/native_wifi/native_wifi.c").read_text()
        logic = source[source.index("static const char *TAG"):source.index("esp_err_t native_wifi_init")]
        logic = logic.replace("static bool s_initialized;\n", "")
        with tempfile.TemporaryDirectory() as tmp:
            c_file = Path(tmp) / "wifi_recovery.c"
            binary = Path(tmp) / "wifi_recovery.exe"
            c_file.write_text(STUBS + logic + HARNESS)
            result = subprocess.run(
                ["gcc", "-std=c11", "-Wall", "-Wextra", "-Werror", str(c_file), "-o", str(binary)],
                capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            result = subprocess.run([str(binary)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

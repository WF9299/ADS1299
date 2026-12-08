#include "native_wifi.h"

#include <inttypes.h>
#include <stdio.h>
#include <string.h>

#include "runtime_config.h"
#include "cJSON.h"
#include "esp_timer.h"
#include "esp_check.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_wifi.h"
#include "esp_wifi_default.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

static const char *TAG = "native_wifi";
static bool s_initialized;
static SemaphoreHandle_t s_operation_lock;
static portMUX_TYPE s_state_lock = portMUX_INITIALIZER_UNLOCKED;
static esp_netif_t *s_netif;

/* One second checks keep this out of the acquisition task. */
#define WIFI_POLL_US           1000000LL
#define WIFI_ASSOC_TIMEOUT_US  20000000LL
#define WIFI_DHCP_TIMEOUT_US   12000000LL
#define WIFI_DHCP_RETRIES      2U
#define WIFI_DISCONNECT_US     5000000LL

typedef enum { WIFI_IDLE, WIFI_ASSOCIATING, WIFI_WAIT_IPV4, WIFI_READY, WIFI_DISCONNECTING } wifi_phase_t;
static wifi_phase_t s_phase;
static bool s_enabled, s_has_ssid;
static int s_reason;
static uint32_t s_link_epoch;
static uint32_t s_ipv4_address;
static int64_t s_deadline;
static unsigned s_dhcp_retries;

/* Called with s_state_lock held. READY means an IPv4 address is usable. */
static void set_phase(wifi_phase_t phase, int64_t deadline)
{
    if (s_phase == WIFI_READY && phase != WIFI_READY) {
        ++s_link_epoch;
        s_ipv4_address = 0;
    }
    s_phase = phase;
    s_deadline = deadline;
}

static esp_err_t restart_dhcp_without_lease(void *arg)
{
    esp_netif_t *netif = arg;
    /* The check and restart are serialized with DHCP receiving an ACK. */
    esp_netif_ip_info_t info = {0};
    esp_err_t err = esp_netif_get_ip_info(netif, &info);
    if (err != ESP_OK || info.ip.addr != 0) return err;
    portENTER_CRITICAL(&s_state_lock);
    const bool waiting = s_enabled && s_phase == WIFI_WAIT_IPV4;
    portEXIT_CRITICAL(&s_state_lock);
    if (!waiting) return ESP_OK;
    err = esp_netif_dhcpc_stop(netif);
    if (err != ESP_OK && err != ESP_ERR_ESP_NETIF_DHCP_ALREADY_STOPPED) return err;
    err = esp_netif_dhcpc_start(netif);
    return err == ESP_ERR_ESP_NETIF_DHCP_ALREADY_STARTED ? ESP_OK : err;
}

static void reconnect_station(int64_t now)
{
    esp_err_t err = esp_wifi_disconnect();
    if (err == ESP_OK) return;  /* Wait for STA_DISCONNECTED before reconnecting. */

    portENTER_CRITICAL(&s_state_lock);
    if (s_phase == WIFI_DISCONNECTING && err == ESP_ERR_WIFI_NOT_CONNECT) {
        set_phase(WIFI_IDLE, now + WIFI_POLL_US);
    }
    portEXIT_CRITICAL(&s_state_lock);
    if (err != ESP_ERR_WIFI_NOT_CONNECT) {
        ESP_LOGW(TAG, "Wi-Fi disconnect failed (%s); will retry", esp_err_to_name(err));
    }
}

static void connect_retry(void *arg)
{
    (void)arg;
    /* Do not start an asynchronous recovery in the middle of USB provisioning/scan. */
    if (xSemaphoreTake(s_operation_lock, 0) != pdTRUE) return;
    const int64_t now = esp_timer_get_time();
    bool connect = false, reassociate = false;
    unsigned retry = 0;
    portENTER_CRITICAL(&s_state_lock);
    if (s_enabled && s_has_ssid && now >= s_deadline) {
        switch (s_phase) {
        case WIFI_IDLE:
            set_phase(WIFI_ASSOCIATING, now + WIFI_ASSOC_TIMEOUT_US);
            connect = true;
            break;
        case WIFI_WAIT_IPV4:
            if (s_dhcp_retries < WIFI_DHCP_RETRIES) {
                retry = ++s_dhcp_retries;
                s_deadline = now + WIFI_DHCP_TIMEOUT_US;
                break;
            }
            /* Fall through after giving DHCP two additional attempts. */
            /* fall through */
        case WIFI_ASSOCIATING:
        case WIFI_DISCONNECTING:
            reassociate = true;
            break;
        case WIFI_READY:
            break;
        }
    }
    portEXIT_CRITICAL(&s_state_lock);

    if (connect) {
        esp_err_t err = esp_wifi_connect();
        if (err != ESP_OK) {
            portENTER_CRITICAL(&s_state_lock);
            if (s_phase == WIFI_ASSOCIATING) set_phase(WIFI_IDLE, now + WIFI_POLL_US);
            portEXIT_CRITICAL(&s_state_lock);
        }
    } else if (retry) {
        ESP_LOGW(TAG, "No IPv4 after association; restarting DHCP (%u/%u)", retry, WIFI_DHCP_RETRIES);
        esp_err_t err = esp_netif_tcpip_exec(restart_dhcp_without_lease, s_netif);
        if (err != ESP_OK) ESP_LOGW(TAG, "DHCP restart failed (%s)", esp_err_to_name(err));
    } else if (reassociate) {
        /* Do not recycle the link if DHCP completed just before the timeout. */
        esp_netif_ip_info_t info = {0};
        if (esp_netif_get_ip_info(s_netif, &info) != ESP_OK || info.ip.addr == 0) {
            portENTER_CRITICAL(&s_state_lock);
            const bool still_waiting = s_phase != WIFI_READY && s_phase != WIFI_IDLE;
            if (still_waiting) set_phase(WIFI_DISCONNECTING, now + WIFI_DISCONNECT_US);
            portEXIT_CRITICAL(&s_state_lock);
            if (still_waiting) {
                ESP_LOGW(TAG, "Wi-Fi/IP timeout; requesting reassociation");
                reconnect_station(now);
            }
        } else {
            portENTER_CRITICAL(&s_state_lock);
            if (s_phase != WIFI_READY) s_deadline = now + WIFI_POLL_US;
            portEXIT_CRITICAL(&s_state_lock);
        }
    }
    xSemaphoreGive(s_operation_lock);
}

static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    const int64_t now = esp_timer_get_time();
    const ip_event_got_ip_t *got = NULL;
    portENTER_CRITICAL(&s_state_lock);
    if (base == WIFI_EVENT) {
        if (id == WIFI_EVENT_STA_CONNECTED && s_enabled && s_has_ssid &&
                s_phase == WIFI_ASSOCIATING) {
            s_dhcp_retries = 0;
            set_phase(WIFI_WAIT_IPV4, now + WIFI_DHCP_TIMEOUT_US);
        } else if (id == WIFI_EVENT_STA_DISCONNECTED) {
            s_reason = ((wifi_event_sta_disconnected_t *)data)->reason;
            set_phase(WIFI_IDLE, now + WIFI_POLL_US);
        }
    } else if (base == IP_EVENT && s_enabled) {
        if (id == IP_EVENT_STA_GOT_IP) {
            const ip_event_got_ip_t *event = data;
            if (event->esp_netif == s_netif && event->ip_info.ip.addr != 0 &&
                    (s_phase == WIFI_WAIT_IPV4 || s_phase == WIFI_READY)) {
                if (s_phase == WIFI_READY && s_ipv4_address != event->ip_info.ip.addr) ++s_link_epoch;
                set_phase(WIFI_READY, 0);
                s_ipv4_address = event->ip_info.ip.addr;
                s_reason = 0;
                got = event;
            }
        } else if (id == IP_EVENT_STA_LOST_IP && s_phase == WIFI_READY) {
            s_dhcp_retries = 0;
            set_phase(WIFI_WAIT_IPV4, now + WIFI_DHCP_TIMEOUT_US);
        }
    }
    portEXIT_CRITICAL(&s_state_lock);
    if (got) ESP_LOGI(TAG, "Wi-Fi connected, ip=" IPSTR, IP2STR(&got->ip_info.ip));
}

esp_err_t native_wifi_init(void)
{
    if (s_initialized) {
        return ESP_OK;
    }
    s_operation_lock = xSemaphoreCreateMutex();
    if (!s_operation_lock) return ESP_ERR_NO_MEM;
    esp_err_t err = esp_netif_init();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        return err;
    }
    err = esp_event_loop_create_default();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        return err;
    }

    s_netif = esp_netif_create_default_wifi_sta();
    if (s_netif == NULL) {
        return ESP_ERR_NO_MEM;
    }

    const wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_RETURN_ON_ERROR(esp_wifi_init(&init), TAG, "esp_wifi_init");
    ESP_RETURN_ON_ERROR(esp_wifi_set_storage(WIFI_STORAGE_RAM), TAG, "set RAM storage");
    ESP_RETURN_ON_ERROR(
        esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                                            wifi_event_handler, NULL, NULL),
        TAG, "register Wi-Fi events");
    ESP_RETURN_ON_ERROR(
        esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                            wifi_event_handler, NULL, NULL),
        TAG, "register IP assignment");
    ESP_RETURN_ON_ERROR(
        esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_LOST_IP,
                                            wifi_event_handler, NULL, NULL),
        TAG, "register IP loss");

    ESP_RETURN_ON_ERROR(esp_wifi_set_mode(WIFI_MODE_STA), TAG, "set STA mode");
    runtime_config_t config;
    runtime_config_get(&config);
    err = native_wifi_configure(config.ssid, config.password);
    memset(&config, 0, sizeof(config));
    ESP_RETURN_ON_ERROR(err, TAG, "set runtime network");
    esp_timer_handle_t timer;
    esp_timer_create_args_t args = {.callback=connect_retry, .name="wifi_retry"};
    ESP_RETURN_ON_ERROR(esp_timer_create(&args, &timer), TAG, "retry timer");
    ESP_RETURN_ON_ERROR(esp_timer_start_periodic(timer, WIFI_POLL_US), TAG, "retry start");
    s_initialized = true;
    return native_wifi_enable(runtime_config_wifi_mode());
}

bool native_wifi_is_connected(void)
{
    portENTER_CRITICAL(&s_state_lock);
    const bool ready = s_enabled && s_phase == WIFI_READY;
    portEXIT_CRITICAL(&s_state_lock);
    return ready;
}

uint32_t native_wifi_link_epoch(void)
{
    portENTER_CRITICAL(&s_state_lock);
    const uint32_t epoch = s_link_epoch;
    portEXIT_CRITICAL(&s_state_lock);
    return epoch;
}

bool native_wifi_is_associated(void)
{
    portENTER_CRITICAL(&s_state_lock);
    const bool associated = s_enabled && (s_phase == WIFI_WAIT_IPV4 || s_phase == WIFI_READY);
    portEXIT_CRITICAL(&s_state_lock);
    return associated;
}

esp_err_t native_wifi_configure(const char *ssid, const char *password)
{
    if (!s_operation_lock || !ssid || !password || strlen(ssid)>32 || strlen(password)>64)
        return ESP_ERR_INVALID_ARG;
    xSemaphoreTake(s_operation_lock, portMAX_DELAY);
    portENTER_CRITICAL(&s_state_lock);
    s_has_ssid = false;
    const bool enabled = s_enabled;
    set_phase(WIFI_IDLE, 0);
    portEXIT_CRITICAL(&s_state_lock);
    if (enabled) esp_wifi_disconnect();
    wifi_config_t cfg={0};
    memcpy(cfg.sta.ssid,ssid,strlen(ssid));
    memcpy(cfg.sta.password,password,strlen(password));
    cfg.sta.scan_method=WIFI_ALL_CHANNEL_SCAN;
    cfg.sta.sort_method=WIFI_CONNECT_AP_BY_SIGNAL;
    cfg.sta.threshold.authmode=password[0]?WIFI_AUTH_WPA2_PSK:WIFI_AUTH_OPEN;
    esp_err_t err=esp_wifi_set_config(WIFI_IF_STA,&cfg);
    memset(&cfg,0,sizeof(cfg));
    portENTER_CRITICAL(&s_state_lock);
    s_has_ssid = err == ESP_OK && ssid[0] != 0;
    portEXIT_CRITICAL(&s_state_lock);
    xSemaphoreGive(s_operation_lock);
    return err;
}

static esp_err_t set_wifi_enabled(bool enable)
{
    portENTER_CRITICAL(&s_state_lock);
    const bool previous = s_enabled;
    s_enabled = enable;
    if (enable != previous) set_phase(WIFI_IDLE, 0);
    portEXIT_CRITICAL(&s_state_lock);
    if (enable == previous) return ESP_OK;

    esp_err_t err = enable ? esp_wifi_start() : esp_wifi_stop();
    if (err != ESP_OK) {
        portENTER_CRITICAL(&s_state_lock);
        s_enabled = previous;
        portEXIT_CRITICAL(&s_state_lock);
        return err;
    }
    if (enable) {
        err = esp_wifi_set_ps(WIFI_PS_NONE);
        if (err != ESP_OK) ESP_LOGW(TAG, "Unable to disable power save (%s)", esp_err_to_name(err));
    }
    return ESP_OK;
}

esp_err_t native_wifi_enable(bool enable)
{
    if (!s_initialized) return ESP_ERR_INVALID_STATE;
    xSemaphoreTake(s_operation_lock, portMAX_DELAY);
    esp_err_t err = set_wifi_enabled(enable);
    xSemaphoreGive(s_operation_lock);
    return err;
}

void native_wifi_get_status(char ip[16], int *reason)
{
    portENTER_CRITICAL(&s_state_lock);
    const esp_ip4_addr_t addr = {.addr = s_ipv4_address};
    *reason = s_reason;
    portEXIT_CRITICAL(&s_state_lock);
    snprintf(ip, 16, IPSTR, IP2STR(&addr));
}

char *native_wifi_scan_json(void)
{
    if (!s_initialized) return NULL;
    xSemaphoreTake(s_operation_lock, portMAX_DELAY);
    const bool was_enabled = s_enabled;
    if (set_wifi_enabled(true) != ESP_OK) {
        xSemaphoreGive(s_operation_lock);
        return NULL;
    }
    wifi_scan_config_t scan={0};
    esp_err_t err=esp_wifi_scan_start(&scan,true);
    cJSON *array=cJSON_CreateArray();
    if (err==ESP_OK) {
        wifi_ap_record_t records[12]; uint16_t count=12;
        if (esp_wifi_scan_get_ap_records(&count,records)==ESP_OK) {
            for (uint16_t i=0;i<count;i++) {
                char ssid[33]={0}; memcpy(ssid,records[i].ssid,32);
                cJSON *ap=cJSON_CreateObject();
                cJSON_AddStringToObject(ap,"ssid",ssid);
                cJSON_AddNumberToObject(ap,"rssi",records[i].rssi);
                cJSON_AddNumberToObject(ap,"auth",records[i].authmode);
                cJSON_AddItemToArray(array,ap);
            }
        }
    }
    if (!was_enabled) set_wifi_enabled(false);
    xSemaphoreGive(s_operation_lock);
    char *json=err==ESP_OK?cJSON_PrintUnformatted(array):NULL;
    cJSON_Delete(array); return json;
}

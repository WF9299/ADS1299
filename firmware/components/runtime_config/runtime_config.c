#include "runtime_config.h"
#include "app_config.h"
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "nvs.h"
static runtime_config_t s_config;
static SemaphoreHandle_t s_lock;
static volatile bool s_wifi_mode;
/* v2 uses the v1 blob's trailing byte to record an explicit "clear network". */
enum { NETWORK_CONFIG_LEGACY = 1, NETWORK_CONFIG_VERSION = 2 };
_Static_assert(sizeof(runtime_config_t) == 252, "NVS network layout changed");

#ifndef P300_FACTORY_WIFI_SSID
#define P300_FACTORY_WIFI_SSID ""
#endif
#ifndef P300_FACTORY_WIFI_PASSWORD
#define P300_FACTORY_WIFI_PASSWORD ""
#endif

_Static_assert(sizeof(P300_FACTORY_WIFI_SSID) <= sizeof(s_config.ssid), "factory Wi-Fi SSID too long");
_Static_assert(sizeof(P300_FACTORY_WIFI_PASSWORD) <= sizeof(s_config.password), "factory Wi-Fi password too long");

static bool valid_network_fields(const runtime_config_t *config)
{
    return config->ssid[32] == 0 && config->password[64] == 0 &&
           config->monitor_id[64] == 0 && config->pair_key[64] == 0 &&
           config->host[15] == 0 && config->port != 0 && config->wifi_mode <= 1;
}

esp_err_t runtime_config_init(void)
{
    s_lock = xSemaphoreCreateMutex();
    if (!s_lock) return ESP_ERR_NO_MEM;
    s_config = (runtime_config_t){.version = NETWORK_CONFIG_VERSION, .port = P300_TCP_PORT};

    nvs_handle_t nvs;
    esp_err_t err = nvs_open("p300_network", NVS_READONLY, &nvs);
    bool use_factory = err == ESP_ERR_NVS_NOT_FOUND;
    if (err == ESP_OK) {
        runtime_config_t saved = {0};
        size_t size = sizeof(saved);
        err = nvs_get_blob(nvs, "config", &saved, &size);
        nvs_close(nvs);
        use_factory = err == ESP_ERR_NVS_NOT_FOUND;
        if (err == ESP_OK && size == sizeof(saved) && valid_network_fields(&saved) &&
            (saved.version == NETWORK_CONFIG_LEGACY ||
             (saved.version == NETWORK_CONFIG_VERSION && saved.factory_wifi_disabled <= 1))) {
            if (saved.version == NETWORK_CONFIG_LEGACY) saved.factory_wifi_disabled = 0;
            s_config = saved;
            use_factory = !saved.ssid[0] && !saved.factory_wifi_disabled;
        }
    }
    if (use_factory && P300_FACTORY_WIFI_SSID[0]) {
        strlcpy(s_config.ssid, P300_FACTORY_WIFI_SSID, sizeof(s_config.ssid));
        strlcpy(s_config.password, P300_FACTORY_WIFI_PASSWORD, sizeof(s_config.password));
    }

    /* USB/Wi-Fi selection is a runtime action; boot joins the configured network
     * even if the previous session ended in USB mode after provisioning. */
    s_config.version = NETWORK_CONFIG_VERSION;
    s_config.wifi_mode = s_config.ssid[0] != 0;
    s_wifi_mode = s_config.wifi_mode;
    return ESP_OK;
}
void runtime_config_get(runtime_config_t *out)
{ xSemaphoreTake(s_lock,portMAX_DELAY); *out=s_config; xSemaphoreGive(s_lock); }
esp_err_t runtime_config_save(const runtime_config_t *c)
{
    if (!c || c->version != NETWORK_CONFIG_VERSION || !valid_network_fields(c) || c->factory_wifi_disabled > 1)
        return ESP_ERR_INVALID_ARG;
    xSemaphoreTake(s_lock,portMAX_DELAY);
    if (memcmp(&s_config,c,sizeof(*c))==0) { xSemaphoreGive(s_lock); return ESP_OK; }
    nvs_handle_t nvs;
    esp_err_t err=nvs_open("p300_network",NVS_READWRITE,&nvs);
    if (err==ESP_OK) {
        err=nvs_set_blob(nvs,"config",c,sizeof(*c));
        if (err==ESP_OK) err=nvs_commit(nvs);
        nvs_close(nvs);
    }
    if (err==ESP_OK) s_config=*c;
    xSemaphoreGive(s_lock); return err;
}
void runtime_config_set_endpoint(const char *host,uint16_t port)
{
    xSemaphoreTake(s_lock,portMAX_DELAY);
    strlcpy(s_config.host,host,sizeof(s_config.host)); s_config.port=port;
    xSemaphoreGive(s_lock);
}
bool runtime_config_endpoint(char host[16],uint16_t *port)
{
    xSemaphoreTake(s_lock,portMAX_DELAY);
    strlcpy(host,s_config.host,16); *port=s_config.port;
    bool valid=host[0]!=0; xSemaphoreGive(s_lock); return valid;
}
bool runtime_config_wifi_mode(void) { return s_wifi_mode; }
void runtime_config_set_mode(bool wifi) { s_wifi_mode=wifi; }

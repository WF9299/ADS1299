#pragma once
#include "p300_protocol.h"

/* Allow a controlled reconnect after changing the diagnostic data config. */
bool p300_cfg_diagnostic_expired(int64_t now_us, bool testing, bool connected, int64_t *offline_since);

#define P300_CFG_REQUEST 18U
#define P300_CFG_RESULT 19U
#define P300_CFG_REQUEST_BYTES 24U
#define P300_CFG_RESULT_BYTES 32U
enum { P300_CFG_OK=0, P300_CFG_BUSY=1, P300_CFG_INVALID=2,
       P300_CFG_NO_STREAM=3, P300_CFG_APPLY_FAILED=4,
       P300_CFG_RESTORE_FAILED=5, P300_CFG_INTERNAL=6 };
enum { P300_CFG_VERIFIED=1, P300_CFG_CHANGED=2, P300_CFG_CACHED=4 };
typedef struct {
    uint32_t request_id, expected_stream;
    uint16_t rate;
    uint8_t operation, mode, mask, amplitude;
} p300_cfg_request_t;
typedef struct {
    uint32_t request_id, stream_id;
    uint16_t rate, normal_rate;
    uint8_t status, operation, mode, flags, mask, normal_gain,
            normal_mask, normal_bias, config_id, gain, amplitude;
} p300_cfg_result_t;
typedef struct {
    bool pending, active, cache_valid;
    p300_cfg_request_t request, cache_request;
    p300_cfg_result_t cache;
} p300_cfg_state_t;
/* 0: silently drop, 1: malformed, 2: valid. */
int p300_cfg_parse(const uint8_t *packet, size_t size, p300_cfg_request_t *request);
size_t p300_cfg_build(const p300_cfg_result_t *result, uint8_t *packet, size_t size);
bool p300_cfg_same(const p300_cfg_request_t *a, const p300_cfg_request_t *b);
/* 0: reply, 1: queued, 2: matching in-flight retry. */
int p300_cfg_handle(p300_cfg_state_t *state, const p300_cfg_request_t *request,
    bool authorized, bool busy, const p300_cfg_result_t *actual, p300_cfg_result_t *reply);
bool p300_cfg_take(p300_cfg_state_t *state, p300_cfg_request_t *request);
void p300_cfg_complete(p300_cfg_state_t *state, const p300_cfg_result_t *result);

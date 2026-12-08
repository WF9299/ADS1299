#include "p300_config_control.h"
#include <string.h>

bool p300_cfg_diagnostic_expired(int64_t now_us, bool testing, bool connected, int64_t *offline_since)
{
    if (!testing || connected) { *offline_since=0; return false; }
    if (!*offline_since) *offline_since=now_us;
    return now_us-*offline_since>=10000000LL;
}

static uint32_t rd32(const uint8_t *p)
{ return ((uint32_t)p[0]<<24)|((uint32_t)p[1]<<16)|((uint32_t)p[2]<<8)|p[3]; }
static void wr32(uint8_t *p, uint32_t v)
{ p[0]=v>>24; p[1]=v>>16; p[2]=v>>8; p[3]=v; }
static void wr16(uint8_t *p, uint16_t v) { p[0]=v>>8; p[1]=v; }

int p300_cfg_parse(const uint8_t *p, size_t n, p300_cfg_request_t *r)
{
    if (!p || !r || n!=24 || p[0]!=0xA5 || p[1]!=0x51 || p[2]!=1 || p[3]!=18
        || rd32(p+20)!=p300_crc32c(p,20)) return 0;
    *r=(p300_cfg_request_t){.request_id=rd32(p+4),.operation=p[8],.mode=p[9],
        .rate=(uint16_t)((p[10]<<8)|p[11]),.mask=p[12],.amplitude=p[13],
        .expected_stream=rd32(p+16)};
    if (!r->request_id || p[14] || p[15] || r->operation>1) return 1;
    if (!r->operation) return r->mode || r->rate || r->mask || r->amplitude || r->expected_stream ? 1:2;
    if (!r->expected_stream || r->mode>4) return 1;
    if (r->mode==0) return (r->rate==250 || r->rate==500 || r->rate==1000) && r->mask && !r->amplitude ? 2:1;
    if (r->mode==4) return r->rate || r->mask || r->amplitude ? 1:2;
    return r->rate==1000 && r->mask==255 && r->amplitude<=1 ? 2:1;
}

size_t p300_cfg_build(const p300_cfg_result_t *r, uint8_t *p, size_t n)
{
    if (!r || !p || n<32) return 0;
    memset(p,0,32); p[0]=0xA5; p[1]=0x51; p[2]=1; p[3]=19;
    wr32(p+4,r->request_id); p[8]=r->status; p[9]=r->operation; p[10]=r->mode; p[11]=r->flags;
    wr16(p+12,r->rate); p[14]=r->mask; p[15]=r->normal_gain; wr32(p+16,r->stream_id);
    wr16(p+20,r->normal_rate); p[22]=r->normal_mask; p[23]=r->normal_bias;
    p[24]=r->config_id; p[25]=r->gain; p[26]=r->amplitude;
    wr32(p+28,p300_crc32c(p,28)); return 32;
}

bool p300_cfg_same(const p300_cfg_request_t *a, const p300_cfg_request_t *b)
{
    return a->request_id==b->request_id && a->expected_stream==b->expected_stream
        && a->operation==b->operation && a->mode==b->mode && a->rate==b->rate
        && a->mask==b->mask && a->amplitude==b->amplitude;
}

int p300_cfg_handle(p300_cfg_state_t *s, const p300_cfg_request_t *r,
    bool authorized, bool busy, const p300_cfg_result_t *actual, p300_cfg_result_t *reply)
{
    *reply=*actual; reply->request_id=r->request_id; reply->operation=r->operation;
    if (!authorized) { reply->status=P300_CFG_NO_STREAM; reply->flags=0; return 0; }
    if (s->cache_valid && r->request_id==s->cache_request.request_id) {
        if (!p300_cfg_same(r,&s->cache_request)) { reply->status=P300_CFG_INVALID; return 0; }
        *reply=s->cache; reply->flags|=P300_CFG_CACHED; return 0;
    }
    if ((s->pending || s->active) && r->request_id==s->request.request_id) {
        if (p300_cfg_same(r,&s->request)) return 2;
        reply->status=P300_CFG_INVALID; return 0;
    }
    if (busy || s->pending || s->active) { reply->status=P300_CFG_BUSY; return 0; }
    if (!r->operation) return 0;
    if (r->expected_stream!=actual->stream_id) { reply->status=P300_CFG_INVALID; return 0; }
    if ((r->mode==0 && actual->mode==0 && r->rate==actual->rate && r->mask==actual->mask)
        || (r->mode==4 && actual->mode==0)) return 0;
    s->request=*r; s->pending=true; return 1;
}

bool p300_cfg_take(p300_cfg_state_t *s, p300_cfg_request_t *r)
{
    if (!s->pending || s->active) return false;
    *r=s->request; s->pending=false; s->active=true; return true;
}
void p300_cfg_complete(p300_cfg_state_t *s, const p300_cfg_result_t *r)
{
    s->active=false; s->pending=false; s->cache=*r;
    s->cache_request=s->request; s->cache_valid=true;
}
